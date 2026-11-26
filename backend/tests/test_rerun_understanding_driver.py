# -*- coding: utf-8 -*-
"""`scripts/rerun_quiz_questions.py` 的判据层测试（真库重跑驱动器）

## 这一组钉三件事

1. **前后对照的口径**（纯函数 `diff_snapshots` / `judge`）：哪些删除算"用户练过的题
   被删"（⇒ 停手），哪些只是"排过队"（⇒ 只报告）。这两个口径混在一起会得出相反结论：
   真库 1081 行 `ReviewState(quiz)` 里只有 231 行 `review_count>0`。
2. **B1 的复用路径真的保住复习记录**（`promote_shadow_quizzes` 同内容 ⇒ 行不动）——
   这是 2026-11-23 真库验证**给不出**的那条证据：那 3632 道存量题被 v4 全部改写内容，
   一次都没有走到复用分支（实测 `reused=0`），于是"要求证的保护"必须在这里钉。
3. **停手门禁**：`judge()` 的 `reviewed_loss>0` 与四条硬不变量各自都能触发阻断。

## 为什么真库那次只有 0 次复用（不是 bug）

`promote_shadow_quizzes` 的判据是**内容寻址**：旧题指纹 ∈ 影子指纹集合才复用。
v4 对新内容重写题干/答案 ⇒ 指纹全不同 ⇒ 全判 stale（连带删 `ReviewLog` /
`ReviewState(quiz)`）。真库实测（`5ea5d3dd`，15 道全复习过的题）：
`survived=0 / reused=0 / deleted=15 / added=21`，`review_logs 15→0`，
`reuse_missed=0`（**没有任何一行是"同内容却被删"**）⇒ 这是设计后果，不是判据失效。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import scripts.rerun_quiz_questions as R  # noqa: E402
from scripts.rerun_quiz_questions import diff_snapshots, judge, quiz_hash  # noqa: E402


# ==========================================================================
# 1 · 纯函数：前后对照与停手判据
# ==========================================================================


def _quiz(**kw):
    base = {
        "question_type": "choice",
        "difficulty": "easy",
        "prompt_version": "1",
        "is_shadow": False,
        "interval": 1,
        "repetition": 0,
        "easiness_factor": 2.5,
        "next_review_at": None,
        "last_reviewed_at": None,
        "review_count": 0,
        "hash": "h0",
        "excerpt": "q",
        "capped_from": None,
    }
    base.update(kw)
    return base


def _snap(quizzes, *, logs=None, states=None, version="6"):
    return {
        "note_id": "n1",
        "quizzes": quizzes,
        "review_logs": logs or {},
        "review_states": states or {},
        "target_version": version,
    }


class TestDiffScopes:
    def test_judge_key_contract(self):
        """`judge()` 的键名就是 driver 停手分支读的那几个字面量

        2026-11-23 实测踩到：`_run` 读 `verdict['review_loss']` 而 `judge` 返回的是
        `reviewed_loss` ⇒ 第一次真跑就在写 ABORT.json **之前** KeyError 崩掉
        （库的写入已完成，证据没丢，但"停手"这个动作没发生）。键名即契约，
        所以在这里钉死；改名时这条会红。
        """
        keys = set(judge(diff_snapshots(_snap({}), _snap({}))))
        assert keys == {"pass_b1_invariants", "blocking", "reviewed_loss"}

    def test_identical_rows_are_not_a_loss(self):
        """同内容复用：行还在、调度没动 ⇒ 不该判损失、不该停手"""
        q = _quiz(review_count=3, interval=6, repetition=2, next_review_at="2026-12-01")
        before = _snap({"a": dict(q)}, logs={"a": 3}, states={"a": {"review_count": 3}})
        after = _snap({"a": dict(q, prompt_version="6")}, logs={"a": 3}, states={"a": {"review_count": 3}})

        diff = diff_snapshots(before, after)
        assert diff["survived"] == 1 and diff["survived_reused"] == 1
        assert diff["reviewed_deleted"] == []
        assert diff["scheduling_changed"] == []
        verdict = judge(diff)
        assert verdict["pass_b1_invariants"] is True
        assert verdict["reviewed_loss"] == 0

    def test_reviewed_vs_scheduled_deletion_are_separate(self):
        """被删的旧题要分成"练过"与"只排过队"两类（真库 1081 vs 231 的差别）"""
        before = _snap(
            {
                "rehearsed": _quiz(review_count=2),
                "queued": _quiz(),
            },
            logs={"rehearsed": 2},
            states={"rehearsed": {"review_count": 2}, "queued": {"review_count": 0}},
        )
        after = _snap({})

        diff = diff_snapshots(before, after)
        assert diff["reviewed_deleted"] == ["rehearsed"]
        assert diff["scheduled_deleted"] == ["queued"]
        assert judge(diff)["reviewed_loss"] == 1, "练过的题被删必须让 driver 停手"

    def test_state_review_count_counts_as_reviewed(self):
        """`quiz.review_count` 可能滞后，`ReviewState.review_count>0` 同样算"练过\""""
        before = _snap({"q": _quiz()}, states={"q": {"review_count": 4}})
        diff = diff_snapshots(before, _snap({}))
        assert diff["reviewed_deleted"] == ["q"]

    def test_same_content_deleted_is_a_hard_bug(self):
        """同内容却被删 ⇒ 复用判据失效（这一项必须阻断，与"内容变了"无关）"""
        before = _snap({"old": _quiz(hash="same")})
        after = _snap({"new": _quiz(hash="same", prompt_version="6")})

        diff = diff_snapshots(before, after)
        assert diff["reuse_missed"] == ["old"]
        verdict = judge(diff)
        assert verdict["pass_b1_invariants"] is False
        assert "reuse_missed" in verdict["blocking"]

    def test_scheduling_drift_is_a_hard_bug(self):
        """复用路径动了调度字段 ⇒ 用户的复习进度被覆盖"""
        before = _snap({"a": _quiz(review_count=5, interval=9, repetition=3, easiness_factor=2.7)})
        after = _snap({"a": _quiz(review_count=5, interval=1, repetition=0, easiness_factor=2.5, prompt_version="6")})

        diff = diff_snapshots(before, after)
        changed = {f for row in diff["scheduling_changed"] for f in row["fields"]}
        assert {"interval", "repetition", "easiness_factor"} <= changed
        assert judge(diff)["pass_b1_invariants"] is False

    def test_orphan_state_and_leftover_shadow_are_hard_bugs(self):
        """孤儿状态 / 影子残留：**判据层**的两条（生产 SQL 上的形态见 `TestOrphanGateOnProductionSql`）

        这里只钉"快照给了孤儿 id ⇒ 判据会亮"这一层；"快照拿不拿得到孤儿"由
        下一组用例在**生产 SQL** 上验证 —— 旧用例手搓的快照形状恰好是生产
        永远产不出来的那一种（见模块 docstring §「缺陷 C」）。
        """
        before = _snap({"a": _quiz(hash="ha")}, states={"a": {"review_count": 1}})
        before["orphan_states"] = []
        before["orphan_logs"] = []
        after = _snap({"b": _quiz(hash="hb", prompt_version="6")}, states={"b": {"review_count": 0}})
        after["orphan_states"] = ["ghost"]
        after["orphan_logs"] = ["ghost-log"]

        diff = diff_snapshots(before, after)
        assert diff["orphan_states_after"] == ["ghost"]
        assert diff["orphan_states_new"] == ["ghost"]
        assert diff["orphan_logs_new"] == ["ghost-log"]
        verdict = judge(diff)
        assert verdict["pass_b1_invariants"] is False
        assert set(verdict["blocking"]) == {"orphan_states_up", "orphan_logs_up"}

        after2 = _snap({"b": _quiz(prompt_version="6")}, states={"b": {"review_count": 0}})
        after2["shadows"] = ["leftover-shadow"]
        diff2 = diff_snapshots(_snap({"b": _quiz(prompt_version="6")}), after2)
        assert diff2["shadows_after"] == 1
        assert "shadows_after" in judge(diff2)["blocking"]


# ==========================================================================
# 1.5 · `reuse_missed` 的判据：**存量重复题**不算复用失败（2026-11-24 db9d15b8）
# ==========================================================================
#
# 那次真跑（26 篇里第 24 篇）的形态，逐字复现成用例：
#
# | 事实 | 值 |
# |---|---|
# | 旧题 | `7bb0874b` 与 `4f5fea87` **同内容**（指纹相同） |
# | 本轮影子 | **没有**这道内容（所以没有可复用的对象） |
# | `shadow_promotion.py:616-622` | 同指纹只让最早一行进 `old_by_hash`；重复行"不删、不覆盖、也不算 stale" ⇒ `4f5fea87` 留下 |
# | 结果 | `7bb0874b` 判 stale 被删；`4f5fea87` 留下 ⇒ 旧判据（"转正后集合里有这个指纹"）必亮 ⇒ 整批中止 |
#
# ⇒ 现在分成两条：`reuse_missed`（本轮真产出了却没复用 = 缺陷，阻断）与
# `duplicates_in_store`（库里本来就有同内容重复行 = 存量数据，只报告）。


