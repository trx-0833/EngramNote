/**
 * @file D3：引用契约（前端镜像）的判据测试
 *
 * ## 为什么这个文件必须和后端有一份**同形**的用例
 *
 * `utils/citationContract.ts` 是 `backend/app/services/citation_contract.py` 的镜像。
 * 两端必须同判据：同一段 `answer` + 同一个 `source_count` ⇒ 同一个结论。
 * 两侧的用例刻意**逐条对照**（后端 `tests/test_qa_prompt_contract.py`
 * 的 `TestCitationContract`），所以任何一侧单方面改判据都会被另一侧的用例照出来。
 *
 * 这里只测**判据**，不测渲染（渲染在 `pages/QA.citation.test.tsx`）。
 */
import { describe, expect, it } from 'vitest';

import type { AnswerSource } from '../api/client';
import fixtures from './citationContract.fixtures.json';
import {
  CITATION_CONTRACT,
  citationAudit,
  citedSourceIndexes,
  excludeOutOfSourceSections,
  numericCitationAudit,
  outOfSourceSection,
  splitSentences,
  stripOutOfSourceSection,
} from './citationContract';

function src(relevantText: string, noteTitle = 'n'): AnswerSource {
  return { note_id: 'n1', note_title: noteTitle, relevant_text: relevantText } as AnswerSource;
}

describe('citationAudit：越界 / 覆盖率 / answerGrounded', () => {
  it('越界编号保留在 invalid 里（不静默吞掉）', () => {
    const r = citationAudit('甲[1]，乙[9]，丙[0]。', 3);
    expect(r.invalid).toEqual([9, 0]);
    expect([...r.cited]).toEqual([1]);
    expect(r.answerGrounded).toBe(false);
  });

  it('★ 至少要有一条 [n] 才算"有依据"（真库 4/10 轮就是这一格）', () => {
    expect(citationAudit('没有标注来源的一段话。', 5).answerGrounded).toBe(false);
    expect(citationAudit('有标注[3]。', 5).answerGrounded).toBe(true);
  });

  it('★ 一句 [1] 买不通整段答案：覆盖率低于门槛 ⇒ false（2026-11-23 加的门槛）', () => {
    const r = citationAudit('甲[1]。乙。丙。丁。', 3);
    expect(r.coverage).toBeCloseTo(0.25);
    expect(r.coverageApplicable).toBe(true);
    expect(r.lowCoverage).toBe(true);
    expect(r.answerGrounded).toBe(false);
    // 门槛值必须与常量一致（改阈值是跨端契约，见文件头）
    expect(r.coverage).toBeLessThan(CITATION_CONTRACT.minCitedCoverage);
  });

  it('门槛边界是 >=：覆盖率恰好 0.5 通过（合规三段式正压在这个点）', () => {
    const at = citationAudit('陈述：浮充是恒压。\n依据：「浮充是恒压」[1]', 2);
    expect(at.coverage).toBeCloseTo(CITATION_CONTRACT.minCitedCoverage);
    expect(at.lowCoverage).toBe(false);
    expect(at.answerGrounded).toBe(true);
    const below = citationAudit('陈述：浮充是恒压。\n依据：「浮充是恒压」[1]\n浮充也用于均充。', 2);
    expect(below.coverage).toBeCloseTo(1 / 3);
    expect(below.lowCoverage).toBe(true);
    expect(below.answerGrounded).toBe(false);
  });

  it('★ 分母为 0 ⇒ 门槛不适用（不记成"覆盖率 0 < 0.5"，也不判 true）', () => {
    for (const answer of ['', '。。！？', '\n\n']) {
      const r = citationAudit(answer, 3);
      expect(r.sentenceCount).toBe(0);
      expect(r.coverage).toBe(0);
      expect(r.coverageApplicable).toBe(false);
      expect(r.lowCoverage).toBe(false);
      expect(r.answerGrounded).toBe(false);
    }
  });

  it('★ 反向护栏：覆盖率 100% + 越界编号 ⇒ 仍 false（新门槛没挤掉旧判据）', () => {
    const r = citationAudit('甲[1]。乙[2][9]。', 3);
    expect(r.coverage).toBeCloseTo(1);
    expect(r.lowCoverage).toBe(false);
    expect(r.invalid).toEqual([9]);
    expect(r.answerGrounded).toBe(false);
  });

  it('覆盖率带分母（句子数）', () => {
    expect(citationAudit('甲[1]。乙。', 2).sentenceCount).toBe(2);
    expect(citationAudit('', 2).coverage).toBe(0);
    expect(citationAudit('', 2).sentenceCount).toBe(0);
  });

  it('source_count 为 0 时任何 [n] 都算越界', () => {
    const r = citationAudit('甲[1]。', 0);
    expect(r.invalid).toEqual([1]);
    expect(r.answerGrounded).toBe(false);
  });

  it('分句正则与常量一致（两端同一份判据）', () => {
    expect(splitSentences('甲[1]。乙说[2]！丙？\n丁')).toEqual(['甲[1]', '乙说[2]', '丙', '丁']);
    expect(splitSentences('')).toEqual([]);
  });

  it('已引用编号是 1 基且去重', () => {
    expect([...citedSourceIndexes('甲[1]乙[3]丙[9]丁[1]', 3)].sort()).toEqual([1, 3]);
  });
});

