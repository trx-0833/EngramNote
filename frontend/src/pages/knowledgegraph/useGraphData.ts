/**
 * @file 图谱页的数据层：图谱 / 建议 / 统计的加载与归一化
 * @description 自 `pages/KnowledgeGraph.tsx` 拆分（overhaul-plan 5.5）；取数在
 * 迁移 5.2 / C7（2026-11-20）改为一条聚合 `useQuery`，**对外形状一个没动**：
 *
 * - 三个接口仍用 `Promise.all` 并发（顺序、次数与失败语义不变）；
 * - 失败时 `Error.message` 原样作为 `error`（「重试」按钮据此重跑，现在是
 *   `refetch`）；
 * - 三处归一化（`normalizeGraphData` / `normalizeSuggestions` / `normalizeStats`）
 *   的位置与判据不变（`pages/contractDrift.ts`，AZ.7），由本 hook 接到全局 toast；
 * - `setGraphData` / `setSuggestions` / `setStats` 仍是**外部写回入口**：
 *   `useGraphMutations` 的 8 处"重新拉取"（确认/拒绝/批量/创建/删除/生成）
 *   拿到的结果确定 ⇒ 直接写缓存（`setQueryData`），不必再问服务器。
 *
 * 归一化的**判据**见 `pages/contractDrift.ts`：容忍度一字未变，只是形状漂移
 * 从此会被报出来（AZ.7），由本 hook 接到全局 toast。
 */
import { useCallback, useMemo } from 'react';
import type { SetStateAction } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  getGraphData,
  getSuggestions,
  getGraphStats,
  type GraphData,
  type SuggestedRelation,
  type GraphStats,
} from '../../api/client';
import { normalizeGraphData, normalizeStats, normalizeSuggestions } from './normalize';
import { useContractDriftNotice } from '../contractDrift';
import { translate } from '../../i18n/translate';

/**
 * 图谱页聚合查询的 key（迁移 5.2 / C7）
 *
 * 导出成常量：`setGraphData` 一族写回的就是这条缓存。
 */
export const GRAPH_PAGE_QUERY_KEY = ['graphPage'] as const;

/** 聚合查询缓存里存的三样（写操作的就地改写也写这个形状） */
interface GraphPageData {
  /** 图谱本体（**原始响应**：归一化由消费侧的 memo 负责，与改动前一致） */
  graphData: GraphData | null;
  suggestions: SuggestedRelation[];
  stats: GraphStats | null;
}

/** 图谱页数据层：图谱本体、建议列表、统计数据与加载/失败状态 */
export function useGraphData() {
  const queryClient = useQueryClient();

  // 契约漂移的提示出口：本页所有归一化（图谱/建议/统计，含写操作后的重拉）都从这里接到 toast。
  // 只在本 hook 里挂一次就够 —— 上报是全局的，不由订阅方决定。
  useContractDriftNotice();

  /**
   * 图谱 / 建议 / 统计：一条聚合 query（迁移 5.2 / C7）
   *
   * 改动前是 `fetchData()` + 四个本地状态。`Promise.all` 的并发形态与
   * 失败语义（任何一条 reject ⇒ 整条进 error）逐字保留。
   * 建议/统计在 queryFn 里就地归一化 —— 归一化判据不变（见文件头）。
   */
  const {
    data,
    isLoading: loading,
    error: queryError,
    refetch,
  } = useQuery({
    queryKey: GRAPH_PAGE_QUERY_KEY,
    queryFn: async () => {
      const [graphRaw, sugRaw, statsRaw] = await Promise.all([
        getGraphData(),
        getSuggestions(),
        getGraphStats(),
      ]);
      // 后端 /graph/suggestions 返回纯数组，直接归一；包装对象/缺失时归一成空列表
      return {
        graphData: graphRaw,
        suggestions: normalizeSuggestions(sugRaw),
        stats: normalizeStats(statsRaw),
      } satisfies GraphPageData;
    },
  });

  /** 归一化后的图谱数据：`nodes` / `edges` 保证是数组（见 normalizeGraphData） */
  const graphData = useMemo(() => normalizeGraphData(data?.graphData ?? null), [data?.graphData]);
  const suggestions = data?.suggestions ?? [];
  const stats = data?.stats ?? null;

  const error = queryError
    ? queryError instanceof Error
      ? queryError.message
      : translate('graphPage.loadFailed')
    : '';

  /** 失败后的「重试」（对应改动前的 `fetchData`）：重新拉取整条聚合 */
  const fetchData = useCallback(async () => {
    await refetch();
  }, [refetch]);

  /**
   * `setGraphData` 的兼容 shim（迁移 5.2 / C7）
   *
   * 外部形状与改动前**完全相同**（`Dispatch<SetStateAction<GraphData | null>>`）——
   * `useGraphMutations` 的 8 处"重新拉取"仍旧直接 `setGraphData(原始响应)`，
   * 归一化由上面的 memo 统一做，那边一个字都不用改。
   * 实现上写进 query 缓存：写操作后的重拉结果确定 ⇒ 不必再问服务器。
   */
  const setGraphData = useCallback(
    (next: SetStateAction<GraphData | null>) => {
      queryClient.setQueryData<GraphPageData>(GRAPH_PAGE_QUERY_KEY, (prev) => {
        // 缓存还没有数据（挂载前不可能有写操作）—— 忽略写入，保持 undefined
        if (!prev) return prev;
        const raw = typeof next === 'function' ? next(prev.graphData) : next;
        return { ...prev, graphData: raw };
      });
    },
    [queryClient],
  );

  /** 同上：`setSuggestions` 的兼容 shim（写操作按它过滤/重灌建议列表） */
  const setSuggestions = useCallback(
    (next: SetStateAction<SuggestedRelation[]>) => {
      queryClient.setQueryData<GraphPageData>(GRAPH_PAGE_QUERY_KEY, (prev) => {
        if (!prev) return prev;
        const raw = typeof next === 'function' ? next(prev.suggestions) : next;
        return { ...prev, suggestions: raw };
      });
    },
    [queryClient],
  );

  /** 同上：`setStats` 的兼容 shim（调用方已 `normalizeStats`，这里只写回） */
  const setStats = useCallback(
    (next: SetStateAction<GraphStats | null>) => {
      queryClient.setQueryData<GraphPageData>(GRAPH_PAGE_QUERY_KEY, (prev) => {
        if (!prev) return prev;
        const raw = typeof next === 'function' ? next(prev.stats) : next;
        return { ...prev, stats: raw };
      });
    },
    [queryClient],
  );

  return {
    /** 归一化后的图谱数据（渲染与画布都用它，不再直接用原始响应） */
    graphData,
    suggestions,
    stats,
    loading,
    error,
    fetchData,
    /** 关系确认/拒绝/创建/删除后写回原始响应（再由 memo 归一化） */
    setGraphData,
    setSuggestions,
    setStats,
  };
}
