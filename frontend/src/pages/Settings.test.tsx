/**
 * 设置页（PC）交互测试
 *
 * 重点不是"渲染出文字"，而是**写入是否真的带着正确的段与字段**：
 * 设置页的每一步都会打到 `PATCH /api/settings`，服务层据此联动 review /
 * reminder；这里用 mock 把请求形状钉住。
 */
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient } from '@tanstack/react-query';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import Settings from './Settings';
import { renderWithProviders } from '../test/render';
import { LocaleProvider } from '../i18n';
import { ToastProvider } from '../components/Toast';
import { ConfirmProvider } from '../components/ConfirmProvider';
import { AuthProvider } from '../contexts/AuthContext';
import {
  getBackupStatus,
  getSettings,
  getSettingsUsage,
  patchSettings,
  triggerBackupNow,
} from '../api/settings';
import { exportAllData } from '../api/export';
import { getReviewStats } from '../api/review';
import { getLlmUsage } from '../api/llm';
import { getDevicePrefs, setDevicePref } from '../utils/devicePrefs';

vi.mock('../api/settings', () => ({
  getSettings: vi.fn(),
  patchSettings: vi.fn(),
  getSettingsUsage: vi.fn(),
  getBackupStatus: vi.fn(),
  triggerBackupNow: vi.fn(),
}));
vi.mock('../api/export', () => ({ exportAllData: vi.fn() }));
vi.mock('../api/review', () => ({ getReviewStats: vi.fn() }));
vi.mock('../api/llm', () => ({ getLlmUsage: vi.fn() }));

const mockedGet = vi.mocked(getSettings);
const mockedPatch = vi.mocked(patchSettings);
const mockedUsage = vi.mocked(getSettingsUsage);
const mockedStats = vi.mocked(getReviewStats);
const mockedLlm = vi.mocked(getLlmUsage);
const mockedBackupStatus = vi.mocked(getBackupStatus);
const mockedBackupNow = vi.mocked(triggerBackupNow);
const mockedExportAll = vi.mocked(exportAllData);

const BASE = {
  locale: 'zh-CN',
  study: {
    daily_review_limit: 10,
    desired_retention: 0.9,
    max_interval_days: 3650,
  },
  reminders: { email_enabled: true, email_hour: 9, email_configured: true },
  content: {
    output_locale: 'follow' as const,
    card_max_new_per_run: 500,
    clean_simplify_formula: false,
    clean_normalize_spacing: true,
    clean_normalize_heading_levels: true,
  },
  account: { email: 'lin@example.com', username: 'lin' },
  about: { app_version: '0.1.0', app_env: 'prod' },
};

function Providers({ children }: { children: React.ReactNode }) {
  return (
    <LocaleProvider>
      <ToastProvider>
        <ConfirmProvider>
          <AuthProvider>{children}</AuthProvider>
        </ConfirmProvider>
      </ToastProvider>
    </LocaleProvider>
  );
}

