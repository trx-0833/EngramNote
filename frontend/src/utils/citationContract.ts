/**
 * @file 引用契约（D3 跨端单一来源，**前端侧**）
 *
 * ## 为什么这文件存在
 *
 * 改造前「什么算合格的引用」有三套互不相干的定义（`docs/ai-audit-2026-11.md` P1-12 / G5）：
 *
 * | 位置 | 判据 |
 * |---|---|
 * | 本文件（原 `pages/QA.tsx:107-131`） | 越界编号 + 覆盖率，阈值 `0.5`，分句正则 `/[。！？!?\\n]+/` |
 * | 后端提示词（v2） | 散文式要求「每个结论后面用 [编号] 标注」 |
 * | 后端流式提示词 | 只说「**可**引用参考资料中的原文」 |
 *
 * 于是产品一边告警「引用不合格」、一边不要求引用：真库 10 条答案的覆盖率是
 * 9.1/7.7/0/18.2/0/3.2/0/0/18.2/10.5 % ⇒ **10/10 全部弹黄条**，而
 * `QA.tsx:1182-1183` 的注释自称「正常答案误报 0」—— 实现违反了自己的验收标准。
 *
 * ## 与后端的关系（双向镜像，改一边就等于改契约）
 *
 * 后端镜像：`backend/app/services/citation_contract.py`
 *
 * 两端**必须同判据**：同一段 `answer` + 同一个 `source_count` ⇒ 同一个结论。
 * 后端那份负责落库（`qa_turns.citation_audit`）与 SSE 下发（`answer_grounded`），
 * 本文件负责渲染（四道校验 + 两条横幅），以及**历史轮次的重算**
 * （历史轮次的 `meta` 已经不在手上，只能按同一契约现算 —— 这正是"刷新不丢"的实现方式）。
 *
 * ## 判据（纯规则，零 LLM）
 *
 * | 项 | 定义 |
 * |---|---|
 * | 引用标记 | 识别器 `markSource`：`[1]` / `[1,2]` / `[1, 2]` / `［1］` / `【1】`，合并写法展开成多个整数 |
 * | 越界 | `n` 不在 `1..N`（`N` = 本轮 sources 条数） |
 * | 分句 | 按 `。！？!?\\n` 切分，去空串 |
 * | 覆盖率 | 含至少一个引用标记的句子数 / 总句子数（分母 = 非空句数，**排除收纳节**） |
 * | 覆盖率门槛 | `coverage >= minCitedCoverage`（当前 **0.5**）；分母为 0 时**不适用** |
 * | `answerGrounded` | **正文里**至少一条 `[n]`，**且**整段答案没有越界编号，**且**覆盖率过门槛 |
 * | `formatOnly` | 正文的标记**全部**不是规范写法（靠识别器归一才认出来）—— **归因读数**，不参与上面三半 |
 * | E② 剥离 | `## 资料外补充（不来自笔记）` 段内出现任何 `[n]` ⇒ 整段从**被测文本**里摘掉 |
 * | E② 排除 | 同一节**无条件**排除出覆盖率的**分母**（不论段内有没有 `[n]`，2026-11-23 批准项 ①） |
 *
 * ### 判据入口的三处归一（2026-11-26 审计修，与后端同改）
 *
 * 三处都在**入口**，都不改已展示/已落库的答案：
 *
 * | # | 归一 | 前端 | 后端 | 关掉的漏洞 / 错账 |
 * |---|---|---|---|---|
 * | 1 | 换行：`\\r\\n`、裸 `\\r` → `\\n` | `normalizeLineEndings` | `normalize_line_endings` | 裸 `\\r` 的答案里收纳段"不存在" ⇒ 正文一句不标也判 `answerGrounded=true`（**P1 洗白通道**） |
 * | 2 | 首尾空白：显式字符集 | `edgeStripChars` / `stripEdges` | `CITATION_EDGE_STRIP_CHARS` / `_strip_edges` | `.trim()` 与 `str.strip()` 两套默认空白集 ⇒ 612 例语料 **110 例两端发散** |
 * | 3 | 标记写法：`［］`/`【】`/`[1,2]` 都认 | `markSource` / `marksWithStyle` | `CITATION_MARK_RE` / `_marks_with_style` | 换了写法的**正确**答案被判"没标"，且归因记成"标得太稀" |
 *
 * ⚠️ 三处都不许只改一边：后端 `test_edge_strip_chars_match_frontend_contract`（集合逐码点比对）、
 * `test_audit_citation_matches_the_shared_fixture` 与本文件读**同一份**
 * `citationContract.fixtures.json`，任一侧单方面改都红。
 * ⚠️ 归一**没有**放宽"正文必须有标记"这条判据：仍然要求剥离后的正文里有标记
 * （`answerGrounded` 的第一半），只是"标记长什么样"被认得更全。
 *
 * ### 覆盖率门槛（2026-11-23 批准，与后端同步）
 *
 * 改造前 `answerGrounded` 只看「有没有标 / 标得对不对」⇒ **一句 `[1]` + 19 句模型自己的话**
 * 也判 true。现在加第三半：**有引文的断言句 / 总断言句 ≥ `minCitedCoverage`**。
 *
 * - 分母就是 `coverage` 自己的分母（`splitSentences(excludeOutOfSourceSections(answer))`
 *   的非空句数），**不另造一套切句/统计**；
 * - **分母为 0** 时门槛**不适用**：`coverage` 的 `0` 是"没有分母"，不是"覆盖率为零"，
 *   所以 `coverageApplicable=false`、`lowCoverage=false`。这种答案**仍然**
 *   `answerGrounded=false`，但归因是最左那一半（被测文本里连一条 `[n]` 都没有）；
 * - 边界是 `>=`：`coverage === 0.5` **通过**（合规三段式正压在这个均衡点上）；
 * - ⚠️ **跨端契约**：改这个数字必须**同时改两处** —— 本文件的
 *   `CITATION_CONTRACT.minCitedCoverage` 与后端 `citation_contract.py` 的
 *   `MIN_CITED_COVERAGE` —— 并跑一条**差分用例**
 *   （`backend/tests/test_qa_prompt_contract.py::test_coverage_threshold_matches_frontend_contract`
 *   从后端常量反推本文件的数字；两边不一致就红）。
 *
 * ### 2026-11-23 批准项 ①：分母**排除**「资料外补充」整节（病根已修）
 *
 * 改造前只有"段内有 `[n]` 才剥离"这一条判据 ⇒ **合规**的收纳段（段内没有 `[n]`）留在
 * 被测文本里：它的句子进分母、却不带标记 ⇒ 合规三段式（2 句 / 1 句带标记 = 恰好 0.5）
 * 加一个 2 句的合规收纳段就成了 `1/4 = 0.25 < 0.5` ⇒ **合规答案被判"没有依据"**。
 * 现在覆盖率的分母与分子都按 `excludeOutOfSourceSections` 算；`lowCoverage` /
 * `coverageApplicable` 的口径一点没变。
 *
 * **排除 ≠ 剥离**（详见 `excludeOutOfSourceSections` 的注释）：
 * 剥离是有条件的判据（段内有 `[n]` 才作废，`outOfSourceStripped` 会因此为 true），
 * 排除是无条件的（只影响分母里的句子）。两者对 `[n]` 的处理恒等 ⇒
 * `cited` / `invalid` 不受影响。
 *
 * ### C-06（与后端同步修）：段尾不再"一路删到结尾"
 *
 * 段尾取三者最早：下一个 **1–2 级**标题 / 下一行以三段式结构前缀开头（正文恢复）/ 文末。
 * 改造前只认第一种 ⇒ 模型在段后用 `###`（或干脆不写标题）续写时，**段后全部正文与引用**
 * 被剔出被测文本，覆盖率在一条被截断的答案上算。
 *
 * ### E② 剥离改什么、不改什么（C-03，2026-11-22 复审修）
 *
 * 剥离只作用于 `cited`（"收纳段里的引用不算正文引用"）与 `outOfSource*` 那几个字段
 * （覆盖率的分母/分子由"排除"承担，两者对 `[n]` 恒等 ⇒ 剥离不再影响 `coverage` 的取值）。
 * 两条硬信号的口径：
 *
 * - `invalid` = **剥离前**全文的越界编号 —— 否则把 `[9]` 写进收纳段就等于删掉证据；
 * - `answerGrounded` = `正文（剥离后）有标注` **∧** `整段答案（剥离前）无越界编号`
 *   **∧** `覆盖率（排除收纳节后）过门槛` —— 三半各防一个方向（收纳段不许充数 /
 *   越界编号不许被洗掉 / 一句 `[1]` 不许买通整段）。
 *
 * 被剥段落里的越界编号单独记在 `outOfSourceInvalidRefs`。
 *
 * ⚠️ 与后端 `audit_citation` **逐项等价**：`invalid` ↔ `invalid_refs`、
 * `answerGrounded` ↔ `answer_grounded`（同一份文本口径）、
 * `coverage` / `sentenceCount` / `citedSentenceCount` / `uncitedSentenceCount` /
 * `coverageApplicable` / `lowCoverage` ↔ `coverage` / `sentence_count` /
 * `cited_sentence_count` / `uncited_sentence_count` / `coverage_applicable` / `low_coverage`、
 * `outOfSourceInvalidRefs` ↔ `out_of_source_invalid_refs`、
 * `outOfSourceHadInvalidRefs` ↔ `out_of_source_had_invalid_refs`。
 * 两端的**分行**只认 `\\n`，且裸 `\\r` 在判据入口就被归一成 `\\n`（2026-11-26）——
 * 否则"裸 `\\r` 的答案里收纳段不存在"会成为洗白通道（见 `normalizeLineEndings`）。
 *
 * ## 明确的不对称（不是漏抄）
 *
 * 后端还有两条本文件**没有**镜像的判据，原因都是"前端拿不到输入"：
 *
 * 1. B② 逐字引文校验（`check_quote` / `quotes`）：要拿 `原文[char_start:char_end]`
 *    比对，而前端只有偏移、没有原文 ⇒ 那一条只在后端算并落库；
 * 2. A–E 格式判据（`format`）：与渲染无关，只进审计。
 *
 * 本文件负责的是"同一段 `answer` + 同一个 `total` ⇒ 同一个 `answerGrounded / coverage`"，
 * 这几条（含 E② 剥离与覆盖率门槛）必须逐条等价。
 *
 * ## E② 的可见提示（2026-11-23：**已接界面**）
 *
 * `outOfSourceStripped` / `strippedChars` / `outOfSourceInvalidRefs` /
 * `outOfSourceHadInvalidRefs` 不只是判据层字段：`pages/QA.tsx` 的 `citationWarnings`
 * 已经渲染"这一段因为不来自资料被剥离（N 字）"，并在被剥段落里有过越界编号时
 * **额外**点明"其中含越界引用"（i18n `qa.citationOutOfSourceStripped` /
 * `qa.citationOutOfSourceStrippedWithInvalidRefs`）。只有 E② 上了界面 ——
 * 其余 6 条格式判据仍是 advisory，不上界面。
 */
