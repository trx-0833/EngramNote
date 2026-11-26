import { useCallback, useRef } from 'react';

/**
 * 流式回答的节流累积器
 *
 * 背景（见 docs/overhaul-plan.md §2.8 F-10）：
 * 此前每个 `token` 事件都直接 `setState` 追加，并在 render 里对**全文**
 * 调一次 `renderMarkdown`（marked + DOMPurify + 遍历文本节点做 KaTeX）。
 * 于是第 k 个 token 要重新解析长度约 k 的全文，整体是 **O(n²)**：
 * 长回答（含公式/代码块）时页面明显卡顿、输入框失去响应。
 *
 * 本 hook 把 token 累积在 ref 里，按固定间隔（默认 80ms）批量提交一次 state，
 * 并在结束时强制 flush，保证不漏最后一段文本。
 * 渲染层配合 `useMemo` 后，Markdown 只在提交点重算一次。
 */
export function useThrottledStream(flushIntervalMs = 80) {
  const bufferRef = useRef('');
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  /**
   * 取出缓冲里**尚未提交**的文本并清空
   *
   * ★ 必须"取出并清空"（2026-11-14 实测事故）：原实现提交后不清空，
   * 于是第 k 次提交追加的是"从本轮开始到现在的全部文本"——
   * 答案变成 `A` + `AB` + `ABC` + … 的拼接，用户看到一大段连续重复，
   * 且随回答变长呈平方级膨胀（追问时答案更长，最明显）。
   *
   * 清空之后 `flush` 天然幂等：`done` 事件与"流自然结束"各调一次也不会重复提交。
   */
  const takePending = useCallback(() => {
    const pending = bufferRef.current;
    bufferRef.current = '';
    return pending;
  }, []);

  /** 追加文本，并按节流间隔提交 */
  const push = useCallback(
    (chunk: string, commit: (text: string) => void) => {
      bufferRef.current += chunk;
      if (timerRef.current !== null) return;
      timerRef.current = setTimeout(() => {
        timerRef.current = null;
        const pending = takePending();
        if (pending) commit(pending);
      }, flushIntervalMs);
    },
    [flushIntervalMs, takePending],
  );

  /** 立即提交剩余文本（流结束、出错、或组件卸载前调用）。幂等。 */
  const flush = useCallback(
    (commit: (text: string) => void) => {
      if (timerRef.current !== null) {
        clearTimeout(timerRef.current);
        timerRef.current = null;
      }
      const pending = takePending();
      if (pending) commit(pending);
    },
    [takePending],
  );

  /** 清空缓冲（开始新一轮回答时调用） */
  const reset = useCallback(() => {
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    bufferRef.current = '';
  }, []);

  return { push, flush, reset };
}
