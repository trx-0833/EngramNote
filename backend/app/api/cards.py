"""
知识卡片与题目 API 模块（C3 拆分自 understanding.py）

本模块承载知识卡片的 CRUD、卡片查重、题目生成触发与题目 CRUD。
URL 前缀不变：router.py 仍以 /understanding 前缀挂载本模块，
拆分前后的对外路径逐字节一致。

主要职责：
- 获取所有知识卡片（GET /api/understanding/cards）
- 获取知识卡片详情（GET /api/understanding/cards/{card_id}）
- 编辑知识卡片（PUT /api/understanding/cards/{card_id}）
- 删除知识卡片（DELETE /api/understanding/cards/{card_id}）
- 卡片查重建议（GET /api/understanding/{note_id}/duplicates）
- 触发题目生成（POST /api/understanding/{note_id}/generate-questions）
- 获取笔记题目（GET /api/understanding/{note_id}/questions）
- 获取所有题目（GET /api/understanding/questions）
- 编辑题目（PUT /api/understanding/questions/{quiz_id}）
- 删除题目（DELETE /api/understanding/questions/{quiz_id}）

设计决策：
- 所有接口需要用户认证，且只能操作自己的数据
- 删除卡片/题目必须显式级联清理关联行（review_logs / review_states /
  card_relations），SQLite 不会替你做（详见各端点内的注释）
"""

import json
from typing import List, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy import delete as sql_delete, func, or_, select, update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession

from ..core import i18n
from ..core.app_error import (
    CARD_NOT_FOUND,
    NOTE_NOT_FOUND,
    QUIZ_OPTIONS_REQUIRED,
    REVIEW_QUIZ_NOT_FOUND,
    UNDERSTANDING_NO_CARDS,
    AppError,
)
from ..database import get_db
from ..models.note import Note
from ..models.user import User
from ..models.knowledge_card import KnowledgeCard
from ..models.quiz_item import QuizItem, QuestionType
from ..models.review_log import ReviewLog
from ..models.review_state import ITEM_TYPE_QUIZ, ReviewState
from ..models.card_relation import CardRelation
from ..api.auth import get_current_user_dependency
from ..schemas.knowledge import (
    KnowledgeCardResponse,
    KnowledgeCardListResponse,
    CardUpdateRequest,
    CardDuplicateListResponse,
    QuizItemResponse,
    QuizItemListResponse,
    QuizItemUpdateRequest,
    GenerateQuestionsResponse,
)
from ..services.note_service import get_note_detail
from ..services.understanding_service import detect_card_duplicates
from ..tasks.dispatch import dispatch
from ..tasks.understand_tasks import generate_questions_task
from ..utils.insert_order import newest_first, oldest_first

router = APIRouter()