describe('E②：违约收纳段的剥离（与后端 `audit_citation` 同判据）', () => {
  /** 段内带 `[2]` ⇒ 判据命中（整段该剥）；正文自带 `[1]` */
  const withMark =
    '陈述：浮充是恒压。\n依据：「浮充是恒压」[1]\n\n## 资料外补充（不来自笔记）\n锂电池还可用于储能[2]。';
  /** 段内没有任何 `[n]` ⇒ 合规的收纳段，不剥 */
  const withoutMark =
    '陈述：浮充是恒压。\n依据：「浮充是恒压」[1]\n\n## 资料外补充（不来自笔记）\n这是模型自己的补充。';

  it('★ 段内出现任何 [n] ⇒ 整段剥离，且剥了多少字有账', () => {
    const r = citationAudit(withMark, 2);
    expect(r.outOfSourcePresent).toBe(true);
    expect(r.outOfSourceStripped).toBe(true);
    // 剥离量 = 原文长度 - 被测文本长度（不是写死的数字）
    expect(r.strippedChars).toBe(withMark.length - stripOutOfSourceSection(withMark).length);
    expect(r.strippedChars).toBeGreaterThan(0);
    // 段内的 [2] 不算"被引用到"（否则前端会给没被正文引用的来源打钩）
    expect([...r.cited]).toEqual([1]);
    expect(r.answerGrounded).toBe(true);
  });

  it('段内没有 [n] ⇒ 不剥离（合规的收纳段不该被删）', () => {
    const r = citationAudit(withoutMark, 2);
    expect(r.outOfSourceStripped).toBe(false);
    expect(r.strippedChars).toBe(0);
    expect(stripOutOfSourceSection(withoutMark)).toBe(withoutMark);
    expect(outOfSourceSection(withoutMark)).toEqual({
      present: true,
      containsCitation: false,
      strippedChars: 0,
    });
  });

  it('剥离只作用于被测文本：答案原文一个字都不改', () => {
    expect(stripOutOfSourceSection(withMark)).not.toContain('资料外补充');
    expect(withMark).toContain('资料外补充');
    // 段之后的正文要保留（避免"从段标题一路删到结尾"）
    const withTail = `${withMark}\n\n## 结论\n浮充是恒压[1]。`;
    expect(stripOutOfSourceSection(withTail)).toContain('## 结论');
  });

  it('★ 被剥段落里含越界编号 ⇒ outOfSourceHadInvalidRefs=true（越界不许只体现为"剥了 N 字"）', () => {
    // 3 条来源；正文 [1]；收纳段里写 [9]
    const answer =
      '陈述：浮充是恒压。\n依据：「浮充是恒压」[1]\n\n## 资料外补充（不来自笔记）\n外部内容[9]。';
    const r = citationAudit(answer, 3);
    expect(r.outOfSourceStripped).toBe(true);
    expect(r.outOfSourceInvalidRefs).toEqual([9]);
    expect(r.outOfSourceHadInvalidRefs).toBe(true);
    // 越界仍然是硬信号（C-03）：不许被剥离洗白
    expect(r.invalid).toEqual([9]);
    expect(r.answerGrounded).toBe(false);
  });

  it('收纳段里只有合法编号 ⇒ hadInvalidRefs=false（不误报越界）', () => {
    const r = citationAudit(withMark, 2);
    expect(r.outOfSourceStripped).toBe(true);
    expect(r.outOfSourceInvalidRefs).toEqual([]);
    expect(r.outOfSourceHadInvalidRefs).toBe(false);
  });
});

