"""
复习模块 Pydantic Schema

定义复习调度相关的请求/响应模型。
"""

from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field, model_serializer

from ..models.quiz_item import QuestionType, DifficultyLevel


# --- 到期题目响应模型 ---


class DueQuizResponse(BaseModel):
    """到期题目响应"""

    id: str
    #: 来源知识卡片 id。**可空**（2026-11-23，F-B1-1 / 审计 C-11 同批的契约修正）。
    #:
    #: `quiz_items.card_id` 自 2026-10-22 起 `nullable=True`（原因见
    #: `models/quiz_item.py:88-101`）：重跑理解时 `shadow_promotion` 会把**别的
    #: 笔记**引用本篇卡片的题目 `card_id` 置空（保留题目本身，只断掉指向即将被删
    #: 卡片的链）。语义是"这道题的原卡片已被重建，链接失效"，**不是**"这道题没来源"。
    #:
    #: 历史缺陷：这里曾声明成必填 `str` ⇒ 到期列表里只要有**一道**题的
    #: `card_id` 为 NULL，该用户 `/api/review/due` 就**整批 422**
    #: （不是跳过那一道，是复习页打不开；实测见
    #: `_agenttmp/ai-audit/IMPL-FINDINGS.md` F-B1-1）。真库当时 0 行 NULL，
    #: 但触发路径在生产里存在，下一次重跑就会造出来。
    card_id: Optional[str] = Field(
        default=None,
        description=(
            "来源知识卡片 id；`null` = 原卡片已被重建（链接失效），不是「这道题没有来源」。客户端应容忍 `null`。"
        ),
    )
    #: 来源笔记 id。**可空**（2026-11-23，与 `card_id` 同形态的潜伏 422）。
    #:
    #: `quiz_items.note_id` 是 `nullable=True` + `ON DELETE SET NULL`
    #: （`models/quiz_item.py:103-106`）：**物理删除笔记**时题目保留、只断掉指向笔记的链。
    #: 而 `_query_due_quizzes` **显式允许** `note_id IS NULL`
    #: （`services/review_service.py:177-180`：`or_(QuizItem.note_id.is_(None), …)`
    #: —— 排除回收站笔记用的是 `or_`，NULL 那支是**放行**，不是过滤）。
    #:
    #: ⇒ 只要到期列表里有**一道**题的 `note_id` 为 NULL，这里声明成必填 `str` 就会让
    #: 该用户 `/api/review/due` **整批 422**：不是跳过那一道，是复习页打不开。
    #: 与 `card_id` 是同一个形态（那条由 F-B1-1 修过），只是触发路径更窄 ——
    #: `card_id` 由重跑理解置空（生产可达），`note_id` 只在**物理删除笔记**时置空。
    #: 真库 2026-11-23 实测：`quiz_items` 4248 行，`note_id IS NULL` **0 行**、
    #: `card_id IS NULL` **0 行** ⇒ 今天零暴露，但两列的 `PRAGMA notnull` 都是 0。
    note_id: Optional[str] = Field(
        default=None,
        description=(
            "来源笔记 id；`null` = 原笔记已被物理删除（题目保留、链接失效），"
            "不是「这道题没有来源」。客户端应容忍 `null`。"
        ),
    )
    question_type: QuestionType
    difficulty: DifficultyLevel
    question: str
    options: Optional[str] = None
    next_review_at: Optional[datetime] = None
    review_count: int = 0
    interval: int = 1
    repetition: int = 0
    easiness_factor: float = 2.5

    model_config = {"from_attributes": True}


