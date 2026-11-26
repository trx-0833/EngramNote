# -*- coding: utf-8 -*-
"""响应 schema 里**映射库层可空列**的字段一律必须允许 `None`（防第四次）

## 这条用例防的是什么

同一个形态在本仓库已经出现过四次，每次的表现都是"不是跳过那一行，是**整批**失败"：

| # | 位置 | 失败面 |
|---|---|---|
| 1 | `schemas/review.py:DueQuizResponse.card_id` | `/api/review/due` 整批 **422**（复习页打不开） |
| 2 | `schemas/review.py:DueQuizResponse.note_id` | 同上（触发路径更窄：物理删除笔记） |
| 3 | `schemas/knowledge.py:QuizItemResponse.card_id` | 三个题目接口整批 **422**（见下） |
| 4 | `schemas/knowledge.py:QuizItemResponse.note_id` | 同 #3 |

第 3/4 条为什么**跳过不了那一行**：`api/cards.py:411`、`:484`、`:585` 是**手动**
`QuizItemResponse.model_validate(...)`（列表推导 / 单行），pydantic 的
`ValidationError` 不在 FastAPI 的 `RequestValidationError` 处理路径上
（`main.py` 只注册了 `HTTPException` / `RequestValidationError` / `LLMQuotaExceeded`）
⇒ 落到最内层用户中间件的兜底：`middleware/error_handler.py:180-192` 把它统一成
**422 + `error_code=VALIDATION_ERROR`**（2026-11-25 实测：`GET /understanding/{note_id}/questions`
返回 422，`detail` 是 `str(ValidationError)`）。

⇒ 状态码是 422 而不是 500，但**后果一点没轻**：不是跳过那一道坏题，是整页题目打不开；
而且这条兜底路径的 `detail` 是**字符串**，与 `openapi.json` 为 422 声明的
`HTTPValidationError{detail: List[...]}` 形状不符 —— 按契约生成的客户端会**在解析
错误响应时再炸一次**。

## 判据是**反推**的，不是抄一份常量清单

- 可空性一律从 `PRAGMA table_info(<表>)` 读 —— 也就是**真实 DDL**，而不是
  `Model.__table__.c.nullable`。两者本来就可能不一致：`quiz_items.is_shadow`
  就出现过"老库有列默认值、`create_all` 新库没有"的分叉
  （见 `models/quiz_item.py:137-154`）。测库，才测得到老库。
- "响应字段 ↔ 列"用 SQLAlchemy mapper 的 `column_attrs`（属性名 → 列名）反推，
  因为响应字段是**按 ORM 属性名**声明的：`metadata_` ↔ 列 `metadata`。

于是"下一次又有人把某个映射可空列的字段写死成必填 `str`"不需要有人记得回来改
这份清单 —— 只要那条字段真的映射可空列，本文件就红。

## 撤掉修复就红（实测）

- `QuizItemResponse.card_id` / `QuizItemResponse.note_id` 改回 `str`
  ⇒ `test_nullable_columns_are_optional_in_response_schemas` 红（逐条列出违规字段），
  且 `TestQuizItemResponseToleratesNullForeignKeys` / `TestMixedQuizList` 也红
  （`ValidationError: card_id string_type`）。
- `KnowledgeCardResponse.note_id` 改回 `str` ⇒ 同一条用例红（这张表的
  `note_id` 也是 `notnull=0`：物理删除笔记时"提升核心卡片"会把它置 NULL，
  `api/cards.py:126-127` 已按"独立卡片"处理该形态）。
"""

import typing
import uuid

import pytest
from sqlalchemy import inspect, select, text

from app.models.knowledge_card import KnowledgeCard
from app.models.note import Note, NoteStatus, SourceType
from app.models.quiz_item import DifficultyLevel, QuestionType, QuizItem
from app.models.user import User
from app.schemas.knowledge import KnowledgeCardResponse, QuizItemListResponse, QuizItemResponse
from app.schemas.review import DueQuizResponse