describe('★ 2026-11-23 批准项 ①：分母**排除**「资料外补充」整节（无条件）', () => {
  const H = CITATION_CONTRACT.outOfSourceHeading;
  const BODY = '陈述：浮充是恒压。\n依据：「浮充是恒压」[1]';

  it('★ 要修的那一格：合规三段式 + 两句收纳段 ⇒ 不再是 0.25/未标注', () => {
    const answer = `${BODY}\n\n${H}\n这一段是模型自己的补充。还有第二句。`;
    const r = citationAudit(answer, 2);
    expect(r.sentenceCount).toBe(2);
    expect(r.citedSentenceCount).toBe(1);
    expect(r.uncitedSentenceCount).toBe(1);
    expect(r.citedSentenceCount + r.uncitedSentenceCount).toBe(r.sentenceCount);
    expect(r.coverage).toBeCloseTo(0.5);
    expect(r.coverageApplicable).toBe(true);
    expect(r.lowCoverage).toBe(false);
    expect(r.answerGrounded).toBe(true);
    expect(r.outOfSourceStripped).toBe(false);
  });

  it('边界①：答案里**只有**该节 ⇒ 分母为 0（0/0 不是 0%）', () => {
    const r = citationAudit(`${H}\n只有模型自己的话。`, 2);
    expect(r.outOfSourcePresent).toBe(true);
    expect(r.sentenceCount).toBe(0);
    expect(r.coverage).toBe(0);
    expect(r.coverageApplicable).toBe(false);
    expect(r.lowCoverage).toBe(false);
    expect(r.answerGrounded).toBe(false);
  });

  it('边界②：该节在**开头** ⇒ 同样排除（正文照常算）', () => {
    const r = citationAudit(`${H}\n模型自己的话。\n\n${BODY}`, 2);
    expect(r.sentenceCount).toBe(2);
    expect(r.coverage).toBeCloseTo(0.5);
    expect(r.answerGrounded).toBe(true);
  });

  it('边界③：**两个**该节 ⇒ 两节都排除', () => {
    const r = citationAudit(`${BODY}\n\n${H}\n补充一。\n\n${H}\n补充二。`, 2);
    expect(r.sentenceCount).toBe(2);
    expect(r.coverage).toBeCloseTo(0.5);
    expect(r.answerGrounded).toBe(true);
    expect(r.outOfSourceStripped).toBe(false);
  });

  it('边界④：`###` 级别的标题**不认**（模型格式违约，如实报 present=false）', () => {
    const r = citationAudit(`### 资料外补充（不来自笔记）\n模型自己的话。\n\n${BODY}`, 2);
    expect(r.outOfSourcePresent).toBe(false);
    expect(r.sentenceCount).toBe(4);
    expect(r.coverage).toBeCloseTo(0.25);
    expect(r.lowCoverage).toBe(true);
  });

  it('★ 排除 ≠ 剥离：合规段只被排除、不被剥离', () => {
    const compliant = `${BODY}\n\n${H}\n这一段是模型自己的补充。`;
    expect(excludeOutOfSourceSections(compliant)).not.toBe(compliant);
    expect(stripOutOfSourceSection(compliant)).toBe(compliant);
    expect(outOfSourceSection(compliant).containsCitation).toBe(false);
    // 违约段：两边都摘
    const violating = `${BODY}\n\n${H}\n外部内容[2]。`;
    expect(excludeOutOfSourceSections(violating)).not.toBe(violating);
    expect(stripOutOfSourceSection(violating)).not.toBe(violating);
    expect(citationAudit(violating, 2).cited.size).toBe(1);
    expect(citationAudit(compliant, 2).cited.size).toBe(1);
  });

  it('★ C-06：段后正文回来了 ⇒ 段尾截在那一行，正文一个字都不丢', () => {
    const answer = `${BODY}\n\n${H}\n违约内容[9]。\n陈述：均充是短时升压。\n依据：「均充是短时升压」[1]`;
    const stripped = stripOutOfSourceSection(answer);
    expect(stripped).not.toContain('违约内容[9]');
    expect(stripped).toContain('陈述：均充是短时升压。');
    const r = citationAudit(answer, 3);
    expect(r.sentenceCount).toBe(4);
    expect(r.coverage).toBeCloseTo(0.5);
    expect(r.invalid).toEqual([9]);
    expect(r.answerGrounded).toBe(false);
  });

  it('★ C-06 反方向：段后没有正文 ⇒ 段尾仍是文末', () => {
    const answer = `${H}\n违约内容[9]。\n还有一句模型自己的补充。`;
    const r = citationAudit(answer, 3);
    expect(r.outOfSourceStripped).toBe(true);
    expect(r.strippedChars).toBe(answer.length);
    expect(r.sentenceCount).toBe(0);
    expect(r.coverageApplicable).toBe(false);
  });

  it('段内的 `###` 小标题跟着这一节一起被剥（不属于正文）', () => {
    const answer = `${H}\n### 备注\n外部内容[9]。`;
    expect(outOfSourceSection(answer).strippedChars).toBe(answer.length);
    expect(stripOutOfSourceSection(answer)).toBe('');
  });
});

