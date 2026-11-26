/**
 * @file 复习答题页面
 * @description 基于间隔重复算法的复习答题界面，支持选择题、填空题和简答题。
 * 用户逐题作答，提交后即时显示正误判断和解析，SM-2 算法自动更新复习间隔。
 *
 * ## 会话逻辑住在 `hooks/useQuizSession`
 *
 * 本页只保留**这一页独有**的东西：取数（到期题目 + 统计）、每日额度用尽时的
 * 分流、以及完成页/错误页的排版。答题会话的状态机（当前题、前后翻、题号条、
 * 提交锁、自评接线、计时）三页共用一份实现 —— 理由见那个 hook 的文件头。
 *
 * ## 取数（迁移 5.2 / C7，2026-11-20）
 *
 * 改动前是 `loadData()`（`Promise.all` 拿到期题目 + 统计）+ `loading/error` +
 * `stats/remainingQuota/dailyLimit` 三个本地数据状态。现在是**两条独立 query**：
 *
 * - 到期题目：`REVIEW_DUE_QUERY_KEY` —— `remaining_quota` / `daily_limit`
 *   来自**这条**响应的字段（见下方 `remainingQuota` 的说明）；
 * - 复习统计：`REVIEW_STATS_QUERY_KEY` —— 提交/自评后只失效**这一条**
 *   （`refreshStats`）。刻意**不**碰到期题目那条：重拉的题目列表会经
 *   `replaceAll` 把用户答到一半的会话整个换掉。
 *
 * `replaceAll` / `clear` / `setCompleted` 是**会话状态**的入口，不是数据：
 * query 的数据到位后由 effect 桥接灌进去（与 Dashboard 的聚合取数同一条
 * 迁移路线，见 docs/query-and-state-plan.md 的 C1/C7 批次）。
 */
import { useEffect, useCallback, useRef } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  getDueQuizzes,
  submitAnswer,
  getReviewStats,
  type DueQuiz,
  type SubmitAnswerResponse,
  type ReviewStats,
} from '../api/client';
// 共享答题卡片组件（类型/难度标签与颜色由组件内部统一渲染）
import QuizAnswerCard from '../components/quiz/QuizAnswerCard';
// 与卡片复习页共用的进度条与回车键约定（5.12）
import ReviewProgress from '../components/quiz/ReviewProgress';
// 题号导航条（想法 8）：可前后翻、可点题号跳转
import QuizNavigator, { type QuizNavItem } from '../components/quiz/QuizNavigator';
// 页面标题（visual-refactor-plan 批次 C1）：字号本就 1.5rem，观感不变
import PageHeader from '../components/PageHeader';
import { useReviewKeyboard } from '../components/quiz/useReviewKeyboard';
import { useQuizSession } from '../hooks/useQuizSession';
import { useTranslation } from '../i18n';

/**
 * 读取异常对象上的后端 error_code（阶段 0.11）
 *
 * 用**结构化读字段**而不是 `instanceof ApiError`：本页依赖的 `../api/client`
 * 在测试里被整体 mock（`vi.mock('../api/client', ...)`），从被 mock 的模块
 * import 进来的类会是 undefined，那时 `e instanceof undefined` 直接抛
 * TypeError。字段读取对模块替换免疫。
 */
function errorCodeOf(e: unknown): string | null {
  if (typeof e !== 'object' || e === null) return null;
  const code = (e as { code?: unknown }).code;
  return typeof code === 'string' && code ? code : null;
}

/**
 * 到期题目查询的 key（迁移 5.2 / C7）
 *
 * 导出成常量而不是写字面量：将来"写操作后要失效到期列表"时引用的就是它。
 * 字面量写两遍迟早不一致，而那种不一致**不会报错**。
 */
export const REVIEW_DUE_QUERY_KEY = ['review', 'due'] as const;

/**
 * 复习统计查询的 key（迁移 5.2 / C7）
 *
 * 提交/自评后失效的就是它 —— **只**是它（见文件头"为什么不是一条聚合 query"）。
 */
export const REVIEW_STATS_QUERY_KEY = ['review', 'stats'] as const;

