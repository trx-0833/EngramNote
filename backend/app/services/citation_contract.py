"""引用契约（D3）：后端侧**唯一**的「什么算合格的引用」判据

## 为什么单独一个模块

改造前这套判据有三份互不相干的实现（`docs/ai-audit-2026-11.md` P1-12 / G5）：

| 位置 | 判据 |
|---|---|
| `frontend/src/pages/QA.tsx:107-131` `citationAudit` | 越界编号 + 覆盖率，阈值 `0.5`，分句正则 `/[。！？!?\\n]+/` |
| `backend/app/services/llm/prompts.py`（v2 提示词） | 散文式要求「每个结论后面用 [编号] 标注」 |
| `backend/app/api/qa_stream.py`（流式提示词） | 只说「**可**引用参考资料中的原文」 |

于是产品**一边告警「引用不合格」，一边不要求引用**：真库 10 条答案的覆盖率是
9.1/7.7/0/18.2/0/3.2/0/0/18.2/10.5 % ⇒ 前端 10/10 全部弹「建议核对来源」，
而提示词从未要求过引用。

本模块把「编号合不合法 / 覆盖率高不高 / 答案有没有依据」这三件事收成**一份可被
两端共同引用的定义**，并给出一个纯规则（零 LLM、零 IO）的判定函数。

## 与前端的关系（跨端契约，双向镜像）

- 前端镜像：`frontend/src/utils/citationContract.ts`
- 两端**必须同判据**：同一段 `answer` + 同一个 `source_count` ⇒ 同一个结论。
  改这里就必须同步改那边（反之亦然），否则会出现「后端说未标注、前端说已标注」。
  ⇒ 因此 `audit_citation` 的**每一项输入输出都必须镜像**，
  包括 E② 的剥离（见下）：`out_of_source_present` / `out_of_source_stripped` /
  `stripped_chars` / `out_of_source_invalid_refs` / `out_of_source_had_invalid_refs`
  在 TS 侧同名同义（`outOfSourcePresent` / `outOfSourceStripped` / `strippedChars` /
  `outOfSourceInvalidRefs` / `outOfSourceHadInvalidRefs`）；覆盖率的
  `coverage` / `sentence_count` / `coverage_applicable` / `low_coverage` 同理
  （`coverage` / `sentenceCount` / `coverageApplicable` / `lowCoverage`）。
- 例外（明确不对称）：`quotes`（B②）与逐字引文校验需要**原文**，而前端只拿到
  `char_start/char_end` 偏移、没有原文，无法判 —— 那两项只在后端算并落库；
  前端保留自己的降级判据 `numericCitationAudit`。

判定规则（全部纯规则，不需要模型判分）：

| 项 | 定义 | 看哪份文本 |
|---|---|---|
| 引用标记 | 识别器 `CITATION_MARK_RE`：`[1]` / `[1,2]` / `[1, 2]` / `［1］` / `【1】`，合并写法展开成多个整数 | — |
| 越界 | `n` 不在 `1..N`（`N = 本轮 sources 条数`） | **剥离前**（硬信号） |
| 已引用集合 | 落在 `1..N` 的 `n`（去重） | 剥离后（E② 的本意） |
| 分句 | 按 `。！？!?\\n` 切分，去掉空串 | **排除收纳节后**（见「分母排除 vs 剥离」） |
| 覆盖率 | **有引文的断言句 / 总断言句**（分母 = 非空句数） | **排除收纳节后** |
| 覆盖率门槛 | `coverage ≥ MIN_CITED_COVERAGE`（当前 `0.5`）；分母为 0 时**不适用** | 与覆盖率同一份文本 |
| `answer_grounded` | ① 正文里至少一条 `[n]` **且** ② 整段答案没有越界编号 **且** ③ 覆盖率过门槛 | ① 剥离后 ∧ ② **剥离前** ∧ ③ 排除后 |
| `format_only` | 正文的标记**全部**不是规范写法（靠识别器归一才认出来）—— **归因读数**，不参与上面三半 | 剥离后 |

### 判据入口的三处归一（2026-11-26 审计修，两端同改）

三处都发生在**判据入口**，都不改已展示/已落库的答案：

| # | 归一 | 后端 | 前端 | 关掉的漏洞 / 错账 |
|---|---|---|---|---|
| 1 | 换行：`\\r\\n`、裸 `\\r` → `\\n` | `normalize_line_endings`（`normalize_for_audit`） | `normalizeLineEndings`（`normalizeForAudit`） | 裸 `\\r` 的答案里收纳段"不存在" ⇒ 正文一句不标也判 `grounded=True`（**P1 洗白通道**） |
| 2 | 首尾空白：显式字符集 | `CITATION_EDGE_STRIP_CHARS`（`_strip_edges`） | `CITATION_CONTRACT.edgeStripChars`（`stripEdges`） | `.strip()` 与 `.trim()` 两套默认空白集 ⇒ 612 例语料 **110 例两端发散** |
| 3 | 标记写法：`［］`/`【】`/`[1,2]` 都认 | 识别器 `CITATION_MARK_RE` | 同左（`markSource`） | 换了写法的**正确**答案被判"没标"，且归因记成"标得太稀" |

三处都不许只改一边：`test_edge_strip_chars_match_frontend_contract`（集合逐码点比对）、
`test_audit_citation_matches_the_shared_fixture`（`citationContract.fixtures.json`
两端各算一次）、`citationContract.test.ts` 的同一份 fixture 用例，任一侧单方面改都红。

### 覆盖率门槛（2026-11-23 批准，`answer_grounded` 的第三半）

改造前 `answer_grounded` 只看「有没有标 / 标得对不对」，于是**一句 `[1]` + 19 句模型
自己的话**也能判 true —— 门槛就是为这一格加的（`_agenttmp/ai-audit/review/C-repair-logic.md`
C-07 指出的"阈值只用于告警、不参与判定"）。

- **分母**：`split_sentences(exclude_out_of_source_sections(answer))` 的非空句数 ——
  就是 `coverage` 自己的分母，**不新造第二套切句或统计**；`coverage` 同时仍是
  `citation_audit` 的审计字段。**「资料外补充」整节不进分母**（2026-11-23 批准项 ①，
  见下一节「分母排除 vs 剥离」）。
- **分母为 0**（答案里没有任何非空句）：门槛**不适用**。`coverage` 报 `0.0` 是
  "没有分母"，不是"覆盖率为零"，所以 `low_coverage=False` / `coverage_applicable=False`
  —— 不能因为 0/0 就判 true，也不能把 0/0 记成"覆盖率 0 < 0.5"这笔账。
  这种答案**仍然** `answer_grounded=False`，但原因是第 ① 半：纯标点/空文本里
  不可能有引用标记，于是"正文至少一条 `[n]`"先不成立。
- **合取**：三个判据缺一不可。`CitationAudit.low_coverage` 让"因为覆盖率不足而 false"
  这件事在 `answer_grounded` 之外**单独可读**（`as_dict()` 同一个键落库/下发）；
  只有布尔翻转的话，事后分不清是"没标"还是"标得太稀"。
- **边界**：`coverage == 0.5` **通过**（判据是 `≥`）。注意合规的 B 段三段式正好压在
  这个均衡点上：N 个「陈述」不带标记 + N 个「依据」各带一个 ⇒ 恰好 `0.5`；
  E③ 的末行「依据编号：」自带标记 ⇒ 略高于 `0.5`。所以每多一行**不带标记**的正文
  就吃掉余量（后果钉在 `tests/test_qa_prompt_contract.py::TestCoverageGate`）。
- ⚠️ **跨端契约**：改这个数字必须**同时改两处** —— 本模块的 `MIN_CITED_COVERAGE`
  与前端 `citationContract.ts` 的 `CITATION_CONTRACT.minCitedCoverage` ——
  并跑一条**差分用例** `test_coverage_threshold_matches_frontend_contract`
  （它从本常量反推 TS 文件里的数字，并把两侧文档里的"0.5 / 两处 / 差分用例"承诺钉住）。
  只改一边的后果是"后端判 false、前端说不算低覆盖"。

## E② 剥离改什么、不改什么（C-03，2026-11-22 复审修）

E② 的剥离**只**作用于引用集合（"违约收纳段里的引用不算正文引用"）与 `out_of_source_*`
那几个审计字段（覆盖率的分母/分子在 2026-11-23 之后由**排除**承担，见下一节；
两者对 `[n]` 的处理恒等，所以剥离对覆盖率的取值不再有影响）。两条**硬信号**不许被
剥离改变取值：

| 字段 | 口径 | 为什么 |
|---|---|---|
| `invalid_refs` | **剥离前**整段答案 | 否则把 `[9]` 写进违约收纳段就等于把它从证据里删掉 |
| `answer_grounded` | `正文（剥离后）至少一条 [n]` **且** `整段答案（剥离前）没有越界编号` **且** `覆盖率（排除收纳节后）≥ MIN_CITED_COVERAGE` | 见下 |

`answer_grounded` 是三半的**合取**，每一半各防一个方向，任何一半单独都会漏：

- 只按剥离前算 ⇒ 模型可以一个 `[n]` 都不写正文、把合法编号全塞进"资料外补充"段，
  于是 `grounded=True` 而**正文一句依据都没有**（R6 的 `test_stripping_does_not_launder_an_unmarked_body`
  正是挡这一手的）；
- 只按剥离后算 ⇒ 越界编号被剥掉 ⇒ `false → true`（C-03 的原始形态，实测过）；
- 不看覆盖率 ⇒ 一句 `[1]` 加十九句自家话照样 true（2026-11-23 加的第三半）。

合取之后，"剥离前 false ⇒ 剥离后一定还是 false"（不可洗白），"正文没标注 ⇒ 一定 false"
（不可借收纳段充数），"标了一句就交差 ⇒ 一定 false"（不可用一条标记买通整段）同时成立。

### 2026-11-23 批准项 ①：分母**排除**「资料外补充」整节（原「已知副作用」已修）

**改造前的病**（`review/C-repair-logic.md` 的复审结论 + 本轮题面）：E② 只在"段内出现
`[n]`"时剥离（那是判据）。**合规**的收纳段（段内没有 `[n]`，提示词允许的那种）原样
留在被测文本里：它的句子进覆盖率的分母、却不带标记 ⇒ 覆盖率被稀释。构造例：
合规三段式（2 句，其中 1 句带标记 ⇒ 恰好 `0.5`）+ 一个 2 句的合规收纳段
⇒ `1/4 = 0.25 < 0.5` ⇒ **合规答案被判 `answer_grounded=False`**。

**现在的判据**：`coverage` 的分母与分子都按
`exclude_out_of_source_sections(answer)`（**无条件**摘掉所有「资料外补充」节）算。
语义：这一节本来就不该被核引用，也就不该参与"引用密度"的计算。
`low_coverage` / `coverage_applicable` 的口径**一个都没变**（分母为 0 仍不适用门槛）。

### 分母排除 vs 从展示文本剥离（两件事，别混成一件）

| | **排除** `exclude_out_of_source_sections` | **剥离** `strip_out_of_source_section` |
|---|---|---|
| 判据 | **无条件**：只要标题逐字命中就摘 | **有条件**：只有段内出现 `[n]` 才摘 |
| 它回答的问题 | "引用密度该在哪些句子上算" | "模型违约收纳的内容要不要作废" |
| 影响 | 覆盖率的**分母与分子**（`sentence_count` / `cited_sentence_count` / `uncited_sentence_count` / `coverage`），以及 `audit_answer_format` 的形状判定 | `cited` / `cited_count` / `answer_grounded` 的**左半**（正文有没有标注）、`out_of_source_*` 三个审计字段 |
| 段尾 | 与剥离**同一份**段界（下一个 1–2 级标题 / 正文恢复哨兵 / 文末），所以对 `[n]` 的处理**恒等** | 同上 |
| 不做什么 | **不**改剥离判据、**不**改 `out_of_source_stripped` | **不**改覆盖率的分母 |
| 两端 | 后端 `exclude_out_of_source_sections` ↔ 前端 `excludeOutOfSourceSections` | `strip_out_of_source_section` ↔ `stripOutOfSourceSection` |

为什么必须分成两个函数（而不是"剥离一律无条件"）：

- 剥离一旦无条件，**合规**的收纳段也会被判成违约（`out_of_source_stripped=True`、
  界面弹"这一段因为不来自资料被剥离"）—— 那是对合规答案的误伤，
  且 E② 的判据（提示词原文：「该节内不得出现任何 `[n]`」）会失去意义；
- 反过来，如果只为覆盖率加一个"跳过这一节"的 `if`，两端就又出现两份判据
  （本模块开头花了整段论证"不能再有两套判据"）。

两者共用同一段界，因此
`citation_marks(strip(…)) == citation_marks(exclude(…))` **恒成立**
（有标记的节两边都摘；没标记的节里本来也没有 `[n]`）⇒ `cited_count` / `invalid_refs`
不受本次改动影响，变的只有分母里的**句子**。

### C-06（本轮顺带修）：段尾不再"一路删到结尾"

`_out_of_source_spans` 的段尾取三者最早：下一个 **1–2 级**标题 / **正文恢复哨兵** / 文末。
改造前只认第一种，于是"段后用 `###` 续写"与"段后不写标题"两种形态都会把**段后全部正文
与引用**剔出被测文本（探针 `_c_probe1.out` §Q12：剥后只剩 8/46 字），覆盖率/引用集合/
`answer_grounded` 全在一条被截断的答案上算。

哨兵刻意**不是**"某一行长得像正文"，而是"**三段式成对回来了**"：`陈述：` 行紧跟（跳过
空行）`依据：` 行，或出现 E③ 强制的 `依据编号：` 行。试过"单行即截断"，反噬是实测的：
段内写一句"陈述：胡说"就会把整节截断，段内的违约内容被当正文判 3 条格式违约。
取舍与"为什么不选最大跨度"写在 `_out_of_source_spans` / `_is_body_resume` 的 docstring 里。


### C-08（本轮顺带修）：逐字引文有**下限** `MIN_QUOTE_CHARS`

一个 1 字引文在主判据下失败、在三条降级原因下全部 `degraded_ok`（通过）——
"电"出现在任何 200 字摘要里的概率接近 1，判据等于恒真。现在长度是**主判据**的
两半：`too_long` 与 `too_short` 都 `ok=False`。下限取 4 的理由见 `MIN_QUOTE_CHARS`。

### 跨端的另一处缝隙（2026-11-23 首次对齐，2026-11-26 补齐）：分行只认 `\\n`

`_out_of_source_spans` 手工按 `\\n` 扫行，**不用** `str.splitlines` ——
后者把 `\\r`、`\\v`、`\\f`、`\\u2028` 都当换行，而前端镜像是 `split('\\n')`
⇒ 含**裸 `\\r`** 的答案两端段界（进而 `stripped_chars` / 覆盖率）会不同。
分句正则两侧都只认 `。！？!?\\n`，无需改动。

⚠️ 只把分行改成"只认 `\\n`"是**半条修法**，而且留下了比原来更糟的一格：
裸 `\\r` 的答案里那一节**根本不存在**（既不该剥，也不进排除），于是
"正文一句都不标 + 把**合法**编号写进收纳段"可以骗过 `answer_grounded` 的三半
（`\\n`/`\\r\\n` 都 false，裸 `\\r` 变 true —— `_agenttmp/x3/launder_probe.py` 实测）。
2026-11-26 的修法是**两端判据入口先做换行归一**（`normalize_line_endings`），
让 `\\r\\n` / 裸 `\\r` 与 `\\n` 走同一条代码路径（用例 `TestLineEndingEquivalence`）。

### E② 的越界洗白仍然钉死（C-03，保留）

为什么（实测过的回归）：E② 原先"先剥再判"，于是 3 条来源、正文 `[1]`、违约段里写 `[9]`
的答案会得到 `answer_grounded=false → true`、`invalid_refs=[]`，而审计字段只留下
"剥了 N 字"，看不出被剥掉的**是一个越界引用** ⇒ 越界引用被"洗白"，前端本地同样剥
（`citationContract.ts`），用户也看不到。修法两条：

1. `invalid_refs` 回到剥离前、`answer_grounded` 改成上面的合取（本函数）；
2. 被剥段落里的越界编号**单独记账**：`out_of_source_invalid_refs`（保留重复、按出现顺序）
   + `out_of_source_had_invalid_refs`（布尔）。于是"这件事"不再只体现为一个字数。

## 提示词 A–E 五段的 13 条判据，各自落在哪个函数（A-04 的整改对照）

提示词在 `services/llm/prompts.py` 里逐段声明了「机器可判判据」。2026-11-22 的审计
（`_agenttmp/ai-audit/review/A-content.md` §2 A-04）核实：**13 条里 8 条没有任何代码**，
其中 E② 甚至向模型承诺了「系统会整段剥离」而系统什么都不做。现在逐条对照：

| 段 | 判据 | 实现 |
|---|---|---|
| A① | `[n] ∈ 1..N` | `audit_citation`（`invalid_refs`） |
| A② | 跨轮编号由代码剥 | `strip_citation_marks`（`qa_context.assemble_messages` 调用） |
| A③ | 「来源：…」是元数据、不是正文 | 数据形状层面（`rag_service.build_context_and_sources`），非校验器 |
| B① | 陈述行数 == 引文行数 | `audit_answer_format` → `b1_statement_quote_parity` |
| **B②** | **逐字引文 `MIN_QUOTE_CHARS`~40 字 且来自原文** | **`check_quote` / `audit_quotes`**（见下节） |
| B③ | 覆盖率 | `audit_citation`（`coverage` / `sentence_count`） |
| C① | 三行拒答 | `audit_answer_format` → `c1_refusal_three_lines` |
| C② | 拒答分因由代码注入 | `prompts.RETRIEVAL_DEGRADED_NOTICE` + `qa_stream`（本轮之前已实现） |
| D① | 「矛盾：」行须含 ≥2 个不同合法 `[n]` | `audit_answer_format` → `d1_contradiction_needs_two_sources` |
| D② | 「前提不成立：」可正则定位 | `audit_answer_format` → `d2_premise_line_is_greppable` |
| E① | 「（推断）」不得在陈述/结论行 | `audit_answer_format` → `e1_inference_not_in_statement` |
| **E②** | 违约收纳段整段剥离 + 打标 | **`find_out_of_source_section` / `audit_citation`** |
| E③ | 末行「依据编号：」集合 == 正文引用集合 | `audit_answer_format` → `e3_basis_line_matches_body` |

`audit_answer_format` 的结论是**advisory**（只进审计、不改 `answer_grounded`、不拦答案）：
判据是"格式违约"而不是"内容错"，把它接进 grounded 会改变产品语义（需单独批准）。

## B② 的正解：拿引文比**原文区间**，不是比 200 字摘要

改造前的判据写着「引文 ≤40 字 ⇒ 必落在 `sources[i].relevant_text`（前 200 字）内，
所以 `quote in relevant_text` 就能校验」。**这个前提是错的**（A-04 实测）：

- `relevant_text` 只是 chunk 的**前 200 字**（`rag_service.py:326`）；
- 真库 897 个 chunk 里 **795 个超过 200 字**（均值 461）⇒ 40 字引文落在第 200 字之后
  是常态，`quote in relevant_text` 会**把合规引文判红**；
- 而 `sources[i]` 本来就带 `char_start` / `char_end`，满足
  `原文[char_start:char_end] == 完整 chunk 内容`（`schemas/knowledge.py:270`）。

所以正解是：**用 `char_start/char_end` 切出本段原文，判 `quote in 原文[区间]`**
（`check_quote` 的 `source_region` 分支）。退化路径与它的代价：

| 情形 | 做法 | 打标 |
|---|---|---|
| 有区间 + 有原文 | 判 `quote ⊆ 原文[char_start:char_end]` | `degraded=False` |
| 区间缺失 / 原文读不到 / 区间越界 | 退回 `quote ⊆ relevant_text` | **`degraded=True`**，且 `degraded_reason` 说明是哪一种 |
| 退回后仍不命中 | 只有 `relevant_text` **恰好达到截断长度**时才算 `degraded_truncated`（"可能被截掉了"），否则 `degraded_miss` | `degraded=True` |

**降级绝不当成静默通过**：`audit_quotes` 单独统计 `degraded` 条数并落库。
`RELEVANT_TEXT_LIMIT` 只在这一条降级分支里被消费 —— 它不是死常量（有用例钉住）。

## E② 为什么只能在**流结束后**判（时序约束的应用）

SSE 的时序是 token 先、`sources` 后（`qa_stream.py` 的模块文档「时序约束」）。
违约收纳段可能出现在答案末尾，流到一半时**全貌还不存在**；若在流中剥离，
就必须缓存整段答案、并且在"这一节到底有没有 `[n]`"确定之前不能下发 token ——
那等于把流式退化成一次性响应。

所以本模块只提供**对完整答案的判定**，由调用方在流结束后执行：

1. `audit_citation` 在**被测文本**（= 剥掉违约段之后的答案）上算覆盖率、句子数与引用集合；
   而 `invalid_refs` 与 `answer_grounded` 的**越界那一半**按剥离前的原文算
   （理由见上一节：硬信号不许被剥离改变，也不许让 false 变 true）；
2. 剥离**不修改用户已经看到的答案，也不修改落库的正文**（`qa_turns.answer` 仍是模型
   原话）—— 剥掉的只是"这次判定的输入"，违约事实由 `out_of_source_stripped` /
   `stripped_chars` / `out_of_source_invalid_refs` 三个审计字段承担。

理由：改写已展示的文本会让"用户看到的"和"审计判的"变成两份，而这正是
`docs/ai-audit-2026-11.md` 反复出现的病根（同一个数字指多件事）。审计字段可以做到
"判得严、但可复现"。

### 可见提示（2026-11-23：**已接界面**）

审计字段（后端）+ `citationContract.ts` 的 `outOfSourceStripped` / `strippedChars` /
`outOfSourceInvalidRefs` / `outOfSourceHadInvalidRefs`（前端镜像）都在位，界面横幅
**已经渲染**：`frontend/src/pages/QA.tsx` 的 `citationWarnings` 在 `outOfSourceStripped`
为真时显示"这一段因为不来自资料被剥离（N 字）"；`outOfSourceHadInvalidRefs` 为真时
**额外**点明"其中含越界引用"（i18n：`qa.citationOutOfSourceStripped` /
`qa.citationOutOfSourceStrippedWithInvalidRefs`，中英双语）。只有 E② 上了界面 ——
其余 6 条格式判据仍是 advisory，只进 `citation_audit`。

演变记录（留着是因为本仓反复出现"注释承诺了代码没做的事"）：这段文字原文是
"⚠️ 还没做完的那一半：可见提示 —— 界面上那条横幅尚未渲染"。2026-11-23 主人批准
只接 E② 这一条，另一半由此兑现。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .llm.prompts import RAG_OUT_OF_SOURCE_SECTION_HEADING

__all__ = [
    "CITATION_MARK_RE",
    "SENTENCE_SPLIT_RE",
    "MIN_CITED_COVERAGE",
    "MIN_QUOTE_CHARS",
    "QUOTE_MAX_CHARS",
    "RELEVANT_TEXT_LIMIT",
    "RAG_OUT_OF_SOURCE_SECTION_HEADING",
    "CitationAudit",
    "QuoteCheck",
    "QuoteAudit",
    "FormatAudit",
    "OutOfSourceSection",
    "split_sentences",
    "citation_marks",
    "cited_source_indexes",
    "audit_citation",
    "strip_citation_marks",
    "find_out_of_source_section",
    "strip_out_of_source_section",
    "exclude_out_of_source_sections",
    "extract_quotes",
    "check_quote",
    "audit_quotes",
    "audit_answer_format",
    "CITATION_EDGE_STRIP_CHARS",
    "normalize_line_endings",
    "normalize_for_audit",
]

#: 引用标记的**识别器**（跨端唯一一份：`［］`/`【】`/`[1,2]` 都在这里被认出来）。
#:
#: ## 为什么是"放宽识别器"而不是"先改写文本再匹配"
#:
#: 2026-11-26 的审计（`_agenttmp/x3/cite_probe.py`）实测：正文写 `[1,2]` / `［1］` / `【1】`
#: 而写法换了样式的**正确**答案被判 `answer_grounded=False`，且**归因写错**
#: （`coverage=0` / `low_coverage=True` ⇒ 落库读数是"标得太稀"，事实是"格式不同"）。
#:
#: 修法的形态有两种，这里选**第二种**：
#:
#: 1. 先把文本改写成规范形式（`［］→[]`、`[1,2]→[1][2]`）再扫。问题：
#:    `[1,2]→[1][2]` **改变字符串长度** ⇒ `stripped_chars` / `_out_of_source_spans` 的
#:    偏移全部要按改写后的文本重算，而落库的 `stripped_chars` 会随"模型用了哪种写法"
#:    漂移；`format_only` 还得额外留一份改写前的文本。
#: 2. **放宽识别器**（本常量）：一次正则同时认四种写法，多编号在 `citation_marks` 里展开。
#:    文本**一个字符都不改写** ⇒ 偏移不变、`stripped_chars` 语义不变，
#:    `_marks_with_style` 还能顺便判出"这条标记是不是规范写法"（`format_only` 的输入）。
#:
#: ## 两处刻意的严格（都是"两端同判据"的补丁）
#:
#: - `[0-9]` 而不是 `\d`：Python 的 `\d` 匹配 Unicode 数字（`[١]` ⇒ `1`），
#:   JS 的 `\d` 只匹配 ASCII ⇒ `[١]` 这一格两端本来就会发散（旧实现同样发散，
#:   只是没人测）。钉成 `[0-9]` 后两端一致，且方向偏保守（认不出来 ⇒ 不算标了）。
#: - 空白容忍只用 `[ \t]`（半角空格 / tab），**不用 `\s`**：Python 的 `\s` 含
#:   `\x1c-\x1f` 却不含 `\ufeff`，JS 的 `\s` 恰好相反 —— 那正是本模块
#:   `CITATION_EDGE_STRIP_CHARS` 要消灭的那条缝，不能在标记正则里再开一个。
CITATION_MARK_RE = re.compile(r"[\[［【]([0-9]+(?:[ \t]*[,，、][ \t]*[0-9]+)*)[\]］】]")

#: 合并写法里的编号分隔符（`[1,2]` / `[1，2]` / `[1、2]`）
_MARK_SEPARATOR_RE = re.compile(r"[,，、]")

#: 判据入口去首尾空白用的**显式字符集**（两端必须逐字一致）。
#:
#: ## 为什么不能用 `str.strip()` / `.trim()`
#:
#: 2026-11-26 审计实测：612 例熔断语料里 **110 例两端发散**，根因就是两个"默认空白集"
#: 不是同一个集合：
#:
#: | 字符 | `str.strip()`（Python） | `.trim()`（JS） |
#: |---|---|---|
#: | `\x1c`–`\x1f` | **去**（`isspace()` 为真） | 不去 |
#: | `\ufeff` | **不去** | **去** |
#: | `\x85`（NEL） | 去 | 不去 |
#: | `\u1680` / `\u2000-\u200a` / `\u202f` / `\u205f` | 去 | 去 |
#:
#: 于是 `'\ufeff'` 这一格 Python 报 1 句 / 门槛适用 / 低覆盖，TS 报 0 句 / 不适用；
#: `'\x1c'` 反向；`'\t\n\x1c    ## 资料外补充（不来自笔记）\n'` 更是
#: `out_of_source_present` 两端一个 True 一个 False（**是判定不是显示**）。
#:
#: ## 这个集合是什么
#:
#: ECMAScript 的 `WhiteSpace + LineTerminator` 全集（也就是 `.trim()` 真正去掉的那些）：
#: 空格 / `\t` / `\n` / `\v` / `\f` / `\r` / `\u00a0` / `\u1680` / `\u2000-\u200a` /
#: `\u2028` / `\u2029` / `\u202f` / `\u205f` / `\u3000` / **`\ufeff`**。
#:
#: 为什么是**全集**而不是"空格 + 几个常见的"（题面给的那一版只有 10 个码点）：
#: 只要两侧用同一个集合，少列也一致 —— 但少数几个会**制造回归**：今天
#: Python `strip()` 会去掉 `\u1680` / `\u2000-\u200a` / `\u202f` / `\u205f`（`isspace()`
#: 为真）、`.trim()` 也会去掉它们，只列 10 个就等于"两端都不再去"，于是
#: `'\u2003'` 从"0 句（0/0，门槛不适用）"变成"1 句、无标记 ⇒ 低覆盖"。
#: 跟着 `.trim()` 的集合走则**没有回归**：今天 Python 会去的字符一个不少
#: （`\x1c-\x1f` 与 `\x85` 除外 —— 那正是本次要改的方向），只是**多了** `\ufeff`。
#:
#: ⚠️ 跨端契约：TS 侧 `CITATION_CONTRACT.edgeStripChars` 是同一个集合（逐字），
#: 由 `test_edge_strip_chars_match_frontend_contract` 从 TS 源码反解成码点集比对。
CITATION_EDGE_STRIP_CHARS = (
    " \t\n\v\f\r"
    "\u00a0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
    "\ufeff"
)

#: 分句正则：中英文句末标点 + 换行。**不做**分句器（那是评测准备阶段的事）
SENTENCE_SPLIT_RE = re.compile(r"[。！？!?\n]+")

#: 覆盖率门槛：**有引文的断言句 / 总断言句**的下限，`answer_grounded` 的第三半。
#:
#: - 分母 = `split_sentences(strip_out_of_source_section(answer))` 的非空句数 ——
#:   就是 `coverage` 自己的分母，**不另算一套**。
#: - 分母为 0 时门槛**不适用**（`low_coverage=False` / `coverage_applicable=False`）：
#:   `coverage` 报 `0.0` 是"没有分母"，不是"覆盖率为零"。**不能**因为 0/0 判 true，
#:   也**不能**把 0/0 记成"覆盖率 0 < 0.5"这笔账（见模块说明「覆盖率门槛」）。
#: - 边界是 `≥`：`coverage == 0.5` **通过**。
#:
#: ⚠️ **跨端契约**：改这个数字必须**同时改两处** —— 本常量与前端
#: `frontend/src/utils/citationContract.ts` 的 `CITATION_CONTRACT.minCitedCoverage`
#: —— 并跑差分用例 `tests/test_qa_prompt_contract.py::test_coverage_threshold_matches_frontend_contract`
#: （从本常量反推 TS 文件里的数字 + 钉住两侧文档承诺；两边不一致就红）。
MIN_CITED_COVERAGE = 0.5

#: 提示词 B 段允许的逐字引文上限（字）。
#:
#: 它是 `check_quote(max_chars=...)` 的**默认值**，不是"文档里的一个数字"：
#: 改这里就等于改判据，改判据就必须同时改提示词（`test_quote_limit_matches_contract`
#: 从本常量反推出提示词里应当出现的那句话）。
QUOTE_MAX_CHARS = 40

#: 逐字引文的**下限**（去空白后的字符数，C-08）。低于它 ⇒ `status="too_short"`、`ok=False`
#:
#: ## 为什么要有下限
#:
#: 改造前只封上限：一个 **1 字**引文（`依据：「电」[1]`）在主判据（有原文区间）下判
#: `not_in_source`（失败），却在**三条降级原因**下全部 `degraded_ok`（通过）——
#: 而"电"出现在任何 200 字摘要里的概率接近 1，于是这条"逐字引文校验"在实践中
#: 可以被一句"用 2 个字凑一个逐字引文"稀释掉（`review/C-repair-logic.md` C-08，
#: 探针 `_c_probe1.out` §Q14）。
#:
#: ## 为什么取 4
#:
#: - 1–3 个汉字是**词/字**，不是"能支撑一句陈述的证据片段"：`电`/`系统`/`水导轴承`(4)
#:   里前两个在 200 字摘要中几乎必然出现，判据等于恒真；
#: - 4 字是中文最小的**成词固定搭配**（四字格）长度，也是本仓真实引文的最短样本
#:   （`816` 条真库引文里最短的一条是 5 字 —— 标 **待证**：该分布来自 e4d945e 之前的
#:   用例样本，不是全库统计）；
#: - 与上限 40 字同一量级的两端判据：8 字~40 字的引文才是"可核对、且不整段抄"的区间；
#: - 取更大（如 8）会把"8 块瓦"这类合规短引文判红，收益（多挡几个 5–7 字的凑数引文）
#:   远小于代价。
#:
#: ⚠️ 按 `_squash_ws` 之后的长度算：否则 `「电        」` 靠空白就能凑到下限。
#: ⚠️ 跨端登记：前端 `CITATION_CONTRACT.minQuoteChars` 是同一数字（B② 只在后端算，
#: 那边只做常量对照，由 `test_quote_length_bounds_match_frontend_contract` 钉住）。
MIN_QUOTE_CHARS = 4

#: `sources[i].relevant_text` 的截断长度（`rag_service.py:326`）。
#:
#: 唯一消费者是 `check_quote` 的**降级分支**：退回 `relevant_text` 匹配且没命中时，
#: 只有"摘要已经顶到截断长度"才判 `degraded_truncated`（可能只是没显示出来），
#: 否则判 `degraded_miss`。把它写成"200 这个数字"而不引用常量，降级判定会随
#: `rag_service` 的截断长度漂移而不自知。
RELEVANT_TEXT_LIMIT = 200

#: 「依据：「…」[n]」—— 逐字引文行（B② 的输入）。引号接受「」与中文/英文双引号
#:
#: 引文长度**不在这里限制**（用 `+` 而不是 `{1,40}`）：超长引文必须能被解析出来，
#: 否则它会被"解析不到"静默跳过，而 `too_long` 那半个判据就永远命中不了。
QUOTE_LINE_RE = re.compile(r"依据\s*[：:]\s*[「“\"]([^」”\"\n]+)[」”\"]\s*\[(\d+)\]")

#: 「陈述：」「依据：」行前缀（B① 的计数、E① 的定位都靠它们，故只在这里定义）
STATEMENT_LINE_RE = re.compile(r"^[ \t]*(?:[-*·][ \t]*)?陈述[ \t]*[：:]")
QUOTE_PREFIX_RE = re.compile(r"^[ \t]*(?:[-*·][ \t]*)?依据[ \t]*[：:]")
CONCLUSION_LINE_RE = re.compile(r"^[ \t]*(?:[-*·][ \t]*)?结论[ \t]*[：:]")

#: C① 三行拒答（行首定位；`结论：无法回答` 允许句末一个句号）
REFUSAL_CONCLUSION_RE = re.compile(r"^[ \t]*结论[ \t]*[：:][ \t]*无法回答[。.]?[ \t]*$", re.MULTILINE)
REFUSAL_MISSING_RE = re.compile(r"^[ \t]*缺少[ \t]*[：:][ \t]*\S", re.MULTILINE)
REFUSAL_PRESENT_RE = re.compile(r"^[ \t]*资料实际包含[ \t]*[：:][ \t]*\S", re.MULTILINE)

#: D① 矛盾行 / D② 前提行
CONTRADICTION_LINE_RE = re.compile(r"^[ \t]*(?:[-*·][ \t]*)?矛盾[ \t]*[：:](.*)$", re.MULTILINE)
PREMISE_LINE_RE = re.compile(r"^[ \t]*(?:[-*·][ \t]*)?前提不成立[ \t]*[：:]", re.MULTILINE)

#: E① 推断标记（提示词要求"单独成行并标注「（推断）」"）
INFERENCE_MARK = "（推断）"

#: E③ 末行「依据编号：[1] [3]」
BASIS_LINE_RE = re.compile(r"^[ \t]*依据编号[ \t]*[：:][ \t]*(.*)$", re.MULTILINE)


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def _squash_ws(text: str) -> str:
    """把所有空白折叠成单个空格并去首尾空白（**不做**其它改写）

    用途只有一个：Markdown 原文里的换行/缩进不该让"逐字引文"判失败。
    模型把一段被换行切断的句子抄成一行，其实仍然是逐字的。
    """
    return re.sub(r"\s+", " ", text or "").strip()


def _strip_edges(text: str) -> str:
    """去首尾空白，用**显式字符集** `CITATION_EDGE_STRIP_CHARS`（判据入口唯一的分支）

    ⚠️ 不要换回 `.strip()` / `.strip()` 无参形式：那两套"默认空白集"不是同一个集合
    （Python 去 `\x1c-\x1f` 但不去 `\ufeff`，JS 相反），带裸 `\r` 的答案因此两端
    判定发散 —— 见 `CITATION_EDGE_STRIP_CHARS` 的说明。

    ⚠️ 也不要用 `_squash_ws` 代替本函数：`_squash_ws` 走的是 `\s`（又一套集合）且会
    折叠中间空白，那是逐字引文比对的口径，不是"这一句是不是空的"的口径。
    """
    return (text or "").strip(CITATION_EDGE_STRIP_CHARS)


#: 标题行前面允许出现的"不可见字符"类别（Unicode General_Category）
_HEADING_NOISE_CATEGORIES = frozenset({"Cc", "Cf"})


def _strip_heading_noise(line: str) -> str:
    """去掉行首的**不可见**字符（`Cc`/`Cf`）+ 首尾空白，再交给「资料外补充」标题判据

    ## 为什么标题判据要单独容忍不可见前缀（2026-11-26，P1）

    标题判据原来是 `_strip_edges(line).startswith(heading)`，而 `_strip_edges` 的显式
    集合**刻意不含** `\\x1c-\\x1f` / `\\x85` / `\\u200b`（那是为了与 JS 的 `.trim()`
    对齐）。于是"在标题前面塞一个不可见字符"就能让这一节**不存在**：

        audit_citation("\\x1c## 资料外补充（不来自笔记）\\n外部内容[1]。", 3)
        ⇒ present=False / stripped=False / grounded=True（正文一句都没标）

    这正是 E② 要挡的那种洗白，只是触发器从裸 `\\r` 换成了零宽字符。两端都必须认，
    所以这条判据也不许只改一边。

    ## 这不是"放宽标题判据"

    判据仍然是**逐字命中** `## 资料外补充（不来自笔记）`、仍然不模糊匹配 ——
    被去掉的只有"标题**之前**的一串零宽格式字符"（`Cc`：`\\x00-\\x1f`、`\\x7f-\\x9f`；
    `Cf`：`\\ufeff`、`\\u200b-\\u200f`、`\\u2060` 等）。正文里正常提到"资料外补充"
    四个字仍然不会被整段删掉（用例 `test_body_mention_is_not_the_section`）。
    """
    index = 0
    while index < len(line) and unicodedata.category(line[index]) in _HEADING_NOISE_CATEGORIES:
        index += 1
    return _strip_edges(line[index:])


def normalize_line_endings(text: str) -> str:
    """把 `\\r\\n` 与裸 `\\r` 都归一成 `\\n`（换行口径的**唯一**归一，两端同改）

    ## 为什么必须归一（2026-11-26，P1 安全）

    `_line_spans` 只认 `\\n`（那是 2026-11-23 为了对齐前端 `split('\\n')` 刻意改的），
    代价是**裸 `\\r` 的答案里那一节根本不存在**：既不剥离（E② 不触发），也不进
    「排除」（分母不摘）。于是"正文一句都不标 + 把**合法**编号写进收纳段"可以同时
    骗过 `answer_grounded` 的三半（实测 `_agenttmp/x3/launder_probe.py`）：

    | 换行 | grounded | stripped | cited_count | sentence | coverage |
    |---|---|---|---|---|---|
    | `\\n` | False | True | 0 | 1 | 0.00 |
    | `\\r\\n` | False | True | 0 | 1 | 0.00 |
    | **裸 `\\r`** | **True** | False | **1** | 2 | **0.50** |

    修法不是"让 `_line_spans` 也认 `\\r`"（那又变成两端两套分行），而是**在两端判据
    入口先做等价归一**：`\\r\\n → \\n`、裸 `\\r → \\n`。归一之后 `\\r\\n` / `\\n` / 裸 `\\r`
    三种写法走的是同一条代码路径 ⇒ 判定逐字段相等（用例 `TestLineEndingEquivalence`）。

    ⚠️ 归一发生在**判据入口**，不改已展示/已落库的答案；`stripped_chars` 按**归一后**的
    文本计 ⇒ `\r\n` 与 `\n` 得到同一个数（多出来的 `\r` 在计数之前就被归一掉了）。
    """
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def normalize_for_audit(text: str) -> str:
    """判据入口的归一：换行（`normalize_line_endings`）

    引用标记的归一**不在这里**做（那是识别器 `CITATION_MARK_RE` 的职责）——
    改写 `[1,2] → [1][2]` 会改变字符串长度，进而让 `stripped_chars` 随"模型用了哪
    种写法"漂移，也会让 `format_only` 失去"改写前"的对照。理由写在 `CITATION_MARK_RE`。

    幂等：`normalize_for_audit(normalize_for_audit(x)) == normalize_for_audit(x)`。
    """
    return normalize_line_endings(text)


def _marks_with_style(text: str) -> List[Tuple[List[int], bool]]:
    """取出每条标记 ⇒ `([编号…], 是否规范写法)`（`format_only` 的唯一输入）

    - `[1]` / `[1][2]` ⇒ `canonical=True`；
    - `[1,2]` / `[1, 2]` / `［1］` / `【1】` ⇒ `canonical=False`（能认，但不是提示词规定的写法）。

    为什么要单列这一个读数：`low_coverage` / `cited_count` 只能表达"标得稀 / 没标"，
    表达不了"标了但写法不同"。2026-11-26 之前这一格被记成"标得太稀"（`coverage=0`、
    `low_coverage=True`），归因是错的。
    """
    out: List[Tuple[List[int], bool]] = []
    for match in CITATION_MARK_RE.finditer(text or ""):
        group = match.group(1)
        numbers = [int(part.strip(CITATION_EDGE_STRIP_CHARS)) for part in _MARK_SEPARATOR_RE.split(group)]
        # 规范写法 = **恰好一个**编号、括号是半角、括号内没有空白：
        # `[1]` ✓ / `[1,2]` ✗（合并写法）/ `[1, 2]` ✗ / `［1］` ✗ / `【1】` ✗
        canonical = len(numbers) == 1 and match.group(0) == f"[{group}]"
        out.append((numbers, canonical))
    return out


def _clip_sample(text: str, limit: int = 60) -> str:
    """把审计消息里的样本截短（落库的是 JSON，别把整段答案塞进去）"""
    flat = _squash_ws(text)
    return flat if len(flat) <= limit else flat[:limit] + "…"


# ---------------------------------------------------------------------------
# 引用结构审计（A1 / A2）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OutOfSourceSection:
    """E② 违约收纳段的定位结果（`present=False` 时其余字段无意义）"""

    #: 答案里有没有 `## 资料外补充（不来自笔记）` 这一节
    present: bool
    #: 这一节里有没有任何 `[n]`（判据：有 ⇒ 整段剥离）
    contains_citation_mark: bool
    #: 是否真的剥离（== `present and contains_citation_mark`）
    stripped: bool
    #: 被剥离的字符数（含段标题；未剥离时为 0）
    stripped_chars: int
    #: 该段原文（未剥离时为空串；用于日志/排障，不落库）
    text: str = ""


@dataclass(frozen=True)
class CitationAudit:
    """一轮答案的引用审计结果（纯数据，可 JSON 化后落 `qa_turns.citation_audit`）"""

    #: 含至少一个引用标记的句子 / 总句子数（总句子为 0 时是 0.0 —— 见 `coverage_applicable`）
    coverage: float
    #: 越界编号（不在 `1..N`），按出现顺序**保留重复**。
    #: ⚠️ 口径 = **剥离前**的原文（C-03）：剥离不许把越界编号"删掉"
    invalid_refs: List[int]
    #: 落在 `1..N` 的不同编号个数（口径 = 剥离**后**的被测文本，见模块说明）
    cited_count: int
    #: 本轮 sources 条数（= 提示词里的 N）
    source_count: int
    #: 总句子数（覆盖率的**分母**；只报比例不报分母是审计里明令禁止的，
    #: 见 `docs/ai-audit-2026-11.md` §1.3 第 10 条）。
    #: ⚠️ 2026-11-23 起分母 = `exclude_out_of_source_sections(answer)` 的句子数
    #: （「资料外补充」整节**无条件**排除，见模块说明「分母排除 vs 剥离」）
    sentence_count: int
    #: 分母里**带引用标记**的句子数（= 覆盖率的分子）
    #:
    #: 为什么要单独暴露：`cited_count` 是"被引用到的**来源**个数"（去重后的 `[n]`），
    #: 不是句数 —— 两句都标 `[1]` 时 `cited_count == 1` 而分子是 2。只有把分子/分母
    #: 都摆出来，`sentence_count == cited_sentence_count + uncited_sentence_count`
    #: 这条恒等式才可被断言，"该节句子既不在分母也不在分子"才有可判的入口。
    cited_sentence_count: int
    #: 分母里**不带**引用标记的句子数（= `sentence_count - cited_sentence_count`）
    uncited_sentence_count: int
    #: 至少一条 `[n]` **且**没有越界编号 **且**覆盖率过门槛 —— 纯粹的规则判定，见模块说明
    #: ⚠️ 口径 = 正文（剥离**后**）有标注 ∧ 整段答案（剥离**前**）无越界编号 ∧ 剥离**后**的覆盖率 ≥ `MIN_CITED_COVERAGE`
    answer_grounded: bool
    #: 覆盖率门槛**是否适用**（= 分母 > 0）。为 False 时 `coverage` 的 `0.0` 表示
    #: "没有分母"，不是"覆盖率为零" —— 门槛此时不适用，不算 `low_coverage`
    coverage_applicable: bool
    #: `coverage < MIN_CITED_COVERAGE`（**且**门槛适用）⇒ 这一轮因为**覆盖率不足**而判 false。
    #:
    #: 为什么单独一个字段：`answer_grounded` 是三半的合取，只看它的布尔翻转分不清
    #: "没标引用"（`cited_count == 0`）、"标错了"（`invalid_refs`）与"标得太稀"（本字段）。
    low_coverage: bool
    #: 答案里出现过违约收纳段（不论是否剥离）
    out_of_source_present: bool = False
    #: E② 判据命中：该节内出现了 `[n]` ⇒ **整段剥离**后再算覆盖率/引用集合
    out_of_source_stripped: bool = False
    #: 被剥离的字符数（判据落审计的证据；未剥离时 0）
    stripped_chars: int = 0
    #: 被判为"该剥离"的段里出现的**越界编号**（保留重复、按出现顺序；未剥离时为空）
    #:
    #: 为什么单独记：没有它，"被剥掉的越界引用"只体现为 `stripped_chars` 的一个数字
    #: —— 审计里看不出少了的是**证据**（C-03 实测：`answer_grounded` false→true）。
    out_of_source_invalid_refs: List[int] = field(default_factory=list)
    #: 归因读数：正文里的引用标记**全部**不是规范写法（`[n]` 之外的形态：
    #: `[1,2]` / `[1, 2]` / `［1］` / `【1】`），是靠识别器归一才认出来的。
    #:
    #: 为什么单独一个字段（2026-11-26）：`answer_grounded=False` 的归因原来只有
    #: "没标"（`cited_count == 0`）与"标得太稀"（`low_coverage`）两格。
    #: "引用了但写法不同"落在这两格上都是**错账** —— 实测 `coverage=0` +
    #: `low_coverage=True`，读起来是"标得太稀"，事实是"格式不同"。
    #:
    #: ⚠️ **不参与**三半判定（`answer_grounded` 的取值与它无关）：它不回答"合格/不合格"，
    #: 只回答"这一轮模型的写法合不合规范" —— 规范写法照样可能因覆盖率不足而判 false。
    #: 口径 = **剥离后**的被测文本（与 `answer_grounded` 的左半同一份）。
    format_only: bool = False

    @property
    def out_of_source_had_invalid_refs(self) -> bool:
        """被剥掉的段落里是否出现过越界引用（`out_of_source_invalid_refs` 的布尔镜像）"""
        return bool(self.out_of_source_invalid_refs)

    def as_dict(self) -> Dict[str, object]:
        """落库 / SSE 用的形状（键名与前端 `citationAudit` 的字段对齐）"""
        return {
            "coverage": round(self.coverage, 4),
            "invalid_refs": list(self.invalid_refs),
            "cited_count": self.cited_count,
            "source_count": self.source_count,
            "sentence_count": self.sentence_count,
            # 分子 / 分母分开报（2026-11-23）：`cited_count` 是**来源**个数，
            # 用它做分子会得出"2 句话都标 [1] ⇒ 覆盖 1/2"这种错账。
            "cited_sentence_count": self.cited_sentence_count,
            "uncited_sentence_count": self.uncited_sentence_count,
            "answer_grounded": self.answer_grounded,
            # 覆盖率门槛（2026-11-23）：落库这两个键，事后才分得清
            # "没标引用" / "标错了" / "标得太稀"这三种 false。
            "coverage_applicable": self.coverage_applicable,
            "low_coverage": self.low_coverage,
            # 归因读数（2026-11-26）：正文的标记是不是规范写法。`low_coverage` 与它
            # 共同回答"这一轮为什么判 false"，两者也可以同时为 true（标记写法不规范
            # **且**覆盖率不足）—— 它们不是互斥的两个原因，是两个独立的读数。
            "format_only": self.format_only,
            # E②（前后端同名同义）：剥离只影响"被测文本"，不改已展示/已落库的正文。
            # `out_of_source_had_invalid_refs` 是 `out_of_source_invalid_refs` 的布尔镜像，
            # 两个键都落库：报表里按布尔筛、排障时看具体编号。
            "out_of_source_present": self.out_of_source_present,
            "out_of_source_stripped": self.out_of_source_stripped,
            "stripped_chars": self.stripped_chars,
            "out_of_source_invalid_refs": list(self.out_of_source_invalid_refs),
            "out_of_source_had_invalid_refs": self.out_of_source_had_invalid_refs,
        }


def split_sentences(text: str) -> List[str]:
    """按中英文句末标点切句（去空串、去首尾空白）

    与前端 `splitSentences` 逐字符等价 —— 覆盖率的分母必须同一套切法，
    否则「后端 12.5% / 前端 18.2%」这种不一致会先于质量问题出现在界面上。

    ⚠️ 2026-11-26：入口先做换行归一（`normalize_for_audit`）+ 首尾空白用显式字符集
    （`_strip_edges`）。两者都是跨端契约的一部分，改一个必须同时改 TS 的
    `splitSentences`；否则 `\\r\\n` / 裸 `\\r` / `\\ufeff` / `\\x1c` 几族字符会重新发散。
    """
    sentences: List[str] = []
    for raw in SENTENCE_SPLIT_RE.split(normalize_for_audit(text)):
        sentence = _strip_edges(raw)
        if sentence:
            sentences.append(sentence)
    return sentences


def citation_marks(text: str) -> List[int]:
    """按出现顺序取出全部引用编号（保留重复、不做合法性判断）

    合并写法 `[1,2]` 展开成两个编号（`[1] [2]` 同序），全角 `［1］` / 中文 `【1】`
    与半角 `[1]` 等价 —— 归一在**识别器**里做（`CITATION_MARK_RE`），文本不改写。
    """
    return [number for numbers, _canonical in _marks_with_style(text) for number in numbers]


def _has_mark(text: str) -> bool:
    """这段文本里有没有任何一条引用标记（认 `［］` / `【】` / `[1,2]`，与 `citation_marks` 同口径）"""
    return bool(CITATION_MARK_RE.search(text or ""))


def cited_source_indexes(text: str, source_count: int) -> Set[int]:
    """落在 `1..source_count` 的编号集合（1 基，与 `sources[k-1]` 对应）

    与前端 `citedSourceIndexes` 同口径：**先按 E② 剥掉违约收纳段再数**
    （前端那一份是 `citationAudit(...).cited`，剥离在 `citationAudit` 里做）。
    两端如果一处剥一处不剥，同一段答案会得到两个"被引用到的来源"集合。
    """
    measured = strip_out_of_source_section(text)
    return {n for n in citation_marks(measured) if 1 <= n <= source_count}


#: 段尾的**首要**判据：下一行是 1–2 级 Markdown 标题（提示词只把这一节定义成 `##`，
#: 三级及以下属于这一节的小标题，不截断）
_HEADING_H1_H2_RE = re.compile(r"^ {0,3}#{1,2}[ \t]")

#: 段尾的**第二**判据（C-06 的修法）：「正文恢复」哨兵 —— 见 `_is_body_resume`
#:
#: 为什么需要它：只按"下一个 1–2 级标题"取段尾时，模型在段后用 `###` 小标题
#: （或干脆不写标题）继续写正文 ⇒ `end = len(text)` ⇒ **段后所有正文与引用都被剔出
#: 被测文本**，覆盖率/引用集合/`answer_grounded` 全部在一条被截断的答案上算
#: （`review/C-repair-logic.md` C-06；探针 `_c_probe1.out` §Q12：「段后只有 ###」那一例
#: 剥后只剩 8/46 字）。
#:
#: 判据刻意**不是**"某一行长得像正文"，而是"**三段式成对回来了**"：
#: `陈述：` 行紧跟（跳过空行）`依据：` 行，或出现 E③ 强制的 `依据编号：` 行。
#: 单行不算 —— 否则收敛容段里写一句"陈述：胡说"就会把整节截断（实测反噬：
#: `TestFormatCriteria::test_quarantine_section_is_out_of_scope_for_shape_rules` 红）。
_BODY_RESUME_STATEMENT = STATEMENT_LINE_RE
_BODY_RESUME_QUOTE = QUOTE_PREFIX_RE
_BODY_RESUME_BASIS = BASIS_LINE_RE


def _is_body_resume(lines: List[Tuple[int, int, str]], index: int) -> bool:
    """第 `index` 行是不是"正文三段式回来了"（C-06 的哨兵）

    - `陈述：…` 行 + 紧跟（跳过空行）的 `依据：…` 行 ⇒ **是**（提示词强制的成对结构）；
    - `依据编号：…` 行 ⇒ **是**（E③ 强制的末行）；
    - 其余一律**不是**。容器里写的散句、单个 `矛盾：`/`结论：` 行都不算 ——
      与前端同名同义（`CITATION_CONTRACT.outOfSourceBodyResume*`）。
    """
    line = lines[index][2]
    if _BODY_RESUME_STATEMENT.match(line):
        for probe in range(index + 1, len(lines)):
            candidate = lines[probe][2]
            if not _strip_edges(candidate):
                continue
            return bool(_BODY_RESUME_QUOTE.match(candidate))
        return False
    return bool(_BODY_RESUME_BASIS.match(line))


def _line_spans(text: str) -> List[Tuple[int, int, str]]:
    """按 `\\n` 切行 → `[(start, end, line), …]`（`line` **不含**行尾 `\\n`）

    ⚠️ 只认 `\\n`（2026-11-23 为了对齐前端 `split('\\n')` 刻意改的）：

    原来用 `str.splitlines(keepends=True)`，它把 `\\r`、`\\v`、`\\f`、`\\u2028`、`\\x1c`
    都当换行，而前端镜像是 `text.split('\\n')` ⇒ 含**裸 `\\r`** 的答案两端算出的段界不同。

    ⚠️ 2026-11-26：**不**在这里补认 `\\r`（那又变成两套分行）。裸 `\\r` 由判据入口的
    `normalize_for_audit` 归一成 `\\n`，所以本函数收到的**已经是归一后的文本**；
    直接调用本函数时请先自行归一（`_out_of_source_spans` 已经在入口做了）。
    同一个模块里**只有这一套分行**：`audit_answer_format` 也用它（原来是 `splitlines()`，
    与这里两套分行 —— 归一时必须一起改，见 `audit_answer_format` 的说明）。
    """
    spans: List[Tuple[int, int, str]] = []
    pos = 0
    size = len(text)
    while pos < size:
        newline = text.find("\n", pos)
        end = size if newline < 0 else newline + 1
        spans.append((pos, end, text[pos:end].rstrip("\n")))
        pos = end
    return spans


def _out_of_source_spans(answer: str) -> List[Tuple[int, int]]:
    """答案里**所有**「资料外补充」节的 `[start, end)` 区间（按出现顺序）

    段尾 = 下列三者中**最早**出现的边界：

    1. 下一行 1–2 级 Markdown 标题（`^ {0,3}#{1,2}[ \\t]`）—— 与改造前一致；
       `###` 及以下属于这一节的小标题，不截断；
    2. 下一行触发「正文恢复」哨兵（`_is_body_resume`：`陈述：`+`依据：` 成对、或
       `依据编号：`）—— C-06 的修法；
    3. 文末。

    ## 为什么只有**一个**段尾（试过拆成"剥离用贪心 / 分母用保守"，反而更糟）

    拆开之后"违约段在中间 + 正文在它后面"会让剥离侧把段后正文一起作废
    （`cited` 偏少、`answer_grounded` 偏 false），而"该节在**开头**"这种形态直接崩：
    贪心段尾 = 文末 ⇒ 整段答案被当容器，连正文里那条 `[1]` 都算进"节内出现 `[n]`"
    ⇒ 整份答案被判违约（fixture `section_at_start` 实测）。所以两个用途共用同一段尾，
    靠**哨兵够强**（成对结构而不是单行）来同时满足"容器语义"与"别吞正文"。

    ## 为什么**不**选「限定该节的最大跨度」（C-06 的另一条候选）

    任何写死的字数/行数上限都没有依据：合规的收纳段可以很长（模型补充一大段），
    截一半会让"这一节的句子"泄漏回分母（这次要修的那个 bug 的另一半）；而"取到文末但
    不吞正文"在 Markdown 层面做不到 —— 段后没有标题时，"节内容"与"正文"之间唯一的
    区别就是正文那套**成对的**结构化行首前缀。

    ## 标题级别：`###` 不认（刻意）

    只认**逐字以 `RAG_OUT_OF_SOURCE_SECTION_HEADING` 开头**的行（允许前后空白）。
    `### 资料外补充（不来自笔记）` 与 `##资料外补充（没有空格）` 都**不算**这一节 ——
    那是模型的格式违约（提示词第 9 条指定的就是 `##` 两级），`out_of_source_present`
    会如实报 `False`。不做模糊匹配的理由：正文里正常提到"资料外补充"四个字时
    不该被整段删掉。今天的暴露面：真库 12 轮 `qa_turns.answer` 里这一节出现 **0 次**
    （`file:...?mode=ro` 实测），所以先按"严格"落地，等有真样本再谈放宽（标 **待证**）。
    ⚠️ 入口先 `normalize_for_audit`（`\\r\\n` / 裸 `\\r` → `\\n`）：区间偏移按**归一后**的
    文本算，因此调用方拿到的 `text[start:end]` 与 `_remove_spans` 用的是同一份坐标系。
    2026-11-26 之前裸 `\\r` 的答案根本定位不到这一节 —— 那是"洗白通道"，见
    `normalize_line_endings`。
    """
    if not answer:
        return []
    text = normalize_for_audit(answer)
    lines = _line_spans(text)
    spans: List[Tuple[int, int]] = []
    index = 0
    while index < len(lines):
        start = lines[index][0]
        if not _strip_heading_noise(lines[index][2]).startswith(RAG_OUT_OF_SOURCE_SECTION_HEADING):
            index += 1
            continue
        end = len(text)
        probe = index + 1
        while probe < len(lines):
            candidate = lines[probe][2]
            if _HEADING_H1_H2_RE.match(candidate) or _is_body_resume(lines, probe):
                end = lines[probe][0]
                break
            probe += 1
        spans.append((start, end))
        # 段尾那一行自己可能是下一节的标题 ⇒ 从它继续扫（+1 会漏掉相邻的两节）
        index = probe if end < len(text) else len(lines)
    return spans


def _remove_spans(text: str, spans: Sequence[Tuple[int, int]]) -> str:
    """把若干 `[start, end)` 区间从 `text` 里摘掉（区间外的字符原样保留）"""
    if not spans:
        return text
    parts: List[str] = []
    cursor = 0
    for start, end in spans:
        if start > cursor:
            parts.append(text[cursor:start])
        cursor = max(cursor, end)
    parts.append(text[cursor:])
    return "".join(parts)


def find_out_of_source_section(answer: Optional[str]) -> OutOfSourceSection:
    """E② 判据：定位「## 资料外补充（不来自笔记）」这一节并判定是否该剥离

    判据（提示词原文）：「该节内不得出现任何 `[n]`」「系统会识别这一节并整段剥离/标注」。
    于是：**段内出现任何 `[n]` ⇒ 整段剥离**（`stripped=True`），否则原样保留。

    ⚠️ 2026-11-23：答案里可以有**多节**（模型写了两遍）。`present` / `contains_citation_mark`
    / `stripped` 是**全体聚合**（任一节有 `[n]` ⇒ `stripped=True`），`stripped_chars` 是
    被剥各节长度之和，`text` 是被剥各节按出现顺序用 `\\n` 拼起来（供 `out_of_source_invalid_refs`
    按顺序取编号）。改造前只认第一节，第二节里的 `[n]` 会冒充正文引用。
    """
    text = normalize_for_audit(answer or "")
    spans = _out_of_source_spans(text)
    if not spans:
        return OutOfSourceSection(present=False, contains_citation_mark=False, stripped=False, stripped_chars=0)

    marked = [(start, end) for start, end in spans if _has_mark(text[start:end])]
    return OutOfSourceSection(
        present=True,
        contains_citation_mark=bool(marked),
        stripped=bool(marked),
        stripped_chars=sum(end - start for start, end in marked),
        text="\n".join(text[start:end] for start, end in marked),
    )


def strip_out_of_source_section(answer: Optional[str]) -> str:
    """把**违约**收纳段（段内出现 `[n]` 的那几节）从被测文本里摘掉（未命中时原样返回）

    ⚠️ 这是「剥离」（E② 判据），**不是**「排除」：合规的收纳段（段内没有 `[n]`）
    在这里原样保留 —— 它是提示词授权的容器，剥离它是一个**判据**，不能顺手改。
    覆盖率分母用的是 `exclude_out_of_source_sections`（无条件排除），两件事见模块说明。

    段尾与排除共用 `_out_of_source_spans`（下一个 1–2 级标题 / 正文恢复哨兵 / 文末）。

    ⚠️ 只用于"这次判定看什么"，不要用它改已展示/已落库的答案 ——
    理由见模块说明「E② 为什么只能在流结束后判」。
    """
    text = normalize_for_audit(answer or "")
    spans = _out_of_source_spans(text)
    marked = [(start, end) for start, end in spans if _has_mark(text[start:end])]
    return _remove_spans(text, marked)


def exclude_out_of_source_sections(answer: Optional[str]) -> str:
    """把**所有**「资料外补充」节从**覆盖率的分母文本**里排除（**无条件**，不看段内有没有 `[n]`）

    这是 2026-11-23 主人批准项 ①：这一节本来就不该被核引用，也就不该参与"引用密度"
    的计算。它与 `strip_out_of_source_section` 的区别（**别混成一件**）：

    | 操作 | 判据 | 影响谁 | 为什么 |
    |---|---|---|---|
    | **剥离** `strip_out_of_source_section` | 段内**有** `[n]` 才摘 | `cited` / `cited_count` / `answer_grounded` 的左半 | 那是模型的**违约收纳**，必须整段作废 |
    | **排除** 本函数 | **无条件**摘 | 只影响覆盖率的**分母与分子**（`sentence_count` / `cited_sentence_count`） | 合规收纳段不是"没标引用的断言"，不该稀释引用密度 |

    两者共用同一段界，因此对 `[n]` 的处理**恒等**：
    `citation_marks(strip(…)) == citation_marks(exclude(…))`（有标记的节两边都摘，
    没标记的节里本来也没有 `[n]`）⇒ `cited_count` / `invalid_refs` 不受本次改动影响，
    变的只有分母里的**句子**。用例：`TestCoverageDenominator::test_exclusion_is_not_stripping`。

    ⚠️ 返回的是"这次判定的输入"，**不是**展示文本，也**不**落库。
    """
    text = normalize_for_audit(answer or "")
    return _remove_spans(text, _out_of_source_spans(text))


def audit_citation(answer: Optional[str], source_count: int) -> CitationAudit:
    """算出一轮答案的引用审计（覆盖全部判据，零 IO）

    Args:
        answer: 答案正文（`None` / 空串都按「没有任何引用」处理）
        source_count: 本轮 sources 条数（`N`）。≤0 时任何 `[n]` 都算越界 ——
            这正是「检索到 0 条却引用了 [1]」的形态

    E② 的三半（C-03 之后 + 2026-11-23 的覆盖率门槛）：

    - **`invalid_refs`** 在**剥离前**的原文上算 —— 剥离是为了"违约收纳段里的引用不算
      正文引用"，它不该把越界引用从证据里删掉；
    - **`answer_grounded`** 是合取：正文（剥离**后**）至少一条 `[n]` **且**整段答案
      （剥离**前**）没有越界编号 **且** 覆盖率（**排除收纳节后**）`≥ MIN_CITED_COVERAGE`
      —— 三半各防一个方向（见模块说明）；
    - **软信号**（`coverage` / `sentence_count` / `cited_*_sentence_count` /
      `cited_count`）在**被测文本**上算：`cited_count` 与 `cited` 用**剥离**后的文本
      （E② 的本意：收纳段不许冒充正文引用），覆盖率的三项用**排除**后的文本
      （2026-11-23 批准项 ①：合规收纳段不许稀释引用密度）。两者对 `[n]` 的处理恒等，
      只有分母里的**句子**不同 —— 见模块说明「分母排除 vs 剥离」。

    **分母为 0 的处理**（2026-11-23，写进契约）：没有断言句时 `coverage` 报 `0.0`，
    但门槛**不适用**（`coverage_applicable=False`、`low_coverage=False`）——
    "0/0" 既不是"覆盖率为零"，也不该被记成"0 < 0.5 所以不合格"。
    这种答案的 `answer_grounded` 仍然是 `False`，但**归因**是第 ① 半
    （被测文本里连一条 `[n]` 都没有：纯标点/空文本里不可能有引用标记），
    从 `cited_count == 0` 且 `low_coverage is False` 就能看出来。

    被剥段落里出现过的越界编号单独记进 `out_of_source_invalid_refs`，
    于是"发生了什么"不再只等于 `stripped_chars` 的一个数字。

    ⚠️ **本次改动（2026-11-23 批准项 ①）改变的只有分母**：`sentence_count` /
    `cited_sentence_count` / `uncited_sentence_count` / `coverage` 现在按
    `exclude_out_of_source_sections(raw)` 算 —— 也就是「资料外补充」整节（不论段内
    有没有 `[n]`）**不进分母**。`invalid_refs`（剥离前）、`cited_count`（剥离后）、
    `out_of_source_*` 三项、`coverage_applicable` / `low_coverage` 的口径**都没变**。

    ⚠️ **2026-11-26 的三处归一**（都在入口，不改上面任何一个口径）：

    1. 换行归一（`normalize_for_audit`）：`\\r\\n` / 裸 `\\r` 与 `\\n` **逐字段等价**。
       原来裸 `\\r` 的答案里收纳段"不存在" ⇒ 正文一句不标也能判 `grounded=True`
       （`_agenttmp/x3/launder_probe.py` 实测），现在这条洗白通道关闭。
    2. 首尾空白用显式字符集（`_strip_edges`）：与 TS 的 `.trim()` 集合逐字对齐。
    3. 引用标记的识别器放宽（`CITATION_MARK_RE`）：`[1,2]` / `［1］` / `【1】` 都算"标了"，
       归因另记 `format_only`（见下）。**"正文必须有标记"这条判据本身没有放宽**：
       仍然要求 `measured_marks` 非空。

    `format_only` 是**归因读数**，不参与三半判定：为 True 表示"正文里的标记全部
    不是规范写法（`[n]` 之外的形态），靠识别器才认出来"。2026-11-26 之前这一格
    被记成 `coverage=0` + `low_coverage=True`（"标得太稀"），事实是"格式不同"。
    """
    raw = normalize_for_audit(answer or "")
    section = find_out_of_source_section(raw)
    measured = strip_out_of_source_section(raw)
    #: 覆盖率（分母/分子）的文本：**无条件**排除收纳节（批准项 ①）。
    #: 与 `measured` 的区别只可能在"合规（无 `[n]`）的节"上 —— 那类节里没有标记，
    #: 所以 `citation_marks(counted) == citation_marks(measured)` 恒成立。
    counted = exclude_out_of_source_sections(raw)
    total = max(0, int(source_count))

    # ── 硬信号：`invalid_refs` 按剥离前算（C-03）──────────────────────────
    raw_marks = citation_marks(raw)
    invalid = [n for n in raw_marks if not (1 <= n <= total)]

    # ── 软信号：剥离后（E② 的本意；`cited_source_indexes` 同口径）────────
    measured_marks = citation_marks(measured)
    cited = {n for n in measured_marks if 1 <= n <= total}

    sentences = split_sentences(counted)
    with_citation = sum(1 for s in sentences if _has_mark(s))
    # 分母为 0 ⇒ 报 0.0（"没有分母"），门槛不适用 —— 不把 0/0 记成"覆盖率 0"。
    coverage = (with_citation / len(sentences)) if sentences else 0.0
    coverage_applicable = bool(sentences)
    low_coverage = coverage_applicable and coverage < MIN_CITED_COVERAGE

    # ── 归因读数：正文里的标记是不是**规范写法** ──────────────────────
    # 口径 = 剥离后的被测文本（与 `answer_grounded` 的左半同一份文本）：
    # 正文里**一条规范 `[n]` 都没有**、却有能认出来的标记 ⇒ 这一轮是"写法不同"，
    # 不是"没标"，更不该被记成"标得太稀"。
    body_styles = _marks_with_style(measured)
    format_only = bool(body_styles) and not any(canonical for _numbers, canonical in body_styles)

    # 被剥掉的段落里的越界编号（未剥离 ⇒ 没有"被剥掉的段落" ⇒ 空）
    section_invalid = [n for n in citation_marks(section.text) if not (1 <= n <= total)] if section.stripped else []

    return CitationAudit(
        coverage=coverage,
        invalid_refs=invalid,
        cited_count=len(cited),
        source_count=total,
        sentence_count=len(sentences),
        # 分子 / 分母逐项报出（`sentence_count == cited + uncited`，用例钉死）
        cited_sentence_count=with_citation,
        uncited_sentence_count=len(sentences) - with_citation,
        # 判据（A2 的 `answer_grounded`）：**正文里**至少一条 `[n]`，**整段答案里**
        # 没有越界编号，且**正文的覆盖率**过门槛。三半各防一个方向
        # （见模块说明「E② 剥离改什么、不改什么」+「覆盖率门槛」）：
        # - ① 用剥离后的 `measured_marks`：收纳段不许给"有没有依据"充数；
        # - ② 用剥离前的 `invalid`：越界编号不许被剥离洗掉（C-03）；
        # - ③ 用剥离后的 `coverage`：一句 `[1]` 不许买通整段（2026-11-23 批准）。
        answer_grounded=bool(measured_marks) and not invalid and not low_coverage,
        coverage_applicable=coverage_applicable,
        low_coverage=low_coverage,
        format_only=format_only,
        out_of_source_present=section.present,
        out_of_source_stripped=section.stripped,
        stripped_chars=section.stripped_chars,
        out_of_source_invalid_refs=section_invalid,
    )


def strip_citation_marks(text: str) -> str:
    """剥掉文本里所有 `[n]` 引用标记（用于历史 assistant 消息，见 `qa_context`）

    ## 为什么要剥

    `[n]` 的命名空间是**本轮**的（`[1]` 指本轮第 1 条资料）。历史轮次的 `[n]`
    带进上下文后，模型可能沿用上一轮的编号 → 用户点击引用跳到**错误的段落**，
    而且这种错跳比"没有引用"更难被发现（`docs/ai-audit-2026-11.md` P1-13）。

    修法放在**代码**里而不是提示词里：提示词只能说"不要复用"，而剥掉之后
    结构上就不存在可复用的编号 —— 这与「A6 横幅由代码补而不靠模型自觉」同理。

    只删标记、不删句子：被删的 `[3]` 两侧的正文原样保留（`甲[3]乙` → `甲乙`）。
    """
    return CITATION_MARK_RE.sub("", text or "")


# ---------------------------------------------------------------------------
# B② 逐字引文校验：引文必须来自 sources[n] 的**原文区间**
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class QuoteCheck:
    """一条逐字引文的校验结果（纯数据，可 JSON 化）"""

    #: 引文声称的来源编号（1 基；无法解析时为 0）
    ref: int
    #: 引文原文（已去首尾空白；落库前请只取 `sample`）
    quote: str
    #: `ok` / `too_long` / `too_short` / `empty` / `not_in_source` /
    #: `degraded_ok` / `degraded_miss` / `degraded_truncated` / `degraded_no_text`
    status: str
    #: 判据通过（含降级通过）
    ok: bool
    #: 是否走了降级路径（退回 `relevant_text` 匹配）
    degraded: bool
    #: 降级原因：`no_range`（sources 缺 char_start/char_end）/ `no_original_text`（没读到原文）
    #: / `range_out_of_bounds`（区间越界，原文可能已变）
    degraded_reason: Optional[str] = None
    #: 只有折叠空白后才命中（Markdown 换行/缩进不算改写）
    normalized: bool = False

    @property
    def sample(self) -> str:
        """审计用的短样本（引文本身可能几十字，落库只留摘要）"""
        return _clip_sample(self.quote)

    def as_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "ref": self.ref,
            "quote": self.sample,
            "status": self.status,
            "ok": self.ok,
            "degraded": self.degraded,
        }
        if self.degraded_reason:
            payload["degraded_reason"] = self.degraded_reason
        if self.normalized:
            payload["normalized"] = True
        return payload


def extract_quotes(answer: Optional[str]) -> List[Tuple[int, str]]:
    """从答案里取出全部「依据：「…」[n]」→ `[(n, quote), …]`

    只认提示词规定的形状（B 段三段式）。取不到就是"模型没按格式写"，
    由 `audit_answer_format` 的 B① 报告 —— 这里不猜。
    """
    return [(int(m.group(2)), m.group(1).strip()) for m in QUOTE_LINE_RE.finditer(answer or "")]


def check_quote(
    quote: str,
    source: Mapping[str, Any],
    original_text: Optional[str] = None,
    *,
    ref: int = 0,
    max_chars: int = QUOTE_MAX_CHARS,
    min_chars: int = MIN_QUOTE_CHARS,
) -> QuoteCheck:
    """判一条引文是否合规（B②：`min_chars` ≤ 长度 ≤ `max_chars` **且** 是原文的连续子串）

    Args:
        quote: 模型写的引文
        source: 一条 `sources[i]`（`chunks.char_start/char_end` / `relevant_text`）
        original_text: 该来源笔记的**原文**（`clean.md` 全文）。`None` ⇒ 降级
        ref: 来源编号（1 基），只用于审计
        max_chars: 引文上限，默认 `QUOTE_MAX_CHARS`
        min_chars: 引文下限（**去空白后**计），默认 `MIN_QUOTE_CHARS`

    ## 判定顺序（顺序本身就是判据，别调）

    1. 空引文 → `empty`；
    2. 超过 `max_chars` → `too_long`（与"是否来自原文"无关，先判长度）；
    3. 去空白后不足 `min_chars` → `too_short`（C-08：长度是**主判据**的一半，
       **不走降级、也绝不通过** —— 一个 1 字引文在任何 200 字摘要里都能命中）；
    4. 有可用区间 → `quote ⊆ 原文[char_start:char_end]`，命中 `ok` / 未命中 `not_in_source`；
    5. 区间不可用 → 退回 `relevant_text`：命中 `degraded_ok`、未命中
       `degraded_truncated`（摘要顶到 `RELEVANT_TEXT_LIMIT`，可能被截掉了）或 `degraded_miss`。

    **降级永远带 `degraded=True`**：它可能通过，但绝不会被静默当成"校验过"。

    ## `too_short` 为什么 `degraded=False`（C-08 的取舍，写给下一个改这条的人）

    `degraded` 的口径是"**基准缺失**"（没区间 / 没原文 / 区间越界），它的计数用来回答
    "这一轮有多少条引文其实没被真正核对过"。引文太短与基准无关 —— 就算原文在手也
    判不了任何东西 —— 所以它进 `too_short` 这个**独立**计数（`QuoteAudit.too_short`），
    并计入 `failed`：**不计为通过**。这与 `too_long` 对称（长度判据一律主判据处理）。
    如果将来产品希望"太短 ⇒ 既不算通过也不算编造"，改动是这一行加 `degraded=True`
    并同步 `QuoteAudit` 的说明，而不是在调用方过滤。
    """
    text = (quote or "").strip()
    if not text:
        return QuoteCheck(ref=ref, quote="", status="empty", ok=False, degraded=False)
    if len(text) > int(max_chars):
        return QuoteCheck(ref=ref, quote=text, status="too_long", ok=False, degraded=False)
    if len(_squash_ws(text)) < int(min_chars):
        return QuoteCheck(ref=ref, quote=text, status="too_short", ok=False, degraded=False)

    start = source.get("char_start")
    end = source.get("char_end")
    reason: Optional[str] = None
    region: Optional[str] = None
    if not isinstance(start, int) or not isinstance(end, int):
        reason = "no_range"
    elif original_text is None:
        reason = "no_original_text"
    elif start < 0 or end <= start or end > len(original_text):
        # 原文与索引不同步（清洗重跑/版本回滚）时不要把合规引文判成编造
        reason = "range_out_of_bounds"
    else:
        region = original_text[start:end]

    if region is not None:
        if text in region:
            return QuoteCheck(ref=ref, quote=text, status="ok", ok=True, degraded=False)
        if _squash_ws(text) in _squash_ws(region):
            return QuoteCheck(ref=ref, quote=text, status="ok", ok=True, degraded=False, normalized=True)
        return QuoteCheck(ref=ref, quote=text, status="not_in_source", ok=False, degraded=False)

    relevant = str(source.get("relevant_text") or "")
    if not relevant:
        return QuoteCheck(
            ref=ref, quote=text, status="degraded_no_text", ok=False, degraded=True, degraded_reason=reason
        )
    if text in relevant:
        return QuoteCheck(ref=ref, quote=text, status="degraded_ok", ok=True, degraded=True, degraded_reason=reason)
    if _squash_ws(text) in _squash_ws(relevant):
        return QuoteCheck(
            ref=ref, quote=text, status="degraded_ok", ok=True, degraded=True, degraded_reason=reason, normalized=True
        )
    # 摘要是否已经顶到截断长度：顶到了就可能只是"没显示出来"，不能报成编造
    if len(relevant) >= RELEVANT_TEXT_LIMIT:
        return QuoteCheck(
            ref=ref, quote=text, status="degraded_truncated", ok=False, degraded=True, degraded_reason=reason
        )
    return QuoteCheck(ref=ref, quote=text, status="degraded_miss", ok=False, degraded=True, degraded_reason=reason)


@dataclass(frozen=True)
class QuoteAudit:
    """一轮答案里全部逐字引文的校验汇总（B② 的落地形状）"""

    #: 解析到的引文条数
    total: int
    #: 通过条数（含降级通过）
    passed: int
    #: 不合格条数
    failed: int
    #: 其中走了降级路径的条数（**不许静默当通过**，所以单独计数）
    degraded: int
    #: 超长条数（B② 的前半个判据）
    too_long: int
    #: 超短条数（`MIN_QUOTE_CHARS` 以下，C-08）。与 `too_long` 对称：都计入 `failed`
    too_short: int
    #: 不合格明细（最多保留前 10 条，避免把整段答案塞进 JSON）
    failures: List[Dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "total": self.total,
            "passed": self.passed,
            "failed": self.failed,
            "degraded": self.degraded,
            "too_long": self.too_long,
            "too_short": self.too_short,
            "failures": list(self.failures),
        }


def audit_quotes(
    answer: Optional[str],
    sources: Sequence[Mapping[str, Any]],
    originals: Optional[Mapping[str, str]] = None,
) -> QuoteAudit:
    """校验答案里**全部**「依据：「…」[n]」引文（B② 的唯一入口）

    Args:
        answer: 完整答案（流结束后调用；见模块说明的时序约束）
        sources: 本轮 `sources`（`sources[n-1]` 对应 `[n]`）
        originals: `note_id -> 原文`（`clean.md` 全文）。缺失的笔记走降级路径

    `originals=None` 不是"没有原文"，而是"调用方没提供" —— 两者都走降级，
    但都会被 `degraded` 计数，不会静默算通过。
    """
    checks: List[QuoteCheck] = []
    texts = originals or {}
    for ref, quote in extract_quotes(answer):
        if not (1 <= ref <= len(sources)):
            # 编号本身越界（A① 会单独统计）：这里既不是"编造"也不是"降级"，
            # 而是"引用了一个不存在的来源"，所以不标 degraded —— 否则会污染
            # `degraded` 这个"校验基准缺失"的计数。
            checks.append(QuoteCheck(ref=ref, quote=quote, status="ref_out_of_range", ok=False, degraded=False))
            continue
        source: Mapping[str, Any] = sources[ref - 1] or {}
        note_id = source.get("note_id") if isinstance(source, Mapping) else None
        original = texts.get(note_id) if note_id else None
        checks.append(check_quote(quote, source, original, ref=ref))

    failures = [c.as_dict() for c in checks if not c.ok]
    return QuoteAudit(
        total=len(checks),
        passed=sum(1 for c in checks if c.ok),
        failed=len(failures),
        degraded=sum(1 for c in checks if c.degraded),
        too_long=sum(1 for c in checks if c.status == "too_long"),
        too_short=sum(1 for c in checks if c.status == "too_short"),
        failures=failures[:10],
    )


# ---------------------------------------------------------------------------
# A–E 的**格式合规**审计（B① / C① / D① / D② / E① / E③）
#
# 判据全部是纯文本规则 —— 因此可以为每一条写出"喂违规答案必须被抓到"的用例，
# 而不是再在注释里许愿一次。结论是 **advisory**：只进 `citation_audit`，
# 不改 `answer_grounded`、不拦答案（判据是"格式违约"，不是"内容错"）。
# ---------------------------------------------------------------------------

#: 规则名（**落库的键，不能改名**；前端/报表按名统计）
RULE_B1 = "b1_statement_quote_parity"
RULE_C1 = "c1_refusal_three_lines"
RULE_D1 = "d1_contradiction_needs_two_sources"
RULE_D2 = "d2_premise_line_is_greppable"
RULE_E1 = "e1_inference_not_in_statement"
RULE_E3 = "e3_basis_line_matches_body"


@dataclass(frozen=True)
class FormatAudit:
    """A–E 格式判据的违约集合（键 = 规则名，值 = 具体问题）"""

    #: 规则名 -> 问题描述（同一规则可有多条）
    violations: Dict[str, List[str]] = field(default_factory=dict)
    #: 本次实际适用的规则（不适用 ≠ 通过：例如拒答三行只在出现「无法回答」时适用）
    applied: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.violations

    def as_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "applied": list(self.applied),
            "violations": {k: list(v) for k, v in self.violations.items()},
        }


def _add(violations: Dict[str, List[str]], rule: str, message: str) -> None:
    violations.setdefault(rule, []).append(message)


def audit_answer_format(answer: Optional[str], source_count: int) -> FormatAudit:
    """A–E 格式判据（B①/C①/D①/D②/E①/E③）的唯一实现

    Args:
        answer: 完整答案
        source_count: 本轮 sources 条数（`N`）。D① 只接受 `1..N` 的编号

    被测文本 = `strip_out_of_source_section(answer)`：违约收纳段是"收容容器"，
    它内部本来就不该参与正文的形状判定（否则模型把违规引文放进去等于两头都不判）。

    ⚠️ 2026-11-23：这里改用 `exclude_out_of_source_sections`（**无条件**排除，与剥离同一段界）。
    理由：**合规**的收纳段（段内没有 `[n]`）同样是容器，它留在被测文本里会参与 E③ 的
    "末行必须是「依据编号：」"、B① 的陈述/依据行计数 —— 一段合规答案把补充段写在末尾，
    就会被 E③ 判成"缺末行"（假红，且把审计统计污染成"模型一直不守格式"）。
    剥离判据本身没动（见 `strip_out_of_source_section` 的说明）。

    ⚠️ 2026-11-26：分行改用 `_line_spans`（**只认 `\n`**），不再用 `text.splitlines()`。
    原来同一个模块里有两套分行：`_line_spans` 只认 `\n`，而这里 `splitlines()` 还认
    `\r` / `\v` / `\f` / `\u2028` / `\x1c` ⇒ 含裸 `\r` 的答案，段界（剥离）与行界
    （格式判定）互相矛盾。现在裸 `\r` 在入口就被归一成 `\n`，
    **段界与行界是同一套模型**（`test_format_audit_uses_the_same_line_model` 钉住）。
    """
    text = exclude_out_of_source_sections(answer)
    total = max(0, int(source_count))
    # 行界与段界同一套模型：`exclude_out_of_source_sections` 已在入口归一行尾，
    # 这里再用同一个 `_line_spans`（只认 `\n`）切行 —— 不再有第二套分行。
    lines = [line for _start, _end, line in _line_spans(text)]
    violations: Dict[str, List[str]] = {}
    applied: List[str] = []

    # A–E 的五段硬规则只对**有据分支**生效（无据 / 通用知识分支是另一套提示词，
    # 本来就不许写三段式与引用）。不在这里短路的话，每一轮无据回答都会被记成
    # "格式违约"，把审计统计污染成"模型一直不守格式"。
    if total <= 0:
        return FormatAudit(violations={}, applied=[])

    # ── C① 三行拒答 ───────────────────────────────────────────────────
    #
    # 先判 C①：拒答形态**只有三行**（提示词："只输出下面三行，不要输出别的"），
    # 因此 B①/E③（三段式与末行「依据编号：」）在拒答上不适用 ——
    # 不先算这一位，一段完全合规的拒答会被 E③ 判成"缺末行"（假红）。
    has_refusal = bool(REFUSAL_CONCLUSION_RE.search(text))
    has_parts = bool(REFUSAL_MISSING_RE.search(text)) or bool(REFUSAL_PRESENT_RE.search(text))
    if has_refusal or has_parts:
        applied.append(RULE_C1)
    if has_refusal:
        if not REFUSAL_MISSING_RE.search(text):
            _add(violations, RULE_C1, "拒答缺「缺少：…」行")
        if not REFUSAL_PRESENT_RE.search(text):
            _add(violations, RULE_C1, "拒答缺「资料实际包含：…」行")
    elif has_parts:
        _add(violations, RULE_C1, "写了「缺少：」/「资料实际包含：」但没有「结论：无法回答」行（不是行首单行）")
    elif "无法回答" in text:
        _add(violations, RULE_C1, "「无法回答」没有出现在行首「结论：」行上")

    # ── B① 陈述行数 == 引文行数 ────────────────────────────────────────
    statement_lines = [ln for ln in lines if STATEMENT_LINE_RE.match(ln)]
    quote_lines = [ln for ln in lines if QUOTE_PREFIX_RE.match(ln)]
    if not has_refusal and (statement_lines or quote_lines):
        applied.append(RULE_B1)
        if len(statement_lines) != len(quote_lines):
            _add(
                violations,
                RULE_B1,
                f"陈述行 {len(statement_lines)} 行 / 依据行 {len(quote_lines)} 行（必须一一对应）",
            )
        # 「依据：」行必须能被 B② 解析出引文与编号，否则那一行等于没给依据
        for line in quote_lines:
            if not QUOTE_LINE_RE.search(line):
                _add(violations, RULE_B1, f"依据行缺少「…」[n] 形状：{_clip_sample(line)}")

    # ── D① 「矛盾：」行须含 ≥2 个**不同**合法 [n] ─────────────────────
    contradiction_lines = list(CONTRADICTION_LINE_RE.finditer(text))
    if contradiction_lines:
        applied.append(RULE_D1)
        for match in contradiction_lines:
            nums = {n for n in citation_marks(match.group(1) or "") if 1 <= n <= total}
            if len(nums) < 2:
                _add(
                    violations,
                    RULE_D1,
                    f"矛盾行只有 {len(nums)} 个不同合法编号（{_clip_sample(match.group(0))}）",
                )

    # ── D② 「前提不成立：」可正则定位 ─────────────────────────────────
    if "前提不成立" in text:
        applied.append(RULE_D2)
        if not PREMISE_LINE_RE.search(text):
            _add(violations, RULE_D2, "「前提不成立」不在行首（不可被正则定位）")

    # ── E① 「（推断）」不得在陈述/结论行、也不得作末句 ─────────────────
    if INFERENCE_MARK in text:
        applied.append(RULE_E1)
        for line in lines:
            if INFERENCE_MARK in line and (STATEMENT_LINE_RE.match(line) or CONCLUSION_LINE_RE.match(line)):
                _add(violations, RULE_E1, f"推断出现在陈述/结论行：{_clip_sample(line)}")
        tail = next((ln for ln in reversed(lines) if _strip_edges(ln)), "")
        if INFERENCE_MARK in tail:
            _add(violations, RULE_E1, "推断是回答的最后一句")

    # ── E③ 末行「依据编号：」集合 == 正文引用集合 ─────────────────────
    # 拒答形态不适用（见上面 C① 的说明）。
    non_empty_indexes = [i for i, ln in enumerate(lines) if _strip_edges(ln)]
    if non_empty_indexes and not has_refusal:
        last = lines[non_empty_indexes[-1]]
        basis = BASIS_LINE_RE.match(_strip_edges(last))
        applied.append(RULE_E3)
        if not basis:
            _add(violations, RULE_E3, f"末行不是「依据编号：…」：{_clip_sample(last)}")
        else:
            declared = set(citation_marks(basis.group(1) or ""))
            body = "\n".join(lines[i] for i in non_empty_indexes[:-1])
            used = set(citation_marks(body))
            if declared != used:
                _add(
                    violations,
                    RULE_E3,
                    f"末行编号 {sorted(declared)} != 正文引用 {sorted(used)}",
                )

    return FormatAudit(violations=violations, applied=applied)