import type { AnswerSource } from '../api/client';

/** 契约常量：改任何一个都必须同步 `backend/app/services/citation_contract.py` */
export const CITATION_CONTRACT = {
  /**
   * 引用标记的**识别器**（全局扫描；每次 `exec` 前用 `lastIndex` 复位，见下）。
   *
   * 与后端 `CITATION_MARK_RE` **逐字等价**：半角 `[1]`、全角 `［1］`、中文 `【1】`、
   * 合并写法 `[1,2]` / `[1, 2]` 都认（多编号在 `marks()` 里展开）。
   *
   * ⚠️ 三处刻意的严格（后端同款，理由见那段注释）：`[0-9]` 而不是 `\d`
   * （Python 的 `\d` 认 Unicode 数字、JS 不认）；空白容忍只用 `[ \t]`
   * 而**不用 `\s`**（Python 与 JS 的 `\s` 集合不一致 —— 正是本文件
   * `edgeStripChars` 要消灭的那条缝）。
   */
  markSource: '[\\[［【]([0-9]+(?:[ \\t]*[,，、][ \\t]*[0-9]+)*)[\\]］】]',
  /** 合并写法里的编号分隔符（与后端 `_MARK_SEPARATOR_RE` 逐字一致） */
  markSeparator: /[,，、]/,
  /**
   * 判据入口去首尾空白用的**显式字符集**（与后端 `CITATION_EDGE_STRIP_CHARS` 逐字一致）。
   *
   * ## 为什么不能用 `.trim()`
   *
   * `.trim()` 去的是 ECMAScript 的 `WhiteSpace + LineTerminator`；Python 的 `str.strip()`
   * 去的是 `isspace()` 为真的字符。两个集合**不是同一个**：
   *
   * | 字符 | `str.strip()`（Python） | `.trim()`（JS） |
   * |---|---|---|
   * | `\x1c`–`\x1f` | **去** | 不去 |
   * | `\ufeff` | **不去** | **去** |
   * | `\x85`（NEL） | 去 | 不去 |
   *
   * 2026-11-26 审计实测：612 例熔断语料 **110 例两端发散**，`'\ufeff'` 与 `'\x1c'`
   * 两族互为镜像（一端报 `sentenceCount=1 / lowCoverage=true`，另一端报 `0 / false`）。
   * 修法：两端都用**同一份显式集合**，JS 侧用 `replace` 而不是 `trim`。
   *
   * 集合 = ECMAScript `WhiteSpace + LineTerminator` 全集（`.trim()` 真正去掉的那些），
   * 因此相对今天的 TS 行为**没有回归**；相对 Python 则是"多了 `\ufeff`、
   * 少了 `\x1c-\x1f` 与 `\x85`"（这正是要修的方向）。
   *
   * ⚠️ 跨端契约：后端 `test_edge_strip_chars_match_frontend_contract` 会把本字符串
   * 从源码里反解成码点集、与 `CITATION_EDGE_STRIP_CHARS` 逐码点比对 —— 改一边就红。
   */
  edgeStripChars:
    ' \t\n\v\f\r\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff',
  /** 分句正则：中英文句末标点 + 换行 */
  sentenceSplit: /[。！？!?\n]+/,
  /**
   * 覆盖率门槛：**有引文的断言句 / 总断言句**的下限（`answerGrounded` 的第三半）。
   *
   * 分母 = `splitSentences(measured)` 的非空句数（与 `coverage` 同一个分母）。
   * 分母为 0 时门槛**不适用**（`coverageApplicable=false` / `lowCoverage=false`）。
   * 边界是 `>=`：`coverage === 0.5` 通过。
   *
   * ⚠️ 跨端契约：改这个数字必须**同时改两处** —— 本常量与后端
   * `backend/app/services/citation_contract.py` 的 `MIN_CITED_COVERAGE` ——
   * 并跑差分用例 `test_coverage_threshold_matches_frontend_contract`
   * （后端从它的常量反推本文件的数字；两边不一致就红）。
   */
  minCitedCoverage: 0.5,
  /** 提示词 B 段允许的逐字引文上限（字）。后端同名常量 `QUOTE_MAX_CHARS` */
  quoteMaxChars: 40,
  /** `sources[i].relevant_text` 的截断长度（后端 `RELEVANT_TEXT_LIMIT`） */
  relevantTextLimit: 200,
  /**
   * E② 违约收纳段标题（后端 `prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING`，**逐字一致**）。
   *
   * 段内出现任何 `[n]` ⇒ 整段从"被测文本"里摘掉（后端 `strip_out_of_source_section`
   * 同一判据）。两端必须同判据，否则"后端算覆盖率时剥掉、前端不剥"会让同一段答案
   * 得到两个结论。
   */
  outOfSourceHeading: '## 资料外补充（不来自笔记）',
  /**
   * 段尾的**第二个**判据（C-06）：三段式**成对**回来了 ⇒ 这一节到此为止。
   *
   * 三个正则与后端逐字一致（`STATEMENT_LINE_RE` / `QUOTE_PREFIX_RE` / `BASIS_LINE_RE`）。
   * 判据刻意不是"某一行长得像正文"：`陈述：` 行必须紧跟（跳过空行）`依据：` 行，
   * 或者出现 E③ 强制的 `依据编号：` 行 —— 单行不算，否则收敛容段里写一句"陈述：胡说"
   * 就会把整节截断（实测反噬：段内的违约内容会被当正文判格式违约）。
   */
  outOfSourceBodyResumeStatement: /^[ \t]*(?:[-*·][ \t]*)?陈述[ \t]*[：:]/,
  outOfSourceBodyResumeQuote: /^[ \t]*(?:[-*·][ \t]*)?依据[ \t]*[：:]/,
  outOfSourceBodyResumeBasis: /^[ \t]*依据编号[ \t]*[：:]/,
  /**
   * 逐字引文的**下限**（去空白后的字符数，后端 `MIN_QUOTE_CHARS`，逐字一致）。
   *
   * B② 只在后端算（前端拿不到原文），这里登记是为了两端常量表可对照；
   * 后端 `test_quote_length_bounds_match_frontend_contract` 会反推本文件的数字。
   */
  minQuoteChars: 4,
} as const;

