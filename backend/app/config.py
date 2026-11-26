"""
EngramNote 配置管理模块

本模块负责从环境变量和 .env 文件中读取所有配置项，为整个应用提供统一的配置访问入口。
使用 pydantic-settings 实现类型安全的配置管理，支持环境变量覆盖和默认值。

主要职责：
- 定义项目目录结构（根目录、数据目录、存储目录、数据库目录）
- 管理数据库连接配置（默认 SQLite，可选 PostgreSQL）
- 管理文件存储配置（默认本地文件系统，可选 MinIO 对象存储）
- 管理 Celery 异步任务队列配置（默认文件系统 broker，可选 Redis）
- 管理 JWT 认证配置
- 管理 DeepSeek AI 和 Mineru API 密钥配置
- 管理文件上传限制配置

设计决策：
- 默认使用 SQLite + 本地文件系统 + 文件系统 broker，实现零外部依赖启动
- 通过 get_settings() 配合 lru_cache 实现单例模式，避免重复解析配置
"""

import logging
import secrets
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, FrozenSet, Optional, Tuple

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings
from functools import lru_cache


# 应用根目录（backend/ 本身；注意**不是**仓库根）
# 仓库根 = PROJECT_ROOT.parent，备份目录 _backup/ 放在那里
PROJECT_ROOT = Path(__file__).resolve().parent.parent
# 数据存储根目录，所有持久化数据（数据库、文件、Celery 结果）均在此目录下
DATA_DIR = PROJECT_ROOT / "data"
# 用户上传文件的存储目录（本地模式使用）
STORAGE_DIR = DATA_DIR / "storage"
# SQLite 数据库文件目录
DB_DIR = DATA_DIR / "db"
# 两阶段上传的临时文件目录：data/tmp/upload/{uuid}/{原文件名}
# data/ 已被 .gitignore 忽略；由 commit 后清理逻辑与启动时超时清理兜底
TMP_UPLOAD_DIR = DATA_DIR / "tmp" / "upload"
# 开发模式自动生成 JWT 密钥的持久化文件（debug=True 且未配置时写入并复用）
JWT_SECRET_FILE = DATA_DIR / ".jwt-secret"

# 已知不可用的 JWT 密钥值（小写比较）：**公开出现过的占位值**
#
# ## 为什么需要这张表
#
# `_validate_production_secrets` 原来只判"密钥是否为空"，于是漏掉一类真实风险：
# 值**非空、但来自公开文档**。本仓库的历史教程
# （`docs/archive/新手教学.md:3454`）曾经手把手示范
# `JWT_SECRET_KEY=engramnote-dev-secret-change-in-production`，
# 照着教程部署的人拿到的就是一个全世界都知道的签名密钥。
#
# 配合 HS256 + 24h 无状态访问令牌（登出/撤销后已泄露令牌仍可用，
# 见 `jwt_expire_minutes` 的注释），这意味着任何拿到仓库的人都能为任意
# user_id 伪造有效令牌。这类值与"空值"同样不可接受，必须拦下。
#
# ⚠️ 新增条目时只放"曾经公开示范过/通用弱值"，不要放真实密钥。
KNOWN_INSECURE_JWT_SECRETS = frozenset(
    {
        "engramnote-dev-secret-change-in-production",
        "your-random-secret-key",
        "changeme",
        "change-me",
        "secret",
        "test",
        "dev",
    }
)

#: JWT 允许的签名算法白名单（2026-09-23）
#
# ## 为什么必须白名单，而不是"跟着环境变量走"
#
# `jwt_algorithm` 是可配置的，而它在验证侧被原样传给
# `jose.jwt.decode(..., algorithms=[settings.jwt_algorithm])`
# （`services/auth_service.py:209`、`middleware/request_context.py:76`）。
# 这个参数**就是**验签算法白名单 —— 值被误配成 `none` 时，
# `alg: none` 的**无签名令牌**会被接受，等于鉴权失效。
#
# 只在验证侧收敛还不够：签发侧（`auth_service.py:163/280`）用的是同一个值，
# 让它在配置层就只能是白名单内的值，两侧才不会有分歧。
#
# ⚠️ 新增算法时请连**兼容性**一起考虑：换算法会让**所有既有令牌失效**
#    （旧令牌由旧算法签发），这对自托管用户是一次强制重新登录。
ALLOWED_JWT_ALGORITHMS = frozenset({"HS256", "HS384", "HS512"})


# ---------------------------------------------------------------------------
# LLM 默认价表（2026-11 AI 审计 A4 / P1-8）
# ---------------------------------------------------------------------------
#
# ## 为什么"不内置价格表"这条原则要改
#
# 原先 `llm_price_*` 默认 0.0 ⇒ `llm_calls.cost` **2067/2067 全 NULL**
# ⇒ `llm_daily_cost_quota` 形同虚设（`estimate_cost` 见 0 就当"未配置"）。
# 结论不是"价格不该内置"，而是"内置的价格必须**可追溯、可覆盖、够诚实**"：
#
# 1. **每一条都带来源 URL 与取证日期**（下面 `source_url` / `checked_at`），
#    读代码的人能立刻复核，而不是相信一个凭空出现的数字；
# 2. **`llm_price_*` 显式配置时覆盖本表**（语义与改造前完全一致）；
# 3. **查不到就不写**：表里没有的模型 ⇒ 价格**未知** ⇒ `cost` 记 NULL。
#    记错价比记 NULL 更坏 —— NULL 会逼人去看，错的数字会被当真。
#
# ## 三条必须知道的局限（都在代码里生效，不是免责声明）
#
# - **币种随供应商**：DeepSeek 官方牌价是 USD（`llm_price_currency` 默认 CNY
#   只在显式配置时生效）。`llm_calls` 一行只有一列 `currency`，因此
#   **跨币种不相加**（2026-11 审计乙 P1-1 之后由代码保证）：`summarize_usage`
#   按币种分组返回 `cost_by_currency`，顶层 `cost` 只在**单一币种**时给数字，
#   多币种时为 None。所以报表里读金额要读 `cost_by_currency`，不要拿一个
#   合计数去配某个币种标签。
# - **峰谷分时计价**（2026-11-23 批准；上一版只取峰时价 = 上界）：
#   DeepSeek 谷时是峰时的**一半**，因此"只取峰时价"会让每一笔谷时调用都
#   系统性高估 2 倍 —— 那不是"保守"，那是把一个**已知的**倍率当成未知扔掉。
#   现在价表能表达两套价（`LLMPriceEntry.off_peak`），判据是**调用时刻**
#   落在哪个时段，见 `price_period_at`（时间源/时区/边界/跨边界规则都写在
#   那个函数的 docstring 里，`文件:行号` 可查）。
#   ⚠️ 两件事仍然算不出：① 谷时档**命中价**缺失时按谷时未命中价计（上界，
#   档内上界，不再是 2 倍偏差）；② 判据本身依赖厂商公布的时段表，
#   厂商改了时段而这张表没更新，偏差会**静默**回来（`checked_at` 是唯一防线）。
# - **缓存命中分两档计价**（2026-11-23 批准；审计乙 P1-2）：DeepSeek 命中档
#   `$0.006/M` 是未命中档 `$0.30/M` 的 **1/50**。供应商返回的 `prompt_tokens`
#   **包含**命中部分，命中部分另在 `cached_tokens` 里（DeepSeek 的字段名是
#   `prompt_cache_hit_tokens`）。因此计费必须拆开，而不是把整个 `prompt_tokens`
#   当成未命中去乘：
#
#       未命中 = prompt_tokens - cached_tokens
#       cost  = 未命中 × 未命中价 + 命中 × 命中价 + 输出 × 输出价
#
#   ⚠️ **没有命中价时不许拿 0 顶替**（那会把成本算成 0 甚至负数），
#   也不许假装它有折扣：命中部分按**未命中价**计，成本退回**上界**。
#   降级在 `estimate_cost` 里打一次 WARNING，价表里就是
#   `LLMPriceEntry.cache_hit_per_1m = None` 这个形态。
#   显式配置自 2026-11-23 起也有命中价这一档（`LLM_PRICE_CACHE_HIT_INPUT_PER_1M`），
#   **默认 0 = 没配** ⇒ 仍然走上面那条降级（刻意不默认成"等于未命中价"：
#   那会让"没配"与"配成一样"变成一个值，而降级告警正是靠这个区别发出的）。
LLM_PRICE_TABLE_CHECKED_AT = "2026-11-22"

#: 命中档（cache hit）单价的复核日期
#:
#: 与 `LLM_PRICE_TABLE_CHECKED_AT` 分开记：未命中/输出价取自 2026-11-22 那一版页面，
#: 命中价是 2026-11-23 在同一页的 `CACHE HIT` 列上复核的（同一张表、同一行，
#: 因此 `source_url` 相同）。分开记是为了让"这一列的取证日"不和"这张表 4 条历史价"
#: 混成一个日期。
LLM_PRICE_CACHE_HIT_CHECKED_AT = "2026-11-23"

#: 峰/谷时段**规则本身**的取证日期（2026-11-23 复核厂商价格页脚注 (2)）
#:
#: 时段规则和价格是两件事，分开记同一个理由：价格那三个日期说的是"多少钱"，
#: 这个说"什么时候便宜"。厂商改时段同样会让账本静默偏掉，而改时段时
#: **价格往往一个字都不改** —— 所以它必须有自己的取证日期。
LLM_PRICE_PEAK_OFFPEAK_CHECKED_AT = "2026-11-23"


# ---------------------------------------------------------------------------
# 峰谷判据（2026-11-23 批准；任务 A）
# ---------------------------------------------------------------------------
#
# ## 厂商原文（`https://api-docs.deepseek.com/quick_start/pricing` 脚注 (2)，
# ## 2026-11-23 复核）
#
# > Off-peak rates are half of the peak rates. **Peak hours are 01:00 - 04:00
# > and 06:00 - 10:00 UTC, Monday through Friday, excluding Chinese public
# > holidays.** All other hours are off-peak, including weekends and Chinese
# > public holidays in full.
#
# ⚠️ **注意原文写的是 UTC，不是北京时间。** 这不是抠字眼：
# 01:00–04:00 / 06:00–10:00 UTC 正好是北京时间 09:00–12:00 / 14:00–18:00
# （UTC+8 无夏令时），也就是中国的上班时段 —— 所以"按北京时间理解"与
# "按官方原文理解"在**今天**是同一件事。但代码里只能写**官方原文那一版**，
# 理由见 `PRICE_PERIOD_TZ` 的说明。
PRICE_PERIOD_PEAK = "peak"
PRICE_PERIOD_OFF_PEAK = "off_peak"

#: 判据时区。**逐字来自厂商原文：UTC。**
#:
#: ## 为什么不能"体贴地"改成 Asia/Shanghai
#:
#: 本仓库的业务时区是 `Asia/Shanghai`（`utils/timeutil.BUSINESS_TZ`，日界/到期时刻
#: 都用它），而 `llm_calls.created_at` 是 **UTC**。于是这里有两种写法：
#:
#: ① `created_at`（UTC）→ 转北京时间 → 比 `09:00-12:00 / 14:00-18:00`；
#: ② `created_at`（UTC）→ 直接比 `01:00-04:00 / 06:00-10:00`（= 本常量做的事）。
#:
#: 两者在 UTC+8 无夏令时的前提下**恒等**，但 ① 把一个"厂商给的 UTC 数字"
#: 翻译成了"我们自己的本地数字"，之后任何人改 `created_at` 的写入口径
#: （例如某天有人让它写本地时间）都会让 ① 静默错班，而 ② 会当场错班也不会更糟。
#: 更要紧的是：**厂商是唯一的事实来源**，对它的规则做任何换算都是在引入
#: 我们的假设。所以判据时区写死 UTC，北京时间只出现在这段注释里。
PRICE_PERIOD_TZ = timezone.utc

#: 峰时窗口，**左闭右开** `[start, end)`，单位是"判据时区的小时"
#:
#: ## 边界开闭的判据
#:
#: - `01:00:00` **算峰时**（左闭）：厂商写 "01:00 - 04:00"，把它读成
#:   `[01:00, 04:00)` 是最自然的一种；另一种读法是 `(01:00, 04:00)`，
#:   那会把整点这一秒判成谷时 —— 而"整点"恰恰是定时任务最容易踩到的时刻，
#:   让它在两种解释下得出不同金额，等于让账本依赖于调度器的秒级抖动。
#: - `04:00:00` **算谷时**（右开）：这是左闭的必然推论。两个窗口
#:   （`01-04` 与 `06-10`）因此**不重叠**，任何时刻只落一个窗口。
#: - 与仓库里其它时间窗口口径一致（`summarize_usage` 的 `since/until`
#:   明确写着"左闭右开"）：同一件事只有一种解释，读代码的人不必重新推导。
#:
#: 窗口**都不跨零点**（最大的 `end` 是 10），所以"跨零点"这个问题在本规则下
#: 只出现在**谷时**那一侧；而谷时是峰时的**补集**（`price_period_at` 末尾那句
#: `return PRICE_PERIOD_OFF_PEAK`），不构造连续区间 ⇒ 不需要处理"起 > 止"。
PEAK_HOUR_WINDOWS: Tuple[Tuple[int, int], ...] = ((1, 4), (6, 10))

#: 峰时只出现在**周一至周五**（`datetime.weekday()`：周一是 0）
#:
#: 周末全天谷时。⚠️ 这里的"周几"取自**判据时区（UTC）**的日期。这在本规则下
#: 恰好与北京时间的"周几"一致 —— 因为两个峰时窗口换算成北京时间是
#: 09:00–12:00 / 14:00–18:00，全部落在同一个北京日之内，不会跨日。
#: 若哪天厂商把窗口挪到 UTC 20:00 之后，这个前提就破了（UTC 周五 20:00 是
#: 北京周六 04:00），那时必须重新指定"周几按哪个时区算"并留下取证日期。
PEAK_WEEKDAYS: FrozenSet[int] = frozenset({0, 1, 2, 3, 4})

