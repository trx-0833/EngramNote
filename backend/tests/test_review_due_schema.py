# -*- coding: utf-8 -*-
"""`/api/review/due` 对 `card_id` / `note_id` 为 NULL 的题目**不许整批 422**

两个字段是**同一个形态**，只是触发路径宽窄不同（2026-11-23，J1 修 `card_id`、K1 补 `note_id`）：

| 字段 | 库层 | 生产触发路径 | 修于 |
|---|---|---|---|
| `card_id` | `nullable=True`（2026-10-22） | 重跑理解时 `shadow_promotion` 把**别的笔记**引用本篇卡片的题置空 ⇒ **生产可达** | F-B1-1 |
| `note_id` | `nullable=True` + `ON DELETE SET NULL` | **物理删除笔记**时置空（题目保留、只断链） | 本条（同形态潜伏） |

## 缺陷形态（`_agenttmp/ai-audit/IMPL-FINDINGS.md` F-B1-1）

`schemas/review.py` 的 `DueQuizResponse.card_id` / `note_id` 曾声明成**必填** `str`，
而库里两列都可空。于是到期列表里只要有**一道**题的那个字段为 NULL，该用户
`/api/review/due` 就整页 422 —— 不是跳过那一道，是**复习页打不开**。

`note_id` 那条更隐蔽：`_query_due_quizzes` **显式允许** `note_id IS NULL`
（`services/review_service.py:177-180` 的 `or_(QuizItem.note_id.is_(None), …)`
—— 排除回收站笔记用的是 `or_`，NULL 那支是**放行**）。查询主动放行、契约却必填，
所以这条 NULL 是"查询会选中它、序列化会拒掉它"的正面冲突。

真库 2026-11-23 实测：`quiz_items` 4248 行，`card_id IS NULL` 0 行、`note_id IS NULL` 0 行
⇒ 今天零暴露，但两列的 `PRAGMA notnull` 都是 0。

## 这一组用例盯什么

| 判据 | 用例 |
|---|---|
| 响应模型能序列化 `card_id=None`（且输出就是 `null`，不是空串/缺键） | `TestDueResponseToleratesNullCardId::test_schema_serializes_null_card_id` |
| `card_id` 缺席时仍按 `null` 处理（不炸） | `…::test_schema_tolerates_missing_card_id` |
| HTTP 层：到期列表里有 `card_id=NULL` 的行 ⇒ **200**，且该行 `card_id` 为 `None` | `TestDueEndpointWithNullCardId::…` |
| 同上三条，换成 `note_id`（同形态、同规格） | `TestDueResponseToleratesNullNoteId` / `TestDueEndpointWithNullNoteId` |

改坏会怎么样：把任一字段改回必填 `str` ⇒ 该组前两条立即红（`ValidationError`），
第三条红在 422 上（`response_model` 校验整批失败）。
"""

import uuid

import pytest
from sqlalchemy import select

from app.models.knowledge_card import CardType, KnowledgeCard
from app.models.note import Note, NoteStatus, SourceType
from app.models.quiz_item import DifficultyLevel, QuestionType, QuizItem
from app.schemas.review import DueQuizResponse


def _due_payload(**overrides) -> dict:
    """一条合法的 `DueQuizResponse` 原始数据（`card_id` 默认就是 None）"""
    payload = {
        "id": "quiz-1",
        "card_id": None,
        "note_id": "note-1",
        "question_type": "choice",
        "difficulty": "easy",
        "question": "母线电压偏高时先做什么？",
        "answer": "核对充电装置整定值",
    }
    payload.update(overrides)
    return payload


class TestDueResponseToleratesNullCardId:
    def test_schema_serializes_null_card_id(self):
        """`card_id=None` 必须能进模型，且序列化出来是 JSON `null`"""
        response = DueQuizResponse.model_validate(_due_payload())

        assert response.card_id is None
        dumped = response.model_dump(mode="json")
        assert dumped["card_id"] is None, "响应体里必须是 null（缺键或空串都会让前端误判）"
        assert "card_id" in dumped, "键必须在：前端按 `item.card_id` 取值，缺键在 TS 侧是 undefined"

    def test_schema_tolerates_missing_card_id(self):
        """键**缺席**同样按 null 处理（历史行/旧客户端都不该把列表打成 422）"""
        payload = _due_payload()
        payload.pop("card_id")

        response = DueQuizResponse.model_validate(payload)

        assert response.card_id is None
        assert response.model_dump(mode="json")["card_id"] is None

    def test_non_null_card_id_is_untouched(self):
        """反向基准：有值时**不许**被这个修复吃掉"""
        response = DueQuizResponse.model_validate(_due_payload(card_id="card-1"))

        assert response.card_id == "card-1"
        assert response.model_dump(mode="json")["card_id"] == "card-1"


