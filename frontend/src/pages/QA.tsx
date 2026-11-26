/**
 * @file 智能问答页面
 * @description 基于 RAG 的智能问答，支持跨笔记检索和引用来源展示
 * 使用 SSE 流式响应实现实时答案展示，首字到达前显示"AI 正在思考..."
 *
 * ## 批次 E7：引用来源改成常驻右栏
 *
 * 借鉴表 §C3「问答」行引的是 Khoj 的 **Reference Panel**：引用来源做**常驻右栏**，
 * 不做事后展开的折叠角标。理由是这一页除了提问之外唯一的操作就是"顺着引用跳原文"，
 * 把入口藏在一次点击之后等于把它降级成彩蛋。
 *
 * 两处取舍值得记下来：
 *
 * 1. **右栏只跟最新一轮**。多轮对话里每一轮的引用属于那一轮，所以卡片内那份
 *    **原样保留** —— 右栏是"不用滚动就能看到当前引用"的增强，不是替代。
 *    窄屏没有右栏时，卡片内那份就是唯一的来源入口。
 * 2. **两处共用同一个 `SourceLinks`**。"带定位信息才能跳转"这条判据如果各写一遍，
 *    迟早有一边会忘记（那会让用户跳到笔记开头，以为引用就是开头那段）。
 *
 * ## 计划里还有一条本批**没做**
 *
 * 「输入框带检索范围（全部/当前笔记/当前项目）」—— **没有 API 支撑**：
 * `askQuestionStream(question, signal)` 只收这两个参数（`api/client.ts:471`），
 * 契约里也没有对应的范围字段（`schema.ts` 里的 `scope_notes` / `scope_folders`
 * 是**学习目标**的字段，与问答无关）。给后端加字段属于接口改动，
 * 按 AGENTS.md §4 不擅自做，留给用户决策。
 *
 * ## 2026-11-13 独立审计批次（本页承担的部分）
 *
 * 四条结论落在这一页上，共同病因都是**状态被丢掉了，界面只能猜**：
 *
 * | 编号 | 症状 | 这里怎么治 |
 * |---|---|---|
 * | M1 | 抽屉只拉 50 条、且不过滤 `surface` | 请求显式带 `surface: 'global'` + 后端上限 `page_size: 100` |
 * | M3 | 追问的会话已被删 → 一行红字永久卡住，再问还是 404 | 认 `QA_SESSION_NOT_FOUND`：清 `?s=`、清空轮次、`toast` 告知 |
 * | M4 | 失败/中止的轮次渲染成「AI 正在思考...」，永不结束 | `QARecord` 带上 `status` / `errorCode`，按三态渲染 |
 * | m1 | `meta.history_used` 的语义（已改成"实际带了几轮"） | **显示逻辑不变**：仍只在 `> 0` 时提示，只是数字更准 |
 *
 * 逐条的"为什么"写在对应代码旁边，这里只做索引 —— 抽屉的 M2/m4/m5/m6 在
 * `pages/qa/QAHistoryDrawer.tsx`，本文件只负责透传 `total`（见那里的文件头）。
 */
import { useEffect, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
// `useNavigate` 随引用来源那一行的改动一起去掉了：那一行现在是 `<Link to>`，
// 不再需要"用 JS 跳转"（见引用列表的注释）。
import { Link } from 'react-router-dom';
import { askQuestionStream, getQaSuggestions, type AnswerSource } from '../api/client';
import {
  getQaSession,
  getQaSessions,
  isSessionGoneError,
  isSurfaceMismatch,
  type QATurnItem,
} from '../api/qaHistory';
import { parseSSEStream } from '../utils/sse';
import { renderMarkdown } from '../utils/markdown';
import { renameQaSession } from '../api/qaHistory';
import { retrievalNotice } from '../utils/retrievalNotice';
// D3：引用判据的**唯一来源**（后端镜像 `app/services/citation_contract.py`）。
// 本页只负责渲染，判据本身不在这里定义 —— 见 `utils/citationContract.ts` 文件头。
import {
  CITATION_CONTRACT,
  citationAudit,
  citedSourceIndexes,
  numericCitationAudit,
} from '../utils/citationContract';
import { useThrottledStream } from '../hooks/useStreamAnswer';
import Icon from '../components/Icon';
// 页面标题（visual-refactor-plan 批次 C1）：字号本就 1.5rem，观感不变。
// 导航名「问答」与页内标题「智能问答」的不一致属于产品语义，本批只登记不改
import PageHeader from '../components/PageHeader';
// 本页私有样式（overhaul-plan 5.6 第三批）：`.qa-*` 从 `src/styles/learning.css` 拆出，
// 连同被哈希的 `@keyframes slideUp`（改名 `qaSlideUp`）—— 见 QA.module.css 文件头
import styles from './QA.module.css';
import { useTranslation } from '../i18n';
import { useUrlState } from '../hooks/useUrlState';
import { useToast } from '../components/Toast';
import { QA_LIMITS } from '../constants/qaHistory';
import QAHistoryDrawer from './qa/QAHistoryDrawer';
import QAHistorySidebar from './qa/QAHistorySidebar';

interface QARecord {
  /** 后端轮次 id（`qa_turns.id`）；本地刚发起、还没落库的那一轮没有 */
  id?: string;
  question: string;
  answer: string;
  sources: AnswerSource[];
  provider: string;
  retrievalStatus?: string;
  /**
   * 本轮回答**有没有检索依据**（后端 `meta.grounded`，2026-11-15 审计 round2）。
   * `false` = 一条片段都没检到，后端已禁止模型凭自有知识作答；前端据此标注，
   * 否则用户会把"模型自己的话"当成笔记里的内容。
   */
  grounded?: boolean;
  /**
   * 这一轮在后端的落库状态（`qa_turns.status`：`ok` / `failed` / `aborted`）。
   *
   * 审计 M4：载入历史时原来把它丢了，于是"失败"与"中止"的轮次和"首字还没到"
   * 长得**一模一样**（`answer` 都是空串），渲染只能落到兜底的「AI 正在思考...」。
   * 可这类轮次是**终态**，再也不会有 token 进来 —— 那行提示就永远停在那儿。
   * 带上它才可能把三态分开（见下面回答渲染的三段分支）。
   */
  status?: string;
  /** 失败原因码（`qa_turns.error_code`）；正常与中止的历史轮次为 `null` */
  errorCode?: string | null;
  /**
   * 本轮**检索到了片段**（后端 `meta.retrieved_any`，A2）。
   *
   * 与 `grounded` 同值；保留 `grounded` 是因为 SSE 里那个字段还在（deprecated）。
   * 历史轮次没有这个字段 —— 那时按 `sources.length` 与 `status` 推断，见渲染处。
   */
  retrievedAny?: boolean;
  /**
   * 本轮的答案**真的有依据**（后端 `sources` / `done` 事件里的 `answer_grounded`，A2）。
   *
   * 判据（纯规则）：正文至少一条 `[n]` 且所有 `[n] ∈ 1..N`。
   * 只在流末尾可知 ⇒ 首事件里没有它。历史轮次同样没有，由前端按
   * `utils/citationContract` 的同一契约现算（这正是"刷新不丢"的实现方式）。
   */
  answerGrounded?: boolean;
}

/**
 * 引用结构审计（A1）+ 数字核对（C1 降级版）+ 已引用编号（A3）
 *
 * ## 2026-11-22（D3）：判据搬到 `utils/citationContract.ts`，这里只做 re-export
 *
 * 移动的理由是**跨端契约**：同一套阈值/分句正则/越界判据原来只活在这个文件里，
 * 而后端提示词又是另一套写法 ⇒ 产品一边告警"引用不合格"、一边不要求引用
 * （`docs/ai-audit-2026-11.md` P1-12 / G5）。
 *
 * 保留 re-export 是为了不打断既有用例（`QA.citedSources.test.ts` /
 * `QA.numericCitation.test.ts` 都 `from './QA'` 导入）与将来的引用方；
 * **新代码请直接从 `utils/citationContract` 导入**。
 */
export { citationAudit, citedSourceIndexes, numericCitationAudit } from '../utils/citationContract';

/**
 * 引用来源列表（批次 E7 抽出，右栏与卡片内共用）
 *
 * 抽出来的唯一理由是**判据只能有一份**：`canJump` 那三条判断决定了
 * "这条引用能不能跳到原文那一段"，各写一遍的话迟早有一边会忘记，
 * 而忘记的后果是"跳到笔记开头"—— 用户会以为引用就是开头那段，比不给跳转更容易误导。
 */
function SourceLinks({ sources, answer = '' }: { sources: AnswerSource[]; answer?: string }) {
  const { t } = useTranslation();
  // A3：本次回答实际引用了哪几条（1 基）。空 answer（流式中/失败轮）→ 空集合，
  // 但那种情况下 sources 通常也为空，不会误标成"全部未引用"。
  const cited = answer ? citedSourceIndexes(answer, sources.length) : null;
  return (
    <>
      {sources.map((source, sIdx) => {
        // 阶段 2.7：带定位信息才能跳到原文那一段。
        // 缺 char_start/char_end 时**不提供跳转** —— 跳到笔记开头
        // 会让用户以为"引用就是开头那段"，比不给跳转更容易误导。
        const canJump =
          typeof source.char_start === 'number' &&
          typeof source.char_end === 'number' &&
          source.char_end > source.char_start;
        const params = new URLSearchParams();
        if (canJump) {
          // view=clean：chunk 偏移是基于 clean 副本算的，
          // 若页面显示 original 副本，偏移对不上，会高亮错位置
          params.set('view', 'clean');
          params.set('cs', String(source.char_start));
          params.set('ce', String(source.char_end));
        }
        const href = params.toString()
          ? `/notes/${source.note_id}?${params}`
          : `/notes/${source.note_id}`;
        // 引用编号与回答里的 [N] 对应（后端保证同一次遍历产出）
        //
        // ⚠️ 这里原来是 `div[onClick]`（没有 role/tabIndex）—— **键盘到不了**，
        // 而"点引用跳原文"是这一页除了提问之外唯一的操作。
        // 现在它是真 `<Link>`：可右键、可新标签页、可被读屏当"链接"列出、
        // Tab 一次即达（与 F-17 的卡片标题链接同形）。
        // 下划线**刻意保留**（全局默认）：它是正文块里的一行链接，
        // 属于 F-13 那一类（链接必须不只靠颜色与周围文字区分）。
        // `canJump=false` 时仍然给链接（只是没有定位参数）——
        // 原来它也是可点的，行为逐字不变。
        return (
          <Link
            key={source.chunk_id || sIdx}
            to={href}
            title={canJump ? t('qa.jumpToSource') : t('qa.noLocation')}
            style={{
              display: 'block',
              fontSize: '0.8rem',
              color: canJump ? 'var(--color-primary)' : 'var(--color-text-secondary)',
              marginBottom: '2px',
            }}
          >
            {/* 批次 B3：`\u{1F4C4}` 📄 换 `<Icon name="file" />` ——
                emoji 是彩色的，夹在 `[1] 笔记标题` 这样一行 0.8rem 的
                引用里比标题还抢眼。
                `verticalAlign: middle`：图标**内联**在原来那个 emoji 的位置，
                整行的 `display: block` 与后续 `heading_path` / 「{t('qa.noLocationShort')}」
                的拼接方式一字未改（改成 flex 会把这些文本节点拆成多个 flex 项，
                中间凭空多出 gap）。 */}
            [{sIdx + 1}] <Icon name="file" size={16} style={{ verticalAlign: 'middle' }} />{' '}
            {source.note_title}
            {/* A3：检索到了却没被引用 —— 这是最便宜的检索质量信号，
                也是"看起来有依据、其实没用到"的直观提示。 */}
            {cited && !cited.has(sIdx + 1) && (
              <span className={styles.qaNotCited}>{t('qa.sourceNotCited')}</span>
            )}
            {source.heading_path
              ? ` > ${source.heading_path}`
              : source.chapter_title
                ? ` > ${source.chapter_title}`
                : ''}
            {!canJump && <span style={{ fontSize: '0.7rem' }}>{t('qa.noLocationShort')}</span>}
          </Link>
        );
      })}
    </>
  );
}

/**
 * 失败 / 中止轮次的「重试」按钮（A 方案：同一问题再发一次）
 *
 * 为什么不是"原地替换那一轮"：那需要后端支持 `retry_of` 与轮次可见性（B 方案）。
 * 本次只做前端能保证正确的那一半 —— **重发**，历史里如实留下两条：
 * 用户看到"失败的一条 + 重试后成功的一条"，比"失败那条凭空消失"更接近真实发生的事。
 *
 * `disabled={streaming}`：重试期间禁用，避免两条流同时在飞
 * （`handleAsk` 内部也会 `stopActiveStream()`，但按钮先禁掉更直观）。
 */
/**
 * 中止（用户点停止 / 连接断开）之后这一轮的状态（round4 m4）。
 *
 * `id` 存在 = `done` 已经到过、库里这一轮是 `ok` —— 此时再改写成 `aborted` 会让
 * "库里成功、界面已中止"，而 A2 的按钮条件又会把「重新生成」藏掉。
 * 抽成纯函数是为了能直接测这条不变量（jsdom 里很难让流结束之后再 abort）。
 */
export function statusAfterAbort(record: { id?: string; status?: string }): QARecord['status'] {
  if (record.id) return record.status as QARecord['status'];
  return 'aborted';
}

/**
 * 中止之后如何更新列表（round5：把"是否用了 statusAfterAbort"也纳入可测范围）。
 *
 * 只做两件事：算出这一轮应有的状态；状态没变就不产生新数组（少一次渲染）。
 */
export function applyAbort<T extends { id?: string; status?: string }>(prev: T[]): T[] {
  if (prev.length === 0) return prev;
  const head = prev[0];
  const nextStatus = statusAfterAbort(head);
  if (nextStatus === head.status) return prev;
  const updated = [...prev];
  updated[0] = { ...head, status: nextStatus };
  return updated;
}

function RetryButton({
  question,
  disabled,
  onRetry,
}: {
  question: string;
  disabled: boolean;
  onRetry: () => void;
}) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      className="btn btn-secondary"
      onClick={onRetry}
      disabled={disabled}
      // 读屏要能分清"重试哪一句"：列表里可能有多条失败轮次
      aria-label={`${t('qa.retry')}：${question}`}
    >
      {t('qa.retry')}
    </button>
  );
}

