from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Optional

from .asr_engine import ASREngine
from .post_process import generate_title, has_punctuation, restore_punctuation
from ..asr_llm_config import _load_llm_config as _load_llm_config_impl
from .audio_utils import (
    check_ffmpeg,
    cleanup_temp_dir,
    extract_audio,
    is_audio_file,
    is_video_file,
    load_audio_as_wav,
    split_audio_by_chunks,
    vad_split_audio,
)
from .cache import ConversionCache
from .models import (
    CHUNK_DURATION_S,
    OVERLAP_DURATION_S,
    SAMPLE_RATE,
    AsrSourceType,
    ConversionResult,
    SUPPORTED_LANGUAGES,
)

logger = logging.getLogger(__name__)


def _load_llm_config() -> tuple[Optional[str], str, str]:
    """
    从 EngramNote 配置获取 LLM API 配置（供标点恢复与标题生成用）。

    使用 EngramNote 的 config.py 统一配置体系，**不自行解析 .env 文件**。

    ## 拿不到配置时返回 `(None, "", "")`，不再"回退到环境变量"

    2026-10-19 修：原来这里有一个 `except` 分支读
    `os.environ.get("DEEPSEEK_API_KEY")` 等三个变量，但那是**永远拿不到值**的 ——
    pydantic-settings 读 `.env` 是读进 `Settings` 对象，**不会导出到进程环境**
    （实测：`os.environ` 里没有这三个名字）。所以那个分支的实际效果是
    "key 为 None + base_url 落到官方 `https://api.deepseek.com`"，
    而它还在日志里说"回退到环境变量"—— 一句无法兑现的话。

    危害没有想象中大（调用方 `_transcribe_with_options` 有 `and api_key` 守卫，
    key 为 None 时直接跳过标点恢复与标题生成），但它**假装能恢复**：
    下一个人看到那句日志会以为配好了。

    ⚠️ 现在**刻意不提供任何替代值**：给一个"官方 base_url + 空 key"的组合，
    将来某天有人补上 key 的来源，就会变成**用 OpenCode 的密钥打官方端点** ——
    这正是本项目 `backend/.env` 里那两块共用 `DEEPSEEK_API_KEY` 变量名
    最容易踩的坑（认准 `BASE_URL`，不要看变量名）。
    宁可不给，也不给一个可能配错的组合。

    空串而不是 `None` 给 base_url / model：调用方的类型标注是 `str`，
    而 `None` 会让 `_get_openai_client` 那层在**真去构造客户端时**才炸；
    空串同样不会通过 `and api_key` 那道守卫，但类型是对的。

    Returns:
        (api_key, base_url, model)。`api_key` 为 `None` 表示"本次没有可用的
        LLM"，调用方应跳过依赖 LLM 的步骤（标点恢复 / 标题生成），
        转写本身不受影响。
    """
    return _load_llm_config_impl()


def _validate_input(
    file_path: Path,
    language: Optional[str],
) -> Optional[ConversionResult]:
    if not file_path.exists():
        return ConversionResult(
            title="",
            source_path=str(file_path),
            error=f"文件不存在: {file_path}",
            success=False,
        )

    if not is_audio_file(file_path) and not is_video_file(file_path):
        return ConversionResult(
            title="",
            source_path=str(file_path),
            error=f"不支持的文件格式: {file_path.suffix}",
            success=False,
        )

    if is_video_file(file_path) and not check_ffmpeg():
        return ConversionResult(
            title="",
            source_path=str(file_path),
            error="ffmpeg 不可用，无法处理视频文件。请安装 ffmpeg 并确保其在 PATH 中。",
            success=False,
        )

    if language is not None and language not in SUPPORTED_LANGUAGES:
        return ConversionResult(
            title="",
            source_path=str(file_path),
            error=f"不支持的语言: {language}，支持的语言: {', '.join(SUPPORTED_LANGUAGES)}",
            success=False,
        )

    return None


def _get_audio_chunks(
    file_path: Path,
    audio_path: Path,
    chunk_duration_s: int,
    overlap_duration_s: int,
    vad_threshold: float,
) -> tuple[list, list, bool]:
    chunks, vad_segments = vad_split_audio(
        audio_path,
        sr=SAMPLE_RATE,
        chunk_duration_s=chunk_duration_s,
        overlap_duration_s=overlap_duration_s,
        vad_threshold=vad_threshold,
    )

    if vad_segments:
        return chunks, vad_segments, False

    logger.info("VAD 未检测到语音段，降级为固定时长切分")
    audio, audio_sr = load_audio_as_wav(audio_path, target_sr=SAMPLE_RATE)
    chunks = split_audio_by_chunks(
        audio,
        sr=SAMPLE_RATE,
        chunk_duration_s=chunk_duration_s,
        overlap_duration_s=overlap_duration_s,
    )
    return chunks, [], True


