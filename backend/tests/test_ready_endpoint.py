"""阶段 0.10：`/ready` 就绪端点与队列深度

## 这份测试要证明什么

`/health` 早就存在了，再加一个"也返回 ok 的端点"没有任何价值。这份测试盯的是
**两者的分工真的成立**（这也是计划里 0.10 与"队列深度"并列的原因）：

| 要证明的事 | 对应测试 |
|---|---|
| 一切正常 → 200 ready | `test_ready_when_database_is_usable` |
| 数据库**连不上** → 503（不是 500，更不是 ok） | `test_not_ready_when_database_is_unreachable` |
| 连得上但 **schema 没就绪** → 503 | `test_not_ready_when_schema_is_missing` |
| 503 响应不泄露库路径/异常文本 | `test_not_ready_does_not_leak_internals` |
| 队列深度字段存在、类型正确 | `test_queue_shape_is_stable` |
| 深度与 `task_runs` 的真实行数一致 | `test_task_run_counts_are_reported` |
| broker 积压被计入，**控制消息不算** | `test_broker_backlog_counts_only_real_queue_messages` |
| Redis 后端如实报"测不到"（None）而不是 0 | `test_redis_backend_reports_unknown_depth` |
| **忙 ≠ 坏**：积压不改变状态码 | `test_deep_backlog_does_not_flip_readiness` |
| 数据库挂了时 `/health` 仍 200（存活探针不引发重启风暴） | `test_health_is_unaffected_by_database_outage` |

## 为什么用 ASGITransport 而不是 TestClient

本文件的用例大多是 `async`（要自己往 `test_db` 里写行）：`TestClient` 是同步的，
在 async 用例里调用它会阻塞事件循环、并引入第二个事件循环里跑数据库的风险。
进程内 ASGI 传输是**同一个**事件循环，且不发真实网络请求（conftest 的网络守卫
把 `ASGITransport` 明确列为进程内传输）。
"""

import re
import uuid
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import Settings

#: 断言 503 响应体里不得出现的片段（都是"实现细节"，不是给探针看的东西）
_LEAKY_FRAGMENTS = (
    "engramnote.db",
    "D:\\",
    "sqlite3",
    "RuntimeError",
    "unable to open",
    "SELECT",
)


def _client() -> AsyncClient:
    """进程内 ASGI 客户端（不起服务、不占端口、不外呼）"""
    from app.main import app

    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


def _unreachable_session_factory():
    """模拟"数据库连不上"：**不碰任何文件**，只是让会话工厂抛异常

    刻意不改 `DATABASE_URL`、不去动真实库：就绪探针的失败路径必须能
    在不制造任何数据损坏的前提下被验证（真实库是用户数据）。
    """
    raise RuntimeError("simulated outage: unable to open database file")


async def _seed_task_runs(session_factory, statuses) -> None:
    """往 `task_runs` 里写若干行（只为了给深度一个可数的分母）"""
    from app.models.task_run import TaskRun

    async with session_factory() as session:
        for status in statuses:
            session.add(
                TaskRun(
                    task_id=f"ready-test-{uuid.uuid4().hex[:12]}",
                    task_name="app.tasks.convert_tasks.convert_document_task",
                    status=status,
                )
            )
        await session.commit()


async def _seed_chunks(
    session_factory,
    *,
    embedded: int,
    pending: int,
    model: str | None = None,
    dim: int | None = None,
    note_id: str | None = None,
    start_index: int = 0,
) -> None:
    """往 `chunks` 里写 `embedded` 条已嵌入 + `pending` 条未嵌入的行

    需要先有 user + note（按依赖顺序显式插入，理由同 `test_chunks.py` 的同一手法）。
    这个分母是这条测试的**核心**：只有"已嵌入的不算进积压"才能证明
    `pending_embeddings` 数的是待补向量，而不是 chunk 总数。

    `model` / `dim` / `note_id` / `start_index` 是 2026-10-21（D2-①）加的，
    默认值与旧行为一致：调用两次时给不同的 `note_id` + `start_index`，
    就能造出"库里混着两种模型"的状态（`/ready` 的 `degraded` 判据就是它）。
    """
    import uuid as _uuid

    from sqlalchemy import insert

    from app.models.chunk import Chunk, pack_vector
    from app.models.note import Note, NoteStatus, SourceType
    from app.models.user import User

    uid = str(_uuid.uuid4())
    nid = note_id or str(_uuid.uuid4())
    async with session_factory() as db:
        await db.execute(
            insert(User).values(
                id=uid,
                email=f"{uid[:8]}@example.com",
                username=f"u{uid[:8]}",
                hashed_password="x",
                is_active=True,
            )
        )
        await db.execute(
            insert(Note).values(
                id=nid,
                user_id=uid,
                title=f"笔记 {nid[:6]}",
                source_type=SourceType.pdf.value,
                status=NoteStatus.cleaned.value,
            )
        )
        for i in range(embedded + pending):
            has = i < embedded
            db.add(
                Chunk(
                    user_id=uid,
                    note_id=nid,
                    index=start_index + i,
                    content=f"chunk {i}",
                    char_start=i,
                    char_end=i + 1,
                    line_start=i,
                    line_end=i,
                    char_count=1,
                    has_embedding=has,
                    # 已嵌入的行带上模型与维度（`/ready` 的向量快照读的就是这两列）
                    embedding_model=model if has else None,
                    embedding_dim=dim if has else None,
                    # 2026-11-23：**真的**带上向量字节。`checks.chunks_missing_embedding`
                    # 的判据是 `has_embedding=0 OR embedding IS NULL` —— 只置
                    # `has_embedding=True` 而 `embedding` 仍为 NULL 的"已嵌入"行会被
                    # （正确地）算成缺向量，那会让本类的用例互相污染。
                    embedding=pack_vector([0.1, 0.2]) if has else None,
                )
            )
        await db.commit()


def _pin_broker(monkeypatch, tmp_path: Path, *, backend: str = "local") -> Path:
    """把 broker 目录钉到 `tmp_path`，并固定 broker 后端

    `get_celery_broker_dir()` 的唯一来源是 `config.DATA_DIR`，所以把 DATA_DIR
    指到临时目录即可 —— 比伪造一个 Settings 实例更接近真实路径
    （测试要验证的正是"真实实现怎么数这个目录"）。

    Returns:
        broker 目录（已创建）
    """
    import app.config as config_mod
    import app.main as main_mod

    monkeypatch.setattr(config_mod, "DATA_DIR", tmp_path)
    cfg = Settings(
        app_env="prod",
        debug=False,
        jwt_secret_key="ready-test-key",
        celery_backend=backend,
    )
    # 就绪端点自己调 `get_settings()`（而不是复用 import 时冻结的模块属性），
    # 所以这里patch 的是 app.main 里的那个名字
    monkeypatch.setattr(main_mod, "get_settings", lambda: cfg)

    broker_dir = tmp_path / "celery" / "broker"
    broker_dir.mkdir(parents=True, exist_ok=True)
    return broker_dir