#: 中国的法定节假日（**峰时排除**：节假日全天按谷时计）
#:
#: ## 为什么默认是空集，而不是内置一份日历
#:
#: 厂商原文写了 "excluding Chinese public holidays"，所以严格按规则，
#: 国庆/春节那几天是**全天谷时**。但节假日日历是一份**每年要手工维护**
#: 的数据（元旦/春节/清明/劳动/端午/中秋/国庆 + 调休），本仓库没有任何
#: 数据源能推导它；内置一份写死的日历必然在某一年变成错的，而错法有两种：
#:
#: - 漏掉某天 ⇒ 那天按峰时算 ⇒ **高估**（上界，方向安全）；
#: - 多写某天 ⇒ 那天按谷时算 ⇒ **低报**（配额会以为还有额度，方向危险）。
#:
#: 空集只会产生第一种。所以这里的取舍是：**宁可不打折，也不打错折**。
#: 需要精确到节假日时，由调用方/部署方把日期塞进来（`price_period_at(at,
#: holidays=...)` 收一个日期集合），或者把这份集合填上 —— 填之前请先
#: 确认那一年的日历，并把取证日期记进 `LLM_PRICE_PEAK_OFFPEAK_CHECKED_AT`。
#:
#: `待证`：厂商是否真的按"中国大陆法定节假日"（含调休上班日）执行 ——
#: 页面上只有 "Chinese public holidays" 四个字，没有说是按国务院办公厅
#: 通知的放假日，还是按周末规则顺延。在拿到一次真实账单对账之前，
#: 这条按"未实现"处理，并且**只往高估方向错**。
CN_PUBLIC_HOLIDAYS: FrozenSet[date] = frozenset()


def price_period_at(
    at: Optional[datetime] = None,
    *,
    holidays: Optional[FrozenSet[date]] = None,
) -> str:
    """这一时刻按**峰时**还是**谷时**计价（返回 `"peak"` / `"off_peak"`）

    Args:
        at: 判据时刻。**应当是 `llm_calls.created_at` 的值**（= 记账时刻）。
            `None` = **没有时刻** ⇒ 按**峰时**（见下"为什么 None 是峰时"）。
            naive 时刻按 **UTC** 解释（SQLite 取出来的可能是 naive 的，
            与 `utils/timeutil._as_utc` 同一口径）。

            ⚠️ 这一列的口径值得写全：`created_at` 由 `record_call`
            **显式**写入 `datetime.now(timezone.utc)`（不是靠
            `BaseModel.created_at` 的 `server_default=func.now()` 兜底 ——
            那个只在没传值时才生效，且精度只到**秒**）。模型层
            `TZDateTime` 在 SQLite 上把带时区的值归一化成 naive-UTC 存进去、
            读出来再补回 UTC，所以判据永远拿到一个 UTC 时刻。
            即便哪天有人让它走 server_default，`CURRENT_TIMESTAMP` 也是 UTC
            （只是精度掉到秒）—— 时段窗口的最小粒度是**小时**，所以那种退化
            不会改变判据结果，只会让"贴着边界的那一秒"归属变得不可复现。
        holidays: 覆盖节假日集合（测试用）；缺省用 `CN_PUBLIC_HOLIDAYS`。

    Returns:
        `PRICE_PERIOD_PEAK` 或 `PRICE_PERIOD_OFF_PEAK`。

    ## 判据（三行，全在下面这个函数体里）

        峰时 ⟺  (UTC 周几 ∈ 周一..周五) 且 (UTC 日期 ∉ 节假日)
                 且 (小时 ∈ [1,4) ∪ [6,10))
        其余一律谷时（含周末、含节假日全天）

    ## 跨零点：**不构造**谷时区间，所以这个问题不存在

    谷时如果写成一个连续区间，它会**跨零点**（`10:00` → 次日 `01:00`，
    中间还要跨过 `04:00-06:00`），于是必须处理"起 > 止"的两段判断 ——
    而这类判断写错时的表现是"凌晨那几小时判反了"，一天只错 6 小时，很难发现。

    这里改用**补集**：只写峰时（两个都不跨零点的半开区间），其余一律谷时。
    跨零点于是变成一个**不需要回答**的问题，而不是一个被回答了但可能答错的问题。
    （周末同理：判据是 `weekday not in {周一..周五}`，"周六 02:00 在峰时窗口内
    但不是工作日"这条自动成立，不需要额外分支。）

    ## 为什么 `None` 是峰时，而不是"未知"

    调用点是 `estimate_cost(at=None)` —— 它**不该**猜一个时刻（猜错了就是在
    编账）。取峰时的三个理由：

    1. 峰时 = 谷时的 2 倍 = **上界**。上界不精确但方向诚实：配额宁可早一点拦；
    2. 它与本次改造**之前**的行为**逐字一致**（改造前一律按峰时价），
       因此"不传时刻"的调用点不会因为这次改动而让历史报表失去可比性；
    3. 让 `estimate_cost(settings=...)` 保持**时间无关**：既有的一批用例
       （`test_no_cache_hit_matches_legacy_formula` 等）拿的是绝对金额，
       若默认取 `datetime.now()`，它们会在每天 00:30 UTC 前后随机变红 ——
       这正是本仓库吃过亏的"定时炸弹"（见 `tests/test_llm_accounting.py`
       顶部 `NOW` 的注释）。生产路径 `record_call` **总是**传真实时刻。

    ## 调用跨过边界时按哪一头算

    按**传进来的这一个时刻**算，不按区间拆分。理由：一次调用的 token 无法
    按时间切分（供应商只给总数），任何"前半段峰时、后半段谷时"的拆分都是
    编出来的数字。至于这个时刻取"开始"还是"结束" —— `record_call` 传的是
    **记账时刻**（`created_at`，即调用返回后立刻记下的那一瞬间），它与
    "调用开始"差一个 `latency_ms`。选它而不是"开始"（`created_at - latency`）：
    ① 它是**唯一被持久化**的时刻，从 `created_at` 能重算出同一金额；
    ② `latency_ms` 可能是 None/0/被代理改坏的数，用它反推会让
       "同一行记录同一金额"不再成立；
    ③ 一次调用横跨 3 小时窗口边界（`01:00`/`04:00`/`06:00`/`10:00`）的现实
       概率约等于超时重试，而那时的记账本来就只是近似。
    """
    if at is None:
        return PRICE_PERIOD_PEAK

    instant = at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)
    local = instant.astimezone(PRICE_PERIOD_TZ)

    if local.weekday() not in PEAK_WEEKDAYS:
        return PRICE_PERIOD_OFF_PEAK
    calendar = CN_PUBLIC_HOLIDAYS if holidays is None else holidays
    if local.date() in calendar:
        return PRICE_PERIOD_OFF_PEAK
    for start_hour, end_hour in PEAK_HOUR_WINDOWS:
        if start_hour <= local.hour < end_hour:
            return PRICE_PERIOD_PEAK
    return PRICE_PERIOD_OFF_PEAK


@dataclass(frozen=True)
class OffPeakLLMPrice:
    """**谷时**那一档的单价（峰时价在 `LLMPriceEntry` 上）

    ## 为什么是独立的小 dataclass，而不是往 `LLMPriceEntry` 上再摊 3 个字段

    谷时价有三个分量，而它们**必须一起出现或一起缺席**：只填了 `input` 却漏了
    `output` 的谷时档，算出来的金额是错的（用峰时输出价配谷时输入价），
    而这种错误在报表里看起来完全正常。用一个小 dataclass 表达"这三项是一组"，
    构造时就要求齐全 —— 结构上不给"半套谷时价"留位置。

    ⚠️ 与 `LLMPriceEntry.cache_hit_per_1m` 的 `None` 语义不同（这是本模块最容易
    看错的一处，读代码时请对照）：

    | 位置 | `None` 的意思 |
    |---|---|
    | `LLMPriceEntry.cache_hit_per_1m is None` | **这个价我们不知道** ⇒ 命中部分按未命中价计（上界）+ WARNING |
    | `LLMPriceEntry.off_peak is None` | **这家供应商没有谷时价这回事** ⇒ 与时刻无关，金额是**精确值**，不是上界 |
    | `OffPeakLLMPrice.cache_hit_per_1m is None` | 谷时档的命中价不知道 ⇒ 命中部分按**谷时**未命中价计（档内上界）+ WARNING |

    Attributes:
        input_per_1m: 谷时**未命中**缓存输入价（每 100 万 token）
        output_per_1m: 谷时输出价（每 100 万 token）
        cache_hit_per_1m: 谷时**命中**缓存输入价；None = 没公布
    """

    input_per_1m: float
    output_per_1m: float
    cache_hit_per_1m: Optional[float] = None


@dataclass(frozen=True)
class LLMPriceEntry:
    """一条**可追溯**的公开牌价（按模型，不是按供应商 —— 价格挂在模型上）

    Attributes:
        provider: `get_llm_config()["provider"]` 的取值（`deepseek` / `glm`）
        model: 模型名，必须与 `deepseek_model` / `glm_model` 的取值**逐字相同**
        input_per_1m: 每 100 万输入 token 的价格（**未命中缓存**的部分，**峰时**）
        output_per_1m: 每 100 万输出 token 的价格（**峰时**）
        currency: 该供应商报价单的币种（`USD` / `CNY`）
        source_url: 复核用的公开页面
        checked_at: 取证日期（价格会变，这是那一天的牌价）
        note: 口径说明（计费时段、免费、分档…）
        cache_hit_per_1m: 每 100 万**命中**缓存输入 token 的价格（**峰时**）。

            **`None` 是一个有意义的取值**，不是"忘了填"：它表示这家供应商
            （或这一版价表）**没有公布命中价**。此时计费**不许**拿 0 当命中价
            （命中部分会被算成免费，成本变 0），也不许假装有折扣 ——
            命中部分按 `input_per_1m` 计，成本退回**上界**（见 `estimate_cost`）。
        off_peak: **谷时**那一档的三个价（`OffPeakLLMPrice`）。

            ## `None` 还是"填成与峰时相同"？（2026-11-23 的判据）

            **`None`**，不要填等值副本。判据一句话：

                有没有"时间"这一维，是**供应商的事实**，不是我们的选择。

            - `off_peak=None` ⇒ 这家供应商/模型**没有峰谷分时**，单价与调用时刻
              无关。这是一个**断言**（"官方页面上没有这一维"），因此金额是
              **精确值**，不该被打上"上界"的标签；
            - `off_peak=OffPeakLLMPrice(与峰时相同...)` ⇒ 断言的是另一件事
              （"官方**有**峰谷，只是两档恰好同价"）。那需要取证 —— 而到今天
              为止没有任何一家是这样；
            - 两种写法在**金额上恒等**，所以"随便填一个"不会当场报错，
              差别要到半年后有人问"这个模型的 cost 为什么会有时间维度"时
              才暴露。用 `None` 表达"没有这一维"，把那个问题消灭在结构里。

            ⚠️ 别把这里的 `None` 与 `cache_hit_per_1m` 的 `None` 混为一谈
            （前者=没有时段概念，后者=这个价不知道），对照表见
            `OffPeakLLMPrice` 的 docstring。
    """

    provider: str
    model: str
    input_per_1m: float
    output_per_1m: float
    currency: str
    source_url: str
    checked_at: str
    note: str = ""
    cache_hit_per_1m: Optional[float] = None
    off_peak: Optional[OffPeakLLMPrice] = None


