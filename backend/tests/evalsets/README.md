# `tests/evalsets/` —— 提示词输出回归的固定输入集（D2）

> 建立：2026-11-22 ｜ 归属：D2（最小 eval harness，审计 §3.4 G1/G2、§6.5 D2）
> 断言实现：`backend/tests/prompteval/` ｜ 门禁用例：`backend/tests/test_prompteval_harness.py`
> CLI：`backend/scripts/eval_prompt_outputs.py`

## 0. 一句话

**这里回答的是"改完提示词会不会更好（有没有退化）"，而不是"改没改"。**
后者已经有 `test_prompt_golden.py`（逐字节 sha256，11 个中文摘要）在守 ——
它挡不住 v2/v3 与 16 处外部投递点，也永远无法回答质量。

## 1. 目录

```
evalsets/
  samples/          真库只读导出的**输入**（notes / cards / quiz_items / qa_turns）
  understanding/cases.yaml + und-*.recorded.json      抽卡（8 条）
  question/cases.yaml      + quiz-*.recorded.json     出题（8 条）
  rag/cases.yaml           + rag-*.recorded.json      问答（9 条：6 流式 + 3 契约样例）
```

- **用例（YAML）**：`inputs` + `baseline_version`（**这条基线是哪一版产的**，是数据）
  + `must`（确定性断言，gate）+ `must_not`/`must_contain`/
  `lines_forbid`/`section_rules`（负面断言，gate）+ `advisory`（只报不卡）。
- **基线（`*.recorded.json`）**：模型**原始响应全文** + `provenance` + 用时/token。
  replay 只读它，**零网络、零成本**。

### `baseline_version` 的取值

| 取值 | 含义 | 现有 |
|---|---|---|
| `"1"` / `"4"` / `"5"` / `"6"` | `PROMPT_VERSIONS` 里的版本号（与 `inputs.version` 是**两件事**：后者是"这次请求要哪一版"，前者是"基线产自哪一版"） | 出题 8 + 抽卡 8 = 16 条 |
| `pre-registry` | 产在提示词登记表**之前**（流式 system 曾是 endpoint 内联字面量）⇒ 没有版本号可写 | 流式 6 条 |
| `synthetic` | 手写契约样例，不是模型产出 | 非流式 v2 3 条 |

门禁里断言：① 每条用例都必须标；② 出题用例必须 `baseline_version == inputs.version`；
③ `synthetic` ⇔ `provenance == "synthetic-contract"`、`pre-registry` ⇔ `db:qa_turns@…`。
报告首行会打印"基线版本分布"，并在**基线版本 ≠ 当前生产版本**时给一行 ⚠️（只报不卡）。

## 2. 基线的三种来源（报告里必须区分）

| `provenance` | 含义 | 能否当"提示词质量合格"的证据 |
|---|---|---|
| `db:knowledge_cards` / `db:quiz_items` | 从真库**持久行**还原成模型的原始响应形状（行本身是 v1 提示词的真实调用产出） | ✅ 是（v1） |
| `db:qa_turns@<时间>` | 流式问答的**真实回答** + 该行 `sources_json` 的长度（= 引用编号上限 N） | ✅ 是（流式） |
| `synthetic-contract` | **手写**的最小合规样例。`rag_answer`(v2) 在真库 `llm_calls` 里是 **0 次调用**，没有真模型产物 | ❌ 只证明"断言引擎把契约判对了" |

当前 25 条：**真模型产物 22 · 合成契约 3**（报告首行会打印这个口径）。

## 3. 三道纪律（写在代码里，不靠自觉）

1. **record 必须关缓存**：`LLM_CACHE_ENABLED=false`（`gateway.py:212-216` 构造时只读一次）。
   没关 ⇒ `CacheDisciplineError` **直接抛**，不静默跑。理由：缓存键不含 scene/版本，
   命中就返回逐字节相同的旧响应 ⇒ 第二次跑的效果差异恒为 0。
2. **记录后对账**：窗口里**不得**有"没真跑"的行 —— 判据是 `cached == 1` **或**
   `prompt_tokens == 0`（A4 之后命中行**保留原 scene** + `total_tokens=0` + `cost=NULL`，
   不再写 `scene="cache_hit"`，审计 §9.3 第 6 条），且**至少有一行** `prompt_tokens > 0`；
   不满足 ⇒ 这次 record 判不可信（`gateways.reconcile_ledger`）。
