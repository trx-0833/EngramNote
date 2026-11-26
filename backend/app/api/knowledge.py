"""
知识点管理 API 模块

本模块提供知识卡片联合分析、拓展生成、标记等
HTTP 接口，对应 Q4~Q9 中"联合分析→拓展→出题→标记"链路。

主要职责：
- 手动触发笔记-资料联合分析（POST /links/{link_id}/extract-combined）
  —— ⚠️ D4 起**无前端入口**，仅内部/脚本使用（见该端点的 docstring）
- 基于已掌握父卡片生成拓展知识点（POST /cards/{card_id}/generate-extension）
- 为拓展卡片立即触发出题任务（POST /cards/{card_id}/generate-questions）
- 标记卡片为重点/难点（PATCH /cards/{card_id}/mark）

（2026-11-19 C1：GET /blind-spots 与 GET /mastery 两个孤儿端点已删除，
身世与复活配方见 docs/orphan-endpoints-archive.md。）

设计决策：
- 所有接口均需认证（Depends(get_current_user_dependency)），并通过 user_id 校验资源归属防 IDOR
- 联合分析 / 拓展生成调用 Service 层，错误以 dict 含 "error" 键返回，由本层转 HTTPException
"""

import logging

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.app_error import (
    CARD_NOT_EXTENSION,
    CARD_NOT_FOUND,
    COMBINED_EXTRACT_FAILED,
    EXTENSION_GENERATE_FAILED,
    AppError,
)
from ..database import get_db
from ..models.user import User
from ..models.knowledge_card import KnowledgeCard, CardCategory
from ..api.auth import get_current_user_dependency
from ..schemas.knowledge import (
    KnowledgeCardResponse,
    CardMarkRequest,
    ExtensionGenerateRequest,
    ExtensionQuestionsTriggeredResponse,
    CombinedExtractResponse,
    ExtensionGenerateResponse,
)
from ..services.knowledge_link_service import extract_combined, generate_extension
from ..tasks.dispatch import dispatch
from ..tasks.understand_tasks import generate_questions_task

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/links/{link_id}/extract-combined", response_model=CombinedExtractResponse)
async def extract_combined_endpoint(
    link_id: str,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """
    手动触发笔记-资料联合分析（**无前端入口，仅内部 / 脚本使用**）

    调用 extract_combined 服务：内部会校验 link 归属（user_id），
    命中缓存则返回已有统计，否则重新提取常规知识点与盲点。

    ⚠️ D4（2026-11-22）：**本端点刻意保留，但产品里没有任何入口**。
    前端唯一的 wrapper（`api/knowledge.ts` 的 `extractCombined`）在 2026-11-19 的
    C1 清理里就该被删掉，实际漏删了；D4 把那个 wrapper 删了。实测依据（三重独立证据，
    见 `_agenttmp/ai-audit/01b-rebuttal.md` §D）：`blind_spot` 卡 0 张、
    `regular` 3743 行 `source_note_ids` 全 NULL、账本无 `extract_combined` 桶
    ⇒ **这条路径从未执行过**。

    为什么不删端点：删了会改接口契约（112 paths），而它作为内部工具仍然可用
    （提示词、服务、缓存签名、结构化校验都是完整的）。为什么摘掉提示词登记：
    见 `prompts.COMBINED_ANALYSIS_SYSTEM_PROMPT` 的注释（会造出永远 0 产出的假警报）。

    Raises:
        AppError: 联合分析失败（如关联不存在、内容为空等）（COMBINED_EXTRACT_FAILED → 400）
    """
    result = await extract_combined(link_id, current_user.id, db)
    if isinstance(result, dict) and "error" in result:
        raise AppError(COMBINED_EXTRACT_FAILED, result["error"], 400)
    return CombinedExtractResponse(**result)


@router.post("/cards/{card_id}/generate-extension", response_model=ExtensionGenerateResponse)
async def generate_extension_endpoint(
    card_id: str,
    req: ExtensionGenerateRequest,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """
    基于已掌握的父卡片生成进阶拓展知识点

    调用 generate_extension 服务：校验父卡片归属与掌握度阈值（>=80），
    调用 LLM 生成拓展卡片并持久化。

    Raises:
        AppError: 生成失败（父卡片不存在、掌握度不足、LLM 调用失败等）（EXTENSION_GENERATE_FAILED → 400）
    """
    result = await generate_extension(card_id, current_user.id, db, material_note_id=req.material_note_id)
    if isinstance(result, dict) and "error" in result:
        raise AppError(EXTENSION_GENERATE_FAILED, result["error"], 400)
    return ExtensionGenerateResponse(**result)


@router.post("/cards/{card_id}/generate-questions", response_model=ExtensionQuestionsTriggeredResponse)
async def generate_questions_for_extension(
    card_id: str,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """
    为拓展卡片立即触发出题任务（Q9 提示后的确认动作）

    仅允许 card_category == extension 的卡片调用此端点。
    触发 Celery generate_questions_task，定向生成拓展类难题。

    Raises:
        AppError: 卡片不存在或无权访问（CARD_NOT_FOUND → 404）
        AppError: 非拓展卡片不允许使用此端点（CARD_NOT_EXTENSION → 400）
    """
    # 查询卡片并校验归属
    result = await db.execute(
        select(KnowledgeCard).where(
            KnowledgeCard.id == card_id,
            KnowledgeCard.user_id == current_user.id,
        )
    )
    card = result.scalars().first()
    if not card:
        raise AppError(CARD_NOT_FOUND, "知识卡片不存在或无权访问", 404)

    # 仅允许拓展卡片用此端点立即出题
    if card.card_category != CardCategory.extension:
        raise AppError(CARD_NOT_EXTENSION, "仅拓展卡片可使用此端点", 400)

    # 触发 Celery 出题任务（定向：拓展类别 + 困难难度）
    dispatch(
        generate_questions_task,
        card.note_id,
        target_categories=["extension"],
        target_difficulty="hard",
    )

    return {
        "card_id": card_id,
        "note_id": card.note_id,
        "message": "拓展卡片出题任务已触发",
        "target_categories": ["extension"],
    }


@router.patch("/cards/{card_id}/mark", response_model=KnowledgeCardResponse)
async def mark_card(
    card_id: str,
    req: CardMarkRequest,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """
    标记卡片为重点 / 难点

    仅更新请求中提供的字段（非 None 才更新）。

    Raises:
        AppError: 卡片不存在或无权访问（CARD_NOT_FOUND → 404）
    """
    result = await db.execute(
        select(KnowledgeCard).where(
            KnowledgeCard.id == card_id,
            KnowledgeCard.user_id == current_user.id,
        )
    )
    card = result.scalars().first()
    if not card:
        raise AppError(CARD_NOT_FOUND, "知识卡片不存在或无权访问", 404)

    if req.is_key_point is not None:
        card.is_key_point = req.is_key_point
    if req.is_difficulty is not None:
        card.is_difficulty = req.is_difficulty

    await db.commit()
    await db.refresh(card)

    return KnowledgeCardResponse.model_validate(card)