class DueQuizListResponse(BaseModel):
    """到期题目列表响应"""

    items: List[DueQuizResponse]
    total: int
    #: 今日**还能结算**多少道（`daily_limit - 今日已结算`，下限 0）
    #:
    #: ## 为什么要它（而不是让前端自己减）
    #:
    #: 前端的 `today_done` 来自 `/review/stats`，与本次列表是**两次独立请求** ——
    #: 两者之间用户可能刚提交过一道，前端自己减会算错。这里由后端在
    #: **同一次查询里**给出，口径必然一致。
    #:
    #: ## 为什么列表不再按它截断
    #:
    #: 原先配额用尽就返回空列表，于是页面直接跳"复习完成"，
    #: 用户**看不到今天还剩多少、也看不到已答的题**（想法 8 阶段 4 实测：
    #: "提前置灰"因此永远不显示）。现在返回全部到期题，配额只影响
    #: **能不能提交**，不影响**能不能看**。
    remaining_quota: int = 0
    #: 每日上限（与 `/review/stats` 的 `daily_limit` 同源）
    daily_limit: int = 0


# --- 提交答案请求/响应模型 ---


class SubmitAnswerRequest(BaseModel):
    """提交答案请求"""

    quiz_id: str
    user_answer: str
    time_spent_ms: int = 0
    self_rating: Optional[int] = Field(
        default=None,
        ge=0,
        le=5,
        description=(
            "用户自评的 SM-2 质量分（0-5）：0 完全忘记 / 3 勉强想起 / 4 想起 / 5 轻松。"
            "给出时优先于自动判分，并补完此前的占位提交（见 review_service.submit_answer）。"
        ),
    )
    use_semantic_grading: bool = Field(
        default=False,
        description=(
            "是否请求 LLM 语义判分（阶段 3.5，仅简答题有效）。"
            "**默认关闭**：判分在提交的同步路径上调用外部 LLM，"
            "会给每次提交叠加一次往返延迟（实测最坏约 10 秒），"
            "而两阶段流程本来就以用户自评为主评分来源。"
            "想用自动判分替代自评的客户端应显式置 true。"
        ),
    )


class SchedulerInfo(BaseModel):
    """调度结果（**当前生效算法**的输出）

    ⚠️ 字段名 `sm2` 是历史遗留：阶段 3.6 之后调度默认由 FSRS-5 产生
    （`config.review_scheduler` 可回退 SM-2），这里报告的是**实际生效的那个
    算法**算出的间隔/次数/难度系数。改名会破坏前端契约，故保留字段名；
    类名已于 2026-11-19（审计 02 §7.3 / C2）从 `SM2Info` 更正为
    `SchedulerInfo`——它本来就是"调度器的输出"，不再是"SM-2 的输出"。
    """

    interval: int
    repetition: int
    easiness_factor: float
    # 占位提交（自动判分不可信、等待用户自评）时不推进调度，此处为 None
    next_review_at: Optional[str] = None
    # ---- 阶段 3.6：解释"为什么给这个间隔" ----
    #
    # 只给一个天数等于要求用户盲信调度器。这两个字段合起来能回答
    # 「模型当时认为我有多大概率记得」以及「你是怎么评价这次回忆的」，
    # 而间隔正是由它们推出来的。
    rating: Optional[int] = Field(
        default=None,
        description=(
            "FSRS 评分档位 1-4（1=完全忘记 / 2=勉强想起 / 3=想起来了 / 4=轻松想起）。"
            "`null` 表示这次没有推进调度（占位提交），或走的是 SM-2 回退路径。"
        ),
    )
    predicted_retention: Optional[float] = Field(
        default=None,
        description=(
            "**复习前**模型预测的可回忆概率（0-1）。它解释间隔为什么是这个数："
            "0.6 表示模型认为你已接近遗忘，因此这次答对后间隔会涨得更多。"
            "`null` 同 `rating`（SM-2 没有保持率模型，不编造数字）。"
        ),
    )


