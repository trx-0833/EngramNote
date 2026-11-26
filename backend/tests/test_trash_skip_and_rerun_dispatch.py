"""回收站中止链路 + 重跑投递兜底回归（2026-11 审计 01-B2）

历史事故（pipeline-mechanism-plan.md #40，2026-11 审计 01-B2 复核）：
1. 三个任务入口的删除判据按字面文案「用户手动删除」匹配，而回收站实际
   写入的是「用户移入回收站」（note_service.py trash_note）——判据从未
   命中，回收站笔记的转换/清洗/理解链路照跑不误，跑完还可能用终态
   覆盖删除标记。修复后入口一律看 `trashed_at`。
2. 重跑理解的 dispatch 是裸调用——broker 投递失败时旧产物已删、新任务
   没跑，笔记永远停在 learning。修复后投递失败落到 learning_failed
   （可重试）并如实返回 503。
"""

import asyncio
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models.note import Note, NoteStatus, SourceType
from app.models.user import User

TASKS_DIR = Path(__file__).resolve().parents[1] / "app" / "tasks"


# ---------------------------------------------------------------------------
# 1. 源码契约：四处入口判据全部改看 trashed_at（防回退成文案匹配）
# ---------------------------------------------------------------------------


class TestTrashPredicateContract:
    def test_no_literal_message_matching_left(self):
        """任务模块不允许再出现按「用户手动删除」文案匹配的判据"""
        for name in ("convert_tasks.py", "clean_tasks.py", "understand_tasks.py"):
            source = (TASKS_DIR / name).read_text(encoding="utf-8")
            assert 'error_message == "用户手动删除"' not in source, (
                f"{name} 仍有字面文案判据（2026-11 审计 01-B2 的病根）"
            )

    def test_all_entry_predicates_use_trashed_at(self):
        expect = {
            "convert_tasks.py": 1,
            "clean_tasks.py": 1,
            "understand_tasks.py": 2,
        }
        for name, count in expect.items():
            source = (TASKS_DIR / name).read_text(encoding="utf-8")
            hits = source.count("note.trashed_at is not None")
            assert hits == count, f"{name} 应有 {count} 处 trashed_at 判据，实际 {hits}"


# ---------------------------------------------------------------------------
# 2. 行为：回收站笔记在任务入口直接短路
# ---------------------------------------------------------------------------


class TestTrashSkipsPipeline:
    def test_convert_skips_trashed_note(self, test_db):
        """回收站笔记 → _convert_document 入口即返回，不碰存储也不改状态

        若判据回归（回到文案匹配），本用例会往下走到 download_file("fake")
        并抛异常——异常本身就是失败信号。
        """
        from app.tasks.convert_tasks import _convert_document

        uid = str(uuid.uuid4())
        nid = str(uuid.uuid4())

        async def _seed_user():
            async with test_db() as db:
                db.add(
                    User(
                        id=uid,
                        email=f"trashskip{uid[:8]}@example.com",
                        username=f"u{uid[:8]}",
                        hashed_password="x",
                        is_active=True,
                    )
                )
                await db.commit()

        async def _seed_note():
            async with test_db() as db:
                db.add(
                    Note(
                        id=nid,
                        user_id=uid,
                        title="t",
                        source_type=SourceType.pdf,
                        status=NoteStatus.converting,
                        trashed_at=datetime.now(timezone.utc),
                    )
                )
                await db.commit()

        asyncio.run(_seed_user())
        asyncio.run(_seed_note())
        asyncio.run(_convert_document(nid, "fake-bucket/fake.pdf", "pdf"))

        async def _load():
            async with test_db() as db:
                note = (await db.execute(select(Note).where(Note.id == nid))).scalars().first()
                return note.status

        assert asyncio.run(_load()) == NoteStatus.converting, "入口短路不应推进笔记状态"


# ---------------------------------------------------------------------------
# 3. 行为：重跑理解的投递兜底
# ---------------------------------------------------------------------------


class TestRerunDispatchFallback:
    def test_dispatch_failure_marks_retryable_and_reports_503(self, test_db, monkeypatch):
        """broker 投递失败 → 笔记落到 learning_failed（可重试）+ 接口如实 503"""
        from app.main import app

        client = TestClient(app)
        suffix = uuid.uuid4().hex[:8]
        resp = client.post(
            "/api/auth/register",
            json={
                "email": f"rerun+{suffix}@example.com",
                "username": f"rerun{suffix}",
                "password": "RerunPass123!",
            },
        )
        assert resp.status_code in (200, 201), resp.text
        token = resp.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        uid = client.get("/api/auth/me", headers=headers).json()["id"]

        nid = str(uuid.uuid4())

        async def _seed():
            async with test_db() as db:
                db.add(
                    Note(
                        id=nid,
                        user_id=uid,
                        title="t",
                        source_type=SourceType.pdf,
                        status=NoteStatus.cleaned,
                    )
                )
                await db.commit()

        asyncio.run(_seed())

        def _boom(*args, **kwargs):
            raise RuntimeError("broker unavailable (simulated)")

        monkeypatch.setattr("app.api.understanding.dispatch", _boom)

        resp = client.post(f"/api/understanding/{nid}/start", headers=headers)
        assert resp.status_code == 503, resp.text
        assert "投递失败" in resp.text, f"响应应如实说明投递失败: {resp.text}"

        async def _load():
            async with test_db() as db:
                note = (await db.execute(select(Note).where(Note.id == nid))).scalars().first()
                return note.status, note.error_message

        status_now, error_now = asyncio.run(_load())
        assert status_now == NoteStatus.learning_failed, "投递失败必须落到可重试失败态"
        assert error_now and "投递失败" in error_now