#: 默认价表。键 = `(provider, model)`，`model` 必须逐字匹配。
#:
#: ⚠️ **没有通配条目**：不同模型的价格差一到两个数量级（Flash vs Pro），
#: 按 provider 兜底会把贵的模型按便宜价记账 —— 那是"记错价"，比 NULL 更坏。
#: 因此新换模型时这张表**必须**同步，否则该模型的 `cost` 直接是 NULL。
LLM_DEFAULT_PRICE_TABLE: Dict[Tuple[str, str], LLMPriceEntry] = {
    ("deepseek", "deepseek-v4.1-flash"): LLMPriceEntry(
        provider="deepseek",
        model="deepseek-v4.1-flash",
        input_per_1m=0.30,
        output_per_1m=1.20,
        currency="USD",
        source_url="https://api-docs.deepseek.com/quick_start/pricing",
        checked_at=LLM_PRICE_TABLE_CHECKED_AT,
        cache_hit_per_1m=0.006,
        note=(
            "官方页面把该模型列为 `deepseek-flash`（MODEL VERSION = DeepSeek-V4.1-Flash-1017），"
            "并注明旧名 `deepseek-v4-flash` 仍按 Flash 价计费；本项目配置里用的是"
            " `deepseek-v4.1-flash`。上面四项是**峰时**价（01:00-04:00 / 06:00-10:00 UTC，"
            "周一至周五，排除中国法定节假日 —— 厂商页脚注 (2) 原文）；"
            "谷时为其**一半**（input $0.15 / output $0.60 / 命中 $0.003），填在 `off_peak` 里，"
            f"判据见 `price_period_at`（时段规则 {LLM_PRICE_PEAK_OFFPEAK_CHECKED_AT} 复核）。"
            "命中档 $0.006/M 取自同页 `1M INPUT TOKENS (CACHE HIT)` 行的 PEAK 列"
            f"（{LLM_PRICE_CACHE_HIT_CHECKED_AT} 复核）；"
            "它是未命中价的 **1/50** —— 这正是 P1-2 说'按未命中价计 = 记上界'的原因"
        ),
        off_peak=OffPeakLLMPrice(
            input_per_1m=0.15,
            output_per_1m=0.60,
            cache_hit_per_1m=0.003,
        ),
    ),
    # ── 旧模型名：**只为历史行可审计**登记，绝不回填历史 `cost`（2026-11-26）──────
    #
    # ## 为什么非要有这一条（真库只读实测 2026-11-26）
    #
    # `llm_calls` 里 `model='deepseek-v4-flash'` 共 **2024 行**（全部落在
    # 2026-10-09..10-23，`deepseek-v4.1-flash` 的第一行是 2026-11-07），`cost` **全 NULL**。
    # 其中 905 行（`cached` 不为真）是成本闸的 `unpriced_calls` 桶 ——
    # 3,564,120 prompt + 2,257,385 completion = **5.82M tokens** 一直折算不出金额，
    # 是"成本闸覆盖率上不去"的**唯一**主因（`llm_accounting_service` 模块说明 §5 点名的就是这一桶）。
    #
    # 而上一行（`deepseek-v4.1-flash`）的 note 自己就写着厂商页注明
    # "旧名 `deepseek-v4-flash` 仍按 Flash 价计费" —— 结论早就写在注释里，
    # 只是没落成条目。注释不能计价，条目才能。
    #
    # ## 为什么价格**逐字**照抄 `deepseek-v4.1-flash`
    #
    # 官方那一行 Flash 价的适用范围包含旧名（note 原文），所以三档价（未命中/命中/谷时）
    # 与 `checked_at` 全部相同 —— 这两条**不是两次取证**，是同一行厂商价的两种模型名。
    # 分开写一份"独立取证日"会假装有两次核对。
    #
    # ## ⚠️ 它**只影响读侧**
    #
    # 加这一条能让 `summarize_usage` 的估算 / `check_quota` 的闸值把这 905 行算进来；
    # 台账 `llm_calls.cost` **一个字都不改** —— 那是既定决策
    # （`llm_accounting_service.py:89-92`：`cost` 是写入时的快照，重算会让同一张报表
    # 在两次读取之间变数字，比留着旧偏差更不可信）。需要重算时是一条独立的显式迁移。
    ("deepseek", "deepseek-v4-flash"): LLMPriceEntry(
        provider="deepseek",
        model="deepseek-v4-flash",
        input_per_1m=0.30,
        output_per_1m=1.20,
        currency="USD",
        source_url="https://api-docs.deepseek.com/quick_start/pricing",
        checked_at=LLM_PRICE_TABLE_CHECKED_AT,
        cache_hit_per_1m=0.006,
        note=(
            "**旧模型名**：本部署自 2026-11-07 起改用 `deepseek-v4.1-flash`，"
            "真库该日起再无一行 `deepseek-v4-flash`（最后一行 2026-10-23）⇒ 这一条"
            "**不会**被任何新调用命中，登记它的唯一目的是让 2026-10-09..10-23 的 2024 行"
            "历史调用在**读侧**可估（成本闸覆盖率），台账 `cost` 不回填。\n"
            "价格照 `deepseek-v4.1-flash` **同价**（四项含命中档与谷时半价逐字相同、"
            "`checked_at` 同一个取证日）：厂商页 Flash 行明写旧名仍按 Flash 价计费。\n"
            "`待证`：厂商是否仍**受理**这个模型名（页面没写停用日期，本部署也不再打它）——"
            "这只影响『能不能调通』，不影响『历史那 5.82M tokens 值多少钱』。"
        ),
        off_peak=OffPeakLLMPrice(
            input_per_1m=0.15,
            output_per_1m=0.60,
            cache_hit_per_1m=0.003,
        ),
    ),
    ("deepseek", "deepseek-v4-pro"): LLMPriceEntry(
        provider="deepseek",
        model="deepseek-v4-pro",
        input_per_1m=1.32,
        output_per_1m=3.96,
        currency="USD",
        source_url="https://api-docs.deepseek.com/quick_start/pricing",
        checked_at=LLM_PRICE_TABLE_CHECKED_AT,
        cache_hit_per_1m=0.044,
        note=(
            "同页 `deepseek-v4-pro` 峰时价；谷时 input $0.66 / output $1.98 / "
            f"命中 $0.022（同样减半，{LLM_PRICE_PEAK_OFFPEAK_CHECKED_AT} 复核）。"
            f"命中档 {LLM_PRICE_CACHE_HIT_CHECKED_AT} 复核。"
            "当前不是默认模型，留着是为了换模型时不必现查"
        ),
        off_peak=OffPeakLLMPrice(
            input_per_1m=0.66,
            output_per_1m=1.98,
            cache_hit_per_1m=0.022,
        ),
    ),
    # ── ⚠️ 下面两条 GLM 价从未被任何调用命中过（2026-11-23 决定保留）───────────
    #
    # 事实（真库只读实测，2026-11-23）：`llm_calls` 2434 行**全部**是
    # `provider='deepseek'`，`llm_cache` 972 行同样只有 `deepseek`。
    # 也就是说本部署从上线至今**只用过 DeepSeek / 美元，人民币一次都没出现过**。
    #
    # 那为什么还留着？因为多币种那套东西的原始用途**不是**"支持两个供应商"：
    #   第一层（原始需求，2026-09-11 `74acc7d`）：算钱必须有单位，所以有 `currency`；
    #   第二层（2026-11-23 `39fa39e` A4）：单价从"自己填"改成"抄厂商价目页"，
    #     而 DeepSeek 页面是美元、智谱页面是人民币 ⇒ 价表**自带**两种币；
    #   第三层（`25dc61a` R4）：`sum(cost)` 不看币种，USD+CNY 被加成 3.0 ⇒ 才需要
    #     `cost_by_currency` / `mixed_currency` / 混合时 `cost=null`。
    # 第一层是真的需要；第三层是"不许混单位"的护栏，成本极低而能防住一个看着正常的错数。
    #
    # **唯一的真实隐患**：这两条价没有任何调用会命中它，所以厂商改价**不会有人发现**。
    # 若哪天真的接 GLM，请先照 `source_url` 重新核一遍 `checked_at`；
    # 在那之前，把它们当作"未经本部署验证的参考值"看，不要当成已生效的计价依据。
    #
    # GLM 的**免费**模型：价格确实是 0，不是"未知"。
    # 这是全表唯一允许出现 0 的地方 —— `0` 的语义是"官方写着免费"。
    # 命中档同样是 0（同一行「缓存命中」列写「免费」），所以这里 `cache_hit_per_1m=0.0`
    # 是**已知的 0**，与 `None`（没公布）不是一回事。
    ("glm", "glm-4.7-flash"): LLMPriceEntry(
        provider="glm",
        model="glm-4.7-flash",
        input_per_1m=0.0,
        output_per_1m=0.0,
        currency="CNY",
        source_url="https://docs.bigmodel.cn/cn/guide/start/pricing",
        checked_at=LLM_PRICE_TABLE_CHECKED_AT,
        cache_hit_per_1m=0.0,
        note=(
            "该页「模型推理 → 文本模型」表里 `GLM-4.7-Flash` 的输入/输出单价均为「免费」"
            f"（上下文 200K）；同行的「缓存命中」列也是「免费」（{LLM_PRICE_CACHE_HIT_CHECKED_AT} 复核）。"
            "智谱价格页**没有峰谷分时**这一维，因此 `off_peak=None`（= 单价与时刻无关），"
            "不是'谷时价未知'"
        ),
    ),
    ("glm", "glm-4.7-flashx"): LLMPriceEntry(
        provider="glm",
        model="glm-4.7-flashx",
        input_per_1m=0.5,
        output_per_1m=3.0,
        currency="CNY",
        source_url="https://docs.bigmodel.cn/cn/guide/start/pricing",
        checked_at=LLM_PRICE_TABLE_CHECKED_AT,
        cache_hit_per_1m=0.1,
        note=(
            "同页 `GLM-4.7-FlashX`（200K），命中档 0.1 元/百万 Tokens"
            f"（{LLM_PRICE_CACHE_HIT_CHECKED_AT} 复核）。"
            "注意它与 `glm-4.7-flash` 只差一个 x，价格差两个数量级。"
            "`off_peak=None`：智谱页无峰谷分时（与上一行同一判据）"
        ),
    ),
}

#: 价格来源（写进 `/api/llm/usage` 的 `price_source`，让人知道这个 0 是怎么来的）
PRICE_SOURCE_CONFIG = "config"
PRICE_SOURCE_DEFAULT = "default_table"
PRICE_SOURCE_NONE = "none"


@dataclass(frozen=True)
class ResolvedLLMPrice:
    """一次"这个模型多少钱"的解析结果

    Attributes:
        input_per_1m / output_per_1m / currency: 解析出的单价；**未知时为 None**。
            这三个（以及 `cache_hit_per_1m`）是**当前 `period` 那一档**的价：
            `period="peak"` 时就是峰时价，`period="off_peak"` 时已换成谷时价
            （`for_period` 做替换，调用方不必自己挑字段）。
        source: `config`（显式配置）｜ `default_table`（默认价表）｜ `none`（未知）
        source_url / checked_at: 仅 `default_table` 有值（显式配置的价格是用户自己负责）
        note: 额外口径说明
        cache_hit_per_1m: **命中缓存**那一档的单价（2026-11-23，审计乙 P1-2）。
            `None` = 这一档没有配置/供应商没公布 ⇒ 计费时命中部分按
            `input_per_1m` 计（成本是**上界**），见 `cache_hit_price_or_miss`。
        period: 这一份结果按**哪个时段**取价（`peak` / `off_peak`）。
            `resolve_llm_price` 给 `peak`（与改造前逐字一致），
            `for_period("off_peak")` 换档后变 `off_peak`。
        off_peak: 谷时那一档的原始单价（`OffPeakLLMPrice`）；
            **`None` = 这家供应商没有峰谷分时**（不是"谷时价未知"），
            此时 `for_period` 是恒等操作、金额与时刻无关。
    """

    input_per_1m: Optional[float]
    output_per_1m: Optional[float]
    currency: Optional[str]
    source: str = PRICE_SOURCE_NONE
    source_url: Optional[str] = None
    checked_at: Optional[str] = None
    note: str = ""
    cache_hit_per_1m: Optional[float] = None
    period: str = PRICE_PERIOD_PEAK
    off_peak: Optional[OffPeakLLMPrice] = None

    @property
    def known(self) -> bool:
        """单价是否**已知**（注意：免费模型的已知价就是 0）"""
        return self.input_per_1m is not None and self.output_per_1m is not None

    @property
    def cache_hit_known(self) -> bool:
        """命中档单价是否**已知**（与 `known` 分开：知道未命中价不等于知道命中价）"""
        return self.known and self.cache_hit_per_1m is not None

    @property
    def has_time_tier(self) -> bool:
        """单价是否**有两个时段**（峰/谷）

        `False` 有两种来源，**都不该被读成"价格未知"**：

        - 显式配置（自建网关/折扣价给的是**一个**数，见 `resolve_llm_price` 第 3 条）；
        - 价表里 `off_peak=None`（该供应商没有峰谷分时，如智谱）。

        `True` 时金额**随调用时刻变化** —— 报表读的是"每一行按它自己的时刻算出来的
        金额"，所以同一个月里峰时行与谷时行的单价可以不同，这是正确的，不是漂移。
        """
        return self.known and self.off_peak is not None

    @property
    def cache_hit_price_or_miss(self) -> Optional[float]:
        """计费时该用的命中档单价：**没配置就回落到未命中价**

        ## 为什么回落，而不是 None / 0

        - 拿 **0** 当命中价会把命中部分算成免费 ⇒ 成本偏小、甚至整笔为 0，
          而"算出来是 0"在报表里看起来像个正常数字（比偏高更危险）；
        - 返回 **None** 会让整个 `cost` 变成 NULL ⇒ 连"未命中那部分花了多少"
          （这是**确切知道**的）也一起丢掉；
        - **回落到未命中价** = 不认识任何折扣 ⇒ 得到的是**上界**。
          上界不精确但方向诚实：配额宁可早一点拦，也不该让人以为还剩额度。

        谁消费这个"上界"要知道自己是上界：`estimate_cost` 在命中价缺失且
        真的有命中 token 时打一次 WARNING（同一 (provider, model) 只打一次）。

        ⚠️ 回落目标是**当前 `period` 那一档**的未命中价，所以谷时档缺命中价时
        得到的是"档内上界"（谷时未命中价），不会退回到峰时价 —— 那会把
        2 倍偏差重新引进来（见 `test_offpeak_tier_without_hit_price_stays_offpeak`）。
        """
        if self.cache_hit_per_1m is not None:
            return self.cache_hit_per_1m
        return self.input_per_1m

    def for_period(self, period: str) -> "ResolvedLLMPrice":
        """换成 `period` 那一档的价（返回新对象，不改自己 —— frozen dataclass）

        - `period="peak"` ⇒ 原样返回（`self`）；
        - `period="off_peak"` 且 `off_peak is None` ⇒ 原样返回（该供应商没有
          时段维度，**这不是降级**，金额仍然是精确值）；
        - `period="off_peak"` 且有谷时档 ⇒ 把三个价替换成谷时值，`period` 标记为
          `off_peak`。命中价若是 `None`，替换后 `cache_hit_known` 变 False ⇒
          `estimate_cost` 会打 WARNING 并按**谷时**未命中价计（档内上界）。
        """
        if period != PRICE_PERIOD_OFF_PEAK or self.off_peak is None:
            return self
        return replace(
            self,
            input_per_1m=self.off_peak.input_per_1m,
            output_per_1m=self.off_peak.output_per_1m,
            cache_hit_per_1m=self.off_peak.cache_hit_per_1m,
            period=PRICE_PERIOD_OFF_PEAK,
        )