async def _seed_local_user(test_db) -> str:
    """建一个本地用户（`notes.user_id` 有外键 ⇒ 服务层用例必须先有 user 行）"""
    from app.models.user import User

    uid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            User(
                id=uid,
                email=f"nullcard{uid[:8]}@example.com",
                username=f"nc{uid[:8]}",
                hashed_password="x",
                is_active=True,
            )
        )
        await db.commit()
    return uid


async def _seed_null_card_quiz(test_db, uid: str) -> str:
    """建一道 `card_id=NULL` 的到期题（模拟"原卡片已被重建"），返回题目 id"""
    nid = str(uuid.uuid4())
    qid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            Note(
                id=nid,
                user_id=uid,
                title="直流系统",
                source_type=SourceType.pdf,
                status=NoteStatus.archived,
            )
        )
        await db.commit()
    async with test_db() as db:
        db.add(
            QuizItem(
                id=qid,
                user_id=uid,
                note_id=nid,
                card_id=None,  # ← 这就是会整批 422 的那一行
                question_type=QuestionType.choice,
                difficulty=DifficultyLevel.easy,
                question="母线电压偏高时先做什么？",
                answer="核对充电装置整定值",
                is_shadow=False,
            )
        )
        await db.commit()
    return qid


class TestDueEndpointWithNullCardId:
    @pytest.mark.asyncio
    async def test_due_endpoint_returns_item_with_null_card_id(self, test_db):
        """HTTP 层：`card_id=NULL` 的到期题 ⇒ **200 + 该行 card_id 为 null**（不是 422）"""
        from fastapi.testclient import TestClient

        from app.main import app

        client = TestClient(app)
        suffix = uuid.uuid4().hex[:8]
        register = client.post(
            "/api/auth/register",
            json={
                "email": f"nullcard+{suffix}@example.com",
                "username": f"nc{suffix}",
                "password": "NullCard123!",
            },
        )
        assert register.status_code in (200, 201), register.text
        token = register.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        uid = client.get("/api/auth/me", headers=headers).json()["id"]

        qid = await _seed_null_card_quiz(test_db, uid)

        response = client.get("/api/review/due", headers=headers)

        assert response.status_code == 200, (
            f"★ F-B1-1：整批被拒（{response.status_code}）⇒ 复习页打不开。body={response.text}"
        )
        body = response.json()
        items = [item for item in body["items"] if item["id"] == qid]
        assert len(items) == 1, f"这道题没出现在到期列表里：{body['items']}"
        assert items[0]["card_id"] is None, f"card_id 应为 null，实际 {items[0]['card_id']!r}"

    @pytest.mark.asyncio
    async def test_null_card_id_row_is_really_in_the_due_query(self, test_db):
        """服务层复核：那道题确实被 `_query_due_quizzes` 选中了（422 的前提成立）"""
        from app.services import review_service

        uid = await _seed_local_user(test_db)
        qid = await _seed_null_card_quiz(test_db, uid)

        async with test_db() as db:
            from datetime import datetime, timezone

            items = await review_service._query_due_quizzes(db, uid, datetime.now(timezone.utc), 50)

        assert [item.id for item in items] == [qid]
        assert items[0].card_id is None

    @pytest.mark.asyncio
    async def test_quiz_row_really_allows_null_card_id_in_the_test_db(self, test_db):
        """库层复核：`quiz_items.card_id` 在测试库里也是可空的（模型与迁移一致）"""
        uid = await _seed_local_user(test_db)
        qid = await _seed_null_card_quiz(test_db, uid)

        async with test_db() as db:
            quiz = (await db.execute(select(QuizItem).where(QuizItem.id == qid))).scalar_one()

        assert quiz.card_id is None


# ---------------------------------------------------------------------------
# note_id：与 card_id **同形态**的潜伏 422（2026-11-23，K1 补）
# ---------------------------------------------------------------------------


async def _seed_null_note_quiz(test_db, uid: str) -> str:
    """建一道 `note_id=NULL` 的到期题（模拟"原笔记已被物理删除"），返回题目 id

    `card_id` 保持**有值**：这样"整批 422"只可能由 `note_id` 造成，
    不会被 `card_id` 那条已经修过的路径混淆。
    """
    nid = str(uuid.uuid4())
    cid = str(uuid.uuid4())
    qid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            Note(
                id=nid,
                user_id=uid,
                title="直流系统",
                source_type=SourceType.pdf,
                status=NoteStatus.archived,
            )
        )
        await db.commit()
    async with test_db() as db:
        db.add(
            KnowledgeCard(
                id=cid,
                user_id=uid,
                note_id=nid,
                card_type=CardType.concept,
                title="母线电压",
                content="母线电压偏高时应核对充电装置整定值。",
            )
        )
        await db.commit()
    async with test_db() as db:
        db.add(
            QuizItem(
                id=qid,
                user_id=uid,
                note_id=None,  # ← 这就是会整批 422 的那一行（`ON DELETE SET NULL` 的产物）
                card_id=cid,
                question_type=QuestionType.choice,
                difficulty=DifficultyLevel.easy,
                question="母线电压偏高时先做什么？",
                answer="核对充电装置整定值",
                is_shadow=False,
            )
        )
        await db.commit()
    return qid