def _resolve_asr_locale(detected_lang: Optional[str], explicit: Optional[str] = None) -> Optional[str]:
    """决定这两段后处理提示词用哪种语言（D5 · 2026-11-22）

    ## 三级来源，优先级从高到低

    1. **显式传入**的 `convert(locale=...)`（调用方明确知道用户语言时）；
    2. **ASR 检测到的语言**（`Qwen3ASRModel` 的 `result.language`，如 `Chinese` / `English`）；
    3. `None` —— 交给 `prompts._resolve_locale` 走它自己的回落
       （`llm_context(locale=...)` → `core.i18n.DEFAULT_LOCALE`）。

    ## 为什么第 2 级要在这里做（而不是让 prompts 层猜）

    `prompts._resolve_locale` 只认**界面语言**（`zh-CN` / `en`），它不知道
    "这段音频是什么语言"。而这两段提示词的正确答案首先取决于**音频**：
    一段英文讲座的转写拿到中文标点指令，结果必然是中英混排
    （审计 P1-11 的第二个症状）。检测语言是 ASR 侧独有的信息，
    所以映射表放在这里、`prompts` 那边仍然只做规范化。

    ⚠️ 映射不出来（如 `Japanese`）时返回 `None` —— **不猜**。猜成 `en` 会让
    日语音频收到英文指令，那和改造前"一律中文"是同一类错误的镜像。
    """
    if explicit:
        return explicit
    if not detected_lang:
        return None
    # `Qwen3ASRModel` 返回的是语言**名**（首字母大写），不是 locale 码
    mapped = _ASR_LANGUAGE_TO_LOCALE.get(detected_lang.strip().lower())
    return mapped


#: ASR 检测语言名 → 提示词 locale。只登记**已经有提示词**的两种：
#: 其余语言回落 `None`（由 `prompts` 走默认中文），因为把中文提示词给日语
#: 与把英文提示词给日语一样糟 —— 后者只是看起来更"国际化"。
_ASR_LANGUAGE_TO_LOCALE: dict[str, str] = {
    "chinese": "zh-CN",
    "mandarin": "zh-CN",
    "english": "en",
}


async def _post_process(
    raw_text: str,
    file_path: Path,
    enable_punctuation: bool,
    enable_title_generation: bool,
    api_key: Optional[str],
    detected_lang: Optional[str] = None,
    locale: Optional[str] = None,
) -> tuple[str, str]:
    """标点恢复 + 标题生成（**都走 LLM 网关**，D5 · 2026-11-22）

    ## 与改造前的三点差别

    1. `restore_punctuation` / `generate_title` 现在在 `post_process.py`，
       走 `LLMService.chat(scene=...)` ⇒ 记账/配额/缓存/归因/版本报表全部拿到
       （此前是裸 `openai.OpenAI`，五项全盲）；
    2. 语言不再硬编码中文：按 `_resolve_asr_locale` 选，英文音频拿到英文指令；
    3. 变成 `async`（网关是异步的）⇒ `convert()` 也跟着变成 `async def`。

    ## 为什么仍然收 `api_key` 却不再传 `base_url` / `model`

    `api_key` 只用来回答一个**降级问题**：「这次转写有没有可用的 LLM？」
    没有就整段跳过（不花任何调用，也不产生一堆失败记账行）。
    而 base_url / model 现在是网关的属性 —— 传进来只会制造第二份配置来源
    （`converter._load_llm_config` 的注释里记过这个坑）。
    """
    resolved_locale = _resolve_asr_locale(detected_lang, locale)
    final_text = raw_text

    if enable_punctuation and api_key and not has_punctuation(raw_text):
        try:
            final_text = await restore_punctuation(raw_text, locale=resolved_locale)
        except Exception as e:
            logger.warning("标点恢复失败，使用原始文本: %s", e)
            final_text = raw_text

    title = file_path.stem
    if enable_title_generation and api_key:
        try:
            title = await generate_title(final_text, locale=resolved_locale)
        except Exception as e:
            logger.warning("标题生成失败，使用文件名: %s", e)

    return final_text, title


