"""
复习调度 API 模块

本模块提供复习调度相关的 HTTP 接口，包括获取到期题目、
提交答案、查看复习统计和复习历史等操作。

主要职责：
- 获取今日到期题目（GET /api/review/due）
- 提交答案（POST /api/review/submit）
- **卡片直接复习**（GET /api/review/cards/due、POST /api/review/cards/{id}/submit）
- 获取复习统计（GET /api/review/stats）

（2026-11-19 C1：GET /history 孤儿端点已删除——复习历史无任何页面消费，
身世与复活配方见 docs/orphan-endpoints-archive.md。）
- 获取复习提醒概览（GET /api/review/reminders）

设计决策：
- 所有接口需要用户认证，且只能操作自己的数据
- 提交答案后即时返回判分结果和 SM-2 更新信息
- 到期题目按 next_review_at 升序排列
- /reminders 端点放在所有路径参数路由之前，避免 "reminders" 被识别为 review_id
- 卡片复习与答题复习是**两条并行路径**：卡片复习没有题目，走四档自评，
  不受每日答题限额约束（限额针对答题）
"""

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_db
from ..core.app_error import (
    CARD_NOT_FOUND,
    CARD_REVIEW_STATE_UNAVAILABLE,
    DAILY_REVIEW_LIMIT_REACHED,
    REVIEW_QUIZ_NOT_FOUND,
    REVIEW_REMINDERS_FAILED,
    AppError,
)
from ..models.knowledge_card import KnowledgeCard
from ..models.note import Note
from ..models.review_log import ReviewLog
from ..models.user import User
from ..api.auth import get_current_user_dependency
from ..models.review_state import ITEM_TYPE_CARD
from ..schemas.review import (
    CardReviewItem,
    CardReviewListResponse,
    CardReviewSubmitRequest,
    CardReviewSubmitResponse,
    DueQuizResponse,
    DueQuizListResponse,
    SubmitAnswerRequest,
    SubmitAnswerResponse,
    ReviewStatsResponse,
    ReminderResponse,
)
from ..services import (
    mastery_service,
    review_service,
    review_state_service,
    scheduler_service,
    user_settings_service,
)
from ..services.notification_service import NotificationService

router = APIRouter()

# 模块级通知服务实例，避免每次请求重复创建
_notification_service = NotificationService()
logger = logging.getLogger(__name__)


async def _effective_daily_limit(db: AsyncSession, user_id: str) -> int:
    """该用户当前生效的每日结算上限（用户覆盖 → 环境默认）"""
    values = await user_settings_service.get_effective_settings(db, user_id)
    return int(values["daily_review_limit"])


@router.get("/due", response_model=DueQuizListResponse)
async def get_due_quizzes(
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
    limit: int = Query(50, ge=1, le=200),
):
    """
    获取今日到期复习题目

    返回 next_review_at <= 当前时间的题目（含新题目），
    按到期时间升序排列，最过期的优先。

    ## ⚠️ 列表**不按每日配额截断**（B 方案，2026-10-20 改）

    配额只影响**能不能提交**（由 `remaining_quota` 表达，前端据此置灰未答题的
    提交按钮），不影响**能不能看**。

    改之前是"配额用尽就返回空列表"，于是前端直接跳复习完成页 ——
    用户看不到今天还剩多少、也看不到已答过的题（而回看正是想法 8 的诉求），
    且"提前置灰"那套 UI 永远不显示（截图实测确认）。

    `remaining_quota` 与列表在**同一次查询里**算出，口径必然一致；
    前端若自己拿 `/review/stats` 的 `today_done` 去减，两次请求之间
    用户可能刚提交过一道，会算错。
    """
    daily_max = await _effective_daily_limit(db, current_user.id)
    items, remaining = await review_service.get_due_quizzes(
        user_id=current_user.id,
        db=db,
        limit=limit,
        daily_max=daily_max,
    )
    return DueQuizListResponse(
        items=[DueQuizResponse.model_validate(q) for q in items],
        total=len(items),
        remaining_quota=remaining,
        daily_limit=daily_max,
    )