@router.get("/cards", response_model=KnowledgeCardListResponse)
async def get_all_cards(
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(999, ge=1, le=9999),
    note_id: Optional[str] = Query(None),
    keyword: Optional[str] = Query(None, description="搜索关键词，匹配标题或内容"),
):
    """获取当前用户所有知识卡片（分页），支持关键词搜索"""
    # 构建查询条件
    conditions = [KnowledgeCard.user_id == current_user.id]
    # 回收站笔记的卡片暂不可见（note_id 为 NULL 的独立/提升卡片保留）
    conditions.append(Note.not_trashed(KnowledgeCard.note_id))
    # C4（2026-11-20）：影子卡对用户不可见——
    # 重跑理解期间新卡带 is_shadow=True 标记，成功后由转正函数去标记
    conditions.append(KnowledgeCard.is_shadow.is_(False))
    if note_id:
        conditions.append(KnowledgeCard.note_id == note_id)
    if keyword:
        # 转义 SQL 通配符（见 docs/decisions.md#F-32）
        escaped = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        conditions.append(
            or_(
                KnowledgeCard.title.ilike(f"%{escaped}%", escape="\\"),
                KnowledgeCard.content.ilike(f"%{escaped}%", escape="\\"),
            )
        )

    # 计算总数
    count_query = select(func.count()).select_from(KnowledgeCard).where(*conditions)
    total = (await db.execute(count_query)).scalar() or 0

    # 分页查询（JOIN notes 表获取笔记标题）
    #
    # ⚠️ 排序必须是**全序**：同一次理解管道写出的几十张卡 `created_at` 落在同一个
    # 15.6ms 刻度上，并列行的先后**没有任何承诺** —— 实测当前查询计划给的是
    # 「最旧在前」，也就是第 1 页显示的是最旧的那批卡；一旦计划变化，`OFFSET/LIMIT`
    # 还会跨页重复或漏行。tiebreak 用插入序 rowid（见 `utils.insert_order`）。
    # 这里 JOIN 了 `notes`，**必须**写表名前缀（`knowledge_cards.rowid`）：
    # 裸 `rowid` 在两张表都有的 JOIN 里是 `ambiguous column name`，直接 500。

    query = (
        select(KnowledgeCard, Note.title)
        .join(Note, KnowledgeCard.note_id == Note.id, isouter=True)
        .where(*conditions)
        .order_by(*newest_first(KnowledgeCard.created_at, "knowledge_cards"))
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    result = await db.execute(query)
    rows = result.all()

    items = []
    for card, note_title in rows:
        item = KnowledgeCardResponse.model_validate(card)
        # note_id 为 NULL 的是独立/提升卡片；note_id 指向已物理删除笔记的为悬挂引用
        item.note_title = note_title or ("独立卡片" if card.note_id is None else "已删除的笔记")
        items.append(item)

    return KnowledgeCardListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/cards/{card_id}", response_model=KnowledgeCardResponse)
async def get_card_detail(
    card_id: str,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """获取知识卡片详情"""
    result = await db.execute(
        select(KnowledgeCard).where(
            KnowledgeCard.id == card_id,
            KnowledgeCard.user_id == current_user.id,
            # C4: 影子卡不可见
            KnowledgeCard.is_shadow.is_(False),
        )
    )
    card = result.scalars().first()
    if not card:
        raise AppError(CARD_NOT_FOUND, "知识卡片不存在", 404)

    # JOIN Note 表获取笔记标题（note_id 为 NULL 的是独立/提升卡片）
    note_title = None
    if card.note_id is not None:
        note_result = await db.execute(select(Note.title).where(Note.id == card.note_id))
        note_title_row = note_result.first()
        note_title = note_title_row[0] if note_title_row else "已删除的笔记"
    else:
        note_title = "独立卡片"

    item = KnowledgeCardResponse.model_validate(card)
    item.note_title = note_title
    return item


@router.put("/cards/{card_id}", response_model=KnowledgeCardResponse)
async def update_card(
    card_id: str,
    req: CardUpdateRequest,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """编辑知识卡片的标题和内容"""
    result = await db.execute(
        select(KnowledgeCard).where(
            KnowledgeCard.id == card_id,
            KnowledgeCard.user_id == current_user.id,
            # C4: 影子卡不可见
            KnowledgeCard.is_shadow.is_(False),
        )
    )
    card = result.scalars().first()
    if not card:
        raise AppError(CARD_NOT_FOUND, "知识卡片不存在", 404)

    if req.title is not None:
        card.title = req.title
    if req.content is not None:
        card.content = req.content
    await db.commit()
    await db.refresh(card)

    # JOIN Note 表获取笔记标题（note_id 为 NULL 的是独立/提升卡片）
    note_title = None
    if card.note_id is not None:
        note_result = await db.execute(select(Note.title).where(Note.id == card.note_id))
        note_title_row = note_result.first()
        note_title = note_title_row[0] if note_title_row else "已删除的笔记"
    else:
        note_title = "独立卡片"

    item = KnowledgeCardResponse.model_validate(card)
    item.note_title = note_title
    return item


@router.delete("/cards/{card_id}", status_code=204)
async def delete_card(
    card_id: str,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """删除知识卡片及关联的题目、复习记录和图谱关系"""
    result = await db.execute(
        select(KnowledgeCard).where(
            KnowledgeCard.id == card_id,
            KnowledgeCard.user_id == current_user.id,
            # C4: 影子卡不可见
            KnowledgeCard.is_shadow.is_(False),
        )
    )
    card = result.scalars().first()
    if not card:
        raise AppError(CARD_NOT_FOUND, "知识卡片不存在", 404)

    # 删除关联的卡片关系
    await db.execute(
        sql_delete(CardRelation).where(
            or_(
                CardRelation.card_id_1 == card_id,
                CardRelation.card_id_2 == card_id,
            )
        )
    )

    # 解除子卡片的父级引用（parent_card_id 自引用外键为 NO ACTION，需先置 NULL）
    await db.execute(
        sql_update(KnowledgeCard).where(KnowledgeCard.parent_card_id == card_id).values(parent_card_id=None)
    )

    # 删除关联的复习记录
    quiz_ids_result = await db.execute(select(QuizItem.id).where(QuizItem.card_id == card_id))
    quiz_ids = [row[0] for row in quiz_ids_result.all()]
    if quiz_ids:
        await db.execute(sql_delete(ReviewLog).where(ReviewLog.quiz_id.in_(quiz_ids)))

    # 删除关联的题目（Core 批量删除立即执行，确保先于卡片本身的 DELETE，
    # 避免 ORM flush 排序不确定导致 quiz_items 外键约束失败）
    await db.execute(sql_delete(QuizItem).where(QuizItem.card_id == card_id))
    await db.delete(card)
    await db.commit()


@router.get("/{note_id}/duplicates", response_model=CardDuplicateListResponse)
async def get_card_duplicates(
    note_id: str,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """
    获取笔记的卡片去重建议

    将笔记中的每张卡片与用户所有其他卡片做 n-gram 关键词匹配，
    返回相似度过高的重复候选列表。
    """
    result = await db.execute(
        select(KnowledgeCard).where(
            KnowledgeCard.note_id == note_id,
            KnowledgeCard.user_id == current_user.id,
            # C4: 影子卡不可见
            KnowledgeCard.is_shadow.is_(False),
        )
    )
    cards = result.scalars().all()

    all_duplicates = []
    for card in cards:
        dupes = await detect_card_duplicates(db, current_user.id, card)
        for d in dupes:
            all_duplicates.append(
                {
                    "card_id": card.id,
                    "card_title": card.title,
                    **d,
                }
            )

    return {"duplicates": all_duplicates}


@router.post("/{note_id}/generate-questions", response_model=GenerateQuestionsResponse)
async def generate_questions(
    note_id: str,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
    target_categories: Optional[List[str]] = Query(None, description="目标卡片类别，如 blind_spot/extension"),
    target_difficulty: Optional[str] = Query(None, description="目标难度倾向"),
    prompt_version: Optional[str] = Query(
        None,
        description="出题提示词版本（1/4/5/6）。留空用服务端默认版（现为 6）；A3′ 的三版对比靠它",
    ),
):
    """触发题目生成

    ## `prompt_version`（A3′，2026-10-22；编号 2026-11-22 收口；B3 切版 2026-11-22）

    出题提示词有**四个并存版本**（`services/llm/prompts.py`）：

    | 参数 | 文本 | 用途 |
    |---|---|---|
    | `"1"` | v1：只有选择题 / 只有 easy（改造前的行为） | 历史对照，存量 2574 行 |
    | `"4"` | v2：题型与难度可配 | A3′ 对照组 |
    | `"5"` | v3：v2 + 出题质量规则 | A3′ 对照组 |
    | `"6"` | v4：`tested_point` + 难度三特征 + `shortfall` 出口 | **当前服务端默认** |

    `"2"` / `"3"` **不可用** —— 它们是 `rag_answer` 的版本号，版本号全局唯一。

    它们同时存在而不是"改一次文本"的原因有两个：① 改了默认版就再也拿不到
    旧版的产物，**对比实验做不了**；② `prompt_version` 会按版本分组
    （`PROMPT_VERSIONS`），分组报表才可能回答"新版是不是更好"。

    ⚠️ 版本号写错时**不报错**、退回服务端默认版（见
    `prompts.question_session_prompt` 的说明）—— 出题是长任务，
    为参数写错整篇失败代价太大。所以这里也不做枚举校验。
    """
    note = await get_note_detail(db, note_id, current_user.id)
    if not note:
        raise AppError(NOTE_NOT_FOUND, "笔记不存在", 404)

    # 检查是否有知识卡片
    count_result = await db.execute(
        select(func.count())
        .select_from(KnowledgeCard)
        .where(
            KnowledgeCard.note_id == note_id,
            KnowledgeCard.user_id == current_user.id,
            # C4: 影子卡不可见
            KnowledgeCard.is_shadow.is_(False),
        )
    )
    card_count = count_result.scalar() or 0

    if card_count == 0:
        raise AppError(UNDERSTANDING_NO_CARDS, "该笔记暂无知识卡片，请先触发理解管道", 400)

    # 触发 Celery 题目生成任务（透传定向出题参数 + 提示词版本）
    dispatch(generate_questions_task, note_id, target_categories, target_difficulty, prompt_version)

    return GenerateQuestionsResponse(
        note_id=note_id,
        message=i18n.localize("题目生成任务已触发", "Question generation started"),
        question_count=0,
    )


@router.get("/{note_id}/questions", response_model=QuizItemListResponse)
async def get_note_questions(
    note_id: str,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """获取笔记关联的题目"""
    note = await get_note_detail(db, note_id, current_user.id)
    if not note:
        raise AppError(NOTE_NOT_FOUND, "笔记不存在", 404)

    # 计算总数
    # B1 影子机制（2026-11 AI 审计 A-06）：影子题是重跑出题过程中**还没转正**的
    # 新题，不属于用户此刻看到的那一份。不过滤的后果不只是"多一道题"——
    # 重跑期间 `total` 会跳动、翻页会看到重复题，重跑失败（worker 被杀）后更是
    # 永久可见。`count` 与 `list` 必须同口径，否则"共 N 道"与最后一页对不上。
    count_query = (
        select(func.count())
        .select_from(QuizItem)
        .where(
            QuizItem.note_id == note_id,
            QuizItem.user_id == current_user.id,
            QuizItem.is_shadow.is_(False),
        )
    )
    total = (await db.execute(count_query)).scalar() or 0

    # 分页查询
    #
    # 与 `/cards` 同一个缺陷：并列行的顺序没有承诺（实测当前计划是「最旧在前」）。
    # 这里是**单表**（无 JOIN），所以裸 `rowid` 没有歧义。

    query = (
        select(QuizItem)
        .where(
            QuizItem.note_id == note_id,
            QuizItem.user_id == current_user.id,
            QuizItem.is_shadow.is_(False),
        )
        .order_by(*oldest_first(QuizItem.created_at))
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    result = await db.execute(query)
    questions = list(result.scalars().all())

    items = []
    for q in questions:
        item = QuizItemResponse.model_validate(q)
        item.note_title = note.title
        items.append(item)

    return QuizItemListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/questions", response_model=QuizItemListResponse)
async def get_all_questions(
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    note_id: Optional[str] = Query(None),
    keyword: Optional[str] = Query(None, description="搜索关键词，匹配题目内容"),
):
    """获取当前用户所有题目（分页），支持关键词搜索

    ## `page_size` 上限 2026-10-21 由 100 放宽到 1000

    起因：真实用户走查发现 `/questions` 要 4.8 秒才出内容。
    实测该用户 **3367 道题**，而前端为了"按笔记分组"必须把题目**全部取回**，
    于是按 100/页 要打 **34 次**请求。

    单次请求实测 76~126 ms，且后端是**单进程 uvicorn + SQLite**——
    并发只是把网络往返重叠掉，服务端仍近乎串行，所以**唯一有效的杠杆是
    减少往返次数**：34 次 → 4 次。

    放宽而不是新开"取全部"接口的理由：这是**纯粹的边界放宽**，
    对既有调用方（`page_size<=100`）行为逐字节不变，也不需要新的响应契约。
    """
    conditions = [QuizItem.user_id == current_user.id]
    # B1 影子机制（2026-11 AI 审计 A-06）：题库列表同样不返回影子题
    # （`count` 与 `list` 共用这份 `conditions`，天然同口径）。
    conditions.append(QuizItem.is_shadow.is_(False))
    # 回收站笔记的题目暂不可见（note_id 为 NULL 的悬挂/提升题目保留）
    conditions.append(Note.not_trashed(QuizItem.note_id))
    if note_id:
        conditions.append(QuizItem.note_id == note_id)
    if keyword:
        # 转义 SQL 通配符（见 docs/decisions.md#F-32）
        escaped = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        conditions.append(QuizItem.question.ilike(f"%{escaped}%", escape="\\"))

    # 计算总数
    count_query = select(func.count()).select_from(QuizItem).where(*conditions)
    total = (await db.execute(count_query)).scalar() or 0

    # 分页查询，JOIN notes 表获取 note_title
    #
    # ⚠️ 这里**也是 JOIN**（`outerjoin(Note)`），所以 rowid 必须带表名前缀：
    # 裸 `rowid` 实测报 `ambiguous column name: rowid`（LEFT OUTER JOIN 一样歧义）。
    # 题目的 `created_at` 是 server_default，同一刻度内可以逐字节相同 ⇒
    # 并列行的先后没有承诺（实测当前计划是「最旧在前」），翻页与"最新在前"都靠它。

    query = (
        select(QuizItem, Note.title.label("note_title"))
        .outerjoin(Note, QuizItem.note_id == Note.id)
        .where(*conditions)
        .order_by(*newest_first(QuizItem.created_at, "quiz_items"))
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    result = await db.execute(query)
    rows = result.all()

    items = []
    for quiz, note_title in rows:
        item = QuizItemResponse.model_validate(quiz)
        # note_id 为 NULL：独立/提升卡片悬挂的题目；否则为笔记被物理删除
        item.note_title = note_title or ("独立卡片" if quiz.note_id is None else "已删除的笔记")
        items.append(item)

    return QuizItemListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


async def _load_quiz_for_user(db: AsyncSession, quiz_id: str, user_id: str) -> QuizItem:
    """按 id + 归属人取一道题；不存在/不属于当前用户都报同一个 404

    ## 为什么"不属于你"也报 404 而不是 403

    403 会泄露"这个 id 确实存在"这一位信息。与 `cards/{card_id}` 同一口径 ——
    把"存在性"与"归属"合成一个回答没有任何代价，分成两种状态反而要多一组
    用例去守它。
    """
    result = await db.execute(
        select(QuizItem).where(
            QuizItem.id == quiz_id,
            QuizItem.user_id == user_id,
        )
    )
    quiz = result.scalars().first()
    if not quiz:
        raise AppError(REVIEW_QUIZ_NOT_FOUND, "题目不存在", 404)
    return quiz


def _normalized_options(quiz_type: QuestionType, options: Optional[List[str]]) -> Optional[str]:
    """把选项列表序列化成库里存的 JSON 字符串（**非选择题一律存 None**）

    为什么非选择题要丢掉选项：答题与判分路径按 `question_type` 分流
    （`sm2_service` 的 `_grade_choice` / `_grade_fill_blank` / 自评），
    非选择题上的选项**不会被任何代码读到**。留着它只会在导出、展示、
    以及将来的数据清理里冒出噪音 —— 而"存了但永远不读"的字段正是
    这个仓库反复清理的那类东西。
    """
    if quiz_type != QuestionType.choice:
        return None
    if not options:
        return None
    return json.dumps(options, ensure_ascii=False)


@router.put("/questions/{quiz_id}", response_model=QuizItemResponse)
async def update_question(
    quiz_id: str,
    req: QuizItemUpdateRequest,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """编辑一道题（题干 / 选项 / 答案 / 解析）

    ## 为什么需要这个端点（B5，2026-10-22）

    改造前**题目只有 GET，没有 PUT/DELETE** —— 卡片有（`/cards/{id}` 的
    PUT 与 DELETE），题目没有。后果是模型出一道坏题时，用户**没有任何入口**
    修它，只能整篇"重新理解"（那会删掉该笔记的全部卡片/题目/复习记录）。

    而 A2/A3′ 的三版提示词重跑之后**题库会整批换掉** ——
    没有审核入口，用户无从对比新旧、也无从留下好的那几道。

    ## 语义：PUT 全量替换（不是 PATCH）

    见 `QuizItemUpdateRequest` 的说明：题目编辑天然是"改完整体提交"，
    用 PUT 就没有"没传 vs 显式清空"的二义性。`explanation=null` 明确表示清空。

    ## 编辑**不**重置复习进度

    这里只改内容，不动 `review_states` 与调度字段 ——
    用户改的可能是解析里的错字，那不该让复习进度归零
    （`models/review_state.py` 开头记的正是这条原则：
    内容可替换、学习历史不该被替换）。
    """
    quiz = await _load_quiz_for_user(db, quiz_id, current_user.id)

    if quiz.question_type == QuestionType.choice and len(req.options or []) < 2:
        # ⚠️ 文案与 `error_messages.py` 的 `QUIZ_OPTIONS_REQUIRED` **逐字一致**
        # （`tests/test_i18n.py::TestTableMatchesRaiseSites` 会比对）。
        # 理由：这个 code 既可能被前端按码翻译、也可能被直接展示 ——
        # 两处文案不同会让用户看到两句不一样的话（而且没人会想到去对）。
        # "少于 2 个无法区分对错"这层解释留在常量注释里，不进用户文案。
        raise AppError(
            QUIZ_OPTIONS_REQUIRED,
            "选择题至少需要 2 个选项",
            400,
        )

    quiz.question = req.question
    quiz.answer = req.answer
    quiz.options = _normalized_options(quiz.question_type, req.options)
    quiz.explanation = req.explanation
    await db.commit()
    await db.refresh(quiz)

    item = QuizItemResponse.model_validate(quiz)
    # 与列表端点同一口径填 note_title（编辑后前端直接用它替换列表里那一行，
    # 不该为了一个标题再拉一次列表）
    if quiz.note_id:
        note_title = (await db.execute(select(Note.title).where(Note.id == quiz.note_id))).scalar_one_or_none()
        item.note_title = note_title or "已删除的笔记"
    else:
        item.note_title = "独立卡片"
    return item


@router.delete("/questions/{quiz_id}", status_code=204)
async def delete_question(
    quiz_id: str,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """删除一道题，并**级联清掉它的复习记录与复习状态**

    ## 级联清单（少清一样就会留下孤儿行）

    | 表 | 判据 | 不清会怎样 |
    |---|---|---|
    | `review_logs` | `quiz_id` | 复习历史指向不存在的题；掌握度统计会把它们算进去 |
    | `review_states` | `item_type='quiz'` **且** `item_id` | **最隐蔽的一条**：那张表用 `(user_id, item_type, item_id)` 定位，`item_id` 是普通字符串（**没有外键**），数据库不会替你级联 —— 孤儿行会一直留在"到期队列"里，用户看到一个点不开的复习项 |
    | `quiz_items` | 自身 | —— |

    ⚠️ `review_states` 里 `item_type='card'` 的行**不能碰**：
    删除题目不该影响那张卡片本身的复习进度（卡片还能整体回忆）。

    ## 为什么不用 `db.delete(quiz)` 让 ORM 自己排顺序

    与 `delete_card` 同一个理由（那段注释记了）：Core 的批量 DELETE
    **立即执行**，而 ORM 的 flush 排序不确定 —— 依赖"先删子行再删父行"
    的隐式顺序在 SQLite 上不保证。显式按子的顺序删，行为才可预期。
    """
    quiz = await _load_quiz_for_user(db, quiz_id, current_user.id)

    await db.execute(sql_delete(ReviewLog).where(ReviewLog.quiz_id == quiz_id))
    await db.execute(
        sql_delete(ReviewState).where(
            ReviewState.user_id == current_user.id,
            ReviewState.item_type == ITEM_TYPE_QUIZ,
            ReviewState.item_id == quiz_id,
        )
    )
    await db.delete(quiz)
    await db.commit()
