/**
 * @file 设置页（PC）
 *
 * ## 数据流
 *
 * `GET /api/settings` 一次拿完整快照；每个控件的 `PATCH` 只提交自己那一段。
 * 服务端返回合并后的完整快照，前端 `setQueryData` 覆盖缓存 —— 不做
 * "改完再 GET 一次"的补拉，避免两次请求之间读到旧值。
 *
 * ## 联动
 *
 * - 每日复习上限：`review_service` 在 due/submit/stats 三处读取（后端已接线）
 * - 邮件开关/发送时间：`reminder_tasks` 每小时按用户小时过滤（后端已接线）
 * - 外观类偏好：只进 localStorage（`utils/devicePrefs.ts`），不落库
 * - 三条清洗开关（内容与生成组）：**只在"跑清洗"那一刻读**（`clean_tasks` →
 *   `clean_rules`）。改设置**不会**回头重跑已有笔记，所以打开开关只对之后
 *   清洗的文档生效 —— 存量笔记要重新清洗才用得上（`使用时的想法.txt:5-8` 的
 *   三条诉求在那里各有一个开关，C4 只改文案与样本，不改默认值）。
 *
 * 没接线的项不渲染，避免假开关。（2026-11 勘误，审计 05-m9：旧注释写「留存率、
 * 清洗规则、内容语言等不渲染」——三项实际早已接线，那是两个月前的状态；当前六组全部为真开关。）
 */
import { useEffect, useMemo, useRef, useState, type FocusEvent, type ReactNode } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';

import { exportNotesZip } from '../api/client';
import { exportAllData } from '../api/export';
import { getLlmUsage } from '../api/llm';
import { getReviewStats } from '../api/review';
import {
  getBackupStatus,
  getSettings,
  getSettingsUsage,
  patchSettings,
  triggerBackupNow,
  type SettingsPatchBody,
  type UserSettings,
} from '../api/settings';
import { useAuth } from '../contexts/AuthContext';
import { useConfirm } from '../components/ConfirmProvider';
import { useToast } from '../components/Toast';
import { useTranslation } from '../i18n';
import { useDevicePrefs, type FontScale } from '../utils/devicePrefs';
import {
  getNotificationPermission,
  requestNotificationPermission,
  sendTestNotification,
  type NotificationPermissionState,
} from '../utils/notifications';
import styles from './Settings.module.css';

const SETTINGS_KEY = ['settings'] as const;
const USAGE_KEY = ['settings', 'usage'] as const;
const STATS_KEY = ['settings', 'review-stats'] as const;
const LLM_USAGE_KEY = ['settings', 'llm-usage'] as const;
const BACKUP_STATUS_KEY = ['settings', 'backup-status'] as const;

/**
 * 成本展示：`cost` 现在是「**可空 + 分币种**」（2026-11 AI 审计 B 组 / R4）
 *
 * ## 为什么必须有这个函数
 *
 * 后端修掉「跨币种直接相加」之前，`totals.cost` 是一个数字 —— 它其实是把 USD 与 CNY
 * 直接加起来的荒唐值（审计实测注入 USD 1.00 + CNY 2.00 得到 3.0，而 `currency`
 * 还标着 USD）。修好之后：
 *
 * - 单币种（现实里的常态）：`cost` 是数字，行为与改造前**逐字不变**
 * - 多币种：`cost` 是 **null**（后端刻意不给合计数、也不给 0），真相在
 *   `cost_by_currency` 里，同时 `mixed_currency: true`
 *
 * 原来这里直接写 `totals.cost.toFixed(2)` —— 混合币种时会 TypeError。而"只显示一个
 * 币种的数、把另一个币种的钱悄悄吞掉"正是这次要修的毛病，所以也不能退回取第一个。
 */
function formatUsageCost(
  totals: {
    cost?: number | null;
    cost_by_currency?: { [key: string]: number } | null;
  },
  currency?: string | null,
): string {
  // 单币种：与改造前逐字一致（`3.50 USD`）—— 币种标签仍取顶层 `currency`
  // （语义已收窄为"当前配置 provider 的币种"；混合币种时后端会把 cost 置 null，
  //  所以这里用它是安全的）
  if (totals.cost != null) {
    return `${totals.cost.toFixed(2)} ${currency ?? ''}`.trim();
  }
  const parts = Object.entries(totals.cost_by_currency ?? {}).map(
    ([currency, amount]) => `${currency} ${amount.toFixed(2)}`,
  );
  // 一个币种的金额都算不出来时给破折号：`price_configured` 为 false 的那条分支
  // 会显示「价格未配置」，所以走到这里一定有至少一个币种有价
  return parts.length > 0 ? parts.join(' · ') : '—';
}

const SECTIONS = [
  { id: 'study', no: '01', labelKey: 'settings.nav.study' },
  { id: 'reminders', no: '02', labelKey: 'settings.nav.reminders' },
  { id: 'content', no: '03', labelKey: 'settings.nav.content' },
  { id: 'appearance', no: '04', labelKey: 'settings.nav.appearance' },
  { id: 'account', no: '05', labelKey: 'settings.nav.account' },
  { id: 'data', no: '06', labelKey: 'settings.nav.data' },
] as const;

type SectionId = (typeof SECTIONS)[number]['id'];