@router.post("/submit", response_model=SubmitAnswerResponse)
async def submit_answer(
    req: SubmitAnswerRequest,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """
    提交答案

    判断正误，更新 SM-2 调度参数，记录复习日志。
    返回判分结果和下次复习时间。

    简答题的自动判分不可信：首次提交（不带 self_rating）只落一条占位记录、
    不推进调度，响应中 needs_self_assessment=true；用户自评后再次提交
    （带 self_rating）才真正推进 SM-2。
    """
    result = await review_service.submit_answer(
        quiz_id=req.quiz_id,
        user_id=current_user.id,
        user_answer=req.user_answer,
        time_spent_ms=req.time_spent_ms,
        db=db,
        self_rating=req.self_rating,
        use_semantic_grading=req.use_semantic_grading,
        daily_max=await _effective_daily_limit(db, current_user.id),
    )

    if "error" in result:
        # 限额用尽与"题目不存在"是**两种不同的用户处境**：前者应当直接进入
        # "今日已完成"页，后者是错误。因此给两个分支不同的 error_code，
        # 前端按 code 分流（不再匹配中文文案）。
        if "上限" in result["error"]:
            raise AppError(DAILY_REVIEW_LIMIT_REACHED, result["error"], 429)
        raise AppError(REVIEW_QUIZ_NOT_FOUND, result["error"], 404)

    return SubmitAnswerResponse.from_service_result(result)


@router.get("/stats", response_model=ReviewStatsResponse)
async def get_review_stats(
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """
    获取复习统计数据

    包括今日待复习数、已完成数、正确率，以及累计统计。
    """
    stats = await review_service.get_review_stats(
        user_id=current_user.id,
        db=db,
        daily_max=await _effective_daily_limit(db, current_user.id),
    )
    return ReviewStatsResponse(**stats)


@router.get("/cards/due", response_model=CardReviewListResponse)
async def list_due_cards(
    limit: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """列出当前到期可复习的**卡片**（阶段 3.12：卡片可直接复习）

    解决的问题（overhaul-plan 症状 L-5）：旧模型下调度参数只存在于
    `quiz_items` 上，因此**没有生成过题目的卡片永远无法进入复习队列**
    —— 实测 1183 张卡片中大量卡片从未被复习过。

    本接口从 `review_states` 读取 `item_type='card'` 的到期项，
    与"答题复习"是并行的两条路径。

    注意：只返回已存在于 `review_states` 的卡片。存量数据需先跑
    `scripts/migrate_review_states.py` 补建。
    """
    states = await review_state_service.list_due_states(
        db,
        current_user.id,
        item_type=ITEM_TYPE_CARD,
        limit=limit,
    )
    if not states:
        # 即使本页为空也要给出真实总数（可能全被回收站过滤掉了），
        # 否则前端无法区分"没有到期卡片"与"这一页恰好没有"
        total = await review_state_service.count_due_cards(db, current_user.id)
        return CardReviewListResponse(items=[], total=total)
    card_ids = [s.item_id for s in states]
    cards = {
        c.id: c
        for c in (
            await db.execute(
                select(KnowledgeCard).where(
                    KnowledgeCard.id.in_(card_ids),
                    KnowledgeCard.user_id == current_user.id,
                    # 回收站笔记的卡片不进复习队列
                    or_(
                        KnowledgeCard.note_id.is_(None),
                        select(Note.id)
                        .where(
                            Note.id == KnowledgeCard.note_id,
                            Note.trashed_at.is_(None),
                        )
                        .exists(),
                    ),
                )
            )
        )
        .scalars()
        .all()
    }

    items: list[CardReviewItem] = []
    for state in states:
        card = cards.get(state.item_id)
        if card is None:
            # 卡片已删或笔记进了回收站：跳过。
            # （purge/重跑自 2026-11 起会同步清理 review_states —— 见
            # note_service.purge_note 步骤 3.7 与 api/understanding.py 重跑块；
            # 本跳过仅是防御性兜底，不再依赖"删除时另行清理"这个从未兑现的假设。）
            continue
        items.append(
            CardReviewItem(
                card_id=card.id,
                title=card.title,
                content=card.content,
                summary=card.summary,
                card_type=card.card_type.value if hasattr(card.card_type, "value") else str(card.card_type),
                chapter_title=card.chapter_title,
                note_id=card.note_id,
                mastery_level=float(card.mastery_level or 0.0),
                interval_days=state.interval_days,
                repetition=state.repetition,
                easiness_factor=state.easiness_factor,
                next_review_at=state.next_review_at,
                review_count=state.review_count,
                lapses=state.lapses,
            )
        )

    # `total` 是**真正到期的卡片总数**，不是本页条数。
    #
    # 为什么必须区分：卡片复习**不受每日答题限额约束**（见 submit_card_review
    # 的说明），真库实测 1183 张卡片全部处于到期状态。若 total 只报本页条数，
    # 用户复习完 20 张会以为已经清空队列 —— 而实际上还剩 1163 张。
    # 这个数字是他决定"要不要继续"的唯一依据。
    total = await review_state_service.count_due_cards(db, current_user.id)
    return CardReviewListResponse(items=items, total=total)


@router.post("/cards/{card_id}/submit", response_model=CardReviewSubmitResponse)
async def submit_card_review(
    card_id: str,
    req: CardReviewSubmitRequest,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """提交一次**卡片级**复习（阶段 3.12）

    与 `/review/submit` 的区别：这里没有题目，用户直接对卡片自评
    "想起来没有"（四档）。这对**没有生成过题目的卡片**是唯一的复习途径。

    流程：
    1. 校验卡片归属
    2. 用四档自评作为 quality 跑 SM-2
    3. 双写 review_states（卡片维度）与 ReviewLog（quiz_id 为空）
    4. 刷新卡片掌握度

    设计决策：
    - 不检查每日答题上限：卡片复习是"轻量回顾"，与答题限额分开计（限额针对答题）
    - `quiz_id` 允许为空（见 ReviewLog 模型的说明）：卡片级复习没有题目
    """
    card = (
        (
            await db.execute(
                select(KnowledgeCard).where(
                    KnowledgeCard.id == card_id,
                    KnowledgeCard.user_id == current_user.id,
                )
            )
        )
        .scalars()
        .first()
    )
    if card is None:
        raise AppError(CARD_NOT_FOUND, "卡片不存在", 404)

    state = await review_state_service.get_state(
        db,
        current_user.id,
        ITEM_TYPE_CARD,
        card_id,
    )
    if state is None:
        raise AppError(CARD_REVIEW_STATE_UNAVAILABLE, "卡片复习状态不可用", 404)

    quality = max(0, min(5, int(req.self_rating)))
    now = datetime.now(timezone.utc)

    # 与 `/review/submit` 共用同一个调度入口（阶段 3.6）。
    #
    # 改造前这里是一份**手抄的 SM-2 调用**：卡片复习与答题复习各算一次，
    # 于是任何调度改动都要改两遍。换 FSRS 时如果只改了答题那条路径，
    # 卡片复习会继续按 SM-2 排期，而两者写的是同一批 review_states 行 ——
    # 同一张卡在两条路径间来回切换会得到互相矛盾的间隔。
    # 现在两条路径都走 `scheduler_service.advance`。
    effective = await user_settings_service.get_effective_settings(db, current_user.id)
    outcome = scheduler_service.advance(
        state,
        quality,
        method="self_rating",
        now=now,
        settings=user_settings_service.scheduling_settings(effective),
    )
    await review_state_service.apply_schedule_result(
        db,
        current_user.id,
        ITEM_TYPE_CARD,
        card_id,
        outcome=outcome,
        quality=quality,
        now=now,
    )

    # 事件流：quiz_id 为空表示卡片级复习；card_id 让记录能归到具体卡片
    db.add(
        ReviewLog(
            user_id=current_user.id,
            quiz_id=None,
            card_id=card_id,
            note_id=card.note_id,
            user_answer=req.user_answer or "",
            is_correct=quality >= 3,
            quality=quality,
            self_rating=quality,
            grading_method="self_rating",
            # 阶段 3.6：卡片复习**一定**有调度（没有占位提交这条路），
            # 所以这两个字段恒有值 —— 它同时也是最干净的校准数据来源：
            # 自评档位明确、无机器判分噪声。
            rating=outcome.rating,
            predicted_retention=outcome.predicted_retention,
            item_type="card",
            time_spent_ms=req.time_spent_ms,
            review_at=now,
        )
    )
    await db.commit()

    await mastery_service.refresh_card_mastery(card_id, db, user_id=current_user.id)

    return CardReviewSubmitResponse(
        card_id=card_id,
        quality=quality,
        is_correct=quality >= 3,
        interval_days=outcome.interval_days,
        repetition=outcome.repetition,
        easiness_factor=outcome.easiness_factor,
        next_review_at=outcome.next_review_at,
        mastery_level=float(card.mastery_level or 0.0),
        # 阶段 3.6：把"为什么给这个间隔"的依据一并返回。
        # 用户看到"下次 20 天后"时，唯一的解释就是 S 与 R ——
        # 只给一个天数等于要求用户盲信调度器。
        stability=outcome.stability,
        difficulty=outcome.difficulty,
        predicted_retention=outcome.predicted_retention,
    )


@router.get("/reminders", response_model=ReminderResponse)
async def get_reminders(
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """
    获取复习提醒概览

    返回当前用户的复习提醒数据，包括：
    - due_count: 已到期或尚未安排复习的题目数
    - due_in_1h_count: 未来 1 小时内到期的题目数
    - weak_point_count: 掌握度低于 60 的知识卡片数
    - last_reminded_at: 上次提醒时间（暂未持久化，固定为 None）

    注意：本路由需放在任何 /{review_id} 路径参数路由之前，
    避免 "reminders" 被识别为 review_id。
    """
    try:
        reminders = await _notification_service.get_reminders(user_id=current_user.id, db=db)
        return ReminderResponse(**reminders)
    except (HTTPException, AppError):
        # 透传**已知的错误契约异常**，交给上层统一渲染：
        #   - HTTPException：需要额外响应头的场景（本文件当前用不到，但保持透传语义）；
        #   - AppError：统一错误契约的业务异常（阶段 0.11 起服务层的标准抛法）。
        # ⚠️ 这里必须是元组而不是只写 HTTPException：下面的 `except Exception` 会把
        #    任何 AppError 吞成 500 REVIEW_REMINDERS_FAILED —— 那等于把一个真实的
        #    4xx（比如"卡片不存在"）谎报成服务端故障，而两者的状态码与 error_code
        #    都不同，前端的按码分流会静默走错分支。这正是"统一错误契约"最容易
        #    被局部兜底破坏的地方：异常类型换了，兜底的形状没跟着换。
        raise
    except Exception as e:
        logger.error(
            "获取复习提醒失败: user_id=%s, err=%s",
            current_user.id,
            e,
            exc_info=True,
        )
        raise AppError(REVIEW_REMINDERS_FAILED, "获取复习提醒数据失败", 500) from e
