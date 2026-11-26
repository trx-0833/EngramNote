"""测试隔离的守卫（M1，2026-11-23）：**任何用例都不许碰真实生产库**

## 这份文件为什么存在

本轮要排查的失败形态是"单文件全绿、全量偶发红"：

    tests/test_llm_accounting.py::TestUsageAPI::test_group_by_scene_returns_groups
    assert {g["key"] for g in body["groups"]} == {"extract_knowledge_points", "rag_answer"}

它红的样子**没有任何指向性**：分组多一个少一个、`totals.calls` 不是 2，
都可能意味着"读的根本不是这个用例自己造的那个库"。真库 `llm_calls` 里有
几千行历史（多个 scene），所以"测试读到了真库"与"断言写错了"给出的报错
一模一样 —— 靠读 traceback 分不出来。

因此这里的判据不是"某个业务断言对不对"，而是**隔离本身**：

| 守卫 | 抓什么 |
|---|---|
| `test_typical_client_calls_never_open_the_real_db` | 典型 `TestClient` 调用期间**是否建立过指向真库的 SQLite 连接**（行数 / mtime / 连接轨迹三重） |
| `test_authenticated_usage_flow_stays_on_the_test_db` | `/api/llm/usage` 在干净临时库里只看到本用例插入的 2 行（钉住被怀疑那条断言**读的那一侧**） |
| `test_engine_guard_refuses_the_real_db` | `conftest` 的硬拦截本身有效（把"静默读生产"变成"当场红"，见 conftest `_install_real_db_engine_guard`） |
| `test_settings_binding_list_covers_every_db_address_consumer` | 新增模块又漏进 `_SETTINGS_BINDING_MODULES` 时立刻红（AST 扫描 `app/`，不靠人记） |
| `test_every_listed_module_sees_the_same_settings_instance` | 清单里"名字加了、逻辑没生效"（`_refresh_module_settings` 只对 `hasattr(module, "settings")` 生效） |
| `test_session_database_is_a_temp_file_not_the_real_db` | 没接 `test_db` 的用例默认落到的会话库也必须是临时文件 |

## 为什么"行数 + mtime"之外还要一条连接轨迹

真实库在开发机上会被**并发的其它进程**（本机 dev 服务、另一个 agent 的脚本）
持续写入 —— 只比 mtime 会把别人的写入算到这个用例头上（假红），
而只比行数又会漏掉"只读一次"的泄漏（真绿）。所以：

1. **连接轨迹**是因果精确的判据：本进程没连过真库 ⇒ 一定没读过（这是主判据）；
2. **行数**不变是"没写过"的兜底（连接轨迹拿不到时仍能发现写入）；
3. **mtime** 只在探测窗口内确认真库**当前没有外部写入者**时才断言
   （`_is_quiescent`）—— 有外部写入者时它不可归因，跳过比较而不是假红。

真库不存在时（CI 常见）整类断言跳过：那里没有"真库"可污染。
"""

from __future__ import annotations

import ast
import asyncio
import os
import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from app.config import Settings

#: 真库中"一次测试泄漏就会改变"的几张表（写守卫 + 本守卫都盯它们）
_COUNTED_TABLES = ("users", "notes", "knowledge_cards", "quiz_items", "llm_calls", "llm_cache")


# ---------------------------------------------------------------------------
# 真库定位与指纹
# ---------------------------------------------------------------------------


def _real_db_path() -> str:
    """真实生产库路径 —— **从配置推导**，不硬编码

    `Settings(database_url="")` 就是"没有显式配置"的那个状态，此时
    `get_database_url()` 走 else 分支返回 `DB_DIR / "engramnote.db"`（真库）。
    这样写而不是抄一遍 `data/db/engramnote.db`：路径的权威在 `config.py`，
    哪天默认位置变了，这条守卫要跟着变，而不是继续对着一个不存在的文件说"没变"。
    """
    url = Settings(database_url="").get_database_url()
    return url.split("///", 1)[-1]


def _same_file(candidate: str, target: str) -> bool:
    """两个路径是否指同一个文件（不要求它存在）"""
    try:
        return os.path.normcase(os.path.abspath(candidate)) == os.path.normcase(os.path.abspath(target))
    except (OSError, ValueError):  # pragma: no cover - 非法路径按"不是同一个"处理
        return False


