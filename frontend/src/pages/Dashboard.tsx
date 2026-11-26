/**
 * @file 仪表盘页面
 * @description 应用首页/仪表盘，展示欢迎信息、学习报告、薄弱点和最近笔记概要。
 * 是用户登录后看到的第一个页面，提供快速入口：
 * 1. 上传新资料按钮
 * 2. 今日学习报告（新掌握数、复习时长、正确率）
 * 3. 薄弱点列表（top 3）
 * 4. 7天趋势柱状图
 * 5. 最近笔记列表
 */
import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link, useNavigate } from 'react-router-dom';
import { patchSettings } from '../api/settings';
import {
  getNotes,
  getReviewStats,
  getDailyReport,
  getWeeklyTrend,
  getWeakPoints,
  getGoals,
  getDailyPlan,
  type Note,
  type ReviewStats,
  type DailyReport,
  type WeeklyTrendItem,
  type WeakPoint,
  type LearningGoal,
  type DailyPlanResponse,
  type RecommendedTask,
} from '../api/client';
import LoadingSpinner from '../components/LoadingSpinner';
import EmptyState from '../components/EmptyState';
import ErrorDisplay from '../components/ErrorDisplay';
import Icon from '../components/Icon';
import ReminderBanner from '../components/ReminderBanner';
// 日期**格式**的唯一出口（i18n 阶段 0）：本页此前自己写死 `'zh-CN'`
import { formatDateTime, formatRelative } from '../utils/datetime';
// 页面标题（visual-refactor-plan 批次 C1）：本页原先是内联写的
// `<h1 style={{ fontSize: '2rem' }}>`，统一进组件后是 1.5rem —— 见 PageHeader.tsx
import PageHeader from '../components/PageHeader';
// 统计卡片（overhaul-plan 5.6 第三批）：`.stat-card*` / `.stat-number` /
// `.stat-label` 原是全局类名、被本页与 TodayLearn 以同一 DOM 结构共用，
// 抽成组件后样式随组件进模块 —— 见 StatCard.module.css 文件头
import StatCard from '../components/StatCard';
import { statusClass, weakPointBadge, useLabels } from '../utils/labels';
// 仪表盘私有样式（overhaul-plan 5.6）：从 src/styles/dashboard.css 拆出，
// 连带 768px 的两条响应式规则（见 Dashboard.module.css 文件头）
import styles from './Dashboard.module.css';
import { useTranslation, type MessageKey } from '../i18n';

/**
 * 读取异常对象上的后端 error_code（阶段 0.11）
 *
 * 与 `Review.tsx:41-45` / `TodayLearn.tsx` 的同名助手**逐字同形**，
 * 理由也一样：用**结构化读字段**而不是 `instanceof ApiError` —— 本页依赖的
 * `../api/client` 在测试里被整体 mock，从被 mock 的模块 import 进来的类会是
 * undefined，那时 `e instanceof undefined` 直接抛 TypeError。
 */
function errorCodeOf(e: unknown): string | null {
  if (typeof e !== 'object' || e === null) return null;
  const code = (e as { code?: unknown }).code;
  return typeof code === 'string' && code ? code : null;
}

/**
 * 仪表盘页面组件
 */
/**
 * 仪表盘聚合查询的 key（迁移 5.2 / C1）
 *
 * 导出成常量而不是在几处写字面量：将来"写操作后要失效仪表盘"时
 * 引用的就是它。字面量写两遍迟早不一致，而那种不一致**不会报错**。
 */
export const DASHBOARD_QUERY_KEY = ['dashboard'] as const;

/** `loadDashboard` 的返回形状（也用来给 `useQuery` 推类型） */
export interface DashboardData {
  recentNotes: Note[];
  reviewStats: ReviewStats | null;
  dailyReport: DailyReport | null;
  weeklyTrend: WeeklyTrendItem[];
  weakPoints: WeakPoint[];
  goals: LearningGoal[];
  dailyPlan: DailyPlanResponse | null;
  /** 非关键接口失败的个数（> 0 时页面显示"部分数据加载失败"提示条） */
  failedCount: number;
}

/**
 * 仪表盘取数（迁移 5.2 / C1，2026-10-22）
 *
 * 从原来组件内的 `fetchRecent()` 搬出来，**逻辑逐条保留**：
 *
 * 1. 七个请求一次 `Promise.all` 并发；
 * 2. 除 `notes` 外的六个各自 `.catch()` 并 `failedCount++` ——
 *    统计类接口失败不再静默吞掉（`docs/decisions.md#F-24`）；
 * 3. `getDailyPlan` 在"无活跃目标"时返回 400 `GOAL_NONE_ACTIVE`，
 *    那是**正常业务状态**，按 `error_code` 分流、**不计数** ——
 *    否则新用户每次打开都会看到"部分数据加载失败"。
 *
 * ## ⚠️ 第 3 条为什么必须是 `error_code` 而不是文案匹配
 *
 * 2026-10-21 改过一次：这里原来是 `msg.includes('active goals')` ——
 * 对**英文文案**做子串匹配。后端改一个字（或中文界面走 i18n 表）
 * 这个分支就**静默失效**，而失效的样子是"控制台红字回来了"而不是报错
 * （`overhaul-plan` 的 F-19 记的正是这个形态）。搬过来时保持结构化分流。
 *
 * ## `signal` 的去向
 *
 * 只有 `getNotes` 支持 `signal`（B1-2 加的），所以它拿到了卸载取消；
 * 其余六个 API 目前不接受 `signal`，因此它们的在途请求**与改动前一样**
 * 不会被 abort —— 这不是本次引入的退化，但确实还没做（见提交信息"未做"）。
 */
