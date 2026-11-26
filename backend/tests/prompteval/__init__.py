"""最小 eval harness（D2 / 审计 §3.4 G1-G2）

## 它回答什么问题

仓库里跟提示词有关的既有测试（`test_prompt_golden.py` / `test_prompt_version.py` /
`test_prompt_i18n.py`）回答的都是"**改没改**"：逐字节 sha256、版本号一致、en 里没有 CJK。
它们**没有一个**能回答"改完会不会更好"（审计 §3.4 G1）。

本包的职责就是那个缺口的最小形态：**固定输入集 + 确定性断言 + record/replay 双模**，
且 replay 零网络、零成本、秒级、进 CI 默认运行。

## 三条纪律（写进代码，不靠自觉）

1. **record 必须关缓存**：`llm_cache_enabled=false`，`gateway.py:212-216` 构造时只读一次
   ⇒ 必须在起进程前设。`gateways.assert_cache_disabled()` 在没关时**直接抛异常**，
   不静默跑（第二次跑 100% 命中，返回逐字节相同的旧响应，效果差异恒为 0，比没有测试更糟）。
2. **record 之后要对账**：窗口里**不得**有"没真跑"的行 —— 判据是
   `cached == 1` **或** `prompt_tokens == 0`（A4 之后命中行**保留原 scene**，不再写
   `scene='cache_hit'`；审计 §9.3 第 6 条），且**至少**要有一行 `prompt_tokens > 0`。
   不满足 ⇒ 判"这次 record 不可信"（`gateways.reconcile_ledger`）。
3. **replay 零网络**：`gateways.network_blackhole()` 把 HTTP 层与 socket 打挂，
   期间有任何外呼就抛 `EvalNetworkViolation`，测试**必须红**而不是静默通过。

## 不断言什么（以及为什么）

难度"难不难"、干扰项"好不好"、引文"是否真的支撑"、以及任何 LLM-judge 分数：
这些的判据是人的口味或另一个模型的偏好，而 MT-Bench（`2306.05685`）记录的位置/长度/
自我偏好偏差（见 `_agenttmp/ai-audit/05-prompt-craft.md` §5.4）会让这类分数**不稳定**。
语义质量只能用 20–30 条人工校准集**只报一致率、永不 gate**。
这些检查在 `checks.py` 里以 `advisory`（只报不卡）或"显式不实现 + 注释"的形式出现。

## 目录

- `schema.py`：用例与策略的数据结构 + YAML 加载/校验（未知检查名 = 直接报错）
- `samples.py`：样本（真库只读导出的 `evalsets/samples/*.json`）加载 / 重导出
- `promptsources.py`：三个场景的 messages 由**生产代码**构造（不抄提示词）
- `checks.py`：断言注册表（确定性 / 负面 / advisory），每条都带"为什么"
- `gateways.py`：`RecordGateway` / `ReplayGateway` + 缓存纪律 + 零网络守卫
- `runner.py`：跑一个用例（走生产路径 → 生产解析器 → 断言）+ 出报告
"""

from __future__ import annotations

#: 本包的契约版本。**改断言语义时要动它**（用例 YAML 里可以要求最低版本）。
HARNESS_VERSION = "1"

__all__ = ["HARNESS_VERSION"]
