"""设置接口的端到端契约：注册 → 读默认 → 改 → 读回 → 复习接口生效

这条用例把"设置页的 PATCH"与"复习接口的 daily_limit"接在一起，
证明联动不是只发生在 service 单测里。
"""

from types import SimpleNamespace

import os
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import settings as settings_api
from app.main import app


def _client() -> TestClient:
    # 固定客户端地址，避免注册限流按 IP 把同一测试进程的多次注册算到一起
    return TestClient(app, client=("198.51.100.23", 9231))


def _register(client: TestClient) -> dict[str, str]:
    response = client.post(
        "/api/auth/register",
        json={
            "email": "settings-e2e@example.com",
            "username": "settingse2e",
            "password": "TestPass123!",
        },
    )
    assert response.status_code == 201, response.text
    token = response.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_settings_patch_flows_into_review_stats(test_db):
    client = _client()
    headers = _register(client)

    snapshot = client.get("/api/settings", headers=headers)
    assert snapshot.status_code == 200, snapshot.text
    body = snapshot.json()
    assert body["study"]["daily_review_limit"] == 10
    assert body["study"]["desired_retention"] == 0.9
    assert body["reminders"]["email_hour"] == 9
    assert body["content"]["output_locale"] == "follow"
    assert body["content"]["card_max_new_per_run"] == 500
    assert body["account"]["email"] == "settings-e2e@example.com"

    usage = client.get("/api/settings/usage", headers=headers)
    assert usage.status_code == 200, usage.text
    assert usage.json()["storage"]["used_bytes"] == 0
    assert usage.json()["storage"]["quota_bytes"] >= 0

    patched = client.patch(
        "/api/settings",
        headers=headers,
        json={"study": {"daily_review_limit": 25}, "reminders": {"email_hour": 7}},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["study"]["daily_review_limit"] == 25
    assert patched.json()["reminders"]["email_hour"] == 7

    content_patch = client.patch(
        "/api/settings",
        headers=headers,
        json={
            "study": {"desired_retention": 0.95, "max_interval_days": 365},
            "content": {
                "output_locale": "en",
                "card_max_new_per_run": 50,
                "clean_simplify_formula": True,
                "clean_normalize_spacing": False,
                "clean_normalize_heading_levels": False,
            },
        },
    )
    assert content_patch.status_code == 200, content_patch.text
    content = content_patch.json()
    assert content["study"]["desired_retention"] == 0.95
    assert content["study"]["max_interval_days"] == 365
    assert content["content"]["output_locale"] == "en"
    assert content["content"]["card_max_new_per_run"] == 50
    assert content["content"]["clean_simplify_formula"] is True
    assert content["content"]["clean_normalize_spacing"] is False
    assert content["content"]["clean_normalize_heading_levels"] is False

    # 复习接口读的是同一份有效设置，不是模块常量
    stats = client.get("/api/review/stats", headers=headers)
    assert stats.status_code == 200, stats.text
    assert stats.json()["daily_limit"] == 25

    # 重新读取仍然存在（不是只在响应里改了一下）
    again = client.get("/api/settings", headers=headers)
    assert again.json()["study"]["daily_review_limit"] == 25


def test_settings_rejects_unknown_field_and_out_of_range(test_db):
    client = _client()
    headers = _register(client)

    unknown = client.patch(
        "/api/settings",
        headers=headers,
        json={"study": {"daily_limit": 20}},
    )
    assert unknown.status_code == 422

    out_of_range = client.patch(
        "/api/settings",
        headers=headers,
        json={"study": {"daily_review_limit": 4}},
    )
    assert out_of_range.status_code == 422


def test_email_configured_requires_password(test_db, monkeypatch):
    """只有 host/user、没有 SMTP 密码时不能宣称“可发信”

    真实发信在 notification_service 里才失败，并被吞成 logger.error；设置页
    若显示 email_configured=true，用户会以为邮件通道正常。
    """
    client = _client()
    headers = _register(client)
    fake = SimpleNamespace(
        email_reminder_enabled=True,
        smtp_host="smtp.example.com",
        smtp_user="mailer",
        smtp_password="",
        app_env="dev",
    )
    monkeypatch.setattr(settings_api, "get_settings", lambda: fake)

    without_password = client.get("/api/settings", headers=headers)
    assert without_password.status_code == 200, without_password.text
    assert without_password.json()["reminders"]["email_configured"] is False

    fake.smtp_password = "secret"
    with_password = client.get("/api/settings", headers=headers)
    assert with_password.status_code == 200, with_password.text
    assert with_password.json()["reminders"]["email_configured"] is True


def test_settings_and_email_toggle_commit_once(test_db, monkeypatch):
    """设置行与 users.email_reminder_enabled 必须同一次提交

    旧实现先提交设置，再提交邮件开关；第二次失败会留下“设置已改、开关没改”
    的半截状态。这里让第二次 commit 必炸：合并成一次事务后响应必须仍为 200，
    且两项都已生效。
    """
    client = TestClient(app, client=("198.51.100.24", 9232), raise_server_exceptions=False)
    headers = _register(client)

    original_commit = AsyncSession.commit
    calls = 0

    async def fail_second_commit(self):
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise RuntimeError("second commit should not happen")
        return await original_commit(self)

    monkeypatch.setattr(AsyncSession, "commit", fail_second_commit)

    patched = client.patch(
        "/api/settings",
        headers=headers,
        json={
            "study": {"daily_review_limit": 25},
            "reminders": {"email_enabled": False},
        },
    )
    assert patched.status_code == 200, patched.text
    # 1 = 设置/邮件开关的合并事务；2 = get_db 的收尾 commit（框架行为，
    # 不是业务第二次提交）。旧实现会在业务侧出现第 2 次 commit 并在这里炸。
    assert calls == 2
    assert patched.json()["study"]["daily_review_limit"] == 25
    assert patched.json()["reminders"]["email_enabled"] is False

    after = client.get("/api/settings", headers=headers)
    assert after.status_code == 200, after.text
    assert after.json()["study"]["daily_review_limit"] == 25
    assert after.json()["reminders"]["email_enabled"] is False


def test_env_defaults_are_clamped_to_api_ranges(test_db, monkeypatch):
    """部署环境写成越界值时，GET 不能被响应模型打成 500"""
    from app.services import user_settings_service

    client = _client()
    headers = _register(client)
    fake = SimpleNamespace(
        daily_review_limit=4,
        email_reminder_hour=24,
        fsrs_request_retention=0.5,
        fsrs_max_interval_days=90,
        card_max_new_per_run=20,
        clean_simplify_formula=False,
        clean_normalize_spacing=True,
        clean_normalize_heading_levels=True,
        email_reminder_enabled=False,
        smtp_host="",
        smtp_user="",
        smtp_password="",
        app_env="dev",
    )
    monkeypatch.setattr(settings_api, "get_settings", lambda: fake)
    monkeypatch.setattr(user_settings_service, "get_settings", lambda: fake)

    response = client.get("/api/settings", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["study"]["daily_review_limit"] == 5
    assert body["study"]["desired_retention"] == 0.70
    assert body["study"]["max_interval_days"] == 365
    assert body["reminders"]["email_hour"] == 23
    assert body["content"]["card_max_new_per_run"] == 50


# ---------------------------------------------------------------------------
# 备份状态 / 立即备份（2026-11-19，设置页「数据」组）
#
# 用户不走 /api/auth/register：注册端点限流 5/min 且全文件共用一个 IP
# （_client 固定 198.51.100.23），上面的用例已经用掉 5 次名额；
# 这里直接 ORM 建用户 + 签 token（与 test_note_export.py 同一手法）。
# ---------------------------------------------------------------------------


def _seed_direct_user(test_db) -> str:
    import asyncio
    import uuid as uuid_mod

    from app.models.user import User

    uid = str(uuid_mod.uuid4())

    async def _seed():
        async with test_db() as db:
            db.add(
                User(
                    id=uid,
                    email=f"{uid[:8]}@backup.test",
                    username=f"bu{uid[:8]}",
                    hashed_password="x",
                    is_active=True,
                )
            )
            await db.commit()

    asyncio.run(_seed())
    return uid


def _direct_auth(user_id: str) -> dict[str, str]:
    from app.services.auth_service import create_access_token

    return {"Authorization": f"Bearer {create_access_token(user_id)}"}


def _client_backup() -> TestClient:
    # 独立 IP：与本文件其它用例的注册/登录限流桶互不影响
    return TestClient(app, client=("198.51.100.25", 9233))


def _test_db_path() -> Path:
    return Path(os.environ["DATABASE_URL"].split("sqlite+aiosqlite:///")[-1])


def test_backup_status_reports_snapshots(test_db, tmp_path, monkeypatch):
    """状态行来自快照产物：份数 / 大小 / 最近成功时间 / 保留策略"""
    from datetime import datetime

    from app.services import backup_service

    uid = _seed_direct_user(test_db)
    monkeypatch.setattr(backup_service, "BACKUP_ROOT", tmp_path / "_backup")
    # 在（被 fixture 隔离的）测试库上建一份真快照 —— 与 Beat 跑的是同一函数
    backup_service.create_snapshot(_test_db_path(), label="daily", now=datetime(2026, 11, 18, 0, 30, 0))

    resp = _client_backup().get("/api/settings/backup-status", headers=_direct_auth(uid))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["snapshot_count"] == 1
    assert body["total_size_bytes"] > 0
    assert body["last_success_at"] == "2026-11-18T00:30:00"
    assert body["retention_keep"] >= 1
    assert str(tmp_path) in body["backup_dir"]


def test_backup_status_with_no_snapshots(test_db, tmp_path, monkeypatch):
    """从未备份过：份数 0 + last_success_at null（不是空串/假时间）"""
    from app.services import backup_service

    uid = _seed_direct_user(test_db)
    monkeypatch.setattr(backup_service, "BACKUP_ROOT", tmp_path / "_backup")

    resp = _client_backup().get("/api/settings/backup-status", headers=_direct_auth(uid))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["snapshot_count"] == 0
    assert body["total_size_bytes"] == 0
    assert body["last_success_at"] is None


def test_backup_now_queues_via_celery(test_db, monkeypatch):
    """broker 可达：202 + 任务句柄，不落任何快照"""
    monkeypatch.setattr(settings_api, "_dispatch_backup_task", lambda: "task-abc-123")
    monkeypatch.setattr(settings_api, "_BACKUP_NOW_LAST_TRIGGER", {})

    uid = _seed_direct_user(test_db)
    resp = _client_backup().post("/api/settings/backup-now", headers=_direct_auth(uid))
    assert resp.status_code == 202, resp.text
    assert resp.json() == {"mode": "queued", "task_id": "task-abc-123", "ok": None}


def test_backup_now_direct_fallback_creates_snapshot(test_db, tmp_path, monkeypatch):
    """broker 不可达：直连执行，真的产出一份快照"""
    from app.services import backup_service

    monkeypatch.setattr(settings_api, "_dispatch_backup_task", lambda: None)
    monkeypatch.setattr(settings_api, "_BACKUP_NOW_LAST_TRIGGER", {})
    # 直连路径读的是 DEFAULT_DB（真实库）—— 测试里必须指回被隔离的测试库
    monkeypatch.setattr(backup_service, "resolve_db_path", lambda explicit=None: _test_db_path())
    monkeypatch.setattr(backup_service, "BACKUP_ROOT", tmp_path / "_backup")

    uid = _seed_direct_user(test_db)
    resp = _client_backup().post("/api/settings/backup-now", headers=_direct_auth(uid))
    assert resp.status_code == 202, resp.text
    assert resp.json()["mode"] == "completed"
    assert resp.json()["ok"] is True

    snapshots = list((tmp_path / "_backup").glob("*/engramnote.db"))
    assert len(snapshots) == 1, "直连备份应产出一份快照"


def test_backup_now_cooldown_returns_429(test_db, monkeypatch):
    """温和上限：同一用户 60 秒内第二次触发 → 429"""
    monkeypatch.setattr(settings_api, "_dispatch_backup_task", lambda: "task-1")
    monkeypatch.setattr(settings_api, "_BACKUP_NOW_LAST_TRIGGER", {})

    uid = _seed_direct_user(test_db)
    client = _client_backup()
    first = client.post("/api/settings/backup-now", headers=_direct_auth(uid))
    assert first.status_code == 202

    second = client.post("/api/settings/backup-now", headers=_direct_auth(uid))
    assert second.status_code == 429
    assert second.json()["error_code"] == "BACKUP_RATE_LIMITED"


def test_backup_now_requires_authentication(test_db):
    resp = _client_backup().post("/api/settings/backup-now")
    assert resp.status_code == 401


def test_backup_status_requires_authentication(test_db):
    resp = _client_backup().get("/api/settings/backup-status")
    assert resp.status_code == 401