class TestReuseMissedCriterion:
    def test_duplicate_pair_is_reported_not_blocking(self):
        """★ db9d15b8 复现：被删的旧题由"留下的重复行"解释 ⇒ 不阻断、但要看得到"""
        before = _snap(
            {
                "first": _quiz(hash="dup", prompt_version="1"),
                "twin": _quiz(hash="dup", prompt_version="1"),
                "stale": _quiz(hash="gone", prompt_version="1"),
            }
        )
        # 本轮影子产出了别的内容：`first` 判 stale 被删，`twin` 按"宁多勿删"留下
        after = _snap(
            {
                "twin": _quiz(hash="dup", prompt_version="1"),
                "brand_new": _quiz(hash="fresh", prompt_version="6"),
            },
            states={"twin": {"review_count": 0}, "brand_new": {"review_count": 0}},
        )

        diff = diff_snapshots(before, after)

        assert diff["reuse_missed"] == [], "存量重复题不是复用失败（这一条红了就是整批中止）"
        assert diff["duplicates_in_store"] == ["first"]
        assert diff["duplicate_groups_before"] == [{"hash": "dup", "quiz_ids": ["first", "twin"]}]
        verdict = judge(diff)
        assert verdict["pass_b1_invariants"] is True, verdict["blocking"]
        assert verdict["blocking"] == {}

    def test_promoted_row_wins_over_leftover_duplicate(self):
        """真缺陷不许被一道同内容旧行挡掉：本轮真产出了 H、旧题也有 H、却没复用 ⇒ 必红

        场景：`left` 是原地留下的同内容旧行（版本没动），`new` 是本轮转正的新行（同指纹），
        而 `victim` 也是同指纹的旧行却被删了 —— 这说明 `victim` 本该被复用而没被复用。
        """
        before = _snap({"left": _quiz(hash="H", prompt_version="1"), "victim": _quiz(hash="H", prompt_version="1")})
        after = _snap({"left": _quiz(hash="H", prompt_version="1"), "new": _quiz(hash="H", prompt_version="6")})

        diff = diff_snapshots(before, after)

        assert diff["reuse_missed"] == ["victim"]
        assert diff["duplicates_in_store"] == [], "有本轮产出的证据时不许降级成'存量重复'"
        assert judge(diff)["pass_b1_invariants"] is False
        assert "reuse_missed" in judge(diff)["blocking"]

    def test_reused_row_is_evidence_too(self):
        """被复用（版本 旧→目标版）的行同样算"本轮产出了这个指纹"的证据"""
        before = _snap({"kept": _quiz(hash="H", prompt_version="1"), "copy": _quiz(hash="H", prompt_version="1")})
        after = _snap({"kept": _quiz(hash="H", prompt_version="6")})

        diff = diff_snapshots(before, after)

        assert diff["survived_reused"] == 1
        assert diff["reuse_missed"] == ["copy"]

    def test_plain_stale_deletion_is_neither(self):
        """内容真的变了（旧指纹本轮没产出、库里也没有同内容行）⇒ 两条都不报"""
        before = _snap({"a": _quiz(hash="old")})
        # 新题自带状态行：健康的转正形态（`promote_shadow_quizzes` 第 4.5 步补建），
        # 否则会被 2026-11-25 新增的 `quizzes_without_state` 判据挡住 —— 那不是这条要测的东西
        after = _snap({"b": _quiz(hash="new", prompt_version="6")}, states={"b": {"review_count": 0}})

        diff = diff_snapshots(before, after)

        assert diff["reuse_missed"] == []
        assert diff["duplicates_in_store"] == []
        assert diff["duplicate_groups_before"] == []
        assert judge(diff)["pass_b1_invariants"] is True

    def test_rows_already_at_target_version_are_not_evidence(self):
        """跑前就已经是目标版、本轮没动过的行**不能**当"本轮产出"的证据

        否则"上一轮留下的 v6 行 + 本轮删掉同内容旧行"会被误判成复用缺陷。
        """
        before = _snap({"already": _quiz(hash="H", prompt_version="6"), "old_v1": _quiz(hash="H", prompt_version="1")})
        after = _snap({"already": _quiz(hash="H", prompt_version="6")})

        diff = diff_snapshots(before, after)

        assert diff["reuse_missed"] == []
        assert diff["duplicates_in_store"] == ["old_v1"]

    def test_duplicate_deletion_does_not_abort_the_batch(self, tmp_path, monkeypatch):
        """批次层面：这一篇有存量重复题 ⇒ **不许**停手，且要继续跑下一篇

        这是那次事故的直接代价（"整批中止"）：判据层修好之后，循环也必须真的往下走，
        并把 `duplicates_in_store` 如实记进 progress.jsonl。
        """
        dup_before = _snap(
            {
                "first": _quiz(hash="dup", prompt_version="1"),
                "twin": _quiz(hash="dup", prompt_version="1"),
            }
        )
        dup_after = _snap(
            {"twin": _quiz(hash="dup", prompt_version="1"), "new": _quiz(hash="fresh", prompt_version="6")},
            states={"twin": {"review_count": 0}, "new": {"review_count": 0}},
        )
        clean_before = _snap({"x": _quiz(hash="hx")})
        clean_after = _snap({"x": _quiz(hash="hx", prompt_version="6")}, states={"x": {"review_count": 0}})

        summary = _run_stubbed(
            tmp_path,
            monkeypatch,
            snaps=[dup_before, dup_after, clean_before, clean_after],
            stop_on_reviewed_loss=False,
            notes=[_note("n-dup"), _note("n-clean")],
        )

        assert summary["aborted"] is None, summary["aborted"]
        assert len(summary["notes"]) == 2, "第一篇的存量重复题不许中止整批"
        assert summary["notes"][0]["diff"]["duplicates_in_store"] == ["first"]
        assert summary["notes"][0]["verdict"]["pass_b1_invariants"] is True
        lines = [
            json.loads(line)
            for line in (tmp_path / "out" / "progress.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert lines[0]["duplicates_in_store"] == 1
        assert not (tmp_path / "out" / "ABORT.json").exists()


class TestDuplicateReproOnRealPromotion:
    """把 `db9d15b8` 的形态在**真代码路径**上跑一遍（`promote_shadow_quizzes` + 驱动器快照）

    纯函数用例证明的是判据；这一条证明的是"判据 + 生产实现"合起来在这类笔记上不再假阳。
    """

    @pytest.mark.asyncio
    async def test_duplicate_survives_and_verdict_is_green(self, test_db):
        from app.database import get_engine
        from app.services.shadow_promotion import promote_shadow_quizzes

        uid, nid, cid = await _seed(test_db)
        first = await _add_quiz(test_db, uid, nid, cid, "排水泵的启动顺序？", "先开出口阀")
        twin = await _add_quiz(test_db, uid, nid, cid, "排水泵的启动顺序？", "先开出口阀")  # 同内容重复行

        # 快照直接从**真库文件**读：与 `_run` 用的完全是同一个函数、同一份 SQL
        from sqlalchemy.engine import make_url

        db_file = Path(make_url(str(get_engine().url)).database)
        before = R.snapshot_note(db_file, nid)
        before["target_version"] = "6"
        assert before["quizzes"][first]["hash"] == before["quizzes"][twin]["hash"], "两道旧题必须同指纹"

        # 本轮影子产出的**是另一道题**：重复的那道内容从此不再产出
        await _add_quiz(test_db, uid, nid, cid, "集水坑液位高时先做什么？", "启泵", is_shadow=True, prompt_version="6")
        async with test_db() as db:
            result = await promote_shadow_quizzes(db, nid)

        # 生产实现的行为没变：早的那行判 stale 被删，重复行按"宁多勿删"留下
        assert result["old_deleted"] == 1
        assert result["kept"] == 1, "重复行必须留下（宁多勿删）"
        assert result["promoted"] == 1

        after = R.snapshot_note(db_file, nid)
        after["target_version"] = "6"
        diff = diff_snapshots(before, after)

        assert first not in after["quizzes"], "最早那行应被判 stale"
        assert twin in after["quizzes"], "重复行应原样留下"
        assert diff["reuse_missed"] == [], f"这就是那次整批中止的假阳：{diff['reuse_missed']}"
        assert diff["duplicates_in_store"] == [first]
        assert judge(diff)["pass_b1_invariants"] is True


# ==========================================================================
# 2 · 指纹必须与生产实现同源（抄错一份会让"复用判据"永远对不上）
# ==========================================================================


class TestHashParity:
    def test_driver_hash_equals_service_hash(self):
        from app.services.shadow_promotion import quiz_content_hash

        cases = [
            ("阀位指示器与管道平行表示什么？", "开启", "choice"),
            ("  全角（括号）与空白\n", "答案 ", "fill_blank"),
            ("", "", "short_answer"),
        ]
        for question, answer, qtype in cases:
            assert quiz_hash(question, answer, qtype) == quiz_content_hash(question, answer, qtype)


# ==========================================================================
# 3 · B1 复用路径：同内容 ⇒ 行、复习记录、调度进度一个都不动
# ==========================================================================


async def _seed(test_db):
    from app.models.knowledge_card import CardType, KnowledgeCard
    from app.models.note import Note, NoteStatus, SourceType
    from app.models.user import User

    uid, nid, cid = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            User(id=uid, email=f"rq{uid[:8]}@example.com", username=f"u{uid[:8]}", hashed_password="x", is_active=True)
        )
        await db.commit()
    async with test_db() as db:
        db.add(Note(id=nid, user_id=uid, title="t", source_type=SourceType.pdf, status=NoteStatus.archived))
        await db.commit()
    async with test_db() as db:
        db.add(
            KnowledgeCard(
                id=cid,
                user_id=uid,
                note_id=nid,
                card_type=CardType.concept,
                title="阀门开闭",
                content="阀位指示器与管道平行表示开启，垂直表示关闭。" * 8,
            )
        )
        await db.commit()
    return uid, nid, cid


async def _add_quiz(test_db, uid, nid, cid, question, answer, *, is_shadow=False, prompt_version="1"):
    from app.models.quiz_item import DifficultyLevel, QuestionType, QuizItem

    qid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            QuizItem(
                id=qid,
                user_id=uid,
                note_id=nid,
                card_id=cid,
                question_type=QuestionType.choice,
                difficulty=DifficultyLevel.easy,
                question=question,
                answer=answer,
                options=json.dumps(["A", "B"], ensure_ascii=False),
                is_shadow=is_shadow,
                prompt_version=prompt_version,
                content_hash=quiz_hash(question, answer, QuestionType.choice),
            )
        )
        await db.commit()
    return qid


class TestReuseKeepsReviewHistory:
    """真库验证**没能走到**的那条路径（实测 reused=0）：同内容 ⇒ 保护生效

    这条用例把 B1 声称的保证钉死在数据上：
    行 id 不变、`interval`/`repetition`/`easiness_factor`/`next_review_at`/
    `review_count` 一字不动、`ReviewLog` 与 `ReviewState(quiz)` 都在。
    """

    @pytest.mark.asyncio
    async def test_same_content_survives_with_schedule_and_state(self, test_db):
        from sqlalchemy import select

        from app.models.quiz_item import QuizItem
        from app.models.review_log import ReviewLog
        from app.models.review_state import ReviewState
        from app.services.shadow_promotion import promote_shadow_quizzes

        uid, nid, cid = await _seed(test_db)
        old_qid = await _add_quiz(test_db, uid, nid, cid, "平行表示什么？", "开启")
        shadow_qid = await _add_quiz(
            test_db, uid, nid, cid, "平行表示什么？", "开启", is_shadow=True, prompt_version="6"
        )

        # 用户练过的痕迹：调度进度 + 一条复习记录 + 一条状态
        due = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
        async with test_db() as db:
            quiz = (await db.execute(select(QuizItem).where(QuizItem.id == old_qid))).scalar_one()
            quiz.interval = 6
            quiz.repetition = 2
            quiz.easiness_factor = 2.7
            quiz.next_review_at = due
            quiz.last_reviewed_at = datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc)
            quiz.review_count = 3
            db.add(
                ReviewLog(
                    user_id=uid,
                    quiz_id=old_qid,
                    card_id=cid,
                    note_id=nid,
                    user_answer="开启",
                    is_correct=True,
                    quality=5,
                    grading_method="choice",
                    review_at=datetime.now(timezone.utc),
                )
            )
            db.add(
                ReviewState(
                    user_id=uid,
                    item_type="quiz",
                    item_id=old_qid,
                    interval_days=6,
                    repetition=2,
                    easiness_factor=2.7,
                    review_count=3,
                )
            )
            await db.commit()

        async with test_db() as db:
            result = await promote_shadow_quizzes(db, nid)

        assert result["reused"] == 1, result
        assert result["old_deleted"] == 0, "同内容的旧题被删了"

        async with test_db() as db:
            quizzes = (await db.execute(select(QuizItem).where(QuizItem.note_id == nid))).scalars().all()
            logs = (await db.execute(select(ReviewLog).where(ReviewLog.note_id == nid))).scalars().all()
            states = (await db.execute(select(ReviewState).where(ReviewState.item_type == "quiz"))).scalars().all()

        assert [q.id for q in quizzes] == [old_qid], "复用应当吞掉影子行、留下旧行"
        survivor = quizzes[0]
        assert (survivor.interval, survivor.repetition) == (6, 2)
        assert survivor.easiness_factor == 2.7
        assert survivor.review_count == 3
        assert survivor.next_review_at is not None, "next_review_at 被清空 = 调度进度归零"
        assert survivor.prompt_version == "6", "复用时版本要跟着影子题更新（否则报表看不出已重跑）"
        assert [log.quiz_id for log in logs] == [old_qid]
        assert [s.item_id for s in states] == [old_qid]
        assert shadow_qid not in [q.id for q in quizzes]

        # 用 driver 的判据复核：这条路径**不该**触发停手
        before = {
            "note_id": nid,
            "target_version": "6",
            "quizzes": {
                old_qid: {
                    "question_type": "choice",
                    "difficulty": "easy",
                    "prompt_version": "1",
                    "is_shadow": False,
                    "interval": 6,
                    "repetition": 2,
                    "easiness_factor": 2.7,
                    "next_review_at": "2026-12-01 08:00:00",
                    "last_reviewed_at": "2026-11-20 08:00:00",
                    "review_count": 3,
                    "hash": quiz_hash("平行表示什么？", "开启", "choice"),
                    "excerpt": "平行表示什么？",
                    "capped_from": None,
                }
            },
            "review_logs": {old_qid: 1},
            "review_states": {old_qid: {"review_count": 3}},
        }
        after = {
            "note_id": nid,
            "target_version": "6",
            "quizzes": {
                old_qid: dict(before["quizzes"][old_qid], prompt_version="6", next_review_at="2026-12-01 08:00:00"),
            },
            "review_logs": {old_qid: 1},
            "review_states": {old_qid: {"review_count": 3}},
        }
        diff = diff_snapshots(before, after)
        assert diff["reviewed_deleted"] == []
        assert diff["scheduling_changed"] == []
        assert judge(diff)["pass_b1_invariants"] is True


# ==========================================================================
# 4 · 新增判据：题数异常 / 外键上涨（这两条**不受**复习记录开关管辖）
# ==========================================================================


class TestNewHardGuards:
    def test_quiz_count_anomaly_when_all_quizzes_vanish(self):
        """跑前有题、跑完 0 道 ⇒ `quiz_count_anomaly`（不是"复习记录代价"）"""
        before = _snap({"a": _quiz(), "b": _quiz()})
        after = _snap({})

        diff = diff_snapshots(before, after)
        verdict = judge(diff)
        assert "quiz_count_anomaly" in verdict["blocking"]
        assert verdict["pass_b1_invariants"] is False
        assert verdict["blocking"]["quiz_count_anomaly"] == {"before_total": 2, "after_total": 0}

    def test_quiz_count_anomaly_ignores_first_time_runs(self):
        """首次出题（跑前本来就没有题）不算异常 —— 否则第一篇就误停"""
        diff = diff_snapshots(_snap({}), _snap({"new": _quiz(prompt_version="6")}))
        assert "quiz_count_anomaly" not in judge(diff)["blocking"]

    def test_fk_violations_delta_is_a_hard_bug(self):
        """外键违规**上涨**才算错（真库基线本来就有 1 条历史违规）"""
        before = dict(_snap({"a": _quiz()}), fk_violations=1)
        same = dict(_snap({"a": _quiz(prompt_version="6")}), fk_violations=1)
        assert judge(diff_snapshots(before, same))["pass_b1_invariants"] is True, "基线那 1 条不该让第一次跑就停手"

        worse = dict(_snap({"a": _quiz(prompt_version="6")}), fk_violations=3)
        diff = diff_snapshots(before, worse)
        assert diff["fk_violations_delta"] == 2
        verdict = judge(diff)
        assert verdict["pass_b1_invariants"] is False
        assert verdict["blocking"]["fk_violations_up"] == {"before": 1, "after": 3, "delta": 2}

    def test_old_shaped_snapshot_without_fk_key_still_works(self):
        """旧形状的快照（没有 `fk_violations` 键）不该让 diff 炸掉"""
        diff = diff_snapshots(_snap({"a": _quiz()}), _snap({"a": _quiz(prompt_version="6")}))
        assert diff["fk_violations_before"] == 0 and diff["fk_violations_delta"] == 0
        assert judge(diff)["pass_b1_invariants"] is True


# ==========================================================================
# 5 · `--no-stop-on-reviewed-loss`：只关"复习记录变少"，不关"库坏了"
# ==========================================================================
#
# 这一组直接跑 `_run()`（真实循环），但把四个外部依赖全换成桩：
# `snapshot_note` / `_generate_for_note` / `_llm_delta` / `_begin_task_run_row`
# / `_finish_task_run_row` / `task_ledger_available`。于是被测的正是
# **停手判据的顺序**，不掺 DB 与模型。


def _note(note_id: str = "n1", **kw) -> dict:
    base = {"note_id": note_id, "title": "笔记", "cards": 3, "legacy_quizzes": 2, "quizzes": 2}
    base.update(kw)
    return base


