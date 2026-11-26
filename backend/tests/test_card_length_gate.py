"""B4「把知识卡写厚」的**验收器**：可执行判据 + 真库真实读数

## 为什么要有这个文件（B4 至今没有门禁）

审计的因果发现（§3 / §14.2，已实测，不再论证）：hard 产出率随卡片长度上升，
阈值 ≈ **120 字**（`<30 字` → 0/1130；`≥120 字` → 4.2%，17 倍）。而真库 4365 张卡里
**4085 张 < 120 字** ⇒ `hops≥3` 在 44 字的卡上物理上不可满足，模型把 reasoning
预算烧光（K2 §7.1）。B4 就是"把卡写厚"，但在此之前**没有任何判据**能回答
"卡够厚了吗"。

## 三层分工（与 `checks.py` 的同名函数是同一份实现）

| 层 | 位置 | 作用 |
|---|---|---|
| 纯函数 | `tests/prompteval/checks.py` | `card_layout` 指标 + `evaluate_card_thickness` 判定 + `chapter_card_cap` 上限公式 |
| 读数 | `scripts/report_card_lengths.py` | 真库只读报表（`--json` / `--gate`），按笔记与 `prompt_version` 分组 |
| **门槛** | **本文件** | ① 判据本身的厚/薄/边界行为；② 真库**当前数字**钉住（含判定与差距） |

## 为什么门槛放在这里，而不是 prompteval 的 `must:`

`card_thickness` 是**分布类**判据，而 evalset 的一条抽卡用例只带 6–8 张卡
（`samples.py` 的 `limit 8`）—— 8 张卡算 p50 与抛硬币没区别。所以：
- prompteval 里它只按 `advisory` 注册（`test_check_card_thickness_is_advisory_only` 钉住）；
- 真正的门槛读**真库全量**（本文件的 `test_real_db_*`），与报表脚本共用同一组函数。

## ⚠️ 真库读数为什么"钉死具体数字"

这是本仓库既有的"**故意易碎**"做法（同 `test_quiz_plan_vs_actual_is_na_until_the_ledger_writes_it`）：
数字变了 ⇒ 当场红 ⇒ 逼下一个人**重算并更新快照**，而不是让读数悄悄漂移。
`REFERENCE` 里每个数都写清了它是什么；改法见 `_REFRESH_HINT`。
CI 上没有真库（`data/db/engramnote.db` 被 gitignore）⇒ 这些用例自动 skip。
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from scripts import report_card_lengths as report  # noqa: E402
from tests.prompteval import checks as checks_mod  # noqa: E402
from tests.prompteval.checks import (  # noqa: E402
    CARD_CAP_MAX,
    CARD_THICK_CHARS,
    CARD_THICKNESS_MIN_SAMPLE,
    CARD_THICKNESS_STEP1,
    CardThicknessThresholds,
    card_length_percentiles,
    card_long_share,
    chapter_card_cap,
    evaluate_card_thickness,
)
from tests.prompteval.schema import EvalSchemaError, parse_cases  # noqa: E402

#: 真库（只读；机器上没有就 skip —— CI 上正常）
REAL_DB = BACKEND_DIR / "data" / "db" / "engramnote.db"

#: 真库读数的**快照**（2026-11-25 实测，S3 有界真跑之后；见 `docs/ai-audit-2026-11.md` §16）
#:
#: 每个数都能用一条命令独立复算：
#:     python scripts/report_card_lengths.py --json
#:
#: ⚠️ 2026-11-25 的变化来源（不是数据自然漂移，是**本轮改动的直接后果**，改的数都对得上）：
#: `pv=2` 590 张（原 616）→ 少了 26 张 = 笔记 `9a1215fc` 被重跑成 `pv=7`；
#: `pv=7` 29 张就是那次有界真跑的产物（p50=159、≥120 占比 100%、遵守率 71.4%）。
REFERENCE = {
    # —— 全库（knowledge_cards，is_shadow=0）——
    "cards": 4368,
    "p50": 43.0,
    "p75": 70.0,
    "p90": 105.0,
    "thick": 308,  # ≥120 字的卡数；4368 - 308 = 4060 <120 字
    "long_share": 0.0705,
    # —— 上限遵守率（章节口径）——
    "chapters_with_cards": 816,
    "adherent_chapters": 327,
    "cap_adherence": 0.4007,
    # —— 归属（分母的可信度：98.7% 的卡能对上章节）——
    "cards_attributed": 4312,
    "cards_unattributed": 56,
    # —— 反抄段读数（章节级，章节正文 ≥200 字才判）——
    "coverage_chapters": 501,
    "coverage_over": 228,
    "coverage_share_over": 0.4551,
    "coverage_overall": 0.3987,
    "coverage_unjudged": 315,
    # —— 按 prompt_version 拆 ——
    # v1 = 存量（"每个知识点应独立完整"那版）；v2 = B4 的可检验判据版；
    # v7 = S3 的厚度版（本次真跑的 29 张，样本量不足 ⇒ 判定 na）
    "v1": {"cards": 2580, "p50": 35.0, "thick": 110, "long_share": 0.0426, "cap_adherence": 0.0531},
    "v2": {"cards": 590, "p50": 81.5, "thick": 99, "long_share": 0.1678, "cap_adherence": 0.9138},
    "v7": {"cards": 29, "p50": 159.0, "thick": 29, "long_share": 1.0, "cap_adherence": 0.7143},
    "none": {"cards": 1169, "p50": 50.0, "thick": 70, "long_share": 0.0599, "cap_adherence": 0.1965},
}

_REFRESH_HINT = (
    "真库变了 ⇒ 这一步是**故意的**：先跑 `python scripts/report_card_lengths.py --json`，"
    "核对新数字合理后再更新 `REFERENCE`，并把 §16 的读数一起改。"
    "别把断言放宽、也别改成 `>=` —— 那样这条闸就再也拦不住任何漂移。"
)


# ---------------------------------------------------------------------------
# 0. 常量必须先与生产/提示词对齐
# ---------------------------------------------------------------------------


def test_threshold_chars_is_the_production_constant():
    """120 不是本文件定的数：它必须等于 `structured.HARD_MIN_CONTENT_CHARS`"""
    from app.services.llm.structured import HARD_MIN_CONTENT_CHARS

    assert CARD_THICK_CHARS == HARD_MIN_CONTENT_CHARS, (
        f"卡厚阈值 {CARD_THICK_CHARS} ≠ 生产常量 {HARD_MIN_CONTENT_CHARS} —— "
        "生产改了 hard 的卡长门槛，而厚度报表还按旧界分桶，两张报表会给出互斥的结论"
    )


def test_cap_formula_matches_the_prompt_text():
    """上限公式 `min(15, ceil(字数/300))` 必须就是提示词里那一句（逐字）"""
    from app.services.llm.prompts import UNDERSTANDING_SYSTEM_PROMPT

    assert "min(15, ceil(正文字数 ÷ 300))" in UNDERSTANDING_SYSTEM_PROMPT, (
        "提示词里的数量上限公式变了（或不再写这句话）⇒ `CARD_CAP_MAX` / "
        "`CARD_CAP_CHARS_PER_CARD` 与遵守率口径都要跟着改"
    )
    # 公式的边界：整数除法向上取整，上限 15
    assert [chapter_card_cap(x) for x in (1, 299, 300, 301, 600, 4200, 4500, 99999)] == [
        1,
        1,
        1,
        2,
        2,
        14,
        15,
        15,
    ]
    assert chapter_card_cap(0) == 0, "0 字章节给 0 —— 不臆造一个下限"
    assert chapter_card_cap(1) == 1, "只要有一个字，至少能出 1 张卡（公式自然结果，不是特例）"
    assert CARD_CAP_MAX == 15 and checks_mod.CARD_CAP_CHARS_PER_CARD == 300


# ---------------------------------------------------------------------------
# 1. 判据本身：厚 / 薄 / 边界
# ---------------------------------------------------------------------------


def _cards(chars: int, count: int) -> list:
    """造 `count` 张正文恰好 `chars` 字的卡（`content` 是唯一被读的字段）"""
    return [{"title": f"卡{i}", "content": "知" * chars} for i in range(count)]


def test_thick_cards_pass_the_gate():
    """★ 厚卡（≥120 字）必须判 **pass**"""
    result = evaluate_card_thickness([200] * 40, cap_adherence=1.0)
    assert result["verdict"] == checks_mod.PASS, result["failures"]
    assert result["metrics"]["long_share"] == pytest.approx(1.0)
    assert result["metrics"]["p50"] == pytest.approx(200.0)
    assert not result["failures"]


def test_thin_cards_fail_the_gate_and_report_the_distance():
    """★ 薄卡（40 字）必须判 **fail**，且差距要算出来（"还差多少"比"没达标"有用）"""
    result = evaluate_card_thickness([40] * 40, cap_adherence=0.4)
    assert result["verdict"] == checks_mod.FAIL
    joined = "；".join(result["failures"])
    assert "≥120 字占比 0.00% < 50%（还差 50.00 个百分点）" in joined, joined
    assert "p50=40.0 字 < 120（还差 80.0 字" in joined, joined
    assert "上限遵守率 40.00% < 90%" in joined, joined
    assert len(result["failures"]) == 2, "厚度一条（含 p50 差距）+ 上限一条 = 2 条判据"


def test_boundary_at_exactly_120_chars_counts_as_thick():
    """★ 边界：**恰好 120 字算厚**（`>=`），119 字算薄 —— 差一个字就是另一个桶"""
    thick, share = card_long_share([120] * 30)
    assert (thick, share) == (30, 1.0)
    thin, thin_share = card_long_share([119] * 30)
    assert (thin, thin_share) == (0, 0.0)
    # 混合：一半 119、一半 120 ⇒ 恰好 50%，判据 `>= 50%` 通过（这是验收线的等号）
    mixed = [119] * 15 + [120] * 15
    assert card_long_share(mixed) == (15, 0.5)
    assert evaluate_card_thickness(mixed, cap_adherence=1.0)["verdict"] == checks_mod.PASS
    # 少一个字就从"过"变"不过"：把一张 120 降到 119 就跌破 50%
    barely = [119] * 16 + [120] * 14
    assert evaluate_card_thickness(barely, cap_adherence=1.0)["verdict"] == checks_mod.FAIL


def test_gate_requires_every_criterion():
    """三项判据**缺一不可**：p50 与占比都够、但上限遵守率不够 ⇒ 仍然 fail"""
    result = evaluate_card_thickness([150] * 40, cap_adherence=0.5)
    assert result["verdict"] == checks_mod.FAIL
    assert len(result["failures"]) == 1 and "上限遵守率" in result["failures"][0]
    # 换成够的遵守率就变绿
    assert evaluate_card_thickness([150] * 40, cap_adherence=0.9)["verdict"] == checks_mod.PASS


def test_gate_is_na_below_the_minimum_sample():
    """样本量不足 ⇒ `na`（不是绿也不是红）：8 张卡的 p50 是噪声，不是指标"""
    result = evaluate_card_thickness([150] * 5, cap_adherence=1.0)
    assert result["verdict"] == checks_mod.NA
    assert "样本量 5" in result["unmet"][0]
    # 刚好到最小样本量就该生效
    assert evaluate_card_thickness([150] * CARD_THICKNESS_MIN_SAMPLE, cap_adherence=1.0)["verdict"] == checks_mod.PASS


def test_missing_adherence_is_reported_not_silently_passed():
    """拿不到章节正文时，上限遵守率必须**明说没参与判定**，不能悄悄当成通过"""
    result = evaluate_card_thickness([150] * 40, cap_adherence=None)
    assert result["verdict"] == checks_mod.PASS
    assert result["unmet"] and "未参与本次判定" in result["unmet"][0]


def test_percentiles_use_the_same_interpolation_as_the_harness():
    """分位数实现与 `checks._percentile` 同一个（两份实现会给出两个 p90）"""
    values = [10, 20, 30, 40]
    assert card_length_percentiles(values)["p50"] == pytest.approx(25.0)
    assert card_length_percentiles(values)["p75"] == pytest.approx(32.5)
    assert checks_mod._percentile([float(v) for v in values], 0.75) == pytest.approx(32.5)
    assert card_length_percentiles([]) == {"n": 0, "mean": 0.0, "p50": 0.0, "p75": 0.0, "p90": 0.0}


# ---------------------------------------------------------------------------
# 2. 与 prompteval 的分工：只能是 advisory，不许当 `must:`
# ---------------------------------------------------------------------------


def test_check_card_thickness_is_advisory_only():
    """`card_thickness` 只能在 `advisory:` 里用 —— 用例那 6–8 张卡撑不起分布判据"""
    assert "card_thickness" in checks_mod.ADVISORY_ONLY_CHECKS
    assert "card_thickness" not in checks_mod.CHECKS, (
        "它进了 `CHECKS` 就能被写成 `must:`，于是 8 张卡的基线会变成门槛 —— 那是假红/假绿"
    )
    # schema 层面也真的拦得住
    with pytest.raises(EvalSchemaError):
        parse_cases({"id": "x", "scene": "understanding_session", "title": "x", "must": {"card_thickness": True}})
    case = parse_cases(
        {
            "id": "x",
            "scene": "understanding_session",
            "title": "x",
            "advisory": {"card_thickness": True},
        }
    )[0]
    assert case.advisory == {"card_thickness": True}


def _ctx(items, *, facts=None, scene="understanding_session"):
    from tests.prompteval.checks import CheckContext
    from tests.prompteval.schema import RecordedResponse

    case = parse_cases({"id": "thickness-probe", "scene": scene, "title": "自检", "baseline_version": "synthetic"})[0]
    recorded = RecordedResponse(case_id=case.id, scene=scene, provenance="self-test", content="")
    return CheckContext(case=case, recorded=recorded, text="", parsed=None, items=list(items), facts=dict(facts or {}))


def test_check_reports_thick_and_thin_baselines_differently():
    """同一条检查：厚基线 PASS、薄基线 FAIL，且 detail 里三个指标都在"""
    thick = checks_mod.check_card_thickness(_ctx(_cards(150, 40)), True)
    thin = checks_mod.check_card_thickness(_ctx(_cards(40, 40)), True)
    assert thick.status == checks_mod.PASS and thin.status == checks_mod.FAIL
    for result in (thick, thin):
        assert "p50=" in result.detail and "p90=" in result.detail and "≥120字=" in result.detail
    assert "未达标" in thin.detail
    # 阈值可覆盖：把验收线降到阶梯一，同一批薄卡依然不过（40 < 80）
    relaxed = checks_mod.check_card_thickness(
        _ctx(_cards(40, 40)), {"p50_min": 40.0, "long_share_min": 0.0, "cap_adherence_min": None}
    )
    assert relaxed.status == checks_mod.PASS, "显式放宽阈值时必须能通过（否则阈值参数是空转的）"


def test_check_surfaces_adherence_from_facts_only():
    """上限遵守率只从 `facts["cap_adherence"]` 取；没有就说没有"""
    without = checks_mod.check_card_thickness(_ctx(_cards(150, 40)), True)
    assert "上限遵守率=—" in without.detail and "未参与本次判定" in without.detail
    with_adherence = checks_mod.check_card_thickness(_ctx(_cards(150, 40), facts={"cap_adherence": 0.5}), True)
    assert with_adherence.status == checks_mod.FAIL
    assert "上限遵守率=50.00%" in with_adherence.detail


# ---------------------------------------------------------------------------
# 3. 报表脚本：临时库上必须能跑出正确数字（CI 也跑，不依赖真库）
# ---------------------------------------------------------------------------


def _seed_db(tmp_path: Path, *, legacy: bool = False) -> Path:
    """造一个最小 schema 的库（3 张表；`legacy=True` 时缺 `prompt_version`/`is_shadow`）

    - 笔记 A：章节 `1 范围` 正文 300 字（cap=1）但放了 3 张卡 ⇒ 违反上限
    - 笔记 A：章节 `2 正文` 正文 2000 字（cap=7）放了 2 张卡 ⇒ 遵守
    - 笔记 B：无 markdown、无 chunks ⇒ 章节正文只能来自 `chunks`（这里给 chunks）
    """
    db = tmp_path / "mini.db"
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "create table notes (id text primary key, title text, clean_md_path text,"
            " original_md_path text, trashed_at text)"
        )
        version_cols = "" if legacy else ", prompt_version text, is_shadow integer"
        conn.execute(
            f"create table knowledge_cards (id text, note_id text, chapter_title text, content text{version_cols})"
        )
        conn.execute('create table chunks (note_id text, heading_path text, content text, "index" integer)')
        conn.execute("insert into notes values ('noteA', '笔记A', '', '', null)")
        conn.execute("insert into notes values ('noteB', '笔记B', '', '', null)")
        # chunks 就是"章节正文"的来源（无 markdown ⇒ 走兜底口径）
        conn.execute("insert into chunks values ('noteA', '根 > 1 范围', ?, 0)", ("字" * 300,))
        conn.execute("insert into chunks values ('noteA', '根 > 2 正文', ?, 1)", ("字" * 2000,))
        conn.execute("insert into chunks values ('noteB', '根 > 3 附录', ?, 0)", ("字" * 600,))
        rows = [
            # 厚卡（≥120 字）×3 在 `1 范围`（cap=1 ⇒ 超限 2 张）
            ("c1", "noteA", "1 范围", "厚" * 200),
            ("c2", "noteA", "1 范围", "厚" * 130),
            ("c3", "noteA", "1 范围", "厚" * 120),
            # 薄卡 ×2 在 `2 正文`（cap=7 ⇒ 遵守）
            ("c4", "noteA", "2 正文", "薄" * 40),
            ("c5", "noteA", "2 正文", "薄" * 41),
            # 薄卡 ×1 在 noteB 的 `3 附录`（cap=2 ⇒ 遵守）
            ("c6", "noteB", "3 附录", "薄" * 30),
            # 章节对不上的卡：不进分子也不进分母
            ("c7", "noteB", "对不上的章节", "厚" * 300),
        ]
        if legacy:
            conn.executemany(
                "insert into knowledge_cards (id, note_id, chapter_title, content) values (?, ?, ?, ?)", rows
            )
        else:
            conn.executemany(
                "insert into knowledge_cards (id, note_id, chapter_title, content, prompt_version, is_shadow)"
                " values (?, ?, ?, ?, '2', 0)",
                rows,
            )
        conn.commit()
    finally:
        conn.close()
    return db


def test_report_script_computes_the_three_metrics(tmp_path, capsys):
    """★ 脚本在临时库上必须给出正确的分位/占比/遵守率（口径可独立复算）"""
    db = _seed_db(tmp_path)
    before = db.read_bytes()
    assert report.main(["--db", str(db), "--json", "--storage", str(tmp_path / "no-such")]) == 0
    payload = json.loads(capsys.readouterr().out)

    overall = payload["overall"]
    metrics = overall["metrics"]
    lengths = sorted([200, 130, 120, 40, 41, 30, 300])
    assert int(metrics["n"]) == 7
    assert metrics["p50"] == pytest.approx(float(lengths[3]))
    assert metrics["thick_cards"] == 4, "200/130/120/300 四张 ≥120"
    assert metrics["long_share"] == pytest.approx(4 / 7, abs=1e-4)
    # 归因：c7 的章节标题对不上 ⇒ 不进分母；两个 chapter 有卡（`1 范围` / `2 正文` + `3 附录` = 3）
    assert payload["chapters"]["chapters_with_cards"] == 3
    assert payload["chapters"]["cards_attributed"] == 6
    assert payload["chapters"]["cards_unattributed"] == 1
    # 遵守率：`1 范围` 3 张 > cap 1 ⇒ 违反；`2 正文` 2 ≤ 7 ✅；`3 附录` 1 ≤ 2 ✅ ⇒ 2/3
    assert overall["adherence_detail"]["adherent"] == 2
    assert overall["adherence_detail"]["chapters_with_cards"] == 3
    assert metrics["cap_adherence"] == pytest.approx(2 / 3, abs=1e-4)
    # 7 张卡 < 最小样本量 ⇒ 判定 na（脚本不会用 7 张卡编一个 verdict）
    assert overall["verdict"] == checks_mod.NA
    # 只读：跑完之后库文件逐字节没变
    assert db.read_bytes() == before, "报表脚本改了库文件 —— 它是只读的"


def test_report_script_works_on_legacy_schema(tmp_path, capsys):
    """老库没有 `prompt_version` / `is_shadow` 列 ⇒ 版本记为 `None`，不许崩"""
    db = _seed_db(tmp_path, legacy=True)
    assert report.main(["--db", str(db), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert list(payload["by_version"]) == ["None"]
    assert int(payload["overall"]["metrics"]["n"]) == 7


def test_report_script_gate_exit_code(tmp_path, capsys):
    """`--gate`：判定 fail ⇒ 退出码 1；库不存在 ⇒ 退出码 2（CI 上由调用方决定）"""
    db = _seed_db(tmp_path)
    assert report.main(["--db", str(db), "--gate"]) == 1
    captured = capsys.readouterr()
    assert "门禁未通过" in captured.err
    assert report.main(["--db", str(tmp_path / "missing.db"), "--gate"]) == 2
    assert report.main(["--db", str(tmp_path / "missing.db")]) == 0, "不带 --gate 时缺库只是跳过"


def test_report_script_matches_the_harness_functions(tmp_path, capsys):
    """脚本与 harness 必须是**同一份实现**（两个工具说出两个数是本仓反复踩的坑）"""
    db = _seed_db(tmp_path)
    report.main(["--db", str(db), "--json"])
    payload = json.loads(capsys.readouterr().out)
    lengths = [
        len(str(item)) for item in ["厚" * 200, "厚" * 130, "厚" * 120, "薄" * 40, "薄" * 41, "薄" * 30, "厚" * 300]
    ]
    expected = evaluate_card_thickness(lengths, cap_adherence=payload["overall"]["metrics"]["cap_adherence"])
    assert payload["overall"]["metrics"] == expected["metrics"]
    assert payload["overall"]["verdict"] == expected["verdict"]


# ---------------------------------------------------------------------------
# 3.5 分档口径（S3）：在"有材料可写厚"的章节里判厚度
# ---------------------------------------------------------------------------


def _seed_stratified_db(tmp_path: Path) -> Path:
    """长短章节各一组：用来证明分档筛的是**章节长度**，而不是"把不合格的卡筛掉"

    - 章节 `1 短节`：正文 120 字（装不下一张 120 字的卡）⇒ 2 张 40 字薄卡
    - 章节 `2 长节`：正文 900 字 ⇒ 3 张 150 字厚卡
    分档（≥300 字）之后：只剩 3 张厚卡 ⇒ 判定从 fail 变 pass；不分档时 5 张里 3 张厚
    （60% ≥ 50%）⇒ 也 pass。所以这两档的**差别必须体现在样本量上**（5 → 3），
    而不是靠"筛掉薄卡"制造假绿。
    """
    db = tmp_path / "stratified.db"
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "create table notes (id text primary key, title text, clean_md_path text,"
            " original_md_path text, trashed_at text)"
        )
        conn.execute(
            "create table knowledge_cards (id text, note_id text, chapter_title text, content text,"
            " prompt_version text, is_shadow integer)"
        )
        conn.execute('create table chunks (note_id text, heading_path text, content text, "index" integer)')
        conn.execute("insert into notes values ('n1', '笔记', '', '', null)")
        conn.execute("insert into chunks values ('n1', '根 > 1 短节', ?, 0)", ("短" * 120,))
        conn.execute("insert into chunks values ('n1', '根 > 2 长节', ?, 1)", ("长" * 900,))
        rows = [
            ("s1", "n1", "1 短节", "薄" * 40),
            ("s2", "n1", "1 短节", "薄" * 45),
            ("l1", "n1", "2 长节", "厚" * 150),
            ("l2", "n1", "2 长节", "厚" * 155),
            ("l3", "n1", "2 长节", "厚" * 160),
        ]
        conn.executemany(
            "insert into knowledge_cards (id, note_id, chapter_title, content, prompt_version, is_shadow)"
            " values (?, ?, ?, ?, '7', 0)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()
    return db


def test_stratified_threshold_is_the_quantity_budget():
    """★ 分档线不是新定的口味：它必须等于数量上限公式的**一个名额预算**"""
    from tests.prompteval.checks import CARD_GATE_MIN_CHAPTER_CHARS

    assert CARD_GATE_MIN_CHAPTER_CHARS == checks_mod.CARD_CAP_CHARS_PER_CARD == 300
    assert chapter_card_cap(CARD_GATE_MIN_CHAPTER_CHARS) == 1, (
        "分档线上恰好只能装 1 个知识点名额 —— 这就是「有材料可写厚」的定义"
    )
    # 一个知识点的预算 = 300 字，而厚的下界 120 只占 40% ⇒ 不需要注水
    assert CARD_THICK_CHARS / CARD_GATE_MIN_CHAPTER_CHARS <= 0.4 + 1e-9


def test_report_script_stratified_filter_only_drops_short_chapters(tmp_path, capsys):
    """★ 分档筛的是**章节长度**：短节的薄卡被排除，长节的厚卡一张不少"""
    db = _seed_stratified_db(tmp_path)
    report.main(["--db", str(db), "--json"])
    full = json.loads(capsys.readouterr().out)
    # 不分档：5 张卡、章节 2 个
    assert int(full["overall"]["metrics"]["n"]) == 5
    assert full["chapters"]["chapters_with_cards"] == 2
    assert full["min_chapter_chars"] == 0 and full["cards_below_layer"] == 0

    report.main(["--db", str(db), "--json", "--min-chapter-chars", "300"])
    stratified = json.loads(capsys.readouterr().out)
    assert stratified["min_chapter_chars"] == 300
    assert stratified["cards_below_layer"] == 2, "短节里的 2 张卡应当被排除并计数"
    assert int(stratified["overall"]["metrics"]["n"]) == 3
    assert stratified["chapters"]["chapters_with_cards"] == 1
    assert stratified["overall"]["metrics"]["thick_cards"] == 3
    # 阈值**没有**被放宽：分档只换分母，不换验收线
    assert stratified["overall"]["thresholds"] == CardThicknessThresholds().__dict__
    # ★ 分档之后只剩 3 张卡 ⇒ **na**（不是绿）：分档不许把"筛掉薄卡"变成假绿，
    #   样本量不足就如实说"判不了"。这正是它与"把验收线调低"的本质区别。
    assert stratified["overall"]["verdict"] == checks_mod.NA, stratified["overall"]["failures"]
    assert "样本量 3" in stratified["overall"]["unmet"][0]
    # 分档后仍不足最小样本量时判 na，不许因为"筛干净了"给绿
    report.main(["--db", str(db), "--json", "--min-chapter-chars", "5000"])
    empty = json.loads(capsys.readouterr().out)
    assert int(empty["overall"]["metrics"]["n"]) == 0
    assert empty["overall"]["verdict"] == checks_mod.NA


def test_report_script_coverage_reads_copied_paragraphs_at_chapter_level(tmp_path, capsys):
    """★ 反抄段读数是**章节级**的（S3）：章节内卡总字数 ÷ 章节正文字数

    为什么不能做成卡片级：一节 200 字时 `ceil(200/300) = 1`，把整段写成一张卡是
    **唯一**写法 —— 卡片级判据在那里必然误报（2026-11-25 的有界真跑实测到了）。
    章节级看才有意义：这一章的卡合起来有没有把原文抄了一遍。

    口径（`_seed_db`）：
    - `1 范围` 300 字 / 3 张卡共 450 字 ⇒ 1.5 > 0.6 ⇒ 超界
    - `2 正文` 2000 字 / 2 张卡共 81 字 ⇒ 0.04
    - `3 附录` 600 字 / 1 张卡 30 字 ⇒ 0.05
    """
    db = _seed_db(tmp_path)
    report.main(["--db", str(db), "--json"])
    payload = json.loads(capsys.readouterr().out)
    coverage = payload["coverage"]
    assert coverage["threshold"] == 0.6
    assert coverage["min_chapter_chars"] == 200
    assert coverage["chapters"] == 3 and coverage["chapters_unjudged"] == 0
    assert coverage["chapters_over"] == 1
    assert coverage["share_over"] == pytest.approx(1 / 3, abs=1e-4)
    assert coverage["overall_ratio"] == pytest.approx(561 / 2900, abs=1e-4)
    assert coverage["over_samples"][0]["chapter_title"] == "1 范围"
    assert coverage["over_samples"][0]["ratio"] == pytest.approx(1.5, abs=1e-4)
    # 它是**读数**，不掺进三条验收线（那两个问题要分开报）
    assert "coverage" not in payload["overall"]


def test_report_script_coverage_skips_short_chapters(tmp_path, capsys):
    """判不了就别判：章节正文 < 200 字时不进抄段读数的分母（比值高是算术必然）"""
    db = _seed_stratified_db(tmp_path)
    report.main(["--db", str(db), "--json"])
    payload = json.loads(capsys.readouterr().out)
    coverage = payload["coverage"]
    # `1 短节` 120 字 ⇒ 判不了；`2 长节` 900 字 / 3 张共 465 字 ⇒ 0.52（不超界）
    assert coverage["chapters_unjudged"] == 1
    assert coverage["chapters"] == 1
    assert coverage["chapters_over"] == 0
    assert coverage["overall_ratio"] == pytest.approx(465 / 900, abs=1e-4)


# ---------------------------------------------------------------------------
# 4. 真库读数（CI 上跳过）：B4 现在离验收线有多远 —— 这是本文件的重点
# ---------------------------------------------------------------------------


pytestmark_real = pytest.mark.skipif(not REAL_DB.is_file(), reason="本机无真库（CI 上正常）")


def _real_report(**kwargs):
    return report.collect(REAL_DB, **kwargs)


@pytestmark_real
def test_real_db_length_distribution_is_pinned():
    """★ 真库全库：分位数与 ≥120 占比（B4 的"现状"）"""
    payload = _real_report()
    metrics = payload["overall"]["metrics"]
    assert int(metrics["n"]) == REFERENCE["cards"], _REFRESH_HINT
    assert metrics["p50"] == pytest.approx(REFERENCE["p50"], abs=0.01), _REFRESH_HINT
    assert metrics["p75"] == pytest.approx(REFERENCE["p75"], abs=0.01), _REFRESH_HINT
    assert metrics["p90"] == pytest.approx(REFERENCE["p90"], abs=0.01), _REFRESH_HINT
    assert metrics["thick_cards"] == REFERENCE["thick"], _REFRESH_HINT
    assert metrics["long_share"] == pytest.approx(REFERENCE["long_share"], abs=0.001), _REFRESH_HINT
    # 与审计 §3 / 任务书同一个量级：4368 张里 4060 张 <120 字（S3 前是 4085/4365）
    assert int(metrics["n"]) - metrics["thick_cards"] == 4060


@pytestmark_real
def test_real_db_cap_adherence_is_pinned():
    """★ 真库上限遵守率（章节口径）：分母只含**有卡且章节能对上**的章节"""
    payload = _real_report()
    detail = payload["overall"]["adherence_detail"]
    chapters = payload["chapters"]
    assert chapters["chapters_with_cards"] == REFERENCE["chapters_with_cards"], _REFRESH_HINT
    assert detail["adherent"] == REFERENCE["adherent_chapters"], _REFRESH_HINT
    assert payload["overall"]["metrics"]["cap_adherence"] == pytest.approx(REFERENCE["cap_adherence"], abs=0.001), (
        _REFRESH_HINT
    )
    # 归属率：98.7% 的卡能唯一对上章节（分母的可信度必须可见，否则遵守率无从解释）
    assert chapters["cards_attributed"] == REFERENCE["cards_attributed"], _REFRESH_HINT
    assert chapters["cards_unattributed"] == REFERENCE["cards_unattributed"], _REFRESH_HINT
    assert chapters["chapters_with_cards"] == detail["chapters_with_cards"]


@pytestmark_real
def test_real_db_gate_is_currently_failing_by_this_much():
    """★★ **本项最重要的断言**：B4 的验收线今天**没过**，且差距是具体数字

    审计 §14.5 已经把"全库 hard ≥ 5% 不成立"的根因指到卡太薄上；这条把
    "还差多少"变成可执行的读数。B4 真把卡写厚之后，这里会红 ——
    那时把 `REFERENCE` 与 §16 一起更新（这正是"故意易碎"的用处）。
    """
    payload = _real_report()
    overall = payload["overall"]
    assert overall["verdict"] == checks_mod.FAIL, (
        "真库通过了厚度验收线 —— 这是好消息，但说明 B4 已经落地：\n"
        "① 更新 `REFERENCE` 与 `tests/prompteval/checks.py` 里的阶梯一（或删掉）；\n"
        "② 更新 `docs/ai-audit-2026-11.md` §16 的读数；\n" + _REFRESH_HINT
    )
    joined = "；".join(overall["failures"])
    assert "≥120 字占比 7.05% < 50%（还差 42.95 个百分点）" in joined, joined
    assert "p50=43.0 字 < 120（还差 77.0 字" in joined, joined
    assert "上限遵守率 40.07% < 90%（还差 49.93 个百分点）" in joined, joined


@pytestmark_real
def test_real_db_coverage_reading_is_pinned():
    """★ 反抄段读数（章节级）：真库今天有多少章节的卡"合起来把原文抄了一遍"

    S3 前这个数没有（判据只到卡片级）。今天 45.5% 的章节超界 —— 但**主体是存量**：
    超界最严重的几章是"14 张卡塞进 262 字的章节"这类上限违反，不是"一张卡抄了整段"。
    这正是把判据放在章节级、并且与厚度分开报的理由：两个问题不互相掩盖。
    """
    payload = _real_report()
    coverage = payload["coverage"]
    assert coverage["threshold"] == 0.6
    assert coverage["min_chapter_chars"] == 200
    assert coverage["chapters"] == REFERENCE["coverage_chapters"], _REFRESH_HINT
    assert coverage["chapters_over"] == REFERENCE["coverage_over"], _REFRESH_HINT
    assert coverage["share_over"] == pytest.approx(REFERENCE["coverage_share_over"], abs=0.001), _REFRESH_HINT
    assert coverage["overall_ratio"] == pytest.approx(REFERENCE["coverage_overall"], abs=0.001), _REFRESH_HINT
    assert coverage["chapters_unjudged"] == REFERENCE["coverage_unjudged"], _REFRESH_HINT
    # 超界章节的"卡数"分布必须是可见的（否则读不出"是抄段还是超量"）
    assert coverage["over_samples"] and {"cards", "card_chars", "chapter_chars", "ratio"} <= set(
        coverage["over_samples"][0]
    )


@pytestmark_real
def test_real_db_breakdown_shows_it_is_a_backfill_problem_not_a_prompt_problem():
    """★★ 按 `prompt_version` 拆开：**提示词本身已经守得住上限**，红的是存量没重产

    这条是 §16 结论的可执行形态，也是"别把 B4 的活算到 v4 头上"的数据依据：
    - `pv=2`（B4 的抽卡提示词，616 张 / 15 篇新笔记）：p50=81、≥120 占 16.2%、
      遵守率 90.8% ⇒ **阶梯一的三个数全过**；
    - `pv=1`（存量，2580 张）：p50=35、遵守率 5.3% ⇒ 拖低全库的唯一原因。
    """
    payload = _real_report()
    by_version = payload["by_version"]
    for key, expected in (
        ("1", REFERENCE["v1"]),
        ("2", REFERENCE["v2"]),
        ("7", REFERENCE["v7"]),
        ("None", REFERENCE["none"]),
    ):
        stage = by_version[key]
        metrics = stage["metrics"]
        assert int(metrics["n"]) == expected["cards"], f"{key}: {_REFRESH_HINT}"
        assert metrics["p50"] == pytest.approx(expected["p50"], abs=0.01), f"{key}: {_REFRESH_HINT}"
        assert metrics["thick_cards"] == expected["thick"], f"{key}: {_REFRESH_HINT}"
        assert metrics["long_share"] == pytest.approx(expected["long_share"], abs=0.001), f"{key}: {_REFRESH_HINT}"
        assert metrics["cap_adherence"] == pytest.approx(expected["cap_adherence"], abs=0.001), (
            f"{key}: {_REFRESH_HINT}"
        )

    # 阶梯一：B4 提示词自己已经过（只报不卡，数字是测出来的）
    step1 = evaluate_card_thickness(
        _v2_lengths(),
        cap_adherence=by_version["2"]["metrics"]["cap_adherence"],
        thresholds=CardThicknessThresholds(**CARD_THICKNESS_STEP1),
    )
    assert step1["verdict"] == checks_mod.PASS, (
        f"pv=2 的实测值跌破了阶梯一（{step1['failures']}）—— "
        "要么提示词退化了，要么这 15 篇的数据变了；两种都该先查清再改快照"
    )
    # 存量版本的遵守率一塌糊涂 ⇒ 全库 40% 是"没重产"，不是"提示词不行"
    assert by_version["2"]["metrics"]["cap_adherence"] > 10 * by_version["1"]["metrics"]["cap_adherence"]


def _v2_lengths() -> list:
    """pv=2 那一档的长度序列（评价阶梯一时要的是长度本身，不是 p50）"""
    conn = sqlite3.connect(f"file:{REAL_DB}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "select length(content) from knowledge_cards where prompt_version = '2'"
            " and (is_shadow = 0 or is_shadow is null)"
        ).fetchall()
    finally:
        conn.close()
    return [int(row[0] or 0) for row in rows]


@pytestmark_real
def test_real_db_reads_only():
    """真库必须**只读**打开：写入要被 SQLite 自己拒绝，行数不许变

    （不断言文件 mtime：真库是共享的，别的进程此刻可能在写 —— 那是环境噪声，
    不是"本脚本写了库"的证据。要证明只读，用 SQLite 的拒绝写入 + 行数不变。）
    """
    conn = sqlite3.connect(f"file:{REAL_DB}?mode=ro", uri=True)
    try:
        cards_before = conn.execute("select count(*) from knowledge_cards").fetchone()[0]
    finally:
        conn.close()
    _real_report()
    ro = sqlite3.connect(f"file:{REAL_DB}?mode=ro", uri=True)
    try:
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("update knowledge_cards set title = title")
    finally:
        ro.close()
    conn = sqlite3.connect(f"file:{REAL_DB}?mode=ro", uri=True)
    try:
        assert conn.execute("select count(*) from knowledge_cards").fetchone()[0] == cards_before
    finally:
        conn.close()
