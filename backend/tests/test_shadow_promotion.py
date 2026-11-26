"""C4 影子生成 + 原子替换回归（2026-11-20）

历史事故：重跑理解是"先删光→commit→再跑"——新任务失败时旧数据已不可恢复。
C4 改为影子模式：新卡带 `is_shadow=True` 生成（对用户不可见），成功后
一次性转正（去标记 + 清旧卡），失败只删影子、旧卡原封不动。

与内容寻址复用互补：同内容卡片在影子模式下仍复用旧卡（不建影子副本），
复习记录保留（方案 A，主人拍板）。

守四件事：
1. 影子创建：`save_cards_idempotent(shadow=True)` → 新卡 `is_shadow=True`
2. 复用保留：同 content_hash 的老卡在影子模式下被复用（不建副本），复习记录跟走
3. 转正：promote_shadow_cards → 去标记 + 清旧卡（hash 不在 confirmed 里的）
4. 清理：cleanup_shadow_cards → 删影子保旧卡
"""

import uuid

import pytest
from sqlalchemy import select

from app.models.knowledge_card import CardType, KnowledgeCard
from app.models.note import Note, NoteStatus, SourceType
from app.models.user import User
from app.services.card_intake_service import GateConfig, save_cards_idempotent, card_content_hash
from app.services.shadow_promotion import cleanup_shadow_cards, promote_shadow_cards


async def _seed_user_note(test_db) -> tuple:
    uid = str(uuid.uuid4())
    nid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            User(
                id=uid,
                email=f"shadow{uid[:8]}@example.com",
                username=f"u{uid[:8]}",
                hashed_password="x",
                is_active=True,
            )
        )
        await db.commit()
    async with test_db() as db:
        db.add(Note(id=nid, user_id=uid, title="t", source_type=SourceType.pdf, status=NoteStatus.archived))
        await db.commit()
    return uid, nid


async def _add_card(test_db, uid: str, nid: str, title: str, content: str, is_shadow: bool = False) -> str:
    cid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            KnowledgeCard(
                id=cid,
                user_id=uid,
                note_id=nid,
                card_type=CardType.concept,
                title=title,
                content=content,
                content_hash=card_content_hash(title, content),
                is_shadow=is_shadow,
            )
        )
        await db.commit()
    return cid


async def _load_cards(test_db, nid: str):
    async with test_db() as db:
        cards = (
            (await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid).order_by(KnowledgeCard.title)))
            .scalars()
            .all()
        )
        return [(c.id, c.title, c.is_shadow, c.content_hash) for c in cards]


class TestShadowCreation:
    """1. save_cards_idempotent(shadow=True) 创建的卡带 is_shadow=True"""

    @pytest.mark.asyncio
    async def test_new_cards_get_shadow_flag(self, test_db):
        uid, nid = await _seed_user_note(test_db)
        chapter = {"chapter_title": "第一章", "chapter_index": 0}
        # 质量门要求正文 ≥ 10 字（GateConfig.content_min_len）
        points = [
            {
                "title": "概念A的完整标题",
                "content": "这是一段超过十个字的完整内容描述，用于测试影子卡创建。",
                "card_type": "concept",
                "source_text": "这是原文出处段落，超过十个字，作为来源标注。",
            }
        ]

        async with test_db() as db:
            outcome = await save_cards_idempotent(
                db,
                uid,
                nid,
                chapter,
                "摘要",
                points,
                config=GateConfig(max_new_cards_per_run=100),
                shadow=True,
            )

        assert len(outcome.created) == 1
        assert outcome.created[0].is_shadow is True
        expected_hash = card_content_hash("概念A的完整标题", "这是一段超过十个字的完整内容描述，用于测试影子卡创建。")
        assert outcome.hashes_confirmed == {expected_hash}

    @pytest.mark.asyncio
    async def test_same_content_reuses_old_card_not_shadow(self, test_db):
        """同 content_hash → 复用旧卡（不建影子副本），复习记录跟走"""
        uid, nid = await _seed_user_note(test_db)
        title_a = "概念A的完整标题"
        content_a = "这是一段超过十个字的完整内容描述，用于测试复用保留。"
        old_cid = await _add_card(test_db, uid, nid, title_a, content_a)
        old_hash = card_content_hash(title_a, content_a)

        chapter = {"chapter_title": "第一章", "chapter_index": 0}
        points = [
            {
                "title": title_a,
                "content": content_a,
                "card_type": "concept",
                "source_text": "这是原文出处段落，超过十个字，作为来源标注。",
            }
        ]

        async with test_db() as db:
            outcome = await save_cards_idempotent(
                db,
                uid,
                nid,
                chapter,
                "摘要",
                points,
                config=GateConfig(max_new_cards_per_run=100),
                shadow=True,
            )

        assert len(outcome.reused) == 1
        assert outcome.reused[0].id == old_cid
        assert len(outcome.created) == 0, "同内容不应建影子副本"
        assert old_hash in outcome.hashes_confirmed, "复用的 hash 也进 confirmed"

        cards = await _load_cards(test_db, nid)
        assert len(cards) == 1, "只应有一张卡（旧卡）"
        assert cards[0][2] is False, "旧卡不是影子"