def _row_counts(path: str) -> dict:
    """真库若干表的行数快照（只读连接，不产生写入）

    用 `mode=ro` URI 而不是普通连接：真库是用户数据，守卫本身也必须是只读的
    （与 `tests/test_db_isolation.py::test_client_requests_do_not_touch_real_db` 同一做法）。
    """
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        counts = {}
        for table in _COUNTED_TABLES:
            try:
                counts[table] = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            except sqlite3.Error:  # pragma: no cover - 表不存在时如实记 None
                counts[table] = None
        return counts
    finally:
        con.close()


def _file_stamps(path: str) -> dict:
    """真库主文件与 `-wal` 的 (字节数, mtime_ns)

    ⚠️ **不统计 `-shm`**：它是 WAL 的共享内存索引，任何连接在建立/断开时都会碰它
    （包括本文件自己那次只读查询）。把它算进"必须没变"会让守卫对**自己**的动作报红，
    那种守卫活不过一周。
    """
    stamps = {}
    for label, suffix in (("db", ""), ("wal", "-wal")):
        try:
            stat = os.stat(path + suffix)
            stamps[label] = (stat.st_size, stat.st_mtime_ns)
        except OSError:
            stamps[label] = None
    return stamps


def _is_quiescent(path: str, probe_seconds: float = 0.2) -> bool:
    """探测窗口内真库是否**没有外部写入者**（决定 mtime 能否作为判据）

    开发机上真库可能正被本机 dev 服务/另一个 agent 的脚本写。那种写入与测试无关，
    但它会改 mtime —— 如果不加这一步，"行数/mtime 都没变"这条断言就会在
    本机随机假红（CI 上没有外部写入者，所以看起来"只有本机红"，最难查的那种）。
    """
    first = _file_stamps(path)
    time.sleep(probe_seconds)
    return first == _file_stamps(path)


@contextmanager
def _trace_sqlite_connections():
    """记录窗口内**每一个** SQLite 连接的目标路径

    为什么能抓到 aiosqlite：`aiosqlite.core.connector()` 里写的是
    `sqlite3.connect(loc, **kwargs)`（模块属性查找发生在**调用时**），
    因此替换 `sqlite3.connect` 对异步引擎同样生效。
    """
    real_connect = sqlite3.connect
    seen: list[str] = []

    def _recording_connect(database, *args, **kwargs):
        seen.append(str(database))
        return real_connect(database, *args, **kwargs)

    sqlite3.connect = _recording_connect
    try:
        yield seen
    finally:
        sqlite3.connect = real_connect


def _assert_real_db_untouched(work) -> None:
    """跑 `work()` 并断言真实库既没被连过、也没被改过"""
    real = _real_db_path()
    if not os.path.exists(real):
        pytest.skip(f"真实生产库不存在（CI 常见），本守卫无对象可验：{real}")

    counts_before = _row_counts(real)
    stamps_before = _file_stamps(real)
    quiescent = _is_quiescent(real)

    with _trace_sqlite_connections() as seen:
        work()

    counts_after = _row_counts(real)
    stamps_after = _file_stamps(real)

    hits = [path for path in seen if _same_file(path, real)]
    assert not hits, (
        "测试进程中出现了指向**真实生产库**的 SQLite 连接 —— 隔离已经失效，"
        "这条用例（或它调用的端点/lifespan）正在读生产数据。\n"
        f"  真库: {real}\n"
        f"  连接次数: {len(hits)}\n"
        "  排查：`conftest._install_real_db_engine_guard` 应该已经拦下引擎解析；"
        "若这里是**直连 sqlite3** 的代码路径，请改用 `test_db` fixture。"
    )

    assert counts_before == counts_after, (
        "测试写入了真实生产库（行数变了）。\n"
        f"  之前: {counts_before}\n  之后: {counts_after}\n"
        "  该用例很可能缺少 `test_db` fixture（它同时负责把数据库单例重置到临时库）。"
    )

    if quiescent:
        assert stamps_before == stamps_after, (
            "真实生产库的文件被改动了（mtime/大小变了），而探测窗口内没有外部写入者 —— "
            "因此只能是本进程写的。\n"
            f"  之前: {stamps_before}\n  之后: {stamps_after}"
        )
    else:  # pragma: no cover - 开发机上真库被 dev 服务/其它 agent 写时才会走到
        print(f"[test_test_isolation] 真库当前有外部写入者，mtime 不可归因，本次只用行数与连接轨迹判定：{real}")