class TestDueResponseToleratesNullNoteId:
    """响应模型层：`note_id=None` 必须能进模型（与 `card_id` 那组同规格）"""

    def test_schema_serializes_null_note_id(self):
        """`note_id=None` 能进模型，且序列化出来是 JSON `null`（不是空串/缺键）"""
        response = DueQuizResponse.model_validate(_due_payload(note_id=None))

        assert response.note_id is None
        dumped = response.model_dump(mode="json")
        assert dumped["note_id"] is None, "响应体里必须是 null（缺键或空串都会让前端误判）"
        assert "note_id" in dumped, "键必须在：前端按 `item.note_id` 取值，缺键在 TS 侧是 undefined"

    def test_schema_tolerates_missing_note_id(self):
        """键**缺席**同样按 null 处理（历史行/旧客户端都不该把列表打成 422）"""
        payload = _due_payload()
        payload.pop("note_id")

        response = DueQuizResponse.model_validate(payload)

        assert response.note_id is None
        assert response.model_dump(mode="json")["note_id"] is None

    def test_non_null_note_id_is_untouched(self):
        """反向基准：有值时**不许**被这个修复吃掉"""
        response = DueQuizResponse.model_validate(_due_payload(note_id="note-1"))

        assert response.note_id == "note-1"
        assert response.model_dump(mode="json")["note_id"] == "note-1"

    def test_both_fields_can_be_null_at_once(self):
        """`card_id` 与 `note_id` **同时**为 null 也要能序列化（重跑理解 + 删笔记同时发生）"""
        response = DueQuizResponse.model_validate(_due_payload(card_id=None, note_id=None))

        dumped = response.model_dump(mode="json")
        assert dumped["card_id"] is None and dumped["note_id"] is None


class TestDueEndpointWithNullNoteId:
    """HTTP 层：`note_id=NULL` 的到期题 ⇒ 200（不是 422）"""

    @pytest.mark.asyncio
    async def test_due_endpoint_returns_item_with_null_note_id(self, test_db):
        from fastapi.testclient import TestClient

        from app.main import app

        client = TestClient(app)
        suffix = uuid.uuid4().hex[:8]
        register = client.post(
            "/api/auth/register",
            json={
                "email": f"nullnote+{suffix}@example.com",
                "username": f"nn{suffix}",
                "password": "NullNote123!",
            },
        )
        assert register.status_code in (200, 201), register.text
        token = register.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        uid = client.get("/api/auth/me", headers=headers).json()["id"]

        qid = await _seed_null_note_quiz(test_db, uid)

        response = client.get("/api/review/due", headers=headers)

        assert response.status_code == 200, (
            f"★ 同形态潜伏 422：整批被拒（{response.status_code}）⇒ 复习页打不开。body={response.text}"
        )
        body = response.json()
        items = [item for item in body["items"] if item["id"] == qid]
        assert len(items) == 1, f"这道题没出现在到期列表里：{body['items']}"
        assert items[0]["note_id"] is None, f"note_id 应为 null，实际 {items[0]['note_id']!r}"

    @pytest.mark.asyncio
    async def test_null_note_id_row_is_really_in_the_due_query(self, test_db):
        """服务层复核：`_query_due_quizzes` **主动放行** `note_id IS NULL`（冲突的正面）"""
        from app.services import review_service

        uid = await _seed_local_user(test_db)
        qid = await _seed_null_note_quiz(test_db, uid)

        async with test_db() as db:
            from datetime import datetime, timezone

            items = await review_service._query_due_quizzes(db, uid, datetime.now(timezone.utc), 50)

        assert [item.id for item in items] == [qid]
        assert items[0].note_id is None

    @pytest.mark.asyncio
    async def test_quiz_row_really_allows_null_note_id_in_the_test_db(self, test_db):
        """库层复核：`quiz_items.note_id` 在测试库里也是可空的（模型与迁移一致）"""
        uid = await _seed_local_user(test_db)
        qid = await _seed_null_note_quiz(test_db, uid)

        async with test_db() as db:
            quiz = (await db.execute(select(QuizItem).where(QuizItem.id == qid))).scalar_one()

        assert quiz.note_id is None
