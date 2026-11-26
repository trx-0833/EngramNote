"""
FastAPI 应用入口模块

本模块是 EngramNote 后端服务的启动入口，负责创建和配置 FastAPI 应用实例。

主要职责：
- 定义应用生命周期管理（启动时初始化数据库）
- 配置 CORS 中间件（允许前端开发服务器跨域访问）
- 注册 API 路由（统一挂载到 /api 前缀下）
- 提供健康检查（/health，存活）与就绪检查（/ready，可服务）端点
- 按运行环境决定交互式 schema 端点（/docs、/openapi.json、/redoc）是否注册

设计决策：
- 使用 lifespan 上下文管理器替代 on_event 装饰器（FastAPI 推荐方式）
- CORS 仅允许开发服务器域名，生产环境应配置为实际前端域名
- 所有 API 路由统一挂载到 /api 前缀，便于反向代理和版本管理
- 应用由 `create_app()` 工厂构造（阶段 0.10）：应用的一部分行为取决于
  运行环境（schema 端点是否注册），而"模块级直接构造"会把这件事冻结在
  import 那一刻 —— 一个进程只能验证一种姿态。工厂让测试显式传入另一份
  配置、构造出另一种姿态的应用来断言，同时模块级 `app` 保持原样。

Celery 启动说明（独立进程，不嵌入 FastAPI）：
- 启动 Celery Worker（处理异步任务）：
    celery -A app.tasks.celery_app worker --loglevel=info
- 启动 Celery Beat（定时任务调度器）：
    celery -A app.tasks.celery_app beat --loglevel=info
- Beat 必须作为独立进程运行，不能嵌入 FastAPI 进程，
  否则在多 worker 部署时会导致重复调度。
"""

from contextlib import asynccontextmanager
import logging
import os
from typing import Any, Dict, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .api.router import api_router
from .version import __version__
from .config import Settings, get_settings
from .core import context
from .core import i18n
from .core.error_messages import resolve_http_status_message
from .core.logging_config import setup_logging
from .core.tempfile_compat import apply_tempfile_compat
from .database import get_session_factory, init_db
from .middleware.error_handler import ErrorHandlerMiddleware
from .middleware.rate_limit import RateLimitMiddleware
from .middleware.request_context import RequestContextMiddleware
from .schemas.common import HealthResponse
from .services.llm_accounting_service import LLMQuotaExceeded

# 获取全局配置
settings = get_settings()
logger = logging.getLogger(__name__)


def _workers_from_cli_args() -> str:
    """从 sys.argv 解析 uvicorn 的 --workers/-w 值（CLI 部署路径的守卫信号）

    2026-11 审计 06-Blocker：`uvicorn app.main:app --workers 4` 走 CLI 时
    **不设置** WEB_CONCURRENCY / UVICORN_WORKERS（实测 uvicorn 0.52 的
    config.py 只在 env / 配置文件路径读取），守卫曾因此对文档示范命令静默
    放行。CLI 参数经 multiprocessing spawn 进入 worker 子进程的 sys.argv，
    据此补一道解析。

    只做"信号"级解析：缺值/解析不出都返回空串，交给上层按
    "未配置 = 默认单进程"处理，避免把无害命令行形态误判成多 worker。
    """
    import sys

    argv = list(sys.argv or [])
    for i, arg in enumerate(argv):
        if arg in ("--workers", "-w"):
            if i + 1 < len(argv):
                return argv[i + 1]
            return ""
        if arg.startswith("--workers="):
            return arg.split("=", 1)[1]
    return ""


def _enforce_single_writer() -> None:
    """SQLite 路线下的单写者守卫（overhaul-plan 决策 D1=B / 附录 E.6 方案 A）

    ## 为什么必须显式拦住

    SQLite 全库只有一个写锁。`uvicorn --workers N`（N>1）会起 N 个**独立进程**，
    每个进程各有一个连接池，于是：

    - WAL 只允许"一写多读"，多进程写会在 `busy_timeout`（30 秒）耗尽后
      抛 `database is locked`。30 秒是很长的等待 —— 表现为请求莫名卡半分钟
      然后 500，而不是干脆失败。
    - 更隐蔽的是 `RateLimitMiddleware` 的滑动窗口、`tasks/common.py` 的
      引擎缓存都是**进程内**状态。多进程下每个进程各算各的，
      限流阈值实际变成 N 倍，看起来"限流没生效"。

    这类问题不会被单元测试发现（测试是单进程的），只会在部署后以
    "偶发 500 / 限流失效"的形态出现，排查成本极高。所以在启动时直接拒绝
    比事后调试便宜得多。

    ## 为什么是拒绝而不是自动降为 1

    静默把 N 改成 1 会让运维以为多进程部署成功了，实际只跑了一个 worker。
    宁可启动失败并说清楚原因，也不要一个"看起来正常但能力被悄悄削掉"的服务。

    检测来源（2026-11 审计 06-Blocker 补齐）：WEB_CONCURRENCY / UVICORN_WORKERS
    环境变量（gunicorn 或显式配置）+ 命令行 --workers/-w（uvicorn CLI 路径，
    该路径不设置上述环境变量，此前守卫对文档里的示范命令静默放行）。

    Raises:
        RuntimeError: 使用 SQLite 且检测到多 worker 配置
    """
    import os

    from .database import _sqlite

    if not _sqlite():
        return

    raw = (os.environ.get("WEB_CONCURRENCY") or os.environ.get("UVICORN_WORKERS") or "").strip()
    if not raw:
        # CLI 路径兜底（2026-11 审计 06-Blocker）：见 _workers_from_cli_args 的说明
        raw = _workers_from_cli_args()
    if not raw:
        # 未显式配置：默认单进程（uvicorn 默认即 1），安全
        return

    try:
        workers = int(raw)
    except ValueError:
        raise RuntimeError(
            f"无法解析 worker 数量环境变量: WEB_CONCURRENCY={raw!r}。请设为整数 1，或改用 PostgreSQL。"
        ) from None

    if workers > 1:
        raise RuntimeError(
            f"检测到 {workers} 个 worker，但当前数据库是 SQLite。\n"
            "SQLite 全库只有一个写锁，多进程写会在 busy_timeout 耗尽后抛 "
            "database is locked；且限流/引擎缓存等进程内状态会各自为政"
            "（限流阈值实际放大为 N 倍）。\n"
            "请选择其一：\n"
            "  1) 固定单写者（本项目当前路线）：WEB_CONCURRENCY=1；\n"
            "  2) 迁移到 PostgreSQL（overhaul-plan 手术刀 1）。\n"
            "详见 docs/overhaul-plan.md 附录 E.6 与 docs/sqlite-single-writer.md。"
        )


@asynccontextmanager
def _log_security_posture() -> None:
    """启动时打印**生效的**安全姿态（阶段 6.8）

    ## 为什么需要它

    阶段 4.10 把 `debug` 拆成了三个开关之后，"当前跑在什么姿态下"不再是一个
    布尔值能看出来的。而**部署事故的典型形态正是姿态不对**：
    生产环境误用 `APP_ENV=dev` → 异常会回吐 traceback（泄露堆栈与路径）、
    JWT 密钥在缺失时自动生成（多实例之间密钥不一致，且换容器即失效）；
    或者误开 `LOG_SQL=true` → 日志里出现 bcrypt 哈希与卡片正文。

    这些都不会报错，只会静静地降低安全性。因此在启动日志里**明确写一行**
    生效姿态，并在危险组合下额外告警 —— 让"配错了"在启动那一刻就可见，
    而不是等到出事。

    ⚠️ 它只记录，不阻止启动：把"生产环境不能用 dev"硬编码成拒绝启动，
    会让本地开发与演示环境无法运行（本项目正是本地跑为主）。
    可观测 + 显式告警是这里更合适的手段。
    """
    from .config import get_settings

    cfg = get_settings()
    logger.info(
        "安全姿态 | app_env=%s | LLM=%s | SQL 日志=%s | traceback 回吐=%s | JWT 密钥=%s",
        cfg.app_env,
        cfg.get_llm_config()["provider"],
        "开" if cfg.log_sql else "关",
        "开" if cfg.is_dev else "关",
        "已配置" if cfg.jwt_secret_key else "缺失",
    )
    if cfg.is_dev:
        logger.warning(
            "当前为开发环境（APP_ENV=dev）：异常会回吐 traceback，"
            "JWT 密钥在缺失时会自动生成到 data/.jwt-secret。"
            "**生产部署务必设为 APP_ENV=prod 并显式配置 JWT_SECRET_KEY**"
        )
    if cfg.log_sql:
        logger.warning("已开启 SQL 日志（LOG_SQL=true）：日志包含 bcrypt 哈希与知识卡片/题目正文，请勿用于生产")

    # 缺 LLM Key 时**显式说明哪些功能不可用**（阶段 2.3 起）
    #
    # ## 为什么要在这里说，而不是等第一次调用失败
    #
    # 没有 Key 时 config 层不做拦截（这是对的：检索、清洗、复习、图谱的
    # 非 LLM 部分都还能用），但用户第一次点"AI 理解"只会看到一句
    # "API key not configured"，不知道**范围**有多大 —— 于是会以为整个应用坏了。
    # 启动时把边界一次讲清楚，比在十几个入口各报一次错便宜得多。
    configured = [
        name
        for name, key in (
            ("DEEPSEEK_API_KEY", cfg.deepseek_api_key),
            ("GLM_API_KEY", cfg.glm_api_key),
        )
        if (key or "").strip()
    ]
    if not configured:
        logger.warning(
            "未配置任何 LLM API Key（DEEPSEEK_API_KEY / GLM_API_KEY）："
            "**AI 理解、自动出题、RAG 问答、图谱关系推断、选中文本提问**将不可用；"
            "上传转换、规则清洗、检索（BM25/向量）、间隔重复复习、学习报告**不受影响**。"
            "配置方法见 backend/.env.example。"
        )
    if not (cfg.mineru_api_token or "").strip():
        logger.info(
            "未配置 MINERU_API_TOKEN：PDF **云端解析**不可用"
            "（MINERU_BACKEND=vlm-http-client 时需要它）；"
            "本地解析需另装 MinerU 4.x（pip install -r requirements-mineru.txt）"
            "并下载对应档位模型（mineru-kit models download --tier %s）。"
            "Markdown / 图片 / Office 不受影响。",
            getattr(cfg, "mineru_tier", "standard"),
        )


