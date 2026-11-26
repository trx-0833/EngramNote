"""
知识卡片和题目 Pydantic Schema

定义 AI 理解管道相关的请求/响应模型。
"""

from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field

from ..models.knowledge_card import CardType, CardCategory
from ..models.quiz_item import QuestionType, DifficultyLevel
from ..models.note import NoteStatus


# --- 知识卡片响应模型 ---


class KnowledgeCardResponse(BaseModel):
    """知识卡片响应"""

    id: str
    user_id: str
    #: 来源笔记 id。**可空**（2026-11-25，Y4：与 `QuizItemResponse` 同批的可空性对齐）。
    #:
    #: `knowledge_cards.note_id` 是 `nullable=True`（`models/knowledge_card.py:90`）：
    #: 物理删除笔记时若勾选"提升核心卡片"，该列被置 NULL，卡片成为图谱里的**独立节点**
    #: ——`api/cards.py:126-127` / `:159-164` 已经在按"独立卡片"这个语义填 `note_title`。
    #:
    #: 这里曾声明成必填 `str` ⇒ 只要该用户有**一张**这样的卡，`GET /cards` 的列表推导
    #: （`api/cards.py:125` 手动 `model_validate`）就整批失败：不是跳过那一张，是
    #: 卡片列表页打不开。真库 2026-11-25 实测 `note_id IS NULL` **0 行** ⇒ 今天零暴露，
    #: 但列的 `PRAGMA notnull` 是 0，触发路径（提升核心卡片）在生产里存在。
    note_id: Optional[str] = Field(
        default=None,
        description=(
            "来源笔记 id；`null` = 独立/提升卡片（原笔记已物理删除，卡片保留为图谱节点），"
            "不是「这张卡没有来源」。客户端应容忍 `null`。"
        ),
    )
    note_title: str = ""
    card_type: CardType
    title: str
    content: str
    summary: Optional[str] = None
    chapter_title: Optional[str] = None
    source_text: Optional[str] = None
    metadata_: Optional[Dict[str, Any]] = None
    card_category: CardCategory
    is_key_point: bool = False
    is_difficulty: bool = False
    mastery_level: float = 0.0
    source_note_ids: Optional[List[str]] = None
    parent_card_id: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class KnowledgeCardListResponse(BaseModel):
    """知识卡片列表响应"""

    items: List[KnowledgeCardResponse]
    total: int
    page: int
    page_size: int


class CardUpdateRequest(BaseModel):
    """卡片更新请求"""

    title: Optional[str] = None
    content: Optional[str] = None


# --- 题目响应模型 ---


class QuizItemResponse(BaseModel):
    """题目响应"""

    id: str
    user_id: str
    #: 来源知识卡片 id。**可空**（2026-11-25，Y4：与 `DueQuizResponse` 同批的契约修正）。
    #:
    #: `quiz_items.card_id` 自 2026-10-22 起 `nullable=True`（原因见
    #: `models/quiz_item.py:88-102`）：重跑理解时 `shadow_promotion` 会把**别的笔记**
    #: 引用本篇卡片的题目 `card_id` 置空（保留题目本身，只断掉指向即将被删卡片的链）。
    #: 语义是"这道题的原卡片已被重建，链接失效"，**不是**"这道题没来源"。
    #:
    #: 历史缺陷（与 `review.py:DueQuizResponse.card_id` 同一形态）：这里曾声明成必填
    #: `str` ⇒ `api/cards.py:411`（`/{note_id}/questions`）、`:484`（`/questions`）、
    #: `:585`（`PUT /questions/{id}`）都是**手动** `model_validate`，pydantic 的
    #: `ValidationError` 到不了 `RequestValidationError` 处理器，只能落到
    #: `middleware/error_handler.py:180-192` 的兜底 422（`detail` 是**字符串**，
    #: 与契约声明的数组形状还不一致）。无论 422 还是 500，**整页题目都打不开** ——
    #: 不是跳过那一道题。
    card_id: Optional[str] = Field(
        default=None,
        description=(
            "来源知识卡片 id；`null` = 原卡片已被重建（链接失效），不是「这道题没有来源」。客户端应容忍 `null`。"
        ),
    )
    #: 来源笔记 id。**可空**（与 `card_id` 同形态）。
    #:
    #: `quiz_items.note_id` 是 `nullable=True` + `ON DELETE SET NULL`
    #: （`models/quiz_item.py:103-106`）：**物理删除笔记**时题目保留、只断掉指向笔记的链。
    #: 声明成必填 `str` 会让上面三个接口里**任一道**这样的题把整页打成 422/500。
    #: 真库 2026-11-25 实测 `note_id IS NULL` **0 行**，两列的 `PRAGMA notnull` 都是 0。
    note_id: Optional[str] = Field(
        default=None,
        description=(
            "来源笔记 id；`null` = 原笔记已被物理删除（题目保留、链接失效），"
            "不是「这道题没有来源」。客户端应容忍 `null`。"
        ),
    )
    note_title: str = ""
    question_type: QuestionType
    difficulty: DifficultyLevel
    question: str
    answer: str
    options: Optional[str] = None
    explanation: Optional[str] = None
    metadata_: Optional[Dict[str, Any]] = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class QuizItemListResponse(BaseModel):
    """题目列表响应"""

    items: List[QuizItemResponse]
    total: int
    page: int
    page_size: int


