"""
文档转换异步任务模块

本模块定义了 Celery 异步任务，负责将上传的文档转换为 Markdown 格式。
根据文件类型调用不同的转换引擎：
- PDF/图片/Office 文档 → 调用 mineru 子包进行文档解析
- 音视频 → 调用 asr 子包进行语音转写

主要职责：
- 定义 Celery 任务 convert_document_task
- 管理独立的数据库连接（Celery worker 运行在独立进程中）
- 执行文档转换核心逻辑（下载 → 转换 → 上传结果）
- 更新笔记状态和元数据
- 处理转换失败和重试

设计决策：
- Celery worker 运行在独立进程中，无法共享 FastAPI 的数据库连接，
  因此需要创建独立的数据库引擎和会话工厂
- 使用 `task_loop()` + `run_async()` 在同步的 Celery 任务中运行异步代码
  （一个任务一个事件循环，阶段 4.5，见 tasks/loop.py）
- 任务失败时自动重试（最多 2 次，间隔 60 秒）
- 重试次数用尽后标记笔记为 failed，记录错误信息
- 转换完成后将 Markdown 上传到对象存储，数据库中仅保存路径引用
"""

from typing import Optional

import asyncio
import os
import tempfile
import time
import logging
from pathlib import Path

from celery.exceptions import Retry
from sqlalchemy import select

from .celery_app import celery_app
from .celery_app import LONG_TASK_SOFT_TIME_LIMIT, LONG_TASK_TIME_LIMIT
from .common import (
    get_sync_session as _get_sync_session,
    get_note_status as _get_note_status,
    update_note_status as _update_note_status,
    # 任务追踪（阶段 1′ 1.7）：进度上报 + 生命周期包装
    begin_task_run as _begin_task_run,
    mark_task_succeeded as _mark_task_succeeded,
    mark_task_failed as _mark_task_failed,
    report_task_progress as _report_progress,
    clear_progress_cache as _clear_progress_cache,
    task_id_of as _task_id_of,
)
from .loop import run_async as _run_async, task_loop as _task_loop
from ..config import get_settings
from ..models.note import Note, NoteStatus, SourceType
from ..services import vault_path
from .dispatch import dispatch
from ..services.vault_meta import write_note_meta

settings = get_settings()
logger = logging.getLogger(__name__)


async def _record_clean_task_id(note_id: str, task_id: str) -> None:
    """
    记录清洗任务 ID 到笔记元数据

    转换成功后自动触发清洗任务时，将 Celery 任务 ID 写入笔记
    metadata_["clean_task_id"]，便于用户停止清洗时撤销任务。
    仅更新 metadata_，不修改笔记状态（_update_note_status 会无条件
    设置 status，不适合在此场景复用）。

    Args:
        note_id: 笔记 ID
        task_id: 清洗任务 ID
    """
    session_factory = _get_sync_session()
    async with session_factory() as session:
        result = await session.execute(select(Note).where(Note.id == note_id))
        note = result.scalars().first()
        if not note:
            return
        note.metadata_ = dict(note.metadata_ or {})
        note.metadata_["clean_task_id"] = task_id
        await session.commit()
        await session.refresh(note)
        # 元数据写穿镜像：同步更新 Vault output/meta/{base}.json
        write_note_meta(note)