async def _fake_generate(note_id, version, task_id=None):  # noqa: ARG001 - 桩：只关心被调用
    return None


async def _fake_begin(db_path, note_id):  # noqa: ARG001
    return f"rerun-quiz-{note_id}"


async def _fake_finish(task_id, *, error):  # noqa: ARG001
    return None


_USAGE_ZERO = {
    "calls": 0,
    "tokens": 0,
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "cached_hits": 0,
    "cost_usd": 0.0,
    "cost_known_usd": 0.0,
    "cost_estimated_usd": 0.0,
    "unpriced_calls": 0,
    "unpriced_tokens": 0,
    "cost_coverage": None,
}


def _run_stubbed(
    tmp_path,
    monkeypatch,
    *,
    snaps,
    stop_on_reviewed_loss,
    notes=None,
    usage=None,
    max_cost_usd=None,
    db_path=None,
    real_usage=False,
):
    """跑一遍 `_run()`，所有外部依赖用桩（不碰真库、不调模型）

    `db_path` 只在测"预算闸的覆盖面体检"时才传：那个函数读的是**真 sqlite 文件**里的
    `llm_calls`，桩替不了它。`real_usage=True` 时连 `_llm_delta` 也不桩 ——
    于是花费从 SQL 一路算到闸，中间没有替身（那条集成用例靠它）。
    """
    seen = list(snaps)

    def _snap_note(db_path, note_id):  # noqa: ARG001
        return seen.pop(0)

    async def _gen(note_id, version, task_id=None):  # noqa: ARG001
        return None

    monkeypatch.setattr(R, "snapshot_note", _snap_note)
    monkeypatch.setattr(R, "_generate_for_note", _gen)
    if not real_usage:
        monkeypatch.setattr(R, "_llm_delta", lambda *a, **k: dict(usage or _USAGE_ZERO))
    monkeypatch.setattr(R, "_begin_task_run_row", _fake_begin)
    monkeypatch.setattr(R, "_finish_task_run_row", _fake_finish)
    monkeypatch.setattr(R, "task_ledger_available", lambda db_path: True)

    out_dir = tmp_path / "out"
    out_dir.mkdir(exist_ok=True)
    return asyncio.run(
        R._run(
            notes or [_note()],
            db_path or (tmp_path / "fake.db"),
            out_dir,
            version="6",
            stop_on_reviewed_loss=stop_on_reviewed_loss,
            progress_path=out_dir / "progress.jsonl",
            max_cost_usd=max_cost_usd,
        )
    )


class TestStopSwitch:
    def test_default_switch_stops_on_reviewed_loss(self, tmp_path, monkeypatch):
        """默认（开关开）：练过的题被删 ⇒ 立刻停手并留 ABORT.json

        这是保护路径的**回归钉子**：加了 `--no-stop-on-reviewed-loss` 之后，
        默认行为一个字都不许变。
        """
        before = _snap(
            {"a": _quiz(hash="ha", review_count=2), "b": _quiz(hash="hb")},
            logs={"a": 2},
            states={"a": {"review_count": 2}},
        )
        after = _snap({"b": _quiz(hash="hb", prompt_version="6")}, states={"b": {"review_count": 0}})

        summary = _run_stubbed(tmp_path, monkeypatch, snaps=[before, after], stop_on_reviewed_loss=True)

        assert summary["aborted"] is not None, "默认开关必须停手"
        assert "复习记录" in summary["aborted"]["reason"]
        assert summary["aborted"]["reviewed_deleted"] == ["a"]
        assert (tmp_path / "out" / "ABORT.json").exists()

    def test_switch_off_lets_reviewed_loss_through(self, tmp_path, monkeypatch):
        """`--no-stop-on-reviewed-loss`：复习记录变少**不再**停手（主人已批准）"""
        before = _snap(
            {"a": _quiz(hash="ha", review_count=2), "b": _quiz(hash="hb")},
            logs={"a": 2},
            states={"a": {"review_count": 2}},
        )
        after = _snap({"b": _quiz(hash="hb", prompt_version="6")}, states={"b": {"review_count": 0}})

        summary = _run_stubbed(tmp_path, monkeypatch, snaps=[before, after], stop_on_reviewed_loss=False)

        assert summary["aborted"] is None, f"关掉开关后不该停手：{summary['aborted']}"
        assert len(summary["notes"]) == 1
        assert summary["notes"][0]["diff"]["reviewed_deleted"] == ["a"], "损失仍要**如实记账**，只是不停手"
        assert not (tmp_path / "out" / "ABORT.json").exists()

    def test_switch_off_still_stops_on_quiz_count_anomaly(self, tmp_path, monkeypatch):
        """★ 关掉开关**不等于**什么错都不停：整篇题被清空仍然停手"""
        before = _snap(
            {"a": _quiz(hash="ha", review_count=2), "b": _quiz(hash="hb")},
            logs={"a": 2},
            states={"a": {"review_count": 2}},
        )
        after = _snap({})

        summary = _run_stubbed(tmp_path, monkeypatch, snaps=[before, after], stop_on_reviewed_loss=False)

        assert summary["aborted"] is not None, "题数异常必须停手（与复习记录开关无关）"
        assert "quiz_count_anomaly" in summary["aborted"]["blocking"]
        assert "库不变量" in summary["aborted"]["reason"]
        assert (tmp_path / "out" / "ABORT.json").exists()

    def test_switch_off_still_stops_on_fk_violations_up(self, tmp_path, monkeypatch):
        """外键违规上涨同样不受开关影响"""
        before = dict(_snap({"a": _quiz(hash="ha"), "b": _quiz(hash="hb")}), fk_violations=1)
        after = dict(_snap({"b": _quiz(hash="hb", prompt_version="6")}), fk_violations=2)

        summary = _run_stubbed(tmp_path, monkeypatch, snaps=[before, after], stop_on_reviewed_loss=False)

        assert summary["aborted"] is not None
        assert "fk_violations_up" in summary["aborted"]["blocking"]

    def test_budget_gate_stops_regardless_of_switch(self, tmp_path, monkeypatch):
        """`--max-cost-usd`：超预算停手（与复习记录开关无关）"""
        before = _snap({"a": _quiz(hash="ha"), "b": _quiz(hash="hb")})
        after = _snap(
            {"b": _quiz(hash="hb", prompt_version="6"), "c": _quiz(hash="hc", prompt_version="6")},
            states={"b": {"review_count": 0}, "c": {"review_count": 0}},
        )

        summary = _run_stubbed(
            tmp_path,
            monkeypatch,
            snaps=[before, after],
            stop_on_reviewed_loss=False,
            usage=dict(_USAGE_ZERO, calls=3, tokens=9000, cost_usd=30.0, cost_known_usd=30.0),
            max_cost_usd=25.0,
        )

        assert summary["aborted"] is not None
        assert "超预算" in summary["aborted"]["reason"]
        assert summary["spent_usd"] == 30.0

    def test_budget_gate_off_by_default(self, tmp_path, monkeypatch):
        """不传 `--max-cost-usd` ⇒ 没有花费闸（默认行为不变）"""
        before = _snap({"a": _quiz(hash="ha"), "b": _quiz(hash="hb")})
        after = _snap(
            {"b": _quiz(hash="hb", prompt_version="6"), "c": _quiz(hash="hc", prompt_version="6")},
            states={"b": {"review_count": 0}, "c": {"review_count": 0}},
        )

        summary = _run_stubbed(
            tmp_path,
            monkeypatch,
            snaps=[before, after],
            stop_on_reviewed_loss=False,
            usage=dict(_USAGE_ZERO, cost_usd=999.0, cost_known_usd=999.0),
        )
        assert summary["aborted"] is None


class TestCliFlags:
    def test_switch_defaults_to_on(self):
        args = R._build_parser().parse_args([])
        assert args.stop_on_reviewed_loss is True, "默认必须仍然停手（保护）"
        assert args.max_cost_usd is None, "花费闸默认不设"

    def test_no_stop_flag_turns_it_off(self):
        args = R._build_parser().parse_args(["--no-stop-on-reviewed-loss"])
        assert args.stop_on_reviewed_loss is False

    def test_explicit_reenable_wins_when_given_last(self):
        args = R._build_parser().parse_args(["--no-stop-on-reviewed-loss", "--stop-on-reviewed-loss"])
        assert args.stop_on_reviewed_loss is True, "显式重新打开时以命令行顺序为准（后者胜）"


# ==========================================================================
# 5.5 · 花费闸：`known + 估算`，且"算不出来的那部分"必须说出来
# ==========================================================================
#
# 真库实测（2026-11-24）：`llm_calls` 3923 行里 2073 行 `cost IS NULL`
# （其中 2024 行的模型名 `deepseek-v4-flash` **不在** `config.LLM_DEFAULT_PRICE_TABLE`，
# 49 行 `deepseek-v4.1-flash` 可估）。旧口径 `coalesce(sum(cost),0)` 让这 2073 行贡献 0
# ⇒ 给了 `--max-cost-usd` 也永不响。下面几条钉住新口径：
#
# | 用例 | 断言 |
# |---|---|
# | 全有 cost | 闸值 == 台账之和，一分不差 |
# | 全 NULL 但可估 | 闸值 == 价表估算值，**能拦住** |
# | 混合 | known + est 各有分量，未定价部分计入 `unpriced_*` 且覆盖率 < 100% |
# | 不许补历史 | 跑完 `cost` 列仍全是 NULL（估算只活在内存/产物里） |

_LLM_CALLS_DDL = """
CREATE TABLE llm_calls (
    id TEXT PRIMARY KEY,
    user_id TEXT, note_id TEXT, task TEXT, scene TEXT,
    provider TEXT, model TEXT,
    prompt_tokens INTEGER, completion_tokens INTEGER, total_tokens INTEGER,
    cached_tokens INTEGER, cost REAL, currency TEXT,
    latency_ms INTEGER, success BOOLEAN, error TEXT,
    created_at TEXT, updated_at TEXT, cached BOOLEAN, saved_tokens INTEGER,
    prompt_version TEXT
)
"""


