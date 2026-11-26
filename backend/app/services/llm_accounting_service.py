"""
LLM 调用记账服务（overhaul-plan 阶段 4.2）

## 这一层解决什么

`llm_service` 每次调用完都会打一行日志，但日志**不能聚合**：
"这个月花了多少""哪篇笔记最贵""上缓存之后省了多少"都答不出来。
本模块把每次调用落成一行 `llm_calls`，让成本可以按用户/笔记/场景/模型聚合。

## 三个关键设计

### 1. 记账写自己的会话，不蹭调用方的事务

`record_call` 用**独立的短生命周期会话**写入。理由不是性能，而是语义：

- LLM 调用**已经发生**、钱**已经花掉**。若记账挂在调用方事务上，
  调用方一旦回滚（比如答题因为别的原因失败），这笔开销就凭空消失，
  账目变成"只统计成功业务"的数字 —— 而成本管理的意义恰恰在于
  **知道钱花在哪，包括白花的那些**。
- 反向的耦合同样要避免：记账失败**不得**让用户的请求失败。
  因此这里吞掉自身异常并打 WARNING。

⚠️ 这不是"静默降级"：记账是**旁路**，它的失败会在日志里以 WARNING 出现，
且聚合接口永远不会替它编数字（没记上就是没记上）。
把用户的答题失败掉，只是因为账本写不进去 —— 那是更糟的取舍。

### 2. 价格是配置，不是代码里的常量 —— **2026-11 A4 修订**

`cost` 的计算依赖供应商单价，而单价会变、也因模型而异。价格有**三层**来源
（判定顺序写死在 `config.resolve_llm_price`）：

1. **显式配置**：`llm_price_input_per_1m` / `llm_price_output_per_1m`（都 > 0 才算配了）；
2. **默认价表**：`config.LLM_DEFAULT_PRICE_TABLE`，按 `(provider, model)` 精确命中，
   每一条都带**来源 URL 与取证日期**；
3. 都不成立 ⇒ **价格未知** ⇒ `cost` 记 **NULL**。

改造前**只有第 1 层**，而它的默认值是 0.0 ⇒ 真库 `cost` **2067/2067 全 NULL**
⇒ `llm_daily_cost_quota` 形同虚设（审计 P1-8）。第 2 层是为这件事补的，
但补的方式必须是"可复核的默认值"而不是"看起来精确的魔法数字"：
**记错价比记 NULL 更坏** —— NULL 会逼人去看，错的数字会被当真。

"0 元"与"价格未知"在报表里仍然必须可区分（`cost_known_calls` 就是干这个的），
只是现在多了一种合法的 0：**官方写着免费的模型**（如 `glm-4.7-flash`）。

## 2 bis. 缓存命中分两档计价（2026-11-23 批准；审计乙 P1-2）

第 2 层价表除了"未命中价"，还有一列 **命中价**（`cache_hit_per_1m`）。
改造前这里把**全部** `prompt_tokens` 按未命中价乘，完全无视 `cached_tokens` ——
而 DeepSeek 命中档 `$0.006/M` 是未命中档 `$0.30/M` 的 **1/50**，
于是账本记的不是"花了多少"，而是"全 miss × 峰时"的**上界**；
前缀越稳定（A1 的目标）、命中越多，这个高估越大。

供应商返回的 `prompt_tokens` **包含**命中部分（DeepSeek 的
`prompt_cache_hit_tokens` 是其中的一个子集），所以公式必须是：

    未命中 = prompt_tokens - cached_tokens
    cost   = 未命中 × 未命中价 + 命中 × 命中价 + 输出 × 输出价

**没有命中价时**（显式配置里还没有这一项、或价表里那一档是 `None` ——
智谱价格页上有几个模型写着「缓存命中：不支持」，`GLM-4-AirX` 就是一例）
既不拿 **0** 顶替（会把命中部分算成免费），
也不假装有折扣：命中部分按**未命中价**计 ⇒ 成本退回**上界**，
并在第一次遇到该 `(provider, model)` 时打一次 WARNING。
`cached_tokens` 是脏数据（负数、或大于 `prompt_tokens`）时一律钳制，
**不许算出负金额** —— 负金额会让配额以为"还有很多额度"。

## 2 ter. 峰谷分时计价（2026-11-23 批准）

上一版把峰时价同时用在**命中档与未命中档**上，而 DeepSeek 的谷时是峰时的
**一半**（未命中 $0.30 → $0.15，命中 $0.006 → $0.003）。于是每一笔谷时调用都被
系统性高估 **2 倍** —— 与 P1-2 那条"全按未命中价计"是**同一类错误**：
把一个**已经公开发布**的倍率当成未知扔掉，然后把结果叫做"上界"。

现在价表能表达两套价（`config.LLMPriceEntry.off_peak`），判据是**这一笔调用
发生在哪个时段**：

    判据时刻 = llm_calls.created_at（记账时刻；应用侧写、库里存 UTC）
    判据规则 = config.price_period_at（UTC 周几 × UTC 小时窗口 × 节假日）

三条必须知道的口径（详细原文在 `config.price_period_at` 的 docstring）：

1. **时间源是 `created_at`，不是"现在"。** 报表是历史的，拿 `now()` 去判一周前
   那笔调用会按今天的时段算。`record_call` 因此只取一次 `now()`，同一个值
   既传给 `estimate_cost(at=...)`、又写进 `created_at`；
2. **时区是 UTC**（厂商页脚注写的 `01:00-04:00 / 06:00-10:00 UTC`）。它等价于
   北京时间 09:00–12:00 / 14:00–18:00，但代码里只写官方原文那一版；
3. **边界左闭右开**，跨边界按**传进来那一个时刻**算，不拆区间（token 无法按时间切分）。

⚠️ **老记录不回溯**：`cost` 是写入时的快照，本批**不重算**任何历史行。
历史行的 `cost` 仍是"全 miss × 峰时"，那是一个已知且已被取代的偏差；
重算会让同一张报表在两次读取之间变数字，比留着旧偏差更不可信。
需要重算时是一条**独立的、显式的**迁移，不是记账路径的副作用。

### 3. 上下文是环境变量式的，而不是层层传参

`user_id` / `note_id` 不是 LLM 调用的语义参数（模型不需要知道给谁用），
把两个参数加到 `chat()` / `chat_detailed()` 及其 15 个包装方法上，
会让每次签名变更都波及一大片调用方，而且很容易漏。

改用 `contextvars`：

    with llm_context(user_id=uid, note_id=nid, task="understand_note"):
        await service.extract_knowledge_points(...)

它在 `async` 与线程里都能正确隔离，且**没设置上下文时照样记账**
（`user_id` 为 NULL）—— 宁可少一个维度，也不能漏记一笔。

`prompt_version` 也走这条路（2026-11 A4）：网关按 `scene` 查
`prompts.prompt_version_for_scene` 得到版本号；懂业务的一方（比如
A3′ 的对照实验）可以在 `llm_context(prompt_version=...)` 里**显式声明**，
优先级高于按 scene 推出来的值。没有它就填 NULL —— 与"未知不回填"同一条原则。

### 4. 跨币种**不相加**（2026-11 审计乙 P1-1）

改造成本聚合前这里有一个会骗人的口径：`summarize_usage` 直接
`func.sum(LLMCall.cost)`，而报表里的 `currency` 取的是**当前配置 provider**
的币种（`api/llm.py`）。于是"USD 1.00 + CNY 2.00"被加成一个 `3.0`
并贴上 `USD` 标签 —— 一个数字配一个错的单位，比没有数字更糟。

现在聚合**按 `currency` 分组**（`cost_by_currency`）：

- 单一币种（现实里的常态）：顶层 `cost` 仍给该币种的和，**行为与改造前一致**；
- 多币种：`cost` 给 `None`、`mixed_currency=True`，真相在 `cost_by_currency` 里。

**不做汇率换算**：汇率是产品决策（要用哪天的汇率、谁维护），不是记账层
能替用户决定的事。算不出就别给一个看起来精确的合计数。

## 5. 闸口径 = 已知 + 估算；覆盖不到的部分必须**说出来**（2026-11-25，成本审计 P0-A / P0-B）

`cost` 是**写入时的快照**（§2），所以 `sum(cost)` 只回答"当时有多少钱被算出来了"，
它回答不了"这一批调用到底花了多少"。拿它当配额闸值有两个**同时**失效的维度：

### P0-A · 维度一：`user_id` 为 NULL 的行，闸根本看不见

`summarize_usage(user_id=...)` 按用户过滤；而真库 3975 行里有 **3633 行（91.4%）
`user_id IS NULL`** —— 其中 `generate_questions` **1696/1696 全 NULL**，一段就占
已知花费的 **75.4%**。于是那个用户"可见"的金额只有 `$1.651879 / $6.719524 = 24.6%`，
而 `check_quota` 还说 `cost_enforceable=True`：闸看着生效，实际只覆盖四分之一的钱。

修法分两半：
① **别让新行再丢归属**：出题链路的入口 `llm_context(user_id=…, note_id=…)`
（见 `understand_tasks._generate_questions` 的说明）；
② **已经丢掉的要说出来**：`check_quota` 数一遍"今日 `user_id IS NULL` 的调用"，
>0 就 `cost_enforceable=False`，并把**覆盖率**写进 reason。

### P0-B · 维度二：`cost IS NULL` 的行按 0 计入，闸**欠算**

聚合原本是 `WHERE cost IS NOT NULL`（下面 `_cost_map` 的口径），于是"价格未知"
在闸里等价于"没花钱"。实测形态：1 行已定价（$0.15）+ 1 行未定价（9M prompt），
`cost_limit=$0.01` ⇒ `cost_used=0.15`、`cost_enforceable=True`，而真实花费 ≈ $1.50。

现在的闸值（`cost_gate`）= `cost` 已知的和 + `cost IS NULL` 行按**现有价表**折算的估算：

- 估算对每一行用它**自己的 `created_at`** 判峰谷（与 `record_call` 写入时同一个
  `estimate_cost`、同一个时刻语义）—— 猜得比脚本的 `at=None`（恒峰时）更准，
  而 `at=None` 会系统性地把每一笔谷时行高估 2 倍，正是 §2 ter 修掉的那类偏差；
- 价表里**没有**那个 `(provider, model)` ⇒ 进 `unpriced_calls`，闸值不加钱，
  但 `cost_enforceable=False` —— 宁可说"算不出来"，也不拿 0 冒充。
  （真库这一桶：`deepseek-v4-flash` 905 行 = 旧模型名，价表里没有这条键。）
- **缓存命中行不参与估算**：它们的 `cost IS NULL` 与 `total_tokens=0` 是**设计如此**
  （命中不发请求、不花钱，见 §2 bis），把 `cost_known_calls / calls` 当"价格完整性"
  会把它们算成"价格未知"（真库 2073 行 NULL 里有 1144 行是命中 ⇒ 47.8% vs 76.6%，
  误读 28.8pp）。因此三个桶互斥：`cost_known_calls` + `cost_free_calls` + `cost_unknown_calls` = `calls`。

⚠️ **不回填历史 `cost`**（§2 末尾的既定决策）：估算只出现在**读侧的闸值**里，
`llm_calls.cost` 一个字都不改 —— 那会凭空造出"当时没记的钱"。
"""

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional

from sqlalchemy import case, delete, func, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import (
    PRICE_PERIOD_PEAK,
    configured_provider_and_model,
    price_period_at,
    resolve_llm_price,
)
from ..models.llm_call import LLMCall

logger = logging.getLogger(__name__)

#: 错误信息写库前的截断长度。堆栈可能很长，而记账表的用途是聚合与定位，
#: 不是完整日志 —— 完整堆栈已经在 logger 里了。
ERROR_MAX_LEN = 500

#: `cost` 有值但 `currency` 为 NULL 的行（历史手工数据/早期版本写入）在
#: `cost_by_currency` 里落进这个桶。
#:
#: 它不是币种，是一个**如实的标记**：把这类行悄悄算进某个真实币种里，
#: 正是 P1-1 要消灭的那种"数字配错单位"。
UNKNOWN_CURRENCY_LABEL = "UNKNOWN"

#: 分组聚合里"分组键"这一列的标签名。
#:
#: 取行值时一律用这个字符串，而不是拿 SQL 表达式对象当字典键 ——
#: 表达式对象在 `RowMapping` 里不一定查得到，而查不到时的表现是**静默取到
#: 空金额**（比抛错难查得多）。
KEY_LABEL = "key"


def call_sequence():
    """`llm_calls` 的**插入序**（SQLite `rowid`）—— "最新一条 / 最近 N 条"的判据

    ## 为什么不能用 `created_at` 定义"最新"（2026-11-23，M1 P1）

    本机 Windows 的系统时钟粒度实测约 **15.6 ms**：连续两次
    `datetime.now(timezone.utc)` 取值**逐字节相同**（2000/2000 采样）。
    `record_call` 每次只取一个时刻（`occurred_at`，峰谷计价与 `created_at`
    共用同一个值），于是**同一个时钟刻度里连记两笔**，写出的两条
    `created_at` 完全相等。此后凡是 `ORDER BY created_at DESC LIMIT 1`
    的地方，"最新"就退化成由扫描顺序决定 —— 实测到的形态是：循环里两轮
    "写一行 → 取最新一行 → 回填金额"**两次取到同一行**，另一笔的
    `cost`/`currency` 永远留在 NULL ⇒ `cost_by_currency` 少一种币 ⇒
    报表断言"这里其实没有跨币种"。它单文件跑全绿、组合/全量偶发红，
    而红的那条与被测性质（跨币种口径）毫无关系。

    ## 为什么是 `rowid`

    真插入序：单调递增、与时钟分辨率无关、**零迁移**（`id` 是 VARCHAR 主键，
    SQLite 只在 `INTEGER PRIMARY KEY` 时才把它当 rowid 的别名 —— 同一件事
    见 `database.py:327` 与 `models/chunk.py:115`）。`qa_history_service.insert_seq()`
    是同一口径的另一份实现：两个模块不该互相 import（历史服务不该依赖记账，
    反之亦然），所以各留一份，各带自己的理由。

    ## 与 `qa_history_service` 的差异：这里**只**按 rowid 排

    那边保留 `created_at` 作第一排序键，是因为"轮次按时间展示"是对外语义；
    这里回答的是"我刚插入的是哪一行"（插入序问题，不是展示问题），
    按时间排只会把同一个问题重新问一遍。`llm_calls` 的对外时间语义仍由
    `created_at` 承担（区间过滤、按天分组、峰谷计价都读它，那些**不是**定序）。

    ⚠️ 已知边界（写进交付说明的「未解决风险」）：
    ① 绑定 SQLite（本仓只用 SQLite，见 AGENTS.md §3）；
    ② `VACUUM` 有权重编号没有 `INTEGER PRIMARY KEY` 的表 —— 实测相对插入序
       保持（VACUUM 按 rowid 序重建），但 SQLite 文档不承诺（`待证`）；
    ③ 多表 JOIN 里必须写表名前缀 `literal_column("llm_calls.rowid")`：
       裸 `rowid` 在两张表都有的 JOIN 里是 ambiguous column，直接报错。
    """
    return literal_column("rowid")


def _resolve_single_cost(cost_by_currency: Dict[str, float]) -> Optional[float]:
    """由"按币种分组"的金额决定能不能给出**一个**数字（P1-1 的核心判据）

    三种情形，三种都必须能区分：

    - 只有一种币种 ⇒ 就是它（**与改造前的 `sum(cost)` 逐字一致**）；
    - 一行有价格的都没有 ⇒ `0.0`（改造前 `coalesce(sum(cost), 0.0)` 也是 0.0，
      而"真的没花钱"与"价格未知"照旧靠 `cost_known_calls` 区分）；
    - 多种币种 ⇒ **`None`**。不是 0、不是任取一个、更不是直接相加 ——
      把 USD 与 CNY 加成一个数字再贴上一个币种标签，比不给数字更糟。
    """
    if not cost_by_currency:
        return 0.0
    if len(cost_by_currency) == 1:
        return next(iter(cost_by_currency.values()))
    return None


@dataclass(frozen=True)
class LLMContext:
    """一次 LLM 调用的来源上下文（谁、为了哪篇笔记、由什么触发、说什么语言）

    ## `locale` 为什么在这里，而不是当成 `chat()` 的参数

    i18n 阶段 4 要解决的问题是「提示词跟界面语言走」。把它放进**上下文**
    而不是加到 `chat(messages, ..., locale=...)` 上，理由是三者性质相同：
    `user_id` / `note_id` / `locale` 都是**每次调用都相同**的来源信息，
    而 `messages` 是**每次调用都不同**的载荷。

    放进上下文还带来一个实际好处：**调用点不必改签名**。`chat()` 有
    七八个参数，再加一个会让每个场景方法都得透传；而上下文是
    「声明一次、整段作用域生效」（见 `llm_context` 的嵌套说明）。
    """

    user_id: Optional[str] = None
    note_id: Optional[str] = None
    task: Optional[str] = None
    #: 提示词语言（`zh-CN` / `en`）。None 表示"没人声明过"，
    #: 此时提示词层会回落到 `core.i18n.DEFAULT_LOCALE`（中文）——
    #: 这与 `user_id` 为 None 时"照记一笔、只是少了维度"是同一条原则。
    locale: Optional[str] = None
    #: 这次调用用的是**哪一版提示词**（2026-11 A4）
    #:
    #: 优先级：显式声明 > 网关按 `scene` 推出来的 > NULL。
    #: 为什么允许显式声明：`scene` 只能表达"哪个场景"，表达不了"这一版"——
    #: A3′ 的对照实验里，同一个 `generate_questions` scene 会用 `"1"/"4"/"5"`
    #: 三种文本各跑一遍，此时唯一知道真相的是建会话的一方。
    #: 没声明时按 scene 推（`prompts.prompt_version_for_scene`），两者都没有 ⇒ NULL。
    prompt_version: Optional[str] = None