async def _convert_document(
    note_id: str,
    file_path: str,
    source_type: str,
    backend: Optional[str] = None,
    task_id: Optional[str] = None,
):
    """
    执行文档转换的核心逻辑

    完整流程：
    1. 从对象存储下载原始文件到临时目录
    2. 根据文件类型选择转换引擎：
       a. 文档类（PDF/图片/Office）→ 调用 mineru 子包转换为 Markdown
       b. 音视频 → 调用 asr 子包完成转写、标点恢复和标题生成
    3. 将转换结果（Markdown）上传到对象存储
    4. 更新笔记状态和元数据

    Args:
        note_id: 笔记 ID
        file_path: 原始文件在对象存储中的路径
        source_type: 文件来源类型（pdf/image/docx/pptx/xlsx/audio/video）
        backend: 解析后端选择（可选）
        task_id: Celery 任务 ID，用于上报进度（可选；为空则不上报）
    """
    start_time = time.monotonic()
    logger.info("文档转换开始: note_id=%s, source_type=%s", note_id, source_type)
    await _report_progress(task_id, 0.05, "正在准备文件")

    # 检查笔记是否已被删除/移入回收站（2026-11 审计 01-B2，pipeline-mechanism-plan #40）：
    # 旧判据按字面文案「用户手动删除」匹配，而回收站实际写入的是
    # 「用户移入回收站」——判据从未命中，回收站笔记的链路照跑不误。
    # 现改看 trashed_at：回收站/已删笔记的任务入口一律短路。
    session_factory = _get_sync_session()
    async with session_factory() as session:
        note = await session.get(Note, note_id)
        if not note or note.trashed_at is not None:
            logger.info(f"笔记 {note_id} 已在回收站或已删除，跳过转换任务")
            return
    from ..services.storage_service import (
        download_file,
        upload_bytes,
        ensure_buckets_exist,
    )

    # 确保存储桶目录存在
    ensure_buckets_exist()

    # 1. 从 MinIO 下载原始文件到临时目录
    with tempfile.TemporaryDirectory(prefix="engram_convert_") as tmp_dir:
        # 保留原始文件扩展名，部分转换工具依赖扩展名判断文件类型
        ext = os.path.splitext(file_path)[1] if "." in file_path else ""
        local_file = os.path.join(tmp_dir, f"input{ext}")
        download_file(settings.minio_bucket_original, file_path, local_file)
        await _report_progress(task_id, 0.15, "正在解析文档")

        source_type_enum = SourceType(source_type)
        markdown_content = ""
        metadata = {}

        # 笔记的 vault 前缀与主干：**转换阶段就要算出来**，因为插图要按
        # `output/assets/{base}/images/…` 落盘（2026-11-09）。原先这两个值
        # 只在上传 markdown 时才计算，图就没有落脚点。
        _parts = file_path.split("/")
        vault_prefix = "/".join(_parts[:2])
        vault_base = os.path.splitext(_parts[-1])[0]
        # 转换产物目录：显式指定而不是让 convert() 自建临时目录 ——
        # 那样 `images/` 在 convert() 返回时已被删掉（MinerU 的图就丢在这里）
        convert_out_dir = os.path.join(tmp_dir, "converted")

        if source_type_enum in (SourceType.pdf, SourceType.image, SourceType.docx, SourceType.pptx, SourceType.xlsx):
            # 2a. 文档类 → 调用 mineru 子包转换
            try:
                from ..services.mineru.converter import convert

                # 2026-11 审计 01-M8：转换挪进线程 + 轮询进度回调。
                # ① 旧写法在事件循环上同步阻塞（convert 内部虽有自己的工作线程，
                #   但 join 发生在循环线程上）——云端轮询的几分钟里整个循环冻结，
                #   task_runs 心跳停更，900s 误杀窗口由此而来；
                # ② convert() 是纯 I/O（requests + 子进程 + join），线程化安全；
                # ③ 回调从工作线程经 call_soon_threadsafe 调度回任务循环上报。
                loop = asyncio.get_running_loop()

                def _convert_progress_cb(progress: float, stage_msg: str) -> None:
                    loop.call_soon_threadsafe(
                        lambda p=progress, s=stage_msg: asyncio.ensure_future(_report_progress(task_id, p, s))
                    )

                result = await asyncio.to_thread(
                    convert,
                    local_file,
                    backend=backend or settings.mineru_backend,
                    lang="ch",
                    formula_enable=True,
                    table_enable=True,
                    api_token=settings.mineru_api_token,
                    server_url=settings.mineru_server_url,
                    output_dir=convert_out_dir,
                    progress_cb=_convert_progress_cb,
                )

                if result.success:
                    markdown_content = result.markdown_content
                    metadata = result.metadata or {}
                    # 插图落盘（2026-11-09）：MinerU 的产物里 `images/*.jpg`
                    # 与 markdown 里的相对引用是一对；这里把图搬到
                    # `output/assets/{base}/images/`，相对引用保持原样，
                    # 由前端渲染时重写成同源的资产 URL（见 api/notes/assets.py）。
                    # 失败不阻断：转换本身已经成功，缺图只会显示 alt 文本。
                    try:
                        from ..services.note_assets import persist_converted_images

                        asset_count = persist_converted_images(Path(convert_out_dir), vault_prefix, vault_base)
                        if asset_count:
                            metadata = {**metadata, "asset_count": asset_count}
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("插图落盘失败（忽略继续）: note_id=%s, 错误: %s", note_id, exc)
                    # 转换成功，更新状态为 converted 并保存页数等元数据
                    await _update_note_status(
                        note_id,
                        NoteStatus.converted,
                        page_count=metadata.get("page_count"),
                        metadata_=metadata,
                    )
                else:
                    # mineru 返回失败结果
                    elapsed = time.monotonic() - start_time
                    logger.error(
                        "Mineru 转换失败: note_id=%s, source_type=%s, elapsed=%.1fs", note_id, source_type, elapsed
                    )
                    await _update_note_status(
                        note_id,
                        NoteStatus.failed,
                        error_message=f"Mineru 转换失败: {result.error}",
                    )
                    return
            except Exception:
                # mineru 调用异常（如模块未安装、文件损坏等）
                elapsed = time.monotonic() - start_time
                logger.error(
                    "Mineru 调用异常: note_id=%s, source_type=%s, elapsed=%.1fs",
                    note_id,
                    source_type,
                    elapsed,
                    exc_info=True,
                )
                await _update_note_status(
                    note_id,
                    NoteStatus.failed,
                    # 完整堆栈只进日志（上面的 exc_info）；error_message 不再持久化
                    # traceback——旧写法把本机路径与内部帧写库并经状态接口回显
                    # （2026-11 审计 03-V4，违背 upload.py 已确立的「异常文本不回客户端」原则）
                    error_message="MinerU 调用异常（详见服务端日志）",
                )
                return

        elif source_type_enum == SourceType.markdown:
            # 2c. Markdown 文件 → 无需转换，直接读取内容
            try:
                with open(local_file, "r", encoding="utf-8") as f:
                    markdown_content = f.read()
                await _update_note_status(
                    note_id,
                    NoteStatus.converted,
                )
            except Exception:
                elapsed = time.monotonic() - start_time
                logger.error("Markdown 读取失败: note_id=%s, elapsed=%.1fs", note_id, elapsed, exc_info=True)
                await _update_note_status(
                    note_id,
                    NoteStatus.failed,
                    error_message="Markdown 文件读取失败（详见服务端日志）",
                )
                return

        elif source_type_enum in (SourceType.audio, SourceType.video):
            # 2b. 音视频 → 调用 asr 子包转写
            try:
                from ..services.asr import convert as asr_convert

                # D5（2026-11-22）：`convert` 变成 async —— 它的标点恢复/标题生成
                # 两步改走 LLM 网关（记账/配额/缓存/归因/版本报表全拿到），
                # 而网关是异步的。这里本来就是 `async def`，所以只是加一个 await。
                result = await asr_convert(
                    local_file,
                    language=settings.asr_language or None,
                    use_cache=True,
                    enable_punctuation=settings.asr_enable_punctuation,
                    enable_title_generation=settings.asr_enable_title_generation,
                    cache_dir=settings.asr_cache_dir or None,
                )

                if result.success:
                    markdown_content = result.markdown_content
                    metadata = result.metadata or {}

                    # 将 ASR 生成的标题更新到笔记
                    if result.title and result.title != "未命名":
                        await _update_note_status(
                            note_id,
                            NoteStatus.converted,
                            title=result.title,
                            metadata_=metadata,
                        )
                    else:
                        await _update_note_status(
                            note_id,
                            NoteStatus.converted,
                            metadata_=metadata,
                        )
                else:
                    elapsed = time.monotonic() - start_time
                    logger.error(
                        "ASR 转写失败: note_id=%s, source_type=%s, elapsed=%.1fs", note_id, source_type, elapsed
                    )
                    await _update_note_status(
                        note_id,
                        NoteStatus.failed,
                        error_message=f"ASR 转写失败: {result.error}",
                    )
                    return
            except Exception:
                elapsed = time.monotonic() - start_time
                logger.error(
                    "ASR 转写异常: note_id=%s, source_type=%s, elapsed=%.1fs",
                    note_id,
                    source_type,
                    elapsed,
                    exc_info=True,
                )
                await _update_note_status(
                    note_id,
                    NoteStatus.failed,
                    error_message="ASR 转写异常（详见服务端日志）",
                )
                return

        # 3. 将 Markdown 存入 MinIO
        if markdown_content:
            # Vault 命名关联法则：{user_id}/{project_slug}/output/markdown/{base}.md
            # 与 source/{base}{ext} 同主干，仅扩展名不同
            parts = file_path.split("/")
            prefix = "/".join(parts[:2])
            base = os.path.splitext(parts[-1])[0]
            md_object_name = vault_path.markdown_object(prefix, base)
            upload_bytes(
                settings.minio_bucket_markdown,
                md_object_name,
                markdown_content.encode("utf-8"),
                content_type="text/markdown; charset=utf-8",
            )
            # 更新笔记的 Markdown 文件路径
            await _update_note_status(
                note_id,
                NoteStatus.converted,
                original_md_path=md_object_name,
            )

            # 转换成功后自动触发清洗任务
            try:
                from .clean_tasks import clean_document_task

                task = dispatch(clean_document_task, note_id)
                # 记录清洗任务 ID，便于用户停止清洗时撤销任务
                await _record_clean_task_id(note_id, task.id)
            except Exception:
                # 清洗任务触发失败不影响转换结果
                pass

    elapsed = time.monotonic() - start_time
    logger.info("文档转换完成: note_id=%s, source_type=%s, elapsed=%.1fs", note_id, source_type, elapsed)
    await _report_progress(task_id, 0.95, "转换完成")


