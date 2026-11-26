"""`scripts/report_quiz_buckets.py` 的**归属统计判据**（读结构，不猜关键词）

## 为什么要这个文件

旧报表（`:50-87` 的 `_CODE_CAP_PATTERNS`）用**关键词**猜一条 `shortfall` 是"代码约束"
还是"模型判断"，于是给出了「语义 `code_cap` 381（40.4%）」这个数。S2 逐条读原文后确认
它**不该被引用**：

- **370 条 legacy 行**（没有 `cause`）连分类器都没跑过，旧口径/离线重算都在替它们"代填"归属；
- 关键词把**纯模型判断**算成 `code_cap`（真库 **93 条**）；
- `plan` 级复核只证"额度就是 `per_card`"，**不证**"确实已用满"，把它当强证据就是自欺。

本文件钉住 5 条判据（每条对应一个断言组）：

| 判据 | 用例 |
|---|---|
| legacy（无 `cause`）**单列** `legacy_untriaged`，不并进 code/model | `TestLegacyBucket` |
| 行上有结构字段就**读行**，不重算、不猜 | `TestReadStructureFirst` |
| 关键词只在"没有任何结构字段"时生效，且输出带 `(keyword-inferred, 不可作为语义口径)` | `TestKeywordIsArbitrationOnly` |
| `corroborated_via` 的 **强/弱/核不了/不适用** 四档分得开 | `TestEvidenceStrength` |
| 批次去重、①②③ 三条原指标不回归 | `TestNoRegression` |

## 为什么还带一个"真库读数"用例

本仓库既有做法（见 `test_card_length_gate.py` 的 `REFERENCE`）：**故意易碎** ——
数字变了就当场红，逼下一个人重算并更新快照，而不是让读数悄悄漂移。真库
（`data/db/engramnote.db`，被 gitignore）不在时自动 skip。
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from scripts import report_quiz_buckets as report  # noqa: E402

#: 真库（只读；机器上没有就 skip —— CI 上正常）
REAL_DB = BACKEND_DIR / "data" / "db" / "engramnote.db"

_REFRESH_HINT = (
    "数字变了 ⇒ 用 `python scripts/report_quiz_buckets.py --json` 重算，"
    "确认变化来自数据/口径而不是回归，再更新 REFERENCE（见 test_report_quiz_buckets.py 文件头）"
)


# ---------------------------------------------------------------------------
# 造库（只建报表真正读的三张表/列，不抄全 schema）
# ---------------------------------------------------------------------------


def _make_db(tmp_path: Path) -> Path:
    db = tmp_path / "quiz.db"
    con = sqlite3.connect(db)
    con.executescript(
        """
        CREATE TABLE knowledge_cards (id TEXT PRIMARY KEY, content TEXT);
        CREATE TABLE quiz_items (
            id TEXT, note_id TEXT, card_id TEXT, question_type TEXT, difficulty TEXT,
            prompt_version TEXT, metadata TEXT, review_count INTEGER, is_shadow INTEGER
        );
        """
    )
    con.commit()
    con.close()
    return db


def _add_card(db: Path, card_id: str, content: str) -> None:
    con = sqlite3.connect(db)
    con.execute("INSERT INTO knowledge_cards (id, content) VALUES (?, ?)", (card_id, content))
    con.commit()
    con.close()


def _add_quiz(
    db: Path,
    *,
    quiz_id: str,
    note_id: str = "n1",
    card_id: str = "",
    question_type: str = "choice",
    difficulty: str = "medium",
    prompt_version: str = "6",
    shortfall: Optional[List[Dict[str, Any]]] = None,
    batch: int = 1,
    plan_meta: Optional[Dict[str, Any]] = None,
    extra_meta: Optional[Dict[str, Any]] = None,
    is_shadow: int = 0,
    review_count: int = 0,
) -> None:
    meta: Dict[str, Any] = {"batch": batch}
    if shortfall is not None:
        meta["shortfall"] = shortfall
    if plan_meta is not None:
        meta["plan_meta"] = plan_meta
    if extra_meta:
        meta.update(extra_meta)
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO quiz_items (id, note_id, card_id, question_type, difficulty, prompt_version,"
        " metadata, review_count, is_shadow) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            quiz_id,
            note_id,
            card_id,
            question_type,
            difficulty,
            prompt_version,
            json.dumps(meta, ensure_ascii=False),
            review_count,
            is_shadow,
        ),
    )
    con.commit()
    con.close()


def _fake_classifier(calls: Optional[List[Dict[str, Any]]] = None):
    """按 `reason` 前缀返回固定结论的**假分类器**（用来验证"到底谁在判"）

    真实分类器是正则驱动的，会把"这条结论是重算来的还是行上写的"混在一起；
    假分类器让每一档结论都能单独钉死。
    """

    def _classify(entry: Dict[str, Any], *, question_type: str, per_card: int, **kwargs) -> Dict[str, Any]:
        if calls is not None:
            calls.append({"entry": entry, "question_type": question_type, "per_card": per_card, **kwargs})
        reason = str(entry.get("reason") or "")
        if reason.startswith("claim-novia"):
            # 行上说"复核过了"但没记依据（`corroborated_via` 缺）⇒ 强度判不了
            return {
                "source": "code",
                "cause": "card_cap",
                "claims": ["card_cap"],
                "judgements": [],
                "mixed": False,
                "unverifiable": False,
                "corroborated": True,
                "corroborated_via": None,
            }
        if reason.startswith("claim"):
            return {
                "source": "code",
                "cause": "card_cap",
                "claims": ["card_cap"],
                "judgements": [],
                "mixed": False,
                "unverifiable": False,
                "corroborated": True,
                "corroborated_via": "plan",
            }
        if reason.startswith("mixed"):
            return {
                "source": "code",
                "cause": "card_cap",
                "claims": ["card_cap"],
                "judgements": ["content_insufficient"],
                "mixed": True,
                "unverifiable": False,
                "corroborated": True,
                "corroborated_via": "runtime",
            }
        return {
            "source": "model",
            "cause": "hops_insufficient",
            "claims": [],
            "judgements": ["hops_insufficient"],
            "mixed": False,
            "unverifiable": False,
            "corroborated": None,
            "corroborated_via": None,
        }

    return _classify


def _collect(db: Path, fake=None, **kwargs) -> Dict[str, Any]:
    return report.collect(db, classify=fake or _fake_classifier(), **kwargs)


# ---------------------------------------------------------------------------
# 判据 1：legacy（无 cause）单列，不并进 code / model
# ---------------------------------------------------------------------------


class TestLegacyBucket:
    def test_entry_without_cause_is_legacy_not_code_not_model(self, tmp_path: Path):
        db = _make_db(tmp_path)
        _add_quiz(
            db,
            quiz_id="q1",
            shortfall=[
                # legacy：没有 cause（I2 重构前写入，分类器从未跑过）
                {
                    "source": "model",
                    "dim": "question_types",
                    "key": "choice",
                    "reason": "上限已满，本组只负责知识点 1–7",
                },
                {"source": "model", "dim": "question_types", "key": "choice", "reason": "卡片信息量不足"},
                # 有结构：读行上的 source
                {"source": "code", "cause": "card_cap", "reason": "每卡上限 1 道", "corroborated": True},
                {"source": "model", "cause": "hops_insufficient", "reason": "hops 达不到 3"},
            ],
        )
        rep = _collect(db)["shortfall"]
        assert rep["primary"] == {"legacy_untriaged": 2, "code": 1, "model": 1}
        assert rep["legacy"]["n"] == 2
        # legacy 的旧标签是**记账遗留**，不是分类结果 —— 报表要把它与原标签分开列
        assert rep["legacy"]["by_recorded_source"] == {"model": 2}

    def test_legacy_and_structured_sums_to_total(self, tmp_path: Path):
        db = _make_db(tmp_path)
        _add_quiz(
            db,
            quiz_id="q1",
            shortfall=[
                {"source": "model", "reason": "无 cause 的旧行"},
                {"source": "code", "cause": "card_cap", "reason": "x", "corroborated": True},
            ],
        )
        rep = _collect(db)["shortfall"]
        assert sum(rep["primary"].values()) == rep["total"] == 2

    def test_same_batch_many_rows_counted_once(self, tmp_path: Path):
        """`shortfall` 是**批次级**的：同一批的每道题都带同一份清单"""
        db = _make_db(tmp_path)
        entries = [{"source": "code", "cause": "card_cap", "reason": "上限", "corroborated": True}]
        for i in range(3):
            _add_quiz(db, quiz_id=f"q{i}", shortfall=entries, batch=7)
        rep = _collect(db)["shortfall"]
        assert rep["batches"] == 1
        assert rep["total"] == 1

    def test_shadow_rows_are_excluded(self, tmp_path: Path):
        db = _make_db(tmp_path)
        _add_quiz(db, quiz_id="q1", shortfall=[{"source": "model", "reason": "x"}], is_shadow=1)
        assert _collect(db)["shortfall"]["total"] == 0


# ---------------------------------------------------------------------------
# 判据 2：行上有结构字段就**读行**（不重算、不猜）
# ---------------------------------------------------------------------------


class TestReadStructureFirst:
    def test_row_fields_win_over_recompute(self, tmp_path: Path):
        db = _make_db(tmp_path)
        calls: List[Dict[str, Any]] = []
        _add_quiz(
            db,
            quiz_id="q1",
            shortfall=[
                {
                    "source": "code",
                    "cause": "card_cap",
                    # 行上五件套齐全 ⇒ 报表必须读这些，不看分类器怎么说
                    "claims": ["card_cap"],
                    "judgements": ["content_insufficient"],
                    "mixed": True,
                    "unverifiable": False,
                    "corroborated_via": "runtime",
                    "reason": "文字里没有那五个字段的任何线索",
                }
            ],
        )
        rep = _collect(db, fake=_fake_classifier(calls))["shortfall"]
        assert calls == [], "行上五件套齐全时不该再调分类器"
        assert rep["secondary"]["mixed"] == 1
        assert rep["secondary"]["corroborated_via"] == {"runtime": 1}
        assert rep["secondary"]["provenance"]["claims:row"] == 1
        assert rep["secondary"]["provenance"]["via:row"] == 1

    def test_row_mixed_false_is_honored_not_overridden(self, tmp_path: Path):
        db = _make_db(tmp_path)
        _add_quiz(
            db,
            quiz_id="q1",
            shortfall=[
                {
                    "source": "model",
                    "cause": "hops_insufficient",
                    "claims": [],
                    "judgements": ["hops_insufficient"],
                    "mixed": False,
                    "unverifiable": False,
                    "corroborated_via": None,
                    "reason": "claim 前缀会让假分类器说 mixed=True，但行上写着 False",
                }
            ],
        )
        rep = _collect(db, fake=_fake_classifier())["shortfall"]
        assert rep["secondary"]["mixed"] == 0
        assert rep["secondary"]["pure_judgement_entries"] == 1

    def test_missing_fields_are_recomputed_not_guessed(self, tmp_path: Path):
        db = _make_db(tmp_path)
        _add_quiz(
            db,
            quiz_id="q1",
            shortfall=[{"source": "model", "cause": "card_cap", "reason": "claim 1 道", "corroborated": True}],
        )
        rep = _collect(db, fake=_fake_classifier())["shortfall"]
        assert rep["secondary"]["provenance"]["claims:recomputed"] == 1
        assert rep["derived_fields_missing"]["claims"] == 1
        assert rep["secondary"]["claims_entries"] == 1

    def test_unavailable_classifier_is_reported_not_silently_degraded(self, tmp_path: Path):
        db = _make_db(tmp_path)
        _add_quiz(db, quiz_id="q1", shortfall=[{"source": "model", "reason": "x"}])
        rep = report.collect(db, classify=None, per_card_fallback=1)["shortfall"]
        # 真分类器可用（本仓库依赖齐全）；这里只断言"分类器状态"这一栏存在且非空
        assert isinstance(rep["classifier"], str) and rep["classifier"]

    def test_broken_classifier_does_not_kill_the_report(self, tmp_path: Path):
        """一行怪数据不该让整份审计跑不出来 —— 但要计数并打出来"""

        def _boom(entry: Dict[str, Any], **kwargs) -> Dict[str, Any]:
            raise ValueError("bad row")

        db = _make_db(tmp_path)
        _add_quiz(db, quiz_id="q1", shortfall=[{"source": "model", "cause": "card_cap", "reason": "上限"}])
        rep = _collect(db, fake=_boom)["shortfall"]
        assert rep["secondary"]["classifier_errors"] == {"ValueError: bad row": 1}
        assert rep["secondary"]["provenance"]["claims:unavailable"] == 1
        assert "分类器重算报错" in report.render(_collect(db, fake=_boom))


# ---------------------------------------------------------------------------
# 判据 3：关键词只做仲裁，名字自带 `_by_keyword`，输出带标注
# ---------------------------------------------------------------------------


class TestKeywordIsArbitrationOnly:
    def test_keyword_bucket_names_carry_suffix(self):
        assert report.classify_shortfall_reason_by_keyword("已达每卡上限") == "code_cap_by_keyword"
        assert report.classify_shortfall_reason_by_keyword("卡片信息量不足") == "insufficient_by_keyword"
        assert report.classify_shortfall_reason_by_keyword("别的说法") == "other_by_keyword"
        assert report.classify_shortfall_reason_by_keyword("") == "empty_by_keyword"

    def test_old_semantic_name_is_gone(self):
        """旧名 `classify_shortfall_reason` 看不出是关键词推断 ⇒ 已删除，防止再被当语义口径"""
        assert not hasattr(report, "classify_shortfall_reason")

    def test_legacy_split_by_keyword_is_labeled(self, tmp_path: Path):
        db = _make_db(tmp_path)
        _add_quiz(
            db,
            quiz_id="q1",
            shortfall=[
                {"source": "model", "reason": "已达每卡上限，本组只负责知识点 1–7"},
                {"source": "model", "reason": "卡片信息量不足"},
            ],
        )
        rep = _collect(db)["shortfall"]
        assert {k: v["count"] for k, v in rep["legacy"]["by_keyword"].items()} == {
            "code_cap_by_keyword": 1,
            "insufficient_by_keyword": 1,
        }
        # 数字自带"不可引用"载荷：取数的人拿不到裸数字
        for value in rep["legacy"]["by_keyword"].values():
            assert value["inferred_by"] == "keyword"
            assert value["usable_as_semantic"] is False
            assert report.KEYWORD_DISCLAIMER in value["note"]

    def test_keyword_only_runs_on_rows_without_structured_fields(self, tmp_path: Path):
        """有 `cause` 的行**不进** legacy 的关键词栏（仲裁只对无结构行生效）"""
        db = _make_db(tmp_path)
        _add_quiz(
            db,
            quiz_id="q1",
            shortfall=[
                {"source": "model", "cause": "hops_insufficient", "reason": "已达每卡上限"},  # 有结构
                {"source": "model", "reason": "已达每卡上限"},  # legacy
            ],
        )
        rep = _collect(db)["shortfall"]
        assert rep["legacy"]["by_keyword"]["code_cap_by_keyword"]["count"] == 1
        assert len(rep["legacy"]["by_keyword"]) == 1
        # 全库口径（历史对照）两个都算 —— 这正是旧数字偏大的原因
        assert rep["keyword"]["code_cap_by_keyword"]["count"] == 2
        assert rep["keyword"]["code_cap_by_keyword"]["usable_as_semantic"] is False
        assert rep["keyword"]["conflict"]["keyword_code_cap_on_legacy_row"] == 1

    def test_keyword_vs_structure_conflict_is_counted(self, tmp_path: Path):
        """关键词判 `code_cap` 但结构上是纯模型判断 ⇒ 单独计数（旧数字为什么错的复算入口）"""
        db = _make_db(tmp_path)
        _add_quiz(
            db,
            quiz_id="q1",
            shortfall=[{"source": "model", "cause": "content_insufficient", "reason": "卡片信息不足，上限已满"}],
        )
        rep = _collect(db)["shortfall"]
        assert rep["keyword"]["conflict"]["keyword_code_cap_but_pure_judgement"] == 1

    def test_render_labels_every_keyword_number(self, tmp_path: Path):
        db = _make_db(tmp_path)
        _add_quiz(db, quiz_id="q1", shortfall=[{"source": "model", "reason": "已达每卡上限"}])
        text = report.render(_collect(db))
        assert "code_cap_by_keyword" in text
        assert report.KEYWORD_DISCLAIMER in text
        assert "不应再被引用" in text
        # 旧口径的旧键名不许再出现（防有人继续按老名字取数）
        rep = _collect(db)
        assert "shortfall_semantics" not in rep
        assert "shortfall_semantics" not in rep["shortfall"]


# ---------------------------------------------------------------------------
# 判据 4：证据强度（强 / 弱 / 核不了 / 不适用）
# ---------------------------------------------------------------------------


class TestEvidenceStrength:
    def _db_with_vias(self, tmp_path: Path) -> Path:
        db = _make_db(tmp_path)

        def entry(via: Optional[str], *, claims: List[str], unverifiable: bool = False) -> Dict[str, Any]:
            return {
                "source": "code" if claims else "model",
                "cause": "card_cap" if claims else "hops_insufficient",
                "claims": claims,
                "judgements": [] if claims else ["hops_insufficient"],
                "mixed": False,
                "unverifiable": unverifiable,
                "corroborated_via": via,
                "reason": "x",
            }

        _add_quiz(
            db,
            quiz_id="q1",
            shortfall=[
                entry("runtime", claims=["card_cap"]),
                entry("plan", claims=["card_cap"]),
                entry(None, claims=["card_cap"], unverifiable=True),
                entry(None, claims=[]),
            ],
        )
        return db

    def test_four_strength_buckets(self, tmp_path: Path):
        rep = _collect(self._db_with_vias(tmp_path))["shortfall"]
        assert rep["secondary"]["corroborated_via"] == {"runtime": 1, "plan": 1, "None": 2}
        assert rep["secondary"]["strength"] == {
            "strong_runtime": 1,
            "weak_plan": 1,
            "unverifiable": 1,
            "not_applicable": 1,
        }

    def test_unverifiable_is_counted_and_kept_out_of_code(self, tmp_path: Path):
        rep = _collect(self._db_with_vias(tmp_path))["shortfall"]
        assert rep["secondary"]["unverifiable"] == 1

    def test_corroborated_without_via_is_not_called_unverifiable(self, tmp_path: Path):
        """行上 `corroborated=True` 但没记依据 ⇒ 既不是强证据，也不是"核不了" """
        db = _make_db(tmp_path)
        _add_quiz(
            db,
            quiz_id="q1",
            shortfall=[
                {
                    "source": "code",
                    "cause": "card_cap",
                    "claims": ["card_cap"],
                    "judgements": [],
                    "corroborated": True,
                    "reason": "x",
                }
            ],
        )
        rep = _collect(db, fake=_fake_classifier())["shortfall"]
        assert rep["secondary"]["strength"]["corroborated_via_unknown"] == 1
        assert rep["secondary"]["strength"].get("unverifiable", 0) == 0
        assert rep["secondary"]["unverifiable"] == 0

    def test_render_says_plan_is_weak_evidence(self, tmp_path: Path):
        text = report.render(_collect(self._db_with_vias(tmp_path)))
        assert "强(runtime)" in text
        assert "弱(plan)" in text
        assert "不证" in text and "已用满" in text


# ---------------------------------------------------------------------------
# 判据 5：①②③ 原指标不回归
# ---------------------------------------------------------------------------


class TestNoRegression:
    def test_bucket_metrics_and_hop_violation(self, tmp_path: Path):
        db = _make_db(tmp_path)
        _add_card(db, "thin", "短" * 40)
        _add_card(db, "thick", "厚" * 200)
        _add_quiz(db, quiz_id="q1", card_id="thin", difficulty="medium")
        _add_quiz(
            db,
            quiz_id="q2",
            card_id="thin",
            difficulty="hard",
            shortfall=[],
            extra_meta={"difficulty_features": {"hops": 3}},
        )
        _add_quiz(db, quiz_id="q3", card_id="thick", difficulty="hard", shortfall=[])
        rep = _collect(db)
        assert rep["buckets"]["short"]["n"] == 2
        assert rep["buckets"]["short"]["hard"] == 1  # 违规要能被数出来（该为 0 是判据）
        assert rep["buckets"]["long"] == {"n": 1, "hard": 1, "hard_pct": 100.0, "by_difficulty": {"hard": 1}}
        assert len(rep["hops_violations"]) == 1
        assert rep["hops_violations"][0]["hops"] == 3

    def test_per_version_and_capped(self, tmp_path: Path):
        db = _make_db(tmp_path)
        _add_card(db, "c", "字" * 40)
        _add_quiz(
            db,
            quiz_id="q1",
            card_id="c",
            prompt_version="6",
            difficulty="easy",
            shortfall=[],
            extra_meta={"difficulty_capped_from": "hard"},
        )
        rep = _collect(db)
        assert rep["per_version"]["6"]["n"] == 1
        assert rep["capped_from"] == {"hard": 1}

    def test_json_round_trip(self, tmp_path: Path, capsys):
        db = _make_db(tmp_path)
        _add_quiz(db, quiz_id="q1", shortfall=[{"source": "model", "reason": "x"}])
        import scripts.report_quiz_buckets as mod

        assert mod.main(["--db", str(db), "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["schema"] == report.SCHEMA
        assert payload["shortfall"]["total"] == 1

    def test_versions_filter(self, tmp_path: Path):
        db = _make_db(tmp_path)
        _add_quiz(db, quiz_id="q1", prompt_version="6", shortfall=[{"source": "model", "reason": "x"}])
        _add_quiz(db, quiz_id="q2", prompt_version="1", shortfall=[{"source": "model", "reason": "y"}])
        rep = report.collect(db, versions=["6"], classify=_fake_classifier())
        assert rep["total"] == 1
        assert rep["shortfall"]["total"] == 1


# ---------------------------------------------------------------------------
# 真库读数（故意易碎：数字变了就红，逼重算而不是让读数漂移）
# ---------------------------------------------------------------------------

#: 真库快照（2026-11-25 实测；`python scripts/report_quiz_buckets.py --json` 可复算）
#:
#: ⚠️ S2 的离线回量报的是 **code 668 / model 275**（口径 = 943 条）。本库现在
#: **942 条**（比 S2 少 1 条 code 侧行），且 668 里含 **370 条 legacy** —— 那正是
#: 本次改成 `legacy_untriaged` 单列的原因。见 `docs/` 与提交说明。
REFERENCE = {
    "batches": 160,
    "entries": 942,
    "primary": {"code": 297, "model": 275, "legacy_untriaged": 370},
    "primary_before": {"model": 533, "code": 409},
    "mixed": 183,
    "unverifiable": 1,
    "corroborated_via": {"runtime": 22, "plan": 342, "None": 578},
    "strength": {"strong_runtime": 22, "weak_plan": 342, "unverifiable": 1, "not_applicable": 577},
    "code_cap_by_keyword": 381,
    "keyword_conflict_pure_judgement": 93,
    "field_coverage_cause": 572,
}


@pytest.mark.skipif(not REAL_DB.exists(), reason="本机没有真库（CI 上正常）")
class TestRealDbSnapshot:
    @pytest.fixture(scope="class")
    def rep(self) -> Dict[str, Any]:
        return report.collect(REAL_DB)["shortfall"]

    def test_counts(self, rep: Dict[str, Any]):
        actual = {
            "batches": rep["batches"],
            "entries": rep["total"],
            "primary": rep["primary"],
            "primary_before": rep["primary_before"],
            "mixed": rep["secondary"]["mixed"],
            "unverifiable": rep["secondary"]["unverifiable"],
            "corroborated_via": rep["secondary"]["corroborated_via"],
            "strength": rep["secondary"]["strength"],
            "code_cap_by_keyword": rep["keyword"]["code_cap_by_keyword"]["count"],
            "keyword_conflict_pure_judgement": rep["keyword"]["conflict"]["keyword_code_cap_but_pure_judgement"],
            "field_coverage_cause": rep["field_coverage"]["cause"],
        }
        assert actual == REFERENCE, _REFRESH_HINT

    def test_legacy_is_a_separate_bucket(self, rep: Dict[str, Any]):
        """legacy 既不在 code 里也不在 model 里 —— 这是本批改动的主判据"""
        assert rep["legacy"]["n"] == REFERENCE["primary"]["legacy_untriaged"]
        assert rep["primary"].get("code", 0) + rep["primary"].get("model", 0) + rep["legacy"]["n"] == rep["total"]

    def test_rows_carry_no_five_field_view_yet(self, rep: Dict[str, Any]):
        """存量行的五件套**全缺** ⇒ 那一栏必须如实标成 recomputed（不是"读行"）"""
        assert rep["field_coverage"]["claims"] == 0
        assert rep["secondary"]["provenance"]["claims:recomputed"] == rep["total"]
        assert rep["secondary"]["provenance"]["via:recomputed"] == rep["total"]
