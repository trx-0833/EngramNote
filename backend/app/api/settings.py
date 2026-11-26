"""用户设置接口（PC 设置页）

## 为什么是聚合端点

设置页一次要读语言、学习、提醒、账号与版本；如果让前端逐项调用，会出现
"打开页面打 5 个请求、其中一个失败整页半残"。这里用一个 `GET` 返回完整快照，
`PATCH` 只提交改动段，返回合并后的完整快照。

## 与旧端点的关系

`PUT /auth/locale` 与 `PUT /auth/reminder-settings` 继续保留（登录页/侧栏在用），
它们与这里的写路径指向同一批列。设置页走聚合端点，但不另起一套存储。

## 「数据」组的三条端点（2026-11-19）

- `GET /backup-status`：只读汇总，来自 `backup_service` 的既有快照产物；
- `POST /backup-now`：优先派发既有 Celery 备份任务，broker 不可达时直连执行；
- `GET /export-all`：全数据 ZIP（JSONL × 8 + manifest），流式返回。
"""

import asyncio
import os
import time
from datetime import datetime

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..core.app_error import BACKUP_FAILED, BACKUP_RATE_LIMITED, AppError
from ..database import get_db
from ..models.note import Note
from ..models.user import User
from ..schemas.settings import (
    AboutSettings,
    AccountSettings,
    BackupNowResponse,
    BackupStatusResponse,
    ContentSettings,
    ReminderSettings,
    SettingsPatch,
    SettingsResponse,
    SettingsUsageResponse,
    StorageUsage,
    StudySettings,
)
from ..services import backup_service, full_export_service, user_settings_service
from ..services.note_export import build_content_disposition
from ..version import __version__
from .auth import get_current_user_dependency

router = APIRouter()

#: `POST /backup-now` 的温和冷却（秒）。
#:
#: ⚠️ `app/middleware/**` 与 `app/core/error_messages.py` 由总控并行持有，
#: 本轮不直接改限流规则表 / 错误码表；这里先在端点内做按用户的冷却，
#: 建议的中间件规则（`("^/api/settings/backup-now$", 3, "task")`）与
#: 建议的错误码登记写进了实现报告，由总控落。两层并存无害：
#: 中间件按分钟窗口计数，这里是"同一用户触发后 60 秒内不再受理"。
BACKUP_NOW_COOLDOWN_SECONDS = 60

#: user_id -> 上次触发 `backup-now` 的 monotonic 时刻。
#: 进程内字典与 `middleware/rate_limit.py` 的进程内滑动窗口同一形态
#:（单进程部署是既定前提，见该文件的模块 docstring）。
_BACKUP_NOW_LAST_TRIGGER: dict[str, float] = {}


def _dispatch_backup_task() -> str | None:
    """把备份派发给 Celery worker，返回任务句柄；broker 不可达时返回 None

    独立成模块级函数是为了可测：测试里 monkeypatch 它即可决定走"入队"还是
    "直连"分支，不必依赖本机是否恰好跑着 broker。

    `retry=False`：broker 不在时**立刻**失败，让请求走直连回退 ——
    默认的重试策略会先连上几秒，用户点「立即备份」却等一次网络超时。
    """
    try:
        from ..tasks.celery_app import celery_app

        # 既有任务（`tasks/maintenance_tasks.backup_database`）签名无参，
        # 沿用它而不是新造一个 worker 任务；手动备份因此共享 `daily` 标签。
        result = celery_app.send_task(
            "app.tasks.maintenance_tasks.backup_database",
            retry=False,
        )
        return str(result.id)
    except Exception:  # noqa: BLE001 - broker 不可达属于预期分支，不是错误
        return None


def _email_configured() -> bool:
    """部署侧是否具备发信能力（全局开关 + SMTP 认证信息齐全）

    只查 host/user 不够：password 为空时 notification_service 会在真正发信时
    失败，而用户侧看不到任何提示。这里必须与它使用同一组认证字段。
    """
    settings = get_settings()
    return bool(
        settings.email_reminder_enabled and settings.smtp_host and settings.smtp_user and settings.smtp_password
    )