#: 当前上下文。默认 None（表示"没人声明过"），而不是空对象 ——
#: 两者在排查时含义不同：None 意味着调用点还没接线。
_current: ContextVar[Optional[LLMContext]] = ContextVar("llm_call_context", default=None)


@contextmanager
def llm_context(
    *,
    user_id: Optional[str] = None,
    note_id: Optional[str] = None,
    task: Optional[str] = None,
    locale: Optional[str] = None,
    prompt_version: Optional[str] = None,
) -> Iterator[None]:
    """在这段作用域内声明的 LLM 调用上下文

    可以嵌套：内层未提供的字段会**继承外层**。这样"整个任务属于谁"与
    "这一步属于哪篇笔记"能分开声明，而不必在每个调用点重复三遍。

    用法::

        with llm_context(user_id=uid, task="understand_note"):
            ...
            with llm_context(note_id=nid):
                await service.extract_knowledge_points(...)

    出题对照实验（A3′）要显式声明版本，否则账本上的版本号一律是登记默认版，
    "v2 比 v1 便宜/贵"这类问题无从回答::

        with llm_context(user_id=uid, prompt_version="4"):
            await session.ask(...)
    """
    outer = _current.get()
    merged = LLMContext(
        user_id=user_id if user_id is not None else (outer.user_id if outer else None),
        note_id=note_id if note_id is not None else (outer.note_id if outer else None),
        task=task if task is not None else (outer.task if outer else None),
        locale=locale if locale is not None else (outer.locale if outer else None),
        prompt_version=(prompt_version if prompt_version is not None else (outer.prompt_version if outer else None)),
    )
    token = _current.set(merged)
    try:
        yield
    finally:
        _current.reset(token)


def current_context() -> LLMContext:
    """取当前上下文；未声明时返回全空（**不抛错**）"""
    return _current.get() or LLMContext()


def _usage_int(usage: Dict[str, Any], *keys: str) -> Optional[int]:
    """从 usage 里取第一个存在的整数值

    不同供应商的字段名不一样（`prompt_tokens` / `input_tokens`，
    `prompt_cache_hit_tokens` / `cached_tokens`），逐个尝试比写死一个更稳。
    """
    for key in keys:
        value = usage.get(key)
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def _billable_prompt_split(
    prompt_tokens: Optional[int],
    cached_tokens: Optional[int],
) -> tuple[int, int]:
    """把 prompt 用量拆成 `(未命中, 命中)`，并把脏数据钳到合法范围

    ## 为什么必须拆开

    供应商的 `prompt_tokens` **包含**命中部分（DeepSeek: `prompt_tokens =
    prompt_cache_hit_tokens + prompt_cache_miss_tokens`），而命中档与未命中档
    差 50 倍。不拆开就永远按贵的那档记 ⇒ 记的是上界（审计乙 P1-2）。
    改造前代码里的注释写着"`prompt_tokens` 已经是未命中部分"，那句话是错的。

    ## 脏数据：宁可少算一段，也不许算出负数

    `cached_tokens > prompt_tokens` 在正规供应商那里不该出现，但账本会被
    代理、自建网关、字段改名喂进任何东西。钳制规则：

    - **负数一律按 0**：负 token 直接变负金额，而负金额会让配额读成
      "还有很多额度"（比偏高更危险）；
    - **命中部分不超过 prompt**：否则"未命中 = prompt - hit"变负数 ⇒ 负成本。
      `cached_tokens > prompt_tokens` 时取 `prompt` 作为命中上限，
      即"这一笔全部按命中价计"—— 这是各种解释里**最便宜**的一种，
      但它仍然 ≥ 0，且不会把未命中部分凭空算成负数。

    Returns:
        `(未命中 tokens, 命中 tokens)`，两者都 ≥ 0 且和 = `max(prompt, 0)`
    """
    prompt = max(int(prompt_tokens or 0), 0)
    hit = min(max(int(cached_tokens or 0), 0), prompt)
    return prompt - hit, hit


#: 已就"命中档单价缺失 ⇒ 成本按上界记"告过警的 `(provider, model)`（进程内去重）
#:
#: 为什么要去重：`estimate_cost` 是**每次 LLM 调用**都会走的路径。一次重跑
#: 上千次调用就会把同一条 WARNING 刷一千遍，那样日志等于没有 —— 与配额那两处
#: 告警（`_COST_QUOTA_WARNED`）同一条理由。
_CACHE_HIT_UNPRICED_WARNED: set = set()


def reset_price_tier_warnings() -> None:
    """清空"命中档单价缺失"告警的去重状态（测试用）"""
    _CACHE_HIT_UNPRICED_WARNED.clear()


def _warn_unpriced_cache_hit(
    provider: Optional[str],
    model: Optional[str],
    *,
    period: Optional[str] = None,
) -> None:
    """命中价缺失、且这次调用**真的有命中**时，把"这是上界"说出来一次

    `period` 会写进告警文案，因为三种情况的上界**量级不同**，文案不区分的话
    读日志的人会按峰时的量级去理解谷时的金额：

    - `"peak"` / `"off_peak"`：命中部分按**该时段**的未命中价计，上界与真实值
      差的是"命中折扣"那一层；
    - `None`：这家供应商/这份配置**根本没有时段维度**（智谱、或显式配置），
      此时说"峰时/谷时"本身就是错的 —— 这也是本参数默认 `None` 的原因。

    去重键仍然只有 `(provider, model)`：同一个模型的命中价缺失是**一件事**
    （要么价表里没填，要么显式配置没配），刷两遍不会多出信息。
    """
    key = (provider, model)
    if key in _CACHE_HIT_UNPRICED_WARNED:
        return
    _CACHE_HIT_UNPRICED_WARNED.add(key)
    if period is None:
        scope = "**未命中价**（该供应商/配置只有一个价档，没有峰谷分时）"
    else:
        scope = "**同时段未命中价**（本次是 %s）" % ("峰时" if period == PRICE_PERIOD_PEAK else "谷时")
    logger.warning(
        "命中档单价未配置（(%r, %r) 没有可用的 `cache_hit_per_1m`）—— 命中那部分 token 已按"
        "%s 计，所以这一笔 cost 是**上界**"
        "（不拿 0 顶替，也不假装有折扣）。"
        "要精确就把命中价填进 config.LLM_DEFAULT_PRICE_TABLE（带 source_url 与 checked_at），"
        "或配 LLM_PRICE_CACHE_HIT_INPUT_PER_1M。",
        provider,
        model,
        scope,
    )


def estimate_cost(
    *,
    prompt_tokens: Optional[int],
    completion_tokens: Optional[int],
    cached_tokens: Optional[int] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    settings=None,
    at: Optional[datetime] = None,
) -> tuple[Optional[float], Optional[str]]:
    """按解析出来的单价折算金额（**命中/未命中两档 × 峰/谷两段**）

    Args:
        prompt_tokens / completion_tokens: 用量（缺失按 0 计 —— 用量没报不等于免费，
            见 `test_missing_tokens_count_as_zero_not_unknown`）
        cached_tokens: 其中**命中供应商缓存**的那部分。供应商的 `prompt_tokens`
            **包含**它（DeepSeek: `prompt_cache_hit_tokens`），所以命中部分要从
            `prompt_tokens` 里减出来单独按命中价算。None/0 与"没有命中"等价。
        provider / model: 这次调用**实际**打的是哪个供应商与模型。
            价格挂在模型上，所以这两个参数不是装饰：同一 provider 下
            Flash 与 Pro 的价差一个数量级，按 provider 兜底就是记错价。
        settings: 覆盖配置（测试用）
        at: **这次调用发生在什么时刻**（2026-11-23 新增，峰谷分时）。
            应当传 `llm_calls.created_at` 的值（记账时刻，UTC）。
            `None` = 没有时刻 ⇒ 按**峰时**（= 上界，且与本次改造前的行为逐字一致），
            完整理由见 `config.price_period_at`。
            ⚠️ 生产路径 `record_call` **总是**传真实时刻；`None` 只出现在
            直接调用的测试/工具里。

    Returns:
        `(cost, currency)`。价格**未知**时返回 `(None, None)` —— **不返回 0**，
        理由见模块说明。注意：免费模型的已知价就是 `(0.0, "CNY")`，
        两者在报表里靠 `cost_known_calls` 区分。

    ## 公式（2026-11-23，审计乙 P1-2 + 峰谷分时）

        未命中 = max(prompt_tokens - cached_tokens, 0)
        cost   = 未命中 × 未命中价 + 命中 × 命中价 + 输出 × 输出价

    其中三个价都取 **`at` 所在时段那一档**（峰时/谷时），见
    `ResolvedLLMPrice.for_period` / `config.price_period_at`。
    谷时档是峰时的一半（DeepSeek），所以漏掉时段判据会让每一笔谷时调用
    高估 **2 倍** —— 这也是"只取峰时价"从"保守"变成"错误"的临界点：
    上界只有在差距未知时才叫上界，差距**已知且写在同一张厂商页上**时它就是偏差。

    **没有命中价**（价表里 `cache_hit_per_1m` 为 None，或显式配置没配
    `LLM_PRICE_CACHE_HIT_INPUT_PER_1M`）时，命中部分按**同一时段**的未命中价计
    ⇒ 成本是该时段内的**上界**，并打一次 WARNING。
    回落到"同时段的未命中价"而不是"峰时价"是必须的：后者会把刚刚修掉的
    2 倍偏差重新引进来（见 `test_offpeak_tier_without_hit_price_stays_offpeak`）。

    ## 改造前 vs 改造后（A4 / P1-8 / P1-2 / 峰谷）

    改造前只读 `llm_price_*`，默认 0.0 ⇒ 全库 `cost` 2067/2067 NULL。
    A4 多了一层 `config.LLM_DEFAULT_PRICE_TABLE`（带来源 URL 与取证日期），
    P1-2 又给每条价加了命中档，本批再给每条价加了谷时档。所有新增参数
    （`provider` / `model` / `cached_tokens` / `at`）都是可选的：老调用点不传
    ⇒ 只认显式配置、命中按未命中价、**按峰时**，
    **在"无缓存命中"时结果与改造前逐字一致**（`test_no_cache_hit_matches_legacy_formula`）。
    """
    if settings is None:
        from ..config import get_settings

        settings = get_settings()

    resolved = resolve_llm_price(provider, model, settings)
    if not resolved.known:
        return None, None

    # 峰谷分时：把解析结果换到 `at` 所在那一档（无谷时档时是恒等操作）。
    tier = resolved.for_period(price_period_at(at))

    miss_tokens, hit_tokens = _billable_prompt_split(prompt_tokens, cached_tokens)
    completion = max(int(completion_tokens or 0), 0)

    miss_price = float(tier.input_per_1m or 0.0)
    hit_price = float(tier.cache_hit_price_or_miss or 0.0)
    out_price = float(tier.output_per_1m or 0.0)
    if hit_tokens and not tier.cache_hit_known:
        # 只有真的有两个价档时才说"峰时/谷时"；单档供应商说那个是错的
        _warn_unpriced_cache_hit(
            provider,
            model,
            period=tier.period if tier.off_peak is not None else None,
        )

    cost = (
        (miss_tokens / 1_000_000) * miss_price
        + (hit_tokens / 1_000_000) * hit_price
        + (completion / 1_000_000) * out_price
    )
    return round(cost, 6), tier.currency


