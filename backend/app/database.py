"""
数据库连接模块

本模块负责创建和管理 SQLAlchemy 异步数据库引擎与会话工厂，
为整个应用提供统一的数据库访问基础设施。

主要职责：
- 根据配置创建异步数据库引擎（支持 SQLite 和 PostgreSQL）
- 提供异步会话工厂 async_session
- 定义 ORM 声明基类 Base
- 提供 FastAPI 依赖注入函数 get_db()，用于在请求中获取数据库会话
- 提供 init_db() 函数，用于在应用启动时自动创建所有数据表

设计决策：
- 使用 aiosqlite 驱动支持 SQLite 异步操作
- SQLite 不支持连接池配置（pool_size/max_overflow），需条件判断
- SQLite 需要设置 check_same_thread=False 以支持多线程异步访问
- expire_on_commit=False 避免提交后属性过期，简化异步代码编写
- 开发模式使用 init_db() 自动建表，生产环境应使用 Alembic 迁移
"""

from functools import lru_cache

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

import logging

from .config import get_settings

# 获取全局配置
settings = get_settings()
logger = logging.getLogger(__name__)

# 提示当前模式
if settings.is_dev:
    logger.warning("当前处于开发环境（APP_ENV=dev）")
if settings.log_sql:
    # 阶段 4.10：SQL 日志单独开关 —— 它包含 bcrypt 哈希与卡片/题目正文，
    # 因此打开时明确告警，而不是静默当作"开发环境的正常现象"。
    logger.warning("已开启 SQL 日志（LOG_SQL=true）：日志会包含业务数据明文，请勿用于生产")

# 注意：这里**不缓存** database_url / _is_sqlite 到模块级常量。
#
# 原实现是 `database_url = settings.get_database_url()`（import 时求值一次），
# 而 `get_engine()` 读的是这个冻结字符串。后果是：**运行期改配置无效** ——
# 即使清空 `get_settings` / `get_engine` 的 lru_cache，重建出的引擎仍然指向
# import 时那一个路径。测试隔离因此完全失效（详见 tests/test_db_isolation.py
# 与 docs/overhaul-plan.md §2.5 E-6）：临时库建了表，但所有 API 请求读写的
# 都是真实生产库。
#
# 现在改为在使用处即时求值（`_db_url()` / `_sqlite()`），语义与
# `_rebuild_dangling_tables` 中既有的做法一致（那里早已显式用
# settings.get_database_url() 以适配测试重建 settings 的场景）。


def _db_url() -> str:
    """即时解析数据库连接 URL（尊重运行期配置变更与缓存清理）"""
    return settings.get_database_url()


def _sqlite() -> bool:
    """即时判断是否为 SQLite 方言"""
    return _db_url().startswith("sqlite")


@lru_cache
def get_engine():
    """
    懒加载创建异步数据库引擎

    仅首次调用时构建引擎并注册 SQLite 连接级 PRAGMA；模块 import 时
    不会创建引擎，也不会触碰数据库目录。lru_cache 即 once-guard：
    同一进程内引擎只构建一次，PRAGMA 只注册一次。

    配置热切换：调用方在改变数据库配置后需 `get_engine.cache_clear()`
    （测试的 test_db fixture 即如此），本函数会在下次调用时按新配置重建。
    """
    is_sqlite = _sqlite()

    # SQLite 需要特殊配置：允许跨线程访问（默认 SQLite 只允许创建它的线程访问）
    connect_args = {}
    if is_sqlite:
        connect_args = {"check_same_thread": False}

    # 引擎配置参数
    engine_kwargs = {
        # 阶段 4.10：SQL echo 由**独立开关** `log_sql` 决定，
        # 不再跟随 app_env/debug（理由见 config.py 里 log_sql 的说明）
        "echo": settings.log_sql,
        "connect_args": connect_args,
    }
    # SQLite 不支持 pool_size / max_overflow 参数，仅 PostgreSQL 需要
    if not is_sqlite:
        engine_kwargs["pool_size"] = 5  # 连接池保持的连接数
        engine_kwargs["max_overflow"] = 10  # 超出 pool_size 后允许的最大额外连接数

    engine = create_async_engine(_db_url(), **engine_kwargs)
    if is_sqlite:
        register_sqlite_pragmas(engine)
    return engine


@lru_cache
def get_session_factory():
    """
    懒加载创建异步会话工厂

    仅首次调用时构建，绑定 get_engine() 返回的单例引擎。
    expire_on_commit=False: 提交后不自动过期对象属性，避免在异步上下文中出现懒加载问题。

    Returns:
        async_sessionmaker: 异步会话工厂（单例）
    """
    return async_sessionmaker(
        get_engine(),
        class_=AsyncSession,
        expire_on_commit=False,
    )


# ---- SQLite 连接级 PRAGMA：逐连接开启外键、WAL 与 busy_timeout（见 docs/decisions.md#F-07） ----
# SQLite 默认不启用外键约束（PRAGMA foreign_keys 默认 OFF），导致模型上
# ON DELETE CASCADE 全部失效、删除笔记/卡片遗留孤儿数据。foreign_keys 与
# busy_timeout 均为连接级设置，须在每个新连接建立时执行（不能在事务内切换）。
def _set_sqlite_pragma(dbapi_connection, connection_record):
    """每个 SQLite 新连接建立时启用外键、WAL 日志模式与写锁超时"""
    try:
        cursor = dbapi_connection.cursor()
        # 启用外键约束，让 ON DELETE CASCADE 真正生效
        cursor.execute("PRAGMA foreign_keys=ON")
        # WAL 日志模式：默认的 DELETE 模式下写事务会阻塞全部读事务，
        # 而本项目是「API + Celery worker + Celery beat」三进程共享同一个
        # SQLite 文件（见 docker-compose.yml），并发写必然触发
        # 'database is locked'。WAL 允许读写并发，是消除该问题的前提。
        # journal_mode 是**数据库文件级**的持久设置（不是连接级），写入一次即
        # 对后续所有连接生效；此处放在 connect 钩子里是为了兼容首次建库的连接。
        cursor.execute("PRAGMA journal_mode=WAL")
        # 写锁等待 30 秒：LLM 相关写事务可跨越外部 API 调用（config.llm_timeout_seconds
        # 默认 600s），5 秒过短会直接抛 'database is locked'。
        cursor.execute("PRAGMA busy_timeout=30000")
        # NORMAL 同步级别：WAL 下仍保证崩溃一致性，但避免每次提交都 fsync，
        # 显著降低长任务链路的写延迟。
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()
    except Exception:
        # 非 SQLite 方言或驱动不支持时忽略
        pass


def register_sqlite_pragmas(target_engine) -> None:
    """为引擎注册 SQLite 连接级 PRAGMA（供主引擎与测试复用）"""
    from sqlalchemy import event

    event.listen(target_engine.sync_engine, "connect", _set_sqlite_pragma)


class _LazyProxy:
    """延迟解析代理：import 时不触发底层对象创建，属性访问/调用时才解析"""

    def __init__(self, resolver):
        self._resolver = resolver

    def __getattr__(self, name):
        return getattr(self._resolver(), name)

    def __call__(self, *args, **kwargs):
        return self._resolver()(*args, **kwargs)


# 模块级 engine / async_session 保持 import 兼容：任何 `from ..database import
# engine / async_session` 的调用点在首次真正使用时才经代理解析为懒加载单例。
engine = _LazyProxy(get_engine)
async_session = _LazyProxy(get_session_factory)


class Base(DeclarativeBase):
    """
    ORM 声明基类

    所有模型类均继承自此类，SQLAlchemy 通过它来跟踪所有模型与数据表的映射关系。
    Base.metadata 包含了所有模型的元信息，用于创建数据表等操作。
    """

    pass


async def get_db():
    """
    FastAPI 依赖注入：获取数据库会话

    会话作用域是**整个请求**（FastAPI 的 yield 依赖在响应结束后才收尾），
    请求结束后自动清理。

    ## 事务边界（阶段 1′ 第 2 项）

    SQLAlchemy 是 **autobegin** 语义：session 上第一次执行语句就会开启事务，
    直到 `commit()` / `rollback()` / `close()`。因此本函数刻意显式
    `commit()` 与 `rollback()`，而不是依赖 `close()` 的隐式回滚：

    - 路由自行 commit 后，本函数再 commit 一次是**空操作**（没有活动事务），
      不改变语义；
    - 路由**忘了** commit 时，本函数补一次提交，避免"HTTP 200 但数据没落库"
      这种最难排查的静默失败；
    - 路由抛异常时显式回滚，语义清晰，且不依赖驱动实现细节。

    ## 已知限制：流式响应期间的会话存活

    用 `StreamingResponse`（SSE）的端点在**整个流式输出期间**持有这个
    session，因为依赖的收尾发生在响应体发送完毕之后。若该端点在此前
    发生过写操作且未提交，写锁会被持有数十秒。

    实测（`scripts/_audit_long_tx.py` 的 AST 审计）当前代码库**没有**
    "写后 commit 前夹慢操作"的位置，因此暂不引入更复杂的会话管理；
    但**新增流式端点时必须遵守**：在 `yield` 第一个事件之前完成所有写操作
    并 `await db.commit()`。

    Yields:
        AsyncSession: 异步数据库会话实例
    """
    session_factory = get_session_factory()
    async with session_factory() as session:
        # 路由抛出的异常在此被记录，用于 `finally` 中区分"正常收尾"与"异常收尾"
        route_failed = False
        try:
            yield session
        except Exception:
            route_failed = True
            # 显式回滚（不依赖 close() 的隐式行为）
            try:
                if session.in_transaction():
                    await session.rollback()
            except Exception:  # pragma: no cover - 回滚失败时不再掩盖原异常
                logger.warning("请求异常后的回滚失败", exc_info=True)
            raise
        finally:
            # 兜底提交：覆盖"路由忘了 commit"的情况（HTTP 200 但数据没落库
            # 是最难排查的一类静默失败）。无活动事务时是空操作。
            #
            # 三点必须注意：
            # 1. 放在 `finally` 而不是 `try` 之后 —— 生成器被 `aclose()` 收尾时
            #    触发的是 `GeneratorExit`，它继承自 **BaseException**，
            #    不会被 `except Exception` 捕获，因此 `try` 之后的代码不会执行
            #    （本轮实测踩到：兜底提交形同虚设）。
            # 2. 路由已失败时不再提交 —— 否则会把异常路径的半截数据落库。
            # 3. 提交自身失败必须回滚并**吞掉异常**，否则会用提交失败
            #    掩盖路由原本的真实错误，让排查方向完全错位。
            if not route_failed:
                try:
                    if session.in_transaction():
                        await session.commit()
                except Exception:
                    logger.warning("请求收尾时的兜底提交失败，已回滚", exc_info=True)
                    try:
                        await session.rollback()
                    except Exception:  # pragma: no cover
                        pass
            await session.close()