def _llm_db(tmp_path, rows, *, since="2026-11-24 00:00:00"):
    """造一个只有 `llm_calls` 的临时库（真 sqlite 文件；`_llm_delta` 是 `mode=ro` 读它）"""
    path = tmp_path / "llm.db"
    con = sqlite3.connect(path)
    try:
        con.executescript(_LLM_CALLS_DDL)
        for i, row in enumerate(rows):
            con.execute(
                """INSERT INTO llm_calls (id, provider, model, prompt_tokens, completion_tokens,
                       total_tokens, cached_tokens, cost, currency, created_at, cached, prompt_version)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    f"call-{i}",
                    row["provider"],
                    row["model"],
                    row["prompt_tokens"],
                    row["completion_tokens"],
                    row["prompt_tokens"] + row["completion_tokens"],
                    row.get("cached_tokens", 0),
                    row["cost"],
                    "USD" if row["cost"] is not None else None,
                    row.get("created_at", "2026-11-24 10:00:00"),
                    0,
                    row.get("prompt_version", "6"),
                ),
            )
        con.commit()
    finally:
        con.close()
    return path, since


_UNPRICED_SAMPLE_MODEL = "deepseek-v4-flash-legacy"
"""本文件用的"价表里查不到"的样本模型名（`unpriced_*` 那几条用例的输入）

## 为什么不是真库那个 `deepseek-v4-flash`（2026-11-26，决定三）

它曾经是"未定价模型"的天然样本（真库 2025 行、价表里没有这个键）。决定三把这条
**旧模型名**登记进了 `config.LLM_DEFAULT_PRICE_TABLE`（按 Flash 同价，为了让
2026-10-09..10-23 那批历史调用在读侧可估）⇒ 它现在是**可定价**的。

于是"未定价"这个形态需要一个**合成**名字：它永远不会进价表，也就不会因为
哪天补登了某条真实旧名而让这几条用例忽然变红。被测性质（`unpriced_*` 必须
被单独报出来、且不进闸值）一个字没改。
"""


def _row(**kw):
    base = {
        "provider": "deepseek",
        "model": "deepseek-v4.1-flash",
        "prompt_tokens": 1000,
        "completion_tokens": 500,
        "created_at": "2026-11-24 10:00:00",
        "prompt_version": "6",
        "cost": None,
    }
    base.update(kw)
    return base


class TestCostGateSemantics:
    def test_all_rows_have_cost_gate_equals_actual(self, tmp_path, monkeypatch):
        """① 全有 cost ⇒ 闸值与台账之和**逐分相等**，不掺任何估算

        同时钉住比较语义：`spent > max` 才停（`== max` 不停），这样"闸与实际一致"
        说的是同一件事，而不是偏一分的玄学。
        """
        path, since = _llm_db(tmp_path, [_row(cost=10.0), _row(cost=5.0)])

        usage = R._llm_delta(path, since, "6")

        assert usage["calls"] == 2
        assert usage["cost_known_usd"] == 15.0
        assert usage["cost_estimated_usd"] == 0.0
        assert usage["cost_usd"] == 15.0
        assert usage["unpriced_calls"] == 0
        assert usage["cost_coverage"] == 1.0
        assert R.cost_gate_value(usage) == 15.0

        before = _snap({"a": _quiz(hash="ha")})
        after = _snap({"a": _quiz(hash="ha", prompt_version="6")})
        exactly = _run_stubbed(
            tmp_path,
            monkeypatch,
            snaps=[before, after],
            stop_on_reviewed_loss=False,
            usage=usage,
            max_cost_usd=15.0,
        )
        assert exactly["aborted"] is None, "花到正好等于上限不该停（判据是 >，不是 >=）"
        assert exactly["spent_usd"] == 15.0

        below = _run_stubbed(
            tmp_path,
            monkeypatch,
            snaps=[before, after],
            stop_on_reviewed_loss=False,
            usage=usage,
            max_cost_usd=14.99,
        )
        assert below["aborted"] is not None
        assert below["aborted"]["spent_usd"] == 15.0
        assert below["aborted"]["spent_known_usd"] == 15.0
        assert below["aborted"]["spent_estimated_usd"] == 0.0

    def test_all_null_cost_is_estimated_and_can_stop_the_run(self, tmp_path, monkeypatch):
        """② 全 NULL ⇒ 闸必须**能用估算拦住**（改造前这段算出来是 $0，永不响）

        价表：`deepseek-v4.1-flash` 峰时 input $0.30/M、output $1.20/M
        ⇒ 每行 1M prompt + 1M completion = $1.50（`at=None` 取峰时 = 上界）。
        """
        path, since = _llm_db(
            tmp_path,
            [
                _row(cost=None, prompt_tokens=1_000_000, completion_tokens=1_000_000),
                _row(cost=None, prompt_tokens=1_000_000, completion_tokens=1_000_000),
            ],
        )

        usage = R._llm_delta(path, since, "6")

        assert usage["cost_known_usd"] == 0.0
        assert usage["cost_estimated_usd"] == 3.0, usage
        assert usage["cost_usd"] == 3.0
        assert usage["unpriced_calls"] == 0
        assert usage["cost_coverage"] == 1.0

        before = _snap({"a": _quiz(hash="ha")})
        after = _snap({"a": _quiz(hash="ha", prompt_version="6")})
        summary = _run_stubbed(
            tmp_path,
            monkeypatch,
            snaps=[before, after],
            stop_on_reviewed_loss=False,
            usage=usage,
            max_cost_usd=1.0,
        )
        assert summary["aborted"] is not None, "全 NULL 的窗口必须能被估算拦住"
        assert summary["spent_usd"] == 3.0
        assert summary["aborted"]["spent_estimated_usd"] == 3.0
        assert "超预算" in summary["aborted"]["reason"]

        # **不许**为了让闸"看起来准"给历史行补 cost
        con = sqlite3.connect(path)
        try:
            assert con.execute("SELECT count(*) FROM llm_calls WHERE cost IS NULL").fetchone()[0] == 2
            assert con.execute("SELECT count(*) FROM llm_calls WHERE cost IS NOT NULL").fetchone()[0] == 0
        finally:
            con.close()

    def test_mixed_window_is_explainable(self, tmp_path):
        """③ 混合 ⇒ 三个分量各自可解释，覆盖率 = 能定价的行 / 总行

        - known：$10（台账）
        - est：$1.50（1M+1M 的 `deepseek-v4.1-flash`）
        - unpriced：1 次（`deepseek-v4-flash-legacy` 不在价表里）、2,000,000 tokens
        ⇒ 闸值 $11.50、覆盖 2/3 = 66.67%

        ⚠️ 2026-11-26（决定三）：这个"未定价样本"原本写的是 `deepseek-v4-flash`。
        价表补登了那条**旧模型名**（真库 2024 行历史调用按 Flash 同价登记）之后，
        它变成**可定价**了 ⇒ 本用例改用一个**永远不会进价表**的合成名
        （`_UNPRICED_SAMPLE_MODEL`）。被测性质（混合窗口三个分量可解释）没变。
        """
        path, since = _llm_db(
            tmp_path,
            [
                _row(cost=10.0),
                _row(cost=None, prompt_tokens=1_000_000, completion_tokens=1_000_000),
                _row(cost=None, model=_UNPRICED_SAMPLE_MODEL, prompt_tokens=1_000_000, completion_tokens=1_000_000),
            ],
        )

        usage = R._llm_delta(path, since, "6")

        assert usage["cost_known_usd"] == 10.0
        assert usage["cost_estimated_usd"] == 1.5
        assert usage["cost_usd"] == 11.5
        assert usage["unpriced_calls"] == 1
        assert usage["unpriced_tokens"] == 2_000_000
        assert usage["unpriced_models"] == [f"deepseek/{_UNPRICED_SAMPLE_MODEL}"]
        assert usage["cost_coverage"] == 0.6667
        assert usage["cost_rows_known"] == 1
        assert usage["cost_rows_unknown"] == 2
        assert usage["cost_rows_estimated"] == 1

        line = R.cost_gate_line(usage)
        assert "$11.5" in line and "已知 $10.0" in line
        assert "估算[est]" in line, "估算必须带标注"
        assert "只覆盖" in line and "66.7%" in line, "覆盖不到的部分必须说出来"

    def test_rows_outside_window_or_version_are_ignored(self, tmp_path):
        """只统计"本篇开始之后 + 本版提示词"：历史 NULL 版本行不许把闸一启动就顶爆"""
        path, since = _llm_db(
            tmp_path,
            [
                _row(cost=None, prompt_tokens=1_000_000, completion_tokens=1_000_000),
                _row(cost=99.0, prompt_version=None),
                _row(cost=99.0, created_at="2026-11-23 23:59:59"),
            ],
        )

        usage = R._llm_delta(path, since, "6")

        assert usage["calls"] == 1
        assert usage["cost_estimated_usd"] == 1.5
        assert usage["cost_known_usd"] == 0.0

    def test_unpriced_only_window_reports_zero_coverage(self, tmp_path, capsys):
        """全部无法定价 ⇒ 闸值是 0，且必须**明说**"只能覆盖 0.0% 的调用"（下限保护）"""
        path, _since = _llm_db(
            tmp_path,
            [
                _row(cost=None, model=_UNPRICED_SAMPLE_MODEL),
                _row(cost=None, model=_UNPRICED_SAMPLE_MODEL),
            ],
        )

        report = R.announce_cost_gate(path, "6", 5.0)

        assert report["version"]["coverage"] == 0.0
        assert report["version"]["unpriced_calls"] == 2
        assert report["version"]["unpriced_models"] == [f"deepseek/{_UNPRICED_SAMPLE_MODEL}"]
        out = capsys.readouterr().out
        assert "本次预算闸只能覆盖 0.0% 的调用" in out, out
        assert "下限" in out

    def test_announce_is_quiet_when_every_call_is_priced(self, tmp_path, capsys):
        """全部可定价 ⇒ 打印口径与覆盖率，但不该出现"⚠ 只能覆盖"的告警"""
        path, _since = _llm_db(tmp_path, [_row(cost=10.0)])

        report = R.announce_cost_gate(path, "6", 5.0)

        assert report["version"]["coverage"] == 1.0
        out = capsys.readouterr().out
        assert "覆盖面" in out
        assert "只能覆盖" not in out

    def test_gate_does_not_count_unpriced_as_zero_cost_rows(self, tmp_path):
        """未定价的行**不**被当成 $0 悄悄吞掉：它进 `unpriced_*` 而不是"已知 0 元\""""
        path, since = _llm_db(tmp_path, [_row(cost=None, model="no-such-model/x", prompt_tokens=10)])

        usage = R._llm_delta(path, since, "6")

        assert usage["cost_known_usd"] == 0.0
        assert usage["cost_estimated_usd"] == 0.0
        assert usage["cost_usd"] == 0.0
        assert usage["unpriced_calls"] == 1
        assert usage["cost_coverage"] == 0.0

    def test_run_estimates_end_to_end_without_stubbing_cost(self, tmp_path, monkeypatch):
        """集成：不桩 `_llm_delta`，让花费从 SQL 一路算到闸 —— 全 NULL 的窗口照样停手

        这条防的是"判据单元对了、接线错了"：`_run` 若仍读 `usage["cost_usd"]` 而
        `_llm_cost` 又把估算算在别的键上，单测能全绿而闸依旧不响。
        窗口用**未来时刻**的行保证落在"本篇开始之后"（`started_iso` 是运行时的 now）。
        """
        path, _since = _llm_db(
            tmp_path,
            [
                _row(cost=None, prompt_tokens=1_000_000, completion_tokens=1_000_000, created_at="2030-01-01 00:00:00"),
            ],
        )

        summary = _run_stubbed(
            tmp_path,
            monkeypatch,
            snaps=[_snap({"a": _quiz(hash="ha")}), _snap({"a": _quiz(hash="ha", prompt_version="6")})],
            stop_on_reviewed_loss=False,
            max_cost_usd=1.0,
            db_path=path,
            real_usage=True,
        )

        assert summary["aborted"] is not None, "全 NULL 的窗口在真接线下必须被估算拦住"
        assert summary["spent_usd"] == 1.5
        assert summary["spent_known_usd"] == 0.0
        assert summary["spent_estimated_usd"] == 1.5
        assert summary["unpriced_calls"] == 0
        assert summary["cost_coverage"] == 1.0

    def test_run_records_coverage_report_in_run_json(self, tmp_path, monkeypatch, capsys):
        """`_run` 把"闸能覆盖多少"写进产物（`summary["cost_gate"]`），不只是打印一行日志

        这一条防的是"日志被截断/没人看":`run.json` 里没有这份报告时，
        事后没人能证明那次跑到底有没有被闸保护住。
        """
        path, since = _llm_db(
            tmp_path,
            [_row(cost=1.0), _row(cost=None, model=_UNPRICED_SAMPLE_MODEL, prompt_tokens=1000)],
        )
        usage = R._llm_delta(path, since, "6")

        summary = _run_stubbed(
            tmp_path,
            monkeypatch,
            snaps=[_snap({"a": _quiz(hash="ha")}), _snap({"a": _quiz(hash="ha", prompt_version="6")})],
            stop_on_reviewed_loss=False,
            usage=usage,
            max_cost_usd=100.0,
            db_path=path,
        )

        gate = summary["cost_gate"]
        assert "error" not in gate, gate
        assert gate["version"]["coverage"] == 0.5, "1 次有价 + 1 次不可定价 ⇒ 覆盖 50%"
        assert gate["max_cost_usd"] == 100.0
        assert "估算[est]" in gate["estimate_note"]
        out = capsys.readouterr().out
        assert "本次预算闸只能覆盖 50.0% 的调用" in out, out
        # 花费分量也进了 summary（不是只留一个 $ 数字）
        assert summary["spent_known_usd"] == 1.0
        assert summary["spent_estimated_usd"] == 0.0
        assert summary["unpriced_calls"] == 1


# ==========================================================================
# 6 · `task_id` 真的传下去了（任务级账本的门票）
# ==========================================================================


class TestTaskLedgerWiring:
    def test_generate_for_note_passes_task_id(self, monkeypatch):
        """`_generate_for_note` 必须把 `task_id` 透传给生产实现

        改造前的形态是 `_generate_questions(note_id, None, None, version)` ——
        `task_id` 恒为 None ⇒ `_write_task_ledger()` 第一行 `if not task_id: return`
        ⇒ `task_runs.metadata["quiz_generation"]` 永远是空的（K2 §7.2 第 1 条）。
        """
        import app.tasks.understand_tasks as UT

        calls = []

        async def _fake(note_id, *args, **kwargs):
            calls.append((note_id, args, kwargs))

        monkeypatch.setattr(UT, "_generate_questions", _fake)

        err = asyncio.run(R._generate_for_note("n1", "6", "task-42"))

        assert err is None
        assert len(calls) == 1
        note_id, args, kwargs = calls[0]
        assert note_id == "n1"
        # 第 5 个位置参数就是 task_id（`_generate_questions` 的签名是
        # (note_id, target_categories, target_difficulty, question_prompt_version, task_id)）
        assert args == (None, None, "6", "task-42")

    def test_generate_for_note_without_task_id_is_backwards_compatible(self, monkeypatch):
        """不给 task_id 时行为与改造前逐字相同（脚本/用例直调的老路径）"""
        import app.tasks.understand_tasks as UT

        calls = []

        async def _fake(note_id, *args, **kwargs):
            calls.append(args)

        monkeypatch.setattr(UT, "_generate_questions", _fake)

        assert asyncio.run(R._generate_for_note("n1", "6")) is None
        assert calls[0] == (None, None, "6", None)

    def test_run_creates_task_row_and_hands_id_over(self, tmp_path, monkeypatch):
        """`_run` 必须先建 `task_runs` 行、再把 id 交给生产实现，并收尾那一行"""
        began, finished, handed = [], [], []

        async def _begin(db_path, note_id):  # noqa: ARG001
            began.append(note_id)
            return f"rerun-quiz-{note_id}"

        async def _finish(task_id, *, error):
            finished.append((task_id, error))

        async def _gen(note_id, version, task_id=None):  # noqa: ARG001
            handed.append(task_id)
            return None

        before = _snap({"a": _quiz()})
        after = _snap({"a": _quiz(prompt_version="6")})
        seen = [before, after]

        monkeypatch.setattr(R, "snapshot_note", lambda db, nid: seen.pop(0))
        monkeypatch.setattr(R, "_generate_for_note", _gen)
        monkeypatch.setattr(R, "_llm_delta", lambda *a, **k: dict(_USAGE_ZERO))
        monkeypatch.setattr(R, "_begin_task_run_row", _begin)
        monkeypatch.setattr(R, "_finish_task_run_row", _finish)
        monkeypatch.setattr(R, "task_ledger_available", lambda db: True)

        out_dir = tmp_path / "out"
        out_dir.mkdir()
        summary = asyncio.run(
            R._run(
                [_note()],
                tmp_path / "fake.db",
                out_dir,
                version="6",
                stop_on_reviewed_loss=True,
                progress_path=out_dir / "progress.jsonl",
            )
        )

        assert began == ["n1"]
        assert handed == ["rerun-quiz-n1"], "task_id 没传到生产实现 ⇒ 账本永远是空的"
        assert finished == [("rerun-quiz-n1", None)], "行必须收尾，不能永远 running"
        assert summary["notes"][0]["task_id"] == "rerun-quiz-n1"
        assert summary["task_ledger"] is True


# ==========================================================================
# 7 · 转正后的"无状态题"必须能被数出来（M3：45 道新题 0 行状态）
# ==========================================================================


class TestQuizzesWithoutState:
    """`review_states` 里不存在的题必须在**每次**真跑的产物里出现一个数字

    为什么不能只靠"孤儿"：那条数的是"状态指向已删题"（多出来的行），
    这里数的是"题没有状态"（少掉的行）—— 方向相反，一条覆盖不到另一条。
    真库 `9948c4e1` 那次重跑的形态正是后者：45 道题、0 行状态，账本上一个字都没有。

    ## 2026-11-25：从"只报告"升级为**有条件的**阻断

    | 形态 | 判据 |
    |---|---|
    | `added>0` 且**新增行里**有题没有状态 | **blocking**（`quizzes_without_state`）—— 转正成功却漏建状态 = M3 那个缺陷 |
    | `added==0`（生成失败没转正 / 全是历史脏行） | 只报告（做成阻断会让"这一批没跑成"再叠一条"库坏了"的假红） |

    ⚠️ 阻断用的是 `added_without_state` 而不是绝对值：真库现有 **693 道历史题没有
    状态行**（18 篇，2026-11-25 只读实测），绝对值口径会在这些笔记上假停。
    """

    def test_added_rows_without_state_block(self):
        """★ 用例 6a：转正了（`added>0`）却漏建状态 ⇒ blocking 亮"""
        before = _snap({"old": _quiz(hash="h1")}, logs={"old": 1}, states={"old": {"review_count": 1}})
        after = _snap({"new": _quiz(hash="h2", prompt_version="6")})  # 只有题、没有状态

        diff = diff_snapshots(before, after)

        assert diff["quizzes_without_state"] == 1
        assert diff["quizzes_without_state_ids"] == ["new"]
        assert diff["added_without_state"] == ["new"]
        verdict = judge(diff)
        assert "quizzes_without_state" in verdict["blocking"], verdict["blocking"]
        assert verdict["blocking"]["quizzes_without_state"]["added_without_state"] == ["new"]

    def test_zero_when_states_cover_all_quizzes(self):
        """反向：每道题都有状态 ⇒ 0（修复后的正常形态，别把它变成常亮红灯）"""
        after = _snap({"a": _quiz(prompt_version="6")}, states={"a": {"review_count": 0}})
        diff = diff_snapshots(_snap({}), after)
        assert diff["quizzes_without_state"] == 0
        assert diff["quizzes_without_state_ids"] == []
        assert diff["added_without_state"] == []
        assert judge(diff)["blocking"] == {}

    def test_preexisting_stateless_rows_stay_report_only(self):
        """★ 用例 6b：**历史**无状态题 + 本次新增行都有状态 ⇒ 只报告，不阻断

        撤掉"只算新增"这条收窄就红：真库 693 道历史脏行会让任何一次"加了新题"的
        重跑立刻停手（假红）。
        """
        before = _snap({"legacy": _quiz(hash="h0")})  # 跑前就没有状态行（历史脏数据）
        after = _snap(
            {"legacy": _quiz(hash="h0", prompt_version="6"), "new": _quiz(hash="h9", prompt_version="6")},
            states={"new": {"review_count": 0}},
        )

        diff = diff_snapshots(before, after)

        assert diff["added"] == 1
        assert diff["quizzes_without_state"] == 1, "历史那道仍要**报出来**"
        assert diff["added_without_state"] == []
        assert judge(diff)["pass_b1_invariants"] is True, judge(diff)["blocking"]


# ==========================================================================
# 8 · 缺陷 A：`--note-id` 优先于 `min_quizzes`，空转必须**显式**（非 0 退出码）
# ==========================================================================
#
# 2026-11-25 实测：对一篇**存量题 0 道**的笔记执行
#
#     --plan --note-id 9a1215fc-... --target-version 6
#
# 旧实现输出 `候选 0 篇 / 存量题 0 道 / 退出码 0` —— 什么都没做，却说自己成功。
# 根因是过滤顺序（先 `min_quizzes` 后 `--note-id`，`rerun_quiz_questions.py:342-347`）。
#
# | 用例 | 撤掉修复会怎样（这就是"撤掉即红"的凭据） |
# |---|---|
# | 点名 0 题笔记 ⇒ 被选中 | 旧实现先按 `min_quizzes=1` 滤掉 ⇒ `notes == []` |
# | 点名全被排除 ⇒ 退出码 2 | 旧实现打印"候选 0 篇"并 `return 0` |
# | 批量模式行为不变 | 若把 `min_quizzes` 无脑豁免给批量 ⇒ `excluded == []`（"0 题笔记"变候选） |
# | 排除原因可读 | 旧实现没有任何原因字段/日志行 |

_DRIVER_DB_DDL = """
CREATE TABLE notes (id TEXT PRIMARY KEY, title TEXT, trashed_at TEXT, user_id TEXT);
CREATE TABLE knowledge_cards (id TEXT PRIMARY KEY, note_id TEXT);
CREATE TABLE quiz_items (
    id TEXT PRIMARY KEY, note_id TEXT, is_shadow INTEGER DEFAULT 0,
    prompt_version TEXT, review_count INTEGER DEFAULT 0,
    question TEXT, answer TEXT, question_type TEXT, difficulty TEXT,
    interval INTEGER DEFAULT 0, repetition INTEGER DEFAULT 0,
    easiness_factor REAL DEFAULT 2.5, next_review_at TEXT, last_reviewed_at TEXT,
    content_hash TEXT, metadata TEXT
);
CREATE TABLE review_logs (id TEXT PRIMARY KEY, quiz_id TEXT);
CREATE TABLE review_states (
    id TEXT PRIMARY KEY, item_type TEXT, item_id TEXT,
    review_count INTEGER DEFAULT 0, last_reviewed_at TEXT,
    interval_days INTEGER DEFAULT 0, repetition INTEGER DEFAULT 0,
    easiness_factor REAL DEFAULT 2.5, next_review_at TEXT
);
CREATE TABLE task_runs (task_id TEXT PRIMARY KEY, metadata TEXT);
"""


def _driver_db(
    tmp_path,
    *,
    notes,
    cards=(),
    quizzes=(),
    logs=(),
    states=(),
    task_rows=(),
    name="driver.db",
):
    """造一个**只含驱动器用得上的那几张表**的临时库（真 sqlite 文件）

    `select_candidates` / `read_generation_ledger` 都是 `mode=ro` 直读文件，所以
    "造一个库"是最省事的夹具：不拉 SQLAlchemy、不碰真库、也不依赖 `test_db`。

    Args:
        notes: `[(note_id, title, trashed_at|None), ...]`
        cards: `[note_id, ...]`（每项一张卡）
        quizzes: `[{"id","note_id","version":"1","shadow":False,"review_count":0}, ...]`
        logs: `[quiz_id, ...]`（每条变量的含义：这道题有一条复习记录）
        states: `[{"item_id","review_count"}]`
        task_rows: `[(task_id, metadata_dict|None), ...]`
    """
    path = tmp_path / name
    con = sqlite3.connect(path)
    try:
        con.executescript(_DRIVER_DB_DDL)
        for nid, title, trashed in notes:
            con.execute("INSERT INTO notes (id,title,trashed_at,user_id) VALUES (?,?,?,'u1')", (nid, title, trashed))
        for i, nid in enumerate(cards):
            con.execute("INSERT INTO knowledge_cards (id,note_id) VALUES (?,?)", (f"card-{i:03d}", nid))
        for i, q in enumerate(quizzes):
            con.execute(
                """INSERT INTO quiz_items (id,note_id,is_shadow,prompt_version,review_count,
                       question,answer,question_type)
                   VALUES (?,?,?,?,?,?,?,'choice')""",
                (
                    q["id"],
                    q["note_id"],
                    1 if q.get("shadow") else 0,
                    q.get("version", "1"),
                    q.get("review_count", 0),
                    q.get("question", f"题{i}"),
                    q.get("answer", "答"),
                ),
            )
        for i, qid in enumerate(logs):
            con.execute("INSERT INTO review_logs (id,quiz_id) VALUES (?,?)", (f"log-{i:03d}", qid))
        for i, st in enumerate(states):
            con.execute(
                "INSERT INTO review_states (id,item_type,item_id,review_count) VALUES (?,?,?,?)",
                (f"st-{i:03d}", "quiz", st["item_id"], st.get("review_count", 0)),
            )
        for task_id, meta in task_rows:
            con.execute(
                "INSERT INTO task_runs (task_id,metadata) VALUES (?,?)",
                (task_id, None if meta is None else json.dumps(meta, ensure_ascii=False)),
            )
        con.commit()
    finally:
        con.close()
    return path


def _no_env_mutation(p):  # noqa: ARG001 - 替换 `_point_app_at_db`，别让用例改全局 DATABASE_URL
    return "sqlite+aiosqlite:///stubbed"


class TestNoteIdSelection:
    """`--note-id` 显式点名 vs `min_quizzes` 默认值（缺陷 A）"""

    def test_explicit_note_id_beats_min_quizzes(self, tmp_path):
        """★ 用例 1：`--note-id` 点名一篇 **0 题**笔记 ⇒ 被选中（不再需要 `--min-quizzes 0`）

        同一篇笔记在**批量模式**下仍然被排除（那是用例 3）—— 两件事必须能分开：
        "用户点名了这一篇"（显式意图）与"这篇没有存量题"（规模旋钮）。
        """
        db = _driver_db(tmp_path, notes=[("zero-quiz-note", "零题笔记", None)], cards=["zero-quiz-note"] * 12)

        # 旧实现的形状（先 min_quizzes 后 note-id）⇒ 点名也救不回来
        assert R.list_candidates(db) == [], "0 题笔记在批量模式下确实不该入选"

        sel = R.select_candidates(db, note_ids=["zero-quiz-note"])

        assert [n["note_id"] for n in sel["notes"]] == ["zero-quiz-note"], "显式点名必须豁免 min_quizzes"
        assert sel["excluded"] == [], "点名的笔记被选中 ⇒ 不该同时出现在排除清单里"
        (req,) = sel["requested"]
        assert req["selected"] is True
        assert req["legacy_quizzes"] == 0 and req["cards"] == 12
        assert "不受 --min-quizzes 1 限制" in req["reason"], "豁免本身也要说出来（静默豁免同样是谎）"

    def test_batch_mode_still_filters_and_explains(self, tmp_path, capsys):
        """★ 用例 3：无 `--note-id` 时行为**不变**：0 题笔记仍按 `min_quizzes` 排除，但要**说明原因**"""
        db = _driver_db(
            tmp_path,
            notes=[("zero-quiz-note", "零题笔记", None), ("three-quiz-note", "三题笔记", None)],
            cards=["zero-quiz-note", "three-quiz-note"],
            quizzes=[{"id": f"q{i}", "note_id": "three-quiz-note"} for i in range(3)],
        )

        sel = R.select_candidates(db)

        assert [n["note_id"] for n in sel["notes"]] == ["three-quiz-note"], "批量行为不许变"
        (only,) = sel["excluded"]
        assert only["note_id"] == "zero-quiz-note"
        assert only["codes"] == [R.EXCLUDED_MIN_QUIZZES]
        assert "存量题 0 < min_quizzes 1" in only["reason"]
        assert "--min-quizzes 0" in only["hint"], "提示里必须给出绕过办法（照抄实测输出的形状）"
        assert sel["stats"]["excluded_by_code"] == {R.EXCLUDED_MIN_QUIZZES: 1}

        # 打印也要带原因：`--plan` 不产生产物目录，stdout 是唯一出口
        R._report_selection(sel)
        out = capsys.readouterr().out
        assert "排除 1 篇" in out
        assert "存量题 0 < min_quizzes 1" in out
        assert "--min-quizzes 0" in out

    def test_plan_on_zero_quiz_note_selects_it(self, tmp_path, capsys, monkeypatch):
        """★ 用例 1 的 CLI 证据：`--plan --note-id <0 题笔记>` 打印"候选 1 篇"并**退出码 0**

        旧实现在这里打印 `候选 0 篇`（且退出码也是 0）—— "什么都没做却说成功"的原形。
        """
        monkeypatch.setattr(R, "_point_app_at_db", _no_env_mutation)
        db = _driver_db(tmp_path, notes=[("zero-quiz-note", "零题笔记", None)], cards=["zero-quiz-note"] * 12)

        rc = R.main(["--db", str(db), "--plan", "--note-id", "zero-quiz-note"])

        out = capsys.readouterr().out
        assert rc == 0, out
        assert "候选 1 篇" in out, out
        assert "✔ 选中 zero-qui" in out, out
        assert "不受 --min-quizzes 1 限制" in out, out

    def test_all_requested_excluded_exits_2(self, tmp_path, capsys, monkeypatch):
        """★ 用例 2：`--note-id` 点名的笔记**全被排除** ⇒ 退出码 2 且输出含排除原因

        这里用 `--only-reviewed` 造排除：它**不豁免**（没有默认值，是用户的第二条显式意图），
        所以点名的笔记仍可能被排除 —— 但这次**必须**退出非 0 并说清楚。
        """
        monkeypatch.setattr(R, "_point_app_at_db", _no_env_mutation)
        db = _driver_db(
            tmp_path,
            notes=[("quiz-never-reviewed", "有题但没复习过", None)],
            cards=["quiz-never-reviewed"],
            quizzes=[{"id": "q1", "note_id": "quiz-never-reviewed"}],
        )

        rc = R.main(["--db", str(db), "--plan", "--note-id", "quiz-never-reviewed", "--only-reviewed"])

        out = capsys.readouterr().out
        assert rc == 2, f"空转必须是显式的（旧实现返回 0）：{out}"
        assert "一篇都没被选中" in out, out
        assert "退出码 2" in out, out
        assert "--only-reviewed" in out, "退出信息里要带**具体原因**，不能只说'没选中'"
        assert "没有复习过的存量题" in out, out

    def test_unknown_note_id_exits_2(self, tmp_path, capsys, monkeypatch):
        """点名的 id 在库里查无（或已进回收站）同样不许静默退出 0"""
        monkeypatch.setattr(R, "_point_app_at_db", _no_env_mutation)
        db = _driver_db(
            tmp_path,
            notes=[("trashed-note", "回收站里的笔记", "2026-11-20 10:00:00")],
            cards=["trashed-note"] * 3,
        )

        rc = R.main(["--db", str(db), "--plan", "--note-id", "trashed-note"])

        out = capsys.readouterr().out
        assert rc == 2, out
        assert "查无 1" in out, out
        assert "回收站" in out, out

    def test_apply_writes_exclusion_reasons_into_run_json(self, tmp_path, monkeypatch):
        """排除原因必须进 `run.json`（终端输出会消失，产物才是事后可查的那一份）"""

        async def _fake_run(notes, db_path, out_dir, **kw):  # noqa: ARG001
            return {
                "target_version": "6",
                "notes": [],
                "failures": [],
                "aborted": None,
                "task_ledger": True,
                "unpriced_calls": 0,
                "spent_usd": 0.0,
                "cost_gate": {},
            }

        monkeypatch.setattr(R, "_point_app_at_db", _no_env_mutation)
        monkeypatch.setattr(R, "_run", _fake_run)
        db = _driver_db(
            tmp_path,
            notes=[("zero-quiz-note", "零题笔记", None), ("three-quiz-note", "三题笔记", None)],
            cards=["zero-quiz-note", "three-quiz-note"],
            quizzes=[{"id": f"q{i}", "note_id": "three-quiz-note"} for i in range(3)],
        )
        out = tmp_path / "out"

        rc = R.main(["--db", str(db), "--apply", "--out", str(out)])

        assert rc == 0
        summary = json.loads((out / "run.json").read_text(encoding="utf-8"))
        sel = summary["selection"]
        assert sel["excluded_total"] == 1
        (entry,) = sel["excluded"]
        assert entry["note_id"] == "zero-quiz-note"
        assert "存量题 0 < min_quizzes 1" in entry["reason"]
        assert sel["stats"]["excluded_by_code"] == {R.EXCLUDED_MIN_QUIZZES: 1}
        assert sel["stats"]["selected"] == 1
        assert sel["stats"]["min_quizzes"] == 1
        assert [n["note_id"] for n in sel["selected"]] == ["three-quiz-note"]


class TestGenerationExpectation:
    """缺陷 B 的"预期"来源：`generation_expectation` 的七条规则（顺序即优先级）"""

    @staticmethod
    def _read(ledger, *, available=True):
        return {"available": available, "ledger": ledger, "why": "ok"}

    def test_cleaned_ledger_is_expected(self):
        """规则 4：生产账本自述 `status=cleaned` ⇒ 它亲口说了"一题未出"（最硬的证据）"""
        exp = R.generation_expectation(
            cards=12,
            before_total=0,
            error=None,
            ledger_read=self._read(
                {"questions_total": 0, "batches_total": 2, "failed_batches": [1, 2], "promotion": {"status": "cleaned"}}
            ),
        )

        assert exp["expected"] is True
        assert "promotion.status=cleaned" in exp["reason"]
        assert exp["evidence"]["questions_total"] == 0
        assert exp["evidence"]["failed_batches"] == [1, 2]

    def test_before_total_positive_is_handled_by_the_old_criterion(self):
        """规则 1：跑前有题 ⇒ False（旧 `quiz_count_anomaly` 管，绝不重复计）"""
        exp = R.generation_expectation(cards=3, before_total=2, error=None, ledger_read=None)
        assert exp["expected"] is False
        assert "quiz_count_anomaly" in exp["reason"]

    def test_loud_failure_is_not_silent(self):
        """规则 2：生成抛了异常 ⇒ False（"响着失败"进 `failures`/`task_runs`，不是本条要抓的形态）"""
        exp = R.generation_expectation(
            cards=5, before_total=0, error="QuizGenerationIncomplete: 批次不完整", ledger_read=None
        )
        assert exp["expected"] is False
        assert "响着失败" in exp["reason"]

    def test_note_without_cards_is_not_expected(self):
        """规则 3：**没卡**的笔记 0 题是唯一正确结果（`understand_tasks.py:3289-3291` 直接 return）"""
        exp = R.generation_expectation(cards=0, before_total=0, error=None, ledger_read=None)
        assert exp["expected"] is False
        assert "3289" in exp["reason"]

    def test_ledger_without_generation_key_is_not_expected(self):
        """规则 6：账本可读但没有 `quiz_generation` ⇒ 没走到第 5 步（跑中被删/回收站），不亮

        这条是"不误报"的关键之一：它与"跑完静默空转"在题数上完全同形（0→0）。
        """
        exp = R.generation_expectation(
            cards=9, before_total=0, error=None, ledger_read={"available": True, "ledger": None, "why": "没有键"}
        )
        assert exp["expected"] is False
        assert "没走到第 5 步" in exp["reason"]

    def test_unreadable_ledger_falls_back_to_inference(self):
        """规则 7：账本读不到 ⇒ 推断（有卡 + 没抛错 + 仍 0 题 ⇒ 静默返回是唯一路径）"""
        exp = R.generation_expectation(cards=9, before_total=0, error=None, ledger_read=None)
        assert exp["expected"] is True
        assert "唯一可能路径" in exp["reason"]

    def test_promoted_ledger_with_zero_quizzes_is_a_contradiction(self):
        """规则 5：账本说转正了却 0 题 —— 矛盾状态，必须亮"""
        exp = R.generation_expectation(
            cards=4,
            before_total=0,
            error=None,
            ledger_read=self._read({"questions_total": 6, "promotion": {"status": "promoted", "promoted": 6}}),
        )
        assert exp["expected"] is True
        assert "矛盾状态" in exp["reason"]

    def test_unknown_promotion_status_is_not_expected(self):
        """既不是 cleaned 也不是 promoted ⇒ 不足以判定"该出题"（保守：不亮）"""
        exp = R.generation_expectation(
            cards=4, before_total=0, error=None, ledger_read=self._read({"promotion": {"status": "rolled_back"}})
        )
        assert exp["expected"] is False


class TestReadGenerationLedger:
    """`task_runs.metadata["quiz_generation"]` 的读取层（只读；区分"读不到"与"没有明细"）"""

    def test_reads_the_ledger_written_by_production(self, tmp_path):
        db = _driver_db(
            tmp_path,
            notes=[("n1", "笔记", None)],
            task_rows=[("task-1", {"quiz_generation": {"questions_total": 0, "promotion": {"status": "cleaned"}}})],
        )

        read = R.read_generation_ledger(db, "task-1")

        assert read["available"] is True
        assert read["ledger"]["promotion"]["status"] == "cleaned"

    def test_row_without_the_key_is_available_but_empty(self, tmp_path):
        """行在、`metadata` 里别的键在，但没有 `quiz_generation` ⇒ available=True / ledger=None

        这个区分很重要：`available=False` 会退回"推断"（⇒ 可能误报），
        而 `available=True + ledger=None` 明确说明"这次没走到第 5 步"（⇒ 不报）。
        """
        db = _driver_db(tmp_path, notes=[("n1", "笔记", None)], task_rows=[("task-1", {"other": 1})])

        read = R.read_generation_ledger(db, "task-1")

        assert read["available"] is True
        assert read["ledger"] is None
        assert "quiz_generation" in read["why"]

    def test_missing_row_and_missing_table_are_unavailable(self, tmp_path):
        """行缺失 / 表缺失 / 没 task_id ⇒ `available=False`（退回推断，而不是"没有明细"）"""
        db = _driver_db(tmp_path, notes=[("n1", "笔记", None)])

        assert R.read_generation_ledger(db, "no-such-task")["available"] is False
        assert R.read_generation_ledger(db, None)["available"] is False
        assert R.read_generation_ledger(tmp_path / "not-there.db", "task-1")["available"] is False


# ==========================================================================
# 9 · 缺陷 B：0 题笔记"该出题却没出"必须亮（旧判据 `before_total > 0` ⇒ 全盲）
# ==========================================================================
#
# 生产实现在 `understand_tasks.py:3989-4006` 有一条**静默返回**分支：
# `total_questions == 0` 且无旧题 ⇒ 删影子、写账本（`promotion.status="cleaned"`）、
# `return`，**不抛异常**。⇒ "跑前 0 题"的笔记恰恰是唯一没有异常保护的形态，
# 旧判据（要求 `before_total > 0`）对它全盲。


class TestQuizGenerationEmptyGuard:
    def test_empty_note_that_generated_nothing_blocks(self):
        """★ 用例 4：0 题笔记跑完仍是 0 题（生成失败）⇒ blocking 亮

        撤掉修复就红：下面最后两行断言**旧判据不会亮** —— 也就是说这条用例
        在旧代码上 `blocking == {}`（假绿）。
        """
        expectation = R.generation_expectation(
            cards=12,
            before_total=0,
            error=None,
            ledger_read={
                "available": True,
                "ledger": {"questions_total": 0, "promotion": {"status": "cleaned"}},
                "why": "ok",
            },
        )
        diff = diff_snapshots(_snap({}), _snap({}), expectation=expectation)

        assert diff["expected_quizzes"] is True
        verdict = judge(diff)
        assert "quiz_generation_empty" in verdict["blocking"], verdict["blocking"]
        assert verdict["pass_b1_invariants"] is False
        blocking = verdict["blocking"]["quiz_generation_empty"]
        assert blocking["cards"] == 12
        assert "cleaned" in blocking["expected_because"]
        assert blocking["evidence"]["questions_total"] == 0
        # 旧判据在这个形态上**不会**亮 —— 这正是缺陷 B
        assert "quiz_count_anomaly" not in verdict["blocking"]

    def test_empty_note_that_produced_quizzes_is_green(self):
        """★ 用例 5：0 题笔记跑完**出了题** ⇒ 不亮"""
        expectation = R.generation_expectation(
            cards=12,
            before_total=0,
            error=None,
            ledger_read={
                "available": True,
                "ledger": {"questions_total": 9, "promotion": {"status": "promoted", "promoted": 9, "reused": 0}},
                "why": "ok",
            },
        )
        diff = diff_snapshots(
            _snap({}),
            _snap({"new": _quiz(hash="h9", prompt_version="6")}, states={"new": {"review_count": 0}}),
            expectation=expectation,
        )

        assert diff["before_total"] == 0 and diff["after_total"] == 1
        assert judge(diff)["pass_b1_invariants"] is True

    def test_empty_note_without_cards_stays_green(self):
        """不误报①：**没卡**的笔记（"B 组无题但卡是空的"）—— 0→0 也不许亮"""
        expectation = R.generation_expectation(cards=0, before_total=0, error=None, ledger_read=None)
        diff = diff_snapshots(_snap({}), _snap({}), expectation=expectation)

        assert diff["expected_quizzes"] is False
        assert judge(diff)["blocking"] == {}

    def test_loud_failure_stays_green(self):
        """不误报②：生成**抛了异常** ⇒ 走 `failures`，本条判据不亮（否则一次超时就把整批停掉）"""
        expectation = R.generation_expectation(cards=9, before_total=0, error="ReadTimeout: 900s", ledger_read=None)
        diff = diff_snapshots(_snap({}), _snap({}), expectation=expectation)

        assert judge(diff)["blocking"] == {}

    def test_no_expectation_means_old_behaviour(self):
        """不误报③：不传 `expectation` 的调用方（老脚本/老用例）拿到的是旧行为"""
        diff = diff_snapshots(_snap({}), _snap({}))
        assert diff["expected_quizzes"] is False
        assert diff["expectation"] == {}
        assert judge(diff)["blocking"] == {}

    def test_before_positive_keeps_the_old_key_only(self):
        """不误报④：跑前有题的形态仍由 `quiz_count_anomaly` 报，**不**叠一条新键"""
        before = _snap({"a": _quiz(hash="ha")})
        expectation = R.generation_expectation(cards=3, before_total=1, error=None, ledger_read=None)
        diff = diff_snapshots(before, _snap({}), expectation=expectation)
        verdict = judge(diff)

        assert "quiz_count_anomaly" in verdict["blocking"]
        assert "quiz_generation_empty" not in verdict["blocking"]


class TestEmptyGenerationWiring:
    """`_run` 真的把三样证据接上了（判据单元对了、接线错了同样是假绿）"""

    def test_run_aborts_on_silently_empty_generation(self, tmp_path, monkeypatch):
        """端到端：0 题笔记 + 账本说 `cleaned` + 跑完仍 0 题 ⇒ 停手 + ABORT.json + 退出码 4

        撤掉修复就红：`diff_snapshots` 不接 `expectation` 时这一篇 `blocking == {}`，
        `summary["aborted"] is None`，整批继续往下跑（并最终 `return 0`）。
        """
        db = _driver_db(
            tmp_path,
            notes=[("zero-quiz-note", "零题笔记", None)],
            cards=["zero-quiz-note"] * 9,
            task_rows=[
                (
                    "rerun-quiz-zero-quiz-note",
                    {"quiz_generation": {"questions_total": 0, "promotion": {"status": "cleaned"}}},
                )
            ],
        )

        summary = _run_stubbed(
            tmp_path,
            monkeypatch,
            snaps=[_snap({}), _snap({})],
            stop_on_reviewed_loss=False,
            notes=[_note("zero-quiz-note", cards=9, legacy_quizzes=0, quizzes=0)],
            db_path=db,
        )

        assert summary["aborted"] is not None, "0 题笔记静默空转必须停手"
        assert "quiz_generation_empty" in summary["aborted"]["blocking"]
        assert "库不变量" in summary["aborted"]["reason"]
        assert (tmp_path / "out" / "ABORT.json").exists()
        (line,) = [
            json.loads(x)
            for x in (tmp_path / "out" / "progress.jsonl").read_text(encoding="utf-8").splitlines()
            if x.strip()
        ]
        assert line["expected_quizzes"] is True
        assert line["quiz_generation_empty"] is True

    def test_run_rolls_on_when_half_of_the_evidence_is_missing(self, tmp_path, monkeypatch):
        """账本里没有出题明细（跑中被删/回收站）⇒ 同样 0→0，但**不许**停手

        这一条是"不误报"在**接线层**的钉子：判据本身会放过它（`expected=False`），
        但只有真的从库里读到那行 `metadata` 才算数。
        """
        db = _driver_db(
            tmp_path,
            notes=[("zero-quiz-note", "零题笔记", None)],
            cards=["zero-quiz-note"] * 9,
            task_rows=[("rerun-quiz-zero-quiz-note", {"some_other_key": 1})],
        )

        summary = _run_stubbed(
            tmp_path,
            monkeypatch,
            snaps=[_snap({}), _snap({})],
            stop_on_reviewed_loss=False,
            notes=[_note("zero-quiz-note", cards=9, legacy_quizzes=0, quizzes=0)],
            db_path=db,
        )

        assert summary["aborted"] is None, summary["aborted"]
        assert summary["notes"][0]["diff"]["expected_quizzes"] is False


# ==========================================================================
# 10 · 2026-11-25 审计：两道**死门禁**与退出码谎报
# ==========================================================================
#
# 这一组与前面九组的区别是**不许手搓快照**：P0-A 的病根正是"单测手搓了一个生产
# 永远产不出来的快照形状"，于是测试绿、门禁死。下面全部跑在**生产函数**上 ——
# `R.snapshot_note`（真 sqlite 文件，与 `_run` 逐字同一条 SQL）+ `diff_snapshots`
# + `judge` + `R.main`。
#
# | 缺陷 | 旧形态 | 撤掉修复后的表现（"撤掉即红"的凭据） |
# |---|---|---|
# | P0-A 孤儿门禁 | 快照把 `review_states` 限制在"本篇现存题"内 ⇒ 与"孤儿"的定义互斥 | 造出孤儿后 `orphan_states_after == []`、`blocking == {}` |
# | P0-B 退出码 | `main()` 打印完 `失败 N 篇` 照样 `return 0` | 生成抛异常 ⇒ `RC = 0`（`task_runs` 却是 `failed`） |
# | P1 影子残留 | 快照不筛 `is_shadow` ⇒ 残留影子被入口清掉后算进 `deleted` ⇒ `reuse_missed` 假阳 | `blocking == {'reuse_missed': [<影子 id>]}` ⇒ 整批中止（rc 4）+ 错误诊断 |
# | P1 `--all` | 只在 parser 注册，全文无 `args.all` | `--all --plan` 与不带它**逐字相同**（0 存量题的笔记进不了候选） |
# | P1 `no_progress` | 空转（没加/没删/没复用）全绿 | `judge(diff)["blocking"] == {}` |
# | P1 `quizzes_without_state` | 只报不拦 | 新增行漏建状态也不阻断 |

_ORPHAN_STATE_ID = "d26823c3-0000-4000-8000-0000000000aa"


def _db_exec(db: Path, *statements) -> None:
    """在临时库上执行几条写语句（用例自己"制造一次重跑"的副作用）"""
    con = sqlite3.connect(db)
    try:
        for sql, params in statements:
            con.execute(sql, params)
        con.commit()
    finally:
        con.close()


def _snap_before_after(db: Path, note_id: str, *mutations):
    """跑前快照 → 造副作用 → 跑后快照（两次都用**生产 SQL**）"""
    before = R.snapshot_note(db, note_id)
    before["target_version"] = "6"
    _db_exec(db, *mutations)
    after = R.snapshot_note(db, note_id)
    after["target_version"] = "6"
    return before, after


class TestOrphanGateOnProductionSql:
    """P0-A：孤儿门禁必须**结构上可能**报警（旧快照形状不可能，见模块 docstring §「缺陷 C」）

    真库只读实测（2026-11-25，`PRAGMA foreign_key_list(review_states)` 为空）：

    | 口径 | 真库 |
    |---|---|
    | 全库孤儿状态 | **1**（`d26823c3-…`、`review_count=1`、`next_review_at=2026-11-08`） |
    | 全库孤儿日志 | **0**（9 条日志里 7 条是卡复习，`quiz_id` 本来就 `NULL`） |
    """

    def test_orphan_state_created_by_a_run_is_detected(self, tmp_path):
        """★ 用例 1：生产 SQL 上造孤儿 ⇒ `orphan_states_after` 非空 ⇒ blocking 亮"""
        db = _driver_db(
            tmp_path,
            notes=[("n1", "笔记", None)],
            cards=["n1"],
            quizzes=[{"id": "q-kept", "note_id": "n1"}, {"id": "q-doomed", "note_id": "n1"}],
            states=[
                {"item_id": "q-kept", "review_count": 0},
                {"item_id": "q-doomed", "review_count": 1},
            ],
        )
        before, after = _snap_before_after(
            db,
            "n1",
            # 一次"删题"（合法的内容改写：题与它的状态行一起删）
            ("DELETE FROM quiz_items WHERE id='q-doomed'", ()),
            ("DELETE FROM review_states WHERE item_id='q-doomed'", ()),
            # ★ 缺陷本体：真库里那条孤儿长这样 —— 状态行指向一道**不存在**的题
            (
                "INSERT INTO review_states (id,item_type,item_id,review_count) VALUES ('st-orphan','quiz',?,1)",
                (_ORPHAN_STATE_ID,),
            ),
        )

        assert before["orphan_states"] == [], "跑前库里没有孤儿"
        assert after["orphan_states"] == [_ORPHAN_STATE_ID], "★ 生产 SQL 必须看得见它"

        diff = diff_snapshots(before, after)
        assert diff["orphan_states_after"] == [_ORPHAN_STATE_ID], "★ 这一项必须非空"
        assert diff["orphan_states_new"] == [_ORPHAN_STATE_ID]
        verdict = judge(diff)
        assert "orphan_states_up" in verdict["blocking"], verdict["blocking"]
        assert verdict["blocking"]["orphan_states_up"]["new_ids"] == [_ORPHAN_STATE_ID]
        assert verdict["pass_b1_invariants"] is False

        # 撤掉修复就红：旧口径（"本篇状态里、指向本篇已不存在题目的 id"）在这里**必然为空** ——
        # 因为快照 SQL 只取 `item_id IN (本篇现存题)`，与孤儿的定义互斥。
        assert [qid for qid in after["review_states"] if qid not in after["quizzes"]] == []

    def test_orphan_log_is_detected_and_card_logs_are_not(self, tmp_path):
        """孤儿日志同一条纪律：`quiz_id IS NOT NULL` 才算，卡复习的 `NULL` 不是孤儿"""
        db = _driver_db(
            tmp_path,
            notes=[("n1", "笔记", None)],
            cards=["n1"],
            quizzes=[{"id": "q1", "note_id": "n1"}, {"id": "q2", "note_id": "n1"}],
            states=[{"item_id": "q1", "review_count": 0}, {"item_id": "q2", "review_count": 0}],
        )
        # 真库 9 条日志里 7 条长这样（卡复习，`quiz_id` 为 NULL）—— 不许算成孤儿
        _db_exec(db, ("INSERT INTO review_logs (id,quiz_id) VALUES ('card-log',NULL)", ()))

        before, after = _snap_before_after(
            db,
            "n1",
            ("DELETE FROM quiz_items WHERE id='q1'", ()),
            ("INSERT INTO review_logs (id,quiz_id) VALUES ('orphan-log','q-gone')", ()),
        )

        assert before["orphan_logs"] == [], "NULL quiz_id 的卡复习日志不是孤儿"
        assert after["orphan_logs"] == ["q-gone"]
        diff = diff_snapshots(before, after)
        assert diff["orphan_logs_new"] == ["q-gone"]
        assert "orphan_logs_up" in judge(diff)["blocking"]

    def test_real_db_baseline_orphan_does_not_block(self, tmp_path):
        """★ 用例 2：基线里那条历史孤儿仍在（绝对值非零）⇒ **不许**误停，只判增量

        真库现状：`review_states.item_id=d26823c3-…`（用户真复习过，`review_count=1`）
        指向一道已经不存在的题。它与本次重跑无关 —— 用"非空即拦"会在第一次真跑就
        停在一笔历史旧账上（与 `fk_violations_up` 完全同理）。
        """
        db = _driver_db(
            tmp_path,
            notes=[("n1", "笔记", None)],
            cards=["n1"],
            quizzes=[{"id": "q-old", "note_id": "n1"}, {"id": "q-kept", "note_id": "n1"}],
            states=[
                {"item_id": "q-old", "review_count": 0},
                {"item_id": "q-kept", "review_count": 0},
                {"item_id": _ORPHAN_STATE_ID, "review_count": 1},  # ⇐ 历史孤儿（基线）
            ],
        )
        before, after = _snap_before_after(
            db,
            "n1",
            ("DELETE FROM quiz_items WHERE id='q-old'", ()),
            ("DELETE FROM review_states WHERE item_id='q-old'", ()),
            (
                "INSERT INTO quiz_items"
                " (id,note_id,is_shadow,prompt_version,question,answer,question_type)"
                " VALUES ('q-new','n1',0,'6','新题','新答','choice')",
                (),
            ),
            (
                "INSERT INTO review_states (id,item_type,item_id,review_count) VALUES ('st-new','quiz','q-new',0)",
                (),
            ),
        )

        assert before["orphan_states"] == [_ORPHAN_STATE_ID]
        assert after["orphan_states"] == [_ORPHAN_STATE_ID], "那条历史孤儿还在（绝对值仍然非零）"

        diff = diff_snapshots(before, after)
        assert diff["orphan_states_after"] == [_ORPHAN_STATE_ID], "绝对值非零 ≠ 这次跑坏了"
        assert diff["orphan_states_new"] == []
        assert judge(diff)["blocking"] == {}, "基线孤儿不许让第一次跑停手"


class TestNoProgress:
    """P1：`added=0 and deleted=0 and survived_reused=0` 的"空转"必须亮"""

    def test_nothing_changed_is_blocking(self):
        """★ 用例 6 正例：跑前有题、跑完**一模一样的题** ⇒ `no_progress` 阻断"""
        before = _snap(
            {"a": _quiz(hash="ha", prompt_version="1"), "b": _quiz(hash="hb", prompt_version="1")},
            states={"a": {"review_count": 0}, "b": {"review_count": 0}},
        )
        after = _snap(
            {"a": _quiz(hash="ha", prompt_version="1"), "b": _quiz(hash="hb", prompt_version="1")},
            states={"a": {"review_count": 0}, "b": {"review_count": 0}},
        )

        diff = diff_snapshots(before, after)

        assert (diff["added"], diff["deleted"], diff["survived_reused"]) == (0, 0, 0)
        verdict = judge(diff)
        assert "no_progress" in verdict["blocking"], verdict["blocking"]
        assert verdict["blocking"]["no_progress"]["before_total"] == 2
        assert verdict["pass_b1_invariants"] is False

    def test_duplicate_groups_before_is_the_only_exemption(self):
        """★ 用例 6 反例①：跑前**本来就有同内容重复行** ⇒ 唯一豁免（存量数据能解释空转）"""
        before = _snap(
            {"first": _quiz(hash="dup"), "twin": _quiz(hash="dup")},
            states={"first": {"review_count": 0}, "twin": {"review_count": 0}},
        )
        after = _snap(
            {"first": _quiz(hash="dup"), "twin": _quiz(hash="dup")},
            states={"first": {"review_count": 0}, "twin": {"review_count": 0}},
        )

        diff = diff_snapshots(before, after)

        assert diff["duplicate_groups_before"], "前提：这是一组同内容重复题"
        assert "no_progress" not in judge(diff)["blocking"]
        assert judge(diff)["blocking"] == {}

    def test_zero_before_total_is_left_to_the_other_criterion(self):
        """★ 用例 6 反例②：跑前 0 题不归这条管（否则 `--all` 会在无卡笔记上假停）"""
        diff = diff_snapshots(_snap({}), _snap({}))
        assert "no_progress" not in judge(diff)["blocking"]

        # 无卡笔记（`expected=False`）：0→0 是唯一正确结果，两条判据都不亮
        expectation = R.generation_expectation(cards=0, before_total=0, error=None, ledger_read=None)
        diff2 = diff_snapshots(_snap({}), _snap({}), expectation=expectation)
        assert judge(diff2)["blocking"] == {}

    def test_any_change_counts_as_progress(self):
        """反例③：加题 / 删题 / 复用，任一发生就不算空转"""
        added = diff_snapshots(
            _snap({"a": _quiz(hash="ha")}, states={"a": {"review_count": 0}}),
            _snap(
                {"a": _quiz(hash="ha"), "c": _quiz(hash="hc", prompt_version="6")},
                states={"a": {"review_count": 0}, "c": {"review_count": 0}},
            ),
        )
        assert added["added"] == 1 and "no_progress" not in judge(added)["blocking"]

        reused = diff_snapshots(
            _snap({"a": _quiz(hash="ha", prompt_version="1")}, states={"a": {"review_count": 0}}),
            _snap({"a": _quiz(hash="ha", prompt_version="6")}, states={"a": {"review_count": 0}}),
        )
        assert reused["survived_reused"] == 1 and "no_progress" not in judge(reused)["blocking"]

    def test_run_aborts_on_no_progress(self, tmp_path, monkeypatch):
        """接线：空转必须真的停手（判据 + `_run` 的顺序都接上了）"""
        snap = _snap({"a": _quiz(hash="ha")}, states={"a": {"review_count": 0}})
        summary = _run_stubbed(tmp_path, monkeypatch, snaps=[dict(snap), dict(snap)], stop_on_reviewed_loss=False)

        assert summary["aborted"] is not None, "空转不许全绿"
        assert "no_progress" in summary["aborted"]["blocking"]
        assert (tmp_path / "out" / "ABORT.json").exists()


def _main_stubbed(tmp_path, monkeypatch, db: Path, *, snaps, gen_error=None, extra_args=()):
    """跑一遍 `main()`：只留真实的选择/汇总层，生成与账本全换桩"""
    seen = list(snaps)
    monkeypatch.setattr(R, "_point_app_at_db", _no_env_mutation)
    monkeypatch.setattr(R, "snapshot_note", lambda db_path, note_id: seen.pop(0))

    async def _gen(note_id, version, task_id=None):  # noqa: ARG001
        return gen_error

    monkeypatch.setattr(R, "_generate_for_note", _gen)
    monkeypatch.setattr(R, "_llm_delta", lambda *a, **k: dict(_USAGE_ZERO))
    monkeypatch.setattr(R, "_begin_task_run_row", _fake_begin)
    monkeypatch.setattr(R, "_finish_task_run_row", _fake_finish)
    monkeypatch.setattr(R, "task_ledger_available", lambda db_path: True)
    return R.main(["--db", str(db), "--apply", "--out", str(tmp_path / "out"), *extra_args])


class TestExitCodes:
    """P0-B：退出码语义表（0 / 1 / 2 / 3 / 4；3 是这次新增的"部分失败"）

    `main()` 的 docstring 与模块 docstring §「缺陷 D」各有一份同样的表；
    这里把它逐条钉在**真实调用**上：

    | 码 | 用例 |
    |---|---|
    | 0 | `test_all_success_exits_0`（其余 0 的场景见 `TestNoteIdSelection` 的 `--plan`） |
    | 1 | `test_missing_db_exits_1` |
    | 2 | `TestNoteIdSelection::test_unknown_note_id_exits_2` 等 |
    | 3 | ★ `test_partial_failure_exits_3`（缺陷 D 本体：旧实现是 0） |
    | 4 | `test_abort_wins_over_partial_failure` |
    """

    @staticmethod
    def _db(tmp_path):
        return _driver_db(
            tmp_path,
            notes=[("n1", "笔记", None)],
            cards=["n1"],
            quizzes=[{"id": "q1", "note_id": "n1", "review_count": 1}],
            states=[{"item_id": "q1", "review_count": 1}],
        )

    @staticmethod
    def _snaps():
        before = _snap(
            {"q1": _quiz(hash="h1", prompt_version="1", review_count=1)},
            logs={"q1": 1},
            states={"q1": {"review_count": 1}},
        )
        after = _snap(
            {"q1": _quiz(hash="h1", prompt_version="6", review_count=1)},
            logs={"q1": 1},
            states={"q1": {"review_count": 1}},
        )
        return [before, after]

    def test_partial_failure_exits_3(self, tmp_path, monkeypatch, capsys):
        """★ 用例 3：生成抛异常 ⇒ **退出码 3**（旧实现打印 `失败 1 篇` 之后 `return 0`）"""
        rc = _main_stubbed(
            tmp_path,
            monkeypatch,
            self._db(tmp_path),
            snaps=self._snaps(),
            gen_error="RuntimeError: simulated LLM outage",
        )

        out = capsys.readouterr().out
        assert rc == 3, f"部分失败必须非 0：{out}"
        assert "退出码 3" in out, out
        run = json.loads((tmp_path / "out" / "run.json").read_text(encoding="utf-8"))
        assert run["exit_code"] == 3
        assert len(run["failures"]) == 1
        assert "simulated LLM outage" in run["failures"][0]["error"]

    def test_all_success_exits_0(self, tmp_path, monkeypatch, capsys):
        """★ 用例 4：全成功 ⇒ 仍然是 0（别把新增的 3 变成常亮红灯）"""
        rc = _main_stubbed(tmp_path, monkeypatch, self._db(tmp_path), snaps=self._snaps())

        out = capsys.readouterr().out
        assert rc == 0, out
        run = json.loads((tmp_path / "out" / "run.json").read_text(encoding="utf-8"))
        assert run["exit_code"] == 0
        assert run["failures"] == []
        assert run["aborted"] is None

    def test_abort_wins_over_partial_failure(self, tmp_path, monkeypatch, capsys):
        """优先级 4 > 3：既停手又有失败时，退出码报"停手"（库已经坏了是更强的信号）"""
        before = _snap({"q1": _quiz(hash="h1", prompt_version="1")}, states={"q1": {"review_count": 0}})
        after = _snap({})  # 整篇题被清空 ⇒ quiz_count_anomaly

        rc = _main_stubbed(
            tmp_path,
            monkeypatch,
            self._db(tmp_path),
            snaps=[before, after],
            gen_error="ReadTimeout: 900s",
        )

        out = capsys.readouterr().out
        assert rc == 4, out
        run = json.loads((tmp_path / "out" / "run.json").read_text(encoding="utf-8"))
        assert run["exit_code"] == 4
        assert run["aborted"] is not None
        assert len(run["failures"]) == 1, "失败仍要如实记账，只是退出码先报停手"

    def test_missing_db_exits_1(self, tmp_path, capsys):
        """退出码 1：`--db` 指到不存在的文件（连清单都读不到）"""
        assert R.main(["--db", str(tmp_path / "absent.db")]) == 1
        assert "数据库不存在" in capsys.readouterr().err


class TestShadowResidueDoesNotFakeReuseMiss:
    """P1：跑前残留影子行不许把整批误判成"B1 判据失效"

    形态（`understand_tasks.py:3341` 入口先 `cleanup_shadow_quizzes`）：
    跑前库里躺着一条上一轮没清掉的影子题；本轮删掉它、又产出**同内容**的正式题。
    旧快照（不筛 `is_shadow`）把它算进 `before["quizzes"]` ⇒ 它"被删了"，
    而它的指纹落在 `promoted_hashes` 里 ⇒ `reuse_missed` 非空 ⇒ 整批中止（rc 4），
    `ABORT.json` 还写成"B1 判据失效" —— **错误诊断**。
    """

    def test_stale_shadow_row_does_not_become_reuse_missed(self, tmp_path):
        """★ 用例 5：筛掉影子行 ⇒ `reuse_missed == []`；旧口径下必然假阳"""
        db = _driver_db(
            tmp_path,
            notes=[("n1", "笔记", None)],
            cards=["n1"],
            quizzes=[
                {
                    "id": "shadow-stale",
                    "note_id": "n1",
                    "shadow": True,
                    "version": "1",
                    "question": "排水泵的启动顺序？",
                    "answer": "先开出口阀",
                },
                {
                    "id": "old-real",
                    "note_id": "n1",
                    "version": "1",
                    "question": "集水坑液位高时先做什么？",
                    "answer": "启泵",
                },
            ],
            states=[{"item_id": "old-real", "review_count": 0}],
        )
        before, after = _snap_before_after(
            db,
            "n1",
            # 入口 cleanup 清掉上一轮的残留影子
            ("DELETE FROM quiz_items WHERE id='shadow-stale'", ()),
            # 本轮产出**同内容**的正式题（影子内容被转正的那一形态）
            (
                "INSERT INTO quiz_items"
                " (id,note_id,is_shadow,prompt_version,question,answer,question_type)"
                " VALUES ('new-real','n1',0,'6','排水泵的启动顺序？','先开出口阀','choice')",
                (),
            ),
            (
                "INSERT INTO review_states (id,item_type,item_id,review_count) VALUES ('st-new','quiz','new-real',0)",
                (),
            ),
        )

        assert "shadow-stale" not in before["quizzes"], "快照必须筛掉影子行"
        assert before["shadows"] == ["shadow-stale"], "但要单独记住它（影子残留判据用）"

        diff = diff_snapshots(before, after)
        assert diff["reuse_missed"] == [], f"这就是那次整批中止的假阳：{diff['reuse_missed']}"
        assert diff["shadows_after"] == 0
        assert judge(diff)["pass_b1_invariants"] is True, judge(diff)["blocking"]

        # 撤掉修复就红：旧快照（不筛 is_shadow）把影子行当"跑前存在的旧题"，
        # 它的指纹又落在本轮产出里 ⇒ `reuse_missed` 非空 ⇒ 整批中止。
        legacy_before = dict(before, quizzes=dict(before["quizzes"]))
        legacy_before["quizzes"]["shadow-stale"] = dict(
            after["quizzes"]["new-real"], prompt_version="1", is_shadow=True
        )
        legacy = diff_snapshots(legacy_before, after)
        assert legacy["reuse_missed"] == ["shadow-stale"]
        assert judge(legacy)["pass_b1_invariants"] is False


class TestAllFlag:
    """P1：`--all` 曾是**死参数**（只在 parser 注册，全文无 `args.all`）

    后果不是"少跑几篇"：真库 50 篇里 **43 篇**"0 存量题但有卡"被默认 `min_quizzes=1`
    挡在门外 ⇒ V1 刚补的 `quiz_generation_empty` 在默认批量模式下**永不触发**。
    """

    @staticmethod
    def _db(tmp_path):
        return _driver_db(
            tmp_path,
            notes=[("zero-quiz-note", "零题笔记", None), ("three-quiz-note", "三题笔记", None)],
            cards=["zero-quiz-note"] * 6 + ["three-quiz-note"],
            quizzes=[{"id": f"q{i}", "note_id": "three-quiz-note"} for i in range(3)],
        )

    def test_default_batch_mode_still_excludes_zero_quiz_notes(self, tmp_path, capsys, monkeypatch):
        """默认行为不变：0 存量题的笔记仍被 `min_quizzes=1` 排除（且说明原因）"""
        monkeypatch.setattr(R, "_point_app_at_db", _no_env_mutation)

        rc = R.main(["--db", str(self._db(tmp_path)), "--plan"])

        out = capsys.readouterr().out
        assert rc == 0, out
        assert "候选 1 篇" in out, out
        assert "min_quizzes=1" in out
        assert "存量题 0 < min_quizzes 1" in out, "排除必须带原因"

    def test_all_selects_the_zero_quiz_note(self, tmp_path, capsys, monkeypatch):
        """★ 用例 7：`--all` 真的能选出 0 存量题的笔记（撤掉接线 ⇒ 仍是"候选 1 篇"）"""
        monkeypatch.setattr(R, "_point_app_at_db", _no_env_mutation)

        rc = R.main(["--db", str(self._db(tmp_path)), "--plan", "--all"])

        out = capsys.readouterr().out
        assert rc == 0, out
        assert "候选 2 篇" in out, out
        assert "min_quizzes=0" in out, out
        assert "all=开" in out, out
        assert "零题笔记" in out, "0 存量题的那篇必须出现在清单里"

    def test_all_and_min_quizzes_conflict_is_announced(self, tmp_path, capsys, monkeypatch):
        """`--all` 与显式 `--min-quizzes` 同时给 ⇒ `--all` 优先，且**不许静默**"""
        monkeypatch.setattr(R, "_point_app_at_db", _no_env_mutation)

        rc = R.main(["--db", str(self._db(tmp_path)), "--plan", "--all", "--min-quizzes", "3"])

        out = capsys.readouterr().out
        assert rc == 0, out
        assert "--all 优先" in out, out
        assert "候选 2 篇" in out, out

    def test_run_json_records_the_all_flag(self, tmp_path, monkeypatch):
        """`--all` 的语义要进产物（`selection.stats`）：0 = 0 存量题也进候选"""

        async def _fake_run(notes, db_path, out_dir, **kw):  # noqa: ARG001
            return {
                "target_version": "6",
                "notes": [],
                "failures": [],
                "aborted": None,
                "task_ledger": True,
                "unpriced_calls": 0,
                "spent_usd": 0.0,
                "cost_gate": {},
            }

        monkeypatch.setattr(R, "_point_app_at_db", _no_env_mutation)
        monkeypatch.setattr(R, "_run", _fake_run)

        rc = R.main(["--db", str(self._db(tmp_path)), "--apply", "--all", "--out", str(tmp_path / "out")])

        assert rc == 0
        run = json.loads((tmp_path / "out" / "run.json").read_text(encoding="utf-8"))
        stats = run["selection"]["stats"]
        assert stats["all_notes"] is True
        assert stats["min_quizzes"] == 0
        assert stats["selected"] == 2