async def record_call(
    *,
    scene: Optional[str],
    provider: Optional[str],
    model: Optional[str],
    usage: Optional[Dict[str, Any]] = None,
    latency_ms: Optional[float] = None,
    success: bool = True,
    error: Optional[str] = None,
    context: Optional[LLMContext] = None,
    session_factory=None,
    settings=None,
    cached: bool = False,
    saved_tokens: Optional[int] = None,
    prompt_version: Optional[str] = None,
) -> None:
    """记下一次 LLM 调用

    **本函数不抛异常**：记账是旁路，写不进去只打 WARNING（理由见模块说明）。

    Args:
        scene / provider / model: 来自 `llm_service` 的调用信息
        usage: 供应商返回的 usage 字典（字段名各家不同，见 `_usage_int`）
        latency_ms: 调用耗时
        success: 成功与否；失败同样记账
        error: 失败原因（会截断）
        context: 覆盖上下文；缺省取 `current_context()`
        session_factory: 覆盖会话工厂（测试用）
        settings: 覆盖配置（决定单价；测试用）
        cached: 本次是否命中响应缓存（阶段 4.7）。命中时**没有花钱**，
            因此无论 `usage` 传什么，`total_tokens` 与 `cost` 都记 0 / NULL ——
            否则配额（按 `total_tokens` 求和）会把没花的钱算进去，
            变成"开了缓存反而更快被限流"
        saved_tokens: 命中时省下的 token 数（记在单独一列）
        prompt_version: 这次调用用的提示词版本（A4）。优先级：
            本参数 > `context.prompt_version` > NULL。
            命中缓存的那些行**也要填** —— 否则"这一版省了多少钱"答不出来

    ## 峰谷分时：**同一个时刻**既算金额又写 `created_at`（2026-11-23）

    `occurred_at` 只取一次 `datetime.now(timezone.utc)`，然后①传给
    `estimate_cost(at=...)` 决定按峰时还是谷时计价，②写进
    `llm_calls.created_at`。两处必须是**同一个值**，否则会出现"行上写着
    谷时、金额按峰时算"的记录 —— 而且它**看起来完全正常**（金额是个正数），
    只有拿 `created_at` 反算一遍才会发现对不上。这类不可复现的偏差没有任何
    下游能检测出来，所以宁可在函数顶部取一次、往下传。
    """
    try:
        usage = usage or {}
        # ① 判据时刻（峰/谷）。只取一次，理由见 docstring 最后一节。
        occurred_at = datetime.now(timezone.utc)
        if cached:
            # 命中缓存 = 没有向供应商发请求 = 没有产生任何用量与费用。
            # 这里**不看 usage**，因为调用方出于方便很可能把原始用量传进来，
            # 而记下它会让配额与成本报表双双失真。
            prompt_tokens = completion_tokens = total_tokens = 0
            cached_tokens = None
            cost, currency = None, None
        else:
            prompt_tokens = _usage_int(usage, "prompt_tokens", "input_tokens")
            completion_tokens = _usage_int(usage, "completion_tokens", "output_tokens")
            total_tokens = _usage_int(usage, "total_tokens")
            if total_tokens is None and (prompt_tokens or completion_tokens):
                total_tokens = (prompt_tokens or 0) + (completion_tokens or 0)
            # 命中缓存的 token：DeepSeek 用 prompt_cache_hit_tokens，
            # 其他供应商可能叫 cached_tokens
            cached_tokens = _usage_int(
                usage,
                "prompt_cache_hit_tokens",
                "cached_tokens",
            )
            cost, currency = estimate_cost(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                # 命中档必须参与计价（2026-11-23，审计乙 P1-2）：
                # 不传它、或忘了在 `estimate_cost` 里拆两段，cost 就退回"全 miss"
                # 的上界 —— 而那个数字看起来完全正常，不会有人怀疑。
                cached_tokens=cached_tokens,
                provider=provider,
                model=model,
                settings=settings,
                # ② 峰谷判据必须与下面写进 `created_at` 的是同一个时刻
                at=occurred_at,
            )

        ctx = context if context is not None else current_context()

        if session_factory is None:
            from ..database import get_session_factory

            session_factory = get_session_factory()

        row = LLMCall(
            user_id=ctx.user_id,
            note_id=ctx.note_id,
            task=ctx.task,
            scene=scene,
            provider=provider,
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cached_tokens=cached_tokens,
            # A4：版本号落在**调用行**上。NULL = 未知（要么场景没登记，
            # 要么调用点没声明）—— 不回填、不猜默认版。
            prompt_version=prompt_version or ctx.prompt_version,
            cost=cost,
            currency=currency,
            latency_ms=int(latency_ms) if latency_ms is not None else None,
            success=bool(success),
            error=(str(error)[:ERROR_MAX_LEN] if error else None),
            cached=bool(cached),
            saved_tokens=saved_tokens if cached else None,
            # ③ 与上面 `estimate_cost(at=occurred_at)` 同一个值：
            #    从这一行能重算出同一金额，是"账本可审计"的最小条件。
            #
            # ⚠️ 这个值**不唯一、也不单调**（2026-11-23，M1 P1）：Windows 时钟粒度
            # 约 15.6ms，同一刻度内连记两笔会写出逐字节相同的 `created_at`。
            # 因此它只承担**对外的时间语义**（区间过滤 `created_at >= ?`、按天分组、
            # 峰谷计价），**不能**用来定序/分页/取"最新一条" —— 那要用插入序
            # `call_sequence()`（见 `latest_calls`）。别在这里"补一个 +1µs"把时间
            # 伪造成单调：跨进程/重启都挡不住，而且会污染对外的时间口径。
            created_at=occurred_at,
        )
        async with session_factory() as db:
            db.add(row)
            await db.commit()
    except Exception as exc:  # noqa: BLE001 - 记账绝不能影响调用本身
        # ⚠️ 文案里点明"schema 未迁移"（2026-11 审计乙 P1-3）：缺
        # `llm_calls.prompt_version` 列时每一条记账都在这里被吞掉，表现是
        # **整行消失**（成本/token 全丢），而报表只是"数字偏小"——
        # 那种"少了一点"最难与"本来就这么少"区分。
        logger.warning(
            "LLM 记账写入失败（不影响调用本身，但这一行不会出现在账本里）: "
            "scene=%s model=%s error=%s —— 若是 `no such column` 一类错误，"
            "多半是 **schema 未迁移**（缺 `llm_calls.prompt_version` 等列）：跑一次 `init_db()` 即可补齐。",
            scene,
            model,
            exc,
        )