@pytest.mark.asyncio
class TestReadinessWithHealthyDatabase:
    async def test_ready_when_database_is_usable(self, test_db, tmp_path, monkeypatch):
        """★ 一切正常：200 + ready，数据库检查为 ok

        ⚠️ 2026-11-25 起 `status` 是三态（`ready` / `warning` / `not_ready`），
        而 `warning` 由 `checks` 里**任何一项非 ok** 触发。所以"全绿"这条用例
        必须把模型选择记录钉成**未降级**：否则它读的是仓库里那份真实落盘记录
        （此刻正是 `degraded:true`），于是"一切正常"的前提不成立 ——
        那正是这次审计的现场，见 `test_backlog_is_a_warning_not_a_failure`。
        """
        _ModelStateFixture.pin(monkeypatch, tmp_path)
        _ModelStateFixture.write(
            degraded=False,
            effective_model="BAAI/bge-m3",
            reason_code="ok",
            reason="可用内存 6.2GB ≥ 阈值 4.0GB，载入主模型 BAAI/bge-m3",
            available_memory_gb=6.2,
        )
        _pin_settings(monkeypatch)

        async with _client() as client:
            resp = await client.get("/ready")

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "ready"
        assert body["checks_warnings"] == 0, body["checks_summary"]
        assert "3/3 项 ok" in body["checks_summary"], body["checks_summary"]
        assert body["database"] == {"status": "ok", "reason": None}
        assert body["app"], "响应里没有应用名（与 /health 的字段对齐）"

    async def test_queue_shape_is_stable(self, test_db):
        """队列深度必须**存在且形状固定**（探针/看板靠字段名取值）"""
        async with _client() as client:
            body = (await client.get("/ready")).json()

        queue = body["queue"]
        assert set(queue) == {"depth", "running", "pending", "source"}, queue
        assert queue["depth"] is None or isinstance(queue["depth"], int)
        assert isinstance(queue["running"], int), "库已答话时 running 必须是数字（空表即 0）"
        assert isinstance(queue["pending"], int), "库已答话时 pending 必须是数字（空表即 0）"
        assert isinstance(queue["source"], str) and queue["source"]

    async def test_task_run_counts_are_reported(self, test_db):
        """★ 深度不是装饰：`task_runs` 里有几行在执行/在等，就要报几"""
        from app.models.task_run import TaskStatus

        await _seed_task_runs(
            test_db,
            [
                TaskStatus.running,
                TaskStatus.running,
                TaskStatus.pending,
                # 终态不计入"在跑"：已结束的任务不是积压
                TaskStatus.succeeded,
                TaskStatus.failed,
            ],
        )

        async with _client() as client:
            body = (await client.get("/ready")).json()

        assert body["queue"]["running"] == 2, body
        assert body["queue"]["pending"] == 1, body

    async def test_empty_table_reports_zero_not_unknown(self, test_db):
        """空表 = 0，不是"测不到"：把二者混起来，监控上就分不清
        "没有任务"与"指标坏了"
        """
        async with _client() as client:
            body = (await client.get("/ready")).json()

        assert body["queue"]["running"] == 0
        assert body["queue"]["pending"] == 0

    async def test_index_backlog_shape_is_stable(self, test_db):
        """索引积压必须**存在且形状固定**（看板靠字段名取值）

        ⚠️ 2026-10-21（D2-①）新增三个字段：`vector_models` / `vector_dims` /
        `degraded` —— 它们回答"库里现在的向量到底是谁算的"。
        这条断言因此从两字段扩到五字段（形状固定这条约定没变，
        变的是"固定成什么形状"）。
        """
        async with _client() as client:
            body = (await client.get("/ready")).json()

        index = body["index"]
        assert set(index) == {
            "pending_embeddings",
            "source",
            "vector_models",
            "vector_dims",
            "degraded",
        }, index
        assert isinstance(index["pending_embeddings"], int), "库已答话时必须是数字（空表即 0）"
        assert isinstance(index["source"], str) and index["source"]
        # 空表：模型/维度分布是空字典（"一条向量都没有"是**已知**，不是"测不到"）
        assert index["vector_models"] == {}, index["vector_models"]
        assert index["vector_dims"] == {}, index["vector_dims"]
        assert index["degraded"] is False, "空库不是降级（还没有向量 ≠ 混了模型）"

    async def test_vector_model_snapshot_reports_what_is_actually_in_the_db(self, test_db):
        """★ 向量模型快照读的是**库里的既成事实**（D2-①）

        为什么必须有它：`EmbeddingService` 在可用内存不足时会**静默降级**
        （bge-m3 1024 维 → bge-small-zh 512 维），而那次降级**只在日志里留一行
        WARNING** —— 界面上完全无感（走查报告附录 C.1 实测触发过一次）。

        这条用例造出"库里混着两种模型"的状态，断言 `/ready` 能报出来。
        判据是**从 `embedding_model` / `embedding_dim` 两列读**，不是读配置 ——
        算向量的进程是 worker，`/ready` 跑在 API 进程，配置值在这里答不了。
        """
        await _seed_chunks(test_db, embedded=2, pending=0, model="BAAI/bge-m3", dim=1024)
        await _seed_chunks(
            test_db,
            embedded=1,
            pending=0,
            model="BAAI/bge-small-zh-v1.5",
            dim=512,
            note_id="n2",
            start_index=100,
        )

        async with _client() as client:
            body = (await client.get("/ready")).json()

        index = body["index"]
        assert index["vector_models"] == {"BAAI/bge-m3": 2, "BAAI/bge-small-zh-v1.5": 1}, index
        assert index["vector_dims"] == {"1024": 2, "512": 1}, index
        assert index["degraded"] is True, (
            "库里混着两种模型/维度却没报 degraded —— 跨模型余弦相似度没有意义，这正是要暴露的状态"
        )

    async def test_single_model_is_not_reported_as_degraded(self, test_db):
        """反向断言：只有一种模型一种维度时 `degraded` 必须是 False

        没有这条，把 `degraded` 写成恒 `True` 也能让上面那条绿 ——
        而那会让这个指标失去意义（永远报警的指标等于没有指标）。
        """
        await _seed_chunks(test_db, embedded=3, pending=0, model="BAAI/bge-m3", dim=1024)

        async with _client() as client:
            body = (await client.get("/ready")).json()

        index = body["index"]
        assert index["vector_models"] == {"BAAI/bge-m3": 3}
        assert index["vector_dims"] == {"1024": 3}
        assert index["degraded"] is False, index

    async def test_index_backlog_counts_only_unembedded_chunks(self, test_db):
        """★ 积压数的是**待补向量**的行，不是 chunk 总数

        这个指标的用处就在这个分母上：2026-09-14 的取证发现，新导入的笔记
        在有人跑 `scripts/embed_chunks.py` 之前**只被 BM25 检索到**（附录 BN.4）。
        3 条已嵌入 + 2 条未嵌入必须报 2。
        """
        # 2026-11-16 第三轮审计：待补判据已纳入模型比对，已嵌入行必须带上
        # 与配置一致的模型名，否则会被正确算成"模型不符 ⇒ 待补"（5 而不是 2）。
        from app.config import get_settings

        await _seed_chunks(test_db, embedded=3, pending=2, model=get_settings().embedding_model)

        async with _client() as client:
            body = (await client.get("/ready")).json()

        assert body["index"]["pending_embeddings"] == 2, body["index"]
        # 2026-11-16 第三轮审计：来源码随「复用 _pending_counts」改为调度器口径，
        # 这样就绪探针与后台补嵌入任务看的是同一个数字（原来各说各话）。
        assert body["index"]["source"] == "pending_counts"

    async def test_index_backlog_does_not_flip_readiness(self, test_db, tmp_path, monkeypatch):
        """★ 积压是**报告项**：有积压照样 200

        与"深队列不翻转就绪"同一条判据（忙/积压 ≠ 坏）。若把它做成就绪判据，
        任何一次"刚导入还没补向量"都会让实例被判为未就绪 —— 那是把
        "检索质量暂时降级"错当成"这个实例不能干活"。

        ⚠️ 2026-11-25：`index.pending_embeddings` 仍然不参与任何判定
        （它不在 `checks` 里）；这里的 5 条缺向量也**没超过**
        `chunks_missing_embedding` 的阈值（默认 100）⇒ 顶层仍是 `ready`。
        """
        _ModelStateFixture.pin(monkeypatch, tmp_path)
        _pin_settings(monkeypatch)
        _ModelStateFixture.write(
            degraded=False,
            effective_model="BAAI/bge-m3",
            reason_code="ok",
            reason="可用内存 6.2GB ≥ 阈值 4.0GB，载入主模型 BAAI/bge-m3",
            available_memory_gb=6.2,
        )
        await _seed_chunks(test_db, embedded=0, pending=5)

        async with _client() as client:
            resp = await client.get("/ready")

        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "ready", resp.json()["checks_summary"]
        assert resp.json()["index"]["pending_embeddings"] == 5