describe('★ 缝隙一（2026-11-26）：换行只有一套口径（`\\n` / `\\r\\n` / 裸 `\\r` 等价）', () => {
  const H = CITATION_CONTRACT.outOfSourceHeading;

  it('★ 裸 \\r 不许当洗白通道：段内写**合法** [1] + 裸 \\r ⇒ answerGrounded=false', () => {
    const answer = `甲。\r${H}\r外部内容[1]。`;
    const r = citationAudit(answer, 3);
    expect(r.outOfSourcePresent).toBe(true);
    expect(r.outOfSourceStripped).toBe(true);
    expect(r.cited.size).toBe(0);
    expect(r.sentenceCount).toBe(1);
    expect(r.coverage).toBe(0);
    expect(r.lowCoverage).toBe(true);
    expect(r.answerGrounded).toBe(false);
    // 反证：换成 LF 结论必须逐字段相同（否则修的只是 \r 这一格）
    expect(r).toEqual(citationAudit(answer.replace(/\r/g, '\n'), 3));
  });

  it('★ 三种换行逐字段相等（三半 + coverage + sentenceCount）', () => {
    const base = `陈述：浮充是恒压。\n依据：「浮充是恒压」[1]\n\n${H}\n补充一句[9]`;
    const lf = citationAudit(base, 3);
    for (const sep of ['\r\n', '\r']) {
      expect(citationAudit(base.replace(/\n/g, sep), 3)).toEqual(lf);
    }
    // 钉住具体读数，避免"两边一起错"也算等价
    expect(lf.answerGrounded).toBe(false);
    expect(lf.outOfSourceStripped).toBe(true);
    expect(lf.outOfSourceInvalidRefs).toEqual([9]);
    expect(lf.strippedChars).toBe(`${H}\n补充一句[9]`.length);
  });
});