async def lifespan(app: FastAPI):
    """
    应用生命周期管理

    在应用启动时执行初始化操作（如创建数据库表），
    yield 之后为应用关闭时的清理逻辑（当前无需清理）。

    Args:
        app: FastAPI 应用实例
    """
    # 启动时：运行环境兼容（替换 tempfile.mkdtemp，详见 core/tempfile_compat.py）
    apply_tempfile_compat()
    # 启动时：初始化日志配置
    setup_logging()
    # 启动时：拒绝会破坏 SQLite 单写者假设的部署配置
    _enforce_single_writer()
    # 启动时：把生效的安全姿态写进日志（阶段 6.8）
    _log_security_posture()
    logger.info("EngramNote 应用启动")
    # 启动时：初始化数据库，创建所有数据表
    await init_db()
    yield
    # 关闭时：释放共享 LLM HTTP 客户端，见 docs/decisions.md#F-05
    try:
        from .services.llm_service import close_llm_client

        close_llm_client()
        logger.info("EngramNote 应用关闭：已释放 LLM 共享客户端")
    except Exception as e:
        logger.warning(f"关闭 LLM 共享客户端失败: {e}")


# ===========================================================================
# 阶段 0.10：交互式 schema 端点的环境闸门
# ===========================================================================


def _schema_endpoint_kwargs(cfg: Settings) -> dict[str, Any]:
    """按运行环境决定 `/docs`、`/openapi.json`、`/redoc` 是否注册（阶段 0.10）

    ## 生产姿态：**整体关闭**（不注册路由），而不是"加保护"

    这三条路由只服务一种人：正在读这份 API 的开发者。它们不是产品功能，
    所以在生产姿态下直接不注册（FastAPI 原生开关：三个都传 `None`，
    其 `setup()` 里每一段都被 `if self.openapi_url` 守着，于是一条也不留）。

    **为什么不选"加认证"**（计划原文是"生产关闭**或**加保护"，这里明确选前者）：

    1. `/docs` 是**浏览器**去取 `/openapi.json` 的（Swagger UI 的 JS 自行发请求），
       给它套 Bearer 认证需要额外的 OAuth 转发/代理；而"在浏览器里看文档"
       这件事在生产部署里本来就没有需求（要读文档去 dev 环境读）。
    2. 本项目**没有管理员角色**这一层 —— 任何已登录用户都能拿到同一份 schema，
       于是"加保护"实际只是把"公开"变成"对每个注册用户公开"，
       安全收益接近于零，却多出一个需要维护与验证的中间件。
    3. `/openapi.json` 对攻击者是**侦察**：一次匿名请求即可拿到全部路由、
       参数名与认证方案。要挡住侦察，最省事且**不会被配错**的做法就是让它
       不存在 —— `None` 是声明式的，没有"忘了加依赖"或"鉴权分支写反了"的形态。

    ## 为什么不破坏本项目的工具链

    `backend/scripts/dump_openapi.py` 走的是**进程内**的 `app.openapi()`：
    它从已注册的路由对象生成 schema，是纯内存计算，**不经过 HTTP 路由**，
    因此 `openapi_url=None` 对它没有任何影响（前端的类型/客户端生成照旧）。
    配套测试
    `tests/test_env_switches.py::TestSchemaEndpointGating::test_in_process_schema_survives_production_posture`
    把这件事钉住了 —— 否则"为了关文档而弄坏前端生成"会是一次静默的倒退。

    ## dev 姿态保持原样

    三条路由都在（`/docs` 能点、`/openapi.json` 能取）：那是人操作 API 的方式，
    也是本项目日常工作的方式。判断依据**沿用既有的** `settings.is_dev`
    （`app_env` / 遗留 `debug` 折叠而来，见 `config.py`），不另立一套"是不是生产"。
    """
    if cfg.is_dev:
        return {
            "docs_url": "/docs",
            "redoc_url": "/redoc",
            "openapi_url": "/openapi.json",
        }
    return {"docs_url": None, "redoc_url": None, "openapi_url": None}


# ===========================================================================
# 阶段 0.10：/ready —— "这个实例现在能不能干活"，与 /health 分工不同
# ===========================================================================
#
# ## 为什么不能只留 /health
#
# `/health` 回答的是"**进程还活着吗**"：不碰数据库、不碰 broker、不碰外部服务，
# 只要事件循环还能回一个 JSON 就 200。这个语义是有意的 —— 它是**存活探针**
# （liveness），进程管理器用它决定"要不要重启"。
#
# 正因为用它决定重启，它**绝不能**因为某个依赖不可用而失败：一次数据库抖动
# 会让编排器把所有实例判定为死、成批重启；而重启既不修复数据库，还会打断
# 正在执行的任务（SQLite 单写者下还会留下锁与半截事务）。**"忙"和"坏"必须
# 分开表达** —— 这正是要同时有 /health 与 /ready 的原因，不是重复建设。
#
# `/ready` 回答的是"**现在能不能服务请求**"：数据库连得上、schema 在（表齐），
# 否则把流量从这个实例上摘掉（readiness 探针），但**不**重启它。
#
# ## 队列深度为什么只报告、不决定就绪
#
# broker 里堆了一万条消息说明"慢"，不说明"坏"：实例本身完全有能力接单。
# 把深度做成就绪判据会有两个后果 —— (1) 高峰期所有实例一起被判为未就绪，
# 负载均衡器于是把流量发给**空无一物**的实例（或直接 502）；
# (2) 若该判据被接到存活探针上，就是上面那种重启风暴。
# 背压是另一个机制（限流/扩容），不该混进就绪判定。因此 `/ready` 只把
# 深度**如实报出来**，状态码只由"能力"（数据库）决定。
#
# ## 索引积压为什么也只报告、不决定就绪（2026-09-14 加）
#
# "有多少 chunk 还没有向量"属于同一类信息：它说明**检索质量暂时降级**
# （这些内容只被 BM25 检索到），不说明实例坏了。
#
# 这个数字是补上来的：2026-09-14 的全链路取证（附录 BN.4）发现，
# 清洗路径**刻意不写向量**（B 半要加载 4.3GB 模型），补嵌入只有人工脚本
# `scripts/embed_chunks.py`，而 Beat 调度表里没有这个任务 —— 于是"新导入的
# 资料什么时候进向量通道"取决于**有没有人记得跑脚本**，界面上也看不出来。
# 在决定要不要挂定时任务之前，先让它**可见**：一个恒为 0 的指标能证明"没有积压"，
# 一个没人看得见的指标什么都证明不了。


class DatabaseCheck(BaseModel):
    """`/ready` 的数据库检查结果

    `reason` 是**稳定原因码**而不是异常文本：`/ready` 与 `/health` 一样不能
    要求认证（探针不会带 Token），而异常文本里会有库路径、SQL 片段等内部信息
    （见 `tests/test_error_leakage.py` 的判据）。细节进服务端日志。
    """

    status: str
    reason: Optional[str] = None