async def init_db():
    """
    初始化数据库 — 创建缺失的表（**绝不修改或删除已有数据**）

    启动路径只做两件安全的事：
    1. create_all() —— 只创建不存在的表，不触碰已有表
    2. _migrate_sqlite() —— 补加缺失的列 / 防御性建表 / 只读孤儿检查（仅报告）

    外加一件"派生索引的补齐"：`_migrate_sqlite` 回填了 `chunks.grams` 时，
    在本函数里紧接着 rebuild `chunks_fts`（2026-11-23 任务 C）。顺序不能换：
    虚拟表要先由 `_ensure_fts_index` 建出来，rebuild 才有对象可重建。

    **破坏性 schema 变更（重建悬挂引用表）与破坏性数据清理（全局关系去重）
    已移出启动路径**，改为需显式设置 ENGRAMNOTE_ALLOW_DESTRUCTIVE_MIGRATION=1
    才执行（见 _destructive_migration_allowed 与 _rebuild_dangling_tables）。

    原因：这两个操作原先在**每个进程启动时**无条件执行，而本项目同时运行
    API / Celery worker / Celery beat 三个进程。任何一次中断（断电、OOM、Ctrl-C）
    落在 DROP TABLE 与 RENAME 之间，就会造成用户知识图谱数据丢失。
    启动路径必须是无损的，这是数据安全底线。
    """
    # 必须显式导入模型包：`Base.metadata` 只包含**已被导入**的模型的表，
    # 而本模块从不导入 `app.models`。此前全靠调用方的导入链"碰巧"把模型
    # 注册进来（main.py 经由路由间接导入）。后果是：任何直接调用
    # `init_db()` 的场景（独立脚本、Celery worker 首次启动）在
    # `Base.metadata` 为空的情况下执行 create_all —— 静默地什么都不建，
    # 直到业务代码查询时才报 no such table。
    # 本轮实测踩到：新增 task_runs 表后，一次性迁移脚本没能建出该表。
    from . import models  # noqa: F401 — 副作用导入，注册全部表定义

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

        # 对 SQLite：检查并补充已有表缺失的列（只加不删，安全）
        #
        # 返回值 = 本次回填了多少行 `chunks.grams`（0 = 没补，下面的倒排不用重建）
        grams_backfilled = 0
        if _sqlite():
            grams_backfilled = await _migrate_sqlite(conn)

        # FTS5 全文索引（阶段 2.5′）：虚拟表不在 Base.metadata 里，
        # 需单独创建。放在这里而不是 `_migrate_sqlite` 内部，是因为它
        # **不是列迁移**，且要能独立于列迁移被理解与测试。
        if _sqlite():
            fts_created = await _ensure_fts_index(conn)
            # 「只回填 grams、不重建倒排」是这条链上最安静的坏状态
            # （2026-11-23 任务 C）：`grams` 有值、`--verify` 全绿、FTS 搜不到。
            # 因此回填过的行必须让倒排跟上 —— 但**只在真的回填了行时**才做，
            # 否则每个进程启动都全量 rebuild，启动耗时会随库大小退化。
            # 虚拟表是本次新建的（`fts_created`）则它的创建分支已经 rebuild 过。
            if grams_backfilled and not fts_created:
                await _rebuild_fts_after_grams_backfill(conn, grams_backfilled)

    # 清理两阶段上传遗留的超时临时目录（与 DB 后端无关，启动时兜底执行）
    cleanup_stale_uploads()