@pytest.mark.asyncio
class TestNotReady:
    async def test_not_ready_when_database_is_unreachable(self, test_db, monkeypatch):
        """★ 数据库不可用 → 503（而不是 500：500 与"应用本身崩了"无法区分）"""
        import app.main as main_mod

        monkeypatch.setattr(main_mod, "get_session_factory", _unreachable_session_factory)

        async with _client() as client:
            resp = await client.get("/ready")

        assert resp.status_code == 503, resp.text
        body = resp.json()
        assert body["status"] == "not_ready"
        assert body["database"] == {"status": "error", "reason": "database_unavailable"}
        # 库没答话 → 行数**未知**（None），不能填 0 冒充"没有任务"
        assert body["queue"]["running"] is None
        assert body["queue"]["pending"] is None
        # 索引积压同一条原则：0 会让"没测"与"真的没有积压"长得一模一样
        assert body["index"]["pending_embeddings"] is None
        assert body["index"]["source"] == "database_unavailable"

    async def test_not_ready_when_schema_is_missing(self, test_db, tmp_path, monkeypatch):
        """★ 连得上、但表还没建 → 也是"不能干活"

        这是本项目真实踩过的形态（CI 上临时库没建表 → 所有请求 500
        `no such table`），因此就绪判据用的是**真查业务表**而不是 `SELECT 1`。
        这里连的是一个**空的临时库**（tmp_path 下），不触碰任何真实数据。
        """
        import app.main as main_mod
        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

        engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'empty.db').as_posix()}")
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        monkeypatch.setattr(main_mod, "get_session_factory", lambda: factory)
        try:
            async with _client() as client:
                resp = await client.get("/ready")
        finally:
            await engine.dispose()

        assert resp.status_code == 503, resp.text
        assert resp.json()["database"]["reason"] == "database_unavailable"

    async def test_not_ready_does_not_leak_internals(self, test_db, monkeypatch):
        """★ 无人认证的失败响应里不能有库路径、SQL、异常类名

        `/ready` 与 `/health` 一样不能要求认证（探针不会带 Token），
        因此它只能回稳定的原因码 —— 判据与 `test_error_leakage.py` 同源。
        """
        import app.main as main_mod

        def _leaky():
            raise RuntimeError(
                "unable to open database file: "
                "<REPO>\\backend\\data\\db\\engramnote.db "
                "(sqlite3.OperationalError) while executing SELECT count(*)"
            )

        monkeypatch.setattr(main_mod, "get_session_factory", _leaky)

        async with _client() as client:
            resp = await client.get("/ready")

        assert resp.status_code == 503
        for fragment in _LEAKY_FRAGMENTS:
            assert fragment not in resp.text, f"503 响应泄露了内部信息: {fragment}\n{resp.text}"

    async def test_health_is_unaffected_by_database_outage(self, test_db, monkeypatch):
        """★ `/health` 与 `/ready` 的分工：同一个故障下，一个 200、一个 503

        这是"要不要重启"与"要不要摘流量"的区别。若 `/health` 也跟着 503，
        编排器会把一次数据库抖动变成全体实例重启 —— 重启不修复数据库，
        却会打断正在执行的任务（SQLite 单写者下还会留下锁与半截事务）。
        """
        import app.main as main_mod

        monkeypatch.setattr(main_mod, "get_session_factory", _unreachable_session_factory)

        async with _client() as client:
            health = await client.get("/health")
            ready = await client.get("/ready")

        assert health.status_code == 200, "存活探针不该因为依赖挂了而失败"
        assert health.json()["status"] == "ok"
        assert set(health.json()) == {"status", "app"}, "/health 的响应体不得改动"
        assert ready.status_code == 503, "就绪探针必须反映依赖不可用"