/** E② 违约收纳段的识别结果 */
export interface OutOfSourceVerdict {
  /** 答案里有没有这一节 */
  present: boolean;
  /** 这一节里有没有任何 `[n]`（有 ⇒ 该整段剥离） */
  containsCitation: boolean;
  /** 被剥离的字符数（未剥离时 0） */
  strippedChars: number;
}

/** 一轮答案的引用审计结果（与后端 `CitationAudit.as_dict()` 同形） */
export interface CitationVerdict {
  /** 越界编号（不在 `1..N`），保留重复。口径 = **剥离前**全文（C-03） */
  invalid: number[];
  /** 落在 `1..N` 的编号（去重），1 基，对应 `sources[n-1]`。口径 = 剥离后的被测文本 */
  cited: Set<number>;
  /** 覆盖率 = 有引用的句子 / 总句子（分母 = `excludeOutOfSourceSections` 的句子数） */
  coverage: number;
  /** 总句子数（覆盖率的**分母**；只报比例不报分母是审计里明令禁止的） */
  sentenceCount: number;
  /** 分母里**带引用标记**的句子数（= 覆盖率的分子）。与后端 `cited_sentence_count` 同义 */
  citedSentenceCount: number;
  /** 分母里**不带**引用标记的句子数（与后端 `uncited_sentence_count` 同义） */
  uncitedSentenceCount: number;
  /** 覆盖率门槛**是否适用**（= 分母 > 0）。false 时 `coverage` 的 0 表示"没有分母"，不是"覆盖率为零" */
  coverageApplicable: boolean;
  /** `coverage < minCitedCoverage`（**且**门槛适用）⇒ 这一轮因**覆盖率不足**而判 false */
  lowCoverage: boolean;
  /** **归因读数**：正文的标记全部不是规范写法（`[n]` 之外的形态，靠识别器才认出来）。
   * 与后端 `format_only` 同义；**不参与** `answerGrounded` 的三半判定 */
  formatOnly: boolean;
  /**
   * 正文（剥离后）至少一条 `[n]` **且** 整段答案（剥离前）无越界编号
   * **且** 覆盖率过门槛（与后端 `answer_grounded` 同口径；C-03 之后是合取）
   */
  answerGrounded: boolean;
  /** E②：答案里出现过违约收纳段（与后端 `out_of_source_present` 同义） */
  outOfSourcePresent: boolean;
  /** E②：该节被判为"该整段剥离"（与后端 `out_of_source_stripped` 同义） */
  outOfSourceStripped: boolean;
  /** E②：被剥离的字符数（与后端 `stripped_chars` 同义） */
  strippedChars: number;
  /** E②：被剥掉的段落里出现过的越界编号（与后端 `out_of_source_invalid_refs` 同义） */
  outOfSourceInvalidRefs: number[];
  /** E②：被剥掉的段落里是否出现过越界引用（与后端 `out_of_source_had_invalid_refs` 同义） */
  outOfSourceHadInvalidRefs: boolean;
}