async def _ensure_fts_index(conn) -> bool:
    """创建 FTS5 全文索引虚拟表（阶段 2.5′，幂等）

    ## 设计要点

    **外部内容表**（`content='chunks'`）：FTS 只存倒排索引，正文按列名
    从 `chunks` 读。好处是正文不存两份 —— 两份就有不一致的可能，
    而"索引与正文不一致"是最难发现的一类检索缺陷。

    `content_rowid='chunk_rowid'`：必须指向 `chunks` 的**整数**主键。
    不能写 `'rowid'` —— `BaseModel` 的 VARCHAR 主键会被 SQLite 当成
    rowid 的别名，于是两边行号类型不同、JOIN 静默返回 0 条
    （实测踩到，见 `models/chunk.py`）。

    **索引 `grams` 列而不是 `content`**：SQLite 内置的 `trigram` 分词器
    实测更差（严格 Recall@5 57.84% vs 60.21%），而 FTS5 没有内置中文
    bigram 分词器。因此切词在写入侧完成、结果存进 `chunks.grams`，
    FTS 用内置 `unicode61`（按空白切）索引它。

    **不做触发器**：`content=` 模式下的触发器需要额外的 delete/insert 命令表，
    且"触发器没配对"会静默地让索引与正文漂移。改为在
    `chunk_service.index_note_chunks` 写入后显式同步，并提供
    `fts_search_service.rebuild_all` 兜底 —— 显式同步更容易验证。

    FTS5 是编译期选项，精简的 SQLite 构建可能没有。此时**不报错**，
    只记一条 warning：词法检索会退化为 Python BM25，而不是整体不可用。

    Returns:
        `True` = 本次**新建**了虚拟表（因此已经 rebuild 过一次倒排）；
        `False` = 表已存在（**没有** rebuild —— 稳态下由写入路径增量维护）。

        调用方（`init_db`）用这个返回值避免重复 rebuild：本次新建时倒排已经是
        全量重建过的，再 rebuild 一次纯属白烧。
    """
    from sqlalchemy import text as _text

    created = {"value": False}

    def _create(sync_conn):
        try:
            # 旧定义可能指向错误的 content_rowid（本项目早期版本写成 'rowid'，
            # 对 VARCHAR 主键表无效）。检测到不一致就重建 ——
            # 否则 'rebuild' 会因找不到该列而失败，且失败被 except 吞掉后
            # 表现为"索引建好了但查不出东西"。
            existing = sync_conn.execute(
                _text("SELECT sql FROM sqlite_master WHERE type='table' AND name='chunks_fts'")
            ).fetchone()
            if existing and "chunk_rowid" not in (existing[0] or ""):
                sync_conn.execute(_text("DROP TABLE chunks_fts"))
                existing = None
            table_existed = existing is not None

            sync_conn.execute(
                _text(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5("
                    "  grams,"
                    "  content='chunks',"
                    "  content_rowid='chunk_rowid',"
                    "  tokenize='unicode61'"
                    ")"
                )
            )
            # 索引只在**新建时**重建一次。
            #
            # 为什么不能每次都 rebuild：`init_db()` 在每个进程启动时都跑，
            # 而测试套件会创建上百个临时库 —— 每次都全量重建会让整个套件
            # 从 70 秒膨胀到 190 秒（实测）。稳态下索引由
            # `chunk_service.index_note_chunks` 增量维护，不需要在这里重建。
            #
            # 外部内容表的索引必须用官方 'rebuild' 命令建立。
            # **不能**用 `INSERT INTO fts(rowid, col) SELECT ...` ——
            # 那只写倒排索引、不认内容表，查询会返回 0 条（实测踩到）。
            if not table_existed:
                sync_conn.execute(_text("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')"))
                created["value"] = True
        except Exception as exc:  # pragma: no cover - 取决于 SQLite 构建
            logger.warning("FTS5 不可用或索引重建失败，词法检索将退化为 Python BM25: %s", exc)

    await conn.run_sync(_create)
    return created["value"]


async def _rebuild_fts_after_grams_backfill(conn, rows: int) -> None:
    """`grams` 回填之后重建 `chunks_fts` 倒排（2026-11-23 任务 C）

    ## 为什么必须有这一步

    `chunks_fts` 是**外部内容表**（`content='chunks'`）：它自己只存倒排，
    正文字段按列名从 `chunks` 读。所以"往 `chunks.grams` 里补值"**不会**
    自动出现在倒排里 —— 必须显式 `rebuild`。

    改造前的形态是**只回填、不 rebuild**（而且只在虚拟表新建时 rebuild），
    于是"回填看起来修好了、倒排其实没更新"：

        grams 有值 ✓   FTS 搜不到 ✗   `--verify` 全绿 ✓   没有任何报错

    这正是"先 init_db 再查空 grams 永远绿"的根因（复审 D-01 的连带发现）。

    ## 为什么只在**实际回填了行**时 rebuild

    `init_db()` 在每个进程启动时都跑（API + worker + beat，还有上百个测试临时库）。
    无条件 rebuild 会让启动耗时随库大小线性增长，而稳态下倒排由
    `chunk_service.index_note_chunks` 增量维护，不需要在这里全量重建。
    没有回填 = 倒排没有被这次迁移改动的理由 ⇒ 一次都不执行。

    Args:
        conn: 异步连接（engine.begin() 上下文中的连接）
        rows: 本次回填的 `grams` 行数（> 0 才会调到这里）
    """
    import time as _time

    from sqlalchemy import text as _text

    def _rebuild(sync_conn):
        started = _time.perf_counter()
        try:
            exists = sync_conn.execute(
                _text("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks_fts'")
            ).fetchone()
            if not exists:
                # FTS5 不可用（虚拟表没建起来）⇒ 词法检索已在退化状态，
                # 这里没有可重建的对象。不是新问题，不逐进程刷 warning。
                logger.debug("chunks_fts 不存在，跳过倒排重建（FTS5 不可用）")
                return
            sync_conn.execute(_text("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')"))
            logger.info(
                "SQLite 迁移: 回填 %d 行 grams 后已重建 chunks_fts 倒排（%.0f ms）",
                rows,
                (_time.perf_counter() - started) * 1000,
            )
        except Exception as exc:  # pragma: no cover - 取决于 SQLite 构建
            logger.warning("重建 chunks_fts 倒排失败（词法检索仍是旧索引）: %s", exc)

    await conn.run_sync(_rebuild)


def _bigrams_for_migration(text_value: str) -> str:
    """迁移用的 bigram 切词（与 `fts_search_service.to_bigrams` 同一口径）

    刻意不 import 服务模块：`database.py` 是被所有模块依赖的最底层模块，
    让它在迁移路径上反向依赖 services 会形成循环导入风险。
    代价是同一算法有两处实现 —— 因此有测试断言两者结果一致
    （`test_fts_search.py::test_migration_and_service_bigrams_agree`）。
    """
    cleaned = "".join(ch for ch in (text_value or "") if not ch.isspace())
    if len(cleaned) < 2:
        return cleaned
    return " ".join(cleaned[i : i + 2] for i in range(len(cleaned) - 1))


def _destructive_migration_allowed() -> bool:
    """是否允许执行破坏性 schema 迁移（默认禁止）

    破坏性操作 = DROP/重建业务表 + 全局 DELETE。它们只在**明确的升级场景**下
    由运维显式触发，绝不能随进程启动自动发生。设置环境变量
    ENGRAMNOTE_ALLOW_DESTRUCTIVE_MIGRATION=1 即可放行。
    """
    import os

    return os.environ.get("ENGRAMNOTE_ALLOW_DESTRUCTIVE_MIGRATION", "").strip() in ("1", "true", "True")


def cleanup_stale_uploads(max_age_hours: int = 24) -> None:
    """
    清理两阶段上传遗留的超时临时目录

    prepare 阶段暂存的文件若未 commit（如用户放弃上传），会残留在
    data/tmp/upload/{uuid}/ 下。本函数在应用启动时兜底删除超过
    max_age_hours 的临时目录；commit 成功后的即时清理仍由 upload API 负责。

    Args:
        max_age_hours: 临时目录允许存活的时长（小时），默认 24
    """
    from datetime import datetime, timedelta

    import shutil

    from .config import TMP_UPLOAD_DIR

    if not TMP_UPLOAD_DIR.is_dir():
        return
    cutoff = datetime.now() - timedelta(hours=max_age_hours)
    cleaned = 0
    for entry in TMP_UPLOAD_DIR.iterdir():
        if not entry.is_dir():
            continue
        try:
            mtime = datetime.fromtimestamp(entry.stat().st_mtime)
            if mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
                cleaned += 1
        except OSError:
            continue
    if cleaned > 0:
        logger.info("临时上传清理: 删除 %d 个超时目录", cleaned)


async def _migrate_sqlite(conn) -> int:
    """
    SQLite 简易迁移：检查并添加已有表缺失的列

    create_all() 只创建不存在的表，不会对已有表做 ALTER TABLE。
    此函数检查模型定义的列与实际表的列差并，自动添加缺失列。

    2026-11 起（审计 01-M1/06-M3 拍板，主人批准）本函数与 create_all 是
    **唯一** schema 权威：任何环境的启动路径都走它们；alembic 已退役为
    一次性升级通道（见 docs/audit-2026-11-action-plan.md A14）。

    Args:
        conn: 异步数据库连接（engine.begin() 上下文中的连接）

    Returns:
        本次**实际回填**的 `chunks.grams` 行数（0 = 什么都没补）。

        为什么要把它返回出去（2026-11-23 任务 C）：回填 `grams` 只改了内容表的
        那一列，而 `chunks_fts` 是**外部内容表**的倒排索引 —— 不回填之后 rebuild，
        倒排仍是旧的。症状是"看起来修好了"：`grams` 有值、`--verify` 全绿、
        `chunks_fts` 却搜不到任何词。rebuild 必须发生在 `_ensure_fts_index()`
        之后（虚拟表此刻才可能存在），所以计数要传出去，不能在函数内部就地 rebuild。
    """
    from sqlalchemy import inspect, text

    #: `_do_migrate` 在 `run_sync` 里跑，返回值传不出来 —— 用这个盒子带出来
    outcome = {"grams_backfilled": 0}

    def _do_migrate(sync_conn):
        inspector = inspect(sync_conn)
        table_names = inspector.get_table_names()

        # 检查 users 表是否缺少列（i18n 阶段 0，对应 Alembic 012）
        if "users" in table_names:
            user_columns = {col["name"] for col in inspector.get_columns("users")}
            if "locale" not in user_columns:
                # `server_default` 必须给：既有行需要一个值，而
                # `NOT NULL` 加列时不给默认值会被 SQLite 拒绝。
                # 默认 `zh-CN` = `core/i18n.DEFAULT_LOCALE`，所以既有用户的
                # 观感一字不变。
                sync_conn.execute(text("ALTER TABLE users ADD COLUMN locale VARCHAR(10) DEFAULT 'zh-CN' NOT NULL"))
                logger.info("SQLite 迁移: 已为 users 表添加 locale 列")

        # 设置表扩展（对应 Alembic 015，2026-11-05）
        #
        # 只对**已存在**的表补列；新库由 create_all 直接建出完整列。
        # 这里不加 CHECK（SQLite 的 ALTER TABLE 不支持 ADD CONSTRAINT）。
        # 新库的 CHECK 由模型建表时带上；**老库不补**——015 迁移实际也没写
        # CHECK（旧注释曾谎称它负责），为四条约束重建整表不值得，列为已知
        # 差异登记在 docs/audit-2026-11-action-plan.md（01-M1）。
        if "user_settings" in table_names:
            setting_columns = {col["name"] for col in inspector.get_columns("user_settings")}
            setting_ddl = {
                "desired_retention": (
                    "ALTER TABLE user_settings ADD COLUMN desired_retention FLOAT DEFAULT 0.9 NOT NULL"
                ),
                "max_interval_days": (
                    "ALTER TABLE user_settings ADD COLUMN max_interval_days INTEGER DEFAULT 3650 NOT NULL"
                ),
                "output_locale": (
                    "ALTER TABLE user_settings ADD COLUMN output_locale VARCHAR(10) DEFAULT 'follow' NOT NULL"
                ),
                "card_max_new_per_run": (
                    "ALTER TABLE user_settings ADD COLUMN card_max_new_per_run INTEGER DEFAULT 500 NOT NULL"
                ),
                "clean_simplify_formula": (
                    "ALTER TABLE user_settings ADD COLUMN clean_simplify_formula BOOLEAN DEFAULT 0 NOT NULL"
                ),
                "clean_normalize_spacing": (
                    "ALTER TABLE user_settings ADD COLUMN clean_normalize_spacing BOOLEAN DEFAULT 1 NOT NULL"
                ),
                "clean_normalize_heading_levels": (
                    "ALTER TABLE user_settings ADD COLUMN clean_normalize_heading_levels BOOLEAN DEFAULT 1 NOT NULL"
                ),
            }
            for column_name, ddl in setting_ddl.items():
                if column_name not in setting_columns:
                    sync_conn.execute(text(ddl))
                    logger.info("SQLite 迁移: 已为 user_settings 表添加 %s 列", column_name)

        # `quiz_items.card_id` 仍是 NOT NULL 时**只告警**，不在这里重建表
        # （对应 Alembic 013，2026-10-22）
        #
        # 为什么不做：这条重建在**真实 schema** 上连撞 SQLite 三个特有行为 ——
        #   ① `ALTER TABLE ... RENAME TO` 默认**改写别处的外键**
        #      （实测把 `review_logs.quiz_id` 改成指向临时表，副本被搞成
        #      「新表 0 行 + 残留表 3523 行 + 178 条悬空记录」）；
        #   ② 改名后**索引跟随旧表且保留原名** ⇒ 建新表撞
        #      `index ix_quiz_items_card_id already exists`；
        #   ③ `DROP TABLE` 临时表失败（仍被外键引用 / legacy pragma 在事务里不生效）。
        #
        # 本函数的 docstring 自己就写着这是"开发环境的简易迁移，生产环境应使用
        # Alembic"，而重建表超出它的职责。schema 变更统一走 Alembic ——
        # 它的 `batch_alter_table` 是专门处理 SQLite 这些限制的成熟实现。
        if "quiz_items" in table_names:
            qi_cols = {c["name"]: c for c in inspector.get_columns("quiz_items")}
            card_col = qi_cols.get("card_id")
            if card_col is not None and not card_col.get("nullable", True):
                logger.warning(
                    "quiz_items.card_id 仍是 NOT NULL —— 需要跑 `alembic upgrade head`。"
                    "本函数不做这次变更：在真实 schema 上重建表会撞 SQLite 的"
                    "外键改写/索引冲突/临时表删不掉三个问题，"
                    "详见 alembic/versions/013_quiz_card_nullable.py 的说明。"
                )

        # 检查并创建 projects 表（防御性建表，对应 Alembic 005 迁移）
        # 需在 notes.project_id 列添加之前执行，避免 ALTER REFERENCES 找不到目标表
        if "projects" not in table_names:
            sync_conn.execute(
                text(
                    """
                CREATE TABLE IF NOT EXISTS projects (
                    id VARCHAR NOT NULL PRIMARY KEY,
                    user_id VARCHAR NOT NULL REFERENCES users(id),
                    name VARCHAR(200) NOT NULL,
                    description TEXT,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
                )
                """
                )
            )
            sync_conn.execute(text("CREATE INDEX ix_projects_user_id ON projects (user_id)"))
            logger.info("SQLite 迁移: 已创建 projects 表")

        # 检查 notes 表是否缺少列
        if "notes" in table_names:
            existing_columns = {col["name"] for col in inspector.get_columns("notes")}
            if "folder_id" not in existing_columns:
                sync_conn.execute(text("ALTER TABLE notes ADD COLUMN folder_id VARCHAR REFERENCES folders(id)"))
                logger.info("SQLite 迁移: 已为 notes 表添加 folder_id 列")
            if "note_role" not in existing_columns:
                sync_conn.execute(text("ALTER TABLE notes ADD COLUMN note_role VARCHAR DEFAULT 'material' NOT NULL"))
                logger.info("SQLite 迁移: 已为 notes 表添加 note_role 列")
            # 回收站软删除标记（对应 Alembic 009）
            if "trashed_at" not in existing_columns:
                sync_conn.execute(text("ALTER TABLE notes ADD COLUMN trashed_at DATETIME"))
                logger.info("SQLite 迁移: 已为 notes 表添加 trashed_at 列")
            try:
                sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_notes_trashed_at ON notes (trashed_at)"))
            except Exception:
                # 索引已存在时忽略
                pass

        # 检查并创建 note_projects 标签关联表（防御性建表，对应项目标签化重构）
        # 项目从 Vault 第一层目录演化为纯标签后，笔记与项目为多对多关系，承载于此表
        if "note_projects" not in table_names:
            sync_conn.execute(
                text(
                    """
                CREATE TABLE IF NOT EXISTS note_projects (
                    id VARCHAR NOT NULL PRIMARY KEY,
                    note_id VARCHAR NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
                    project_id VARCHAR NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    user_id VARCHAR NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    UNIQUE (note_id, project_id)
                )
                """
                )
            )
            sync_conn.execute(text("CREATE INDEX ix_note_projects_note_id ON note_projects (note_id)"))
            sync_conn.execute(text("CREATE INDEX ix_note_projects_project_id ON note_projects (project_id)"))
            sync_conn.execute(text("CREATE INDEX ix_note_projects_user_id ON note_projects (user_id)"))
            logger.info("SQLite 迁移: 已创建 note_projects 表")

        # 检查并创建 note_material_links 表（防御性建表，正常情况下 create_all 已创建）
        # 端点可空 + ON DELETE SET NULL：物理删除笔记时悬挂保留双链记录（回收站策略）
        if "note_material_links" not in table_names:
            sync_conn.execute(
                text(
                    """
                CREATE TABLE IF NOT EXISTS note_material_links (
                    id VARCHAR NOT NULL PRIMARY KEY,
                    user_id VARCHAR NOT NULL REFERENCES users(id),
                    personal_note_id VARCHAR REFERENCES notes(id) ON DELETE SET NULL,
                    material_note_id VARCHAR REFERENCES notes(id) ON DELETE SET NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    UNIQUE (personal_note_id, material_note_id)
                )
                """
                )
            )
            logger.info("SQLite 迁移: 已创建 note_material_links 表")

        # 检查并创建 note_annotations 表（防御性建表，正常情况下 create_all 已创建）
        if "note_annotations" not in table_names:
            sync_conn.execute(
                text(
                    """
                CREATE TABLE IF NOT EXISTS note_annotations (
                    id VARCHAR NOT NULL PRIMARY KEY,
                    user_id VARCHAR NOT NULL REFERENCES users(id),
                    note_id VARCHAR NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
                    view_mode VARCHAR(20) NOT NULL,
                    type VARCHAR(20) NOT NULL,
                    text_content TEXT NOT NULL,
                    context_before TEXT DEFAULT '' NOT NULL,
                    context_after TEXT DEFAULT '' NOT NULL,
                    color VARCHAR(20),
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
                )
                """
                )
            )
            logger.info("SQLite 迁移: 已创建 note_annotations 表")

        # 检查并创建 note_versions 表（防御性建表，对应 Alembic 004 迁移）
        if "note_versions" not in table_names:
            sync_conn.execute(
                text(
                    """
                CREATE TABLE IF NOT EXISTS note_versions (
                    id VARCHAR NOT NULL PRIMARY KEY,
                    note_id VARCHAR NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
                    user_id VARCHAR NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    version_number INTEGER NOT NULL,
                    source VARCHAR(20) NOT NULL,
                    content_size INTEGER NOT NULL,
                    change_summary TEXT,
                    storage_path VARCHAR NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
                )
                """
                )
            )
            sync_conn.execute(text("CREATE INDEX ix_note_versions_note_id ON note_versions (note_id)"))
            sync_conn.execute(text("CREATE INDEX ix_note_versions_user_id ON note_versions (user_id)"))
            logger.info("SQLite 迁移: 已创建 note_versions 表")

        # note_versions (note_id, version_number) 唯一索引（见 docs/decisions.md#F-31）
        # （防并发重号；create_version 捕获 IntegrityError 重试）
        if "note_versions" in table_names:
            try:
                sync_conn.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_note_versions_note_version "
                        "ON note_versions (note_id, version_number)"
                    )
                )
            except Exception as e:
                logger.warning(f"创建 note_versions 唯一索引失败（忽略）: {e}")

        # 检查并创建 learning_goals 表（防御性建表，对应 Alembic 004 迁移）
        if "learning_goals" not in table_names:
            sync_conn.execute(
                text(
                    """
                CREATE TABLE IF NOT EXISTS learning_goals (
                    id VARCHAR NOT NULL PRIMARY KEY,
                    user_id VARCHAR NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    name VARCHAR(200) NOT NULL,
                    type VARCHAR(20) NOT NULL DEFAULT 'weekly',
                    scope_notes JSON,
                    scope_folders JSON,
                    target_mastery FLOAT NOT NULL DEFAULT 80.0,
                    deadline DATETIME,
                    status VARCHAR(20) NOT NULL DEFAULT 'active',
                    progress_cache FLOAT DEFAULT 0.0 NOT NULL,
                    last_progress_refresh DATETIME,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
                )
                """
                )
            )
            sync_conn.execute(text("CREATE INDEX ix_learning_goals_user_id ON learning_goals (user_id)"))
            sync_conn.execute(text("CREATE INDEX ix_learning_goals_status ON learning_goals (status)"))
            logger.info("SQLite 迁移: 已创建 learning_goals 表")

        # 检查并创建 daily_plans 表（防御性建表，对应 Alembic 004 迁移）
        if "daily_plans" not in table_names:
            sync_conn.execute(
                text(
                    """
                CREATE TABLE IF NOT EXISTS daily_plans (
                    id VARCHAR NOT NULL PRIMARY KEY,
                    goal_id VARCHAR NOT NULL REFERENCES learning_goals(id) ON DELETE CASCADE,
                    user_id VARCHAR NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    plan_date DATETIME NOT NULL,
                    recommended_tasks JSON,
                    completed_count INTEGER DEFAULT 0 NOT NULL,
                    total_count INTEGER DEFAULT 0 NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
                )
                """
                )
            )
            sync_conn.execute(text("CREATE INDEX ix_daily_plans_user_id ON daily_plans (user_id)"))
            sync_conn.execute(text("CREATE INDEX ix_daily_plans_goal_id ON daily_plans (goal_id)"))
            sync_conn.execute(text("CREATE INDEX ix_daily_plans_plan_date ON daily_plans (plan_date)"))
            logger.info("SQLite 迁移: 已创建 daily_plans 表")

        # 检查 assessment_results 表是否缺少 link_signature / is_stale 列
        if "assessment_results" in table_names:
            existing_columns = {col["name"] for col in inspector.get_columns("assessment_results")}
            if "link_signature" not in existing_columns:
                sync_conn.execute(text("ALTER TABLE assessment_results ADD COLUMN link_signature VARCHAR(64)"))
                logger.info("SQLite 迁移: 已为 assessment_results 表添加 link_signature 列")
            if "is_stale" not in existing_columns:
                sync_conn.execute(text("ALTER TABLE assessment_results ADD COLUMN is_stale BOOLEAN DEFAULT 0 NOT NULL"))
                logger.info("SQLite 迁移: 已为 assessment_results 表添加 is_stale 列")

        # 检查 knowledge_cards 表是否缺少新增的 6 列
        # （card_category / is_key_point / is_difficulty / mastery_level / source_note_ids / parent_card_id）
        # 对应 Alembic 003 迁移；create_all 不会 ALTER 已有表，需在此补齐
        if "knowledge_cards" in table_names:
            existing_columns = {col["name"] for col in inspector.get_columns("knowledge_cards")}
            if "card_category" not in existing_columns:
                sync_conn.execute(
                    text("ALTER TABLE knowledge_cards ADD COLUMN card_category VARCHAR DEFAULT 'regular' NOT NULL")
                )
                logger.info("SQLite 迁移: 已为 knowledge_cards 表添加 card_category 列")
            if "is_key_point" not in existing_columns:
                sync_conn.execute(
                    text("ALTER TABLE knowledge_cards ADD COLUMN is_key_point BOOLEAN DEFAULT 0 NOT NULL")
                )
                logger.info("SQLite 迁移: 已为 knowledge_cards 表添加 is_key_point 列")
            if "is_difficulty" not in existing_columns:
                sync_conn.execute(
                    text("ALTER TABLE knowledge_cards ADD COLUMN is_difficulty BOOLEAN DEFAULT 0 NOT NULL")
                )
                logger.info("SQLite 迁移: 已为 knowledge_cards 表添加 is_difficulty 列")
            if "mastery_level" not in existing_columns:
                sync_conn.execute(text("ALTER TABLE knowledge_cards ADD COLUMN mastery_level FLOAT DEFAULT 0 NOT NULL"))
                logger.info("SQLite 迁移: 已为 knowledge_cards 表添加 mastery_level 列")
            if "source_note_ids" not in existing_columns:
                sync_conn.execute(text("ALTER TABLE knowledge_cards ADD COLUMN source_note_ids JSON"))
                logger.info("SQLite 迁移: 已为 knowledge_cards 表添加 source_note_ids 列")
            if "parent_card_id" not in existing_columns:
                sync_conn.execute(text("ALTER TABLE knowledge_cards ADD COLUMN parent_card_id VARCHAR"))
                logger.info("SQLite 迁移: 已为 knowledge_cards 表添加 parent_card_id 列")
                # 为 parent_card_id 创建索引以加速拓展卡片查询
                try:
                    sync_conn.execute(
                        text("CREATE INDEX ix_knowledge_cards_parent_card_id ON knowledge_cards (parent_card_id)")
                    )
                    logger.info("SQLite 迁移: 已为 knowledge_cards.parent_card_id 创建索引")
                except Exception:
                    # 索引已存在时忽略
                    pass
            if "is_shadow" not in existing_columns:
                # C4（2026-11-20）：重跑理解的影子模式——新卡带标记生成，
                # 成功后转正，失败只删影子。默认 0（False）：既有卡片全部
                # 是"真卡"，行为不变。
                sync_conn.execute(text("ALTER TABLE knowledge_cards ADD COLUMN is_shadow BOOLEAN DEFAULT 0 NOT NULL"))
                logger.info("SQLite 迁移: 已为 knowledge_cards 表添加 is_shadow 列")
                try:
                    sync_conn.execute(
                        text("CREATE INDEX IF NOT EXISTS ix_knowledge_cards_is_shadow ON knowledge_cards (is_shadow)")
                    )
                    logger.info("SQLite 迁移: 已为 knowledge_cards.is_shadow 创建索引")
                except Exception:
                    pass

        # 邮件提醒用户级开关与去重记录（对应 Alembic 010）
        if "users" in table_names:
            existing_columns = {col["name"] for col in inspector.get_columns("users")}
            if "email_reminder_enabled" not in existing_columns:
                sync_conn.execute(
                    text("ALTER TABLE users ADD COLUMN email_reminder_enabled BOOLEAN DEFAULT 1 NOT NULL")
                )
                logger.info("SQLite 迁移: 已为 users 表添加 email_reminder_enabled 列")
            if "last_reminded_at" not in existing_columns:
                sync_conn.execute(text("ALTER TABLE users ADD COLUMN last_reminded_at DATETIME"))
                logger.info("SQLite 迁移: 已为 users 表添加 last_reminded_at 列")

        # 复习记录的用户自评列（四档自评闭环）
        #
        # 这是一条**纯加列**迁移：nullable、无默认值、不触碰任何已有行，
        # 因此不经过 ENGRAMNOTE_ALLOW_DESTRUCTIVE_MIGRATION 闸门。
        # 语义上它把 review_logs 从「只有一个质量分」升级为
        # 「自动判分分 + 用户自评分」双信号，是校准曲线的前置条件。
        if "review_logs" in table_names:
            existing_columns = {col["name"] for col in inspector.get_columns("review_logs")}
            if "self_rating" not in existing_columns:
                sync_conn.execute(text("ALTER TABLE review_logs ADD COLUMN self_rating INTEGER"))
                logger.info("SQLite 迁移: 已为 review_logs 表添加 self_rating 列")
            if "grading_method" not in existing_columns:
                # 历史行回填 'legacy'：它们的判分方式已不可考，
                # 不能用 'ungraded' 冒充（那会污染「自动 vs 自评」不一致率的分母）。
                sync_conn.execute(
                    text("ALTER TABLE review_logs ADD COLUMN grading_method VARCHAR(16) NOT NULL DEFAULT 'legacy'")
                )
            if "grading_detail" not in existing_columns:
                # 阶段 3.5：LLM 语义判分的结构化明细（verdict/缺失点/误解点/置信度）。
                # 纯加列、nullable、不触碰已有行。历史行保持 NULL ——
                # 那时没有语义判分，NULL 是**如实**的表达，不用空对象冒充。
                sync_conn.execute(text("ALTER TABLE review_logs ADD COLUMN grading_detail JSON"))
                logger.info("SQLite 迁移: 已为 review_logs 表添加 grading_detail 列")
                logger.info("SQLite 迁移: 已为 review_logs 表添加 grading_method 列（历史行回填 legacy）")
            if "card_id" not in existing_columns:
                # 阶段 3.2：把复习记录归到**卡片**上。
                #
                # 为什么必须显式列出：`create_all()` 只建缺失的表，
                # 不会给已有表加列；`_migrate_sqlite` 也只加这里显式写出的列。
                # 也就是说**新增一个模型字段时，必须同时在这里登记** ——
                # 否则真库永远缺这一列，而全新库却有（本轮实测踩到，
                # 表现为 `no such column: card_id`，且只在真库复现）。
                sync_conn.execute(
                    text("ALTER TABLE review_logs ADD COLUMN card_id VARCHAR REFERENCES knowledge_cards(id)")
                )
                logger.info("SQLite 迁移: 已为 review_logs 表添加 card_id 列")
                try:
                    sync_conn.execute(
                        text("CREATE INDEX IF NOT EXISTS ix_review_logs_card_id ON review_logs (card_id)")
                    )
                except Exception:
                    pass
                # 回填：从 quiz_id 反查所属卡片，让历史记录也能被归到卡片上
                # （度量层按 card_id 聚合，不回填的话老数据参与不了保持率配对）
                try:
                    result = sync_conn.execute(
                        text(
                            """
                        UPDATE review_logs
                           SET card_id = (
                               SELECT qi.card_id FROM quiz_items qi
                                WHERE qi.id = review_logs.quiz_id
                           )
                         WHERE card_id IS NULL AND quiz_id IS NOT NULL
                        """
                        )
                    )
                    if result.rowcount:
                        logger.info("SQLite 迁移: 已回填 %d 条 review_logs.card_id", result.rowcount)
                except Exception as exc:
                    logger.warning("回填 review_logs.card_id 失败（不影响启动）: %s", exc)

            # ---- 阶段 3.2 / 3.6：复习记录的事件流化字段 ----
            #
            # 三列都是纯加列、nullable、不触碰已有行，因此不经过
            # ENGRAMNOTE_ALLOW_DESTRUCTIVE_MIGRATION 闸门。
            #
            # ⚠️ `predicted_retention` 是**单向门**：它是"复习前调度器预测的
            # 可回忆概率"，只能在复习那一刻写下。历史行永远是 NULL ——
            # 那时没有 FSRS，而用 SM-2 的近似公式补算会往校准曲线的分母里
            # 混入不是"预测"的数字。宁缺勿滥。
            if "rating" not in existing_columns:
                sync_conn.execute(text("ALTER TABLE review_logs ADD COLUMN rating INTEGER"))
                logger.info("SQLite 迁移: 已为 review_logs 表添加 rating 列")
            if "predicted_retention" not in existing_columns:
                sync_conn.execute(text("ALTER TABLE review_logs ADD COLUMN predicted_retention REAL"))
                logger.info("SQLite 迁移: 已为 review_logs 表添加 predicted_retention 列")
            if "item_type" not in existing_columns:
                sync_conn.execute(text("ALTER TABLE review_logs ADD COLUMN item_type VARCHAR(16)"))
                try:
                    sync_conn.execute(
                        text("CREATE INDEX IF NOT EXISTS ix_review_logs_item_type ON review_logs (item_type)")
                    )
                except Exception:
                    pass
                # 回填：本列引入前的行，用 quiz_id 是否存在区分卡片级复习与答题。
                # 这是**如实**的判断（那一列本来就是这么用的），不是猜测；
                # 判不出来（quiz_id 与 card_id 都为空）的行保持 NULL。
                try:
                    result = sync_conn.execute(
                        text(
                            """
                        UPDATE review_logs
                           SET item_type = CASE
                                   WHEN quiz_id IS NOT NULL THEN 'quiz'
                                   WHEN card_id IS NOT NULL THEN 'card'
                                   ELSE NULL
                               END
                         WHERE item_type IS NULL
                        """
                        )
                    )
                    if result.rowcount:
                        logger.info("SQLite 迁移: 已回填 %d 条 review_logs.item_type", result.rowcount)
                except Exception as exc:
                    logger.warning("回填 review_logs.item_type 失败（不影响启动）: %s", exc)

        # ---- review_states 表迁移（阶段 3.6：FSRS 记忆状态）----
        if "review_states" in table_names:
            state_cols = {c["name"] for c in inspector.get_columns("review_states")}
            if "stability" not in state_cols:
                # nullable 且**不填默认值**：真库里 2241 行 SM-2 时期的状态
                # 并不知道自己的 S/D。填 0 或 1 会让"没算过"与"算出来就这么小"
                # 再也分不开，而两者的处置不同（前者要由 adopt_legacy_state
                # 从 interval/EF 换算接管，后者直接用）。
                sync_conn.execute(text("ALTER TABLE review_states ADD COLUMN stability REAL"))
                logger.info("SQLite 迁移: 已为 review_states 表添加 stability 列")
            if "difficulty" not in state_cols:
                sync_conn.execute(text("ALTER TABLE review_states ADD COLUMN difficulty REAL"))
                logger.info("SQLite 迁移: 已为 review_states 表添加 difficulty 列")

        # ---- knowledge_cards 表迁移（阶段 4.8：重跑理解的内容寻址键）----
        if "knowledge_cards" in table_names:
            card_cols = {c["name"] for c in inspector.get_columns("knowledge_cards")}
            if "content_hash" not in card_cols:
                sync_conn.execute(text("ALTER TABLE knowledge_cards ADD COLUMN content_hash VARCHAR(64)"))
            # ⚠️ 2026-11-18 隔离审计 1-3：索引与**回填**原先都嵌在上面这个 `if` 里，
            # 于是"加列那一刻"之后永远不会再跑。实测真库仍有 6 行 NULL ——
            # 那些卡片不参与去重判定，重跑理解时会多插一张卡（正是 content_hash 要修的重复）。
            # 现在索引与回填都在**每次启动**执行（幂等、分批、报剩余）。
            try:
                sync_conn.execute(
                    text("CREATE INDEX IF NOT EXISTS ix_knowledge_cards_content_hash ON knowledge_cards (content_hash)")
                )
            except Exception:
                pass

            if True:
                BATCH = 2000
                # 回填历史行：**复用 `card_intake_service.card_content_hash`**，
                # 不在这里另写一套规范化。
                #
                # 为什么必须共用：若两边规则有差异（哪怕只差一个 NFKC 归一），
                # 历史卡片的指纹就会与"同样内容的新卡"算出的指纹不同 ——
                # 于是重跑理解时每张历史卡都看起来"从没出现过"，全被重新插入，
                # 恰好造成这次要修的那种重复。**这里图省事抄一份规则，
                # 等于把幂等性悄悄关掉。**
                try:
                    from .services.card_intake_service import card_content_hash

                    total = 0
                    while True:
                        rows = sync_conn.execute(
                            text("SELECT id, title, content FROM knowledge_cards WHERE content_hash IS NULL LIMIT :n"),
                            {"n": BATCH},
                        ).fetchall()
                        if not rows:
                            break
                        for card_id, title, content in rows:
                            sync_conn.execute(
                                text("UPDATE knowledge_cards SET content_hash = :h WHERE id = :i"),
                                {"h": card_content_hash(title, content), "i": card_id},
                            )
                        total += len(rows)
                    if total:
                        logger.info("SQLite 迁移: 已回填 %d 行 knowledge_cards.content_hash", total)
                    remaining = sync_conn.execute(
                        text("SELECT COUNT(*) FROM knowledge_cards WHERE content_hash IS NULL")
                    ).scalar()
                    if remaining:
                        logger.warning(
                            "knowledge_cards.content_hash 仍有 %d 行为 NULL"
                            "（这些卡不参与去重，重跑理解会多插卡），请检查上面的异常",
                            remaining,
                        )
                except Exception as exc:
                    logger.warning(
                        "回填 knowledge_cards.content_hash 失败（不影响启动；"
                        "未回填的行不参与去重判定，重跑理解时会多插一张卡）: %s",
                        exc,
                    )

        # ---- knowledge_cards 向量列（关系判定提速）----
        #
        # 关系建议原本每次点击都现算这 200 张卡的向量：实测编码 200 张 73 秒，
        # 而 `POST /graph/suggest` 的 Celery `task.get` 超时是 180 秒；全量 1181 张
        # 实测 275 秒，必超时 —— `MAX_CARDS_FOR_SUGGEST = 200` 就是被它逼出来的，
        # 而它正是"1061 张卡片没有一条边"的主因（904 张进不了候选池）。
        #
        # 这里**只加列、不回填**：历史卡片没有向量，算出来要跑一遍嵌入模型
        # （全量约 275 秒），不该塞在启动路径里。补向量由 worker 任务异步做
        # （`app/tasks/embedding_tasks.py`），`has_embedding=False` 的行不参与建议。
        #
        # 列名与打包方式与 `chunks` 表一致（`app/models/chunk.py:152-157`），
        # 不另立一套 —— AGENTS.md §3：向量与原文同库同表存储。
        if "knowledge_cards" in table_names:
            card_cols = {c["name"] for c in inspector.get_columns("knowledge_cards")}
            for col, ddl in (
                ("embedding_model", "ALTER TABLE knowledge_cards ADD COLUMN embedding_model VARCHAR(200)"),
                ("embedding_dim", "ALTER TABLE knowledge_cards ADD COLUMN embedding_dim INTEGER"),
                ("embedding", "ALTER TABLE knowledge_cards ADD COLUMN embedding BLOB"),
                ("has_embedding", "ALTER TABLE knowledge_cards ADD COLUMN has_embedding BOOLEAN DEFAULT 0 NOT NULL"),
            ):
                if col not in card_cols:
                    sync_conn.execute(text(ddl))
                    logger.info("SQLite 迁移: 已为 knowledge_cards 表添加 %s 列", col)
            try:
                sync_conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_knowledge_cards_user_embed "
                        "ON knowledge_cards (user_id, has_embedding)"
                    )
                )
            except Exception:
                pass

        # ---- 提示词版本列（阶段 4.6：溯源）----
        #
        # 两张表、同一套取值（`prompts.PROMPT_VERSIONS`）。
        # ⚠️ 这里**刻意不回填历史行**：本列引入之前的卡片与题目，
        # 当时用的是哪一版提示词**已经无从得知**（文本改过多次且没有记录）。
        # 填一个 "1" 会让这些行伪装成第一版，从而污染"第一版表现如何"的统计 ——
        # NULL 的含义是"未知"，与 4.2 里 `cost` 记 NULL 而不是 0 同一条原则。
        for table in ("knowledge_cards", "quiz_items"):
            if table not in table_names:
                continue
            cols = {c["name"] for c in inspector.get_columns(table)}
            if "prompt_version" not in cols:
                # 不加索引：这一列的用途是**分组统计**（按版本聚合复习表现），
                # 不是逐行查找；当前规模（千级行）全表扫描比维护索引更省。
                sync_conn.execute(text(f"ALTER TABLE {table} ADD COLUMN prompt_version VARCHAR(32)"))
                logger.info("SQLite 迁移: 已为 %s 表添加 prompt_version 列", table)

        # ---- llm_calls 表迁移（阶段 4.7：响应缓存的记账字段）----
        #
        # ⚠️ `llm_cache` 是**新表**，`create_all` 会建；但 `llm_calls` 在
        # 阶段 4.2 就已经存在了，`create_all` **不会**给它加列 ——
        # 这正是本文件反复强调的那个陷阱（"新增一个模型字段时必须同时在这里
        # 登记，否则真库永远缺这一列，而全新库却有"）。
        if "llm_calls" in table_names:
            call_cols = {c["name"] for c in inspector.get_columns("llm_calls")}
            if "cached" not in call_cols:
                # NOT NULL + DEFAULT 0：历史行都是"没命中缓存"，语义明确，
                # 且不需要回填（DEFAULT 会填好）。
                sync_conn.execute(text("ALTER TABLE llm_calls ADD COLUMN cached BOOLEAN NOT NULL DEFAULT 0"))
                logger.info("SQLite 迁移: 已为 llm_calls 表添加 cached 列")
            if "saved_tokens" not in call_cols:
                # nullable：未命中时是"没有节省量"（NULL），不是 0
                sync_conn.execute(text("ALTER TABLE llm_calls ADD COLUMN saved_tokens INTEGER"))
                logger.info("SQLite 迁移: 已为 llm_calls 表添加 saved_tokens 列")
            if "prompt_version" not in call_cols:
                # 2026-11 AI 审计 A4：账本按提示词版本归因。
                #
                # 为什么必须加在 `llm_calls` 上而不是只靠内容表的 `prompt_version`：
                # 内容表的列只能回答"这批卡是哪版产的"，回答不了"**这一版花了多少
                # 钱**"——后者要按调用聚。而 `llm_cache` 的键不含 `prompt_version`
                # （见 `llm_cache_service.cache_key`），所以只改文本不改版本号时
                # 两次调用会共享缓存，账本要是也没有版本列，就永远查不出这种混淆。
                #
                # 刻意不回填历史行（NULL = 未知），与上面 `knowledge_cards` /
                # `quiz_items` 同一条原则：填 "1" 会让未知行伪装成第一版。
                sync_conn.execute(text("ALTER TABLE llm_calls ADD COLUMN prompt_version VARCHAR(32)"))
                logger.info("SQLite 迁移: 已为 llm_calls 表添加 prompt_version 列")

        # ---- llm_cache 表迁移（2026-11 AI 审计 A4 / P1-8）----
        #
        # 两个缺口，都是"命中即丢信息"：
        # 1. **`scene`**：**改造前**命中一律记 `scene="cache_hit"`（`gateway.py`），
        #    于是真库 1138 行喝不上任何场景 —— 排查"这条缓存是谁的"时无解。
        #    （A4 已改掉那个写法：现在命中行保留原 scene，命中与否用 `cached` 列
        #    表达。本列仍然有用：漏传 scene 的调用可以从缓存行反查出场景。）
        # 2. **`prompt_version`**：缓存键是 messages 的 sha256，**不含版本号**。
        #    "只改版本号不改文本"会共享缓存（正确，因为输入没变），但也意味着
        #    不记版本就看不出这次命中来自哪一版 —— 做 A/B 对照时会静默失真。
        #
        # 两列都可空、不回填：本列引入之前的缓存行属于哪个场景/版本已无从得知。
        if "llm_cache" in table_names:
            cache_cols = {c["name"] for c in inspector.get_columns("llm_cache")}
            if "scene" not in cache_cols:
                sync_conn.execute(text("ALTER TABLE llm_cache ADD COLUMN scene VARCHAR(64)"))
                logger.info("SQLite 迁移: 已为 llm_cache 表添加 scene 列")
            if "prompt_version" not in cache_cols:
                sync_conn.execute(text("ALTER TABLE llm_cache ADD COLUMN prompt_version VARCHAR(32)"))
                logger.info("SQLite 迁移: 已为 llm_cache 表添加 prompt_version 列")

        # ---- quiz_items 影子机制（2026-11 AI 审计 B1）----
        #
        # 卡片侧重跑早有影子保护（`shadow_promotion`，按 `content_hash` 保留被确认
        # 内容的复习记录），**题目侧没有** —— 而 `understand_tasks` 的"重新生成题目"
        # 会无条件删 `QuizItem` + `ReviewLog`，真库 243 条复习历史一次性丢光。
        #
        # 这两列就是把卡片侧那套搬到题目侧所需的全部 schema：
        # - `is_shadow`：新题先生成成影子，成功后单事务转正（失败只删影子、保旧题）
        # - `content_hash`：转正时按内容指纹判断"这题还是不是同一题"，
        #   同内容保留复习记录，否则删旧题并**同事务**删 `ReviewState(quiz)`
        #
        # `is_shadow` 用 NOT NULL DEFAULT 0：历史行全是"非影子"（语义明确，不用回填）。
        # `content_hash` 可空：历史行没有指纹，转正时按"内容不同"处理（保守）。
        if "quiz_items" in table_names:
            quiz_cols = {c["name"] for c in inspector.get_columns("quiz_items")}
            if "is_shadow" not in quiz_cols:
                sync_conn.execute(text("ALTER TABLE quiz_items ADD COLUMN is_shadow BOOLEAN NOT NULL DEFAULT 0"))
                logger.info("SQLite 迁移: 已为 quiz_items 表添加 is_shadow 列")
            if "content_hash" not in quiz_cols:
                sync_conn.execute(text("ALTER TABLE quiz_items ADD COLUMN content_hash VARCHAR(32)"))
                logger.info("SQLite 迁移: 已为 quiz_items 表添加 content_hash 列")

        # ---- note_versions 清洗规则版本戳（2026-11 AI 审计 C2）----
        #
        # 为什么必须有这一列才允许重跑存量：`version_service` 的 `auto_clean`
        # 只保留最近 10 个快照，而当前清洗规则**在变**（C1 刚改了三处）。没有
        # 版本戳时，"这 37 篇产物是哪套规则产的"无从判断，重跑等于**不可追溯的
        # 覆盖**——回滚时不知道回滚到哪一版。
        #
        # 可空、不回填：本列引入之前的快照不知道是哪套规则产的（NULL = 未知）。
        if "note_versions" in table_names:
            ver_cols = {c["name"] for c in inspector.get_columns("note_versions")}
            if "clean_rules_version" not in ver_cols:
                sync_conn.execute(text("ALTER TABLE note_versions ADD COLUMN clean_rules_version VARCHAR(32)"))
                logger.info("SQLite 迁移: 已为 note_versions 表添加 clean_rules_version 列")

        # ---- qa_turns 表迁移（B2 / B4，round9 minor-11）----
        # 原先这段在 `if "chunks" in table_names:` 里 —— 库里没有 chunks 表时这两列
        # 永远不会被加，而代码已经在读 `turn.feedback`。迁移不能挂在别的表的存在性上。
        if "qa_turns" in table_names:
            qa_turn_cols = {row[1] for row in sync_conn.execute(text("PRAGMA table_info(qa_turns)"))}
            # 三列都可空、旧行不回填 —— 回退方式 = 保留列不读（AGENTS §2）
            for col, ddl in (
                ("feedback", "ALTER TABLE qa_turns ADD COLUMN feedback VARCHAR(16)"),
                ("scope_json", "ALTER TABLE qa_turns ADD COLUMN scope_json TEXT"),
                # A2（2026-11-22）：引用审计（coverage / invalid_refs / cited_count /
                # source_count）。JSON 文本，形状见 `models/qa_history.QATurn.citation_audit`。
                # 旧行保持 NULL = "本列引入之前无法判定"，不是"没有引用"。
                ("citation_audit", "ALTER TABLE qa_turns ADD COLUMN citation_audit TEXT"),
            ):
                if col not in qa_turn_cols:
                    sync_conn.execute(text(ddl))
                    logger.info("SQLite 迁移: 已为 qa_turns 表添加 %s 列", col)

        # ---- chunks 表迁移（阶段 2.2′ / 2.5′）----
        if "chunks" in table_names:
            chunk_cols = {c["name"] for c in inspector.get_columns("chunks")}
            if "grams" not in chunk_cols:
                # 同上：新增模型字段必须在此登记，否则真库永远缺这一列
                sync_conn.execute(text("ALTER TABLE chunks ADD COLUMN grams TEXT"))
                logger.info("SQLite 迁移: 已为 chunks 表添加 grams 列")
            if "chunk_rowid" not in chunk_cols:
                # 整数 rowid：FTS5 外部内容表的 content_rowid 必须指向它。
                # VARCHAR 主键会被 SQLite 当成 rowid 的别名，导致 JOIN 对不上
                # 而静默返回 0 条（见 models/chunk.py 的说明）。
                sync_conn.execute(text("ALTER TABLE chunks ADD COLUMN chunk_rowid INTEGER"))
                sync_conn.execute(
                    text(
                        "UPDATE chunks SET chunk_rowid = ("
                        "  SELECT COUNT(*) FROM chunks c2 "
                        "   WHERE c2.note_id < chunks.note_id "
                        "      OR (c2.note_id = chunks.note_id AND c2.[index] <= chunks.[index])"
                        ")"
                    )
                )
                sync_conn.execute(
                    text("CREATE UNIQUE INDEX IF NOT EXISTS ix_chunks_chunk_rowid ON chunks (chunk_rowid)")
                )
                logger.info("SQLite 迁移: 已为 chunks 表添加 chunk_rowid 列并回填")
            # 回填 bigram 切词结果（FTS5 索引读取这一列）
            #
            # 幂等：只处理 grams 为空的行。切词在 Python 侧完成 ——
            # SQL 里做相邻字符滑窗既不可读也易错，而这里是**一次性回填**，
            # 不在热路径上（chunks 只在清洗完成时重建）。
            #
            # ⚠️ 只回填 `grams` **不够**（2026-11-23 任务 C）：`chunks_fts` 是
            # 外部内容表（`content='chunks'`），倒排索引是**独立**的一份数据。
            # 只把 `grams` 补上有两个后果：
            #   ① 倒排仍是旧的 ⇒ 搜不到新补的这批词；
            #   ② 而且看不出坏了 —— `grams` 有值、`--verify` 全绿、`SELECT ...
            #      FROM chunks_fts WHERE grams MATCH ...` 却返回 0 条。
            # 回填的行数因此要交给 `init_db()`，由它在虚拟表建好之后 rebuild
            # （顺序原因见本函数 docstring 的 Returns）。
            try:
                pending = sync_conn.execute(
                    text("SELECT rowid, content FROM chunks WHERE grams IS NULL OR grams = '' LIMIT 5000")
                ).fetchall()
                if pending:
                    sync_conn.execute(
                        text("UPDATE chunks SET grams = :g WHERE rowid = :r"),
                        [{"g": _bigrams_for_migration(row[1] or ""), "r": row[0]} for row in pending],
                    )
                    outcome["grams_backfilled"] = len(pending)
                    logger.info("SQLite 迁移: 已回填 %d 条 chunks.grams（稍后重建 chunks_fts 倒排）", len(pending))
            except Exception as exc:
                logger.warning("回填 chunks.grams 失败（不影响启动）: %s", exc)

        # ---- task_runs.metadata：任务级账本（2026-11-23，AI 审计 §14.3 缺陷 3）----
        #
        # `shortfall` 此前唯一落点是 `quiz_items.metadata`（逐行），任务表里
        # 15 条出题任务全 `succeeded`、`error` 为空 ⇒ 从任务表看不出任何"填不满"，
        # 28 个批次只能靠 `(note_id, batch)` 从行上重拼。现在批次摘要写这一列。
        #
        # ⚠️ 双路径必须**逐列等价**（本仓已因这一点踩过坑：`quiz_items.is_shadow`
        # 老库 `NOT NULL DEFAULT 0` / 全新库 `NOT NULL` 无默认 ⇒ 裸 INSERT 在开发库炸、
        # 在生产库成功）。这里刻意**不加** DEFAULT / NOT NULL，与 ORM 侧
        # `mapped_column("metadata", JSON, nullable=True)` 完全一致 ——
        # `create_all` 建的 `type=JSON, notnull=0, dflt=None` 与本 DDL 逐列相同，
        # 由 `tests/test_understand_tasks.py` 的"两条路等价"用例钉住。
        if "task_runs" in table_names:
            task_run_cols = {c["name"] for c in inspector.get_columns("task_runs")}
            if "metadata" not in task_run_cols:
                sync_conn.execute(text("ALTER TABLE task_runs ADD COLUMN metadata JSON"))
                logger.info("SQLite 迁移: 已为 task_runs 表添加 metadata 列")

        # ---- 孤儿数据检查（只报告，不删除）----
        # 历史上此处会无条件 DELETE 孤儿行。两个问题：
        # 1) 它在**每个进程启动时**执行，是一条不可回退的数据删除；
        # 2) review_logs 是用户最不可再生的学习记录（唯一的记忆强度证据），
        #    把「quiz_id 指向的题目已不存在」的历史记录当作垃圾删除，
        #    等于在用户重新生成题目后销毁他的复习历史。
        # 现改为**只统计并告警**。确需清理时由运维显式运行 scripts/ 下的脚本。
        # 所有语句的表名/列名均为代码内硬编码白名单，整条 SQL 写死。
        # (查询语句, 目标表, 孤儿字段, 父表名)
        orphan_checks = [
            (
                "SELECT COUNT(*) FROM review_logs WHERE quiz_id IS NOT NULL AND quiz_id NOT IN (SELECT id FROM quiz_items)",
                "review_logs",
                "quiz_id",
                "quiz_items",
            ),
            (
                "SELECT COUNT(*) FROM review_logs WHERE note_id IS NOT NULL AND note_id NOT IN (SELECT id FROM notes)",
                "review_logs",
                "note_id",
                "notes",
            ),
            (
                "SELECT COUNT(*) FROM quiz_items WHERE card_id IS NOT NULL AND card_id NOT IN (SELECT id FROM knowledge_cards)",
                "quiz_items",
                "card_id",
                "knowledge_cards",
            ),
            (
                "SELECT COUNT(*) FROM quiz_items WHERE note_id IS NOT NULL AND note_id NOT IN (SELECT id FROM notes)",
                "quiz_items",
                "note_id",
                "notes",
            ),
            (
                "SELECT COUNT(*) FROM knowledge_cards WHERE note_id IS NOT NULL AND note_id NOT IN (SELECT id FROM notes)",
                "knowledge_cards",
                "note_id",
                "notes",
            ),
            (
                "SELECT COUNT(*) FROM card_relations WHERE card_id_1 IS NOT NULL AND card_id_1 NOT IN (SELECT id FROM knowledge_cards)",
                "card_relations",
                "card_id_1",
                "knowledge_cards",
            ),
            (
                "SELECT COUNT(*) FROM card_relations WHERE card_id_2 IS NOT NULL AND card_id_2 NOT IN (SELECT id FROM knowledge_cards)",
                "card_relations",
                "card_id_2",
                "knowledge_cards",
            ),
        ]

        for sql, table, col, parent_table in orphan_checks:
            if table not in table_names or parent_table not in table_names:
                continue
            count = sync_conn.execute(text(sql)).scalar() or 0
            if count > 0:
                logger.warning(
                    "孤儿数据检查: %s 表有 %d 条 %s 指向不存在的 %s（未删除，仅报告）",
                    table,
                    count,
                    col,
                    parent_table,
                )

        # note_projects 标签关联表：清理指向不存在笔记或项目的孤儿行
        # （纯关联表，删除孤儿行无信息损失，且不影响学习记录，保持原行为）
        if "note_projects" in table_names:
            result = sync_conn.execute(
                text(
                    "DELETE FROM note_projects WHERE note_id NOT IN (SELECT id FROM notes) "
                    "OR project_id NOT IN (SELECT id FROM projects)"
                )
            )
            if result.rowcount > 0:
                logger.info(f"孤儿数据清理: 从 note_projects 中清理了 {result.rowcount} 条标签孤儿记录")

        # ---- card_relations：唯一索引 + 可选去重（见 §2.6 M-3） ----
        # 键必须与去重口径严格一致，否则会出现「去重认为不同组、建索引时却冲突」
        # 的经典错配：旧代码 GROUP BY 含 status，而唯一索引只有 4 列（漏 status），
        # 于是存在同对卡片不同 status 的行时索引创建必然抛 UNIQUE 失败，
        # 且该异常被下面的 except 吞成一条 warning —— 致使这条唯一约束
        # 在生产**可能压根不存在**，而所有依赖它的去重防护（F-01/F-17）形同虚设。
        #
        # 现统一为 5 列口径：(user_id, card_id_1, card_id_2, relation_type, status)。
        # 去重是破坏性删除，改为仅在显式放行时执行；索引创建是无损的，始终执行。
        if "card_relations" in table_names:
            if _destructive_migration_allowed():
                logger.warning("检测到 ENGRAMNOTE_ALLOW_DESTRUCTIVE_MIGRATION，执行 card_relations 同键去重")
                # ⚠️ 2026-11-18 隔离审计：SQL 的 GROUP BY 把 **NULL 归成同一组**，
                # 而"悬挂关系"（某一端 card_id 为 NULL）是合法的历史数据 ——
                # 实测真库 16 条里会被删掉 14 条。所以：
                #   1. 只在两端都非 NULL 时判同键；
                #   2. 不再自动 DELETE，只**列出**待删清单（删除交给人工）。
                rows = sync_conn.execute(
                    text(
                        """
                    SELECT id FROM card_relations
                     WHERE card_id_1 IS NOT NULL AND card_id_2 IS NOT NULL
                       AND id NOT IN (
                        SELECT MIN(id) FROM card_relations
                         WHERE card_id_1 IS NOT NULL AND card_id_2 IS NOT NULL
                        GROUP BY user_id, card_id_1, card_id_2, relation_type, status
                    )
                    """
                    )
                ).fetchall()
                if rows:
                    sample = [r[0] for r in rows[:10]]
                    logger.warning(
                        "card_relations 同键重复 %d 行（**未删除**，请人工确认）：样例 %s",
                        len(rows),
                        sample,
                    )
                else:
                    logger.info("card_relations 无同键重复（已排除 card_id 为 NULL 的悬挂关系）")
            else:
                dup = (
                    sync_conn.execute(
                        text(
                            """
                    SELECT COUNT(*) FROM (
                        SELECT 1 FROM card_relations
                         WHERE card_id_1 IS NOT NULL AND card_id_2 IS NOT NULL
                        GROUP BY user_id, card_id_1, card_id_2, relation_type, status
                        HAVING COUNT(*) > 1
                    )
                    """
                        )
                    ).scalar()
                    or 0
                )
                if dup:
                    logger.warning(
                        "card_relations 存在 %d 组同键重复（未删除；如需清理请设置 "
                        "ENGRAMNOTE_ALLOW_DESTRUCTIVE_MIGRATION=1 后重启）",
                        dup,
                    )

            # 幂等建唯一索引（5 列，与上面的 GROUP BY 口径一致）
            try:
                # 先看它在不在：`CREATE UNIQUE INDEX IF NOT EXISTS` 不告诉我们
                # 到底建没建，而**每次进程启动**都会跑一遍 init_db()。
                # 2026-11-07 的日志统计：这一条 INFO 在 2 个月里出现 **6460** 次
                # （每个进程每次启动一条），是仅次于访问日志的第二大噪音源，
                # 会把真正的迁移信息淹掉。幂等命中降 DEBUG，真建了才 INFO。
                # ⚠️ 2026-11-18 隔离审计：`IF NOT EXISTS` 在"索引已存在但**列不同**"时
                # 什么都不做。实测真库那个索引只有 4 列（缺 status）⇒ 防护形同虚设，
                # 而日志永远不会报出来。所以要比对列集，不一致就重建。
                wanted = ["user_id", "card_id_1", "card_id_2", "relation_type", "status"]
                existing_cols = [
                    r[2] for r in sync_conn.execute(text("PRAGMA index_info('uq_card_relations_pair_type')")).fetchall()
                ]
                if existing_cols and existing_cols != wanted:
                    logger.warning(
                        "card_relations 唯一索引列集不符（现有 %s，期望 %s）→ 重建",
                        existing_cols,
                        wanted,
                    )
                    sync_conn.execute(text("DROP INDEX IF EXISTS uq_card_relations_pair_type"))
                    existing_cols = []

                sync_conn.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_card_relations_pair_type "
                        "ON card_relations (user_id, card_id_1, card_id_2, relation_type, status) "
                        # 部分索引：排除 NULL 端，否则悬挂关系会互相冲突、索引建不起来
                        "WHERE card_id_1 IS NOT NULL AND card_id_2 IS NOT NULL"
                    )
                )
                if existing_cols == wanted:
                    logger.debug("SQLite 迁移: card_relations 唯一索引已存在且列集正确")
                else:
                    logger.info("SQLite 迁移: card_relations 唯一索引已按 5 列重建")
            except Exception as e:
                # 不静默：索引缺失会让重复关系防护失效，必须显式告警
                logger.error("创建 card_relations 唯一索引失败（重复关系防护未生效，请人工处理）: %s", e)

    await conn.run_sync(_do_migrate)
    return int(outcome["grams_backfilled"])


