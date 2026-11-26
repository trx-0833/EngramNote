/**
 * @file 知识卡片详情页首批行为测试（C8，2026-11-20）
 *
 * 本页是「已迁 useQuery 但零单测」的页面（迁移 5.2 / C1 装了 query，
 * 行为却没人钉）。首批钉**详情页的本分**：
 *
 * | 行为 | 拆坏了会怎样 |
 * |---|---|
 * | 标题/内容/来源笔记渲染 | 打开是空白或错误态，用户以为卡片丢了 |
 * | 掌握度环只在 `mastery_level > 0` 时渲染 | 未复习的卡片挂一个"掌握度 0%"的环 |
 * | 「返回」真的退回列表 | 深链接进来的人困在详情页 |
 *
 * 路由按 App.tsx 的真实形状搭（`/cards/:cardId` + 列表页 `/cards` 作后退目标），
 * 渲染用 `QueryWrapper` + 显式 `<Route>` —— `useParams` 光有 MemoryRouter
 * 上下文取不到参数（同 `NoteDetail.test.tsx` 的说明）。
 */
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { getKnowledgeCard, getQuestions, type KnowledgeCard } from '../api/client';
import CardDetail from './CardDetail';
import { QueryWrapper } from '../test/render';

// 只 import 断言要用到的两个；update/delete 在工厂里 mock 掉即可
// （页面 import 到的就是 mock 版，测试文件本身不必引用它们）
vi.mock('../api/client', () => ({
  getKnowledgeCard: vi.fn(),
  getQuestions: vi.fn(),
  updateKnowledgeCard: vi.fn(),
  deleteKnowledgeCard: vi.fn(),
}));
vi.mock('../components/Toast', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));

const mockedCard = vi.mocked(getKnowledgeCard);
const mockedQuestions = vi.mocked(getQuestions);

function makeCard(over: Partial<KnowledgeCard> = {}): KnowledgeCard {
  return {
    id: 'c-1',
    user_id: 'u-1',
    title: '浮充的定义',
    content: '浮充是蓄电池的一种恒压运行方式。',
    card_type: 'definition',
    card_category: 'regular',
    chapter_title: '第二章 蓄电池',
    summary: '浮充：恒压、浮充状态下蓄电池组的运行方式。',
    note_id: 'n-1',
    note_title: '锂离子电池的浮充与均充',
    mastery_level: 60,
    is_difficulty: false,
    is_key_point: false,
    created_at: '2026-09-01T10:00:00Z',
    updated_at: '2026-09-02T10:00:00Z',
    ...over,
  };
}

/** 列表页的占位：断言「返回」真的把人送回 /cards 用 */
function CardsListProbe() {
  return <div>卡片列表占位</div>;
}

function renderPage({ initial = ['/cards/c-1'] }: { initial?: string[] } = {}) {
  return render(
    <QueryWrapper>
      <MemoryRouter initialEntries={initial}>
        <Routes>
          <Route path="/cards" element={<CardsListProbe />} />
          <Route path="/cards/:cardId" element={<CardDetail />} />
        </Routes>
      </MemoryRouter>
    </QueryWrapper>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  mockedQuestions.mockResolvedValue({ items: [], total: 0 } as never);
});