class QueueDepth(BaseModel):
    """`/ready` 的队列深度快照

    三个数字的**各自含义**（不要相加，它们来自两个不同的存储）：

    - `depth`：broker 里**等待 worker 接手**的消息数 —— 这才是"还有多少在排队"；
    - `running`：`task_runs` 里正在执行的任务数；
    - `pending`：`task_runs` 里已建记录但尚未开始的任务数。

    `depth` 为 `None` 表示**当前后端测不到**（原因见 `source`），
    而不是"零"。用 `None` 而不是 0 是刻意的：0 会让"没测"与"真的没人排队"
    在监控面板上长得一模一样（与 `llm_calls.cost` 记 NULL 而非 0 同一条原则）。
    """

    depth: Optional[int] = None
    running: Optional[int] = None
    pending: Optional[int] = None
    #: `depth` 的来源；测不到时是原因码（如 `redis_broker_not_probed`）
    source: str


class IndexBacklog(BaseModel):
    """`/ready` 的索引积压快照（阶段 5.1 的取证发现的缺口）

    `pending_embeddings` = `chunks` 表里 `has_embedding = false` 的行数：
    这些内容**只被 BM25 检索到**，向量通道里还看不见它们
    （清洗路径刻意不写向量，补嵌入此前只有人工脚本 —— 2026-10-21 起
    由 Beat 的 `backfill_embeddings` 周期补齐，见 B2）。

    `None` 表示**当前测不到**（库不可用），而不是 0 —— 与 `QueueDepth.depth`
    同一条原则：0 会让"没测"与"真的没有积压"在监控面板上长得一模一样。

    ## 向量模型快照（D2-①，2026-10-21 加）

    `vector_models` / `vector_dims` / `degraded` 三件回答的是同一个问题：
    **库里现在的向量到底是谁算的。** 为什么必须有它：`EmbeddingService` 在
    可用内存不足时会**静默降级**（`embedding_service.py:66-83`：
    主模型 `BAAI/bge-m3`(1024 维) → 降级 `BAAI/bge-small-zh-v1.5`(512 维)），
    而那次降级**只在日志里留一行 WARNING** —— 界面上完全无感，用户与运维
    都无从得知（走查报告附录 C.1 实测触发过一次，结论是
    "降级本身是确凿的，而且用户无从得知"）。

    判据是**从库里读**的（`embedding_model` / `embedding_dim` 两列），
    不是读配置、也不是读进程内存 —— 因为算向量的进程是 worker，
    而 `/ready` 跑在 API 进程里，两者不是同一份内存状态。
    """

    pending_embeddings: Optional[int] = None
    #: 来源；测不到时是原因码（如 `chunks_unavailable`）
    source: str
    #: 已嵌入 chunk 用到的模型 → 条数；测不到时是 `None`
    vector_models: Optional[Dict[str, int]] = None
    #: 已嵌入 chunk 的维度 → 条数；测不到时是 `None`
    vector_dims: Optional[Dict[str, int]] = None
    #: `True` = 库里存在**多种**模型或维度（跨模型相似度无意义，检索结果不可比）
    degraded: Optional[bool] = None


class EmbeddingModelHealth(BaseModel):
    """`/ready` 健康项：**当前生效的嵌入模型是否已降级**（任务 A）

    ## 为什么它必须是独立一项，而不是塞进 `index.degraded` 那个布尔

    `index.degraded` 判的是"**库里**是否混着多种模型/维度"（既成事实、跨模型余弦
    无意义）；这一项判的是"**现在生效的模型**是不是配置的那一个"。两者可以同时为
    False（库里全是一种模型，但那种模型就是降级的那个 —— 今天真库**恰好**全
    `bge-m3`，所以这一项才是唯一能说出"worker 已经降级"的地方），也可以同时为
    True。合成一个布尔就再也分不清"历史残留混存"与"当下降级"。

    ## 数据来源（为什么不是现算内存）

    读 **worker 落盘的选择记录**（`embedding_service.model_health_snapshot`）。
    `/ready` 跑在 API 进程里，API 进程**从不加载**嵌入模型（模型隔离在 worker），
    也从来没有那段内存 —— 在这里调 `psutil` 量的是另一台机器/另一个时刻的可用内存，
    答的不是"worker 为什么降级"。

    ## 为什么降级不判 not-ready（写在这里，别改成 503）

    降级时应用**照样能用**：笔记、检索、问答都在，只是语义通道退化（新内容只有
    词法通道看得见、跨模型向量不可比）。把它做成 503 的后果是可预见的 ——
    低内存机器上的实例被负载均衡摘掉，用户拿到的是"服务不可用"，比"检索变差"
    严重得多。这与"队列深度只报告不判定""索引积压只报告不判定"是同一条判据：
    **退化 ≠ 坏**，`/ready` 的否答案只留给"数据库连不上 / schema 没就绪"。
    """

    #: `ok` / `degraded` / `failed` / `unknown`（含义见 `model_health_snapshot`）
    status: str
    #: 生效模型是否与配置模型不同；`None` = 测不到（不是"没降级"）
    degraded: Optional[bool] = None
    #: 配置里写的模型（`EMBEDDING_MODEL`）
    configured_model: str
    #: worker 实际载入的模型名；`None` = 一个都没载入 / 读不到记录
    effective_model: Optional[str] = None
    #: 稳定原因码：`ok` / `insufficient_memory` / `load_failure` / `load_failed` /
    #: `no_record` / `state_unreadable`
    reason_code: str
    #: **人读原因**（中文，例如"可用内存 3.1GB 低于阈值 4.0GB，改用降级模型 …"）。
    #: 这一项就是为了让运维不必翻日志才知道"为什么降级"。
    reason: str
    #: 做选择时的可用内存（GB）与当时的阈值（GB）—— 读记录，不是现算
    available_memory_gb: Optional[float] = None
    min_free_memory_gb: Optional[float] = None
    #: 记录写入时刻（worker 载入模型的那一刻）与来源码
    decided_at: Optional[str] = None
    source: str
    #: 恒为 False：告警项，**不影响状态码**（仍 200，理由见类 docstring）。
    #: 但它会让顶层 `status` 从 `ready` 变成 `warning`（见 `ReadinessResponse.checks_warnings`）——
    #: "不影响状态码"与"没有任何消费方"是两件事，2026-11-25 之前这里恰恰是后者。
    affects_readiness: bool = False


class MissingEmbeddingHealth(BaseModel):
    """`/ready` 健康项：**一条向量都没有的 chunk 数**（任务 A）

    ## 口径（与 `index.pending_embeddings` **故意不同**，不要互相换算）

    | 项 | 数什么 | 排除什么 |
    |---|---|---|
    | `index.pending_embeddings` | "还要补多少活"：没算过 **或** 模型与配置不符 | **排除**回收站笔记的 chunk |
    | `checks.chunks_missing_embedding` | "多少内容在向量通道里完全看不见"：`has_embedding=0` **或** `embedding IS NULL` | 什么都不排除（**含**回收站行） |

    两个数字不相等不是 bug：一个回答调度器"还剩多少活"，一个回答"语义检索缺口
    有多大"。混用会让"回收站里有 3 条没向量"看起来像"检索坏了"。

    ## 阈值（`ready_missing_embedding_warn_threshold`，默认 100）

    为什么是 100 而不是 0：补嵌入是 **beat 每 30 分钟一轮、单轮上限
    `BACKFILL_ROUND_LIMIT=100` 条**（`tasks/celery_app.py:252-254`、
    `tasks/embedding_tasks.py:557`）。刚导入一篇新笔记时这 100 条以内的缺口**只是
    一轮内的正常滞后**，把它当告警等于让指标常在报警 —— 常在报警的指标没人看。
    **超过一轮产能**才是"补不上"：那时缺口会持续增长，而本轮任务 A 的存在理由
    正是这件事此前**没有任何用户可见面**。

    ## 为什么它也不判 not-ready

    缺向量说明"这些内容只被 BM25 检索到"，不说明实例不能服务（与
    `index.pending_embeddings` 同一条判据）。真要说"坏"，坏的是补嵌入的产能，
    不是这个 API 实例。
    """

    #: `ok`（≤ 阈值）/ `backlog`（> 阈值）/ `unknown`（数不到）
    status: str
    #: `has_embedding=0 OR embedding IS NULL` 的行数；`None` = 测不到（不是 0）
    count: Optional[int] = None
    #: 告警阈值（来自配置，随响应下发，免得看板与后端各记一份）
    threshold: int
    #: 人读说明（含"超过一轮产能"这类可操作的解释）
    reason: str
    source: str
    affects_readiness: bool = False


