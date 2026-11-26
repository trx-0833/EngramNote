/**
 * @file 学习评估页面
 * @description 提供两种评估模式：
 * 1. 笔记比对：比较学习资料与个人笔记的内容覆盖度、深度和清晰度
 * 2. 开放性问题：基于学习资料生成问题，用户作答后由 AI 评判
 *
 * ## 取数（迁移 5.2 / C7，2026-11-20）
 *
 * 改动前的三个数据 effect（可评估笔记列表 / quiz 已链接模式的个人笔记 /
 * compare 已链接对比的"有链接关系的个人笔记"）改为三条按条件启用的 query。
 * 评估/出题/提交本身是**写操作**（AI 评判、消耗额度），保持手写流程不迁。
 */
import { useState, useEffect, useRef } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useSearchParams, useNavigate } from 'react-router-dom';
import {
  getNotes,
  compareAssessment,
  generateQuiz,
  submitQuizAnswers,
  getNoteLinks,
  type AssessmentResult,
  type QuizAnswerItem,
  type Note,
  type NoteLinksResponse,
} from '../api/client';
import Icon from '../components/Icon';
import LoadingSpinner from '../components/LoadingSpinner';
import EmptyState from '../components/EmptyState';
// 页面标题（visual-refactor-plan 批次 C1）：原先借全局 `.assessment-title`
// （1.75rem + 渐变字），现在统一成 <PageHeader> 的 1.5rem —— 见下方调用点
import PageHeader from '../components/PageHeader';
import { renderMarkdown } from '../utils/markdown';
import { useToast } from '../components/Toast';
// 本页私有样式（overhaul-plan 5.6 序 5）：`.score-bar*` / `.quiz-question-*` /
// `.score-summary-*` / `.knowledge-points-*` 从 `src/styles/assessment.css` 拆出，
// 与 `refinements.css` 打架的那 14 条按实测胜者并入，480px 的
// `.knowledge-points-grid` 从 `responsive.css` 一起搬进来 —— 见 LearningAssessment.module.css 文件头
import styles from './LearningAssessment.module.css';
import { useTranslation } from '../i18n';

/**
 * 评分条填充色的类名查表。
 *
 * ⚠️ **不能**写成模板串 `` `score-bar-fill-${level}` ``：类名进 CSS Modules 后
 * 会被哈希（`.scoreBarFillHigh` → `._scoreBarFillHigh_hash`），拼出来的字符串
 * 在产物里不存在 —— 构建期不报错、规则清单也看不出来，只是颜色静默消失。
 * 查表还能让 `tsc` 守住完整性（少一个键直接报错）。同 `DiffView.tsx` 的 `LINE_TYPE_CLASS`。
 */
const SCORE_FILL_CLASS: Record<'high' | 'mid' | 'low', string> = {
  high: styles.scoreBarFillHigh,
  mid: styles.scoreBarFillMid,
  low: styles.scoreBarFillLow,
};

/**
 * 可评估笔记查询的 key（迁移 5.2 / C7）
 *
 * 导出成常量而不是在几处写字面量（同 `Dashboard.tsx` 的
 * `DASHBOARD_QUERY_KEY`：字面量写两遍迟早不一致，而那种不一致**不会报错**）。
 */
export const ASSESSMENT_NOTES_QUERY_KEY = ['assessment', 'notes'] as const;

/** 可评估笔记的状态集合（与改动前 `loadNotes` 里的清单逐字一致） */
const ASSESSABLE_STATUSES = ['converted', 'cleaned', 'archived', 'learning', 'learning_failed'];

/**
 * 可评估笔记列表（迁移 5.2 / C7）
 *
 * 只显示"有内容可评估"的笔记 —— 过滤判据与改动前逐字保留。
 */
async function loadAssessableNotes(): Promise<Note[]> {
  const data = await getNotes(1, 100);
  // Only show notes that have content available for assessment
  return data.items.filter((n) => ASSESSABLE_STATUSES.includes(n.status));
}

/**
 * 「选择笔记」卡片里那个按钮的外观复位。
 *
 * 卡片（`.note-select-card`）的样式没动，动的是**谁接行为**：原来是整个
 * `div[onClick]`（键盘到不了），现在是标题里一个真 `<button>`。
 * `<button>` 自带 UA 样式（系统字体、灰底、2px 边框、居中文字、内边距），
 * 不复位就是一次改版；下面的取值逐项对应改动前那一行标题的实际外观
 * （字号 1rem 与字重都从外层 `h3` 继承）。
 */