class GradingDetail(BaseModel):
    """LLM 语义判分明细（阶段 3.5；阶段 5.1 补齐类型）

    出处：`services/llm/scenes.py:542-548`（`grade_short_answer` 的最后一步）——

        outcome = validate_items([result], GradeResult, source="grade_short_answer")
        if not outcome.valid:
            return None
        return outcome.valid[0].model_dump()

    也就是说这里输出的**就是** `services/llm/structured.py::GradeResult` 的
    `model_dump()`：`verdict` 必须是 `VERDICTS` 之一（`correct` / `partial` /
    `incorrect`，`structured.py:45`），`confidence` 被裁剪到 0-1，
    `missing_points` / `misconceptions` 形状不对时被置为 `[]`。
    该字典经 `review_service.py:436` 写进 `SubmitAnswerResponse.grading_detail`。

    ⚠️ 本模型**刻意不 import `GradeResult`**：`GradeResult` 带
    `verdict` 白名单校验器，直接把它当响应模型会让"库里存着历史上某个
    已下线 verdict 的旧数据"变成 500。响应模型只描述**形状**，
    不重新执行写入时的业务校验 —— 这是"读到旧数据也不能炸"的要求。

    ⚠️ `verdict` 用 `str` 而不是 `Literal["correct","partial","incorrect"]`：
    同样的理由（旧数据 + 前端 `grading_detail` 是展示用途）。
    它现在是 `GradeResult` 的白名单保证的，一旦那个白名单放宽，
    这里不会跟着报错。
    """

    verdict: str
    missing_points: List[str] = Field(default_factory=list)
    misconceptions: List[str] = Field(default_factory=list)
    confidence: float = 0.0
    reason: str = ""

    @model_serializer(mode="wrap")
    def _omit_unset_none(self, handler):
        """省略"输入里没出现且值为 None"的字段

        与 `schemas.assessment.AssessmentScores._omit_unset_none` 同一个理由与
        同一个判据（`__pydantic_fields_set__`）：全部字段都有默认值，
        pydantic 默认会把缺省字段补成 `null` 写进响应，而那是**响应体形状变化**。
        正常路径下本字段由 `GradeResult.model_dump()` 产出（五键齐全），
        本规则只在"某个键确实缺失"时生效。
        """
        data = handler(self)
        provided = self.__pydantic_fields_set__
        return {k: v for k, v in data.items() if v is not None or k in provided}


class SubmitAnswerResponse(BaseModel):
    """提交答案响应"""

    quiz_id: str
    is_correct: bool
    quality: int
    correct_answer: str
    explanation: Optional[str] = None
    options: Optional[List[str]] = None
    question_type: str
    sm2: SchedulerInfo
    self_rating: Optional[int] = Field(default=None, description="本次提交携带的自评分；未自评时为 null")
    grading_method: str = Field(
        default="legacy",
        description="本次判分方式：choice/fill_blank/self_rating/ungraded/legacy",
    )
    needs_self_assessment: bool = Field(
        default=False,
        description="是否仍在等待用户自评（自动判分不可信且今日尚未自评）",
    )
    completing_placeholder: bool = Field(default=False, description="本次提交是否补完了此前的占位记录")
    grading_reason: Optional[str] = Field(default=None, description="判分依据说明，供 UI 展示判分可信度")
    grading_detail: Optional[GradingDetail] = Field(
        default=None,
        description=(
            "阶段 3.5 的 LLM 语义判分明细："
            "`{verdict, missing_points, misconceptions, confidence, reason}`。"
            "`null` = 本次没有语义判分（未请求 / 判分失败 / 已自评），"
            "**不是**「判分过但没发现问题」——UI 应据此区分两种状态。"
        ),
    )

    @classmethod
    def from_service_result(cls, result: dict) -> "SubmitAnswerResponse":
        """由 review_service.submit_answer 的返回字典构造响应

        两个提交入口（/review/submit 与 /quick/{note_id}/submit）共用此转换，
        避免各自手抄字段——历史上正是手抄导致新增字段漏掉一个入口。

        ⚠️ 阶段 3.5 踩过这个坑的另一面：`grading_detail` 在 service 层已经
        算好并落库，但**本模型没有声明这个字段**，于是 `from_service_result`
        静默把它丢掉，前端永远拿不到 —— "计算了、存了、就是没返回"。
        新增返回字段时必须同时改这里与 `_build_submit_result`，
        否则症状是"功能看起来做好了但界面毫无反应"。
        """
        return cls(
            quiz_id=result["quiz_id"],
            is_correct=result["is_correct"],
            quality=result["quality"],
            correct_answer=result["correct_answer"],
            explanation=result.get("explanation"),
            options=result.get("options"),
            question_type=result.get("question_type", "choice"),
            sm2=result["sm2"],
            self_rating=result.get("self_rating"),
            grading_method=result.get("grading_method", "legacy"),
            needs_self_assessment=bool(result.get("needs_self_assessment", False)),
            completing_placeholder=bool(result.get("completing_placeholder", False)),
            grading_reason=result.get("grading_reason"),
            grading_detail=result.get("grading_detail"),
        )