class ShadowOrphanHealth(BaseModel):
    """`/ready` 健康项：**影子孤儿**（任务 B）

    ## 什么是影子孤儿（三桶，互不重叠）

    | 桶 | 判定 | 为什么是孤儿 |
    |---|---|---|
    | `quizzes_without_note` | `is_shadow=1 AND note_id IS NULL` | 清理与转正**都按 note_id 走**，`note_id` 为 NULL 的题既不在删除集合里、也永远匹配不到任何一篇笔记 ⇒ 谁也删不掉它 |
    | `cards_without_note` | `is_shadow=1 AND note_id IS NULL` | 同上：`cleanup_shadow_cards` / `promote_shadow_cards` 都要 note_id |
    | `blocked_shadow_cards` | `is_shadow=1 AND note_id IS NOT NULL`，且名下挂着至少一道上面那种题 | 卡本身有 note_id，但 `cleanup_shadow_cards` 会把"挡路的题"算进来 ⇒ 这张卡**每轮都被跳过**，永久留在 `skipped_cards` 里 |

    第三种是本轮新增的可见面：它是一张**看得见 note、却永远清不掉的影子卡**，
    此前只能靠翻 worker 日志里的 `skipped_cards` 才发现。

    ## `total` 的口径

    `total = ① + ②`，即**可按 note_id 清理掉的行数**；`blocked_shadow_cards`
    单独一列、**不**并入 `total`（那张卡本身有归属、也是用户看得见的行，并进来会让
    这个数与本仓库 `scripts/audit_quiz_orphans.py` 的 `shadow_orphan_total`
    —— 同样只数"题 + 卡" —— 对不上）。

    ## 为什么也不判 not-ready

    影子行对用户**不可见**（`review_service` 的到期查询过滤 `is_shadow`），
    它们不改变任何用户可见结果，只污染"重跑理解的清理路径"。判 not-ready 会把
    一次数据卫生问题升级成一次服务中断。
    """

    #: `ok`（三桶全 0）/ `orphaned` / `unknown`
    status: str
    quizzes_without_note: Optional[int] = None
    cards_without_note: Optional[int] = None
    blocked_shadow_cards: Optional[int] = None
    #: 三桶之和；`None` = 测不到
    total: Optional[int] = None
    reason: str
    source: str
    affects_readiness: bool = False


class ReadinessChecks(BaseModel):
    """`/ready` 的**独立健康项**容器（每项都能单独告警，不合并成一个布尔）

    三项的共同约定：

    1. **独立**：各自有 `status` 与 `reason`（人读）/`reason_code`（稳定码），
       看板可以只对其中一项报警；
    2. **`affects_readiness` 恒为 False**：它们都是"退化"而不是"不能干活"，
       状态码只由数据库决定（理由见各自 docstring）。2026-11-25 起它们**有**消费方：
       任一项非 `ok` 都会让顶层 `status` 变成 `"warning"` + `checks_warnings > 0`
       （仍 200）—— "不影响状态码"不等于"没人读"；
    3. **测不到 ≠ 没问题**：读不到时是 `status="unknown"` + `count/degraded=None`，
       不是 0 / False（与 `QueueDepth.depth` 记 None 而非 0 同一条原则）。
    """

    embedding_model_degraded: EmbeddingModelHealth
    chunks_missing_embedding: MissingEmbeddingHealth
    shadow_orphans: ShadowOrphanHealth


class ReadinessResponse(BaseModel):
    """`GET /ready` 的响应（200 与 503 **共用同一形状**）

    失败时保持同样的字段结构，探针与看板才能用一套解析逻辑同时处理两种情况
    （需要分支的只有 `status` 与状态码本身）。

    `checks` 是 2026-11-23 新增的**三个独立健康项**（见 `ReadinessChecks`）：
    它们全都 `affects_readiness=False` —— 只告警、不决定状态码。
    `database` / `queue` / `index` 三段的形状**一个字都没动**（前端与看板兼容）。

    ## `status` 自 2026-11-25 起是**三态**：`ready` / `warning` / `not_ready`

    改造前它只有两态（`ready` / `not_ready`），且**只由 `db_ok` 决定**：
    `checks` 里三项算出来的 `backlog` / `degraded` / `orphaned` / `unknown`
    **没有任何消费方** —— 实测 `chunks_missing_embedding=0/100/471` 三态
    全部 HTTP 200 + `status:"ready"`，而真库此刻 `embedding_model.json` 就是
    `degraded:true`（`bge-m3` → `bge-small-zh-v1.5`，内存 2.73GB < 4.0GB）。
    一个"永远绿"的顶层字段等于没有顶层字段，探针/看板的告警分支永远走不到。

    现在：

    | `status` | 状态码 | 何时 |
    |---|---|---|
    | `ready` | 200 | 库可用 **且** `checks_warnings == 0` |
    | `warning` | **200** | 库可用，但有非绿健康项（退化/积压/孤儿/测不到） |
    | `not_ready` | 503 | 库不可达或 schema 未就绪 |

    ⚠️ `warning` **仍然 200**：这三项都是"退化"而不是"不能干活"
    （与 `index.pending_embeddings`、队列深度同一条判据）。把它们做成 503
    会让低内存机器被负载均衡摘掉 —— 那正是 2026-11-23 明确拒绝过的取舍。
    `affects_readiness` 因此保持恒为 False（它表达的是"是否影响状态码"），
    而"顶层有没有非绿信号"由 `checks_warnings` 承担 —— 两者不是同一件事。
    """

    #: `ready` / `warning` / `not_ready`（三态语义见类 docstring）
    status: str
    app: str
    database: DatabaseCheck
    queue: QueueDepth
    index: IndexBacklog
    checks: ReadinessChecks
    #: `checks` 里**非绿**的项数（`status != "ok"`，含 `unknown`：测不到 ≠ 没问题）。
    #: `0` 才代表`status == "ready"`；它 >0 时 `status` 是 `"warning"` 且**仍回 200**
    checks_warnings: int = 0
    #: 一句话摘要：`"3/3 项 ok"` 或 `"2 项非绿：chunks_missing_embedding=backlog、…"`
    checks_summary: str = ""


#: Celery 默认队列名。`tasks/celery_app.py` **没有**覆盖 `task_default_queue`
#: （它只设了 broker/结果后端与重试策略），所以消息文件的后缀是 `.celery.msg`。
#: 队列名一旦改动，这里与 kombu 的计数口径要一起改（`_broker_queue_depth` 的说明）。
_CELERY_DEFAULT_QUEUE = "celery"


async def _task_status_counts() -> tuple[Optional[dict[str, int]], Optional[str]]:
    """按状态统计 `task_runs`；失败时返回 `(None, 原因码)`

    ## 为什么这一次查询同时充当"数据库就绪"判据

    判据不是 `SELECT 1` —— 那只证明"连得上"，而**连得上但表不存在**的库
    恰恰是本项目真实踩过的形态（CI 上临时库没建表 → 每个请求 500
    `no such table: users`，见 `tests/conftest.py` 的会话级隔离说明）。
    改成真查业务表之后，"连不上"与"schema 没就绪"都会在这里失败，
    而这正是"能不能干活"这个问题的两个主要否定答案。

    ⚠️ 查询本身是只读的，且不写任何东西：就绪探针会被高频调用，
    探针**绝不能**成为数据变更的来源。

    Returns:
        (状态 → 行数 的映射, 失败原因码)；成功时原因码为 None
    """
    from sqlalchemy import func, select

    from .models.task_run import TaskRun

    try:
        session_factory = get_session_factory()
        async with session_factory() as session:
            rows = (await session.execute(select(TaskRun.status, func.count()).group_by(TaskRun.status))).all()
    except Exception as exc:
        # 细节只进日志：响应里回的是稳定的原因码（见 DatabaseCheck 的说明）
        logger.error(
            "就绪检查失败：数据库不可用或 schema 未就绪 | %s: %s",
            type(exc).__name__,
            exc,
            exc_info=True,
        )
        return None, "database_unavailable"

    counts: dict[str, int] = {}
    for status, count in rows:
        # `TaskRun.status` 是 SAEnum：正常情况下拿到的是 TaskStatus 成员，
        # 但驱动/方言差异下也可能是裸字符串 —— 两种都归一成 status 的取值。
        key = getattr(status, "value", None) or str(status)
        counts[key] = int(count)
    return counts, None