def _acquire_schema_lock(lock_handle) -> None:
    """
    获取跨平台文件锁（阻塞直到获得）

    POSIX 使用 fcntl.flock(LOCK_EX)，Windows 使用 msvcrt.locking。
    用于序列化多实例（API + Celery worker/beat）并发触碰 SQLite schema，
    避免同时重建悬挂引用表导致的崩溃或数据丢失。
    """
    import os

    if os.name == "nt":
        import msvcrt
        import time

        # msvcrt.locking 要求锁定区域存在，先确保文件至少 1 字节
        lock_handle.seek(0, os.SEEK_END)
        if lock_handle.tell() == 0:
            lock_handle.write(b"\0")
            lock_handle.flush()
        # LK_NBLCK 非阻塞尝试 + 短等待，模拟 fcntl 的阻塞语义
        while True:
            lock_handle.seek(0)
            try:
                msvcrt.locking(lock_handle.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                time.sleep(0.1)
    else:
        import fcntl

        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)


def _release_schema_lock(lock_handle) -> None:
    """释放 _acquire_schema_lock 获取的跨平台文件锁"""
    import os

    if os.name == "nt":
        import msvcrt

        lock_handle.seek(0)
        msvcrt.locking(lock_handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


async def _rebuild_dangling_tables() -> None:
    """
    回收站悬挂引用改造：把 5 张表的外键端改为可空 + ON DELETE SET NULL

    涉及表：card_relations（card_id_1/2）、note_material_links（两端）、
    knowledge_cards（note_id）、quiz_items（note_id）、review_logs（note_id）。

    SQLite 不支持 ALTER COLUMN / 修改外键，必须"建新表 → 拷数据 → 改名"重建；
    而 PRAGMA foreign_keys 是连接级开关且不能在事务内切换，故此函数用独立的
    raw sqlite3 连接执行。

    ⚠️ **已从启动路径移除**（见 init_db 的说明）：本函数会 DROP 业务表，
    原先在 API / worker / beat 三个进程启动时都会执行，任意中断都可能丢数据。
    现在只有在显式设置 ENGRAMNOTE_ALLOW_DESTRUCTIVE_MIGRATION=1 时才执行，
    供一次性升级使用；未设置时仅**探测并告警**，不做任何修改。

    幂等：通过 PRAGMA table_info 检测探测列 notnull，已符合新 schema 则跳过。
    内存库（测试场景）无法跨连接访问，直接跳过——内存库必为 create_all 新建，天然新 schema。
    """
    import sqlite3
    from urllib.parse import unquote, urlparse

    from sqlalchemy.dialects import sqlite as sqlite_dialect
    from sqlalchemy.schema import CreateIndex, CreateTable

    # `Base.metadata` 只包含**已被导入**的模型的表。本模块从不导入
    # `app.models`，因此在独立脚本里调用本函数时 metadata 可能是空的，
    # 表现为 `KeyError: 'review_logs'`（本轮实测踩到，且异常发生在
    # 事务开始前、DROP 之前，所以没有造成数据损失）。
    from . import models  # noqa: F401 — 副作用导入，注册全部表定义

    allowed = _destructive_migration_allowed()

    # 解析 SQLite 文件路径（sqlite+aiosqlite:///path）
    # 使用 settings.get_database_url() 而非模块级 database_url，以适配
    # 运行时（如测试）重建 settings 后数据库路径发生变化的场景。
    db_url = settings.get_database_url()
    db_file = unquote(urlparse(db_url.replace("+aiosqlite", "")).path or "")
    if not db_file or db_file == ":memory:":
        return
    # Windows 下 urlparse 可能把盘符放进 netloc（//d:/x.db 形式）
    if not db_file.startswith("/"):
        netloc = urlparse(db_url.replace("+aiosqlite", "")).netloc
        if netloc:
            db_file = netloc + urlparse(db_url.replace("+aiosqlite", "")).path

    # (表名, 探测列, 探测种类)
    #
    # 探测种类：
    # - `"notnull"`：探测列 `notnull=1` 视为旧 schema 需重建。
    # - `"not_pk"`：探测列**不是主键**视为旧 schema 需重建（i18n 阶段 5 补）。
    #
    # `review_logs.quiz_id` 是阶段 3.12（卡片可直接复习）引入的变更：
    # 卡片级复习没有题目，因此该列必须可空。
    # SQLite 不能直接 `ALTER COLUMN ... DROP NOT NULL`，只能重建表 ——
    # 正好复用本函数已有的"按 metadata 生成 DDL → 拷数据 → 换名"机制，
    # 它天然会让重建后的表带上新的 nullable 约束。
    #
    # `chunks.chunk_rowid`（2026-10-20 补）—— 见下面 `chunks` 那一项的注释。
    targets = (
        ("card_relations", "card_id_1", "notnull"),
        ("note_material_links", "personal_note_id", "notnull"),
        ("knowledge_cards", "note_id", "notnull"),
        ("quiz_items", "note_id", "notnull"),
        ("review_logs", "note_id", "notnull"),
        ("review_logs", "quiz_id", "notnull"),
        ("chunks", "chunk_rowid", "not_pk"),
    )

    # 重建时**不参与拷贝**的列：交给 SQLite 重新生成。
    #
    # `chunks.chunk_rowid` 必须是自增主键 —— 若把旧值一起拷过去，
    # 它就不再是"由 SQLite 分配的 rowid"，重建的意义（让该列成为
    # rowid 别名）会落空。
    REGENERATED_COLUMNS = {"chunks": ("chunk_rowid",)}

    def _column_probe(conn, table: str, probe_col: str, kind: str) -> bool:
        """探测该表是否为旧 schema（True = 需要重建）"""
        # PRAGMA 不接受绑定参数；table 来自硬编码表名清单，非用户输入
        rows = list(conn.execute(f"PRAGMA table_info({table})"))  # nosemgrep
        if not rows:
            return False
        if kind == "notnull":
            for row in rows:
                if row[1] == probe_col:
                    return bool(row[3])
            return False
        # "not_pk"：PRAGMA table_info 的第 6 列（索引 5）是主键序号，
        # 0 = 不是主键，>0 = 是主键（复合主键时是它的位置）
        for row in rows:
            if row[1] == probe_col:
                return not row[5]
        return False

    # 未放行时：只探测旧 schema 并告警，绝不修改任何数据
    if not allowed:
        try:
            probe = sqlite3.connect(db_file)
            try:
                stale = []
                for table, probe_col, kind in targets:
                    if _column_probe(probe, table, probe_col, kind):
                        stale.append(f"{table}.{probe_col}")
            finally:
                probe.close()
            if stale:
                logger.error(
                    "检测到旧 schema 表需要重建（%s），但破坏性迁移未放行 —— 本次启动不做任何修改。"
                    "如需升级：先备份数据库，再设置 ENGRAMNOTE_ALLOW_DESTRUCTIVE_MIGRATION=1 重启一次。",
                    stale,
                )
        except Exception as e:
            logger.warning("旧 schema 探测失败（忽略）: %s", e)
        return

    logger.warning("检测到 ENGRAMNOTE_ALLOW_DESTRUCTIVE_MIGRATION，执行破坏性表重建")

    # 跨进程文件锁：API 与 Celery worker/beat 可能同时启动并各自执行 init_db，
    # 并发重建悬挂引用表会互相 DROP/ALTER 导致数据丢失或崩溃，故以
    # data/db/.schema-lock 串行化重建；锁内重放探测（双检）确保等待期间
    # 他人已完成重建时不再重复重建。
    from .config import DB_DIR

    lock_path = DB_DIR / ".schema-lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    with open(lock_path, "a+b") as lock_handle:
        _acquire_schema_lock(lock_handle)
        try:
            raw = sqlite3.connect(db_file)
            try:
                raw.execute("PRAGMA foreign_keys=OFF")

                # 双检：锁内重放探测，避免等待锁期间已被其他实例重建而重复执行
                #
                # 必须**去重**：同一张表可能因为多个探测列未达标而出现多次
                # （例如 review_logs 的 note_id 与 quiz_id 都不满足）。
                # 不去重会对同一张表连续重建两次，第二次必然在
                # `CREATE TABLE ...temp` 或 `DROP TABLE` 处报错。
                todo = list(dict.fromkeys(t for t, probe, kind in targets if _column_probe(raw, t, probe, kind)))
                if not todo:
                    return

                logger.info("SQLite 迁移: 检测到旧 schema，开始重建悬挂引用表: %s", todo)
                missing = [t for t in todo if t not in Base.metadata.tables]
                if missing:
                    raise RuntimeError(f"metadata 中缺少表定义 {missing} —— 请在导入 app.models 后调用本函数")
                raw.execute("BEGIN")
                try:
                    for table_name in todo:
                        table = Base.metadata.tables[table_name]
                        temp_name = f"{table_name}__trash_rebuild"

                        # 用 SQLAlchemy 按 metadata 生成与 create_all 完全一致的 DDL
                        create_ddl = str(CreateTable(table).compile(dialect=sqlite_dialect.dialect())).strip()
                        create_ddl = create_ddl.replace(f"CREATE TABLE {table_name}", f'CREATE TABLE "{temp_name}"', 1)

                        col_list = ", ".join(f'"{c.name}"' for c in table.columns)
                        # DDL 不接受绑定参数；temp_name/table_name 来自 SQLAlchemy metadata，非用户输入
                        raw.execute(f'DROP TABLE IF EXISTS "{temp_name}"')  # nosemgrep
                        raw.execute(create_ddl)
                        # 自增列**不拷贝**：交给 SQLite 重新分配（见 REGENERATED_COLUMNS）
                        skip = set(REGENERATED_COLUMNS.get(table_name, ()))
                        copy_cols = [c.name for c in table.columns if c.name not in skip]
                        if skip:
                            copy_list = ", ".join(f'"{n}"' for n in copy_cols)
                            # 表/列名来自 metadata，非用户输入；绑定参数只能绑值不能绑标识符
                            raw.execute(  # nosemgrep
                                f'INSERT INTO "{temp_name}" ({copy_list}) SELECT {copy_list} FROM "{table_name}"'
                            )
                        else:
                            # 同上，标识符不可参数化
                            raw.execute(  # nosemgrep
                                f'INSERT INTO "{temp_name}" ({col_list}) SELECT {col_list} FROM "{table_name}"'
                            )
                        # DDL + metadata 标识符
                        raw.execute(f'DROP TABLE "{table_name}"')  # nosemgrep
                        # DDL + metadata 标识符
                        raw.execute(f'ALTER TABLE "{temp_name}" RENAME TO "{table_name}"')  # nosemgrep
                        # 旧索引随 DROP TABLE 消失，按 metadata 重建
                        for idx in table.indexes:
                            raw.execute(str(CreateIndex(idx).compile(dialect=sqlite_dialect.dialect())))
                    raw.execute("COMMIT")
                except Exception:
                    raw.execute("ROLLBACK")
                    raise

                # 一致性校验：FK 违规仅告警（重建按原数据原样拷贝，理论上不会出现）
                violations = raw.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    logger.warning("悬挂引用表重建后 FK 校验异常（保留数据，仅告警）: %s", violations[:5])

                # ⚠️ `chunks` 重建后**必须**重建 FTS 索引
                #
                # `chunks_fts` 是 FTS5 **外部内容表**（`content='chunks'`，
                # `content_rowid='chunk_rowid'`），它的倒排索引里存的是
                # `chunk_rowid` 的值。而重建把这一列交给了 SQLite 重新分配
                # （见 `REGENERATED_COLUMNS`），旧值全部作废 ——
                # 不重建就会得到"索引里有一批 rowid，内容表里没有对应行"，
                # 表现为检索**静默返回 0 条**（`models/chunk.py:111-118` 记的
                # 就是这一类最难排查的缺陷）。
                #
                # 官方 `'rebuild'` 是外部内容表唯一可靠的同步方式
                # （逐条同步的几种写法都实测失败，见 `fts_search_service.reindex_note`）。
                # 放在事务**提交之后**：`rebuild` 会整表重读 `chunks`，
                # 必须在数据已经落定的状态下做。
                if "chunks" in todo:
                    try:
                        raw.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
                        n_fts = raw.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0]
                        n_chunks = raw.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
                        if n_fts != n_chunks:
                            logger.error(
                                "chunks 重建后 FTS 行数不一致: chunks_fts=%s chunks=%s "
                                "—— 词法检索可能不完整，请运行 scripts/ 下的重建脚本",
                                n_fts,
                                n_chunks,
                            )
                        else:
                            logger.info("SQLite 迁移: chunks 重建后已重建 FTS 索引（%d 行）", n_fts)
                    except Exception as exc:
                        logger.error(
                            "chunks 重建后 FTS 索引重建失败: %s —— "
                            "词法检索会退化，请手工执行 "
                            "`INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')`",
                            exc,
                        )

                logger.info("SQLite 迁移: 悬挂引用表重建完成")
            finally:
                try:
                    raw.execute("PRAGMA foreign_keys=ON")
                finally:
                    raw.close()
        finally:
            _release_schema_lock(lock_handle)


if __name__ == "__main__":
    pass