function renderSettings() {
  return renderWithProviders(
    <Providers>
      <Settings />
    </Providers>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.removeItem('engramnote:device-prefs:v1');
  document.documentElement.style.fontSize = '';
  window.history.replaceState(null, '', '/');
  Element.prototype.scrollIntoView = vi.fn();
  setDevicePref('fontScale', 'md');
  setDevicePref('reduceMotion', false);
  setDevicePref('sidebarCollapsed', false);
  setDevicePref('adhdDefault', false);
  setDevicePref('desktopNotifications', true);
  setDevicePref('quietStart', 22);
  setDevicePref('quietEnd', 8);
  mockedGet.mockResolvedValue(BASE);
  mockedUsage.mockResolvedValue({
    storage: { used_bytes: 1024 ** 3, quota_bytes: 5 * 1024 ** 3 },
  });
  mockedStats.mockResolvedValue({
    today_done: 3,
    daily_limit: 10,
    due_count: 4,
    today_correct: 2,
    today_accuracy: 66.7,
    total_reviews: 30,
    total_correct: 20,
    total_accuracy: 66.7,
    total_quizzes: 40,
  } as never);
  mockedBackupStatus.mockResolvedValue({
    backup_dir: 'D:/somewhere/_backup',
    snapshot_count: 3,
    total_size_bytes: 123456,
    last_success_at: '2026-11-18T00:30:00',
    retention_keep: 14,
  } as never);
  mockedBackupNow.mockResolvedValue({ mode: 'queued', task_id: 'task-1', ok: null } as never);
  mockedExportAll.mockResolvedValue({
    blob: new Blob(['zip-bytes']),
    filename: 'engramnote-full-export-20261119-120000.zip',
  });
  mockedLlm.mockResolvedValue({
    since: '2026-10-06T00:00:00Z',
    until: '2026-11-05T00:00:00Z',
    group_by: 'none',
    currency: null,
    totals: {
      calls: 12,
      total_tokens: 150,
      cost: 0,
    },
    groups: [],
    price_configured: false,
    quota: {
      cost_enforceable: false,
      cost_limit: 0,
      cost_used: 0,
      token_limit: 0,
      token_used: 0,
      unlimited: true,
    },
    cache: {},
  } as never);
  mockedPatch.mockImplementation(async (body) => ({
    ...BASE,
    study: {
      ...BASE.study,
      daily_review_limit:
        typeof body.study?.daily_review_limit === 'number'
          ? body.study.daily_review_limit
          : BASE.study.daily_review_limit,
      desired_retention:
        typeof body.study?.desired_retention === 'number'
          ? body.study.desired_retention
          : BASE.study.desired_retention,
      max_interval_days:
        typeof body.study?.max_interval_days === 'number'
          ? body.study.max_interval_days
          : BASE.study.max_interval_days,
    },
    reminders: {
      ...BASE.reminders,
      email_enabled:
        typeof body.reminders?.email_enabled === 'boolean'
          ? body.reminders.email_enabled
          : BASE.reminders.email_enabled,
      email_hour:
        typeof body.reminders?.email_hour === 'number'
          ? body.reminders.email_hour
          : BASE.reminders.email_hour,
    },
    content: {
      ...BASE.content,
      output_locale: body.content?.output_locale ?? BASE.content.output_locale,
      card_max_new_per_run:
        typeof body.content?.card_max_new_per_run === 'number'
          ? body.content.card_max_new_per_run
          : BASE.content.card_max_new_per_run,
      clean_simplify_formula:
        typeof body.content?.clean_simplify_formula === 'boolean'
          ? body.content.clean_simplify_formula
          : BASE.content.clean_simplify_formula,
      clean_normalize_spacing:
        typeof body.content?.clean_normalize_spacing === 'boolean'
          ? body.content.clean_normalize_spacing
          : BASE.content.clean_normalize_spacing,
      clean_normalize_heading_levels:
        typeof body.content?.clean_normalize_heading_levels === 'boolean'
          ? body.content.clean_normalize_heading_levels
          : BASE.content.clean_normalize_heading_levels,
    },
  }));
});