export default function Review() {
  const { t } = useTranslation();
  const queryClient = useQueryClient();

  /**
   * 到期题目 + 今日配额（迁移 5.2 / C7）
   *
   * `remaining_quota` / `daily_limit` 来自**这条**响应 —— 两次请求之间用户
   * 可能刚提交过一道，从 `stats.today_done` 自己减会算错（见后端
   * `DueQuizListResponse` 的说明）。
   *
   * ⚠️ `getDueQuizzes` 目前不接受 `signal`，因此在途请求与改动前一样
   * 不会被 abort —— 这不是本次引入的退化（与 Dashboard 其余六个接口
   * 同一状态，见那边文件头的"signal 的去向"）。
   */
  const {
    data: dueData,
    dataUpdatedAt: dueDataUpdatedAt,
    isLoading: dueLoading,
    error: dueError,
  } = useQuery({
    queryKey: REVIEW_DUE_QUERY_KEY,
    queryFn: () => getDueQuizzes(50),
  });

  /** 复习统计（迁移 5.2 / C7）：提交/自评后只失效这一条 */
  const {
    data: statsData,
    isLoading: statsLoading,
    error: statsError,
  } = useQuery({
    queryKey: REVIEW_STATS_QUERY_KEY,
    queryFn: () => getReviewStats(),
  });

  // 每一项都给默认值：`data` 在首次加载完成前是 `undefined`
  const stats: ReviewStats | null = statsData ?? null;

  /** 任一条在首次取数中，页面都算"加载中"（与改动前 `Promise.all` 的整体感一致） */
  const loading = dueLoading || statsLoading;

  /**
   * 整页错误：任一条取数失败即成立（改动前 `Promise.all` 里任何一条
   * reject 都会让 `loadData` 进 catch，同一口径）。
   */
  const loadError = dueError ?? statsError;
  const error = loadError
    ? loadError instanceof Error
      ? loadError.message
      : t('review.loadFailed')
    : '';

  /**
   * 提交作答
   *
   * 这里**只做转发**：错误分流交给下面的 `onSubmitError`。
   * 为什么不在这一层 `catch`：hook 需要看到异常才能弹 toast，
   * 而页面需要看到 `error_code` 才能判断"是限额还是真错误" ——
   * 两边都要看，所以用回调而不是在这里把异常吃掉。
   */
  const submit = useCallback(
    (
      quiz: DueQuiz,
      userAnswer: string,
      timeSpentMs: number,
      selfRating: number | undefined,
      semanticGrading?: boolean,
    ): Promise<SubmitAnswerResponse> =>
      submitAnswer(quiz.id, userAnswer, timeSpentMs, selfRating, semanticGrading),
    [],
  );

  /**
   * 每次提交后刷新统计（今日已完成数变了）
   *
   * 迁移 5.2 / C7：`getReviewStats().then(setStats)` 改为失效统计那条 query。
   * **只**失效统计 —— 带上到期题目那条的话，`replaceAll` 会把答到一半的
   * 会话整个换掉（每次提交重拉 50 道题，请求形状也变了）。
   */
  const refreshStats = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: REVIEW_STATS_QUERY_KEY });
  }, [queryClient]);

  /**
   * 提交失败：按后端**错误码**分流，不匹配中文文案（阶段 0.11 / F-19）
   *
   * 后端 `POST /api/review/submit` 在额度用尽时返回
   * `error_code="DAILY_REVIEW_LIMIT_REACHED"`（文案中的数字会变，码不会）。
   * 额度用尽**不是错误**，是"今天做完了"—— 切到完成页，并刷新统计，
   * 否则完成页上的"今日已完成"显示的是旧值。
   *
   * ⚠️ 用 ref 拿 `setCompleted` 而不是直接从 `session` 解构：那会形成
   * **循环引用**（`onSubmitError` → `session` → `onSubmitError`），
   * `tsc` 会报 TS7022/TS2448。ref 在首次渲染后就填好，而回调只在
   * 用户交互时才跑，所以不存在"还没填上"的窗口。
   */
  const setCompletedRef = useRef<((v: boolean) => void) | null>(null);
  const onSubmitError = useCallback(
    (e: unknown) => {
      if (errorCodeOf(e) === 'DAILY_REVIEW_LIMIT_REACHED') {
        refreshStats();
        setCompletedRef.current?.(true);
      }
    },
    [refreshStats],
  );

  const session = useQuizSession<DueQuiz>({
    // 进度持久化：刷新后回到离开时的那一题（想法 8 阶段 3）
    scope: 'review',
    submit,
    // 每次提交成功都刷新统计：今日已完成数变了
    onSubmitted: refreshStats,
    // 自评也会推进调度并写入今日完成数
    onRated: refreshStats,
    onSubmitError,
  });
  const {
    quizzes,
    currentIndex,
    current,
    sessionCorrect,
    sessionTotal,
    completed,
    semanticGrading,
    submitting,
    isRated,
    ratingSubmitting,
    skipRating,
    replaceAll,
    clear,
    goTo,
    handlePrev,
    handleNext,
    handleSubmit,
    handleSelfRate,
    handleEnter,
    setAnswer,
    setSemanticGrading,
    setCompleted,
  } = session;
  // 供 onSubmitError 使用，见那里的说明。
  // ⚠️ 在 effect 里赋值而不是渲染期直接写：渲染期写 ref 被
  // react-hooks/refs 规则判为 error。回调只在用户交互时跑，那时早已填好。
  useEffect(() => {
    setCompletedRef.current = setCompleted;
  }, [setCompleted]);

  /**
   * 数据 → 会话的桥（迁移 5.2 / C7）
   *
   * `replaceAll` / `clear` / `setCompleted` 是会话状态的入口，query 到位后
   * 由这里灌进去。判据与改动前的 `loadData` **逐字相同**：只有"没有到期
   * 题目"才直接进完成页 —— 配额用尽时题目照样显示（B 方案，配额只影响
   * "能不能提交"，不影响"能不能看"）。
   *
   * ⚠️ 提交/自评只失效 `REVIEW_STATS_QUERY_KEY`，本 effect 的数据依赖
   * （`dueData` / `dueDataUpdatedAt`）不会变 —— 会话不会在答题中途被换掉。
   *
   * ⚠️ 依赖里带 `dueDataUpdatedAt` 而不只是 `dueData`：TanStack 的结构共享
   * 会让"内容没变的重取"返回**同一个对象**，只依赖 `data` 的话完成页的
   * 「继续复习」在题目列表没变化时不会重灌会话。`dataUpdatedAt` 每次成功
   * 取数都更新，与改动前"每次 loadData 都走一遍"逐字对应。
   */
  useEffect(() => {
    if (!dueData) return;
    if (dueData.items.length === 0) {
      clear();
      setCompleted(true);
    } else {
      replaceAll(dueData.items);
    }
  }, [dueData, dueDataUpdatedAt, clear, setCompleted, replaceAll]);

  /**
   * 重新拉取（错误页「重试」/ 完成页「继续复习」）
   *
   * 与改动前的 `loadData` 同一职责：两条 query 都失效重拉。
   * 到期题目那条重拉后，上面的桥会把新一批题灌回会话。
   */
  const reloadAll = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: REVIEW_DUE_QUERY_KEY });
    void queryClient.invalidateQueries({ queryKey: REVIEW_STATS_QUERY_KEY });
  }, [queryClient]);

  /** 题号条的数据：序号 + 是否已答 + 是否答对 */
  const navItems: QuizNavItem[] = quizzes.map((q, i) => ({
    index: i,
    submitted: q.submitted,
    isCorrect: q.result?.is_correct,
  }));

  /**
   * 今日剩余可结算数 / 每日上限（迁移 5.2 / C7：从本地状态改为派生值）
   *
   * ⚠️ 来源是 `/review/due` 响应的 `remaining_quota`，**不是**从
   * `stats.today_done` 自己减 —— 两次请求之间用户可能刚提交过一道。
   * 见后端 `DueQuizListResponse` 的说明。
   *
   * `dailyLimit` 的兜底链与改动前一致：列表响应的 `daily_limit` 优先，
   * 统计响应的次之；末端的 `10` 对应改动前 `useState(10)` 的初值。
   */
  const remainingQuota = dueData?.remaining_quota ?? 0;
  const dailyLimit = dueData?.daily_limit || statsData?.daily_limit || 10;

  /**
   * 今日额度是否已用尽（想法 8 阶段 4 / B 方案）
   *
   * 判据用**后端在同一次列表请求里给的** `remainingQuota`，而不是
   * 前端拿 `stats.today_done` 与 `dailyLimit` 自己比 —— 两个数字来自
   * 两次独立请求，中间用户可能刚提交过一道，自己比会算错。
   *
   * 为什么要有它：`/review/due` 一次装载 50 道，而每日只能结算 10 道。
   * 没有它的话，用户做到第 11 道点提交才拿到 429，
   * 而页面上还剩 40 道**看起来完全能点**的题 —— 一道道撞墙。
   *
   * ⚠️ 它只影响**未答题能不能提交**，不影响看与翻（见 `quotaExhausted` 的用法）。
   */
  const quotaExhausted = remainingQuota <= 0;

  // 焦点刻意不收回容器：这一页的焦点应当留在填空/简答输入框里（见 hook 的说明）
  const { containerRef, handleKeyDown } = useReviewKeyboard({ onEnter: handleEnter });

  if (loading) {
    return (
      <div style={{ textAlign: 'center', padding: 'var(--space-xl)' }}>{t('review.loading')}</div>
    );
  }

  // 完成页面
  if (completed) {
    // 每日限额从后端 /review/stats 读取（单一来源），见 docs/decisions.md#F-12。
    // `dailyLimit` 已在组件级算过，这里只需要今日已完成数。
    const todayDone = stats?.today_done ?? 0;
    return (
      <div className="page-enter" style={{ margin: '0 auto' }}>
        <h2>{t('review.done')}</h2>
        <div className="card" style={{ marginBottom: 'var(--space-lg)' }}>
          <h3>{t('review.sessionStats')}</h3>
          <p>{t('review.answerCount', { count: sessionTotal })}</p>
          <p>{t('review.correctCount', { count: sessionCorrect })}</p>
          <p>
            {t('review.accuracy', {
              percent: sessionTotal > 0 ? Math.round((sessionCorrect / sessionTotal) * 100) : 0,
            })}
          </p>
        </div>

        {stats && (
          <div className="card" style={{ marginBottom: 'var(--space-lg)' }}>
            <h3>{t('review.overallStats')}</h3>
            <p>{t('review.todayProgress', { done: todayDone, limit: dailyLimit })}</p>
            <p>{t('review.todayAccuracy', { percent: stats.today_accuracy })}</p>
            <p>{t('review.dueCount', { count: stats.due_count })}</p>
            <p>{t('review.totalReviews', { count: stats.total_reviews })}</p>
            <p>{t('review.totalAccuracy', { percent: stats.total_accuracy })}</p>
            <p>{t('review.totalQuizzes', { count: stats.total_quizzes })}</p>
          </div>
        )}

        {quotaExhausted ? (
          <div
            className="card card-accent-warning"
            style={{ textAlign: 'center', marginBottom: 'var(--space-md)' }}
          >
            {/* 原值 `#ff9800`（白底 2.16:1）与 F-36 的「中」徽章同色值，
                换成 `--color-warning` 的取值（#936408，白底 5.16:1）。 */}
            <p style={{ fontWeight: 600, color: 'var(--color-warning)' }}>
              {t('review.dailyLimitReached', { limit: dailyLimit })}
            </p>
            <p style={{ fontSize: '0.85rem', color: 'var(--color-text-secondary)' }}>
              {t('review.comeBackTomorrow')}
            </p>
          </div>
        ) : (
          <button className="btn btn-primary" onClick={reloadAll}>
            {t('review.continueReview')}
          </button>
        )}
      </div>
    );
  }

  if (error && quizzes.length === 0) {
    return (
      <div style={{ textAlign: 'center', padding: 'var(--space-xl)' }}>
        <p style={{ color: 'var(--color-error)' }}>{error}</p>
        <button className="btn btn-primary" onClick={reloadAll}>
          {t('review.retry')}
        </button>
      </div>
    );
  }

  if (!current) return null;

  const quiz = current.quiz;

  return (
    <div
      className="page-enter"
      ref={containerRef}
      onKeyDown={handleKeyDown}
      style={{ margin: '0 auto' }}
    >
      {/* 页面标题（a11y-audit **F-32**：这一页此前 `<h1>`~`<h6>` 数量为 **0**，
          axe 判 page-has-heading-one）。
          ⚠️ 补 h1 时要一起看**层级**：这一页在答题态下除此之外**没有任何标题**
          （`QuizAnswerCard` 里全是 p/span/button），所以补上 h1 就是完整的
          大纲，不存在上一轮踩到的 `h1 → h3` 跳级（§8.4 第 1 条）。
          为什么写在页面里而不是用 `ReviewProgress` 的 `title`：那个组件的文件头
          写明了两种排版的分工 ——"**答题复习侧：页面标题在别处**（或没有），
          进度条与两侧计数排在同一行"。也就是说标题本来就该长在这一页上，
          只是一直没写；传 `title` 会把进度条挤到第二行，那是改版式，
          不是修可访问性。
          标题用词取自项目里已有的说法：`CardReview.tsx` 里指到这一页的链接
          文案就是「答题复习」（`ReviewProgress` 的文件头也这么称呼它）。
          批次 C1：量尺交给 `<PageHeader>`（字号本就 1.5rem，观感不变），
          上面那条"标题长在页面上、不借 `ReviewProgress` 的 `title`"的结论不变。 */}
      <PageHeader title={t('review.title')} />

      {/* 进度条（与卡片复习页共用） */}
      <ReviewProgress
        index={currentIndex}
        total={quizzes.length}
        done={current.submitted}
        label={
          <>
            {currentIndex + 1} / {quizzes.length}
          </>
        }
        trailing={
          <>
            {t('review.headerProgress', {
              correct: sessionCorrect,
              total: sessionTotal,
              done: stats?.today_done ?? 0,
            })}
            {stats?.daily_limit ?? 10}
          </>
        }
      />

      {/* 题号导航条（想法 8）：可点题号跳转，四态可视 */}
      <QuizNavigator items={navItems} currentIndex={currentIndex} onJump={goTo} />

      {/* 今日额度：**始终显示还剩几道**（B 方案）
          原先只在"已用尽"时提示一句，于是用户看不到今天还有多少可做 ——
          做完第 10 道就只看到"休息一下吧"，不知道是全做完了还是被限额挡了。

          两种措辞：还有剩 → 中性提示；已用尽 → 警告色 + 说明仍可回看。 */}
      <div
        className={`card ${quotaExhausted ? 'card-accent-warning' : ''}`}
        style={{ marginBottom: 'var(--space-md)', textAlign: 'center' }}
      >
        <p
          style={{
            fontWeight: 600,
            color: quotaExhausted ? 'var(--color-warning)' : 'var(--color-text-secondary)',
          }}
        >
          {quotaExhausted
            ? t('quizNav.quotaExhaustedBanner', {
                // 用"上限 - 剩余"反推今日已结算数，而不是读 `stats.today_done` ——
                // 那个数来自另一次请求，可能落后于本次列表
                done: dailyLimit - remainingQuota,
                limit: dailyLimit,
              })
            : t('quizNav.quotaRemaining', { remaining: remainingQuota, limit: dailyLimit })}
        </p>
      </div>
      {/* 题目卡片（共享 QuizAnswerCard；提交竞态锁由 useQuizSession 的 submittingRef 承担，见 docs/decisions.md#F-23） */}
      <QuizAnswerCard
        quiz={quiz}
        userAnswer={current.userAnswer}
        submitted={current.submitted}
        result={current.result}
        submitting={submitting}
        showSm2Info
        showReviewMeta
        isLast={currentIndex >= quizzes.length - 1}
        selfRated={isRated(quiz.id)}
        selfRatingSubmitting={ratingSubmitting}
        semanticGrading={semanticGrading}
        onToggleSemanticGrading={setSemanticGrading}
        onSelectAnswer={setAnswer}
        onSubmit={handleSubmit}
        onSelfRate={handleSelfRate}
        onSkipSelfRate={() => skipRating(quiz.id)}
        onNext={handleNext}
        onPrev={handlePrev}
        hasPrev={currentIndex > 0}
        quotaExhausted={quotaExhausted}
      />
    </div>
  );
}
