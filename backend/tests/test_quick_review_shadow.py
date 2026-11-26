# -*- coding: utf-8 -*-
"""影子题不可见性（B1 题目侧）—— **读点全覆盖**，以及写路径必须显式拒绝

## 这一组守的是什么

B1 只给复习队列（`review_service._query_due_quizzes` / `get_review_stats` /
`review_state_service.list_due_states`）加了 `is_shadow` 过滤。2026-11 AI 审计
（A-06 / F-B1-2）确认另外四处仍把影子题当正式题读，其中
`api/quick_review.py` 的**提交**路径最严重：它不只"看得见"，还能对影子题**作答**
并写出 `ReviewLog` —— 而 `review_logs.quiz_id` 是 NO ACTION 外键
（`models/review_log.py`），`PRAGMA foreign_keys=ON` 下转正删影子行会抛
`IntegrityError`，整笔转正（含刚转正的题、刚复用的旧题）全部回滚。

| 读点 | 本文件的用例 |
|---|---|
| `api/quick_review.py` 列表 | `test_list_hides_shadow_quiz` |
| `api/quick_review.py` 提交（**写**路径） | `TestQuickReviewSubmit.rejects_*` 三条 |
| `api/cards.py` 单篇题目分页 | `test_note_questions_excludes_shadow` |
| `api/cards.py` 全库题目分页 | `test_all_questions_excludes_shadow` |
| `services/goal_service.py`（到期 / 薄弱点 / 总题目数） | `TestGoalPlanAndProgress` |
| `services/notification_service.py`（两个提醒计数） | `test_reminder_counts_ignore_shadow` |

## 为什么"提交被拒"的断言里要查库

只断状态码会漏掉最坏的一种实现：**先写 `ReviewLog` 再报错**（或者报 409 却已经
推进了 SM-2）。所以每条拒绝用例都回头查 `review_logs` 与题目的调度字段。

## 口径

这里的"影子题"就是 `is_shadow=True` 的行 —— 重跑出题过程中**还没转正**的新题。
它不进复习队列、不进题库列表、不进今日计划、不进提醒数：对用户等于不存在。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import timezone

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.app_error import REVIEW_QUIZ_NOT_READY
from app.models.knowledge_card import CardType, KnowledgeCard
from app.models.learning_goal import GoalStatus, GoalType, LearningGoal
from app.models.note import Note, NoteStatus, SourceType
from app.models.quiz_item import DifficultyLevel, QuestionType, QuizItem
from app.models.review_log import ReviewLog
from app.models.user import User
from app.services.shadow_promotion import quiz_content_hash

UTC = timezone.utc


# ---------------------------------------------------------------------------
# 脚手架（与 tests/test_note_export.py 同一套：真 JWT + TestClient）
# ---------------------------------------------------------------------------


def _client() -> TestClient:
    from app.main import app

    return TestClient(app, client=("198.51.100.44", 9444))


def _auth(user_id: str) -> dict:
    from app.services.auth_service import create_access_token

    return {"Authorization": f"Bearer {create_access_token(user_id)}"}


def _seed(
    session_factory,
    *,
    mastery: int = 20,
    real_next_review_at=None,
) -> tuple[str, str, str, str, str]:
    """建 用户 + 笔记 + 卡片 + 一道正式题 + 一道影子题

    返回 `(user_id, note_id, card_id, real_quiz_id, shadow_quiz_id)`。

    ⚠️ 必须在 `TestClient(app)` **之后**调用（`test_db` 会重建数据库单例，
    client 构造时跑的 lifespan 才是拿到新引擎的那一刻）。
    """
    uid = str(uuid.uuid4())
    nid = str(uuid.uuid4())
    cid = str(uuid.uuid4())
    real_qid = str(uuid.uuid4())
    shadow_qid = str(uuid.uuid4())

    async def _go():
        async with session_factory() as db:
            db.add(
                User(
                    id=uid,
                    email=f"qr{uid[:8]}@test.local",
                    username=f"u{uid[:8]}",
                    hashed_password="x",
                    is_active=True,
                )
            )
            await db.commit()
        # 笔记与卡片分两个事务：两者没有 relationship，SQLAlchemy 不保证先后
        async with session_factory() as db:
            db.add(
                Note(id=nid, user_id=uid, title="影子可见性", source_type=SourceType.pdf, status=NoteStatus.archived)
            )
            await db.commit()
        async with session_factory() as db:
            db.add(
                KnowledgeCard(
                    id=cid,
                    user_id=uid,
                    note_id=nid,
                    card_type=CardType.concept,
                    title="阀门开闭",
                    content="阀位指示器与管道平行表示开启。",
                    mastery_level=mastery,
                )
            )
            await db.commit()
        async with session_factory() as db:
            for qid, question, is_shadow in (
                (real_qid, "已转正的题", False),
                (shadow_qid, "还在生成的题", True),
            ):
                db.add(
                    QuizItem(
                        id=qid,
                        user_id=uid,
                        note_id=nid,
                        card_id=cid,
                        question_type=QuestionType.choice,
                        difficulty=DifficultyLevel.easy,
                        question=question,
                        answer="开启",
                        options=json.dumps(["开启", "关闭"], ensure_ascii=False),
                        is_shadow=is_shadow,
                        content_hash=quiz_content_hash(question, "开启", QuestionType.choice),
                        next_review_at=real_next_review_at if not is_shadow else None,
                    )
                )
            await db.commit()

    asyncio.run(_go())
    return uid, nid, cid, real_qid, shadow_qid


# ---------------------------------------------------------------------------
# 1. 快速复习：列表看不见
# ---------------------------------------------------------------------------


class TestQuickReviewList:
    def test_list_hides_shadow_quiz(self, test_db):
        """★ 列表只返回正式题，且 `total` 与 items **同口径**

        `total` 单独漏一处的表现是"共 2 道，只显示 1 道"——用户会以为题目丢了；
        而实际上多的那一道正是他看不见的影子题。
        """
        client = _client()
        uid, nid, _cid, real_qid, _shadow_qid = _seed(test_db)

        resp = client.get(f"/api/review/quick/{nid}", headers=_auth(uid))

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert [item["id"] for item in body["items"]] == [real_qid], body
        assert body["total"] == 1, "`total` 把影子题算进去了（与 items 不同口径）"


# ---------------------------------------------------------------------------
# 2. 快速复习：提交必须**显式拒绝**（A-06 的最严重一处）
# ---------------------------------------------------------------------------


class TestQuickReviewSubmit:
    def test_rejects_shadow_quiz_with_understandable_error(self, test_db):
        """★ 提交影子题 ⇒ 409 + `REVIEW_QUIZ_NOT_READY` + 一句能读懂的话

        为什么不能静默成功、也不能复用 404：影子题在"过滤生效前已经打开的页面"
        上是真实存在的 id，报"不存在"会让用户以为题目被删了；而真正的处境是
        "还在生成，等一会儿再来"。所以单独一个码 + 明确文案。
        """
        client = _client()
        uid, nid, _cid, _real_qid, shadow_qid = _seed(test_db)

        resp = client.post(
            f"/api/review/quick/{nid}/submit",
            headers=_auth(uid),
            json={"quiz_id": shadow_qid, "user_answer": "开启", "time_spent_ms": 1200},
        )

        assert resp.status_code == 409, resp.text
        body = resp.json()
        assert body["error_code"] == REVIEW_QUIZ_NOT_READY, body
        assert "生成中" in body["detail"], body

    def test_rejected_submit_writes_no_review_log(self, test_db):
        """★★ 被拒的提交**一条复习记录都不能留下**

        这条是整组用例的重点：留下 `ReviewLog` 就等于把 A-06 的 FK 风险
        从"能写"变成"已经写了" —— 转正时整笔回滚，用户看到"重跑失败"。
        只断状态码的用例抓不到"先写库再报错"这种实现。
        """
        client = _client()
        uid, nid, _cid, _real_qid, shadow_qid = _seed(test_db)

        client.post(
            f"/api/review/quick/{nid}/submit",
            headers=_auth(uid),
            json={"quiz_id": shadow_qid, "user_answer": "开启"},
        )

        async def _check():
            async with test_db() as db:
                logs = (await db.execute(select(ReviewLog).where(ReviewLog.quiz_id == shadow_qid))).scalars().all()
                quiz = (await db.execute(select(QuizItem).where(QuizItem.id == shadow_qid))).scalars().first()
            return len(logs), quiz

        n_logs, quiz = asyncio.run(_check())
        assert n_logs == 0, "影子题被写入 ReviewLog —— 转正删影子行时会撞外键，整笔回滚"
        assert quiz.is_shadow is True, "影子题被就地改成正式题了"
        assert quiz.review_count == 0, "被拒的提交推进了复习次数"
        assert quiz.next_review_at is None, "被拒的提交推进了调度（next_review_at）"

    def test_real_quiz_still_submittable(self, test_db):
        """回归：过滤不能过宽 —— 正式题的提交照旧成功并写出记录

        没有这一条，"把整个端点 409 掉"也能让上面两条绿。
        """
        client = _client()
        uid, nid, _cid, real_qid, _shadow_qid = _seed(test_db)

        resp = client.post(
            f"/api/review/quick/{nid}/submit",
            headers=_auth(uid),
            json={"quiz_id": real_qid, "user_answer": "开启", "time_spent_ms": 800, "self_rating": 5},
        )

        assert resp.status_code == 200, resp.text

        async def _check():
            async with test_db() as db:
                return (await db.execute(select(ReviewLog).where(ReviewLog.quiz_id == real_qid))).scalars().all()

        assert len(asyncio.run(_check())) == 1, "正式题的提交没有写出复习记录"


# ---------------------------------------------------------------------------
# 3. 题库列表（api/cards.py 两个端点）
# ---------------------------------------------------------------------------


class TestQuestionLists:
    def test_note_questions_excludes_shadow(self, test_db):
        """单篇题目分页：items 与 total 都不含影子题

        ⚠️ `api/cards.py` 挂在 `/api/understanding` 前缀下
        （`api/router.py:59`，不是 `/api/cards`）。
        """
        client = _client()
        uid, nid, _cid, real_qid, _shadow_qid = _seed(test_db)

        resp = client.get(f"/api/understanding/{nid}/questions", headers=_auth(uid))

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert [item["id"] for item in body["items"]] == [real_qid], body
        assert body["total"] == 1, body

    def test_all_questions_excludes_shadow(self, test_db):
        """全库题目分页（题库页）：`count` 与 `list` 共用 conditions，两处都要对"""
        client = _client()
        uid, _nid, _cid, real_qid, _shadow_qid = _seed(test_db)

        resp = client.get("/api/understanding/questions", headers=_auth(uid))

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert [item["id"] for item in body["items"]] == [real_qid], body
        assert body["total"] == 1, body


# ---------------------------------------------------------------------------
# 4. 今日计划与目标进度（services/goal_service.py）
# ---------------------------------------------------------------------------


class TestGoalPlanAndProgress:
    def _seed_goal(self, session_factory, uid: str, nid: str) -> str:
        gid = str(uuid.uuid4())

        async def _go():
            async with session_factory() as db:
                db.add(
                    LearningGoal(
                        id=gid,
                        user_id=uid,
                        name="影子可见性目标",
                        type=GoalType.WEEKLY.value,
                        scope_notes=[nid],
                        status=GoalStatus.ACTIVE.value,
                    )
                )
                await db.commit()

        asyncio.run(_go())
        return gid

    def test_daily_plan_excludes_shadow_from_review_and_weak_points(self, test_db):
        """★ 今日计划的"到期复习"与"薄弱点"都只能是正式题

        不加过滤的表现不是"多一条推荐"，而是**点了打不开**：点进去 `/due`
        不返回影子题（B1 已过滤）⇒ "计划里有、复习页没有"，两处互相矛盾。
        """
        uid, nid, _cid, real_qid, shadow_qid = _seed(test_db)  # 卡片 mastery=20 ⇒ 走薄弱点分支
        self._seed_goal(test_db, uid, nid)

        async def _plan():
            from app.services.goal_service import goal_service

            async with test_db() as db:
                plan = await goal_service.generate_daily_plan(uid, db)
                return plan.recommended_tasks

        tasks = asyncio.run(_plan())
        review_ids = [t["quiz_id"] for t in tasks["review"]]
        weak_ids = [t["quiz_id"] for t in tasks["weak_points"]]

        assert real_qid in review_ids, "正式题反而没进到期复习（过滤过宽或计划没生成）"
        assert shadow_qid not in review_ids, "影子题进了「今日计划 - 到期复习」"
        assert shadow_qid not in weak_ids, "影子题进了「今日计划 - 薄弱点」"

    def test_goal_progress_total_count_excludes_shadow(self, test_db):
        """目标进度的 `total_count`（范围内总题目数）不含影子题

        同一次重跑里 4 个数字（总题数 / 待复习 / 掌握度 / 今日已复习）必须
        同口径，否则进度百分比会在生成期间自己跳。
        """
        uid, nid, _cid, _real_qid, _shadow_qid = _seed(test_db)
        gid = self._seed_goal(test_db, uid, nid)

        async def _progress():
            from app.services.goal_service import goal_service

            async with test_db() as db:
                return await goal_service.get_goal_progress(gid, uid, db)

        progress = asyncio.run(_progress())
        assert progress["total_count"] == 1, f"总题目数把影子题算进去了：{progress}"


# ---------------------------------------------------------------------------
# 5. 复习提醒（services/notification_service.py）
# ---------------------------------------------------------------------------


def test_reminder_counts_ignore_shadow(test_db):
    """★ 提醒里的两个数都不含影子题

    "提醒说还有 2 道、点进去只有 1 道"是用户最容易当成 bug 上报的形态；
    而影子题正是那个只在生成窗口里存在的第 2 道。
    """
    from app.services.notification_service import NotificationService

    uid, _nid, _cid, _real_qid, _shadow_qid = _seed(test_db)  # 正式题 next_review_at=None ⇒ 到期

    async def _reminders():
        async with test_db() as db:
            return await NotificationService().get_reminders(uid, db)

    reminders = asyncio.run(_reminders())
    assert reminders["due_count"] == 1, f"到期提醒数把影子题算进去了：{reminders}"
    # 1 小时内到期：影子题 next_review_at 为 NULL，本来就不落这一桶 —— 顺带钉住它
    assert reminders["due_in_1h_count"] == 0, reminders


# ---------------------------------------------------------------------------
# 6. 为什么没有"扫源码找漏网读点"的守卫
# ---------------------------------------------------------------------------
#
# 试过一版：扫这四个文件里每个 `select(QuizItem)` 的 12 行窗口，要求出现
# `is_shadow`。它立刻误伤了 `api/cards.py` 的 `select(func.count()).select_from(
# QuizItem).where(*conditions)` —— 过滤条件在 `conditions` 列表里构造，
# 断言窗口里根本看不到。豁免它等于让守卫对"最容易被改坏的那一处"失明。
#
# 所以"还有没有漏网的读点"这件事由两步守：
#   1. 行为级：上面每个读点各一条用例（改坏就红，且红在用户看得见的地方）；
#   2. 机械枚举：提交前跑一遍
#
#          rg -n "select\(QuizItem|select_from\(QuizItem\)|QuizItem\)\s*$" app
#
#      逐条核对"这个查询是给用户看的吗"。命令与结果记在交接说明里
#      （`_agenttmp/ai-audit/r5-shadow-visibility-report.md`）。
