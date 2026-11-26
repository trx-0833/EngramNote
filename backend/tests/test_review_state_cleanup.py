"""review_states 孤儿治理回归（2026-11 审计 01-M2）

历史事故：review_states 无外键约束，purge 与重跑理解从不清理 → 孤儿状态
永久计入 due 计数（count_due_cards 此前不 join 过滤），"到期卡片总数"只增
不减、复习队列永远清不完；`api/review.py:247` 的注释还假称"删除时另行清理"。

修复三件套：purge 步骤 3.7 + 重跑理解删除块 + count_due_cards 与到期列表
同口径（join 卡片存在且笔记未进回收站）。
"""

import asyncio
import uuid
from datetime import UTC, datetime

from fastapi.testclient import TestClient

from app.models.note import Note, NoteStatus, SourceType
from app.models.review_state import ITEM_TYPE_CARD, ReviewState
from app.services import review_state_service

from .test_purge_note_integrity import _exists, _make_card, _make_user, _purge


def _add_state(test_db, uid: str, item_type: str, item_id: str) -> None:
    """造一条已到期的复习状态（next_review_at=now）"""
    import asyncio as _asyncio

    async def _seed():
        async with test_db() as db:
            db.add(
                ReviewState(
                    user_id=uid,
                    item_type=item_type,
                    item_id=item_id,
                    interval_days=1,
                    repetition=1,
                    easiness_factor=2.5,
                    next_review_at=datetime.now(UTC),
                    review_count=1,
                    lapses=0,
                )
            )
            await db.commit()

    _asyncio.run(_seed())


def _due_count(test_db, uid: str) -> int:
    async def _count() -> int:
        async with test_db() as db:
            return await review_state_service.count_due_cards(db, uid)

    return asyncio.run(_count())


class TestPurgeCleansReviewStates:
    def test_purge_removes_states_and_due_count_returns_to_zero(self, test_db):
        """★ purge 后：复习状态清空、count_due_cards 归零"""
        uid = asyncio.run(_make_user(test_db))
        note_id = str(uuid.uuid4())

        async def _seed_note():
            async with test_db() as db:
                db.add(
                    Note(
                        id=note_id,
                        user_id=uid,
                        title="t",
                        source_type=SourceType.pdf,
                        status=NoteStatus.archived,
                    )
                )
                await db.commit()

        asyncio.run(_seed_note())
        card_id = asyncio.run(_make_card(test_db, uid, note_id))
        _add_state(test_db, uid, ITEM_TYPE_CARD, card_id)

        assert _due_count(test_db, uid) == 1, "前置自检：到期状态在计数里"

        asyncio.run(_purge(test_db, note_id))

        assert not asyncio.run(_exists(test_db, ReviewState, card_id)), "purge 必须把对应复习状态一起清掉"
        assert _due_count(test_db, uid) == 0, "purge 后到期计数必须归零"

    def test_orphan_states_no_longer_counted(self, test_db):
        """★ 历史孤儿（指向已不存在卡片的状态）不再计入 due 计数"""
        uid = asyncio.run(_make_user(test_db))
        ghost_card_id = str(uuid.uuid4())  # 不建卡片行——模拟历史孤儿
        _add_state(test_db, uid, ITEM_TYPE_CARD, ghost_card_id)

        assert _due_count(test_db, uid) == 0, "孤儿状态不应计入到期卡片数"

    def test_trashed_note_cards_do_not_count_due(self, test_db):
        """回收站笔记的卡片不计入 due（与到期列表口径一致）"""
        uid = asyncio.run(_make_user(test_db))
        note_id = str(uuid.uuid4())

        async def _seed_note():
            async with test_db() as db:
                db.add(
                    Note(
                        id=note_id,
                        user_id=uid,
                        title="t",
                        source_type=SourceType.pdf,
                        status=NoteStatus.archived,
                        trashed_at=datetime.now(UTC),
                    )
                )
                await db.commit()

        asyncio.run(_seed_note())
        card_id = asyncio.run(_make_card(test_db, uid, note_id))
        _add_state(test_db, uid, ITEM_TYPE_CARD, card_id)

        assert _due_count(test_db, uid) == 0, "回收站卡片的到期数不该出现在入口指标里"


class TestRerunCleansReviewStates:
    def test_rerun_understanding_removes_states(self, test_db, monkeypatch):
        """★ 重跑理解：旧卡片的复习状态随内容一起清"""
        import app.api.understanding as understanding_api
        from app.main import app

        client = TestClient(app)
        suffix = uuid.uuid4().hex[:8]
        resp = client.post(
            "/api/auth/register",
            json={
                "email": f"rerunstate+{suffix}@example.com",
                "username": f"rerunstate{suffix}",
                "password": "RerunState123!",
            },
        )
        assert resp.status_code in (200, 201), resp.text
        headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}
        uid = client.get("/api/auth/me", headers=headers).json()["id"]

        note_id = str(uuid.uuid4())

        async def _seed_note():
            async with test_db() as db:
                db.add(
                    Note(
                        id=note_id,
                        user_id=uid,
                        title="t",
                        source_type=SourceType.pdf,
                        status=NoteStatus.cleaned,
                    )
                )
                await db.commit()

        asyncio.run(_seed_note())
        card_id = asyncio.run(_make_card(test_db, uid, note_id))
        _add_state(test_db, uid, ITEM_TYPE_CARD, card_id)

        monkeypatch.setattr(understanding_api, "dispatch", lambda *a, **k: None)
        resp = client.post(f"/api/understanding/{note_id}/start", headers=headers)
        assert resp.status_code == 200, resp.text

        assert not asyncio.run(_exists(test_db, ReviewState, card_id)), (
            "重跑理解必须清掉旧内容的复习状态，否则孤儿永久虚高 due 计数"
        )
