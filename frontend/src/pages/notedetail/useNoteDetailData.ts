/**
 * @file 笔记详情页的数据层：加载、轮询、引用回跳、视频 blob
 * @description
 * 由 `pages/NoteDetail.tsx` 拆分而来（overhaul-plan 5.5）。取数在
 * 迁移 5.2 / C7（2026-11-20）改为 query（见 docs/query-and-state-plan.md
 * 的 B2/C7 批次）：
 *
 * - 笔记本体 + 关联卡片 + 题目标记：一条聚合 query（卡片与题目仍**顺序**取，
 *   判据与请求次数与拆分前一致）；
 * - 清洗/学习轮询：改用 `refetchInterval`（停条件不变：离开 cleaning/learning
 *   即停；网络错误继续尝试 —— interval 是挂钟式的，与改动前的 `setInterval`
 *   同一语义）。`polling-unmount-guard.test.ts` 由此**整体删除**（那个文件的
 *   头部写明：笔记本体搬进 query 后"卸载后 setState"由 query 负责，守卫文件
 *   应删除而不是继续维护）；
 * - diff 数据：条件启用的独立 query（`staleTime: Infinity` + `gcTime: 0`
 *   复刻改动前的 `!diffData` 判据：挂载期间取过一次就不再取，重挂载重新取）；
 * - 视频 blob：独立 query + **保留释放 effect**（blob URL 是资源，不是缓存，
 *   query 不会替你 revoke）。
 *
 * 对外返回形状**一个没动**：`NoteDetail.tsx` 与它的兄弟 hook 无需任何改动。
 * `setNote` / `setDiffData` / `setLoading` / `fetchNote` 都是兼容 shim，
 * 写进 query 缓存而不是本地状态。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import type { RefObject, SetStateAction } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  getCleaningDiff,
  getKnowledgeCards,
  getNote,
  getQuestions,
  getToken,
  type CleaningDiffResponse,
  type KnowledgeCard,
  type NoteDetail,
} from '../../api/client';
import { useToast } from '../../components/Toast';
import { highlightCitation } from '../../utils/citationJump';
import type { ViewMode } from './types';
import { translate } from '../../i18n/translate';

interface UseNoteDetailDataOptions {
  /** 路由参数里的笔记 ID */
  noteId: string | undefined;
  /** Markdown 正文容器（引用回跳高亮用） */
  markdownRef: RefObject<HTMLElement>;
  /** 引用回跳参数（`?cs=&ce=`） */
  jump: { charStart: number; charEnd: number; hasJump: boolean };
  /** 当前 URL 查询串（清理跳转参数用） */
  searchParams: URLSearchParams;
  /** 覆写 URL 查询串（清理跳转参数用） */
  setSearchParams: (next: URLSearchParams, options?: { replace?: boolean }) => void;
}

/** 笔记详情聚合查询的 key（迁移 5.2 / C7）：noteId 是 key 的一部分 */
function noteDetailKey(noteId: string | undefined) {
  return ['noteDetail', noteId] as const;
}

/** diff 查询的 key：`handleStatusChange` 清掉的就是它 */
function cleaningDiffKey(noteId: string | undefined) {
  return ['cleaningDiff', noteId] as const;
}

/** 聚合 query 缓存里存的三样 */
interface NoteDetailBundle {
  note: NoteDetail;
  relatedCards: KnowledgeCard[];
  hasQuizItems: boolean;
}

/**
 * 取笔记详情 +（按状态）关联卡片与题目标记
 *
 * 三个请求**顺序**取（先笔记、再卡片、再题目）—— 与拆分前逐字一致，
 * 不并发化（B1 的验收判据是"行为不变"，顺序也算）。
 */
async function loadNoteDetail(noteId: string): Promise<NoteDetailBundle> {
  const data = await getNote(noteId);
  // 获取关联知识卡片（已学习过的笔记取消审阅后状态为 cleaned，也需加载旧卡片）
  if (
    data.status === 'archived' ||
    data.status === 'learning' ||
    data.status === 'learning_failed' ||
    data.metadata_?.learned_at !== undefined
  ) {
    // 两个请求失败各自兜底（与拆分前一致：卡片/题目失败不拖垮笔记本体），
    // 但仍**顺序**取 —— 请求时序与拆分前逐字一致
    const relatedCards = await getKnowledgeCards(1, 999, noteId).then(
      (cardData) => cardData.items,
      () => [] as KnowledgeCard[],
    );
    // 检查是否有关联题目
    const hasQuizItems = await getQuestions(1, 1, noteId)
      .then((quizData) => quizData.total > 0)
      .catch(() => false);
    return { note: data, relatedCards, hasQuizItems };
  }
  return { note: data, relatedCards: [], hasQuizItems: false };
}