describe('★ 缝隙二（2026-11-26）：首尾空白用显式字符集（与后端逐码点一致）', () => {
  const H = CITATION_CONTRACT.outOfSourceHeading;

  it('edgeStripChars 就是这一份集合（`\\ufeff` 在、`\\x1c-\\x1f` 不在）', () => {
    const set = new Set(CITATION_CONTRACT.edgeStripChars);
    for (const ch of [
      ' ',
      '\t',
      '\n',
      '\v',
      '\f',
      '\r',
      '\u00a0',
      '\u1680',
      '\u2028',
      '\u2029',
      '\u3000',
      '\ufeff',
    ]) {
      expect(set.has(ch), JSON.stringify(ch)).toBe(true);
    }
    for (const ch of ['\x1c', '\x1d', '\x1e', '\x1f', '\x85', '\u200b', '\x00']) {
      expect(set.has(ch), JSON.stringify(ch)).toBe(false);
    }
  });

  it('★ \\ufeff 一族：当空白（旧 Python 不当空白 ⇒ 多出一句）', () => {
    expect(splitSentences('\ufeff')).toEqual([]);
    expect(splitSentences('\ufeff甲[1]。')).toEqual(['甲[1]']);
    expect(splitSentences('甲[1]。\ufeff乙。')).toEqual(['甲[1]', '乙']);
    const r = citationAudit(`\ufeff${H}\n外部内容[1]。`, 3);
    expect(r.outOfSourcePresent).toBe(true);
    expect(r.answerGrounded).toBe(false);
  });

  it('★ \\x1c-\\x1f 一族：当内容（旧 Python 当空白 ⇒ 少一句）', () => {
    expect(splitSentences('\x1c')).toEqual(['\x1c']);
    expect(splitSentences('甲[1]。\x1c')).toEqual(['甲[1]', '\x1c']);
    // "内容"不等于"能把标题藏起来"：标题判据有自己的噪声容忍（见下一条）
    expect(citationAudit('\x1c甲[1]。乙。', 3).sentenceCount).toBe(2);
    expect(citationAudit('甲。\n\x1e甲[1]。', 3).sentenceCount).toBe(2);
  });

  it('\\x85（NEL）也是内容', () => {
    expect(splitSentences('甲[1]。\x85')).toEqual(['甲[1]', '\x85']);
  });

  it('★ 零宽/控制字符垫在标题前 ⇒ 这一节仍然存在（否则又是洗白通道）', () => {
    for (const noise of [
      '\x1c',
      '\x1d',
      '\x1e',
      '\x1f',
      '\x85',
      '\u200b',
      '\u2060',
      '\x06',
      '\x7f',
      '\ufeff',
    ]) {
      const r = citationAudit(`${noise}${H}\n外部内容[1]。`, 3);
      expect(r.outOfSourcePresent, JSON.stringify(noise)).toBe(true);
      expect(r.outOfSourceStripped, JSON.stringify(noise)).toBe(true);
      expect(r.answerGrounded, JSON.stringify(noise)).toBe(false);
    }
  });

  it('反向：正文提到「资料外补充（不来自笔记）」≠ 这一节；`###` 仍不认', () => {
    expect(
      citationAudit('甲说资料外补充（不来自笔记）这件事很重要[1]。', 3).outOfSourcePresent,
    ).toBe(false);
    expect(
      citationAudit('陈述：甲[1]。\n资料外补充（不来自笔记）是模型的自由段。\n依据：「乙」[1]', 3)
        .outOfSourcePresent,
    ).toBe(false);
    expect(citationAudit(`###${H.slice(2)}\n外部内容[1]。`, 3).outOfSourcePresent).toBe(false);
  });
});

describe('★ 缝隙三（2026-11-26）：标记的写法必须被正确识别（判据本身不放宽）', () => {
  const H = CITATION_CONTRACT.outOfSourceHeading;

  it('★ [1,2] / ［1］ / 【1】 都算"标了"，lowCoverage 不被误置、formatOnly 读数正确', () => {
    const rows: [string, number, boolean][] = [
      ['甲[1,2]。', 2, true], // 合并写法
      ['甲[1, 2]。', 2, true],
      ['甲［1］。', 1, true], // 全角括号
      ['甲【1】。', 1, true], // 中文方括号
      ['甲[1][2]。', 2, false], // 两条**规范**标记
    ];
    for (const [answer, cited, formatOnly] of rows) {
      const r = citationAudit(answer, 3);
      expect(r.answerGrounded, answer).toBe(true);
      expect(r.coverage, answer).toBe(1);
      expect(r.lowCoverage, answer).toBe(false);
      expect(r.cited.size, answer).toBe(cited);
      expect(r.formatOnly, answer).toBe(formatOnly);
    }
  });

  it('规范写法 ⇒ formatOnly=false；没标 ⇒ 既不 formatOnly 也不是"标得太稀"的错账', () => {
    expect(citationAudit('甲[1]。', 3).formatOnly).toBe(false);
    const unmarked = citationAudit('甲。', 3);
    expect(unmarked.formatOnly).toBe(false);
    expect(unmarked.lowCoverage).toBe(true);
  });

  it('formatOnly 是**读数**不是判据：写法不规范 + 覆盖率不足 ⇒ 两个读数并存', () => {
    const r = citationAudit('甲[1,2]。乙。丙。', 3);
    expect(r.formatOnly).toBe(true);
    expect(r.lowCoverage).toBe(true);
    expect(r.answerGrounded).toBe(false);
  });

  it('越界编号换写法也洗不掉：［9］ 仍是越界', () => {
    const r = citationAudit(`甲[1]。\n\n${H}\n外部内容［9］。`, 3);
    expect(r.outOfSourceStripped).toBe(true);
    expect(r.outOfSourceInvalidRefs).toEqual([9]);
    expect(r.invalid).toEqual([9]);
    expect(r.answerGrounded).toBe(false);
  });

  it('★ 反向护栏：正文一句都没标 ⇒ 无论怎么归一都是 false', () => {
    for (const answer of [
      '甲。乙。',
      `甲。乙。\n\n${H}\n外部内容【1】。`,
      `甲。\n\n${H}\n外部内容【1】。`,
    ]) {
      const r = citationAudit(answer, 3);
      expect(r.answerGrounded, answer).toBe(false);
      expect(r.cited.size, answer).toBe(0);
      expect(r.coverage, answer).toBe(0);
    }
  });
});