@pytest.mark.asyncio
class TestQueueDepthFromBroker:
    """队列深度的**上半段**：broker 里还没被 worker 取走的消息

    `task_runs` 的行是 worker 接手时才建的，所以"还在排队"的那一段只能问 broker。
    这里验证的是文件系统 broker 的计数口径与 kombu 自身一致。
    """

    async def test_broker_backlog_counts_only_real_queue_messages(
        self,
        test_db,
        tmp_path,
        monkeypatch,
    ):
        """★ 只数业务队列的消息，**不数控制消息**

        broker 目录里还住着 `celery@主机.celery.pidbox.msg` 这类控制消息
        （本机真实目录里残留了 15 个）。把它们算进去会让深度凭空多出十几，
        而"指标虚高"一旦被当成基线，真正的积压就再也看不出来了。
        """
        broker = _pin_broker(monkeypatch, tmp_path)
        (broker / "313019359_aaaa1111-1111-2222-3333-444455556666.celery.msg").write_bytes(b"{}")
        (broker / "313020125_bbbb2222-1111-2222-3333-444455556666.celery.msg").write_bytes(b"{}")
        (broker / "313024671_cccc3333-1111-2222-3333-444455556666.celery@HOST.celery.pidbox.msg").write_bytes(b"{}")
        (broker / "not-a-message.txt").write_text("noise", encoding="utf-8")

        async with _client() as client:
            body = (await client.get("/ready")).json()

        assert body["queue"]["depth"] == 2, body
        assert body["queue"]["source"] == "filesystem_broker"

    async def test_deep_backlog_does_not_flip_readiness(self, test_db, tmp_path, monkeypatch):
        """★ 忙 ≠ 坏：积压 50 条仍然 200（深度只报告，不决定状态码）

        把深度做成就绪判据的后果是：高峰期所有实例一起被判未就绪，
        负载均衡器于是把流量发给空无一物的实例（或直接 502）。
        """
        from app.models.task_run import TaskStatus

        broker = _pin_broker(monkeypatch, tmp_path)
        for i in range(50):
            name = f"31{i:07d}_dddd4444-1111-2222-3333-444455556666.celery.msg"
            (broker / name).write_bytes(b"{}")
        await _seed_task_runs(test_db, [TaskStatus.running])

        async with _client() as client:
            resp = await client.get("/ready")

        assert resp.status_code == 200, resp.text
        assert resp.json()["queue"] == {
            "depth": 50,
            "running": 1,
            "pending": 0,
            "source": "filesystem_broker",
        }

    async def test_redis_backend_reports_unknown_depth(self, test_db, tmp_path, monkeypatch):
        """★ Redis 后端：如实报"测不到"（None），而不是回一个假的 0

        量 Redis 队列需要可选依赖 `redis`（requirements.txt 里是注释掉的）。
        回 0 会让一份坏掉的监控看起来一切正常 —— 那比"没有这个指标"更糟。
        """
        _pin_broker(monkeypatch, tmp_path, backend="redis")

        async with _client() as client:
            resp = await client.get("/ready")

        assert resp.status_code == 200, resp.text
        assert resp.json()["queue"]["depth"] is None
        assert resp.json()["queue"]["source"] == "redis_broker_not_probed"

    async def test_missing_broker_dir_means_zero(self, test_db, tmp_path, monkeypatch):
        """broker 目录不存在 = 一条消息都没投递过 → 0（而不是"测不到"）"""
        import app.config as config_mod
        import app.main as main_mod

        monkeypatch.setattr(config_mod, "DATA_DIR", tmp_path)
        cfg = Settings(
            app_env="prod",
            debug=False,
            jwt_secret_key="ready-test-key",
            celery_backend="local",
        )
        monkeypatch.setattr(main_mod, "get_settings", lambda: cfg)
        # 刻意**不**创建 broker 目录

        async with _client() as client:
            body = (await client.get("/ready")).json()

        assert body["queue"]["depth"] == 0, body
        assert body["queue"]["source"] == "filesystem_broker"


class TestReadyContract:
    """契约层面的三件事（不需要数据库）"""

    @staticmethod
    def _spec() -> dict:
        from app.main import app

        return app.openapi()

    def test_ready_is_declared_in_the_schema(self):
        """`/ready` 必须出现在 OpenAPI 契约里（与 /health 同等对待）"""
        op = self._spec()["paths"].get("/ready", {}).get("get")
        assert op is not None, "/ready 不在 schema 里"
        assert not op.get("security"), "/ready 不能要求认证（探针不会带 Token）"

    def test_both_status_codes_are_documented(self):
        """200 与 503 都要声明，且 503 的形状与 200 相同"""
        responses = self._spec()["paths"]["/ready"]["get"]["responses"]
        assert "200" in responses and "503" in responses, sorted(responses)
        ok = responses["200"]["content"]["application/json"]["schema"]
        not_ready = responses["503"]["content"]["application/json"]["schema"]
        assert ok.get("$ref") and not_ready.get("$ref"), (ok, not_ready)
        assert ok["$ref"] == not_ready["$ref"], "200 与 503 的响应模型必须是同一个（探针用一套解析逻辑处理两种情况）"

    def test_health_body_is_unchanged(self):
        """既有端点的响应体不得被本次改动顺手改掉"""
        schema = self._spec()["paths"]["/health"]["get"]["responses"]["200"]
        ref = schema["content"]["application/json"]["schema"].get("$ref", "")
        assert ref.endswith("/HealthResponse"), ref

    def test_no_frontend_source_references_ready(self):
        """`/ready` 是运维端点，不该被前端调用（防"顺手接进 UI"）

        不是安全边界，只是把意图写下来：它返回的是部署内部状态，
        前端页面需要的是业务数据。

        ## ⚠️ 判据是"**引号/反引号里的路径字面量**"，注释里写路径也会命中

        实测过一次（2026-10-22，B2 的"可见"那半）：在
        `NoteDetailHeader.tsx` 的注释里写「此前只有就绪探针能看到这件事，
        见 `/ready` 的 `pending_embeddings`」—— 守卫**正确地**报了它。
        这不是误报：判据就是"前端源码里出现了那个路径字面量"，
        而注释里的字面量与代码里的字面量在文本层面无法区分。

        所以**注释里要提到它时，用文字描述而不要写出路径字面量**
        （那份前端注释现在写的是"就绪探针里的一个计数"）。
        这条说明留在这里，是为了下一个人不用再踩一遍。
        """
        frontend = Path(__file__).resolve().parent.parent.parent / "frontend" / "src"
        offenders = []
        scanned = 0
        for path in frontend.rglob("*.ts*"):
            # 排除**机械生成物** `src/api/generated/**`（`npm run gen:api` 的产物）：
            # 它由后端 OpenAPI 契约生成，契约里有的每个路径都会出现在它里面 ——
            # 包括 `/ready`。它**描述**端点，不代表前端**调用**端点。
            # 不排除它，本守卫会在每次重新生成契约后误报；而同一测试类里的
            # `test_ready_in_openapi_contract` 恰恰要求 `/ready` **必须**在契约里，
            # 两条断言只有排除生成物之后才相容（2026-09-14 由重新生成契约暴露）。
            # ⚠️ 排除面刻意只写 `api/generated` 这一个**具体**目录，不用
            # "看起来像生成物"这类宽判据 —— 宽判据会在有人新增另一个生成目录时
            # 把守卫悄悄放空，而放空的守卫比没有守卫更糟。
            if "api/generated" in path.as_posix():
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            scanned += 1
            if re.search(r"['\"`]/ready['\"`]", text):
                offenders.append(str(path.relative_to(frontend)))
        # 反空转：这类"扫描型"守卫最危险的失效形态是**扫了 0 个文件却永远通过**
        # （源根改名、目录搬家、`rglob` 模式写错都会造成它），
        # 与 `test_rate_limit_coverage` 里那条"防检查空转"的守卫同一口径。
        assert scanned > 0, "扫描到 0 个前端源文件 —— 守卫已空转，先检查扫描路径"
        assert not offenders, f"前端调用了 /ready（运维端点）: {offenders}"