/**
 * 管理笔记详情的加载与状态轮询。
 *
 * 返回的 `mutatingRef` 供块操作（恢复/删除重复块）期间挂起轮询 ——
 * 否则 5s 轮询会用旧数据覆盖刚做完的块操作结果。
 */
export function useNoteDetailData({
  noteId,
  markdownRef,
  jump,
  searchParams,
  setSearchParams,
}: UseNoteDetailDataOptions) {
  const toast = useToast();
  const queryClient = useQueryClient();
  /** 当前视图模式 */
  const [viewMode, setViewMode] = useState<ViewMode>('original');
  const viewModeRef = useRef(viewMode);
  // latest-ref 模式：下面的自动切视图判据需要读取"当前"视图模式。
  // 推迟到 effect 会让判断读到旧值，故豁免 react-hooks/refs
  // （与 hooks/useAdhdReader.ts 中的既有用法一致）。
  // eslint-disable-next-line react-hooks/refs
  viewModeRef.current = viewMode;

  const { charStart: jumpCharStart, charEnd: jumpCharEnd, hasJump } = jump;

  /** 块操作（恢复/删除）进行中标记：置 true 时轮询跳过本轮，避免轮询旧数据覆盖块操作结果 */
  const mutatingRef = useRef<boolean>(false);

  /**
   * 「状态变化后的整体刷新」标志：外部 `setLoading(true)` 的兼容落点。
   * 见下方 `setLoading` 的说明。
   */
  const [manualRefresh, setManualRefresh] = useState(false);

  /**
   * 笔记详情聚合取数（迁移 5.2 / C7，2026-11-20）
   *
   * 改动前是 `fetchNote` + `loading/error/note/relatedCards/hasQuizItems`
   * 五个本地状态 + 挂载 effect + 两条轮询 effect。现在一条 query：
   *
   * - `queryFn` 里先看 `mutatingRef`：块操作进行中时**跳过本轮取数**、
   *   把缓存原样返回 —— 与改动前轮询里的 `if (mutatingRef.current) return`
   *   同一职责（interval 保持走动，操作结束后自然恢复轮询）；
   * - `refetchInterval` 是两条轮询（清洗中/学习中）的合并形态：
   *   **停止条件不变** —— 状态离开 cleaning/learning 就停（回调读到
   *   新状态后返回 false）；网络失败不中断（interval 是挂钟式的），
   *   与改动前 `catch { 继续 }` 一致。
   */
  const noteQuery = useQuery({
    queryKey: noteDetailKey(noteId),
    enabled: !!noteId,
    queryFn: async (): Promise<NoteDetailBundle> => {
      if (mutatingRef.current) {
        // 块操作进行中：跳过本轮取数，用缓存顶住（见上）
        const cached = queryClient.getQueryData<NoteDetailBundle>(noteDetailKey(noteId));
        if (cached) return cached;
      }
      return loadNoteDetail(noteId!);
    },
    refetchInterval: (query) => {
      const status = (query.state.data as NoteDetailBundle | undefined)?.note.status;
      // 轮询停止条件不变：清洗中/学习中每 5s 一轮，离开即停
      if (status === 'cleaning' || status === 'learning') return 5000;
      return false;
    },
  });

  // 每一项都给默认值：`data` 在首次加载完成前是 `undefined`
  const note = noteQuery.data?.note ?? null;
  const relatedCards = noteQuery.data?.relatedCards ?? [];
  const hasQuizItems = noteQuery.data?.hasQuizItems ?? false;

  /** 与改动前同一口径：首次取数中，或"外部要求整体刷新"时显示整页转圈 */
  const loading = noteQuery.isPending || manualRefresh;

  const error = noteQuery.error
    ? noteQuery.error instanceof Error
      ? noteQuery.error.message
      : translate('noteActions.loadFailed')
    : '';

  /**
   * 数据到位后自动切到清洗版（迁移 5.2 / C7 的桥）
   *
   * 覆盖改动前的**两条**路径：
   * 1. `fetchNote` 里"已清洗/已归档/理解失败 且有清洗内容 且当前在原始版"；
   * 2. 清洗轮询完成时的 `setViewMode('clean')` —— 清洗中 `canShowClean` /
   *    `canShowDiff` 都是 false（见 viewMode.ts），用户只可能在原始版上，
   *    所以"当前在原始版"这一判据对轮询路径同样成立。
   */
  useEffect(() => {
    const n = noteQuery.data?.note;
    if (!n) return;
    if (
      (n.status === 'cleaned' || n.status === 'archived' || n.status === 'learning_failed') &&
      n.clean_md_content &&
      viewModeRef.current === 'original'
    ) {
      setViewMode('clean');
    }
  }, [noteQuery.data]);

  /**
   * diff 数据（迁移 5.2 / C7）：切到 diff 视图时条件启用，启用判据与改动前
   * 逐字一致（改动前多一个 `!diffData`，由下面两个配置共同复刻）。
   *
   * - `staleTime: Infinity`：挂载期间取过一次就永远"新鲜" ⇒ 离开再回到
   *   diff 视图不会重取（旧实现靠 `!diffData` 挡）；
   * - `gcTime: 0`：卸载即丢缓存 ⇒ 重挂载重新取（旧实现的数据存在组件
   *   state 里，卸载本来就没有）。
   */
  const diffQuery = useQuery({
    queryKey: cleaningDiffKey(noteId),
    enabled:
      viewMode === 'diff' &&
      !!noteId &&
      (note?.status === 'cleaned' ||
        note?.status === 'archived' ||
        note?.status === 'learning_failed'),
    queryFn: () => getCleaningDiff(noteId!),
    staleTime: Infinity,
    gcTime: 0,
  });
  const diffData = diffQuery.data ?? null;
  /** 取数中标志用 `isFetching`：`enabled: false` 时它恒 false，与旧标志位同语义 */
  const diffLoading = diffQuery.isFetching;

  /**
   * 引用回跳（阶段 2.7）：强制切到 clean 视图
   *
   * chunk 偏移基于 clean 副本计算，显示的必须是同一份内容。
   * `clean_md_content` 尚未加载时**不要**强行切换 —— 否则会切到空内容，
   * 等它到位后本 effect 会重跑。
   */
  useEffect(() => {
    if (!hasJump) return;
    if (!note?.clean_md_content) return;
    if (viewModeRef.current !== 'clean') setViewMode('clean');
  }, [hasJump, note?.clean_md_content]);

  /**
   * 引用回跳：内容渲染完成后定位并高亮
   *
   * 依赖 `viewMode` 与内容：切换视图会重建 DOM，此时旧的高亮节点已不存在。
   * 跳转完成后把 `cs/ce` 从 URL 清掉 —— 否则用户手动切换视图时会被
   * 反复拉回同一段，像是页面"卡住了"。
   */
  useEffect(() => {
    if (!hasJump || viewMode !== 'clean' || !note?.clean_md_content) return;
    const timer = window.setTimeout(() => {
      const result = highlightCitation(
        markdownRef.current,
        note.clean_md_content || '',
        jumpCharStart,
        jumpCharEnd,
      );
      if (!result.highlighted) {
        // 明说失败，而不是让用户以为"引用就在开头"
        toast.warning(translate('noteActions.citationJumpFailed'));
      }
      // 清掉跳转参数，避免后续视图切换被反复拉回
      const next = new URLSearchParams(searchParams);
      next.delete('cs');
      next.delete('ce');
      next.delete('view');
      setSearchParams(next, { replace: true });
    }, 120);
    return () => window.clearTimeout(timer);
    // searchParams/setSearchParams 有意不入依赖：会在清理参数后触发无意义重跑
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hasJump, viewMode, note?.clean_md_content, jumpCharStart, jumpCharEnd]);

  /**
   * 视频类型笔记：通过 blob URL 加载视频（需携带 JWT 认证头）
   *
   * 迁移 5.2 / C7：取数进 query；但 **blob URL 的释放保留 effect** ——
   * query 只管"把 URL 拿回来"，revoke 是资源生命周期，缓存层不会替你做。
   * `gcTime: 0`：卸载即丢缓存，重新进页面时重新取（旧实现卸载即 revoke，
   * 缓存里的 URL 不能复用 —— 不丢就会挂上一个已失效的 URL）。
   */
  const videoSourceUrl = note?.source_type === 'video' ? note.video_url : undefined;
  const videoQuery = useQuery({
    queryKey: ['noteVideo', videoSourceUrl],
    enabled: !!videoSourceUrl,
    gcTime: 0,
    queryFn: async (): Promise<string> => {
      const token = getToken();
      if (!token) throw new Error('未登录');
      const response = await fetch(videoSourceUrl!, {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!response.ok) throw new Error('Failed to load video');
      const blob = await response.blob();
      return URL.createObjectURL(blob);
    },
  });
  const videoUrl = videoQuery.data ?? null;

  // blob URL 的释放：URL 变化时放掉旧的，卸载时放掉当前这份
  // （与改动前 effect cleanup 的 localUrl 释放同一职责）
  useEffect(() => {
    if (!videoUrl) return;
    return () => URL.revokeObjectURL(videoUrl);
  }, [videoUrl]);

  /** `refetch` 单独提出来进依赖：整个 `noteQuery` 对象每次渲染都是新的，直接进依赖会让 `fetchNote` 每帧换身份 */
  const refetchNoteDetail = noteQuery.refetch;

  /**
   * `fetchNote` 的兼容 shim（迁移 5.2 / C7）
   *
   * 页面各处（保存后、版本恢复后、状态变化后）用它重拉。`finally` 里
   * 复位 `manualRefresh` —— 与改动前 `fetchNote` 的
   * `finally { setLoading(false); }` 同一职责：`handleStatusChange` 先
   * `setLoading(true)` 再 `fetchNote()`，整页转圈到此为止。
   */
  const fetchNote = useCallback(async () => {
    if (!noteId) return;
    try {
      await refetchNoteDetail();
    } finally {
      setManualRefresh(false);
    }
  }, [noteId, refetchNoteDetail]);

  /** `setLoading` 的兼容 shim：外部唯一调用点是 `handleStatusChange` 的整体刷新 */
  const setLoading = useCallback((value: boolean) => setManualRefresh(value), []);

  /**
   * `setNote` 的兼容 shim：写进聚合缓存（调用方都是"结果确定 ⇒ 就地改写"，
   * 如 `onRetryConverted` 只改 status/error_message、角色更新只改 note_role）。
   */
  const setNote = useCallback(
    (next: SetStateAction<NoteDetail | null>) => {
      const key = noteDetailKey(noteId);
      const cached = queryClient.getQueryData<NoteDetailBundle>(key);
      if (!cached) return; // 缓存还没有数据 ⇒ 页面还在加载态，就地改写无从谈起
      const raw = typeof next === 'function' ? next(cached.note) : next;
      if (!raw) return;
      queryClient.setQueryData<NoteDetailBundle>(key, { ...cached, note: raw });
    },
    [queryClient, noteId],
  );

  /**
   * `setDiffData` 的兼容 shim：外部唯一调用点是 `handleStatusChange` 的
   * `setDiffData(null)`（清掉 diff 缓存）。
   *
   * ⚠️ 置 null 走 `removeQueries` 而不是写 `null` 进缓存：写 null 会留下一条
   * "成功且新鲜"的空数据，条件翻回 true 后 `staleTime: Infinity` 下**不会再取** ——
   * 旧实现是置 null 后立即按条件重拉。删掉缓存条目，下次进 diff 视图才是真重取。
   */
  const setDiffData = useCallback(
    (next: CleaningDiffResponse | null) => {
      if (next === null) {
        queryClient.removeQueries({ queryKey: cleaningDiffKey(noteId) });
        return;
      }
      queryClient.setQueryData(cleaningDiffKey(noteId), next);
    },
    [queryClient, noteId],
  );

  return {
    note,
    setNote,
    loading,
    setLoading,
    error,
    viewMode,
    setViewMode,
    diffData,
    setDiffData,
    diffLoading,
    relatedCards,
    hasQuizItems,
    videoUrl,
    /** 块操作进行中标记（CleanPanel 通过 onMutatingChange 写入，轮询读取） */
    mutatingRef,
    fetchNote,
  };
}