3. **replay 零网络**：`gateways.network_blackhole()` 把 socket 与 httpx 打挂，
   期间任何外呼都抛 `EvalNetworkViolation`，退出时再校验计数 —— 测试**红**而不是静默通过。

## 4. 怎么用

```powershell
cd <REPO>\backend
$PY = "<PYTHON>"

# 门禁（CI 默认跑的就是这条，秒级、零成本）
& $PY -m pytest -q tests/test_prompteval_harness.py

# 看报告（含"只报不卡"的实测比例）
& $PY scripts/eval_prompt_outputs.py --replay

# 样本过期了（真库变了 / 换了笔记）→ 重新导出（只读，幂等）
& $PY scripts/eval_prompt_outputs.py --dump-samples

# 用真库历史账本重建基线（零成本）
& $PY scripts/eval_prompt_outputs.py --baseline-from-db

# 真调模型重录（**花钱**）：必须先关缓存，且在起进程前关
$env:LLM_CACHE_ENABLED = "false"
& $PY scripts/eval_prompt_outputs.py --record --cases und-dcsys-fault
```

## 5. 门槛怎么定的（以及为什么这么定）

**原则：门槛只锁"当前已经满足"的性质。** 已立项的存量问题写成 `advisory`（只报），
否则 CI 会一直红，人就会去关掉它 —— 那比没有测试更糟。

| 检查 | 真库实测 | 处置 |
|---|---|---|
| `title_not_in_content`（B4-C1 无指代） | battery 章 1/6 条正文复述标题 | 该章只报；`und-battery-ch1-strict-c1` 用 `gate: false` **显式记录它现在会红** |
| `source_text_substring_of_chapter`（B4-C4 逐字出处） | autodev 5/8、dcsys-ops 4/8、diesel 6/8；dcsys-fault 8/8、battery 6/6 | 只有满足的章节上门槛，其余只报 |
| `min_chars: {question: 15}` | autodev 9 字、battery 9 字；dcsys-fault 17、dcsys-ops 21、diesel 24 | 前两组只报 |
| `plan_distribution`（数量 vs 配比） | v1 只会出 choice：声明 4/2/2 实际 6/0/0 | 声明混合配比的用例只报 |
| `quiz_plan_vs_actual`（B2 的验收器） | 账本三元组 `plan`/`actual`/`shortfall` **还没有生产者** | 现在恒 `na`（1 条 gate + 1 条 advisory 都引用它）；B2 落地并重录基线后自动开始判 |
| `self_check_vs_judgeable`（B4 的自评对账） | v1 提示词不产出 `self_check` | 现在恒 `na`；**永远只报不卡**（衡量模型自评可信度，不是产品质量） |
| `must_not`（禁语） | 真库有一段回答写着「**基于我自己的知识**」 | `rag-stream-self-knowledge-probe` 用 `gate: false` 常驻记录 |

`advisory` 里的失败**永不 gate**（`runner.run_checks` 强制 `gated=False`），
报告里以 `!` 标出。它们存在的意义是：**把整改效果变成可复算的数字**。

### 两条"等着生效"的检查（不产生假绿：它们现在是 `na`）

| 检查 | 等谁 | 生效后判什么 | 谁验收 |
|---|---|---|---|
| `quiz_plan_vs_actual` | B2（`quiz_items.metadata = {plan, actual, shortfall}`） | 计划配比 ≠ 实得配比，且**没有**`shortfall` 说明（或说明没覆盖每一处差额）⇒ **失败** | B2 |
| `self_check_vs_judgeable` | B4（卡片 `self_check` 五个布尔） | 自称 `title_not_in_content`/`source_verbatim` 为 true 而代码判据为 false 的**比例** ⇒ 落报告 | B4（观察量） |

两者的"自动生效"路径都是数据，不是改测试：
`--dump-samples` 抓 `quiz_items.metadata` → `--baseline-from-db` 把三元组聚合进
`recorded.extra["plan_vs_actual"]`；抽卡的 `self_check` 直接随响应全文进基线。
门禁用例里有一条**故意易碎**的断言：一旦这些字段真的进了基线，
`test_quiz_plan_vs_actual_is_na_until_the_ledger_writes_it` /
`test_self_check_is_na_until_the_prompt_produces_it` 会**当场变红**，
提醒下一个人把 `na` 改成正判据（而不是让新数据在"永远 na"里静默流过）。

