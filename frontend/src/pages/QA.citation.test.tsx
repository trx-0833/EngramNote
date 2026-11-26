/**
 * @file A2 / D3：引用契约在界面上的表现（2026-11-22）
 *
 * ## 这个文件守的是什么
 *
 * 改造前（`docs/ai-audit-2026-11.md` P1-7）：
 *
 * 1. **四道引用校验全在 `<details>` 折叠区里**（`QA.tsx:1176` 无 `open`），
 *    而标题是正向措辞「引用来源（N 篇）」⇒ 错误只在展开后才可见；
 * 2. 唯一的"没依据"横幅挂在 `meta.grounded` 上，而它的判据是"检索到没检索到"，
 *    **不是**"答案有没有依据" ⇒ 真库 10 轮 `grounded` 全 true，其中 4 轮答案一个
 *    `[n]` 都没有；刷新之后连这个字段都没有了（历史接口不返回它）；
 * 3. `QA.tsx:1182-1183` 的注释自称"正常答案误报 0"，而实现让 10/10 全部弹黄条。
 *
 * 所以这里断言的是**用户看得见的三件事**：
 *
 * | 断言 | 防的是 |
 * |---|---|
 * | 检索到资料、答案 0 条 `[n]` ⇒ 出现「本回答没有标注任何来源」 | 回到"看着像有来源"的状态 |
 * | 同上但**真的卸载再挂载**（走历史接口，没有 `meta` / `sources` 事件） | 结论只活在前端内存里（"刷新即失"） |
 * | 同上但走**实时流**（`sources` 事件） | live 接线被删掉后没人红 |
 * | 引用告警**不在** `<details>` 里 | 校验被折叠起来 |
 * | 折叠标题说清"几篇未被引用" | 只报喜 |
 *
 * ⚠️ 这里用的判据全部来自 `utils/citationContract.ts`（与后端
 * `app/services/citation_contract.py` 同契约），所以这些用例同时也是
 * "两端同判据"的界面侧证据。
 *
 * ## 2026-11-22 R5：为什么"刷新后告警仍在"这条必须真的卸载再挂载
 *
 * 改造前那条用例只调用了 `getQaSession.mockResolvedValue(...)` 然后 `renderPage()`
 * —— 与上一条用例走的是**同一条历史渲染路径**、同一套 mock，唯一差别是答案
 * 字符串。整份文件**从不挂载 live 路径**（`askQuestionStream` 被 mock 但从未被
 * 调用），所以 `QA.tsx:712-731`（`sources` 事件的接线，含 `answer_grounded`）
 * 被整段删掉时，两条用例都不红。审计把它记为"空转测试"。
 *
 * 现在：
 *
 * - 「刷新」那条改成 `unmount()` + 重新 `renderPage()`，并断言历史接口被**两次**
 *   调用、`askQuestionStream` **一次都没有** —— 这才叫"从库里重读"；
 * - 新增两条 **live 路径**用例（真的输入问题、点提问、读 SSE mock）：
 *   ① 只给 `sources`、**不给** `answer_grounded` ⇒ 前端按契约现算，横幅仍出现
 *      （证明"后端不下发也不瞎猜"、"兜底路径真的跑通"）；
 *   ② 给 `sources` + 后端判 `answer_grounded=false`，而答案**带**合法 `[1]`
 *      ⇒ 本地现算会得出 true，横幅只能来自后端那个字段。**这一条专门用来钉
 *      `QA.tsx:723-726`**：删掉那四行，它会红（实测：同目录副本删掉那四行，
 *      本组用例②失败、①仍绿 —— 所以两条的分工是"兜底"与"接线"各守一半）。
 */
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { QueryWrapper } from '../test/render';
import type { QATurnItem, QASessionDetail, QASessionList } from '../api/qaHistory';
import QA from './QA';

const getQaSessions = vi.fn();
const getQaSession = vi.fn();
const askQuestionStream = vi.fn();