describe('★ 两端共读的差分 fixture（后端 `audit_citation` 读同一份）', () => {
  // `citationContract.fixtures.json` 同时被
  // `backend/tests/test_qa_prompt_contract.py::test_audit_citation_matches_the_shared_fixture`
  // 读取：两边各算一次、逐字段比对。`review/C-repair-logic.md` §6.5 记的
  // "TS↔Python 只做了人工逐行比对"由此补上 —— 任一边改了判据，至少一侧测试红。
  it('逐字段相等（coverage / 门槛 / 接地判定 / 分子分母 / 归因 / E② 全部）', () => {
    expect(fixtures.cases.length).toBeGreaterThanOrEqual(40);
    for (const c of fixtures.cases) {
      const r = citationAudit(c.answer, c.total);
      const actual = {
        coverage: Number(r.coverage.toFixed(6)),
        sentenceCount: r.sentenceCount,
        citedSentenceCount: r.citedSentenceCount,
        uncitedSentenceCount: r.uncitedSentenceCount,
        coverageApplicable: r.coverageApplicable,
        lowCoverage: r.lowCoverage,
        formatOnly: r.formatOnly,
        answerGrounded: r.answerGrounded,
        invalid: r.invalid,
        citedCount: r.cited.size,
        outOfSourcePresent: r.outOfSourcePresent,
        outOfSourceStripped: r.outOfSourceStripped,
        strippedChars: r.strippedChars,
        outOfSourceInvalidRefs: r.outOfSourceInvalidRefs,
        outOfSourceHadInvalidRefs: r.outOfSourceHadInvalidRefs,
      };
      // 分母自洽
      expect(
        actual.citedSentenceCount + actual.uncitedSentenceCount,
        `fixture \`${c.name}\` 分子/分母不自洽`,
      ).toBe(actual.sentenceCount);
      expect(actual, `fixture \`${c.name}\``).toEqual(c.expect);
    }
  });
});

describe('numericCitationAudit：数字在引用原文里找得到吗', () => {
  it('数字对得上 → 无 unsupported', () => {
    const r = numericCitationAudit('水导轴承共 8 块瓦[1]。', [src('水导轴承由 8 块瓦组成')]);
    expect(r.unsupported).toEqual([]);
    expect(r.checked).toBe(1);
  });

  it('数字对不上 → unsupported', () => {
    const r = numericCitationAudit('水导轴承共 12 块瓦[1]。', [src('水导轴承由 8 块瓦组成')]);
    expect(r.unsupported).toHaveLength(1);
    expect(r.unsupported[0].numbers).toEqual(['12']);
  });

  it('原文被 200 字截断时报 unverifiable 而不是"编造"（不误伤）', () => {
    const long = '填充'.repeat(CITATION_CONTRACT.relevantTextLimit);
    const r = numericCitationAudit('水导轴承共 12 块瓦[1]。', [src(long)]);
    expect(r.unsupported).toEqual([]);
    expect(r.unverifiable).toBe(1);
  });

  it('[n] 里的数字不会被当成内容里的数字', () => {
    const r = numericCitationAudit('共[1]块瓦。', [src('共八块瓦')]);
    // 剥掉 [1] 之后只剩「共」「块瓦」—— 没有数字，因此不进入 checked
    expect(r.checked).toBe(0);
  });
});
