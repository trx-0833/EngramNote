"""扫描导入安全闸门回归（2026-11 审计 03-V1）

历史事故：`POST /api/projects/{id}/scan` 是第三条上传入口，但 2f2a887 的
统一闸门只覆盖了两条 HTTP 入口（upload.py 的 _do_upload 汇合点）——手动
投放到 {user_id}/inbox/source/ 的压缩炸弹/超页 PDF 可直接入队占死 solo
worker，且不受配额与笔记数上限约束。

修复后 scan_project_source 逐文件过同一套闸门（archive/PDF 页数 → 配额 →
笔记数），本文件补上第三入口的参数化覆盖（test_upload_gate_unified.py
只覆盖前两条 HTTP 入口）。
"""

import asyncio
import io
import uuid
import zipfile

from sqlalchemy import select

from app.config import get_settings
from app.models.note import Note
from app.models.project import Project
from app.models.user import User
from app.services import project_service, storage_service


def _seed_user_and_project(test_db) -> tuple:
    """建用户与项目（分开提交，避免 flush 顺序撞 notes.user_id 外键）"""
    uid = str(uuid.uuid4())
    pid = str(uuid.uuid4())

    async def _seed():
        async with test_db() as db:
            db.add(
                User(
                    id=uid,
                    email=f"scan{uid[:8]}@example.com",
                    username=f"u{uid[:8]}",
                    hashed_password="x",
                    is_active=True,
                )
            )
            await db.commit()
        async with test_db() as db:
            db.add(Project(id=pid, user_id=uid, name="p"))
            await db.commit()

    asyncio.run(_seed())
    return uid, pid


def _write_source_file(user_id: str, name: str, data: bytes) -> None:
    """把文件放进该用户的 inbox/source/（conftest 已把 Vault 重定向到临时目录）"""
    root = storage_service._get_storage_root()
    target_dir = root / user_id / "inbox" / "source"
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / name).write_bytes(data)


def _run_scan(test_db, uid: str, pid: str) -> dict:
    async def _scan():
        async with test_db() as db:
            project = (await db.execute(select(Project).where(Project.id == pid))).scalars().first()
            return await project_service.scan_project_source(db, project, uid)

    return asyncio.run(_scan())


class TestScanImportGate:
    def test_scan_rejects_archive_bomb_and_imports_clean_file(self, test_db, monkeypatch):
        """压缩炸弹（docx 容器、压缩比 >100:1）被拒且不入队；正常文件照常导入"""
        uid, pid = _seed_user_and_project(test_db)

        # 2MB 全零条目 → deflate 后约 2KB，压缩比 ~1000:1，远超默认上限 100:1
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("bomb.bin", b"\x00" * (2 * 1024 * 1024))
        _write_source_file(uid, "bomb.docx", buf.getvalue())
        _write_source_file(uid, "normal.md", b"# hello\n" * 10)

        calls = []
        monkeypatch.setattr(project_service, "dispatch", lambda task, *a, **k: calls.append(a))

        result = _run_scan(test_db, uid, pid)

        assert result["imported"] == 1, result
        assert result["rejected"] == 1, result
        reasons = {r["path"]: r["reason"] for r in result["rejected_details"]}
        assert "bomb.docx" in reasons, reasons
        assert "压缩比" in reasons["bomb.docx"], reasons["bomb.docx"]
        assert len(calls) == 1, "被拒文件绝不能派发转换任务"

    def test_scan_rejects_beyond_note_count(self, test_db, monkeypatch):
        """笔记数上限：上限 1 时，第一个文件导入、第二个被拒"""
        settings = get_settings()
        monkeypatch.setattr(settings, "max_notes_per_user", 1, raising=False)

        uid, pid = _seed_user_and_project(test_db)
        _write_source_file(uid, "a.md", b"# a\n")
        _write_source_file(uid, "b.md", b"# b\n")

        calls = []
        monkeypatch.setattr(project_service, "dispatch", lambda task, *a, **k: calls.append(a))

        result = _run_scan(test_db, uid, pid)

        assert result["imported"] == 1, result
        assert result["rejected"] == 1, result
        note_limit_rejects = [r for r in result["rejected_details"] if "笔记数量" in r["reason"]]
        assert note_limit_rejects, result["rejected_details"]
        assert len(calls) == 1

    def test_scan_rejects_over_quota(self, test_db, monkeypatch):
        """存储配额：1MB 配额下 2MB 文件被拒且不建笔记"""
        settings = get_settings()
        monkeypatch.setattr(settings, "max_storage_per_user_mb", 1, raising=False)

        uid, pid = _seed_user_and_project(test_db)
        _write_source_file(uid, "big.md", b"x" * (2 * 1024 * 1024))

        calls = []
        monkeypatch.setattr(project_service, "dispatch", lambda task, *a, **k: calls.append(a))

        result = _run_scan(test_db, uid, pid)

        assert result["imported"] == 0, result
        assert result["rejected"] == 1, result
        assert "配额" in result["rejected_details"][0]["reason"], result["rejected_details"]
        assert calls == [], "被拒文件绝不能派发转换任务"

        async def _note_count() -> int:
            async with test_db() as db:
                rows = (await db.execute(select(Note).where(Note.user_id == uid))).scalars().all()
                return len(rows)

        assert asyncio.run(_note_count()) == 0, "配额被拒的文件不应创建笔记行"