async def latest_calls(
    db: AsyncSession,
    *,
    user_id: Optional[str] = None,
    limit: int = 1,
) -> List[LLMCall]:
    """取**最后插入**的 N 笔调用（新的在前）—— "最新一条"的唯一定义

    ## 为什么这个函数必须存在（2026-11-23，M1 P1）

    "取最新一条"在 `llm_calls` 上没有别的正确写法。按 `created_at` 取
    （`order_by(LLMCall.created_at.desc()).limit(1)`）在本机会**重复命中同一行**：
    Windows 时钟粒度约 15.6ms，同一刻度内两笔的 `created_at` 逐字节相同，
    "第一行"由扫描顺序决定。回归夹具、运维脚本、将来任何"最近调用"入口
    都应该走这里，而不是各自再写一遍那个查询。

    Args:
        db: 数据库会话
        user_id: 只看该用户的调用；None 表示不限（调用方负责权限）
        limit: 取几笔（`<= 0` 返回空列表）

    Returns:
        按**插入序倒序**（最后插入的在前）的 `LLMCall` 列表
    """
    if limit <= 0:
        return []
    stmt = select(LLMCall)
    if user_id:
        stmt = stmt.where(LLMCall.user_id == user_id)
    stmt = stmt.order_by(call_sequence().desc()).limit(int(limit))
    return list((await db.execute(stmt)).scalars().all())


async def purge_old_calls(
    db: AsyncSession,
    *,
    retention_days: int,
    now: Optional[datetime] = None,
) -> int:
    """删除超过保留期的记账行，返回删除行数（附录 AF.10 那个"没人调用"的清理）

    ## 为什么需要它

    `llm_calls` 只增不减：每次调用写一行，一天几百行就是一年十几万行。
    表本身不会让程序出错，但它会让"按时间聚合花费"越来越慢，
    而且磁盘是有限的（本项目曾因空间不足放弃 PG/Redis）。

    ## `retention_days <= 0` 表示**永久保留**

    这是默认以外的显式选择：账本是"花了多少钱"的唯一记录，
    删掉就再也算不出来。想无限保留就配 0 —— 但要知道代价是表会一直长。

    ## ⚠️ 删的是**历史成本数据**，不是缓存

    与 `llm_cache_service.purge_expired`（删的是可再生的派生数据）不同，
    这里删掉的每一行都不可恢复。因此：

    - 默认保留 365 天（`llm_call_retention_days`），够回答"去年同期花了多少"；
    - 调用方（定时任务）必须把删除行数打进日志 ——
      "某天突然少了一年的账"是必须能从日志里看出来的事。
    """
    if retention_days <= 0:
        return 0

    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=retention_days)
    result = await db.execute(delete(LLMCall).where(LLMCall.created_at < cutoff))
    await db.commit()
    return int(result.rowcount or 0)


@dataclass
class _UnknownCostEstimate:
    """`cost IS NULL`（且非缓存命中）行的估算累加器（P0-B）

    一个实例可以被多个分组共享式地喂数据 —— 但这里刻意**不共享**：
    `totals` 与 `groups[i]` 各有一份，`totals` 直接由明细行累加（而不是把各组合并），
    免得"某一组算错"被"另一组多算"抵掉，那种错误最难看出来。

    三个计数与 `by_currency` 一起才说得清：金额是估算，**覆盖不到的行**才是
    闸是否可信的判据（`unpriced_calls > 0 ⇒ cost_enforceable=False`）。
    """

    #: `{币种: 估算金额}`
    by_currency: Dict[str, float] = field(default_factory=dict)
    #: 按价表**算出来了**的行数
    priced_calls: int = 0
    #: 价表里连价都没有、算不出来的行数
    unpriced_calls: int = 0
    #: 那部分行持有的 token（prompt + completion），供 reason 里说清"丢了多少量"
    unpriced_tokens: int = 0
    #: `{"deepseek/deepseek-v4-flash", …}` —— 人读用，说明**哪些模型**没价
    unpriced_models: set = field(default_factory=set)

    def add(
        self,
        cost: Optional[float],
        currency: Optional[str],
        tokens: int,
        provider: Optional[str],
        model: Optional[str],
    ) -> None:
        if cost is None:
            self.unpriced_calls += 1
            self.unpriced_tokens += int(tokens or 0)
            self.unpriced_models.add(f"{provider or '?'}/{model or '?'}")
            return
        self.priced_calls += 1
        bucket = currency or UNKNOWN_CURRENCY_LABEL
        self.by_currency[bucket] = self.by_currency.get(bucket, 0.0) + float(cost)


def _merge_cost_maps(known: Dict[str, float], estimated: Dict[str, float]) -> Dict[str, float]:
    """把"台账金额"与"估算金额"按币种相加（跨币种**仍然**不相加）"""
    merged = dict(known)
    for currency, amount in estimated.items():
        merged[currency] = merged.get(currency, 0.0) + float(amount)
    return {currency: round(amount, 6) for currency, amount in merged.items()}


async def _unattributed_totals(db: AsyncSession, *, since: datetime) -> tuple[int, int]:
    """`since` 之后**没有 `user_id`** 的调用数与被它们拿走的 token（P0-A）

    ## 为什么要单独查一次，而不是从 `summarize_usage` 里取

    `summarize_usage(user_id=...)` 按用户过滤 —— 恰恰是"看不见这批行"的根源。
    这里查的是**全局**的 `user_id IS NULL` 行：它们可能属于任何一个用户
    （真库实测占 91.4%），所以对**这个**用户来说，它们是"闸看不见的钱"。

    ⚠️ 归到别的用户名下的行**不**算缺口：那些行有主，只是不是我的。
    把"别人的调用"也算成"闸的盲区"会让覆盖率永远上不去，那条指标就废了。
    """
    row = (
        await db.execute(
            select(
                func.count().label("calls"),
                func.coalesce(func.sum(LLMCall.total_tokens), 0).label("tokens"),
            )
            .select_from(LLMCall)
            .where(LLMCall.created_at >= since, LLMCall.user_id.is_(None))
        )
    ).one()
    return int(row[0] or 0), int(row[1] or 0)