/**
 * 把 `\r\n` 与裸 `\r` 都归一成 `\n`（换行口径的**唯一**归一，与后端
 * `normalize_line_endings` 逐字等价）
 *
 * ## 为什么必须归一（2026-11-26，P1 安全）
 *
 * `sectionSpans` 按 `\n` 切行（2026-11-23 为了与后端 `_line_spans` 对齐刻意改的），
 * 代价是**裸 `\r` 的答案里那一节根本不存在**：既不剥离，也不进「排除」。
 * 于是"正文一句都不标 + 把**合法**编号写进收纳段"可以同时骗过 `answerGrounded`
 * 的三半（后端 `_agenttmp/x3/launder_probe.py` 实测：`\n` / `\r\n` 都 `grounded=false`，
 * **裸 `\r` ⇒ `grounded=true` / `coverage=0.50`**）。
 *
 * 修法不是"让分行也认 `\r`"（那又变成两端两套分行），而是在**两端判据入口先做
 * 等价归一**：归一之后 `\r\n` / `\n` / 裸 `\r` 走同一条代码路径。
 */
export function normalizeLineEndings(text: string): string {
  return (text || '').replace(/\r\n/g, '\n').replace(/\r/g, '\n');
}

/** 判据入口的归一（与后端 `normalize_for_audit` 同义；幂等） */
function normalizeForAudit(text: string): string {
  return normalizeLineEndings(text);
}