async def _pending_embedding_count() -> tuple[Optional[int], str]:
    """还没补嵌入的 chunk 数（`has_embedding = false`）；失败时返回 `(None, 原因码)`

    ⚠️ 与 `_task_status_counts` 一样是**只读**查询：就绪探针会被高频调用，
    探针绝不能成为数据变更的来源。失败**不**影响状态码 —— 它是报告项，
    与队列深度同一条判据（忙/积压 ≠ 坏）。

    Returns:
        (待嵌入行数, 来源)；测不到时行数为 `None`、来源是原因码
    """
    # 复用调度器那条判据（2026-11-16 第三轮审计）：原来这里只看 `has_embedding=False`，
    # 于是"算过的模型与配置不一致"（混存/降级残留）在就绪探针上显示 0 待补，
    # 而 `_pending_counts` 认为是 897 —— 两个数字各说各话，排查时最误导人。
    from .tasks.embedding_tasks import _pending_counts

    try:
        pending = await _pending_counts()
        total = int(pending.get("chunks", 0))
    except Exception as exc:
        # 细节只进日志：响应里回稳定原因码（与 DatabaseCheck 的说明同一口径）
        logger.warning("就绪检查：chunk 待嵌入数查询失败 | %s: %s", type(exc).__name__, exc)
        return None, "chunks_unavailable"
    # 来源码改成调度器口径（第三轮审计）：与 _pending_counts 同源，避免第三份逻辑
    return int(total), "pending_counts"


async def _vector_model_snapshot() -> tuple[Optional[Dict[str, int]], Optional[Dict[str, int]]]:
    """库里已嵌入 chunk 用到的模型与维度分布（D2-①）

    ## 为什么读库而不是读配置

    `settings.embedding_model` 是**打算用的**模型；实际算向量的进程是
    **Celery worker**，而 `/ready` 跑在 **API 进程**里 —— 两者不是同一份内存
    状态，配置值在这里答不了"库里现在是什么"。`embedding_model` /
    `embedding_dim` 两列才是既成事实。

    ## 为什么这两个数就能暴露"静默降级"

    降级（bge-m3 1024 维 → bge-small-zh 512 维）会**如实写进那两列**
    （`_model_name()` 取的是 `loaded_model_name`，不是配置值 —— 这一条
    有专门的用例守着）。所以：

    - 只有一种模型一种维度 ⇒ 一致；
    - **多种**模型或维度 ⇒ 库里混着不同来源的向量，而**跨模型余弦相似度
      没有意义**（这正是 `scripts/embed_chunks.py` 模块说明里要消除的状态）。

    取不到时返回 `(None, None)`（与 `pending_embeddings` 同一条原则：
    "没测到"不能长得像"没有问题"）。
    """
    from sqlalchemy import func, select

    from .models.chunk import Chunk

    try:
        session_factory = get_session_factory()
        async with session_factory() as session:
            model_rows = (
                await session.execute(
                    select(Chunk.embedding_model, func.count())
                    .where(Chunk.has_embedding.is_(True))
                    .group_by(Chunk.embedding_model)
                )
            ).all()
            dim_rows = (
                await session.execute(
                    select(Chunk.embedding_dim, func.count())
                    .where(Chunk.has_embedding.is_(True))
                    .group_by(Chunk.embedding_dim)
                )
            ).all()
    except Exception as exc:
        logger.warning("就绪检查：向量模型快照查询失败 | %s: %s", type(exc).__name__, exc)
        return None, None

    # 键转字符串：`embedding_model` 可能是 NULL（早期行没写），`embedding_dim` 是整数。
    # JSON 对象的键必须是字符串，而 pydantic 会把 int 键**静默转成字符串** ——
    # 显式转一次，免得"读的时候才发现在比较 1024 与 '1024'"。
    models = {str(m or "unknown"): int(c) for m, c in model_rows}
    dims = {str(d if d is not None else "unknown"): int(c) for d, c in dim_rows}
    return models, dims


async def _missing_embedding_count() -> tuple[Optional[int], str]:
    """一条向量都没有的 chunk 数（`has_embedding=0` **或** `embedding IS NULL`）

    ## 口径（与 `index.pending_embeddings` 故意不同，见 `MissingEmbeddingHealth`）

    - 本函数：`has_embedding = false OR embedding IS NULL` —— "向量通道里完全看不见"
    的行数，**含回收站**（回收站里的笔记仍占着 chunks 行，但确实没有向量）；
    - `_pending_embedding_count()`：走 `_pending_counts`（调度器口径）——
      "还要补多少活"，**排除回收站**、且把"模型与配置不符"也算进来。

    两者不相等是设计，不是漂移：一个给调度器看，一个给"检索缺口有多大"看。
    把两者强行对齐过一次（2026-11-16 第三轮审计）是**另一个**问题（两个数字都
    声称是待补），本函数刻意不复用那条口径。

    ⚠️ 只读查询（就绪探针会被高频调用，探针绝不能成为数据变更的来源）。

    Returns:
        (行数, 来源)；测不到时行数为 `None`、来源是原因码
    """
    from sqlalchemy import func, or_, select

    from .models.chunk import Chunk

    try:
        session_factory = get_session_factory()
        async with session_factory() as session:
            value = (
                await session.execute(
                    select(func.count())
                    .select_from(Chunk)
                    .where(
                        or_(
                            Chunk.has_embedding.is_(False),
                            Chunk.embedding.is_(None),
                        )
                    )
                )
            ).scalar_one()
    except Exception as exc:
        logger.warning("就绪检查：缺向量 chunk 计数失败 | %s: %s", type(exc).__name__, exc)
        return None, "chunks_unavailable"
    return int(value or 0), "chunks_missing_vectors"


async def _shadow_orphan_snapshot() -> tuple[Optional[Dict[str, int]], str]:
    """影子孤儿三桶计数（任务 B，判据见 `ShadowOrphanHealth`）

    三桶互不重叠，加起来才是"需要人管一次"的行数：

    1. `is_shadow=1 AND note_id IS NULL` 的**题**：清理与转正都按 note_id 走，
       这类题永远匹配不到任何笔记 ⇒ 谁也删不掉；
    2. `is_shadow=1 AND note_id IS NULL` 的**卡**：同上；
    3. `note_id` 尚存、但名下挂着至少一道第 1 类题的**影子卡**：卡本身有归属，
       可 `cleanup_shadow_cards` 把这类题算作"挡路"⇒ 每轮都被跳过，
       永久留在 `skipped_cards` 里（本项就是它的第一个可见面）。

    ⚠️ 只读查询；`is_shadow` 是本轮用到的列，老库上若还没加，会抛异常 ⇒ 走
    `shadow_unavailable` 返回"测不到"（不是 0）。

    Returns:
        ({quizzes_without_note, cards_without_note, blocked_shadow_cards, total}, 来源码)
    """
    from sqlalchemy import exists, func, select

    from .models.knowledge_card import KnowledgeCard
    from .models.quiz_item import QuizItem

    orphan_quiz = select(QuizItem.id).where(
        QuizItem.is_shadow.is_(True),
        QuizItem.note_id.is_(None),
        QuizItem.card_id == KnowledgeCard.id,
    )

    try:
        session_factory = get_session_factory()
        async with session_factory() as session:
            quizzes = (
                await session.execute(
                    select(func.count())
                    .select_from(QuizItem)
                    .where(QuizItem.is_shadow.is_(True), QuizItem.note_id.is_(None))
                )
            ).scalar_one()
            cards = (
                await session.execute(
                    select(func.count())
                    .select_from(KnowledgeCard)
                    .where(KnowledgeCard.is_shadow.is_(True), KnowledgeCard.note_id.is_(None))
                )
            ).scalar_one()
            blocked = (
                await session.execute(
                    select(func.count())
                    .select_from(KnowledgeCard)
                    .where(
                        KnowledgeCard.is_shadow.is_(True),
                        KnowledgeCard.note_id.is_not(None),
                        exists(orphan_quiz),
                    )
                )
            ).scalar_one()
    except Exception as exc:
        logger.warning("就绪检查：影子孤儿计数失败 | %s: %s", type(exc).__name__, exc)
        return None, "shadow_unavailable"

    counts = {
        "quizzes_without_note": int(quizzes or 0),
        "cards_without_note": int(cards or 0),
        "blocked_shadow_cards": int(blocked or 0),
    }
    # `total` = **可清理的孤儿行数**（题 + 卡）。刻意**不**把"被挡住的影子卡"并进来：
    # 那张卡有 note_id、也是用户看得见归属的行，它只是清理路径被挡住 —— 并进来会让
    # 总数与 `scripts/audit_quiz_orphans.py` 的 `shadow_orphan_total`（同样只数题+卡）
    # 对不上，而"两个数字各说各话"正是这个仓库踩过最多次的坑。
    counts["total"] = counts["quizzes_without_note"] + counts["cards_without_note"]
    return counts, "shadow_orphans"


