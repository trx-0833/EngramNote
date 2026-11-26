# -*- coding: utf-8 -*-
"""ASR 后处理：标点恢复 + 标题生成（**走 LLM 网关**，D5 · 2026-11-22）

## 这个模块解决什么（审计 §3.2 P1-11 / `_agenttmp/ai-audit/01b-rebuttal.md` §B）

改造前，这两步在 `asr_engine.py` 里用**裸 `openai.OpenAI` 客户端**直接打
`chat/completions`。后果不是"没登记提示词"这么轻，而是**整个治理层看不见它**：

| 能力 | 改造前 | 现在 |
|---|---|---|
| 记账（`llm_calls` 行） | ❌ 一行都没有 | ✅ 每次调用一行（含 usage / 耗时 / 成功失败） |
| 配额（日 token / 金额） | ❌ 绕过 | ✅ 网关统一检查（超限时降级，不阻断转写） |
| 缓存（`llm_cache`） | ❌ 无 | ✅ 同一段转写重复后处理零成本 |
| 归因（`scene`） | ❌ 无 | ✅ `asr_punctuation` / `asr_title` |
| 版本报表（`prompt_version`） | ❌ 无 | ✅ 两段提示词已登记 `"1"` |

外加 i18n：两段提示词原来是**中文硬编码**（英文音频也收到中文指令），
现在中英各一版，按 `prompts._resolve_locale` 的三级回落选。

## 为什么单独一个模块（而不是留在 `asr_engine.py`）

`asr_engine.py` 顶层 `import torch` + `from qwen_asr import Qwen3ASRModel` ——
GB 级可选依赖，测试子集刻意不装（`test_asr_llm_config.py` 的注释解释过同一件事）。
把纯提示词/HTTP 逻辑放在这里，测试就能**不装 torch** 地验证"这两步真的走了网关"。
`asr_engine.py` 现在只留转写（本地模型推理），一个 SDK 直连的符号都没有。

## 与"ASR 的模型不同"这件事的关系：不冲突

`qwen-asr` 是**转写**那一步的本地模型：不出网、不计 token、不花一分钱 ⇒
它不需要（也不该）进账本，本模块**不碰**它。而这两段后处理从第一天起打的就是
**配置里的那个 chat 模型**（`config.get_llm_config()`，与
`LLMGateway.from_settings()` 同一个来源）⇒ 走网关是**精确接管**，
不是"接口形状不兼容时只好接记账"的权宜之计。
（选择依据与备选方案见 `_agenttmp/ai-audit/IMPL-FINDINGS.md` 的 D5 条目。）

## 失败一律降级，绝不阻断转写

转写本身是几分钟的本地推理，它的产物不该因为一次后处理失败而丢掉：
标点恢复失败 ⇒ 用原始文本；标题生成失败 ⇒ 用文件名。两者都只 `warning`。
"""

from __future__ import annotations

import logging
import re
from typing import Optional

from ..llm.prompts import asr_punctuation_messages, asr_title_messages

logger = logging.getLogger(__name__)

#: 标点恢复的输出上限（token）
#:
#: ⚠️ 这里**可以**用 4096 而其它 LLM 场景不行（`tests/test_fixes.py::test_max_tokens_no_4096`
#: 刻意跳过 `services/asr/`）：那条禁令的前提是"输出要被 `json.loads` 解析，
#: 截断必然导致解析失败"。本场景的输出是**纯文本**，截断的后果是尾部少几个字，
#: 不是整段报废。而把上限调小反而会**稳定截断长转写**（输出长度 ≈ 输入长度）。
ASR_PUNCTUATION_MAX_TOKENS = 4096

#: 标题的输出上限（token）。标题本身就短（提示词要求 ≤20 字/字符），50 足够。
ASR_TITLE_MAX_TOKENS = 50

#: 从标题里剥掉的包裹符号（模型经常无视"不要加引号"）
_TITLE_QUOTES_RE = re.compile(r'^["“”\']+|["“”\']+$')

#: 标点判定（沿用搬家前的实现，**刻意不改**：改了会改变"要不要恢复标点"的触发面）
_PUNCTUATION_RE = re.compile(r"[。，！？；：、,.!?]")

#: 兜底标题（转写为空、或模型返回空）
FALLBACK_TITLE = "未命名"


def has_punctuation(text: str) -> bool:
    """这段文本是否已经有标点

    只有"没有标点"时才值得花一次调用去恢复（`_post_process` 的守卫）。
    判据是中英标点的并集：英文音频的转写常带 `,` `.`，那同样算"已有标点"。
    """
    return bool(_PUNCTUATION_RE.search(text))


def normalize_title(raw: str) -> str:
    """把模型返回的标题收成可入库的形状（剥引号、去空白、空则兜底）"""
    title = _TITLE_QUOTES_RE.sub("", (raw or "").strip()).strip()
    return title or FALLBACK_TITLE


async def restore_punctuation(raw_text: str, locale: Optional[str] = None) -> str:
    """给没有标点的转写补标点（走网关：记账/配额/缓存/归因/版本全拿到）

    Args:
        raw_text: 原始转写文本
        locale: 语言（`zh-CN` / `en`）；None 时按上下文 → `DEFAULT_LOCALE` 回落

    Returns:
        加了标点的文本。**失败时返回原文**（调用方不需要再兜一层）。
    """
    if not raw_text.strip():
        return raw_text

    # 延迟导入：`llm_service` 会拉进网关/配置/httpx 一整串，
    # 而本模块在 ASR 包被导入时就会加载（转写本身可能根本用不到 LLM）。
    from ..llm_service import LLMService

    messages = asr_punctuation_messages(raw_text, locale=locale)
    content = await LLMService().chat(
        messages,
        temperature=0.1,  # 补标点是确定任务，不要创意
        max_tokens=ASR_PUNCTUATION_MAX_TOKENS,
        scene="asr_punctuation",
    )
    text = (content or "").strip()
    # 模型偶尔会返回空串或只回一句"抱歉" —— 那还不如用原文
    return text or raw_text


async def generate_title(transcribed_text: str, locale: Optional[str] = None) -> str:
    """按转写内容生成笔记标题（走网关）

    Returns:
        标题文本；失败时返回 `FALLBACK_TITLE`（调用方随后会退回文件名）。
    """
    snippet = (transcribed_text or "")[:200]
    if not snippet.strip():
        return FALLBACK_TITLE

    from ..llm_service import LLMService

    messages = asr_title_messages(transcribed_text, locale=locale)
    content = await LLMService().chat(
        messages,
        temperature=0.3,  # 标题可以略有变化，但不要发散
        max_tokens=ASR_TITLE_MAX_TOKENS,
        scene="asr_title",
    )
    return normalize_title(content)


__all__ = [
    "ASR_PUNCTUATION_MAX_TOKENS",
    "ASR_TITLE_MAX_TOKENS",
    "FALLBACK_TITLE",
    "generate_title",
    "has_punctuation",
    "normalize_title",
    "restore_punctuation",
]
