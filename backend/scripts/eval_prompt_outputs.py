# -*- coding: utf-8 -*-
"""D2 最小 eval harness 的 CLI 入口（record / replay / 取样 / 基线）

## 四种用法

```powershell
# 1) 从真库只读导出样本（用例输入）——幂等、零成本
python scripts/eval_prompt_outputs.py --dump-samples

# 2) 从真库**历史账本**生成基线（真模型产物，零成本）
python scripts/eval_prompt_outputs.py --baseline-from-db

# 3) 回放（零网络、零成本）：默认入口，CI 跑的是这条
python scripts/eval_prompt_outputs.py --replay

# 4) 真调模型重录（**花钱**）：必须先在**起进程前**关缓存
$env:LLM_CACHE_ENABLED = "false"
python scripts/eval_prompt_outputs.py --record --cases quiz-v1-dcsys-ops
```

## 为什么 `--record` 要在进程启动前设环境变量

`services/llm/gateway.py:212-216` 在**构造时**读一次 `llm_cache_enabled`。
在 CLI 里"先 import 再改环境变量"是无效的（`get_settings()` 已缓存），
所以本脚本在 import `app.*` **之前**先检查环境变量，没关就直接退出（见 `_preflight`）。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

EVALSETS_DIR = BACKEND_ROOT / "tests" / "evalsets"
SAMPLES_DIR = EVALSETS_DIR / "samples"
REAL_DB = BACKEND_ROOT / "data" / "db" / "engramnote.db"


# ---------------------------------------------------------------------------
# 0) 预检：record 必须在起进程前关缓存
# ---------------------------------------------------------------------------


def _preflight_record() -> None:
    """`--record` 的**启动前**预检（放在任何 `app.*` import 之前）"""
    raw = os.environ.get("LLM_CACHE_ENABLED", "")
    if raw.strip().lower() in {"false", "0", "no", "off"}:
        return
    print(
        "❌ record 阶段必须在**起进程前**关缓存（`llm_cache_enabled=false`）。\n"
        "   机制：`gateway.py:212-216` 构造时只读一次；命中行在账本上是\n"
        "   **原 scene + `cached=1` + `total_tokens=0` + `cost=NULL`**（A4 之后不再写\n"
        "   `scene='cache_hit'`），且响应与上次逐字节相同 ⇒ 重跑的效果差异恒为 0\n"
        "   （比没有测试更糟）。\n"
        "   修法：\n"
        '     PowerShell:  $env:LLM_CACHE_ENABLED = "false"\n'
        "     bash:        LLM_CACHE_ENABLED=false python scripts/eval_prompt_outputs.py --record\n"
        f"   当前 LLM_CACHE_ENABLED={raw!r}",
        file=sys.stderr,
    )
    raise SystemExit(2)


# ---------------------------------------------------------------------------
# 1) 取样
# ---------------------------------------------------------------------------


def cmd_dump_samples() -> int:
    from tests.prompteval.samples import dump_samples

    written = dump_samples(REAL_DB, SAMPLES_DIR)
    for path in written:
        print(f"✅ {path.relative_to(BACKEND_ROOT)}")
    return 0


# ---------------------------------------------------------------------------
# 2) 从真库账本生成基线（真模型产物，零成本）
# ---------------------------------------------------------------------------


def cmd_baseline_from_db(case_ids: list[str]) -> int:
    """把真库**历史产出**还原成 `recorded.json` 基线

    | 场景 | 真库来源 | provenance |
    |---|---|---|
    | `understanding_session` | `knowledge_cards`（v1 卡片按章节分组） | `db:knowledge_cards` |
    | `question_session` | `quiz_items`（按卡片还原成 `{"questions": [...]}`；`metadata` 里的 `plan`/`actual`/`shortfall` 聚合进 `extra`） | `db:quiz_items` |
    | `rag_answer_stream` | `qa_turns`（流式真回答 + `sources_json` 的数量） | `db:qa_turns@<时间>` |
    | `rag_answer` | 真库 **0 次调用** ⇒ 只能用用例里手写的契约样例 | `synthetic-contract` |

    ⚠️ 最后一行是本 harness 的**已知缺口**：`rag_answer`（v2）在真库里 `llm_calls` 是 0，
    所以这一档的绿只证明"断言引擎把契约判对了"，**不证明** v2 提示词能产出它。
    """
    from tests.prompteval.gateways import write_recorded
    from tests.prompteval.samples import load_samples
    from tests.prompteval.schema import load_cases

    samples = load_samples(EVALSETS_DIR)
    cases = load_cases(EVALSETS_DIR)
    targets = [cases[cid] for cid in case_ids] if case_ids else list(cases.values())
    written = 0
    for case in targets:
        recorded = _baseline_for(case, samples)
        if recorded is None:
            print(f"⚠️ {case.id}: 真库里没有对应的历史产出，跳过（可用 --record 真调模型）")
            continue
        path = write_recorded(case, recorded)
        written += 1
        print(f"✅ {case.id}: {recorded.provenance}（{len(recorded.content)} 字）→ {path.relative_to(BACKEND_ROOT)}")
    print(f"\n共写入 {written} 条基线")
    return 0


def _baseline_for(case, samples):
    from tests.prompteval.schema import RecordedResponse

    if case.scene == "understanding_session":
        cards = samples.cards_for(case.inputs)
        if not cards:
            return None
        chapters = []
        for short in case.inputs["chapters"]:
            points = [
                {
                    "card_type": card["card_type"],
                    "title": card["title"],
                    "content": card["content"],
                    "source_text": card["source_text"],
                }
                for card in cards
                if (card.get("chapter_title") or "").strip() == short.strip()
            ]
            chapters.append({"chapter_title": short, "summary": "", "points": points})
        content = {"chapters": chapters}
        import json

        return RecordedResponse(
            case_id=case.id,
            scene=case.scene,
            provenance="db:knowledge_cards",
            recorded_at=max((c.get("created_at") or "") for c in cards),
            provider="deepseek",
            model="(见 llm_calls；卡片行本身就是真模型产物)",
            content=json.dumps(content, ensure_ascii=False, indent=2),
            extra={
                "point_count": sum(len(ch["points"]) for ch in chapters),
                "note": "从真库 knowledge_cards 行还原（行本身由 v1 提示词的真实调用产出）",
            },
        )

    if case.scene == "question_session":
        cards = samples.cards_for(case.inputs)
        questions = []
        stamps = []
        trios = []
        skipped_versions: dict = {}
        used_unknown_version = 0
        for index, card in enumerate(cards, start=1):
            for item in samples.quiz_items_for(card["card_id"]):
                # **按 `baseline_version` 挑行**：`quiz_items` 里同一张卡可能有多版的题目
                # （B3 切换默认版本后就会有），混在一起比"v1 vs v6"等于拿两版做差。
                item_version = item.get("prompt_version")
                if item_version is not None and str(item_version) != case.baseline_version:
                    skipped_versions[str(item_version)] = skipped_versions.get(str(item_version), 0) + 1
                    continue
                if item_version is None:
                    used_unknown_version += 1
                questions.append(
                    {
                        "card_index": index,
                        "question_type": item["question_type"],
                        "difficulty": item["difficulty"],
                        "question": item["question"],
                        "answer": item["answer"],
                        "options": item["options"],
                        "explanation": item["explanation"],
                    }
                )
                stamps.append(item.get("created_at") or "")
                if isinstance(item.get("metadata"), dict):
                    trios.append(
                        {k: item["metadata"][k] for k in ("plan", "actual", "shortfall") if k in item["metadata"]}
                    )
        if not questions:
            return None
        import json

        from tests.prompteval.checks import PLAN_VS_ACTUAL_KEY, _merge_plan_trios

        extra = {
            "question_count": len(questions),
            "note": "从真库 quiz_items 行还原成模型的原始响应形状（card_index 按卡片顺序重排）",
            "baseline_version_filter": case.baseline_version,
        }
        if skipped_versions:
            print(
                f"   ⚠️ {case.id}: 跳过了 {sum(skipped_versions.values())} 行版本不匹配的题目 {skipped_versions}"
                f"（只取 prompt_version={case.baseline_version!r} 的行）"
            )
        if used_unknown_version:
            # `prompt_version` 为 NULL = 该行产在版本登记之前（A4 之前的历史行），
            # 不是"错版"，但也不可归因 —— 记进基线，同时把这件事写进 extra。
            extra["unknown_version_rows"] = used_unknown_version
        merged_trio = _merge_plan_trios([trio for trio in trios if trio])
        if merged_trio:
            # B2 落地后：把 `quiz_items.metadata` 里的 plan/actual/shortfall 聚合进基线，
            # 供 `quiz_plan_vs_actual`（B2 的验收器）读。**现在还没有这个字段** ——
            # 三元组缺 `plan`/`actual` 时本检查如实报 `na`，不会假装通过。
            extra[PLAN_VS_ACTUAL_KEY] = merged_trio
            extra["plan_vs_actual_note"] = (
                "从 quiz_items.metadata 聚合（多批次相加、shortfall 串接）；只取 plan/actual/shortfall 三个键"
            )

        return RecordedResponse(
            case_id=case.id,
            scene=case.scene,
            provenance="db:quiz_items",
            recorded_at=max(stamps),
            provider="deepseek",
            model="(见 llm_calls；题目行本身就是真模型产物)",
            content=json.dumps({"questions": questions}, ensure_ascii=False, indent=2),
            extra=extra,
        )

    if case.scene == "rag_answer_stream":
        index = int(case.inputs.get("qa_turn", -1))
        turns = samples.qa_turns()
        if not (0 <= index < len(turns)):
            return None
        turn = turns[index]
        return RecordedResponse(
            case_id=case.id,
            scene=case.scene,
            provenance=f"db:qa_turns@{turn['created_at']}",
            recorded_at=turn["created_at"],
            provider="deepseek",
            model="(见 llm_calls scene=rag_answer_stream)",
            content=turn["answer"],
            finish_reason="stop",
            extra={
                "source_count": int(turn["source_count"]),
                "retrieval_status": turn["retrieval_status"],
                "status": turn["status"],
                "question": turn["question"],
            },
        )

    if case.scene == "rag_answer":
        sample_text = (case.inputs or {}).get("contract_sample") or ""
        if not sample_text.strip():
            return None
        return RecordedResponse(
            case_id=case.id,
            scene=case.scene,
            provenance="synthetic-contract",
            recorded_at="",
            provider="(none)",
            model="(none)",
            content=sample_text,
            finish_reason="stop",
            extra={
                "note": (
                    "手写的最小合规样例：`rag_answer`(v2) 在真库 llm_calls 里是 0 次调用，"
                    "没有真模型产物可用。这一档的绿只证明断言引擎把契约判对了，"
                    "**不证明**提示词能产出它（跑 --record 才会变成真证据）。"
                ),
                "source_count": len(case.inputs.get("context_snippets") or []),
            },
        )

    return None


# ---------------------------------------------------------------------------
# 3) 回放
# ---------------------------------------------------------------------------


def cmd_replay(case_ids: list[str], *, as_json: bool = False) -> int:
    from tests.prompteval.gateways import load_recorded_for, network_blackhole
    from tests.prompteval.runner import build_report, report_to_json, run_case
    from tests.prompteval.samples import load_samples
    from tests.prompteval.schema import load_cases

    samples = load_samples(EVALSETS_DIR)
    cases = load_cases(EVALSETS_DIR)
    targets = [cases[cid] for cid in case_ids] if case_ids else list(cases.values())

    async def _run_all():
        outcomes = []
        recordings = {}
        with network_blackhole():  # 零网络：期间任何外呼都抛异常
            for case in targets:
                recorded = load_recorded_for(case)
                if recorded is None:
                    print(f"⚠️ {case.id}: 缺基线，跳过（先 --baseline-from-db 或 --record）", file=sys.stderr)
                    continue
                recordings[case.id] = recorded
                outcomes.append(await run_case(case, samples, recorded, stage="replay"))
        return outcomes, recordings

    outcomes, recordings = asyncio.run(_run_all())
    if as_json:
        print(report_to_json(outcomes))
    else:
        print(build_report(outcomes, recordings))
    failed = [o for o in outcomes if not o.passed]
    return 1 if failed else 0


# ---------------------------------------------------------------------------
# 4) 真调模型重录
# ---------------------------------------------------------------------------


def cmd_record(case_ids: list[str]) -> int:
    _preflight_record()

    from datetime import datetime, timezone

    from tests.prompteval.gateways import (
        RecordGateway,
        assert_cache_disabled,
        reconcile_ledger,
        write_recorded,
    )
    from tests.prompteval.runner import _execute
    from tests.prompteval.samples import load_samples
    from tests.prompteval.schema import RecordedResponse, load_cases

    samples = load_samples(EVALSETS_DIR)
    cases = load_cases(EVALSETS_DIR)
    if not case_ids:
        print("⚠️ --record 必须显式给 --cases（每次 record 都是真花钱）", file=sys.stderr)
        return 2
    targets = [cases[cid] for cid in case_ids]

    from app.services.llm_service import LLMService

    started_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

    async def _run():
        service = LLMService()
        assert_cache_disabled(service)  # 构造后**再查一次**（两侧开关都查）
        recorder = RecordGateway(service.gateway)
        service.gateway = recorder
        for case in targets:
            raw, facts = await _execute(case, samples, recorder)
            call = recorder.calls[-1] if recorder.calls else {}
            digest = ""
            from tests.prompteval.promptsources import prompt_digest_for

            try:
                digest = prompt_digest_for(case, samples) or ""
            except Exception:
                digest = ""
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
                messages_digest=digest,
                extra={"source_count": int(facts.get("source_count") or 0)},
            )
            path = write_recorded(case, recorded)
            print(f"✅ {case.id}: {len(raw)} 字 → {path.relative_to(BACKEND_ROOT)}")

    asyncio.run(_run())
    reconciliation = reconcile_ledger(started_iso)
    print("\n" + reconciliation.explain())
    if not reconciliation.trusted:
        print("❌ 这次 record 不可信（见上）—— 基线不要直接信，先查缓存开关与账本", file=sys.stderr)
        return 3
    return 0


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="D2 最小 eval harness：record / replay / 取样 / 基线")
    parser.add_argument("--dump-samples", action="store_true", help="从真库只读导出 evalsets/samples/*.json")
    parser.add_argument("--baseline-from-db", action="store_true", help="从真库历史账本生成基线（零成本）")
    parser.add_argument("--replay", action="store_true", help="回放断言（零网络、零成本）")
    parser.add_argument("--record", action="store_true", help="真调模型重录（花钱；须先关缓存）")
    parser.add_argument("--cases", nargs="*", default=[], help="限定用例 id（--record 必填）")
    parser.add_argument("--json", action="store_true", help="--replay 输出 JSON")
    parser.add_argument("--list", action="store_true", help="列出所有用例")
    args = parser.parse_args(argv)

    if args.list:
        from tests.prompteval.schema import load_cases

        for case in load_cases(EVALSETS_DIR).values():
            print(case.describe())
        return 0
    if args.dump_samples:
        return cmd_dump_samples()
    if args.baseline_from_db:
        return cmd_baseline_from_db(args.cases)
    if args.record:
        return cmd_record(args.cases)
    if args.replay:
        return cmd_replay(args.cases, as_json=args.json)
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