async def summarize_usage(
    db: AsyncSession,
    *,
    user_id: Optional[str] = None,
    since: Optional[datetime] = None,
    until: Optional[datetime] = None,
    group_by: str = "scene",
    settings=None,
) -> Dict[str, Any]:
    """聚合用量与花费

    Args:
        db: 数据库会话
        user_id: 只看该用户；None 表示全部（调用方负责权限）
        since / until: 时间范围（左闭右开）
        group_by: `scene` | `note` | `model` | `task` | `day` | `none`
        settings: 覆盖配置（决定"未定价行"按哪份价表折算）；None = `get_settings()`

    Returns:
        `{"totals": {...}, "groups": [{"key": ..., "calls": ..., ...}]}`。
        每个 `totals` / `groups[i]` 里都有三组金额字段：

        **① 台账事实（`cost` 的快照，与改造前逐字一致）**

        - `cost_by_currency`：`{"USD": 1.0, "CNY": 2.0}` —— 按 `llm_calls.currency`
          分组求和（`currency` 为 NULL 的入 `UNKNOWN_CURRENCY_LABEL` 桶）；
        - `mixed_currency`：该组是否出现了一种以上币种；
        - `cost`：单币种时 = 该币种的和；多币种时 = **None**（不跨币种相加，
          也不假装是 0）；无价格为 0.0。

        **② 未定价行的估算（P0-B，只影响读侧，不回填库）**

        - `cost_estimated_by_currency` / `cost_estimated`：`cost IS NULL` 且
          **非缓存命中**的行，按现有价表、按各自的 `created_at` 折算；
        - `unpriced_calls` / `unpriced_tokens` / `unpriced_models`：
          价表里连价都没有、**估算不出来**的那部分（`unpriced_models` 形如
          `["deepseek/deepseek-v4-flash"]`，人读用）。

        **③ 闸值（`known + estimated`，配额该读这个）**

        - `cost_gate_by_currency` / `cost_gate`：两者按币种相加后的合并结果，
          单币种时是一个数字、多币种时是 None；
        - `cost_coverage`：`(calls - unpriced_calls) / calls`，即**闸能覆盖的调用占比**
          （1.0 = 这一段每一次调用都能定价；缓存命中行算已覆盖 —— 它们确定是 $0）。

        **④ 三个互斥的价格桶**：`cost_known_calls` + `cost_free_calls` +
        `cost_unknown_calls` = `calls`（口径见模块说明 §5）。

    ## cost 的聚合必须能表达"部分未知"

    `cost` 为 NULL 的行按 0 求和，但同时返回 `cost_known_calls`（有价格的行数）
    与 `calls`（总行数）。只看 `total_cost` 会把"价格未知"读成"没花钱"，
    两个计数并列才说得清。

    ## 为什么估算在**服务层**逐行算，而不是在 SQL 里按模型分组

    `rerun_quiz_questions.py` 里那套（`_llm_cost`）按 `(provider, model)` 分组估算、
    且 `at=None`（恒峰时），因为脚本里"按行判峰谷"要多一层 SQL。这里不这么做的
    理由有两条，都是正确性：

    1. **时刻语义必须与写入时一致**：`record_call` 用 `created_at` 判峰谷，估算若
       一律按峰时，**每一笔谷时未定价行都会被高估 2 倍** —— 那正是 §2 ter 判定为
       "偏差"而不是"上界"的形态（倍率是公开事实，不是未知）；
    2. 峰谷规则含**中国法定节假日**（`config.price_period_at`），SQL 表达不了，
       硬写一份就是第二份会漂移的真相。

    代价是多取一次 `cost IS NULL` 的明细行（真库今天约 2 千行，一天一窗则几十行），
    对报表/配额这种低频读路径可以接受。

    ## cost 的聚合必须能表达"跨币种"（2026-11 审计乙 P1-1）

    改造前这里是 `func.sum(LLMCall.cost)` —— 换句话说 `USD 1.00 + CNY 2.00 = 3.0`，
    而报表给它贴的 `currency` 是**当前配置 provider** 的币种（`api/llm.py`），
    于是那个 3.0 会被读成"3 美元"。修法不是换算汇率（那是产品决策），
    而是**分组返回 + 跨币种时拒绝给单一数字**：`cost` 为 None、
    `mixed_currency=True`，让调用方必须去读 `cost_by_currency`。
    """
    filters = []
    if user_id:
        filters.append(LLMCall.user_id == user_id)
    if since:
        filters.append(LLMCall.created_at >= since)
    if until:
        filters.append(LLMCall.created_at < until)

    key_map = {
        "scene": LLMCall.scene,
        "note": LLMCall.note_id,
        "model": LLMCall.model,
        "task": LLMCall.task,
    }

    def _base_columns():
        return [
            func.count().label("calls"),
            func.count(case((LLMCall.success.is_(False), 1))).label("failed_calls"),
            func.count(case((LLMCall.cost.is_not(None), 1))).label("cost_known_calls"),
            # ⚠️ `cost IS NULL` **不是一种状态，是两种**（2026-11-25，成本审计）：
            #
            # | 桶 | 判据 | 含义 |
            # |---|---|---|
            # | `cost_free_calls` | `cost IS NULL AND cached=1` | **设计如此**：命中响应缓存 = 没发请求 = 没花钱（`record_call` 把用量与 cost 都置 0/NULL） |
            # | `cost_unknown_calls` | `cost IS NULL AND cached IS NOT TRUE` | **真的算不出来**：价表里没有这个 `(provider, model)` |
            #
            # 不拆开时 `cost_known_calls / calls` 会被读成"价格完整性"，而真库
            # 2073 行 NULL 里有 **1144 行是缓存命中** ⇒ 报 47.8% 而真实完整性 76.6%，
            # 差 28.8pp。三个桶互斥且合起来等于 calls。
            func.count(case(((LLMCall.cost.is_(None)) & (LLMCall.cached.is_(True)), 1))).label("cost_free_calls"),
            func.count(case(((LLMCall.cost.is_(None)) & (LLMCall.cached.is_not(True)), 1))).label("cost_unknown_calls"),
            # 缓存命中单独计数：命中次数与"省下的 token"是判断缓存值不值得
            # 继续开下去的全部依据（阶段 4.7）
            func.count(case((LLMCall.cached.is_(True), 1))).label("cached_calls"),
            func.coalesce(func.sum(LLMCall.saved_tokens), 0).label("saved_tokens"),
            func.coalesce(func.sum(LLMCall.prompt_tokens), 0).label("prompt_tokens"),
            func.coalesce(func.sum(LLMCall.completion_tokens), 0).label("completion_tokens"),
            func.coalesce(func.sum(LLMCall.total_tokens), 0).label("total_tokens"),
            func.coalesce(func.sum(LLMCall.cached_tokens), 0).label("cached_tokens"),
            # ⚠️ 这里**没有** `sum(cost)` 了：金额必须按币种分组（见
            # `_cost_map`）。留一个"总和"列在旁边，下一个人一定会去用它。
        ]

    async def _cost_map(key_column) -> Dict[Any, Dict[str, float]]:
        """按 (分组键, currency) 求和的金额，返回 `{分组键: {币种: 金额}}`

        `key_column=None` 表示不分组的合计（此时返回的字典只有 `None` 这一个键）。
        只统计 `cost IS NOT NULL` 的行 —— 与 `cost_known_calls` 同一口径。
        这是**台账事实**；"未定价行值多少"由 `_estimate_unknown_rows` 另外算。
        """
        # 分组键统一取标签 `"key"`：取行值时用字符串取，而不是用表达式对象 ——
        # 表达式对象在不同方言下不一定能当映射键。
        columns = [key_column.label(KEY_LABEL)] if key_column is not None else []
        stmt = (
            select(
                *columns,
                LLMCall.currency.label("currency"),
                func.sum(LLMCall.cost).label("cost"),
            )
            .select_from(LLMCall)
            .where(*filters, LLMCall.cost.is_not(None))
            .group_by(*columns, LLMCall.currency)
        )
        out: Dict[Any, Dict[str, float]] = {}
        for row in (await db.execute(stmt)).all():
            mapping = row._mapping
            currency = mapping["currency"] or UNKNOWN_CURRENCY_LABEL
            bucket = out.setdefault(mapping.get(KEY_LABEL), {})
            bucket[currency] = bucket.get(currency, 0.0) + float(mapping["cost"] or 0.0)
        return {k: {cur: round(amount, 6) for cur, amount in bucket.items()} for k, bucket in out.items()}

    async def _estimate_unknown_rows(key_column) -> tuple[_UnknownCostEstimate, Dict[Any, _UnknownCostEstimate]]:
        """把 `cost IS NULL` 且**非缓存命中**的行按现有价表折算（P0-B）

        Returns:
            `(合计, {分组键: 分组})`。`key_column=None` 时第二个返回值是空字典。

        ## 为什么缓存命中行**不**参与

        它们的 `cost IS NULL` 是设计（`record_call` 在 `cached=True` 时把用量与金额
        一起置空），把它们喂进估算只会得到 "$0 + 算不出价" 两种噪声：
        前者把估算金额稀释成 0，后者把 `unpriced_calls` 撑大、让覆盖率失真。

        ## 为什么逐行算而不是分组算

        见 `summarize_usage` 的说明：时刻语义必须与 `record_call` 写入时逐字一致
        （按行自己的 `created_at` 判峰谷，且峰谷规则含法定节假日）。
        """
        columns = [key_column.label(KEY_LABEL)] if key_column is not None else []
        stmt = (
            select(
                *columns,
                LLMCall.provider.label("provider"),
                LLMCall.model.label("model"),
                LLMCall.prompt_tokens.label("prompt_tokens"),
                LLMCall.completion_tokens.label("completion_tokens"),
                LLMCall.cached_tokens.label("cached_tokens"),
                LLMCall.created_at.label("created_at"),
            )
            .select_from(LLMCall)
            .where(*filters, LLMCall.cost.is_(None), LLMCall.cached.is_not(True))
        )
        total = _UnknownCostEstimate()
        per_key: Dict[Any, _UnknownCostEstimate] = {}
        for row in (await db.execute(stmt)).all():
            mapping = row._mapping
            tokens = int(mapping["prompt_tokens"] or 0) + int(mapping["completion_tokens"] or 0)
            cost, currency = estimate_cost(
                prompt_tokens=mapping["prompt_tokens"],
                completion_tokens=mapping["completion_tokens"],
                cached_tokens=mapping["cached_tokens"],
                provider=mapping["provider"],
                model=mapping["model"],
                settings=settings,
                # 与 `record_call` 同一个时刻语义：这一行**当时**落在峰时还是谷时
                at=mapping["created_at"],
            )
            total.add(cost, currency, tokens, mapping["provider"], mapping["model"])
            if key_column is not None:
                per_key.setdefault(mapping[KEY_LABEL], _UnknownCostEstimate()).add(
                    cost, currency, tokens, mapping["provider"], mapping["model"]
                )
        return total, per_key

    def _attach_cost(
        row: Dict[str, Any],
        by_currency: Dict[str, float],
        estimated: Optional[_UnknownCostEstimate] = None,
    ) -> Dict[str, Any]:
        """把金额三件套 + 估算/闸字段贴到一行聚合结果上

        口径见 `_resolve_single_cost`；闸值 = 台账已知 + 未定价行估算（模块说明 §5）。
        """
        estimated = estimated or _UnknownCostEstimate()
        gate_by_currency = _merge_cost_maps(by_currency, estimated.by_currency)
        merged = dict(row)
        merged["cost_by_currency"] = by_currency
        merged["mixed_currency"] = len(by_currency) > 1
        merged["cost"] = _resolve_single_cost(by_currency)
        # ② 估算（只影响读侧；库里的 cost 一个字都不改）
        merged["cost_estimated_by_currency"] = dict(estimated.by_currency)
        merged["cost_estimated"] = _resolve_single_cost(estimated.by_currency)
        merged["unpriced_calls"] = estimated.unpriced_calls
        merged["unpriced_tokens"] = estimated.unpriced_tokens
        merged["unpriced_models"] = sorted(estimated.unpriced_models)
        # ③ 闸值：单币种时是一个数字；多币种时是 None（不许把两种币加起来）
        merged["cost_gate_by_currency"] = gate_by_currency
        merged["cost_gate"] = _resolve_single_cost(gate_by_currency)
        calls = int(merged.get("calls") or 0)
        # 覆盖率的分母是**调用数**，不是金额 —— 金额口径（单价差 50 倍）会让
        # "一笔便宜调用没价"与"一笔贵调用没价"看起来一样重，而这里问的是
        # "闸看得见多少比例的调用"。
        priced = max(calls - estimated.unpriced_calls, 0)
        merged["cost_coverage"] = round(priced / calls, 4) if calls else None
        # ④ `mixed_currency` 是**台账**的口径（对外契约不变）；闸自己的跨币种
        # 判据是 `cost_gate is None` 且确实有金额 —— 见 `check_quota`。
        merged["gate_mixed_currency"] = merged["cost_gate"] is None and bool(gate_by_currency)
        return merged

    # 分组键先算：它既是分组查询的列，也是金额分组查询的列。
    # `group_by` 不合法时**在这里就抛**，与改造前一样不碰数据库。
    key = None
    if group_by != "none":
        if group_by == "day":
            # SQLite 与 PostgreSQL 都能做的日粒度：把时间戳截到日期。
            # `func.date()` 在两边都可用，且不受时区设置影响（存的是 UTC）。
            key = func.date(LLMCall.created_at)
        else:
            column = key_map.get(group_by)
            if column is None:
                raise ValueError(f"不支持的 group_by={group_by!r}，可选：{', '.join(list(key_map) + ['day', 'none'])}")
            key = column

    totals_row = (await db.execute(select(*_base_columns()).select_from(LLMCall).where(*filters))).one()
    totals_cost = (await _cost_map(None)).get(None, {})
    totals_estimated, _ = await _estimate_unknown_rows(None)
    totals = _attach_cost(dict(totals_row._mapping), totals_cost, totals_estimated)

    groups: List[Dict[str, Any]] = []
    if key is not None:
        rows = (
            await db.execute(
                select(key.label(KEY_LABEL), *_base_columns())
                .select_from(LLMCall)
                .where(*filters)
                .group_by(key)
                .order_by(func.count().desc())
            )
        ).all()
        cost_by_key = await _cost_map(key)
        _, estimated_by_key = await _estimate_unknown_rows(key)
        groups = [
            _attach_cost(
                dict(r._mapping),
                cost_by_key.get(r._mapping[KEY_LABEL], {}),
                estimated_by_key.get(r._mapping[KEY_LABEL]),
            )
            for r in rows
        ]

    return {"totals": totals, "groups": groups}