const stripEdgesRe = new RegExp(
  `^[${CITATION_CONTRACT.edgeStripChars}]+|[${CITATION_CONTRACT.edgeStripChars}]+$`,
  'g',
);

/**
 * 去首尾空白，用**显式字符集** `edgeStripChars`（与后端 `_strip_edges` 逐字等价）
 *
 * ⚠️ 不要换回 `.trim()`：那会与 Python 的 `str.strip()` 差出 `\ufeff` / `\x1c-\x1f`
 * 两族字符（见 `edgeStripChars` 的说明）。
 */
export function stripEdges(text: string): string {
  return (text || '').replace(stripEdgesRe, '');
}

/** 按中英文句末标点切句（去空串、去首尾空白；与后端 `split_sentences` 逐字符等价） */
export function splitSentences(answer: string): string[] {
  return normalizeForAudit(answer || '')
    .split(CITATION_CONTRACT.sentenceSplit)
    .map((s) => stripEdges(s))
    .filter((s) => s.length > 0);
}

/**
 * 标题行前面允许出现的**不可见字符**（Unicode `Cc` / `Cf`），与后端
 * `_strip_heading_noise` 同义：`^[\p{Cc}\p{Cf}]+`
 *
 * 为什么标题判据要单独容忍它（2026-11-26，P1）：标题判据原来是
 * `stripEdges(line).startsWith(heading)`，而 `edgeStripChars` **刻意不含**
 * `\x1c-\x1f` / `\x85` / `\u200b`。于是"在标题前塞一个零宽字符"就让这一节**不存在**：
 * `citationAudit('\x1c## 资料外补充（不来自笔记）\n外部内容[1]。', 3)`
 * ⇒ `outOfSourcePresent=false` / `answerGrounded=true`（正文一句都没标）。
 *
 * 这不是放宽标题判据：标题仍要求**逐字**命中，被去掉的只有标题之前的一串零宽格式
 * 字符 ⇒ 正文里正常提到"资料外补充"四个字仍然不会被整段删掉。
 */
const headingNoiseRe = /^[\p{Cc}\p{Cf}]+/u;

/** 去掉行首不可见字符 + 首尾空白（标题判据的输入；与后端 `_strip_heading_noise` 同义） */
function stripHeadingNoise(line: string): string {
  return stripEdges((line || '').replace(headingNoiseRe, ''));
}

/**
 * 第 `index` 行是不是"正文三段式回来了"（C-06 的哨兵；与后端 `_is_body_resume` 同义）
 *
 * - `陈述：…` 行 + 紧跟（跳过空行）的 `依据：…` 行 ⇒ 是；
 * - `依据编号：…` 行 ⇒ 是（E③ 强制的末行）；
 * - 其余一律不是（容器里写的散句、单个 `矛盾：`/`结论：` 行都不算）。
 */