async function loadDashboard(
  /**
   * ⚠️ 类型取自 `useTranslation()` 的**真实返回**，不要自己重写一遍。
   *
   * 第一版写的是 `(key: MessageKey, vars?: Record<string, unknown>) => string`，
   * 实测 TS2345：项目的 `TranslateParams` 值类型是 `string | number`，
   * 而 `Record<string, unknown>` 更宽 —— 自己抄一遍签名必然对不上，
   * 而且**下次改 i18n 的类型时这里不会跟着变**。
   */
  t: ReturnType<typeof useTranslation>['t'],
  signal?: AbortSignal,
): Promise<DashboardData> {
  // 取数本身不需要文案：那条 400 是按**结构化的 error_code** 分流的
  // （见下方注释），所以 `t` 在这里只是保持与调用点签名一致。
  void t;
  let failedCount = 0;
  const [notesRes, statsRes, reportRes, trendRes, weakRes, goalsRes, planRes] = await Promise.all([
    getNotes(1, 5, undefined, undefined, { signal }),
    getReviewStats().catch(() => {
      failedCount++;
      return null;
    }),
    getDailyReport().catch(() => {
      failedCount++;
      return null;
    }),
    getWeeklyTrend().catch(() => {
      failedCount++;
      return null;
    }),
    getWeakPoints(3).catch(() => {
      failedCount++;
      return null;
    }),
    getGoals('active').catch(() => {
      failedCount++;
      return null;
    }),
    getDailyPlan().catch((e: unknown) => {
      // 无活跃目标 → 400 `GOAL_NONE_ACTIVE`：正常状态，不算失败（见上方注释）
      if (errorCodeOf(e) !== 'GOAL_NONE_ACTIVE') {
        failedCount++;
      }
      return null;
    }),
  ]);

  return {
    recentNotes: notesRes.items,
    reviewStats: statsRes,
    dailyReport: reportRes,
    weeklyTrend: trendRes?.items ?? [],
    weakPoints: weakRes?.items ?? [],
    goals: goalsRes?.goals ?? [],
    dailyPlan: planRes,
    failedCount,
  };
}

