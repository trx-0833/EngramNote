"""阶段 4.2：LLM 调用记账测试

## 这份测试要证明什么

记账的价值全部在于**它是否可信**。一个会漏记、会记错、或者把"不知道"
记成 0 的账本，比没有账本更糟 —— 因为人会拿它做决定。所以这里盯的不是
"函数能跑通"，而是四类**会骗人**的失败：

| 骗法 | 后果 | 对应测试 |
|---|---|---|
| 失败的调用不记账 | 重试风暴最烧钱，却看不见 | `test_failed_call_is_recorded` |
| 没配价格时记 0 | "没配价格"与"完全免费"分不开 | `test_missing_price_records_null_not_zero` |
| 记账挂在调用方事务上 | 业务回滚 → 已花的钱凭空消失 | `test_recording_survives_caller_rollback` |
| 记账失败把调用搞挂 | 账本写不进去，用户却答不了题 | `test_record_failure_never_raises` |

另外还要证明**上下文只在声明的范围内生效**（`contextvars` 的隔离性），
否则一个用户的调用会被算到另一个用户头上 —— 那是账本最严重的错误。
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models.llm_call import LLMCall
from app.models.user import User
from app.services import llm_accounting_service as acc
from app.services.llm_accounting_service import (
    LLMContext,
    current_context,
    estimate_cost,
    llm_context,
    record_call,
    summarize_usage,
)

NOW = datetime(2026, 9, 11, 9, 0, tzinfo=timezone.utc)
"""⚠️ 仅作**参照说明**用，不要拿它构造查询窗口

它曾是 `test_time_window_is_half_open` 的窗口基准，结果把那条用例变成了
定时炸弹（机器时钟一旦超过 `NOW+1d` 就必然失败，而失败原因与被测性质无关）。
窗口一律以**行自己的 `created_at`** 为基准构造。
"""


class _Settings:
    """配置桩（价格按需给，默认**不配** —— 那才是默认状态）

    `hit_price` 默认 0.0 = **没配命中价**（与真实 `Settings` 的默认值一致）：
    此时命中部分按未命中价计 ⇒ 上界 + WARNING。显式配置**没有**峰谷分时
    （不暴露 `llm_price_*_offpeak_*` 这种字段），所以桩里也没有。
    """

    def __init__(self, in_price=0.0, out_price=0.0, currency="CNY", hit_price=0.0):
        self.llm_price_input_per_1m = in_price
        self.llm_price_output_per_1m = out_price
        self.llm_price_currency = currency
        self.llm_price_cache_hit_per_1m = hit_price


# ---------------------------------------------------------------------------
# 时钟夹具（峰谷分时上线后，凡断言绝对金额的用例都必须钉死时钟）
# ---------------------------------------------------------------------------


class _FrozenDatetime(datetime):
    """`datetime` 的冻结替身：`now()` 恒返回**同一个**时刻

    ## 为什么必须这么做（而不是"挑一个恰好在谷时跑的时刻"）

    `record_call` 在 2026-11-23 之后按**记账时刻**分峰谷取价，于是任何
    "断言绝对金额 + 真的走 `record_call`" 的用例都会**随运行时间变红/变绿**：
    同一个 $2.73 在 UTC 02:00 是峰时正确值，在 UTC 05:00 就该是 $1.365。
    这类用例是最坏的一种：它不检查被测性质，只检查"你今天几点跑 pytest"。

    本仓库已经因同类定时炸弹吃过一次亏（见文件顶部 `NOW` 的注释），
    所以这里用替身把时刻固定住，而不是靠"此刻大概是峰时"的运气。

    替身而不是引入 `freezegun`：多一个依赖只为了替换一个 `now()`，
    而替换 `acc.datetime` 这一件事等价于 `monkeypatch` 一行。
    """

    #: 当前被冻结的时刻（由 `freeze_clock_at` 写，`now()` 读）
    frozen: datetime = datetime(2026, 11, 23, 2, 0, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):  # noqa: ANN001, ANN206 - 与 `datetime.now` 同签名
        return cls.frozen if tz is not None else cls.frozen.replace(tzinfo=None)


@pytest.fixture
def freeze_clock_at(monkeypatch):
    """把 `llm_accounting_service` 里的 `datetime.now()` 钉在给定时刻

    用法::

        freeze_clock_at(PEAK_MON_0200_UTC)   # 让 record_call 按峰时计价
        freeze_clock_at(OFFPEAK_MON_0500_UTC)

    只影响被测模块的 `datetime` 名字，不动全局时钟（其它模块不受影响）。
    """

    def _freeze(at: datetime) -> datetime:
        _FrozenDatetime.frozen = at
        monkeypatch.setattr(acc, "datetime", _FrozenDatetime)
        return at

    return _freeze


# ---------------------------------------------------------------------------
# 上下文
# ---------------------------------------------------------------------------


class TestContext:
    def test_default_context_is_empty(self):
        """没人声明过时是全空，而不是抛错 —— 漏接线不该让调用失败"""
        ctx = current_context()
        assert ctx.user_id is None and ctx.note_id is None and ctx.task is None

    def test_scope_is_restored_after_exit(self):
        with llm_context(user_id="u1", note_id="n1", task="t1"):
            ctx = current_context()
            assert (ctx.user_id, ctx.note_id, ctx.task) == ("u1", "n1", "t1")
        assert current_context().user_id is None

    def test_nested_context_inherits_and_overrides(self):
        """★ 嵌套时只覆盖声明了的字段

        这让"整个任务属于谁"与"这一步属于哪篇笔记"可以分开声明，
        否则每个内层调用点都要把三个字段重抄一遍 —— 抄漏一个就等于漏记一个维度。
        """
        with llm_context(user_id="u1", task="understand_note"):
            with llm_context(note_id="n1"):
                ctx = current_context()
                assert (ctx.user_id, ctx.note_id, ctx.task) == ("u1", "n1", "understand_note")
            # 内层退出后 note_id 必须回到外层的样子
            assert current_context().note_id is None
            assert current_context().user_id == "u1"

    def test_exception_still_restores(self):
        with pytest.raises(RuntimeError):
            with llm_context(user_id="u1"):
                raise RuntimeError("boom")
        assert current_context().user_id is None

    def test_explicit_context_argument_wins(self):
        with llm_context(user_id="outer"):
            ctx = current_context()
            assert ctx.user_id == "outer"
        # 显式传 context 时不看环境
        assert LLMContext(user_id="explicit").user_id == "explicit"


# ---------------------------------------------------------------------------
# 价格与成本
# ---------------------------------------------------------------------------


class TestCost:
    def test_unpriced_records_none_not_zero(self):
        """★ 没配价格 → None（"不知道"），不是 0（"免费"）

        这是整个记账里最容易做错、后果也最隐蔽的一处：报表上 0 元看起来
        像个正常数字，于是没人会去查为什么。
        """
        cost, currency = estimate_cost(
            prompt_tokens=1000,
            completion_tokens=500,
            settings=_Settings(),
        )
        assert cost is None
        assert currency is None

    def test_partial_price_configuration_is_still_unknown(self):
        """只配了输入价也要算"不知道"—— 半套价格算出来的数字是错的"""
        cost, _ = estimate_cost(
            prompt_tokens=1000,
            completion_tokens=500,
            settings=_Settings(in_price=2.0, out_price=0.0),
        )
        assert cost is None

    def test_cost_is_per_million_tokens(self):
        """单位是**每 100 万 token** —— 与供应商报价单一致，避免点错三位小数"""
        cost, currency = estimate_cost(
            prompt_tokens=1_000_000,
            completion_tokens=1_000_000,
            settings=_Settings(in_price=2.0, out_price=8.0),
        )
        assert cost == pytest.approx(10.0)
        assert currency == "CNY"

    def test_missing_tokens_count_as_zero_not_unknown(self):
        """token 数缺失按 0 计（调用本身有价格，只是用量没报）"""
        cost, _ = estimate_cost(
            prompt_tokens=None,
            completion_tokens=None,
            settings=_Settings(in_price=2.0, out_price=8.0),
        )
        assert cost == 0.0


class TestDefaultPriceTable:
    """★ A4：默认价表（P1-8 的第一处漏）

    改造前 `llm_price_*` 默认 0.0 ⇒ 真库 `cost` **2067/2067 全 NULL**
    ⇒ `llm_daily_cost_quota` 形同虚设。补的方式必须是"可复核的默认值"：

    - 每一条都带**来源 URL 与取证日期**；
    - 显式配置仍然覆盖它（自建网关/折扣价必须能盖掉）；
    - 表里没有的模型 ⇒ **仍然 NULL**（记错价比记 NULL 更坏）。
    """

    def test_known_model_is_priced_from_the_table(self):
        cost, currency = estimate_cost(
            prompt_tokens=1_000_000,
            completion_tokens=0,
            provider="deepseek",
            model="deepseek-v4.1-flash",
            settings=_Settings(),  # 什么都没配
        )
        # 0.30 USD/M（峰时，2026-11-22 牌价）
        assert cost == pytest.approx(0.30)
        assert currency == "USD", "DeepSeek 官方牌价是 USD，不是 CNY"

    def test_unknown_model_stays_null(self):
        """★ 表里没有的模型 ⇒ NULL（**不按 provider 兜底**）

        Flash 与 Pro 的价差一个数量级；按 provider 兜底会把贵的模型按便宜价记账，
        那是"记错价"，比"不知道价格"更坏。
        """
        cost, currency = estimate_cost(
            prompt_tokens=1_000_000,
            completion_tokens=0,
            provider="deepseek",
            model="deepseek-some-new-model",
            settings=_Settings(),
        )
        assert cost is None
        assert currency is None

    def test_free_model_is_known_zero(self):
        """★ 免费模型的 0 是**已知价**，不是"未知"

        `glm-4.7-flash` 在官方价格页上写着"免费"。把已知的 0 记成 NULL 会让
        `cost_known_calls` 少算这些行，于是"有多少调用是算不清钱的"这个数字失真。
        """
        cost, currency = estimate_cost(
            prompt_tokens=1_000_000,
            completion_tokens=1_000_000,
            provider="glm",
            model="glm-4.7-flash",
            settings=_Settings(),
        )
        assert cost == 0.0
        assert currency == "CNY"

    def test_explicit_config_overrides_the_table(self):
        """★ 显式配置必须盖掉价表（自建网关/折扣价/代金券）"""
        cost, currency = estimate_cost(
            prompt_tokens=1_000_000,
            completion_tokens=0,
            provider="deepseek",
            model="deepseek-v4.1-flash",
            settings=_Settings(in_price=99.0, out_price=99.0),
        )
        assert cost == pytest.approx(99.0)
        assert currency == "CNY"

    def test_partial_explicit_config_falls_through_to_the_table(self):
        """只配了输入价 ⇒ 不算"显式配置"，继续按价表解析

        与改造前的 `test_partial_price_configuration_is_still_unknown` 一致：
        半套单价算出来的数字是错的。区别只是现在还有价表这一层可以兜。
        """
        cost, currency = estimate_cost(
            prompt_tokens=1_000_000,
            completion_tokens=0,
            provider="deepseek",
            model="deepseek-v4.1-flash",
            settings=_Settings(in_price=99.0, out_price=0.0),
        )
        assert cost == pytest.approx(0.30)
        assert currency == "USD"

    def test_table_entries_are_traceable(self):
        """★ 每一条价都必须能追到来源 URL + 取证日期 + 计价口径

        没有这三样，它就是"凭空出现的数字"—— 而错误的价格会被当真，
        比 NULL 更坏（配置注释里写着的原因）。

        命中档（`cache_hit_per_1m`）同样是价：要么是**已知的数**（可以拿来计价），
        要么是 **None**（没公布 ⇒ 降级成上界）。它不许是"顺手填的近似值"，
        所以这里连它的两条硬约束一起钉：非负、且**不高于未命中价**
        （命中最贵的解释也不该比 miss 贵 —— 高过它基本只有"两列抄反了"这一种成因）。

        谷时档（`off_peak`）加进来之后，同样的两条约束要在**谷时**那三个价上
        再钉一遍：命中价不许高于谷时未命中价，且谷时价不许高于峰时价
        （"谷时"若比峰时贵，那说明整块填串了 —— 而金额会照样算得出来）。
        """
        from app.config import LLM_DEFAULT_PRICE_TABLE

        assert LLM_DEFAULT_PRICE_TABLE, "价表不能是空的"
        for (provider, model), entry in LLM_DEFAULT_PRICE_TABLE.items():
            assert entry.provider == provider and entry.model == model, "键与条目不一致"
            assert entry.source_url.startswith("https://"), f"{model} 缺少可复核的来源 URL"
            assert entry.checked_at, f"{model} 缺少取证日期"
            assert entry.currency in ("CNY", "USD"), f"{model} 的币种不规范"
            assert entry.note, f"{model} 缺少计价口径说明（峰谷/免费/分档）"
            assert entry.input_per_1m >= 0 and entry.output_per_1m >= 0
            if entry.cache_hit_per_1m is not None:
                assert entry.cache_hit_per_1m >= 0, f"{model} 的命中价不能是负数"
                assert entry.cache_hit_per_1m <= entry.input_per_1m, (
                    f"{model} 的命中价 {entry.cache_hit_per_1m} 高于未命中价 {entry.input_per_1m} —— "
                    "看是不是把两列抄反了"
                )
            if entry.off_peak is None:
                continue
            off = entry.off_peak
            assert off.input_per_1m >= 0 and off.output_per_1m >= 0, f"{model} 的谷时价不能是负数"
            assert off.input_per_1m <= entry.input_per_1m, f"{model} 的谷时输入价高于峰时输入价 —— 两档填串了"
            assert off.output_per_1m <= entry.output_per_1m, f"{model} 的谷时输出价高于峰时输出价"
            if off.cache_hit_per_1m is not None:
                assert off.cache_hit_per_1m >= 0, f"{model} 的谷时命中价不能是负数"
                assert off.cache_hit_per_1m <= off.input_per_1m, (
                    f"{model} 的谷时命中价 {off.cache_hit_per_1m} 高于谷时未命中价 {off.input_per_1m}"
                )

    def test_time_tier_is_a_vendor_fact_not_a_copy_of_peak(self):
        """★ 没有谷时价的供应商必须写 `None`，**不许**填一份与峰时相同的副本

        判据：有没有"时间"这一维是**供应商的事实**。填等值副本在金额上恒等，
        所以不会当场报错 —— 但它断言了另一件事（"官方有峰谷、只是同价"），
        而到今天没有任何一家是这样。用 `None` 表达"没有这一维"，
        之后"这个模型的 cost 为什么会有时间维度"这个问题就不会被提出来。

        DeepSeek 官方页确实有峰谷两档（这是它被加进价表的原因），智谱没有。
        """
        from app.config import LLM_DEFAULT_PRICE_TABLE

        assert LLM_DEFAULT_PRICE_TABLE[("deepseek", "deepseek-v4.1-flash")].off_peak is not None
        assert LLM_DEFAULT_PRICE_TABLE[("deepseek", "deepseek-v4-pro")].off_peak is not None
        assert LLM_DEFAULT_PRICE_TABLE[("glm", "glm-4.7-flash")].off_peak is None
        assert LLM_DEFAULT_PRICE_TABLE[("glm", "glm-4.7-flashx")].off_peak is None

    def test_deepseek_offpeak_is_exactly_half(self):
        """★ 谷时 = 峰时的**一半**（厂商原文 "Off-peak rates are half of the peak rates"）

        这三个数字是拿去和账单对账的锚点，必须逐个钉住；只断言"谷时更便宜"
        会让一次抄错（例如把命中价填成 output 价）悄悄过关。
        """
        from app.config import LLM_DEFAULT_PRICE_TABLE

        flash = LLM_DEFAULT_PRICE_TABLE[("deepseek", "deepseek-v4.1-flash")]
        assert (flash.input_per_1m, flash.output_per_1m, flash.cache_hit_per_1m) == (0.30, 1.20, 0.006)
        assert flash.off_peak is not None
        assert (flash.off_peak.input_per_1m, flash.off_peak.output_per_1m, flash.off_peak.cache_hit_per_1m) == (
            0.15,
            0.60,
            0.003,
        )

        pro = LLM_DEFAULT_PRICE_TABLE[("deepseek", "deepseek-v4-pro")]
        assert (pro.input_per_1m, pro.output_per_1m, pro.cache_hit_per_1m) == (1.32, 3.96, 0.044)
        assert pro.off_peak is not None
        assert (pro.off_peak.input_per_1m, pro.off_peak.output_per_1m, pro.off_peak.cache_hit_per_1m) == (
            0.66,
            1.98,
            0.022,
        )


# ---------------------------------------------------------------------------
# 命中/未命中两档计价（2026-11-23，审计乙 P1-2）
# ---------------------------------------------------------------------------


class TestCacheHitTierPricing:
    """★ `cached_tokens` 必须参与计价（P1-2）

    改造前：`cost = prompt_tokens × 未命中价 + completion × 输出价`，
    `cached_tokens` 只落库、**不参与**。而 DeepSeek 命中档 `$0.006/M` 是未命中档
    `$0.30/M` 的 **1/50**（官方页面 `1M INPUT TOKENS (CACHE HIT)` 行）⇒
    账本记下的不是"花了多少"，而是"全 miss × 峰时"的**上界**，且缓存越有效错得越多。

    货币单位一律 USD（DeepSeek 官方牌价），金额按**分**对齐：这里的每条断言都是
    一个可以拿去和账单对的绝对数字，不是"比之前小"。
    """

    DS = {"provider": "deepseek", "model": "deepseek-v4.1-flash"}

    def test_all_miss(self):
        """全未命中：10M prompt @ $0.30/M = **$3.00**"""
        cost, currency = estimate_cost(
            prompt_tokens=10_000_000,
            completion_tokens=0,
            cached_tokens=0,
            settings=_Settings(),
            **self.DS,
        )
        assert (cost, currency) == (3.0, "USD")

    def test_all_hit_is_exactly_fifty_times_cheaper(self):
        """全命中：10M prompt @ $0.006/M = **$0.06**；未命中是 $3.00 ⇒ 正好 50 倍"""
        cost, currency = estimate_cost(
            prompt_tokens=10_000_000,
            completion_tokens=0,
            cached_tokens=10_000_000,
            settings=_Settings(),
            **self.DS,
        )
        assert (cost, currency) == (0.06, "USD")

        miss_cost, _ = estimate_cost(
            prompt_tokens=10_000_000,
            completion_tokens=0,
            cached_tokens=0,
            settings=_Settings(),
            **self.DS,
        )
        assert miss_cost / cost == pytest.approx(50.0), "命中档必须是未命中档的 1/50"

    def test_mixed(self):
        """混合：5M 未命中 + 5M 命中 + 1M 输出 = 1.50 + 0.03 + 1.20 = **$2.73**

        同一个 usage 在旧口径下是 3.00 + 1.20 = **$4.20** —— 差 $1.47，
        这就是"记上界"的量。两个数字都在这里钉住：少算和多算都会红。
        """
        cost, currency = estimate_cost(
            prompt_tokens=10_000_000,
            completion_tokens=1_000_000,
            cached_tokens=5_000_000,
            settings=_Settings(),
            **self.DS,
        )
        assert (cost, currency) == (2.73, "USD")

        legacy, _ = estimate_cost(
            prompt_tokens=10_000_000,
            completion_tokens=1_000_000,
            cached_tokens=0,
            settings=_Settings(),
            **self.DS,
        )
        assert legacy == 4.2, "旧口径（全部按未命中价）"
        assert legacy - cost == pytest.approx(1.47)

    def test_pro_model_has_its_own_hit_tier(self):
        """同一页另一行：`deepseek-v4-pro` 命中档 $0.044/M（不是 Flash 的 0.006）

        命中价也挂在**模型**上，跟未命中价一样的道理：按供应商兜底就是记错价。
        """
        cost, _ = estimate_cost(
            prompt_tokens=1_000_000,
            completion_tokens=0,
            cached_tokens=1_000_000,
            provider="deepseek",
            model="deepseek-v4-pro",
            settings=_Settings(),
        )
        assert cost == pytest.approx(0.044)

    def test_glm_hit_tier_is_published_and_used(self):
        """GLM-4.7-FlashX 的「缓存命中」列写着 0.1 元/百万 ⇒ 必须用 0.1，别用 0.5"""
        cost, currency = estimate_cost(
            prompt_tokens=1_000_000,
            completion_tokens=0,
            cached_tokens=1_000_000,
            provider="glm",
            model="glm-4.7-flashx",
            settings=_Settings(),
        )
        assert (cost, currency) == (0.1, "CNY")

    def test_free_model_hit_tier_is_known_zero(self):
        """免费模型的命中价 0 是**已知的 0**（官方写「免费」），与"没公布"不是一回事"""
        from app.config import resolve_llm_price

        cost, currency = estimate_cost(
            prompt_tokens=1_000_000,
            completion_tokens=0,
            cached_tokens=1_000_000,
            provider="glm",
            model="glm-4.7-flash",
            settings=_Settings(),
        )
        assert (cost, currency) == (0.0, "CNY")
        assert resolve_llm_price("glm", "glm-4.7-flash", _Settings()).cache_hit_known is True


class TestCacheHitDegradation:
    """★ 没有命中价时**怎么算**：明确降级，不是猜一个数

    两种来源都没有命中价这一项：

    1. **显式配置**（`llm_price_input/output_per_1m`）—— 还没有这项 knob；
    2. **价表里那一档是 `None`** —— 供应商写「不支持缓存」，或这一版表没取到。

    期望行为（可断言的具体行为，不是"大概对"）：

        命中部分按**未命中价**计 ⇒ `未命中价 × prompt_tokens`（= 老口径的值）
        ⇒ 成本是**上界**；并打一次 WARNING（同一 `(provider, model)` 只一次）

    两条禁令各有对应的反例断言：
    - **不许拿 0 当命中价**（命中部分会变免费 ⇒ 成本偏小甚至为 0）；
    - **不许假装有折扣**（除了官方给的，别的都按原价算）。
    """

    def test_explicit_config_degrades_to_miss_price(self, caplog):
        """显式配置没有命中价 ⇒ 命中部分按未命中价（2.0/M），不是 0、不是半价"""
        acc.reset_price_tier_warnings()
        with caplog.at_level(logging.WARNING, logger="app.services.llm_accounting_service"):
            cost, currency = estimate_cost(
                prompt_tokens=1_000_000,
                completion_tokens=0,
                cached_tokens=500_000,
                settings=_Settings(in_price=2.0, out_price=8.0),
            )

        assert (cost, currency) == (2.0, "CNY"), "降级后的值就是老口径的值（上界）"
        assert cost != 1.0, "拿 0 当命中价会把 500k 命中算成免费 —— 那是假装有折扣"
        messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("上界" in m for m in messages), f"降级必须说出来，实际日志: {messages}"

    def test_table_entry_without_hit_price_degrades_and_warns_once(self, caplog, monkeypatch):
        """价表里 `cache_hit_per_1m=None` 的条目：同样的降级；告警按 (provider, model) 去重

        这里的条目是**合成夹具**（`example.invalid`）：真实的三家都已取到命中价，
        而"供应商没公布"这条路今天在真表里没有代表 —— 没有它，降级分支就只能靠
        读代码相信。用 `monkeypatch.setitem` 是为了**不污染**全局价表。
        """
        from app.config import LLM_DEFAULT_PRICE_TABLE, LLMPriceEntry

        acc.reset_price_tier_warnings()
        monkeypatch.setitem(
            LLM_DEFAULT_PRICE_TABLE,
            ("vendor-x", "model-y"),
            LLMPriceEntry(
                provider="vendor-x",
                model="model-y",
                input_per_1m=3.0,
                output_per_1m=9.0,
                currency="CNY",
                source_url="https://example.invalid/pricing",
                checked_at="2026-11-23",
                note="合成条目：该供应商没有公布命中价（测试夹具）",
            ),
        )

        with caplog.at_level(logging.WARNING, logger="app.services.llm_accounting_service"):
            first, _ = estimate_cost(
                prompt_tokens=1_000_000,
                completion_tokens=0,
                cached_tokens=400_000,
                provider="vendor-x",
                model="model-y",
                settings=_Settings(),
            )
            second, _ = estimate_cost(
                prompt_tokens=1_000_000,
                completion_tokens=0,
                cached_tokens=400_000,
                provider="vendor-x",
                model="model-y",
                settings=_Settings(),
            )

        assert first == second == 3.0, "命中 400k 也按 3.0/M 计 ⇒ 1M × 3.0"
        warns = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(warns) == 1, f"同一 (provider, model) 只该告警一次，实际 {len(warns)} 条"

    def test_no_warning_when_nothing_was_cached(self, caplog):
        """没有命中就不是降级，是**精确值** —— 别拿告警把日志变成噪音"""
        acc.reset_price_tier_warnings()
        with caplog.at_level(logging.WARNING, logger="app.services.llm_accounting_service"):
            cost, _ = estimate_cost(
                prompt_tokens=1_000_000,
                completion_tokens=0,
                cached_tokens=0,
                settings=_Settings(in_price=2.0, out_price=8.0),
            )
        assert cost == 2.0
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


class TestCacheHitDirtyData:
    """★ 脏数据不许算出**负数**

    `cached_tokens > prompt_tokens` 在正规供应商那里不该出现，但账本会被代理、
    自建网关、字段改名喂进任何东西。负金额比偏高更危险：配额会读成
    "还有很多额度"，报表会显示一个负花费 —— 而两者都不会报错。
    """

    def test_cached_greater_than_prompt_is_clamped(self):
        """命中上限 = prompt ⇒ 这一笔全按命中价（$0.006），**不是**负成本"""
        cost, _ = estimate_cost(
            prompt_tokens=1_000_000,
            completion_tokens=0,
            cached_tokens=3_000_000,
            provider="deepseek",
            model="deepseek-v4.1-flash",
            settings=_Settings(),
        )
        assert cost == pytest.approx(0.006)
        assert cost >= 0

    def test_negative_cached_tokens_count_as_zero(self):
        cost, _ = estimate_cost(
            prompt_tokens=1_000_000,
            completion_tokens=0,
            cached_tokens=-5,
            provider="deepseek",
            model="deepseek-v4.1-flash",
            settings=_Settings(),
        )
        assert cost == pytest.approx(0.30)

    def test_negative_prompt_tokens_count_as_zero(self):
        cost, _ = estimate_cost(
            prompt_tokens=-1_000,
            completion_tokens=0,
            cached_tokens=0,
            provider="deepseek",
            model="deepseek-v4.1-flash",
            settings=_Settings(),
        )
        assert cost == 0.0

    def test_split_helper_is_non_negative_and_conserving(self):
        """判据层（`_billable_prompt_split`）：两段都 ≥ 0，且和恒等于 prompt"""
        for prompt, cached in [(1000, 800), (1000, 3000), (1000, -7), (None, 5), (0, 0), (5, 5)]:
            miss, hit = acc._billable_prompt_split(prompt, cached)
            assert miss >= 0 and hit >= 0, f"prompt={prompt} cached={cached} → ({miss}, {hit})"
            assert miss + hit == max(int(prompt or 0), 0)


class TestNoCacheHitMatchesLegacyFormula:
    """★ 防回归：**没有命中**时 `cost` 与分档前**逐字一致**

    分档改造的授权范围是"有命中才变"。若连没有命中的行也变了，
    历史报表就失去可比性，而"数字变了但没人知道为什么"是最难查的一类回归。
    所以这里把**改造前的表达式照抄一遍**（不是复述新实现），逐值比较：

        legacy = round((prompt / 1e6) * 未命中价 + (completion / 1e6) * 输出价, 6)

    取了几组"难看"的量级（123457 / 8901 / 999999 / 7）—— 整数百万这种
    整齐的数字会把浮点偏差藏起来。
    """

    CASES = [
        (1_000_000, 0),
        (123_457, 8_901),
        (0, 1),
        (999_999, 999_999),
        (7, 3),
    ]

    def test_deepseek_flash_without_cache(self):
        for prompt, completion in self.CASES:
            for cached in (None, 0):
                new, currency = estimate_cost(
                    prompt_tokens=prompt,
                    completion_tokens=completion,
                    cached_tokens=cached,
                    provider="deepseek",
                    model="deepseek-v4.1-flash",
                    settings=_Settings(),
                )
                legacy = round((prompt / 1_000_000) * 0.30 + (completion / 1_000_000) * 1.20, 6)
                assert new == legacy, f"prompt={prompt} completion={completion} cached={cached}: {new} != {legacy}"
                assert currency == "USD"

    def test_explicit_config_without_cache(self):
        """显式配置同样不变（这条也是"命中价缺失"的降级路径）"""
        for prompt, completion in self.CASES:
            new, currency = estimate_cost(
                prompt_tokens=prompt,
                completion_tokens=completion,
                cached_tokens=None,
                settings=_Settings(in_price=2.0, out_price=8.0),
            )
            legacy = round((prompt / 1_000_000) * 2.0 + (completion / 1_000_000) * 8.0, 6)
            assert new == legacy, f"prompt={prompt} completion={completion}: {new} != {legacy}"
            assert currency == "CNY"


# ---------------------------------------------------------------------------
# 峰谷分时（2026-11-23 批准；任务 A）
# ---------------------------------------------------------------------------
#
# 2026-11-23 是**周一**。下面所有绝对时刻都带着 `tzinfo`，不依赖机器时区
# （本仓库吃过"定时炸弹"的亏，见文件顶部 `NOW` 的注释）。时段规则来自
# 厂商价格页脚注 (2)：峰时 = `01:00-04:00` / `06:00-10:00` **UTC**、周一至周五；
# 其余（含周末、含节假日全天）为谷时。

PEAK_MON_0200_UTC = datetime(2026, 11, 23, 2, 0, tzinfo=timezone.utc)
OFFPEAK_MON_0500_UTC = datetime(2026, 11, 23, 5, 0, tzinfo=timezone.utc)
"""同日 05:00 UTC = 北京时间 13:00（午休空档）⇒ 谷时

