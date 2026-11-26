/**
 * @file 复习待办徽章（体验微批 2026-11-21）
 * @description 显示当前到期题目数的红色小圆点——挂在侧边栏「答题复习」入口旁，
 * 让用户一眼看到「有 N 题在等你」，不用先点进去才知道。
 *
 * ## 为什么用 useEffect 而不是 useQuery
 *
 * Sidebar 的全部 17 条既有测试用裸 `render(<Sidebar />)` 渲染（没有
 * QueryClientProvider）——往这里塞 useQuery 会让它们全炸。useEffect +
 * setInterval 自包含、零 Provider 依赖，Sidebar 保持哑组件性质。
 *
 * 60 秒轮询的语义与 react-query 方案等价：题目到期是分钟级事件。
 */
import { useEffect, useState } from 'react';
import { useTranslation } from '../i18n';
import { getReviewStats } from '../api/review';

export default function ReviewBadge() {
  const { t } = useTranslation();
  const [dueCount, setDueCount] = useState<number | null>(null);

  useEffect(() => {
    let cancelled = false;
    const fetchDue = () =>
      getReviewStats()
        .then((stats) => {
          if (!cancelled) setDueCount(stats.due_count);
        })
        .catch(() => {
          /* 徽章不是关键路径——失败静默（下次轮询重试） */
        });
    fetchDue();
    const interval = setInterval(fetchDue, 60_000);
    return () => {
      cancelled = true;
      clearInterval(interval);
    };
  }, []);

  if (dueCount === null || dueCount <= 0) return null;

  return (
    <span
      aria-label={t('dashboard.dueToday', { count: dueCount })}
      style={{
        display: 'inline-flex',
        alignItems: 'center',
        justifyContent: 'center',
        minWidth: '20px',
        height: '20px',
        padding: '0 6px',
        borderRadius: 10,
        background: 'var(--color-error, #dc2626)',
        color: 'white',
        fontSize: '0.7rem',
        fontWeight: 600,
        marginLeft: 'auto',
        lineHeight: 1,
      }}
    >
      {dueCount > 99 ? '99+' : dueCount}
    </span>
  );
}