def _conftest():
    """本目录的 conftest 模块

    不按名字 `import conftest`：pytest 以什么模块名加载 conftest 取决于 rootdir 与
    导入模式（实测本仓库是 `tests.conftest` 风格的路径导入，顶层名拿不到）。
    按**文件路径**在 `sys.modules` 里找，既拿到 pytest 正在用的那一个实例
    （清单常量/守卫函数都是它定义的那份），也不依赖命名约定。
    """
    target = os.path.normcase(os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "conftest.py")))
    for module in list(sys.modules.values()):
        filename = getattr(module, "__file__", None)
        if filename and os.path.normcase(os.path.abspath(filename)) == target:
            return module
    # 兜底：真按路径加载一次（正常 pytest 运行不会走到 —— 来说明 conftest 没被加载）
    import importlib.util

    spec = importlib.util.spec_from_file_location("_engramnote_tests_conftest", target)
    assert spec and spec.loader, f"无法加载 tests/conftest.py: {target}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # pragma: no cover - 正常运行不会走到
    return module


# ---------------------------------------------------------------------------
# ① 最强的一条：典型 TestClient 调用不碰真库
# ---------------------------------------------------------------------------


def test_typical_client_calls_never_open_the_real_db():
    """典型 `TestClient` 调用（含 lifespan）期间**不建立任何指向真库的连接**

    这三类调用正好覆盖仓库里最容易被怀疑的三种写法：

    1. `TestClient(app).get(...)` —— 不走 lifespan（大多数端点的写法）；
    2. `with TestClient(app) as c:` —— **走 lifespan**，会执行 `init_db()`
       （"以为在临时库、其实在真库上建表"正是从这里来的）；
    3. 未认证的只读接口 —— 401 之前也会经过中间件链。

    判据见 `_assert_real_db_untouched`：连接轨迹（主）+ 行数（兜底）+ mtime（静默时）。
    """
    from fastapi.testclient import TestClient
    from app.main import app

    def _work() -> None:
        assert TestClient(app).get("/health").status_code == 200
        with TestClient(app) as client:
            assert client.get("/health").status_code == 200
            # 就绪探针会**真的查一次库**（不是 SELECT 1）—— 读侧泄漏的第一现场
            assert client.get("/ready").status_code in (200, 503)
        assert TestClient(app).get("/api/llm/usage").status_code == 401

    _assert_real_db_untouched(_work)


# ---------------------------------------------------------------------------
# ② 被怀疑那条断言：在干净临时库里只看到自己插入的行
# ---------------------------------------------------------------------------


