# -*- coding: utf-8 -*-
"""影子卡不许从 `/understanding/{note_id}/cards` 泄露；可空 `card_id` 不许把整页题目打成 500

## 这条文件盯两个缺陷（2026-11-25，Y4）

### P1-A：同一篇笔记三个端点三个数

`api/understanding.py` 的 `get_note_cards`（count 与 list）**漏了**
`KnowledgeCard.is_shadow.is_(False)`，而同文件 `get_chapter_summaries`、
`api/cards.py` 的 `/cards`、`/{note_id}/questions`、`/questions` 都有。于是：

    GET /understanding/{note_id}/cards   → total=2（影子卡被算进总数）
    GET /understanding/cards?note_id=…   → total=1
    GET /understanding/{note_id}/chapters → card_count 合计 1

三个数互相矛盾，且**列表里直接返回影子卡**（用户看到"重新理解中"的中间产物）。
影子卡不是罕见态：`is_shadow=1` 只在"重跑进行中 / 重跑失败残留"出现，而重跑是常规操作
（真库 2026-11-25 实测：`knowledge_cards` 4368 行、`is_shadow=1` **0 行** ⇒ 今天零暴露，
但重跑期间必然出现）。

### P1-B 的端点面：`QuizItemResponse.card_id=None` ⇒ **整批 422，题目页打不开**

`api/cards.py:411`（`/{note_id}/questions`）与 `:484`（`/questions`）是**手动**
`model_validate` 写在列表推导里 ⇒ pydantic 的 `ValidationError` 到不了
`RequestValidationError` 处理器（`main.py` 只注册了三种），最终落到
`middleware/error_handler.py:180-192` 的兜底：**422 + `VALIDATION_ERROR`**
（2026-11-25 实测，父任务原描述写的是 500 —— 状态码不同，但"整批失败"这个后果一样）。
这里用真 HTTP 打一次，确认返回 **200 且该行 `card_id` 为 `null`**。

## 撤掉修复就红

- `get_note_cards` 的两处 `is_shadow` 任一漏掉 ⇒
  `TestShadowCardsInvisibleFromNoteCards` 两条都红（总数 2、列表里出现影子标题）。
- `QuizItemResponse.card_id` 改回 `str` ⇒ `TestQuestionsEndpointWithNullCardId` 红（整批 422）。
"""

import uuid

import pytest
from sqlalchemy import select

from app.models.knowledge_card import KnowledgeCard
from app.models.note import Note, NoteStatus, SourceType
from app.models.quiz_item import DifficultyLevel, QuestionType, QuizItem
from app.models.user import User

#: 影子卡的标题（与 `_agenttmp` 复现脚本里那张卡一致；断言时按标题找它）
SHADOW_TITLE = "影子卡（重跑中，用户不该看见）"
VISIBLE_TITLE = "母线电压偏高的处理"


async def _seed_user_and_note(test_db) -> tuple[str, str]:
    uid = str(uuid.uuid4())
    nid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            User(
                id=uid,
                email=f"shadowvis{uid[:8]}@example.com",
                username=f"sv{uid[:8]}",
                hashed_password="x",
                is_active=True,
            )
        )
        await db.commit()
    async with test_db() as db:
        db.add(
            Note(
                id=nid,
                user_id=uid,
                title="直流系统",
                status=NoteStatus.converted,
                source_type=SourceType.pdf,
            )
        )
        await db.commit()
    return uid, nid


async def _seed_visible_and_shadow_card(test_db, uid: str, nid: str) -> tuple[str, str]:
    """一张用户看得见的卡 + 一张影子卡（同一篇笔记、同一章节）"""
    visible_id = str(uuid.uuid4())
    shadow_id = str(uuid.uuid4())
    async with test_db() as db:
        db.add_all(
            [
                KnowledgeCard(
                    id=visible_id,
                    user_id=uid,
                    note_id=nid,
                    card_type="concept",
                    title=VISIBLE_TITLE,
                    content="母线电压偏高时应核对充电装置整定值。",
                    chapter_title="第一章",
                    summary="第一章摘要",
                    is_shadow=False,
                ),
                KnowledgeCard(
                    id=shadow_id,
                    user_id=uid,
                    note_id=nid,
                    card_type="concept",
                    title=SHADOW_TITLE,
                    content="重跑理解过程中生成、尚未转正的中间产物。",
                    chapter_title="第一章",
                    summary="第一章摘要",
                    is_shadow=True,
                ),
            ]
        )
        await db.commit()
    return visible_id, shadow_id