class QuizItemUpdateRequest(BaseModel):
    """题目编辑请求（B5，2026-10-22）

    ## 为什么是 **PUT 全量替换**而不是 PATCH 部分更新

    改造前项目里刚踩过一个坑（B3）：`Optional[str] = None` **无法区分**
    "没传这个字段"与"显式清空"，于是用户的清空被静默丢掉。
    PATCH 语义要正确处理就必须再引入一套 `model_fields_set` 判据。

    而题目编辑**天然**是"用户把这一道题改完、整体提交" ——
    表单里四个字段全在，没有"只改一个字段"的用法。所以这里用 PUT：
    **每个字段都必须给**，`None` 就明确表示"清空"。
    不需要第二套判据，也就不会再有第二种"值无法表达两种意思"的坑。

    ## 校验只做"不给用户挖坑"的那几条

    - `question` / `answer` 非空（空的题干/答案是死题）；
    - `choice` 题 `options` 至少 2 个（少于 2 个就无法区分对错）；
    - 非选择题忽略传入的 `options`（存成空）—— 因为答题与判分路径
      按 `question_type` 分流，留着无意义的选项只会在导出/展示时冒出噪音。

    **不校验** "answer 必须是 options 里的某一项"：判分器
    （`sm2_service._grade_choice`）明确接受"字母 / 字母+文本 / 完整选项文本"
    三种写法，还有模糊容错。强行要求 `answer ∈ options` 会把模型产出的
    合法数据挡在门外（实测存在 answer 是选项文本而 options 带 `A.` 前缀的行）。
    """

    question: str = Field(..., min_length=1, max_length=2000, description="题干")
    answer: str = Field(..., min_length=1, max_length=2000, description="正确答案")
    #: 选项列表（仅选择题有意义）。传 `[]` 或 `null` 都表示"没有选项"。
    options: Optional[List[str]] = Field(None, description="选项列表；非选择题忽略此项")
    #: 解析。`null` = 清空解析（PUT 语义下这是明确意思，不是"没传"）
    explanation: Optional[str] = Field(None, max_length=4000, description="解析")


# --- 理解管道响应模型 ---


class UnderstandingStartRequest(BaseModel):
    """触发理解管道的请求（archived 笔记破坏性重学需显式确认，见 docs/decisions.md#F-02）"""

    confirm: bool = False


class UnderstandingImpact(BaseModel):
    """重新理解将删除的旧产物数量（二次确认展示，见 docs/decisions.md#F-02）"""

    cards: int = 0
    quizzes: int = 0
    review_logs: int = 0
    relations: int = 0


class UnderstandingStartResponse(BaseModel):
    """触发理解管道的响应"""

    id: str
    status: NoteStatus
    message: str
    # archived 笔记未确认时返回 requires_confirm=True 与影响数量（见 docs/decisions.md#F-02）
    requires_confirm: bool = False
    impact: Optional[UnderstandingImpact] = None

    model_config = {"from_attributes": True}


class UnderstandingStatusResponse(BaseModel):
    """理解管道状态查询响应"""

    id: str
    status: NoteStatus
    error_message: Optional[str] = None

    model_config = {"from_attributes": True}


class ChapterSummary(BaseModel):
    """章节摘要"""

    chapter_index: int
    chapter_title: str
    summary: str
    card_count: int = 0


class ChapterSummaryListResponse(BaseModel):
    """章节摘要列表响应"""

    note_id: str
    chapters: List[ChapterSummary]


# --- 问答请求/响应模型 ---