# ---------------------------------------------------------------------------
# 2026-11-23（任务 A / B）：`checks` 的三个独立健康项
#
# 这三个用例组要证明的不是"字段存在"，而是三件**取舍**真的落进了代码：
#
#   1. `embedding_model_degraded` 读的是 **worker 落盘的模型选择记录**，
#      不是 `/ready` 里现算内存（`/ready` 跑在 API 进程，API 进程从不加载模型）；
#   2. 降级与缺向量都**只告警、不判 not-ready** —— 200 与 `status=ready` 不变；
#   3. "测不到"给 `None` + `unknown`，不是 0 / False（与 `queue.depth` 同一条原则）。
# ---------------------------------------------------------------------------


class _ModelStateFixture:
    """把 `data/state/embedding_model.json` 写进 tmp DATA_DIR 的工具

    为什么不直接 monkeypatch `model_health_snapshot`：那样"落盘 → 跨进程读回"
    这条链路根本没被测到，而它正是这一步的实现方式（worker 写、API 读）。
    """

    @staticmethod
    def pin(monkeypatch, tmp_path: Path) -> Path:
        import app.config as config_mod

        monkeypatch.setattr(config_mod, "DATA_DIR", tmp_path)
        return tmp_path

    @staticmethod
    def write(degraded: bool = True, **overrides) -> Path:
        import json

        from app.services.embedding_service import MODEL_STATE_SCHEMA, embedding_state_path

        record = {
            "schema": MODEL_STATE_SCHEMA,
            "recorded_at": "2026-11-23T10:00:00+08:00",
            "pid": 4242,
            "configured_model": "BAAI/bge-m3",
            "fallback_model": "BAAI/bge-small-zh-v1.5",
            "effective_model": "BAAI/bge-small-zh-v1.5",
            "degraded": degraded,
            "reason_code": "insufficient_memory",
            "reason": (
                "可用内存 3.1GB 低于阈值 4.0GB，跳过主模型 BAAI/bge-m3，"
                "改用降级模型 BAAI/bge-small-zh-v1.5（语义检索退化，其余功能不受影响）"
            ),
            "available_memory_gb": 3.1,
            "min_free_memory_gb": 4.0,
        }
        record.update(overrides)
        path = embedding_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        return path


def _pin_settings(monkeypatch, **overrides):
    """把 `app.main.get_settings` 换成一个定制 Settings（`/ready` 自己重新取配置）"""
    import app.main as main_mod

    cfg = Settings(
        app_env="prod",
        debug=False,
        jwt_secret_key="ready-test-key",
        celery_backend="local",
        **overrides,
    )
    monkeypatch.setattr(main_mod, "get_settings", lambda: cfg)
    return cfg


async def _seed_shadow_orphans(test_db) -> dict:
    """造影子孤儿三桶 + 一个对照（非影子卡/题）

    返回各 id。三桶的判据见 `main.ShadowOrphanHealth`。
    """
    import uuid

    from app.models.knowledge_card import CardType, KnowledgeCard
    from app.models.note import Note, NoteStatus, SourceType
    from app.models.quiz_item import DifficultyLevel, QuestionType, QuizItem
    from app.models.user import User

    uid = str(uuid.uuid4())
    nid = str(uuid.uuid4())
    ids: dict = {}

    async with test_db() as db:
        db.add(
            User(id=uid, email=f"{uid[:8]}@example.com", username=f"u{uid[:8]}", hashed_password="x", is_active=True)
        )
        await db.commit()
    async with test_db() as db:
        db.add(Note(id=nid, user_id=uid, title="影子孤儿笔记", source_type=SourceType.pdf, status=NoteStatus.archived))
        await db.commit()

    async def card(key, *, note_id, is_shadow):
        cid = str(uuid.uuid4())
        async with test_db() as db:
            db.add(
                KnowledgeCard(
                    id=cid,
                    user_id=uid,
                    note_id=note_id,
                    card_type=CardType.concept,
                    title=f"卡 {key}",
                    content=f"正文 {key}",
                    is_shadow=is_shadow,
                )
            )
            await db.commit()
        ids[key] = cid
        return cid

    async def quiz(key, *, card_id, note_id, is_shadow):
        qid = str(uuid.uuid4())
        async with test_db() as db:
            db.add(
                QuizItem(
                    id=qid,
                    user_id=uid,
                    card_id=card_id,
                    note_id=note_id,
                    question_type=QuestionType.choice,
                    difficulty=DifficultyLevel.medium,
                    question=f"题 {key}",
                    answer="答",
                    is_shadow=is_shadow,
                )
            )
            await db.commit()
        ids[key] = qid
        return qid

    # 桶②：影子卡 note_id IS NULL
    await card("card_null", note_id=None, is_shadow=True)
    # 桶①：影子题 note_id IS NULL
    await quiz("quiz_null", card_id=ids["card_null"], note_id=None, is_shadow=True)
    # 桶③：有 note_id 的影子卡，名下挂着上面那种题 ⇒ 每轮被跳过
    blocked = await card("card_blocked", note_id=nid, is_shadow=True)
    await quiz("quiz_blocked", card_id=blocked, note_id=None, is_shadow=True)
    # 对照：在飞的影子（题有自己的 note_id）与用户的真题卡
    flying = await card("card_flying", note_id=nid, is_shadow=True)
    await quiz("quiz_flying", card_id=flying, note_id=nid, is_shadow=True)
    real = await card("card_real", note_id=nid, is_shadow=False)
    await quiz("quiz_real", card_id=real, note_id=nid, is_shadow=False)
    return ids