function isBodyResume(lines: { line: string }[], index: number): boolean {
  const line = lines[index].line;
  if (CITATION_CONTRACT.outOfSourceBodyResumeStatement.test(line)) {
    for (let probe = index + 1; probe < lines.length; probe += 1) {
      const candidate = lines[probe].line;
      if (stripEdges(candidate) === '') continue;
      return CITATION_CONTRACT.outOfSourceBodyResumeQuote.test(candidate);
    }
    return false;
  }
  return CITATION_CONTRACT.outOfSourceBodyResumeBasis.test(line);
}

/**
 * 答案里**所有**「资料外补充」节的字符区间（没有则 `[]`；与后端 `_out_of_source_spans` 同算法）
 *
 * 段尾 = 下列三者中**最早**出现的边界：
 * 1. 下一行 **1–2 级** Markdown 标题（`^ {0,3}#{1,2}[ \t]`）—— 提示词只把这一节定义成 `##`，
 *    三级及以下属于这一节的小标题，不截断；
 * 2. 下一行触发「正文恢复」哨兵（`isBodyResume`）⇒ 正文回来了（C-06）；
 * 3. 文末。
 *
 * 偏移按 `\n` 逐行累加 —— 与后端 `_line_spans` 同算法（同样只认 `\n`）。裸 `\r`
 * 由入口的 `normalizeForAudit` 归一成 `\n`，**不**在这里补认（否则又变成两套分行）。
 */
function sectionSpans(answer: string): { start: number; end: number }[] {
  const text = normalizeForAudit(answer || '');
  if (!text) return [];
  const lines: { line: string; start: number; end: number }[] = [];
  let pos = 0;
  for (const line of text.split('\n')) {
    const start = pos;
    const end = Math.min(start + line.length + 1, text.length);
    lines.push({ line, start, end });
    pos = end;
  }
  const spans: { start: number; end: number }[] = [];
  let index = 0;
  while (index < lines.length) {
    if (!stripHeadingNoise(lines[index].line).startsWith(CITATION_CONTRACT.outOfSourceHeading)) {
      index += 1;
      continue;
    }
    const start = lines[index].start;
    let end = text.length;
    let probe = index + 1;
    while (probe < lines.length) {
      if (/^ {0,3}#{1,2}[ \t]/.test(lines[probe].line) || isBodyResume(lines, probe)) {
        end = lines[probe].start;
        break;
      }
      probe += 1;
    }
    spans.push({ start, end });
    // 段尾那一行自己可能是下一节的标题 ⇒ 从它继续扫（+1 会漏掉相邻的两节）
    index = end < text.length ? probe : lines.length;
  }
  return spans;
}

/** 把若干 `[start, end)` 区间从文本里摘掉（区间外原样保留；与后端 `_remove_spans` 同义） */
function removeSpans(text: string, spans: { start: number; end: number }[]): string {
  if (spans.length === 0) return text;
  let out = '';
  let cursor = 0;
  for (const span of spans) {
    if (span.start > cursor) out += text.slice(cursor, span.start);
    cursor = Math.max(cursor, span.end);
  }
  return out + text.slice(cursor);
}

/** 这一节的文本区间里有没有 `[n]` */
function spanHasCitation(text: string, span: { start: number; end: number }): boolean {
  return new RegExp(CITATION_CONTRACT.markSource).test(text.slice(span.start, span.end));
}

/**
 * E② 判据：定位违约收纳段并判定是否该剥离（与后端 `find_out_of_source_section` 同义）
 *
 * 答案里可以有**多节**：`present` / `containsCitation` 是全体聚合（任一节有 `[n]`
 * ⇒ 该剥），`strippedChars` 是被剥各节长度之和。改造前只认第一节，
 * 第二节里的 `[n]` 会冒充正文引用。
 */
export function outOfSourceSection(answer: string): OutOfSourceVerdict {
  // 归一后再切片：`sectionSpans` 的偏移属于**归一后**的文本，两者必须同一坐标系
  const text = normalizeForAudit(answer || '');
  const spans = sectionSpans(text);
  if (spans.length === 0) return { present: false, containsCitation: false, strippedChars: 0 };
  const marked = spans.filter((span) => spanHasCitation(text, span));
  return {
    present: true,
    containsCitation: marked.length > 0,
    strippedChars: marked.reduce((sum, span) => sum + (span.end - span.start), 0),
  };
}

/**
 * 把**违约**收纳段（段内出现 `[n]` 的那几节）从被测文本里摘掉（未命中时原样返回）
 *
 * ⚠️ 这是「剥离」（E② 判据），**不是**「排除」：合规的收纳段（段内没有 `[n]`）
 * 在这里原样保留。覆盖率分母用的是 `excludeOutOfSourceSections`。
 * ⚠️ 只用于"这次判定看什么"：不要用它改写已展示给用户的答案 ——
 * 违约事实由 `outOfSourceStripped` / `strippedChars` 承担（后端落库同一口径）。
 */