def test_authenticated_usage_flow_stays_on_the_test_db(test_db):
    """`/api/llm/usage?group_by=scene` 只看到本用例插入的 2 行，且库确实是临时库

    这条钉的是 `test_group_by_scene_returns_groups` 的**实质**（并不替代它）：
    那里只断言了"恰好 2 个分组"，红的时候看不出"是分组算错了"还是"库读错了"。
    这里把三件事同时钉住：

    1. 引擎/会话指向 `data/tmp_test/`（不是真库）；
    2. `record_call` 的 2 行**真的**落进了这个库（写路径）；
    3. 接口只回这 2 行；另一个用户的调用不算进来（`user_id` 过滤没被绕过）。
    """
    import uuid

    from fastapi.testclient import TestClient
    from app import database as db_mod
    from app.main import app
    from app.services.llm_accounting_service import LLMContext, record_call

    engine_url = str(db_mod.get_engine().url).replace("\\", "/")
    assert "tmp_test" in engine_url, f"用例没跑在临时库上: {engine_url}"
    assert not _conftest()._points_at_real_db_url(str(db_mod.get_engine().url)), engine_url

    client = TestClient(app, client=("198.51.100.251", 9251))

    def _register() -> tuple[dict, str]:
        suffix = uuid.uuid4().hex[:8]
        resp = client.post(
            "/api/auth/register",
            json={
                "email": f"guard{suffix}@example.com",
                "username": f"guard{suffix}",
                "password": "GuardPass123!",
            },
        )
        assert resp.status_code in (200, 201), resp.text
        headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}
        me = client.get("/api/auth/me", headers=headers).json()
        return headers, me["id"]

    headers, uid = _register()
    other_headers, _other_uid = _register()

    async def _seed() -> None:
        for scene in ("extract_knowledge_points", "rag_answer"):
            await record_call(
                scene=scene,
                provider="p",
                model="m",
                usage={"prompt_tokens": 10, "completion_tokens": 1},
                session_factory=test_db,
                context=LLMContext(user_id=uid),
            )

    asyncio.run(_seed())

    async def _stored_rows():
        from sqlalchemy import select as _select

        from app.models.llm_call import LLMCall as _LLMCall

        async with test_db() as db:
            return (
                (await db.execute(_select(_LLMCall).where(_LLMCall.user_id == uid).order_by(_LLMCall.created_at)))
                .scalars()
                .all()
            )

    stored = asyncio.run(_stored_rows())
    detail = [(row.id[:8], str(row.created_at), row.scene, row.prompt_tokens) for row in stored]

    # 文件级真相（绕过 ORM/会话缓存，直接读临时库文件）—— 用来区分
    # "写侧少了行" 与 "读侧看到的是旧快照/别的库"。
    import sqlite3 as _sqlite3

    from app import database as _db_mod

    _db_file = str(_db_mod.get_engine().url).split("///")[-1]
    _raw = _sqlite3.connect(_db_file)
    try:
        raw_rows = _raw.execute(
            "SELECT id, user_id, scene, created_at, cost, currency FROM llm_calls ORDER BY created_at"
        ).fetchall()
    finally:
        _raw.close()
    from app.services import llm_accounting_service as _acc

    _clock = getattr(_acc, "datetime", None)
    body: dict = {}

    def _ctx() -> str:
        return (
            f"  引擎: {engine_url}\n"
            f"  ORM 读到的本用户行: {detail}\n"
            f"  文件里的全部行: {raw_rows}\n"
            f"  记账时钟: {getattr(_clock, '__module__', '?')}.{getattr(_clock, '__name__', _clock)}"
            f"（frozen={getattr(_clock, 'frozen', None)!r}）\n"
            f"  窗口: since={body.get('since')} until={body.get('until')}\n"
            f"  totals={body.get('totals')}"
        )

    assert len(stored) == 2, f"种子只落了 {len(stored)} 行 —— 写侧就少了（`record_call` 静默吞异常）:\n{_ctx()}"

    body = client.get("/api/llm/usage?group_by=scene", headers=headers).json()
    groups = {g["key"]: g for g in body["groups"]}
    assert set(groups) == {"extract_knowledge_points", "rag_answer"}, (
        f"分组不是本用例插入的那两个 —— 典型成因是读到了别的库（真库/会话库）或旧快照。\n{_ctx()}"
    )
    assert body["totals"]["calls"] == 2, (
        f"总数不是本用例插入的 2 行 —— 写侧落了 {len(stored)} 行、读侧看到 {body['totals'].get('calls')} 行。\n{_ctx()}"
    )
    assert {g["calls"] for g in groups.values()} == {1}, body["groups"]

    # 另一个用户在同一张表里没有任何行 ⇒ 过滤条件没被绕过
    other = client.get("/api/llm/usage?group_by=scene", headers=other_headers).json()
    assert other["totals"]["calls"] == 0
    assert other["groups"] == []


# ---------------------------------------------------------------------------
# ③ 硬拦截本身有效（把"静默读生产"变成"当场红"）
# ---------------------------------------------------------------------------


def test_engine_guard_refuses_the_real_db():
    """env 指向真库时，`get_engine()` 必须**当场抛错**而不是连上去

    这是 `conftest._install_real_db_engine_guard` 的验收：没有它时，
    "DATABASE_URL 被清空 ⇒ Settings 回落真库默认路径"这条路径是完全静默的 ——
    只读取数的接口照样 200，报表照样有数字，只是数字来自生产库。
    """
    from app import database as db_mod
    from app.config import get_settings

    conftest = _conftest()
    real = _real_db_path()
    original_env = os.environ.get("DATABASE_URL")
    try:
        os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{real}"
        get_settings.cache_clear()
        db_mod.get_engine.cache_clear()
        db_mod.get_session_factory.cache_clear()
        db_mod.settings = get_settings()
        with pytest.raises(RuntimeError, match="真实生产库"):
            db_mod.get_engine()
    finally:
        if original_env is None:  # pragma: no cover - 正常会话里 conftest 一定设过
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = original_env
        get_settings.cache_clear()
        db_mod.get_engine.cache_clear()
        db_mod.get_session_factory.cache_clear()
        db_mod.settings = get_settings()
        conftest._refresh_module_settings()

    # 还原之后必须仍然指向会话临时库（否则后续用例会踩到刚才那个真库配置）
    url = str(db_mod.get_engine().url)
    assert not conftest._points_at_real_db_url(url), f"还原失败，后续用例会读到真库: {url}"


# ---------------------------------------------------------------------------
# ④ 防复发：新增"持有模块级 settings"的模块必须登记
# ---------------------------------------------------------------------------


