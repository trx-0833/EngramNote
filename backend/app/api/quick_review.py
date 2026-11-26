"""
快速复习 API 模块

本模块提供按笔记维度快速复习的 HTTP 接口，
用户上传笔记并完成理解后，可立即复习该笔记关联的所有题目。

主要职责：
- 获取指定笔记的所有题目（GET /api/review/quick/{note_id}）
- 提交快速复习答案（POST /api/review/quick/{note_id}/submit）

设计决策：
- 所有接口需要用户认证，且只能操作自己的数据
- 返回指定笔记下的所有 QuizItem，不区分是否到期
- 快速复习提交答案不受每日复习上限限制
- 如果没有题目，返回空列表（前端处理"暂无题目"提示）

## 影子题（`is_shadow=True`）在这里**可见性 + 可作答性**各有一道闸门
（2026-11 AI 审计 A-06 / F-B1-2，本模块是最严重的一处）

影子题是"重跑出题过程中还没转正的新题"，B1 已经把它们挡在复习队列
（`review_service._query_due_quizzes` / `get_review_stats`）之外，但本模块
**两个入口都漏了**：

- 列表：返回了影子题 ⇒ 用户看得见、点得进去；
- 提交：只按 `id + note_id + user_id` 取题 ⇒ 能对影子题作答并写出 `ReviewLog`。
  而 `review_logs.quiz_id` 是 **NO ACTION** 外键（`models/review_log.py`），
  `PRAGMA foreign_keys=ON` 下转正删影子行时会抛 `IntegrityError` ⇒ 整笔转正
  （含已转正的题与复用的旧题）回滚。

所以列表过滤，提交显式拒绝（**不静默成功**）：用户已经打开的那道题若在提交
时正好变成影子，会得到 409 `REVIEW_QUIZ_NOT_READY` 与一句能读懂的解释。
"""

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_db
from ..core.app_error import REVIEW_QUIZ_NOT_FOUND, REVIEW_QUIZ_NOT_READY, AppError
from ..models.user import User
from ..models.note import Note
from ..models.quiz_item import QuizItem
from ..api.auth import get_current_user_dependency
from ..schemas.review import (
    DueQuizResponse,
    DueQuizListResponse,
    SubmitAnswerRequest,
    SubmitAnswerResponse,
)
from ..services import review_service

router = APIRouter()


@router.get("/quick/{note_id}", response_model=DueQuizListResponse)
async def get_quick_review(
    note_id: str,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """
    获取指定笔记的所有题目，用于快速复习

    返回该笔记下当前用户的所有 QuizItem，
    不区分是否到期，方便用户上传后立即复习。
    回收站笔记不可快速复习（D1 决策：404 语义与资料不存在一致）。
    **影子题不返回**（生成中/未转正的新题对用户不存在，见模块 docstring）。
    """
    result = await db.execute(
        select(QuizItem)
        .join(Note, Note.id == QuizItem.note_id)
        .where(
            QuizItem.note_id == note_id,
            QuizItem.user_id == current_user.id,
            Note.trashed_at.is_(None),
            # 2026-11 AI 审计 A-06：与 `review_service._query_due_quizzes` 同口径
            QuizItem.is_shadow.is_(False),
        )
    )
    quizzes = list(result.scalars().all())

    return DueQuizListResponse(
        items=[DueQuizResponse.model_validate(q) for q in quizzes],
        total=len(quizzes),
    )


@router.post("/quick/{note_id}/submit", response_model=SubmitAnswerResponse)
async def submit_quick_review_answer(
    note_id: str,
    req: SubmitAnswerRequest,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """
    提交快速复习答案

    与普通复习提交不同，快速复习不受每日答题上限限制。
    用于"立即学习"场景，用户上传新文件后可立即复习。

    影子题（生成中/未转正）**拒绝**（409 `REVIEW_QUIZ_NOT_READY`）：
    静默成功会写出 `ReviewLog`，而转正删影子行时不会删它（NO ACTION 外键）
    ⇒ 整笔转正回滚；同时"作答一道用户看不见的题"本身也不成立。
    """
    # 校验题目属于指定笔记且属于当前用户
    quiz_result = await db.execute(
        select(QuizItem).where(
            QuizItem.id == req.quiz_id,
            QuizItem.note_id == note_id,
            QuizItem.user_id == current_user.id,
        )
    )
    quiz = quiz_result.scalars().first()
    if not quiz:
        raise AppError(REVIEW_QUIZ_NOT_FOUND, "题目不存在或不属于该笔记", 404)
    if quiz.is_shadow:
        # 不静默成功：列出影子题的入口已经堵上（见上面的列表端点），这里挡的是
        # "用户在过滤生效前就打开了这道题"以及"任何绕过列表直接提交 id"的路径。
        # 文案要说清**为什么不能答**以及**等什么** —— 这不是错误操作，是题还在生成。
        raise AppError(
            REVIEW_QUIZ_NOT_READY,
            "这道题还在生成中，暂时不能作答，请稍后重试",
            409,
        )

    result = await review_service.submit_answer(
        quiz_id=req.quiz_id,
        user_id=current_user.id,
        user_answer=req.user_answer,
        time_spent_ms=req.time_spent_ms,
        db=db,
        skip_daily_limit=True,
        skip_due_check=True,  # 快速复习保留免到期校验，见 docs/decisions.md#F-14
        self_rating=req.self_rating,
    )

    if "error" in result:
        # skip_daily_limit / skip_due_check 都开着，此处只可能是"题目不存在"
        raise AppError(REVIEW_QUIZ_NOT_FOUND, result["error"], 400)

    return SubmitAnswerResponse.from_service_result(result)