class QuestionRequest(BaseModel):
    # 未知字段一律 422（2026-11-16 第三轮审计 A5）：retry_of 搬到流式子类之后，
    # 非流式 /ask 收到它时 pydantic 默认**静默丢弃** —— 那和明确不支持不是一回事，
    # 客户端会以为替换生效了。forbid 让这种误用立刻可见。
    model_config = ConfigDict(extra="forbid")

    """问答请求

    ## `session_id`（2026-11-13，多轮会话）

    可选。带上则把这一轮追加到该会话，并让服务端把**最近若干轮**作为上下文
    一起送给模型；不带则新建会话（首问）。

    ⚠️ 历史消息**不由客户端上传**：只有 `session_id` 一个字段。让客户端传
    `messages` 数组既可伪造、又能把请求体放大到任意长；服务端按
    `(session_id, user_id)` 自己查，才谈得上"删掉某一轮就不再影响后续回答"。
    """

    # 上限（第二轮审计 MINOR-13）：一次粘贴几百 KB 会进 `qa_turns.question`（长期保留）、
    # 进 embedding、进 prompt。写死 4000 与前端 `maxLength` 一致，超了就是 422，
    # 比让 LLM 侧报错或按 token 计费暴涨好。
    question: str = Field(..., max_length=4000)
    session_id: Optional[str] = Field(None, max_length=64)

    #: **A4 范围过滤**（`research/topics/qa-gap-triage.md`）
    #:
    #: 只在这些笔记里检索。客户端传别人的 / 已删除的 id **不会报错，而是被安静丢弃**
    #: —— 报错会让"文件夹里混进了别人的笔记"变成一个 400，而正确行为是"就按你能看的
    #: 范围检索"。所以服务端先与"当前用户未回收站的笔记"求交集，再作为白名单下传。
    scope_note_ids: Optional[List[str]] = Field(None, max_length=500)

    #: **A6 通用知识显式开关**
    #:
    #: 默认 `False`：没有资料依据时如实说"没找到"（这是产品承诺）。
    #: 只有用户**显式**打开，才允许用模型自身的知识回答，且答案开头会带上
    #: 固定标注（`【以下内容来自模型通用知识，不来自你的资料】`），
    #: `meta.grounded=False`。这样"未标注的模型知识"= 0，由代码保证而不是靠模型自觉。
    allow_general_knowledge: bool = False
    #: 「重新生成」（阶段 3）：指向被替换的轮次 id
    #:
    #: 服务端据此把上下文截到**该轮之前**（否则等于让模型看着自己上一次的
    #: 回答再答一遍），成功后把旧轮标成 `superseded`（不进列表/详情/上下文）。
    # 注意：`retry_of` **不在**这里 —— 见下面的 `StreamQuestionRequest`。
    # 它只对 `/ask/stream` 有意义；挂在共享基类上时 `/ask` 会静默忽略它
    # （2026-11-15 第二轮审计 m6′）。


class QASuggestionsRequest(BaseModel):
    """空态建议问题的请求（A7）：带上当前笔记则优先围绕它出题。"""

    note_id: Optional[str] = Field(None, max_length=64)


class QASuggestionsResponse(BaseModel):
    """3 条建议问题；空数组表示"用前端的静态文案"。"""

    suggestions: List[str]


class StreamQuestionRequest(QuestionRequest):
    """`/ask/stream` 专用（2026-11-15 第二轮审计 m6′）

    `retry_of` 只在这里：它表示"把这一轮**替换**掉"。非流式 `/ask` 不实现替换语义，
    字段放在共享基类上等于骗人 —— 收到也会被静默忽略，用户却会以为按钮生效了。
    """

    #: 要替换的那一轮（只接受会话里**最新**的一条）
    retry_of: Optional[str] = Field(None, max_length=64)


class AnswerSource(BaseModel):
    """回答引用来源

    ## 定位字段（阶段 2.7：引用可回跳）

    `char_start` / `char_end` / `heading_path` 让前端能把用户**送到原文的那一段**
    并高亮，而不是只显示"这句话来自某篇笔记"。

    它们的含义必须说清楚，否则前端会切错位置：

    - `char_start` / `char_end` 是**在笔记 Markdown 里**的字符下标（左闭右开），
      满足 `markdown[char_start:char_end] == 完整 chunk 内容`
    - `relevant_text` 只是**展示用摘要**（前 200 字），**不能**用它去切片 ——
      它比 `char_end - char_start` 短，拿它算长度会得到错误的区间
    - `line_start` / `line_end` 是行号（0 基，含两端），供"按行跳转"的旧路径使用

    全部为可选：检索降级（例如向量通道不可用、命中来自历史数据）时可能缺失，
    前端应退化为"只显示来源、不提供跳转"，而不是报错或跳到错误位置。
    """

    note_id: str
    note_title: str
    chapter_title: Optional[str] = None
    relevant_text: str

    #: chunk 主键；用于前端 key 与「同一笔记多次引用」的区分
    chunk_id: Optional[str] = None
    #: 该 chunk 在笔记中的序号（从 0 开始）
    chunk_index: Optional[int] = None
    #: 在笔记 Markdown 中的字符区间（左闭右开）
    char_start: Optional[int] = None
    char_end: Optional[int] = None
    #: 标题层级路径（如 "第一章 > 1.2 保护配置"），用于面包屑与定位
    heading_path: Optional[str] = None
    #: 行号区间（0 基，含两端）
    line_start: Optional[int] = None
    line_end: Optional[int] = None