@celery_app.task(
    bind=True,
    max_retries=2,
    default_retry_delay=60,
    # 长文件需要远超全局 1800s：大 PDF 转换可达数十分钟到两小时。
    time_limit=LONG_TASK_TIME_LIMIT,
    soft_time_limit=LONG_TASK_SOFT_TIME_LIMIT,
)
def convert_document_task(self, note_id: str, file_path: str, source_type: str, backend: Optional[str] = None):
    """
    Celery 任务：文档转换

    作为 Celery 异步任务执行，由 upload API 触发。

    阶段 4.5：整个任务体共用**一个**事件循环（见 `tasks/loop.py`）。

    任务配置：
    - bind=True：可访问 self（任务实例），用于重试
    - max_retries=2：最多重试 2 次
    - default_retry_delay=60：重试间隔 60 秒

    Args:
        self: Celery 任务实例（bind=True 时自动传入）
        note_id: 笔记 ID
        file_path: 原始文件在对象存储中的路径
        source_type: 文件来源类型
        backend: 解析后端选择（可选），如 "pipeline"（本地）或 "vlm-http-client"（云端），
                 为 None 时使用 config.py 中的 mineru_backend 默认值
    """
    task_id = _task_id_of(self)
    with _task_loop("convert_document"):
        if not _begin_task_run(self, note_id):
            return

        try:
            _run_async(_convert_document(note_id, file_path, source_type, backend, task_id=task_id))
            # 收尾口径（2026-11 审计 01-M3/06-M5）：内层失败只更新笔记状态后
            # return（异常不外抛），外层此前无条件标成功 → task_runs 恒报成功、
            # /ready 的失败数恒低估（MinerU 全挂的一天面板 failed=0）。
            # 现在按笔记真实终态分流；查状态失败时按成功收尾（与「追踪失败
            # 不阻断业务」的既有口径一致，宁可漏报也不误报失败）。
            try:
                final_status = _run_async(_get_note_status(note_id))
            except Exception:
                final_status = None
            if final_status == NoteStatus.failed:
                _mark_task_failed(self, "转换失败：笔记终态为 failed（详见笔记状态说明）")
            else:
                _mark_task_succeeded(self)
        except Exception as exc:
            logger.error("转换任务异常: note_id=%s, source_type=%s, error=%s", note_id, source_type, exc)
            # 转换失败，尝试重试
            try:
                self.retry(exc=exc)
            except Retry:
                # 正常重试调度：交给 Celery 框架，不标记失败。
                # 任务记录保持 running，由下一次执行（同一 task_id）递增 attempt；
                # 若 worker 在此期间崩溃，则由僵尸自愈兜底。
                raise
            except Exception:
                # Celery retry() 重试耗尽时会重新抛出原始异常
                # （而非 MaxRetriesExceededError），旧代码捕获不到导致笔记
                # 永久停留在 converting 状态。进入此分支即表示重试次数用尽，
                # 标记笔记为失败状态（见 docs/decisions.md#F-30）。
                _run_async(
                    _update_note_status(
                        note_id,
                        NoteStatus.failed,
                        error_message=f"转换任务重试失败: {str(exc)}",
                    )
                )
                _mark_task_failed(self, f"转换任务重试失败: {exc}")
        finally:
            _clear_progress_cache(task_id)
