# -*- coding: utf-8 -*-
"""`scripts/rerun_understanding.py` 的**完成判据**测试（F-B1-3）

## 这一组钉的是什么

审计 F-B1-3：脚本原来用"`count(quiz_items WHERE note_id=?)` 连续两次相同且 > 0"
判"出题完成"，而这条判据的前提是 **`start` 会先删旧题**。B1 影子机制
（`services/shadow_promotion.py`）之后旧题不删 ⇒ 计数**开局就 > 0** ⇒ 脚本立刻
"完成"，然后拿**旧题**（上一版提示词的产物）算题型/难度分布 ⇒ 版本对比的结论
会反过来，而且界面上看不出异常。

所以本组的第一条用例是**反证**（`test_legacy_rows_do_not_look_done`）：
库里只有旧版题时，新判据必须**不**判完成。这条用例在改前的实现上会失败。

## 为什么用真 SQLite 文件而不是 mock 游标

判据是 SQL 语义本身（`is_shadow` 过滤、`prompt_version` 过滤、
`task_runs.created_at >= since` 的时区口径）。把 sqlite3 换成 mock 就等于
把被测的东西删掉，只留下"函数被调用了"。

## 不碰的东西

不 import `app.*`（脚本的判据层是纯 sqlite3 + 标准库），不连真库，
不起栈，不发 HTTP：`wait_for_questions` 的轮询间隔被压到毫秒级。
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from scripts import rerun_understanding as ru  # noqa: E402

NOTE = "note-1"
V4 = "6"


# ============================================================
# 夹具：一个够用的最小真库（只建判据读得到的表与列）
# ============================================================


def _make_db(path: Path) -> Path:
    con = sqlite3.connect(str(path))
    try:
        con.executescript(
            """
            CREATE TABLE quiz_items (
                id TEXT PRIMARY KEY,
                note_id TEXT,
                question_type TEXT,
                difficulty TEXT,
                is_shadow INTEGER NOT NULL DEFAULT 0,
                prompt_version TEXT,
                created_at TEXT
            );
            CREATE TABLE task_runs (
                id TEXT PRIMARY KEY,
                task_id TEXT,
                task_name TEXT,
                note_id TEXT,
                status TEXT,
                created_at TEXT
            );
            CREATE TABLE knowledge_cards (id TEXT PRIMARY KEY, note_id TEXT);
            CREATE TABLE card_relations (card_id_1 TEXT, card_id_2 TEXT);
            """
        )
        con.commit()
    finally:
        con.close()
    return path


def _add_quiz(
    db: Path,
    qid: str,
    *,
    note_id: str = NOTE,
    version: str = "1",
    qtype: str = "choice",
    difficulty: str = "easy",
    shadow: int = 0,
    created_at: str = "2026-01-01 00:00:00",
) -> None:
    con = sqlite3.connect(str(db))
    try:
        con.execute(
            "INSERT INTO quiz_items (id, note_id, question_type, difficulty, is_shadow,"
            " prompt_version, created_at) VALUES (?,?,?,?,?,?,?)",
            (qid, note_id, qtype, difficulty, shadow, version, created_at),
        )
        con.commit()
    finally:
        con.close()


def _add_task_run(db: Path, *, status: str, created_at: str, note_id: str = NOTE) -> None:
    con = sqlite3.connect(str(db))
    try:
        con.execute(
            "INSERT INTO task_runs (id, task_id, task_name, note_id, status, created_at) VALUES (?,?,?,?,?,?)",
            (f"r-{status}-{created_at}", f"t-{created_at}", ru.QUIZ_TASK_NAME, note_id, status, created_at),
        )
        con.commit()
    finally:
        con.close()


def _set_shadow(db: Path, *, shadow: int, version: str | None = None) -> None:
    con = sqlite3.connect(str(db))
    try:
        if version is None:
            con.execute("UPDATE quiz_items SET is_shadow=?", (shadow,))
        else:
            con.execute("UPDATE quiz_items SET is_shadow=? WHERE prompt_version=?", (shadow, version))
        con.commit()
    finally:
        con.close()


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    return _make_db(tmp_path / "engram.db")


# ============================================================
# 1 · 反证：改前的判据会把这些数据判成"完成"
# ============================================================


class TestCompletionCriterionRegression:
    def test_legacy_rows_do_not_look_done(self, db: Path):
        """只有旧版题 ⇒ **不能**判完成，也不能把旧题数当本版结果（F-B1-3 的核心）

        改前的 `wait_for_questions` 在这种库上会**立刻**返回 2（旧题数）。
        """
        _add_quiz(db, "old-1")
        _add_quiz(db, "old-2", qtype="fill_blank", difficulty="medium")

        state = ru.wait_for_questions(
            db,
            NOTE,
            prompt_version=V4,
            since_iso="2026-11-23 00:00:00",
            timeout_s=0.15,
            interval_s=0.01,
        )

        assert state["done"] is False, "旧题还在库里就被判成完成 = 拿旧题算分布"
        assert state["promoted_target"] == 0
        assert state["shadow"] == 0
        assert state["started"] is False
        assert "超时" in state["reason"]

    def test_old_criterion_would_have_been_fooled(self, db: Path):
        """把改前的判据照原样写一遍，证明它在这批数据上会误判（不是猜测）"""
        _add_quiz(db, "old-1")
        _add_quiz(db, "old-2")

        def old_criterion() -> int:
            # 改前的实现：count(note_id) "连续两次相同且 > 0"
            n = ru.count_quizzes(db, NOTE)
            return n if n > 0 else 0

        assert old_criterion() == 2, "改前的判据在这里当场返回 2（= 旧题数）"
        # 新判据对同一份数据不认：目标版本 0 道、也没有任何"本轮跑过"的证据
        state = ru.wait_for_questions(
            db,
            NOTE,
            prompt_version=V4,
            since_iso="2026-11-23 00:00:00",
            timeout_s=0.05,
            interval_s=0.01,
        )
        assert state["done"] is False


# ============================================================
# 2 · 正常路径：影子转正 ⇒ 完成
# ============================================================


class TestPromotionDetected:
    def test_promoted_shadow_rows_mean_done(self, db: Path):
        """本轮已转正（影子清零 + 目标版本有题 + 出题任务行 succeeded）⇒ 完成"""
        _add_quiz(db, "old-1")
        _add_quiz(db, "new-1", version=V4, qtype="fill_blank", difficulty="hard")
        _add_quiz(db, "new-2", version=V4, qtype="short_answer", difficulty="medium")
        _add_task_run(db, status="succeeded", created_at="2026-11-23 00:00:05")

        state = ru.wait_for_questions(
            db,
            NOTE,
            prompt_version=V4,
            since_iso="2026-11-23 00:00:00",
            timeout_s=2,
            interval_s=0.01,
        )

        assert state["done"] is True
        assert state["promoted_target"] == 2
        assert state["promoted_all"] == 3, "旧题还在（B1 只删 stale，不预删）"
        assert state["task_status"] == "succeeded"

    def test_shadow_rows_block_completion_until_promoted(self, db: Path):
        """影子还在写库 ⇒ 不能判完成（否则快照抓半份/抓到旧值）"""
        _add_quiz(db, "old-1")
        _add_quiz(db, "shadow-1", version=V4, shadow=1)

        state = ru.wait_for_questions(
            db,
            NOTE,
            prompt_version=V4,
            since_iso="2026-11-23 00:00:00",
            timeout_s=0.2,
            interval_s=0.01,
        )
        assert state["done"] is False
        assert state["shadow"] == 1
        assert state["started"] is True, "见到影子行就算'本轮跑过'"

    def test_identical_rerun_detected_by_baseline_progress(self, db: Path):
        """已在目标版本上重跑、内容全同 ⇒ 数字不变，靠 task_runs 那行证明跑过

        这条最容易写成 bug：只比"题数涨没涨"会永远判不出完成
        （转正前后 `promoted_target` 相同，因为旧题被**复用**而不是新建）。
        """
        _add_quiz(db, "same-1", version=V4)
        _add_task_run(db, status="succeeded", created_at="2026-11-23 00:00:05")

        state = ru.wait_for_questions(
            db,
            NOTE,
            prompt_version=V4,
            since_iso="2026-11-23 00:00:00",
            baseline_target=1,
            timeout_s=2,
            interval_s=0.01,
        )
        assert state["done"] is True
        assert state["promoted_target"] == 1


# ============================================================
# 3 · 失败快返：终态失败不再白等超时（F-B1-4）
# ============================================================


@pytest.mark.parametrize("dead", ["failed", "cancelled", "stale"])
def test_dead_task_returns_immediately(db: Path, dead: str):
    """`task_runs` 一出现终态失败就返回 —— 失败清单要立刻可见，不是等 300s"""
    _add_quiz(db, "old-1")
    _add_task_run(db, status=dead, created_at="2026-11-23 00:00:05")

    state = ru.wait_for_questions(
        db,
        NOTE,
        prompt_version=V4,
        since_iso="2026-11-23 00:00:00",
        timeout_s=30,
        interval_s=0.01,
    )
    assert state["done"] is False
    assert state["task_status"] == dead
    assert dead in state["reason"]

    # 关键：走的是"终态"分支而不是"超时"分支（超时文案里没有状态名）
    assert "超时" not in state["reason"]


def test_old_task_rows_before_trigger_are_ignored(db: Path):
    """`since_iso` 之前的任务行不算本轮 —— 否则历史 failed 行会让每轮都立刻失败"""
    _add_quiz(db, "old-1")
    _add_task_run(db, status="failed", created_at="2026-11-22 00:00:00")
    _add_quiz(db, "new-1", version=V4)
    _add_task_run(db, status="succeeded", created_at="2026-11-23 00:00:05")

    state = ru.wait_for_questions(
        db,
        NOTE,
        prompt_version=V4,
        since_iso="2026-11-23 00:00:00",
        timeout_s=2,
        interval_s=0.01,
    )
    assert state["done"] is True
    assert state["task_status"] == "succeeded"


# ============================================================
# 4 · 计数口径
# ============================================================


class TestCountQuizzes:
    def test_filters(self, db: Path):
        _add_quiz(db, "old", version="1")
        _add_quiz(db, "v4-a", version=V4)
        _add_quiz(db, "v4-shadow", version=V4, shadow=1)

        assert ru.count_quizzes(db, NOTE) == 3
        assert ru.count_quizzes(db, NOTE, shadow=False) == 2
        assert ru.count_quizzes(db, NOTE, shadow=True) == 1
        assert ru.count_quizzes(db, NOTE, prompt_version=V4) == 2
        assert ru.count_quizzes(db, NOTE, prompt_version=V4, shadow=False) == 1


# ============================================================
# 5 · 快照口径：分布按**本版**算，不是全表
# ============================================================


class TestSnapshotScope:
    def test_distribution_uses_target_version_only(self, db: Path):
        """多版并存时 `by_type` / `by_difficulty` 必须是目标版本的分布

        改前按全表统计：这里会得到 choice=2 / easy=2（旧题把本版稀释了），
        于是"题型变丰富了"这个结论会被旧题抹成"没变"。
        """
        _add_quiz(db, "old-1", version="1", qtype="choice", difficulty="easy")
        _add_quiz(db, "old-2", version="1", qtype="choice", difficulty="easy")
        _add_quiz(db, "v4-1", version=V4, qtype="fill_blank", difficulty="hard")
        _add_quiz(db, "v4-2", version=V4, qtype="short_answer", difficulty="medium")
        _add_quiz(db, "v4-shadow", version=V4, qtype="choice", difficulty="easy", shadow=1)

        snap = ru.snapshot_note(db, NOTE, V4)

        assert snap["quizzes_target"] == 2
        assert snap["quizzes"] == 4, "正式题含旧版（B1 保留同内容/未判 stale 的行）"
        assert snap["shadows"] == 1
        assert snap["by_type"] == {"fill_blank": 1, "short_answer": 1}
        assert snap["by_difficulty"] == {"hard": 1, "medium": 1}
        assert snap["by_prompt_version"] == {"1": 2, V4: 2}

    def test_none_version_is_not_reported_as_target(self, db: Path):
        """历史行的 `prompt_version` 是 NULL —— 不能被当成目标版本（`str(None)` 陷阱）"""
        con = sqlite3.connect(str(db))
        try:
            con.execute(
                "INSERT INTO quiz_items (id, note_id, question_type, difficulty, is_shadow,"
                " prompt_version) VALUES ('n1', ?, 'choice', 'easy', 0, NULL)",
                (NOTE,),
            )
            con.commit()
        finally:
            con.close()

        snap = ru.snapshot_note(db, NOTE, "None")
        assert snap["quizzes_target"] == 0
        assert snap["by_prompt_version"] == {"None": 1}


# ============================================================
# 6 · 守卫仍然拦着真库（不许顺手把它改成"能跑真库"）
# ============================================================


class TestGuardStillHolds:
    def test_real_db_dir_rejected(self, tmp_path: Path):
        real_dir = ru.REAL_DB.parent
        with pytest.raises(SystemExit):
            ru.resolve_copy_db(real_dir.parent)

    def test_non_underscore_copy_dir_rejected(self, tmp_path: Path):
        # backend/data/ 下不以 `_` 开头的目录
        fake = BACKEND_DIR / "data" / "not_a_scratch_dir"
        with pytest.raises(SystemExit):
            ru.resolve_copy_db(fake)