export function stripOutOfSourceSection(answer: string): string {
  const text = normalizeForAudit(answer || '');
  const spans = sectionSpans(text);
  const marked = spans.filter((span) => spanHasCitation(text, span));
  return marked.length === 0 ? text : removeSpans(text, marked);
}

/**
 * 把**所有**「资料外补充」节从**覆盖率的分母文本**里排除（**无条件**，不看段内有没有 `[n]`）
 *
 * 2026-11-23 批准项 ①：这一节本来就不该被核引用，不该参与"引用密度"的计算。
 * 与 `stripOutOfSourceSection` 的区别（**别混成一件**，与后端同名同义）：
 *
 * | | **排除**（本函数） | **剥离** `stripOutOfSourceSection` |
 * |---|---|---|
 * | 判据 | 无条件 | 段内有 `[n]` 才摘 |
 * | 影响 | 覆盖率的**分母与分子**（`sentenceCount` / `citedSentenceCount`） | `cited` / `answerGrounded` 的左半 / `outOfSource*` |
 *
 * 两者对 `[n]` 的处理恰好一致 ⇒ `cited` / `invalid` 不受本次改动影响，变的只有分母里的句子。
 */
export function excludeOutOfSourceSections(answer: string): string {
  const text = normalizeForAudit(answer || '');
  return removeSpans(text, sectionSpans(text));
}

/** 一条标记的解析结果：编号列表 + 是不是提示词规定的**规范写法**（`[n]`） */
interface MarkStyle {
  numbers: number[];
  /** 规范写法 = 恰好一个编号、半角括号、括号内无空白：`[1]` ✓ / `[1,2]` ✗ / `［1］` ✗ */
  canonical: boolean;
}

/** 取出每条标记的编号与写法（与后端 `_marks_with_style` 逐字等价；`formatOnly` 的唯一输入） */
function marksWithStyle(answer: string): MarkStyle[] {
  const re = new RegExp(CITATION_CONTRACT.markSource, 'g');
  const out: MarkStyle[] = [];
  let m: RegExpExecArray | null;
  while ((m = re.exec(answer || '')) !== null) {
    const group = m[1];
    const numbers = group
      .split(CITATION_CONTRACT.markSeparator)
      .map((part) => Number(stripEdges(part)))
      .filter((n) => Number.isInteger(n));
    out.push({ numbers, canonical: numbers.length === 1 && m[0] === `[${group}]` });
  }
  return out;
}

/** 取出全部引用编号（保留重复；合并写法 `[1,2]` 展开成两个） */
function marks(answer: string): number[] {
  return marksWithStyle(answer).flatMap((style) => style.numbers);
}

/** 含至少一个引用标记的句子数 */
function sentencesWithCitation(sentences: string[]): number {
  const re = new RegExp(CITATION_CONTRACT.markSource);
  return sentences.filter((s) => re.test(s)).length;
}

/**
 * 引用结构审计（A1：越界编号 + 覆盖率；A2：`answerGrounded`；E②：违约收纳段剥离）
 *
 * 只做**结构**判断（编号是否存在于 `sources`），不做语义蕴含 —— 后者需要模型判分，
 * 属于"用不可信验证不可信"（`03-rag-qa.md` §6）。
 *
 * E② 的剥离只改变**被测文本**（与后端 `audit_citation` 一致）：答案全貌到手后才能
 * 判"这一节里有没有 `[n]`"，所以这条判据只能在渲染/落库时算，不能在流中算。
 */
