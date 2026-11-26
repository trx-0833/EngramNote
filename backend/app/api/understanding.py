"""
AI 理解管道 API 模块（C3 拆分后的理解调度部分）

本模块只保留理解调度：触发理解管道与查看理解产物（状态 / 章节摘要 / 笔记卡片）。
卡片 CRUD、题目生成与题目 CRUD 拆到 `app/api/cards.py`；
RAG 问答与空态建议拆到 `app/api/qa_stream.py`。
三个模块仍由 router.py 以同一个 /understanding 前缀挂载，拆分前后的
对外 URL 逐字节一致。

主要职责：
- 触发理解管道（POST /api/understanding/{note_id}/start）
- 查询理解状态（GET /api/understanding/{note_id}/status）
- 获取章节摘要（GET /api/understanding/{note_id}/chapters）
- 获取笔记知识卡片（GET /api/understanding/{note_id}/cards）

设计决策：
- 所有接口需要用户认证，且只能操作自己的数据
- 只有 cleaned / learning_failed / archived 状态的笔记可以触发理解
- archived 笔记重跑前必须先以 confirm=false 获取影响数量（见 docs/decisions.md#F-02）
"""

import logging

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core import i18n
from ..core.app_error import (
    NOTE_NOT_FOUND,
    NOTE_STATUS_INVALID,
    UNDERSTANDING_DISPATCH_FAILED,
    UNDERSTANDING_IN_PROGRESS,
    AppError,
)
from ..database import get_db
from ..models.note import NoteStatus
from ..models.user import User
from ..models.knowledge_card import KnowledgeCard
from ..models.quiz_item import QuizItem
from ..models.review_log import ReviewLog