function mergePatch(current: UserSettings, body: SettingsPatchBody): UserSettings {
  const study = body.study;
  const reminders = body.reminders;
  const content = body.content;
  return {
    ...current,
    study: {
      ...current.study,
      ...(typeof study?.daily_review_limit === 'number'
        ? { daily_review_limit: study.daily_review_limit }
        : {}),
      ...(typeof study?.desired_retention === 'number'
        ? { desired_retention: study.desired_retention }
        : {}),
      ...(typeof study?.max_interval_days === 'number'
        ? { max_interval_days: study.max_interval_days }
        : {}),
    },
    reminders: {
      ...current.reminders,
      ...(typeof reminders?.email_enabled === 'boolean'
        ? { email_enabled: reminders.email_enabled }
        : {}),
      ...(typeof reminders?.email_hour === 'number' ? { email_hour: reminders.email_hour } : {}),
    },
    content: {
      ...current.content,
      ...(content?.output_locale ? { output_locale: content.output_locale } : {}),
      ...(typeof content?.card_max_new_per_run === 'number'
        ? { card_max_new_per_run: content.card_max_new_per_run }
        : {}),
      ...(typeof content?.clean_simplify_formula === 'boolean'
        ? { clean_simplify_formula: content.clean_simplify_formula }
        : {}),
      ...(typeof content?.clean_normalize_spacing === 'boolean'
        ? { clean_normalize_spacing: content.clean_normalize_spacing }
        : {}),
      ...(typeof content?.clean_normalize_heading_levels === 'boolean'
        ? { clean_normalize_heading_levels: content.clean_normalize_heading_levels }
        : {}),
    },
  };
}

