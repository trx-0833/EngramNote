"""学习目标达成判定的量纲回归（2026-11 审计 01-M7）

历史事故：达成判定拿百分比 progress（= avg/target*100，≤100）与掌握度
target（0-100）比较 —— target=80 时实际达标线是 64（avg_mastery=64 即
progress=80 就算完成）。两条刷新路径（Beat 全量 refresh_goal_progress /
端点按需 _refresh_active_goals_if_stale）同病。

顺带回归 06-M6：两处自建的第三套引擎已分别改走 worker 共享工厂与请求会话。
"""

import asyncio
import uuid

from sqlalchemy import select

from app.models.knowledge_card import CardType, KnowledgeCard
from app.models.learning_goal import GoalStatus, LearningGoal
from app.models.note import Note, NoteStatus, SourceType
from app.models.user import User
from app.services.goal_service import goal_service


def _seed(test_db, mastery: float) -> tuple[str, str]:
    """建 用户/笔记/卡片(mastery)/目标(target=80, active) 并返回 (uid, goal_id)"""
    uid = str(uuid.uuid4())
    nid = str(uuid.uuid4())
    cid = str(uuid.uuid4())
    gid = str(uuid.uuid4())

    async def _run():
        async with test_db() as s:
            s.add(
                User(
                    id=uid,
                    email=f"goal{uid[:8]}@example.com",
                    username=f"u{uid[:8]}",
                    hashed_password="x",
                )
            )
            await s.commit()
        async with test_db() as s:
            s.add(
                Note(
                    id=nid,
                    user_id=uid,
                    title="n",
                    source_type=SourceType.pdf,
                    status=NoteStatus.cleaned,
                    file_size=1,
                )
            )
            await s.commit()
        async with test_db() as s:
            s.add(
                KnowledgeCard(
                    id=cid,
                    user_id=uid,
                    note_id=nid,
                    title="c",
                    card_type=CardType.concept,
                    content="x",
                    mastery_level=mastery,
                )
            )
            await s.commit()
        async with test_db() as s:
            s.add(
                LearningGoal(
                    id=gid,
                    user_id=uid,
                    name="g",
                    scope_notes=[nid],
                    target_mastery=80.0,
                    status=GoalStatus.ACTIVE.value,
                )
            )
            await s.commit()

    asyncio.run(_run())
    return uid, gid


def _goal(test_db, gid: str):
    async def _run():
        async with test_db() as s:
            goal = (await s.execute(select(LearningGoal).where(LearningGoal.id == gid))).scalars().first()
            return goal.status, goal.progress_cache

    return asyncio.run(_run())


class TestGoalCompletionSemantics:
    def test_below_target_is_not_completed(self, test_db):
        """★ avg=70 < target=80：不完成（修复前 70/80*100=87.5 >= 80 误判完成）"""
        _uid, gid = _seed(test_db, mastery=70.0)
        asyncio.run(goal_service.refresh_goal_progress())

        status, progress = _goal(test_db, gid)
        assert status == GoalStatus.ACTIVE.value, f"avg=70 未达 80 就被标记完成（量纲错判复发）progress={progress}"
        assert progress == 87.5, "展示用的百分比缓存应保持不变（70/80*100）"

    def test_reaching_target_completes(self, test_db):
        """avg=85 >= target=80：完成"""
        _uid, gid = _seed(test_db, mastery=85.0)
        asyncio.run(goal_service.refresh_goal_progress())

        status, _progress = _goal(test_db, gid)
        assert status == GoalStatus.COMPLETED.value

    def test_on_demand_path_uses_request_session_and_same_semantics(self, test_db):
        """★ 按需路径（06-M6 改请求会话）与 Beat 路径同判：avg=70 不完成"""
        uid, gid = _seed(test_db, mastery=70.0)

        async def _refresh():
            async with test_db() as s:
                await goal_service.refresh_progress_if_stale(uid, s)

        asyncio.run(_refresh())
        status, progress = _goal(test_db, gid)
        assert status == GoalStatus.ACTIVE.value, "按需路径量纲错判复发"
        assert progress == 87.5