export default function Dashboard() {
  const { t } = useTranslation();
  const { sourceTypeLabels, statusLabels, cardTypeLabels, questionTypeLabels } = useLabels();
  const navigate = useNavigate();
  // C18（2026-11-20）：清积压——当 due_count > daily_limit 时的一键调高上限
  const [catchingUp, setCatchingUp] = useState(false);
  const [catchUpError, setCatchUpError] = useState(false);
  /**
   * 仪表盘取数（迁移 5.2 / C1，2026-10-22）
   *
   * 改动前这里是 9 个 `useState` + `fetchRecent()` + `useEffect`。
   * 现在数据全在 `data` 里，**本地状态一个不留**（计划 §4 风险栏：
   * "页面里既留旧 state 又用 query"）。
   *
   * ## 为什么仍然是"一次 `Promise.all` 取七样"
   *
   * 拆成七个 `useQuery` 也能跑，但那会改变**请求时序与并发度**
   * （七个 query 各自调度、各自重试），而 B1 的验收判据是"行为不变"。
   * 保持一个聚合 query，请求次数与并发形态与改动前逐次相同。
   *
   * 代价是"任何一个非关键接口慢，整页就晚" —— 那是**既有行为**，
   * 不在这次迁移的改动范围内。
   */
  const {
    data,
    isLoading: loading,
    error: queryError,
    refetch,
  } = useQuery({
    queryKey: DASHBOARD_QUERY_KEY,
    queryFn: ({ signal }) => loadDashboard(t, signal),
  });

  // 每一项都给默认值：`data` 在首次加载完成前是 `undefined`
  const recentNotes = data?.recentNotes ?? [];
  const reviewStats = data?.reviewStats ?? null;
  const dailyReport = data?.dailyReport ?? null;
  const weeklyTrend = data?.weeklyTrend ?? [];
  const weakPoints = data?.weakPoints ?? [];
  const goals = data?.goals ?? [];
  const dailyPlan = data?.dailyPlan ?? null;

  /**
   * 错误文案的优先级：**整页错误** > **部分失败提示** > 无
   *
   * ⚠️ 部分失败那条在这里拼（而不是在 queryFn 里）—— 理由见文件头：
   * 在取数函数里拼好就成了一段固定字符串，切语言不会跟着变。
   */
  const error = queryError
    ? queryError instanceof Error
      ? queryError.message
      : t('dashboard.loadFailedRetry')
    : data && data.failedCount > 0
      ? t('dashboard.partialLoadFailed', { count: data.failedCount })
      : '';

  /** 格式化复习时长 */
  function formatTime(ms: number): string {
    if (ms < 60000) return t('dashboard.durationSeconds', { count: Math.round(ms / 1000) });
    if (ms < 3600000) return t('dashboard.durationMinutes', { count: Math.round(ms / 60000) });
    return t('dashboard.durationHours', { count: (ms / 3600000).toFixed(1) });
  }

  // 趋势图最大值（用于计算柱高百分比）
  const maxReviewCount = Math.max(...weeklyTrend.map((d) => d.review_count), 1);

  return (
    <div className="page-enter">
      {/* 复习提醒横幅（自包含组件，根据权限与待复习数自动展示） */}
      <ReminderBanner />

      {/* 邮件提醒已搬到设置页；这里只留入口，避免两处开关写同一列 */}
      <Link
        to="/settings#reminders"
        className="card card-hover"
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 'var(--space-md)',
          marginBottom: 'var(--space-lg)',
          padding: 'var(--space-md) var(--space-lg)',
          textDecoration: 'none',
        }}
      >
        <span>
          <span style={{ display: 'block', fontWeight: 600 }}>{t('dashboard.emailReminder')}</span>
          <span style={{ fontSize: '0.82rem', color: 'var(--color-text-secondary)' }}>
            {t('dashboard.emailReminderMoved')}
          </span>
        </span>
        <span style={{ color: 'var(--color-accent)' }}>→</span>
      </Link>

      {/* 欢迎区域 */}
      <section style={{ marginBottom: 'var(--space-xl)' }}>
        {/* 页面标题（批次 C1）：2rem → 1.5rem。
            体验微批（2026-11-21）：按时段问候替代静态「欢迎使用」——
            打开应用的第一眼是「晚上好」而不是一句不变的标语。 */}
        {(() => {
          const h = new Date().getHours();
          const greetingKey =
            h >= 5 && h < 12
              ? 'dashboard.greetingMorning'
              : h >= 12 && h < 18
                ? 'dashboard.greetingAfternoon'
                : 'dashboard.greetingEvening';
          return <PageHeader title={t(greetingKey)} spacing="sm" />;
        })()}
        <p
          className="fade-in"
          style={{ color: 'var(--color-text-secondary)', marginBottom: 'var(--space-md)' }}
        >
          {t('dashboard.tagline')}
        </p>
        <div style={{ display: 'flex', gap: 'var(--space-sm)', flexWrap: 'wrap' }}>
          <button className="btn btn-primary" onClick={() => navigate('/upload')}>
            {/* 批次 B3：上传按钮补 `upload` 图标（托盘 + 向上箭头） */}
            <Icon name="upload" size={16} />
            {t('dashboard.uploadNew')}
          </button>
          <button className="btn btn-secondary" onClick={() => navigate('/today')}>
            {t('dashboard.todayLearn')}
          </button>
        </div>
        {/* 新用户引导 */}
        {recentNotes.length === 0 && !loading && (
          <div
            className="card card-accent-gold"
            style={{ marginTop: 'var(--space-md)', background: 'var(--color-primary-light)' }}
          >
            <p style={{ fontWeight: 600, marginBottom: 'var(--space-xs)' }}>
              {t('dashboard.quickStart')}
            </p>
            <ol
              style={{
                paddingLeft: 'var(--space-lg)',
                color: 'var(--color-text-secondary)',
                fontSize: '0.9rem',
                lineHeight: 1.8,
              }}
            >
              <li>{t('dashboard.quickStartUpload')}</li>
              <li>{t('dashboard.quickStartClean')}</li>
              <li>{t('dashboard.quickStartQuiz')}</li>
              <li>{t('dashboard.quickStartReview')}</li>
            </ol>
          </div>
        )}
      </section>

      {/* 今日学习目标概要 + 每日推荐任务（两栏布局见 Dashboard.module.css，
          窄屏收成一列的媒体查询也在那里 —— 类名哈希后 responsive.css 选不中它）

          ── 这一段的两个改动（a11y-audit F-07 / §4.1）──
          1. **标题级别**：卡片标题原来全是 `h3`，而 h1「欢迎使用 EngramNote」
             与本页的区块标题（`h2`：今日学习报告 / 本周复习趋势 / 最近笔记）
             之间缺一级 —— axe 的 `heading-order` 报的就是这个跳级。
             修法是把这四张卡片**提升为 `h2`**：它们本来就是这一页的顶层区块
             （与「最近笔记」平级），名字一个都没新起、一个字都没加。
             字号用 `1.17em` 显式钉住 —— 这正是 UA 样式表里 `h3` 的字号，
             所以计算后的字号与改动前逐像素相同（`em` 相对父元素，父元素没变）。
          2. **键盘可达**：第一张卡片原来是 `div[role="button"][tabIndex=0]`，
             而且只监听 `Enter`、不监听 `Space`（与已修的 F-09 是同一个洞的
             另一处入口；axe 报不出来，因为它里面没有可聚焦后代）。
             改法与 F-09 一致 —— 卡片回到"盒子"，行为落在**真链接**上：
             进「学习目标」是导航，链接比按钮更准（可右键、可新标签页）。 */}
      <div className={styles.dashboardTwoCol}>
        {/* 今日学习目标卡片 */}
        <div className="card card-accent-left">
          <h2 style={{ fontSize: '1.17em', fontWeight: 600, marginBottom: 'var(--space-sm)' }}>
            {/* 下划线显式关掉：这是"整块可点的卡片标题"，不是正文里的行内链接
                （正文链接必须带下划线，见 base.css 与 F-13） */}
            <Link to="/goals" style={{ color: 'inherit', textDecoration: 'none' }}>
              {t('dashboard.goals')}
            </Link>
          </h2>
          {goals.length === 0 ? (
            <p style={{ fontSize: '0.9rem', color: 'var(--color-text-secondary)' }}>
              {t('dashboard.noGoals')}
            </p>
          ) : (
            <>
              <p
                style={{
                  fontSize: '0.9rem',
                  color: 'var(--color-text-secondary)',
                  marginBottom: 'var(--space-sm)',
                }}
              >
                {t('dashboard.activeGoals', { count: goals.length })}
              </p>
              {/* 整体平均进度 */}
              <div style={{ marginBottom: 'var(--space-xs)' }}>
                <div
                  style={{
                    display: 'flex',
                    justifyContent: 'space-between',
                    fontSize: '0.8rem',
                    color: 'var(--color-text-secondary)',
                    marginBottom: 4,
                  }}
                >
                  <span>{t('dashboard.averageProgress')}</span>
                  <span>
                    {Math.round(
                      goals.reduce((sum, g) => sum + (g.progress_percentage ?? 0), 0) /
                        goals.length,
                    )}
                    %
                  </span>
                </div>
                <div className="progress-bar">
                  <div
                    className="progress-bar-fill"
                    style={{
                      width: `${Math.min(
                        Math.max(
                          goals.reduce((sum, g) => sum + (g.progress_percentage ?? 0), 0) /
                            goals.length,
                          0,
                        ),
                        100,
                      )}%`,
                    }}
                  />
                </div>
              </div>
              {/* 列出前 3 个目标名称 */}
              {goals.slice(0, 3).map((g) => (
                <div
                  key={g.id}
                  style={{
                    display: 'flex',
                    justifyContent: 'space-between',
                    alignItems: 'center',
                    padding: '4px 0',
                    fontSize: '0.85rem',
                  }}
                >
                  <span style={{ fontWeight: 500 }}>{g.name}</span>
                  <span style={{ color: 'var(--color-text-secondary)' }}>
                    {g.progress_percentage ?? 0}%
                  </span>
                </div>
              ))}
            </>
          )}
        </div>

        {/* 每日推荐任务卡片 */}
        <div className="card card-accent-gold">
          <h2 style={{ fontSize: '1.17em', fontWeight: 600, marginBottom: 'var(--space-sm)' }}>
            {t('dashboard.dailyPlan')}
          </h2>
          {!dailyPlan || dailyPlan.total_count === 0 ? (
            <p style={{ fontSize: '0.9rem', color: 'var(--color-text-secondary)' }}>
              {t('dashboard.noDailyPlan')}
            </p>
          ) : (
            <>
              {/* 总体进度 */}
              <p
                style={{
                  fontSize: '0.9rem',
                  color: 'var(--color-text-secondary)',
                  marginBottom: 'var(--space-sm)',
                }}
              >
                {t('dashboard.dailyPlanProgress', {
                  date: dailyPlan.plan_date,
                  done: dailyPlan.completed_count,
                  total: dailyPlan.total_count,
                })}
              </p>
              {/* 按类别统计任务数 */}
              <DailyTaskBreakdown plan={dailyPlan} navigate={navigate} />
            </>
          )}
        </div>
      </div>

      {/* 今日学习报告 */}
      {dailyReport && (
        <section style={{ marginBottom: 'var(--space-xl)' }}>
          <h2
            className="heading-serif"
            style={{ fontSize: '1.25rem', marginBottom: 'var(--space-md)' }}
          >
            {t('dashboard.dailyReport', { date: dailyReport.date })}
          </h2>
          {/* 统计卡**一横排**（批次 E1，依据借鉴表 §C3 的 Dashboard 行：
              "把…做成一横排卡片，每卡只讲一个数"）。
              网格定义搬进了 `Dashboard.module.css` 的 `.statRow`：列数由
              **容器宽度**自己算（`auto-fit` + `minmax`），所以宽屏一行 4 张、
              窄屏折成 2 张 —— 不新增断点（全局只有 768 / 480 两档）。
              这 4 张卡各只有**一个**数（`<StatCard>` 的 value + label），
              本批**没有需要拆开的卡**；`value` 里的 '%' / '分钟' 是同一个数的单位。 */}
          <div className={styles.statRow}>
            <StatCard
              variant="blue"
              value={dailyReport.new_mastered}
              label={t('dashboard.statNewMastered')}
            />
            <StatCard
              variant="green"
              value={dailyReport.total_reviews}
              label={t('dashboard.statTotalReviews')}
            />
            <StatCard
              variant="gold"
              value={`${dailyReport.today_accuracy}%`}
              label={t('dashboard.statAccuracy')}
            />
            <StatCard
              variant="purple"
              value={formatTime(dailyReport.total_review_time_ms)}
              label={t('dashboard.statReviewTime')}
            />
          </div>

          {/* 各题型正确率 */}
          {dailyReport.question_type_accuracy.length > 0 && (
            <div
              style={{
                display: 'flex',
                gap: 'var(--space-md)',
                marginTop: 'var(--space-md)',
                flexWrap: 'wrap',
              }}
            >
              {dailyReport.question_type_accuracy
                .filter((t) => t.total > 0)
                .map((t) => (
                  <span
                    key={t.question_type}
                    style={{
                      fontSize: '0.85rem',
                      padding: '4px 10px',
                      borderRadius: 4,
                      background: 'var(--color-surface)',
                      border: '1px solid var(--color-border)',
                    }}
                  >
                    {questionTypeLabels[t.question_type] || t.question_type}: {t.accuracy}% (
                    {t.correct}/{t.total})
                  </span>
                ))}
            </div>
          )}
        </section>
      )}

      {/* 复习提醒 + 薄弱点 */}
      <div className={styles.dashboardTwoCol}>
        {/* 待复习卡片。
            ⚠️ 这里**没有** role="button"，容器也不再可聚焦 —— 这不是漏写：
            原来外层是 `div[role="button"][tabindex="0"]` 而里面又有一个真
            `<button>开始复习</button>`，axe 判 nested-interactive（F-09），
            且外层只监听 Enter、不监听 Space，与 role="button" 的约定不符。
            改法与已修掉的「Sidebar 按钮里嵌按钮」同形：**一张卡片一个控件**，
            卡片本身只是盒子，可访问名与行为都长在按钮上。 */}
        {reviewStats && reviewStats.due_count > 0 && (
          <div className={`card card-accent-left ${styles.dashboardReviewCard}`}>
            <div>
              <h2 style={{ fontSize: '1.17em', fontWeight: 600, marginBottom: 'var(--space-xs)' }}>
                {t('dashboard.dueToday', { count: reviewStats.due_count })}
              </h2>
              <p style={{ fontSize: '0.9rem', color: 'var(--color-text-secondary)' }}>
                {t('dashboard.todayDone', {
                  count: reviewStats.today_done,
                  accuracy: reviewStats.today_accuracy,
                })}
              </p>
              {/* C18（2026-11-20）：清积压——当到期数超过每日上限时，显示积压量
                  + 一键调高上限按钮（PATCH settings 的 daily_review_limit） */}
              {reviewStats.daily_limit > 0 && reviewStats.due_count > reviewStats.daily_limit && (
                <div
                  style={{
                    marginTop: 'var(--space-xs)',
                    display: 'flex',
                    alignItems: 'center',
                    gap: 'var(--space-xs)',
                    flexWrap: 'wrap',
                  }}
                >
                  <span
                    style={{
                      fontSize: '0.8rem',
                      padding: '2px 8px',
                      borderRadius: 3,
                      background: 'var(--color-warning-bg, #fef3c7)',
                      color: 'var(--color-warning, #92400e)',
                    }}
                  >
                    {t('dashboard.backlog', {
                      backlog: reviewStats.due_count - reviewStats.daily_limit,
                      limit: reviewStats.daily_limit,
                    })}
                  </span>
                  <button
                    className="btn btn-secondary"
                    style={{ fontSize: '0.75rem', padding: '2px 10px' }}
                    disabled={catchingUp}
                    onClick={async () => {
                      setCatchingUp(true);
                      setCatchUpError(false);
                      try {
                        await patchSettings({
                          study: { daily_review_limit: reviewStats.due_count },
                        });
                        await refetch();
                      } catch {
                        setCatchUpError(true);
                      } finally {
                        setCatchingUp(false);
                      }
                    }}
                  >
                    {catchingUp
                      ? t('common.loading')
                      : t('dashboard.catchUp', { count: reviewStats.due_count })}
                  </button>
                  {catchUpError && (
                    <span style={{ fontSize: '0.75rem', color: 'var(--color-error, #dc2626)' }}>
                      {t('dashboard.catchUpError')}
                    </span>
                  )}
                </div>
              )}
            </div>
            <button className="btn btn-primary" onClick={() => navigate('/review')}>
              {t('dashboard.startReview')}
            </button>
          </div>
        )}

        {/* 薄弱点列表 */}
        {weakPoints.length > 0 && (
          <div className="card card-accent-error">
            <h2 style={{ fontSize: '1.17em', fontWeight: 600, marginBottom: 'var(--space-sm)' }}>
              {t('dashboard.weakPoints')}
            </h2>
            {/* 每一行是**真链接**：原来外层是 `div[onClick]`（没有 role/tabIndex），
                键盘到不了 —— 而"跳到那张卡片"是这一行唯一的行为。
                与 F-17（笔记列表卡片）/ CardDetail 的「来源笔记」同一次改法。
                `link-in-text-block` 不会命中它：链接是块级（`display:flex`）且
                自成一个区块，不是正文里被文字包住的行内链接。 */}
            {weakPoints.map((wp) => (
              <Link
                key={wp.card_id}
                to={`/cards/${wp.card_id}`}
                style={{
                  display: 'flex',
                  justifyContent: 'space-between',
                  alignItems: 'center',
                  padding: 'var(--space-xs) 0',
                  borderBottom: '1px solid var(--color-border)',
                  color: 'inherit',
                  textDecoration: 'none',
                }}
              >
                <div>
                  <span style={{ fontSize: '0.9rem', fontWeight: 500 }}>{wp.card_title}</span>
                  <span
                    style={{
                      fontSize: '0.75rem',
                      marginLeft: 'var(--space-sm)',
                      padding: '1px 6px',
                      borderRadius: 3,
                      // 与今日学习页那份**共用同一个常量**（utils/labels.ts 的 weakPointBadge）。
                      // F-35 是在今日学习页报出来的（3.13:1），但这段 JSX 在**这一页上也有**
                      // 且字面相同 —— 它之所以没在本页报警，是因为默认桩的字段名与
                      // `WeakPoint` 契约不一致，渲染出的是 undefined 文本 + 空徽章，
                      // 而**空文本没有对比度可判**（见 e2e/a11y-fixtures.ts 的说明）。
                      background: weakPointBadge.background,
                      color: weakPointBadge.color,
                    }}
                  >
                    {cardTypeLabels[wp.card_type] || wp.card_type}
                  </span>
                </div>
                <span style={{ fontSize: '0.8rem', color: 'var(--color-text-secondary)' }}>
                  {t('dashboard.errorCount', { count: wp.error_count, accuracy: wp.accuracy })}
                </span>
              </Link>
            ))}
          </div>
        )}
      </div>

      {/* 7天趋势柱状图 */}
      {weeklyTrend.length > 0 && (
        <section style={{ marginBottom: 'var(--space-xl)' }}>
          <h2
            className="heading-serif"
            style={{ fontSize: '1.25rem', marginBottom: 'var(--space-md)' }}
          >
            {t('dashboard.weeklyTrend')}
          </h2>
          <div className="card" style={{ padding: 'var(--space-lg)' }}>
            <div
              style={{
                display: 'flex',
                alignItems: 'flex-end',
                gap: 'var(--space-sm)',
                height: 120,
              }}
            >
              {weeklyTrend.map((day) => (
                <div
                  key={day.date}
                  style={{
                    flex: 1,
                    display: 'flex',
                    flexDirection: 'column',
                    alignItems: 'center',
                  }}
                >
                  {/* 柱状图 */}
                  <div
                    className={`${styles.trendBar}${day.accuracy < 60 ? ` ${styles.trendBarWarning}` : ''}`}
                    style={{
                      height: Math.max((day.review_count / maxReviewCount) * 80, 4),
                    }}
                  >
                    {/* 数量标签 */}
                    {day.review_count > 0 && (
                      <span
                        style={{
                          position: 'absolute',
                          top: -18,
                          left: '50%',
                          transform: 'translateX(-50%)',
                          fontSize: '0.7rem',
                          color: 'var(--color-text-secondary)',
                          whiteSpace: 'nowrap',
                        }}
                      >
                        {day.review_count}
                      </span>
                    )}
                  </div>
                  {/* 日期标签 */}
                  <span
                    style={{
                      fontSize: '0.7rem',
                      color: 'var(--color-text-secondary)',
                      marginTop: 4,
                    }}
                  >
                    {day.date.slice(5)}
                  </span>
                </div>
              ))}
            </div>
            <div
              style={{
                display: 'flex',
                justifyContent: 'center',
                gap: 'var(--space-lg)',
                marginTop: 'var(--space-sm)',
                fontSize: '0.8rem',
                color: 'var(--color-text-secondary)',
              }}
            >
              <span>
                <span
                  style={{
                    display: 'inline-block',
                    width: 10,
                    height: 10,
                    borderRadius: 2,
                    background: 'var(--color-primary)',
                    marginRight: 4,
                  }}
                />
                {t('dashboard.accuracyAbove')}
              </span>
              <span>
                <span
                  style={{
                    display: 'inline-block',
                    width: 10,
                    height: 10,
                    borderRadius: 2,
                    // 与柱子同色（批次 E1）：柱子已从
                    // `linear-gradient(180deg, #f59e0b, #d97706)` 收成实色 `#f59e0b`
                    // （见 Dashboard.module.css 的 .trendBarWarning），而图例原来
                    // 写的是另一个橙 `#ff9800` —— 图例存在的意义就是解释柱子的颜色，
                    // 两处不同色等于图例在说另一个东西。色值本身仍是字面量：
                    // 与柱子同源，不是第二处"琥珀色的定义"。
                    background: '#f59e0b',
                    marginRight: 4,
                  }}
                />
                {t('dashboard.accuracyBelow')}
              </span>
            </div>
          </div>
        </section>
      )}

      {/* 最近笔记区域 */}
      <section>
        <div
          style={{
            display: 'flex',
            justifyContent: 'space-between',
            alignItems: 'center',
            marginBottom: 'var(--space-md)',
          }}
        >
          <h2 className="heading-serif" style={{ fontSize: '1.25rem' }}>
            {t('dashboard.recentNotes')}
          </h2>
          <button className="btn btn-secondary" onClick={() => navigate('/notes')}>
            {t('dashboard.viewAll')}
          </button>
        </div>

        {loading ? (
          <LoadingSpinner />
        ) : error ? (
          <ErrorDisplay message={error} onRetry={() => refetch()} />
        ) : recentNotes.length === 0 ? (
          <EmptyState
            message={t('dashboard.noNotes')}
            description={t('dashboard.noNotesHint')}
            action={
              <button className="btn btn-primary" onClick={() => navigate('/upload')}>
                {/* 批次 B3：空状态里的上传入口同样补 `upload` 图标 */}
                <Icon name="upload" size={16} />
                {t('dashboard.upload')}
              </button>
            }
          />
        ) : (
          <div style={{ display: 'grid', gap: 'var(--space-md)' }}>
            {recentNotes.map((note) => (
              /* 卡片本身**不是**控件：原来写的是 `article[role="button"]`
                 （ARIA 不允许 article 用 button 角色，F-03/F-21）＋ 手写的
                 Enter 处理。现在卡片里**只有一个**控件：标题那个真链接
                 （可右键、可新标签页、可被读屏当作"链接"列出，Tab 一次即达）。
                 点击面确实比"整张卡片"小了，但那是这类修法必然的取舍：
                 一个可点区域必须有名字，而"整张卡片"作为可点区域时，
                 它的名字只能是卡片里所有文字拼成的一长串。
                 右侧的箭头**刻意不是第二个链接**（两个链接指向同一处，
                 读屏的链接列表里就会多出一条没有信息量的重复项）——
                 它只是装饰，`aria-hidden` 后由标题链接承担全部语义。
                 与 NotesList 的笔记卡片同形。 */
              <article
                key={note.id}
                className="card card-hover"
                style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}
              >
                <div>
                  <h3 style={{ fontWeight: 500, marginBottom: 'var(--space-xs)' }}>
                    {/* 下划线显式关掉，理由与 NotesList 的笔记卡片标题相同 */}
                    <Link
                      to={`/notes/${note.id}`}
                      style={{ color: 'inherit', textDecoration: 'none' }}
                    >
                      {note.title}
                    </Link>
                  </h3>
                  <div style={{ display: 'flex', gap: 'var(--space-sm)', alignItems: 'center' }}>
                    <span className={`badge badge-${note.source_type}`}>
                      {sourceTypeLabels[note.source_type] || note.source_type}
                    </span>
                    <span className={statusClass(note.status)} style={{ fontSize: '0.8rem' }}>
                      {statusLabels[note.status] || note.status}
                    </span>
                    <span
                      style={{ fontSize: '0.8rem', color: 'var(--color-text-secondary)' }}
                      title={formatDateTime(note.created_at)}
                    >
                      {formatRelative(note.created_at)}
                    </span>
                  </div>
                </div>
                <span style={{ color: 'var(--color-text-secondary)' }} aria-hidden="true">
                  →
                </span>
              </article>
            ))}
          </div>
        )}
      </section>
    </div>
  );
}