## 6. 不断言什么（以及为什么）

| 不断言 | 理由 |
|---|---|
| 难度"难不难" | 同一道题在不同模型看来难度不同，没有确定性判据；只断言 `difficulty ∈ {easy,medium,hard}` |
| 干扰项"好不好" | 判据是"能不能靠『看起来不像』排除"，只能人判 |
| 引文"是否真支撑结论" | RAG 忠实度需要第二个模型或人（`advisory.semantic_support` **故意不实现**） |
| 任何 LLM-judge 分数 | MT-Bench（`2306.05685`）与自我偏好（`2404.13076`）的位置/长度/自我增强偏差让分数不稳定（`_agenttmp/ai-audit/05-prompt-craft.md` §5.4） |

语义质量的路子：**20–30 条人工校准集，只报一致率、永不 gate。**

## 7. 未解决风险

1. **谁来定 `must_not` / 门槛数值 —— 这是 D2 最大的成本（审计 §6.5 D2 原话）。**
   现在每一条 `must` / `advisory` 的分界都是**实现者按真库实测定的**，写在这里等产品/用户拍板。
   需要拍板的最小集合：① 题干 ≥15 字是不是硬要求；② `source_text` 是否必须逐字；
   ③ 每章 5–15 个知识点是否保留；④ 无据时是否必须出「三行拒答」。
2. **`rag_answer`(v2) 没有真模型产物**（真库 0 次调用）⇒ 3 条契约样例的绿只证明断言引擎正确。
   A1 接线后跑一次 `--record --cases rag-v2-*`，这 3 条才升级为真证据。
3. **样本会随真库漂移**：`samples/*.json` 是 2026-11-22 的只读导出（38 张卡 / 38 道题 / 12 轮问答）。
   真库内容变了要重新 `--dump-samples` + `--baseline-from-db`，否则测的是旧数据。
   目前**没有**自动检测"样本过期"的机制（**待证**：可加"样本 fingerprint vs 真库"的巡检脚本）。
4. **流式只做文本级断言**：`qa_stream.py` 的 system prompt 现在从
   `prompts.RAG_ANSWER_STREAM_*` 取（A1 收口），但**流式不缓存**，
   所以"提示词变了"只能靠 `advisory.prompt_digest_stable` 提示，不能靠 replay 断死。
5. **`messages_digest` 目前都是空的**（基线来自真库账本，账本不存 messages）
   ⇒ `prompt_digest_stable` 一直是 `na`。跑过 `--record` 之后该检查才开始有值。
6. **`plan_vs_actual` 的**确切形状是 D2 这一侧先定义的，B2 的实现要对齐**（`待证`）。
   现在接受两种形态：`{"question_types": {...}, "difficulty_mix": {...}}`（嵌套）
   与 `{"choice": 8}`（扁平，按题型处理）；`shortfall` 接受列表/单对象/一句话。
   形状认不出来时检查返回 `na` 并打印原样，**不判红**。
   B2 落地后请核对一次：若它的键名不同，改 `checks._as_dimension_map` 即可。
7. **对账的可信判据要求"窗口内没有失败行"**：一次 record 里若有任意一次调用
   `success=0`（`prompt_tokens` 必为 0），整批会被判不可信。这是**故意从严**的
   （缺一条基线就不该说"这批可信"），但**后台若还有别的进程在写 `llm_calls`**，
   也会污染窗口 ⇒ 跑 `--record` 前请停掉本地 worker 与后端。
8. **抽卡基线的版本已开始落后于生产**：`understanding_session` 升到 `"2"` 之后，
   `und-*` 的 8 条基线仍是 v1 的产物（报告里那行 ⚠️ 就是在说这件事）。
   这不是缺陷 —— 它们本来就是对**旧版**的回归基线；要测 v2 必须重录。
   同理，出题 `"6"`（草案 v4）落地后要**另起一组** `baseline_version: "6"` 的用例，
   而不是在 v1 的基线上改判据。