export function citationAudit(answer: string, total: number): CitationVerdict {
  // 判据入口归一：换行（`\r\n` / 裸 `\r` → `\n`）。与后端 `audit_citation` 同一步，
  // 之后所有切片/分行都在这一份坐标系里 —— 见 `normalizeLineEndings`。
  const text = normalizeForAudit(answer || '');
  const section = outOfSourceSection(text);
  const measured = stripOutOfSourceSection(text);
  // 硬信号（越界 / 有没有依据）按**剥离前**的原文算：剥离不许把越界引用从证据里删掉（C-03）
  const invalid: number[] = [];
  for (const n of marks(text)) {
    if (!(n >= 1 && n <= total)) invalid.push(n);
  }
  const cited = new Set<number>();
  for (const n of marks(measured)) {
    if (n >= 1 && n <= total) cited.add(n);
  }
  // 被剥掉的段落里出现过哪些越界编号（未剥离 ⇒ 空）
  const bounds = sectionSpans(text);
  const sectionText = bounds
    .filter((span) => spanHasCitation(text, span))
    .map((span) => text.slice(span.start, span.end))
    .join('\n');
  const outOfSourceInvalidRefs = section.containsCitation
    ? marks(sectionText).filter((n) => !(n >= 1 && n <= total))
    : [];
  // 覆盖率的**分母文本**：无条件排除收纳节（2026-11-23 批准项 ①）
  const counted = excludeOutOfSourceSections(text);
  const sentences = splitSentences(counted);
  const withCitation = sentencesWithCitation(sentences);
  const measuredMarks = marks(measured);
  const coverageApplicable = sentences.length > 0;
  // 分母为 0 ⇒ 报 0（"没有分母"），门槛**不适用** —— 不把 0/0 记成"覆盖率不足"
  const coverage = coverageApplicable ? withCitation / sentences.length : 0;
  const lowCoverage = coverageApplicable && coverage < CITATION_CONTRACT.minCitedCoverage;
  // 归因读数：正文里的标记**全部**不是规范写法（靠放宽后的识别器才认出来）。
  // 与后端 `format_only` 同口径、同语义 —— 不参与三半判定，只回答"写法合不合规范"。
  const bodyStyles = marksWithStyle(measured);
  const formatOnly = bodyStyles.length > 0 && !bodyStyles.some((style) => style.canonical);
  return {
    invalid,
    cited,
    coverage,
    sentenceCount: sentences.length,
    citedSentenceCount: withCitation,
    uncitedSentenceCount: sentences.length - withCitation,
    coverageApplicable,
    lowCoverage,
    formatOnly,
    // 判据与后端 `audit_citation(...).answer_grounded` 逐字等价：
    // 正文（剥离后）有标注 ∧ 整段答案（剥离前）无越界编号 ∧ 覆盖率过门槛（C-03 + 2026-11-23）
    answerGrounded: measuredMarks.length > 0 && invalid.length === 0 && !lowCoverage,
    outOfSourcePresent: section.present,
    outOfSourceStripped: section.containsCitation,
    strippedChars: section.strippedChars,
    outOfSourceInvalidRefs,
    outOfSourceHadInvalidRefs: outOfSourceInvalidRefs.length > 0,
  };
}

/** 回答正文里被引用到的来源编号（1 基），用于「未被引用」标记 */
export function citedSourceIndexes(answer: string, total: number): Set<number> {
  return citationAudit(answer, total).cited;
}

/**
 * C1 降级版：检查答案里的**数字**是否出现在引用来源的原文里。
 *
 * 为什么只做数字：错误代价最高（"12 块" vs "8 块"），且纯规则可判 —— 不需要 LLM、
 * 零成本、可离线。语义蕴含（"这句话是否被原文支持"）仍是 C1 正式版的事。
 *
 * 为什么区分 `unsupported` 与 `unverifiable`：`relevant_text` 只是前 200 字摘要
 * （`schemas/knowledge.py` 的注释明确说不能拿它切片）。文本被截断时"找不到数字"
 * 可能只是没显示出来 —— 把它报成"编造"会误伤，比漏报更糟。
 */
export function numericCitationAudit(
  answer: string,
  sources: AnswerSource[],
): {
  checked: number;
  unsupported: { sentence: string; numbers: string[] }[];
  unverifiable: number;
} {
  const unsupported: { sentence: string; numbers: string[] }[] = [];
  let checked = 0;
  let unverifiable = 0;

  const TRUNCATED = CITATION_CONTRACT.relevantTextLimit;

  for (const sentence of splitSentences(answer)) {
    // 先把引用标记剥掉 —— 否则「[1]」里的 1 会被当成内容里的数字（会误报）。
    // 识别器已放宽（`［1］` / `【1】` / `[1,2]` 都认），替换同样按它做。
    const content = sentence.replace(new RegExp(CITATION_CONTRACT.markSource, 'g'), '');
    const numbers = content.match(/\d+(?:\.\d+)?/g);
    if (!numbers) continue;
    checked += 1;

    // 这句话引用了哪几条？没写引用就用全部来源兜底（避免把"忘了标引用"当成"编造"）。
    // ⚠️ 用 `marks()` 而不是 `Number(m[1])`：合并写法 `[1,2]` 的 `m[1]` 是 `"1,2"`，
    // `Number("1,2")` 是 NaN ⇒ 那几条来源会被静默丢掉。
    const refs = marks(sentence).filter((n) => n >= 1 && n <= sources.length);
    const pool = refs.length > 0 ? refs.map((n) => sources[n - 1]) : sources;
    const haystack = pool.map((s) => s.relevant_text || '').join('\n');
    if (!haystack) {
      // 来源没有可读文本（降级检索 / 历史数据），无法判断
      if (numbers.length > 0) unverifiable += 1;
      continue;
    }

    const missing = numbers.filter((n) => !haystack.includes(n));
    if (missing.length === 0) continue;

    const mayBeTruncated = pool.some((s) => (s.relevant_text || '').length >= TRUNCATED);
    if (mayBeTruncated) unverifiable += 1;
    else unsupported.push({ sentence, numbers: missing });
  }

  return { checked, unsupported, unverifiable };
}