function formatBytes(bytes: number): string {
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(2)} GB`;
  if (bytes >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
  return `${Math.round(bytes / 1024)} KB`;
}

function hours(): number[] {
  return Array.from({ length: 24 }, (_, i) => i);
}

function hourLabel(hour: number): string {
  return `${String(hour).padStart(2, '0')}:00`;
}

/** 环境默认值可能不在预设档位里；把它作为只读选项并入，避免 select 空白。 */
function withCurrentValue(values: number[], current: number): number[] {
  if (values.includes(current)) return values;
  return [...values, current].sort((a, b) => a - b);
}

export default function Settings() {
  const { t, locale, setLocale } = useTranslation();
  const { logoutAllDevices } = useAuth();
  const { prefs, setPref } = useDevicePrefs();
  const confirm = useConfirm();
  const toast = useToast();
  const queryClient = useQueryClient();

  const settingsQuery = useQuery({ queryKey: SETTINGS_KEY, queryFn: getSettings });
  const usageQuery = useQuery({ queryKey: USAGE_KEY, queryFn: getSettingsUsage });
  const statsQuery = useQuery({ queryKey: STATS_KEY, queryFn: getReviewStats });
  const llmUsageQuery = useQuery({
    queryKey: LLM_USAGE_KEY,
    queryFn: () => getLlmUsage(30),
  });
  // 备份状态行：直连执行的「立即备份」完成后要能刷新它，所以不用全局缓存时长的
  // 陈旧兜底 —— refetch 拿的是磁盘上的最新快照事实。
  const backupQuery = useQuery({
    queryKey: BACKUP_STATUS_KEY,
    queryFn: getBackupStatus,
  });

  const [active, setActive] = useState<SectionId>('study');
  const [savedSection, setSavedSection] = useState<SectionId | null>(null);
  const [exporting, setExporting] = useState(false);
  const [exportingAll, setExportingAll] = useState(false);
  const [backingUp, setBackingUp] = useState(false);
  const [notifPermission, setNotifPermission] = useState<NotificationPermissionState>(() =>
    getNotificationPermission(),
  );
  const dailyInputRef = useRef<HTMLInputElement>(null);
  const cardCapInputRef = useRef<HTMLInputElement>(null);
  const savedTimer = useRef<number | null>(null);
  const initialHashApplied = useRef(false);
  const spyLocked = useRef(false);

  const mutation = useMutation({
    mutationFn: ({ body }: { section: SectionId; body: SettingsPatchBody }) => patchSettings(body),
    onMutate: async ({ body }) => {
      await queryClient.cancelQueries({ queryKey: SETTINGS_KEY, exact: true });
      const previous = queryClient.getQueryData<UserSettings>(SETTINGS_KEY);
      if (previous) queryClient.setQueryData(SETTINGS_KEY, mergePatch(previous, body));
      return { previous };
    },
    onError: (error, vars, context) => {
      if (context?.previous) {
        queryClient.setQueryData(SETTINGS_KEY, context.previous);
        if (vars.section === 'study' && dailyInputRef.current) {
          dailyInputRef.current.value = String(context.previous.study.daily_review_limit);
        }
        if (vars.section === 'content' && cardCapInputRef.current) {
          cardCapInputRef.current.value = String(context.previous.content.card_max_new_per_run);
        }
      }
      toast.error(t('settings.saveFailed'), error instanceof Error ? error.message : undefined);
    },
    onSuccess: (next, vars) => {
      queryClient.setQueryData(SETTINGS_KEY, next);
      if (vars.section === 'study') {
        void queryClient.invalidateQueries({ queryKey: STATS_KEY });
      }
      setSavedSection(vars.section);
      if (savedTimer.current !== null) window.clearTimeout(savedTimer.current);
      savedTimer.current = window.setTimeout(() => setSavedSection(null), 1800);
    },
  });

  useEffect(() => {
    return () => {
      if (savedTimer.current !== null) window.clearTimeout(savedTimer.current);
    };
  }, []);

  // 深链接 `/settings#account`：数据到位后再滚，避免卡片还没挂载就找不到节点。
  // 只应用一次 —— 每次保存都会换一个新的 query data 对象，重复应用会把页面
  // 从用户正在看的组拽回 URL 里的旧锚点。
  useEffect(() => {
    if (!settingsQuery.data || initialHashApplied.current) return;
    const id = window.location.hash.replace('#', '');
    if (!SECTIONS.some((section) => section.id === id)) {
      initialHashApplied.current = true;
      return;
    }
    // 标记放在定时器里：StrictMode 的 mount→cleanup→mount 会清掉第一次的
    // timer，若同步置位，第二次就直接 return，锚点永远不生效。
    const timer = window.setTimeout(() => {
      initialHashApplied.current = true;
      scrollTo(id as SectionId, false);
    }, 0);
    return () => window.clearTimeout(timer);
  }, [settingsQuery.data]);

  // 左栏随滚动高亮：与原型一致，用滚动位置而不是 IntersectionObserver
  // （后者在"卡片比视口高"时会把上一组也算进来）。
  useEffect(() => {
    const onScroll = () => {
      // 程序化滚动（点左栏 / 深链接）期间不要抢 active：
      // 否则 smooth scroll 的中间位置会把高亮停在上一组。
      // 锁在用户下一次真实滚动/按键时解除（pointerdown 覆盖拖动滚动条）。
      if (spyLocked.current) return;
      const cards = SECTIONS.map((s) => document.getElementById(`settings-${s.id}`)).filter(
        (el): el is HTMLElement => el !== null,
      );
      if (cards.length === 0) return;
      const line = window.scrollY + 180;
      let current: SectionId = SECTIONS[0].id;
      cards.forEach((card) => {
        if (card.getBoundingClientRect().top + window.scrollY <= line) {
          current = card.id.replace('settings-', '') as SectionId;
        }
      });
      if (window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 2) {
        current = SECTIONS[SECTIONS.length - 1].id;
      }
      setActive(current);
    };
    onScroll();
    window.addEventListener('scroll', onScroll, { passive: true });
    return () => window.removeEventListener('scroll', onScroll);
  }, []);

  // 用户一旦真正滚动/按键，滚动高亮重新接管；程序化滚动本身不算。
  useEffect(() => {
    const unlock = () => {
      spyLocked.current = false;
    };
    window.addEventListener('pointerdown', unlock);
    window.addEventListener('wheel', unlock, { passive: true });
    window.addEventListener('touchstart', unlock, { passive: true });
    window.addEventListener('keydown', unlock);
    return () => {
      window.removeEventListener('pointerdown', unlock);
      window.removeEventListener('wheel', unlock);
      window.removeEventListener('touchstart', unlock);
      window.removeEventListener('keydown', unlock);
    };
  }, []);

  const usagePercent = useMemo(() => {
    const storage = usageQuery.data?.storage;
    if (!storage || storage.quota_bytes <= 0) return 0;
    return Math.min(100, (storage.used_bytes / storage.quota_bytes) * 100);
  }, [usageQuery.data]);

  function save(section: SectionId, body: SettingsPatchBody) {
    mutation.mutate({ section, body });
  }

  function commitDailyLimit(event: FocusEvent<HTMLInputElement>) {
    if (!settingsQuery.data) return;
    const parsed = Number(event.currentTarget.value);
    const value = Number.isFinite(parsed) ? Math.round(parsed) : NaN;
    if (!Number.isFinite(value) || value < 5 || value > 100) {
      event.currentTarget.value = String(settingsQuery.data.study.daily_review_limit);
      toast.error(t('settings.study.invalidLimit'));
      return;
    }
    event.currentTarget.value = String(value);
    if (value === settingsQuery.data.study.daily_review_limit) return;
    save('study', { study: { daily_review_limit: value } });
  }

  function commitCardCap(event: FocusEvent<HTMLInputElement>) {
    if (!settingsQuery.data) return;
    const parsed = Number(event.currentTarget.value);
    const value = Number.isFinite(parsed) ? Math.round(parsed) : NaN;
    if (!Number.isFinite(value) || value < 50 || value > 1000) {
      event.currentTarget.value = String(settingsQuery.data.content.card_max_new_per_run);
      toast.error(t('settings.content.invalidCardCap'));
      return;
    }
    event.currentTarget.value = String(value);
    if (value === settingsQuery.data.content.card_max_new_per_run) return;
    save('content', { content: { card_max_new_per_run: value } });
  }

  async function handleRequestPermission() {
    const granted = await requestNotificationPermission();
    setNotifPermission(getNotificationPermission());
    if (granted) {
      toast.success(t('settings.reminders.permissionGranted'));
    } else {
      toast.error(t('settings.reminders.permissionDenied'));
    }
  }

  function handleTestNotification() {
    const ok = sendTestNotification(
      t('settings.reminders.testTitle'),
      t('settings.reminders.testBody'),
    );
    if (!ok) {
      toast.error(t('settings.reminders.permissionDenied'));
    }
  }

  /** blob → 浏览器下载。`revokeObjectURL` 必须在 finally 里：blob URL 会把
   * 整个文件钉在内存里，不释放的话每次导出都漏一份（页面完全看不出来）。 */
  function downloadBlob(blob: Blob, filename: string) {
    const url = URL.createObjectURL(blob);
    try {
      const anchor = document.createElement('a');
      anchor.href = url;
      anchor.download = filename;
      document.body.appendChild(anchor);
      anchor.click();
      document.body.removeChild(anchor);
    } finally {
      URL.revokeObjectURL(url);
    }
  }

  async function handleExport() {
    setExporting(true);
    try {
      const { blob, filename } = await exportNotesZip('clean');
      // 文件名优先用后端给的（sanitize 规则只有后端一份实现），解析不出来才回退
      downloadBlob(blob, filename ?? 'engramnote-export.zip');
      toast.success(t('settings.data.exportDone'));
    } catch (error) {
      toast.error(
        t('settings.data.exportFailed'),
        error instanceof Error ? error.message : undefined,
      );
    } finally {
      setExporting(false);
    }
  }

  async function handleExportAll() {
    setExportingAll(true);
    try {
      const { blob, filename } = await exportAllData();
      downloadBlob(blob, filename ?? 'engramnote-full-export.zip');
      toast.success(t('settings.data.exportAllDone'));
    } catch (error) {
      toast.error(
        t('settings.data.exportAllFailed'),
        error instanceof Error ? error.message : undefined,
      );
    } finally {
      setExportingAll(false);
    }
  }

  async function handleBackupNow() {
    setBackingUp(true);
    try {
      // 202：两种模式（入队 / 直连完成）对用户是同一句话 ——
      // “已触发”；状态行随后刷新，真实进度以快照产物为准。
      await triggerBackupNow();
      toast.success(t('settings.data.backupDone'));
      await backupQuery.refetch();
    } catch (error) {
      toast.error(
        t('settings.data.backupFailed'),
        error instanceof Error ? error.message : undefined,
      );
    } finally {
      setBackingUp(false);
    }
  }

  async function handleLogoutAll() {
    const ok = await confirm({
      title: t('settings.account.logoutAllConfirm'),
      message: t('settings.account.logoutAllHint'),
      confirmText: t('settings.account.logoutAll'),
      danger: true,
    });
    if (!ok) return;
    await logoutAllDevices();
  }

  function scrollTo(id: SectionId, smooth = true) {
    const card = document.getElementById(`settings-${id}`);
    if (!card) return;
    spyLocked.current = true;
    setActive(id);
    card.scrollIntoView({ behavior: smooth ? 'smooth' : 'auto', block: 'start' });
    window.history.replaceState(null, '', `#${id}`);
  }

  if (settingsQuery.isLoading) {
    return (
      <div className={styles.page}>
        <div className={styles.loading} role="status">
          {t('settings.loading')}
        </div>
      </div>
    );
  }

  if (settingsQuery.isError || !settingsQuery.data) {
    return (
      <div className={styles.page}>
        <h1 className={styles.title}>{t('settings.title')}</h1>
        <p className={styles.subtitle}>{t('settings.loadFailed')}</p>
        <button className="btn btn-primary" type="button" onClick={() => settingsQuery.refetch()}>
          {t('settings.retry')}
        </button>
      </div>
    );
  }

  const data = settingsQuery.data;
  const storage = usageQuery.data?.storage;
  const retentionOptions = withCurrentValue([0.8, 0.85, 0.9, 0.95], data.study.desired_retention);
  const maxIntervalOptions = withCurrentValue([365, 1825, 3650], data.study.max_interval_days);

  return (
    <div className={styles.page}>
      <header className={styles.pageHead}>
        <div>
          <div className={styles.eyebrow}>PREFERENCES</div>
          <h1 className={styles.title}>{t('settings.title')}</h1>
          <p className={styles.subtitle}>{t('settings.subtitle')}</p>
        </div>
      </header>

      <div className={styles.layout}>
        <nav className={styles.sectionRail} aria-label={t('settings.navLabel')}>
          <div className={styles.railLabel}>{t('settings.navLabel')}</div>
          {SECTIONS.map((section) => (
            <button
              key={section.id}
              type="button"
              className={`${styles.railItem} ${active === section.id ? styles.railItemActive : ''}`}
              onClick={() => scrollTo(section.id)}
              aria-current={active === section.id ? 'page' : undefined}
            >
              <i>{section.no}</i>
              <span>{t(section.labelKey)}</span>
            </button>
          ))}
        </nav>

        <div className={styles.panel}>
          <section
            id="settings-study"
            className={`card ${styles.card}`}
            aria-labelledby="settings-study-title"
          >
            <SectionHeader
              id="settings-study-title"
              no="01"
              title={t('settings.study.title')}
              desc={t('settings.study.desc')}
              saved={savedSection === 'study'}
              saving={mutation.isPending && mutation.variables?.section === 'study'}
            />
            <div className={styles.rows}>
              <div className={styles.row}>
                <div>
                  <label className={styles.rowLabel} htmlFor="daily-review-limit">
                    {t('settings.study.daily')}
                  </label>
                  <p className={styles.hint} id="daily-review-limit-hint">
                    {t('settings.study.dailyHint')}
                  </p>
                </div>
                <div className={styles.control}>
                  <div className={styles.number}>
                    <input
                      id="daily-review-limit"
                      ref={dailyInputRef}
                      type="number"
                      min={5}
                      max={100}
                      step={1}
                      defaultValue={data.study.daily_review_limit}
                      onBlur={commitDailyLimit}
                      aria-describedby="daily-review-limit-hint"
                    />
                    <span className={styles.unit}>{t('settings.study.unit')}</span>
                  </div>
                </div>
              </div>

              <div className={styles.row}>
                <div>
                  <span className={styles.rowLabel}>{t('settings.study.usage')}</span>
                  <p className={styles.hint}>{t('settings.study.usageHint')}</p>
                </div>
                <div className={styles.control}>
                  {statsQuery.isError ? (
                    <ReadFailed onRetry={() => statsQuery.refetch()} />
                  ) : (
                    <span className={styles.readonly}>
                      {statsQuery.data
                        ? t('settings.study.usageValue', {
                            done: statsQuery.data.today_done,
                            limit: statsQuery.data.daily_limit,
                            remaining: Math.max(
                              0,
                              statsQuery.data.daily_limit - statsQuery.data.today_done,
                            ),
                          })
                        : t('settings.data.loading')}
                    </span>
                  )}
                </div>
              </div>

              <details className={styles.advanced}>
                <summary>{t('settings.study.advanced')}</summary>
                <div className={styles.advancedBody}>
                  <div className={styles.row}>
                    <div>
                      <label className={styles.rowLabel} htmlFor="desired-retention">
                        {t('settings.study.retention')}
                      </label>
                      <p className={styles.hint}>{t('settings.study.retentionHint')}</p>
                    </div>
                    <div className={styles.control}>
                      <select
                        id="desired-retention"
                        value={data.study.desired_retention}
                        onChange={(event) =>
                          save('study', {
                            study: {
                              desired_retention: Number(event.target.value) as
                                0.8 | 0.85 | 0.9 | 0.95,
                            },
                          })
                        }
                      >
                        {retentionOptions.map((value) => {
                          const isCurrent = value === data.study.desired_retention;
                          const isPreset = [0.8, 0.85, 0.9, 0.95].includes(value);
                          return (
                            <option key={value} value={value} disabled={isCurrent && !isPreset}>
                              {isPreset
                                ? `${Math.round(value * 100)}%`
                                : t('settings.study.deploymentValue', {
                                    value: `${Math.round(value * 100)}%`,
                                  })}
                            </option>
                          );
                        })}
                      </select>
                    </div>
                  </div>
                  <div className={styles.row}>
                    <div>
                      <label className={styles.rowLabel} htmlFor="max-interval">
                        {t('settings.study.maxInterval')}
                      </label>
                      <p className={styles.hint}>{t('settings.study.maxIntervalHint')}</p>
                    </div>
                    <div className={styles.control}>
                      <select
                        id="max-interval"
                        value={data.study.max_interval_days}
                        onChange={(event) =>
                          save('study', {
                            study: {
                              max_interval_days: Number(event.target.value) as 365 | 1825 | 3650,
                            },
                          })
                        }
                      >
                        {maxIntervalOptions.map((value) => {
                          const isCurrent = value === data.study.max_interval_days;
                          const isPreset = [365, 1825, 3650].includes(value);
                          return (
                            <option key={value} value={value} disabled={isCurrent && !isPreset}>
                              {isPreset
                                ? t('settings.study.years', { years: value / 365 })
                                : t('settings.study.deploymentValue', { value: `${value} 天` })}
                            </option>
                          );
                        })}
                      </select>
                    </div>
                  </div>
                </div>
              </details>
            </div>
          </section>

          <section
            id="settings-reminders"
            className={`card ${styles.card}`}
            aria-labelledby="settings-reminders-title"
          >
            <SectionHeader
              id="settings-reminders-title"
              no="02"
              title={t('settings.reminders.title')}
              desc={t('settings.reminders.desc')}
              saved={savedSection === 'reminders'}
              saving={mutation.isPending && mutation.variables?.section === 'reminders'}
            />
            <div className={styles.rows}>
              <div className={styles.row}>
                <div>
                  <span className={styles.rowLabel}>{t('settings.reminders.email')}</span>
                  <p className={styles.hint}>
                    {data.reminders.email_configured
                      ? t('settings.reminders.emailHint')
                      : t('settings.reminders.emailUnavailable')}
                  </p>
                </div>
                <div className={styles.control}>
                  <Toggle
                    label={t('settings.reminders.email')}
                    checked={data.reminders.email_enabled}
                    disabled={!data.reminders.email_configured && !data.reminders.email_enabled}
                    onChange={(checked) =>
                      save('reminders', { reminders: { email_enabled: checked } })
                    }
                  />
                </div>
              </div>

              <div className={styles.row}>
                <div>
                  <label className={styles.rowLabel} htmlFor="email-hour">
                    {t('settings.reminders.emailTime')}
                  </label>
                  <p className={styles.hint}>{t('settings.reminders.emailTimeHint')}</p>
                </div>
                <div className={styles.control}>
                  <select
                    id="email-hour"
                    value={data.reminders.email_hour}
                    onChange={(event) =>
                      save('reminders', { reminders: { email_hour: Number(event.target.value) } })
                    }
                  >
                    {hours().map((hour) => (
                      <option key={hour} value={hour}>
                        {hourLabel(hour)}
                      </option>
                    ))}
                  </select>
                </div>
              </div>

              <div className={styles.row}>
                <div>
                  <span className={styles.rowLabel}>{t('settings.reminders.desktop')}</span>
                  <p className={styles.hint}>{t('settings.reminders.desktopHint')}</p>
                </div>
                <div className={styles.control}>
                  <Toggle
                    label={t('settings.reminders.desktop')}
                    checked={prefs.desktopNotifications}
                    onChange={(checked) => setPref('desktopNotifications', checked)}
                  />
                </div>
              </div>

              <div className={styles.row}>
                <div>
                  <span className={styles.rowLabel}>{t('settings.reminders.permission')}</span>
                  <p className={styles.hint}>
                    {t(`settings.reminders.permission_${notifPermission}`)}
                  </p>
                </div>
                <div className={styles.control}>
                  <button
                    className="btn btn-secondary"
                    type="button"
                    onClick={handleRequestPermission}
                    disabled={notifPermission === 'unsupported' || notifPermission === 'granted'}
                  >
                    {t('settings.reminders.requestPermission')}
                  </button>
                  <button
                    className="btn btn-secondary"
                    type="button"
                    onClick={handleTestNotification}
                    disabled={notifPermission !== 'granted'}
                  >
                    {t('settings.reminders.testNotification')}
                  </button>
                </div>
              </div>

              <div className={styles.row}>
                <div>
                  <span className={styles.rowLabel}>{t('settings.reminders.quiet')}</span>
                  <p className={styles.hint}>{t('settings.reminders.quietHint')}</p>
                </div>
                <div className={styles.control}>
                  <div className={styles.quiet}>
                    <select
                      aria-label={t('settings.reminders.quietStart')}
                      value={prefs.quietStart}
                      onChange={(event) => setPref('quietStart', Number(event.target.value))}
                    >
                      {hours().map((hour) => (
                        <option key={hour} value={hour}>
                          {hourLabel(hour)}
                        </option>
                      ))}
                    </select>
                    <span>{t('settings.reminders.to')}</span>
                    <select
                      aria-label={t('settings.reminders.quietEnd')}
                      value={prefs.quietEnd}
                      onChange={(event) => setPref('quietEnd', Number(event.target.value))}
                    >
                      {hours().map((hour) => (
                        <option key={hour} value={hour}>
                          {hourLabel(hour)}
                        </option>
                      ))}
                    </select>
                  </div>
                </div>
              </div>
            </div>
          </section>

          <section
            id="settings-content"
            className={`card ${styles.card}`}
            aria-labelledby="settings-content-title"
          >
            <SectionHeader
              id="settings-content-title"
              no="03"
              title={t('settings.content.title')}
              desc={t('settings.content.desc')}
              saved={savedSection === 'content'}
              saving={mutation.isPending && mutation.variables?.section === 'content'}
            />
            <div className={styles.rows}>
              <div className={styles.row}>
                <div>
                  <span className={styles.rowLabel}>{t('settings.content.outputLocale')}</span>
                  <p className={styles.hint}>{t('settings.content.outputLocaleHint')}</p>
                </div>
                <div className={styles.control}>
                  <div
                    className={styles.seg}
                    role="group"
                    aria-label={t('settings.content.outputLocale')}
                  >
                    {(
                      [
                        ['follow', 'settings.content.localeFollow'],
                        ['zh-CN', 'settings.content.localeZh'],
                        ['en', 'settings.content.localeEn'],
                      ] as const
                    ).map(([value, key]) => (
                      <button
                        key={value}
                        type="button"
                        className={data.content.output_locale === value ? styles.segActive : ''}
                        aria-pressed={data.content.output_locale === value}
                        onClick={() =>
                          save('content', {
                            content: { output_locale: value },
                          })
                        }
                      >
                        {t(key)}
                      </button>
                    ))}
                  </div>
                </div>
              </div>

              <div className={styles.row}>
                <div>
                  <label className={styles.rowLabel} htmlFor="card-max-new">
                    {t('settings.content.cardCap')}
                  </label>
                  <p className={styles.hint} id="card-max-new-hint">
                    {t('settings.content.cardCapHint')}
                  </p>
                </div>
                <div className={styles.control}>
                  <div className={styles.number}>
                    <input
                      id="card-max-new"
                      ref={cardCapInputRef}
                      type="number"
                      min={50}
                      max={1000}
                      step={10}
                      defaultValue={data.content.card_max_new_per_run}
                      onBlur={commitCardCap}
                      aria-describedby="card-max-new-hint"
                    />
                    <span className={styles.unit}>{t('settings.content.cards')}</span>
                  </div>
                </div>
              </div>

              <CleanRuleRow
                label={t('settings.content.cleanFormula')}
                hint={t('settings.content.cleanFormulaHint')}
                before={t('settings.content.cleanFormulaSampleBefore')}
                after={t('settings.content.cleanFormulaSampleAfter')}
                checked={data.content.clean_simplify_formula}
                onChange={(checked) =>
                  save('content', {
                    content: { clean_simplify_formula: checked },
                  })
                }
              >
                <p className={styles.hint}>
                  <strong>
                    {data.content.clean_simplify_formula
                      ? t('settings.content.cleanFormulaStateOn')
                      : t('settings.content.cleanFormulaStateOff')}
                  </strong>
                </p>
                <p className={styles.hint}>{t('settings.content.cleanFormulaRerun')}</p>
              </CleanRuleRow>

              <CleanRuleRow
                label={t('settings.content.cleanSpacing')}
                hint={t('settings.content.cleanSpacingHint')}
                before={t('settings.content.cleanSpacingSampleBefore')}
                after={t('settings.content.cleanSpacingSampleAfter')}
                checked={data.content.clean_normalize_spacing}
                onChange={(checked) =>
                  save('content', {
                    content: { clean_normalize_spacing: checked },
                  })
                }
              />

              <CleanRuleRow
                label={t('settings.content.cleanHeadings')}
                hint={t('settings.content.cleanHeadingsHint')}
                before={t('settings.content.cleanHeadingsSampleBefore')}
                after={t('settings.content.cleanHeadingsSampleAfter')}
                checked={data.content.clean_normalize_heading_levels}
                onChange={(checked) =>
                  save('content', {
                    content: { clean_normalize_heading_levels: checked },
                  })
                }
              />
            </div>
          </section>

          <section
            id="settings-appearance"
            className={`card ${styles.card}`}
            aria-labelledby="settings-appearance-title"
          >
            <SectionHeader
              id="settings-appearance-title"
              no="04"
              title={t('settings.appearance.title')}
              desc={t('settings.appearance.desc')}
              saved={savedSection === 'appearance'}
              saving={false}
            />
            <div className={styles.rows}>
              <div className={styles.row}>
                <div>
                  <span className={styles.rowLabel}>{t('settings.appearance.language')}</span>
                  <p className={styles.hint}>{t('settings.appearance.languageHint')}</p>
                </div>
                <div className={styles.control}>
                  <div
                    className={styles.seg}
                    role="group"
                    aria-label={t('settings.appearance.language')}
                  >
                    <button
                      type="button"
                      className={locale === 'zh-CN' ? styles.segActive : ''}
                      aria-pressed={locale === 'zh-CN'}
                      onClick={() => setLocale('zh-CN')}
                    >
                      中文
                    </button>
                    <button
                      type="button"
                      className={locale === 'en' ? styles.segActive : ''}
                      aria-pressed={locale === 'en'}
                      onClick={() => setLocale('en')}
                    >
                      English
                    </button>
                  </div>
                </div>
              </div>

              <div className={styles.row}>
                <div>
                  <span className={styles.rowLabel}>{t('settings.appearance.font')}</span>
                  <p className={styles.hint}>{t('settings.appearance.fontHint')}</p>
                </div>
                <div className={styles.control}>
                  <div
                    className={styles.seg}
                    role="group"
                    aria-label={t('settings.appearance.font')}
                  >
                    {(['sm', 'md', 'lg'] as FontScale[]).map((scale) => (
                      <button
                        key={scale}
                        type="button"
                        className={prefs.fontScale === scale ? styles.segActive : ''}
                        aria-pressed={prefs.fontScale === scale}
                        onClick={() => setPref('fontScale', scale)}
                      >
                        {t(`settings.appearance.font_${scale}`)}
                      </button>
                    ))}
                  </div>
                </div>
              </div>

              <div className={styles.row}>
                <div>
                  <span className={styles.rowLabel}>{t('settings.appearance.reduceMotion')}</span>
                  <p className={styles.hint}>{t('settings.appearance.reduceMotionHint')}</p>
                </div>
                <div className={styles.control}>
                  <Toggle
                    label={t('settings.appearance.reduceMotion')}
                    checked={prefs.reduceMotion}
                    onChange={(checked) => setPref('reduceMotion', checked)}
                  />
                </div>
              </div>

              <div className={styles.row}>
                <div>
                  <span className={styles.rowLabel}>{t('settings.appearance.adhd')}</span>
                  <p className={styles.hint}>{t('settings.appearance.adhdHint')}</p>
                </div>
                <div className={styles.control}>
                  <Toggle
                    label={t('settings.appearance.adhd')}
                    checked={prefs.adhdDefault}
                    onChange={(checked) => setPref('adhdDefault', checked)}
                  />
                </div>
              </div>

              <div className={styles.row}>
                <div>
                  <span className={styles.rowLabel}>{t('settings.appearance.sidebar')}</span>
                  <p className={styles.hint}>{t('settings.appearance.sidebarHint')}</p>
                </div>
                <div className={styles.control}>
                  <Toggle
                    label={t('settings.appearance.sidebar')}
                    checked={prefs.sidebarCollapsed}
                    onChange={(checked) => setPref('sidebarCollapsed', checked)}
                  />
                </div>
              </div>
            </div>
          </section>

          <section
            id="settings-account"
            className={`card ${styles.card}`}
            aria-labelledby="settings-account-title"
          >
            <SectionHeader
              id="settings-account-title"
              no="05"
              title={t('settings.account.title')}
              desc={t('settings.account.desc')}
              saved={false}
              saving={false}
            />
            <div className={styles.rows}>
              <ReadonlyRow label={t('settings.account.email')} value={data.account.email} />
              <ReadonlyRow label={t('settings.account.username')} value={data.account.username} />
              <div className={styles.row}>
                <div>
                  <span className={styles.rowLabel}>{t('settings.account.sessions')}</span>
                  <p className={styles.hint}>{t('settings.account.sessionsHint')}</p>
                </div>
                <div className={styles.control}>
                  <button
                    className="btn btn-danger-outline"
                    type="button"
                    onClick={handleLogoutAll}
                  >
                    {t('settings.account.logoutAll')}
                  </button>
                </div>
              </div>
            </div>
          </section>

          <section
            id="settings-data"
            className={`card ${styles.card}`}
            aria-labelledby="settings-data-title"
          >
            <SectionHeader
              id="settings-data-title"
              no="06"
              title={t('settings.data.title')}
              desc={t('settings.data.desc')}
              saved={false}
              saving={false}
            />
            <div className={styles.rows}>
              <div className={styles.row}>
                <div>
                  <span className={styles.rowLabel}>{t('settings.data.storage')}</span>
                  <p className={styles.hint}>{t('settings.data.storageHint')}</p>
                </div>
                <div className={styles.control}>
                  <div className={styles.progressBlock}>
                    <div
                      className={styles.progress}
                      role="progressbar"
                      aria-valuemin={0}
                      aria-valuemax={100}
                      aria-valuenow={Math.round(usagePercent)}
                      aria-label={t('settings.data.storage')}
                    >
                      <span style={{ width: `${usagePercent}%` }} />
                    </div>
                    <span className={styles.progressText}>
                      {usageQuery.isError ? (
                        <ReadFailed onRetry={() => usageQuery.refetch()} />
                      ) : storage ? (
                        `${formatBytes(storage.used_bytes)} / ${
                          storage.quota_bytes > 0 ? formatBytes(storage.quota_bytes) : '∞'
                        }`
                      ) : (
                        t('settings.data.loading')
                      )}
                    </span>
                  </div>
                </div>
              </div>

              <div className={styles.row}>
                <div>
                  <span className={styles.rowLabel}>{t('settings.data.llm')}</span>
                  <p className={styles.hint}>{t('settings.data.llmHint')}</p>
                </div>
                <div className={styles.control}>
                  {llmUsageQuery.isError ? (
                    <ReadFailed onRetry={() => llmUsageQuery.refetch()} />
                  ) : (
                    <>
                      <span className={styles.readonly}>
                        {llmUsageQuery.data
                          ? t('settings.data.llmValue', {
                              tokens: llmUsageQuery.data.totals.total_tokens.toLocaleString(locale),
                              calls: llmUsageQuery.data.totals.calls,
                            })
                          : t('settings.data.loading')}
                      </span>
                      <span className={styles.progressText}>
                        {llmUsageQuery.data
                          ? llmUsageQuery.data.price_configured
                            ? formatUsageCost(
                                llmUsageQuery.data.totals,
                                llmUsageQuery.data.currency,
                              )
                            : t('settings.data.priceUnavailable')
                          : ''}
                      </span>
                    </>
                  )}
                </div>
              </div>

              <div className={styles.row}>
                <div>
                  <span className={styles.rowLabel}>{t('settings.data.backup')}</span>
                  <p className={styles.hint}>{t('settings.data.backupHint')}</p>
                </div>
                <div className={styles.control}>
                  {backupQuery.isError ? (
                    <ReadFailed onRetry={() => backupQuery.refetch()} />
                  ) : (
                    <>
                      <span className={styles.readonly}>
                        {backupQuery.data
                          ? backupQuery.data.last_success_at
                            ? t('settings.data.backupValue', {
                                time: new Date(backupQuery.data.last_success_at).toLocaleString(
                                  locale,
                                ),
                                count: backupQuery.data.snapshot_count,
                                size: formatBytes(backupQuery.data.total_size_bytes),
                              })
                            : t('settings.data.backupNone')
                          : t('settings.data.loading')}
                      </span>
                      <span className={styles.progressText}>
                        {backupQuery.data
                          ? t('settings.data.backupKeep', {
                              keep: backupQuery.data.retention_keep,
                            })
                          : ''}
                      </span>
                    </>
                  )}
                  <button
                    className="btn btn-secondary"
                    type="button"
                    onClick={handleBackupNow}
                    disabled={backingUp}
                  >
                    {backingUp ? t('settings.data.backupRunning') : t('settings.data.backupNow')}
                  </button>
                </div>
              </div>

              <div className={styles.row}>
                <div>
                  <span className={styles.rowLabel}>{t('settings.data.export')}</span>
                  <p className={styles.hint}>{t('settings.data.exportHint')}</p>
                </div>
                <div className={styles.control}>
                  <button
                    className="btn btn-primary"
                    type="button"
                    onClick={handleExport}
                    disabled={exporting}
                  >
                    {exporting ? t('settings.data.exporting') : t('settings.data.exportAction')}
                  </button>
                </div>
              </div>

              <div className={styles.row}>
                <div>
                  <span className={styles.rowLabel}>{t('settings.data.exportAll')}</span>
                  <p className={styles.hint}>{t('settings.data.exportAllHint')}</p>
                </div>
                <div className={styles.control}>
                  <button
                    className="btn btn-primary"
                    type="button"
                    onClick={handleExportAll}
                    disabled={exportingAll}
                  >
                    {exportingAll
                      ? t('settings.data.exportingAll')
                      : t('settings.data.exportAllAction')}
                  </button>
                </div>
              </div>

              <ReadonlyRow label={t('settings.data.version')} value={data.about.app_version} />
            </div>
          </section>
        </div>
      </div>

      <footer className={styles.footer}>
        <span>{t('settings.footer')}</span>
        <span>{t('settings.version', { version: data.about.app_version })}</span>
      </footer>
    </div>
  );
}