describe('Settings 页', () => {
  it('渲染设置快照（账号、版本、存储用量）', async () => {
    renderSettings();
    expect(await screen.findByRole('heading', { name: '设置' })).toBeInTheDocument();
    expect(screen.getByRole('region', { name: '学习节奏' })).toBeInTheDocument();
    expect(screen.getByRole('region', { name: '内容与生成' })).toBeInTheDocument();
    expect(await screen.findByText('lin@example.com')).toBeInTheDocument();
    expect(screen.getByText('0.1.0')).toBeInTheDocument();
    expect(screen.getByText('1.00 GB / 5.00 GB')).toBeInTheDocument();
    expect(screen.getByText('已结算 3 / 10 道 · 还剩 7 道')).toBeInTheDocument();
    expect(screen.getByText('150 tokens · 12 次调用')).toBeInTheDocument();
    expect(screen.getByText('未配置单价')).toBeInTheDocument();
    expect(screen.getByText('当前浏览器不支持桌面通知。')).toBeInTheDocument();
  });

  it('保存时只取消 settings 精确 key，不误伤子查询', async () => {
    const spy = vi.spyOn(QueryClient.prototype, 'cancelQueries');
    const user = userEvent.setup();
    renderSettings();

    const input = (await screen.findByLabelText('每日复习上限')) as HTMLInputElement;
    await user.clear(input);
    await user.type(input, '20');
    await user.tab();

    await waitFor(() => expect(spy).toHaveBeenCalledWith({ queryKey: ['settings'], exact: true }));
    spy.mockRestore();
  });

  it('修改每日上限：PATCH 只带 study.daily_review_limit', async () => {
    const user = userEvent.setup();
    renderSettings();

    const input = await screen.findByLabelText('每日复习上限');
    await user.clear(input);
    await user.type(input, '20');
    await user.tab();

    await waitFor(() =>
      expect(mockedPatch).toHaveBeenCalledWith({ study: { daily_review_limit: 20 } }),
    );
    expect(await screen.findByText('已保存')).toBeInTheDocument();
  });

  it('越界值不发请求，输入框回到服务端值', async () => {
    const user = userEvent.setup();
    renderSettings();

    const input = (await screen.findByLabelText('每日复习上限')) as HTMLInputElement;
    await user.clear(input);
    await user.type(input, '4');
    await user.tab();

    expect(mockedPatch).not.toHaveBeenCalled();
    expect(input.value).toBe('10');
  });

  it('关闭邮件提醒：PATCH 只带 reminders.email_enabled', async () => {
    const user = userEvent.setup();
    renderSettings();

    const toggle = await screen.findByRole('checkbox', { name: '邮件提醒' });
    await user.click(toggle);

    await waitFor(() =>
      expect(mockedPatch).toHaveBeenCalledWith({ reminders: { email_enabled: false } }),
    );
  });

  it('修改发送时间：PATCH 只带 reminders.email_hour', async () => {
    const user = userEvent.setup();
    renderSettings();

    await user.selectOptions(await screen.findByLabelText('发送时间'), '7');

    await waitFor(() => expect(mockedPatch).toHaveBeenCalledWith({ reminders: { email_hour: 7 } }));
  });

  it('高级排期：留存率和最长间隔分别提交', async () => {
    const user = userEvent.setup();
    renderSettings();

    await user.selectOptions(await screen.findByLabelText('目标留存率'), '0.95');
    await waitFor(() =>
      expect(mockedPatch).toHaveBeenCalledWith({
        study: { desired_retention: 0.95 },
      }),
    );

    await user.selectOptions(await screen.findByLabelText('最长间隔'), '365');
    await waitFor(() =>
      expect(mockedPatch).toHaveBeenCalledWith({
        study: { max_interval_days: 365 },
      }),
    );
  });

  it('部署默认值不在预设档位时，下拉框仍有可见选中项', async () => {
    mockedGet.mockResolvedValueOnce({
      ...BASE,
      study: { ...BASE.study, desired_retention: 0.87, max_interval_days: 1000 },
    } as never);
    renderSettings();

    const retention = (await screen.findByLabelText('目标留存率')) as HTMLSelectElement;
    expect(retention.value).toBe('0.87');
    expect(
      (within(retention).getByRole('option', { name: /部署默认/ }) as HTMLOptionElement).selected,
    ).toBe(true);

    const maxInterval = (await screen.findByLabelText('最长间隔')) as HTMLSelectElement;
    expect(maxInterval.value).toBe('1000');
    expect(
      (within(maxInterval).getByRole('option', { name: /部署默认/ }) as HTMLOptionElement).selected,
    ).toBe(true);
  });

  it('内容与生成：语言、卡片上限、清洗开关都走 content 段', async () => {
    const user = userEvent.setup();
    renderSettings();

    const contentRegion = await screen.findByRole('region', { name: '内容与生成' });
    await user.click(within(contentRegion).getByRole('button', { name: 'English' }));
    await waitFor(() =>
      expect(mockedPatch).toHaveBeenCalledWith({
        content: { output_locale: 'en' },
      }),
    );

    const cap = await screen.findByLabelText('单次生成卡片上限');
    await user.clear(cap);
    await user.type(cap, '50');
    await user.tab();
    await waitFor(() =>
      expect(mockedPatch).toHaveBeenCalledWith({
        content: { card_max_new_per_run: 50 },
      }),
    );

    await user.click(await screen.findByRole('checkbox', { name: /简单公式去掉/ }));
    await waitFor(() =>
      expect(mockedPatch).toHaveBeenCalledWith({
        content: { clean_simplify_formula: true },
      }),
    );
  });

  // ---- 三条清洗开关的文案与样本（C4，2026-11-22）----
  //
  // 这一组的判据不是"渲染出来了"，而是**用户能不能认出这是他要的东西**：
  // 他原话写在 `使用时的想法.txt:5-8`，而旧的标签叫"简化公式 / 规范化空格 /
  // 规范化标题层级"—— 用户在这个页面上找的就是他自己说的那三件事。

  it('★ 三条清洗开关用用户原话，不再是内部叫法', async () => {
    renderSettings();

    const contentRegion = await screen.findByRole('region', { name: '内容与生成' });
    // 用户原话：「…换成 6.34m*61.95m 这样更方便我编辑」
    expect(
      within(contentRegion).getByRole('checkbox', { name: /简单公式去掉 \$ 号/ }),
    ).toBeInTheDocument();
    // 用户原话：「数字、字母，前后各空一格的识别内容，可以取消其空格」
    expect(
      within(contentRegion).getByRole('checkbox', { name: /数字、字母前后多出来的空格取消/ }),
    ).toBeInTheDocument();
    // 用户原话：「不能大标题是 ## 内容，小标题也是 ## 内容」
    expect(
      within(contentRegion).getByRole('checkbox', { name: /大标题和小标题不再都是/ }),
    ).toBeInTheDocument();
    // 旧叫法必须彻底消失（否则页面上两套名字并存，用户还是认不出）
    expect(within(contentRegion).queryByText('简化公式')).not.toBeInTheDocument();
    expect(within(contentRegion).queryByText('规范化空格')).not.toBeInTheDocument();
    expect(within(contentRegion).queryByText('规范化标题层级')).not.toBeInTheDocument();
  });

  it('★ 公式开关默认关：写明「当前未启用」，并说明存量笔记不会自动重跑', async () => {
    renderSettings();

    // 后端默认 `clean_simplify_formula=False`（`config.py:513`）——
    // 用户最容易误解成"打开就立刻作用到已有笔记"，所以这两句必须在页面上。
    expect(await screen.findByText('当前未启用（默认是关的）')).toBeInTheDocument();
    expect(screen.getByText(/存量笔记不会自动重跑/)).toBeInTheDocument();
  });

  it('★ 打开公式开关：状态文案变成「当前已启用」，重跑说明仍留着', async () => {
    const user = userEvent.setup();
    renderSettings();

    await user.click(await screen.findByRole('checkbox', { name: /简单公式去掉/ }));

    await waitFor(() =>
      expect(mockedPatch).toHaveBeenCalledWith({
        content: { clean_simplify_formula: true },
      }),
    );
    expect(await screen.findByText('当前已启用')).toBeInTheDocument();
    // 打开 ≠ 已作用到存量笔记 —— 这句不随开关消失
    expect(screen.getByText(/存量笔记不会自动重跑/)).toBeInTheDocument();
  });

  it('★ 每个清洗开关都带「改前 / 改后」样本，收在默认折叠的原生 <details> 里', async () => {
    renderSettings();

    const contentRegion = await screen.findByRole('region', { name: '内容与生成' });
    const summaries = within(contentRegion).getAllByText('改前 / 改后样本');
    expect(summaries).toHaveLength(3);

    for (const summary of summaries) {
      // 原生 `details/summary`：键盘可达、Enter/Space 可开合，
      // 不用 role="button" + tabIndex 那一套（a11y.spec.ts 对假控件零容忍）。
      expect(summary.tagName).toBe('SUMMARY');
      expect(summary.closest('details')).not.toBeNull();
      expect(summary.closest('details')).not.toHaveAttribute('open');
    }

    // 样本是**逐字**的：公式样本里必须看得见 LaTeX 记号本身（`\times`），
    // 空格样本里必须保住**两个**空格 —— 那是这两条规则唯一的意义所在。
    //
    // ⚠️ 这几条必须读 `textContent` 而不是 `getByText`：Testing Library 的默认
    // normalizer 会把连续空白压成一个空格，那样"两个空格 → 一个空格"
    // 这个样本会**在断言层面自己消失**（正是这次要给人看的东西）。
    const samples = Array.from(contentRegion.querySelectorAll('pre')).map((el) => el.textContent);
    expect(samples).toContain('$6.34m \\times 61.95m$');
    expect(samples).toContain('6.34m*61.95m');
    expect(samples).toContain('共 10  台机组');
    expect(samples).toContain('共 10 台机组');
    expect(samples).toContain('## 一、范围\n## 1.2 保护配置');
    expect(samples).toContain('## 一、范围\n### 1.2 保护配置');
  });

  it('切换字号只写设备本地，不调用后端', async () => {
    const user = userEvent.setup();
    renderSettings();

    await user.click(await screen.findByRole('button', { name: '大' }));

    expect(document.documentElement.style.fontSize).toBe('18px');
    expect(mockedPatch).not.toHaveBeenCalled();
  });

  it('ADHD 默认开关写入设备偏好（供笔记页初始化）', async () => {
    const user = userEvent.setup();
    renderSettings();

    await user.click(await screen.findByRole('checkbox', { name: 'ADHD Reader 默认开启' }));
    expect(getDevicePrefs().adhdDefault).toBe(true);
    expect(mockedPatch).not.toHaveBeenCalled();
  });

  it('点左栏分组：滚动到对应卡片，更新 hash 与 aria-current', async () => {
    const user = userEvent.setup();
    renderSettings();

    const account = await screen.findByRole('button', { name: /账号与安全/ });
    await user.click(account);

    expect(window.location.hash).toBe('#account');
    expect(account).toHaveAttribute('aria-current', 'page');
    expect(Element.prototype.scrollIntoView).toHaveBeenCalled();
  });

  it('深链接 #account：数据到位后高亮账号组', async () => {
    window.location.hash = '#account';
    renderSettings();

    const account = await screen.findByRole('button', { name: /账号与安全/ });
    await waitFor(() => expect(account).toHaveAttribute('aria-current', 'page'));
  });

  it('保存失败时把输入框恢复为服务端值', async () => {
    mockedPatch.mockRejectedValueOnce(new Error('boom'));
    const user = userEvent.setup();
    renderSettings();

    const input = (await screen.findByLabelText('每日复习上限')) as HTMLInputElement;
    await user.clear(input);
    await user.type(input, '30');
    await user.tab();

    await waitFor(() => expect(input.value).toBe('10'));
  });

  it('三处只读数据失败时显示错误与重试，而不是永久加载中', async () => {
    mockedStats.mockRejectedValueOnce(new Error('stats down'));
    mockedUsage.mockRejectedValueOnce(new Error('usage down'));
    mockedLlm.mockRejectedValueOnce(new Error('llm down'));
    renderSettings();

    const alerts = await screen.findAllByRole('alert');
    expect(alerts).toHaveLength(3);
    for (const alert of alerts) {
      expect(alert).toHaveTextContent('读取失败，请重试。');
    }
    expect(screen.getAllByRole('button', { name: '重试' })).toHaveLength(3);
    expect(screen.queryByText('读取中…')).not.toBeInTheDocument();
  });

  // ---- 备份状态 / 立即备份（2026-11-19）----

  it('备份状态行渲染快照数、大小与保留策略', async () => {
    renderSettings();

    const dataRegion = await screen.findByRole('region', { name: '数据与关于' });
    expect(within(dataRegion).getByText(/3 份快照/)).toBeInTheDocument();
    expect(within(dataRegion).getByText(/121 KB/)).toBeInTheDocument();
    expect(within(dataRegion).getByText(/上次/)).toBeInTheDocument();
    expect(within(dataRegion).getByText('保留最近 14 份')).toBeInTheDocument();
    expect(within(dataRegion).queryByText('还没有成功备份')).not.toBeInTheDocument();
  });

  it('从未成功备份时显示占位而不是空串', async () => {
    mockedBackupStatus.mockResolvedValueOnce({
      backup_dir: 'D:/_backup',
      snapshot_count: 0,
      total_size_bytes: 0,
      last_success_at: null,
      retention_keep: 14,
    } as never);
    renderSettings();

    expect(await screen.findByText('还没有成功备份')).toBeInTheDocument();
  });

  it('点「立即备份」：触发 POST、成功 toast、刷新状态行', async () => {
    const user = userEvent.setup();
    renderSettings();

    await user.click(await screen.findByRole('button', { name: '立即备份' }));

    await waitFor(() => expect(mockedBackupNow).toHaveBeenCalledTimes(1));
    expect(await screen.findByText('备份已触发')).toBeInTheDocument();
    // 完成后刷新状态（初始查询 1 次 + refetch 1 次）
    await waitFor(() => expect(mockedBackupStatus.mock.calls.length).toBeGreaterThanOrEqual(2));
  });

  it('立即备份失败时弹错误 toast，按钮恢复可用', async () => {
    mockedBackupNow.mockRejectedValueOnce(new Error('429'));
    const user = userEvent.setup();
    renderSettings();

    const button = await screen.findByRole('button', { name: '立即备份' });
    await user.click(button);

    expect(await screen.findByText('备份失败')).toBeInTheDocument();
    await waitFor(() => expect(button).toBeEnabled());
  });

  it('备份状态读取失败时显示错误与重试', async () => {
    mockedBackupStatus.mockRejectedValueOnce(new Error('backup down'));
    renderSettings();

    expect(await screen.findByText('读取失败，请重试。')).toBeInTheDocument();
    expect((await screen.findAllByRole('button', { name: '重试' })).length).toBeGreaterThanOrEqual(
      1,
    );
  });

  // ---- 导出全部数据（2026-11-19）----

  it('点「导出全部」：走 export-all 下载链路并释放 blob URL', async () => {
    const createObjectURL = vi.fn(() => 'blob:export-all');
    const revokeObjectURL = vi.fn();
    window.URL.createObjectURL = createObjectURL;
    window.URL.revokeObjectURL = revokeObjectURL;

    try {
      const user = userEvent.setup();
      renderSettings();

      await user.click(await screen.findByRole('button', { name: '导出全部' }));

      await waitFor(() => expect(mockedExportAll).toHaveBeenCalledTimes(1));
      expect(await screen.findByText('导出已开始')).toBeInTheDocument();
      // revokeObjectURL 必须被调用（不释放会把整个 ZIP 钉在内存里）
      await waitFor(() => expect(revokeObjectURL).toHaveBeenCalledTimes(1));
    } finally {
      // jsdom 没有真实现，恢复占位避免影响其它用例
      vi.restoreAllMocks();
    }
  });

  it('导出全部失败时弹错误 toast', async () => {
    mockedExportAll.mockRejectedValueOnce(new Error('export down'));
    const user = userEvent.setup();
    renderSettings();

    await user.click(await screen.findByRole('button', { name: '导出全部' }));

    expect(await screen.findByText('导出失败')).toBeInTheDocument();
  });
});
