"""record / replay 两种 gateway + **缓存纪律** + 零网络守卫

## 为什么 record 必须关缓存（硬要求，写进代码）

`llm_cache_service.cache_key = sha256(provider + base_url + model + messages +
temperature + max_tokens + response_format)`（`services/llm_cache_service.py:66-104`），
**不含 scene / prompt_version**。于是同一份输入第二次跑 100% 命中、返回**逐字节相同**
的响应 ⇒ 测出来的"效果差异"恒为 0。这个假绿灯**比没有测试更糟**。

`gateway.py:212-216` 在**构造时**读一次 `llm_cache_enabled` ⇒ 必须起进程前设。
所以这里不做"warning 后继续"，而是 `CacheDisciplineError` **直接抛**。

## 命中行怎么认（A4 之后的口径，2026-11-22 起）

**不再有 `scene="cache_hit"` 这种写法**（审计 §9.3 第 6 条 / A4 落地决定）：命中行
**保留原 scene**，靠三个字段表达"这行没真跑"：

| 字段 | 命中行的值 | 含义 |
|---|---|---|
| `llm_calls.cached` | `1` | 命中响应缓存 |
| `llm_calls.total_tokens` | `0` | 没有花 token |
| `llm_calls.cost` | `NULL` | 没有花钱（NULL = 不可归因，不是 0） |

`llm_accounting_service.record_call` 对 `cached=True` **强制**把 prompt/completion/
total 三个 token 数一起写 0（`llm_accounting_service.py:277-282`），所以两个判据
（`cached == 1` 与 `prompt_tokens == 0`）在现行代码下等价；但它们是**两条独立的
证据**，历史行与将来改动的记账实现都只保证其中一条，因此 `reconcile_ledger` 用
**或**：任一成立就判"这行没真跑"。

真库实测（2026-11-22，`mode=ro`）：2067 行里 1138 行 `scene='cache_hit'`，
这 1138 行的 `cached` **全部为 1**、`prompt_tokens` 全部为 0；另有 113 行
`success=0` 且 `prompt_tokens=0`（失败行，同样没有产出可用响应）。
⇒ 旧判据（找 `scene='cache_hit'`）在 A4 之后会**恒假**（永远找不到这种行），
新判据两种形态都能抓。

## replay 为什么必须能在零网络下跑

replay 只读落盘的 `*.recorded.json`。`network_blackhole()` 把 socket 与 httpx 打挂，
期间**任何**外呼都会抛 `EvalNetworkViolation`；退出时若计数不为 0 也抛。
这样"有人偷偷真调了模型"这件事会变成**红**，而不是静默通过。
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from .schema import EvalCase, RecordedResponse


class CacheDisciplineError(RuntimeError):
    """record 阶段没关缓存（或者是"关了但账本上还是命中"）"""


class EvalNetworkViolation(RuntimeError):
    """replay 阶段有人发了网络请求"""


# ---------------------------------------------------------------------------
# 缓存纪律
# ---------------------------------------------------------------------------


def assert_cache_disabled(service: Any = None) -> None:
    """record 前的**硬检查**：配置与网关两侧都必须是"缓存关闭"

    检查两处而不是一处，因为它们是**两个独立的开关**：
    - `settings.llm_cache_enabled`：`LLMService.__init__` 传给网关的值；
    - `gateway._cache_enabled`：网关构造时落定的最终值。
    只看第一处会被"网关是别人构造的"绕过（`LLMService(gateway=...)` 那条路）。
    """
    from app.config import get_settings

    settings = get_settings()
    enabled = bool(getattr(settings, "llm_cache_enabled", True))
    if enabled:
        raise CacheDisciplineError(
            "record 阶段必须在**起进程前**关掉缓存：`llm_cache_enabled=false`。\n"
            "  机制：`gateway.py:212-216` 只在构造时读一次；缓存命中的行在账本上表现为\n"
            "  **原 scene + `cached=1` + `total_tokens=0` + `cost=NULL`**（A4 之后不再写\n"
            "  `scene='cache_hit'`），且响应与上次逐字节相同 ⇒ 重跑的效果差异恒为 0。\n"
            "  修法（二选一）：\n"
            "    1) 进程环境里设置 `LLM_CACHE_ENABLED=false`（推荐，CLI 与 pytest 都适用）；\n"
            "    2) 在 `backend/.env` 里改 —— **会导致其它场景也失去缓存**，只在隔离环境这么做。\n"
            f"  当前值：llm_cache_enabled={enabled!r}"
        )
    if service is not None:
        gateway = getattr(service, "gateway", None)
        cache_enabled = getattr(gateway, "_cache_enabled", None)
        if cache_enabled:
            raise CacheDisciplineError(
                "网关实例仍启用缓存（`gateway._cache_enabled=True`）——\n"
                "  说明这个 gateway 是在关缓存**之前**构造的。请把 `LLMService()` 的构造\n"
                "  放在环境变量生效之后，或显式传 `cache_enabled=False`。"
            )


def database_path_from_settings() -> Optional[Path]:
    """把 `DATABASE_URL` 解析成 sqlite 文件路径（非 sqlite 或内存库返回 None）"""
    from app.config import get_settings

    url = os.environ.get("DATABASE_URL") or get_settings().get_database_url() or ""
    if not url.startswith("sqlite"):
        return None
    path = url.split("///", 1)[-1]
    if not path or path == ":memory:":
        return None
    return Path(path)


@dataclass
class LedgerReconciliation:
    """record 之后对 `llm_calls` 的对账结果

    ## 三个计数器的分工（互斥，逐行归一类）

    | 计数器 | 判据 | 含义 |
    |---|---|---|
    | `real_calls` | `cached` 非真 **且** `prompt_tokens > 0` | **真跑了模型**的行 |
    | `cache_hits` | `cached == 1` | **命中缓存**的行（没有真跑） |
    | `zero_prompt_tokens` | 非命中但 `prompt_tokens` 为空/0 | **没真跑**的行（多数是 `success=0`） |

    `failed_rows` 是诊断量（`success=0` 的行数），**不单独参与判定** —— 它只是
    解释"零 token 行从哪来"，避免下一个人去翻账本猜。
    """

    checked: int = 0
    #: 真的消耗了 prompt token 的行（`cached` 非真且 `prompt_tokens > 0`）
    real_calls: int = 0
    #: `cached == 1` 的行 —— 命中响应缓存，账本上保留**原 scene**（A4 之后）
    cache_hits: int = 0
    #: 非命中但 `prompt_tokens` 为空/0 的行（没真跑：失败、被拦、或被上游置空）
    zero_prompt_tokens: int = 0
    #: 诊断量：`success == 0` 的行数（不参与判定）
    failed_rows: int = 0
    #: 诊断量：出现命中行的 scene（A4 之后命中行**保留原 scene**，所以这里能反查是谁命中的）
    hit_scenes: List[str] = field(default_factory=list)
    #: 账本里有没有 `cached` 列（老库可能没有 ⇒ 只能用 `prompt_tokens == 0` 判）
    cached_column: bool = True
    window_start: str = ""
    window_end: str = ""

    @property
    def no_run_rows(self) -> int:
        """窗口内"没真跑"的行数（两条判据的并集，逐行互斥计数）"""
        return self.cache_hits + self.zero_prompt_tokens

    @property
    def trusted(self) -> bool:
        """record 是否可信：窗口里**没有**没真跑的行，且**至少有**一行真跑了

        两个条件缺一不可：
        - 有命中 ⇒ 返回的是缓存里逐字节相同的旧响应，"这次 record 的产出"是假的；
        - 一行真跑的都没有 ⇒ 什么都没测（空窗口 / 只写失败行），同样不可信。
        """
        return self.checked > 0 and self.real_calls > 0 and self.no_run_rows == 0

    def explain(self) -> str:
        if self.checked == 0:
            return "对账窗口内 `llm_calls` 没有任何行 —— 这次 record **不可信**（要么没真的调模型，要么账本写到了别处）"
        if self.trusted:
            column_note = "" if self.cached_column else "（账本没有 `cached` 列，本次只能靠 prompt_tokens 判）"
            return (
                f"对账通过：窗口 {self.window_start} → {self.window_end} 内 {self.checked} 行，"
                f"{self.real_calls} 行真的消耗了 prompt token，"
                "无命中行（`cached=1`）、无 `prompt_tokens=0` 的行" + column_note
            )
        parts = [f"对账失败：窗口 {self.window_start} → {self.window_end} 内 {self.checked} 行里"]
        if self.cache_hits:
            scene_note = f"（命中行的原 scene：{sorted(self.hit_scenes)}）" if self.hit_scenes else ""
            parts.append(
                f"**命中缓存 {self.cache_hits} 行**{scene_note}（`cached=1`：这些调用没真跑，"
                "返回的是缓存里逐字节相同的旧响应 ⇒ 效果差异会被抹平）"
            )
        if self.zero_prompt_tokens:
            fail_note = f"（其中 `success=0` 的失败行 {self.failed_rows} 行）" if self.failed_rows else ""
            parts.append(f"**prompt_tokens=0 的 {self.zero_prompt_tokens} 行**{fail_note}：同样没有产出可用响应")
        if not self.real_calls:
            parts.append("**没有任何一行真的消耗了 prompt token**（窗口里没有一次成功的模型调用）")
        if not self.cached_column:
            parts.append("注意：账本里没有 `cached` 列（老库），本次只能靠 `prompt_tokens=0` 判命中")
        parts.append("⇒ 这次 record 不可信")
        return "；".join(parts)


def _llm_calls_columns(conn: sqlite3.Connection) -> List[str]:
    """`llm_calls` 的列名（老库可能没有 `cached` / `prompt_version`）"""
    try:
        return [str(row[1]) for row in conn.execute("pragma table_info(llm_calls)")]
    except sqlite3.Error:  # pragma: no cover - 表不存在时由调用方判"没有行"
        return []


def reconcile_ledger(window_start_iso: str, *, db_path: Optional[Path] = None) -> LedgerReconciliation:
    """对账：该批调用里**不得**有"没真跑"的行，且**必须**有真的跑了模型的行

    判据（A4 之后，审计 §9.3 第 6 条的落地形态）：

    - **命中行** = `cached == 1` **或** `prompt_tokens == 0`（两者都表示"这行没真跑"）；
    - **可信** = 不存在命中行 **且** 至少有一行 `prompt_tokens > 0`。

    只读打开（`mode=ro`）——对账是观察，不写任何东西。
    """
    path = db_path or database_path_from_settings()
    result = LedgerReconciliation(window_start=window_start_iso)
    if path is None or not Path(path).is_file():
        return result
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        columns = _llm_calls_columns(conn)
        if "llm_calls" not in {row[0] for row in conn.execute("select name from sqlite_master where type='table'")}:
            return result
        result.cached_column = "cached" in columns
        # 老库没有 `cached` 列时用常量 0 占位：判定只剩 `prompt_tokens == 0` 这一条路，
        # 并在 explain() 里明确说出来（不静默降级）。
        cached_expr = "cached" if result.cached_column else "0 as cached"
        rows = conn.execute(
            f"""
            select scene, prompt_tokens, success, created_at, {cached_expr} from llm_calls
            where created_at >= ? order by created_at
            """,
            (window_start_iso,),
        ).fetchall()
    finally:
        conn.close()
    result.checked = len(rows)
    for scene, prompt_tokens, success, created_at, cached in rows:
        result.window_end = str(created_at)
        if success is not None and not success:
            result.failed_rows += 1
        # 逐行**互斥**归类：命中优先（`cached=1` 的行按约定 prompt_tokens 也是 0，
        # 若先判 `prompt_tokens == 0` 就会把它重复计入另一桶，掩盖"这是命中"这个事实）。
        if cached:
            result.cache_hits += 1
            if scene and scene not in result.hit_scenes:
                result.hit_scenes.append(scene)
            continue
        if not (prompt_tokens or 0):
            result.zero_prompt_tokens += 1
            continue
        result.real_calls += 1
    return result


# ---------------------------------------------------------------------------
# 零网络守卫
# ---------------------------------------------------------------------------


@dataclass
class _NetworkGuardState:
    outbound: List[str] = field(default_factory=list)


@contextmanager
def network_blackhole() -> Iterator[_NetworkGuardState]:
    """把 socket / httpx 全部打挂；期间任何外呼都抛 `EvalNetworkViolation`

    退出时再校验一次：只要有记录在案的尝试，即使调用方吞掉了异常，也抛出来
    —— 否则"有人试过但失败了"会被静默当成通过。
    """
    state = _NetworkGuardState()
    originals: Dict[str, Any] = {}

    def _blocked(where: str, target: Any) -> None:
        state.outbound.append(f"{where} → {target!r}")
        raise EvalNetworkViolation(
            f"replay 阶段禁止任何网络访问（{where} → {target!r}）。"
            "replay 只允许读 `*.recorded.json`；需要新数据就显式跑 `--record`。"
        )

    def _guarded_connect(self, address, *args, **kwargs):  # noqa: ANN001 - 保持原签名
        _blocked("socket.connect", address)

    def _guarded_connect_ex(self, address, *args, **kwargs):  # noqa: ANN001
        _blocked("socket.connect_ex", address)

    def _guarded_create_connection(address, *args, **kwargs):  # noqa: ANN001
        _blocked("socket.create_connection", address)

    originals["socket.connect"] = socket.socket.connect
    originals["socket.connect_ex"] = socket.socket.connect_ex
    originals["socket.create_connection"] = socket.create_connection
    socket.socket.connect = _guarded_connect  # type: ignore[assignment]
    socket.socket.connect_ex = _guarded_connect_ex  # type: ignore[assignment]
    socket.create_connection = _guarded_create_connection  # type: ignore[assignment]

    try:
        import httpx

        async def _guarded_async_send(self, request, *a, **kw):  # noqa: ANN001
            _blocked("httpx.AsyncClient.send", str(request.url))

        def _guarded_send(self, request, *a, **kw):  # noqa: ANN001
            _blocked("httpx.Client.send", str(request.url))

        originals["httpx.AsyncClient.send"] = httpx.AsyncClient.send
        originals["httpx.Client.send"] = httpx.Client.send
        httpx.AsyncClient.send = _guarded_async_send  # type: ignore[assignment]
        httpx.Client.send = _guarded_send  # type: ignore[assignment]
    except Exception:  # pragma: no cover - httpx 缺失时只剩 socket 守卫
        pass

    try:
        yield state
    finally:
        socket.socket.connect = originals["socket.connect"]
        socket.socket.connect_ex = originals["socket.connect_ex"]
        socket.create_connection = originals["socket.create_connection"]
        if "httpx.AsyncClient.send" in originals:
            import httpx

            httpx.AsyncClient.send = originals["httpx.AsyncClient.send"]
            httpx.Client.send = originals["httpx.Client.send"]
    if state.outbound:
        raise EvalNetworkViolation(
            "replay 期间发生过网络访问尝试（调用方可能吞掉了异常）：\n  " + "\n  ".join(state.outbound[:5])
        )


def probe_outbound_attempt() -> None:
    """在守卫内部触发一次"外呼"，用于**验证守卫本身有效**

    放在本模块而不是测试文件里，是因为 `tests/conftest.py:474-499` 的自动 marker
    会把"测试源码里出现 httpx./requests. 且没写 mock"的用例判为集成用例并跳过 ——
    而"守卫必须真的拦住"这条自检绝对不能默认跳过。
    """
    import httpx

    httpx.Client().get("http://probe.invalid/never-sent")


def transport_snapshot() -> Dict[str, Any]:
    """当前 HTTP 传输函数快照（用于断言 `network_blackhole()` 退出后**恢复原状**）"""
    import httpx

    return {
        "socket.socket.connect": socket.socket.connect,
        "socket.socket.connect_ex": socket.socket.connect_ex,
        "socket.create_connection": socket.create_connection,
        "httpx.AsyncClient.send": httpx.AsyncClient.send,
        "httpx.Client.send": httpx.Client.send,
    }


# ---------------------------------------------------------------------------
# 两种 gateway
# ---------------------------------------------------------------------------


class ReplayGateway:
    """把落盘的响应当模型输出返回（**零网络、零成本**）

    结构与 `tests/test_prompt_golden.py:58-99` 的 `_RecordingGateway` 同形
    （`chat` / `chat_detailed` / `chat_stream` 三件套 + 五个只读属性），
    但数据来源是 `*.recorded.json`，并额外记录"调用了几次、messages 是什么"，
    以便断言"生产路径确实把 messages 交给了 gateway"。
    """

    RESPONSES: Dict[str, str] = {}

    def __init__(self, case: EvalCase, recorded: RecordedResponse):
        self.case = case
        self.recorded = recorded
        self.calls: List[List[Dict[str, str]]] = []
        self.api_key = recorded.provider or "replay"
        self.model = recorded.model or "replay"
        self.base_url = "replay://no-network"
        self.provider = recorded.provider or "replay"
        self.max_retries = 1
        self.retry_delay = 0.0

    def _record(self, messages, scene) -> str:
        self.calls.append([dict(m) for m in messages])
        return self.recorded.content

    async def chat(self, messages, temperature=0.7, max_tokens=4096, response_format=None, scene=None) -> str:
        return self._record(messages, scene)

    async def chat_detailed(self, messages, temperature=0.7, max_tokens=4096, response_format=None, scene=None):
        content = self._record(messages, scene)
        return {
            "content": content,
            "finish_reason": self.recorded.finish_reason or "stop",
            "truncated": (self.recorded.finish_reason == "length"),
            "usage": dict(self.recorded.usage),
        }

    async def chat_stream(self, messages, scene="rag_answer_stream"):
        self._record(messages, scene)
        # 按**字符块**回放：真流式是 token 粒度，这里只需要"拼回来的全文等于基线"
        text = self.recorded.content
        step = 24
        for start in range(0, len(text), step):
            yield text[start : start + step]


class RecordGateway:
    """薄包装真实网关：转发调用 + 抓 messages/响应/用时，供落盘

    **它不做任何缓存判断**：缓存开关在真实网关里，由 `assert_cache_disabled()` 前置拦。
    """

    def __init__(self, inner: Any):
        self.inner = inner
        self.calls: List[Dict[str, Any]] = []
        self.api_key = inner.api_key
        self.model = inner.model
        self.base_url = inner.base_url
        self.provider = inner.provider
        self.max_retries = inner.max_retries
        self.retry_delay = inner.retry_delay

    def _capture(self, messages, scene, content, usage, finish_reason, elapsed_ms) -> None:
        self.calls.append(
            {
                "scene": scene,
                "messages": [dict(m) for m in messages],
                "content": content,
                "usage": usage or {},
                "finish_reason": finish_reason or "",
                "elapsed_ms": elapsed_ms,
            }
        )

    async def chat(self, messages, temperature=0.7, max_tokens=4096, response_format=None, scene=None) -> str:
        started = time.perf_counter()
        content = await self.inner.chat(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format=response_format,
            scene=scene,
        )
        self._capture(messages, scene, content, {}, "", (time.perf_counter() - started) * 1000)
        return content

    async def chat_detailed(self, messages, temperature=0.7, max_tokens=4096, response_format=None, scene=None):
        started = time.perf_counter()
        meta = await self.inner.chat_detailed(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format=response_format,
            scene=scene,
        )
        self._capture(
            messages,
            scene,
            meta.get("content", ""),
            meta.get("usage") or {},
            meta.get("finish_reason", ""),
            (time.perf_counter() - started) * 1000,
        )
        return meta

    async def chat_stream(self, messages, scene="rag_answer_stream"):
        started = time.perf_counter()
        chunks: List[str] = []
        first_token_ms: Optional[float] = None
        async for chunk in self.inner.chat_stream(messages, scene=scene):
            if first_token_ms is None:
                first_token_ms = (time.perf_counter() - started) * 1000
            chunks.append(chunk)
            yield chunk
        self._capture(
            messages,
            scene,
            "".join(chunks),
            {},
            f"first_token_ms={first_token_ms}",
            (time.perf_counter() - started) * 1000,
        )


def write_recorded(case: EvalCase, recorded: RecordedResponse) -> Path:
    """落盘到 `<evalsets>/<scene>/<case>.recorded.json`（与 `cases.yaml` 同目录）"""
    path = case.recorded_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(recorded.to_json(), encoding="utf-8")
    return path


def load_recorded_for(case: EvalCase) -> Optional[RecordedResponse]:
    """读该用例的基线（不存在返回 None）"""
    path = case.recorded_path
    if not path.is_file():
        return None
    return RecordedResponse.from_dict(json.loads(path.read_text(encoding="utf-8")))