# B5：删除题目要级联清 review_states（它没有外键，数据库不会替你做）
from ..models.card_relation import CardRelation
from ..api.auth import get_current_user_dependency
from ..schemas.knowledge import (
    UnderstandingStartRequest,
    UnderstandingImpact,
    UnderstandingStartResponse,
    UnderstandingStatusResponse,
    ChapterSummary,
    ChapterSummaryListResponse,
    KnowledgeCardResponse,
    KnowledgeCardListResponse,
)
from ..services.note_service import get_note_detail
from ..tasks.dispatch import dispatch
from ..tasks.understand_tasks import understand_document_task
from ..utils.insert_order import oldest_first

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post("/{note_id}/start", response_model=UnderstandingStartResponse)
async def start_understanding(
    note_id: str,
    req: UnderstandingStartRequest = UnderstandingStartRequest(),
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """
    触发笔记理解管道

    仅对 cleaned / learning_failed / archived 状态的笔记有效。
    archived 笔记重新理解会清空全部旧产物（卡片/题目/复习记录/图谱关系），
    必须先以 confirm=false 调用获取影响数量，用户确认后带 confirm=true 再次调用（见 docs/decisions.md#F-02）。
    """
    note = await get_note_detail(db, note_id, current_user.id)
    if not note:
        raise AppError(NOTE_NOT_FOUND, "笔记不存在", 404)

    if note.status == NoteStatus.learning:
        # 进行中禁止重复触发，见 docs/decisions.md#F-29
        raise AppError(
            UNDERSTANDING_IN_PROGRESS,
            "理解任务正在进行中，请等待完成",
            409,
        )

    if note.status not in (NoteStatus.cleaned, NoteStatus.learning_failed, NoteStatus.archived):
        raise AppError(
            NOTE_STATUS_INVALID,
            f"笔记当前状态为 {note.status.value}，只有 cleaned、learning_failed 或 archived 状态可以触发理解",
            400,
            params={"status": note.status.value},
        )

    # archived 笔记未确认时，只返回影响数量，不执行任何操作（见 docs/decisions.md#F-02）
    if note.status == NoteStatus.archived and not req.confirm:
        impact = await _count_understanding_impact(db, note_id)
        return UnderstandingStartResponse(
            id=note_id,
            status=note.status,
            message=i18n.localize(
                "重新理解将以新结果替换旧内容：新卡片生成成功后自动替换，"
                "失败时旧内容保持不变。同内容卡片的复习进度会保留。",
                "Re-running understanding will replace old content with new results: "
                "replacement happens automatically after the new cards are successfully generated. "
                "If generation fails, existing content is kept unchanged. "
                "Review progress for cards with identical content is preserved.",
            ),
            requires_confirm=True,
            impact=impact,
        )

    # C4（2026-11-20）：影子模式取代"先删光再跑"——
    #
    # 改造前（至 2026-11-19）：确认后**先**批量删除旧产物（卡片/题目/复习记录/
    # 图谱关系）并 commit，**再**触发新任务。失败窗口：删完到新任务成功之间
    # 任何一步挂掉，旧数据永久丢失（审计 01-B2 的核心结构问题）。
    #
    # 改造后：新卡片以 `is_shadow=True` 标记生成（对用户不可见、不进复习队列），
    # 任务**成功**后由 shadow_promotion.promote_shadow_cards 单事务转正
    # （去标记 + 清旧卡），**失败**则 cleanup_shadow_cards 只删影子、旧卡原封不动。
    # 同内容卡片由 save_cards_idempotent 的内容寻址复用保留（不建影子副本），
    # 复习记录跟旧卡走（方案 A，主人拍板）。
    #
    # 删除路径里原来还有两件事，都由 promote_shadow_cards / cleanup_shadow_cards
    # 接管：review_states 的孤儿清理（01-M2 的病根）和跨笔记外键的置空
    # （quiz_items.card_id 指向本篇卡片时在删除时撞外键）。影子转正在单事务里
    # 做同样的置空与清理，不再有"删了一半崩溃"的中间态。

    # 更新状态为 learning
    note.status = NoteStatus.learning
    note.error_message = None
    await db.commit()
    await db.refresh(note)
    # 状态写穿镜像
    from ..services.vault_meta import write_note_meta

    write_note_meta(note)

    # 触发 Celery 理解任务（2026-11 审计 01-B2 兜底）：
    # 此前 dispatch 是裸调用——broker 投递失败时旧产物已删、新任务没跑，
    # 笔记永远停在 learning。现在投递失败就落到可重试的失败态并如实报错，
    # 不再谎称"理解任务已触发"。
    # C4（2026-11-20）：dispatch 带 shadow=True——旧产物不再预先删除。
    try:
        dispatch(understand_document_task, note_id, shadow=True)
    except Exception as exc:
        logger.error("重跑理解任务投递失败: note_id=%s, %s", note_id, exc)
        note.status = NoteStatus.learning_failed
        note.error_message = "理解任务投递失败（可重试）：任务队列暂时不可用"
        await db.commit()
        await db.refresh(note)
        write_note_meta(note)
        raise AppError(
            UNDERSTANDING_DISPATCH_FAILED,
            "理解任务投递失败（任务队列暂时不可用），旧内容未受影响，请稍后重试",
            status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc

    return UnderstandingStartResponse(
        id=note_id,
        status=NoteStatus.learning,
        message=i18n.localize("理解任务已触发", "Understanding task started"),
    )


async def _count_understanding_impact(db: AsyncSession, note_id: str) -> UnderstandingImpact:
    """统计重新理解将影响的旧产物数量（见 docs/decisions.md#F-02）

    C4 之后只计非影子卡（影子卡是"正在生成中的新卡"，不属于"将被替换的旧产物"）。
    """
    from sqlalchemy import func as sa_func

    cards = (
        await db.execute(
            select(sa_func.count())
            .select_from(KnowledgeCard)
            .where(
                KnowledgeCard.note_id == note_id,
                KnowledgeCard.is_shadow.is_(False),
            )
        )
    ).scalar() or 0

    quizzes = (
        await db.execute(
            select(sa_func.count())
            .select_from(QuizItem)
            .where(
                QuizItem.note_id == note_id,
                # B1：影子题是"正在生成/上一次失败残留的新题"，不是"将被替换的旧产物"，
                # 与上面 cards 的 `is_shadow.is_(False)` 同一口径。否则重跑确认框里
                # 的"将替换 N 道题"会把没转正的影子算进去（虚高）。
                QuizItem.is_shadow.is_(False),
            )
        )
    ).scalar() or 0

    review_logs = (
        await db.execute(select(sa_func.count()).select_from(ReviewLog).where(ReviewLog.note_id == note_id))
    ).scalar() or 0

    relations = 0
    card_ids_result = await db.execute(
        select(KnowledgeCard.id).where(
            KnowledgeCard.note_id == note_id,
            KnowledgeCard.is_shadow.is_(False),
        )
    )
    card_ids = [row[0] for row in card_ids_result.all()]
    if card_ids:
        relations = (
            await db.execute(
                select(sa_func.count())
                .select_from(CardRelation)
                .where(
                    or_(
                        CardRelation.card_id_1.in_(card_ids),
                        CardRelation.card_id_2.in_(card_ids),
                    )
                )
            )
        ).scalar() or 0

    return UnderstandingImpact(
        cards=cards,
        quizzes=quizzes,
        review_logs=review_logs,
        relations=relations,
    )


@router.get("/{note_id}/status", response_model=UnderstandingStatusResponse)
async def get_understanding_status(
    note_id: str,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """查询笔记理解状态"""
    note = await get_note_detail(db, note_id, current_user.id)
    if not note:
        raise AppError(NOTE_NOT_FOUND, "笔记不存在", 404)

    return UnderstandingStatusResponse(
        id=note.id,
        status=note.status,
        error_message=note.error_message,
    )


@router.get("/{note_id}/chapters", response_model=ChapterSummaryListResponse)
async def get_chapter_summaries(
    note_id: str,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """获取笔记的章节摘要列表"""
    note = await get_note_detail(db, note_id, current_user.id)
    if not note:
        raise AppError(NOTE_NOT_FOUND, "笔记不存在", 404)

    # 查询该笔记的知识卡片，按章节分组
    #
    # 章节顺序由**首次出现**决定（`chapter_map` 是 dict，插入序即最终顺序），
    # 所以"哪张卡先出现"是有语义的：同一刻度内写出的卡片（理解管道一次写一整批）
    # `created_at` 逐字节相同时，不 tiebreak 会让章节顺序在两次请求间变化。
    result = await db.execute(
        select(KnowledgeCard)
        .where(
            KnowledgeCard.note_id == note_id,
            KnowledgeCard.user_id == current_user.id,
            # C4：影子卡对用户不可见
            KnowledgeCard.is_shadow.is_(False),
        )
        .order_by(*oldest_first(KnowledgeCard.created_at))
    )
    cards = result.scalars().all()

    # 按章节分组
    chapter_map = {}
    for card in cards:
        title = card.chapter_title or "未命名章节"
        if title not in chapter_map:
            chapter_map[title] = {
                "chapter_title": title,
                "summary": card.summary or "",
                "card_count": 0,
            }
        chapter_map[title]["card_count"] += 1

    chapters = [
        ChapterSummary(
            chapter_index=i,
            chapter_title=data["chapter_title"],
            summary=data["summary"],
            card_count=data["card_count"],
        )
        for i, data in enumerate(chapter_map.values())
    ]

    return ChapterSummaryListResponse(note_id=note_id, chapters=chapters)


@router.get("/{note_id}/cards", response_model=KnowledgeCardListResponse)
async def get_note_cards(
    note_id: str,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(999, ge=1, le=9999),
):
    """获取笔记关联的知识卡片"""
    note = await get_note_detail(db, note_id, current_user.id)
    if not note:
        raise AppError(NOTE_NOT_FOUND, "笔记不存在", 404)

    # 计算总数
    #
    # C4（2026-11-25，Y4）：影子卡对用户不可见 —— 与同文件 `get_chapter_summaries`
    # (`:277`)、`api/cards.py` 的 `/cards`(`:86`) 与 `/questions`(`:385`/`:400`)
    # **同一口径**。此前这里与下面的列表都漏了这条过滤，后果不是"多一张卡"：
    # 同一篇笔记同时存在三个数 ——
    #
    #     GET /understanding/{note_id}/cards → total 含影子
    #     GET /understanding/cards?note_id=… → total 不含影子
    #     GET /understanding/{note_id}/chapters → 各章 card_count 合计 不含影子
    #
    # 而且列表**直接返回**影子卡（用户看到重跑中的中间产物）。影子态并不罕见：
    # 重跑理解是常规操作，"重跑进行中 / 重跑失败残留"都会留下 `is_shadow=1`。
    count_query = (
        select(func.count())
        .select_from(KnowledgeCard)
        .where(
            KnowledgeCard.note_id == note_id,
            KnowledgeCard.user_id == current_user.id,
            # C4：影子卡对用户不可见（count 与 list 必须同口径，否则"共 N 张"与最后一页对不上）
            KnowledgeCard.is_shadow.is_(False),
        )
    )
    total = (await db.execute(count_query)).scalar() or 0

    # 分页查询
    # 2026-11 审计 04-U03：响应 schema 不含 embedding（4KB/行 BLOB 读出来即扔，
    # 999 行实测慢 3.5×；page_size 上限 9999 时可拖 40MB 向量）——显式列只取
    # KnowledgeCardResponse 声明的字段，from_attributes 对 Row 一样生效。
    query = (
        select(
            KnowledgeCard.id,
            KnowledgeCard.user_id,
            KnowledgeCard.note_id,
            KnowledgeCard.card_type,
            KnowledgeCard.title,
            KnowledgeCard.content,
            KnowledgeCard.summary,
            KnowledgeCard.chapter_title,
            KnowledgeCard.source_text,
            KnowledgeCard.metadata_,
            KnowledgeCard.card_category,
            KnowledgeCard.is_key_point,
            KnowledgeCard.is_difficulty,
            KnowledgeCard.mastery_level,
            KnowledgeCard.source_note_ids,
            KnowledgeCard.parent_card_id,
            KnowledgeCard.created_at,
            KnowledgeCard.updated_at,
        )
        .where(
            KnowledgeCard.note_id == note_id,
            KnowledgeCard.user_id == current_user.id,
            # C4（2026-11-25，Y4）：影子卡对用户不可见 —— 与上面 count 的条件**逐字对齐**，
            # 也与同文件 `:277`／`api/cards.py:86` 一致（见 count 上方的说明）
            KnowledgeCard.is_shadow.is_(False),
        )
        # 分页 ⇒ 必须是全序：并列行的先后没有承诺（实测当前计划是「最旧在前」），
        # 翻页的稳定性与"最新在前"都靠插入序 tiebreak
        .order_by(*oldest_first(KnowledgeCard.created_at))
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    result = await db.execute(query)
    cards = list(result.all())

    return KnowledgeCardListResponse(
        items=[KnowledgeCardResponse.model_validate(card) for card in cards],
        total=total,
        page=page,
        page_size=page_size,
    )