/**
 * 每日推荐任务分类展示
 * 后端可能返回数组形式或对象形式，统一做兼容处理
 */
interface DailyTaskBreakdownProps {
  plan: DailyPlanResponse;
  navigate: (path: string) => void;
}

/**
 * 任务类型到中文标签的映射。
 *
 * ⚠️ 键必须与契约一致：`RecommendedTask.task_type` 是
 * `'review' | 'new_material' | 'weak_point'`（**单数**，见 api/goals.ts:32）。
 * 这里原来写的是复数（`weak_points` / `new_materials`），于是标签查不到、
 * 页面上**原样渲染出英文键** `weak_point` —— 与 TodayLearn 的
 * `dailyTaskTypeLabels` 同源的那一份是对的，这一份写错了。
 * 之所以一直没被发现：默认桩的 `/api/goals/daily-plan` 给的是 **400**
 * （"无活跃目标"），「每日推荐任务」整块**从来不渲染**。
 * 本轮的 `dashboard` 场景第一次把这块渲染出来（覆盖 `DAILY_PLAN`），
 * 顺带把这两个键改对 —— 与 F-35 那次的"桩的字段名写错、页面照常渲染"同一类：
 * **没被渲染过的分支里，任何错误都不会报出来。**
 */
/**
 * 每日任务类型 → 文案**键名**（不是文案本身）
 *
 * ⚠️ 与 `Sidebar.tsx` 的 `NAV_SECTIONS` 同一个道理：模块级常量在加载时就固化了，
 * 存译文的话切语言不会变。存键名、渲染时 `t()` 才对。
 */
