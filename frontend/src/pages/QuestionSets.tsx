/**
 * @file 问题集列表页面（visual-refactor-plan 批次 E5「题库 / 问题集」）
 * @description 展示当前用户所有问答题，按所属笔记分组，每组可折叠/展开。
 *
 * ## 本批抄了 Anki 三件里的哪几件
 *
 * 依据：`docs/visual-symbol-research.md` §C3「题库 / 问题集」行
 * （"只抄三件：可配置列 + 点列头排序（默认 4–6 列）、行背景三态高亮、
 * 把 FSRS 的 s/d/r 做成筛选维度；筛选用可点击 chip"）＋ 计划 §6 的 E5 行。
 *
 * | # | 计划原话 | 落在哪 | 说明 |
 * |---|---|---|---|
 * | 1 | 可配置列 + 点列头排序（默认 4–6 列） | `COLUMNS` + `visibleColumns` + `sort` + `<th aria-sort>` 里的排序 `<button>` | 默认显示 5 列（题目 / 题型 / 难度 / 创建时间 / 答案），「更新时间」默认关掉；**首屏不排序**（行序 = 接口顺序，理由见 `SortState` 的长注释），排序从第一次点列头开始 |
 * | 2 | 行背景三态高亮 | `ROW_STATE_CLASS` + `QuestionSets.module.css` 的 `.rowEasy/.rowMedium/.rowHard` | 三态 = **题目难度三档**（见下方"三态为什么是难度"） |
 * | 3 | 把 s / d / r 做成筛选维度 | ⚠️ **数据层没有这三个量，本批不臆造** —— 见 `FILTER_DIMENSIONS` 上方的长注释 | chip 机制（可点击 + `aria-pressed`）已经做成数据驱动的，后端一暴露就能补 |
 *
 * **不抄的**（研究文档明确点名的）：Anki 的搜索语法（`deck:X (is:due or tag:Y)`）、
 * 14 列全量信息密度、"Cards / Notes 双模式"。
 *
 * ## 为什么整页是一张表 + 每组一个 `<tbody>`（而不是每组一张表）
 *
 * `visual-design-spec.md` §6.3 明确"手风琴分组（`QuestionSets`）**保留**"，
 * 而本批又必须给出"点列头排序"。两者同时成立的最省做法是
 * **一个 `<table>`、每组一个 `<tbody>`**：列头只有一份 ⇒ 键盘用户 Tab 过
 * 5 个排序按钮，而不是 `5 × 笔记数` 个。每组一张表会把 Tab 停靠点按组数放大，
 * 那是拿可访问性换排版方便。
 *
 * ## 三态为什么是难度
 *
 * Anki 的三态是「旗标色 / 黄=暂缓 / 紫=已标记」。这三样在本项目**都不存在**：
 * `quiz_items`（`backend/app/models/quiz_item.py`）没有旗标 / 暂缓 / 标记字段，
 * 页面上也没有设置它们的入口 —— 照搬只会做出三个永远不出现的状态。
 * 于是三态落在数据里**唯一真实的三值维度**上：题目难度（easy / medium / hard）。
 *
 * ⚠️ 由此有一条硬约束：**「难度」列不可隐藏**（`COLUMNS` 里 `hideable: false`）。
 * 那一格里的中文徽章是行底色的**文字载体** —— 底色一旦成为唯一线索，
 * 色觉障碍用户就读不出行状态（本批验收要求原话："行三态高亮不能只靠背景色"）。
 */
import { Fragment, useMemo, useState, useRef } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { getQuestions, type QuizItem } from '../api/client';
import { QuestionEditor } from './questionsets/QuestionEditor';
import Icon from '../components/Icon';
import LoadingSpinner from '../components/LoadingSpinner';
import EmptyState from '../components/EmptyState';
import ErrorDisplay from '../components/ErrorDisplay';
// 页面标题（visual-refactor-plan 批次 C1）：字号本就 1.5rem，观感不变；
// 页头那一行（标题 + 题量计数）交给组件，窄屏换行随之进模块
import PageHeader from '../components/PageHeader';
import {
  questionTypeColors,
  difficultyColors,
  FALLBACK_CATEGORY_COLOR,
  useLabels,
} from '../utils/labels';
// 本页自己的外观（批次 E5）：表格 / 行三态 / 列头排序 / 「列」面板。
// 从模块取类名是因为它们只被这一个文件写出来（`css-convention.md` §4 判据 2）。
import styles from './QuestionSets.module.css';
import { useListScrollRestore } from '../hooks/useListScrollRestore';
import { useRememberListUrl } from '../hooks/useRememberListUrl';
import { useUrlPatch, useUrlState } from '../hooks/useUrlState';
import { useTranslation, type MessageKey } from '../i18n';

/**
 * 解析选择题的选项（`options` 在契约里是 `string | null` 且**可缺省**，
 * 见 `QuizItemResponse.options?: string | null` —— 三种空都当作"没有选项"）。
 */
