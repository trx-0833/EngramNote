"""全数据导出（`GET /api/settings/export-all`）的测试

## 这个文件守的是什么

审计判定「学习历史无出口 = 个人知识库工具的信任底线」。这里的判据按
重要性排：

1. **每个实体的行数齐全** —— manifest 的 counts 与各 JSONL 的实际行数
   互相对上，`review_logs` 一条都不能少（最不可再生的学习资产，
   `predicted_retention` 事后无法重建）；
2. **鉴权边界** —— 只导出当前用户的行，别人的数据一个字段都拿不到；
3. **向量列不导出** —— `embedding` BLOB 缺席，但 `embedding_model/dim/
   has_embedding` 这些溯源元数据保留；
4. **ZIP 能解开** —— 浏览器拿到的是合法 ZIP，manifest.json 可读。

## 写法沿 `tests/test_note_export.py`

同三层结构里挑了"端点"这一层：`TestClient` + `test_db` 真 ORM 落库
（各模型列约束是导出字段的事实来源，桩数据反而证明不了"跟模型列"）；
token 用 `create_access_token` 直接签（不走上限 5/min 的注册端点，
那会让同 IP 的其它注册用例撞限流）。
"""

from __future__ import annotations

import asyncio
import io
import json
import uuid
import zipfile
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.models.knowledge_card import CardType, KnowledgeCard
from app.models.learning_goal import LearningGoal
from app.models.note import Note, NoteRole, NoteStatus, SourceType
from app.models.qa_history import QASession, QATurn
from app.models.quiz_item import DifficultyLevel, QuestionType, QuizItem
from app.models.review_log import ReviewLog
from app.models.review_state import ITEM_TYPE_CARD, ReviewState, ReviewStateKind
from app.models.user import User
from app.services.auth_service import create_access_token

UTC = timezone.utc
NOW = datetime(2026, 11, 19, 8, 0, 0, tzinfo=UTC)

#: 期望出现在 ZIP 里的全部成员（8 个实体 + manifest）
EXPECTED_MEMBERS = {
    "notes.jsonl",
    "knowledge_cards.jsonl",
    "quiz_items.jsonl",
    "review_logs.jsonl",
    "review_states.jsonl",
    "learning_goals.jsonl",
    "qa_sessions.jsonl",
    "qa_turns.jsonl",
    "manifest.json",
}


def _client() -> TestClient:
    from app.main import app

    return TestClient(app, client=("198.51.100.41", 9341))


def _auth(user_id: str) -> dict:
    return {"Authorization": f"Bearer {create_access_token(user_id)}"}


