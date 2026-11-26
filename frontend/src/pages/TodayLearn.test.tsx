/**
 * 今日学习页：接口失败的可见性（2026-11 审计 05-M5）
 *
 * 历史事故：loadData 的四连 `.catch(() => null)` 让外层 catch 不可达——
 * 四个接口全挂时页面照常渲染空壳统计、无任何提示（对比 Dashboard 有
 * 「部分数据加载失败」提示条）。修复后：全失败给出可见错误，部分失败
 * 沿用已得数据不打扰用户。
 *
 * 本文件此前是「5 个零单测页面」之一（审计 05-M2）；先补本页行为最要紧
 * 的这一条，其余交互面按 C8 挂账补齐。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { screen, waitFor } from '@testing-library/react';

import * as client from '../api/client';
import TodayLearn from './TodayLearn';
import { renderWithProviders } from '../test/render';

vi.mock('../api/client', async (importOriginal) => {
  const actual = await importOriginal<Record<string, unknown>>();
  return {
    ...actual,
    getReviewStats: vi.fn(),
    getDailyReport: vi.fn(),
    getWeakPoints: vi.fn(),
    getDailyPlan: vi.fn(),
    getDueQuizzes: vi.fn(),
    submitAnswer: vi.fn(),
  };
});

function renderPage() {
  return renderWithProviders(<TodayLearn />, { route: '/today' });
}

describe('今日学习：接口失败的可见性', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('★ 四个接口全挂时必须给出可见错误，而不是渲染空壳', async () => {
    vi.mocked(client.getReviewStats).mockRejectedValue(new Error('boom'));
    vi.mocked(client.getDailyReport).mockRejectedValue(new Error('boom'));
    vi.mocked(client.getWeakPoints).mockRejectedValue(new Error('boom'));
    vi.mocked(client.getDailyPlan).mockRejectedValue(new Error('boom'));

    renderPage();

    await waitFor(() => {
      expect(screen.getByText(/失败/)).toBeInTheDocument();
    });
  });

  it('部分失败时沿用数据，不显示全页错误', async () => {
    vi.mocked(client.getReviewStats).mockResolvedValue({ due_total: 5 } as never);
    vi.mocked(client.getDailyReport).mockResolvedValue({} as never);
    vi.mocked(client.getWeakPoints).mockRejectedValue(new Error('boom'));
    vi.mocked(client.getDailyPlan).mockRejectedValue(new Error('boom'));

    renderPage();

    await waitFor(() => {
      expect(screen.queryByText(/失败/)).not.toBeInTheDocument();
    });
  });
});
