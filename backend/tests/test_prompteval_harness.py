"""D2 最小 eval harness 的**门禁用例**（replay：零网络、零成本、秒级）

本文件只做三件事：

1. **回放全部用例并卡 gate** —— 这是"改完提示词会不会更好/有没有退化"的最低门槛；
2. **自检 harness 自己**：未知检查名必须报错、`must_not` 必须真的能命中、
   故意写坏一份响应必须变红（否则"全绿"只是没测东西）；
3. **锁住"replay 零网络"这件事**：把 socket 打挂后任何外呼都必须抛异常。

## 不断言的东西

难度"难不难"、干扰项"好不好"、引文"是否真支撑"、LLM-judge 分数 ——
理由见 `prompteval/checks.py` 模块说明（MT-Bench 的位置/长度/自我偏好偏差）。
回放报告里这些以 advisory 形式出现，**永不 gate**。
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from pathlib import Path

import pytest

from tests.prompteval import checks as checks_mod
from tests.prompteval import gateways, promptsources
from tests.prompteval import schema as schema_mod
from tests.prompteval.runner import build_report, run_case
from tests.prompteval.samples import load_samples
from tests.prompteval.schema import (
    EvalSchemaError,
    RecordedResponse,
    load_cases,
    parse_cases,
)

EVALSETS_DIR = Path(__file__).resolve().parent / "evalsets"


# ---------------------------------------------------------------------------
# 0. 素材（模块级缓存：25 条用例的加载与回放都在毫秒级）
# ---------------------------------------------------------------------------


def _cases():
    return load_cases(EVALSETS_DIR)


def _samples():
    return load_samples(EVALSETS_DIR)


def _recorded_for(case):
    recorded = gateways.load_recorded_for(case)
    if recorded is None:
        pytest.fail(
            f"{case.id}: 缺基线 {case.recorded_path.name} —— 先跑 "
            "`python scripts/eval_prompt_outputs.py --baseline-from-db`"
            "（真库账本取样，零成本）或 `--record`（真调模型，花钱）"
        )
    return recorded


# ---------------------------------------------------------------------------
# 1. 回放：全部用例的 gate 断言必须全绿，且过程零网络
# ---------------------------------------------------------------------------


async def _replay_all():
    cases = _cases()
    samples = _samples()
    outcomes = []
    recordings = {}
    with gateways.network_blackhole() as guard:
        for case in cases.values():
            recorded = _recorded_for(case)
            recordings[case.id] = recorded
            outcomes.append(await run_case(case, samples, recorded, stage="replay"))
    return outcomes, recordings, guard


def _replay_sync():
    """同步版回放（给不需要断言 `guard` 的用例用）

    `asyncio.run()` 在这里是安全的：pytest-asyncio 的 loop 只在 async 用例内部存在，
    而这些用例是同步函数。
    """
    outcomes, recordings, guard = asyncio.run(_replay_all())
    assert guard.outbound == [], f"回放期间发生外呼：{guard.outbound}"
    return outcomes, recordings


@pytest.mark.asyncio
async def test_replay_all_cases_gate_green():
    """★ 25 条用例回放：确定性断言 + 负面断言 **全绿**（零网络、零成本）"""
    outcomes, recordings, guard = await _replay_all()
    report = build_report(outcomes, recordings)
    failed = [o for o in outcomes if not o.passed]
    assert not failed, f"{len(failed)} 条用例 gate 失败：\n" + report
    # 零网络：守卫在退出前已经校验过一次；这里再断言一次"一次外呼都没有"
    assert guard.outbound == [], f"回放期间发生外呼：{guard.outbound}"
    assert len(outcomes) >= 24, f"用例数只有 {len(outcomes)}，低于约定的 15–30 下限另一侧（≥24）"


@pytest.mark.asyncio
async def test_replay_report_separates_real_and_synthetic():
    """报告必须把"真模型产物"与"合成契约"分开统计

    否则"3 条手写样例全绿"会被误读成"提示词质量合格" —— 那是假绿灯，
    比没有测试更糟（审计 §6.5 D2 的原话）。
    """
    outcomes, recordings, _guard = await _replay_all()
    report = build_report(outcomes, recordings)
    assert "真模型产物" in report and "合成契约" in report
    synthetic = [cid for cid, rec in recordings.items() if not rec.is_real_model_output]
    assert synthetic, "本套件应该有明确的合成契约基线（rag_answer 真库 0 调用），否则报告口径要改"
    for case_id in synthetic:
        assert "synthetic-contract" in recordings[case_id].provenance


def test_replay_does_not_touch_the_database():
    """replay 只读 `*.recorded.json`：本文件里不允许出现 DB 连接（对账除外，见下）"""
    source = Path(__file__).read_text(encoding="utf-8")
    # 拼字符串是为了让"被检查的词"不自己出现在源码里（否则这条断言永远失败）
    assert ("aios" + "qlite") not in source
    assert ("get_session_" + "factory") not in source


# ---------------------------------------------------------------------------
# 2. 自检：harness 自己必须能红
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_assertion_engine_catches_regression():
    """★ 故意写坏一份响应 —— 断言引擎**必须**报出对应失败

    这是"harness 有效"的常驻证据：它证明这些断言不是永真的装饰。
    故意坏掉的四处，对应抽卡侧最典型的四类回归：
    ① 题型枚举越界；② 正文过短（49.6 字标签病）；③ 正文复述标题；④ 出处不是原文。
    """
    cases = _cases()
    samples = _samples()
    case = cases["und-dcsys-fault"]
    bad_payload = {
        "chapters": [
            {
                "chapter_title": "8 故障及事故处理",
                "summary": "",
                "points": [
                    {
                        "card_type": "concept",
                        "title": "直流母线电压异常现象",
                        # ③ 正文复述标题
                        "content": "直流母线电压异常现象，监控报直流系统故障，电压升高或下降至整定值。",
                        # ④ 空出处
                        "source_text": "",
                    },
                    {
                        # ① 枚举越界
                        "card_type": "weird_type",
                        "title": "短",
                        # ② 正文过短
                        "content": "短",
                        # ④ 出处不在原文里
                        "source_text": "这句话在章节原文里根本不存在，是模型自己编的。",
                    },
                ],
            }
        ]
    }
    tampered = RecordedResponse(
        case_id=case.id,
        scene=case.scene,
        provenance="tampered-for-self-test",
        content=json.dumps(bad_payload, ensure_ascii=False),
        finish_reason="stop",
    )
    with gateways.network_blackhole():
        outcome = await run_case(case, samples, tampered, stage="replay")
    failed = {result.name for result in outcome.gate_failures}
    expected = {"enum", "min_chars", "title_not_in_content", "source_text_substring_of_chapter"}
    assert expected <= failed, (
        f"断言引擎漏报了这些检查：{sorted(expected - failed)}\n"
        f"实际失败项：{sorted(failed)}\n"
        f"（若确实漏报，说明对应检查已经失效 —— 那比没有检查更糟）"
    )
    assert not outcome.passed


def test_must_not_matches_through_markdown_emphasis():
    """负面断言必须穿透 markdown 强调（真库实测：模型写 `**基于我自己的知识**`）"""
    ctx = _ctx_with_text("以下回答**基于我自己的知识**，并说明边界。")
    result = checks_mod.check_must_not(ctx, ["基于我自己的知识"])
    assert result.status == checks_mod.FAIL, "归一化没生效 ⇒ 这条禁语永远匹配不上（假绿）"
    assert "基于我自己的知识" in result.samples


def test_must_not_passes_when_clean():
    ctx = _ctx_with_text("浮充是长期恒压运行方式[1]。")
    assert checks_mod.check_must_not(ctx, ["根据我的知识"]).status == checks_mod.PASS


def test_section_rule_rejects_citation_inside_out_of_source_section():
    """「资料外补充」段内出现 `[n]` 必须红；段不存在也必须红（不在场就无法验证）"""
    bad = _ctx_with_text("# 结论\n资料未涉及[1]。\n\n## 资料外补充\n（推断）通用经验 [2]。\n")
    rule = [{"heading": "资料外补充", "forbid": r"\[\d+\]"}]
    assert checks_mod.check_section_rules(bad, rule).status == checks_mod.FAIL

    ok = _ctx_with_text("# 结论\n资料未涉及[1]。\n\n## 资料外补充\n（推断）通用经验，无引用。\n")
    assert checks_mod.check_section_rules(ok, rule).status == checks_mod.PASS

    missing = _ctx_with_text("# 结论\n资料未涉及[1]。\n")
    assert checks_mod.check_section_rules(missing, rule).status == checks_mod.FAIL


def test_citation_range_flags_out_of_bounds():
    ctx = _ctx_with_text("结论 A[1]，结论 B[7]。")
    ctx.facts["source_count"] = 5
    result = checks_mod.check_citation_range(ctx, True)
    assert result.status == checks_mod.FAIL and "7" in result.detail


def test_tested_point_check_is_na_until_field_exists():
    """`tested_point` 现在不存在 ⇒ 必须如实报"不适用"，而不是假装通过"""
    ctx = _ctx_with_text("{}")
    ctx.items = [{"title": "t", "content": "c"}]
    result = checks_mod.check_tested_point_subset(ctx, True)
    assert result.status == checks_mod.NA
    assert "B4" in result.detail


def _ctx_with_text(text: str):
    """造一个最小 CheckContext（只测单条检查时用）"""
    return _ctx(text=text)


def _ctx(
    *,
    scene: str = "rag_answer",
    text: str = "",
    items=None,
    facts=None,
    chapter_text=None,
    extra=None,
    case_id: str = "synthetic-self-test",
    must=None,
):
    """造一个可控的 CheckContext（单条检查的**判据**测试都走这里）

    刻意允许直接塞 `items` / `facts` / `recorded.extra`：新检查的数据来源
    （B2 的三元组、B4 的 `self_check`）现在**还没有生产者**，只能靠"造出字段"
    证明判据不是空转 —— 等生产者落地后，同一条判据会在真实回放里自动生效。
    """
    from tests.prompteval.checks import CheckContext

    payload = {
        "id": case_id,
        "scene": scene,
        "title": "自检",
        "inputs": {},
        "baseline_version": "synthetic",
    }
    if must:
        payload["must"] = must
    case = parse_cases(payload)[0]
    recorded = RecordedResponse(
        case_id=case_id,
        scene=scene,
        provenance="self-test",
        content=text,
        extra=dict(extra or {}),
    )
    return CheckContext(
        case=case,
        recorded=recorded,
        text=text,
        parsed=None,
        items=list(items or []),
        chapter_text_for_item=list(chapter_text or []),
        facts=dict(facts or {}),
    )


# ---------------------------------------------------------------------------
# 3. 用例集自身的完整性（"写错名字 = 静默跳过"是最坏的失败形态）
# ---------------------------------------------------------------------------


def test_unknown_check_name_is_rejected():
    with pytest.raises(EvalSchemaError) as excinfo:
        parse_cases(
            {
                "id": "bad",
                "scene": "rag_answer",
                "title": "x",
                "must": {"no_such_check": True},
            }
        )
    assert "no_such_check" in str(excinfo.value)


def test_unknown_scene_is_rejected():
    with pytest.raises(EvalSchemaError):
        parse_cases({"id": "bad", "scene": "nope", "title": "x"})


def test_every_implemented_check_is_used_somewhere():
    """实现了却没人用的检查 = 死检查（读者会以为它在守着什么）"""
    cases = _cases()
    used_gate = set()
    used_advisory = set()
    for case in cases.values():
        used_gate |= set(case.must)
        used_advisory |= set(case.advisory)
        if case.must_not:
            used_gate.add("must_not")
        if case.must_contain:
            used_gate.add("must_contain")
        if case.lines_forbid:
            used_gate.add("lines_forbid")
        if case.section_rules:
            used_gate.add("section_rules")
    implemented = set(checks_mod.CHECKS) | set(checks_mod.NEGATIVE_CHECKS)
    dead = implemented - used_gate - used_advisory
    assert not dead, f"这些检查实现了但没有任何用例使用：{sorted(dead)}"


def test_every_case_has_a_baseline_with_provenance():
    for case in _cases().values():
        recorded = _recorded_for(case)
        assert recorded.provenance, f"{case.id}: 基线缺 provenance"
        assert recorded.content.strip() or case.scene == "rag_answer_stream", (
            f"{case.id}: 基线内容为空（只有 aborted 的流式行允许为空）"
        )


def test_case_ids_are_unique_and_documented():
    cases = _cases()
    assert len(cases) >= 24, f"用例只有 {len(cases)} 条"
    for case in cases.values():
        assert case.title and case.title != case.id, f"{case.id}: 缺人读标题"
        assert case.source_path is not None
        if case.gate:
            assert case.must or case.must_not or case.must_contain, f"{case.id}: gate 用例一条断言都没有（会永绿）"


def test_advisory_failures_never_gate():
    """`advisory` 里的检查即使失败，也不得让用例变成"不通过" """
    for case in _cases().values():
        for name in case.advisory:
            assert name in checks_mod.ADVISORY_CHECKS, name
    # 行为层面：`gate: false` 的用例里，失败的 `must` 也必须降级为"只报"
    from tests.prompteval.runner import CaseOutcome

    case = parse_cases(
        {
            "id": "advisory-probe",
            "scene": "rag_answer",
            "title": "自检：只报不卡",
            "gate": False,
            "must": {"citation_range": True},
            "advisory": {"attribution_coverage": True},
        }
    )[0]
    ctx = _ctx_with_text("结论 A[9]。")
    ctx.facts["source_count"] = 3
    results = __import__("tests.prompteval.runner", fromlist=["run_checks"]).run_checks(case, ctx)
    assert any(r.status == checks_mod.FAIL for r in results), "这条用例本来就该有失败项"
    assert all(not r.gated for r in results), "`gate: false` 的用例不得有任何 gated 结果"
    outcome = CaseOutcome(case=case, stage="replay", results=results)
    assert outcome.passed, "只报用例不得因为失败项而判为不通过（否则 CI 会红）"


# ---------------------------------------------------------------------------
# 4. 生产一致性：eval 里不许出现"抄来的提示词"
# ---------------------------------------------------------------------------


def test_production_scaffolds_unchanged():
    """user 侧脚手架（章节/知识点块）必须与生产源码一致，否则 eval 测的是旧形状"""
    promptsources.assert_production_scaffolds()


def test_stream_prompt_is_the_production_constant():
    """流式 system prompt 必须**就是**生产那个对象/内容，不许手写副本"""
    from app.services.llm import prompts as prompts_mod

    for branch, constant_name in promptsources.STREAM_PROMPT_CONSTANTS.items():
        expected = getattr(prompts_mod, constant_name, None)
        if not isinstance(expected, str):
            pytest.skip(f"{constant_name} 不存在（生产回滚到内联形态）—— 走 AST 抽取路径")
        assert promptsources.extract_stream_system_prompt(branch) == expected


@pytest.mark.asyncio
async def test_understanding_prompt_comes_from_prompts_module():
    """抽卡用例发给模型的 system 必须等于 `prompts.UNDERSTANDING_SYSTEM_PROMPT`"""
    from app.services.llm import prompts as prompts_mod

    case = _cases()["und-dcsys-fault"]
    bundle = promptsources.build_prompt(case, _samples())
    assert bundle.messages[0] == {"role": "system", "content": prompts_mod.UNDERSTANDING_SYSTEM_PROMPT}


@pytest.mark.asyncio
async def test_question_prompt_comes_from_production_builder():
    """出题用例的 system 必须等于 `question_session_prompt(version=...)` 的输出"""
    from app.services.llm.prompts import question_session_prompt

    case = _cases()["quiz-v1-dcsys-fault"]
    bundle = promptsources.build_prompt(case, _samples())
    expected = question_session_prompt(
        question_types=case.inputs.get("question_types"),
        difficulty_mix=case.inputs.get("difficulty_mix"),
        version=case.inputs.get("version"),
    )
    assert bundle.messages[0]["content"] == expected


# ---------------------------------------------------------------------------
# 5. 缓存纪律：record 前必须拦、record 后必须对账
# ---------------------------------------------------------------------------


def test_assert_cache_disabled_raises_when_cache_is_on():
    """测试环境默认 `llm_cache_enabled=True` ⇒ record 前检查必须抛异常（不许静默跑）"""
    with pytest.raises(gateways.CacheDisciplineError) as excinfo:
        gateways.assert_cache_disabled()
    message = str(excinfo.value)
    assert "cached" in message and "LLM_CACHE_ENABLED" in message, (
        "异常信息必须直接说明后果与改法（否则下一个人会绕过它）"
    )
    for token in ("cached=1", "total_tokens=0", "cost=NULL"):
        assert token in message, (
            f"文案缺 {token!r}：A4 之后命中行的记账是「原 scene + cached=1 + total_tokens=0 + "
            "cost=NULL」（审计 §9.3-6），文案必须给出这个新形态，否则下一个人会去账本里找 "
            "`scene='cache_hit'` 这种已经不存在的行"
        )


#: `llm_calls` 的两种表形状：**新库**（有 `cached` 列）与**老库**（没有）
_NEW_COLUMNS = "scene text, prompt_tokens integer, success integer, created_at text, cached integer"
_OLD_COLUMNS = "scene text, prompt_tokens integer, success integer, created_at text"


def _seed_ledger(tmp_path, rows, *, columns: str = _NEW_COLUMNS):
    """在 tmp 目录里造一份 `llm_calls` 假账本（只读对账用，绝不碰真库）"""
    db = tmp_path / "ledger.db"
    conn = sqlite3.connect(db)
    conn.execute(f"create table llm_calls ({columns})")
    placeholders = ",".join("?" * len(rows[0])) if rows else ""
    if rows:
        conn.executemany(f"insert into llm_calls values ({placeholders})", rows)
    conn.commit()
    conn.close()
    return db


def test_reconcile_ledger_rejects_cached_row_even_with_prompt_tokens(tmp_path):
    """★ 自检：命中行**即便带着真实 prompt_tokens**也必须判"不可信"

    A4 之后命中行的记账是"保留原 scene + `cached=1` + `total_tokens=0` + `cost=NULL`"
    （`llm_accounting_service.py:277-282` 对 `cached=True` 把三个 token 数一起写 0）。
    这条用例把 `prompt_tokens` **故意写成 505** —— 也就是抹掉"零 token"这条线索，
    只剩 `cached=1`：

    - 旧判据（`scene == 'cache_hit'`）在这里**必然空转**：一行都认不出来，判"可信"；
    - 新判据（`cached == 1` **或** `prompt_tokens == 0`）必须把它抓出来。
    """
    db = _seed_ledger(
        tmp_path,
        [
            ("extract_knowledge", 505, 1, "2026-11-22T10:00:00", 0),
            # 命中行：scene 是**原场景**（不是 cache_hit），token 数却看着像真跑过
            ("extract_knowledge", 505, 1, "2026-11-22T10:00:01", 1),
        ],
    )
    report = gateways.reconcile_ledger("2026-11-22T09:59:00", db_path=db)
    assert report.checked == 2
    assert report.real_calls == 1
    assert report.cache_hits == 1, (
        "`cached=1` 的行没被认出来 ⇒ 新判据里 `cached` 这一半是空转的"
        "（只剩 prompt_tokens==0 在起作用，而那一条在将来记账改动后也会失效）"
    )
    assert report.zero_prompt_tokens == 0, "命中行应只记入命中桶，不能重复计入零 token 桶"
    assert not report.trusted
    explained = report.explain()
    assert "命中缓存" in explained and "cached=1" in explained
    assert "extract_knowledge" in explained, "命中行保留原 scene ⇒ 报告应能反查是哪个场景命中的"


def test_reconcile_ledger_rejects_zero_prompt_tokens_without_cached_column(tmp_path):
    """老库没有 `cached` 列：仍要靠 `prompt_tokens == 0` 抓住命中（并如实说明降级）"""
    db = _seed_ledger(
        tmp_path,
        [
            ("extract_knowledge", 505, 1, "2026-11-22T10:00:00"),
            ("cache_hit", 0, 1, "2026-11-22T10:00:01"),
        ],
        columns=_OLD_COLUMNS,
    )
    report = gateways.reconcile_ledger("2026-11-22T09:59:00", db_path=db)
    assert report.cached_column is False
    assert report.real_calls == 1
    assert report.zero_prompt_tokens == 1
    assert not report.trusted
    assert "没有 `cached` 列" in report.explain()


def test_reconcile_ledger_accepts_clean_window(tmp_path):
    db = _seed_ledger(
        tmp_path,
        [
            ("extract_knowledge", 505, 1, "2026-11-22T10:00:00", 0),
            ("rag_answer", 271, 1, "2026-11-22T10:00:03", 0),
            ("extract_knowledge", 88, 1, "2026-11-22T10:00:04", 0),
        ],
    )
    report = gateways.reconcile_ledger("2026-11-22T09:59:00", db_path=db)
    assert report.trusted, report.explain()
    assert report.real_calls == 3 and report.no_run_rows == 0
    assert "对账通过" in report.explain()


def test_reconcile_ledger_rejects_window_with_only_failed_calls(tmp_path):
    """只有失败行的窗口也**不可信**（以前会被判"通过"：它既没命中也不是零 token 的锅）

    这是新判据"至少有一行 `prompt_tokens > 0`"那一半的常驻证据：一次什么都没跑通的
    record 不能因为"没有命中也判可信"就留下空基线。
    """
    db = _seed_ledger(
        tmp_path,
        [("extract_knowledge", 0, 0, "2026-11-22T10:00:00", 0)],
    )
    report = gateways.reconcile_ledger("2026-11-22T09:59:00", db_path=db)
    assert report.checked == 1 and report.failed_rows == 1
    assert report.real_calls == 0
    assert not report.trusted
    explained = report.explain()
    assert "没有任何一行真的消耗了 prompt token" in explained
    assert "失败行 1 行" in explained, "零 token 行要能看出其中多少是失败的（否则人会去翻账本猜）"


def test_reconcile_ledger_rejects_empty_window(tmp_path):
    db = _seed_ledger(tmp_path, [], columns=_NEW_COLUMNS)
    report = gateways.reconcile_ledger("2026-11-22T09:59:00", db_path=db)
    assert not report.trusted
    assert "没有任何行" in report.explain()


# ---------------------------------------------------------------------------
# 5.5 基线版本是**数据**（W2 的版本谱系 `"1"/"4"/"5"/"6"` 变了要看得出来）
# ---------------------------------------------------------------------------


def test_every_case_declares_a_legal_baseline_version():
    """25 条用例都必须显式标注"基线是哪一版产的"，且与 `provenance` 自洽

    W2 已把出题 builders 的键改成 `"1"/"4"/"5"` 并把谱系声明到 `"6"`；B4 已把抽卡升到 `"2"`。
    基线是**某一版**的真实产出 —— 写进数据之后，"v4 的基线混进 v1 的报告"这件事
    才会被测试挡住（而不只是靠文件名和注释里的一句话）。
    """
    legal = re.compile(schema_mod.BASELINE_VERSION_PATTERN)
    for case in _cases().values():
        assert case.baseline_version, f"{case.id}: 没写 `baseline_version`（基线版本必须是数据）"
        assert legal.match(case.baseline_version), f"{case.id}: baseline_version={case.baseline_version!r} 不合法"
        recorded = _recorded_for(case)
        if recorded.provenance == "synthetic-contract":
            assert case.baseline_version == "synthetic", f"{case.id}: 合成契约样例的版本应写 synthetic"
        elif recorded.provenance.startswith("db:qa_turns@"):
            assert case.baseline_version == "pre-registry", (
                f"{case.id}: 这些流式回答产在登记表之前（system 曾是 endpoint 内联字面量）⇒ "
                "写具体版本号会把它伪装成新文本的产出"
            )
        else:
            assert case.baseline_version.isdigit(), f"{case.id}: {recorded.provenance} 的基线应有数字版本号"


def test_question_cases_baseline_version_matches_requested_version():
    """出题用例：基线版本必须等于**这次请求**的版本

    否则"同一版的前后差异"这个前提当场不成立：`inputs.version` 是自变量，
    `baseline_version` 是因变量所属的批次，两者不一致时比较的就不是同一版。
    """
    for case in _cases().values():
        if case.scene != "question_session":
            continue
        requested = str(case.inputs.get("version") or "")
        assert requested, f"{case.id}: 出题用例必须显式声明 `inputs.version`"
        assert case.baseline_version == requested, (
            f"{case.id}: 基线产自 v{case.baseline_version}，但用例请求的是 v{requested} —— "
            "要么改 `inputs.version`，要么换一份对应版本的基线"
        )


def test_baseline_version_rejects_unknown_token():
    """写错值（`v1` / `baseline` 之类）必须当场报错，而不是被静默当成"没写" """
    with pytest.raises(EvalSchemaError) as excinfo:
        parse_cases({"id": "bad", "scene": "rag_answer", "title": "x", "baseline_version": "v1"})
    assert "baseline_version" in str(excinfo.value)


def test_report_shows_baseline_versions():
    """报告里必须能看出"这一份绿是哪一版提示词产出的" """
    outcomes, recordings = _replay_sync()
    report = build_report(outcomes, recordings)
    assert "基线版本分布" in report
    assert "`1` ×" in report, "出题/抽卡各 8 条基线都是 v1"
    for outcome in outcomes:
        assert f"`{outcome.case.baseline_version}`" in report


# ---------------------------------------------------------------------------
# 5.6 B2 的验收器：`plan` vs `actual` 三元组（现在 `na`，字段出现后自动生效）
# ---------------------------------------------------------------------------


def _trio(plan, actual, shortfall=None):
    trio = {"plan": plan, "actual": actual}
    if shortfall is not None:
        trio["shortfall"] = shortfall
    return trio


def test_quiz_plan_vs_actual_is_na_until_the_ledger_writes_it():
    """★ 现在必须**恒为 `na`**：`quiz_items.metadata` 里还没有 plan/actual/shortfall

    这是"字段出现后自动生效"的另一半保证：既证明它今天不会假装通过/失败，
    也在 B2 落地后**当场变红**提醒下一个人把这条用例从 `na` 改成正判据
    （与 golden 指纹同一种"故意易碎"的做法）。
    """
    outcomes, _recordings = _replay_sync()
    by_id = {outcome.case.id: outcome for outcome in outcomes}
    checked = 0
    for case_id, outcome in by_id.items():
        for result in outcome.results:
            if result.name != "quiz_plan_vs_actual":
                continue
            checked += 1
            assert result.status == checks_mod.NA, (
                f"{case_id}: `quiz_plan_vs_actual` 不再是 na（status={result.status}）—— "
                f"说明 B2 的三元组已经进基线了，请把这条用例改成断言具体结论：{result.detail}"
            )
            assert "B2" in result.detail
    assert checked >= 2, "至少应该有两条用例引用它（1 条 gate + 1 条 advisory）"


def test_quiz_plan_vs_actual_fails_when_shortfall_is_missing():
    """配比不一致且**没有** shortfall 说明 ⇒ 判失败（这就是 B2 的验收判据）"""
    ctx = _ctx(
        scene="question_session",
        facts={
            checks_mod.PLAN_VS_ACTUAL_KEY: _trio(
                {"question_types": {"choice": 4, "fill_blank": 2, "short_answer": 2}},
                {"question_types": {"choice": 6}},
            )
        },
    )
    result = checks_mod.check_quiz_plan_vs_actual(ctx, True)
    assert result.status == checks_mod.FAIL
    assert "fill_blank" in result.detail and "short_answer" in result.detail
    assert "shortfall" in result.detail


def test_quiz_plan_vs_actual_passes_when_shortfall_covers_each_bucket():
    ctx = _ctx(
        scene="question_session",
        facts={
            checks_mod.PLAN_VS_ACTUAL_KEY: _trio(
                {"question_types": {"choice": 4, "fill_blank": 2, "short_answer": 2}},
                {"question_types": {"choice": 4, "fill_blank": 0, "short_answer": 0}},
                [
                    {"bucket": "question_types.fill_blank", "reason": "卡片信息量不足以支撑填空"},
                    {"bucket": "question_types.short_answer", "reason": "卡片信息量不足以支撑简答"},
                ],
            )
        },
    )
    result = checks_mod.check_quiz_plan_vs_actual(ctx, True)
    assert result.status == checks_mod.PASS, result.detail
    assert "覆盖" in result.detail


def test_quiz_plan_vs_actual_requires_every_bucket_to_be_covered():
    """只交代了一处差额、漏了另一处 ⇒ 仍然判失败（"有 shortfall"不等于"交代清楚了"）"""
    ctx = _ctx(
        scene="question_session",
        facts={
            checks_mod.PLAN_VS_ACTUAL_KEY: _trio(
                {"question_types": {"choice": 4, "fill_blank": 2, "short_answer": 2}},
                {"question_types": {"choice": 6}},
                [{"bucket": "question_types.fill_blank", "reason": "填不满"}],
            )
        },
    )
    result = checks_mod.check_quiz_plan_vs_actual(ctx, True)
    assert result.status == checks_mod.FAIL
    assert "没覆盖" in result.detail and "short_answer" in result.detail


def test_quiz_plan_vs_actual_accepts_a_global_explanation():
    """`shortfall` 只是一句话（不带 bucket）⇒ 按"全局说明"接受（形状未知时不自作判断）"""
    ctx = _ctx(
        scene="question_session",
        facts={
            checks_mod.PLAN_VS_ACTUAL_KEY: _trio(
                {"question_types": {"choice": 4, "fill_blank": 2}},
                {"question_types": {"choice": 6}},
                "这批卡片信息量太低，填空/简答题一道都没能达标",
            )
        },
    )
    result = checks_mod.check_quiz_plan_vs_actual(ctx, True)
    assert result.status == checks_mod.PASS, result.detail
    assert "全局说明" in result.detail


def test_quiz_plan_vs_actual_accepts_flat_shape_and_match():
    """扁平形态（`{"choice": 8}`）按题型配比处理；一致时通过"""
    ctx = _ctx(
        scene="question_session",
        extra={checks_mod.PLAN_VS_ACTUAL_KEY: _trio({"choice": 8}, {"choice": 8})},
    )
    result = checks_mod.check_quiz_plan_vs_actual(ctx, True)
    assert result.status == checks_mod.PASS, result.detail
    assert "基线 extra" in result.detail, "来源要打印出来（否则不知道读的是哪一份账本）"


def test_quiz_plan_vs_actual_is_na_on_an_unrecognized_shape():
    """形状认不出来 ⇒ `na` 并打印原样（"我看不懂"比"判红/判绿"都诚实）"""
    ctx = _ctx(
        scene="question_session",
        facts={checks_mod.PLAN_VS_ACTUAL_KEY: _trio({"choice": "八道"}, {"choice": "八道"})},
    )
    result = checks_mod.check_quiz_plan_vs_actual(ctx, True)
    assert result.status == checks_mod.NA
    assert "认不出来" in result.detail


def test_quiz_plan_vs_actual_is_na_when_the_ledger_is_half_written():
    """账本只写了 `plan` 没写 `actual` ⇒ `na`，**不能**读成"计划 8 实际 0" 而判红"""
    ctx = _ctx(
        scene="question_session",
        facts={checks_mod.PLAN_VS_ACTUAL_KEY: {"plan": {"question_types": {"choice": 8}}}},
    )
    result = checks_mod.check_quiz_plan_vs_actual(ctx, True)
    assert result.status == checks_mod.NA
    assert "只有一半" in result.detail


def test_quiz_plan_vs_actual_merges_row_level_metadata():
    """行级 `metadata`（`quiz_items.metadata` 的形态）多批次**相加**后比较"""
    items = [
        {
            "question_type": "choice",
            "metadata": _trio({"question_types": {"choice": 2}}, {"question_types": {"choice": 2}}),
        },
        {
            "question_type": "choice",
            "metadata": _trio({"question_types": {"choice": 2}}, {"question_types": {"choice": 1}}),
        },
    ]
    ctx = _ctx(scene="question_session", items=items)
    result = checks_mod.check_quiz_plan_vs_actual(ctx, True)
    assert result.status == checks_mod.FAIL, result.detail
    assert "行级 metadata" in result.detail
    assert "计划 4 实际 3" in result.detail, "两批必须相加（单批的差额不能被子批次掩盖）"


# ---------------------------------------------------------------------------
# 5.7 B4 的 `self_check` 对账：模型自称 true vs 可判据（只报不卡）
# ---------------------------------------------------------------------------


def test_self_check_is_na_until_the_prompt_produces_it():
    """★ 现在必须 `na`：v1 提示词不产出 `self_check`（B4 的 v2 才有）"""
    outcomes, _recordings = _replay_sync()
    checked = 0
    for outcome in outcomes:
        for result in outcome.results:
            if result.name != "self_check_vs_judgeable":
                continue
            checked += 1
            assert result.status == checks_mod.NA, (
                f"{outcome.case.id}: 基线里出现 self_check 了（status={result.status}）—— "
                f"说明 B4 的 v2 提示词已重录，请把这条断言改成具体比例：{result.detail}"
            )
            assert not result.gated, "它必须永远是 advisory（用模型自评当门槛正是审计否掉的形态）"
    assert checked >= 2, "至少两条抽卡用例引用它"


def test_self_check_counts_false_claims():
    """自称 true、可判据为 false 的比例必须算出来（C1 + C4 两条都对判）"""
    items = [
        {
            "title": "浮充的定义",
            # 正文复述了标题 ⇒ `title_not_in_content=true` 是假话
            "content": "浮充的定义：蓄电池长期恒压运行。",
            "source_text": "这句话在原文里没有",
            "self_check": {"title_not_in_content": True, "source_verbatim": True},
        },
        {
            "title": "均充的适用条件",
            "content": "蓄电池亏电或硫化时短时提高电压充电。",
            "source_text": "蓄电池亏电",  # 在章节原文里
            "self_check": {"title_not_in_content": True, "source_verbatim": True},
        },
    ]
    ctx = _ctx(
        scene="understanding_session",
        items=items,
        chapter_text=["浮充是长期恒压运行。", "蓄电池亏电或硫化时短时提高电压充电。"],
    )
    result = checks_mod.check_card_self_check_vs_judgeable(ctx, True)
    assert result.status == checks_mod.FAIL
    assert result.ratio == pytest.approx(2 / 4), f"4 项可判里有 2 项是假话，实际 ratio={result.ratio}"
    assert len(result.samples) == 2
    assert "幻觉率 50%" in result.detail


def test_self_check_is_na_when_the_model_claims_nothing():
    """模型把两项都填 false ⇒ 没有"自称 true"可对账 ⇒ `na`（不是绿也不是红）"""
    ctx = _ctx(
        scene="understanding_session",
        items=[{"title": "t", "content": "c", "source_text": "s", "self_check": {"title_not_in_content": False}}],
        chapter_text=["s"],
    )
    result = checks_mod.check_card_self_check_vs_judgeable(ctx, True)
    assert result.status == checks_mod.NA
    assert "可判" in result.detail


def test_self_check_ignores_the_inverted_deletable_sentence_field():
    """`deletable_sentence` 语义是反的（true = 有废话）⇒ 不得按"自称 true"记一笔

    把它算进"自称达标"会造出一个 100% 幻觉率的假指标 —— 比没有指标更糟。
    """
    ctx = _ctx(
        scene="understanding_session",
        items=[
            {
                "title": "t",
                "content": "c",
                "source_text": "s",
                "self_check": {"deletable_sentence": True, "title_not_in_content": False, "source_verbatim": False},
            }
        ],
        chapter_text=["s"],
    )
    result = checks_mod.check_card_self_check_vs_judgeable(ctx, True)
    assert result.status == checks_mod.NA, f"`deletable_sentence` 被当成自评达标了：{result.detail}"


def test_self_check_field_names_still_match_production():
    """对账用的两个键必须仍是生产常量里的名字（B4 改名 ⇒ 这里当场提醒）"""
    structured = pytest.importorskip(
        "app.services.llm.structured", reason="B4 的 `structured` 不在本环境（只测 harness 时跳过）"
    )
    fields = getattr(structured, "CARD_SELF_CHECK_FIELDS", None)
    if not fields:
        pytest.skip("生产还没声明 `CARD_SELF_CHECK_FIELDS`（B4 未落地）")
    missing = [name for name in checks_mod.JUDGEABLE_CARD_SELF_CHECKS if name not in fields]
    assert not missing, (
        f"`checks.JUDGEABLE_CARD_SELF_CHECKS` 里的 {missing} 已不在 `structured.CARD_SELF_CHECK_FIELDS` "
        f"（现有 {list(fields)}）—— 对账会静默变成 `na`"
    )


# ---------------------------------------------------------------------------
# 5.8 B4 的"厚度"：只能 advisory，且不许变成死检查
# ---------------------------------------------------------------------------
#
# `card_thickness` 是**分布类**判据：一条抽卡用例的基线只有 6–8 张卡
# （`samples.py` 的 `limit 8`），8 张卡算 p50 与抛硬币没区别。所以它**故意**只注册在
# `ADVISORY_ONLY_CHECKS` 里，真正的门槛在 `tests/test_card_length_gate.py`
# （真库全量、只读、与 `scripts/report_card_lengths.py` 共用同一组函数）。
#
# 这带来一个副作用：它不会出现在任何 `cases.yaml` 里 —— 也就是本文件
# `test_every_implemented_check_is_used_somewhere`（只管 `CHECKS` / 负面断言）
# 覆盖不到的位置上多了一个"没人用"的检查。死检查必须仍然能被发现，
# 所以这里要求"没用到的 advisory 检查"**逐个列名并给出理由**。

#: 由**外部用例**驱动、或**按设计**不写进 `cases.yaml` 的 advisory 检查（名单化）
EXTERNALLY_DRIVEN_ADVISORY_CHECKS = {
    "card_thickness": "分布类判据：用例只有 6–8 张卡撑不起 p50，门槛在 tests/test_card_length_gate.py",
    "semantic_support": "按设计不实现（永远 NA，见 checks.py 该函数的说明）",
}


def test_unused_advisory_checks_are_named_with_a_reason():
    """★ 没用进 `cases.yaml` 的 advisory 检查必须**逐个列名**（否则"实现了没人用"查不出来）"""
    used = {name for case in _cases().values() for name in case.advisory}
    unused = set(checks_mod.ADVISORY_ONLY_CHECKS) - used
    unexpected = unused - set(EXTERNALLY_DRIVEN_ADVISORY_CHECKS)
    assert not unexpected, (
        f"这些 advisory 检查既没被任何用例使用，也不在名单里：{sorted(unexpected)}\n"
        "要么把它接进 cases.yaml 的 `advisory:`，要么在 EXTERNALLY_DRIVEN_ADVISORY_CHECKS "
        "里写清「为什么它由外部用例驱动」"
    )
    stale = set(EXTERNALLY_DRIVEN_ADVISORY_CHECKS) - unused
    assert not stale, (
        f"名单里的 {sorted(stale)} 已经被用例用上了（或已被删）—— 名单该瘦身，留着会让人以为它们还是「没人用」的状态"
    )


def test_card_thickness_is_not_a_gate_inside_the_harness():
    """`card_thickness` 不得出现在 `CHECKS` 里（否则能被写成 `must:` ⇒ 8 张卡当门槛）"""
    assert "card_thickness" in checks_mod.ADVISORY_ONLY_CHECKS
    assert "card_thickness" not in checks_mod.CHECKS
    assert "card_thickness" not in checks_mod.NEGATIVE_CHECKS
    # 用例里也**不许**出现（今天谁都没写；将来要写只能写进 `advisory:`，schema 会拦）
    for case in _cases().values():
        assert "card_thickness" not in case.must, f"{case.id}: 分布类判据被写进了 `must:`"


# ---------------------------------------------------------------------------
# 6. replay 的零网络守卫本身必须有效
# ---------------------------------------------------------------------------


def test_network_blackhole_blocks_outbound_and_reports_it():
    """守卫必须真的能拦住一次外呼（否则"零网络"只是口号）"""
    with pytest.raises(gateways.EvalNetworkViolation):
        with gateways.network_blackhole():
            gateways.probe_outbound_attempt()


def test_network_blackhole_restores_the_original_transports():
    """退出后必须恢复（否则后续用例会莫名红，且没人知道是 eval 的锅）"""
    before = gateways.transport_snapshot()
    with gateways.network_blackhole():
        pass
    after = gateways.transport_snapshot()
    for name in before:
        assert after[name] is before[name], f"{name} 没有被恢复"