vi.mock('../api/qaHistory', async () => {
  const actual = await vi.importActual<typeof import('../api/qaHistory')>('../api/qaHistory');
  return {
    ...actual,
    getQaSessions: (...args: unknown[]) => getQaSessions(...args),
    getQaSession: (...args: unknown[]) => getQaSession(...args),
  };
});

vi.mock('../api/client', async () => {
  const actual = await vi.importActual<typeof import('../api/client')>('../api/client');
  // 与上面同一种写法：工厂被 hoist 到文件顶部，**直接引用** `askQuestionStream`
  // 会在初始化前求值（TDZ）；包一层箭头函数让引用发生在调用时。
  return { ...actual, askQuestionStream: (...args: unknown[]) => askQuestionStream(...args) };
});

const SESSION = {
  id: 'sess-1',
  surface: 'global',
  note_id: null,
  title: '水导轴承有几块瓦？',
  turn_count: 1,
  last_question: '水导轴承有几块瓦？',
  created_at: '2026-11-22T10:00:00Z',
  updated_at: '2026-11-22T10:05:00Z',
};

/** 三条来源；`relevant_text` 是 chunk 前 200 字摘要（与后端契约一致） */
const SOURCES = [
  { note_id: 'n1', note_title: '示例水电站运行技术标准', relevant_text: '水导轴承共 8 块瓦。' },
  { note_id: 'n2', note_title: '油系统运行技术标准', relevant_text: '油温上限 45 度。' },
  { note_id: 'n3', note_title: '闸门运行规程', relevant_text: '闸门启闭时间 12 分钟。' },
];

function turn(overrides: Partial<QATurnItem> = {}): QATurnItem {
  return {
    id: 'turn-1',
    question: '水导轴承有几块瓦？',
    answer: '水导轴承共 8 块瓦[1]。',
    status: 'ok',
    context_turns: 0,
    sources: SOURCES,
    created_at: '2026-11-22T10:05:00Z',
    ...overrides,
  } as QATurnItem;
}

function detail(turns: QATurnItem[]): QASessionDetail {
  return { session: SESSION, turns, has_more: false };
}

function sessionList(): QASessionList {
  return { items: [SESSION], total: 1, page: 1, page_size: 100 };
}

function renderPage(path = '/qa?s=sess-1') {
  return render(
    <QueryWrapper>
      <MemoryRouter initialEntries={[path]}>
        <QA />
      </MemoryRouter>
    </QueryWrapper>,
  );
}