async def _build_response(db: AsyncSession, user: User) -> SettingsResponse:
    values = await user_settings_service.get_effective_settings(db, user.id)
    settings = get_settings()
    return SettingsResponse(
        locale=user.locale,
        study=StudySettings(
            daily_review_limit=values["daily_review_limit"],
            desired_retention=values["desired_retention"],
            max_interval_days=values["max_interval_days"],
        ),
        reminders=ReminderSettings(
            email_enabled=bool(user.email_reminder_enabled),
            email_hour=values["email_hour"],
            email_configured=_email_configured(),
        ),
        content=ContentSettings(
            output_locale=values["output_locale"],
            card_max_new_per_run=values["card_max_new_per_run"],
            clean_simplify_formula=values["clean_simplify_formula"],
            clean_normalize_spacing=values["clean_normalize_spacing"],
            clean_normalize_heading_levels=values["clean_normalize_heading_levels"],
        ),
        account=AccountSettings(email=user.email, username=user.username),
        about=AboutSettings(
            app_version=__version__,
            app_env=settings.app_env,
        ),
    )


@router.get("", response_model=SettingsResponse)
async def get_settings_snapshot(
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """读取当前用户的完整设置快照（不写库）"""
    return await _build_response(db, current_user)


@router.patch("", response_model=SettingsResponse)
async def patch_settings(
    req: SettingsPatch,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """部分更新设置；只提交显式给出的字段

    - `study.daily_review_limit` / `desired_retention` / `max_interval_days`
    - `reminders.email_enabled` 写入 `users.email_reminder_enabled`
    - `reminders.email_hour`
    - `content.*`（输出语言、卡片上限、三条清洗开关）
    """
    study = req.study
    reminders = req.reminders
    content = req.content

    setting_values = {
        "daily_review_limit": study.daily_review_limit if study else None,
        "desired_retention": study.desired_retention if study else None,
        "max_interval_days": study.max_interval_days if study else None,
        "email_hour": reminders.email_hour if reminders else None,
        "output_locale": content.output_locale if content else None,
        "card_max_new_per_run": (content.card_max_new_per_run if content else None),
        "clean_simplify_formula": (content.clean_simplify_formula if content else None),
        "clean_normalize_spacing": (content.clean_normalize_spacing if content else None),
        "clean_normalize_heading_levels": (content.clean_normalize_heading_levels if content else None),
    }
    if reminders and reminders.email_enabled is not None:
        # 先只改 ORM 属性，不在这里 commit：设置行与邮件开关必须落在同一次
        # 事务里，否则第二次 commit 失败会留下“设置已改、开关没改”的半截状态。
        current_user.email_reminder_enabled = bool(reminders.email_enabled)

    if any(value is not None for value in setting_values.values()):
        await user_settings_service.update_effective_settings(
            db,
            current_user.id,
            **setting_values,
        )
        # update_effective_settings 已提交同一 session（含上面的 users 字段）
        await db.refresh(current_user)
    elif reminders and reminders.email_enabled is not None:
        # 只有邮件开关时仍要单独提交一次；这是本请求唯一的事务。
        await db.commit()
        await db.refresh(current_user)

    return await _build_response(db, current_user)


@router.get("/usage", response_model=SettingsUsageResponse)
async def get_settings_usage(
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """存储用量（与上传前的配额校验同一口径：`SUM(Note.file_size)`）"""
    settings = get_settings()
    used = await db.execute(select(func.coalesce(func.sum(Note.file_size), 0)).where(Note.user_id == current_user.id))
    used_bytes = int(used.scalar_one() or 0)
    quota_bytes = max(0, int(settings.max_storage_per_user_mb)) * 1024 * 1024
    return SettingsUsageResponse(storage=StorageUsage(used_bytes=used_bytes, quota_bytes=quota_bytes))


@router.get("/backup-status", response_model=BackupStatusResponse)
async def get_backup_status(
    current_user: User = Depends(get_current_user_dependency),
):
    """备份状态行（只读）

    状态全部来自 `backup_service` 的既有产物（快照目录 + `_verify.json`），
    不发明新存储。`status_summary` 里会做 `integrity_check` 与行数统计
    （对没有校验记录的旧快照现场补验），是同步的磁盘/SQLite 活，
    放进线程执行，不阻塞事件循环。
    """
    summary = await asyncio.to_thread(backup_service.status_summary)
    return BackupStatusResponse(**summary)


@router.post("/backup-now", response_model=BackupNowResponse, status_code=202)
async def backup_now(
    current_user: User = Depends(get_current_user_dependency),
):
    """触发一次备份（202：已触发，不代表已完成）

    两条路径：

    1. **优先 Celery**：`_dispatch_backup_task()` 派发既有的
       `app.tasks.maintenance_tasks.backup_database`（Beat 每日 00:30 跑的
       就是它），请求立即返回 `mode="queued"` + 任务句柄；
    2. **broker 不可达时直连执行**：`run_scheduled_backup` 本来就是为
       "没有请求上下文的 Beat"设计的同步函数，放进线程里跑一次即可。
       它刻意不抛异常（返回 `ok=False` + error 字段），所以这里把
       失败翻译成显式的 500 —— 用户点的是「立即备份」，静默失败
       会让设置页的状态行永远不更新，比报错更糟。

    冷却：同一用户 60 秒内只受理一次（`BACKUP_NOW_COOLDOWN_SECONDS`）。
    备份是磁盘 I/O + `VACUUM INTO`，连点只会排队浪费写带宽。
    """
    now = time.monotonic()
    last = _BACKUP_NOW_LAST_TRIGGER.get(current_user.id, 0.0)
    if now - last < BACKUP_NOW_COOLDOWN_SECONDS:
        raise AppError(
            BACKUP_RATE_LIMITED,
            "备份请求过于频繁，请稍后再试",
            429,
        )
    _BACKUP_NOW_LAST_TRIGGER[current_user.id] = now

    task_id = _dispatch_backup_task()
    if task_id is not None:
        return BackupNowResponse(mode="queued", task_id=task_id)

    # 直连回退：不写库（备份对象是 SQLite 文件本身），同步函数放线程执行。
    result = await asyncio.to_thread(backup_service.run_scheduled_backup, "manual")
    if not result.get("ok"):
        raise AppError(
            BACKUP_FAILED,
            "立即备份未成功完成，请查看后端日志",
            500,
        )
    return BackupNowResponse(mode="completed", ok=True)


@router.get("/export-all", response_class=StreamingResponse)
async def export_all_data(
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """导出当前用户的**全部**数据为 ZIP（JSONL × 8 + manifest.json）

    与 `GET /notes/export` 的分工：那边是**笔记正文**（给人读的 Markdown），
    这边是**全部数据资产**（给搬走/离线分析的 JSONL，字段名跟数据库列，
    向量列除外；复习记录全量）。内容与理由见
    `services/full_export_service.py` 的模块 docstring。

    文件名遵循 `docs/note-export.md` 的规则：`engramnote-full-export-<时间戳>`
    走 `build_content_disposition`（sanitize 由它内部统一处理，扩展名 `.zip`
    由本端点给出）。

    ⚠️ `Content-Disposition` 不在 OpenAPI 契约里 —— 与单篇/批量笔记导出
    同一性质（HTTP 头是 latin-1，中文走 RFC 5987 双写），前端运行时从头里
    解析，见 `frontend/src/api/client.ts` 的 `downloadRequest`。
    """
    spool, _manifest = await full_export_service.build_full_export_archive(db, current_user.id)
    size = spool.seek(0, os.SEEK_END)
    spool.seek(0)
    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    stem = f"engramnote-full-export-{stamp}"

    def _chunks():
        """按 256KB 分块流出（与批量笔记导出同一模式）"""
        try:
            while True:
                chunk = spool.read(256 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            # 客户端中断下载时生成器被 close()，这里必须仍然执行 ——
            # 否则临时文件会泄漏到进程退出（Windows 上还删不掉）。
            spool.close()

    return StreamingResponse(
        _chunks(),
        media_type="application/zip",
        headers={
            "Content-Disposition": build_content_disposition(stem, ".zip"),
            "Content-Length": str(size),
        },
    )