def default_since(days: int = 30) -> datetime:
    """默认统计窗口：最近 N 天（UTC 起算）"""
    return datetime.now(timezone.utc) - timedelta(days=days)


# ---------------------------------------------------------------------------
# 配额（overhaul-plan 阶段 4.3）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class QuotaStatus:
    """当前用户在**当前业务日**内的配额状态

    Attributes:
        token_limit: 每日 token 上限；0 = 不限
        cost_limit: **配置的**每日金额上限；0 = 不限。它**不再**因"无法执行"被置 0
            （2026-11-25，成本审计）：一个字段两种语义（"不限" vs "配了但不生效"）
            让 `0` 变得不可读 —— 而 `api/llm.py` 一直把 0 解释成"不限"。
            "到底生效没有"这件事只由 `cost_enforceable` 表达。
        tokens_used: 已用 token
        cost_used: 已用金额 = **闸值**（台账已知 + 未定价行估算，见模块说明 §5）。
            出现多种币种时为 0.0（不跨币种相加），此时 `cost_enforceable=False`
        cost_estimated: `cost_used` 里**属于估算**的那部分（台账里没有这笔钱）
        cost_known: `cost_used` 里台账自己的部分 —— 两个数并列才说得清
            "闸拦的是一个有多少是猜的金额"
        unpriced_calls: 今日**连价都查不到**、因此没被算进 `cost_used` 的调用数
        unattributed_calls / unattributed_tokens: 今日**没有 `user_id`** 的调用数与
            token —— 它们可能属于任何人，所以对当前用户来说就是"闸的盲区"
        cost_coverage: 闸能覆盖的调用占比（`0.0`–`1.0`，`None` = 今天没有调用）。
            `1.0` 才意味着"金额上限真的覆盖了全部调用"
        cost_enforceable: 是否**真的**能按金额拦截。为 False 的**四种**原因：
            ① 价格未配置（配置的模型没有价）；② 今日有未定价行（`unpriced_calls>0`）；
            ③ 今日有未归属行（`unattributed_calls>0`）；④ 跨币种。
            前三种都只按 token 配额拦截，且**都会写进 reason**（不能静默失效）
        exceeded: 是否已超限
        reason: 超限/失效原因（中文，可直接展示给用户）
    """

    token_limit: int = 0
    cost_limit: float = 0.0
    tokens_used: int = 0
    cost_used: float = 0.0
    cost_known: float = 0.0
    cost_estimated: float = 0.0
    unpriced_calls: int = 0
    unattributed_calls: int = 0
    unattributed_tokens: int = 0
    cost_coverage: Optional[float] = None
    cost_enforceable: bool = True
    exceeded: bool = False
    reason: Optional[str] = None

    @property
    def unlimited(self) -> bool:
        return self.token_limit <= 0 and self.cost_limit <= 0

    @property
    def ratio(self) -> float:
        """用量占配额的比例（取两个维度里更大的那个）；不限时为 0"""
        ratios = []
        if self.token_limit > 0:
            ratios.append(self.tokens_used / self.token_limit)
        if self.cost_limit > 0 and self.cost_enforceable:
            ratios.append(self.cost_used / self.cost_limit)
        return max(ratios) if ratios else 0.0


class LLMQuotaExceeded(Exception):
    """配额耗尽 —— 拒绝发起这次 LLM 调用（阶段 4.3）

    ## 为什么是一个**有类型**的异常，而不是返回 None 或空字符串

    "配额用完了"必须与"模型答不出来"区分开：

    - 前者是**用户的账单状态**，应当提示"今天额度已用完，明天再来"；
    - 后者是**系统/模型问题**，应当提示"稍后重试"。

    如果这里返回一个空答案，用户看到的是"AI 什么都没说"，
    而真正的原因是额度用完了 —— 他会一直重试，每次都被拒，
    却永远得不到解释。这正是原则 P7（失败必须响亮）要防的形态。

    `code` 是**稳定错误码**（不随文案变化），供客户端判断；
    与 `main.py` 的 `{detail, error_code, request_id}` 契约一致。
    """

    code = "LLM_QUOTA_EXCEEDED"
    status_code = 429

    def __init__(self, status: QuotaStatus):
        self.status = status
        super().__init__(status.reason or "LLM 配额已用完")

    @property
    def detail(self) -> str:
        return self.status.reason or "LLM 配额已用完"


#: 已就"成本配额无法执行"告过警的配置组合（进程内去重，避免每次调用刷屏）
_COST_QUOTA_WARNED = False
#: 已就"跨币种导致金额上限无法执行"告过警（同上，另一个原因不能共用同一个开关：
#: 两者的修法完全不同 —— 一个要补单价，一个只能只用单一供应商）
_COST_QUOTA_MIXED_WARNED = False
#: 已就"今日有未归属/未定价的行，闸覆盖不到"告过警（2026-11-25，成本审计 P0-A/P0-B）
#:
#: 与上面两个分开：那个的修法是**接线**（补 `llm_context`）或**补价表**，
#: 而这两件事分别发生在别的模块与别的配置里 —— 共用开关会让告警刷不出来。
_COST_QUOTA_PARTIAL_WARNED = False


def reset_quota_warnings() -> None:
    """清空告警去重状态（测试用）"""
    global _COST_QUOTA_WARNED, _COST_QUOTA_MIXED_WARNED, _COST_QUOTA_PARTIAL_WARNED
    _COST_QUOTA_WARNED = False
    _COST_QUOTA_MIXED_WARNED = False
    _COST_QUOTA_PARTIAL_WARNED = False