export default function QA() {
  const { t } = useTranslation();
  const toast = useToast();
  const queryClient = useQueryClient();
  const [question, setQuestion] = useState('');
  // A6：是否允许模型用自身通用知识回答（默认关 —— 产品承诺是"基于你的资料"）
  const [allowGeneral, setAllowGeneral] = useState(false);
  const [loading, setLoading] = useState(false);
  const [streaming, setStreaming] = useState(false);
  const [error, setError] = useState('');
  const [history, setHistory] = useState<QARecord[]>([]);

  // ── A7：空态建议问题（先取生成的，拿不到回退静态三条）──────────────────
  // `enabled` 只在空态才请求：已经有对话时这个数据没人看，白花一次 LLM 调用。
  const { data: generatedSuggestions } = useQuery({
    queryKey: ['qa', 'suggestions'],
    queryFn: () => getQaSuggestions(),
    enabled: history.length === 0,
    staleTime: 5 * 60 * 1000,
    retry: false,
  });
  const suggestions =
    generatedSuggestions && generatedSuggestions.length > 0
      ? generatedSuggestions
      : [t('qa.suggestion1'), t('qa.suggestion2'), t('qa.suggestion3')];
  /** 本轮实际参考了几轮上文（来自 SSE `meta.history_used`；0 时不显示提示） */
  const [historyUsed, setHistoryUsed] = useState(0);
  /** 历史抽屉 */
  const [drawerOpen, setDrawerOpen] = useState(false);
  /**
   * 当前会话 id —— **存在 URL 上**（`?s=`）：
   * 刷新/分享/返回本页都回到同一个会话；"新建对话"就是把它清空。
   * 与笔记/卡片/题库三处的做法一致（见 hooks/useUrlState）。
   */
  const [sessionId, setSessionId] = useUrlState('s', '');

  /**
   * 历史会话列表
   *
   * `staleTime` 用 0：历史列表的变化来自"刚问完一轮"或"删除"，
   * 都不是高频轮询能解决的，靠 `invalidateQueries` 显式失效更准确。
   *
   * 两个参数都不是随手写的（审计 M1）：
   * - `page_size: 100` 是后端允许的上限（更大的值会被截断到 100，写 100 才是
   *   "一次拿满"）。原来写 50，第 51 条以后的会话在抽屉里**凭空消失**，
   *   而抽屉又没有任何"还有更多"的提示 —— 用户只会以为历史被吞了；
   * - `surface: 'global'` 必须显式传。不传后端不做过滤，笔记浮层
   *   （`NoteAskPanel`，`surface: 'note'`）里问的会话会混进这里的列表，
   *   点开是一条上下文对不上、正文里没有笔记引用的对话。
   */
  /**
   * 侧栏搜索词（阶段 1 接上的已有后端能力 `keyword`）
   *
   * 防抖 300ms：每敲一个字就发一次请求既浪费也会让列表闪。
   * 这里用"延迟提交进 queryKey"而不是 `useDeferredValue` —— 后者只降优先级，
   * 仍然会为每个中间值发请求。
   */
  const [keyword, setKeyword] = useState('');
  /** `has_more`（阶段 2）：详情接口直接给，前端不靠 `len==limit` 猜 */
  const [hasMoreTurns, setHasMoreTurns] = useState(false);
  /**
   * 强制重载计数：`setSessionId(同一个 id)` 不会触发 effect，而用户点同一会话
   * 想「再进一次」（尤其上一次加载失败过）是合理操作。改这个 key 才能真的重跑。
   */
  const [reloadToken, setReloadToken] = useState(0);
  const [loadingEarlier, setLoadingEarlier] = useState(false);
  const [debouncedKeyword, setDebouncedKeyword] = useState('');
  useEffect(() => {
    const timer = setTimeout(() => setDebouncedKeyword(keyword.trim()), 300);
    return () => clearTimeout(timer);
  }, [keyword]);

  /** 侧栏折叠状态：跨会话记住（用户既然收起了，下次进来还是收起的） */
  const [sidebarCollapsed, setSidebarCollapsed] = useState(
    () => localStorage.getItem('qa.sidebar.collapsed') === '1',
  );
  function toggleSidebar() {
    setSidebarCollapsed((prev) => {
      const next = !prev;
      localStorage.setItem('qa.sidebar.collapsed', next ? '1' : '0');
      return next;
    });
  }
  /**
   * 三句提示里的数字：**运行时从接口拿，回退到常量**（2026-11-14 审计 minor）
   *
   * `limits` 由 `GET /api/qa/sessions` 一并下发（`{ context_turns, retention_days }`，
   * 见 `api/qaHistory.ts` 里 `QASessionList` 的注释）。此前这里只读
   * `QA_LIMITS` 那份镜像常量：后端调了 `qa_context_max_turns` 之后，界面会继续
   * 说"最近 6 轮"，而实际带的是别的数字 —— 一句"看起来像事实的旧信息"。
   *
   * `limits` 缺省（老后端 / 桩 / 缓存旧响应）时仍回退常量，文案不会因此消失；
   * 仍在常量里的只剩 `backupWeeks` —— 后端不下发它。
   */
  // 后端随列表下发生效值（第二轮审计 MINOR-9）；老后端没有该字段时回退常量

  const sessionsQuery = useQuery({
    // `keyword` 进 key（否则改词不重新取数）
    queryKey: ['qa', 'sessions', debouncedKeyword],
    queryFn: ({ signal }) =>
      getQaSessions(
        { page_size: 100, surface: 'global', keyword: debouncedKeyword || undefined },
        { signal },
      ),
  });
  // 后端随列表下发生效值（第二轮审计 MINOR-9）；老后端没有该字段时回退常量
  const limits = sessionsQuery.data?.limits;
  const sessions = sessionsQuery.data?.items ?? [];

  // 持有当前流式请求的 AbortController 与 reader，用于新问题中止旧流、停止生成与卸载清理
  const abortRef = useRef<AbortController | null>(null);
  const readerRef = useRef<ReadableStreamDefaultReader<Uint8Array> | null>(null);

  // 流式 token 的节流累积器：把每个 token 的 setState 合并为按间隔批量刷新，
  // 避免长回答时"每个 token 全量重算 Markdown"造成的 O(n²) 卡顿（§2.8 F-10）
  const { push: pushDelta, flush: flushDelta, reset: resetDelta } = useThrottledStream();

  // 组件卸载时中止进行中的流式请求并取消读取
  useEffect(() => {
    return () => {
      abortRef.current?.abort();
      const reader = readerRef.current;
      readerRef.current = null;
      abortRef.current = null;
      if (reader) {
        void reader.cancel().catch(() => {});
      }
    };
  }, []);

  /**
   * 载入 `?s=` 指向的会话（刷新 / 分享 / 从历史抽屉点开）
   *
   * 三条与"后端可能已删"有关的处理：
   * 1. 会话已消失 → 清掉 `?s=`、提示"已开始新对话"，而不是让页面空着；
   * 2. 载入的轮次按**倒序**塞进 `history`（页面约定 `history[0]` 是最新一轮，
   *    见 `handleAsk` 里的 `[tempRecord, ...prev]`）；
   * 3. 载入期间不覆盖用户正在进行的流式回答（`streaming` 时跳过）。
   *
   * ⚠️ 两个"防死循环"的细节（2026-11-13 实测踩过：测试挂死 10 分钟不走）：
   * - `loadedSessionRef` 记住**已经载入过的会话**：`setHistory` 会触发重渲染，
   *   而重渲染若再次进入本 effect，就会"取详情 → setState → 再取详情"无限循环；
   * - `toast` / `t` 全部走 ref：`useToast()` 在没有 Provider 时每次渲染都返回
   *   **新对象**（测试环境正是如此），把它们放进依赖等于依赖"每次渲染"。
   */
  const loadedSessionRef = useRef<string | null>(null);
  /**
   * **已确认被删掉**的会话 id（404 `QA_SESSION_NOT_FOUND`）。
   *
   * 审计 M3 的收尾：光把 `?s=` 清掉不够。本 effect 的依赖里有 `setSessionId`，
   * 而它来自 `useUrlState`，**身份不保证稳定** —— 依赖一变，effect 就会再跑一遍；
   * 那时 `loadedSessionRef` 也刚被清空，"已载入"标记一点也挡不住，
   * 于是"刚判定删除、URL 上的 `?s=` 还没清掉"那一帧会再发一次详情请求，
   * 把旧轮次拉回一个已经清空的页面（实测踩过：页面自己长回历史记录）。
   * 所以判定删除后先把 id 记进这里，载入 effect 见到它就再不重试。
   */
  const goneSessionsRef = useRef<Set<string>>(new Set());
  const toastRef = useRef(toast);
  const tRef = useRef(t);
  useEffect(() => {
    toastRef.current = toast;
    tRef.current = t;
  });

  useEffect(() => {
    if (!sessionId || streaming) return;
    // 已经判定"这条会话被删了"的 id 不再重试（审计 M3）：本 effect 的依赖含
    // `setSessionId`（`useUrlState` 的身份不保证稳定），可能重复运行；只靠下面
    // 那个"已载入"标记挡不住"刚判定删除、URL 还没清掉"那一帧把旧轮次拉回来。
    if (goneSessionsRef.current.has(sessionId)) return;
    if (loadedSessionRef.current === sessionId) return;
    // reloadToken 进来是为了让「再点同一会话」能重跑（见它的声明处）
    // 先记账再发请求：请求失败时也不该在下一次渲染里重试成一个死循环
    loadedSessionRef.current = sessionId;
    let cancelled = false;
    (async () => {
      try {
        const detail = await getQaSession(sessionId);
        if (cancelled) return;
        const records: QARecord[] = (detail.turns ?? [])
          .map((turn: QATurnItem) => ({
            // id 必须带上（2026-11-15）：「重新生成」要拿它当 retry_of。
            // 漏了它时按钮会**静默降级**成普通提问（多一条而不是替换一条），
            // 用户只会觉得重新生成没生效。这条与 handleLoadEarlier 的映射必须一致。
            id: turn.id,
            question: turn.question,
            answer: turn.answer ?? '',
            sources: (turn.sources ?? []) as AnswerSource[],
            provider: turn.provider ?? '',
            retrievalStatus: turn.retrieval_status ?? '',
            // 审计 M4：`status` / `error_code` 必须一路带到渲染层，
            // 否则失败与中止的轮次只能落到兜底的「AI 正在思考...」
            status: turn.status,
            errorCode: turn.error_code ?? null,
          }))
          .reverse();
        setHistory(records);
        setHistoryUsed(0);
      } catch (err) {
        if (cancelled) return;
        if (isSessionGoneError(err)) {
          // 先把 id 记进"已删除"集合，再清状态：否则下面几个 setState 触发的
          // 重渲染会让 effect 在 URL 还没清掉的那一帧重新拉一次详情（见 ref 的说明）
          goneSessionsRef.current.add(sessionId);
          // 与另外两处（新建对话、追问 404）统一用空串：`''` = "当前没有已载入的会话"。
          // 混用 `null` 与 `''` 时，"清空"路径漏掉一种写法就会出现"看起来清了、
          // 其实还在比对上一条 id"的假状态 —— 这类错在浏览器里只表现为"偶尔不刷新"。
          loadedSessionRef.current = '';
          setSessionId('');
          setHistory([]);
          // 第三轮审计 m1：两个码都清 `?s=`，但文案不同 ——
          // 把「属于另一个入口」说成「已被删除」会让人去找备份。
          toastRef.current.info(
            tRef.current(isSurfaceMismatch(err) ? 'qa.sessionSurfaceMismatch' : 'qa.sessionGone'),
          );
          return;
        }
        // ★ 失败必须复位（2026-11-14 用户上报「刷新后点历史进不去」）：
        // 上面是**先记账再发请求**（防自旋），但请求失败后标记仍留着，
        // 于是这个会话之后每次点击都被 `loadedSessionRef.current === sessionId`
        // 直接挡掉 —— 点了没反应、也没有任何提示。
        loadedSessionRef.current = '';
        setError(err instanceof Error ? err.message : tRef.current('qa.historyLoadFailed'));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [sessionId, streaming, setSessionId, reloadToken]);

  /** 「新建对话」：清空 URL 上的会话与当前轮次（下一问自动开新会话） */
  function handleNewChat() {
    stopActiveStream();
    // 与载入 effect 的判据统一成字符串：`''`（没有会话）而不是 `null`
    // （审计 M3 的余波 —— 载入 effect 依赖不保证稳定，`null` 与 `''` 各写一半时
    // 任何一个"清空"路径都可能漏掉一种写法，导致标记看似清空其实还在比对）
    loadedSessionRef.current = '';
    setSessionId('');
    setHistory([]);
    setHistoryUsed(0);
    setError('');
  }

  /** 从抽屉打开一条历史会话：换会话前先停掉正在生成的流 */
  function handleOpenSession(nextSessionId: string) {
    stopActiveStream();
    setDrawerOpen(false);
    setError('');
    // ★ 三个"清"缺一不可（2026-11-14 用户上报「刷新后点历史进不去」）：
    // 1. `loadedSessionRef` 清空 —— 否则再点**同一个**会话时，载入 effect 会以
    //    "已载入"为由直接 return，页面停在空屏或旧内容且没有任何提示；
    // 2. `history` 清空 —— 否则详情还没回来时屏幕上留着上一个会话的问答；
    // 3. `reloadToken` 自增 —— `setSessionId(同一个 id)` 不会触发 effect，
    //    没有这步"再进一次"永远无效。
    setHistory([]);
    setHistoryUsed(0);
    setHasMoreTurns(false);
    loadedSessionRef.current = '';
    setReloadToken((n) => n + 1);
    setSessionId(nextSessionId);
  }

  /** 中止当前流式请求（新问题发起前 / 点击停止生成时调用） */
  function stopActiveStream() {
    abortRef.current?.abort();
    const reader = readerRef.current;
    readerRef.current = null;
    abortRef.current = null;
    if (reader) {
      void reader.cancel().catch(() => {});
    }
    // ★ 2026-11-14：收尾状态必须在这里做。
    // `handleAsk` 的 `finally` 只在 `abortRef.current === controller` 时复位
    // `loading` / `streaming`（竞态守卫，见那里），而本函数刚刚把 ref 置空 ——
    // 只靠那支判断，用户点了「停止生成」之后页面会**永远停在 streaming**：
    // 停止按钮不消失、输入框一直禁用、`?s=` 的载入 effect 也一直被跳过。
    // `handleAsk` 自己也会调本函数，但它在同一个同步段里紧接着
    // `setLoading(true)` / `setStreaming(true)`，React 批量提交后最终值仍是 `true`。
    setLoading(false);
    setStreaming(false);
  }

  function handleStop() {
    stopActiveStream();
  }

  /**
   * 发起一次提问
   *
   * @param override 覆盖输入框里的问题（「重试」用它把**原来那句话**再问一遍）
   * @param keepDraft 不清空输入框（重试时用户可能已经打了下一句草稿；
   *                  正常提问仍然清空 —— 问题已经进气泡了，输入框该空出来）
   *
   * ## 为什么「重试」不改接口（A 方案）
   *
   * 就是"同一个问题再发一次"，服务端按**新的一轮**处理：多轮上下文照常带，
   * 历史里会留下两条（旧的那条仍是 failed/aborted）。真·重新生成需要 `retry_of`
   * 与服务端的轮次可见性（B 方案），本次不做。
   */
  /**
   * 发问。`retryOf` 非空表示**真·重新生成**（2026-11-15）：
   * 服务端会把那一轮标成 `superseded`（详情默认不返回，等于隐藏旧版），
   * 成功后本地也要把它从列表里摘掉，否则屏幕上会出现两条一模一样的问答。
   */
  async function handleAsk(override?: string, keepDraft = false, retryOf?: string) {
    const rawQuestion = (override ?? question).trim();
    if (!rawQuestion) return;
    // 新问题发起前中止上一个未完成的流，避免旧 token 污染新答案
    stopActiveStream();
    // 清空上一轮可能残留的节流缓冲
    resetDelta();

    const controller = new AbortController();
    abortRef.current = controller;
    setLoading(true);
    setStreaming(true);
    setError('');
    const currentQuestion = rawQuestion;

    // 创建一个临时记录，答案会逐步填充
    const tempRecord: QARecord = {
      question: currentQuestion,
      answer: '',
      sources: [],
      provider: '',
    };
    setHistory((prev) => [tempRecord, ...prev]);
    if (!keepDraft) setQuestion('');

    // 标记是否已收到首个 token，用于切换"思考中"与"流式渲染"状态
    let firstTokenReceived = false;
    let reader: ReadableStreamDefaultReader<Uint8Array> | null = null;

    try {
      const stream = await askQuestionStream(
        currentQuestion,
        controller.signal,
        sessionId || undefined,
        retryOf,
        allowGeneral,
      );
      // askQuestionStream 返回 ReadableStream，直接获取读取器
      const r = stream.getReader();
      if (!r) {
        throw new Error('无法读取流式响应');
      }
      reader = r;
      readerRef.current = reader;

      // 用共享的规范 SSE 解析器替换原先内联的手写解析：
      // 手写版只保留最后一行 data:、不识别 \r\n、且 JSON.parse 无保护
      // （一个截断分片就会终结整段回答）。见 utils/sse.ts 的说明。
      //
      // ⚠️ 传的是**上面取好的读取器**，不是 `stream` 本身：
      // 读取器是独占的，把已经 `getReader()` 过的流再交给解析器会被第二次
      // `getReader()` 拒绝（`... only accept readable streams that are not yet
      // locked to a reader`）—— 这里此前传的就是 `stream`，于是**每一次提问都
      // 直接失败**（2026 覆盖轮把 `qa` 接进审计场景时第一次真的问了一次才暴露，
      // 见 docs/a11y-audit.md §10）。传读取器同时也保住了 `stopActiveStream`
      // 手里的 `readerRef`。
      await parseSSEStream(
        reader,
        {
          onEvent: (eventType, data) => {
            const payload = (data ?? {}) as Record<string, unknown>;

            if (eventType === 'meta') {
              // 会话 id（首问时由服务端新建并回传）与「本轮参考了几轮上文」
              const nextSessionId = String(payload.session_id || '');
              if (nextSessionId && nextSessionId !== sessionId) {
                setSessionId(nextSessionId);
                // ★ 2026-11-14 审计 minor：**首问之后不要再用详情覆盖本地轮次**。
                // `setSessionId` 会唤醒上面那个载入 effect，而它拿到的是
                // `GET /qa/sessions/{id}` 的详情 —— 里面只有**已经落库**的轮次。
                // 首问这一轮此刻可能还没写完、甚至落库失败，于是 effect 里那句
                // `setHistory(records)` 会把用户刚读完的答案从屏幕上**整体覆盖掉**
                // （同时 `setHistoryUsed(0)` 把"本轮参考了 N 轮"也抹掉）。
                // 这份本地轮次就是最新的：先把它记成"已载入"，effect 见到这个
                // 标记就直接返回，不再拉一次详情。
                loadedSessionRef.current = nextSessionId;
              }
              // 审计 m1：后端已把 `history_used` 改成「**实际**带了几轮」
              // （此前报的是请求的轮数，追问一次之后数字会虚高）。前端显示逻辑
              // 照旧 —— 只在 `> 0` 时提示，改的只是数字本身的含义，不是这里。
              // 同时它只由这一个事件决定：上面刚把 id 记成"已载入"，载入 effect
              // 不会再跑，也就不会用 `setHistoryUsed(0)` 把它重置掉。
              setHistoryUsed(Number(payload.history_used || 0));
              // 首事件：记录检索降级状态，供渲染降级提示
              setHistory((prev) => {
                if (prev.length === 0) return prev;
                const updated = [...prev];
                updated[0] = {
                  ...updated[0],
                  retrievalStatus: String(payload.retrieval_status || ''),
                  // A2：`retrieved_any` 是"检索到了东西"（旧字段 `grounded` 同值，deprecated）。
                  // 两个都认，是为了让"新后端 + 旧缓存"与"旧后端 + 新前端"都不误报。
                  retrievedAny:
                    typeof payload.retrieved_any === 'boolean'
                      ? payload.retrieved_any
                      : typeof payload.grounded === 'boolean'
                        ? payload.grounded
                        : undefined,
                  // `grounded === false` 才标注；字段缺失时保持 undefined（不误报）
                  grounded: typeof payload.grounded === 'boolean' ? payload.grounded : undefined,
                };
                return updated;
              });
              return;
            }

            if (eventType === 'token') {
              // 首个 token 到达时，切换出"思考中"状态
              if (!firstTokenReceived) {
                firstTokenReceived = true;
                setLoading(false);
              }
              // 节流提交：把 token 累积到缓冲区，按间隔批量刷新。
              // 原先每个 token 一次 setState + 一次全文 Markdown 重算，
              // 长回答时是 O(n²)（见 §2.8 F-10）。
              pushDelta(String(payload.content || ''), (delta) => {
                setHistory((prev) => {
                  if (prev.length === 0) return prev;
                  const updated = [...prev];
                  updated[0] = { ...updated[0], answer: updated[0].answer + delta };
                  return updated;
                });
              });
              return;
            }

            if (eventType === 'sources') {
              setHistory((prev) => {
                if (prev.length === 0) return prev;
                const updated = [...prev];
                updated[0] = {
                  ...updated[0],
                  sources: (payload.sources as AnswerSource[]) || [],
                  provider: String(payload.provider || ''),
                  // A2：`answer_grounded` 只能在**这里**拿到（token 都到齐了）。
                  // 有值就用后端判据（与前端 `citationAudit` 同契约），
                  // 缺失时保持 undefined，渲染处再按契约现算。
                  answerGrounded:
                    typeof payload.answer_grounded === 'boolean'
                      ? payload.answer_grounded
                      : updated[0].answerGrounded,
                };
                return updated;
              });
              return;
            }

            if (eventType === 'done') {
              // A1：本轮 turn_id 回填到最新那条记录上（页内新轮原本没有 id）
              if (typeof payload.turn_id === 'string' && payload.turn_id) {
                const newId = payload.turn_id;
                setHistory((prev) =>
                  prev.length === 0 ? prev : [{ ...prev[0], id: newId }, ...prev.slice(1)],
                );
              }
              // A2：`done` 也带 `answer_grounded`（与 `sources` 同值）。
              // 客户端若只处理终态事件，这里是它唯一能拿到结论的地方。
              if (typeof payload.answer_grounded === 'boolean') {
                setHistory((prev) =>
                  prev.length === 0
                    ? prev
                    : [
                        { ...prev[0], answerGrounded: payload.answer_grounded as boolean },
                        ...prev.slice(1),
                      ],
                );
              }
              flushDelta((delta) => {
                setHistory((prev) => {
                  if (prev.length === 0) return prev;
                  const updated = [...prev];
                  updated[0] = { ...updated[0], answer: updated[0].answer + delta };
                  return updated;
                });
              });
              return;
            }

            if (eventType === 'error') {
              throw new Error(String(payload.message || '流式响应错误'));
            }
          },
          onParseError: (raw, err) => {
            // 坏事件跳过而非中断整段回答
            console.warn('[QA] 无法解析的 SSE 事件已跳过:', raw.slice(0, 120), err);
          },
        },
        controller.signal,
      );
      // 部分实现不发 done 事件，流自然结束也要提交剩余文本
      flushDelta((delta) => {
        setHistory((prev) => {
          if (prev.length === 0) return prev;
          const updated = [...prev];
          updated[0] = { ...updated[0], answer: updated[0].answer + delta };
          return updated;
        });
      });

      // 真·重新生成成功（2026-11-15）：服务端已把旧轮标成 `superseded`（详情不再返回），
      // 本地也要摘掉 —— 否则屏幕上会同时出现新旧两条一模一样的问答。
      if (retryOf) {
        setHistory((prev) => prev.filter((r) => r.id !== retryOf));
      }
    } catch (err) {
      if (controller.signal.aborted) {
        // 用户主动停止：保留已生成文本。A 方案下**即使首字未到也留一条 aborted** ——
        // 后端同样落库了 status='aborted'，而且用户需要一个「重试」入口。
        //
        // m4（round3）：但如果 `done` 已经到过（`id` 已回填），库里其实是 `ok` ——
        // 此时改写成 aborted 会让"库里成功、界面已中止"，而 A2 的按钮条件又会把
        // 「重新生成」藏掉。这种情况保持原状态不动。
        setHistory(applyAbort);
      } else if (isSessionGoneError(err)) {
        // 审计 M3：追问的会话在别处被删了（另一个标签页、或抽屉里的「清空全部」），
        // 后端回 404 `QA_SESSION_NOT_FOUND`。原来这一支落到下面的 `setError`：
        // 页面上留一行红字，而 `?s=` 仍指着一条不存在的会话 —— 再问一次还是 404，
        // 除了手动点「新建对话」没有出路。按"会话已消失"处理：
        // 1. 记进 `goneSessionsRef`，挡住载入 effect 把旧轮次拉回来（见那里的注释）；
        // 2. 清掉 `?s=` 和当前轮次，下一问自动开新会话；
        // 3. 用一个 `toast` 说明发生了什么 —— 内容凭空消失必须给解释。
        // 注意这里**不清空** `error`：`handleAsk` 开头已经清过一次，
        // 而这一支压根没往 `error` 里写过东西。
        goneSessionsRef.current.add(sessionId);
        loadedSessionRef.current = '';
        setSessionId('');
        setHistory([]);
        setHistoryUsed(0);
        // ★ 2026-11-14 审计 major：**用户已经打过的字不能被静默丢弃**。
        // `handleAsk` 开头就 `setQuestion('')` —— 那是为了"问题已经在气泡里了，
        // 输入框该空出来"；可这一支把 `history` 整个清空了，气泡跟着没了。
        // 不复原输入，用户的这句话在屏幕上就**一处都不剩**：他既看不到自己问了什么，
        // 也看不到回答，只剩下输入框空空如也 —— 只能重敲一遍。
        setQuestion(currentQuestion);
        toastRef.current.info(
          tRef.current(isSurfaceMismatch(err) ? 'qa.sessionSurfaceMismatch' : 'qa.sessionGone'),
        );
      } else {
        // 与本函数里其它文案统一走 `tRef`：`t` 来自 `useTranslation()`，
        // 身份不保证稳定（见载入 effect 的注释），而这里已经处在异步分支里。
        setError(err instanceof Error ? err.message : tRef.current('qa.failed'));
        // ★ A 方案：失败**也留成一条轮次**（`status='failed'`），而不是把空气泡删掉。
        // 两个理由：
        // 1. 后端本来就落库了 `status='failed'`，刷新后再载入历史会看到这一条 ——
        //    若此刻把它删掉，"刚失败"与"刷新后"就长得不一样；
        // 2. 「重试」按钮挂在失败轮次上，删了气泡就没有入口，用户只能重敲问题。
        setHistory((prev) => {
          if (prev.length === 0) return prev;
          const updated = [...prev];
          updated[0] = { ...updated[0], status: 'failed' };
          return updated;
        });
      }
    } finally {
      // ★ 2026-11-14 竞态守卫：**只有自己仍是当前请求时才复位状态**。
      // 旧请求的收尾可能晚于新请求落地（点了停止后立刻再问、从抽屉里换会话），
      // 那时无条件 `setLoading(false)` / `setStreaming(false)` 关掉的是**新请求**的
      // streaming：停止按钮消失、输入框解禁，而流其实还在跑。
      // 被新请求接管时这一支什么都不做 —— 状态归新请求所有。
      // 「用户点了停止 / 新建对话」那条路径不靠这里收尾：`stopActiveStream`
      // 已经把 ref 置空，届时本守卫为假，所以状态在**那个函数**里就复位了。
      if (abortRef.current === controller) {
        abortRef.current = null;
        setLoading(false);
        setStreaming(false);
      }
      // 读取器同理：只清理自己那一个，别把新请求刚装上的 reader 抹掉
      if (readerRef.current === reader) readerRef.current = null;
      // 刚问完一轮 / 被中止：历史列表的标题、轮次数与排序都可能变了，
      // 显式失效比等 staleTime 更准（用户点开抽屉时看到的就是最新的）
      void queryClient.invalidateQueries({ queryKey: ['qa', 'sessions'] });
    }
  }

  /** 行内重命名（阶段 2）：成功/失败都提示，失败时列表保持原样 */
  async function handleRenameSession(id: string, title: string) {
    try {
      await renameQaSession(id, title);
      toastRef.current.info(tRef.current('qa.renameDone'));
      void queryClient.invalidateQueries({ queryKey: ['qa', 'sessions'] });
      if (id === sessionId) {
        // 当前会话被改名：详情里的 `session.title` 也要跟着变，否则侧栏与标题打架
        void queryClient.invalidateQueries({ queryKey: ['qa', 'session', id] });
      }
    } catch (err) {
      toastRef.current.error(err instanceof Error ? err.message : tRef.current('qa.failed'));
    }
  }

  /**
   * 「加载更早」（阶段 2）：以当前最早一轮为游标向上翻一页
   *
   * 用 `before=<最早那一轮的 id>` 而不是 `offset` —— 游标分页在"翻页期间又问了
   * 新一轮"时不会重复或漏行（offset 会整体后移一行）。
   */
  async function handleLoadEarlier() {
    if (!sessionId || history.length === 0 || loadingEarlier) return;
    const oldest = history[history.length - 1];
    if (!oldest.id) return;
    setLoadingEarlier(true);
    try {
      const detail = await getQaSession(sessionId, { before: oldest.id, turnsLimit: 50 });
      const older = (detail.turns ?? [])
        .map((turn) => ({
          id: turn.id,
          question: turn.question,
          answer: turn.answer ?? '',
          sources: (turn.sources ?? []) as QARecord['sources'],
          provider: turn.provider ?? '',
          retrievalStatus: turn.retrieval_status ?? undefined,
          status: turn.status,
          errorCode: turn.error_code ?? undefined,
        }))
        // 接口按升序返回；页面约定 `history[0]` 是最新，所以倒序追加到尾部
        .reverse();
      setHistory((prev) => [...prev, ...older]);
      setHasMoreTurns(Boolean(detail.has_more));
      if (older.length > 0) {
        toastRef.current.info(tRef.current('qa.loadEarlierDone', { count: older.length }));
      }
    } catch (err) {
      toastRef.current.error(err instanceof Error ? err.message : tRef.current('qa.failed'));
    } finally {
      setLoadingEarlier(false);
    }
  }

  /** 复制一条回答（DeepSeek 每轮都有的操作） */
  async function handleCopyAnswer(answer: string) {
    try {
      await navigator.clipboard.writeText(answer);
      toastRef.current.info(tRef.current('qa.copied'));
    } catch {
      // 非 https / 无权限时 `clipboard` 会 reject：如实说"手动选"，不要假装成功
      toastRef.current.error(tRef.current('qa.copyFailed'));
    }
  }

  function handleKeyDown(e: React.KeyboardEvent) {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      handleAsk();
    }
  }

  return (
    <div className="page-enter">
      {/* 页面标题（批次 C1：统一进 <PageHeader>，字号本就 1.5rem） */}
      <PageHeader
        title={t('qa.title')}
        actions={
          <>
            <button type="button" className="btn btn-secondary" onClick={handleNewChat}>
              {t('qa.newChat')}
            </button>
            <button type="button" className="btn btn-ghost" onClick={() => setDrawerOpen(true)}>
              {t('qa.history')}
            </button>
          </>
        }
      />

      {/* 两栏骨架（批次 E7）：左对话流 / 右常驻引用栏。窄屏收成一栏，见模块 CSS */}
      <div className={styles.qaLayout}>
        <QAHistorySidebar
          sessions={sessions}
          loading={sessionsQuery.isLoading}
          error={
            sessionsQuery.error instanceof Error
              ? sessionsQuery.error.message
              : sessionsQuery.error
                ? t('qa.historyLoadFailed')
                : undefined
          }
          activeSessionId={sessionId || undefined}
          keyword={keyword}
          onKeywordChange={setKeyword}
          onOpenSession={handleOpenSession}
          onNewChat={handleNewChat}
          onOpenManage={() => setDrawerOpen(true)}
          onRenameSession={handleRenameSession}
          collapsed={sidebarCollapsed}
          onToggleCollapsed={toggleSidebar}
          total={sessionsQuery.data?.total ?? sessions.length}
        />
        <div className={styles.qaMain}>
          {/* 问答历史 */}
          <div className={styles.qaThread}>
            {hasMoreTurns && history.length > 0 && (
              <div className={styles.qaLoadEarlier}>
                <button
                  type="button"
                  className="btn btn-ghost"
                  onClick={() => void handleLoadEarlier()}
                  disabled={loadingEarlier}
                >
                  {t('qa.loadEarlier')}
                </button>
              </div>
            )}

            {history.length === 0 ? (
              // DeepSeek 范式空态：一句标题 + 三张推荐问题。点一下**填入**输入框而不是
              // 直接发送 —— 用户多半想改一改再问，直接发出去反而要等一次失败。
              <div className={styles.qaEmpty}>
                <h2 className={styles.qaEmptyTitle}>{t('qa.empty')}</h2>
                <p className={styles.qaEmptyHint}>{t('qa.emptyHint')}</p>
                <p className={styles.qaSuggestTitle}>{t('qa.suggestionTitle')}</p>
                <div className={styles.qaSuggestions}>
                  {/* A7：优先用**生成**的建议（围绕当前笔记的标题）；拿不到就回退静态三条。
                      生成接口刻意"永不报错"，所以这里不需要 error 分支。 */}
                  {suggestions.map((text, sIdx) => (
                    <button
                      key={`${sIdx}-${text}`}
                      type="button"
                      className={styles.qaSuggestion}
                      onClick={() => setQuestion(text)}
                    >
                      {text}
                    </button>
                  ))}
                </div>
              </div>
            ) : (
              // 倒序渲染：`history[0]` 是最新，但用户期望它出现在**下面**
              [...history].reverse().map((record, idx) => {
                // 第一条记录且处于"思考中"阶段（loading=true 且尚未收到任何 token）
                // 倒序渲染之后，最新那条在末尾
                const isLatest = idx === history.length - 1;
                const isThinking = isLatest && loading && record.answer === '';
                // ── A2 / D3：引用契约的判定集中在这里算一次（判据来自 utils/citationContract）──
                //
                // 三个值各自的来源必须分清，否则会重演"grounded 该亮灯时不亮"：
                // - `retrievedAny`：**检索到了东西**。live 轮来自 `meta.retrieved_any`；
                //   历史轮（刷新后）没有那个事件，按"有来源 ⇒ 检到了 / ok 且有答案但
                //   0 条来源 ⇒ 没检到"推断 —— 这正是"告警刷新不丢"的实现方式。
                // - `answerGrounded`：**答案真的有依据**。live 轮用后端在 `sources` /
                //   `done` 里下发的判定；历史轮按同一契约现算（两端同判据，见 D3）。
                //   2026-11-23 起它含"覆盖率 ≥ `minCitedCoverage`"这一半，所以
                //   覆盖率不再是纯展示值 —— 它**参与** grounded，且门槛与后端同一个常量。
                // - 覆盖率与越界：始终本地算（两端同契约；live 轮的后端那一份只落库/下发）。
                const audit = citationAudit(record.answer, record.sources.length);
                const numeric =
                  record.sources.length > 0
                    ? numericCitationAudit(record.answer, record.sources)
                    : null;
                const uncited = record.sources.length - audit.cited.size;
                const retrievedAny =
                  record.retrievedAny ??
                  (record.sources.length > 0
                    ? true
                    : record.status === 'ok' && record.answer
                      ? false
                      : undefined);
                const answerGrounded =
                  record.answerGrounded ?? (record.answer ? audit.answerGrounded : undefined);
                // ① 一条片段都没检到（旧 `grounded === false` 的那条横幅，语义不变）
                const showNotGrounded = retrievedAny === false;
                // ② 检到了片段，却**一条可用引用都没有**（A2 新增）——真库 4/10 轮会命中。
                //    由代码渲染（不是模型写），且只在流末尾可知（`sources` 之后）。
                //
                //    ⚠️ 2026-11-23：`answerGrounded` 多了"覆盖率 ≥ 0.5"这一半，
                //    所以 `answerGrounded === false` **不再等于**"一个 [编号] 都没有"
                //    （1/19 的答案有 `[1]` 也会 false）。这条横幅的文案说的是
                //    "答案里没有任何 [编号]"，因此必须同时要求 `audit.cited.size === 0`
                //    —— 否则门槛一上线，文案就先变成假话。覆盖率不足那一格由
                //    `qa.citationLowCoverage` 告警负责（判据与门槛同一个常量）。
                //
                //    **两条横幅的关系（2026-11-23 明确并加用例）**：
                //    - 这条（`showNotCited`）要求 `cited.size === 0`；
                //    - 覆盖率告警（`showLowCoverage`）要求 `cited.size > 0` ∧
                //      `answerGrounded === false` ∧ 覆盖率低于门槛；
                //    ⇒ **互斥**，且两者都只在 `answerGrounded === false` 时出现，
                //    所以界面上不会出现"说 true 又说没有依据"的自相矛盾。
                const showNotCited =
                  record.sources.length > 0 && answerGrounded === false && audit.cited.size === 0;
                const citationWarnings: string[] = [];
                if (record.sources.length > 0) {
                  if (audit.invalid.length > 0) {
                    citationWarnings.push(
                      t('qa.citationInvalid', {
                        list: [...new Set(audit.invalid)].map((n) => `[${n}]`).join('、'),
                      }),
                    );
                  }
                  // 覆盖率告警：门槛与后端同一个常量（`minCitedCoverage`）。
                  // `coverageApplicable` 是 0/0 的守卫：答案里没有断言句时覆盖率报的 0
                  // 是"没有分母"，不是"0% 标了引用" —— 弹"只有 0% 的句子标了引用"是假话。
                  //
                  // ⚠️ 2026-11-23（批准项 ②）：文案改成明说"因此这一轮不计为有依据"，
                  // 所以它的渲染条件必须与这个**结论**一致，否则横幅会和判定自相矛盾：
                  // - `answerGrounded === false`：只说"不计为有依据"当这一轮**真的**被判
                  //   false。后端在 `sources`/`done` 里下发的判定优先（以库里那份为准，
                  //   契约漂移时不至于一边说 true 一边说"不计为有依据"）；
                  // - `audit.cited.size > 0`：一条合法引用都没有时，那条更具体的
                  //   「本回答没有标注任何来源」（`showNotCited`）已经在说这件事，
                  //   再叠一句覆盖率告警是同一件事说两遍（且"门槛 50%"毫无信息量）。
                  // 于是这两条横幅互斥，且都不与 `answerGrounded === true` 同时出现。
                  const showLowCoverage =
                    Boolean(record.answer) &&
                    audit.coverageApplicable &&
                    audit.cited.size > 0 &&
                    answerGrounded === false &&
                    audit.coverage < CITATION_CONTRACT.minCitedCoverage;
                  if (showLowCoverage) {
                    citationWarnings.push(
                      t('qa.citationLowCoverage', {
                        percent: Math.round(audit.coverage * 100),
                        threshold: Math.round(CITATION_CONTRACT.minCitedCoverage * 100),
                      }),
                    );
                  }
                  // E②（2026-11-23 批准，只接这一条）：违约收纳段被整段剥离时**告诉用户**，
                  // 否则"剥掉的是什么"只留在审计里（C-03 的另一半）。
                  // 判据与被剥字数都来自 citationContract（与后端同名同义），
                  // 被剥段落里出现过越界编号时文案必须额外点明 —— 越界不能被洗成"剥了 N 字"。
                  if (audit.outOfSourceStripped) {
                    const invalidRefs = [...new Set(audit.outOfSourceInvalidRefs)];
                    citationWarnings.push(
                      audit.outOfSourceHadInvalidRefs
                        ? t('qa.citationOutOfSourceStrippedWithInvalidRefs', {
                            chars: audit.strippedChars,
                            list: invalidRefs.map((n) => `[${n}]`).join('、'),
                          })
                        : t('qa.citationOutOfSourceStripped', { chars: audit.strippedChars }),
                    );
                  }
                  if (numeric && numeric.unsupported.length > 0) {
                    citationWarnings.push(
                      t('qa.numericMismatch', { count: numeric.unsupported.length }),
                    );
                  }
                }
                return (
                  // key 必须**稳定**：原实现把 answer 的前 20 字符拼进 key，
                  // 于是答案每增长约 20 字符 key 就变化一次，React 会把整条记录
                  // （问题气泡 + AI 卡片 + 引用列表）卸载重建 —— 焦点、文本选区、
                  // 滚动位置全部丢失，并成倍放大流式渲染开销（§2.8 F-10）。
                  // question + idx 在本列表内已唯一且不随流式内容变化。
                  <div
                    key={`${record.question}#${idx}`}
                    style={{ marginBottom: 'var(--space-md)' }}
                  >
                    {/* 问题 */}
                    <div
                      style={{
                        display: 'flex',
                        justifyContent: 'flex-end',
                        marginBottom: 'var(--space-sm)',
                      }}
                    >
                      <div className={styles.qaUserBubble}>{record.question}</div>
                    </div>
                    {/* 回答 */}
                    <div className={styles.qaMsgAi}>
                      {isThinking ? (
                        // 思考中状态：首字到达前显示
                        <div
                          style={{
                            color: 'var(--color-text-secondary)',
                            fontStyle: 'italic',
                            lineHeight: 1.8,
                          }}
                        >
                          {t('qa.thinking')}
                        </div>
                      ) : record.answer ? (
                        // 流式渲染：答案实时增长
                        <div className={styles.qaAnswerText}>
                          {/* ① 没有检索依据时明确标注（2026-11-15 审计 round2）：
                              后端 `retrieved_any === false` 表示这一轮一条片段都没检到、
                              模型被禁止凭自有知识作答。不标的话，用户会以为这句话
                              是从自己笔记里查到的。
                              A2：值来自 `retrieved_any`（旧 `grounded` 同值，deprecated）；
                              历史轮次按 `sources` 推断，所以**刷新之后它仍然在**。 */}
                          {showNotGrounded && (
                            <p className={styles.qaNotGrounded}>{t('qa.notGrounded')}</p>
                          )}
                          {/* ② A2：检索到了片段、答案却一句引用都没标 —— 由**代码**判定并渲染，
                              不让模型自己写（与 A6 横幅同一机制的反向用法）。
                              时序：它只能在 `sources` 到达之后出现（那时 `answer_grounded`
                              才知道），绝不能在流开头预言。 */}
                          {showNotCited && (
                            <p className={styles.qaNotGrounded}>
                              {t('qa.answerNotCited', { count: record.sources.length })}
                            </p>
                          )}
                          {/* Markdown 渲染（2026-11-14 用户上报「还是原始格式」）：
                              renderMarkdown 内部是 marked + DOMPurify（项目统一出口）——
                              模型输出属于不可信内容，不能直接塞进 DOM。 */}
                          <div
                            className={styles.qaMarkdown}
                            dangerouslySetInnerHTML={{ __html: renderMarkdown(record.answer) }}
                          />
                          {/* 流式光标：只在最新一轮、且正在流式时出现 */}
                          {streaming && isLatest && (
                            <span className={styles.qaCursor} aria-hidden="true">
                              ▍
                            </span>
                          )}
                        </div>
                      ) : record.status === 'failed' ? (
                        // 审计 M4 之一：**失败**的终态轮次。没有这一支时它落到最后的
                        // 兜底分支，显示「AI 正在思考...」—— 可它永远等不到 token 了。
                        // 带上 `error_code` 才有可查的线索；旧数据的 code 可能为空。
                        //
                        // 这两支**排在 `record.answer` 之后**是刻意的：失败/中止也可能
                        // 留下半截回答，把正文换成一句状态会把用户已经看到的文字弄丢。
                        // 它们只接管"没有正文的终态"—— 那正是原来永远停在「思考中」的那类。
                        <>
                          <div className={styles.qaTurnFailed}>
                            {record.errorCode
                              ? t('qa.turnFailed', { code: record.errorCode })
                              : t('qa.turnFailedUnknown')}
                          </div>
                          <RetryButton
                            question={record.question}
                            disabled={streaming}
                            onRetry={() => void handleAsk(record.question, true)}
                          />
                        </>
                      ) : record.status === 'aborted' ? (
                        // 审计 M4 之二：**主动中止**的终态轮次。与"失败"分开措辞：
                        // 失败是系统的问题，中止是用户自己的操作，混成一句话会让
                        // 用户以为"我没停过，它怎么失败了"。
                        <>
                          <div className={styles.qaTurnFailed}>{t('qa.turnAborted')}</div>
                          <RetryButton
                            question={record.question}
                            disabled={streaming}
                            onRetry={() => void handleAsk(record.question, true)}
                          />
                        </>
                      ) : (
                        <div
                          style={{
                            color: 'var(--color-text-secondary)',
                            fontStyle: 'italic',
                            lineHeight: 1.8,
                          }}
                        >
                          {t('qa.thinking')}
                        </div>
                      )}
                      {/* 检索降级提示：向量检索没命中（`hybrid`）或向量服务不可用（`bm25_only`）
                        都该如实告诉用户 —— 修复前只提示后者，而实际发生的是前者
                        （见 utils/retrievalNotice.ts 与 overhaul-plan 附录 BN.4） */}
                      {retrievalNotice(record.retrievalStatus) && (
                        <p
                          style={{
                            fontSize: '0.75rem',
                            color: 'var(--color-warning)',
                            marginTop: 'var(--space-sm)',
                          }}
                        >
                          {retrievalNotice(record.retrievalStatus)}
                        </p>
                      )}
                      {/* ③ A2：引用校验**搬出折叠区**（摘要行可见即可）。
                          改造前四道校验全在 `<details>`（`:1176` 无 `open`）里，
                          而标题还是正向措辞「引用来源（N 篇）」⇒ 错误只在展开后可见，
                          等于把"这答案可能没引用"这条信息藏起来（P1-7）。
                          现在：告警直接渲染在折叠**之上**，折叠标题改中性措辞、并写清
                          有几篇没被答案引用（不再只报喜）。 */}
                      {citationWarnings.map((warning) => (
                        <p key={warning} className={styles.qaCitationWarn}>
                          {warning}
                        </p>
                      ))}
                      {/* 引用来源（批次 E7：这一份**保留**，右栏是增强不是替代 —— 见文件头） */}
                      {record.sources.length > 0 && (
                        // 折叠用原生 `<details>`：键盘可达、读屏可播报，不需要自己维护
                        // 展开状态（阶段 1 之前这段是永远展开的，长回答里会把正文挤出屏幕）。
                        <details className={styles.qaSourcesFold}>
                          <summary className={styles.qaSourcesSummary}>
                            <Icon name="quote" size={16} />
                            {/* A2：标题写成**事实**，不写成夸奖：
                                「5 篇，其中 3 篇未被答案引用」比「引用来源（5 篇）」诚实得多。 */}
                            {t('qa.sourcesFold', {
                              count: record.sources.length,
                              uncited,
                            })}
                          </summary>
                          <div className={styles.qaSourcesBody}>
                            <SourceLinks sources={record.sources} answer={record.answer} />
                          </div>
                        </details>
                      )}

                      {/* 每轮操作行：复制 / 重试。只在有正文时给「复制」，
                        失败/中止的空轮次只有「重试」（下面那两支里已经渲染）。 */}
                      {record.answer && (
                        <div className={styles.qaActions}>
                          <button
                            type="button"
                            className={`btn btn-ghost ${styles.qaActionButton}`}
                            onClick={() => void handleCopyAnswer(record.answer)}
                            aria-label={`${t('qa.copyAnswer')}：${record.question}`}
                          >
                            {t('qa.copyAnswer')}
                          </button>
                          {/* 「重新生成」（2026-11-15 用户要求）：同一句话再要一版。
                              语义边界：服务端当**新一轮**处理，历史里会多一条（旧的仍在）。
                              真·替换旧轮需要后端 retry_of + superseded 可见性 —— 后端
                              地基已在（qa_history_service.supersede_turn），端到端
                              接线待做，见 docs/qa-deepseek-redesign.md §6.2。 */}
                          {/* 按状态分派（round3 m5 / n4）：
                              - 中止/失败轮**一律给「重试」**：A2 之后这里什么都不显示，
                                而用户诉求（"这段不是我要的，再来一次"）无处可点；
                              - 其余轮给「重新生成」，且要求 `id`（没有 id 就没有"替换"可言）。
                              判据用**黑名单**：后端将来加状态（如 truncated）不会被静默藏掉。 */}
                          {/* m5（round4）：`isLatest` 只约束「重新生成」——「重试」对**任何**
                              非 ok 轮次都该有。否则用户点过「停止生成」之后再问一句，那一轮
                              就变成历史轮，永远没有重试入口。 */}
                          {!streaming &&
                            (record.status === undefined || record.status === 'ok' ? (
                              // 成功轮（或本地新轮）才有资格「重新生成」：服务端对
                              // `status != ok` 一律 422；且只允许**最新**轮（`isLatest`）。
                              // 没有 id 就不显示 —— 没有 id 就没有"替换"可言（A1 兜底）。
                              isLatest && record.id ? (
                                <button
                                  type="button"
                                  className={`btn btn-ghost ${styles.qaActionButton}`}
                                  onClick={() => void handleAsk(record.question, true, record.id)}
                                  aria-label={`${t('qa.regenerate')}：${record.question}`}
                                >
                                  {t('qa.regenerate')}
                                </button>
                              ) : null
                            ) : (
                              // 其余**任何**状态都给「重试」——包括后端将来新增的状态。
                              // 这样既不会"点了必 422"，也不会"一个按钮都没有"（round4 m5）。
                              <RetryButton
                                question={record.question}
                                disabled={streaming}
                                onRetry={() => void handleAsk(record.question, true)}
                              />
                            ))}
                        </div>
                      )}
                      {record.provider && (
                        <p
                          style={{
                            fontSize: '0.7rem',
                            color: 'var(--color-text-secondary)',
                            marginTop: 'var(--space-xs)',
                            textAlign: 'right',
                          }}
                        >
                          {t('qa.poweredBy', {
                            provider: record.provider === 'glm' ? 'GLM' : 'DeepSeek',
                          })}
                        </p>
                      )}
                    </div>
                  </div>
                );
              })
            )}
          </div>

          {/* ── 底部粘性输入区（DeepSeek 范式）──
              放在消息流**之后**：`position: sticky; bottom: 0` 才会贴着视口底部；
              放在前面时它随内容滚上去，用户必须滚到底才能提问。 */}
          <div className={styles.qaComposer}>
            <div className={styles.qaComposerInner}>
              <textarea
                className={`input ${styles.qaTextarea}`}
                placeholder={t('qa.inputPlaceholder')}
                value={question}
                onChange={(e) => {
                  setQuestion(e.target.value);
                  // 自适应高度：先归零再按 scrollHeight 撑开，最多 200px
                  const el = e.currentTarget;
                  el.style.height = 'auto';
                  el.style.height = `${Math.min(el.scrollHeight, 200)}px`;
                }}
                onKeyDown={handleKeyDown}
                disabled={streaming}
                aria-label={t('qa.inputLabel')}
                aria-describedby="qa-multiturn-hint"
                // 与后端 `question` 的上限一致（4000）：超长让浏览器直接截断，
                // 而不是发出去再吃一个 422 —— 后者会把整轮问答卡在错误分支里。
                maxLength={4000}
                rows={1}
              />
              <div className={styles.qaComposerFoot}>
                <div className={styles.qaComposerHints}>
                  <span id="qa-multiturn-hint" className={styles.qaHint}>
                    {t('qa.multiturnHint', {
                      turns: limits?.context_turns ?? QA_LIMITS.contextTurns,
                    })}
                  </span>
                  {historyUsed > 0 && (
                    <span className={styles.qaContextUsed}>
                      {t('qa.contextUsed', { count: historyUsed })}
                    </span>
                  )}
                  {/* A6：通用知识开关。标签本身就说清后果，不靠 tooltip —— */}
                  {/* 打开后答案会带一行"不来自你的资料"的标注。 */}
                  <label className={styles.qaGeneralToggle}>
                    <input
                      type="checkbox"
                      checked={allowGeneral}
                      disabled={streaming}
                      onChange={(e) => setAllowGeneral(e.target.checked)}
                    />
                    <span>{t('qa.allowGeneral')}</span>
                  </label>
                  {allowGeneral && (
                    <span className={styles.qaGeneralWarn}>{t('qa.allowGeneralWarn')}</span>
                  )}
                  {error && <span className={styles.qaComposerError}>{error}</span>}
                </div>
                {streaming ? (
                  <button type="button" className="btn btn-danger" onClick={handleStop}>
                    {t('qa.stop')}
                  </button>
                ) : (
                  <button
                    type="button"
                    className="btn btn-primary"
                    // 不能写 `onClick={handleAsk}`：它的第一个参数是**问题文本**
                    // （「重试」复用它），直接把 MouseEvent 传进去会变成 `override`。
                    onClick={() => void handleAsk()}
                    disabled={!question.trim()}
                  >
                    {t('qa.ask')}
                  </button>
                )}
              </div>
            </div>
          </div>
        </div>
      </div>

      <QAHistoryDrawer
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        sessions={sessions}
        loading={sessionsQuery.isLoading}
        error={
          sessionsQuery.error instanceof Error
            ? sessionsQuery.error.message
            : sessionsQuery.error
              ? t('qa.historyLoadFailed')
              : undefined
        }
        activeSessionId={sessionId || undefined}
        // 审计 m6：服务端总数要透传给抽屉 —— 它据此判断"还有更早的对话没显示"。
        // 不能用 `sessions.length`：只拉一页时列表看起来"就是全部"，
        // 而这里 `page_size` 已经是 100（见 sessionsQuery 的注释），
        // 超过 100 条的用户否则永远不会知道历史被截断了。
        total={sessionsQuery.data?.total ?? sessions.length}
        onOpenSession={handleOpenSession}
        onChanged={() => {
          void queryClient.invalidateQueries({ queryKey: ['qa', 'sessions'] });
        }}
        // ★ 2026-11-14 审计 major：删掉 / 清空**当前会话**之后必须把 `?s=` 一起清掉。
        // 只做 `invalidateQueries` 是不够的：页面主体仍显示那条已删的轮次、
        // URL 还指着它；用户接着提问时 `handleAsk` 先 `setQuestion('')` 再带旧
        // `session_id` 请求 → 后端 404 → 只有 404 分支才去清 `?s=`，而那时
        // 用户刚敲的问题已经被清掉了。`handleNewChat` 这条路径做全了：
        // 停流、清 ref、清 `?s=`、清 history/historyUsed/error。
        onSessionsRemoved={(removedSessionId) => {
          if (removedSessionId === 'all' || removedSessionId === sessionId) handleNewChat();
        }}
        // 保留期同样"接口优先、常量兜底"；`backupWeeks` 后端不下发，仍用常量。
        surface="global"
        retentionDays={limits?.retention_days ?? QA_LIMITS.retentionDays}
        backupWeeks={QA_LIMITS.backupWeeks}
      />
    </div>
  );
}