@pytest.mark.asyncio
class TestHealthChecks:
    """`/ready` 的三个独立健康项"""

    async def test_checks_shape_is_stable(self, test_db, tmp_path, monkeypatch):
        """★ 三项各自独立、各有 status/reason/source，且都不参与状态码"""
        _ModelStateFixture.pin(monkeypatch, tmp_path)
        _pin_settings(monkeypatch)

        async with _client() as client:
            body = (await client.get("/ready")).json()

        checks = body["checks"]
        assert set(checks) == {
            "embedding_model_degraded",
            "chunks_missing_embedding",
            "shadow_orphans",
        }, checks
        for name, item in checks.items():
            assert item["affects_readiness"] is False, f"{name} 不该参与状态码"
            assert isinstance(item["status"], str) and item["status"], name
            assert isinstance(item["reason"], str) and item["reason"], name
            assert isinstance(item["source"], str) and item["source"], name

    async def test_degraded_model_is_reported_and_still_200(self, test_db, tmp_path, monkeypatch):
        """★★ 模拟降级 ⇒ `degraded=true`、原因可读、`/ready` **仍 200**

        这是任务 A 的核心取舍：降级时应用照常服务（语义检索退化），
        所以状态码不翻转；但"为什么降级"必须能直接读出来，而不是只有一行日志。

        撤掉修复（把降级做成 not-ready）这条会红在状态码上；
        如果只回一个布尔（不读落盘记录），`reason` 会空 —— 也会红。

        ⚠️ 2026-11-25（成本/就绪审计）：**状态码仍 200，但顶层 `status` 不再是
        `ready`** —— 降级必须有非绿信号，否则"顶层字段"就是个永远绿的装饰。
        实测证据：真库此刻 `embedding_model.json` 就是 `degraded:true`，
        而改造前 `/ready` 依旧 200 + `status:"ready"`。
        """
        _ModelStateFixture.pin(monkeypatch, tmp_path)
        _pin_settings(monkeypatch)
        _ModelStateFixture.write(degraded=True)

        async with _client() as client:
            resp = await client.get("/ready")

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "warning", "降级必须让顶层非绿（但仍 200，不是 503）"
        assert body["checks_warnings"] == 1, body["checks_summary"]
        assert "embedding_model_degraded=degraded" in body["checks_summary"], body["checks_summary"]
        item = body["checks"]["embedding_model_degraded"]
        assert item["degraded"] is True, item
        assert item["status"] == "degraded", item
        assert item["reason_code"] == "insufficient_memory", item
        assert item["effective_model"] == "BAAI/bge-small-zh-v1.5", item
        assert item["configured_model"] == "BAAI/bge-m3", item
        # 原因必须能读出"因为可用内存不足"，而不是只有一个布尔
        assert "可用内存" in item["reason"] and "3.1GB" in item["reason"], item["reason"]
        assert item["available_memory_gb"] == 3.1 and item["min_free_memory_gb"] == 4.0, item
        assert item["decided_at"] and item["source"] == "worker_state_file", item
        # 其余两项不受影响（独立性）
        assert body["checks"]["chunks_missing_embedding"]["status"] == "ok"
        assert body["checks"]["shadow_orphans"]["status"] == "ok"

    async def test_healthy_model_is_not_reported_as_degraded(self, test_db, tmp_path, monkeypatch):
        """反向断言：主模型在位时必须是 `degraded=false` / `status=ok`

        没有这条，把 `degraded` 写成恒 True 也能让上面那条绿 ——
        而"永远报警的指标"等于没有指标。
        """
        _ModelStateFixture.pin(monkeypatch, tmp_path)
        _pin_settings(monkeypatch)
        _ModelStateFixture.write(
            degraded=False,
            effective_model="BAAI/bge-m3",
            reason_code="ok",
            reason="可用内存 6.2GB ≥ 阈值 4.0GB，载入主模型 BAAI/bge-m3",
            available_memory_gb=6.2,
        )

        async with _client() as client:
            body = (await client.get("/ready")).json()

        item = body["checks"]["embedding_model_degraded"]
        assert item["degraded"] is False, item
        assert item["status"] == "ok", item
        assert "主模型" in item["reason"], item["reason"]

    async def test_missing_state_record_is_unknown_not_false(self, test_db, tmp_path, monkeypatch):
        """★ 没记录 ⇒ `degraded=null` + `unknown`（不是 False）

        `/ready` 跑在 API 进程里，API 进程**从不加载**嵌入模型 ⇒ 它本来就没有
        "当前模型"这件事。回一个 False 会让"不知道"长得与"没降级"一模一样，
        而那正是监控最怕的假绿灯。
        """
        _ModelStateFixture.pin(monkeypatch, tmp_path)
        _pin_settings(monkeypatch)

        async with _client() as client:
            resp = await client.get("/ready")

        assert resp.status_code == 200, resp.text
        item = resp.json()["checks"]["embedding_model_degraded"]
        assert item["degraded"] is None, item
        assert item["status"] == "unknown", item
        assert item["reason_code"] == "no_record"
        assert "不知道 ≠ 没降级" in item["reason"], item["reason"]

    async def test_unreadable_state_record_is_unknown(self, test_db, tmp_path, monkeypatch):
        """读到坏文件 ⇒ `unknown` + `state_unreadable`（不猜、不回落成 ok）"""
        _ModelStateFixture.pin(monkeypatch, tmp_path)
        _pin_settings(monkeypatch)
        path = _ModelStateFixture.write()
        path.write_text("{ this is not json", encoding="utf-8")

        async with _client() as client:
            body = (await client.get("/ready")).json()

        item = body["checks"]["embedding_model_degraded"]
        assert item["status"] == "unknown", item
        assert item["reason_code"] == "state_unreadable", item
        # 2026-11-25：`unknown` 也算非绿 —— "测不到 ≠ 没问题"（同 `count=None`）。
        # 顶层于是是 `warning` 而不是 `ready`，但状态码仍是 200。
        assert body["status"] == "warning", body["checks_summary"]

    async def test_missing_embedding_count_matches_rows(self, test_db, tmp_path, monkeypatch):
        """★ 缺向量计数：3 条有向量 + 2 条没有 ⇒ 报 2（不是 5，也不是 chunk 总数）"""
        _ModelStateFixture.pin(monkeypatch, tmp_path)
        _pin_settings(monkeypatch)
        from app.config import get_settings

        await _seed_chunks(test_db, embedded=3, pending=2, model=get_settings().embedding_model, dim=1024)

        async with _client() as client:
            body = (await client.get("/ready")).json()

        item = body["checks"]["chunks_missing_embedding"]
        assert item["count"] == 2, item
        assert item["status"] == "ok", item
        assert item["threshold"] == 100, item

    async def test_missing_embedding_over_threshold_is_backlog_but_still_200(self, test_db, tmp_path, monkeypatch):
        """★★ 超过阈值 ⇒ `status=backlog` + 可读原因，但**仍 200**

        阈值语义：补嵌入每 30 分钟一轮、单轮上限 100 条 ⇒ 一轮产能之内的缺口是
        正常滞后；超过它才说明补不上。这里把阈值压到 1 让 2 条缺口触发。
        """
        _ModelStateFixture.pin(monkeypatch, tmp_path)
        _pin_settings(monkeypatch, ready_missing_embedding_warn_threshold=1)
        from app.config import get_settings

        await _seed_chunks(test_db, embedded=0, pending=2, model=get_settings().embedding_model, dim=1024)

        async with _client() as client:
            resp = await client.get("/ready")

        assert resp.status_code == 200, resp.text
        body = resp.json()
        # 2026-11-25：backlog 也必须让顶层非绿（仍 200）—— 这正是审计实测
        # "三态全部 ready" 的那一格。
        assert body["status"] == "warning", body["checks_summary"]
        item = body["checks"]["chunks_missing_embedding"]
        assert item["status"] == "backlog", item
        assert item["count"] == 2 and item["threshold"] == 1, item
        assert "超过一轮产能" in item["reason"], item["reason"]
        assert "chunks_missing_embedding=backlog" in body["checks_summary"], body["checks_summary"]

    async def test_backlog_is_a_warning_not_a_failure(self, test_db, tmp_path, monkeypatch):
        """★★ 审计的**三态复现**：`chunks_missing_embedding = 0 / 100 / 471`

        改造前的实测结论是：三态**全部** `HTTP 200 + status:"ready"` ——
        `checks.chunks_missing_embedding.status` 从 `ok` 变成 `backlog` 也没人看，
        因为顶层 `status` 只由 `db_ok` 决定。一个永远绿的顶层字段等于没有顶层字段。

        现在：
        | 缺向量 | `checks.status` | 顶层 | 状态码 |
        |---|---|---|---|
        | 0 | ok | `ready` | 200 |
        | 100（= 阈值，一轮产能之内） | ok | `ready` | 200 |
        | 471（> 阈值，补不上） | backlog | **`warning`** | **200** |

        最后一行是本条的核心：非绿信号必须出现在**顶层**，但**不许**变成 503
        （退化 ≠ 坏；503 会让低内存机器被负载均衡摘掉）。
        """
        from app.config import get_settings

        _ModelStateFixture.pin(monkeypatch, tmp_path)
        _pin_settings(monkeypatch)  # 阈值用默认 100
        # 模型记录钉成"未降级"：否则它会贡献第 2 个告警，掩盖本用例要看的那个
        _ModelStateFixture.write(
            degraded=False,
            effective_model="BAAI/bge-m3",
            reason_code="ok",
            reason="可用内存 6.2GB ≥ 阈值 4.0GB，载入主模型 BAAI/bge-m3",
            available_memory_gb=6.2,
        )
        model = get_settings().embedding_model

        async def _get():
            async with _client() as client:
                resp = await client.get("/ready")
            return resp

        # ① 0 条：全绿
        resp = await _get()
        assert resp.status_code == 200, resp.text
        assert resp.json()["checks"]["chunks_missing_embedding"]["count"] == 0
        assert resp.json()["status"] == "ready", resp.json()["checks_summary"]
        assert resp.json()["checks_warnings"] == 0

        # ② 100 条：正好等于阈值（一轮产能之内），仍是 ok
        await _seed_chunks(test_db, embedded=0, pending=100, model=model, dim=1024)
        resp = await _get()
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["checks"]["chunks_missing_embedding"]["count"] == 100
        assert body["checks"]["chunks_missing_embedding"]["status"] == "ok"
        assert body["status"] == "ready", body["checks_summary"]
        # 但不是"一条都没缺"：摘要里必须如实写出这个缺口（阈值只决定"要不要报警"）
        assert "缺向量 100 条" in body["checks_summary"], body["checks_summary"]

        # ③ 471 条：超过阈值 ⇒ backlog ⇒ **顶层非绿**，但**仍 200**
        await _seed_chunks(test_db, embedded=0, pending=371, model=model, dim=1024)
        resp = await _get()
        assert resp.status_code == 200, "退化不许变成 503（摘流量的代价远大于检索变差）"
        body = resp.json()
        assert body["checks"]["chunks_missing_embedding"]["count"] == 471
        assert body["checks"]["chunks_missing_embedding"]["status"] == "backlog"
        assert body["status"] == "warning", "471 条缺向量却报 ready ⇒ 审计里那三态没修"
        assert body["checks_warnings"] == 1
        assert "chunks_missing_embedding=backlog" in body["checks_summary"]

    async def test_shadow_orphans_are_reported_separately(self, test_db, tmp_path, monkeypatch):
        """★★ 影子孤儿三桶：题 1 / 卡 1 / 被永久挡住的卡 1，且不翻转状态码

        "被永久挡住的卡"是这张卡的**唯一可见面**：它有 note_id，但
        `cleanup_shadow_cards` 每轮都把它跳过（挡它的是一道 note_id 为 NULL 的题）。
        """
        _ModelStateFixture.pin(monkeypatch, tmp_path)
        _pin_settings(monkeypatch)
        await _seed_shadow_orphans(test_db)

        async with _client() as client:
            resp = await client.get("/ready")

        assert resp.status_code == 200, resp.text
        item = resp.json()["checks"]["shadow_orphans"]
        # 夹具：两道 note_id 为 NULL 的影子题（一道挂在无归属卡上、一道挂在"被挡住"的卡上）
        # + 一张 note_id 为 NULL 的影子卡 + 一张有 note_id 但被挡住 的影子卡
        assert item["quizzes_without_note"] == 2, item
        assert item["cards_without_note"] == 1, item
        assert item["blocked_shadow_cards"] == 1, item
        # total = 题 + 卡（可按 note_id 清理的行数）；被挡住的卡单独一列，不并进来
        assert item["total"] == 3, item
        assert item["status"] == "orphaned", item
        assert "cleanup_shadow_orphans.py" in item["reason"], item["reason"]

    async def test_database_outage_makes_db_backed_checks_unknown(self, test_db, tmp_path, monkeypatch):
        """库挂了：两项依赖库的健康项报 `unknown`，**不是 0**

        模型降级那一项**不依赖库**（记录在磁盘上），所以它照常给结论 ——
        "库挂了的时候更该知道 worker 是不是降级了"。
        """
        import app.main as main_mod

        _ModelStateFixture.pin(monkeypatch, tmp_path)
        _pin_settings(monkeypatch)
        _ModelStateFixture.write(degraded=True)
        monkeypatch.setattr(main_mod, "get_session_factory", _unreachable_session_factory)

        async with _client() as client:
            resp = await client.get("/ready")

        assert resp.status_code == 503, resp.text
        body = resp.json()
        assert body["checks"]["chunks_missing_embedding"]["count"] is None
        assert body["checks"]["chunks_missing_embedding"]["status"] == "unknown"
        assert body["checks"]["chunks_missing_embedding"]["source"] == "database_unavailable"
        assert body["checks"]["shadow_orphans"]["status"] == "unknown"
        assert body["checks"]["shadow_orphans"]["total"] is None
        assert body["checks"]["embedding_model_degraded"]["degraded"] is True