function ReadFailed({ onRetry }: { onRetry: () => void }) {
  const { t } = useTranslation();
  return (
    <span className={styles.readFailed} role="alert">
      {t('settings.readFailed')}
      <button className="btn btn-secondary" type="button" onClick={onRetry}>
        {t('settings.retry')}
      </button>
    </span>
  );
}

function SectionHeader({
  id,
  no,
  title,
  desc,
  saved,
  saving,
}: {
  id: string;
  no: string;
  title: string;
  desc: string;
  saved: boolean;
  saving: boolean;
}) {
  const { t } = useTranslation();
  return (
    <header className={styles.sectionHead}>
      <div>
        <div className={styles.sectionNo}>{no}</div>
        <h2 id={id} className={styles.sectionTitle}>
          {title}
        </h2>
        <p className={styles.sectionDesc}>{desc}</p>
      </div>
      <div
        className={`${styles.status} ${saved ? styles.statusSaved : ''}`}
        role="status"
        aria-live="polite"
      >
        {saving ? t('settings.saving') : saved ? t('settings.saved') : ''}
      </div>
    </header>
  );
}

function Toggle({
  label,
  checked,
  disabled,
  onChange,
}: {
  label: string;
  checked: boolean;
  disabled?: boolean;
  onChange: (checked: boolean) => void;
}) {
  return (
    <label className={styles.switch}>
      <input
        type="checkbox"
        checked={checked}
        disabled={disabled}
        aria-label={label}
        onChange={(event) => onChange(event.target.checked)}
      />
      <span className={styles.switchTrack}>
        <span className={styles.switchThumb} />
      </span>
    </label>
  );
}

