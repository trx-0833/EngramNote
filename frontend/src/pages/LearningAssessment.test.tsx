/**
 * @file 学习评估页首批行为测试（C8，2026-11-20）
 *
 * 本页此前是「零单测页面」之一（审计 05-M2 / C8 挂账）。评估/出题/提交是
 * 消耗 AI 评判的写操作，不适合在单测里全链路跑；首批钉**模式切换的骨架** ——
 * 两种评估模式的入口与切换后各自的取数面（C7 迁移后由三条 query 承载，
 * 切换本身就是"哪条 query 该启用"的开关）：
 *
 * | 行为 | 拆坏了会怎样 |
 * |---|---|
 * | 两种模式入口可见、默认停在「笔记比对」 | 用户不知道有第二种评估方式 |
 * | 切到「开放性问题」后 compare 子标签消失、quiz 面板出现 | 切换失灵 = 整页锁死在一种模式 |
 * | compare 的「手动选择」能列出学习资料 / 我的笔记两个分区 | 选不了笔记 ⇒ 比无从比起 |
 */
import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { getNoteLinks, getNotes, type Note } from '../api/client';
import LearningAssessment from './LearningAssessment';
import { renderWithProviders } from '../test/render';

// 写操作（评估/出题/提交）在工厂里 mock 掉即可 —— 本组用例不触发它们，
// 页面 import 到的就是 mock 版，测试文件本身不必引用这些名字
vi.mock('../api/client', () => ({
  getNotes: vi.fn(),
  compareAssessment: vi.fn(),
  generateQuiz: vi.fn(),
  submitQuizAnswers: vi.fn(),
  getNoteLinks: vi.fn(),
}));
vi.mock('../components/Toast', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));

const mockedNotes = vi.mocked(getNotes);
const mockedLinks = vi.mocked(getNoteLinks);

function makeNote(over: Partial<Note> = {}) {
  return {
    id: 'm-1',
    title: '电力系统讲义',
    status: 'converted',
    note_role: 'material',
    source_type: 'pdf',
    created_at: '2026-09-01T10:00:00Z',
    updated_at: '2026-09-02T10:00:00Z',
    ...over,
  } as Note;
}

/** 三条 query 各自的取数面（按调用参数分流，与页面里的调用形态一致） */
const materialNote = makeNote();
const personalNote = makeNote({
  id: 'p-1',
  title: '我的浮充笔记',
  status: 'cleaned',
  note_role: 'personal_note',
});

function stubNotesApi() {
  mockedNotes.mockImplementation(async (_page, _size, _keyword, role) => {
    if (role === 'personal_note') {
      return { items: [personalNote], total: 1 } as never;
    }
    return { items: [materialNote, personalNote], total: 2 } as never;
  });
}

function renderPage() {
  return renderWithProviders(<LearningAssessment />, { route: '/assessment' });
}

beforeEach(() => {
  vi.clearAllMocks();
  stubNotesApi();
  // 已链接对比模式会逐个问 personal_note 的链接关系 —— 桩成"没有链接"
  mockedLinks.mockResolvedValue({
    linked_materials: [],
    linked_personal_notes: [],
    dangling_links: [],
  } as never);
});

describe('学习评估页：模式切换的骨架（C8 首批）', () => {
  it('★ 两种评估模式入口可见，默认停在「笔记比对」', async () => {
    renderPage();

    const compare = await screen.findByRole('button', { name: '笔记比对' });
    expect(compare).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '开放性问题' })).toBeInTheDocument();
    // 默认 compare：compare 的子标签（已链接对比 / 手动选择）在场。
    // ⚠️ 子标签渲染在"笔记列表加载完"之后 —— 用 findBy 等数据到位，而不是
    // 拿"模式按钮已在场"当"子标签也在场"（前者不依赖取数）。
    expect(await screen.findByRole('button', { name: '已链接对比' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '手动选择' })).toBeInTheDocument();
    expect(compare.className).toContain('segment-btn-active');
  });

  it('★ 点「开放性问题」切到 quiz 模式：compare 子标签让位给 quiz 面板', async () => {
    renderPage();
    await screen.findByRole('button', { name: '笔记比对' });

    await userEvent.click(screen.getByRole('button', { name: '开放性问题' }));

    // quiz 模式的独有入口出现了……
    expect(screen.getByRole('button', { name: '开放性问题' }).className).toContain(
      'segment-btn-active',
    );
    expect(screen.getByLabelText('使用已链接的笔记')).toBeInTheDocument();
    // ……compare 的子标签不再渲染（不是"还挂着但点了没用"）
    expect(screen.queryByRole('button', { name: '已链接对比' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '手动选择' })).not.toBeInTheDocument();
    // quiz 的手动选择模式默认列出学习资料（可评估笔记列表已到位）
    expect(await screen.findByText('电力系统讲义')).toBeInTheDocument();
  });

  it('★ compare 的「手动选择」：学习资料 / 我的笔记两个分区各列各的', async () => {
    renderPage();
    await screen.findByRole('button', { name: '已链接对比' });

    await userEvent.click(screen.getByRole('button', { name: '手动选择' }));

    expect(await screen.findByText('学习资料')).toBeInTheDocument();
    expect(screen.getByText('我的笔记')).toBeInTheDocument();
    // 分区各自列各自的笔记（note_role 分流，串了就选错对象）。
    // 卡片是 `<label><input type=checkbox><span>标题</span><span>pdf</span></label>`，
    // 可访问名是"标题 + 来源徽章"——按正则找 checkbox，不按整串 label 文本。
    expect(await screen.findByRole('checkbox', { name: /电力系统讲义/ })).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: /我的浮充笔记/ })).toBeInTheDocument();
  });
});