@pytest.mark.asyncio
class TestShadowCardsInvisibleFromNoteCards:
    """`GET /api/understanding/{note_id}/cards`：count 与 list **都**不许含影子卡"""

    async def test_count_and_list_both_exclude_shadow(self, test_db):
        """★ 直接调端点函数：`total` 与 `items` 必须同口径，且都不含影子卡

        撤掉修复（任一处缺 `is_shadow.is_(False)`）⇒ `total == 2` 且列表里出现
        `SHADOW_TITLE`，本用例两行断言同时红。
        """
        from app.api.understanding import get_note_cards

        uid, nid = await _seed_user_and_note(test_db)
        visible_id, shadow_id = await _seed_visible_and_shadow_card(test_db, uid, nid)

        async with test_db() as db:
            user = await db.get(User, uid)
            assert user is not None, "夹具前提不成立：用户不存在"
            response = await get_note_cards(note_id=nid, current_user=user, db=db, page=1, page_size=999)

        ids = [item.id for item in response.items]
        titles = [item.title for item in response.items]

        assert response.total == 1, f"★ 影子卡被算进总数：total={response.total}（应为 1）"
        assert shadow_id not in ids, "★ 影子卡出现在列表里 —— 用户看到了重跑中的中间产物"
        assert SHADOW_TITLE not in titles, f"返回列表里含影子卡：{titles}"
        assert ids == [visible_id], f"列表应当只有用户看得见那张卡，实际 {ids}"
        # count 与 list 必须同口径：否则"共 N 张"与最后一页对不上
        assert len(response.items) == response.total

    async def test_three_endpoints_agree_on_the_same_number(self, test_db):
        """★ 三个端点必须给出**同一个数**（缺陷现场是 2 / 1 / 1）

        同一篇笔记的卡片数，三条路径分别是：
          - `GET /understanding/{note_id}/cards`   → `total`
          - `GET /understanding/{note_id}/chapters` → 各章节 `card_count` 之和
          - `GET /understanding/cards?note_id=…`    → `total`
        """
        from app.api.cards import get_all_cards
        from app.api.understanding import get_chapter_summaries, get_note_cards

        uid, nid = await _seed_user_and_note(test_db)
        await _seed_visible_and_shadow_card(test_db, uid, nid)

        async with test_db() as db:
            user = await db.get(User, uid)
            note_cards = await get_note_cards(note_id=nid, current_user=user, db=db, page=1, page_size=999)
            chapters = await get_chapter_summaries(note_id=nid, current_user=user, db=db)
            all_cards = await get_all_cards(current_user=user, db=db, page=1, page_size=999, note_id=nid, keyword=None)

        numbers = {
            "understanding/{{note_id}}/cards.total": note_cards.total,
            "understanding/{{note_id}}/chapters.card_count 合计": sum(c.card_count for c in chapters.chapters),
            "understanding/cards?note_id=.total": all_cards.total,
        }
        assert len(set(numbers.values())) == 1, f"★ 三个端点三个数：{numbers}"
        assert set(numbers.values()) == {1}, f"数字本身也不对（应为 1）：{numbers}"

    async def test_shadow_row_really_exists_and_is_marked(self, test_db):
        """库层复核：那张影子卡确实在库里、`is_shadow=1`（防止用例因为没造出来而假绿）"""
        uid, nid = await _seed_user_and_note(test_db)
        _, shadow_id = await _seed_visible_and_shadow_card(test_db, uid, nid)

        async with test_db() as db:
            shadow = (await db.execute(select(KnowledgeCard).where(KnowledgeCard.id == shadow_id))).scalar_one()

        assert shadow.is_shadow is True
        assert shadow.note_id == nid
        assert shadow.title == SHADOW_TITLE


@pytest.mark.asyncio
class TestQuestionsEndpointWithNullCardId:
    """HTTP 层：`card_id=NULL` 的题 ⇒ 200（不是 500、也不是 422）"""

    async def test_note_questions_endpoint_returns_item_with_null_card_id(self, test_db):
        """★ `GET /api/understanding/{note_id}/questions` 必须 200 且该行 `card_id` 为 null

        撤掉修复（`card_id: str`）⇒ 手动 `model_validate` 抛 `ValidationError`，
        FastAPI 没有对应处理器（`middleware/error_handler.py:180` 兜底成 422）⇒
        **整页题目打不开**，旁边那道好题也跟着消失。
        """
        from fastapi.testclient import TestClient

        from app.main import app

        client = TestClient(app)
        suffix = uuid.uuid4().hex[:8]
        register = client.post(
            "/api/auth/register",
            json={
                "email": f"nullquiz+{suffix}@example.com",
                "username": f"nq{suffix}",
                "password": "NullQuiz123!",
            },
        )
        assert register.status_code in (200, 201), register.text
        token = register.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        uid = client.get("/api/auth/me", headers=headers).json()["id"]

        nid = str(uuid.uuid4())
        qid = str(uuid.uuid4())
        async with test_db() as db:
            db.add(
                Note(
                    id=nid,
                    user_id=uid,
                    title="直流系统",
                    status=NoteStatus.converted,
                    source_type=SourceType.pdf,
                )
            )
            await db.commit()
        async with test_db() as db:
            db.add(
                QuizItem(
                    id=qid,
                    user_id=uid,
                    note_id=nid,
                    card_id=None,  # ← 原卡片已被重建（重跑理解的产物）
                    question_type=QuestionType.choice,
                    difficulty=DifficultyLevel.easy,
                    question="母线电压偏高时先做什么？",
                    answer="核对充电装置整定值",
                    is_shadow=False,
                )
            )
            await db.commit()

        response = client.get(f"/api/understanding/{nid}/questions", headers=headers)

        assert response.status_code == 200, f"★ 整批失败（{response.status_code}）⇒ 题目页打不开。body={response.text}"
        body = response.json()
        items = [item for item in body["items"] if item["id"] == qid]
        assert len(items) == 1, f"这道题没出现在列表里：{body['items']}"
        assert items[0]["card_id"] is None, f"card_id 应为 null，实际 {items[0]['card_id']!r}"

        # 题库列表（另一条手动 model_validate 的路径）同样不许整批 500
        all_response = client.get("/api/understanding/questions", headers=headers)
        assert all_response.status_code == 200, (
            f"★ /understanding/questions 整批失败（{all_response.status_code}）。body={all_response.text}"
        )
        assert [i["card_id"] for i in all_response.json()["items"] if i["id"] == qid] == [None]