def resolve_llm_price(
    provider: Optional[str],
    model: Optional[str],
    settings: Optional["Settings"] = None,
) -> ResolvedLLMPrice:
    """解析"这个模型这一百万 token 多少钱"

    ## 判定顺序（三条，缺一不可）

    1. **显式配置优先**：`llm_price_input_per_1m` 与 `llm_price_output_per_1m`
       **都 > 0** 时用它们（币种取 `llm_price_currency`）。
       只配一半 ⇒ **价格未知**（半套单价算出来的数字是错的，与改造前的
       `test_partial_price_configuration_is_still_unknown` 同一条口径）。
       命中价取自 `llm_price_cache_hit_per_1m`（2026-11-23 新增）：**默认 0 = 没配**
       ⇒ `cache_hit_per_1m` 为 None，命中部分按未命中价计（上界）+ 一次 WARNING。
       ⚠️ 刻意不让它默认成"等于未命中价"：那样"没配"与"配成一样"会变成
       同一个值，而**降级告警正是靠这个区别发出的**（配成一样是用户的真实意图，
       不该每天告警一次说他在记上界）。
    2. **默认价表**：`(provider, model)` 精确命中 ⇒ 用它（币种取表里的，
       命中价取 `cache_hit_per_1m`，可能是 None = 该供应商没公布；
       谷时档取 `off_peak`，可能是 None = 该供应商没有峰谷分时）。
    3. 否则 **未知**（`cost` 记 NULL）。

    ⚠️ 第 2 步**不做 provider 级兜底**：见 `LLM_DEFAULT_PRICE_TABLE` 的说明。

    ## 为什么显式配置**不**带谷时档（`off_peak` 恒为 None）

    判断：**不加** `LLM_PRICE_*_OFFPEAK_*`，理由是"对称"不构成理由。

    1. **显式配置的用途是"盖掉价格"，不是"盖掉事实"**。峰谷是**供应商的
       计费规则**（`01:00-04:00 / 06:00-10:00 UTC 工作日`），不是用户的选择。
       自建网关/折扣价改的是"每百万多少钱"这个数，通常**整体打折**（×k 同时
       作用于峰时与谷时），所以"给一个数"就是正确的表达 —— 硬塞一个谷时数反而
       要求用户知道原厂时段规则再自己乘 0.5。
    2. **两个 float 表达不了那个区分**。默认 0 必须表示"没配"，那"我确实有谷时档
       且谷时价是 0（免费）"就没法写 —— 要区分就得再加一个开关，三个字段去服务
       一个**至今没有任何用户**的场景，而这正是本仓库反复吃过的"半接线旋钮"。
    3. **真要精确到峰谷，正确答案是往 `LLM_DEFAULT_PRICE_TABLE` 加一条**
       （带 `source_url` + `checked_at` + `off_peak`），因为那时价格是**可复核的
       事实**，而不是"某个部署者脑子里的数"。
    4. 什么时候才该加：出现**第一个**"自建网关有自己的一套峰谷、且比例不是
       官方的 1/2"的部署。那时的正确形状是 `LLM_PRICE_OFFPEAK_INPUT_PER_1M` +
       `..._OUTPUT_...` + 一个显式的 `LLM_PRICE_OFFPEAK_ENABLED`（三件套，
       因为这个组合的"没配"必须能与"配成 0"区分），并且要同步 `.env.example`
       与接口契约。**在见到那个部署之前，加了就是猜。**
    """
    if settings is None:
        settings = get_settings()

    in_price = getattr(settings, "llm_price_input_per_1m", None)
    out_price = getattr(settings, "llm_price_output_per_1m", None)
    if in_price and out_price and float(in_price) > 0 and float(out_price) > 0:
        hit_price = float(getattr(settings, "llm_price_cache_hit_per_1m", 0.0) or 0.0)
        return ResolvedLLMPrice(
            input_per_1m=float(in_price),
            output_per_1m=float(out_price),
            currency=getattr(settings, "llm_price_currency", None) or None,
            source=PRICE_SOURCE_CONFIG,
            # 0 = 没配 ⇒ None = 不知道 ⇒ 命中部分按未命中价计（上界）
            cache_hit_per_1m=hit_price if hit_price > 0 else None,
            # 显式配置只有一个价（理由见本函数 docstring 的"为什么显式配置不带谷时档"）
            off_peak=None,
            note=(
                "金额来自显式配置（LLM_PRICE_*）；其中命中档"
                + ("已配置" if hit_price > 0 else "**未配置**（命中部分按未命中价计 = 上界）")
                + "。显式配置只有**一个**价，与调用时刻无关（不自带峰谷分时）"
            ),
        )

    entry = LLM_DEFAULT_PRICE_TABLE.get((provider or "", model or ""))
    if entry is None:
        return ResolvedLLMPrice(
            input_per_1m=None,
            output_per_1m=None,
            currency=None,
            source=PRICE_SOURCE_NONE,
            note=(
                f"默认价表里没有 ({provider!r}, {model!r})，且未显式配置 llm_price_* —— "
                "cost 记 NULL（不知道价格，不是免费）"
            ),
        )
    return ResolvedLLMPrice(
        input_per_1m=entry.input_per_1m,
        output_per_1m=entry.output_per_1m,
        currency=entry.currency,
        source=PRICE_SOURCE_DEFAULT,
        source_url=entry.source_url,
        checked_at=entry.checked_at,
        note=entry.note,
        cache_hit_per_1m=entry.cache_hit_per_1m,
        off_peak=entry.off_peak,
    )


def configured_provider_and_model(settings: Optional["Settings"] = None) -> Tuple[Optional[str], Optional[str]]:
    """当前**会实际生效**的 (provider, model)

    用于没有具体调用信息的场合（`/api/llm/usage` 的 `price_configured`、
    配额可执行性检查）：它们问的是"照现在的配置，金额能不能算出来"。
    """
    if settings is None:
        settings = get_settings()
    getter = getattr(settings, "get_llm_config", None)
    if not callable(getter):
        # 测试桩（只有 llm_price_* 几个字段）没有这个方法 ⇒ 无从判断 provider，
        # 此时只认显式配置的价格，不猜默认表里的条目。
        return None, None
    try:
        config = getter() or {}
    except Exception:  # noqa: BLE001 - 配置异常不该让报表 500
        return None, None
    return config.get("provider"), config.get("model")


logger = logging.getLogger(__name__)

#: 出题的一批卡片数上限（**唯一的数字来源**，2026-11-23 从 `understand_tasks` 提上来）
#:
#: 它同时是 `llm_quiz_max_cards_per_call` 的合法上界：取值 ≥ 它等于"不拆子批"。
#: 提上来的理由：`llm_quiz_max_cards_per_call` 的钳位需要一个"一批最多几张卡"的事实，
#: 而那个数字此前是 `understand_tasks._generate_questions` 里的一个局部变量 ——
#: 两处各写 30 就是两处会漂移的真相。
QUIZ_BATCH_SIZE = 30