class QuestionAnswerResponse(BaseModel):
    """问答响应"""

    question: str
    answer: str
    sources: List[AnswerSource] = []
    provider: str = ""
    retrieval_status: str = ""
    no_context: bool = Field(
        default=False,
        description=(
            "检索不到任何相关资料，answer 是固定的『资料中没有找到』提示文案，"
            "**不是** LLM 生成的回答。前端据此与众包回答区分展示"
            "（见 overhaul-plan 阶段 2.8：无据不答）"
        ),
    )


# --- 题目生成响应模型 ---


class GenerateQuestionsResponse(BaseModel):
    """触发题目生成的响应"""

    note_id: str
    message: str
    question_count: int = 0


# --- 联合分析 / 盲点 / 拓展 / 标记 相关 schema ---


class CardMarkRequest(BaseModel):
    """标记重点/难点请求"""

    is_key_point: Optional[bool] = None
    is_difficulty: Optional[bool] = None


class ExtensionGenerateRequest(BaseModel):
    """生成拓展知识点请求"""

    # 可选：指定参考资料上下文的 note_id；不传则仅用父卡片内容
    material_note_id: Optional[str] = None


class CombinedExtractRequest(BaseModel):
    """联合分析请求（可选，主要用 link_id 路径参数）"""

    pass


class CombinedExtractResponse(BaseModel):
    """联合分析响应"""

    link_id: str
    material_note_id: str
    personal_note_id: str
    regular_count: int
    blind_spot_count: int
    total_cards: int
    message: str = ""


class ExtensionGenerateResponse(BaseModel):
    """拓展知识点生成响应"""

    parent_card_id: str
    extension_cards: List[KnowledgeCardResponse] = []
    message: str = ""


# --- 卡片查重（阶段 5.1）---


class CardDuplicateItem(BaseModel):
    """一张卡片与另一张已存在卡片的重复候选

    出处：`api/understanding.py:519-523`（`get_card_duplicates` 里把
    `detect_card_duplicates` 的每条结果展开后补上"源卡片"信息）：

        {"card_id": card.id, "card_title": card.title, **d}

    其中 `d` 来自 `services/understanding_service.detect_card_duplicates`
    的构造（`understanding_service.py:600-605`）：

        {"existing_card_id": ..., "existing_title": ...,
         "similarity": min(score / 100.0, 1.0), "score": score}

    ⚠️ **`score` 是前端类型里没有的那个字段**：前端
    `frontend/src/api/qa.ts` 的 `getCardDuplicates` 只声明了
    `{card_id, card_title, existing_card_id, existing_title, similarity}`。
    也就是说前端少知道一个字段（原始 n-gram 匹配分，未归一化）。
    它是**排序键**（`duplicates.sort(key=lambda x: x["score"], reverse=True)`，
    且只取前 5 条），所以"为什么这条排在前面"目前只有后端知道。
    """

    card_id: str
    card_title: str
    existing_card_id: str
    existing_title: str
    #: 归一化到 0-1 的相似度（`score / 100` 截顶）——展示用
    similarity: float
    #: 原始 n-gram 加权匹配分（未归一化，可大于 100）——排序用
    score: int


class CardDuplicateListResponse(BaseModel):
    """笔记的卡片查重建议"""

    duplicates: List[CardDuplicateItem]


# --- 拓展卡片出题触发（阶段 5.1）---


class ExtensionQuestionsTriggeredResponse(BaseModel):
    """为拓展卡片触发出题任务后的回执

    出处：`api/knowledge.py:137-142`：

        {"card_id": card_id, "note_id": card.note_id,
         "message": "拓展卡片出题任务已触发", "target_categories": ["extension"]}

    ⚠️ 这是**触发回执**而不是结果：Celery 任务此时只是排进队列，
    响应里既没有题目数量也没有任务 ID。`target_categories` 目前恒为
    `["extension"]`（出题任务被硬编码成只出拓展类），
    它被放进响应是为了让"这次触发的定向条件"对客户端可见。

    前端 `frontend/src/api/knowledge.ts` 的 `generateExtensionQuestions`
    只声明了 `{card_id, note_id, message}`，**少了 `target_categories`**。
    """

    card_id: str
    note_id: str
    message: str
    target_categories: List[str] = []