def _seed_all(session_factory) -> tuple[str, str]:
    """给用户 A 种满 8 类实体，给用户 B 种 3 类（鉴权对照用）

    返回 (user_a_id, user_b_id)。
    """
    uid_a, uid_b = str(uuid.uuid4()), str(uuid.uuid4())
    note_a1, note_a2, note_b = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    card_a1, card_a2, card_b = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    session_id = str(uuid.uuid4())

    async def _seed():
        async with session_factory() as db:
            # ⚠️ 分层 flush：这些模型之间**没有 ORM relationship()**，
            # SQLAlchemy 的 unit-of-work 只按 mapper 依赖排序 —— 无关系即
            # 近乎字母序（knowledge_cards 先于 notes），而库开着 FK PRAGMA，
            # 混在一起 add_all 会让子表先插、撞 FOREIGN KEY（实测）。
            # 按外键依赖分层，每层 flush 落定后再进下一层，顺序由我们说了算。
            for uid in (uid_a, uid_b):
                db.add(
                    User(
                        id=uid,
                        email=f"{uid[:8]}@test.local",
                        username=f"u{uid[:8]}",
                        hashed_password="x",
                        is_active=True,
                    )
                )
            await db.flush()

            db.add_all(
                [
                    Note(
                        id=note_a1,
                        user_id=uid_a,
                        title="笔记A1",
                        source_type=SourceType.markdown,
                        status=NoteStatus.cleaned,
                        original_md_path="/u/a1.md",
                        note_role=NoteRole.personal_note,
                        metadata_={"k": "v"},
                    ),
                    Note(
                        id=note_a2,
                        user_id=uid_a,
                        title="回收站里的笔记A2",
                        source_type=SourceType.pdf,
                        status=NoteStatus.archived,
                        # 全量导出**含**回收站：数据是"全部数据"，不是"列表页看到的"
                        trashed_at=NOW,
                    ),
                    Note(
                        id=note_b,
                        user_id=uid_b,
                        title="别人的笔记",
                        source_type=SourceType.markdown,
                        status=NoteStatus.cleaned,
                    ),
                ]
            )
            await db.flush()

            db.add_all(
                [
                    KnowledgeCard(
                        id=card_a1,
                        user_id=uid_a,
                        note_id=note_a1,
                        card_type=CardType.concept,
                        title="浮充与均充",
                        content='{"q": "区别"}',
                        content_hash="h" * 64,
                        # 向量列有值：测试断言它**不出现在**导出里
                        embedding=b"\x00" * 8,
                        embedding_model="bge-m3",
                        embedding_dim=1024,
                        has_embedding=True,
                    ),
                    KnowledgeCard(
                        id=card_a2,
                        user_id=uid_a,
                        card_type=CardType.qa,
                        title="无向量的卡",
                        content='{"q": "为什么"}',
                    ),
                    KnowledgeCard(
                        id=card_b,
                        user_id=uid_b,
                        card_type=CardType.definition,
                        title="别人的卡",
                        content="{}",
                    ),
                ]
            )
            await db.flush()

            db.add(
                QuizItem(
                    id=str(uuid.uuid4()),
                    user_id=uid_a,
                    card_id=card_a1,
                    note_id=note_a1,
                    question_type=QuestionType.choice,
                    difficulty=DifficultyLevel.medium,
                    question="浮充与均充的区别？",
                    answer="是否均衡",
                    options='["a","b"]',
                )
            )
            await db.flush()

            db.add_all(
                [
                    ReviewLog(
                        id=str(uuid.uuid4()),
                        user_id=uid_a,
                        card_id=card_a1,
                        note_id=note_a1,
                        user_answer="a",
                        is_correct=True,
                        quality=4,
                        grading_method="choice",
                        rating=3,
                        predicted_retention=0.91,
                        item_type="quiz",
                        review_at=NOW,
                    ),
                    ReviewLog(
                        id=str(uuid.uuid4()),
                        user_id=uid_a,
                        card_id=card_a2,
                        user_answer="",
                        is_correct=False,
                        quality=1,
                        grading_method="self_rating",
                        self_rating=2,
                        rating=2,
                        predicted_retention=0.55,
                        item_type="card",
                        review_at=NOW,
                    ),
                    ReviewLog(
                        id=str(uuid.uuid4()),
                        user_id=uid_b,  # 别人的复习记录：A 的导出里必须没有
                        card_id=card_b,
                        user_answer="x",
                        is_correct=False,
                        quality=0,
                        review_at=NOW,
                    ),
                ]
            )
            await db.flush()

            db.add_all(
                [
                    ReviewState(
                        id=str(uuid.uuid4()),
                        user_id=uid_a,
                        item_type=ITEM_TYPE_CARD,
                        item_id=card_a1,
                        interval_days=6,
                        stability=8.5,
                        difficulty=5.2,
                        state=ReviewStateKind.review,
                        next_review_at=NOW,
                        last_reviewed_at=NOW,
                    ),
                    LearningGoal(
                        id=str(uuid.uuid4()),
                        user_id=uid_a,
                        name="本周掌握第三章",
                        type="weekly",
                        scope_notes=[note_a1],
                        scope_folders=[],
                        target_mastery=80.0,
                        status="active",
                    ),
                    QASession(
                        id=session_id,
                        user_id=uid_a,
                        surface="global",
                        title="变压器油温上限",
                        turn_count=2,
                        last_question="那寿命呢",
                    ),
                ]
            )
            await db.flush()

            db.add(
                QATurn(
                    id=str(uuid.uuid4()),
                    session_id=session_id,
                    user_id=uid_a,
                    question="顶层油温不得超过多少？",
                    answer="95℃",
                    status="ok",
                    provider="opencode",
                    model="gpt-test",
                    latency_ms=1200,
                )
            )
            await db.commit()

    asyncio.run(_seed())
    return uid_a, uid_b