#: 表名 → (ORM 模型, 会把**整行**序列化出去的响应 schema)
ROW_RESPONSE_SCHEMAS: dict[str, tuple[type, tuple[type, ...]]] = {
    "quiz_items": (QuizItem, (QuizItemResponse, DueQuizResponse)),
    "knowledge_cards": (KnowledgeCard, (KnowledgeCardResponse,)),
}


# ---------------------------------------------------------------------------
# 反推链路
# ---------------------------------------------------------------------------


async def _pragma_table_info(db, table: str) -> dict[str, dict]:
    """`PRAGMA table_info(<表>)` → {列名: {"notnull": int, "type": str}}

    ⚠️ 走的是**当前会话连着的那个库**（测试里 = 临时库），而不是模型声明：
    这条用例要守的正是"库允许 NULL，契约却拒绝"，两边各说各话时才红。
    """
    rows = (await db.execute(text(f"PRAGMA table_info({table})"))).all()
    return {row[1]: {"notnull": int(row[3]), "type": row[2]} for row in rows}


def _attr_to_db_columns(model: type) -> dict[str, list[str]]:
    """ORM 属性名 → 它背后的 DB 列名（`metadata_` → `["metadata"]`）"""
    return {prop.key: [column.name for column in prop.columns] for prop in inspect(model).column_attrs}


def _accepts_none(schema: type, field_name: str) -> bool:
    """该响应字段的注解里有没有 `NoneType`（即是否 `Optional[...]`）"""
    annotation = schema.model_fields[field_name].annotation
    if annotation is None:  # pragma: no cover - 注解非缺失时不会走到
        return False
    if annotation is type(None):
        return True
    return type(None) in typing.get_args(annotation)


def _violations_for(table: str, model: type, schema: type, info: dict[str, dict]) -> tuple[list[str], int]:
    """返回 (违规说明列表, 本条 schema 实际校验过的映射数)"""
    attr_to_columns = _attr_to_db_columns(model)
    violations: list[str] = []
    checked = 0

    for field_name in schema.model_fields:
        db_columns = attr_to_columns.get(field_name)
        if not db_columns:
            continue  # 响应里的派生字段（`note_title` 之类）不对应任何列
        nullable_columns = [name for name in db_columns if info.get(name, {}).get("notnull") == 0]
        if not nullable_columns:
            continue
        checked += 1
        field = schema.model_fields[field_name]
        problems = []
        if not _accepts_none(schema, field_name):
            problems.append(f"注解 {field.annotation!r} 不接受 None")
        if field.is_required():
            problems.append("仍然必填（键缺席即 ValidationError）")
        if problems:
            violations.append(
                f"{schema.__name__}.{field_name} ← {table}.{nullable_columns[0]}（PRAGMA notnull=0）: "
                + "、".join(problems)
            )
    return violations, checked


# ---------------------------------------------------------------------------
# 主判据
# ---------------------------------------------------------------------------