/**
 * 一条清洗开关 = 标题 + "打开后会变成什么" + 开关 + 可折叠的「改前 / 改后」样本。
 *
 * ## 为什么把三条抽成一个组件（C4，2026-11-22）
 *
 * 三条的结构完全一致（原来是一段段复制的 `.row`），而这次改动要在每条后面
 * 各挂一个样本区；复制三份的话，下一处改文案就得记得改三处。
 *
 * ## 样本为什么在 `<details>` 里、为什么用 `<pre>`
 *
 * - `<details>/<summary>` 是**原生**可折叠控件：键盘 Tab 到得了、Enter/Space
 *   能开合，读屏念得出"可折叠"。项目里"高级：排期参数"已是同一套
 *   （`Settings.module.css` 的 `.advanced`），所以不新增样式、不引入 ARIA 模拟控件
 *   —— `a11y.spec.ts` 的 `findFakeAffordances` 对 `role="button"` 挂非原生元素
 *   是零容忍的。
 * - `<pre>` 保住逐字空白：`共 10  台机组` 里那**两个**空格就是整个样本的意义，
 *   放在普通 `<p>` 里会被 HTML 的空白折叠吃掉（折叠后与原句一模一样）。
 *   它借用 `.hint` 的**字号与颜色**（等宽字体来自 `<pre>` 自己的 UA 样式）：
 *   `Settings.module.css` 里没有"样本"这一类，而那个文件不在 C4 的独占清单内，
 *   所以不新增样式类。将来有人加 `.sample` 时把这里的 `className` 换掉即可。
 * - 默认收起：样本只是"核对用"，展开三组会把六组设置页撑成两屏。
 *
 * ## `children` 用来放"这一条现在是什么状态"之类的补充说明
 *
 * 激活中的公式开关要额外说明"默认是关的""存量笔记不会自动重跑"，
 * 那两句话不属于每条都有的结构，所以由调用方传进来。
 */