def _unzip(content: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        assert zf.testzip() is None, "ZIP 中央目录或成员损坏"
        return {name: zf.read(name) for name in zf.namelist()}


def _jsonl(data: bytes) -> list[dict]:
    text = data.decode("utf-8")
    return [json.loads(line) for line in text.splitlines() if line]


class TestExportAllEndpoint:
    """`GET /api/settings/export-all`：内容完整性 / 鉴权 / 契约头"""

    def test_contains_all_entities_and_manifest(self, test_db):
        uid_a, _uid_b = _seed_all(test_db)
        client = _client()

        resp = client.get("/api/settings/export-all", headers=_auth(uid_a))
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"].startswith("application/zip")

        files = _unzip(resp.content)
        assert set(files) == EXPECTED_MEMBERS

        manifest = json.loads(files["manifest.json"])
        assert manifest["format"] == "engramnote-full-export"
        assert manifest["version"] == 1
        assert manifest["user_id"] == uid_a
        assert manifest["exported_at"]

        # ★ 行数齐全：manifest counts 与每个 JSONL 的实际行数互证
        for name in EXPECTED_MEMBERS - {"manifest.json"}:
            assert manifest["counts"][name.removesuffix(".jsonl")] == len(_jsonl(files[name])), (
                f"{name} 行数与 manifest 不符"
            )
        assert manifest["counts"]["notes"] == 2
        assert manifest["counts"]["knowledge_cards"] == 2
        assert manifest["counts"]["quiz_items"] == 1
        # 复习记录必须**全量**（最不可再生的学习资产）
        assert manifest["counts"]["review_logs"] == 2
        assert manifest["counts"]["review_states"] == 1
        assert manifest["counts"]["learning_goals"] == 1
        assert manifest["counts"]["qa_sessions"] == 1
        assert manifest["counts"]["qa_turns"] == 1

        # 字段名跟**数据库列**：metadata_ 在导出里叫 metadata
        notes = _jsonl(files["notes.jsonl"])
        assert all("metadata" in n and "metadata_" not in n for n in notes)
        # 回收站的笔记也在（"全部数据"不是"可见数据"）
        assert any(n["trashed_at"] for n in notes)

        # ★ 向量列不导出；溯源元数据保留
        cards = _jsonl(files["knowledge_cards.jsonl"])
        assert all("embedding" not in c for c in cards)
        assert all("has_embedding" in c and "embedding_model" in c for c in cards)

        # 复习记录的关键不可再生字段在
        logs = _jsonl(files["review_logs.jsonl"])
        assert all("predicted_retention" in log and "grading_method" in log for log in logs)

        # 时间戳是 ISO 字符串
        assert all(isinstance(n["created_at"], str) for n in notes)

    def test_other_users_data_absent(self, test_db):
        """鉴权边界：A 的导出里没有 B 的任何一行"""
        uid_a, uid_b = _seed_all(test_db)
        client = _client()

        resp = client.get("/api/settings/export-all", headers=_auth(uid_a))
        assert resp.status_code == 200, resp.text
        files = _unzip(resp.content)

        all_rows = "\n".join(files[name].decode("utf-8") for name in files if name.endswith(".jsonl"))
        assert uid_b not in all_rows

        # 反向再验一次：B 的导出里有 B 的笔记、没有 A 的
        resp_b = client.get("/api/settings/export-all", headers=_auth(uid_b))
        assert resp_b.status_code == 200, resp_b.text
        files_b = _unzip(resp_b.content)
        notes_b = _jsonl(files_b["notes.jsonl"])
        assert len(notes_b) == 1
        assert uid_a not in "\n".join(files_b[name].decode("utf-8") for name in files_b if name.endswith(".jsonl"))

    def test_requires_authentication(self, test_db):
        client = _client()
        resp = client.get("/api/settings/export-all")
        assert resp.status_code == 401

    def test_download_headers_follow_note_export_contract(self, test_db):
        """`Content-Disposition`：`.zip` 扩展名 + RFC 5987 双写（note-export.md 规则）"""
        uid_a, _ = _seed_all(test_db)
        client = _client()

        resp = client.get("/api/settings/export-all", headers=_auth(uid_a))
        assert resp.status_code == 200
        disposition = resp.headers["content-disposition"]
        assert "attachment" in disposition
        # 扩展名必须是 .zip —— 写错后缀浏览器照存，双击打不开且全程无报错
        assert "engramnote-full-export-" in disposition
        assert ".zip" in disposition
        assert "filename*=UTF-8''" in disposition
        assert int(resp.headers["content-length"]) == len(resp.content)

    def test_export_with_empty_account_still_produces_valid_zip(self, test_db):
        """新账号（零数据）也得到完整 ZIP：空文件 + count=0 是确凿的"确实没有\""""
        uid = str(uuid.uuid4())

        async def _seed():
            async with test_db() as db:
                db.add(
                    User(
                        id=uid,
                        email=f"{uid[:8]}@test.local",
                        username=f"u{uid[:8]}",
                        hashed_password="x",
                        is_active=True,
                    )
                )
                await db.commit()

        asyncio.run(_seed())
        client = _client()
        resp = client.get("/api/settings/export-all", headers=_auth(uid))
        assert resp.status_code == 200, resp.text
        files = _unzip(resp.content)
        assert set(files) == EXPECTED_MEMBERS
        manifest = json.loads(files["manifest.json"])
        assert manifest["counts"]["review_logs"] == 0
        assert files["review_logs.jsonl"] == b""