def _module_name_for(path: Path) -> str:
    """`app/services/note_service.py` → `app.services.note_service`"""
    app_dir = Path(__file__).resolve().parents[1] / "app"
    rel = path.relative_to(app_dir.parent).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _modules_holding_settings_and_touching_the_db() -> dict[str, set[str]]:
    """扫描 `app/`：哪些模块**模块级**持有 `settings = get_settings()` 又直接消费数据库地址

    判据刻意窄：只看"模块级赋值"（函数内的局部 `settings = get_settings()` 每次调用都会
    重新求值，天然是新的），并且只认真正决定"连哪个库"的三个名字
    （`get_database_url` / `get_session_factory` / `get_engine`）。
    """
    app_dir = Path(__file__).resolve().parents[1] / "app"
    consumers = {"get_database_url", "get_session_factory", "get_engine"}
    found: dict[str, set[str]] = {}

    for path in sorted(app_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        holds_settings = any(
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "settings" for t in node.targets)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "get_settings"
            for node in tree.body
        )
        if not holds_settings:
            continue
        used = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute) and node.attr in consumers} | {
            node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and node.id in consumers
        }
        if used:
            found[_module_name_for(path)] = used
    return found


def test_settings_binding_list_covers_every_db_address_consumer():
    """**防复发**：凡是"模块级持有 settings 又决定数据库地址"的模块都必须在刷新清单里

    背景：`_refresh_module_settings` 此前是一份**内联 tuple**，漏掉一个模块不会有任何
    东西变红 —— 结果是"临时库建好了表、那个模块却仍拿旧 settings 连旧库"，
    而症状只会在某个报表断言上表现为"数字不对"。

    现在清单是模块级常量 `_SETTINGS_BINDING_MODULES`，这条用例对着它做两件事：

    1. 硬编码几个"一旦漏掉就一定出事"的成员（`app.database` 决定所有请求的库，
       `app.tasks.common` 决定 Celery 侧同步会话的库，`app.main` 是 lifespan 入口）；
    2. 用 AST 扫全 `app/`，把**所有**满足判据的模块与清单做差集 —— 新增模块漏登记时
       这里会直接红，并告诉你该往清单里加什么。
    """
    conftest = _conftest()
    listed = set(conftest._SETTINGS_BINDING_MODULES)

    essential = {"app.database", "app.tasks.common", "app.main"}
    assert essential <= listed, f"刷新清单缺少关键模块: {sorted(essential - listed)}"

    discovered = _modules_holding_settings_and_touching_the_db()
    missing = {name: sorted(names) for name, names in discovered.items() if name not in listed}
    assert not missing, (
        "以下模块在 import 时冻结了一份 settings，并用它决定数据库地址，但没有登记到 "
        "`tests/conftest.py::_SETTINGS_BINDING_MODULES` —— 换库后它们仍会连旧库"
        f"（典型的'临时库建表、真库读写'）: {missing}"
    )


def test_every_listed_module_sees_the_same_settings_instance(test_db):
    """清单里"名字加了、逻辑却没生效"也要红（`hasattr(module, "settings")` 是静默条件）

    未被导入的模块无法检查（也不该为了检查去 import —— `celery_app` 的 import 有
    broker 目录等副作用），因此只断言**当前已导入**的那些。
    """
    from app.config import get_settings

    fresh = get_settings()
    conftest = _conftest()
    stale = []
    for name in conftest._SETTINGS_BINDING_MODULES:
        module = sys.modules.get(name)
        if module is None:
            continue
        assert hasattr(module, "settings"), f"{name} 在清单里，却没有模块级 `settings`（清单写错了？）"
        if module.settings is not fresh:
            stale.append(name)
    assert not stale, f"这些模块仍持有换库前的 settings 实例: {stale}"


# ---------------------------------------------------------------------------
# ⑤ 没有接 `test_db` 的用例：默认会话库也必须是临时文件
# ---------------------------------------------------------------------------


def test_session_database_is_a_temp_file_not_the_real_db():
    """fixture 之外（默认状态）解析出来的引擎也**绝不能**是真库

    这是"没接 fixture 的用例"的默认落点：`conftest` 在 import 阶段把
    `DATABASE_URL` 设到会话临时库。若哪一天这条默认值被改成"跟随 .env"，
    真库就会重新成为默认落点 —— 而那正是历史上 `test_task_runs.py` 往生产库写用户的原因。
    """
    from app import database as db_mod

    conftest = _conftest()
    url = str(db_mod.get_engine().url)
    assert not conftest._points_at_real_db_url(url), f"默认引擎指向了真库: {url}"
    normalized = url.replace("\\", "/")
    assert "engramnote-test-session-" in normalized or "tmp_test" in normalized, f"默认引擎不是临时库: {url}"