function CleanRuleRow({
  label,
  hint,
  before,
  after,
  checked,
  onChange,
  children,
}: {
  label: string;
  hint: string;
  before: string;
  after: string;
  checked: boolean;
  onChange: (checked: boolean) => void;
  children?: ReactNode;
}) {
  const { t } = useTranslation();
  return (
    <>
      <div className={styles.row}>
        <div>
          <span className={styles.rowLabel}>{label}</span>
          <p className={styles.hint}>{hint}</p>
          {children}
        </div>
        <div className={styles.control}>
          <Toggle label={label} checked={checked} onChange={onChange} />
        </div>
      </div>
      <details className={styles.advanced}>
        <summary>{t('settings.content.cleanSample')}</summary>
        <div className={styles.advancedBody}>
          <p className={styles.hint}>{t('settings.content.cleanSampleBefore')}</p>
          <pre className={styles.hint}>{before}</pre>
          <p className={styles.hint}>{t('settings.content.cleanSampleAfter')}</p>
          <pre className={styles.hint}>{after}</pre>
        </div>
      </details>
    </>
  );
}

function ReadonlyRow({ label, value }: { label: string; value: string }) {
  return (
    <div className={styles.row}>
      <div>
        <span className={styles.rowLabel}>{label}</span>
      </div>
      <div className={styles.control}>
        <span className={styles.readonly} title={value}>
          {value}
        </span>
      </div>
    </div>
  );
}
