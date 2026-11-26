"""record 用例：**真调模型**重录基线（默认 skip，因为花钱）

## 为什么这些用例默认不跑

一次全量 record 是 60–120 次模型调用（审计 §6.5 D2 的估算），而本文件每次运行会
真花钱。所以：`@pytest.mark.eval_record` + `skipif(not record_enabled())`，
两种打开方式等价（见 `record_mode.py`）：

```powershell
$env:LLM_CACHE_ENABLED = "false"     # 硬要求：不关缓存 = 这次 record 不可信
$env:ENGRAMNOTE_EVAL_RECORD = "1"
python -m pytest tests/prompteval -q
```

## 这里锁住的三件事

1. **关缓存是前置条件**：没关 ⇒ `CacheDisciplineError`，不允许静默跑；
2. **录完要对账**：窗口里不得有"没真跑"的行（`cached=1` **或** `prompt_tokens=0`；
   A4 之后命中行**保留原 scene**，不再写 `scene='cache_hit'`），且至少有一行
   `prompt_tokens > 0`；
3. **录完立刻能被 replay**：写盘 → 读回 → 回放断言全绿（这条是"record 与 replay
   走同一段场景代码"的直接验证）。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from . import gateways
from .record_mode import skip_reason
from .record_mode import record_enabled as _record_enabled

EVALSETS_DIR = Path(__file__).resolve().parents[1] / "evalsets"

pytestmark = [
    pytest.mark.eval_record,
    pytest.mark.skipif(not _record_enabled(), reason=skip_reason()),
]

#: 每个场景只录一条（控制花费）；要全量重录请用 CLI 的 `--record --cases ...`
RECORD_SAMPLE_CASES = (
    "und-dcsys-fault",
    "quiz-v1-dcsys-fault",
    "rag-v2-answer-with-citations",
)


def _preflight() -> None:
    """record 前的硬检查：缓存必须关**

    直接复用生产用的断言，不在测试里另写一份判断（否则会是两套规则）。
    """
    gateways.assert_cache_disabled()


def test_cache_discipline_is_a_hard_error_not_a_warning():
    """缓存开着时 `assert_cache_disabled()` 必须抛异常（不是 warning）"""
    from app.config import get_settings

    if getattr(get_settings(), "llm_cache_enabled", True):
        with pytest.raises(gateways.CacheDisciplineError):
            gateways.assert_cache_disabled()
    else:
        gateways.assert_cache_disabled()


@pytest.mark.asyncio
async def test_record_sample_cases_and_reconcile():
    """真调模型录 3 条（每场景一条）→ 对账 → 立刻回放，必须全绿"""
    _preflight()

    from .runner import run_case
    from .samples import load_samples
    from .schema import RecordedResponse, load_cases

    cases = load_cases(EVALSETS_DIR)
    samples = load_samples(EVALSETS_DIR)
    started = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

    from app.services.llm_service import LLMService

    from .promptsources import prompt_digest_for
    from .runner import _execute

    service = LLMService()
    gateways.assert_cache_disabled(service)  # 构造后**再查一次**（两侧开关都查）
    recorder = gateways.RecordGateway(service.gateway)
    service.gateway = recorder

    recorded_map = {}
    for case_id in RECORD_SAMPLE_CASES:
        case = cases[case_id]
        raw, facts = await _execute(case, samples, recorder)
        call = recorder.calls[-1] if recorder.calls else {}
        recorded = RecordedResponse(
            case_id=case.id,
            scene=case.scene,
            provenance=f"llm:{recorder.provider}/{recorder.model}",
            recorded_at=datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            provider=recorder.provider,
            model=recorder.model,
            content=raw,
            finish_reason=str(call.get("finish_reason") or ""),
            usage=dict(call.get("usage") or {}),
            latency_ms=call.get("elapsed_ms"),
            messages_digest=prompt_digest_for(case, samples) or "",
            extra={"source_count": int(facts.get("source_count") or 0)},
        )
        gateways.write_recorded(case, recorded)
        recorded_map[case.id] = recorded

    reconciliation = gateways.reconcile_ledger(started)
    assert reconciliation.trusted, reconciliation.explain()
    assert reconciliation.checked >= len(RECORD_SAMPLE_CASES)

    # 录完立刻回放：证明"录的那次"和"放的那次"走的是同一段场景代码
    with gateways.network_blackhole():
        for case_id, recorded in recorded_map.items():
            outcome = await run_case(cases[case_id], samples, recorded, stage="replay")
            assert outcome.passed, outcome.summary_line()


@pytest.mark.asyncio
async def test_record_without_disabled_cache_is_rejected():
    """缓存开着就调 record ⇒ 必须**在发请求之前**报错（不是跑完再发现）"""
    _preflight()
