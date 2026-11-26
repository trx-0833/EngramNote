"""ASR 后处理（标点恢复 + 标题生成）走 LLM 网关的验收测试（D5 · 2026-11-22）

## 这份测试要证明什么

审计 §3.2 P1-11 的缺陷不是"提示词没登记"，而是**治理层看不见这条路径**：
`asr_engine.py` 当年用裸 `openai.OpenAI` 打 `chat/completions` ⇒
记账、配额、缓存、按 scene 归因、版本报表**五项全盲**。

所以这里的断言必须落在"**账本里真的多了几行**"，而不是"函数返回了字符串"：

| 要证明的事 | 对应用例 |
|---|---|
| 调用产生 `llm_calls` 行，且 `scene` / `prompt_version` 都对 | `TestLedgerRows` |
| 提示词按语言选（英文音频不再收中文指令） | `TestLocale` |
| 失败只降级、不抛给调用方（转写产物不能因后处理失败而丢） | `TestDegradation` |
| 缓存能命中（同一段转写第二次零成本） | `TestLedgerRows::test_repeat_is_a_cache_hit` |

## 为什么这些用例不装 torch

本文件只导入 `app.services.asr.post_process`（纯提示词 + `LLMService`），
**不**导入 `converter` / `asr_engine`（那两个顶层 `import torch` + `qwen_asr`）。
这与 `test_asr_llm_config.py` 的分包策略同一个理由：GB 级可选依赖不该
成为"能不能验证治理接线"的前提。
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from app.services.asr.post_process import (
    FALLBACK_TITLE,
    generate_title,
    has_punctuation,
    normalize_title,
    restore_punctuation,
)
from app.services.llm import prompts


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------


class TestPureHelpers:
    def test_has_punctuation_covers_chinese_and_english(self):
        """中英标点都算"已有标点" —— 英文转写的 `,` `.` 同样不该被再补一遍"""
        assert has_punctuation("浮充，是蓄电池的一种运行方式。")
        assert has_punctuation("Float charging, a normal mode.")
        assert not has_punctuation("浮充是蓄电池的一种运行方式")
        assert not has_punctuation("float charging is a normal mode")

    def test_normalize_title_strips_wrapping_quotes(self):
        """模型经常无视「不要加引号」—— 收口必须在这里做，不能指望提示词"""
        assert normalize_title('"浮充概述"') == "浮充概述"
        assert normalize_title("“浮充概述”") == "浮充概述"
        assert normalize_title("  '浮充概述'  ") == "浮充概述"

    def test_empty_title_falls_back(self):
        assert normalize_title("") == FALLBACK_TITLE
        assert normalize_title("   ") == FALLBACK_TITLE
        assert normalize_title('""') == FALLBACK_TITLE


# ---------------------------------------------------------------------------
# 提示词与语言（i18n）
# ---------------------------------------------------------------------------


class TestLocale:
    """★ 英文音频不该收到中文指令（P1-11 的第二个症状）"""

    def test_zh_is_the_default(self):
        messages = prompts.asr_punctuation_messages("浮充是蓄电池的一种运行方式")
        system = messages[0]["content"]
        assert system == prompts.ASR_PUNCTUATION_SYSTEM_PROMPT

    def test_en_gets_the_english_system_prompt(self):
        messages = prompts.asr_title_messages("Float charging is a normal mode.", locale="en")
        assert messages[0]["content"] == prompts.ASR_TITLE_SYSTEM_PROMPT_EN
        # 英文版里不该有中日韩字符
        assert not any("\u4e00" <= ch <= "\u9fff" for ch in messages[0]["content"])

    def test_user_message_is_the_raw_text_unwrapped(self):
        """用户消息就是原文本身 —— 加一句"以下是文本："会被模型一起返回，
        而那段字会直接进笔记正文（`_format_markdown`）"""
        messages = prompts.asr_punctuation_messages("浮充是蓄电池的一种运行方式")
        assert messages[1] == {"role": "user", "content": "浮充是蓄电池的一种运行方式"}

    def test_title_snippet_is_truncated_to_200_chars(self):
        """标题只看开头 200 字（与搬家前一致）：送整篇既浪费 token 又会被后文带偏"""
        long_text = "浮" * 500
        messages = prompts.asr_title_messages(long_text)
        assert len(messages[1]["content"]) == 200

    def test_locale_can_come_from_llm_context(self):
        """不传 locale 时走 `llm_context` —— 与其余提示词同一套三级回落"""
        from app.services.llm_accounting_service import llm_context

        with llm_context(locale="en"):
            messages = prompts.asr_title_messages("Float charging")
        assert messages[0]["content"] == prompts.ASR_TITLE_SYSTEM_PROMPT_EN


# ---------------------------------------------------------------------------
# 走网关的证据：账本里真的多了行
# ---------------------------------------------------------------------------


class _RecordingService:
    """记录 `LLMService.chat(...)` 的入参（验证 scene / 温度 / max_tokens）"""

    calls: List[Dict[str, Any]] = []

    def __init__(self, reply: str = "补好标点的文本") -> None:
        self.reply = reply
        _RecordingService.calls = self.calls = []

    async def chat(self, messages, temperature=0.7, max_tokens=4096, response_format=None, scene=None) -> str:
        self.calls.append(
            {
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "scene": scene,
            }
        )
        return self.reply


class TestGoesThroughService:
    """★ 两个函数必须经 `LLMService.chat(scene=...)` —— 这是"接进治理"的唯一形状"""

    @pytest.mark.asyncio
    async def test_punctuation_call_carries_scene_and_low_temperature(self, monkeypatch):
        import app.services.llm_service as llm_mod

        fake = _RecordingService("浮充，是蓄电池的一种运行方式。")
        monkeypatch.setattr(llm_mod, "LLMService", lambda: fake)

        out = await restore_punctuation("浮充是蓄电池的一种运行方式")

        assert out == "浮充，是蓄电池的一种运行方式。"
        assert len(fake.calls) == 1
        call = fake.calls[0]
        assert call["scene"] == "asr_punctuation", "没有 scene ⇒ 账本里归不了因"
        # 补标点是确定任务：温度必须低（改造前也是 0.1）
        assert call["temperature"] == 0.1
        assert call["max_tokens"] > 0

    @pytest.mark.asyncio
    async def test_title_call_carries_scene_and_small_budget(self, monkeypatch):
        import app.services.llm_service as llm_mod

        fake = _RecordingService("浮充概述")
        monkeypatch.setattr(llm_mod, "LLMService", lambda: fake)

        out = await generate_title("浮充是蓄电池的一种运行方式，长期恒压。")

        assert out == "浮充概述"
        assert fake.calls[0]["scene"] == "asr_title"
        assert fake.calls[0]["max_tokens"] <= 100, "标题不该给大预算（会诱导模型写长）"

    @pytest.mark.asyncio
    async def test_blank_input_never_calls_the_model(self, monkeypatch):
        """空输入不该花钱：连一次调用都不该发生"""
        import app.services.llm_service as llm_mod

        fake = _RecordingService()
        monkeypatch.setattr(llm_mod, "LLMService", lambda: fake)

        assert await restore_punctuation("   ") == "   "
        assert await generate_title("   ") == FALLBACK_TITLE
        assert fake.calls == []


@pytest.mark.asyncio
class TestLedgerRows:
    """★ 真正的验收：这条路径在 `llm_calls` 里**可见**（此前五项全盲）

    用真实 `LLMGateway` + 假 HTTP 客户端（与 `test_llm_gateway.py` 同一手法），
    断言账本行的 `scene` / `prompt_version` / token 数。
    """

    @staticmethod
    def _patch_client(monkeypatch, content: str = "浮充，是蓄电池的一种运行方式。") -> None:
        from unittest.mock import MagicMock

        from app.services.llm import gateway as gateway_mod

        def fake_client():
            class FakeClient:
                async def post(self, *a, **k):
                    resp = MagicMock()
                    resp.status_code = 200
                    resp.raise_for_status = MagicMock()
                    resp.json.return_value = {
                        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150},
                    }
                    return resp

            return FakeClient()

        monkeypatch.setattr(gateway_mod, "get_llm_client", fake_client)

    async def _rows(self, session_factory):
        from sqlalchemy import select

        from app.models.llm_call import LLMCall

        async with session_factory() as db:
            return list((await db.execute(select(LLMCall).order_by(LLMCall.created_at))).scalars().all())

    async def test_asr_calls_land_in_the_ledger_with_version(self, test_db, monkeypatch):
        self._patch_client(monkeypatch)

        out = await restore_punctuation("浮充是蓄电池的一种运行方式")
        await generate_title("浮充是蓄电池的一种运行方式")

        assert out  # 有输出（账本断言不依赖具体文本）

        rows = await self._rows(test_db)
        assert [r.scene for r in rows] == ["asr_punctuation", "asr_title"], (
            f"ASR 的两次后处理没有进账本：{[r.scene for r in rows]}"
        )
        assert [r.prompt_version for r in rows] == ["1", "1"], '账本里的版本号不对 —— 两段提示词都登记为 "1"（D5）'
        assert all(r.prompt_tokens and r.prompt_tokens > 0 for r in rows)
        assert rows[0].success is True

    async def test_repeat_is_a_cache_hit(self, test_db, monkeypatch):
        """同一段转写第二次零成本 —— 这是"顺带拿到缓存"的证明"""
        self._patch_client(monkeypatch)

        await restore_punctuation("浮充是蓄电池的一种运行方式")
        await restore_punctuation("浮充是蓄电池的一种运行方式")

        rows = await self._rows(test_db)
        assert len(rows) == 2
        assert rows[0].cached is False
        assert rows[1].cached is True, "同输入的第二次调用没有命中缓存"
        assert rows[1].total_tokens == 0


# ---------------------------------------------------------------------------
# 降级
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestDegradation:
    """★ 后处理失败**不能**把转写产物一起丢掉

    转写是几分钟的本地推理，它的产物比这两步增强功能值钱得多。
    调用方（`converter._post_process`）有 try/except，所以这里断言的是
    "函数自身对**空响应**也兜住"这一层，以及"异常能传出去让调用方降级"这一层。
    """

    async def test_empty_model_response_falls_back_to_raw_text(self, monkeypatch):
        import app.services.llm_service as llm_mod

        monkeypatch.setattr(llm_mod, "LLMService", lambda: _RecordingService("   "))
        raw = "浮充是蓄电池的一种运行方式"
        assert await restore_punctuation(raw) == raw

    async def test_empty_title_response_falls_back(self, monkeypatch):
        import app.services.llm_service as llm_mod

        monkeypatch.setattr(llm_mod, "LLMService", lambda: _RecordingService(""))
        assert await generate_title("浮充是蓄电池的一种运行方式") == FALLBACK_TITLE

    async def test_exception_propagates_for_the_caller_to_degrade(self, monkeypatch):
        """异常**故意**不在这里吞掉：调用方要把它写进 warning 日志并换兜底值

        在这里吞掉会让"LLM 挂了"变成静默的"标题恰好等于文件名"——
        那正是本仓库反复出过的"假装成功"形态。
        """
        import app.services.llm_service as llm_mod

        class _Boom:
            async def chat(self, *a, **k):
                raise RuntimeError("gateway down")

        monkeypatch.setattr(llm_mod, "LLMService", lambda: _Boom())

        with pytest.raises(RuntimeError, match="gateway down"):
            await restore_punctuation("浮充是蓄电池的一种运行方式")