async def convert(
    file_path: str | Path,
    language: Optional[str] = None,
    use_cache: bool = True,
    enable_punctuation: bool = True,
    enable_title_generation: bool = True,
    vad_threshold: float = 0.5,
    chunk_duration_s: int = CHUNK_DURATION_S,
    overlap_duration_s: int = OVERLAP_DURATION_S,
    cache_dir: Optional[str | Path] = None,
    locale: Optional[str] = None,
) -> ConversionResult:
    """
    将音视频文件转换为结构化 Markdown 文本。

    完整流程：
    1. 依赖检查（ffmpeg）
    2. 缓存查询
    3. 音视频分离（视频文件）
    4. VAD 语音检测与分块（失败时降级为固定时长切分）
    5. 逐片 ASR 转录与拼接
    6. 标点恢复（可选，**走 LLM 网关**）
    7. 标题生成（可选，**走 LLM 网关**）
    8. 缓存写入

    ## 2026-11-22（D5）：这个函数变成了 `async`

    第 6/7 步现在走 `LLMService`（网关是异步的）⇒ 调用方必须 `await`。
    全仓唯一调用方是 `tasks/convert_tasks.py::_convert_document`（本身就是
    `async def`），所以这次改动只有一处接线。

    ## `locale` 是**界面/用户语言**，不是 `language`（ASR 识别语言）

    两个参数容易混，含义不同：

    - `language`（如 `"Chinese"`）传给 `Qwen3ASRModel.transcribe`，**约束识别**；
    - `locale`（如 `"en"` / `"zh-CN"`）决定第 6/7 步的**提示词语言**。
      不传时按 `detected_lang` 推断（见 `_resolve_asr_locale`），
      再不行交给 `prompts._resolve_locale` 的默认回落。

    Args:
        locale: 后处理提示词的语言；None = 按检测语言 / 上下文推断
    """
    file_path = Path(file_path)

    validation_error = _validate_input(file_path, language)
    if validation_error:
        return validation_error

    source_type = AsrSourceType.VIDEO if is_video_file(file_path) else AsrSourceType.AUDIO

    cache = ConversionCache(cache_dir=cache_dir) if use_cache else None
    if cache:
        cached = cache.get(file_path)
        if cached is not None:
            return cached

    temp_wav_path: Optional[Path] = None
    audio_path: Path = file_path

    try:
        if is_video_file(file_path):
            temp_wav_path = extract_audio(file_path)
            audio_path = temp_wav_path

        chunks, vad_segments, used_fallback = _get_audio_chunks(
            file_path,
            audio_path,
            chunk_duration_s,
            overlap_duration_s,
            vad_threshold,
        )

        if not chunks:
            return ConversionResult(
                title="",
                source_type=source_type,
                source_path=str(file_path),
                error="未检测到语音内容",
                success=False,
            )

        engine = ASREngine.get_instance()
        # ⚠️ 转写是**同步阻塞**的本地推理（CPU 上几分钟）。这里保持原样不动：
        # 把它线程化属于另一个问题（阻塞事件循环），D5 的范围只有"后处理走网关"。
        raw_text, detected_lang = engine.transcribe_chunks(
            chunks,
            language=language,
        )

        if not raw_text.strip():
            return ConversionResult(
                title="",
                source_type=source_type,
                source_path=str(file_path),
                error="转录结果为空",
                success=False,
            )

        # 只需要 api_key 来回答"这次有没有可用的 LLM"（没有就整段跳过）。
        # base_url / model 不再需要 —— 它们是网关的属性，传进来只会制造第二份配置来源。
        api_key, _base_url, _llm_model = _load_llm_config()

        final_text, title = await _post_process(
            raw_text,
            file_path,
            enable_punctuation,
            enable_title_generation,
            api_key,
            detected_lang=detected_lang,
            locale=locale,
        )

        markdown_content = _format_markdown(title, final_text, source_type, detected_lang)

        metadata = {
            "detected_language": detected_lang,
            "vad_segments": [{"start_ms": s.start_ms, "end_ms": s.end_ms} for s in vad_segments],
            "chunk_count": len(chunks),
            "chunk_duration_s": chunk_duration_s,
            "overlap_duration_s": overlap_duration_s,
            "transcribed_at": datetime.now().isoformat(),
            "punctuation_restored": enable_punctuation and not has_punctuation(raw_text),
            "title_generated": enable_title_generation and bool(api_key),
            # D5：把"后处理用的是哪种语言"记进 metadata。
            # 不记的话，用户反馈"英文音频的标点很奇怪"时无从判断是检测错了语言
            # 还是提示词选错了 —— 而这两件事的修法完全不同。
            "post_process_locale": _resolve_asr_locale(detected_lang, locale),
            "used_vad_fallback": used_fallback,
        }

        result = ConversionResult(
            title=title,
            markdown_content=markdown_content,
            source_type=source_type,
            source_path=str(file_path),
            metadata=metadata,
        )

        if cache:
            cache.put(file_path, result)

        return result

    except Exception as e:
        logger.error("转换失败: %s", e, exc_info=True)
        return ConversionResult(
            title="",
            source_type=source_type,
            source_path=str(file_path),
            error=f"转换失败: {str(e)}",
            success=False,
        )

    finally:
        if temp_wav_path is not None:
            cleanup_temp_dir(temp_wav_path.parent)


def _format_markdown(
    title: str,
    content: str,
    source_type: AsrSourceType,
    language: str,
) -> str:
    lines = [f"# {title}", ""]
    lines.append(f"> 来源类型: {source_type.value} | 语言: {language}")
    lines.append("")
    lines.append("---")
    lines.append("")

    paragraphs = content.split("\n")
    for para in paragraphs:
        para = para.strip()
        if para:
            lines.append(para)
            lines.append("")

    return "\n".join(lines)