class TestEmbeddingModelStateChannel:
    """worker → 磁盘 → `/ready` 那条链路本身（任务 A 的实现方式）

    上面那组用例是"手工写一份状态文件、看 `/ready` 怎么读"；这一组补的是**写侧**：
    `record_model_selection` 真的会落盘、`read_model_selection` 真的读得回来、
    写不进去时**不抛异常**（观测失败不该让编码失败）。
    """

    def test_record_and_read_round_trip(self, tmp_path, monkeypatch):
        """★ 落盘 → 读回 → 快照：降级与原因都能跨进程传递"""
        from app.services import embedding_service as es

        _ModelStateFixture.pin(monkeypatch, tmp_path)
        written = es.record_model_selection(
            effective_model="BAAI/bge-small-zh-v1.5",
            reason_code="insufficient_memory",
            reason="可用内存 3.1GB 低于阈值 4.0GB，改用降级模型 BAAI/bge-small-zh-v1.5",
            available_memory_gb=3.1,
        )
        assert written is not None, "写盘失败（/ready 会因此永远 unknown）"
        assert es.embedding_state_path().is_file()

        record, source = es.read_model_selection()
        assert source == "worker_state_file"
        assert record["degraded"] is True
        assert record["schema"] == es.MODEL_STATE_SCHEMA
        assert record["pid"] > 0

        snap = es.model_health_snapshot()
        assert snap["status"] == "degraded" and snap["degraded"] is True
        assert snap["reason_code"] == "insufficient_memory"
        assert snap["available_memory_gb"] == 3.1
        assert "低于阈值" in snap["reason"]

    def test_primary_model_in_place_is_ok(self, tmp_path, monkeypatch):
        """反向：载入的就是配置模型 ⇒ `degraded=false` / `status=ok`"""
        from app.config import get_settings
        from app.services import embedding_service as es

        _ModelStateFixture.pin(monkeypatch, tmp_path)
        es.record_model_selection(
            effective_model=get_settings().embedding_model,
            reason_code="ok",
            reason="载入主模型",
            available_memory_gb=6.2,
        )
        snap = es.model_health_snapshot()
        assert snap["degraded"] is False and snap["status"] == "ok"

    def test_total_load_failure_is_failed_not_degraded(self, tmp_path, monkeypatch):
        """一个模型都没载入 ⇒ `status=failed`、`degraded=None`

        不能报 `degraded=False`：那是"一切正常"的形状，而这时连向量都算不出来。
        """
        from app.services import embedding_service as es

        _ModelStateFixture.pin(monkeypatch, tmp_path)
        es.record_model_selection(
            effective_model=None,
            reason_code="load_failed",
            reason="主模型与降级模型都没能载入",
        )
        snap = es.model_health_snapshot()
        assert snap["status"] == "failed", snap
        assert snap["degraded"] is None, snap

    def test_write_failure_does_not_raise(self, tmp_path, monkeypatch):
        """★ 写不进状态文件时**不抛异常**（观测路径不能变成故障源）

        `/ready` 那边会如实报 `unknown` —— "测不到"仍然是被表达出来的状态。
        """
        from app.services import embedding_service as es

        _ModelStateFixture.pin(monkeypatch, tmp_path)
        # 把落盘路径指到一个**目录**上：mkdir 成功、写文件必失败
        blocked = tmp_path / "state" / "embedding_model.json"
        blocked.mkdir(parents=True)
        monkeypatch.setattr(es, "embedding_state_path", lambda: blocked)

        assert es.record_model_selection(effective_model="BAAI/bge-m3", reason_code="ok", reason="x") is None
        record, source = es.read_model_selection()
        assert record is None and source == "state_unreadable"

    def test_selection_recorder_treats_unloaded_model_as_failed(self, tmp_path, monkeypatch):
        """★ 加载彻底失败时，落盘记录必须是 `failed` 而**不是** `degraded=false`

        这条盯的是一个很容易写错的地方：`EmbeddingService.__init__` 会把
        `_model_name` 先填成**配置值**（"期望加载的名字"）。若用 `_model_name`
        判"载入了没有"，一次彻底的加载失败会被记成 `degraded=False` —— 也就是
        "一切正常"，而真相是一个模型都没有。
        """
        from app.services import embedding_service as es

        _ModelStateFixture.pin(monkeypatch, tmp_path)
        service = es.EmbeddingService()
        assert service._model is None, "本用例假设还没加载过模型"
        service._model_name = es.settings.embedding_model  # __init__ 的默认形态

        service._record_selection_state()

        snap = es.model_health_snapshot()
        assert snap["status"] == "failed", snap
        assert snap["degraded"] is None, snap
        assert snap["reason_code"] == "load_failed", snap