def _broker_queue_depth(cfg: Settings) -> tuple[Optional[int], str]:
    """broker 里等待投递的消息数（`task_runs` 看不到的那一段）

    ## 为什么必须问 broker，而不能只数 `task_runs`

    `task_runs` 的行是 **worker 接手时**才建的
    （`tasks/common.py::begin_task_run` → `task_run_service.ensure_task_run`，
    建出来就是 `running`）。也就是说消息在 broker 里排队的那段时间，
    数据库里**一行都没有** —— 只数 DB 会得到一个几乎恒为 0 的假指标，
    而"用户不知道还有多少任务在排队"正是计划（附录 E-7）要解决的问题。
    反过来 `pending` 这个状态在当前代码里基本不会出现（只有测试或将来
    "API 侧预建记录"才会写），所以它只作为辅助信息如实报出。

    ## 文件系统 broker 的计数口径

    kombu 的文件系统传输把每条消息写成一个 `{时刻}_{uuid}.{队列}.msg` 文件，
    消费者取走时**把文件移出该目录**（`Channel._get` 用 `shutil.move`），
    所以"目录里剩下的 `.{队列}.msg` 文件数"就等于"还没被取走的消息数"。
    这里与 kombu 自己的 `Channel._size(queue)` 是同一口径。

    ⚠️ 只按**后缀**匹配队列名：broker 目录里还住着控制消息
    （`...celery@主机名.celery.pidbox.msg`，本机实测残留了 15 个），
    把它们算进业务队列会让深度凭空多出十几 —— 而这类"指标虚高"
    一旦被当成基线，之后就再也没人看得出真正的积压。

    本项目把 `data_folder_in` / `data_folder_out` 都指向 `get_celery_broker_dir()`
    （Windows 上必须相同，见 `tasks/celery_app.py`），因此这一个目录就是整个
    等待队列；两者分开的部署需要同时数两个目录，届时这里要跟着改。

    ## 为什么 Redis 后端返回 None

    量 Redis 队列需要 `redis` 客户端，而它在 `requirements.txt` 里是**注释掉的**
    可选依赖。宁可如实报"测不到"（`None` + 原因码），也不要回一个假装是 0
    的数字 —— 后者会让一份坏掉的监控看起来一切正常。
    """
    if (cfg.celery_backend or "").strip().lower() == "redis":
        return None, "redis_broker_not_probed"

    folder = cfg.get_celery_broker_dir()
    suffix = f".{_CELERY_DEFAULT_QUEUE}.msg"
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        # 目录还不存在 = 一条消息也没投递过（broker 目录由生产者/worker 创建）
        return 0, "filesystem_broker"
    except OSError as exc:
        logger.warning("就绪检查：broker 目录不可读（%s）: %s", folder, exc)
        return None, "broker_dir_unreadable"
    return sum(1 for name in names if name.endswith(suffix)), "filesystem_broker"


# ---- 全局异常处理器：让所有 HTTP 错误响应体都携带 request_id ----
# 说明：路由层抛出的 HTTPException / RequestValidationError 由 FastAPI
# 内部的 ExceptionMiddleware 处理，不经过 ErrorHandlerMiddleware，
# 因此在这里注册处理器，保证 4xx/5xx 响应体统一为
# {"detail", "error_code", "request_id"} 格式，客户端可凭 request_id 定位日志。


def _error_payload(status_code: int, detail: "str | list", error_code: str) -> dict:
    """统一错误信封

    `detail` 的类型**随错误种类而不同**，这是刻意的：

    - 业务错误（`AppError` / `HTTPException`）：`detail` 是**一句面向用户的中文说明**；
    - 参数校验错误（422）：`detail` 是**数组**，与 `openapi.json` 里
      `HTTPValidationError.detail: List[ValidationError]` 一致 —— 见
      `validation_exception_handler` 的说明（按契约生成的客户端会当数组解析）。

    调用方一律按 `error_code` 分流，不要依赖 `detail` 的形状或文案。
    """
    return {
        "detail": detail,
        "error_code": error_code,
        "request_id": context.get_request_id() or None,
    }


async def http_exception_handler(request: Request, exc: HTTPException):
    """`HTTPException` → 统一信封（**按当前语言**翻译 detail）

    ## ⚠️ 这里是 `HTTPException` 文案的唯一生效点（2026-11-08 修正）

    `middleware/error_handler.py` 里也有一段 `except HTTPException` 的翻译逻辑，
    但 FastAPI 注册的异常处理器在**内层**先跑（`ExceptionMiddleware` 在路由与
    中间件之间），所以普通请求里的 `HTTPException` 根本到不了中间件那段 ——
    它只对"中间件自己抛的" HTTPException 生效。

    实测（`Accept-Language: en`）：

        GET /api/notes  无效令牌 → {"detail": "无效或过期的令牌"}   ← 中文

    而 `HTTP_STATUS_MESSAGES` 里明明有这条的英文。原因就是**这里没翻译**。
    """
    raw_detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
    detail = resolve_http_status_message(raw_detail, i18n.get_locale())
    logger.warning(
        "HTTP 错误 | %s %s | status=%d | detail=%s",
        request.method,
        request.url.path,
        exc.status_code,
        detail,
    )
    return JSONResponse(
        status_code=exc.status_code,
        content=_error_payload(
            exc.status_code,
            detail,
            f"HTTP_{exc.status_code}",
        ),
        # 必须转发 exc.headers：否则路由里精心设置的
        # `headers={"WWW-Authenticate": "Bearer"}` 到不了客户端，
        # 401 响应会缺少 RFC 7235 要求的质询头，标准客户端无法据此重新认证。
        # 之前正是这里漏了一行，让 auth.py 里两处 401 的头形同虚设。
        headers=getattr(exc, "headers", None),
    )


async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """参数校验错误 → 统一信封，且 `detail` 保持 FastAPI 的**数组**形状

    ## 为什么 `detail` 必须是数组而不是一句 str（2026-09-23 修正）

    `openapi.json` 按 FastAPI 规范把 422 声明为
    `HTTPValidationError{ detail: List[ValidationError] }` —— 于是**任何**
    按契约生成的客户端都会把 `detail` 当数组解析。而这里此前塞的是
    `str(exc)`，形状与声明不符：生成的客户端在参数错误时会
    **在解析响应体时抛异常**，把"422 参数错误"变成"未知错误"。

    这也是"契约产物"的意义所在：`openapi.json` 是前端的类型来源，
    后端手写一个不同形状的响应，等于让那份契约在错误路径上撒谎。
    """
    errors = [
        {
            "type": str(err.get("type", "value_error")),
            "loc": [str(part) for part in err.get("loc", ())],
            "msg": str(err.get("msg", "")),
            # 刻意**不**回填 `input`：校验错误的输入里可能有口令、令牌、
            # 私有笔记正文，而 422 会进前端错误提示与日志。
        }
        for err in exc.errors()
    ]
    logger.warning(
        "参数校验错误 | %s %s | %d 处 | 首处=%s",
        request.method,
        request.url.path,
        len(errors),
        (errors[0]["loc"], errors[0]["msg"]) if errors else None,
    )
    return JSONResponse(
        status_code=422,
        content=_error_payload(422, errors, "VALIDATION_ERROR"),
    )


# LLM 配额耗尽（阶段 4.3）
#
# 为什么单独注册处理器，而不是在路由里 try/except：
# LLM 调用散布在理解任务、问答、语义判分等多条路径上（其中一部分在
# Celery 任务里），逐个包 try 必然有漏。配额异常从 `llm_service` 统一抛出，
# 在这里转成稳定错误码，客户端只需认 `error_code`（不随文案变化）。
async def llm_quota_exceeded_handler(request: Request, exc: LLMQuotaExceeded):
    logger.warning(
        "LLM 配额耗尽 | %s %s | %s",
        request.method,
        request.url.path,
        exc.detail,
    )
    return JSONResponse(
        status_code=exc.status_code,
        content=_error_payload(exc.status_code, exc.detail, exc.code),
    )