# --- 卡片直接复习（阶段 3.12）---


class CardReviewItem(BaseModel):
    """到期可复习的卡片"""

    card_id: str
    title: str
    content: str
    summary: Optional[str] = None
    card_type: str
    chapter_title: Optional[str] = None
    note_id: Optional[str] = None
    mastery_level: float = 0.0
    interval_days: int = 1
    repetition: int = 0
    easiness_factor: float = 2.5
    next_review_at: Optional[datetime] = None
    review_count: int = 0
    lapses: int = 0


class CardReviewListResponse(BaseModel):
    """到期卡片列表响应"""

    items: List[CardReviewItem]
    total: int = Field(
        description=(
            "**真正到期的卡片总数**（不只是本页条数）。"
            "卡片复习不受每日答题限额约束，总数是用户判断"
            "「还要不要继续」的唯一依据。"
        )
    )


class CardReviewSubmitRequest(BaseModel):
    """提交卡片复习请求

    卡片复习没有题目，因此**必须**给自评分：没有可自动判分的答案。
    """

    self_rating: int = Field(
        ge=0,
        le=5,
        description="四档自评的 SM-2 质量分：0 完全忘记 / 3 勉强想起 / 4 想起 / 5 轻松",
    )
    user_answer: str = Field(default="", description="用户回忆内容的备注（可选）")
    time_spent_ms: int = Field(default=0, ge=0)


class CardReviewSubmitResponse(BaseModel):
    """卡片复习提交响应"""

    card_id: str
    quality: int
    is_correct: bool
    interval_days: int
    repetition: int
    easiness_factor: float
    next_review_at: Optional[datetime] = None
    mastery_level: float = Field(description="刷新后的掌握度（0-100，按时间衰减的新公式计算）")
    stability: Optional[float] = Field(
        default=None,
        description=(
            "FSRS 的记忆强度 S（天）：回忆概率降到 90% 所需的天数。"
            "review_scheduler=sm2 回退时为 null（SM-2 没有这个量）。"
        ),
    )
    difficulty: Optional[float] = Field(
        default=None,
        description="FSRS 的难度 D（1-10）；SM-2 回退时为 null",
    )
    predicted_retention: Optional[float] = Field(
        default=None,
        description=(
            "复习**前**调度器预测的可回忆概率。它解释「为什么这次给这个间隔」："
            "0.6 表示模型认为你已接近遗忘，所以这次答对后间隔会涨得更多。"
        ),
    )


# --- 复习统计响应模型 ---
class ReviewStatsResponse(BaseModel):
    """复习统计响应"""

    due_count: int = 0
    today_done: int = 0
    today_correct: int = 0
    today_accuracy: float = 0.0
    total_reviews: int = 0
    total_correct: int = 0
    total_accuracy: float = 0.0
    total_quizzes: int = 0
    daily_limit: int = 10  # 每日答题上限（前端据此显示进度，单一来源，见 docs/decisions.md#F-12）


# --- 复习提醒响应模型 ---


class ReminderResponse(BaseModel):
    """
    复习提醒响应

    返回当前用户的复习提醒概览数据，包括到期题目数、
    1 小时内到期题目数、薄弱知识点数和上次提醒时间。

    字段与 notification_service.NotificationService.get_reminders() 返回的字典键一致。
    """

    due_count: int = Field(description="当前到期需要复习的题目数")
    due_in_1h_count: int = Field(description="1小时内到期的题目数")
    weak_point_count: int = Field(description="薄弱知识点数（mastery_level < 60）")
    last_reminded_at: Optional[datetime] = Field(default=None, description="上次提醒时间")

    model_config = ConfigDict(from_attributes=True)
