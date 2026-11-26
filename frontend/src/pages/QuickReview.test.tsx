/**
 * @file 快速复习页首批行为测试（C8，2026-11-20）
 *
 * 本页此前是「零单测页面」之一（审计 05-M2 / C8 挂账）。快速复习的独有面
 * （与答题复习共用的会话逻辑由 `Review.test.tsx` / `useQuizSession` 覆盖）：
 *
 * | 行为 | 拆坏了会怎样 |
 * |---|---|
 * | 渲染题目与进度 | 打开就是空白，用户以为没题 |
 * | 提交走**带 noteId 的独立入口** | 打到普通复习端点 → 被每日额度挡住 |
 * | 完成后「再来一次」重新拉题 | 第二轮刷的是旧会话 / 直接没反应 |
 *
 * 「提交成功后刷新」有两条面：判分结果**就地**显示（本文件第 2 条）与
 * 「再来一次」的重新取数（第 3 条，getQuickReview 第二次调用）。
 */
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  getQuickReview,
  submitQuickReviewAnswer,
  type DueQuiz,
  type SubmitAnswerResponse,
} from '../api/client';
import QuickReview from './QuickReview';
// ⚠️ 用 `QueryWrapper` + 显式 `<Route>` 而不是 `renderWithProviders({route})`：
// 页面用 `useParams` 取 `noteId`，光有 MemoryRouter 上下文取不到参数
// （同 `NoteDetail.test.tsx` 的说明）。
import { QueryWrapper } from '../test/render';

vi.mock('../api/client', () => ({
  getQuickReview: vi.fn(),
  submitQuickReviewAnswer: vi.fn(),
}));
vi.mock('../components/Toast', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));

const mockedGet = vi.mocked(getQuickReview);
const mockedSubmit = vi.mocked(submitQuickReviewAnswer);

function makeQuiz(over: Partial<DueQuiz> = {}): DueQuiz {
  return {
    id: 'q1',
    card_id: 'c1',
    note_id: 'n-1',
    question_type: 'fill_blank',
    difficulty: 'medium',
    question: '浮充是什么？',
    options: null,
    next_review_at: null,
    review_count: 2,
    interval: 3,
    easiness_factor: 2.5,
    repetition: 2,
    ...over,
  };
}

function makeResult(over: Partial<SubmitAnswerResponse> = {}): SubmitAnswerResponse {
  return {
    quiz_id: 'q1',
    is_correct: true,
    quality: 4,
    correct_answer: '蓄电池的一种恒压运行方式',
    explanation: null,
    options: null,
    question_type: 'fill_blank',
    sm2: {
      interval: 6,
      repetition: 2,
      easiness_factor: 2.5,
      next_review_at: '2026-11-21T04:00:00+00:00',
      rating: 3,
      predicted_retention: 0.62,
    },
    self_rating: null,
    grading_method: 'fill_blank',
    needs_self_assessment: false,
    completing_placeholder: false,
    grading_reason: null,
    grading_detail: null,
    ...over,
  };
}

function makeDueResponse(items: DueQuiz[]) {
  return { items, total: items.length, remaining_quota: 10, daily_limit: 10 };
}

function renderPage() {
  return render(
    <QueryWrapper>
      <MemoryRouter initialEntries={['/review/quick/n-1']}>
        <Routes>
          <Route path="/review/quick/:noteId" element={<QuickReview />} />
        </Routes>
      </MemoryRouter>
    </QueryWrapper>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  // 会话进度持久化按 `quick:n-1` 落 localStorage —— 不清的话
  // 前一条用例做过的题会被"恢复"进下一条（submitted=true），假绿。
  Object.keys(localStorage)
    .filter((k) => k.startsWith('engramnote:quiz:v1:'))
    .forEach((k) => localStorage.removeItem(k));
  mockedGet.mockResolvedValue(
    makeDueResponse([makeQuiz(), makeQuiz({ id: 'q2', question: '均充是什么？' })]),
  );
});

describe('快速复习页（C8 首批）', () => {
  it('★ 渲染：标题、题目、进度与返回入口齐活', async () => {
    renderPage();

    expect(await screen.findByText('浮充是什么？')).toBeInTheDocument();
    // 页面标题（PageHeader 的 h1）
    expect(screen.getByRole('heading', { name: '快速复习' })).toBeInTheDocument();
    // 进度计数：2 道题，停在第 1 道
    expect(screen.getByText('1 / 2')).toBeInTheDocument();
    // 返回笔记的入口在答题中也要可用（走错门时有路可退）
    expect(screen.getByRole('button', { name: '返回笔记' })).toBeInTheDocument();
  });

  it('★ 提交成功后判分结果就地显示（提交走带 noteId 的独立入口）', async () => {
    mockedSubmit.mockResolvedValue(makeResult());
    renderPage();
    await screen.findByText('浮充是什么？');

    await userEvent.type(screen.getByPlaceholderText('请输入答案...'), '恒压运行');
    await userEvent.click(screen.getByRole('button', { name: '提交答案' }));

    expect(await screen.findByText('回答正确!')).toBeInTheDocument();
    // 快速复习的提交必须带 noteId（后端按它豁免每日额度）
    await waitFor(() => expect(mockedSubmit).toHaveBeenCalledTimes(1));
    expect(mockedSubmit).toHaveBeenCalledWith(
      'n-1',
      'q1',
      '恒压运行',
      expect.any(Number),
      undefined,
    );
  });

  it('★ 做完进完成页后，「再来一次」重新拉取题目', async () => {
    mockedSubmit.mockResolvedValue(makeResult());
    renderPage();
    await screen.findByText('浮充是什么？');

    // 两道题各答一次，最后一题点「完成复习」进完成页
    await userEvent.type(screen.getByPlaceholderText('请输入答案...'), '恒压运行');
    await userEvent.click(screen.getByRole('button', { name: '提交答案' }));
    await screen.findByText('回答正确!');
    await userEvent.click(screen.getByRole('button', { name: '下一题' }));
    await screen.findByText('均充是什么？');
    await userEvent.type(screen.getByPlaceholderText('请输入答案...'), '恒压运行');
    await userEvent.click(screen.getByRole('button', { name: '提交答案' }));
    await screen.findByText('回答正确!');
    // 最后一题上的按钮文案是「完成复习」（isLast ⇒ finishReview）
    await userEvent.click(screen.getByRole('button', { name: '完成复习' }));

    expect(await screen.findByText('复习完成')).toBeInTheDocument();

    // 「再来一次」= 重新取数（重新拉题而不是重复走 SM-2 调度）
    await userEvent.click(screen.getByRole('button', { name: '再来一次' }));
    await waitFor(() => expect(mockedGet).toHaveBeenCalledTimes(2));

    // 重拉后离开完成页、回到答题界面（题号条回来了）。
    // ⚠️ 进度持久化会把**刚才那轮的作答**恢复进来（`useQuizSession.replaceAll`
    // 的既有行为，迁移前后一致）—— 所以断言的是"回到答题界面"而不是
    // "回到空白的第 1 题"：那条才是本次迁移真正要守住的行为。
    expect(screen.queryByText('复习完成')).not.toBeInTheDocument();
    expect(screen.getByRole('group', { name: '题目导航' })).toBeInTheDocument();
    expect(screen.getByText(/\/ 2/)).toBeInTheDocument();
  });
});