const taskTypeLabelKeys: Record<string, MessageKey> = {
  weak_point: 'dashboard.taskWeakPoint',
  review: 'dashboard.taskReview',
  new_material: 'dashboard.taskNewMaterial',
};

function DailyTaskBreakdown({ plan, navigate }: DailyTaskBreakdownProps) {
  const { t } = useTranslation();
  // 将 recommended_tasks 统一规整为 RecommendedTask[] 数组
  // 兼容两种后端结构：数组形式 或 按类别分组的对象形式
  const tasks: RecommendedTask[] = (() => {
    const raw = plan.recommended_tasks as unknown;
    if (Array.isArray(raw)) {
      return raw as RecommendedTask[];
    }
    // 对象形式：{"weak_points": [...], "review": [...], "new_materials": [...]}
    if (raw && typeof raw === 'object') {
      const obj = raw as Record<string, RecommendedTask[]>;
      const merged: RecommendedTask[] = [];
      for (const key of Object.keys(obj)) {
        const arr = obj[key];
        if (Array.isArray(arr)) {
          merged.push(...arr);
        }
      }
      return merged;
    }
    return [];
  })();

  // 按任务类型分组统计
  const grouped: Record<string, RecommendedTask[]> = {};
  for (const t of tasks) {
    if (!grouped[t.task_type]) grouped[t.task_type] = [];
    grouped[t.task_type].push(t);
  }

  return (
    <div>
      {(['weak_point', 'review', 'new_material'] as const).map((cat) => {
        const arr = grouped[cat];
        if (!arr || arr.length === 0) return null;
        return (
          <div key={cat} style={{ marginBottom: 'var(--space-xs)' }}>
            <div
              style={{
                display: 'flex',
                justifyContent: 'space-between',
                alignItems: 'center',
                padding: '4px 0',
              }}
            >
              <span style={{ fontSize: '0.85rem', fontWeight: 500 }}>
                {t(taskTypeLabelKeys[cat] ?? 'dashboard.taskReview') || cat}
              </span>
              <span
                style={{
                  fontSize: '0.75rem',
                  padding: '1px 6px',
                  borderRadius: 3,
                  background: 'var(--color-primary-light, #e3f2fd)',
                  color: 'var(--color-primary)',
                }}
              >
                {t('dashboard.itemCount', { count: arr.length })}
              </span>
            </div>
            {/* 展示前 2 条任务标题作为示例 */}
            {arr.slice(0, 2).map((task, idx) => {
              // 含 quiz_id / note_id 的任务可以点击跳转
              const clickable = !!task.quiz_id || !!task.note_id;
              const go = () => {
                if (task.quiz_id) navigate('/review');
                else if (task.note_id) navigate(`/notes/${task.note_id}`);
              };
              const rowStyle: React.CSSProperties = {
                display: 'block',
                width: '100%',
                fontSize: '0.8rem',
                color: 'var(--color-text-secondary)',
                padding: '2px 0 2px var(--space-sm)',
                textAlign: 'left',
              };
              // ⚠️ 可点的那些必须是**真按钮**：原来无论可不可点都渲染
              // `div[onClick]`（没有 role/tabIndex），键盘**到不了**那一行。
              // 不可点的保持普通 div —— 渲染一个按不动的按钮是另一种误导。
              // `fontFamily` / `lineHeight` 显式继承：按钮的 UA 样式会把它们
              // 换成系统字体与 `normal`，不复位就是一次改版（字号/颜色本来就在
              // rowStyle 里显式写着）。`stopPropagation` 不再需要 —— 外层卡片
              // 已经不是可点区域（这一页的另一处修复）。
              return clickable ? (
                <button
                  key={idx}
                  type="button"
                  onClick={go}
                  style={{
                    ...rowStyle,
                    fontFamily: 'inherit',
                    lineHeight: 'inherit',
                    background: 'none',
                    border: 'none',
                    cursor: 'pointer',
                  }}
                >
                  · {task.title}
                </button>
              ) : (
                <div key={idx} style={rowStyle}>
                  · {task.title}
                </div>
              );
            })}
          </div>
        );
      })}
    </div>
  );
}