describe('知识卡片详情页（C8 首批）', () => {
  it('★ 渲染卡片本体：标题（h1）、内容、来源笔记链接与章节摘要', async () => {
    mockedCard.mockResolvedValue(makeCard());
    renderPage();

    // 标题是这一页的 h1（实体标题，见页面注释）
    expect(await screen.findByRole('heading', { name: '浮充的定义' })).toBeInTheDocument();
    expect(screen.getByText('浮充是蓄电池的一种恒压运行方式。')).toBeInTheDocument();
    // 来源笔记是真链接：标题可读、指向那篇笔记
    expect(screen.getByRole('link', { name: '锂离子电池的浮充与均充' })).toHaveAttribute(
      'href',
      '/notes/n-1',
    );
    // 章节摘要区块可见
    expect(screen.getByRole('heading', { name: '章节摘要' })).toBeInTheDocument();
    expect(screen.getByText(/浮充：恒压/)).toBeInTheDocument();
  });

  it('★ 掌握度环跟着 mastery_level：已复习（> 0）显示，未复习（0）不显示', async () => {
    // 已复习：环 + "掌握度 NN%" 文字（环本体 aria-hidden，数值在可见文字里）
    mockedCard.mockResolvedValue(makeCard({ mastery_level: 60 }));
    const reviewed = renderPage();
    await screen.findByRole('heading', { name: '浮充的定义' });
    expect(screen.getByText('掌握度 60%')).toBeInTheDocument();
    // ⚠️ 先卸载再渲染第二份：testing-library 的 render 是追加进 body 的，
    // 两份同时在场时第一份的"掌握度 60%"会污染第二份的断言
    reviewed.unmount();

    // 反向：未复习过的卡片不渲染"掌握度 0%"（`> 0` 才画，见页面的判据注释）
    mockedCard.mockResolvedValue(makeCard({ mastery_level: 0 }));
    renderPage();
    await screen.findByRole('heading', { name: '浮充的定义' });
    expect(screen.queryByText(/掌握度/)).not.toBeInTheDocument();
  });

  it('★ 「返回」真的退回列表：从列表点进来的，后退一步回到 /cards', async () => {
    mockedCard.mockResolvedValue(makeCard());
    // 两级历史：先停在列表，再进详情 —— useBackToList 读 history 深度走 navigate(-1)
    renderPage({ initial: ['/cards', '/cards/c-1'] });
    await screen.findByRole('heading', { name: '浮充的定义' });

    await userEvent.click(screen.getByRole('button', { name: '返回' }));

    expect(await screen.findByText('卡片列表占位')).toBeInTheDocument();
  });
});

/**
 * 契约放宽后的两处 null（2026-11-25，Y4）
 *
 * 后端 `KnowledgeCardResponse.note_id` 与 `QuizItemResponse.card_id` 都改成了
 * `string | null`（库里两列本来就可空：物理删除笔记时"提升核心卡片"置 NULL /
 * 重跑理解把旧卡的题目断链）。生成类型随之变成 `string | null | undefined`，
 * 于是本页这两处判断必须重新确认**在 null 时仍然安全**：
 *
 * | 位置 | null 时的正确行为 |
 * |---|---|
 * | `getQuestions(1, 20, cardData.note_id ?? undefined)` | "不按笔记过滤"，不是把 `null` 当字符串传下去 |
 * | `q.card_id === cardId` | `null` 恒不等于任何 id ⇒ 孤儿题被过滤掉（不会被渲染成这张卡的题） |
 */
describe('契约放宽：note_id / card_id 为 null', () => {
  it('★ 独立卡片（note_id = null）⇒ 题目查询不带笔记过滤，页面照常渲染', async () => {
    mockedCard.mockResolvedValue(makeCard({ note_id: null, note_title: '独立卡片' }));
    renderPage();

    await screen.findByRole('heading', { name: '浮充的定义' });

    // 第三个参数必须是 undefined：传 `null` 会让后端收到 `note_id=null` 这个字符串
    expect(mockedQuestions).toHaveBeenCalledWith(1, 20, undefined);
  });

  it('★ card_id = null 的孤儿题被过滤掉，正常题照常显示', async () => {
    mockedCard.mockResolvedValue(makeCard());
    const baseQuiz = {
      user_id: 'u-1',
      note_id: 'n-1',
      note_title: '',
      question_type: 'choice' as const,
      difficulty: 'easy' as const,
      options: null,
      explanation: null,
      metadata_: null,
      created_at: '2026-09-01T10:00:00Z',
      updated_at: '2026-09-02T10:00:00Z',
    };
    mockedQuestions.mockResolvedValue({
      items: [
        { ...baseQuiz, id: 'q-ok', card_id: 'c-1', question: '属于这张卡片的题', answer: 'A' },
        {
          ...baseQuiz,
          id: 'q-orphan',
          card_id: null,
          question: '原卡片已重建的孤儿题',
          answer: 'B',
        },
      ],
      total: 2,
      page: 1,
      page_size: 20,
    } as never);

    renderPage();
    await screen.findByRole('heading', { name: '浮充的定义' });

    expect(await screen.findByText(/属于这张卡片的题/)).toBeInTheDocument();
    expect(screen.queryByText(/原卡片已重建的孤儿题/)).not.toBeInTheDocument();
    // 计数也只算属于这张卡的那一道（`===` 比较在 null 时为 false，不是抛错）
    expect(screen.getByRole('heading', { name: '关联题目 (1)' })).toBeInTheDocument();
  });
});