class TestNullableColumnsMustBeOptional:
    @pytest.mark.asyncio
    async def test_nullable_columns_are_optional_in_response_schemas(self, test_db):
        """★ 全列反推：凡映射可空列的响应字段，都必须 `Optional[...] = Field(default=None)`

        这是那条"防第四次"的判据本身。它不认识任何具体字段名 —— 只认识
        "库说这列可空"与"schema 说这字段必填"之间的冲突。
        """
        async with test_db() as db:
            pragmas = {table: await _pragma_table_info(db, table) for table in ROW_RESPONSE_SCHEMAS}

        violations: list[str] = []
        checked = 0
        for table, (model, schemas) in ROW_RESPONSE_SCHEMAS.items():
            info = pragmas[table]
            assert info, f"PRAGMA table_info({table}) 返回空 —— 反推链路失效（表没建出来？）"
            for schema in schemas:
                found, count = _violations_for(table, model, schema, info)
                violations.extend(found)
                checked += count

        # 反推链路自检：这些表确实有"可空列 + 响应里有映射"的组合，否则本用例等于空转
        assert checked >= 12, f"只校验到 {checked} 个映射 —— 反推链路大概率失效（应为 15 个左右）"
        assert not violations, (
            "以下响应字段映射的是库层**可空**列，却声明成必填/非 Optional：\n  "
            + "\n  ".join(violations)
            + "\n\n修法：改成 `Optional[str] = Field(default=None, description=…)`"
            "（参照 `schemas/review.py:DueQuizResponse`），否则 NULL 那一行会让整个接口整批失败。"
        )

    @pytest.mark.asyncio
    async def test_probe_reads_real_ddl_not_model_declarations(self, test_db):
        """反推链路读的是**真库 DDL**：两列可空、`is_shadow` 不可空

        没有这条，上面那条用例可能"因为 PRAGMA 读不到东西"而假绿；
        而"读模型声明"这条路在本仓库已知会骗人（老库/新库的列默认值分叉）。
        """
        async with test_db() as db:
            quiz_info = await _pragma_table_info(db, "quiz_items")
            card_info = await _pragma_table_info(db, "knowledge_cards")

        assert quiz_info["card_id"]["notnull"] == 0, "quiz_items.card_id 在库里应当可空"
        assert quiz_info["note_id"]["notnull"] == 0, "quiz_items.note_id 在库里应当可空"
        assert quiz_info["is_shadow"]["notnull"] == 1, "quiz_items.is_shadow 在库里应当不可空"
        assert card_info["note_id"]["notnull"] == 0, "knowledge_cards.note_id 在库里应当可空"
        assert card_info["is_shadow"]["notnull"] == 1, "knowledge_cards.is_shadow 在库里应当不可空"


# ---------------------------------------------------------------------------
# 夹具：真的往库里写行，再按 ORM 行校验（`from_attributes` 路径）
# ---------------------------------------------------------------------------


async def _seed_user_and_note(test_db) -> tuple[str, str]:
    uid = str(uuid.uuid4())
    nid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            User(
                id=uid,
                email=f"nullable{uid[:8]}@example.com",
                username=f"nl{uid[:8]}",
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


async def _seed_quiz(
    test_db,
    uid: str,
    nid: str | None,
    card_id: str | None,
    *,
    question: str = "母线电压偏高时先做什么？",
) -> str:
    qid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            QuizItem(
                id=qid,
                user_id=uid,
                note_id=nid,
                card_id=card_id,
                question_type=QuestionType.choice,
                difficulty=DifficultyLevel.easy,
                question=question,
                answer="核对充电装置整定值",
                is_shadow=False,
            )
        )
        await db.commit()
    return qid


# ---------------------------------------------------------------------------
# 第 2 条：ORM 行 `card_id=None` / `note_id=None` ⇒ 校验通过、序列化成 null
# ---------------------------------------------------------------------------


