"""僵尸扫描的"最旧 N 条"：`heartbeat_at` 同刻 ⇒ 顺序按插入序（rowid）

## 本轮修的是 `task_run_service.find_stale_tasks` / `reap_stale_tasks`（`:285/:334`）

两处都是 `ORDER BY heartbeat_at ASC NULLS FIRST LIMIT n`。`heartbeat_at` 由
应用侧 `_now()` 写，在本机 Windows 上粒度约 **15.6 ms**：同一批启动的几个
任务可以写出**逐字节相同**的心跳时刻，于是"最旧的 N 条"到底截到哪几条
没有保证 —— 表现得像"某个僵尸任务时而被收、时而漏"，重跑时"多扫一轮能扫到"。

## 为什么这条用例同时断言 **SQL 文本**（而不是只断言结果）

另有 12 处同类查询，实测在 SQLite **当前的**查询计划下并列时恰好按 rowid
升序输出（临时 B 树+索引扫描），所以"最旧在前"这个结果**改了没改都一样对**。
只有把"排序键里必须有 rowid"当作契约来断言，才不会出现"回归了但用例还是绿"。
（这不是审美：`ASC` 恰好与扫描顺序同向，而卡片/笔记那几处的 `DESC` 是反向的，
所以那边**行为**就能断红 —— 两边都测，才覆盖得到真实的失效形态。）
"""

import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from sqlalchemy import event, select
from sqlalchemy.engine import Engine

from app.models.task_run import TaskRun, TaskStatus
from app.models.user import User
from app.services import task_run_service

CONVERT_TASK = "app.tasks.convert_tasks.convert_document_task"

#: 三个任务共用的同一个心跳时刻
SAME_TICK_TS = datetime(2026, 11, 23, 9, 34, 31, 215844, tzinfo=timezone.utc)

#: 先插入的那个（id 故意最大）
OLD_ID = "zzz-run-first-inserted"
MID_ID = "mmm-run-second-inserted"
#: 最后插入的那个
NEW_ID = "aaa-run-last-inserted"


@contextmanager
def _capture_sql(fragment: str):
    """抓取真正发给数据库的 SELECT（`fragment` 用于筛选）

    监听 `Engine` **类**（不是某个实例）：被测代码走的是
    `app.tasks.common.get_sync_session()` 自己那份引擎，与 `test_db` 的引擎
    不是同一个实例；类级监听两边都能抓到（实测 aiosqlite 也一样经过它）。
    """
    seen: list[str] = []

    def _cb(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001 - SQLAlchemy 签名
        if fragment in statement:
            seen.append(statement)

    event.listen(Engine, "before_cursor_execute", _cb)
    try:
        yield seen
    finally:
        event.remove(Engine, "before_cursor_execute", _cb)


async def _three_stale_runs_same_heartbeat(session_factory) -> str:
    uid = str(uuid.uuid4())
    async with session_factory() as db:
        db.add(
            User(id=uid, email=f"{uid[:8]}@example.com", username=f"u{uid[:8]}", hashed_password="x", is_active=True)
        )
        await db.commit()

    async with session_factory() as db:
        # 插入序 = zzz → mmm → aaa；三行 heartbeat_at 完全相同（同刻度）
        for tid in (OLD_ID, MID_ID, NEW_ID):
            db.add(
                TaskRun(
                    task_id=tid,
                    task_name=CONVERT_TASK,
                    user_id=uid,
                    status=TaskStatus.running,
                    progress=0.1,
                    attempt=1,
                    max_attempts=3,
                    heartbeat_at=SAME_TICK_TS,
                    started_at=SAME_TICK_TS,
                    created_at=SAME_TICK_TS,
                    updated_at=SAME_TICK_TS,
                )
            )
        await db.commit()

    async with session_factory() as db:
        stamps = (await db.execute(select(TaskRun.heartbeat_at).where(TaskRun.user_id == uid))).scalars().all()
    assert len(stamps) == 3, f"夹具前提不成立：应当有 3 条任务记录，实际 {len(stamps)}"
    assert len(set(stamps)) == 1, f"夹具前提不成立：三条心跳应当同刻，实际 {stamps}"
    return uid


@pytest.mark.asyncio
class TestSameTickOldestFirst:
    async def test_oldest_n_is_by_insertion_order(self, test_db):
        """★ "最旧的 2 条"必须是最先插入的那两条"""
        await _three_stale_runs_same_heartbeat(test_db)

        runs = await task_run_service.find_stale_tasks(stale_after_seconds=900, limit=2)

        ids = [r.task_id for r in runs]
        assert len(ids) == 2, f"夹具前提不成立：limit=2 应当返回 2 条，实际 {ids}"
        assert ids == [OLD_ID, MID_ID], f"最旧的 2 条必须按插入序，实际 {ids}"

    async def test_order_key_contains_insert_order(self, test_db):
        """★ 契约断言：发给数据库的 ORDER BY 必须含 `rowid`

        为什么不能只断言结果：见模块 docstring —— `ASC` 与当前扫描顺序同向，
        去掉 tiebreak 结果**恰好**不变。真正被守住的是"顺序键必须是全序"。
        """
        await _three_stale_runs_same_heartbeat(test_db)

        with _capture_sql("FROM task_runs") as seen:
            await task_run_service.find_stale_tasks(stale_after_seconds=900, limit=2)

        assert seen, "没有抓到期僵尸扫描的 SELECT —— 夹具/接线有问题"
        scans = [sql for sql in seen if "ORDER BY" in sql]
        assert scans, f"僵尸扫描没有 ORDER BY？实际抓到：{seen}"
        order_clause = scans[-1].split("ORDER BY", 1)[1].strip()
        assert "rowid" in order_clause.lower(), (
            f"僵尸扫描的 ORDER BY 必须带插入序 rowid（同刻心跳时'最旧 N 条'才确定），实际是：{order_clause}"
        )

    async def test_reap_marks_the_oldest_two(self, test_db):
        """`reap_stale_tasks` 侧同一口径（`:334`）

        它内部按 limit=100 扫，三条都会被收；这里断言的是"扫描到了 3 条且
        收尾的是最先插入的那些" —— 顺序若退化成不可控，`task_ids` 的**前缀**
        就不再是插入序（limit 更大时才会截断，这一条守住接线没被动过）。
        """
        await _three_stale_runs_same_heartbeat(test_db)

        result = await task_run_service.reap_stale_tasks(stale_after_seconds=900)

        assert result["scanned"] == 3, f"三条僵尸都该被扫到，实际 {result}"
        assert result["task_ids"] == [OLD_ID, MID_ID, NEW_ID], f"收尾顺序必须按插入序，实际 {result['task_ids']}"