/** 造一段最小可用的 SSE 流（与 `QA.history.test.tsx` 的 `sseStream` 同一写法） */
function sseStream(events: Array<[string, unknown]>): ReadableStream<Uint8Array> {
  const text = events
    .map(([name, data]) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`)
    .join('');
  const bytes = new TextEncoder().encode(text);
  return new ReadableStream({
    start(controller) {
      controller.enqueue(bytes);
      controller.close();
    },
  });
}

/** 在空态（没有 `?s=`，历史为空）里真的问一句，走 live 流 */
async function askLive(): Promise<void> {
  const user = userEvent.setup();
  renderPage('/qa');
  await user.type(screen.getByRole('textbox', { name: '你的问题' }), '水导轴承有几块瓦？');
  await user.click(screen.getByRole('button', { name: '提问' }));
}

beforeEach(() => {
  vi.resetAllMocks();
  getQaSessions.mockResolvedValue(sessionList());
});

/** 折叠区里那段来源文本（用来判断"告警是不是被折叠起来了"） */
function insideDetails(el: HTMLElement): boolean {
  return el.closest('details') !== null;
}

describe('A2：答案没标引用时由**代码**告诉用户', () => {
  it('检索到 3 段资料、答案一句引用都没有 ⇒ 出现「没有标注任何来源」', async () => {
    getQaSession.mockResolvedValue(
      detail([turn({ answer: '水导轴承一共八块瓦，通常需要定期检查。' })]),
    );
    renderPage();

    expect(await screen.findByText(/本回答没有标注任何来源/)).toBeInTheDocument();
  });

  it('★ 真的卸载再挂载（走历史接口、没有 meta / sources 事件）结论仍然在 —— 不是只活在前端内存里', async () => {
    // 历史接口不返回 `retrieved_any` / `answer_grounded`（契约未扩展），
    // 前端按同一契约从 `sources` + `answer` 现算 —— 这正是"告警刷新不丢"的实现方式。
    //
    // ⚠️ 必须 `unmount()` 后**重新挂载**：不卸载的话，这条与上一条走的是同一次
    // 挂载里同一套 mock，唯一差别只有答案字符串 —— 那证明不了"刷新"。
    getQaSession.mockResolvedValue(detail([turn({ answer: '水导轴承一共八块瓦。' })]));

    const first = renderPage();
    expect(await screen.findByText(/本回答没有标注任何来源/)).toBeInTheDocument();
    first.unmount();

    // 「刷新」= 旧组件树被销毁，状态清零，再从接口重读一遍
    renderPage();
    expect(await screen.findByText(/本回答没有标注任何来源/)).toBeInTheDocument();

    // 真的是"重读"而不是"同一份内存数据还在"：
    expect(getQaSession).toHaveBeenCalledTimes(2);
    // 而且全程没有走过 live 路径（否则这条用例证明的就变成"流式渲染"了）
    expect(askQuestionStream).not.toHaveBeenCalled();
    // 这条横幅说的是"检索到了 N 段"（事实），不是"没检索到"（那是另一条横幅）
    expect(screen.queryByText(/没有在你的笔记里检索到相关内容/)).toBeNull();
  });

  it('引用正常（有 [n]、编号合法）时不出现这条横幅', async () => {
    getQaSession.mockResolvedValue(detail([turn()]));
    renderPage();

    expect(await screen.findByText(/水导轴承共 8 块瓦/)).toBeInTheDocument();
    expect(screen.queryByText(/本回答没有标注任何来源/)).toBeNull();
  });

  it('越界编号也算"没有依据"（[9] 而只有 3 篇）', async () => {
    getQaSession.mockResolvedValue(detail([turn({ answer: '水导轴承共 8 块瓦[9]。' })]));
    renderPage();

    expect(await screen.findByText(/本回答没有标注任何来源/)).toBeInTheDocument();
  });
});

// ─── live 路径（R5：这两条是"删掉接线会红"的那一半） ──────────────────────

describe('A2：live 流里"没标引用"的判定', () => {
  it('★ 只有 `sources`、后端**没有**下发 `answer_grounded` ⇒ 前端按契约现算，横幅照旧出现', async () => {
    askQuestionStream.mockResolvedValue(
      sseStream([
        ['meta', { session_id: 'sess-new', history_used: 0, retrieved_any: true }],
        ['token', { content: '水导轴承一共八块瓦，通常需要定期检查。' }],
        // 只给来源，不给结论 —— 后端版本落后 / 事件被裁剪时的兜底路径
        ['sources', { sources: SOURCES, provider: 'DeepSeek' }],
        ['done', { turn_id: 'turn-live-1' }],
      ]),
    );

    await askLive();

    expect(await screen.findByText(/本回答没有标注任何来源/)).toBeInTheDocument();
    // 真的走了流：没有来源事件时这条横幅（依赖 sources.length>0）根本不会出现
    expect(askQuestionStream).toHaveBeenCalledTimes(1);
  });

  it('★★ 后端下发的 `answer_grounded` **优先于**本地现算 ⇒ 不出横幅（钉 QA.tsx 的 sources 接线）', async () => {
    // 2026-11-23 之前这一条是反方向（后端 false + 答案带 [1] ⇒ 出横幅），现在不成立了：
    // `answer_grounded` 多了"覆盖率过门槛"这一半，"答案带 [1] 却判 false"只可能来自
    // 覆盖率不足，而那条横幅说的是"答案里没有任何 [编号]"（见 `showNotCited` 的
    // `cited.size === 0` 守卫）—— 所以它不再负责表达"覆盖率不足"。
    //
    // 保留下来的仍然是同一件事：**后端那份判定必须被读进 record**。
    // 这里刻意构造一个"后端说 true、本地契约算出 false"的输入（答案一个合法编号都没有）。
    // 拿掉 `sources` 事件里的 `answerGrounded` 接线 ⇒ 本地 false + cited=0 ⇒ 横幅出现 ⇒ 红。
    // 这种输入在真实链路上不可达（两端同契约），它只是接线守卫 —— 契约一旦漂移，
    // 以库里那份判定为准。
    askQuestionStream.mockResolvedValue(
      sseStream([
        ['meta', { session_id: 'sess-new', history_used: 0, retrieved_any: true }],
        ['token', { content: '水导轴承一共八块瓦，通常需要定期检查。' }],
        ['sources', { sources: SOURCES, provider: 'DeepSeek', answer_grounded: true }],
        ['done', { turn_id: 'turn-live-2' }],
      ]),
    );

    await askLive();

    expect(await screen.findByText(/水导轴承一共八块瓦/)).toBeInTheDocument();
    await waitFor(() => expect(askQuestionStream).toHaveBeenCalledTimes(1));
    expect(screen.queryByText(/本回答没有标注任何来源/)).toBeNull();
  });

  it('后端判 `answer_grounded=true` 且答案带 [1] ⇒ 不出横幅（反向守卫）', async () => {
    askQuestionStream.mockResolvedValue(
      sseStream([
        ['meta', { session_id: 'sess-new', history_used: 0, retrieved_any: true }],
        ['token', { content: '水导轴承共 8 块瓦[1]。' }],
        ['sources', { sources: SOURCES, provider: 'DeepSeek', answer_grounded: true }],
        ['done', { turn_id: 'turn-live-3' }],
      ]),
    );

    await askLive();

    expect(await screen.findByText(/水导轴承共 8 块瓦/)).toBeInTheDocument();
    await waitFor(() => expect(askQuestionStream).toHaveBeenCalledTimes(1));
    expect(screen.queryByText(/本回答没有标注任何来源/)).toBeNull();
  });
});

describe('A2：四道校验搬出折叠区', () => {
  it('★ 低覆盖率告警渲染在 <details> 之外（不展开也看得见）', async () => {
    getQaSession.mockResolvedValue(
      detail([
        turn({
          answer: '甲说水导轴承共 8 块瓦[1]。乙说油温上限 45 度。丙说闸门 12 分钟。',
        }),
      ]),
    );
    renderPage();

    const warn = await screen.findByText(/% 的句子标了引用/);
    expect(insideDetails(warn)).toBe(false);
  });

  it('越界编号告警同样在折叠区之外', async () => {
    getQaSession.mockResolvedValue(
      detail([turn({ answer: '水导轴承共 8 块瓦[9]。油温 45 度[2]。' })]),
    );
    renderPage();

    const warn = await screen.findByText(/回答里出现了不存在的引用/);
    expect(insideDetails(warn)).toBe(false);
  });

  it('折叠标题改成中性措辞，并写清"几篇未被答案引用"', async () => {
    getQaSession.mockResolvedValue(detail([turn()]));
    renderPage();

    // 1 条被引用 / 共 3 篇 ⇒ 2 篇未被引用
    expect(await screen.findByText(/引用来源（3 篇，其中 2 篇未被答案引用）/)).toBeInTheDocument();
  });

  it('全部被引用时也如实写"0 篇未被引用"（不夸，也不隐瞒）', async () => {
    getQaSession.mockResolvedValue(
      detail([turn({ answer: '水导轴承共 8 块瓦[1]。油温 45 度[2]。闸门 12 分钟[3]。' })]),
    );
    renderPage();

    expect(await screen.findByText(/引用来源（3 篇，其中 0 篇未被答案引用）/)).toBeInTheDocument();
  });
});

// ─── 覆盖率门槛（2026-11-23）：`answerGrounded=false` 不再等于"一个编号都没有" ──

describe('A2 × 覆盖率门槛：两条横幅各说各的事实', () => {
  it('★ 覆盖率不足（1/3 句带引用）⇒ 出"覆盖率"告警，但**不出**"没有标注任何来源"', async () => {
    // 2026-11-23 之前 `answerGrounded === false` 就等于"答案里没有 [n]"，所以那条文案是真的；
    // 门槛上线后 3 句里 1 句带标记也会 false —— 再弹"一个 [编号] 都没有"就是假话。
    // 删掉 `showNotCited` 里的 `audit.cited.size === 0` 守卫 ⇒ 这一条红。
    getQaSession.mockResolvedValue(
      detail([
        turn({ answer: '甲说水导轴承共 8 块瓦[1]。乙说油温上限 45 度。丙说闸门 12 分钟。' }),
      ]),
    );
    renderPage();

    expect(await screen.findByText(/% 的句子标了引用/)).toBeInTheDocument();
    expect(screen.queryByText(/本回答没有标注任何来源/)).toBeNull();
  });

  it('★ 文案明说「因此这一轮不计为有依据」（批准项 ②：不再只是"建议核对"）', async () => {
    // 改造前的文案只说"建议核对来源"，没说后果；而 `answerGrounded` 的第三半就是这条
    // 门槛 ⇒ 覆盖率不足时这一轮**就是**判"没有依据"。文案必须与判定说同一件事。
    // 删掉 i18n 里的"不计为有依据" ⇒ 这一条红。
    getQaSession.mockResolvedValue(
      detail([
        turn({ answer: '甲说水导轴承共 8 块瓦[1]。乙说油温上限 45 度。丙说闸门 12 分钟。' }),
      ]),
    );
    renderPage();

    const warn = await screen.findByText(/% 的句子标了引用/);
    expect(warn.textContent).toMatch(/不计为有依据/);
    // 门槛数字来自常量（不是写死的 50%）
    expect(warn.textContent).toMatch(/门槛 50%/);
    expect(warn.textContent).not.toMatch(/建议核对来源/);
  });

  it('一句引用都没有时仍然是那条"没有标注"横幅（别把上一条的门槛当成删横幅的理由）', async () => {
    getQaSession.mockResolvedValue(
      detail([turn({ answer: '甲说水导轴承共 8 块瓦。乙说油温上限 45 度。丙说闸门 12 分钟。' })]),
    );
    renderPage();

    expect(await screen.findByText(/本回答没有标注任何来源/)).toBeInTheDocument();
  });

  it('★ 一条合法引用都没有时**不**弹覆盖率告警（同一件事不说两遍）', async () => {
    // `showLowCoverage` 要求 `cited.size > 0`：0 条引用时覆盖率必然是 0%，
    // "门槛 50%"毫无信息量，而「本回答没有标注任何来源」已经把这件事说清了。
    getQaSession.mockResolvedValue(
      detail([turn({ answer: '甲说水导轴承共 8 块瓦。乙说油温上限 45 度。' })]),
    );
    renderPage();

    expect(await screen.findByText(/本回答没有标注任何来源/)).toBeInTheDocument();
    expect(screen.queryByText(/% 的句子标了引用/)).toBeNull();
  });

  it('答案里没有断言句（只有标点）⇒ **不**弹"0% 的句子标了引用"（0/0 不是 0%）', async () => {
    // `coverage` 在分母为 0 时报 0，若直接拿去比门槛，界面会说"只有 0% 的句子标了引用"——
    // 而这段文本里一句都没有。删掉 `audit.coverageApplicable` 守卫 ⇒ 这一条红。
    getQaSession.mockResolvedValue(detail([turn({ answer: '。！' })]));
    renderPage();

    expect(await screen.findByText('。！')).toBeInTheDocument();
    expect(screen.queryByText(/% 的句子标了引用/)).toBeNull();
  });

  it('★ 后端判 `answer_grounded=true` 时**不**说"不计为有依据"（不自相矛盾）', async () => {
    // live 轮：答案 3 句只有 1 句带引用（本地契约算 lowCoverage=true），但后端下发的
    // 判定是 true（契约漂移时的兜底口径 = 以库里那份为准）。
    // 若去掉 `showLowCoverage` 里的 `answerGrounded === false` 守卫 ⇒ 界面会一边
    // 采用后端的 true、一边说"这一轮不计为有依据" ⇒ 这一条红。
    askQuestionStream.mockResolvedValue(
      sseStream([
        ['meta', { session_id: 'sess-new', history_used: 0, retrieved_any: true }],
        ['token', { content: '甲说水导轴承共 8 块瓦[1]。乙说油温上限 45 度。丙说闸门 12 分钟。' }],
        ['sources', { sources: SOURCES, provider: 'DeepSeek', answer_grounded: true }],
        ['done', { turn_id: 'turn-live-4' }],
      ]),
    );

    await askLive();

    expect(await screen.findByText(/甲说水导轴承共 8 块瓦/)).toBeInTheDocument();
    await waitFor(() => expect(askQuestionStream).toHaveBeenCalledTimes(1));
    expect(screen.queryByText(/% 的句子标了引用/)).toBeNull();
    expect(screen.queryByText(/本回答没有标注任何来源/)).toBeNull();
  });
});

// ─── E②（2026-11-23 批准，只接这一条）：剥离横幅 ──────────────────────────
describe('E②：违约收纳段被剥离时告诉用户', () => {
  /** 正文合规 + 收纳段内带 `[2]`（合法编号，3 篇来源）⇒ 该整段剥离 */
  const STRIPPED = '水导轴承共 8 块瓦[1]。\n\n## 资料外补充（不来自笔记）\n锂电池还可用于储能[2]。';
  /** 收纳段里没有任何 `[n]` ⇒ 不合规判据，不剥离 */
  const KEPT = '水导轴承共 8 块瓦[1]。\n\n## 资料外补充（不来自笔记）\n这一段是模型自己的补充。';
  /** 收纳段里带**越界**编号 ⇒ 剥离 + 文案必须点明越界 */
  const STRIPPED_INVALID =
    '水导轴承共 8 块瓦[1]。\n\n## 资料外补充（不来自笔记）\n锂电池还可用于储能[9]。';

  it('★ `outOfSourceStripped=true` ⇒ 出现"不来自你的资料，已剥离"横幅（并带字数）', async () => {
    getQaSession.mockResolvedValue(detail([turn({ answer: STRIPPED })]));
    renderPage();

    const warn = await screen.findByText(/不来自你的资料，已从引用核对中剥离/);
    expect(warn).toBeInTheDocument();
    // 字数来自 `strippedChars`（不是写死的数字）
    expect(warn.textContent).toMatch(/（\d+ 字）/);
    // 与其它引用告警一样：搬出折叠区，不展开也看得见
    expect(insideDetails(warn)).toBe(false);
  });

  it('`outOfSourceStripped=false`（收纳段里没有 [n]）⇒ 不出这条横幅', async () => {
    getQaSession.mockResolvedValue(detail([turn({ answer: KEPT })]));
    renderPage();

    expect(await screen.findByText(/水导轴承共 8 块瓦/)).toBeInTheDocument();
    expect(screen.queryByText(/不来自你的资料，已从引用核对中剥离/)).toBeNull();
  });

  it('★ `hadInvalidRefs=true` ⇒ 文案额外点明"含越界引用"（不许只写"剥了 N 字"）', async () => {
    getQaSession.mockResolvedValue(detail([turn({ answer: STRIPPED_INVALID })]));
    renderPage();

    const warn = await screen.findByText(/其中还含有不存在的引用/);
    expect(warn).toBeInTheDocument();
    expect(warn.textContent).toMatch(/\[9\]/);
  });

  it('横向对照：剥离横幅与"越界引用"告警是两条独立的提示（都出现，不互相顶替）', async () => {
    getQaSession.mockResolvedValue(detail([turn({ answer: STRIPPED_INVALID })]));
    renderPage();

    expect(await screen.findByText(/回答里出现了不存在的引用/)).toBeInTheDocument();
    expect(await screen.findByText(/其中还含有不存在的引用/)).toBeInTheDocument();
  });
});