async def check_quota(
    user_id: Optional[str],
    *,
    settings=None,
    session_factory=None,
) -> QuotaStatus:
    """查当前用户在**当前业务日**的配额状态

    ## 不限配额时**不碰数据库**

    默认配置是两项都为 0（不限），此时函数在第一行就返回 ——
    热路径上不产生任何查询。只有真的配了配额才会去统计用量，
    因此"没开这个功能"不会让每次 LLM 调用多一次 DB 往返。

    ## 闸值不是 `sum(cost)`，而是"已知 + 估算"（2026-11-25，成本审计）

    三个维度决定这个上限**到底能不能兑现**，每一个都必须能说出来：

    | 维度 | 判据 | 后果 |
    |---|---|---|
    | 价格未知 | `resolve_llm_price(当前配置).known is False` | `cost_enforceable=False` |
    | 有未定价行 | `totals["unpriced_calls"] > 0` | 同上（这些行**没被**算进金额） |
    | 有未归属行 | 今日 `user_id IS NULL` 的调用 > 0 | 同上（闸根本看不见它们） |
    | 跨币种 | 闸值合并后出现两种币 | 同上（不相加，也不假装是 0） |

    `cost_used` 取 `totals["cost_gate"]`（= 台账 `cost` 已知 + 未定价行按价表估算），
    而不是 `totals["cost"]`：后者对 `cost IS NULL` 的行贡献 0，于是"价格未知"
    在闸里等价于"没花钱" —— 实测形态是欠算 10 倍（P0-B）。

    ## 未归属行为什么会让上限失效（P0-A）

    `summarize_usage(user_id=...)` 只看得到**已归属**的行。真库 91.4% 的
    `llm_calls` 没有 `user_id`（`generate_questions` 曾经 1696/1696 全 NULL），
    于是"这个用户花了多少"只回答得出 24.6%。把 `cost_enforceable` 置 False
    并给出覆盖率，是**唯一**诚实的选项：上限还在生效，只是它保护的钱不完整，
    而"看起来在生效"正是这次审计要消灭的形态。

    ## 跨币种同样无法执行（2026-11 审计乙 P1-1）

    今日账本里同时有 USD 与 CNY 行时，闸值是 None（不相加）。
    这时若拿 0.0 去比上限，上限就成了"永远不触发"的摆设；若随便取一个币种去比，
    就会在错误的时间拦截。两者都不做：`cost_enforceable=False` + 一次 WARNING。

    ## 没有 user_id 时返回"不限"

    无法归属的调用（见 `record_call` 的说明）**不能**被配额拦住 ——
    按谁算都不知道。这是已知缺口，`current_context()` 没接线的调用点
    因此不受配额保护（这一条与上面"有未归属行 ⇒ 上限不生效"是同一件事的两面）。
    """
    if not user_id:
        return QuotaStatus()

    if settings is None:
        from ..config import get_settings

        settings = get_settings()

    token_limit = int(getattr(settings, "llm_daily_token_quota", 0) or 0)
    cost_limit = float(getattr(settings, "llm_daily_cost_quota", 0) or 0)
    if token_limit <= 0 and cost_limit <= 0:
        return QuotaStatus()

    provider, model = configured_provider_and_model(settings)
    price_configured = resolve_llm_price(provider, model, settings).known

    cost_enforceable = True
    if cost_limit > 0 and not price_configured:
        global _COST_QUOTA_WARNED
        cost_enforceable = False
        if not _COST_QUOTA_WARNED:
            _COST_QUOTA_WARNED = True
            logger.warning(
                "配置了 llm_daily_cost_quota=%.2f 但金额算不出来"
                "（既没有显式单价 llm_price_*，默认价表里也没有 (%r, %r)）——"
                "金额上限**无法执行**，本次只按 token 配额拦截。"
                "要么补上单价或价表，要么把这个上限设为 0，不要留一个静默失效的保护。",
                cost_limit,
                provider,
                model,
            )

    from ..utils.timeutil import today_start_utc

    if session_factory is None:
        from ..database import get_session_factory

        session_factory = get_session_factory()

    since = today_start_utc()
    async with session_factory() as db:
        usage = await summarize_usage(
            db,
            user_id=user_id,
            since=since,
            group_by="none",
            settings=settings,
        )
        # 未归属行：它们可能属于任何人，所以对**这个**用户来说就是闸的盲区
        unattributed_calls, unattributed_tokens = await _unattributed_totals(db, since=since)
    totals = usage["totals"]
    tokens_used = int(totals.get("total_tokens") or 0)

    # 闸值：台账已知 + 未定价行估算（口径见 summarize_usage 与模块说明 §5）
    cost_gate = totals.get("cost_gate")
    cost_enforceable_breakdown: List[str] = []

    # 未定价行：价表里查不到价 —— 这些行**没被**算进 cost_used，必须说出来
    unpriced_calls = int(totals.get("unpriced_calls") or 0)
    if cost_limit > 0 and unpriced_calls > 0:
        cost_enforceable = False
        cost_enforceable_breakdown.append(
            f"{unpriced_calls} 笔调用算不出金额"
            f"（{', '.join(totals.get('unpriced_models') or []) or '模型未定价'}，"
            f"共 {int(totals.get('unpriced_tokens') or 0)} tokens）"
        )

    if cost_limit > 0 and unattributed_calls > 0:
        cost_enforceable = False
        cost_enforceable_breakdown.append(
            f"{unattributed_calls} 笔调用没有 user_id（{unattributed_tokens} tokens），闸看不见它们"
        )

    # 跨币种：闸值是 None（口径见 summarize_usage）。金额上限此时无法执行 ——
    # 与"价格未知"同一处理方式，但原因不同，所以单独说一次。
    gate_mixed_currency = bool(totals.get("gate_mixed_currency"))
    if gate_mixed_currency and cost_limit > 0:
        global _COST_QUOTA_MIXED_WARNED
        cost_enforceable = False
        cost_enforceable_breakdown.append("金额跨币种，不能相加")
        if not _COST_QUOTA_MIXED_WARNED:
            _COST_QUOTA_MIXED_WARNED = True
            breakdown = "、".join(
                f"{currency} {amount:.4f}"
                for currency, amount in sorted((totals.get("cost_gate_by_currency") or {}).items())
            )
            logger.warning(
                "配置了 llm_daily_cost_quota=%.2f，但今日账本里有多种币种的花费（%s）——"
                "**跨币种不相加**（不做汇率换算），金额上限无法执行，本次只按 token 配额拦截。"
                "要么把供应商固定为一个，要么把这个上限设为 0。",
                cost_limit,
                breakdown,
            )

    # 覆盖率：闸能看见的调用 / 全部调用（未归属的行也算进分母 —— 它们可能是我的钱）
    visible_calls = int(totals.get("calls") or 0)
    all_calls = visible_calls + unattributed_calls
    priced_calls = max(visible_calls - unpriced_calls, 0)
    cost_coverage: Optional[float] = round(priced_calls / all_calls, 4) if all_calls else None

    if cost_limit > 0 and cost_coverage is not None and cost_coverage < 1.0:
        cost_enforceable = False
        global _COST_QUOTA_PARTIAL_WARNED
        if not _COST_QUOTA_PARTIAL_WARNED:
            _COST_QUOTA_PARTIAL_WARNED = True
            logger.warning(
                "配置了 llm_daily_cost_quota=%.2f，但闸只覆盖今日 %.1f%% 的调用（%d/%d 笔可定价）"
                "—— %s。金额上限**不完整**，已标记为不可执行；"
                "修法：调用点补 `llm_context(user_id=…)`、价表补齐 `(provider, model)`。",
                cost_limit,
                cost_coverage * 100,
                priced_calls,
                all_calls,
                "；".join(cost_enforceable_breakdown) or "原因未明",
            )

    cost_used = float(cost_gate or 0.0)
    cost_known = float(totals.get("cost") or 0.0)
    cost_estimated = float(totals.get("cost_estimated") or 0.0)

    reasons = []
    if token_limit > 0 and tokens_used >= token_limit:
        reasons.append(f"今日 token 已用 {tokens_used}/{token_limit}")
    if cost_enforceable and cost_limit > 0 and cost_used >= cost_limit:
        reasons.append(f"今日花费已用 {cost_used:.4f}/{cost_limit:.2f}")
    # 失效原因**不超限也要说**：静默失效正是这次审计要消灭的形态。
    # 只在配了金额上限时才提（没配就没有"金额闸"这回事）。
    if cost_limit > 0 and not cost_enforceable:
        detail = "；".join(cost_enforceable_breakdown) or "原因见日志"
        why = f"今日金额上限未生效（{detail}）"
        if token_limit <= 0:
            why += "，且未配置 token 上限 ⇒ 今日没有任何配额在拦截"
        reasons.append(why)
    if cost_limit > 0 and cost_coverage is not None and cost_coverage < 1.0:
        reasons.append(f"金额上限只覆盖 {cost_coverage * 100:.1f}% 的调用")

    exceeded = (token_limit > 0 and tokens_used >= token_limit) or (
        cost_enforceable and cost_limit > 0 and cost_used >= cost_limit
    )

    status = QuotaStatus(
        token_limit=token_limit,
        # ⚠️ 一律回配置值（2026-11-25）：置 0 会让"配了但不生效"与"没配"长得一样，
        # 而 api/llm.py 明写"0 = 不限"。生效与否只由 cost_enforceable 表达。
        cost_limit=cost_limit,
        tokens_used=tokens_used,
        cost_used=cost_used,
        cost_known=cost_known,
        cost_estimated=cost_estimated,
        unpriced_calls=unpriced_calls,
        unattributed_calls=unattributed_calls,
        unattributed_tokens=unattributed_tokens,
        cost_coverage=cost_coverage,
        cost_enforceable=cost_enforceable,
        exceeded=exceeded,
        reason=None,
    )
    if not reasons:
        return status

    text = "；".join(reasons)
    if exceeded:
        text += "。配额按北京时间的自然日重置，明天可继续使用。"

    return replace(status, reason=text)


__all__ = [
    "ERROR_MAX_LEN",
    "LLMContext",
    "LLMQuotaExceeded",
    "QuotaStatus",
    "UNKNOWN_CURRENCY_LABEL",
    "call_sequence",
    "check_quota",
    "current_context",
    "default_since",
    "estimate_cost",
    "latest_calls",
    "llm_context",
    "purge_old_calls",
    "record_call",
    "reset_price_tier_warnings",
    "reset_quota_warnings",
    "summarize_usage",
]