class Settings(BaseSettings):
    """
    应用配置类

    通过 pydantic-settings 从 .env 文件和环境变量中自动加载配置。
    所有字段均有默认值，确保开发环境可零配置启动。

    生产环境务必通过 .env 文件或环境变量覆盖以下关键配置：
    - jwt_secret_key: JWT 签名密钥
    - deepseek_api_key: DeepSeek API 密钥
    - mineru_api_token: Mineru API 令牌
    """

    # ---- 数据库配置 ----
    # 默认使用 SQLite（无需安装 PostgreSQL），留空时自动使用 data/db/engramnote.db
    database_url: str = ""

    # ---- 文件存储配置 ----
    # 存储后端选择："local" 使用本地文件系统，"minio" 使用 MinIO 对象存储
    storage_backend: str = "local"  # "local" 或 "minio"
    # 本地存储目录（兼容旧配置，优先使用 vault_dir），默认为 data/storage
    storage_dir: str = ""
    # Vault 根目录：项目隔离 + 状态旁载的目录结构根（如 ~/MarkdownVault），
    # 为空时默认 data/vault；storage_dir 已配置时以其作为 vault 根
    vault_dir: str = ""

    # ---- MinIO 配置（仅在 storage_backend="minio" 时使用） ----
    minio_endpoint: str = "localhost:9000"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = "minioadmin"
    # 原始文件桶：存储用户上传的原始文件
    minio_bucket_original: str = "original-files"
    # Markdown 桶：存储转换后的 Markdown 文件
    minio_bucket_markdown: str = "markdown"
    # 是否使用 HTTPS 连接 MinIO
    minio_secure: bool = False

    # ---- Celery 异步任务配置 ----
    # Celery 后端选择："local" 使用文件系统，"redis" 使用 Redis
    celery_backend: str = "local"  # "local" 或 "redis"
    # Redis 模式下的 broker URL（如 redis://localhost:6379/0）
    celery_broker_url: str = ""
    # Redis 模式下的结果后端 URL
    celery_result_backend: str = ""

    # ---- JWT 认证配置 ----
    # JWT 签名密钥，生产环境务必更换为强随机字符串（生成：python -c "import secrets; print(secrets.token_hex(32))"）
    # 默认空字符串：开发模式（debug=True）自动生成并持久化到 data/.jwt-secret；
    # 生产模式（debug=False）为空时启动即报错，见 docs/decisions.md#F-21a
    jwt_secret_key: str = ""
    # JWT 签名算法
    jwt_algorithm: str = "HS256"
    # 访问令牌过期时间（分钟），默认 1440 分钟 = 24 小时
    #
    # ⚠️ 阶段 6.3 起访问令牌**仍然是无状态的**，因此这个值直接等于
    # "登出/撤销之后，已泄露的那枚访问令牌还能用多久"的上界。
    # 本轮刻意**不改**这个值：把它从 24 小时砍到 15 分钟会改变所有在用
    # 客户端的续期频率（前端刚接上刷新链路，需要先观察一轮真实表现），
    # 缩短 TTL 属于独立的、需要单独验证的变更（见 docs/overhaul-plan.md 附录 BA.3）。
    jwt_expire_minutes: int = 1440
    # 刷新令牌有效期（天），默认 30 天（阶段 6.3）
    #
    # 它是"用户多久必须重新输一次密码"的上界：只要在有效期内且未被撤销，
    # 轮换链就能一直续下去。30 天与常见消费级产品的"记住我"档位一致；
    # 调大 → 更少重登，但一枚泄露的刷新令牌窗口更长；
    # 调小 → 更频繁重登。撤销（登出/重放检测）不受它影响，随时生效。
    refresh_token_expire_days: int = 30

    # ---- DeepSeek AI API 配置 ----
    # DeepSeek API 密钥，用于文本润色和标题生成
    deepseek_api_key: str = ""
    # DeepSeek 模型名称
    #
    # ⚠️ 这个名字是**上游目录的一部分**，不是本仓库的常量：OpenCode 网关
    # （`https://opencode.ai/zen/go/v1`）在 2026-11-07 已经下掉旧的
    # `deepseek-v4-flash`（当时返回 400 `Model is unavailable.`），
    # 目录里剩 `deepseek-v4.1-flash` / `deepseek-v4-pro`。
    # 换模型时以 `GET {base_url}/models` 的 `data[].id` 为准，不要沿用旧文档。
    deepseek_model: str = "deepseek-v4.1-flash"
    # DeepSeek API 基础 URL
    deepseek_base_url: str = "https://api.deepseek.com"

    # ---- GLM API 配置 ----
    # 智谱 GLM API 密钥，debug 模式下使用（免费额度）
    glm_api_key: str = ""
    # GLM 模型名称（注意：API 调用时模型名必须全小写）
    glm_model: str = "glm-4.7-flash"
    # GLM API 基础 URL（兼容 OpenAI 格式）
    glm_base_url: str = "https://open.bigmodel.cn/api/paas/v4"

    # ---- Mineru API 配置 ----
    # Mineru API 令牌，用于文档解析转换
    mineru_api_token: str = ""
    # Mineru 服务器 URL
    mineru_server_url: str = "https://mineru.net/api/v4/extract/task"
    # Mineru 解析后端选择：
    #   "vlm-http-client"    使用 mineru.net 云端 API（默认；纯 HTTP，不依赖 mineru 包）
    #   "pipeline"           使用**本地 MinerU 4.x**（子进程调 `mineru-kit parse`）
    #   "hybrid-http-client" 混合模式（当前实现同 vlm-http-client）
    mineru_backend: str = "vlm-http-client"  # "pipeline" 或 "vlm-http-client" 或 "hybrid-http-client"

    # ---- MinerU 4.x 本地解析参数（仅 mineru_backend="pipeline" 时生效）----
    # 解析档位：flash / basic / standard / advanced
    #   实测（2 页真实 PDF、无 CUDA）：flash 8.5s / basic 23.9s / standard 43.9s
    #   basic 与 standard 在纯文本件上产物逐字节相同；standard 含 VLM，复杂版面更稳
    mineru_tier: str = "standard"
    # ⚠️ 死字段（2026-11 审计 01-m2）：下面四个 mineru_* 旋钮真正生效的环境变量
    # 在 services/mineru/config_loader.py（MINERU_MODEL_SMALL_BACKEND /
    # MINERU_VLM_ENGINE / MINERU_CLI / MINERU_OCR_MODE），键名与这里不同——
    # 本 Settings 侧字段全仓无读取者，改 .env 里同名键不会发生任何事。
    # 保留仅为兼容旧 .env 写法，勿写进新文档或示例。
    # 小模型后端：auto / onnx / torch（auto 在无 CUDA 机器上选 onnx）
    mineru_small_backend: str = "auto"
    # VLM 引擎：auto / llama-cpp / vllm / lmdeploy（auto 选 llama-cpp）
    mineru_vlm_engine: str = "auto"
    # 4.x 的配置与模型根（config.yaml 与 models/ 都在它下面）；留空由 4.x 决定（默认 ~/.mineru）
    mineru_home: str = ""
    # mineru-kit 可执行文件路径；留空则自动探测（见 services/mineru/model_loader.py）
    mineru_cli: str = ""
    # OCR 模式：auto / txt / ocr（4.x 的 `--ocr-mode`；txt 表示文本层 PDF 不做 OCR）
    mineru_ocr_mode: str = "auto"

    # ---- 文件上传限制 ----
    # 最大上传文件大小（MB）
    max_upload_size_mb: int = 500
    # 每用户存储配额（MB），超出后拒绝上传，防止磁盘被写满（0 表示不限制）
    max_storage_per_user_mb: int = 5000
    # 允许的文件扩展名（逗号分隔）
    allowed_extensions: str = ".pdf,.png,.jpg,.jpeg,.docx,.pptx,.xlsx,.mp4,.mp3,.wav,.m4a,.md"

    # ---- 密码哈希（阶段 6.1）----
    # bcrypt cost（轮数）。每 +1 让计算量翻倍：10≈50ms、12≈200ms、14≈800ms。
    #
    # 显式配置而不是用库默认值：默认值会随 bcrypt 版本变化，而 cost 直接决定
    # 离线爆破成本 —— 它应当是**部署方明确选择**的参数，不是库的偶然取值。
    # 12 是 2026 年的常见下限（OWASP 建议 ≥10，并随硬件提升）。
    # 提升这个值不会让旧哈希失效：cost 写在哈希串里，校验按各自记录的值计算。
    bcrypt_rounds: int = 12

    # ---- 上传安全护栏（阶段 6.4；0 均表示不启用该条） ----
    #
    # 这三条与上面的"容量配额"互补：容量管总量，它们管**单个文件与条目数**
    # 的异常形态 —— 恶意或畸形的输入首先表现为"某个数字离谱"。
    #
    # PDF 页数上限：页数直接决定 MinerU 与后续 LLM 的工作量。
    # 2000 页远超正常学习资料（一本教科书通常 <1000 页），
    # 而一本 3000 页的书会把理解管道拖成不可控的耗时与成本。
    max_pdf_pages: int = 2000
    # Office 文档（docx/pptx/xlsx 都是 ZIP 容器）解压后的体积上限（MB）。
    # 这类文档正常解压后远小于 500MB；超过说明它是"压缩炸弹"或畸形文件。
    max_archive_uncompressed_mb: int = 500
    # 允许的最大压缩比（解压后/压缩后）。正常 Office 文档一般在 10:1 以内，
    # 100:1 以上基本只有刻意构造的炸弹能做到（42KB → 4GB 是经典比例）。
    max_archive_compression_ratio: int = 100
    # 压缩包内文件条目数上限（防止"几百万个空文件"这类形态）
    max_archive_entries: int = 5000
    # 单用户笔记数上限。容量配额（MB）挡不住"传一万个小文件"：
    # 每个都要建笔记、进转换队列、占 inode。默认值取得很宽（真实使用量级在千以内），
    # 它是**护栏**而不是产品限制 —— 真到上限时提示用户清理回收站。
    max_notes_per_user: int = 5000

    # ---- AI 清洗管道配置 ----
    # 嵌入模型名称，用于文本向量化（去重检测）
    # 推荐模型：BAAI/bge-m3（多语言，效果好）或 BAAI/bge-small-zh-v1.5（中文轻量，~95MB）
    embedding_model: str = "BAAI/bge-m3"
    # 内存不足时的降级模型（更轻量）：BAAI/bge-small-zh-v1.5（中文，512 维，~95MB）
    # 或 paraphrase-multilingual-MiniLM-L12-v2（多语言，384 维，~470MB，128 token 截断）
    embedding_model_fallback: str = "BAAI/bge-small-zh-v1.5"
    # 空闲内存低于此值（GB）时跳过主模型直接加载降级模型，避免 OOM 崩溃
    # bge-m3 加载峰值约 2×2.3GB，建议阈值 4.0；bge-small-zh-v1.5 仅需约 0.5GB
    embedding_min_free_memory_gb: float = 4.0
    # 嵌入编码批大小，控制编码时的激活内存峰值（CPU 上建议 16）
    embedding_batch_size: int = 16
    # 去重相似度阈值（0-1），高于此值视为重复
    similarity_threshold: float = 0.92
    # 向量检索的相似度地板（余弦，0-1）。低于此值的召回块不进入 RAG 上下文。
    # 作用：阻断"只要召回到就写进 prompt"这一幻觉燃料 —— 检索通道原先
    # 都没有任何下限（BM25 是 score > 0，向量通道是全部返回），
    # 使 top_k 必被填满，模型于是拿着无关内容作答并照样返回引用来源。
    # 说明：计算方式由 Chroma 的 L2 平方距离换算为余弦（单位向量下 cos = 1 - d/2），
    # 因此该阈值与模型无关（两个候选模型都输出单位向量），换模型无需重新校准。
    # 0 表示不过滤（保持旧行为）。
    #
    # 注：另一路 n-gram 检索通道已删除（阶段 2.6）。
    vector_similarity_floor: float = 0.35
    # ---- 清洗改写规则（B1，2026-10-21）----
    #
    # ⚠️ 这两条**打破**了清洗长期以来的"仅做减法、不改变原意"承诺
    # （见本文件上方与 `services/cleaning_service.py` 的模块说明）。
    # 它们由用户在 `使用时的想法.txt` 第 5 条明确要求，且已单独拍板。
    #
    # 为什么是配置项而不是写死：
    #   - `clean_simplify_formula` **默认关** —— 它把 `$6.34m \times 61.95m$`
    #     改写成 `6.34m*61.95m`，而清洗副本同时是"用户要编辑的 Markdown"
    #     与"公式可回退的 LaTeX 来源"。默认关 = 现有用户的产物逐字节不变。
    #   - `clean_normalize_spacing` **默认开** —— 它只压缩数字/字母前后的多余
    #     空格（`10  台` → `10 台`），不增删字符，风险最低。
    #
    # 两条都**只作用于普通文本行**：代码块、数学块（`$$`）、行内代码与行内公式
    # （`$…$`）内部一律不碰 —— 那条边界是既有清洗规则就守着的（见
    # `clean_rules` 的逐行状态机），新规则必须沿用同一套状态。
    clean_simplify_formula: bool = False
    clean_normalize_spacing: bool = True
    # 标题层级按编号重排（`## 1.2 小节` → `### 1.2 小节`）
    #
    # **默认开**：它只改 `#` 的数量、不动标题文字与行序，且判据是标题里
    # **客观存在**的编号（推不出层级的标题一律不动，见
    # `cleaning_service.infer_heading_level`）。用户点名的三件事里，
    # 这条是"输出结构"而不是"内容"。
    clean_normalize_heading_levels: bool = True
    # 文本分块大小（字符数）
    chunk_size: int = 500
    # 分块重叠大小（字符数）。
    #
    # ⚠️ **当前不生效**（阶段 2.1 接线后）。它原先只被
    # `cleaning_service.split_into_chunks` 读取，而该函数已被
    # `markdown_segmenter.segment_with_offsets` 取代 —— 统一后的分块器
    # 只有**块级**重叠（`overlap_blocks`），没有字符级重叠。
    #
    # 保留该配置项而不是删掉，是因为"检索 chunk 之间应该有重叠"这个判断
    # 仍然成立，只是实现方式待定。**在同一篇文档上重块级 vs 字符级重叠
    # 哪个更好，必须先有评测依据**（`scripts/eval_retrieval.py`，阶段 2.9），
    # 否则就是又一次凭直觉调参。在给出依据之前，保持"不重叠"这个可预期行为。
    # 详见 docs/overhaul-plan.md 附录 M.4。
    chunk_overlap: int = 50
    # 是否把 `chunks.heading_path` 拼进 chunk 的**可检索文本**（向量 + FTS 倒排）。
    #
    # ⚠️ 这是**数据开关**，不是调参项：打开后必须按顺序跑
    #   `scripts/index_chunks.py --no-carry-embeddings` → `scripts/embed_chunks.py`
    # 才会生效；不重跑就打开，库里仍是旧值 —— 开关看起来生效了，实际什么都没变。
    #
    # 打开的真实代价（2026-11-23 用 `index_chunks.py --dry-run --only-stale` 实测）：
    #   - 开关**关**：49 篇全部"指纹未变" ⇒ 计划写入 0 篇 / 0 个 chunk（默认状态零代价）；
    #   - 开关**开**：同样的 49 篇全部判脏 ⇒ 计划写入 49 篇 / 1461 个 chunk
    #     （`chunk_hash` 把开关状态编进了指纹，见 `chunk_service.chunk_hash`）；
    #   - 重嵌入 1464 条向量：实测 752s，且脚本自带 5.0GB 可用内存门槛；
    #   - 两步之间检索**只剩词法通道**（新行还没有向量）。
    #
    # ⚠️ `--no-carry-embeddings` **不是可选项**。默认的"向量保全"按**正文逐字节相等**
    # 把旧向量搬回新行（`scripts/index_chunks.py::_carry_embeddings`），而这个开关
    # 只改 `grams` 与嵌入文本、**不改 `content`** ⇒ 旧向量会被当成合格向量搬回来，
    # `has_embedding=1` 且模型没变 ⇒ `embed_chunks.py` 一条都不会重算，库里永久停在
    # "倒排含标题、向量不含"—— 正是这个开关要消除的分叉，而且**不会报错**。
    #
    # 所以"打开这个开关"等于"全库向量重算"，必须单独批准，不能顺手打开。
    #
    # 为什么 `chunk_hash` 只在这个开关**打开**时多参与一个标记（见
    # `services/chunk_service.chunk_hash`）：若把 `off` 也编进指纹，
    # 现有库里的 `content_hash` 会全部失效 ⇒ 下一次 `--only-stale` 重建全部
    # chunk、清空全部向量 —— 而这正是**保持默认关闭**时最不该发生的事。
    #
    # 默认**关** ⇒ 现有库产物与 `to_bigrams(content)` 的逐字节输出都不变。
    #
    # 为什么要准备这条路（2026-11 AI 审计 P0-4 的第二层损失）：`heading_path`
    # 既没进向量也没进倒排（嵌入只取 `Chunk.content`，`grams` 只由 `content`
    # 生成），于是问「设备概述」这类**章节名**时两条腿都搜不到 —— 章节标题
    # 不在任何 chunk 正文里。卡片路早就这么做（`embedding_tasks` 的
    # `build_text(title, content)`），chunk 路是对齐它，不是发明新口径。
    #
    # 口径唯一定义处：`services/chunk_service.build_chunk_embedding_text`
    # （FTS 侧与向量侧都必须调它，否则就是它自己 docstring 警告的"两路分叉"）。
    # 是否真的执行重索引由项目主人单独决定（审计 §6.2 A3 第 3 条：先测量再动）。
    chunk_embedding_include_heading: bool = False

    # ---- 就绪探针（/ready）的告警阈值（2026-11-23）----
    # `checks.chunks_missing_embedding` 的告警线：`has_embedding=0 OR embedding IS NULL`
    # 的行数超过它就报 `status="backlog"`（**只告警，不判 not-ready**）。
    #
    # 为什么默认 100：补嵌入是 beat **每 30 分钟一轮、单轮上限
    # `BACKFILL_ROUND_LIMIT=100` 条**（`tasks/celery_app.py:252-254`）；
    # 刚导入新笔记时这 100 条以内的缺口只是"一轮之内的正常滞后"。
    # 超过一轮产能才说明**补不上**（降级态下 worker 一条都不写），
    # 而那种状态下缺口会持续增长 —— 这正是本轮要让它可见的那件事。
    ready_missing_embedding_warn_threshold: int = 100

    # ---- 混合检索融合配置（阶段 2.6 遗留项，2026-09-11 实测定参）----
    #
    # 背景：原实现照搬 RRF 的默认 k=60 且等权，实测**比 BM25 单通道还差**
    # （严格 Recall@5：等权 k=60 = 57.37%，BM25 单通道 = 59.74%）。
    # 原因：k 越大名次差异被压得越平（k=60 时第 1 名 1/61 与第 5 名 1/65
    # 只差 4%），于是分数主要由"是否两路同时出现"决定 —— RRF 退化为
    # 奖励**共识**而非相关性；两路强弱悬殊时等于把强通道拉向弱通道。
    #
    # 取值来源：在 1058 条真实评测集 + 608 个 chunk 语料上扫参，
    # k=1 / w=0.65 得到严格 Recall@5 **60.87%**（相对原实现 +3.5 个百分点，
    # 且高于任一单通道）。这是一个**稳健区域**而非尖点：
    # k∈[1,10]、w∈[0.6,0.8] 的组合全部在 60% 以上。
    #
    # ⚠️ 这两个值**绑定两路当前的相对强弱**（BM25 59.74% > 向量 48.39%）。
    # 换嵌入模型、换语料或分块策略后**必须重扫**，否则会反过来压制
    # 变强的那一路。重扫方式见 docs/overhaul-plan.md 附录 Q。
    rag_rrf_k: int = 1
    rag_rrf_bm25_weight: float = 0.65
    #: 进上下文的检索片段条数（2026-11-15：5 → 8）
    #:
    #: 5 条时向量把泛化的「1 范围」开头块排前，含答案的具体段落被挤出候选
    #: （实测「水导轴承有几块」上下文里只有开头块）。提到 8 并配合下面的
    #: 词法保底名额，才能把「命中关键词的那一段」带进来。
    #: 上限受 `qa_context_max_chars` 约束，调大后回答成本会上升。
    rag_context_top_k: int = 8
    #: 融合结果里为**词法强命中**保底的名额（见 `rag_service._ensure_lexical_hits`）
    rag_lexical_quota: int = 2
    #: 走 Celery worker 编码问题的超时（秒）。原写死 10 ——
    #: worker 冷启动要加载嵌入模型（bge-m3 首次 ~20s），10 秒必然超时，
    #: 于是一次冷启动会让**整个问答退化成纯关键词检索**，而日志只有一行 warning。
    rag_encode_timeout_seconds: int = 90
    # 每路送入融合的候选数。融合取 top-5，但候选池要大于 5 ——
    # 池=5 时融合只能在那 10 条里排，答错就出局；池=20 给排序留出余地。
    # 实测：池=5 → 60.18%，池=20 → 60.87%（同参数下）。
    rag_candidate_pool: int = 20

    # ── 已移除：`chroma_dir`（阶段 2.4 收尾，2026-09-11）──
    #
    # 原先指向 Chroma 持久化目录（`data/chroma/`）。检索与去重都已不再使用
    # Chroma：向量存进 `chunks` 表（2.2′），词法检索改用 FTS5（2.5′），
    # 清洗去重改为直接消费已算好的 embeddings。
    #
    # 若外部 `.env` 里仍写着 `CHROMA_DIR=...`，它现在会被 Settings 忽略
    # （pydantic 默认忽略未知键）—— 不会报错，但也不再有任何作用。
    # 磁盘上的 `data/chroma/`（54MB）已是历史数据，可删除；
    # 删除前建议保留 `_backup/20260911-125750-pre-reembed` 那份副本。

    # ---- AI 理解管道配置 ----
    # LLM 最大重试次数
    llm_max_retries: int = 5
    # LLM 重试延迟（秒）
    llm_retry_delay: float = 1.0
    # LLM 每分钟最大请求数 (0 = 不限流)
    #
    # ⚠️ 这是**进程级总闸门**，也是阶段 4.4 之前**唯一**的闸门：
    # 它同时充当"总速率"和"单人速率"，于是一个用户占满桶时其他人只能排队。
    # 4.4 之后它仍是总量保护，单用户公平性由下面两项负责。
    llm_max_rpm: int = 10
    # 单个用户每分钟最大请求数（0 = 不限；阶段 4.4）
    #
    # 默认 **0（不限）** 是刻意的：本项目实际使用人数很少，且"默认收紧"
    # 会悄悄改变既有行为（把一个用户可用的速率砍半）而不给出任何提示。
    # 需要公平性时显式打开，建议值：总限额的一半左右（如 `LLM_USER_MAX_RPM=5`）。
    # 无用户上下文的调用（后台脚本、未接线的路径）共用一个 `__anonymous__` 桶，
    # 而不是"免检" —— 否则"没接上下文"就成了绕过限流的办法。
    llm_user_max_rpm: int = 0
    # 单个供应商（provider）每分钟最大请求数（0 = 不限；阶段 4.4）
    #
    # 与用户桶独立：一个桶按"谁在问"限，另一个按"问的是谁"限。
    # 主要用于多供应商/多密钥时避免单条链路被 429，默认同样不启用。
    llm_provider_max_rpm: int = 0
    # LLM HTTP 请求超时（秒）（共享客户端使用，见 docs/decisions.md#F-05）
    # 实测：reasoning 模型生成 8K 输出 token 约需 195s，120s 会在模型返回前就超时，
    # 比 JSON 截断更早触发失败，故提高默认值，见 docs/decisions.md#F-33
    llm_timeout_seconds: float = 600.0
    # LLM 结构化输出（JSON 场景）单次生成上限（token）。
    # 网关按 max_tokens 精确截断（finish_reason=length 实测验证），该值需明显大于
    # 实际 JSON 体量（实测多数截断发生在 8192，故默认 16384；截断重试时按 2 倍逐级放大）。
    # 不建议设到 200000：超出模型硬上限的部分无效，且会放大超时/成本风险，见 docs/decisions.md#F-33。
    llm_json_max_tokens: int = 16384
    # 截断重试时单次 max_tokens 的放大上限（防止极端值拖死请求）
    llm_json_max_tokens_ceiling: int = 32768

    #: 出题时**一次 LLM 调用最多带几张卡**（2026-11-23，K2 实测之后加的闸门）
    #:
    #: ## 为什么需要这个上限（不是"再调一次超时"）
    #:
    #: K2 的逐环实验（`_agenttmp/ai-audit/k2-full-rerun/REPORT.md` §7.1）：
    #:
    #: | 实验 | 结果 |
    #: |---|---|
    #: | 应用真实发出的 30 卡请求体（`max_tokens=16384`） | **900s ReadTimeout** |
    #: | 同 body 只调小 `max_tokens` | 64→4.5s / 1024→13.5s / 4096→48.6s，**三次 `content` 都是 0**、`finish=length` |
    #: | 同 system prompt（题单 `15 道题` 一个字没动），**卡片 30 → 3** | **200 / 58.1s / content 1930 字符 / JSON 合法** |
    #:
    #: ⇒ 模型把整个 `max_tokens` 预算烧在 `reasoning_content` 上，一个字都不吐；
    #: 而"一次 3 张卡"是**唯一被实测过的可跑通点**（注意第三行：变的是卡片数，
    #: 不是题数）。所以默认取 3，不是拍脑袋：4/5 是这次实验没覆盖的区间。
    #:
    #: ## 它改的是"一次调用"而不是"一批"
    #:
    #: 批次（`QUIZ_BATCH_SIZE=30`）的语义不变 —— 题单、卡槽、逐档配额、`shortfall`
    #: 记账全都仍按**整批**算（`plan`/`actual` 也仍是整批口径），只是把一次调用
    #: 拆成多次子调用（见 `tasks/understand_tasks._plan_chunked_calls`）。
    #:
    #: 1 = 逐卡调用（最不容易超时，调用次数最多）；≥ 批次大小 = 退回改造前行为。
    llm_quiz_max_cards_per_call: int = 3

    # ---- ASR 语音转写配置 ----
    # ASR 模型路径（空则使用默认 modelscope 缓存路径）
    asr_model_path: str = ""
    # ASR 转写语言（空字符串为自动检测，"Chinese" 强制中文）
    asr_language: str = "Chinese"
    # ASR 是否启用标点恢复
    asr_enable_punctuation: bool = True
    # ASR 是否启用标题生成
    asr_enable_title_generation: bool = True
    # ASR 缓存目录（空则使用默认 ~/.cache/asr_converter）
    asr_cache_dir: str = ""
    # Silero VAD 模型本地目录（空则使用 data/models/silero-vad/）
    vad_model_dir: str = ""

    # ---- SMTP 邮件配置（可选，配置后用于复习提醒邮件） ----
    # SMTP 服务器地址（如 smtp.qq.com、smtp.gmail.com），留空则禁用邮件提醒
    smtp_host: str = ""
    # SMTP 服务器端口（587 为 STARTTLS 常用端口，465 为 SSL 常用端口）
    smtp_port: int = 587
    # SMTP 登录用户名（通常为邮箱地址）
    smtp_user: str = ""
    # SMTP 登录密码（部分邮箱需使用授权码而非登录密码）
    smtp_password: str = ""
    # 发件人邮箱地址（留空时使用 smtp_user）
    smtp_from: str = ""
    # 是否启用 STARTTLS 加密传输
    smtp_use_tls: bool = True

    # ---- LLM 成本记账（阶段 4.2 / 2026-11 A4 修订）----
    #
    # ## 价格从哪来（三层，判定顺序写死在 `resolve_llm_price`）
    #
    # 1. **显式配置**（下面四行；`input` 与 `output` **都 > 0** 才算配了）：
    #    覆盖默认价表。`cache_hit` 是**可选**的第三档（0 = 没配 ⇒ 命中部分按
    #    未命中价计 = 上界 + WARNING）。显式配置**没有**峰谷分时（理由见
    #    `resolve_llm_price`）；
    # 2. **默认价表**（`LLM_DEFAULT_PRICE_TABLE`，按 `(provider, model)` 精确命中）：
    #    每一条都带**来源 URL 与取证日期**，并且是 `2026-11-22` 那天的公开牌价。
    #    ⚠️ 价格会变。它是"可复核的默认值"，不是"永远正确的真值"。
    # 3. 都不成立 ⇒ **价格未知** ⇒ `llm_calls.cost` 记 **NULL**（不是 0）。
    #
    # 为什么保留第 1 层而不是"一律用价表"：自建网关/折扣价/代金券都会让
    # 实际单价与本表不同，显式配置必须能盖掉它，否则报表里会出现一个
    # "看起来精确"的错数字。
    #
    # ⚠️ 币种：DeepSeek 官方牌价是 **USD**、GLM 是 **CNY**。
    # 用默认价表时 `llm_calls.currency` 取**表里的**币种（`llm_price_currency`
    # 只在显式配置时生效）。因此 `llm_daily_cost_quota` 的单位随供应商而变 ——
    # 跨币种求和没有意义，这一点写在 `LLM_DEFAULT_PRICE_TABLE` 的说明里。
    #
    # 单位：**每 100 万 token 的价格**（与供应商报价单的口径一致，
    # 避免"每 1K"这种容易点错三位小数的小单位）。
    llm_price_input_per_1m: float = 0.0
    llm_price_output_per_1m: float = 0.0
    llm_price_currency: str = "CNY"

    #: 显式配置里的**命中缓存输入价**（每 100 万 token，2026-11-23 批准；任务 B）
    #:
    #: ## 为什么默认是 0 而不是"等于上一条"
    #:
    #: 0 = **没配**。此时命中部分按 `llm_price_input_per_1m` 计 ⇒ 金额是**上界**，
    #: 并打一次 WARNING（`_CACHE_HIT_UNPRICED_WARNED`，同一 (provider, model) 一次）。
    #:
    #: 若默认成"等于未命中价"，就分不清两种截然不同的状态：
    #:
    #: | 状态 | 该有的行为 |
    #: |---|---|
    #: | **没配**命中价（0） | 按未命中价计 + **WARNING 说这是上界** |
    #: | **配成一样**（>0 且等于未命中价） | 按用户给的价算，**不发**警告（他知道自己在做什么） |
    #:
    #: 两者金额相同，只有告警不同 —— 而告警正是"账本偏高"的唯一提示。
    #: 把默认值填成"等于未命中价"等于把这条警示静音掉。
    #:
    #: ## 为什么这里**不**再配一套谷时价
    #:
    #: 判断：**不加** `LLM_PRICE_*_OFFPEAK_*`。峰谷是**供应商的计费规则**
    #: （不是部署者的选择），而显式配置的用途是"用自己的一口价盖掉牌价"——
    #: 自建网关的折扣通常是整体乘一个系数，峰时与谷时同比例，所以"一个价 +
    #: 与时刻无关"就是正确的表达。完整理由与"什么情况下才该加"见
    #: `resolve_llm_price` 的 docstring。
    llm_price_cache_hit_per_1m: float = 0.0

    # LLM 调用记账的保留期（天）。0 表示永不清理。
    #
    # 每次调用一行，量级与调用次数同阶（不是与笔记数同阶），
    # 单用户一年通常也就几万行 —— 保留期主要是防止长期运行后无限增长。
    llm_call_retention_days: int = 365

    # ---- AI 问答历史与多轮（2026-11-13，见 docs/qa-history-plan.md）----
    #
    # ## 为什么问答要单独一组配置
    #
    # 多轮上下文是**成本与质量的双刃剑**：多带几轮，指代消解更准，但每轮都会把历史
    # 重新发给模型（prompt token 线性增长）；少带几轮，省钱但"那它的寿命呢"接不上。
    # 三个值都做成可调，且**落库时记录实际带了几轮**（`qa_turns.context_turns`），
    # 这样调参有依据，而不是拍脑袋。
    #
    # 关闭开关的行为（两个都独立可回滚）：
    # - `qa_history_enabled=False` ⇒ 不写库、不显示历史入口（已有历史仍可读）
    # - `qa_multiturn_enabled=False` ⇒ 退回单问单答（历史照存）
    qa_history_enabled: bool = True
    qa_multiturn_enabled: bool = True

    #: 追问时最多带几轮历史。6 轮 ≈ 12 条消息：够消解指代，不至于把上下文撑爆
    qa_context_max_turns: int = 6

    #: 单条历史答案只带前多少字。长答案（尤其带表格的）会把预算吃光，
    #: 而指代通常只需要开头几句
    qa_context_answer_chars: int = 400

    #: 历史消息的**总字符上限**（与检索片段共用预算时的兜底），超出从最旧开始丢
    qa_context_max_chars: int = 4000

    #: 问答历史的保留期（天）。0 表示永不清理。
    #:
    #: 与 `llm_call_retention_days` 同一思路：每次问答一轮，量级与使用频次同阶。
    #: 软删 30 天后硬删（见 `maintenance_tasks.cleanup_qa_history`）。
    qa_history_retention_days: int = 90

    # ---- LLM 配额（阶段 4.3）----
    #
    # **默认 0 = 不限**。理由：一个默认打开的额度上限会在用户毫无预期时
    # 中断他正在做的事（导入一篇长文档、批量重跑理解），而"被自己的工具
    # 拦住"是最难排查的一类故障。要先能算账，才谈得上有意地设限。
    #
    # 两项都是**按用户、按业务日**（北京时间自然日，与日界一致）计算：
    # 每个用户各自有一份额度，而不是全站共享。
    #
    # ⚠️ `llm_daily_cost_quota` 需要能算出金额才真正生效。A4 之后这件事
    # 由「显式单价 或 默认价表命中」保证（见 `resolve_llm_price`）；
    # 两者都不成立时（例如换了模型却没补价表），这个上限**无法执行**，
    # 系统会打一次 WARNING 并只按 token 配额拦截 —— 而不是假装它在生效。
    llm_daily_token_quota: int = 0
    llm_daily_cost_quota: float = 0.0

    # ---- 卡片入库门（阶段 4.8 / 4.9）----
    #
    # 判据与设计理由见 `services/card_intake_service.py` 的模块说明。
    #
    # ⚠️ 真库实测（2026-09-11）：这些阈值目前**不会拦下任何存量卡片**
    # （1183 张里只有 4 张正文 < 10 字、2 张缺 source_text，且跨天重跑
    # 理解的笔记数为 0）。它们是**预防性**的 —— 价值在于
    # "谁都可以按那个按钮，而按下去不会把卡片翻一倍、不会灌进脏卡片"。
    #
    # 正文最少字数（规范化后）
    card_min_content_chars: int = 10
    # 标题最少字数
    card_min_title_chars: int = 2
    # 是否要求有原文出处。关闭后"无 source_text 的卡片"也会入库 ——
    # 代价是引用回跳（阶段 2.7 / 3.13）在那些卡上不可用。
    card_require_source_text: bool = True
    # 单次理解最多新建多少张卡（0 = 不限）。
    # 只约束**新建**：复用已有卡片不计入，所以重跑理解不会被它挡住。
    card_max_new_per_run: int = 500

    # ---- LLM 响应缓存（阶段 4.7）----
    #
    # 命中判定是**逐字节相同**的输入（模型 + 端点 + messages + 采样参数），
    # 因此正确性不依赖"相似度"，只依赖调用方是否稳定地构造相同输入。
    # 理解管道满足这一点（提示词模板 + 资料原文，两次重跑逐字节相同）。
    #
    # ## 为什么默认**开**
    #
    # 与语义判分（3.5）、配额（4.3）不同：那两项默认关，是因为它们会改变
    # 用户看到的行为、且出错时难以察觉。缓存不改变"同一输入得到什么"——
    # 它只是把已经付过费的那份答案再取出来一次。
    # 而"重跑理解要再付一次全款"是实打实的浪费，默认关等于这个功能白做。
    #
    # ## 残余风险（无法消除，只能缓解）
    #
    # key 里有模型名，但**供应商可以在同一模型名后换权重**，那时缓存会继续
    # 返回旧模型的输出，而日志上看不出异常。`llm_cache_ttl_days` 是唯一兜底。
    llm_cache_enabled: bool = True
    # 缓存有效期（天）；0 = 不过期（不推荐，理由见上）
    llm_cache_ttl_days: int = 30

    # ---- 复习配置 ----
    # 每日最大答题数（前后端单一来源，经 /review/stats 下发给前端，见 docs/decisions.md#F-12）
    daily_review_limit: int = 10

    # 调度算法（阶段 3.6）。'fsrs' = FSRS-5（默认）；'sm2' = 旧算法（回退开关）
    #
    # 为什么保留 sm2：换调度算法会改变**每个用户**的复习节奏，而节奏错了
    # 用户要过几天才察觉（卡片迟迟不再出现 / 间隔突然暴涨）。留一个配置项
    # 就能在不回滚版本的前提下退回已验证多年的旧行为。
    # 取其他值时按 fsrs 处理并打 WARNING，不静默。
    review_scheduler: str = "fsrs"

    # FSRS 的目标保持率：希望"复习时还能想起来"的概率。
    #
    # 0.9 与 Anki 默认一致，同时也是 FSRS 里 S 的定义点（R(S,S)=0.9），
    # 因此这个值下解出的间隔恰好等于 S —— 便于人工核对实现有没有写错。
    # 调高 → 复习更频繁、记得更牢；调低 → 复习量下降、遗忘变多。
    # 这是**产品权衡**，不是算法常数，所以做成配置。
    fsrs_request_retention: float = 0.9

    # 间隔上限（天）。10 年。
    #
    # FSRS 的 S 会随成功复习持续增长（答对一张已很牢的卡，S 还能再翻几倍），
    # 而 Anki 的默认上限是 36500 天。这里取 10 年：远超任何真实使用周期，
    # 只作为数值护栏，避免写出"22 年后复习这张卡"这种对用户无意义的排期。
    fsrs_max_interval_days: int = 3650

    # 间隔抖动比例（阶段 3.7）。0 表示关闭。
    #
    # 同一次导入的卡片初始状态完全相同，因此此后永远在同一天到期 ——
    # 一篇笔记 20 张卡就会让用户反复经历"0 张"与"20 张"。抖动把同批卡片
    # 摊开到几天里，而**不改变任何一张卡的平均间隔**。
    #
    # 抖动幅度 = max(1, round(间隔 * 本值))，且间隔 < 3 天时不抖
    # （1 天粒度下的最小抖动是 ±1 天 = ±33%，那不是摊负载而是改写节奏）。
    # 详见 fsrs_service.FUZZ_RATIO 的说明。
    review_fuzz_ratio: float = 0.05

    # 到期时刻锚定的整点（业务时区 Asia/Shanghai，0-23；**负值 = 关闭对齐**）
    #
    # ## 为什么需要它
    #
    # 改造前 `next_review_at = now + interval` 天，到期时刻等于"上次复习的
    # 钟点"：今晚 23:40 复习的卡，下次就在 23:40 到期。更要命的是漏一天 ——
    # 用户习惯早上 08:00 复习而卡片 09:00 到期，今天看不到、明天才出现，
    # 间隔凭空多一天。
    #
    # 锚到凌晨 4 点（与 Anki 的 rollover hour 同源）之后，"今天该不该复习"
    # 与用户的日历一致：无论几点开始学习，当天到期的卡都已到期。
    #
    # 留负值开关是因为它改变"今天"的判断边界，万一与作息冲突要能一键退回。
    review_due_hour: int = 4

    # ---- 备份配置 ----
    # 定时备份（Celery Beat 每日 03:30）的快照保留份数；0 表示不清理。
    # 默认 14 份 ≈ 两周，足够覆盖"改坏了过几天才发现"的情况。
    backup_keep: int = 14
    #: 对象存储快照保留份数。比数据库快照少得多是**有意的**：
    #: 每份含全部上传文件（当前约 82 MB），而"误删文件"通常几天内就会被发现，
    #: 保留 3 份足够覆盖，同时把 `_backup/` 的占用压在 ~250 MB 量级。
    storage_backup_keep: int = 3

    # ---- 复习提醒配置 ----
    # ⚠️ 死旋钮（2026-11 审计 01-m1，settings-plan §1.3 自认）：以下三项全仓无读取者。
    # Beat 已改为整点 crontab 调度（celery_app.py），免打扰由 reminder_tasks 的
    # 每用户 email_hour + should_send_now 实现。字段保留只为兼容旧 .env 写法，
    # **改它们不会发生任何事**——勿写进新文档或示例。
    reminder_poll_interval_seconds: int = 600
    reminder_quiet_hours_start: int = 22
    reminder_quiet_hours_end: int = 8
    # 是否启用邮件复习提醒
    email_reminder_enabled: bool = False
    # 每日邮件提醒发送时间（24 小时制，9 表示每天 09:00 发送）
    email_reminder_hour: int = 9

    # ---- 日志配置 ----
    log_level: str = "INFO"
    log_dir: str = ""
    log_max_bytes: int = 10 * 1024 * 1024  # 10MB
    log_backup_count: int = 30

    # 三份日志各自的轮转份数（2026-11-08 分层）
    #
    # 改造前三份共用 `log_max_bytes × log_backup_count = 10MB × 30`，
    # 合计上限 **900MB**；而三份的增长速度差了一个数量级：
    #   - `engramnote.log`（人读主日志）：2 个月 10MB / 7 万行 → 7 份够回溯一周
    #   - `errors.log`（仅 ERROR+，95% 是堆栈）：2 个月不到 1MB → 10 份
    #   - `engramnote.json.log`（机器排障主通道）：最先轮转 → 30 份
    # 分层后合计上限约 **470MB**，而真正需要长期留的 JSON 反而更多。
    #
    # 取值规则（见 `_resolve_log_backup_counts`）：显式给了这三个键就用它们；
    # 没给但显式设了 `LOG_BACKUP_COUNT`（老配置）→ 三份都回落到它；
    # 都没给 → 用下面的默认值。
    log_text_backup_count: int | None = None
    log_json_backup_count: int | None = None
    log_error_backup_count: int | None = None

    # ---- 应用基本配置 ----
    app_name: str = "EngramNote"
    # 应用对外访问基础 URL（如渲染邮件提醒中的跳转链接），按实际部署域名配置
    app_base_url: str = "http://localhost:5173"
    # CORS 允许来源（逗号分隔），默认本地前端开发服务器端口；生产环境改为实际前端域名
    cors_origins: str = "http://localhost:5173,http://localhost:3000"
    # CORS 是否允许携带凭据（Cookie / Authorization 的浏览器侧凭据）——默认 **False**
    #
    # ## 为什么默认关（2026-09-23 从硬编码 True 改成可配置）
    #
    # 本项目的认证走 **Authorization 头**（访问令牌）与请求体（刷新令牌），
    # **不使用 Cookie**。而 `allow_credentials=True` 的作用是让浏览器
    # 在跨域时携带凭据 —— 在不需要它的前提下一律开着，收益为零，
    # 风险却是实打实的：它禁止 `allow_origins=["*"]`，一旦有人为了图快
    # 把 CORS_ORIGINS 放宽，凭据策略就跟着一起松。
    #
    # ⚠️ 若将来改成 Cookie 会话，必须同时把它设为 true —— 那时
    # 这条注释要一起更新，否则下一个人会以为"关着是有意的"。
    cors_allow_credentials: bool = False
    # 可信反向代理的 IP 列表（逗号分隔），用于取**真实客户端 IP**
    #
    # ## 为什么需要它
    #
    # 限流在未认证路径（登录 10/min、注册 5/min）上按客户端 IP 计数，
    # 取的是 `request.client.host` —— 而在反代/Nginx/容器后面，
    # 那**永远是反代自己的 IP**，于是全站共用同一个桶：
    # 一个脚本就能让所有人无法登录，爆破防护也失去区分度。
    #
    # ## 为什么默认**空**（宁可保守）
    #
    # `X-Forwarded-For` 是客户端可伪造的头。只有在"直连对端确实是本机反代"
    # 时，取它才安全 —— 因此默认谁都不信（行为与改造前一致），
    # 由部署者显式列出自己的反代地址（如 `127.0.0.1,172.18.0.1`）。
    # 取值规则见 `middleware/rate_limit.py::_effective_client_ip`：
    # 只信**最右侧**那一跳（最靠近我们的那个由可信代理写入的地址）。
    trusted_proxies: str = ""
    # ---- 环境与开关（阶段 4.10：把 debug 拆成三个互不相干的开关）----
    #
    # 改造前只有一个 `debug`，它同时决定四件事：SQL echo、FastAPI 的 debug
    # 响应（traceback 回吐）、JWT 密钥策略、以及 LLM 供应商。
    # 后果是**想单独做其中一件就必须接受其余三件**：要在生产用 DeepSeek
    # 就得同时失去开发期的 SQL 日志；要 SQL 日志就得连带把 traceback 暴露出去。
    # 这正是 §2.5 E-5 那个"bcrypt 哈希与全部卡片正文进日志"缺陷的另一面。
    #
    # 现在拆成三个独立开关，各自只回答一个问题：
    app_env: str = "prod"
    """`dev` / `prod`：只决定"是不是开发环境"（JWT 零配置启动、traceback 是否回吐）"""

    log_sql: bool = False
    """是否把 SQLAlchemy 的 SQL 语句打进日志

    ⚠️ 默认 **False**，且**不再跟随 `app_env`**：这些日志包含 bcrypt 哈希与
    知识卡片/题目的正文。开发时想要就显式打开（`LOG_SQL=true`），
    让它是一个有意识的动作，而不是"顺手开了 dev"的副作用。
    """

    llm_provider: str = "auto"
    """LLM 供应商：`auto` / `deepseek` / `glm`

    `auto`（默认）：开发环境用 GLM（免费）、否则用 DeepSeek —— 与改造前一致。
    显式指定后**与环境解耦**：在 dev 里用 DeepSeek、在 prod 里用 GLM 都合法。
    """

    debug: bool = False
    """⚠️ **遗留开关**（阶段 4.10 起等价于 `app_env="dev"`）

    保留它是为了让既有 `.env`（写着 `DEBUG=true`）继续可用：
    它现在只影响 `app_env`，**不再**打开 SQL 日志、也不再决定 LLM 供应商。

    这是有意的行为变化：以前 `DEBUG=true` 会把含 bcrypt 哈希的 SQL 明文
    写进 `data/logs/*.log`，而"只是想本地跑起来"的人不会预期这件事。
    需要 SQL 日志请显式设置 `LOG_SQL=true`。

    新部署请直接用 `APP_ENV` / `LOG_SQL` / `LLM_PROVIDER`。
    """

    @property
    def is_dev(self) -> bool:
        """是否开发环境（`debug` 遗留开关会被折叠进来）"""
        return self.app_env == "dev" or self.debug

    # pydantic-settings 配置：从 .env 文件加载，忽略多余字段
    # 使用绝对路径确保 Celery worker 等子进程也能正确找到 .env 文件
    model_config = {
        "env_file": str(PROJECT_ROOT / ".env"),
        # "env_file": ".env",
        "env_file_encoding": "utf-8",
        "extra": "ignore",
    }

    @model_validator(mode="after")
    def _resolve_log_backup_counts(self) -> "Settings":
        """把三份日志的轮转份数解析成具体数字（2026-11-08 分层）

        规则：
        - 显式给了 `LOG_TEXT_BACKUP_COUNT` / `LOG_JSON_BACKUP_COUNT` /
          `LOG_ERROR_BACKUP_COUNT` → 用给的值；
        - 没给，但**显式**设了老的 `LOG_BACKUP_COUNT` → 三份都回落到它
          （老 `.env` 的意图是"所有日志都留这么多份"，不能静默改成 7/30/10）；
        - 都没给 → 分层默认值 7 / 30 / 10。

        用 `object.__setattr__` 而不是普通赋值：这里只是把 `None` 解析成数字，
        不希望把这些键写进 `model_fields_set`（那会让"用户显式设过"变成"永远设过"）。
        """
        legacy_explicit = "log_backup_count" in self.model_fields_set
        defaults = (
            ("log_text_backup_count", 7),
            ("log_json_backup_count", 30),
            ("log_error_backup_count", 10),
        )
        for name, default in defaults:
            if getattr(self, name) is None:
                value = self.log_backup_count if legacy_explicit else default
                object.__setattr__(self, name, value)
        return self

    @model_validator(mode="after")
    def _validate_env_switches(self) -> "Settings":
        """校验三个新开关的取值，并把遗留 `debug` 折叠进 `app_env`

        为什么把 `debug` 折叠进来而不是直接忽略：既有 `.env` 里写着
        `DEBUG=true` 的人，升级后仍应拿到"开发环境"的行为（JWT 可零配置、
        traceback 可见），否则他们会遇到"本地起不来"这种与本次改动无关的故障。
        """
        if self.app_env not in ("dev", "prod"):
            raise ValueError(f"APP_ENV 只能是 dev 或 prod，收到 {self.app_env!r}")
        if self.llm_provider not in ("auto", "deepseek", "glm"):
            raise ValueError(f"LLM_PROVIDER 只能是 auto / deepseek / glm，收到 {self.llm_provider!r}")
        if self.debug and self.app_env == "prod":
            self.app_env = "dev"
        return self

    @model_validator(mode="after")
    def _clamp_quiz_cards_per_call(self) -> "Settings":
        """把 `llm_quiz_max_cards_per_call` 钳进 `[1, QUIZ_BATCH_SIZE]`（**不抛错**）

        为什么钳位而不是拒绝启动：它是个调参旋钮（见字段说明），
        写错一个数字（0、负数、200）不应该让整个后端起不来 ——
        但也不能静默按原值用：0 会让"每块 0 张卡"这种不可执行的值进入
        分块算法。所以收敛到最近的合法值并 WARNING，日志里能看见它被改过。
        """
        value = int(self.llm_quiz_max_cards_per_call)
        clamped = max(1, min(value, QUIZ_BATCH_SIZE))
        if clamped != value:
            logger.warning(
                "LLM_QUIZ_MAX_CARDS_PER_CALL=%s 超出合法范围 [1, %d]，已按 %d 使用",
                value,
                QUIZ_BATCH_SIZE,
                clamped,
            )
            object.__setattr__(self, "llm_quiz_max_cards_per_call", clamped)
        return self

    @model_validator(mode="after")
    def _validate_production_secrets(self) -> "Settings":
        """
        生产/开发模式 JWT 密钥策略

        生产环境（`is_dev` 为假）必须显式配置 JWT 签名密钥，
        防止使用可预测/空密钥导致 Token 可被伪造。
        开发模式允许空密钥零配置启动，但空密钥不再用于签发：
        此时自动生成随机密钥并持久化到 data/.jwt-secret，重启后复用。

        ## 为什么还要拦"非空但已公开"的值（2026-09-23 补）

        只判"是否为空"漏掉了一类真实风险：**值来自公开文档**。
        本仓库的历史教程（`docs/archive/新手教学.md:3454`）曾经示范
        `JWT_SECRET_KEY=engramnote-dev-secret-change-in-production`，
        照着填的人拿到的就是一个全世界都知道的签名密钥 ——
        HS256 + 24h 无状态访问令牌（登出不可撤销）意味着任何人都能为
        任意 user_id 伪造有效令牌。

        这类值与"空值"同样不可接受，因此一并拦下：prod 拒绝启动，
        dev 视为未配置（自动生成随机密钥并持久化）。
        """
        secret = (self.jwt_secret_key or "").strip()
        is_known_placeholder = secret.lower() in KNOWN_INSECURE_JWT_SECRETS

        if not self.is_dev and (not secret or is_known_placeholder):
            reason = (
                "配置的是**已公开的占位值**（历史文档里的示范密钥，任何人都知道）" if is_known_placeholder else "未配置"
            )
            raise ValueError(
                f"生产环境必须配置 JWT_SECRET_KEY，当前{reason}。"
                '生成方法：python -c "import secrets; print(secrets.token_hex(32))"'
            )

        if is_known_placeholder:
            logger.warning("JWT_SECRET_KEY 是历史文档里的公开占位值，开发模式下将改用随机密钥")
            self.jwt_secret_key = ""

        if self.is_dev and not self.jwt_secret_key:
            self.jwt_secret_key = self._load_or_generate_jwt_secret()
        return self

    @field_validator("jwt_algorithm")
    @classmethod
    def _validate_jwt_algorithm(cls, value: str) -> str:
        """JWT 算法必须是白名单内的值（见 `ALLOWED_JWT_ALGORITHMS` 的说明）

        为什么在**配置层**拦而不是在 decode 处拦：`jwt_algorithm` 同时决定
        签发与验证两侧的算法，任何一侧放宽都等于把鉴权交给一个环境变量。
        误配 `none` 的后果是**无签名令牌被接受** —— 这不是"配置写错了会报错"，
        而是"配置写错了静默失去鉴权"，因此必须拒绝启动。
        """
        normalized = (value or "").strip().upper()
        if normalized not in ALLOWED_JWT_ALGORITHMS:
            raise ValueError(
                f"JWT_ALGORITHM 只允许 {'/'.join(sorted(ALLOWED_JWT_ALGORITHMS))}，"
                f"当前为 '{value}'。"
                "⚠️ 尤其是 'none'：它会让 alg=none 的无签名令牌被接受，等于关闭鉴权。"
            )
        return normalized

    def _load_or_generate_jwt_secret(self) -> str:
        """
        开发模式加载或生成 JWT 密钥

        优先读取 data/.jwt-secret 中已持久化的密钥（重启后复用）；
        文件不存在或内容为空时生成 secrets.token_hex(32) 并写入该文件。

        Returns:
            str: JWT 签名密钥
        """
        if JWT_SECRET_FILE.exists():
            existing = JWT_SECRET_FILE.read_text(encoding="utf-8").strip()
            if existing:
                return existing
        secret = secrets.token_hex(32)
        JWT_SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
        JWT_SECRET_FILE.write_text(secret, encoding="utf-8")
        logger.warning(
            "开发模式未配置 JWT_SECRET_KEY，已自动生成随机密钥并持久化到 %s",
            JWT_SECRET_FILE,
        )
        return secret

    def get_cors_origins(self) -> list[str]:
        """
        解析 CORS 允许来源列表

        配置项 cors_origins 为逗号分隔字符串，此处拆分为列表供 CORSMiddleware 使用。

        Returns:
            list[str]: 允许的跨域来源列表
        """
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    def get_database_url(self) -> str:
        """
        获取数据库连接 URL

        如果显式配置了 database_url（如 PostgreSQL 连接串），则直接返回；
        否则默认使用 SQLite，数据库文件路径为 data/db/engramnote.db。
        会自动创建数据库目录。

        Returns:
            str: 数据库连接 URL，格式如 "sqlite+aiosqlite:///path/to/db" 或 "postgresql+asyncpg://..."
        """
        if self.database_url:
            return self.database_url
        # 默认使用 SQLite，自动创建数据库目录
        db_path = DB_DIR / "engramnote.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        return f"sqlite+aiosqlite:///{db_path}"

    def get_llm_config(self) -> dict:
        """
        获取当前应使用的 LLM 配置（阶段 4.10：供应商与运行环境解耦）

        取值由 `llm_provider` 单独决定：

        - `deepseek` / `glm`：显式指定，与环境无关（dev 里也能用 DeepSeek）；
        - `auto`（默认）：保持改造前的行为 —— 开发环境用 GLM（免费，适合调试），
          否则用 DeepSeek v4-flash（生产更稳定）。

        Returns:
            dict: {"api_key": str, "model": str, "base_url": str, "provider": str}
        """
        provider = (self.llm_provider or "auto").lower()
        if provider == "auto":
            provider = "glm" if self.is_dev else "deepseek"

        if provider == "glm":
            return {
                "api_key": self.glm_api_key,
                "model": self.glm_model,
                "base_url": self.glm_base_url,
                "provider": "glm",
            }
        return {
            "api_key": self.deepseek_api_key,
            "model": self.deepseek_model,
            "base_url": self.deepseek_base_url,
            "provider": "deepseek",
        }

    def get_storage_dir(self) -> Path:
        """
        获取本地存储目录路径

        如果显式配置了 storage_dir，则使用配置值；
        否则默认使用 data/storage 目录。

        Returns:
            Path: 本地存储目录的 Path 对象
        """
        if self.storage_dir:
            return Path(self.storage_dir)
        return STORAGE_DIR

    def get_vault_dir(self) -> Path:
        """
        获取 Vault 根目录路径（项目隔离 + 状态旁载结构的根）

        优先级：vault_dir > storage_dir（旧配置兼容）> 旧默认存储 data/storage。

        注意：空配置时回落 STORAGE_DIR（data/storage）而非 data/vault，
        以兼容存量数据——历史笔记文件均位于 data/storage/markdown/、
        data/storage/original-files/ 等 bucket 子目录下，若默认指向空的
        data/vault 会导致所有旧笔记内容读取不到（前端显示空白）。

        Returns:
            Path: Vault 根目录的 Path 对象
        """
        if self.vault_dir:
            return Path(self.vault_dir)
        if self.storage_dir:
            return Path(self.storage_dir)
        return STORAGE_DIR

    def get_log_dir(self) -> Path:
        """
        获取日志目录路径

        如果显式配置了 log_dir，则使用配置值；
        否则默认使用 data/logs 目录。

        Returns:
            Path: 日志目录的 Path 对象
        """
        if self.log_dir:
            return Path(self.log_dir)
        return DATA_DIR / "logs"

    def get_celery_broker_dir(self) -> Path:
        """
        获取文件系统 broker 的消息目录

        **这是 broker 目录的唯一权威来源**。此前有两处各算各的：
          - 本文件的 get_celery_broker_url() 用 DATA_DIR / "celery" / "broker"
          - app/tasks/celery_app.py 用 get_storage_dir().parent / "celery" / "broker"

        两者只在 storage_dir 未配置时才碰巧相等。一旦配置了 storage_dir
        或 vault_dir（部署时的常规做法），celery_app 那一路会指向
        **用户主目录**（storage 的父目录），结果是 kombu 往主目录写消息、
        而 Celery 读 DATA_DIR —— 任务被投递到无人监听的目录。

        Returns:
            Path: broker 目录（调用方负责创建）
        """
        return DATA_DIR / "celery" / "broker"

    def get_celery_result_dir(self) -> Path:
        """
        获取文件系统结果后端目录（Get_celery_result_backend 的路径来源）

        Returns:
            Path: 结果目录（调用方负责创建）
        """
        return DATA_DIR / "celery" / "results"

    def get_celery_broker_url(self) -> str:
        """
        获取 Celery broker URL

        当 celery_backend 为 "redis" 且配置了 celery_broker_url 时，使用 Redis；
        否则默认使用文件系统 broker（零依赖模式），broker 数据存储在 data/celery/broker/ 目录。

        Returns:
            str: Celery broker URL，格式如 "redis://localhost:6379/0" 或 "filesystem://"
        """
        if self.celery_backend == "redis" and self.celery_broker_url:
            return self.celery_broker_url
        # 默认使用文件系统 broker，自动创建目录
        broker_dir = self.get_celery_broker_dir()
        broker_dir.mkdir(parents=True, exist_ok=True)
        return "filesystem://"

    def get_celery_result_backend(self) -> str:
        """
        获取 Celery 结果后端 URL

        当 celery_backend 为 "redis" 且配置了 celery_result_backend 时，使用 Redis；
        否则默认使用文件系统存储结果，结果存储在 data/celery/results/ 目录。

        Returns:
            str: Celery 结果后端 URL，格式如 "redis://localhost:6379/1" 或 "file:///path/to/results"
        """
        if self.celery_backend == "redis" and self.celery_result_backend:
            return self.celery_result_backend
        result_dir = self.get_celery_result_dir()
        result_dir.mkdir(parents=True, exist_ok=True)
        # Windows 路径需要转为 POSIX 格式（正斜杠），并使用 file:/// 三斜杠前缀
        # 否则 kombu 的 URL 解析器会把反斜杠路径误解析为端口号
        return f"file:///{result_dir.as_posix()}"


@lru_cache
def get_settings() -> Settings:
    """
    获取全局配置单例

    使用 lru_cache 装饰器确保 Settings 只实例化一次，
    后续调用直接返回缓存实例，避免重复解析 .env 文件。

    Returns:
        Settings: 全局配置实例
    """
    return Settings()


if __name__ == "__main__":
    get_settings()