function parseOptions(optionsStr: string | null | undefined): string[] {
  if (!optionsStr) return [];
  try {
    const parsed = JSON.parse(optionsStr);
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

interface NoteGroup {
  note_id: string;
  note_title: string;
  questions: QuizItem[];
}

/** 将题目按所属笔记分组（纯函数，模块级便于复用与测试） */
function groupByNote(
  questions: QuizItem[],
  t: (key: MessageKey, params?: Record<string, string | number>) => string,
): NoteGroup[] {
  const map = new Map<string, QuizItem[]>();
  for (const q of questions) {
    // `note_id` 自 2026-11-25 起是 `string | null`（契约 `QuizItemResponse.note_id`：
    // 物理删除笔记时题目保留、只断掉指向笔记的链）。分组键把 `null` 归一成 `''`：
    // 所有"原笔记已删除"的题目落进同一个分组，标题用后端给的 `note_title`。
    const noteId = q.note_id ?? '';
    const list = map.get(noteId) || [];
    list.push(q);
    map.set(noteId, list);
  }
  return Array.from(map.entries())
    .map(([noteId, questions]) => ({
      note_id: noteId,
      note_title: questions[0].note_title || t('questionSets.untitledNote'),
      questions,
    }))
    .sort((a, b) => {
      const aTime = a.questions[0]?.created_at ?? '';
      const bTime = b.questions[0]?.created_at ?? '';
      return bTime.localeCompare(aTime);
    });
}

/** 集合里加/删一个元素的纯函数（三个折叠/勾选状态共用一份） */
function toggleInSet<T>(set: Set<T>, value: T): Set<T> {
  const next = new Set(set);
  if (next.has(value)) {
    next.delete(value);
  } else {
    next.add(value);
  }
  return next;
}

// ═══════════════════════════════════════════════════════════════════════════
// 核心改动 ①：可配置列 + 点列头排序
// ═══════════════════════════════════════════════════════════════════════════

/** 可排序的列（= 排序键）。「答案」是操作列，没有可排的序，不在其中。 */
type SortKey = 'question' | 'question_type' | 'difficulty' | 'created_at' | 'updated_at';

/** 全部列 id */
type ColumnId = SortKey | 'detail';

/**
 * 列定义 —— **列清单的唯一数据源**。
 *
 * 可辨识联合（`sortable: true` 与 `sortable: false` 两支）：渲染层拿
 * `col.sortable` 一判，`col.id` 就窄化成 `SortKey`，排序函数收不到 `'detail'`。
 *
 * `hideable` / `defaultVisible` 是两件事：
 * - `hideable: false`（题目、难度）—— 见文件头"三态为什么是难度"；
 *   题目列不可隐藏是因为它就是这一行的身份，没有它整张表只剩徽章。
 * - 默认显示 5 列，落在计划要求的"默认 4–6 列"区间里。
 */
type ColumnDef =
  | {
      id: SortKey;
      /** 文案**键名**（不是文案本身）—— 模块级常量拿不到 hook，见 `utils/labels.ts` 的说明 */
      labelKey: MessageKey;
      sortable: true;
      hideable: boolean;
      defaultVisible: boolean;
    }
  | {
      id: 'detail';
      labelKey: MessageKey;
      sortable: false;
      hideable: boolean;
      defaultVisible: boolean;
    };

const COLUMNS: ColumnDef[] = [
  {
    id: 'question',
    labelKey: 'questionSets.colQuestion',
    sortable: true,
    hideable: false,
    defaultVisible: true,
  },
  {
    id: 'question_type',
    labelKey: 'questionSets.colQuestionType',
    sortable: true,
    hideable: true,
    defaultVisible: true,
  },
  {
    id: 'difficulty',
    labelKey: 'questionSets.colDifficulty',
    sortable: true,
    hideable: false,
    defaultVisible: true,
  },
  {
    id: 'created_at',
    labelKey: 'questionSets.colCreatedAt',
    sortable: true,
    hideable: true,
    defaultVisible: true,
  },
  // 默认关着：它是"列真的可配置"的证据，也避免默认视图塞进 6 列
  {
    id: 'updated_at',
    labelKey: 'questionSets.colUpdatedAt',
    sortable: true,
    hideable: true,
    defaultVisible: false,
  },
  {
    id: 'detail',
    labelKey: 'questionSets.colAnswer',
    sortable: false,
    hideable: true,
    defaultVisible: true,
  },
];

/**
 * 排序状态 ⇄ URL 参数（`sort=created_at:desc`）
 *
 * ## 为什么要解析而不是直接 `as`
 *
 * URL 是**用户可编辑的**：`?sort=bogus:up` 或 `?sort=created_at:sideways`
 * 直接断言成 `SortState` 会让 `sortQuestions` 拿着不存在的列去取值，
 * 表现为"点了排序没反应"甚至运行时错误。所以未知的键与方向**一律当作不排序**
 * —— 与"缺省参数 = 不排序"同一个语义，不需要额外提示。
 *
 * 返回 `null` 表示"不排序"（与 `SortState` 的定义一致）。
 */
function parseSortParam(raw: string): SortState {
  if (!raw) return null;
  const [key, direction] = raw.split(':');
  const keys: SortKey[] = ['question', 'question_type', 'difficulty', 'created_at', 'updated_at'];
  if (!keys.includes(key as SortKey)) return null;
  if (direction !== 'asc' && direction !== 'desc') return null;
  return { key: key as SortKey, direction };
}
type SortDirection = 'asc' | 'desc';

/**
 * 排序状态。`null` = **客户端没有排序**，行序就是接口给它的顺序。
 *
 * ## 为什么默认是 `null`，而不是"按创建时间降序"（接口自己就是那样排的）
 *
 * 本批执行前逐条核过 `e2e/a11y.spec.ts` 的 `question-sets` 场景（1883-1920 行）：
 * 它点 `getByRole('button', { name: '显示答案' }).first()`，然后断言
 * `答案：浮充长期恒压补偿自放电，均充短时升压校正` 可见 —— 那句话是**第二条**桩数据
 * （`qi-1`）的答案。
 *
 * 而桩（`e2e/a11y-fixtures.ts` 的 `QUIZ_ITEMS`，T0 = 01-05 / T1 = 01-06）是**按数组
 * 原序返回**的、并不重排（真实后端才有 `order_by(created_at desc)`，
 * 见 `backend/app/api/understanding.py:835`）。改动前这一页不做任何客户端排序，
 * 于是 `.first()` 命中 `qi-1`。**客户端一上来就按 created_at 降序重排，`.first()`
 * 会指到 `qi-2`（答案是"均充"）** —— 那条既有断言会变成"找不到那句话"而变红，
 * 且失败信息指向的是答案文字，不是排序，极难归因。
 *
 * 默认不排序同时让"首屏行序与改动前逐行一致"这件事**不依赖桩怎么构造**：
 * 换个后端、换个桩顺序，行序照样跟着接口走。排序从**第一次点列头**开始生效。
 */
type SortState = { key: SortKey; direction: SortDirection } | null;

/**
 * **非空**的排序状态。
 *
 * 比较器只在"确实要排序"时才被调用（`sortQuestions` 在 `null` 时原样返回），
 * 所以它收的是这个类型而不是 `SortState` —— 否则函数体里每取一次 `sort.key`
 * 都要先窄化一遍。调用点那一步 `const active = sort` 已经把 `null` 排除掉了。
 *
 * ⚠️ 这个别名是补出来的：`npm run build`（`tsc`）报了两处
 * `TS18047: 'sort' is possibly 'null'`。**单测与 lint 都看不见它** ——
 * `vitest` 走 esbuild 只剥类型不做检查，`eslint` 也不做收窄分析。
 * 也就是说"改了前端要跑 build"这条门禁在这里是真的兜住了东西。
 */
type ActiveSort = NonNullable<SortState>;

/**
 * 初始排序状态：不排序（理由见 `SortState` 的长注释）
 *
 * 2026-11-10 起排序存进 URL（`sort=key:dir`）：**缺省即不排序**，
 * 这个常量不再被引用，语义由 `parseSortParam('') → null` 承担。
 */

/** 换一列时的初始方向：时间列"最新在前"，其余升序（显式查表，写错 tsc 报错） */
const INITIAL_DIRECTION: Record<SortKey, SortDirection> = {
  question: 'asc',
  question_type: 'asc',
  difficulty: 'asc',
  created_at: 'desc',
  updated_at: 'desc',
};

/** 排序方向 → `aria-sort` 的取值（读屏靠它播报"升序还是降序"） */
const ARIA_SORT: Record<SortDirection, 'ascending' | 'descending'> = {
  asc: 'ascending',
  desc: 'descending',
};

/** 排序指示箭头的模块类（`chevron` 复用；`idle` = 该列没被选中） */
const SORT_ICON_CLASS: Record<'idle' | SortDirection, string> = {
  idle: styles.sortIcon,
  asc: `${styles.sortIcon} ${styles.sortIconActiveAsc}`,
  desc: `${styles.sortIcon} ${styles.sortIconActive}`,
};

/** 题型/难度的枚举次序（排序用）。未知值排到最后，不参与"谁大谁小"的猜测。 */
const QUESTION_TYPE_RANK: Record<string, number> = {
  choice: 0,
  fill_blank: 1,
  short_answer: 2,
};

const DIFFICULTY_RANK: Record<string, number> = {
  easy: 0,
  medium: 1,
  hard: 2,
};

const UNKNOWN_RANK = Number.MAX_SAFE_INTEGER;

function rankOf(ranks: Record<string, number>, value: string): number {
  return ranks[value] ?? UNKNOWN_RANK;
}

/** ISO 时间串 → 毫秒；解析不出来当 0（这一列仍然可排，只是排在一起） */
function timeOf(value: string): number {
  const ts = Date.parse(value);
  return Number.isNaN(ts) ? 0 : ts;
}

/**
 * 题目比较器。
 *
 * ⚠️ 平局用 `id` 兜底（**升序、不随排序方向翻转**）：`Array.prototype.sort`
 * 虽然稳定，但"稳定"只承诺不改动**输入顺序**，而输入来自分页循环
 * （见下面 `fetchQuestions` 的说明）—— 跨页的先后本身没有承诺。
 * 没有这层兜底，"点两次列头回到原顺序"这句话就不成立。
 */
function compareQuestions(a: QuizItem, b: QuizItem, sort: ActiveSort): number {
  const direction = sort.direction === 'asc' ? 1 : -1;
  let diff = 0;
  switch (sort.key) {
    case 'question':
      diff = a.question.localeCompare(b.question);
      break;
    case 'question_type':
      diff =
        rankOf(QUESTION_TYPE_RANK, a.question_type) - rankOf(QUESTION_TYPE_RANK, b.question_type);
      break;
    case 'difficulty':
      diff = rankOf(DIFFICULTY_RANK, a.difficulty) - rankOf(DIFFICULTY_RANK, b.difficulty);
      break;
    case 'updated_at':
      diff = timeOf(a.updated_at) - timeOf(b.updated_at);
      break;
    case 'created_at':
      diff = timeOf(a.created_at) - timeOf(b.created_at);
      break;
  }
  if (diff === 0) return a.id.localeCompare(b.id);
  return diff * direction;
}

/** 排序后的副本（不改动 `groups` 里的原数组）；`sort === null` 时**原样返回** */
function sortQuestions(questions: QuizItem[], sort: SortState): QuizItem[] {
  if (sort === null) return questions;
  // 先落成 const 再进闭包：TS 不会把"参数非空"的窄化带进回调
  const active = sort;
  return [...questions].sort((a, b) => compareQuestions(a, b, active));
}

/** 排序按钮的箭头状态（`aria-sort` 负责含义，箭头只是外观） */
function sortIconState(key: SortKey, sort: SortState): 'idle' | SortDirection {
  if (sort === null || sort.key !== key) return 'idle';
  return sort.direction;
}

/**
 * 列头当前的 `aria-sort`。
 *
 * 不可排序的列返回 `undefined` ⇒ React 不写这个属性（"答案"是操作列）；
 * 可排序但当前没排到它 ⇒ `'none'`（ARIA 的语义就是"这一列不是排序依据"，
 * 不是"这一列不能排"）。
 */
function ariaSortOf(
  sortKey: SortKey | null,
  sort: SortState,
): 'ascending' | 'descending' | 'none' | undefined {
  if (sortKey === null) return undefined;
  if (sort === null || sort.key !== sortKey) return 'none';
  return ARIA_SORT[sort.direction];
}

/**
 * 排序按钮的 `aria-label`。
 *
 * 要求原话是"要能听到**当前按哪一列排序、升序还是降序**"。`<th aria-sort>`
 * 是标准机制，但用户 Tab 到的是里面的 `<button>`，浏览器不保证这时会念
 * 外层 `th` 的属性，所以把状态再写进按钮的可访问名里。
 *
 * ⚠️ 名字必须**以可见文字开头**（WCAG 2.5.3 Label in Name：语音输入的
 * 用户念的是屏幕上那几个字）。所以是 `${label}，当前升序…` 而不是反过来。
 */
function sortButtonLabel(
  key: SortKey,
  label: string,
  sort: SortState,
  t: (key: MessageKey, params?: Record<string, string | number>) => string,
): string {
  if (sort === null || sort.key !== key) return t('questionSets.sortIdle', { label });
  return sort.direction === 'asc'
    ? t('questionSets.sortAsc', { label })
    : t('questionSets.sortDesc', { label });
}

// ═══════════════════════════════════════════════════════════════════════════
// 核心改动 ②：行背景三态高亮
// ═══════════════════════════════════════════════════════════════════════════

/**
 * 难度 → 行状态类（**显式查表**：动态拼类名在 CSS Modules 下必然静默失效）。
 *
 * 底色一律用 `base.css` 已有的 `--color-*-light`（10% 叠白），
 * 与同一行里那枚难度徽章同色系 —— 底色是**冗余编码**，徽章才是文字载体。
 */
const ROW_STATE_CLASS: Record<string, string> = {
  easy: styles.rowEasy,
  medium: styles.rowMedium,
  hard: styles.rowHard,
};

// ═══════════════════════════════════════════════════════════════════════════
// 核心改动 ③：筛选维度（chip）
// ═══════════════════════════════════════════════════════════════════════════

type FilterId = 'question_type' | 'difficulty';

type FilterState = Record<FilterId, string>;

/**
 * 筛选的默认值（两个维度都是「全部」）
 *
 * 2026-11-10 起筛选存进 URL（`type=` / `diff=`）：**缺省即默认值**，
 * 这个常量不再被引用，语义由 `useUrlState('type', 'all')` 的默认参数承担。
 */

interface FilterDimension {
  id: FilterId;
  labelKey: MessageKey;
  options: { value: string; labelKey: MessageKey }[];
  /** 取这一维度在题目上的值（`'all'` 由 `filters[id] === 'all'` 单独判定） */
  valueOf: (item: QuizItem) => string;
}

const ALL_OPTION: { value: string; labelKey: MessageKey } = {
  value: 'all',
  labelKey: 'questionSets.filterAll',
};

/**
 * 筛选维度表 —— **渲染层是数据驱动的**：一个 `options` 列表 + 一个 `valueOf`，
 * chip 的渲染、`aria-pressed`、过滤逻辑都只读这张表。
 *
 * ## ⚠️ 计划里的第三条（s / d / r）为什么**不在**这张表里
 *
 * 逐层核过（2026-09-24），三个量在**这一页的数据链路上一个都没有**：
 *
 * | 想抄的东西 | 实测 |
 * |---|---|
 * | 前端类型 `QuizItem` | `api/qa.ts:28` = `Schema<'QuizItemResponse'>`；字段表见 `api/generated/schema.ts:5858-5896`，只有 `question_type` / `difficulty`（`DifficultyLevel`：easy/medium/hard）/ `created_at` / `updated_at` / `note_id` / `note_title` / `card_id` / `answer` / `explanation` / `options` / `metadata_` |
 * | 后端响应模型 | `backend/app/schemas/knowledge.py:60-77` 同样只有这些字段；`GET /api/understanding/questions` 是 `QuizItemResponse.model_validate(quiz)` 直出（`backend/app/api/understanding.py:806-854`） |
 * | FSRS 的 s / d | 确实存在，但在**另一张表**上：`review_states.stability` / `review_states.difficulty`（`backend/app/models/review_state.py:119-120`），键是**卡片**不是题目，且没有任何题目列表响应暴露它 |
 * | FSRS 的 r（可提取性） | 服务端按 S/D 实时算的量；全前端 grep `retrievability` 只有 1 处注释（`api/review.ts:235`），**没有任何响应字段** |
 * | 题目自己的调度列 | `quiz_items` 有 `interval` / `repetition` / `easiness_factor` / `next_review_at` / `last_reviewed_at` / `review_count`（`backend/app/models/quiz_item.py:107-123`），但**全都不在** `QuizItemResponse` 里 ⇒ 前端拿不到 |
 *
 * 所以本批**不臆造**这三个维度：编一个"记忆强度 ≥ 3 天"的筛选项、底下接的是
 * 题目难度或空数组，比不做更糟 —— 用户会以为自己筛的是记忆状态。
 *
 * **处置**：机制做真、维度做假不得。后端一旦在 `QuizItemResponse` 上暴露
 * s / d / r（或本页改用一个带调度状态的列表接口），往下面这张表里补三项即可，
 * 渲染层（chip + `aria-pressed` + `filterQuestions`）一行都不用动。
 *
 * ⚠️ 另一条容易混的：本表里的 `difficulty` 是**题目本身的难度**（出题时由模型
 * 给的三档），**不是** FSRS 的 D（1–10 浮点，存在 `review_states` 上）。
 * 两者同名不同物，不能互相顶替 —— 这也是"d 已经有了"这句话不成立的原因。
 */
const FILTER_DIMENSIONS: FilterDimension[] = [
  {
    id: 'question_type',
    labelKey: 'questionSets.dimensionType',
    options: [
      ALL_OPTION,
      { value: 'choice', labelKey: 'questionSets.typeChoice' },
      { value: 'fill_blank', labelKey: 'questionSets.typeFillBlank' },
      { value: 'short_answer', labelKey: 'questionSets.typeShortAnswer' },
    ],
    valueOf: (q) => q.question_type,
  },
  {
    id: 'difficulty',
    labelKey: 'questionSets.dimensionDifficulty',
    options: [
      ALL_OPTION,
      { value: 'easy', labelKey: 'questionSets.difficultyEasy' },
      { value: 'medium', labelKey: 'questionSets.difficultyMedium' },
      { value: 'hard', labelKey: 'questionSets.difficultyHard' },
    ],
    valueOf: (q) => q.difficulty,
  },
];

/** 「列」面板的 id —— `aria-controls` 要指向一个**真的存在**的元素（见下方 `hidden`） */
const COLUMN_PANEL_ID = 'questions-column-panel';

/** 时间列的显示格式（手写而不是 `toLocaleString`：不受运行环境 ICU / 时区数据影响） */
function formatTime(value: string): string {
  const ts = Date.parse(value);
  if (Number.isNaN(ts)) return '—';
  const d = new Date(ts);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/**
 * 题目集查询的 key 前缀（迁移 5.2 / C1）
 *
 * 完整 key 是 `[...QUESTION_SETS_QUERY_KEY, { noteId, keyword }]` ——
 * 两个筛选维度都必须在 key 里，否则切笔记/改关键词会**显示上一份数据**且不报错。
 */
export const QUESTION_SETS_QUERY_KEY = ['questionSets'] as const;

/**
 * 取回某个笔记（或全部）的题目，**全部分页**（迁移 5.2 / C1）
 *
 * 这段逻辑从组件内的 `fetchQuestions` **整段搬出来**，只把 `setState`
 * 换成 `return` —— 其余一行未改，连注释一并保留：它们解释的是
 * "为什么页大小是 1000""为什么要有三道终止兜底"，与代码同等重要。
 *
 * 后端 `page_size` 上限 2026-10-21 由 100 放宽到 1000（见
 * `backend/app/api/understanding.py` 的同名说明）。
 *
 * ## 2026-10-21：由「逐页串行」改为「少页 + 有界并发」
 *
 * 实测该用户 **3367 道题**。原实现 page_size=100 且逐页 `await`：
 * **34 次往返全串行**，页面停在「加载中…」约 4.8 秒。
 *
 * 关键观察：
 *   ① 瓶颈是**往返次数**，不是数据量（单页约 78 KB，全量约 2.6 MB）；
 *   ② 后端是**单进程 uvicorn + SQLite**，并发只重叠网络往返，
 *      服务端仍近乎串行 —— 所以只并发不改页大小，收益有限。
 * 因此两件事一起做：页大小 100 → 1000（34 次 → 4 次），再并发取。
 *
 * 终止条件仍保留多重兜底（见 docs/overhaul-plan.md §2.8 F-3）：
 * 原实现只写 `while (allItems.length < totalCount)`，一旦后端返回的
 * total 与可返回条数不一致（分页越界、软删过滤口径不同、并发写入等），
 * 这个循环**永远不会结束**，会持续向后端发请求并把页面卡在 loading。
 * 现在有"最大页数""空页即停""按 total 推算页数"三道。
 *
 * @returns 已按 id 去重的题目列表；截断时只含实际取到的那些
 */
async function loadQuestionSets(
  noteId: string | undefined,
  keyword: string | undefined,
  signal?: AbortSignal,
): Promise<QuizItem[]> {
  const MAX_PAGES = 100;
  const PAGE_SIZE = 1000;
  const CONCURRENCY = 4;

  // 第 1 页：既取数据，也取 total（它决定还要取几页）
  const first = await getQuestions(1, PAGE_SIZE, noteId, keyword, { signal });
  const firstItems = first.items || [];
  const totalCount = first.total ?? firstItems.length;

  const allItems: QuizItem[] = [...firstItems];
  let truncated = false;

  // 空页说明已经取完（后端 total 可能不准），不再继续
  if (firstItems.length > 0 && firstItems.length < totalCount) {
    const neededPages = Math.ceil(totalCount / PAGE_SIZE);
    const lastPage = Math.min(neededPages, MAX_PAGES);
    truncated = neededPages > MAX_PAGES;

    const remaining: number[] = [];
    for (let p = 2; p <= lastPage; p++) remaining.push(p);

    for (let i = 0; i < remaining.length; i += CONCURRENCY) {
      const batch = remaining.slice(i, i + CONCURRENCY);
      const results = await Promise.all(
        batch.map((p) => getQuestions(p, PAGE_SIZE, noteId, keyword, { signal })),
      );
      for (const r of results) allItems.push(...(r.items || []));
      // 这一批里有空页 → 后面也不会有数据了，提前收工
      if (results.some((r) => (r.items || []).length === 0)) break;
    }
  }

  if (truncated) {
    console.warn(
      `[QuestionSets] 分页达到上限 ${MAX_PAGES} 页，已加载 ${allItems.length}/${totalCount} 条`,
    );
  }

  // 并发取页时若中途有写入，页边界可能重叠 —— 按 id 去重兜底
  const seen = new Set<string>();
  return allItems.filter((item) => {
    if (seen.has(item.id)) return false;
    seen.add(item.id);
    return true;
  });
}

export default function QuestionSets() {
  const { t } = useTranslation();
  const { questionTypeLabels, difficultyLabels } = useLabels();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const queryClient = useQueryClient();
  /**
   * 分组展开态（迁移 5.2 / C1）
   *
   * 与改动前的语义**逐字同义**："每次数据变化后全展开"。
   * 做法是把展开态**绑定到当前数据的签名**上（见文件头第 3 点）——
   * 签名不一致就退回"全展开"，因此不需要任何 effect。
   */
  const [expandedState, setExpandedState] = useState<{
    sig: string;
    ids: Set<string>;
  } | null>(null);
  /**
   * 搜索词 / 筛选 / 排序 —— **全部挂在 URL 上**（2026-11-10）
   *
   * ## 为什么这一页也需要
   *
   * 每组的「查看笔记」会 `navigate('/notes/{id}')`（见下方渲染处的按钮），
   * 用户回原文核一道题再返回时，本页会**重新挂载**：搜索被清空、题型/难度回到
   * 「全部」、排序回到接口顺序 —— 于是要在几千道题里重新筛一遍。
   * 挂到 URL 后，"返回到同一个 URL"就是回到同一个视图。
   *
   * ## 参数约定（默认值一律不落进 URL）
   *
   * | 参数 | 含义 | 默认（缺省即此值） |
   * |---|---|---|
   * | `kw` | 搜索词 | 空 |
   * | `type` | 题型筛选 | `all` |
   * | `diff` | 难度筛选 | `all` |
   * | `sort` | 排序，形如 `created_at:desc` | 不排序 |
   *
   * ⚠️ `note_id` 早就在 URL 上（本页的"只显示某篇笔记的题"入口），本次不动。
   * 列显隐（`visibleColumns`）**刻意不进 URL**：它是跨会话的个人偏好，
   * 塞进 URL 会让每个分享链接都带着别人的列设置。
   */
  const [searchKeyword] = useUrlState('kw', '');
  const [typeParam] = useUrlState('type', 'all');
  const [diffParam] = useUrlState('diff', 'all');
  const [sortParam] = useUrlState('sort', '');
  /** 多个筛选项**一次**写进 URL（`setSearchParams` 连调会互相覆盖，见 `useUrlPatch`） */
  const patchUrl = useUrlPatch();
  const filters: FilterState = { question_type: typeParam, difficulty: diffParam };
  const sort: SortState = parseSortParam(sortParam);
  /**
   * 正在行内编辑的题目 id（`null` = 没有在编辑）。
   *
   * 用**单个 id** 而不是每行一个布尔：同时编辑两道题既没有意义，
   * 又会让"保存后该刷新什么"变复杂。展开题目会自动退出编辑态（见下）。
   */
  const [editingId, setEditingId] = useState<string | null>(null);
  // ── 批次 E5 新增的四个状态 ──
  const [visibleColumns, setVisibleColumns] = useState<Set<ColumnId>>(
    () => new Set(COLUMNS.filter((col) => col.defaultVisible).map((col) => col.id)),
  );
  const [columnsOpen, setColumnsOpen] = useState(false);
  // 答案展开态从「每张卡片自己一个 useState」提到页面级：展开后的答案是
  // 表格里**独立的一行**（`<tr>` 不能藏在另一行里面），它必须由页面决定渲染与否。
  const [expandedAnswers, setExpandedAnswers] = useState<Set<string>>(new Set());
  const searchTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const noteId = searchParams.get('note_id') || undefined;
  /** 滚动位置恢复（2026-11-10）：从题目详情/学习页后退回来时停在原处 */
  /** 离开本页时记住完整 URL：详情页返回时连筛选一起带回来（见 hooks/useRememberListUrl） */
  useRememberListUrl('questions');
  //
  // 键里带上筛选/排序：换一组筛选就是另一份列表，旧 Y 对不上（与笔记/卡片页同一口径）
  useListScrollRestore(['questions', noteId ?? 'all', typeParam, diffParam, sortParam].join(':'));

  /**
   * 题目集（迁移 5.2 / C1，2026-10-22）
   *
   * ## 取数主体搬去了组件外的 `loadQuestionSets`
   *
   * 它包含"少页 + 有界并发 + 三道终止兜底 + 按 id 去重"整段逻辑 ——
   * **一行没改**。那段是为"真库 3367 道题、34 次串行往返约 4.8 秒"写的性能修复
   * （见 `backend/app/api/understanding.py` 的同名说明），改动它等于改掉
   * 那次的实测结论。
   *
   * ## `groups` 为什么在渲染期算而不是在 queryFn 里算
   *
   * 改动前 `t` 在 `useCallback` 依赖里 ⇒ **切语言会重新取一次数**，
   * 只为了换分组标签的文案。现在分组由 `useMemo` 在渲染期算，
   * 切语言立刻反映、且不再多打一次请求（输出逐字相同）。
   */
  const {
    data: rawItems = [],
    isLoading: loading,
    error: queryError,
    refetch,
  } = useQuery({
    queryKey: [...QUESTION_SETS_QUERY_KEY, { noteId, keyword: searchKeyword || undefined }],
    queryFn: ({ signal }) => loadQuestionSets(noteId, searchKeyword || undefined, signal),
  });

  const error = queryError
    ? queryError instanceof Error
      ? queryError.message
      : t('shared.loadFailed')
    : '';

  /** 按笔记分组（渲染期算，见上方说明） */
  const groups = useMemo(() => groupByNote(rawItems, t), [rawItems, t]);

  /**
   * 总数（`truncated` 时以去重后的条数为准 —— 与改动前那句
   * `setTotal(truncated ? deduped.length : totalCount)` 同义）
   *
   * `loadQuestionSets` 返回的就是"已去重、已按 truncated 修正过"的列表，
   * 所以这里直接用它的长度：截断时它等于"实际加载到的条数"，
   * 未截断时它等于后端的 total（因为全部页都取到了）。
   */
  const total = rawItems.length;

  /**
   * 展开态：签名一致才用用户的手动选择，否则退回"全展开"
   * （与改动前"每次取数完成后全展开"逐字同义，见文件头第 3 点）
   */
  const groupsSignature = groups.map((g) => g.note_id).join('|');
  const expandedNotes =
    expandedState?.sig === groupsSignature
      ? expandedState.ids
      : new Set(groups.map((g) => g.note_id));

  /**
   * 把编辑后的题目替换进本地状态（B5）
   *
   * ## 为什么"替换一行"而不是重拉整页
   *
   * 这个页面为了"按笔记分组"必须把题目**全部取回**（真库 3367 道题、
   * 4 次请求 —— 见 `get_all_questions` 的说明）。改一道题就重拉全部，
   * 代价与收益完全不成比例。
   *
   * ## 为什么删除走重拉、编辑不走
   *
   * 编辑不改变"有哪些题"，所以替换行就够了；删除会让**总数**变化
   * （`total`、分组头计数、分组是否为空），逐处手改这些计数只会多几个
   * 能出错的点。删除是低频动作，重拉一次最稳妥。
   */
  function replaceQuestion(updated: QuizItem) {
    // 迁移 5.2 / C1：改写的是 **query 缓存里的原始列表** —— `groups` 是渲染期
    // 从它派生出来的，改派生结果会在下一次重取时被冲掉。
    queryClient.setQueryData<QuizItem[]>(
      [...QUESTION_SETS_QUERY_KEY, { noteId, keyword: searchKeyword || undefined }],
      (prev) => (prev ?? []).map((q) => (q.id === updated.id ? updated : q)),
    );
  }

  function handleSearchChange(value: string) {
    if (searchTimerRef.current) clearTimeout(searchTimerRef.current);
    searchTimerRef.current = setTimeout(() => {
      patchUrl({ kw: value });
    }, 300);
  }

  function toggleGroup(noteId: string) {
    // 手动折叠要把**当前签名**一起写进去，否则下一次渲染会被判成"数据变了"
    // 而退回全展开 —— 表现是"点了折叠没反应"。
    setExpandedState({ sig: groupsSignature, ids: toggleInSet(expandedNotes, noteId) });
  }

  function toggleAnswer(questionId: string) {
    setExpandedAnswers((prev) => toggleInSet(prev, questionId));
  }

  function toggleColumn(columnId: ColumnId) {
    setVisibleColumns((prev) => toggleInSet(prev, columnId));
  }

  /**
   * 设置某一筛选维度的取值（写进 URL）
   *
   * 两个维度是**两个 URL 参数**，所以一次 `patchUrl` 里只动其中一个 ——
   * 另一个原样留着（`useUrlPatch` 只改你点名的键）。
   */
  function setFilter(dimensionId: FilterId, value: string) {
    const key = dimensionId === 'question_type' ? 'type' : 'diff';
    patchUrl({ [key]: value === 'all' ? '' : value });
  }

  /**
   * 点列头：同一列再点就翻方向；换一列用 `INITIAL_DIRECTION` 的初始方向。
   *
   * 没有"第三次点回不排序"那一档：初始态已经是不排序（见 `SortState`），
   * 再引入一个三态循环只会让"这一列现在是什么状态"多一种要解释的情况。
   */
  function toggleSort(key: SortKey) {
    const next: ActiveSort =
      sort !== null && sort.key === key
        ? { key, direction: sort.direction === 'asc' ? 'desc' : 'asc' }
        : { key, direction: INITIAL_DIRECTION[key] };
    patchUrl({ sort: `${next.key}:${next.direction}` });
  }

  function filterQuestions(questions: QuizItem[]): QuizItem[] {
    return questions.filter((q) =>
      FILTER_DIMENSIONS.every((dimension) => {
        const active = filters[dimension.id];
        return active === 'all' || dimension.valueOf(q) === active;
      }),
    );
  }

  const visibleColumnList = COLUMNS.filter((col) => visibleColumns.has(col.id));
  const columnCount = visibleColumnList.length;
  const filterActive = FILTER_DIMENSIONS.some((dimension) => filters[dimension.id] !== 'all');
  const totalFiltered = groups.reduce((sum, g) => sum + filterQuestions(g.questions).length, 0);

  return (
    <div className="page-enter">
      <PageHeader
        title={t('questionSets.title')}
        spacing="md"
        actions={
          <>
            {/* C18：与知识卡片互链——同一批理解结果的记忆面 */}
            <button
              className="btn"
              style={{ fontSize: '0.8rem', padding: '4px 12px' }}
              onClick={() => navigate('/cards')}
              title={t('questionSets.crossLinkCardsHint')}
            >
              {t('questionSets.crossLinkCards')}
            </button>
            <span className={styles.totalText}>
              {t('questionSets.totalCount', { count: total })}
              {filterActive ? t('questionSets.totalFiltered', { count: totalFiltered }) : ''}
            </span>
          </>
        }
      />

      {/* 搜索栏 —— 批次 B3：补放大镜（此前只有 NotesList 那一处有图形） */}
      <div style={{ position: 'relative', marginBottom: 'var(--space-md)' }}>
        {/* 放大镜把左内边距吃掉 34px：图标 16px + 左 10px + 与文字留 8px。
            绝对定位 + `pointer-events: none`，所以它不会挡住输入框的点击 */}
        <Icon
          name="search"
          size={16}
          style={{
            position: 'absolute',
            left: 10,
            top: '50%',
            transform: 'translateY(-50%)',
            color: 'var(--color-text-tertiary)',
            pointerEvents: 'none',
          }}
        />
        <input
          type="text"
          placeholder={t('questionSets.searchPlaceholder')}
          onChange={(e) => handleSearchChange(e.target.value)}
          /**
           * `defaultValue`（而不是 `value`）：输入框保持非受控 —— 打字不必等
           * 300ms 防抖才回显；而页面从笔记详情返回时**会重新挂载**，那时
           * `defaultValue` 取的是 URL 里的 `kw`，所以"返回后搜索框还是那个词"成立。
           */
          defaultValue={searchKeyword}
          style={{
            width: '100%',
            padding: '8px 12px',
            paddingLeft: 34,
            border: '1px solid var(--color-border)',
            borderRadius: '8px',
            fontSize: 'var(--text-base)',
            background: 'var(--color-bg)',
            color: 'var(--color-text)',
            boxSizing: 'border-box',
          }}
        />
      </div>

      {/* 筛选栏 —— 批次 E5：两串药丸改成**数据驱动的筛选维度**。
          每个 chip 是 `<button aria-pressed>`（此前只有颜色差别：`filter-pill-active`
          给的是底色 + 金色下划线，读屏用户听不出"选中了没有"）。 */}
      <div
        style={{
          display: 'flex',
          gap: 'var(--space-sm)',
          marginBottom: 'var(--space-lg)',
          flexWrap: 'wrap',
          alignItems: 'center',
        }}
      >
        {/* 批次 B3：筛选区补漏斗图标 —— 这一栏此前是两串纯文字药丸，
            没有任何"这是在筛选"的视觉线索 */}
        <Icon
          name="filter"
          size={16}
          style={{ color: 'var(--color-text-secondary)', flexShrink: 0 }}
        />
        {FILTER_DIMENSIONS.map((dimension) => (
          <div
            key={dimension.id}
            role="group"
            aria-label={t('questionSets.filterBy', { label: t(dimension.labelKey) })}
            style={{ display: 'flex', alignItems: 'center', gap: '4px' }}
          >
            <span style={{ fontSize: 'var(--text-sm)', color: 'var(--color-text-secondary)' }}>
              {t(dimension.labelKey)}：
            </span>
            {dimension.options.map((opt) => {
              const pressed = filters[dimension.id] === opt.value;
              return (
                <button
                  key={opt.value}
                  type="button"
                  className={`filter-pill ${pressed ? 'filter-pill-active' : ''}`}
                  aria-pressed={pressed}
                  onClick={() => setFilter(dimension.id, opt.value)}
                >
                  {t(opt.labelKey)}
                </button>
              );
            })}
          </div>
        ))}
      </div>

      {loading ? (
        <LoadingSpinner />
      ) : error ? (
        <ErrorDisplay message={error} onRetry={() => refetch()} />
      ) : groups.length === 0 ? (
        <EmptyState message={t('questionSets.empty')} description={t('questionSets.emptyHint')} />
      ) : totalFiltered === 0 ? (
        // 此前这一支渲染的是"一个只剩筛选栏的空页面"（分组全被过滤掉、逐个 return null）。
        // 表格化之后那个空壳更刺眼：列头还在、下面一行都没有。
        <EmptyState
          message={t('questionSets.noMatch')}
          description={t('questionSets.noMatchHint')}
        />
      ) : (
        <>
          {/* 工具条：「列」面板的开关 + 排序可发现性提示。
              开关用全局 `.filter-pill`（本页已有的控件语言），不新造全局类。 */}
          <div className={styles.toolbar}>
            <button
              type="button"
              className="filter-pill"
              aria-expanded={columnsOpen}
              aria-controls={COLUMN_PANEL_ID}
              onClick={() => setColumnsOpen((open) => !open)}
            >
              {t('questionSets.columnsCount', { shown: columnCount, total: COLUMNS.length })}
            </button>
            <span className={styles.toolbarHint}>{t('questionSets.columnsHint')}</span>
          </div>

          {/* 「列」面板：**常驻 DOM、用 `hidden` 属性开合**。
              不用条件渲染是因为 `aria-controls` 指向一个不存在的 id 时，
              axe 的 `aria-valid-attr-value` 会报"IDREF 指向的节点不在文档里"。
              `hidden` 在 CSS 里要显式压掉 `display: flex`（见模块里 `.columnsPanel[hidden]`）。 */}
          <div id={COLUMN_PANEL_ID} className={styles.columnsPanel} hidden={!columnsOpen}>
            <span className={styles.columnsPanelTitle}>{t('questionSets.columnsPanel')}</span>
            {COLUMNS.filter((col) => col.hideable).map((col) => (
              <label key={col.id} className={styles.columnOption}>
                <input
                  type="checkbox"
                  checked={visibleColumns.has(col.id)}
                  onChange={() => toggleColumn(col.id)}
                />
                {t(col.labelKey)}
              </label>
            ))}
            <p className={styles.columnsHint}>{t('questionSets.columnsFixedNote')}</p>
          </div>

          <div className={styles.tableScroll}>
            <table className={styles.table} aria-label={t('questionSets.tableLabel')}>
              <thead>
                <tr>
                  {visibleColumnList.map((col) => {
                    // `col` 是可辨识联合，但 TS 的窄化**不会**带进 `onClick` 的闭包
                    // （参数是可变量），所以先用 const 承接一次再进渲染分支。
                    const sortKey: SortKey | null = col.sortable ? col.id : null;
                    const ariaSort = ariaSortOf(sortKey, sort);
                    return (
                      <th
                        key={col.id}
                        scope="col"
                        className={styles.th}
                        aria-sort={ariaSort}
                        /* 窄屏隐藏哪几列由 CSS 的 `[data-col=…]` 选择器决定（见模块 CSS
                           末尾）：这里只负责把列名暴露给样式层，不加任何逻辑 */
                        data-col={col.id}
                      >
                        {sortKey ? (
                          // 可排序的列头是**真按钮**：键盘能 Tab 到、能回车触发。
                          // 带 `onClick` 的 `<th>` 键盘到不了（本项目 F-09/F-17/F-30/F-34
                          // 四处先例都是这一类）。
                          <button
                            type="button"
                            className={styles.sortButton}
                            onClick={() => toggleSort(sortKey)}
                            aria-label={sortButtonLabel(sortKey, t(col.labelKey), sort, t)}
                          >
                            {t(col.labelKey)}
                            {/* 箭头是外观（`Icon` 默认 aria-hidden），含义在 `aria-sort` 里 */}
                            <span className={SORT_ICON_CLASS[sortIconState(sortKey, sort)]}>
                              <Icon name="chevron" size={16} />
                            </span>
                          </button>
                        ) : (
                          <span className={styles.thPlain}>{t(col.labelKey)}</span>
                        )}
                      </th>
                    );
                  })}
                </tr>
              </thead>

              {/* 分组仍然保留（`visual-design-spec.md` §6.3），落地为**每组一个 `<tbody>`**：
                  列头因此只有一份，Tab 停靠点不随笔记数放大。 */}
              {groups.map((group) => {
                const filtered = filterQuestions(group.questions);
                if (filtered.length === 0) return null;
                const isOpen = expandedNotes.has(group.note_id);
                const rows = sortQuestions(filtered, sort);
                return (
                  <tbody key={group.note_id}>
                    <tr className={styles.groupHeaderRow}>
                      <td colSpan={columnCount}>
                        <div className={styles.groupHeaderInner}>
                          <div className={styles.groupTitleCell}>
                            {/* 折叠/展开是**一个真控件**。
                                ⚠️ 这里原来是 `div.card[onClick]`（没有 role/tabIndex，键盘到不了），
                                里面还嵌着「查看笔记」真按钮。改法与 F-30 / KnowledgeCards 分组头同形：
                                外壳回到"盒子"，折叠行为落进真 `<button aria-expanded>`，
                                「查看笔记」是它的**兄弟**（不再是被点区域的后代）。
                                `stopPropagation` 留着（外层已经没有 onClick 了）：它同时对
                                "点空白处"这类调用有意义，删掉属于顺手重构。 */}
                            <button
                              type="button"
                              onClick={() => toggleGroup(group.note_id)}
                              aria-expanded={isOpen}
                              style={groupToggleStyle}
                            >
                              {/* 箭头只表达外观：展开状态由 `aria-expanded` 承担。
                                  批次 B3：`▶` 换 `<Icon name="chevron" />`，旋转过渡仍由
                                  `.collapse-arrow` / `.collapse-arrow-open` 提供 */}
                              <span
                                className={`collapse-arrow ${isOpen ? 'collapse-arrow-open' : ''}`}
                                aria-hidden="true"
                              >
                                <Icon name="chevron" size={16} />
                              </span>
                              <strong>{group.note_title}</strong>
                            </button>
                            <span className={styles.groupCount}>
                              {t('questionSets.groupCount', { count: filtered.length })}
                            </span>
                          </div>
                          {/* 「查看笔记」只在**有来源笔记**时出现：分组的 `note_id` 是
                              `''` 时表示"原笔记已物理删除"（契约里 `note_id` 可为 null，
                              见 `QuizItemResponse.note_id`），此时跳 `/notes/` 是个死链。 */}
                          {group.note_id && (
                            <button
                              className="btn btn-secondary"
                              style={{ fontSize: 'var(--text-xs)', padding: '2px 8px' }}
                              onClick={(e) => {
                                e.stopPropagation();
                                navigate(`/notes/${group.note_id}`);
                              }}
                            >
                              {t('questionSets.viewNote')}
                            </button>
                          )}
                        </div>
                      </td>
                    </tr>

                    {isOpen &&
                      rows.map((q) => {
                        const answerOpen = expandedAnswers.has(q.id);
                        const options = q.question_type === 'choice' ? parseOptions(q.options) : [];
                        return (
                          <Fragment key={q.id}>
                            <tr className={`${styles.row} ${ROW_STATE_CLASS[q.difficulty] ?? ''}`}>
                              {visibleColumnList.map((col) => (
                                <td key={col.id} className={styles.td} data-col={col.id}>
                                  {col.id === 'question' && (
                                    <p className={styles.questionText}>{q.question}</p>
                                  )}
                                  {/* 题型徽章：与改动前的取值逐字一致
                                      （`questionTypeColors` / `questionTypeLabels`，
                                      白色 ≥4.5:1，见 utils/labels.ts 的取值口径） */}
                                  {col.id === 'question_type' && (
                                    <span
                                      className={styles.pill}
                                      style={{
                                        background:
                                          questionTypeColors[q.question_type] ||
                                          FALLBACK_CATEGORY_COLOR,
                                      }}
                                    >
                                      {questionTypeLabels[q.question_type] || q.question_type}
                                    </span>
                                  )}
                                  {/* 难度徽章：**行三态底色的文字载体**，所以这一列不可隐藏 */}
                                  {col.id === 'difficulty' && (
                                    <span
                                      className={styles.pill}
                                      style={{
                                        background:
                                          difficultyColors[q.difficulty] || FALLBACK_CATEGORY_COLOR,
                                      }}
                                    >
                                      {difficultyLabels[q.difficulty] || q.difficulty}
                                    </span>
                                  )}
                                  {col.id === 'created_at' && (
                                    <span className={styles.timeText}>
                                      {formatTime(q.created_at)}
                                    </span>
                                  )}
                                  {col.id === 'updated_at' && (
                                    <span className={styles.timeText}>
                                      {formatTime(q.updated_at)}
                                    </span>
                                  )}
                                  {col.id === 'detail' && (
                                    // `aria-expanded` 是新增的：改动前这个按钮只换文案，
                                    // 读屏用户不知道点下去会发生什么、也不知道现在是开是关。
                                    // 刻意**不写 `aria-controls`**：被控制的那一行在收起时
                                    // 根本不渲染，悬空的 IDREF 会被 axe 的
                                    // `aria-valid-attr-value` 判为违规。
                                    <button
                                      type="button"
                                      className="btn btn-secondary"
                                      style={{ fontSize: 'var(--text-xs)', padding: '2px 10px' }}
                                      aria-expanded={answerOpen}
                                      onClick={() => toggleAnswer(q.id)}
                                    >
                                      {answerOpen
                                        ? t('questionSets.hideAnswer')
                                        : t('questionSets.showAnswer')}
                                    </button>
                                  )}
                                </td>
                              ))}
                            </tr>

                            {/* 答案不是"卡片里的一段"，而是表格里独立的一行（`colSpan` 铺满）。
                                选择题的选项也搬进这里：行内只留题面，扫读时一行就是一题。 */}
                            {answerOpen && (
                              <tr className={styles.detailRow}>
                                <td colSpan={columnCount}>
                                  <div className={styles.answerBlock}>
                                    {/* 选择题的选项：改动前常驻在卡片里。表格化之后搬进
                                        展开区 —— 一行一题才扫得动，而选项本来是"看题面"
                                        的一部分，跟着答案一起展开也不违背遮挡语义。 */}
                                    {options.length > 0 && (
                                      <div className={styles.optionList}>
                                        {options.map((opt, i) => (
                                          <div key={i} className={styles.optionItem}>
                                            {opt}
                                          </div>
                                        ))}
                                      </div>
                                    )}
                                    {/* 答案文字：原值 `#10b981` 白底只有 2.54:1（0.875rem，要求 4.5:1）——
                                        与 a11y-audit 的 F-36（今日学习的「低」优先级徽章，同一个色值）
                                        是同一次"亮绿压浅底"的洞。`#25714a` = `--color-success`，白底 5.93:1。
                                        批次 E5：这个字面量换成模块里的 `var(--color-success)`。
                                        这行答案此前从未被任何一层判过（要点击「显示答案」才渲染），
                                        本轮的 `question-sets` 场景会点开它，所以它现在有门禁。 */}
                                    <p className={styles.answerText}>
                                      <strong>{t('questionSets.answer')}</strong>
                                      {q.answer}
                                    </p>
                                    {q.explanation && (
                                      <p className={styles.explanationText}>
                                        <strong>{t('questionSets.explanation')}</strong>
                                        {q.explanation}
                                      </p>
                                    )}

                                    {/* ── 题目编辑 / 删除（B5，2026-10-22）──
                                        改造前题目**只有 GET**（卡片有 PUT/DELETE，题目没有），
                                        所以模型出一道坏题时用户没有任何入口修它 ——
                                        只能整篇"重新理解"（那会删掉该笔记的全部卡片/题目/复习记录）。

                                        放在**展开的答案区**里：用户判断"要不要改"要先看答案，
                                        而他展开答案区时就已经在读这里了。每题都在表格行里挂按钮
                                        会让 5 列密集表的行宽翻倍，收益不值。
                                        编辑成功后直接用返回的行替换本地状态（不重拉整页），
                                        删除后重拉（总数变了，得重新分组）。 */}
                                    {editingId === q.id ? (
                                      <QuestionEditor
                                        question={q}
                                        onCancel={() => setEditingId(null)}
                                        onSaved={(updated) => {
                                          setEditingId(null);
                                          if (updated) {
                                            replaceQuestion(updated);
                                          } else {
                                            // 删除会改变总数与分组构成 —— 重取一次最稳妥（与改动前同一意图）
                                            void refetch();
                                          }
                                        }}
                                      />
                                    ) : (
                                      <div className={styles.answerActions}>
                                        <button
                                          type="button"
                                          className="btn btn-secondary"
                                          style={{
                                            fontSize: 'var(--text-xs)',
                                            padding: '2px 10px',
                                          }}
                                          onClick={() => setEditingId(q.id)}
                                        >
                                          {t('questionEditor.edit')}
                                        </button>
                                      </div>
                                    )}
                                  </div>
                                </td>
                              </tr>
                            )}
                          </Fragment>
                        );
                      })}
                  </tbody>
                );
              })}
            </table>
          </div>
        </>
      )}
    </div>
  );
}

/**
 * 分组头里那个折叠按钮的外观复位。
 *
 * `<button>` 有自己的 UA 样式（系统字体、灰底、2px 边框、居中文字、内边距），
 * 不复位的话"把 div 换成真按钮"就变成了一次改版。下面的取值逐项对应
 * **改动前那一行 div 的实际外观**：字号/字重/颜色继承外层（`<strong>` 的
 * 700 与正文的 1em 都是继承来的），背景与边框本来就没有。
 */
const groupToggleStyle: React.CSSProperties = {
  display: 'flex',
  alignItems: 'center',
  gap: 'var(--space-sm)',
  margin: 0,
  padding: 0,
  border: 'none',
  background: 'none',
  font: 'inherit',
  color: 'inherit',
  textAlign: 'left',
  cursor: 'pointer',
};
