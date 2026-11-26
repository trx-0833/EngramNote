from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import List, Optional

import numpy as np
import torch
from qwen_asr import Qwen3ASRModel

from .models import SAMPLE_RATE
from .post_process import has_punctuation  # noqa: F401  re-export：历史调用方从这里取

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 2026-11-22（D5）：本文件**不再**有任何直接调 LLM SDK 的代码
# ---------------------------------------------------------------------------
#
# 搬走了两样东西（去向都是明确的，别再搬回来）：
#
# 1. **两段提示词**（原 `PUNCTUATION_PROMPT` / `TITLE_GENERATION_PROMPT`）→
#    `app/services/llm/prompts.py` 的 `ASR_PUNCTUATION_SYSTEM_PROMPT` /
#    `ASR_TITLE_SYSTEM_PROMPT`（+ 英文版），并登记进 `PROMPT_VERSIONS`。
# 2. **两个调用函数**（原 `restore_punctuation` / `generate_title`）→
#    `app/services/asr/post_process.py`，改走 `LLMService.chat(scene=...)`。
#
# 为什么必须搬：原来这里是全仓**唯一**绕过网关的 LLM 投递点
# （`from openai import OpenAI` + `client.chat.completions.create`）⇒ 记账、配额、
# 缓存、按 scene 归因、版本报表**五项全都看不见它**（审计 §3.2 P1-11）。
# `tests/test_llm_gateway.py::TestSingleEntryPoint` 从 D5 起不再给它豁免 ——
# 本文件重新出现 `from openai import` / `chat.completions.create` 会当场变红。
#
# ⚠️ 转写（`Qwen3ASRModel`）留在这里：它是**本地**模型推理，不出网、不计 token、
# 不花钱，因此不属于"对模型说了什么"，也不该进账本。


def _get_model_path() -> str:
    """获取 ASR 模型路径，优先从 EngramNote 配置读取。"""
    try:
        from ...config import get_settings

        settings = get_settings()
        if settings.asr_model_path:
            return settings.asr_model_path
    except Exception:
        pass
    return os.environ.get(
        "ASR_MODEL_PATH",
        os.path.expanduser("~/.cache/modelscope/hub/models/Qwen/Qwen3-ASR-0___6B"),
    )


class ASREngine:
    """
    Qwen3-ASR 引擎，采用单例模式加载模型。

    使用方式:
        engine = ASREngine.get_instance()
        result = engine.transcribe(audio_path)

    语言参数说明:
        - language=None: 自动检测语言（默认）
        - language="Chinese": 强制中文识别，提高中文准确率
        - language="English": 强制英文识别，提高英文准确率
        - 其他支持的语言见 SUPPORTED_LANGUAGES 列表
    """

    _instance: Optional[ASREngine] = None
    _lock = threading.Lock()
    _model: Optional[Qwen3ASRModel] = None

    def __init__(self):
        raise RuntimeError("请使用 ASREngine.get_instance() 获取单例实例")

    @classmethod
    def get_instance(cls) -> ASREngine:
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    instance = object.__new__(cls)
                    instance._model = None
                    instance._model_lock = threading.Lock()
                    cls._instance = instance
        return cls._instance

    @classmethod
    def reset_instance(cls):
        with cls._lock:
            if cls._instance is not None:
                cls._instance._model = None
                cls._instance = None

    def _load_model(self) -> Qwen3ASRModel:
        if self._model is None:
            with self._model_lock:
                if self._model is None:
                    model_path = _get_model_path()
                    logger.info("正在加载 Qwen3-ASR-0.6B 模型（CPU 模式，首次加载较慢）...")
                    logger.warning("使用 CPU 推理，速度较慢。如有 GPU 可修改 device_map 参数。")
                    self._model = Qwen3ASRModel.from_pretrained(
                        model_path,
                        dtype=torch.float32,
                        device_map="cpu",
                        max_inference_batch_size=1,
                        max_new_tokens=512,
                    )
                    logger.info("模型加载完成！")
        return self._model

    def transcribe_file(
        self,
        audio_path: str | Path,
        language: Optional[str] = None,
    ) -> tuple[str, str]:
        model = self._load_model()
        results = model.transcribe(audio=[str(audio_path)], language=language)
        result = results[0]
        return result.text, result.language

    def transcribe_array(
        self,
        audio: np.ndarray,
        sr: int = SAMPLE_RATE,
        language: Optional[str] = None,
    ) -> tuple[str, str]:
        model = self._load_model()
        results = model.transcribe(audio=[(audio, sr)], language=language)
        result = results[0]
        return result.text, result.language

    def transcribe_chunks(
        self,
        chunks: List[tuple],
        language: Optional[str] = None,
    ) -> tuple[str, str]:
        if not chunks:
            return "", ""
        if len(chunks) == 1:
            audio, _, _ = chunks[0]
            return self.transcribe_array(audio, language=language)

        all_texts: List[str] = []
        detected_lang = ""

        for chunk_audio, _, _ in chunks:
            if chunk_audio is None or len(chunk_audio) == 0:
                continue  # 跳过空片段
            text, lang = self.transcribe_array(chunk_audio, language=language)
            if not detected_lang and lang:
                detected_lang = lang
            if text.strip():
                all_texts.append(text.strip())

        full_text = _merge_overlapping_texts(all_texts)
        return full_text, detected_lang


def _merge_overlapping_texts(texts: List[str]) -> str:
    if not texts:
        return ""
    if len(texts) == 1:
        return texts[0]

    merged = texts[0]
    for i in range(1, len(texts)):
        overlap = _find_overlap(merged, texts[i])
        if overlap:
            overlap_len = len(overlap)
            merged = merged + texts[i][overlap_len:]
        else:
            merged = merged + texts[i]

    return merged


def _find_overlap(text_a: str, text_b: str, min_len: int = 4) -> str:
    """二分搜索查找最长公共子串，O(n log n)。"""
    max_search = min(len(text_a), len(text_b), 200)
    if max_search < min_len:
        return ""

    best = ""
    lo, hi = min_len, max_search
    while lo <= hi:
        mid = (lo + hi) // 2
        if text_a[-mid:] == text_b[:mid]:
            best = text_a[-mid:]
            lo = mid + 1
        else:
            hi = mid - 1
    return best


# 2026-11-22（D5）：`restore_punctuation` / `generate_title` / `has_punctuation`
# 已搬到 `post_process.py`（前者改走网关，后两者原样保留）。
# 这里**刻意不留兼容别名**：留一个 `from .post_process import restore_punctuation`
# 会让"还有人在用旧入口"看起来成立，而唯一的调用方（`converter.py`）已经改完。
# `has_punctuation` 例外 —— 它被本文件的历史使用者（测试/脚本）从 `asr_engine` 取，
# 且是纯函数，所以文件顶部 re-export 了它。