之所以专门挑这个时刻：它落在**上班日中段**，所以它同时否证了
"白天就是峰时"这种看起来合理但错的读法。
"""


class TestPricePeriodCriterion:
    """★ 判据层：`config.price_period_at`

    判据错了，金额会一路错到底而**没有任何东西会报错** —— 所以这里单独盯
    时间源/时区/边界开闭/跨零点/跨边界五件事，每条都是绝对时刻的比较。
    """

    def test_peak_windows_are_peak(self):
        from app.config import PRICE_PERIOD_PEAK, price_period_at

        for hour in (1, 2, 3, 6, 7, 8, 9):
            at = datetime(2026, 11, 23, hour, 30, tzinfo=timezone.utc)
            assert price_period_at(at) == PRICE_PERIOD_PEAK, f"UTC {hour}:30 应为峰时"

    def test_the_gaps_between_windows_are_offpeak(self):
        """`04:00-06:00` 与 `10:00` 之后是谷时（含北京时间的午休）"""
        from app.config import PRICE_PERIOD_OFF_PEAK, price_period_at

        for hour in (0, 4, 5, 10, 12, 23):
            at = datetime(2026, 11, 23, hour, 30, tzinfo=timezone.utc)
            assert price_period_at(at) == PRICE_PERIOD_OFF_PEAK, f"UTC {hour}:30 应为谷时"

    def test_peak_window_boundaries_are_left_closed_right_open(self):
        """★ 边界：`01:00:00` 算峰时（左闭），`04:00:00` 算谷时（右开）

        判据是"整点这一秒归谁"。定时任务最容易恰好落在整点，若两种解释
        给出不同金额，账本就会依赖调度器的秒级抖动。
        """
        from app.config import PRICE_PERIOD_OFF_PEAK, PRICE_PERIOD_PEAK, price_period_at

        assert price_period_at(datetime(2026, 11, 23, 1, 0, 0, tzinfo=timezone.utc)) == PRICE_PERIOD_PEAK
        assert price_period_at(datetime(2026, 11, 23, 4, 0, 0, tzinfo=timezone.utc)) == PRICE_PERIOD_OFF_PEAK
        assert price_period_at(datetime(2026, 11, 23, 6, 0, 0, tzinfo=timezone.utc)) == PRICE_PERIOD_PEAK
        assert price_period_at(datetime(2026, 11, 23, 10, 0, 0, tzinfo=timezone.utc)) == PRICE_PERIOD_OFF_PEAK

    def test_one_second_either_side_of_the_boundary(self):
        """★ 边界前一秒 / 后一秒（任务要求的四条里最容易被写错的那条）"""
        from app.config import PRICE_PERIOD_OFF_PEAK, PRICE_PERIOD_PEAK, price_period_at

        before_1 = datetime(2026, 11, 23, 0, 59, 59, tzinfo=timezone.utc)
        at_1 = datetime(2026, 11, 23, 1, 0, 0, tzinfo=timezone.utc)
        before_4 = datetime(2026, 11, 23, 3, 59, 59, tzinfo=timezone.utc)
        at_4 = datetime(2026, 11, 23, 4, 0, 0, tzinfo=timezone.utc)
        micro_before_10 = datetime(2026, 11, 23, 9, 59, 59, 999999, tzinfo=timezone.utc)
        at_10 = datetime(2026, 11, 23, 10, 0, 0, 1, tzinfo=timezone.utc)

        assert price_period_at(before_1) == PRICE_PERIOD_OFF_PEAK
        assert price_period_at(at_1) == PRICE_PERIOD_PEAK
        assert price_period_at(before_4) == PRICE_PERIOD_PEAK
        assert price_period_at(at_4) == PRICE_PERIOD_OFF_PEAK
        assert price_period_at(micro_before_10) == PRICE_PERIOD_PEAK
        assert price_period_at(at_10) == PRICE_PERIOD_OFF_PEAK

    def test_day_rollover_keeps_the_window_boundaries(self):
        """★ 跨零点：周一 `23:30` 谷时 → 周二 `00:30` 谷时 → 周二 `01:00` **峰时**

        谷时若写成一个连续区间（`10:00` → 次日 `01:00`），就必须处理"起 > 止"，
        而写错时的表现是"凌晨那几小时判反了"—— 一天只错 6 小时，很难发现。
        实现改用**补集**（只写峰时），这条用例把"日期翻页"那一侧钉住：
        翻页之后峰时窗口必须仍然按新的一天正常开始。
        """
        from app.config import PRICE_PERIOD_OFF_PEAK, PRICE_PERIOD_PEAK, price_period_at

        assert price_period_at(datetime(2026, 11, 23, 23, 30, tzinfo=timezone.utc)) == PRICE_PERIOD_OFF_PEAK
        assert price_period_at(datetime(2026, 11, 24, 0, 30, tzinfo=timezone.utc)) == PRICE_PERIOD_OFF_PEAK
        assert price_period_at(datetime(2026, 11, 24, 1, 0, tzinfo=timezone.utc)) == PRICE_PERIOD_PEAK

    def test_weekend_is_offpeak_all_day(self):
        """周末全天谷时 —— 周六 02:00 UTC 在峰时窗口内，但那天不是工作日"""
        from app.config import PRICE_PERIOD_OFF_PEAK, price_period_at

        for day in (28, 29):  # 2026-11-28 周六 / 11-29 周日
            for hour in (2, 7):
                at = datetime(2026, 11, day, hour, 0, tzinfo=timezone.utc)
                assert price_period_at(at) == PRICE_PERIOD_OFF_PEAK, f"{at} 应为谷时"

    def test_holidays_given_by_the_caller_are_offpeak(self):
        """节假日**全天**谷时（厂商原文 "excluding Chinese public holidays"）"""
        from app.config import PRICE_PERIOD_OFF_PEAK, price_period_at

        holidays = frozenset({datetime(2026, 11, 23).date()})
        at = datetime(2026, 11, 23, 2, 0, tzinfo=timezone.utc)
        assert price_period_at(at, holidays=holidays) == PRICE_PERIOD_OFF_PEAK

    def test_built_in_holiday_calendar_is_empty_so_holidays_over_charge(self):
        """★ 内置节假日表是**空集** —— 因此节假日按峰时算（**高估**）

        这是刻意的取舍：日历要每年手工维护，写死必然在某一年变成错的。
        错法有两种，而空集只会产生**方向安全**的那一种（高估：配额更早拦），
        多写一天才会变成低报（配额以为还有额度）。判据在这里被钉死，
        免得以后有人"体贴地"内置一份日历却没想清楚方向。
        """
        from app.config import CN_PUBLIC_HOLIDAYS, PRICE_PERIOD_PEAK, price_period_at

        assert CN_PUBLIC_HOLIDAYS == frozenset(), "内置节假日表必须为空（理由见 is_peak 的注释）"
        # 2026-10-01（国庆）是周四、02:00 UTC 在峰时窗口内 ⇒ 目前按**峰时**计
        national_day = datetime(2026, 10, 1, 2, 0, tzinfo=timezone.utc)
        assert price_period_at(national_day) == PRICE_PERIOD_PEAK
        # 把日历喂进去之后才变谷时 —— 说明钩子是真的可用，不是装饰
        assert price_period_at(national_day, holidays=frozenset({national_day.date()})) == "off_peak"

    def test_the_same_instant_in_beijing_offset_agrees_with_utc(self):
        """★ UTC 与本地（+08:00）换算：同一个时刻，两种写法必须同判

        这条防的是"按北京时间取 hour 再比 09-12/14-18"那种写法：它在 +08:00
        下也对，但它把厂商给的 UTC 数字换成了我们自己的本地数字，
        一旦 `created_at` 的写入口径变了就会静默错班。
        """
        from app.config import PRICE_PERIOD_OFF_PEAK, PRICE_PERIOD_PEAK, price_period_at

        peak_utc = datetime(2026, 11, 23, 2, 0, tzinfo=timezone.utc)
        peak_beijing = peak_utc.astimezone(timezone(timedelta(hours=8)))
        assert (peak_beijing.hour, peak_beijing.minute) == (10, 0)  # 北京时间 10:00
        assert price_period_at(peak_utc) == price_period_at(peak_beijing) == PRICE_PERIOD_PEAK

        off_utc = datetime(2026, 11, 23, 5, 0, tzinfo=timezone.utc)
        off_beijing = off_utc.astimezone(timezone(timedelta(hours=8)))
        assert (off_beijing.hour, off_beijing.minute) == (13, 0)  # 北京时间 13:00（午休）
        assert price_period_at(off_utc) == price_period_at(off_beijing) == PRICE_PERIOD_OFF_PEAK

    def test_beijing_workday_edges_are_peak_and_the_lunch_break_is_not(self):
        """北京时间 09:00–12:00 / 14:00–18:00 是峰时，13:00 不是

        用**北京时间**写四个探针，正是为了证明"官方原文的 UTC 窗口"与
        "中国上班时段"是同一件事 —— 顺带把午休这段排除掉。
        """
        from app.config import PRICE_PERIOD_OFF_PEAK, PRICE_PERIOD_PEAK, price_period_at

        beijing = timezone(timedelta(hours=8))
        cases = [
            ((9, 0), PRICE_PERIOD_PEAK),
            ((11, 59), PRICE_PERIOD_PEAK),
            ((12, 0), PRICE_PERIOD_OFF_PEAK),  # 午休开始
            ((13, 59), PRICE_PERIOD_OFF_PEAK),
            ((14, 0), PRICE_PERIOD_PEAK),
            ((17, 59), PRICE_PERIOD_PEAK),
            ((18, 0), PRICE_PERIOD_OFF_PEAK),
            ((8, 59), PRICE_PERIOD_OFF_PEAK),
        ]
        for (hour, minute), expected in cases:
            at = datetime(2026, 11, 23, hour, minute, tzinfo=beijing)
            assert price_period_at(at) == expected, f"北京 {hour:02d}:{minute:02d} 应为 {expected}"

    def test_naive_timestamp_is_read_as_utc(self):
        """naive 时刻按 UTC 解释（SQLite 取出来的 `created_at` 可能是 naive）

        与 `utils/timeutil._as_utc` 同一口径：**不猜本地时区**，因为库里的值
        本来就是 UTC 写进去的。
        """
        from app.config import PRICE_PERIOD_PEAK, price_period_at

        naive = datetime(2026, 11, 23, 2, 0)
        assert price_period_at(naive) == PRICE_PERIOD_PEAK
        assert price_period_at(naive) == price_period_at(naive.replace(tzinfo=timezone.utc))

    def test_none_means_peak_not_unknown(self):
        """★ `at=None` ⇒ 峰时（= 上界），**不是**"未知"

        三个理由（与实现注释同一份）：上界方向安全；与改造前逐字一致；
        让不传时刻的调用点**时间无关**，否则那批断言绝对金额的用例
        会变成每天在 00:30/04:00 UTC 前后随机变红的定时炸弹。
        """
        from app.config import PRICE_PERIOD_PEAK, price_period_at

        assert price_period_at(None) == PRICE_PERIOD_PEAK


class TestPeakOffPeakPricing:
    """★ 金额层：峰/谷各一条**可对账**的绝对数字

    DeepSeek 官方 2026-11-23 牌价（USD / 百万 token）：

    | | 峰时 | 谷时 |
    |---|---|---|
    | 未命中输入 | 0.30 | 0.15 |
    | 命中输入 | 0.006 | 0.003 |
    | 输出 | 1.20 | 0.60 |

    下面每条断言都写清"花了多少"，而不是"比之前小"—— 上界与偏差的区别
    只能靠对账数字看出来。
    """

    DS = {"provider": "deepseek", "model": "deepseek-v4.1-flash"}

    def test_peak_call(self):
        """峰时：10M 未命中 @ $0.30/M = **$3.00**（改造前的口径，必须不变）"""
        cost, currency = estimate_cost(
            prompt_tokens=10_000_000,
            completion_tokens=0,
            cached_tokens=0,
            settings=_Settings(),
            at=PEAK_MON_0200_UTC,
            **self.DS,
        )
        assert (cost, currency) == (3.0, "USD")

    def test_offpeak_call_is_exactly_half(self):
        """★ 谷时：同一个调用 @ $0.15/M = **$1.50**（正好一半）

        改造前这里记 $3.00 ⇒ 每一笔谷时调用都被高估 **2 倍**。
        """
        cost, currency = estimate_cost(
            prompt_tokens=10_000_000,
            completion_tokens=0,
            cached_tokens=0,
            settings=_Settings(),
            at=OFFPEAK_MON_0500_UTC,
            **self.DS,
        )
        assert (cost, currency) == (1.5, "USD")

    def test_offpeak_hit_tier(self):
        """谷时全命中：10M @ $0.003/M = **$0.03**（峰时是 $0.06）"""
        off, _ = estimate_cost(
            prompt_tokens=10_000_000,
            completion_tokens=0,
            cached_tokens=10_000_000,
            settings=_Settings(),
            at=OFFPEAK_MON_0500_UTC,
            **self.DS,
        )
        peak, _ = estimate_cost(
            prompt_tokens=10_000_000,
            completion_tokens=0,
            cached_tokens=10_000_000,
            settings=_Settings(),
            at=PEAK_MON_0200_UTC,
            **self.DS,
        )
        assert off == 0.03
        assert peak == 0.06

    def test_offpeak_mixed(self):
        """谷时混合：5M 未命中 + 5M 命中 + 1M 输出 = 0.75 + 0.015 + 0.60 = **$1.365**

        同一 usage 在峰时是 1.50 + 0.03 + 1.20 = **$2.73** —— 两个数字都钉住，
        少算与多算都会红。
        """
        off, _ = estimate_cost(
            prompt_tokens=10_000_000,
            completion_tokens=1_000_000,
            cached_tokens=5_000_000,
            settings=_Settings(),
            at=OFFPEAK_MON_0500_UTC,
            **self.DS,
        )
        peak, _ = estimate_cost(
            prompt_tokens=10_000_000,
            completion_tokens=1_000_000,
            cached_tokens=5_000_000,
            settings=_Settings(),
            at=PEAK_MON_0200_UTC,
            **self.DS,
        )
        assert off == 1.365
        assert peak == 2.73

    def test_vendor_without_offpeak_is_time_invariant(self):
        """★ `off_peak=None` 的供应商：换时段金额**一个比特都不变**

        智谱页没有峰谷分时。若这里出现差异，说明有人给 `off_peak` 填了等值副本
        或者判据被误用 —— 两种都会让"金额与时刻无关"这个断言悄悄失效。
        """
        for at in (PEAK_MON_0200_UTC, OFFPEAK_MON_0500_UTC, None):
            cost, currency = estimate_cost(
                prompt_tokens=1_000_000,
                completion_tokens=1_000_000,
                cached_tokens=0,
                provider="glm",
                model="glm-4.7-flashx",
                settings=_Settings(),
                at=at,
            )
            assert (cost, currency) == (3.5, "CNY"), f"at={at}"

    def test_free_model_is_zero_in_both_periods(self):
        """已知的 0 在谷时也还是 0（别把 0 当成"没配"再降级一次）"""
        for at in (PEAK_MON_0200_UTC, OFFPEAK_MON_0500_UTC):
            cost, currency = estimate_cost(
                prompt_tokens=1_000_000,
                completion_tokens=1_000_000,
                cached_tokens=500_000,
                provider="glm",
                model="glm-4.7-flash",
                settings=_Settings(),
                at=at,
            )
            assert (cost, currency) == (0.0, "CNY")

    def test_explicit_config_is_time_invariant(self):
        """显式配置只有**一个**价：峰/谷同一金额（不自带时段维度）"""
        for at in (PEAK_MON_0200_UTC, OFFPEAK_MON_0500_UTC):
            cost, currency = estimate_cost(
                prompt_tokens=1_000_000,
                completion_tokens=1_000_000,
                cached_tokens=0,
                settings=_Settings(in_price=2.0, out_price=8.0),
                at=at,
            )
            assert (cost, currency) == (10.0, "CNY")

    def test_at_none_keeps_the_pre_change_amount(self):
        """★ 反向护栏：不传 `at` ⇒ 与改造前**逐字一致**（峰时）

        改造前 `cost` = 峰时价 × 用量。若哪天有人把默认改成"取当前时刻"，
        这条会当场红 —— 而线上表现会是"同一批历史用例按运行时间给出不同金额"。
        """
        with_at, _ = estimate_cost(
            prompt_tokens=999_999,
            completion_tokens=999_999,
            cached_tokens=0,
            settings=_Settings(),
            at=PEAK_MON_0200_UTC,
            **self.DS,
        )
        without_at, _ = estimate_cost(
            prompt_tokens=999_999,
            completion_tokens=999_999,
            cached_tokens=0,
            settings=_Settings(),
            **self.DS,
        )
        assert without_at == with_at

    def test_offpeak_tier_without_hit_price_stays_offpeak(self, monkeypatch, caplog):
        """★ 谷时档缺命中价 ⇒ 按**谷时**未命中价计（档内上界），不是峰时价

        这条是 P1-2 与峰谷两处降级的交叉点：如果回落目标写成了 `input_per_1m`
        的**峰时**值，那"命中价缺失"会顺带把刚修掉的 2 倍偏差带回来 ——
        而金额看起来仍然是个正常数字。
        """
        from app.config import LLM_DEFAULT_PRICE_TABLE, LLMPriceEntry, OffPeakLLMPrice

        acc.reset_price_tier_warnings()
        monkeypatch.setitem(
            LLM_DEFAULT_PRICE_TABLE,
            ("vendor-y", "model-z"),
            LLMPriceEntry(
                provider="vendor-y",
                model="model-z",
                input_per_1m=4.0,
                output_per_1m=8.0,
                currency="CNY",
                source_url="https://example.invalid/pricing",
                checked_at="2026-11-23",
                note="合成条目：有谷时档、但谷时档没公布命中价（测试夹具）",
                off_peak=OffPeakLLMPrice(input_per_1m=2.0, output_per_1m=4.0, cache_hit_per_1m=None),
            ),
        )

        with caplog.at_level(logging.WARNING, logger="app.services.llm_accounting_service"):
            cost, _ = estimate_cost(
                prompt_tokens=1_000_000,
                completion_tokens=0,
                cached_tokens=1_000_000,
                provider="vendor-y",
                model="model-z",
                settings=_Settings(),
                at=OFFPEAK_MON_0500_UTC,
            )

        assert cost == 2.0, "谷时档缺命中价 ⇒ 按谷时未命中价（2.0）计，不是峰时 4.0"
        warns = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("谷时" in m for m in warns), f"告警必须点明是哪个时段的上界，实际: {warns}"

    def test_single_tier_warning_does_not_claim_a_period(self, caplog):
        """★ 单档供应商/显式配置的告警**不许**说"峰时/谷时"

        智谱没有峰谷分时。若告警写成"本次是峰时"，读日志的人会按"谷时只要一半"
        去估这个上界的大小 —— 而这里**根本没有那个一半**，于是他会低估偏差。
        文案必须说清"只有一个价档"。
        """
        from app.config import LLM_DEFAULT_PRICE_TABLE, LLMPriceEntry

        acc.reset_price_tier_warnings()
        with caplog.at_level(logging.WARNING, logger="app.services.llm_accounting_service"):
            estimate_cost(
                prompt_tokens=1_000_000,
                completion_tokens=0,
                cached_tokens=500_000,
                settings=_Settings(in_price=2.0, out_price=8.0),  # 显式配置：单档
                at=OFFPEAK_MON_0500_UTC,
            )
        warn = " ".join(r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING)
        assert "只有一个价档" in warn, warn
        assert "峰时" not in warn and "谷时" not in warn, f"单档不该提时段: {warn}"
        # 顺带确认价表里真有一条单档条目（不是"只有显式配置才单档"）
        assert LLM_DEFAULT_PRICE_TABLE[("glm", "glm-4.7-flashx")].off_peak is None
        assert isinstance(LLMPriceEntry, type)


@pytest.mark.asyncio
class TestRecordCallPricesCacheHits:
    """★ 接线：`usage` 里的命中数必须一路传到 `estimate_cost`

    `estimate_cost` 自己算对是不够的 —— `record_call` 忘了传 `cached_tokens`
    就退回上界，而落库的 cost 看起来完全正常（一个比真实值大的正数）。
    """

    async def test_tiered_cost_lands_in_the_row(self, test_db, freeze_clock_at):
        """★ 时钟**必须**钉死：`record_call` 会按记账时刻分峰谷取价

        这条用例断言的是绝对金额 $2.73（峰时）。如果不钉时钟，它在每天
        00:30–04:00 / 06:00–10:00 UTC（峰时）绿、其余时间红 —— 而红的原因
        与被测性质（命中档是否参与计价）毫无关系。`freeze_clock_at` 是
        本文件为此提供的夹具（见文件末尾），不是新依赖。
        """
        freeze_clock_at(PEAK_MON_0200_UTC)
        await record_call(
            scene="rag_answer",
            provider="deepseek",
            model="deepseek-v4.1-flash",
            usage={
                "prompt_tokens": 10_000_000,
                "completion_tokens": 1_000_000,
                "total_tokens": 11_000_000,
                "prompt_cache_hit_tokens": 5_000_000,
            },
            session_factory=test_db,
            settings=_Settings(),  # 强制走默认价表
        )
        rows = await _rows(test_db)
        assert rows[0].cached_tokens == 5_000_000
        assert rows[0].cost == pytest.approx(2.73), "落库的必须是分档后的金额（不是上界 4.2）"
        assert rows[0].currency == "USD"


@pytest.mark.asyncio
class TestRecordCallStampsOneInstant:
    """★ 一个时刻既算金额又写 `created_at`（峰谷分时最容易出的一类静默错误）

    如果 `record_call` 里出现**两次** `now()`（一次给 `estimate_cost`、
    一次给 `created_at`），跨边界的那一笔就会落成"行上写着谷时、金额按峰时算"。
    它看起来完全正常（正数、两位小数），**只有拿 `created_at` 反算一遍才会
    发现对不上** —— 而没有任何下游会去反算。所以这里把两者钉成同一个值。
    """

    async def test_offpeak_row_is_priced_at_the_instant_it_stores(self, test_db, freeze_clock_at):
        frozen = freeze_clock_at(OFFPEAK_MON_0500_UTC)
        await record_call(
            scene="rag_answer",
            provider="deepseek",
            model="deepseek-v4.1-flash",
            usage={"prompt_tokens": 10_000_000, "completion_tokens": 0},
            session_factory=test_db,
            settings=_Settings(),
        )
        rows = await _rows(test_db)
        row = rows[0]
        stored = row.created_at
        if stored.tzinfo is None:  # SQLite 取回来是 naive（库里存的就是 UTC）
            stored = stored.replace(tzinfo=timezone.utc)
        assert stored == frozen, "created_at 必须是判据用的那个时刻"
        assert row.cost == pytest.approx(1.5), (
            "谷时排价：10M × $0.15/M = $1.50；若落成 3.00 说明金额用了另一个时刻（或根本没按时段取价）"
        )

    async def test_cached_row_also_carries_the_same_instant(self, test_db, freeze_clock_at):
        """命中响应缓存的行没有花费，但 `created_at` 仍要写同一个时刻

        否则"某天开了多少缓存"这类按时间的统计会与账本错位。
        """
        frozen = freeze_clock_at(PEAK_MON_0200_UTC)
        await record_call(
            scene="rag_answer",
            provider="deepseek",
            model="deepseek-v4.1-flash",
            cached=True,
            saved_tokens=1234,
            session_factory=test_db,
            settings=_Settings(),
        )
        row = (await _rows(test_db))[0]
        stored = row.created_at
        if stored.tzinfo is None:
            stored = stored.replace(tzinfo=timezone.utc)
        assert stored == frozen
        assert row.cost is None and row.total_tokens == 0


# ---------------------------------------------------------------------------
# 显式配置的命中价（2026-11-23 批准；任务 B）
# ---------------------------------------------------------------------------


class TestExplicitCacheHitPrice:
    """★ `LLM_PRICE_CACHE_HIT_PER_1M`：显式配置也能配命中价

    ## 改造前的问题

    显式配置（自建网关/折扣价）只有 `input` / `output` 两项 ⇒ 命中价永远缺失
    ⇒ **这些用户永远记上界**（还带一条 WARNING）。若网关真的给了命中折扣，
    账本上的金额就系统性偏高，而报表里那个数字看起来完全正常。

    ## 判据（两档必须可区分）

    | 配置 | 行为 | 可观测差异 |
    |---|---|---|
    | 缺省 `0.0` | 命中部分按未命中价计 | **金额更高** + 一次 WARNING |
    | 填 `> 0` | 按两档算 | 金额更低 + **没有** WARNING |

    刻意不把默认值设成"等于未命中价"：那样两行都变成"按两档算、无告警"，
    而"你在记上界"这件事就再也没有任何人说出来了。
    """

    def test_configured_hit_price_is_used_and_silent(self, caplog):
        """配了命中价 ⇒ 按分档算，且**不发**告警（用户知道自己在做什么）"""
        acc.reset_price_tier_warnings()
        with caplog.at_level(logging.WARNING, logger="app.services.llm_accounting_service"):
            cost, currency = estimate_cost(
                prompt_tokens=1_000_000,
                completion_tokens=0,
                cached_tokens=400_000,
                settings=_Settings(in_price=2.0, out_price=8.0, hit_price=0.5),
            )
        # 0.6M 未命中 × 2.0 + 0.4M 命中 × 0.5 = 1.2 + 0.2
        assert (cost, currency) == (1.4, "CNY")
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING], "配了命中价还告警 = 噪音"

    def test_unconfigured_hit_price_is_upper_bound_with_warning(self, caplog):
        """没配（默认 0）⇒ 上界（2.0）**且**告警 —— 旧行为不许被破坏"""
        acc.reset_price_tier_warnings()
        with caplog.at_level(logging.WARNING, logger="app.services.llm_accounting_service"):
            cost, _ = estimate_cost(
                prompt_tokens=1_000_000,
                completion_tokens=0,
                cached_tokens=400_000,
                settings=_Settings(in_price=2.0, out_price=8.0),
            )
        assert cost == 2.0, "按未命中价计 = 上界"
        warns = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("上界" in m for m in warns), f"降级必须说出来，实际: {warns}"

    def test_the_two_amounts_reconcile(self):
        """★ 两个金额**可对账**：上界 − 精确值 = 命中量 × (未命中价 − 命中价)

        1.4 与 2.0 都是可以拿去和网关账单对的绝对数字；差额 0.6 正好等于
        `0.4M × (2.0 − 0.5) / 1M`。对不上就说明有一处用了错的单价。
        """
        exact, _ = estimate_cost(
            prompt_tokens=1_000_000,
            completion_tokens=0,
            cached_tokens=400_000,
            settings=_Settings(in_price=2.0, out_price=8.0, hit_price=0.5),
        )
        upper, _ = estimate_cost(
            prompt_tokens=1_000_000,
            completion_tokens=0,
            cached_tokens=400_000,
            settings=_Settings(in_price=2.0, out_price=8.0),
        )
        assert (exact, upper) == (1.4, 2.0)
        assert upper - exact == pytest.approx((400_000 / 1_000_000) * (2.0 - 0.5))

    def test_zero_hit_price_means_unconfigured_not_free(self):
        """★ `0.0` = **没配**，不许被读成"命中免费"（那会把成本算成 0）"""
        cost, _ = estimate_cost(
            prompt_tokens=1_000_000,
            completion_tokens=0,
            cached_tokens=1_000_000,
            settings=_Settings(in_price=2.0, out_price=8.0, hit_price=0.0),
        )
        assert cost == 2.0, "命中部分按未命中价计（上界），不是 0"

    def test_resolved_price_marks_hit_tier_known_for_explicit_config(self):
        """`/api/llm/usage` 的 `price_cache_hit_configured` 靠这个属性"""
        from app.config import PRICE_SOURCE_CONFIG, resolve_llm_price

        configured = resolve_llm_price(None, None, _Settings(in_price=2.0, out_price=8.0, hit_price=0.5))
        assert configured.source == PRICE_SOURCE_CONFIG
        assert configured.cache_hit_known is True
        assert configured.cache_hit_per_1m == 0.5

        unconfigured = resolve_llm_price(None, None, _Settings(in_price=2.0, out_price=8.0))
        assert unconfigured.cache_hit_known is False, "没配 ⇒ 不是已知命中价（仍是上界）"
        assert unconfigured.cache_hit_price_or_miss == 2.0

    def test_explicit_config_has_no_time_tier(self):
        """★ 显式配置**不**自带峰谷（`for_period` 是恒等操作）

        这正是"要不要加 `LLM_PRICE_*_OFFPEAK_*`"那个判断的落点：峰谷是供应商
        的计费规则，不是部署者的选择；自建网关的折扣通常整体打折（峰谷同比例），
        所以"一个价 + 与时刻无关"就是正确的表达。若哪天 `has_time_tier` 在
        `source=config` 时为 True，说明有人加了那两个字段 —— 那时这条会红，
        提醒把判据、`.env.example` 与接口契约一起更新。
        """
        from app.config import PRICE_PERIOD_OFF_PEAK, resolve_llm_price

        resolved = resolve_llm_price(None, None, _Settings(in_price=2.0, out_price=8.0, hit_price=0.5))
        assert resolved.has_time_tier is False
        off = resolved.for_period(PRICE_PERIOD_OFF_PEAK)
        assert (off.input_per_1m, off.output_per_1m, off.cache_hit_per_1m) == (2.0, 8.0, 0.5)


# ---------------------------------------------------------------------------
# 落库
# ---------------------------------------------------------------------------


async def _make_user(session_factory) -> str:
    uid = str(uuid.uuid4())
    async with session_factory() as db:
        db.add(
            User(
                id=uid,
                email=f"{uid[:8]}@example.com",
                username=f"u{uid[:8]}",
                hashed_password="x",
                is_active=True,
            )
        )
        await db.commit()
    return uid


async def _rows(session_factory) -> list[LLMCall]:
    # ⚠️ 排序必须带 `rowid`（2026-11-23，M1 P1）：同一条用例里连记两笔时，
    # 两行的 `created_at` 可能**逐字节相同**（Windows 时钟粒度约 15.6ms），
    # 只按 `created_at` 排等于让 `rows[0]` / `rows[1]` 随机互换 ——
    # 下面那些"第一行是 xx、第二行是 yy"的断言会随机红，红的与被测性质无关。
    async with session_factory() as db:
        return list(
            (await db.execute(select(LLMCall).order_by(LLMCall.created_at, acc.call_sequence()))).scalars().all()
        )


async def _latest_call_row(db, uid: str) -> LLMCall:
    """取该用户**最后插入**的那一行（按 SQLite `rowid`，**不按** `created_at`）

    ## 为什么不能用 `ORDER BY created_at DESC`（2026-11-23 M1 实测）

    Windows 的系统时钟粒度约 **15.6 ms**：两次 `record_call` 只要落进同一个
    时钟滴答，写下的 `created_at` 就**逐字节相同**。实测抓到的证据
    （`%TEMP%` 下的诊断转储）：

        行A created_at = 2026-11-23 09:34:31.215844+00:00
        行B created_at = 2026-11-23 09:34:31.215844+00:00   ← 完全并列

    并列之后，"取最新一行"会**重复命中同一行**：两轮循环把两个金额都配到
    行 A 上，行 B 永远是 NULL ⇒ `cost_by_currency` 少一种币种 ⇒
    `assert totals["cost"] is None` / `cost_enforceable is False` 变红。
    这正是"单文件连跑全绿、组合/全量偶发红"的形态 —— 红的与被测性质毫无关系。

    ## 判据换成 `rowid` 的理由

    `rowid` 是 SQLite 的**插入序**（单调递增），与时间戳分辨率无关；
    "我刚插入的那一行"本来就该按插入序定义，而不是按墙上时钟。
    本仓库的测试库一律是 SQLite（见 AGENTS.md §3 的路线决策），因此这条
    SQLite 专有写法不会限制将来的可移植性。

    ⚠️ 已知风险（不属本文件范围）：产品侧 `record_call` 的 `created_at`
    同样会并列，因此**任何按 `created_at` 排序/分页的口径**都可能不稳定 ——
    建议改成 `id`/`rowid` 定序或加显式序列列（见交付说明）。
    """
    from sqlalchemy import text

    row_id = (
        await db.execute(
            text("SELECT id FROM llm_calls WHERE user_id = :uid ORDER BY rowid DESC LIMIT 1"),
            {"uid": uid},
        )
    ).scalar()
    assert row_id is not None, (
        f"夹具前提不成立：库里没有 user_id={uid} 的调用行 —— "
        "`record_call` 会静默吞掉写入失败，先看日志里的「LLM 记账写入失败」"
    )
    return (await db.execute(select(LLMCall).where(LLMCall.id == row_id))).scalars().first()


@pytest.mark.asyncio
class TestSameTickIsNotTheSameRow:
    """★ 同刻多行 ⇒ "最新一条"必须是**最后插入**的那条（2026-11-23，M1 P1）

    ## 这是本轮那条"跨币种契约红"的可复现现场

    本机 Windows 的系统时钟粒度实测约 **15.6 ms**：连续两次
    `datetime.now(utc)` 取值**逐字节相同**（2000/2000 采样）。`record_call`
    每次只取一个时刻（峰谷计价与 `created_at` 共用），所以"连记两笔"就会
    写出两条 `created_at` 完全相等的行。此后：

    - `ORDER BY created_at DESC LIMIT 1` 的"第一行"由扫描顺序决定；
    - 循环里"写一行 → 取最新一行 → 回填金额"会**两次取到同一行** ——
      另一笔的 `cost`/`currency` 永远是 NULL ⇒ 报表少一种币种 ⇒
      `assert totals["cost"] is None` 变红。红的与被测性质毫无关系。

    ## 为什么 `id` 刻意**反向**

    直接造行时把**先插入**的那条取名为 `zzz-old…`、**后插入**的取名为
    `aaa-new…`：于是"再拿 `id` 当 tiebreak"必然把**更旧**的那条排在前面 ——
    把"`(created_at, id)` 不是时间序"变成**确定性**可断言的事实（真实 UUID 是
    随机数，靠它复现等于赌运气）。

    ## 为什么时刻**显式**钉成相同

    靠"两次 `now()` 恰好落在同一刻度"是赌时钟：慢机器上不并列，用例就退化成
    "跑了个寂寞"。钉死之后，**任何机器**上都在测同一件事。
    """

    #: 两笔记账共用的同一个时刻（带微秒，与 SQLite 里存的值格式一致）
    SAME_TICK_TS = datetime(2026, 11, 23, 9, 34, 31, 215844, tzinfo=timezone.utc)
    #: 先插入的那条（id 故意更大 ⇒ 按 id 倒序会排在最前面）
    OLD_ID = "zzz-old-first-inserted"
    #: 后插入的那条（id 故意更小）
    NEW_ID = "aaa-new-last-inserted"

    async def _insert_pinned_row(self, test_db, uid: str, row_id: str) -> None:
        """直接插一行，`created_at` 钉在 `SAME_TICK_TS`（不经过 `record_call`）

        走 `record_call` 就拿不到可控的 `id`（它是随机 UUID），而"id 与插入序
        反向"正是这条用例要钉的东西。
        """
        async with test_db() as db:
            db.add(
                LLMCall(
                    id=row_id,
                    user_id=uid,
                    scene="rag_answer",
                    provider="p",
                    model="m",
                    created_at=self.SAME_TICK_TS,
                )
            )
            await db.commit()

    async def _two_rows_same_tick(self, test_db) -> str:
        """`zzz-old` 先插、`aaa-new` 后插，两行 `created_at` 完全相同"""
        uid = await _make_user(test_db)
        await self._insert_pinned_row(test_db, uid, self.OLD_ID)
        await self._insert_pinned_row(test_db, uid, self.NEW_ID)

        async with test_db() as db:
            stamps = (await db.execute(select(LLMCall.created_at).where(LLMCall.user_id == uid))).scalars().all()
        assert len(stamps) == 2, f"夹具前提不成立：应当有 2 行，实际 {len(stamps)}"
        assert len(set(stamps)) == 1, f"夹具前提不成立：两行 created_at 应当完全相同，实际 {stamps}"
        return uid

    async def test_created_at_plus_id_is_not_time_order(self, test_db):
        """★ `(created_at DESC, id DESC)` 在同刻内按**随机 UUID** 排 —— 不是时间序

        这正是仓库原来 QA 轮次（`qa_history_service.py:381/435/625/631`）与影子转正
        （`shadow_promotion.py:381/605/629`）用的复合序。同一刻度里它会把更旧的
        那条排到前面，于是"取最新一条"取到的是旧行。
        """
        uid = await self._two_rows_same_tick(test_db)

        async with test_db() as db:
            by_composite = (
                await db.execute(
                    select(LLMCall.id)
                    .where(LLMCall.user_id == uid)
                    .order_by(LLMCall.created_at.desc(), LLMCall.id.desc())
                    .limit(1)
                )
            ).scalar()
        assert by_composite == self.OLD_ID, (
            "`(created_at DESC, id DESC)` 应当确定性地拿到**更旧**的那条（id 是随机 UUID，"
            f"同一刻度里它与时间无关），实际 {by_composite}"
        )

    async def test_latest_calls_returns_the_last_inserted_row(self, test_db):
        """★ 插入序判据：同刻也取到**最后插入**的那条"""
        uid = await self._two_rows_same_tick(test_db)

        async with test_db() as db:
            latest = await acc.latest_calls(db, user_id=uid, limit=1)
            newest_two = await acc.latest_calls(db, user_id=uid, limit=2)

        assert latest and latest[0].id == self.NEW_ID, "最新一条必须是最后插入的那条"
        assert [r.id for r in newest_two] == [self.NEW_ID, self.OLD_ID], "最近 N 条必须是插入序倒序"

    async def test_old_definition_reproduces_the_cross_currency_outage(self, test_db):
        """★ **改前**的错误现场：同刻两行 ⇒ 两个金额都落到同一行

        断言的是**旧判据的失败形态**（不是产品行为）：它证明我们修的确实是
        那个真实现场。修复后它仍然必须成立 —— 旧写法仍然是错的。
        """
        uid = await _make_user(test_db)

        hit_ids = []
        for row_id, cost, currency in ((self.OLD_ID, 1.0, "USD"), (self.NEW_ID, 2.0, "CNY")):
            await self._insert_pinned_row(test_db, uid, row_id)
            async with test_db() as db:
                row = (
                    (
                        await db.execute(
                            select(LLMCall)
                            .where(LLMCall.user_id == uid)
                            # ⚠️ 这就是**旧**的"最新"定义（全仓原来十几处这么写）
                            .order_by(LLMCall.created_at.desc(), LLMCall.id.desc())
                            .limit(1)
                        )
                    )
                    .scalars()
                    .first()
                )
                hit_ids.append(row.id)
                row.cost = cost
                row.currency = currency
                await db.commit()

        assert hit_ids == [self.OLD_ID, self.OLD_ID], f"旧判据应当重复命中同一行，实际命中 {hit_ids}"

        async with test_db() as db:
            totals = (await summarize_usage(db, user_id=uid, group_by="none"))["totals"]
        assert totals["cost_known_calls"] == 1, "同刻两行被当成同一行 ⇒ 有一笔的金额丢了"
        assert len(totals["cost_by_currency"]) == 1, (
            f"应当只剩一种币种（另一种被同一行覆盖掉）: {totals['cost_by_currency']}"
        )
        assert totals["mixed_currency"] is False, "报表会说'这里没有跨币种' —— 而事实上有"

    async def test_cross_currency_contract_holds_with_same_tick_rows(self, test_db):
        """★ **改后**：同一段循环换成 `latest_calls`，两笔金额各落一行 ⇒ 跨币种恢复

        与 `test_old_definition_reproduces_the_cross_currency_outage` 是**同一段循环**，
        唯一的差别就是"最新"用哪个判据 —— 这一对用例就是修复前后的对照。
        """
        uid = await _make_user(test_db)

        for row_id, cost, currency in ((self.OLD_ID, 1.0, "USD"), (self.NEW_ID, 2.0, "CNY")):
            await self._insert_pinned_row(test_db, uid, row_id)
            async with test_db() as db:
                row = (await acc.latest_calls(db, user_id=uid, limit=1))[0]
                assert row.id == row_id, f"刚插入的是 {row_id}，取到的是 {row.id}"
                row.cost = cost
                row.currency = currency
                await db.commit()

        async with test_db() as db:
            totals = (await summarize_usage(db, user_id=uid, group_by="none"))["totals"]
        assert totals["cost_known_calls"] == 2, "两笔金额都要落到**各自那一行**上"
        assert totals["cost_by_currency"] == {"USD": pytest.approx(1.0), "CNY": pytest.approx(2.0)}
        assert totals["mixed_currency"] is True
        assert totals["cost"] is None, "跨币种仍不许合成一个数字（P1-1）"


@pytest.mark.asyncio
class TestRecordCall:
    async def test_records_usage_and_context(self, test_db):
        uid = await _make_user(test_db)
        with llm_context(user_id=uid, note_id="n1", task="understand_note"):
            await record_call(
                scene="extract_knowledge_points",
                provider="deepseek",
                model="deepseek-chat",
                latency_ms=1234.7,
                usage={
                    "prompt_tokens": 1000,
                    "completion_tokens": 200,
                    "total_tokens": 1200,
                    "prompt_cache_hit_tokens": 800,
                },
                session_factory=test_db,
            )

        rows = await _rows(test_db)
        assert len(rows) == 1
        row = rows[0]
        assert row.user_id == uid
        assert row.note_id == "n1"
        assert row.task == "understand_note"
        assert row.scene == "extract_knowledge_points"
        assert (row.prompt_tokens, row.completion_tokens, row.total_tokens) == (1000, 200, 1200)
        # 缓存命中数是"上缓存省了多少"的唯一依据，不能丢
        assert row.cached_tokens == 800
        assert row.latency_ms == 1234
        assert row.success is True
        assert row.cost is None, "没配价格时必须是 NULL"

    async def test_total_tokens_is_derived_when_absent(self, test_db):
        """供应商没给 total 时自己加，而不是留空 —— 报表按它求和"""
        await record_call(
            scene="s",
            provider="p",
            model="m",
            usage={"prompt_tokens": 10, "completion_tokens": 5},
            session_factory=test_db,
        )
        rows = await _rows(test_db)
        assert rows[0].total_tokens == 15

    async def test_alternate_usage_field_names(self, test_db):
        """不同供应商的字段名不一样（input_tokens / output_tokens）"""
        await record_call(
            scene="s",
            provider="p",
            model="m",
            usage={"input_tokens": 7, "output_tokens": 3},
            session_factory=test_db,
        )
        rows = await _rows(test_db)
        assert (rows[0].prompt_tokens, rows[0].completion_tokens) == (7, 3)

    async def test_failed_call_is_recorded(self, test_db):
        """★ 失败也要记账：重试风暴是最烧钱的形态，只记成功等于藏起它"""
        await record_call(
            scene="rag_answer",
            provider="deepseek",
            model="deepseek-chat",
            latency_ms=60000,
            success=False,
            error="重试 5 次后仍出错",
            session_factory=test_db,
        )
        rows = await _rows(test_db)
        assert len(rows) == 1
        assert rows[0].success is False
        assert "重试" in (rows[0].error or "")

    async def test_long_error_is_truncated(self, test_db):
        """堆栈可能很长；完整日志已经在 logger 里，账本不需要抄一遍"""
        await record_call(
            scene="s",
            provider="p",
            model="m",
            success=False,
            error="x" * 5000,
            session_factory=test_db,
        )
        rows = await _rows(test_db)
        assert len(rows[0].error) == acc.ERROR_MAX_LEN

    async def test_no_context_still_records(self, test_db):
        """★ 没声明上下文时**照样记账**（user_id 为 NULL）

        宁可少一个维度，也不能漏记一笔 —— 漏记会让总额偏小，
        而偏小的总额不会被任何人发现。
        """
        await record_call(scene="s", provider="p", model="m", session_factory=test_db)
        rows = await _rows(test_db)
        assert len(rows) == 1
        assert rows[0].user_id is None

    async def test_record_failure_never_raises(self, test_db, monkeypatch, caplog):
        """★ 记账写不进去**不得**让调用方失败，但**必须**在日志里说出来

        记账是旁路。为了账本写不进去而让用户答不了题，是明显更糟的取舍 ——
        但"默默失败"同样不行：schema 没迁移时每条记账都失败、每行都消失，
        报表只会看起来"数字偏小"（P1-3）。所以这里同时钉两件事：
        不抛异常 + 至少一条 WARNING 且点出修复动作。
        """

        class Boom:
            def __call__(self):
                raise RuntimeError("数据库不可用")

        with caplog.at_level(logging.WARNING, logger="app.services.llm_accounting_service"):
            # 不应抛异常
            await record_call(
                scene="s",
                provider="p",
                model="m",
                session_factory=Boom(),
            )

        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert warnings, f"记账失败没有 WARNING：{[r.levelname for r in caplog.records] or '什么也没记'}"
        assert "init_db" in " ".join(r.getMessage() for r in warnings), "文案必须给出修复动作"

    async def test_recording_survives_caller_rollback(self, test_db):
        """★ 记账写在自己的会话里，不随调用方回滚

        LLM 调用已经发生、钱已经花掉。如果记账挂在调用方事务上，
        业务一旦回滚（比如答题因为别的原因失败），这笔开销就凭空消失 ——
        账本变成"只统计成功业务"的数字，而成本管理恰恰要知道**白花的那些**。
        """
        with llm_context(user_id="u-rollback"):
            await record_call(
                scene="s",
                provider="p",
                model="m",
                session_factory=test_db,
            )
            # 模拟调用方随后的业务回滚
            async with test_db() as db:
                db.add(
                    User(
                        id=str(uuid.uuid4()),
                        email="x@y.z",
                        username="x",
                        hashed_password="x",
                        is_active=True,
                    )
                )
                await db.rollback()

        rows = await _rows(test_db)
        assert len(rows) == 1, "调用方回滚把账目一起回滚掉了"


# ---------------------------------------------------------------------------
# 聚合
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestSummarizeUsage:
    async def _seed(self, test_db):
        uid = await _make_user(test_db)
        other = await _make_user(test_db)
        plan = [
            # (user, note, scene, prompt, completion, cached, cost, success)
            (uid, "n1", "extract_knowledge_points", 1000, 200, 800, None, True),
            (uid, "n1", "summarize_chapter", 500, 100, 0, None, True),
            (uid, "n2", "rag_answer", 3000, 400, 0, None, True),
            (uid, "n2", "rag_answer", 3000, 0, 0, None, False),
            (other, "n9", "rag_answer", 9999, 999, 0, None, True),
        ]
        for user_id, note_id, scene, p, c, cached, cost, ok in plan:
            await record_call(
                scene=scene,
                provider="deepseek",
                model="deepseek-chat",
                usage={"prompt_tokens": p, "completion_tokens": c, "prompt_cache_hit_tokens": cached},
                success=ok,
                session_factory=test_db,
                context=LLMContext(user_id=user_id, note_id=note_id, task="t"),
            )
        return uid, other

    async def test_totals_are_scoped_to_the_user(self, test_db):
        """★ 聚合必须按用户隔离 —— 把别人的花费算到我头上是最严重的错误"""
        uid, _ = await self._seed(test_db)
        async with test_db() as db:
            result = await summarize_usage(db, user_id=uid, group_by="none")
        totals = result["totals"]
        assert totals["calls"] == 4, "把其他用户的调用算进来了"
        assert totals["total_tokens"] == 1000 + 200 + 500 + 100 + 3000 + 400 + 3000
        assert totals["cached_tokens"] == 800

    async def test_group_by_scene_orders_by_volume(self, test_db):
        uid, _ = await self._seed(test_db)
        async with test_db() as db:
            result = await summarize_usage(db, user_id=uid, group_by="scene")
        keys = [g["key"] for g in result["groups"]]
        assert keys[0] == "rag_answer"
        by_scene = {g["key"]: g for g in result["groups"]}
        # 同一场景的两次调用（一成一败）要合并成一组，并分别计数
        assert by_scene["rag_answer"]["calls"] == 2
        assert by_scene["rag_answer"]["failed_calls"] == 1

    async def test_group_by_note(self, test_db):
        uid, _ = await self._seed(test_db)
        async with test_db() as db:
            result = await summarize_usage(db, user_id=uid, group_by="note")
        by_note = {g["key"]: g for g in result["groups"]}
        assert by_note["n1"]["calls"] == 2
        assert by_note["n2"]["calls"] == 2

    async def test_cost_known_calls_exposes_partial_pricing(self, test_db):
        """★ `total_cost` 单独看会骗人，必须同时给出"有价格的行数"

        5 行里只有 1 行有价格时，`sum(cost)` 会是一个偏小但不为零的数字 ——
        看起来完全正常。并列 `cost_known_calls / calls` 才说得清。
        """
        uid = await _make_user(test_db)
        for cost in (None, None, 1.5):
            await record_call(
                scene="s",
                provider="p",
                model="m",
                session_factory=test_db,
                context=LLMContext(user_id=uid),
            )
            async with test_db() as db:
                row = await _latest_call_row(db, uid)
                row.cost = cost
                await db.commit()

        async with test_db() as db:
            result = await summarize_usage(db, user_id=uid, group_by="none")
        totals = result["totals"]
        assert totals["calls"] == 3
        assert totals["cost_known_calls"] == 1
        assert totals["cost"] == pytest.approx(1.5)

    async def test_time_window_is_half_open(self, test_db):
        """时间窗左闭右开：边界行不会被算进两个窗口

        ⚠️ 这里刻意**不**用硬编码的时间常量做窗口。原实现写的是
        `since=NOW-1d, until=NOW+1d`（`NOW` 是写测试那天的时间），
        于是这条用例是一颗**定时炸弹**：只要机器时钟超过 `NOW+1d`，
        插入的行就落在窗口之外，用例开始失败 —— 而失败原因与"半开边界"
        这个被测性质毫无关系。实测（2026-09-13 机器时钟跳到两天后）
        它就是这样变红的。

        现在改成以**行自己的 `created_at`** 为基准构造窗口：
        这样无论什么时候跑，测的都还是"左闭右开"这件事。
        """
        uid = await _make_user(test_db)
        await record_call(
            scene="s",
            provider="p",
            model="m",
            session_factory=test_db,
            context=LLMContext(user_id=uid),
        )
        async with test_db() as db:
            created = (await db.execute(select(LLMCall))).scalars().one().created_at
            inside = await summarize_usage(
                db,
                user_id=uid,
                since=created - timedelta(seconds=1),
                until=created + timedelta(seconds=1),
            )
            # 右边界**开**：until 恰好等于该行时刻时，不应包含它
            boundary = await summarize_usage(
                db,
                user_id=uid,
                since=created - timedelta(seconds=1),
                until=created,
            )
            after = await summarize_usage(db, user_id=uid, since=created + timedelta(seconds=1))

        assert inside["totals"]["calls"] == 1
        assert boundary["totals"]["calls"] == 0, "until 应当是开区间（不包含边界行）"
        assert after["totals"]["calls"] == 0

    async def test_unknown_group_by_raises(self, test_db):
        """不支持的维度要显式报错，而不是静默返回一个空分组"""
        async with test_db() as db:
            with pytest.raises(ValueError):
                await summarize_usage(db, group_by="user_id")

    async def _seed_costs(self, test_db, rows):
        """按 `(scene, cost, currency)` 造几行**已定价**的调用

        ⚠️ 直接改库而不是走 `record_call` 的价表：这条用例测的是**聚合口径**，
        价格从哪来与它无关；而走价表就得为了造"跨币种"而去改 provider，
        被测性质反而被遮住。
        """
        uid = await _make_user(test_db)
        for scene, _, _ in rows:
            await record_call(
                scene=scene,
                provider="p",
                model="m",
                session_factory=test_db,
                context=LLMContext(user_id=uid),
            )
        async with test_db() as db:
            stored = (await db.execute(select(LLMCall).order_by(LLMCall.id))).scalars().all()
            # 按插入顺序对不上 UUID 排序，因此按 scene 分组后再配金额
            assert len(stored) == len(rows), "夹具行数不对，下面的断言会失去意义"
            by_scene: dict[str, list] = {}
            for row in stored:
                by_scene.setdefault(row.scene, []).append(row)
            for scene, cost, currency in rows:
                row = by_scene[scene].pop(0)
                row.cost = cost
                row.currency = currency
            await db.commit()
        return uid

    async def test_mixed_currency_cost_is_not_summed(self, test_db):
        """★ P1-1：USD 与 CNY **不相加**（审计实测过的那条：1.00 + 2.00 = 3.0）

        改造前 `sum(LLMCall.cost)` 会给出 3.0，而报表的 `currency` 取的是
        **当前配置 provider** 的币种 ⇒ 那个 3.0 被读成"3 美元"。
        现在：`cost` 为 None（不给数字）、`mixed_currency=True`、
        真相在 `cost_by_currency` 里。
        """
        uid = await self._seed_costs(
            test_db,
            [
                ("rag_answer", 1.0, "USD"),
                ("extract_knowledge_points", 2.0, "CNY"),
            ],
        )

        async with test_db() as db:
            result = await summarize_usage(db, user_id=uid, group_by="none")
        totals = result["totals"]

        assert set(totals["cost_by_currency"]) == {"USD", "CNY"}
        assert totals["cost_by_currency"]["USD"] == pytest.approx(1.0)
        assert totals["cost_by_currency"]["CNY"] == pytest.approx(2.0)
        assert totals["mixed_currency"] is True
        assert totals["cost"] is None, "跨币种必须拒绝给一个数字（不给 3.0，也不给 0）"
        assert totals["cost"] != 3.0, "两个币种被直接加在一起了 —— 这正是 P1-1"
        assert totals["cost_known_calls"] == 2

    async def test_single_currency_cost_still_behaves_like_before(self, test_db):
        """★ 向后兼容：只有一种币种时 `cost` 仍是该币种的和

        现实里的常态就是这一种（当前部署只走一个供应商）。改造不能把
        "能给出正确数字"的场景也变成 None —— 那会让前端从"显示金额"
        退化成"永远显示未知"。
        """
        uid = await self._seed_costs(
            test_db,
            [
                ("rag_answer", 1.0, "USD"),
                ("extract_knowledge_points", 2.5, "USD"),
            ],
        )

        async with test_db() as db:
            result = await summarize_usage(db, user_id=uid, group_by="none")
        totals = result["totals"]

        assert totals["cost"] == pytest.approx(3.5), "单币种时应当与改造前逐字一致"
        assert totals["cost_by_currency"] == {"USD": pytest.approx(3.5)}
        assert totals["mixed_currency"] is False

    async def test_group_cost_keeps_currencies_apart_per_group(self, test_db):
        """★ 分组维度上同样不许跨币种相加（只修 totals 等于没修）

        `scene_a` 混了两种币种 ⇒ 它的 `cost` 为 None；`scene_b` 只有一种 ⇒
        照常给数字。若只在 totals 上分组、分组行仍用 `sum(cost)`，
        报表里"哪个场景最贵"照样是一个贴错单位的数字。
        """
        uid = await self._seed_costs(
            test_db,
            [
                ("scene_a", 1.0, "USD"),
                ("scene_a", 2.0, "CNY"),
                ("scene_b", 0.5, "USD"),
            ],
        )

        async with test_db() as db:
            result = await summarize_usage(db, user_id=uid, group_by="scene")
        by_scene = {g["key"]: g for g in result["groups"]}

        assert by_scene["scene_a"]["mixed_currency"] is True
        assert by_scene["scene_a"]["cost"] is None
        assert by_scene["scene_a"]["cost_by_currency"] == {
            "USD": pytest.approx(1.0),
            "CNY": pytest.approx(2.0),
        }

        assert by_scene["scene_b"]["mixed_currency"] is False
        assert by_scene["scene_b"]["cost"] == pytest.approx(0.5)
        assert by_scene["scene_b"]["cost_by_currency"] == {"USD": pytest.approx(0.5)}

        # 合计层同理：不给数字，而不是 3.5
        assert result["totals"]["mixed_currency"] is True
        assert result["totals"]["cost"] is None


@pytest.mark.asyncio
class TestUsageAPI:
    """HTTP 契约：接口只返回**当前用户**的数据"""

    _ip_seq = 300

    def _client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        type(self)._ip_seq += 1
        return TestClient(app, client=(f"198.51.100.{type(self)._ip_seq}", 9402))

    def _auth(self) -> tuple[dict, str]:
        import re

        suffix = uuid.uuid4().hex[:8]
        resp = self._client().post(
            "/api/auth/register",
            json={
                "email": f"llm{suffix}@example.com",
                "username": f"llm{suffix}",
                "password": "LlmPass123!",
            },
        )
        assert resp.status_code in (200, 201), resp.text
        headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}
        me = self._client().get("/api/auth/me", headers=headers).json()
        assert re.match(r"^[0-9a-f-]{36}$", me["id"])
        return headers, me["id"]

    def test_requires_auth(self, test_db):
        assert self._client().get("/api/llm/usage").status_code == 401

    def test_empty_usage_is_honest(self, test_db):
        """没有调用时返回 0，并明确说明**这个 0 是怎么来的**

        A4 之后价格有三层来源，"有没有价格"不再是"用户填没填 .env"：
        默认价表按 (provider, model) 命中时金额算得出来。因此这里断言的是
        **来源被如实标注**（`price_source`），而不是"一定为 false"。
        """
        headers, _ = self._auth()
        resp = self._client().get("/api/llm/usage", headers=headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["totals"]["calls"] == 0
        # 必须告诉调用方"这个 0 不代表没花钱"，且说清依据是什么
        assert body["price_source"] in ("config", "default_table", "none")
        if body["price_configured"]:
            assert body["currency"] in ("CNY", "USD")
            assert body["price_source"] != "none"
        else:
            assert body["currency"] is None
            assert body["price_source"] == "none"
            assert body["price_note"], "价格未知时必须给原因，不能只留一个 0"

    def test_default_price_table_is_reported_with_its_source(self, test_db):
        """★ 用默认价表时必须回传**来源 URL 与取证日期**

        这是"不凭空编价格"的读侧：界面/调用方看到的不是一个孤零零的数字，
        而是"0.30 USD/M，来自这个页面的 2026-11-22 牌价"。
        """
        headers, _ = self._auth()
        body = self._client().get("/api/llm/usage", headers=headers).json()

        if body["price_source"] != "default_table":  # 显式配置了 LLM_PRICE_* 的环境
            pytest.skip("当前环境显式配置了单价，默认价表不参与解析")
        assert body["price_source_url"].startswith("https://")
        assert body["price_checked_at"] == "2026-11-22"
        assert body["price_note"], "默认价表必须带上计价口径说明（峰谷/免费/分档）"

    def test_rejects_unknown_group_by(self, test_db):
        headers, _ = self._auth()
        resp = self._client().get("/api/llm/usage?group_by=secret", headers=headers)
        assert resp.status_code == 400

    def test_price_time_tiered_is_reported(self, test_db):
        """★ 响应里必须带 `price_time_tiered`，且与价表**实际**一致

        "这个金额是不是上界"有两个独立原因（命中档缺失 / 没有时段维度），
        界面要分别展示，所以字段必须存在且不许恒为 False。
        """
        headers, _ = self._auth()
        body = self._client().get("/api/llm/usage", headers=headers).json()
        assert "price_time_tiered" in body
        assert isinstance(body["price_time_tiered"], bool)
        if body["price_source"] == "default_table":
            # 当前环境走价表 ⇒ 结论由价表决定，不许是"写死的 False"
            from app.config import configured_provider_and_model, get_settings, resolve_llm_price

            provider, model = configured_provider_and_model(get_settings())
            expected = resolve_llm_price(provider, model, get_settings()).has_time_tier
            assert body["price_time_tiered"] is expected

    def test_explicit_config_with_hit_price_is_reported_as_configured(self, test_db, monkeypatch):
        """★ 任务 B 的读侧：显式配置也配了命中价 ⇒ `price_cache_hit_configured=True`

        ## 这条为什么必须打补丁而不是读真 `.env`

        真实部署里 `LLM_PRICE_*` 默认全 0（走价表），所以"显式配置"这条路
        在正常环境下**永远不会被走到**；不注入就永远测不到它。注入点在
        `app.config.get_settings`（`api/llm.py` 在函数体内 import 它），
        注入的桩没有 `get_llm_config()` ⇒ `configured_provider_and_model`
        返回 `(None, None)`，于是显式配置就是唯一的价格来源。

        钉三件事：① 命中档被认成"已知"；② 显式配置**没有**时段维度
        （`price_time_tiered=False`，与"价表里没有谷时档"是同一语义）；
        ③ `price_source=config` 且 `currency` 取配置里的币种。
        """
        from app.config import get_settings as real_get_settings

        stub = _Settings(in_price=2.0, out_price=8.0, currency="CNY", hit_price=0.5)
        monkeypatch.setattr("app.config.get_settings", lambda: stub)
        assert real_get_settings is not None  # 保持 import 被使用（同一模块对象）

        headers, _ = self._auth()
        resp = self._client().get("/api/llm/usage", headers=headers)

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["price_source"] == "config"
        assert body["price_configured"] is True
        assert body["price_cache_hit_configured"] is True, "显式配置的命中价必须被认出来（任务 B）"
        assert body["price_time_tiered"] is False, "显式配置只有一个价"
        assert body["currency"] == "CNY"
        assert body["price_note"], "显式配置也要交代口径（命中档是否配置）"

    def test_explicit_config_without_hit_price_is_reported_as_upper_bound(self, test_db, monkeypatch):
        """没配命中价 ⇒ `price_cache_hit_configured=False`（界面据此提示"这是上界"）"""
        monkeypatch.setattr("app.config.get_settings", lambda: _Settings(in_price=2.0, out_price=8.0))

        headers, _ = self._auth()
        body = self._client().get("/api/llm/usage", headers=headers).json()

        assert body["price_source"] == "config"
        assert body["price_configured"] is True
        assert body["price_cache_hit_configured"] is False

    def test_only_returns_current_users_calls(self, test_db):
        """★ 不能通过这个接口看到别人的消费"""
        import asyncio

        headers_a, uid_a = self._auth()
        headers_b, uid_b = self._auth()

        async def _seed():
            for uid, tokens in ((uid_a, 100), (uid_b, 99999)):
                await record_call(
                    scene="rag_answer",
                    provider="p",
                    model="m",
                    usage={"prompt_tokens": tokens, "completion_tokens": 0},
                    session_factory=test_db,
                    context=LLMContext(user_id=uid),
                )

        asyncio.run(_seed())

        body_a = self._client().get("/api/llm/usage", headers=headers_a).json()
        assert body_a["totals"]["calls"] == 1
        assert body_a["totals"]["prompt_tokens"] == 100, "看到了其他用户的用量"

        body_b = self._client().get("/api/llm/usage", headers=headers_b).json()
        assert body_b["totals"]["prompt_tokens"] == 99999

    def test_group_by_scene_returns_groups(self, test_db):
        """★ 分组结果的**键集合**与**行数**都必须只来自本用例插入的那 2 行

        ## 为什么这里要额外校验"库是哪一个"（2026-11-23 M1）

        这条用例曾经在**全量**里偶发红、单文件连跑三次全绿，而它的红完全无法归因：

            assert {g["key"] for g in body["groups"]} == {"extract_knowledge_points", "rag_answer"}

        "分组多了一个"既可能是聚合口径坏了，也可能是**读的根本不是这个用例造的库**
        （真库 `llm_calls` 有几千行历史、几十个 scene，症状与前者一模一样）。
        `record_call` 又会静默吞掉写入失败（记账是旁路），所以"写没写进去"也不可见。

        因此这里分三段钉住，任何一段坏掉都给出**指向性**的报错：

        1. 引擎必须指向临时库（不是真库）—— 读侧的前提；
        2. `record_call` 的 2 行必须真的落在这个临时库里 —— 写侧的前提；
        3. 接口返回的分组/行数才等于这 2 行 —— 被测性质本身。
        """
        import asyncio

        from app import database as db_mod

        engine_url = str(db_mod.get_engine().url)
        assert "tmp_test" in engine_url.replace("\\", "/"), (
            f"用例没跑在临时库上，后面的断言失去意义（引擎: {engine_url}）"
        )

        headers, uid = self._auth()

        async def _seed():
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

        async def _stored():
            async with test_db() as db:
                return (await db.execute(select(LLMCall).where(LLMCall.user_id == uid))).scalars().all()

        stored = asyncio.run(_stored())
        assert len(stored) == 2, (
            f"`record_call` 没有把 2 行落进临时库（实际 {len(stored)} 行）—— "
            "记账会静默吞掉写入失败，先看日志里的「LLM 记账写入失败」再怀疑聚合口径"
        )
        assert {row.scene for row in stored} == {"extract_knowledge_points", "rag_answer"}

        body = (
            self._client()
            .get(
                "/api/llm/usage?group_by=scene",
                headers=headers,
            )
            .json()
        )
        assert {g["key"] for g in body["groups"]} == {"extract_knowledge_points", "rag_answer"}, (
            f"分组键不是本用例插入的那两个（引擎: {engine_url}）: {body.get('groups')}"
        )
        assert body["totals"]["calls"] == 2, f"总数不是 2 行 —— body={body.get('totals')}"

    def test_quota_is_reported_as_unlimited_by_default(self, test_db):
        """默认不限额时必须如实返回"不限"，而不是一个 0 的上限"""
        headers, _ = self._auth()
        body = self._client().get("/api/llm/usage", headers=headers).json()
        assert body["quota"]["token_limit"] == 0
        assert body["quota"]["exceeded"] is False

    def test_mixed_currency_reports_no_combined_number(self, test_db):
        """★ P1-1 的 HTTP 契约：跨币种时 `totals.cost` 是 null，真相在 `cost_by_currency`

        这条盯的是**前端能拿到的东西**：审计实测的旧行为是
        `cost=3.0 / currency=USD`（两个币种被加成一个数字再贴标签）。
        现在必须给出 `cost: null` + 分币种明细，前端才有机会正确渲染。
        """
        import asyncio

        headers, uid = self._auth()

        async def _seed():
            for cost, currency in ((1.0, "USD"), (2.0, "CNY")):
                await record_call(
                    scene="rag_answer",
                    provider="p",
                    model="m",
                    session_factory=test_db,
                    context=LLMContext(user_id=uid),
                )
                async with test_db() as db:
                    row = await _latest_call_row(db, uid)
                    row.cost = cost
                    row.currency = currency
                    await db.commit()

        asyncio.run(_seed())

        body = self._client().get("/api/llm/usage", headers=headers).json()
        totals = body["totals"]
        assert totals["cost"] is None, f"跨币种不许回传一个合计数（改造前是 3.0 且标成 USD）: totals={totals}"
        assert totals["mixed_currency"] is True, f"totals={totals}"
        assert totals["cost_by_currency"] == {"USD": 1.0, "CNY": 2.0}, f"totals={totals}"
        assert totals["cost_known_calls"] == 2, f"totals={totals}"


# ---------------------------------------------------------------------------
# 配额（阶段 4.3）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestQuotaCheck:
    """`check_quota` 的判定逻辑

    这一层的难点全在**边界与失效**上：多一次调用就超了没有？
    "算不出金额"时那个上限到底是生效还是没生效？
    """

    async def _seed_tokens(self, test_db, uid: str, tokens: int) -> None:
        await record_call(
            scene="s",
            provider="p",
            model="m",
            usage={"prompt_tokens": tokens, "completion_tokens": 0},
            session_factory=test_db,
            context=LLMContext(user_id=uid),
        )

    async def test_unlimited_by_default_does_not_touch_the_database(self, test_db):
        """★ 默认不限额时**不查库**

        配额检查在每次 LLM 调用的热路径上。若默认也要查一次，
        就等于给所有没开这个功能的部署平白加一次 DB 往返。
        """

        class ExplodingFactory:
            def __call__(self):
                raise AssertionError("不限额时不应访问数据库")

        status = await acc.check_quota(
            "u1",
            settings=_Settings(),
            session_factory=ExplodingFactory(),
        )
        assert status.unlimited and not status.exceeded

    async def test_no_user_means_unlimited(self, test_db):
        """无法归属的调用拦不住，也不该拦（否则会把所有人的调用都拒掉）"""
        status = await acc.check_quota(None, settings=_Settings())
        assert not status.exceeded

    async def test_under_limit_passes(self, test_db):
        uid = await _make_user(test_db)
        await self._seed_tokens(test_db, uid, 300)
        quota = _Settings()
        quota.llm_daily_token_quota = 1000
        status = await acc.check_quota(uid, settings=quota, session_factory=test_db)
        assert status.exceeded is False
        assert status.tokens_used == 300
        assert status.ratio == pytest.approx(0.3)

    async def test_at_limit_is_exceeded(self, test_db):
        """★ 边界包含：用满即拦（`>=` 而不是 `>`）

        用 `>` 会让"上限 1000"实际允许 1000 之后的**下一次**调用通过 ——
        上限就不再是上限了。
        """
        uid = await _make_user(test_db)
        await self._seed_tokens(test_db, uid, 1000)
        quota = _Settings()
        quota.llm_daily_token_quota = 1000
        status = await acc.check_quota(uid, settings=quota, session_factory=test_db)
        assert status.exceeded is True
        assert "token" in (status.reason or "")

    async def test_usage_of_other_users_does_not_count(self, test_db):
        """★ 配额按用户各自计算 —— 别人用超了不该把我拦住"""
        mine = await _make_user(test_db)
        other = await _make_user(test_db)
        await self._seed_tokens(test_db, other, 99999)
        await self._seed_tokens(test_db, mine, 10)
        quota = _Settings()
        quota.llm_daily_token_quota = 1000
        status = await acc.check_quota(mine, settings=quota, session_factory=test_db)
        assert status.exceeded is False
        assert status.tokens_used == 10

    async def test_cost_quota_requires_prices_and_says_so(self, test_db):
        """★ 配了金额上限但没配单价 → 上限**无法执行**，必须如实标记

        静默失效的保护是最危险的一种：用户以为设了上限，实际毫无作用，
        而且没有任何迹象表明这一点。

        ⚠️ 2026-11-25（成本审计）：`cost_limit` **不再**被置 0。
        一个字段两种语义（`0 = 不限` vs `0 = 配了但失效`）让这个数不可读 ——
        `api/llm.py` 一直把 0 当"不限"。现在"是否生效"只由 `cost_enforceable`
        表达，失效原因必须出现在 `reason` 里（不超限也要有）。
        """
        acc.reset_quota_warnings()
        uid = await _make_user(test_db)
        await self._seed_tokens(test_db, uid, 100)
        quota = _Settings()  # 未配单价
        quota.llm_daily_cost_quota = 1.0
        status = await acc.check_quota(uid, settings=quota, session_factory=test_db)
        assert status.cost_enforceable is False
        assert status.cost_limit == 1.0, "配置值必须原样返回（否则 0 又被读成'不限'）"
        assert status.exceeded is False, "算不出金额就不能按金额拦截"
        # 不超限也要说清"为什么没生效" —— 静默失效正是要消灭的形态
        assert status.reason and "未生效" in status.reason, status.reason
        assert status.cost_coverage == 0.0, "一笔都算不出价 ⇒ 覆盖率 0"
        assert status.unpriced_calls == 1, "那 1 笔就是算不出价的那一笔"

    async def test_cost_quota_enforced_when_prices_configured(self, test_db):
        uid = await _make_user(test_db)
        priced = _Settings(in_price=2.0, out_price=8.0)
        # 100 万 prompt token @ 2.0/百万 = 2.0 元
        await record_call(
            scene="s",
            provider="p",
            model="m",
            usage={"prompt_tokens": 1_000_000, "completion_tokens": 0},
            session_factory=test_db,
            context=LLMContext(user_id=uid),
            settings=priced,
        )
        # 先确认成本真的被算出来并落了库（否则下面拦的是别的东西）
        async with test_db() as db:
            usage = await summarize_usage(db, user_id=uid, group_by="none")
        assert usage["totals"]["cost"] == pytest.approx(2.0)

        priced.llm_daily_cost_quota = 1.0
        status = await acc.check_quota(uid, settings=priced, session_factory=test_db)
        assert status.cost_enforceable is True
        assert status.exceeded is True
        assert "花费" in (status.reason or "")

    async def test_cost_quota_is_disabled_when_currencies_are_mixed(self, test_db):
        """★ P1-1 与配额的交界：跨币种时金额上限**无法执行**，而且要说出来

        今日账本里有 USD + CNY 时，`cost` 是 None（不相加）。若拿 0.0 去比上限，
        这个保护就成了"永远不触发"的摆设；若随手取一个币种去比，会在错误的
        时间拦住用户。两者都是静默失效 —— 这里选择如实标记 + 一次 WARNING。
        """
        acc.reset_quota_warnings()
        uid = await _make_user(test_db)
        for cost, currency in ((1.0, "USD"), (2.0, "CNY")):
            await record_call(
                scene="s",
                provider="p",
                model="m",
                session_factory=test_db,
                context=LLMContext(user_id=uid),
            )
            async with test_db() as db:
                row = await _latest_call_row(db, uid)
                row.cost = cost
                row.currency = currency
                await db.commit()

        quota = _Settings(in_price=2.0, out_price=8.0)  # 价格是**已知**的
        quota.llm_daily_cost_quota = 1.0
        status = await acc.check_quota(uid, settings=quota, session_factory=test_db)

        assert status.cost_enforceable is False, "跨币种时金额上限不可能真的生效"
        assert status.cost_limit == 1.0, "配置值原样返回（生效与否只看 cost_enforceable）"
        assert status.cost_used == 0.0, "跨币种不许给出一个'合计已用金额'"
        assert status.exceeded is False, "算不出可比金额就不能按金额拦截"

    async def test_record_call_prices_end_to_end(self, test_db):
        """★ 配了单价就必须真的把 cost 算进库

        这条盯的是 `record_call` → `estimate_cost` 的配置传递：
        中间任何一环忘了把 settings 传下去，落库的 cost 都会静默变成 NULL，
        而 NULL 在报表里看起来只是"没配价格"，不会有人怀疑是代码问题。
        """
        await record_call(
            scene="s",
            provider="p",
            model="m",
            usage={"prompt_tokens": 500_000, "completion_tokens": 250_000},
            session_factory=test_db,
            settings=_Settings(in_price=2.0, out_price=8.0),
        )
        rows = await _rows(test_db)
        # 0.5M × 2.0 + 0.25M × 8.0 = 1.0 + 2.0
        assert rows[0].cost == pytest.approx(3.0)
        assert rows[0].currency == "CNY"

    async def test_prompt_version_comes_from_the_context(self, test_db):
        """★ A4：`llm_context(prompt_version=...)` 的值要真的落库

        它是"这一次用的到底是哪一版"的唯一真相来源（scene 只能表达场景）。
        没声明 ⇒ NULL，不回填、不猜。
        """
        with llm_context(user_id=None, prompt_version="4"):
            await record_call(
                scene="generate_questions",
                provider="p",
                model="m",
                session_factory=test_db,
            )
        await record_call(
            scene="generate_questions",
            provider="p",
            model="m",
            session_factory=test_db,
        )

        rows = await _rows(test_db)
        assert rows[0].prompt_version == "4"
        assert rows[1].prompt_version is None, "没声明版本时应当记 NULL，而不是猜一个"

    async def test_explicit_prompt_version_beats_the_context(self, test_db):
        """显式参数 > 上下文（网关按 scene 推出来的那个会走参数）"""
        with llm_context(prompt_version="1"):
            await record_call(
                scene="generate_questions",
                provider="p",
                model="m",
                session_factory=test_db,
                prompt_version="5",
            )

        rows = await _rows(test_db)
        assert rows[0].prompt_version == "5"


@pytest.mark.asyncio
class TestQuotaEnforcement:
    """配额在**真正花钱的地方**生效：阶段 4.1 之后那里是 `LLMGateway`

    （改造前是 `LLMService.chat_detailed`；网关就是把它整段搬过去的，
    所以这些用例的断言一个字都没改，只改了"内部方法挂在哪"。）
    """

    async def test_llm_call_is_rejected_before_any_network_request(
        self,
        test_db,
        monkeypatch,
    ):
        """★ 超限时**一个网络请求都不发**

        这与"发了再回滚"有本质区别：token 已经花掉了。
        """
        from app.services import llm_service as llm_mod
        from app.services.llm import gateway as gateway_mod
        from app.services.llm_accounting_service import LLMQuotaExceeded

        uid = await _make_user(test_db)
        await record_call(
            scene="s",
            provider="p",
            model="m",
            usage={"prompt_tokens": 5000, "completion_tokens": 0},
            session_factory=test_db,
            context=LLMContext(user_id=uid),
        )

        calls = {"posted": 0}

        class FakeClient:
            async def post(self, *a, **k):
                calls["posted"] += 1
                raise AssertionError("配额已超，却仍然发起了请求")

        # 阶段 4.1 起 `get_llm_client` 由网关模块直接持有并调用，
        # 因此要打网关模块的属性才拦得住（打 llm_service 已经拦不住任何东西）
        monkeypatch.setattr(gateway_mod, "get_llm_client", lambda: FakeClient())
        _patch_quota(monkeypatch, token_quota=1000)

        service = llm_mod.LLMService()
        with llm_context(user_id=uid):
            with pytest.raises(LLMQuotaExceeded):
                await service.chat_detailed(
                    [{"role": "user", "content": "hi"}],
                    scene="test",
                )
        assert calls["posted"] == 0

    async def test_stream_is_rejected_before_yielding_anything(
        self,
        test_db,
        monkeypatch,
    ):
        """★ 流式路径要在**产出第一个 token 之前**拦住

        否则用户会先看到半截回答再断掉 —— 比一开始就拒绝更糟，
        而且前半个回答的 token 已经付过钱了。
        """
        from app.services import llm_service as llm_mod
        from app.services.llm_accounting_service import LLMQuotaExceeded

        uid = await _make_user(test_db)
        await record_call(
            scene="s",
            provider="p",
            model="m",
            usage={"prompt_tokens": 5000, "completion_tokens": 0},
            session_factory=test_db,
            context=LLMContext(user_id=uid),
        )
        _patch_quota(monkeypatch, token_quota=1000)

        service = llm_mod.LLMService()
        with llm_context(user_id=uid):
            with pytest.raises(LLMQuotaExceeded):
                async for _ in service.chat_stream(
                    [{"role": "user", "content": "hi"}],
                    scene="test",
                ):  # pragma: no cover - 不应产出任何内容
                    pytest.fail("配额已超却仍然产出了 token")

    async def test_no_user_context_is_not_blocked(self, test_db, monkeypatch):
        """没有上下文时放行（已知缺口：拦不住算不到人头上的调用）"""
        from app.services import llm_service as llm_mod

        _patch_quota(monkeypatch, token_quota=1)
        service = llm_mod.LLMService()
        # 没有 user_id 时 `_enforce_quota` 在第一行就返回，不查库也不抛错
        # （直接验证内部策略：这里是唯一能确定"放行"而非"恰好没抛"的入口）
        await service.gateway._enforce_quota("test")

    async def test_under_quota_passes_through(self, test_db, monkeypatch):
        """没超限时不得误拦 —— 误拦比漏拦更容易被发现，但同样是故障"""
        from app.services import llm_service as llm_mod

        uid = await _make_user(test_db)
        await record_call(
            scene="s",
            provider="p",
            model="m",
            usage={"prompt_tokens": 10, "completion_tokens": 0},
            session_factory=test_db,
            context=LLMContext(user_id=uid),
        )
        _patch_quota(monkeypatch, token_quota=1000)
        service = llm_mod.LLMService()
        with llm_context(user_id=uid):
            await service.gateway._enforce_quota("test")  # 不抛即通过


def _patch_quota(monkeypatch, *, token_quota: int = 0, cost_quota: float = 0.0):
    """把配额阈值注入 `check_quota`，其余逻辑（查库、判定）走真实实现

    ⚠️ 必须在 `monkeypatch.setattr` **之前**捕获原函数 ——
    否则包装函数会调用自己被替换后的版本，直接无限递归
    （本轮实测踩到：`RecursionError: maximum recursion depth exceeded`）。
    """
    original = acc.check_quota

    class QuotaSettings(_Settings):
        llm_daily_token_quota = token_quota
        llm_daily_cost_quota = cost_quota

    async def _inner(user_id, *, settings=None, session_factory=None):  # noqa: ARG001
        return await original(
            user_id,
            settings=QuotaSettings(),
            session_factory=session_factory,
        )

    monkeypatch.setattr(acc, "check_quota", _inner)
    # `LLMGateway._enforce_quota`（阶段 4.1 前是 `llm_service` 上的同名方法）
    # 用的是**函数内 import**，每次调用都重新取 `acc.check_quota`，
    # 因此直接打这个模块属性即可生效，不需要再打网关模块。
    return QuotaSettings()


# ---------------------------------------------------------------------------
# 旁路故障必须响亮（2026-11 审计乙 P1-3）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestSidePathFailuresAreLoud:
    """★ P1-3：缓存读失败的日志级别

    缓存与记账都是**旁路**：失败不影响用户请求，这是对的。但"默默失败"是
    另一件事 —— schema 没迁移时缓存读会**每条**都抛 `no such column`，
    表现是"缓存恒不命中、每次全价"，而改造前的 DEBUG 让它在默认日志级别下
    **完全不可见**：业务全绿，钱却一直按全价花。

    这里钉两件事：① 级别必须是 WARNING；② 文案必须点出"schema 未迁移 +
    `init_db()`"，否则运维只知道"缓存有问题"，不知道该跑什么。
    """

    async def test_cache_lookup_failure_logs_a_warning_with_the_schema_hint(self, caplog):
        from sqlalchemy.exc import OperationalError

        from app.services import llm_cache_service

        class BrokenDB:
            """每次查询都像"缺列"那样炸（与审计 P1-3 的实测形态一致）"""

            async def execute(self, *args, **kwargs):
                raise OperationalError(
                    "SELECT llm_cache.id FROM llm_cache",
                    {},
                    Exception("no such column: llm_cache.scene"),
                )

        with caplog.at_level(logging.WARNING, logger="app.services.llm_cache_service"):
            hit = await llm_cache_service.lookup(BrokenDB(), "k" * llm_cache_service.KEY_LEN)

        assert hit is None, "缓存读失败必须当作未命中（缓存是旁路，不能让调用失败）"
        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert warnings, (
            "缓存读失败只记了 "
            f"{[r.levelname for r in caplog.records] or '什么也没记'} —— "
            "默认日志级别下看不到，于是「忘了跑 init_db()」的代价落在最贵的旁路上"
        )
        message = " ".join(r.getMessage() for r in warnings)
        assert "llm_cache.scene" in message, "文案里必须点出缺的是哪一列，否则读者不知道该跑什么"
        assert "init_db" in message, "文案里必须给出修复动作（跑一次 init_db()）"

    async def test_gateway_cache_lookup_failure_is_also_a_warning(self, test_db, caplog, monkeypatch):
        """网关层那半截（连会话工厂都取不到）也必须响

        两处都提级才算修完：`llm_cache_service.lookup` 负责"查询炸了"，
        网关负责"会话都开不了"。只提一处等于把另一半故障继续藏在 DEBUG 里。
        """
        from app import database as db_mod
        from app.services.llm.gateway import LLMGateway

        def _broken_factory():
            raise RuntimeError("数据库不可用")

        monkeypatch.setattr(db_mod, "get_session_factory", _broken_factory)
        gateway = LLMGateway(
            api_key="k",
            model="m",
            base_url="http://example.invalid",
            provider="p",
            max_retries=0,
            retry_delay=0.0,
            cache_enabled=True,
            cache_ttl_days=30,
        )

        with caplog.at_level(logging.WARNING, logger="engramnote.llm"):
            hit = await gateway._lookup_cache("k" * 32, "scene")

        assert hit is None
        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert warnings, f"网关层的缓存读失败没有 WARNING：{[r.levelname for r in caplog.records]}"
        message = " ".join(r.getMessage() for r in warnings)
        assert "init_db" in message, "两处的文案必须一致，都指向同一个修复动作"


# ---------------------------------------------------------------------------
# 成本保护的两个维度同时失效（2026-11-25 成本审计 P0-A / P0-B）
#
# 这两条 P0 的共同点是**闸看着生效、实际没生效**：
#
# | P0 | 形态 | 后果 |
# |---|---|---|
# | A | 91.4% 的记账行没有 `user_id`（`generate_questions` 1696/1696 全 NULL） | 闸与 `/usage` 只看见 24.6% 的钱 |
# | B | `cost IS NULL` 的行按 0 计入闸值 | 闸欠算（实测 10 倍） |
#
# 下面五条各自钉住一个**具体形态**，而不是"字段存在"。
# ---------------------------------------------------------------------------

#: 配额业务日界（固定值）。`check_quota` 内部 import `today_start_utc`，
#: 所以 patch 模块属性即可把"今日"钉死 —— 否则这些断言会变成"看今天几点跑"的定时炸弹。
_FIXED_DAY_START = datetime(2026, 11, 25, 0, 0, tzinfo=timezone.utc)

#: 一个**谷时**时刻（2026-11-25 是周三；UTC 05:00 落在峰时窗口 [1,4)∪[6,10) 之外）。
#: 用例里会再断言一次 `price_period_at`，免得"哪个日期是周几"靠记忆。
_OFF_PEAK_AT = datetime(2026, 11, 25, 5, 0, tzinfo=timezone.utc)

#: 价表里的模型（`deepseek-v4.1-flash`：峰时 in $0.30/M、谷时 in $0.15/M）
_PRICED_MODEL = "deepseek-v4.1-flash"

#: 一个**价表里永远查不到**的模型名（`unpriced_*` 那几条用例的输入）
#:
#: ⚠️ 2026-11-26（决定三）：这里原本写的是真库那个旧名 `deepseek-v4-flash`，
#: 因为"价表里没有这个键"曾经是**事实**（真库 2024 行 `cost IS NULL` 全挂在它上面）。
#: 决定三把那条旧名登记进了 `config.LLM_DEFAULT_PRICE_TABLE`（按 Flash 同价，
#: 只为让 2026-10-09..10-23 那批历史调用在**读侧**可估）⇒ 它现在**可定价**了。
#:
#: 于是"未定价"这个形态必须换成一个**合成**名字：它不进价表，也不会因为
#: 哪天补登了某条真实旧名而让这几条用例忽然变红。被测性质一个字没改
#: （"查不到价 ⇒ 不许按 0 混进闸值 + 必须点名"）。
_UNPRICED_MODEL = "deepseek-v4-flash-legacy"


class _TableSettings(_Settings):
    """`_Settings` 的变体：声明"当前配置的 provider/model"指向**价表里的**模型

    ## 为什么需要这个子类

    `check_quota` 的 `price_configured` 问的是"当前配置的那个模型有没有价"
    （`resolve_llm_price(configured_provider_and_model(...))`）。基类桩没有
    `get_llm_config` ⇒ 永远回 `(None, None)` ⇒ 永远"价格未知"，
    而那个桩根本表达不出 P0-B 的核心形态：

        配置的模型**有价**，但账本里还躺着**别的模型**的未定价行 ——
        于是 `price_configured=True` 而闸值仍然少算了那部分钱。

    显式价留空（默认 0）让 `resolve_llm_price` 走**默认价表**分支
    （含峰谷分档），与生产默认配置一致；若把显式价填上，反而会盖掉时段维度。
    """

    def __init__(self, *args, provider="deepseek", model=_PRICED_MODEL, **kwargs):
        super().__init__(*args, **kwargs)
        self._provider = provider
        self._model = model

    def get_llm_config(self):
        return {"provider": self._provider, "model": self._model}


def _insert_row(
    *,
    user_id=None,
    note_id=None,
    provider="deepseek",
    model=_PRICED_MODEL,
    prompt_tokens=0,
    completion_tokens=0,
    total_tokens=None,
    cached=False,
    cost=None,
    currency=None,
    saved_tokens=None,
    created_at=_OFF_PEAK_AT,
    scene="generate_questions",
    task="generate_questions",
):
    """直接插一行 `llm_calls`（绕过 `record_call`，好让 `cost` 停在 NULL）

    为什么需要它：要复现"历史行没有 cost"这个形态，就必须能**手工**造出
    `cost IS NULL` 的行。走 `record_call` 只能造出"当时算得出价"的行，
    而这次审计的两条 P0 恰恰都在"算不出 / 没归属"的那一侧。
    """
    return LLMCall(
        user_id=user_id,
        note_id=note_id,
        task=task,
        scene=scene,
        provider=provider,
        model=model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens if total_tokens is None else total_tokens,
        cached=cached,
        saved_tokens=saved_tokens,
        cost=cost,
        currency=currency,
        success=True,
        created_at=created_at,
    )


async def _add_rows(session_factory, rows) -> None:
    async with session_factory() as db:
        for row in rows:
            db.add(row)
        await db.commit()


def _quota_pinned(monkeypatch, *, table=False, **kwargs):
    """把 `check_quota` 眼里的"今日"钉成 `_FIXED_DAY_START`，并给一份配额配置

    `table=True` 用 `_TableSettings`（当前配置的模型**在默认价表里**），
    这样才能表达 P0-B 的核心形态：**配置的模型有价、账本里却有别的模型没价**。
    """
    import app.utils.timeutil as timeutil

    monkeypatch.setattr(timeutil, "today_start_utc", lambda now=None: _FIXED_DAY_START)
    settings = _TableSettings(**kwargs) if table else _Settings(**kwargs)
    return settings


@pytest.mark.asyncio
class TestGenerateQuestionsIsAttributed:
    """P0-A ①：出题链路的每一行都必须有 `user_id`（回归钉子）"""

    async def test_generate_questions_rows_carry_user_id_and_note_id(self, test_db, monkeypatch):
        """★ 撤掉 `llm_context(user_id=…)` 这条必红

        改造前的形态（真库实测）：`generate_questions` 场景 **1696/1696 行
        `user_id` 为 NULL**，而那一段占已知花费的 **75.4%** —— 闸只看得见
        该用户 24.6% 的钱，却仍然报 `cost_enforceable=True`。

        本用例真的跑一遍 `_generate_questions`（题目会话用替身，替身里**不**声明
        上下文，只走 `current_context()`），然后断言落库的每一行都带归属。
        这样钉住的是"入口声明了上下文"，而不是"某个函数接受一个参数"。
        """
        import json
        import uuid as _uuid

        from app.models.knowledge_card import CardCategory, CardType, KnowledgeCard
        from app.models.note import Note, NoteStatus, SourceType
        from app.services.llm_service import LLMService
        from app.tasks.understand_tasks import _generate_questions

        uid = await _make_user(test_db)
        nid = str(_uuid.uuid4())
        async with test_db() as db:
            db.add(Note(id=nid, user_id=uid, title="出题归属", source_type=SourceType.pdf, status=NoteStatus.archived))
            await db.commit()
        async with test_db() as db:
            for i in range(1, 3):
                db.add(
                    KnowledgeCard(
                        id=str(_uuid.uuid4()),
                        user_id=uid,
                        note_id=nid,
                        card_type=CardType.concept,
                        card_category=CardCategory.regular,
                        title=f"运行规定 {i}",
                        content=f"第 {i} 条：设备投运前应核对保护压板位置，确认无异常后送电。",
                        content_hash=f"hash{i}-{nid[:6]}",
                    )
                )
            await db.commit()

        seen_contexts: list = []

        class _FakeSession:
            """替身会话：**不**自己声明上下文，只记账（模拟真实网关的 `record_call`）"""

            def __init__(self):
                self.turn_count = 0

            async def ask(self, _text):
                self.turn_count += 1
                seen_contexts.append(current_context())
                await record_call(
                    scene="generate_questions",
                    provider="deepseek",
                    model=_PRICED_MODEL,
                    usage={"prompt_tokens": 1000, "completion_tokens": 200},
                )
                return json.dumps(
                    {
                        "questions": [
                            {
                                "card_index": 1,
                                "question_type": "choice",
                                "difficulty": "easy",
                                "question": "设备投运前应先核对什么？",
                                "answer": "A",
                                "options": ["A.保护压板位置", "B.天气", "C.值班表", "D.电价"],
                                "explanation": "",
                            }
                        ]
                    },
                    ensure_ascii=False,
                )

        monkeypatch.setattr(LLMService, "create_question_session", lambda _self, **_k: _FakeSession())

        # 注意：**不传** user_id —— 既有派发点（api/cards.py 等）也都不传，
        # 归属必须由"笔记所有者"这条事实补上。
        await _generate_questions(nid, question_prompt_version="1")

        assert seen_contexts, "替身一次都没被调用 ⇒ 本用例没有真的跑到出题路径"
        assert all(ctx.user_id == uid for ctx in seen_contexts), (
            f"出题循环里的上下文没有 user_id：{[ctx.user_id for ctx in seen_contexts]}"
        )
        assert all(ctx.note_id == nid for ctx in seen_contexts), "note_id 也没声明"

        rows = await _rows(test_db)
        assert rows, "一笔都没记上"
        assert [r.user_id for r in rows] == [uid] * len(rows), (
            f"有 {sum(1 for r in rows if r.user_id is None)} 行没有 user_id —— 这正是 P0-A 的形态（闸看不见这部分钱）"
        )
        assert [r.note_id for r in rows] == [nid] * len(rows)
        assert [r.task for r in rows] == ["generate_questions"] * len(rows)


@pytest.mark.asyncio
class TestUnattributedRowsDisableTheGate:
    """P0-A ②：有未归属行时闸必须**自己说不生效**，并给出覆盖率"""

    async def test_unattributed_rows_flip_cost_enforceable_and_explain_coverage(self, test_db, monkeypatch):
        """★ 3 笔未归属 + 1 笔有归属 ⇒ 覆盖率 25%，`cost_enforceable=False`，reason 说清

        改造前：`summarize_usage(user_id=…)` 看不见那 3 笔，闸值只算到 1 笔的钱，
        而 `cost_enforceable` 仍然是 True —— 用户以为上限在保护全部支出。
        """
        acc.reset_quota_warnings()
        uid = await _make_user(test_db)
        await _add_rows(
            test_db,
            [
                _insert_row(user_id=uid, cost=0.50, currency="USD"),
                _insert_row(user_id=None, cost=0.50, currency="USD"),
                _insert_row(user_id=None, cost=0.50, currency="USD"),
                _insert_row(user_id=None, cost=0.50, currency="USD"),
            ],
        )

        settings = _quota_pinned(monkeypatch, table=True)
        settings.llm_daily_cost_quota = 100.0  # 远大于已用，确保"不是超限而是失效"
        status = await acc.check_quota(uid, settings=settings, session_factory=test_db)

        assert status.unattributed_calls == 3
        assert status.unattributed_tokens == 0
        assert status.cost_coverage == pytest.approx(0.25), status
        assert status.cost_enforceable is False, "有 3/4 的钱看不见，上限不可能真的生效"
        assert status.cost_used == pytest.approx(0.50), "闸只算到有归属的那一笔"
        assert status.exceeded is False, "没超限（100.0 上限）"
        assert status.reason, "静默失效 —— 必须写 reason"
        assert "只覆盖 25.0%" in status.reason, status.reason
        assert "没有 user_id" in status.reason, status.reason

    async def test_fully_attributed_window_stays_enforceable(self, test_db, monkeypatch):
        """反向断言：全部有归属且有价 ⇒ 覆盖率 1.0、上限照旧生效

        没有这条，"把 cost_enforceable 写成恒 False" 也能让上一条绿 ——
        而那会让金额上限永远拦不住任何人（与"静默失效"是同一种破坏，方向相反）。
        """
        acc.reset_quota_warnings()
        uid = await _make_user(test_db)
        await _add_rows(test_db, [_insert_row(user_id=uid, cost=2.0, currency="USD")])

        settings = _quota_pinned(monkeypatch, table=True)
        settings.llm_daily_cost_quota = 1.0
        status = await acc.check_quota(uid, settings=settings, session_factory=test_db)

        assert status.unattributed_calls == 0
        assert status.unpriced_calls == 0
        assert status.cost_coverage == pytest.approx(1.0)
        assert status.cost_enforceable is True
        assert status.exceeded is True, "2.0 ≥ 1.0，金额上限必须真的拦下来"
        assert "花费" in (status.reason or "")


@pytest.mark.asyncio
class TestUnpricedRowsAreEstimatedIntoTheGate:
    """P0-B ①：`cost IS NULL` 的行必须**估进闸值**（审计那个 10 倍场景）"""

    async def test_gate_uses_known_plus_estimated_not_known_alone(self, test_db, monkeypatch):
        """★★ 审计复现：1 笔已定价（1M prompt，$0.15）+ 1 笔未定价（9M prompt）

        两行都在**谷时**（$0.15/M 输入）⇒ 真实花费 `0.15 + 1.35 = $1.50`。
        改造前闸值 = `sum(cost)` = **$0.15**（未定价那行贡献 0）⇒ **欠算 10 倍**，
        而且 `cost_enforceable=True`（配置的那个模型有价，守卫看不出来）。

        改后：闸值 ≈ **$1.50**。
        """
        acc.reset_quota_warnings()
        from app.config import price_period_at

        assert price_period_at(_OFF_PEAK_AT) == "off_peak", "夹具时刻不是谷时，金额会差 2 倍"

        uid = await _make_user(test_db)
        await _add_rows(
            test_db,
            [
                # ① 已定价：1M prompt @ 谷时 $0.15/M = $0.15
                _insert_row(user_id=uid, prompt_tokens=1_000_000, cost=0.15, currency="USD"),
                # ② 未定价（当时价表还没这条？无所谓 —— `cost` 就是 NULL）：9M prompt
                _insert_row(user_id=uid, prompt_tokens=9_000_000, cost=None),
            ],
        )

        async with test_db() as db:
            usage = await summarize_usage(db, user_id=uid, since=_FIXED_DAY_START, group_by="none")
        totals = usage["totals"]
        assert totals["calls"] == 2
        assert totals["cost"] == pytest.approx(0.15), "台账事实不变（cost 是写入时快照）"
        assert totals["cost_estimated"] == pytest.approx(1.35), "9M × $0.15/M"
        assert totals["cost_gate"] == pytest.approx(1.50), "闸值 = 已知 + 估算"
        assert totals["unpriced_calls"] == 0
        assert totals["cost_coverage"] == pytest.approx(1.0)

        settings = _quota_pinned(monkeypatch, table=True)
        settings.llm_daily_cost_quota = 0.01
        status = await acc.check_quota(uid, settings=settings, session_factory=test_db)

        assert status.tokens_used == 10_000_000
        assert status.cost_used == pytest.approx(1.50), (
            f"闸值 {status.cost_used} ≈ $0.15 ⇒ 仍然是改造前的欠算形态（真实约 $1.50）"
        )
        assert status.cost_known == pytest.approx(0.15)
        assert status.cost_estimated == pytest.approx(1.35)
        assert status.cost_enforceable is True, "两行都有价、都有归属 ⇒ 闸是完整可用的"
        assert status.exceeded is True

    async def test_estimation_uses_the_rows_own_period_not_peak(self, test_db):
        """★ 估算按**行自己的时刻**判峰谷，而不是一律按峰时

        为什么这不是"更保守"而是"更正确"：峰谷倍率是**公开事实**（谷时是峰时
        的一半），拿峰时价去估每一笔谷时行，就是系统性地高估 2 倍 ——
        与"只取峰时价"是同一类错误（模块说明 §2 ter）。
        """
        uid = await _make_user(test_db)
        peak_at = datetime(2026, 11, 25, 2, 0, tzinfo=timezone.utc)
        await _add_rows(
            test_db,
            [
                _insert_row(user_id=uid, prompt_tokens=1_000_000, cost=None, created_at=_OFF_PEAK_AT),
                _insert_row(user_id=uid, prompt_tokens=1_000_000, cost=None, created_at=peak_at, note_id="n-peak"),
            ],
        )

        async with test_db() as db:
            totals = (await summarize_usage(db, user_id=uid, since=_FIXED_DAY_START, group_by="none"))["totals"]

        # 谷时 $0.15 + 峰时 $0.30
        assert totals["cost_estimated"] == pytest.approx(0.45), totals["cost_estimated"]


@pytest.mark.asyncio
class TestUnpricedRowsDisableTheGate:
    """P0-B ②：连价都查不到的行 ⇒ 闸必须自报"不生效"（不拿 0 冒充）"""

    async def test_unpriced_model_flips_cost_enforceable(self, test_db, monkeypatch):
        """★ 价表里查不到价的模型（合成名 `_UNPRICED_MODEL`）⇒ 闸必须自报"不生效"

        它们**估不出来**（不是 0），所以闸值少算了这部分钱。此时：
        `unpriced_calls>0` ⇒ `cost_enforceable=False`；`reason` 必须点名是哪个模型。

        ⚠️ 真库那个 905 行的旧名 `deepseek-v4-flash` **不再**能当这个样本：
        决定三（2026-11-26）把它按 Flash 同价登记进价表了（见 `_UNPRICED_MODEL`
        的注释）。它现在走的是"可估算"那一侧，由
        `TestLegacyModelPriceAlias` 覆盖。
        """
        acc.reset_quota_warnings()
        uid = await _make_user(test_db)
        await _add_rows(
            test_db,
            [
                _insert_row(user_id=uid, prompt_tokens=1_000_000, cost=0.30, currency="USD"),
                _insert_row(
                    user_id=uid,
                    model=_UNPRICED_MODEL,
                    prompt_tokens=9_000_000,
                    completion_tokens=1_000_000,
                    cost=None,
                ),
            ],
        )

        async with test_db() as db:
            usage = await summarize_usage(db, user_id=uid, since=_FIXED_DAY_START, group_by="none")
        totals = usage["totals"]
        assert totals["unpriced_calls"] == 1
        assert totals["unpriced_tokens"] == 10_000_000
        assert totals["unpriced_models"] == [f"deepseek/{_UNPRICED_MODEL}"]
        assert totals["cost_gate"] == pytest.approx(0.30), "估不出来的行**不许**按 0 混进闸值表"
        assert totals["cost_coverage"] == pytest.approx(0.5)

        settings = _quota_pinned(monkeypatch, table=True)
        settings.llm_daily_cost_quota = 1.0
        status = await acc.check_quota(uid, settings=settings, session_factory=test_db)

        assert status.unpriced_calls == 1
        assert status.cost_enforceable is False
        assert status.exceeded is False, "0.30 < 1.0；这里要验的是'失效'不是'超限'"
        assert status.reason and "算不出金额" in status.reason, status.reason
        assert _UNPRICED_MODEL in status.reason, "必须点名哪个模型没价"
        assert "只覆盖 50.0%" in status.reason, status.reason


@pytest.mark.asyncio
class TestCacheHitsAreNotUnknownPrice:
    """顺带修 ②：缓存命中行与新行不能记成同一个桶（误读 28.8pp 的根源）"""

    async def test_free_and_unknown_are_three_disjoint_buckets(self, test_db):
        """★ `cost_known_calls` + `cost_free_calls` + `cost_unknown_calls` == `calls`

        真库形态：`cost IS NULL` 2073 行里 **1144 行是 `cached=1`**（`total_tokens=0`，
        设计如此）。把它们与"价格未知"混成一个桶，`cost_known_calls / calls` = 47.8%
        会被读成"价格完整性"，而真实完整性是 76.6% —— 误读 28.8pp。
        """
        uid = await _make_user(test_db)
        await _add_rows(
            test_db,
            [
                # ① 有价：$0.30
                _insert_row(user_id=uid, prompt_tokens=1_000_000, cost=0.30, currency="USD"),
                # ②③ 命中响应缓存：cost NULL、total_tokens=0 —— **不花钱是设计**
                _insert_row(user_id=uid, cached=True, total_tokens=0, cost=None, saved_tokens=900),
                _insert_row(user_id=uid, cached=True, total_tokens=0, cost=None, saved_tokens=900),
                # ④ 真的没有 cost，但模型有价 ⇒ 能估出来（所以它不算 unpriced）
                _insert_row(user_id=uid, prompt_tokens=2_000_000, cost=None),
            ],
        )

        async with test_db() as db:
            totals = (await summarize_usage(db, user_id=uid, since=_FIXED_DAY_START, group_by="none"))["totals"]

        assert totals["calls"] == 4
        assert totals["cost_known_calls"] == 1
        assert totals["cost_free_calls"] == 2, "命中行必须单独一个桶"
        assert totals["cost_unknown_calls"] == 1, "只有那一行是'台账里没有价'"
        assert totals["cost_known_calls"] + totals["cost_free_calls"] + totals["cost_unknown_calls"] == totals["calls"]

        # 口径对照：把命中行算成"未知"会得到 25%，真实的价格完整性是 50%
        assert totals["cost_known_calls"] / totals["calls"] == pytest.approx(0.25)
        assert (totals["calls"] - totals["cost_unknown_calls"]) / totals["calls"] == pytest.approx(0.75)
        # 而且它们**不**被算成 unpriced：模型有价，估算得出来
        assert totals["unpriced_calls"] == 0
        assert totals["cost_estimated"] == pytest.approx(0.30), "2M × $0.15/M（谷时）"
        assert totals["cost_coverage"] == pytest.approx(1.0)

    async def test_cache_hit_rows_never_enter_the_estimate(self, test_db):
        """★ 命中行不许被"估算"：它们没有用量，估出来的 0 会把覆盖率和金额一起稀释

        反向形态（更容易踩的坑）：若把命中行也喂给估算器，它们的
        `(provider, model)` 一旦不在价表里，就会把 `unpriced_calls` 撑大 ——
        于是"开了缓存"反而让闸看起来更不可信。
        """
        uid = await _make_user(test_db)
        await _add_rows(
            test_db,
            [
                _insert_row(user_id=uid, model=_UNPRICED_MODEL, cached=True, total_tokens=0, cost=None),
                _insert_row(user_id=uid, model=_UNPRICED_MODEL, cached=True, total_tokens=0, cost=None),
            ],
        )

        async with test_db() as db:
            totals = (await summarize_usage(db, user_id=uid, since=_FIXED_DAY_START, group_by="none"))["totals"]

        assert totals["cost_free_calls"] == 2
        assert totals["cost_unknown_calls"] == 0
        assert totals["unpriced_calls"] == 0, "命中行不属于'价格未知'"
        assert totals["unpriced_models"] == []
        assert totals["cost_coverage"] == pytest.approx(1.0)
        assert totals["cost_gate"] == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# 决定三（2026-11-26）：价表补登**旧模型名** `deepseek-v4-flash`（只让读侧能估）
# ---------------------------------------------------------------------------
#
# ## 形态（真库只读实测 2026-11-26）
#
# | 事实 | 值 |
# |---|---|
# | `model='deepseek-v4-flash'` 行数 | **2024**（全部 2026-10-09..10-23） |
# | 其中 `cost IS NULL` 且非缓存命中（= 成本闸的 `unpriced_calls` 桶） | **905** |
# | 它们持有的 token | 3,564,120 prompt + 2,257,385 completion = **5,821,505** |
# | 加别名前 `cost_coverage` / `unpriced_calls`（真库副本实测） | **0.7723** / **905** |
# | 加别名后 | **1.0** / **0** |
#
# ## 两条硬约束
#
# 1. 价格**照 `deepseek-v4.1-flash` 同价**（厂商页 Flash 行明写旧名仍按 Flash 价计费，
#    那行 note 早就写着这句话，只是没落成条目）；
# 2. **绝不回填历史 `cost`**（`llm_accounting_service.py:89-92` 的既定决策：
#    `cost` 是写入时的快照，重算会让同一张报表在两次读取之间变数字）。


class TestLegacyModelPriceAlias:
    """★ 旧名 `deepseek-v4-flash` 进价表后：读侧能估、台账不动"""

    def test_alias_is_registered_with_flash_prices(self):
        """★ 删掉那条价表条目 ⇒ 这条必红（`KeyError`）

        它同时钉住"照 Flash 同价"（四个价逐个相等，含命中档与谷时档）与
        "note 写清了这是旧名、为什么留着"—— 否则下一个人只会看到一条
        毫无来由、永远不会被新调用命中的价格。
        """
        from app.config import LLM_DEFAULT_PRICE_TABLE

        alias = LLM_DEFAULT_PRICE_TABLE[("deepseek", "deepseek-v4-flash")]
        flash = LLM_DEFAULT_PRICE_TABLE[("deepseek", "deepseek-v4.1-flash")]

        assert alias.provider == "deepseek" and alias.model == "deepseek-v4-flash"
        assert (alias.input_per_1m, alias.output_per_1m, alias.cache_hit_per_1m) == (
            flash.input_per_1m,
            flash.output_per_1m,
            flash.cache_hit_per_1m,
        ), "旧名必须照 Flash 同价（厂商页：旧名仍按 Flash 价计费）"
        assert alias.off_peak == flash.off_peak, "谷时档也必须照抄（同一行厂商价的两种模型名）"
        assert alias.currency == flash.currency == "USD"
        # note 必须能独立回答三个问题：这是什么、为什么登记、会不会动历史账
        for keyword in ("旧模型名", "2026-11-07", "不回填"):
            assert keyword in alias.note, f"note 缺少 {keyword!r}：{alias.note}"

    def test_price_resolution_and_estimate_match_the_new_name(self):
        """同一笔用量、同一个时刻 ⇒ 旧名与新名的**金额完全相同**

        判据是 `estimate_cost`（不是价表字段）—— 那才是真正被记账/闸值走到的那条路。
        """
        alias_cost, alias_currency = estimate_cost(
            prompt_tokens=1_000_000,
            completion_tokens=500_000,
            cached_tokens=200_000,
            provider="deepseek",
            model="deepseek-v4-flash",
            settings=_Settings(),
            at=OFFPEAK_MON_0500_UTC,
        )
        new_cost, new_currency = estimate_cost(
            prompt_tokens=1_000_000,
            completion_tokens=500_000,
            cached_tokens=200_000,
            provider="deepseek",
            model="deepseek-v4.1-flash",
            settings=_Settings(),
            at=OFFPEAK_MON_0500_UTC,
        )
        assert alias_cost is not None, "旧名仍然算不出价（等价于价表里没加这条）"
        assert (alias_cost, alias_currency) == (new_cost, new_currency)
        # 谷时：0.8M 未命中 × $0.15 + 0.2M 命中 × $0.003 + 0.5M 输出 × $0.60
        assert alias_cost == pytest.approx(0.8 * 0.15 + 0.2 * 0.003 + 0.5 * 0.60, rel=1e-6)


@pytest.mark.asyncio
class TestLegacyModelAliasEstimation:
    """旧名进价表之后**读侧**的行为（与上面那个纯价表类分开：这里要 DB）"""

    async def test_legacy_rows_are_estimable_and_ledger_is_untouched(self, test_db, monkeypatch):
        """★ 905 行那种形态：`cost IS NULL` 的旧名行 ⇒ **可估**（进闸值），台账不动

        撤掉价表条目（`monkeypatch.delitem`）之后的对照组写在同一函数后半段 ——
        两条断言合起来才是"覆盖率上升"这个结论的全部证据。

        回填禁令也在这里钉：跑完 `summarize_usage` 之后，那两行的 `cost`
        必须**仍然是 NULL**（估算只出现在读侧的闸值里）。
        """
        from app.config import LLM_DEFAULT_PRICE_TABLE

        uid = await _make_user(test_db)
        # 复刻真库形态：旧名 + `cost IS NULL`（当时价表里没有这个键）
        await _add_rows(
            test_db,
            [
                _insert_row(user_id=uid, model="deepseek-v4-flash", prompt_tokens=1_000_000, completion_tokens=500_000),
                _insert_row(user_id=uid, model="deepseek-v4-flash", prompt_tokens=1_000_000, completion_tokens=500_000),
            ],
        )

        async with test_db() as db:
            totals = (await summarize_usage(db, user_id=uid, since=_FIXED_DAY_START, group_by="none"))["totals"]

        assert totals["unpriced_calls"] == 0, "旧名仍然算不出价 ⇒ 它是 `unpriced_calls` 桶"
        assert totals["unpriced_models"] == []
        assert totals["cost_coverage"] == pytest.approx(1.0)
        # 每行：1M × $0.15（谷时未命中）+ 0.5M × $0.60（谷时输出）= $0.45
        assert totals["cost_estimated"] == pytest.approx(0.90)
        assert totals["cost_gate"] == pytest.approx(0.90)

        # ① 不回填：读侧估了钱，台账**一个字都没改**
        async with test_db() as db:
            costs = list((await db.execute(select(LLMCall.cost).where(LLMCall.user_id == uid))).scalars().all())
        assert costs == [None, None], f"历史 cost 被回填了（既定决策禁止）：{costs}"

        # ② 对照组：摘掉那条别名（= 改造前）⇒ 这两行掉进 `unpriced_calls`、
        #    闸值为 0、覆盖率掉到 0 —— 正是"覆盖率上不去"的那个形态
        monkeypatch.delitem(LLM_DEFAULT_PRICE_TABLE, ("deepseek", "deepseek-v4-flash"))
        async with test_db() as db:
            before = (await summarize_usage(db, user_id=uid, since=_FIXED_DAY_START, group_by="none"))["totals"]

        assert before["unpriced_calls"] == 2, before
        assert before["unpriced_tokens"] == 3_000_000, before
        assert before["unpriced_models"] == ["deepseek/deepseek-v4-flash"], before
        assert before["cost_coverage"] == pytest.approx(0.0)
        assert before["cost_gate"] == pytest.approx(0.0), "估不出来的行不许按 0 混进闸值"