const noteSelectButtonStyle: React.CSSProperties = {
  margin: 0,
  padding: 0,
  border: 'none',
  background: 'none',
  font: 'inherit',
  color: 'inherit',
  textAlign: 'left',
  cursor: 'pointer',
};

export default function LearningAssessment() {
  const { t } = useTranslation();
  const toast = useToast();
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const preselectedNoteId = searchParams.get('noteId');

  const [mode, setMode] = useState<'compare' | 'quiz'>('compare');
  const [selectedMaterials, setSelectedMaterials] = useState<string[]>([]);
  const [selectedPersonalNotes, setSelectedPersonalNotes] = useState<string[]>([]);
  const [loading, setLoading] = useState(false);
  /** 提交 in-flight 锁（防双击重复提交），见 docs/decisions.md#F-23 */
  const submittingRef = useRef(false);
  const [result, setResult] = useState<AssessmentResult | null>(null);

  // Quiz-specific state
  const [quizAssessment, setQuizAssessment] = useState<AssessmentResult | null>(null);
  const [answers, setAnswers] = useState<Record<number, string>>({});
  const [quizResult, setQuizResult] = useState<AssessmentResult | null>(null);

  // 已链接笔记模式相关 state（quiz 模式）
  const [useLinkedMode, setUseLinkedMode] = useState(false);
  const [selectedPersonalNoteId, setSelectedPersonalNoteId] = useState<string | null>(null);
  const [linkedMaterials, setLinkedMaterials] = useState<Note[]>([]);

  // compare 模式：已链接对比 / 手动选择（默认"已链接对比"）
  const [compareMode, setCompareMode] = useState<'linked' | 'manual'>('linked');

  /**
   * 可评估笔记列表（迁移 5.2 / C7，2026-11-20）
   *
   * 改动前是 `loadNotes`（`useCallback` + `useEffect`）+ `notes` / `notesLoading`
   * / `notesError` 三个本地状态。现在由 query 承载；失败重试走 `refetch`。
   */
  const {
    data: notesData,
    isLoading: notesLoading,
    error: notesQueryError,
    refetch: refetchNotes,
  } = useQuery({
    queryKey: ASSESSMENT_NOTES_QUERY_KEY,
    queryFn: loadAssessableNotes,
  });
  const notes = notesData ?? [];
  /**
   * 失败文案的口径与改动前一致：把**接口自己的话**（`e.message`）接在
   * 「加载笔记失败: 」后面 —— 没有消息时兜底整句（此时页面会显示两遍
   * 前缀，改动前同样如此，不是本次引入）。
   */
  const notesError = notesQueryError
    ? notesQueryError instanceof Error
      ? notesQueryError.message
      : t('assessment.loadNotesFailed')
    : '';

  /**
   * quiz 模式 + 已链接模式：可选的 personal_note 列表（迁移 5.2 / C7）
   *
   * `enabled` 对应改动前 effect 里的 `mode === 'quiz' && useLinkedMode` ——
   * 关掉时 query 不取数、`data` 为 undefined ⇒ 列表归零（改动前是不发起）。
   * 失败路径改动前只有 `console.error`（列表保持空），query 的 error 通道
   * 同样让列表保持空 —— 一致。
   */
  const { data: linkableNotesData } = useQuery({
    queryKey: ['assessment', 'personalNotes'],
    enabled: mode === 'quiz' && useLinkedMode,
    queryFn: () => getNotes(1, 100, undefined, 'personal_note'),
  });
  const linkablePersonalNotes = linkableNotesData?.items ?? [];

  /**
   * compare 模式 + 已链接对比：有 material 链接关系的 personal_note（迁移 5.2 / C7）
   *
   * 判据逐字保留：并行检查每个 personal_note 是否有链接（单个失败不算整体
   * 失败，返回 null 过滤掉）。`enabled` 对应改动前 effect 的两个条件。
   *
   * ⚠️ `compareLinksLoading` 用 `isFetching` 而不是 `isLoading`：后者在
   * `enabled: false`（manual 模式）时也可能因 pending 报 true，而改动前的
   * 标志位在 effect 不运行时恒为 false —— `isFetching` 才是同一语义。
   */
  const compareLinkedQuery = useQuery({
    queryKey: ['assessment', 'compareLinked'],
    enabled: mode === 'compare' && compareMode === 'linked',
    queryFn: async () => {
      const data = await getNotes(1, 100, undefined, 'personal_note');
      const allPersonalNotes = data.items || [];
      // 并行检查每个 personal_note 是否有 material 链接
      const checked = await Promise.all(
        allPersonalNotes.map(async (n) => {
          try {
            const links = await getNoteLinks(n.id);
            return links.linked_materials.length > 0 ? n : null;
          } catch {
            return null;
          }
        }),
      );
      return checked.filter((n): n is Note => n !== null);
    },
  });
  const compareLinkedPersonalNotes = compareLinkedQuery.data ?? [];
  const compareLinksLoading = compareLinkedQuery.isFetching;

  useEffect(() => {
    if (preselectedNoteId) {
      // eslint-disable-next-line react-hooks/set-state-in-effect
      setSelectedMaterials([preselectedNoteId]);
    }
  }, [preselectedNoteId]);

  const materialNotes = notes.filter((n) => n.note_role === 'material' || !n.note_role);
  const personalNotes = notes.filter((n) => n.note_role === 'personal_note');

  // Compare mode handlers
  const handleCompare = async () => {
    // 已链接对比模式：使用选中的 personal_note 及其关联资料
    const materialIds = selectedMaterials;
    let personalIds = selectedPersonalNotes;
    if (compareMode === 'linked') {
      if (!selectedPersonalNoteId) {
        toast.warning(t('assessment.selectNoteFirst'));
        return;
      }
      personalIds = [selectedPersonalNoteId];
    }
    if (materialIds.length === 0 || personalIds.length === 0) {
      toast.warning(t('assessment.selectMaterialAndNote'));
      return;
    }
    setLoading(true);
    try {
      const res = await compareAssessment(materialIds, personalIds);
      setResult(res);
    } catch (e) {
      toast.error(`${t('assessment.assessFailed')}: ${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setLoading(false);
    }
  };

  // 切换 compare 模式子标签时清空两端选择，避免串数据
  const handleCompareModeChange = (next: 'linked' | 'manual') => {
    if (next === compareMode) return;
    setCompareMode(next);
    setSelectedMaterials([]);
    setSelectedPersonalNotes([]);
    setSelectedPersonalNoteId(null);
    setLinkedMaterials([]);
  };

  // Quiz mode handlers
  const handleGenerateQuiz = async () => {
    if (selectedMaterials.length === 0) {
      toast.warning(t('assessment.selectMaterial'));
      return;
    }
    setLoading(true);
    try {
      const res = await generateQuiz(
        selectedMaterials,
        useLinkedMode ? selectedPersonalNoteId || undefined : undefined,
      );
      setQuizAssessment(res);
      setQuizResult(null);
      // Initialize empty answers
      const initialAnswers: Record<number, string> = {};
      (res.quiz_questions || []).forEach((_, i) => {
        initialAnswers[i] = '';
      });
      setAnswers(initialAnswers);
    } catch (e) {
      toast.error(
        `${t('assessment.generateQuestionsFailed')}: ${e instanceof Error ? e.message : String(e)}`,
      );
    } finally {
      setLoading(false);
    }
  };

  // 已链接模式：选中 personal_note 后加载其关联资料
  const handleSelectPersonalNote = async (noteId: string) => {
    setSelectedPersonalNoteId(noteId);
    try {
      const links: NoteLinksResponse = await getNoteLinks(noteId);
      const materialIds = links.linked_materials.map((m) => m.id);
      if (materialIds.length > 0) {
        // 用 linked_materials 信息构造 Note 列表用于展示
        const linkedNotes = links.linked_materials.map(
          (m) =>
            ({
              id: m.id,
              title: m.title,
              source_type: m.source_type || '',
            }) as Note,
        );
        setLinkedMaterials(linkedNotes);
        setSelectedMaterials(materialIds);
      } else {
        setLinkedMaterials([]);
        setSelectedMaterials([]);
      }
    } catch (err) {
      console.error('加载链接关系失败:', err);
    }
  };

  const handleSubmitAnswers = async () => {
    // in-flight 锁，防止双击重复提交（重复消费 AI 评判），见 docs/decisions.md#F-23
    if (submittingRef.current) return;
    if (!quizAssessment) return;
    // Check all answers are filled
    const unanswered = Object.values(answers).some((a) => !a.trim());
    if (unanswered) {
      toast.error(t('assessment.answerAllQuestions'));
      return;
    }
    submittingRef.current = true;
    setLoading(true);
    try {
      const answerList = Object.entries(answers).map(([idx, answer]) => ({
        question_index: parseInt(idx),
        answer,
      }));
      const res = await submitQuizAnswers(quizAssessment.id, answerList);
      setQuizResult(res);
    } catch (e) {
      toast.error(
        `${t('assessment.submitAnswerFailed')}: ${e instanceof Error ? e.message : String(e)}`,
      );
    } finally {
      setLoading(false);
      submittingRef.current = false;
    }
  };

  // Render score bar
  const renderScoreBar = (label: string, score: number) => {
    const fillClass =
      score >= 80
        ? SCORE_FILL_CLASS.high
        : score >= 60
          ? SCORE_FILL_CLASS.mid
          : SCORE_FILL_CLASS.low;
    return (
      <div className={styles.scoreBar}>
        <div className={styles.scoreBarHeader}>
          <span className={styles.scoreBarLabel}>{label}</span>
          <span className={styles.scoreBarValue}>
            {score}
            <span
              style={{ fontSize: '0.75rem', color: 'var(--color-text-tertiary)', fontWeight: 400 }}
            >
              /100
            </span>
          </span>
        </div>
        <div className={styles.scoreBarTrack}>
          <div className={`${styles.scoreBarFill} ${fillClass}`} style={{ width: `${score}%` }} />
        </div>
      </div>
    );
  };

  // Render note selection card
  const renderNoteCard = (note: Note, selected: boolean, onToggle: (checked: boolean) => void) => (
    <label className={`note-select-card ${selected ? 'note-select-card-checked' : ''}`}>
      <input type="checkbox" checked={selected} onChange={(e) => onToggle(e.target.checked)} />
      <span style={{ flex: 1, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
        {note.title}
      </span>
      {note.source_type && (
        <span
          className={`badge badge-${note.source_type}`}
          style={{ fontSize: '0.7rem', padding: '1px 6px', flexShrink: 0 }}
        >
          {note.source_type}
        </span>
      )}
    </label>
  );

  return (
    /* 批次 E8：去掉了内联的 `margin: '0 auto'` —— 页宽三档（批次 C2）之后
       居中由 `App.module.css` 的 `.main` 负责，这一条是 C2 之前自己居中的遗留，
       在行内还压过了 `.main` 的任何边距（内联权重最高），留着只会误导下一处要调宽度的人。 */
    <div className="page-enter">
      {/* 页头（批次 C1）：原来这一块靠 `src/styles/assessment.css` 的
          `.assessment-header` / `.assessment-title` / `.assessment-subtitle`
          三个**全局**类名（回看当时的判据：那两个页面都在用同一组类名，
          所以不能塞进任一页面的模块 —— 不是"借了别家模块的类名"）。
          整块交给 `<PageHeader>` 之后那三个全局类名一起退休，见 assessment.css。
          影响面：1.75rem → 1.5rem（变小，有意为之）；
          副标题 0.9rem → 0.875rem（`--text-base`，差 0.4px，肉眼不可分）；
          `spacing="xl"` 保持原来 `.assessment-header` 的 `margin-bottom: --space-xl`。 */}
      <PageHeader title={t('assessment.title')} subtitle={t('assessment.subtitle')} spacing="xl" />

      {/* Mode selection */}
      <div className="segment-control" style={{ marginBottom: 'var(--space-lg)' }}>
        <button
          className={`segment-btn ${mode === 'compare' ? 'segment-btn-active' : ''}`}
          onClick={() => {
            setMode('compare');
            setResult(null);
          }}
        >
          {t('assessment.modeCompare')}
        </button>
        <button
          className={`segment-btn ${mode === 'quiz' ? 'segment-btn-active' : ''}`}
          onClick={() => {
            setMode('quiz');
            setQuizAssessment(null);
            setQuizResult(null);
          }}
        >
          {t('assessment.modeQuiz')}
        </button>
      </div>

      {notesLoading ? (
        <LoadingSpinner />
      ) : notesError ? (
        <div className="card" style={{ textAlign: 'center', padding: 'var(--space-xl)' }}>
          <p style={{ color: 'var(--color-error)' }}>
            {t('assessment.loadNotesFailed')}: {notesError}
          </p>
          <button
            className="btn btn-secondary"
            style={{ marginTop: 'var(--space-sm)' }}
            onClick={() => void refetchNotes()}
          >
            {t('assessment.retry')}
          </button>
        </div>
      ) : mode === 'compare' ? (
        <>
          {/* compare 模式子标签：已链接对比 / 手动选择 */}
          <div className="segment-control" style={{ marginBottom: 'var(--space-lg)' }}>
            <button
              className={`segment-btn ${compareMode === 'linked' ? 'segment-btn-active' : ''}`}
              onClick={() => handleCompareModeChange('linked')}
            >
              {t('assessment.linkedCompare')}
            </button>
            <button
              className={`segment-btn ${compareMode === 'manual' ? 'segment-btn-active' : ''}`}
              onClick={() => handleCompareModeChange('manual')}
            >
              {t('assessment.manualSelect')}
            </button>
          </div>

          {compareMode === 'linked' ? (
            /* 已链接对比模式：列出有 material 链接的 personal_note */
            compareLinksLoading ? (
              <div className="card" style={{ textAlign: 'center', padding: 'var(--space-xl)' }}>
                <p style={{ color: 'var(--color-text-secondary)' }}>
                  {t('assessment.loadingLinkedNotes')}
                </p>
              </div>
            ) : compareLinkedPersonalNotes.length === 0 ? (
              /* 空状态：无任何有链接关系的 personal_note */
              <EmptyState
                message={t('assessment.noLinkedNotes')}
                description={t('assessment.noLinkedNotesHint')}
                action={
                  <button className="btn btn-primary" onClick={() => navigate('/notes')}>
                    {t('assessment.goToNotes')}
                  </button>
                }
              />
            ) : (
              <div style={{ marginBottom: 'var(--space-lg)' }}>
                {/* `h2` 而不是 `h3`：这一页的页面标题是 h1（学习评估），
                    这些是它的**直接下级区块**（选择笔记 / 学习资料 / 我的笔记 /
                    评估结果），中间不存在第三级 —— 写成 h3 就是 h1 → h3 跳级
                    （axe 的 heading-order）。字号/字重/字距都显式钉着，
                    所以**一个像素都没动**，做法与已修的 F-18（笔记列表卡片
                    h3→h2）、F-14/F-15（CardFace h3→h2）逐字相同。 */}
                {/* 区块小标签（批次 E8）：这一段原先在 tsx 里逐字重复了 5 遍，
                    现在只有 `LearningAssessment.module.css` 的 `.assessmentSectionLabel` 一处定义 */}
                <h2 className={styles.assessmentSectionLabel}>{t('assessment.selectNote')}</h2>
                <div
                  style={{
                    display: 'grid',
                    gridTemplateColumns: 'repeat(auto-fill, minmax(240px, 1fr))',
                    gap: 'var(--space-sm)',
                  }}
                >
                  {compareLinkedPersonalNotes.map((n) => (
                    /* ⚠️ 原来卡片是 `div[onClick]`（没有 role/tabIndex）—— 键盘**到不了**，
                       而"选中这张笔记"是整页下一步（比对/出题）的前提。
                       形状与本文件里已有的多选卡片（`renderNoteCard`：
                       `<label>` + 真 `<input type="checkbox">`）一致：**卡片是盒子，
                       控件在标题上**。选中的是单张笔记，`aria-pressed` 表达选中态 ——
                       原来只有 `.note-select-card-checked` 这个视觉类名，读屏读不到。
                       字号 1rem 与 h3 继承来的 bold 都显式保留，**视觉不变**。 */
                    <div
                      key={n.id}
                      className={`note-select-card ${selectedPersonalNoteId === n.id ? 'note-select-card-checked' : ''}`}
                    >
                      <h3 style={{ marginBottom: '0.25rem', fontSize: '1rem' }}>
                        <button
                          type="button"
                          onClick={() => handleSelectPersonalNote(n.id)}
                          aria-pressed={selectedPersonalNoteId === n.id}
                          style={noteSelectButtonStyle}
                        >
                          {n.title}
                        </button>
                      </h3>
                      <p style={{ fontSize: '0.85rem', color: 'var(--color-text-secondary)' }}>
                        {t('assessment.linkedMaterialsCount', {
                          count: selectedPersonalNoteId === n.id ? linkedMaterials.length : '—',
                        })}
                      </p>
                    </div>
                  ))}
                </div>
                {selectedPersonalNoteId && linkedMaterials.length > 0 && (
                  <div style={{ marginTop: 'var(--space-md)' }}>
                    <p style={{ fontWeight: 500, marginBottom: 'var(--space-sm)' }}>
                      {t('assessment.willCompareWith')}
                    </p>
                    {linkedMaterials.map((m) => (
                      <div key={m.id} style={{ padding: '0.25rem 0' }}>
                        • {m.title}
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )
          ) : (
            /* 手动选择模式（保留现有独立选择逻辑，向后兼容）*/
            <div
              style={{
                display: 'grid',
                gridTemplateColumns: '1fr 1fr',
                gap: 'var(--space-lg)',
                marginBottom: 'var(--space-lg)',
              }}
            >
              {/* Material notes */}
              <div className="card">
                {/* 区块小标签（批次 E8）：这一段原先在 tsx 里逐字重复了 5 遍，
                    现在只有 `LearningAssessment.module.css` 的 `.assessmentSectionLabel` 一处定义 */}
                <h2 className={styles.assessmentSectionLabel}>{t('assessment.materials')}</h2>
                {materialNotes.length === 0 ? (
                  <p style={{ color: 'var(--color-text-tertiary)', fontSize: '0.875rem' }}>
                    {t('assessment.noMaterials')}
                  </p>
                ) : (
                  materialNotes.map((note) =>
                    renderNoteCard(note, selectedMaterials.includes(note.id), (checked) => {
                      setSelectedMaterials((prev) =>
                        checked ? [...prev, note.id] : prev.filter((id) => id !== note.id),
                      );
                    }),
                  )
                )}
              </div>
              {/* Personal notes */}
              <div className="card">
                {/* 区块小标签（批次 E8）：这一段原先在 tsx 里逐字重复了 5 遍，
                    现在只有 `LearningAssessment.module.css` 的 `.assessmentSectionLabel` 一处定义 */}
                <h2 className={styles.assessmentSectionLabel}>{t('assessment.myNotes')}</h2>
                {personalNotes.length === 0 ? (
                  <p style={{ color: 'var(--color-text-tertiary)', fontSize: '0.875rem' }}>
                    {t('assessment.noPersonalNotes')}
                  </p>
                ) : (
                  personalNotes.map((note) =>
                    renderNoteCard(note, selectedPersonalNotes.includes(note.id), (checked) => {
                      setSelectedPersonalNotes((prev) =>
                        checked ? [...prev, note.id] : prev.filter((id) => id !== note.id),
                      );
                    }),
                  )
                )}
              </div>
            </div>
          )}

          {/* 开始评估按钮：手动模式始终显示；已链接模式仅在非空状态时显示 */}
          {(compareMode === 'manual' ||
            (!compareLinksLoading && compareLinkedPersonalNotes.length > 0)) && (
            <button
              className="btn btn-primary"
              onClick={handleCompare}
              disabled={loading}
              style={{ marginBottom: 'var(--space-lg)' }}
            >
              {loading ? t('assessment.assessing') : t('assessment.startAssessment')}
            </button>
          )}

          {/* Results */}
          {result && (
            <div className="card" style={{ animation: 'slideUp 0.4s var(--ease-out-expo)' }}>
              <h2
                className="heading-serif"
                style={{ fontSize: '1.125rem', fontWeight: 600, marginBottom: 'var(--space-md)' }}
              >
                {t('assessment.result')}
              </h2>
              {renderScoreBar(t('assessment.scoreCoverage'), result.scores?.coverage_score || 0)}
              {renderScoreBar(t('assessment.scoreDepth'), result.scores?.depth_score || 0)}
              {renderScoreBar(t('assessment.scoreClarity'), result.scores?.clarity_score || 0)}
              {renderScoreBar(t('assessment.scoreOverall'), result.overall_score)}

              {((result.scores?.covered_points?.length ?? 0) > 0 ||
                (result.scores?.uncovered_points?.length ?? 0) > 0) && (
                <div className={styles.knowledgePointsGrid}>
                  {(result.scores?.covered_points?.length ?? 0) > 0 && (
                    <div className={styles.knowledgePointsSection}>
                      {/* 批次 B3：`\u2713` ✓ 换 `<Icon name="success" />` ——
                          它与右栏的 `\u2717` ✗ 在中文字体里宽度不同，
                          两栏并排时两个记号大小不一。`inline-flex` + `gap`
                          让图标与标题文字对齐（此前是裸 `<span>` 靠基线）。 */}
                      <h3
                        style={{
                          color: 'var(--color-success)',
                          fontSize: '1rem',
                          display: 'flex',
                          alignItems: 'center',
                          gap: 6,
                        }}
                      >
                        <Icon name="success" size={16} />
                        {t('assessment.coveredPoints')}
                      </h3>
                      <ul>
                        {result.scores?.covered_points?.map((p: string, i: number) => (
                          <li key={i}>
                            <div dangerouslySetInnerHTML={{ __html: renderMarkdown(p) }} />
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                  {(result.scores?.uncovered_points?.length ?? 0) > 0 && (
                    <div className={styles.knowledgePointsSection}>
                      {/* 批次 B3：`\u2717` ✗ 换 `<Icon name="error" />` ——
                          与左栏的 `success` 同一档外环（r=8.5），两栏记号因此一样大 */}
                      <h3
                        style={{
                          color: 'var(--color-error)',
                          fontSize: '1rem',
                          display: 'flex',
                          alignItems: 'center',
                          gap: 6,
                        }}
                      >
                        <Icon name="error" size={16} />
                        {t('assessment.missedPoints')}
                      </h3>
                      <ul>
                        {result.scores?.uncovered_points?.map((p: string, i: number) => (
                          <li key={i}>
                            <div dangerouslySetInnerHTML={{ __html: renderMarkdown(p) }} />
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                </div>
              )}
              {result.suggestions && (
                <div
                  style={{
                    marginTop: 'var(--space-md)',
                    padding: 'var(--space-sm) var(--space-md)',
                    background: 'var(--color-primary-light)',
                    borderRadius: 'var(--radius-sm)',
                    fontSize: '0.875rem',
                    borderLeft: '3px solid var(--color-primary)',
                  }}
                >
                  <strong>{t('assessment.suggestions')}</strong>
                  <div dangerouslySetInnerHTML={{ __html: renderMarkdown(result.suggestions) }} />
                </div>
              )}
            </div>
          )}
        </>
      ) : (
        <>
          {/* Quiz mode - 使用已链接的笔记切换 */}
          <div style={{ marginBottom: 'var(--space-md)' }}>
            <label
              style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', cursor: 'pointer' }}
            >
              <input
                type="checkbox"
                checked={useLinkedMode}
                onChange={(e) => {
                  setUseLinkedMode(e.target.checked);
                  setSelectedPersonalNoteId(null);
                  setLinkedMaterials([]);
                  setSelectedMaterials([]);
                }}
              />
              <span>{t('assessment.useLinkedNotes')}</span>
            </label>
          </div>

          {/* Quiz mode - 已链接模式：选择 personal_note */}
          {mode === 'quiz' && useLinkedMode ? (
            <div style={{ marginBottom: 'var(--space-lg)' }}>
              {/* 区块小标签（批次 E8）：与 compare 模式那一处同源，见 `.assessmentSectionLabel` */}
              <h2 className={styles.assessmentSectionLabel}>{t('assessment.selectNote')}</h2>
              {linkablePersonalNotes.length === 0 ? (
                <p style={{ color: 'var(--color-text-tertiary)', fontSize: '0.875rem' }}>
                  {t('assessment.noSelectableNotes')}
                </p>
              ) : (
                <div
                  style={{
                    display: 'grid',
                    gridTemplateColumns: 'repeat(auto-fill, minmax(240px, 1fr))',
                    gap: 'var(--space-sm)',
                  }}
                >
                  {linkablePersonalNotes.map((n) => (
                    /* 与上面 compare 模式那一份同形（同一处修复的第二条渲染路径） */
                    <div
                      key={n.id}
                      className={`note-select-card ${selectedPersonalNoteId === n.id ? 'note-select-card-checked' : ''}`}
                    >
                      <h3 style={{ marginBottom: '0.25rem', fontSize: '1rem' }}>
                        <button
                          type="button"
                          onClick={() => handleSelectPersonalNote(n.id)}
                          aria-pressed={selectedPersonalNoteId === n.id}
                          style={noteSelectButtonStyle}
                        >
                          {n.title}
                        </button>
                      </h3>
                      <p style={{ fontSize: '0.85rem', color: 'var(--color-text-secondary)' }}>
                        {t('assessment.linkedMaterialsCount', { count: linkedMaterials.length })}
                      </p>
                    </div>
                  ))}
                </div>
              )}
              {selectedPersonalNoteId && linkedMaterials.length > 0 && (
                <div style={{ marginTop: 'var(--space-md)' }}>
                  <p style={{ fontWeight: 500, marginBottom: 'var(--space-sm)' }}>
                    {t('assessment.willGenerateFrom')}
                  </p>
                  {linkedMaterials.map((m) => (
                    <div key={m.id} style={{ padding: '0.25rem 0' }}>
                      • {m.title}
                    </div>
                  ))}
                </div>
              )}
            </div>
          ) : (
            /* Quiz mode - 手动选择资料 */
            <div className="card" style={{ marginBottom: 'var(--space-lg)' }}>
              {/* 区块小标签（批次 E8）：同上 */}
              <h2 className={styles.assessmentSectionLabel}>{t('assessment.materials')}</h2>
              {materialNotes.length === 0 ? (
                <p style={{ color: 'var(--color-text-tertiary)', fontSize: '0.875rem' }}>
                  {t('assessment.noMaterials')}
                </p>
              ) : (
                materialNotes.map((note) =>
                  renderNoteCard(note, selectedMaterials.includes(note.id), (checked) => {
                    setSelectedMaterials((prev) =>
                      checked ? [...prev, note.id] : prev.filter((id) => id !== note.id),
                    );
                  }),
                )
              )}
            </div>
          )}

          {!quizAssessment ? (
            <button className="btn btn-primary" onClick={handleGenerateQuiz} disabled={loading}>
              {loading ? t('assessment.generating') : t('assessment.generateQuestions')}
            </button>
          ) : (
            <>
              {/* Questions */}
              {(quizAssessment.quiz_questions || []).map((q, idx) => (
                <div key={idx} className={styles.quizQuestionCard}>
                  <div className={styles.quizQuestionText}>
                    <span className={styles.quizQuestionNumber}>{idx + 1}</span>
                    <div
                      style={{ flex: 1 }}
                      dangerouslySetInnerHTML={{ __html: renderMarkdown(q.question) }}
                    />
                  </div>
                  <textarea
                    value={answers[idx] || ''}
                    onChange={(e) => setAnswers((prev) => ({ ...prev, [idx]: e.target.value }))}
                    placeholder={t('assessment.answerPlaceholder')}
                    style={{ width: '100%', minHeight: '100px' }}
                  />
                </div>
              ))}

              {!quizResult ? (
                <button
                  className="btn btn-primary"
                  onClick={handleSubmitAnswers}
                  disabled={loading}
                >
                  {loading ? t('assessment.judging') : t('assessment.submitAnswer')}
                </button>
              ) : (
                <>
                  {/* Quiz judgment results */}
                  {(quizResult.quiz_answers || []).map((qa: QuizAnswerItem, idx: number) => (
                    <div key={idx} className={styles.quizQuestionCard}>
                      {/* 题目 */}
                      <div className={styles.quizQuestionText}>
                        <span className={styles.quizQuestionNumber}>{idx + 1}</span>
                        <div
                          style={{ flex: 1 }}
                          dangerouslySetInnerHTML={{
                            __html: renderMarkdown(
                              quizAssessment?.quiz_questions?.[idx]?.question || '',
                            ),
                          }}
                        />
                      </div>
                      {/* 用户答案回显 */}
                      {qa.answer && (
                        <div
                          style={{
                            marginTop: 'var(--space-sm)',
                            padding: 'var(--space-sm) var(--space-md)',
                            fontSize: '0.875rem',
                            borderLeft: '3px solid var(--color-text-tertiary)',
                            color: 'var(--color-text-secondary)',
                          }}
                        >
                          <strong style={{ color: 'var(--color-text-primary)' }}>
                            {t('assessment.yourAnswer')}
                          </strong>
                          <div dangerouslySetInnerHTML={{ __html: renderMarkdown(qa.answer) }} />
                        </div>
                      )}
                      {/* 评判结果 */}
                      <div
                        style={{
                          marginTop: 'var(--space-sm)',
                          fontSize: '0.875rem',
                          fontWeight: 600,
                          color: 'var(--color-text-secondary)',
                        }}
                      >
                        {t('assessment.judgment')}
                      </div>
                      {renderScoreBar(
                        t('assessment.scoreAccuracy'),
                        qa.judgment?.accuracy_score || 0,
                      )}
                      {renderScoreBar(
                        t('assessment.scoreCompleteness'),
                        qa.judgment?.completeness_score || 0,
                      )}
                      {renderScoreBar(t('assessment.scoreDepth'), qa.judgment?.depth_score || 0)}
                      {qa.judgment?.feedback && (
                        <div
                          style={{
                            marginTop: 'var(--space-sm)',
                            padding: 'var(--space-sm) var(--space-md)',
                            background: 'var(--color-accent-light)',
                            borderRadius: 'var(--radius-sm)',
                            fontSize: '0.875rem',
                            borderLeft: '3px solid var(--color-accent)',
                          }}
                        >
                          {qa.judgment.feedback}
                        </div>
                      )}
                    </div>
                  ))}
                  <div className={styles.scoreSummaryCard}>
                    <div className={styles.scoreSummaryNumber}>{quizResult.overall_score}</div>
                    <div className={styles.scoreSummaryLabel}>{t('assessment.scoreOverall')}</div>
                    {quizResult.suggestions && (
                      <div
                        style={{
                          fontSize: '0.875rem',
                          marginTop: 'var(--space-md)',
                          color: 'var(--color-text-secondary)',
                          textAlign: 'left',
                        }}
                        dangerouslySetInnerHTML={{ __html: renderMarkdown(quizResult.suggestions) }}
                      />
                    )}
                  </div>
                </>
              )}
            </>
          )}
        </>
      )}
    </div>
  );
}