class TestPromotion:
    """3. promote_shadow_cards：转正 + 清理旧卡"""

    @pytest.mark.asyncio
    async def test_promote_and_delete_stale(self, test_db):
        """影子转正 + 旧卡（hash 不在 confirmed）被删 + 旧卡（hash 在 confirmed）保留"""
        uid, nid = await _seed_user_note(test_db)
        # 旧卡 A（将被复用，保留）和旧卡 B（不被新理解产出，删除）
        old_a = await _add_card(test_db, uid, nid, "概念A", "内容A")
        old_b = await _add_card(test_db, uid, nid, "概念B旧", "内容B旧")
        # 影子新卡 C（新内容，转正）
        shadow_c = await _add_card(test_db, uid, nid, "概念C", "内容C", is_shadow=True)

        confirmed = {card_content_hash("概念A", "内容A"), card_content_hash("概念C", "内容C")}

        async with test_db() as db:
            result = await promote_shadow_cards(db, nid, confirmed)

        assert result["promoted"] == 1
        assert result["old_deleted"] == 1
        assert result["kept"] == 1

        cards = await _load_cards(test_db, nid)
        # 概念A（旧，保留）+ 概念C（影子→转正）= 2 张；概念B旧 被删
        assert len(cards) == 2
        titles = [c[1] for c in cards]
        assert "概念A" in titles, "被复用的旧卡应保留"
        assert "概念C" in titles, "影子卡应转正"
        assert "概念B旧" not in titles, "不再产出的旧卡应删除"
        # 转正后不是影子
        for c in cards:
            assert c[2] is False, "转正后不应有影子标记"

    @pytest.mark.asyncio
    async def test_null_hash_old_card_is_kept(self, test_db):
        """无指纹的历史行保留（宁多勿删）"""
        uid, nid = await _seed_user_note(test_db)
        old_null = await _add_card(test_db, uid, nid, "老卡无指纹", "内容")

        async with test_db() as db:
            # 手动清掉 hash（模拟历史行）
            card = (await db.execute(select(KnowledgeCard).where(KnowledgeCard.id == old_null))).scalars().first()
            card.content_hash = None
            await db.commit()

        async with test_db() as db:
            result = await promote_shadow_cards(db, nid, set())

        assert result["kept"] >= 1, "无指纹的旧卡不应被删"
        cards = await _load_cards(test_db, nid)
        assert any(c[1] == "老卡无指纹" for c in cards)


class TestCleanup:
    """4. cleanup_shadow_cards：删影子保旧卡"""

    @pytest.mark.asyncio
    async def test_cleanup_deletes_shadow_keeps_old(self, test_db):
        """影子清理 → 影子删、旧卡在"""
        uid, nid = await _seed_user_note(test_db)
        old_card = await _add_card(test_db, uid, nid, "旧卡", "旧内容")
        shadow_card = await _add_card(test_db, uid, nid, "影子卡", "影子内容", is_shadow=True)

        async with test_db() as db:
            result = await cleanup_shadow_cards(db, nid)

        # 2026-11-23：返回结构改成字典（要能看出清了几张、跳了几张、为什么）
        assert result["deleted"] == 1
        assert result["skipped"] == 0
        cards = await _load_cards(test_db, nid)
        assert len(cards) == 1
        assert cards[0][1] == "旧卡", "旧卡应在"
        assert cards[0][2] is False, "旧卡不是影子"

    @pytest.mark.asyncio
    async def test_cleanup_no_shadow_is_noop(self, test_db):
        """没有影子卡时清理是空操作"""
        uid, nid = await _seed_user_note(test_db)
        old_card = await _add_card(test_db, uid, nid, "旧卡", "旧内容")

        async with test_db() as db:
            result = await cleanup_shadow_cards(db, nid)

        assert result["deleted"] == 0
        assert result["skipped"] == 0
        cards = await _load_cards(test_db, nid)
        assert len(cards) == 1