def create_app(config: Optional[Settings] = None) -> FastAPI:
    """构造并配置 FastAPI 应用实例

    ## 为什么是工厂，而不是模块级直接 `app = FastAPI(...)`

    阶段 0.10 之后，应用的一部分**构造期**行为取决于运行环境
    （schema 端点是否注册）。模块级构造会把这件事冻结在 import 那一刻，
    于是"验证生产姿态"与"验证开发姿态"必须在两个进程里各做一次 ——
    测试没法在一个进程内同时钉住两种姿态。
    工厂把姿态变成一个**显式入参**：默认仍是进程配置（`get_settings()`），
    测试可以传入另一份配置构造出另一种姿态来断言（见
    `tests/test_env_switches.py::TestSchemaEndpointGating`）。

    Args:
        config: 应用配置；缺省用进程级单例 `get_settings()`

    Returns:
        配置完成的 FastAPI 应用实例
    """
    cfg = config if config is not None else settings

    # 创建 FastAPI 应用实例
    # `debug=` 决定异常时是否把 traceback 回吐给客户端（阶段 4.10 起只看 app_env，
    # 与 SQL 日志、LLM 供应商无关）
    # `docs_url` / `redoc_url` / `openapi_url` 由运行环境决定（阶段 0.10）：
    # 生产姿态下三条路由都不注册 —— 理由见 `_schema_endpoint_kwargs`
    app = FastAPI(
        title=cfg.app_name,
        # `description` 里加了「语言协商」一节（i18n 阶段 2）。
        #
        # ## 为什么不把本文件与 schema 里的中文 docstring 翻成英文
        #
        # 实测 `openapi.json` 里含中文的 `description`/`title`/`summary` 有
        # **458 条**（`components` 286 + `paths` 171 + `info` 1）。只翻
        # Pydantic 的 `Field(description=...)` 那 123 条会让文档变成**半中半英**
        # —— 比全中文更难读。
        #
        # 而 OpenAPI 文档的受众是**开发者**（集成方），不是终端用户：
        # 终端用户看到的是界面与 `detail` 文案，后者**已经**按
        # `Accept-Language` 翻译了。所以这里做的是"让文档**描述** i18n 能力"，
        # 而不是"把 458 条文档翻成英文"——后者是文档工程，不是 i18n 基础设施。
        description=(
            "AI 驱动的学习笔记管理与知识库工具\n\n"
            "## 语言协商（Accept-Language）\n\n"
            "本服务的**错误文案**支持中文与英文两种语言，由请求头 "
            "`Accept-Language` 决定：\n\n"
            "- `zh-CN`、`zh`、`zh-Hans`、`zh-Hant`、`zh-TW` → 简体中文（**默认**）\n"
            "- `en`、`en-US`、`en-GB` → 英文\n"
            "- 缺失、不受支持、或格式错误 → 简体中文\n\n"
            "响应体形如 `{detail, error_code, request_id}`：`detail` 是**已按上述规则"
            "翻译**的人读文案，`error_code` 是**语言无关**的稳定标识 —— "
            "程序化分流请用 `error_code`，不要匹配 `detail` 的文字。\n\n"
            "**本页其余说明文字（各端点与字段的描述）只有中文** —— "
            "它们面向集成开发者，不属于终端用户可见内容。\n"
        ),
        version=__version__,  # 单一来源：app/version.py（见该文件说明）
        debug=cfg.is_dev,
        lifespan=lifespan,
        **_schema_endpoint_kwargs(cfg),
    )

    # ===================================================================
    # 中间件注册 —— 次序是这里最容易搞错的东西，先读这段再动
    # ===================================================================
    #
    # ## starlette 的次序语义
    #
    # `add_middleware` 是**前插**（`user_middleware.insert(0, ...)`），build 时
    # 用 `reversed()` 逐层包裹 —— 于是**后注册的在外层**，请求先到它，
    # 响应最后从它出去。（这条语义由
    # `tests/test_cors_middleware_order.py::test_starlette_prepend_semantics_are_what_we_assume`
    # 钉住，别在这里凭印象推。）
    #
    # ## 生效的嵌套（外 → 内，实测）
    #
    #     ServerErrorMiddleware          starlette 自带，永远在最外
    #       RateLimitMiddleware          限流（最外层用户中间件）
    #         RequestContextMiddleware   request_id / user_id / 访问日志
    #           CORSMiddleware           ← 必须在错误渲染器**外侧**
    #             ErrorHandlerMiddleware 把 AppError / 未知异常渲染成统一信封
    #               ExceptionMiddleware  starlette 自带（HTTPException / 校验错误）
    #                 APIRouter
    #
    # ## 为什么 CORS 必须紧贴 ErrorHandler 的外侧（本次修的缺陷）
    #
    # 一个中间件**自己造出来**的响应，只会经过它外侧那些中间件的 send 包装。
    # `AppError` 是 `ErrorHandlerMiddleware` 自己构造响应的（异常走到它那里就被
    # 吃掉了），所以 CORS 只要在它里侧，这个响应就永远不会被加上
    # `Access-Control-Allow-Origin`；而 `HTTPException` 由最内层的
    # `ExceptionMiddleware` 渲染，响应必须穿过 CORS 才出得去，于是一直带着该头。
    #
    # 阶段 0.11 把 152 处 `HTTPException` 迁到 `AppError`，等于把**所有**业务错误
    # 从"带头的那条渲染路径"搬到了"不带头的那条"：状态码与响应体一模一样，
    # 服务端日志里也看不出差别，只有跨域时浏览器会把它们变成不可读的 CORS 失败
    # （前端连 4xx 状态码与 error_code 都拿不到）。今天前端走 Vite 同源代理，
    # 所以没坏 —— 这正是它值得现在就修的原因：它是一颗静默的雷。
    # 判据、证据与结构断言见 `tests/test_cors_middleware_order.py`。
    #
    # ## 为什么 CORS 不干脆放到最外层（另一个真实取舍）
    #
    # 放到最外层会顺带改掉两件**本不属于本次修复**的事：
    #   1. 预检（OPTIONS）由 CORSMiddleware 自己应答、不经过路由，放最外层后它
    #      就不再经过 RequestContextMiddleware —— 预检响应会丢 `X-Request-ID`、
    #      也不再进访问日志；
    #   2. 限流中间件短路返回的 429 会从"没有 ACAO"变成"有 ACAO"（它今天是
    #      最外层用户中间件，同样绕过了 CORS）。
    # 因此这里取**最小位移**：只把 CORS 从 ErrorHandler 里侧挪到外侧，
    # 其余三个中间件的相对次序一个都没动 —— 于是"哪个中间件看到哪个异常"
    # 完全没变（ErrorHandler 仍是 AppError 唯一的捕获者；RequestContext 仍在
    # 外侧把 4xx/5xx 记进访问日志）。
    #
    # ✅ 已修（2026-11 审计 06-M2 / 03-V7）：RateLimitMiddleware 已挪到
    # RequestContextMiddleware **内侧**（注册顺序见下方，后注册者在外层）——
    # "按已认证用户计数"的分支自此真正生效，429 响应带 X-Request-ID 并进访问日志。
    # 已评估的行为变化：同一 NAT 后多个用户不再共享一个 IP 桶（这正是修复目的）；
    # 预检 OPTIONS 依旧会经过限流（与换序前一致，无回归）。
    # ===================================================================

    # 最内层用户中间件：统一错误渲染器
    app.add_middleware(ErrorHandlerMiddleware)
    # ↓ 紧贴其外：错误响应必须穿过它，否则丢掉 Access-Control-Allow-Origin
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.get_cors_origins(),  # 从配置解析（默认 Vite/CRA 本地端口）
        # 默认 False：本项目不用 Cookie，认证走 Authorization 头（见 config.py 说明）
        allow_credentials=cfg.cors_allow_credentials,
        allow_methods=["*"],  # 允许所有 HTTP 方法
        allow_headers=["*"],  # 允许所有请求头
    )
    app.add_middleware(RateLimitMiddleware)
    # 最外层用户中间件：请求上下文（2026-11 审计 06-M2 换序：限流必须在
    # RequestContext **内侧**才能读到 user_id，429 也才带 X-Request-ID）
    app.add_middleware(RequestContextMiddleware)

    app.add_exception_handler(HTTPException, http_exception_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.add_exception_handler(LLMQuotaExceeded, llm_quota_exceeded_handler)

    # 注册所有 API 路由，统一挂载到 /api 前缀下
    app.include_router(api_router, prefix="/api")

    @app.get("/health", response_model=HealthResponse)
    async def health_check():
        """
        健康检查端点（**存活**探针，不检查任何依赖）

        用于监控和负载均衡器检测服务是否正常运行。
        不需要认证，返回应用名称和状态。

        ⚠️ 刻意**不**在这里检查数据库/broker：本端点会被用来决定"要不要重启
        进程"，任何依赖抖动都会被翻译成重启（见 `/ready` 上方的说明）。
        "能不能干活"是 `/ready` 的问题。

        Returns:
            dict: 包含 status 和 app 名称的字典
        """
        return {"status": "ok", "app": cfg.app_name}

    @app.get(
        "/ready",
        response_model=ReadinessResponse,
        responses={
            503: {
                "model": ReadinessResponse,
                "description": "未就绪：数据库不可达或 schema 未就绪（响应体形状与 200 相同）",
            },
        },
    )
    async def readiness_check():
        """
        就绪检查端点（**readiness** 探针，含义见本模块 `/ready` 上方说明）

        判据只有一条：**数据库连得上且 schema 就绪**（用一次真实业务查询验证，
        而不是 `SELECT 1`）。就绪时 200，否则 **503**，两种情况的响应体形状相同。

        队列深度是**报告项**，不参与状态码：忙 ≠ 坏，详见上面
        "队列深度为什么只报告、不决定就绪"。

        **索引积压**（`index.pending_embeddings`：还没补向量的 chunk 数）同样是报告项：
        它说明检索质量暂时降级（这些内容只被 BM25 检索到），不说明实例坏了。

        **`checks` 里的三项（2026-11-23）**同样是报告项，且**各有独立的 status**：

        - `embedding_model_degraded`：当前生效的嵌入模型是否已降级（读 worker 落盘的
          选择记录，不在 `/ready` 里现算内存）；
        - `chunks_missing_embedding`：一条向量都没有的 chunk 数（阈值
          `ready_missing_embedding_warn_threshold`）；
        - `shadow_orphans`：影子孤儿三桶计数。

        三项都 `affects_readiness=False`：退化/脏数据 ≠ 不能干活，理由见各自 docstring。
        只有"数据库连不上 / schema 没就绪"才 503 —— 与队列深度、索引积压同一条判据。

        ## 2026-11-25：这三项**不再是没人读的字段**

        改造前顶层 `status` 只由 `db_ok` 决定，于是三项算出来的 `backlog` /
        `degraded` / `orphaned` / `unknown` 没有任何消费方（实测三种缺向量态
        全部 200 + `ready`，而真库此刻模型就是降级的）。现在顶层是三态：

        - `ready`（200）：库可用且 `checks_warnings == 0`；
        - `warning`（**200**）：库可用但有非绿项，摘要见 `checks_summary`；
        - `not_ready`（503）：库不可达或 schema 未就绪。

        `warning` 仍是 200 是刻意的：退化/积压不该让实例被摘流量。

        不需要认证（探针不会带 Token），因此响应里只有稳定的状态与原因码，
        不含异常文本、库路径等内部信息。
        """
        # 重新取一次配置，而不是用构造期的 `cfg`：`/ready` 读的是**当前生效**的
        # broker 后端与目录，而模块级 `settings` 是 import 那一刻冻结的那一份
        # （测试还会清 `get_settings` 的缓存换一个实例）。
        cfg_now = get_settings()
        counts, db_reason = await _task_status_counts()
        db_ok = counts is not None
        depth, depth_source = _broker_queue_depth(cfg_now)
        # 库都没连上时给 `None` 而不是 0："没测到"与"真的没有积压"必须能分开
        pending_embeddings, index_source = await _pending_embedding_count() if db_ok else (None, "database_unavailable")
        vector_models, vector_dims = await _vector_model_snapshot() if db_ok else (None, None)
        # 降级判据：多种模型或多种维度 ⇒ 库里混着不同来源的向量。
        # 只有一种（含"一种都没有"）时是 False —— "还没有向量"不是降级。
        degraded = (
            None if vector_models is None or vector_dims is None else len(vector_models) > 1 or len(vector_dims) > 1
        )

        # ---- 三个独立健康项（2026-11-23）----
        #
        # 模型降级**不依赖数据库**：那条记录是 worker 落盘的（`data/state/`），
        # 所以库挂了也照样能报 —— 而"库挂了的时候更该知道 worker 是不是降级了"。
        from .services.embedding_service import model_health_snapshot

        model_health = model_health_snapshot()

        missing_count, missing_source = await _missing_embedding_count() if db_ok else (None, "database_unavailable")
        threshold = int(getattr(cfg_now, "ready_missing_embedding_warn_threshold", 100))
        if missing_count is None:
            missing_status = "unknown"
            missing_reason = "数不到（数据库不可用或 chunks 查询失败）：不知道 ≠ 没有缺口"
        elif missing_count > threshold:
            missing_status = "backlog"
            missing_reason = (
                f"缺向量 {missing_count} 条 > 阈值 {threshold}：补嵌入每 30 分钟一轮、"
                f"单轮上限 {threshold} 条，超过一轮产能说明补不上（这些内容只有词法通道）"
            )
        else:
            missing_status = "ok"
            missing_reason = f"缺向量 {missing_count} 条 ≤ 阈值 {threshold}（一轮补嵌入的产能之内，属正常滞后）"

        shadow_counts, shadow_source = await _shadow_orphan_snapshot() if db_ok else (None, "database_unavailable")
        if shadow_counts is None:
            shadow_status = "unknown"
            shadow_reason = "数不到（数据库不可用或 is_shadow 列不存在）：不知道 ≠ 没有孤儿"
            shadow_payload = {
                "quizzes_without_note": None,
                "cards_without_note": None,
                "blocked_shadow_cards": None,
                "total": None,
            }
        else:
            shadow_payload = shadow_counts
            if shadow_counts["total"] == 0:
                shadow_status = "ok"
                shadow_reason = "没有影子孤儿（note_id 为 NULL 的影子行 0 条）"
            else:
                shadow_status = "orphaned"
                shadow_reason = (
                    f"影子孤儿 {shadow_counts['total']} 条（题 {shadow_counts['quizzes_without_note']} / "
                    f"卡 {shadow_counts['cards_without_note']} / 被永久挡住的影子卡 "
                    f"{shadow_counts['blocked_shadow_cards']}）：它们按 note_id 清理不到，"
                    "清理办法见 scripts/cleanup_shadow_orphans.py（默认 dry-run）"
                )

        checks = ReadinessChecks(
            embedding_model_degraded=EmbeddingModelHealth(**model_health),
            chunks_missing_embedding=MissingEmbeddingHealth(
                status=missing_status,
                count=missing_count,
                threshold=threshold,
                reason=missing_reason,
                source=missing_source,
            ),
            shadow_orphans=ShadowOrphanHealth(
                status=shadow_status,
                reason=shadow_reason,
                source=shadow_source,
                **shadow_payload,
            ),
        )

        # ---- 三项健康项**终于有消费方**（2026-11-25，成本/就绪审计）----
        #
        # 判据一句话：`status != "ok"` 就算一个告警（`unknown` 也算 ——
        # "测不到 ≠ 没问题"，与 `count=None` / `degraded=None` 同一条原则）。
        # 只数项数、不合成布尔：看板要能点名是哪一项（点名就在 `checks_summary` 里）。
        warnings = [
            (name, str(item.get("status")))
            for name, item in checks.model_dump().items()
            if str(item.get("status")) != "ok"
        ]
        if db_ok:
            status_text = "warning" if warnings else "ready"
        else:
            # 库挂了就是不能干活 —— 此时"有几项告警"不重要（也数不全：
            # 两项依赖库的健康项只能报 unknown），顶层不给 warning 以免被读成"还能服务"
            status_text = "not_ready"
        checks_summary = (
            f"{len(checks.model_dump()) - len(warnings)}/{len(checks.model_dump())} 项 ok"
            if not warnings
            else f"{len(warnings)} 项非绿：" + "、".join(f"{name}={value}" for name, value in warnings)
        )
        # 阈值之内的缺向量**不算告警**（`ready_missing_embedding_warn_threshold` 的语义：
        # 一轮补嵌入的产能之内是正常滞后，做成告警只会让指标常在报警），
        # 但它也不是"零缺口" —— 摘要里如实写出来，免得顶层那句话被读成"一条都没缺"。
        if not warnings and checks.chunks_missing_embedding.count:
            checks_summary += (
                f"（其中缺向量 {checks.chunks_missing_embedding.count} 条 ≤ 阈值"
                f" {checks.chunks_missing_embedding.threshold}，属一轮内的正常滞后）"
            )

        payload = ReadinessResponse(
            status=status_text,
            app=cfg.app_name,
            database=DatabaseCheck(
                status="ok" if db_ok else "error",
                reason=db_reason,
            ),
            queue=QueueDepth(
                depth=depth,
                # 数据库已给出答案时，"没有这种状态的行"就是 0，不是"测不到"：
                # 空表意味着此刻确实没有任务在跑/在等（`None` 只留给
                # "库都没连上，无从统计"这一种情况）。
                running=None if not db_ok else counts.get("running", 0),
                pending=None if not db_ok else counts.get("pending", 0),
                source=depth_source,
            ),
            index=IndexBacklog(
                pending_embeddings=pending_embeddings,
                source=index_source,
                vector_models=vector_models,
                vector_dims=vector_dims,
                degraded=degraded,
            ),
            checks=checks,
            checks_warnings=len(warnings),
            checks_summary=checks_summary,
        )

        return JSONResponse(
            # ⚠️ `warning` **仍然 200**：退化 ≠ 坏（理由见 `ReadinessResponse` 的说明）。
            # 只有"库不可达 / schema 没就绪"才 503。
            status_code=200 if db_ok else 503,
            content=payload.model_dump(),
        )

    return app


# 模块级应用实例：uvicorn 的入口（`app.main:app`）与全部既有导入点都指向它。
# 它由工厂构造，因此与测试里 `create_app(cfg)` 走的是**同一条**代码路径。
app = create_app()
