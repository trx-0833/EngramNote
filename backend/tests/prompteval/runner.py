"""场景执行器：走**生产路径**跑一遍，再用生产解析器取结构，最后跑断言

## 为什么 replay 也要走生产路径

如果用"读 JSON → 断言字段"的直通写法，那么"提示词/解析器变了"这件事就测不到：
测试会一直对着一份历史文本断言，与现在的代码无关。这里让 replay 也经过
`LLMService.create_understanding_session()` / `_parse_understanding_response()`
这些**生产函数**，只把最底层的 `gateway` 换成 `ReplayGateway` ——
和 `tests/test_prompt_golden.py` 的做法同源，但断言的是输出**结构**而不是字节摘要。

## record 与 replay 共用同一段场景代码

`_execute()` 是唯一的场景实现：record 时 gateway 是真网关，replay 时是回放网关。
两边走同一条路径，才能保证"录的那次"和"放的那次"问的是同一个问题。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from . import checks as checks_mod
from .checks import CheckContext, CheckResult
from .schema import EvalCase, RecordedResponse


@dataclass
class CaseOutcome:
    """一条用例的执行结果"""

    case: EvalCase
    stage: str
    text: str = ""
    results: List[CheckResult] = field(default_factory=list)
    facts: Dict[str, Any] = field(default_factory=dict)
    digest: Optional[str] = None
    error: str = ""

    @property
    def gate_failures(self) -> List[CheckResult]:
        return [r for r in self.results if r.gated and r.status == checks_mod.FAIL]

    @property
    def advisory_failures(self) -> List[CheckResult]:
        return [r for r in self.results if not r.gated and r.status == checks_mod.FAIL]

    @property
    def passed(self) -> bool:
        return not self.error and not self.gate_failures

    def summary_line(self) -> str:
        if self.error:
            return f"❌ {self.case.id}: 执行失败 — {self.error}"
        gated = len([r for r in self.results if r.gated])
        adv = len([r for r in self.results if not r.gated])
        mark = "✅" if self.passed else "❌"
        return (
            f"{mark} {self.case.id} [{self.case.scene}] "
            f"gate {gated - len(self.gate_failures)}/{gated} · advisory {adv - len(self.advisory_failures)}/{adv}"
        )


# ---------------------------------------------------------------------------
# 场景 → 生产代码路径
# ---------------------------------------------------------------------------


async def _execute(case: EvalCase, samples, gateway) -> Tuple[str, Dict[str, Any]]:
    """跑一遍场景，返回 (模型原始响应, facts)

    facts 里带断言需要的事实：`card_count` / `source_count` / `chapter_by_title`。
    """
    from app.services.llm_service import LLMService

    service = LLMService(gateway=gateway)
    inputs = case.inputs

    if case.scene == "understanding_session":
        from .promptsources import understanding_user_content

        chapters = samples.chapters(inputs["note"], inputs["chapters"])
        session = service.create_understanding_session()
        raw = await session.ask(understanding_user_content(chapters))
        return raw, {
            "chapter_by_title": {c["short_title"]: c["text"] for c in chapters},
            "chapters": chapters,
        }

    if case.scene == "question_session":
        from .promptsources import question_user_content

        cards = samples.cards_for(inputs)
        session = service.create_question_session(
            question_types=inputs.get("question_types"),
            difficulty_mix=inputs.get("difficulty_mix"),
            prompt_version=inputs.get("version"),
        )
        raw = await session.ask(question_user_content(cards))
        return raw, {"card_count": len(cards), "cards": cards}

    if case.scene == "rag_answer":
        from .promptsources import _numbered_context

        context = _numbered_context(samples, inputs["context_snippets"])
        raw = await service.rag_answer(inputs["question"], context)
        return raw, {"source_count": len(inputs["context_snippets"])}

    if case.scene == "rag_answer_stream":
        from .promptsources import build_prompt

        bundle = build_prompt(case, samples)
        if bundle.unavailable:
            # 流式：`qa_stream.py` 的 system 是 endpoint 内联，抽取失败时**不猜**。
            # 此时 replay 仍可用（断言只依赖落盘全文），但记录一条事实说明原因。
            return gateway.recorded.content, {
                "source_count": int(gateway.recorded.extra.get("source_count") or 0),
                "prompt_unavailable": bundle.unavailable,
            }
        chunks: List[str] = []
        async for chunk in service.chat_stream(bundle.messages, scene="rag_answer_stream"):
            chunks.append(chunk)
        return "".join(chunks), {
            "source_count": int(gateway.recorded.extra.get("source_count") or 0),
        }

    raise AssertionError(f"未实现的场景 {case.scene!r}")


def _build_context(case: EvalCase, recorded: RecordedResponse, raw: str, facts: Dict[str, Any]) -> CheckContext:
    """把原始响应交给**生产解析器**，再组装断言所需的材料"""
    items: List[Dict[str, Any]] = []
    parsed: Any = None
    chapter_for_item: List[str] = []

    if case.scene == "understanding_session":
        from app.services.understanding_service import _parse_understanding_response

        parsed = _parse_understanding_response(raw)
        by_title = facts.get("chapter_by_title") or {}
        for chapter in parsed.get("chapters") or []:
            if not isinstance(chapter, dict):
                continue
            title = str(chapter.get("chapter_title") or "").strip()
            text = _lookup_chapter(by_title, title)
            for point in chapter.get("points") or []:
                if isinstance(point, dict):
                    items.append(point)
                    chapter_for_item.append(text)
        if not parsed.get("chapters"):
            # 兼容旧版单章节格式（生产解析器两条路都支持）
            text = next(iter(by_title.values()), "")
            for point in parsed.get("points") or []:
                if isinstance(point, dict):
                    items.append(point)
                    chapter_for_item.append(text)

    elif case.scene == "question_session":
        from app.services.llm.structured import QuizQuestion, validate_items
        from app.tasks.understand_tasks import _parse_questions_response

        parsed = _parse_questions_response(raw)
        outcome = validate_items(parsed, QuizQuestion, source="prompteval")
        items = [model.model_dump() for model in outcome.valid]
        facts = {**facts, "validation_summary": outcome.summary()}

    else:
        parsed = None

    return CheckContext(
        case=case,
        recorded=recorded,
        text=raw,
        parsed=parsed,
        items=items,
        chapter_text_for_item=chapter_for_item,
        facts=facts,
        current_digest=facts.get("current_digest"),
    )


def _lookup_chapter(by_title: Dict[str, str], title: str) -> str:
    """响应里的 `chapter_title` → 样本章节原文（先精确、再后缀）"""
    if not title:
        return ""
    if title in by_title:
        return by_title[title]
    for short, text in by_title.items():
        if title.endswith(short) or short.endswith(title):
            return text
    return ""


# ---------------------------------------------------------------------------
# 断言执行
# ---------------------------------------------------------------------------


def run_checks(case: EvalCase, ctx: CheckContext) -> List[CheckResult]:
    """按用例声明的策略跑断言：`must` → gate，`advisory` → 只报，负面断言 → gate"""
    results: List[CheckResult] = []

    for name, param in (case.must or {}).items():
        results.append(checks_mod.CHECKS[name](ctx, param))

    if case.must_not:
        results.append(checks_mod.check_must_not(ctx, case.must_not))
    if case.must_contain:
        results.append(checks_mod.check_must_contain(ctx, case.must_contain))
    if case.lines_forbid:
        results.append(checks_mod.check_lines_forbid(ctx, case.lines_forbid))
    if case.section_rules:
        results.append(checks_mod.check_section_rules(ctx, case.section_rules))

    for name, param in (case.advisory or {}).items():
        result = checks_mod.ADVISORY_CHECKS[name](ctx, param)
        result.gated = False
        results.append(result)

    # 整条用例可以"只报不卡"（探索性用例），此时所有结果降级
    if not case.gate:
        for result in results:
            result.gated = False
    return results


async def run_case(case: EvalCase, samples, recorded: RecordedResponse, *, stage: str = "replay") -> CaseOutcome:
    """replay 一条用例（零网络，调用方负责 `network_blackhole()`）"""
    from .gateways import ReplayGateway

    gateway = ReplayGateway(case, recorded)
    outcome = CaseOutcome(case=case, stage=stage)
    try:
        raw, facts = await _execute(case, samples, gateway)
    except Exception as exc:  # 场景跑挂 = 用例失败（不是跳过）
        outcome.error = f"{type(exc).__name__}: {exc}"
        return outcome
    outcome.text = raw
    facts["current_digest"] = _safe_digest(case, samples)
    ctx = _build_context(case, recorded, raw, facts)
    outcome.facts = ctx.facts
    outcome.digest = ctx.current_digest
    outcome.results = run_checks(case, ctx)
    if not gateway.calls:
        outcome.results.append(
            CheckResult(
                "gateway_receives_messages",
                checks_mod.FAIL,
                "生产路径没有把 messages 交给 gateway（回放网关一次都没被调用）",
            )
        )
    else:
        outcome.results.append(
            CheckResult("gateway_receives_messages", checks_mod.PASS, f"{len(gateway.calls)} 次调用")
        )
    return outcome


def _safe_digest(case: EvalCase, samples) -> Optional[str]:
    """当前用例应该发出的 messages 摘要（构造失败不影响断言）"""
    from .promptsources import prompt_digest_for

    try:
        return prompt_digest_for(case, samples)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------


def _current_prompt_versions() -> Dict[str, str]:
    """当前生产里各提示词的版本（读不到就返回空表：报告不该因为 import 失败而崩）"""
    try:
        from app.services.llm import prompts as prompts_mod

        return dict(getattr(prompts_mod, "PROMPT_VERSIONS", {}) or {})
    except Exception:  # pragma: no cover - 提示词模块不可导入时报告仍应输出
        return {}


#: 场景 → 产出基线的那个提示词在 `PROMPT_VERSIONS` 里的名字
SCENE_PROMPT_NAMES: Dict[str, str] = {
    "understanding_session": "understanding_session",
    "question_session": "question_session",
    "rag_answer": "rag_answer",
    "rag_answer_stream": "rag_answer_stream",
}


def baseline_version_note(case: EvalCase, current: Optional[Dict[str, str]] = None) -> str:
    """`基线版本 vs 当前生产版本` 的一句话（空串 = 无可比）

    这是"将来 v4 的基线进来时不会混"的**可见性**那一半：`baseline_version` 让
    "这条基线是哪一版产的"变成数据，这里把"它跟现在的生产版本对不对得上"说出来。
    **只报不卡** —— B4/B3 升版本后旧基线必然对不上，而它们的价值正是"旧版对照"。
    """
    declared = case.baseline_version or ""
    if not declared:
        return "基线版本**未标注**"
    if declared in ("pre-registry", "synthetic"):
        return f"基线版本 `{declared}`"
    versions = _current_prompt_versions() if current is None else current
    prompt_name = SCENE_PROMPT_NAMES.get(case.scene, "")
    live = versions.get(prompt_name, "")
    if not live:
        return f"基线版本 `{declared}`"
    if live == declared:
        return f"基线版本 `{declared}`（= 当前生产）"
    return f"基线版本 `{declared}` ≠ 当前生产 `{live}`（旧版对照，重录才会变成新版基线）"


def build_report(outcomes: List[CaseOutcome], recordings: Dict[str, RecordedResponse]) -> str:
    """人读报告（同时给 CLI 与 pytest 用）：**必须把"真模型产物"与"合成契约"分开统计**"""
    lines: List[str] = ["# prompteval 回放报告", ""]
    real = [o for o in outcomes if recordings.get(o.case.id) and recordings[o.case.id].is_real_model_output]
    synthetic = [o for o in outcomes if o.case.id in recordings and not recordings[o.case.id].is_real_model_output]
    missing = [o for o in outcomes if o.case.id not in recordings]

    gate_failed = [o for o in outcomes if not o.passed]
    lines.append(f"用例 {len(outcomes)} 条：真模型产物 {len(real)} · 合成契约 {len(synthetic)} · 缺基线 {len(missing)}")
    lines.append(f"gate 失败 {len(gate_failed)} 条" + ("（**CI 应为红**）" if gate_failed else "（全绿）"))

    # 基线版本分布：让"这一份报告里的绿是哪一版提示词产出的"一眼可见
    current_versions = _current_prompt_versions()
    by_version: Dict[str, int] = {}
    for outcome in outcomes:
        key = outcome.case.baseline_version or "**未标注**"
        by_version[key] = by_version.get(key, 0) + 1
    lines.append(
        "基线版本分布："
        + " · ".join(f"`{version}` × {count}" for version, count in sorted(by_version.items()))
        + "（`baseline_version` 是用例里的**数据**，见 `tests/evalsets/*/cases.yaml` 顶部）"
    )
    stale = [
        outcome.case
        for outcome in outcomes
        if outcome.case.baseline_version
        and outcome.case.baseline_version.isdigit()
        and current_versions.get(SCENE_PROMPT_NAMES.get(outcome.case.scene, ""), "")
        not in ("", outcome.case.baseline_version)
    ]
    if stale:
        lines.append(
            f"⚠️ {len(stale)} 条基线的版本**与当前生产不一致**（只报不卡）："
            + "、".join(f"`{case.id}` v{case.baseline_version}" for case in stale[:5])
            + (" …" if len(stale) > 5 else "")
        )
    lines.append("")
    lines.append("## gate（参与门槛）")
    lines.append("")
    lines.append("| 用例 | 场景 | 基线来源 | 基线版本 | gate | advisory 失败 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for outcome in outcomes:
        recorded = recordings.get(outcome.case.id)
        prov = recorded.provenance if recorded else "**缺失**"
        gated = len([r for r in outcome.results if r.gated])
        mark = "✅" if outcome.passed else f"❌ {len(outcome.gate_failures)}"
        adv_fail = len(outcome.advisory_failures)
        version = outcome.case.baseline_version or "**未标注**"
        lines.append(
            f"| `{outcome.case.id}` | {outcome.case.scene} | `{prov}` | `{version}` | {mark}/{gated} | {adv_fail} |"
        )

    failed = [r for o in outcomes for r in o.gate_failures]
    if failed:
        lines.append("")
        lines.append("## gate 失败明细")
        lines.append("")
        for outcome in outcomes:
            if outcome.error:
                lines.append(f"- `{outcome.case.id}`: 执行失败 — {outcome.error}")
                continue
            for result in outcome.gate_failures:
                lines.append(f"- `{outcome.case.id}` / **{result.name}**: {result.detail}")
                for sample in result.samples:
                    lines.append(f"  - {sample}")

    advisories = [r for o in outcomes for r in o.results if not r.gated]
    if advisories:
        lines.append("")
        lines.append("## 只报不卡（**永不 gate**，见 checks.py 模块说明）")
        lines.append("")
        for outcome in outcomes:
            for result in [r for r in outcome.results if not r.gated]:
                flag = "·" if result.status != checks_mod.FAIL else "!"
                lines.append(f"- {flag} `{outcome.case.id}` / {result.name}: {result.detail}")
    lines.append("")
    return "\n".join(lines)


def report_to_json(outcomes: List[CaseOutcome]) -> str:
    payload = [
        {
            "case_id": o.case.id,
            "scene": o.case.scene,
            "baseline_version": o.case.baseline_version,
            "error": o.error,
            "digest": o.digest,
            "results": [
                {
                    "name": r.name,
                    "status": r.status,
                    "gated": r.gated,
                    "detail": r.detail,
                    "ratio": r.ratio,
                }
                for r in o.results
            ],
        }
        for o in outcomes
    ]
    return json.dumps(payload, ensure_ascii=False, indent=2)