class TestQuizItemResponseToleratesNullForeignKeys:
    @pytest.mark.asyncio
    async def test_orm_row_with_null_card_id_validates(self, test_db):
        """★ `card_id=NULL` 的 **ORM 行** 必须能进 `QuizItemResponse`，且序列化为 `null`

        撤掉修复（改回 `card_id: str`）⇒ 这里抛
        `ValidationError: card_id ... string_type`，而 `DueQuizResponse` 对同一行
        是正常的 —— 两个响应模型对同一行的口径必须一致。
        """
        uid, nid = await _seed_user_and_note(test_db)
        qid = await _seed_quiz(test_db, uid, nid, card_id=None)

        async with test_db() as db:
            quiz = (await db.execute(select(QuizItem).where(QuizItem.id == qid))).scalar_one()
            assert quiz.card_id is None, "夹具前提不成立：card_id 应当是 NULL"
            item = QuizItemResponse.model_validate(quiz)
            due = DueQuizResponse.model_validate(quiz)

        assert item.card_id is None
        dumped = item.model_dump(mode="json")
        assert "card_id" in dumped, "键必须在：前端按 `q.card_id` 取值，缺键在 TS 侧是 undefined"
        assert dumped["card_id"] is None, "响应体里必须是 null（空串会让前端误判成一张不存在的卡）"
        assert due.card_id is None, "同一行在 DueQuizResponse 里本来就是 null —— 两个口径必须一致"

    @pytest.mark.asyncio
    async def test_orm_row_with_null_note_id_validates(self, test_db):
        """★ `note_id=NULL`（物理删除笔记后题目保留）同样必须通过"""
        uid, nid = await _seed_user_and_note(test_db)
        # 有卡片、但 note_id 为 NULL：这样失败只可能来自 note_id 这一列
        async with test_db() as db:
            cid = str(uuid.uuid4())
            db.add(
                KnowledgeCard(
                    id=cid,
                    user_id=uid,
                    note_id=nid,
                    card_type="concept",
                    title="母线电压",
                    content="母线电压偏高时应核对充电装置整定值。",
                )
            )
            await db.commit()
        qid = await _seed_quiz(test_db, uid, None, card_id=cid)

        async with test_db() as db:
            quiz = (await db.execute(select(QuizItem).where(QuizItem.id == qid))).scalar_one()
            assert quiz.note_id is None, "夹具前提不成立：note_id 应当是 NULL"
            item = QuizItemResponse.model_validate(quiz)

        assert item.note_id is None
        assert item.model_dump(mode="json")["note_id"] is None

    @pytest.mark.asyncio
    async def test_non_null_values_survive(self, test_db):
        """反向基准：有值时**不许**被这次放宽吃掉"""
        uid, nid = await _seed_user_and_note(test_db)
        async with test_db() as db:
            cid = str(uuid.uuid4())
            db.add(
                KnowledgeCard(
                    id=cid,
                    user_id=uid,
                    note_id=nid,
                    card_type="concept",
                    title="母线电压",
                    content="母线电压偏高时应核对充电装置整定值。",
                )
            )
            await db.commit()
        qid = await _seed_quiz(test_db, uid, nid, card_id=cid)

        async with test_db() as db:
            quiz = (await db.execute(select(QuizItem).where(QuizItem.id == qid))).scalar_one()
            item = QuizItemResponse.model_validate(quiz)

        assert item.card_id == cid and item.note_id == nid
        dumped = item.model_dump(mode="json")
        assert dumped["card_id"] == cid and dumped["note_id"] == nid


# ---------------------------------------------------------------------------
# 第 3 条：混合列表（一坏一好）⇒ 不整批失败，两道都返回
# ---------------------------------------------------------------------------


class TestMixedQuizList:
    @pytest.mark.asyncio
    async def test_mixed_list_returns_both_items(self, test_db):
        """★ 一坏（`card_id=NULL`）+ 一好 ⇒ **两道都返回**，不是整批炸

        撤掉修复 ⇒ `QuizItemListResponse(items=[坏行, 好行])` 直接
        `ValidationError`（整批），这正是"一道坏题打掉整页题目"的形态。
        """
        uid, nid = await _seed_user_and_note(test_db)
        bad_id = await _seed_quiz(test_db, uid, nid, card_id=None, question="坏行：card_id 为 NULL")
        good_id = await _seed_quiz(test_db, uid, nid, card_id=None, question="好行：card_id 有值")
        async with test_db() as db:
            db.add(
                KnowledgeCard(
                    id=(cid := str(uuid.uuid4())),
                    user_id=uid,
                    note_id=nid,
                    card_type="concept",
                    title="母线电压",
                    content="母线电压偏高时应核对充电装置整定值。",
                )
            )
            await db.commit()
            good = await db.get(QuizItem, good_id)
            good.card_id = cid
            await db.commit()

        async with test_db() as db:
            rows = (await db.execute(select(QuizItem).where(QuizItem.id.in_([bad_id, good_id])))).scalars().all()
            by_id = {row.id: row for row in rows}
            assert by_id[bad_id].card_id is None and by_id[good_id].card_id == cid

            bad_item = QuizItemResponse.model_validate(by_id[bad_id])
            good_item = QuizItemResponse.model_validate(by_id[good_id])

        response = QuizItemListResponse(items=[bad_item, good_item], total=2, page=1, page_size=20)

        assert [item.id for item in response.items] == [bad_id, good_id], "坏行不许被丢掉，也不许把整批带崩"
        body = response.model_dump(mode="json")
        assert body["items"][0]["card_id"] is None
        assert body["items"][1]["card_id"] == cid
        assert body["total"] == 2
