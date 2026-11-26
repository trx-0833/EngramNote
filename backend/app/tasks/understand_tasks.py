"""
AI 理解管道异步任务模块

本模块定义了 Celery 异步任务，负责对清洗后的笔记进行 AI 理解处理。
理解管道包括章节切分、摘要生成、知识点提取和题目生成。

主要职责：
- 定义 Celery 任务 understand_document_task
- 执行理解核心逻辑（读取清洗版 → 切分章节 → 生成摘要 → 提取知识点 → 存入知识卡片表）
- 定义 Celery 任务 generate_questions_task
- 执行题目生成逻辑（读取知识卡片 → 调用 LLM 生成题目 → 存入题库表）
- 更新笔记状态（cleaned → learning → archived / learning_failed）

设计决策：
- 理解任务需用户手动触发（不同于清洗的自动触发），因为 LLM 调用消耗 API 额度
- 理解失败不影响清洗结果，仅标记状态为 learning_failed
- 题目生成在理解完成后自动触发
"""

import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from celery.exceptions import Retry
from sqlalchemy import func, select

from .celery_app import celery_app
from .celery_app import LONG_TASK_SOFT_TIME_LIMIT, LONG_TASK_TIME_LIMIT
from .common import (
    get_sync_session as _get_understand_session,
    get_note_status as _get_note_status,
    update_note_status as _update_note_status,
    # 任务追踪（阶段 1′ 1.7）
    begin_task_run as _begin_task_run,
    mark_task_succeeded as _mark_task_succeeded,
    mark_task_failed as _mark_task_failed,
    report_task_progress as _report_progress,
    clear_progress_cache as _clear_progress_cache,
    task_id_of as _task_id_of,
)
from .loop import run_async as _run_async, task_loop as _task_loop
from ..config import QUIZ_BATCH_SIZE, get_settings
from ..models.note import Note, NoteStatus
from ..models.user import User
from ..models.user_settings import UserSettings
from ..services import user_settings_service
from ..services.llm.prompts import DEFAULT_QUESTION_PROMPT_VERSION
from ..services.llm.structured import (
    HARD_MIN_CONTENT_CHARS,
    HARD_SHORTAGE_REASON,
    HOPS_SHORTAGE_REASON,
    QuizQuestion,
    quiz_rule_issues,
    validate_items,
)
from .dispatch import dispatch

settings = get_settings()
logger = logging.getLogger(__name__)


class QuizGenerationIncomplete(RuntimeError):
    """出题不完整，且**有旧题可保** —— 本次产物已全部回滚

    B1（2026-11 AI 审计 P1-6）：批次失败/为空时不再"部分生效"。
    影子题清掉、旧题与旧复习记录一条不少，任务按失败上报（可重试）。

    单独定义成异常类而不是返回码：`generate_questions_task` 的失败上报
    走的是异常分支（`_mark_task_failed`），副作用是任务状态可见；
    若静默返回，用户在"重跑"之后看到的仍是旧题，却没有任何地方说得出原因。
    """


async def _cleanup_shadow_on_failure(note_id: str):
    """C4：影子清理——理解任务失败/重试耗尽时调用

    删除所有 is_shadow=True 的卡片及其依赖（图谱关系 + 按笔记的题目），
    旧的非影子卡片原封不动。

    2026-11-23（主人决定）：挡路的影子卡**逐张跳过**、其余照清 ——
    参数是 `{"deleted", "skipped", "skipped_cards"}`，这里只报计数；
    跳过原因由 `cleanup_shadow_cards` 自己逐条打 WARNING（含 card_id 与挡路题 id）。
    """
    from ..services.shadow_promotion import cleanup_shadow_cards

    session_factory = _get_understand_session()
    async with session_factory() as session:
        result = await cleanup_shadow_cards(session, note_id)
    if result["deleted"] or result["skipped"]:
        logger.info(
            "影子清理: note_id=%s, deleted=%d, skipped=%d",
            note_id[:8],
            result["deleted"],
            result["skipped"],
        )


async def _understand_document(note_id: str, task_id: str | None = None, shadow: bool = False):
    """
    执行文档理解的核心逻辑

    完整流程：
    1. 从数据库获取笔记记录，校验状态
    2. 从对象存储读取清洗后的 Markdown（优先 clean_md，回退 original_md）
    3. 切分章节
    4. 对每个章节调用 LLM 生成摘要
    5. 对每个章节调用 LLM 提取知识点
    6. 知识点存入 knowledge_cards 表
    7. 更新笔记状态为 archived

    Args:
        note_id: 笔记 ID
        task_id: 任务追踪 ID（可选）
        shadow: C4 影子模式——新卡带 is_shadow=True 标记生成，
            成功后由本函数调 shadow_promotion.promote_shadow_cards 转正，
            失败调 cleanup_shadow_cards 清理、旧卡原封不动。
    """
    start_time = time.monotonic()
    logger.info("文档理解开始: note_id=%s", note_id)

    # 检查笔记是否已被删除/移入回收站（2026-11 审计 01-B2，pipeline-mechanism-plan #40）：
    # 旧判据按字面文案「用户手动删除」匹配，从未命中回收站笔记；现改看 trashed_at。
    session_factory = _get_understand_session()
    async with session_factory() as session:
        note = await session.get(Note, note_id)
        if not note or note.trashed_at is not None:
            logger.info(f"笔记 {note_id} 已在回收站或已删除，跳过理解任务")
            return
    from ..services.storage_service import get_object_bytes, ensure_buckets_exist
    from ..services.understanding_service import process_note_understanding

    ensure_buckets_exist()

    # 1. 获取笔记记录
    session_factory = _get_understand_session()
    async with session_factory() as session:
        result = await session.execute(select(Note).where(Note.id == note_id))
        note = result.scalars().first()
        if not note:
            return
        user_id = note.user_id
        clean_md_path = note.clean_md_path
        original_md_path = note.original_md_path

        # 提示词语言（i18n 阶段 4）：worker 里**没有**请求上下文，
        # 所以只能查库读用户偏好。`output_locale=follow` 时回落到
        # `users.locale`；查不到时留 None，提示词层会回落到默认语言（中文）。
        locale: Optional[str] = None
        max_new_cards_per_run: Optional[int] = None
        if user_id:
            user_row = (
                await session.execute(
                    select(
                        User.locale,
                        UserSettings.output_locale,
                        UserSettings.card_max_new_per_run,
                    )
                    .outerjoin(UserSettings, UserSettings.user_id == User.id)
                    .where(User.id == user_id)
                )
            ).first()
            if user_row:
                locale = user_settings_service.resolve_output_locale(user_row.output_locale, user_row.locale)
                max_new_cards_per_run = (
                    int(user_row.card_max_new_per_run) if user_row.card_max_new_per_run is not None else None
                )

    # 2. 读取 Markdown 内容（优先清洗版）
    md_path = clean_md_path or original_md_path
    if not md_path:
        await _update_note_status(
            note_id,
            NoteStatus.learning_failed,
            error_message="笔记缺少 Markdown 文件路径",
        )
        return

    try:
        md_bytes = get_object_bytes(settings.minio_bucket_markdown, md_path)
        markdown_content = md_bytes.decode("utf-8")
    except Exception as e:
        await _update_note_status(
            note_id,
            NoteStatus.learning_failed,
            error_message=f"读取 Markdown 文件失败: {str(e)}",
        )
        return

    if not markdown_content.strip():
        await _update_note_status(
            note_id,
            NoteStatus.learning_failed,
            error_message="Markdown 内容为空",
        )
        return

    # 3-6. 执行理解流程（切分章节 → 生成摘要 → 提取知识点 → 存入数据库）
    #
    # 阶段 4.2：把这次理解产生的所有 LLM 调用归到「谁 + 哪篇笔记」。
    # 声明在**任务体的最外层**，内层的每一步（摘要/知识点/题目）不必重复；
    # 没有这层声明的调用照样会被记账，只是 user_id/note_id 为 NULL。
    from ..services.llm_accounting_service import llm_context

    with llm_context(user_id=user_id, note_id=note_id, task="understand_note", locale=locale):
        async with session_factory() as session:
            result = await process_note_understanding(
                db=session,
                note_id=note_id,
                user_id=user_id,
                markdown_content=markdown_content,
                max_new_cards_per_run=max_new_cards_per_run,
                # 2026-11 审计 01-M8：每完成一个章节批次就上报真实进度
                # （回调在 service 内 await，同一事件循环上直连 _report_progress）
                progress_cb=((lambda p, s: _report_progress(task_id, p, s)) if task_id else None),
                # C4（2026-11-20）：影子模式下新卡带 is_shadow=True，
                # 成功后由本函数统一转正
                shadow=shadow,
            )

    # C4（2026-11-20）：影子转正——成功后一次性去标记 + 清旧卡。
    # 必须在 process_note_understanding **返回后**、笔记状态改 archived **前**
    # 执行：转正是原子的（单事务），失败则旧卡原封不动。
    if shadow:
        from ..services.shadow_promotion import promote_shadow_cards

        confirmed = result.get("confirmed_hashes", set())
        async with session_factory() as session:
            promo = await promote_shadow_cards(session, note_id, confirmed)
        logger.info(
            "影子转正: note_id=%s, promoted=%d, old_deleted=%d, kept=%d",
            note_id[:8],
            promo["promoted"],
            promo["old_deleted"],
            promo["kept"],
        )

    # 阶段 4.8/4.9：不能只报"新建了几张卡"。
    #
    # 重跑理解时新建数为 0（全部按内容寻址复用），只报 0 会让日志看起来
    # 像"这次什么都没抽出来"；被质量门拦下的卡片若不出现在这里，
    # "不入库"就变成了"静默少了几张"。四个计数一起报才说得清。
    logger.info(
        "笔记 %s 理解完成: %d 个章节, 新建卡片 %d 张（复用 %d 张, 被质量门拦下 %d 张, 超单次上限未入库 %d 张）",
        note_id,
        result["chapter_count"],
        result["total_cards"],
        result.get("reused_cards", 0),
        result.get("rejected_cards", 0),
        result.get("truncated_cards", 0),
    )

    # 7. 更新笔记状态为 archived，并记录学习成功时间（合并到现有 metadata_，避免覆盖 clean_stats 等）
    # 修复：改用独立变量名 note_result，避免覆盖上方 process_note_understanding 的
    # dict 返回值（旧代码在下方日志里对 ChunkedIteratorResult 调 .get() 导致 AttributeError）
    async with session_factory() as session:
        note_result = await session.execute(select(Note).where(Note.id == note_id))
        current_note = note_result.scalars().first()
        current_meta = current_note.metadata_ if current_note else None
    metadata_ = dict(current_meta or {})
    metadata_["learned_at"] = datetime.now(timezone.utc).isoformat()
    await _update_note_status(note_id, NoteStatus.archived, metadata_=metadata_)

    elapsed = time.monotonic() - start_time
    logger.info(
        "文档理解完成: note_id=%s, card_count=%d, elapsed=%.1fs",
        note_id,
        result.get("total_cards", 0) if result else 0,
        elapsed,
    )

    # 8. 自动触发题目生成
    try:
        dispatch(generate_questions_task, note_id)
    except Exception as e:
        logger.warning(f"触发题目生成任务失败 (note_id={note_id}): {e}")


def _questions_for_card(card: dict, target_categories: Optional[list], target_difficulty: Optional[str]) -> list:
    """
    根据卡片类别与目标类别，决定该卡片应生成的题目数量与难度

    - 盲点卡片（blind_spot）在目标类别中：2 题，1 中 + 1 难
    - 拓展卡片（extension）在目标类别中：1 题，难
    - 其他情况：1 题，难度由 LLM 判定（None）

    Args:
        card: 知识卡片字典，需含 card_category 字段
        target_categories: 目标卡片类别列表，如 ["blind_spot"]；为 None 或空时按默认行为
        target_difficulty: 目标难度倾向（暂不强制使用，仅作为提示）

    Returns:
        list: 题目需求列表，每项形如 {"count": int, "difficulty": Optional[str]}
    """
    cat = card.get("card_category")
    if target_categories and cat in target_categories:
        if cat == "blind_spot":
            # 盲点：2 题，1 中 + 1 难
            return [
                {"count": 1, "difficulty": "medium"},
                {"count": 1, "difficulty": "hard"},
            ]
        elif cat == "extension":
            # 拓展：1 题，难
            return [{"count": 1, "difficulty": "hard"}]
    # 默认（非目标或无 target）：1 题，难度由 LLM 判定
    return [{"count": 1, "difficulty": None}]


#: 定向出题时的**默认题型配比**（A3′，2026-10-22）
#:
#: ## 为什么是这个比例
#:
#: 实测真库 3358 道题**全是 `choice`**、难度 easy 2567 / medium 773 / hard 仅 18。
#: 用户能忍受的单调上限早就过了 —— 但"全改成简答题"也不对：
#: `choice` 是唯一能**自动判分**的题型（`review_log.grading_method='choice'`），
#: 其余两种要走自评或编辑距离容错（见 `models/review_log.py:103`）。
#: 所以保留一半选择题，把另外一半换成需要主动回忆的题型。
#:
#: 2 : 1 : 1 是**起点，不是结论** —— A3′ 的重跑就是为了拿数据决定它。
DEFAULT_QUESTION_TYPE_MIX: Dict[str, int] = {
    "choice": 2,
    "fill_blank": 1,
    "short_answer": 1,
}

#: 定向出题时的**默认难度配比**
#:
#: 同样按"真库现状"倒过来配：hard 只有 18/3358（0.5%）。
#: 但也不能全给 hard —— 难度配比是**学习曲线**，不是"越难越好"。
DEFAULT_DIFFICULTY_MIX: Dict[str, int] = {
    "easy": 1,
    "medium": 2,
    "hard": 1,
}


def _question_plan_for(
    target_categories: Optional[list],
    target_difficulty: Optional[str],
) -> tuple:
    """把"定向出题"的两个入参翻译成**会话级**的题型/难度配比（A3′）

    ## 判据

    - **没有 `target_categories`** ⇒ `(None, None)`：会话退回默认提示词版本，
      **行为逐字节不变**（这是"改造不动存量"的保证，也保住了对照组）。
    - 有目标类别 ⇒ 用 `DEFAULT_QUESTION_TYPE_MIX` / `DEFAULT_DIFFICULTY_MIX`；
      若 `target_difficulty` 是合法难度名，则把难度配比**压成该档**
      （用户显式指定时以他为准，而不是被默认配比盖掉）。

    ⚠️ `target_difficulty` 此前是"**暂不强制使用，仅作为提示**"
    （`_questions_for_card` 的 docstring 原话），也就是说它进了卡片文本却
    没人保证生效。现在它至少能决定**会话级的难度配比** —— 那比"一句提示"硬。
    """
    if not target_categories:
        return None, None

    difficulty_mix: Optional[Dict[str, int]] = dict(DEFAULT_DIFFICULTY_MIX)
    if target_difficulty in {"easy", "medium", "hard"}:
        # 显式指定难度：全部压到该档（而不是"倾向"）
        difficulty_mix = {target_difficulty: sum(DEFAULT_DIFFICULTY_MIX.values())}

    return dict(DEFAULT_QUESTION_TYPE_MIX), difficulty_mix


# ===========================================================================
# B2（2026-11-22）：出题**配额进代码**——题单（plan）是权威
# ===========================================================================
#
# ## 为什么"在提示词里写一句配比"必须配这份代码
#
# A3′ 的实测（`docs/prompt-version-comparison-full-2026-10-22.md:34-40,50-51`）：
# v3 = v2 + 5 条质量规则（纯散文），结果**难度更不稳定**（10 篇里 6 篇只有一档），
# 且报告自己承认"真正的修法要能让模型按指定比例出题，而不是靠提示词里加一句
# "按比例分布"」。而 v3 填不满时的行为是**硬凑** —— 因为它没有别的出口。
#
# 所以这一节做三件事，缺一件 v4 就只是"更好看的 v3"：
# 1. **题单是权威**：`{题型: 道数}` × `{难度: 道数}` × 每卡上限，逐批算出**显式计划**，
#    并按题型**分组调用**（样例要精确到该题型 —— 样例压过散文是本仓实测结论）；
# 2. **校验即修复**：实际产出与题单比对，缺 k 道就带"已出题干"再问，最多
#    `MAX_PLAN_REPAIR_ROUNDS` 轮；仍填不满 ⇒ 写 `shortfall` 说明原因，**禁止硬凑**；
# 3. **难度按卡封顶**：`len(content) < 120` ⇒ 封在 `medium` 并写
#    `shortfall.reason=HARD_SHORTAGE_REASON`；`hard` 还要 `hops ≥ 3`。
#
# ## ⚠️ "只做配额"为什么会造出假难度（这条决定了两件事必须同批）
#
# 真库实测：`<30 字` 的卡 hard 产出率 **0/1130**、`≥120 字` 是 **4.2%（17 倍）**。
# 也就是说**卡片信息量是 hard 的供给上限**。若只装配额而不动卡片，短卡上硬按 25%
# 配 hard，模型只会把标签题**标成** hard —— 而假难度一旦写进 FSRS 的调度就不可纠正
# （`D` 是后验量，不是自报标签）。反过来只改卡片不动配额，题型仍 100% `choice`
# （v1 的样例写死着）。所以 B2 与 B4 **同批**上线，用 hard 占比与 `shortfall`
# 原因分布做验收（`07-prompt-drafts.md` §A 的三条验收指标）。

#: 配额机制生效的提示词版本
#:
#: v1（`"1"`）的 JSON 样例写死 `"question_type": "choice"` / `"difficulty": "easy"`，
#: 配比对它**完全无效**（`test_v1_builder_ignores_the_plan` 就是钉这件事）。
#: 所以在 v1 上跑配额 + 重问只会得到"每批 100% shortfall"，白花两轮钱。
#: 这不是猜的：A3′ 里 v1 的 300 道题 100% 是 choice。
#:
#: ⚠️ 2026-11-26：加了 `"8"`（v5 文本 = v4 + 收窄的 shortfall 段，新的默认版）。
#: 不加会静默**掉出配额路径**：默认版一变，`quota_mode` 就变 False ⇒ 题型配比与
#: 每卡上限全部失效，而表现是"题目又变成全选择题"，不会报错。
PLAN_CAPABLE_QUESTION_VERSIONS: Tuple[str, ...] = ("4", "5", "6", "8")

#: 这些版本下**即使调用方没给配比**也用默认配比（配额成为默认行为）
#:
#: v4（`"6"`）与 v5（`"8"`）：它们不在任何样例里写真实枚举值，所以"给一份默认配比"
#: 不会与样例冲突。v2/v3（`"4"`/`"5"`）是 A3′ 的对照组，**必须保持可复现**
#: （"不传配比 ⇒ 不写配比段"），所以不在此列。
#: ⚠️ 切默认版时**必须同步这里**（`DEFAULT_QUESTION_PROMPT_VERSION` 的注释第 2 条）。
QUOTA_BY_DEFAULT_VERSIONS: Tuple[str, ...] = ("6", "8")

#: 差额重问的**轮数上限**（初次之外最多再问 2 次，即每批每题型最多 3 次调用）
#:
#: ## 为什么是 2 而不是 3（或更多）
#:
#: 三条理由，都可复核：
#: 1. **v3 的失败不是"问得不够"**：它根本没有"填不满时怎么办"的出口，模型只能硬凑。
#:    给出口（`shortfall`）之后，第 1 轮的补齐率最高 —— 因为缺的通常只是"题型没说清"。
#: 2. **第 2 轮之后剩下的格子，基本是供给不足**（卡片信息量不够支撑 hard）。
#:    再问一遍不会让卡片变厚，只会把同一个 `shortfall` 重新付一次钱。
#: 3. 每轮都是全额输入（v4 的 system prompt ≈ 1.2k tokens + 本批卡片文本）。
#:    第 3 轮的期望收益 < 成本，且会把"卡片不够厚"这个真问题掩盖成"再多问几次"。
MAX_PLAN_REPAIR_ROUNDS = 2

#: 未定向出题（`target_categories` 为空）时的每卡题数上限
#:
#: 真库现状是平均 **1.00 道/卡** —— 那本来就是 v1 的隐含额度，只是从没写出来过。
DEFAULT_PER_CARD_LIMIT = 1

#: 卡维度覆盖缺口的 `shortfall.reason`（**代码能独立复核**的那一种）
#:
#: 审计甲 A-02（2026-11-22）：`per_card_count` 是 `_generate_type_group` 的局部变量，
#: 三个题型各建一个会话 ⇒ 每个组都从 0 开始数 ⇒ 模型把题集中挂在前几张卡时，
#: 代码只按"组内计数"放行。实测 30 卡批次有 **15 张卡拿到 0 道题**，
#: 而 `shortfall` 是空的 —— 用户既没有题，也没有任何说明。
#:
#: ⚠️ 这句话只能描述**代码亲自复核过的事实**（"这张卡最终一道题都没有"）。
#: "卡片信息量不足"必须由模型说（`source="model"`），代码不许替它编原因 ——
#: 这正是 `docs/ai-audit-2026-11.md` §6.3-B2 第 5 条与 A-13 的分界线。
CARD_UNCOVERED_REASON = "未覆盖：这张卡最终一道题都没有"

# ===========================================================================
# shortfall 账本：`source` / `dim` 必须**读条目内容**，不能读"是谁写的"
# ===========================================================================
#
# ## 为什么（2026-11-23 审计 §14.3 / `_agenttmp/ai-audit/h5/REPORT.md` §2.5）
#
# 改造前 `model` 条目一律写成 `dim="question_types"` + `bucket="question_types.{当前组}"`，
# 判据是"这一条出现在哪个题型组的会话里"——**完全没有读条目在说什么**。真库 616 道
# v4 题的回量（371 条去重条目）：
#
# | 口径 | 模型侧 | 代码侧 |
# |---|---|---|
# | 按 `source` 字段直接统计（**会读反**） | 258（69.5%） | 113（30.5%） |
# | 按原文语义（把代码施加的约束归还代码） | 4（1.1%） | 367（98.9%） |
#
# 258 条 model 条目里 **242 条（93.8%）** 的原文在说"已达每卡上限 / 本组只负责
# 知识点 1–7 / 每卡最多 1 道"——那是 `per_card=1` 与**按题型分组**的直接后果，而这两件
# 事都是**代码自己做的**（`_allocate_card_slots` / `_CardPlacer`）。更糟的是 `dim`：
# 258 条**全部**落在 `question_types`，没有一条落在 `difficulty_mix`，尽管 65.5% 的
# 原文在说 hard ⇒ 按 `dim` 统计必然把代码约束记到模型头上。
#
# ## 两条修法（治本 + 治标，都做了）
#
# 1. **治本：这一类条目改由代码生成。** "本组卡位已全部用满"是代码**已知**的事实
#    （`_CardPlacer.empty_cards()` 为空），不该指望模型复述；模型只该报"卡片信息量
#    不足以支撑这个难度"这类**只有它知道**的事。提示词按此收窄（`_build_cards_text` /
#    `_plan_repair_prompt`），代码侧见 `_generate_type_group` 的"卡位饱和"分支。
# 2. **治标：历史条目仍要能正确归类。** 模型不听话时会照旧复述代码事实，所以归属由
#    `classify_shortfall_entry()` **读原文**决定，且**必须被代码复核过**
#    （`corroborated=True`）才敢记到 `source="code"` 名下 —— 不许拿代码的名义替模型背书。

#: 难度缺口的说法（`补 hard` / `hard × 1` / `hard 缺口` / "无法再补 hard 题"）
#:
#: 只认**带缺口语义**的搭配，不认"这题是 medium"这种单纯提到档位的句子 ——
#: 否则"该知识点已出过 medium 题"会被误判成"缺口是 medium"。
_DIFF_GAP_RE = re.compile(
    r"(?:补|补足|补齐|补出|缺口|还差|凑不出|填不满|不硬凑|不能再出|无法再?[补出])"
    r"[^。；\n]{0,14}?(?:hard|medium|easy|困难|中等|简单)"
    r"|(?:hard|medium|easy)\s*(?:[×x*]\s*\d|\s*缺口|\s*配额已?满|\s*×\s*\d)"
)

#: 卡位 / 每卡上限（代码侧约束）的说法
#:
#: ⚠️ 2026-11-24（S2）：**收窄过一次**。旧版有一条裸 `(?:已达|达到|用满|用尽|占满|满额)`
#: 与一条裸 `(?:卡位|槽位)`，于是"达到 medium 所需"、"占满"这类**内容判断**里的字
#: 也会被判成 `card_cap`。真库回量（319 条 `model|code_cap`）里 **10 条**就是这么
#: 被判错的：它们的正文在说"short_answer 要 2–5 条独立判分要点，而 easy 只要 1 处
#: 信息，两者互斥"，与卡位无关，却因为一句话里出现"达到/占满"被记成 `card_cap`、
#: 再被 `corroborated=False` 打回 `model` —— 结论碰巧对，`cause` 是错的。
#: 现在每个分支都必须**带住上限这个宾语**（`每卡上限` / `达到…上限` / `已出过题`）。
_CARD_CAP_RE = re.compile(
    r"(?:每卡|每张卡|每个知识点|每知识点|每题?卡|本卡|该卡|这张卡|该卡片|本卡片)"
    r"[^。；\n]{0,12}?(?:上限|最多)"
    r"|(?:上限|额度)[^。；\n]{0,8}?(?:已满|已用满|用尽|已用尽)"
    # "本组上限为 1 道题" / "上限 2 道" —— 真库里有这种写法，旧正则漏掉了
    r"|上限(?:为|是)?\s*\d+\s*道"
    r"|(?:已达|达到|用满|用尽|占满|满额|没有空槽|无剩余卡位)"
    r"[^。；\n]{0,8}?(?:每卡|每张卡|每知识点|每个知识点|上限|额度|卡位|槽位)"
    r"|(?:已出过|已各出|已出\s*\d+\s*道|已出\s*1\s*道|已出题|已用满|均已各出)"
    r"|已出\s*(?:easy|medium|hard|简单|中等|困难)\s*题"
)

#: 卡位**用尽**（"本组再也放不进一道题"）的说法 —— 与"某张卡到上限"是两条不同的
#: 代码事实：前者是**组级**（可落位的卡为零），后者是**卡级**（这张卡的额度用完）。
_SLOT_EXHAUSTED_RE = re.compile(
    r"(?:无|没有|已无|不再有)[^。；\n]{0,8}?(?:剩余|可用|未使用)[^。；\n]{0,6}?(?:卡位|卡片|知识点|槽位|额度)"
    r"|(?:卡位|槽位|名额|额度)[^。；\n]{0,6}?(?:已满|用尽|用满|全部用满)"
    r"|(?:已无未出题|没有剩余可出题|无剩余可出题|已无可用卡片|卡片已用尽|均已被用)"
    r"|(?:知识点|卡片|名额)[^。；\n]{0,4}已用尽"
)

#: 本组范围（"哪些知识点归这个题型组"）的说法
_GROUP_SCOPE_RE = re.compile(
    r"本组[^。；\n]{0,20}?(?:只负责|负责|限定|范围|仅|只)"
    r"|知识点\s*\d+\s*[–\-~～至]\s*\d+"
    r"|(?:不属于本组|其它题型组|归其它|不得为|不能为[^。；\n]{0,8}出题)"
)

#: 只有模型知道的那一类：卡片信息量 / 信息跨度不够
_INFO_RE = re.compile(
    r"信息量不足|信息不足|不足以支撑|不足支撑|内容太少|内容不足|构不成|构造不出|拆不出|无法构成|不具备"
    r"|只有[^。；\n]{0,8}(?:一处|1\s*处|一条|1\s*条|单一|两句|两处|一个)"
    r"|单一(?:断言|事实|判分点)"
    # 真库 `unknown` 那一桶的常见写法（"可拆出的判分点只有…一项" / "没有列出任何具体的
    # 异常表现条目"）——它们都是**内容判断**，此前没被任何一条规则接住，`cause` 记成了
    # `unknown`，于是报表无法回答"剩下这些到底是哪一类"。
    r"|判分点[^。；\n]{0,6}(?:只有|仅|只有一个|只有一)"
    r"|(?:没有|未列出|未给出|并未给出)[^。；\n]{0,12}(?:断言|判分点|可判|要点|条目|步骤|数值|条件)"
    r"|(?:不足以|无法|不能)(?:拆|凑)(?:出|成|够)"
)
_HOPS_RE = re.compile(
    r"hops\s*[<≤≥>]?\s*3"
    r"|hops\s*[=＝]\s*[12]\b"
    r"|hops\s*(?:不足|不到|至多|最多|只有)\s*\d"
    r"|三处(?:以上|及以上|信息)"
    r"|信息跨度"
    # ⚠️ 必须带量词 `处/条/个信息`：只写 `最多 2` 会把"该卡最多 2 道题"（卡位上限）
    # 误判成"信息点最多两处"（难度供给），于是同一条同时进 `claims` 与 `judgements`。
    r"|最多(?:为|至)?\s*[12]\s*(?:处|条|个信息)"
    r"|单点(?:对应|事实|断言|列举)"
    r"|(?:合并|取|需要)[^。；\n]{0,4}(?:三|3)\s*处"
)

#: 与已出题重叠（重复考点）：`不能重复出题` / `共用 tested_point`
#:
#: ⚠️ "已/被 … 覆盖" 这条**必须点到题**：写成裸 `(?:已|被)[^。；\n]{0,8}?(?:覆盖|占用)`
#: 时，"本组 easy 配额**已由知识点1占用**"（配额分配，代码侧事实）会被误判成
#: "考点已被覆盖"（模型判断）—— 真库回量里这一条把 20 多条揣进了错的口袋。
_OVERLAP_RE = re.compile(
    r"共用\s*(?:同一|同一个)?\s*tested_point"
    r"|(?:不能|不得|无法|避免)重复(?:出题|知识点|题干)?"
    r"|重复知识点"
    r"|(?:已被|已由|被)[^。；\n]{0,8}(?:现有题|题目|题干|考点|tested_point)[^。；\n]{0,6}(?:覆盖|占用|用尽)"
    r"|(?:已考|考过|已覆盖|完整覆盖|全部覆盖)"
)

#: **题型与难度的结构性互斥**（`short_answer × easy`）：只有模型读得出，代码判不了
#:
#: 真库回量里这一类有 ~20 条（"easy 要求 hops=1 只能取一处信息，而 short_answer 要求
#: 2–5 条独立判分要点 ⇒ 至少两处"）。它不是卡位、也不是"卡太薄"，而是**题型定义**
#: 与**难度定义**在同一格上互斥 —— 代码没有"两处信息能否拆成 2 条判分点"的判据，
#: 所以只能记 `model`。单列一个 `cause` 是为了让报表能把它与"卡片太薄"分开数。
_TYPE_DIFF_CONFLICT_RE = re.compile(
    r"short_answer[^。；\n]{0,40}?(?:2\s*[–\-~]\s*5|两条|2\s*条|多个要点|可独立判分)"
    r"|(?:2\s*[–\-~]\s*5|两条|2\s*条)[^。；\n]{0,20}?(?:要点|判分点)[^。；\n]{0,30}?(?:hops|easy|难度)"
    r"|easy[^。；\n]{0,30}?(?:hops\s*=\s*1|一处信息|逐字)[^。；\n]{0,30}?(?:互斥|冲突|不可能|无法)"
    r"|(?:互斥|冲突)[^。；\n]{0,20}?(?:easy|short_answer|难度|要点)"
)

#: 难度档位词 → 标准档
_LEVEL_WORDS: Tuple[Tuple[str, str], ...] = (
    ("hard", "hard"),
    ("困难", "hard"),
    ("medium", "medium"),
    ("中等", "medium"),
    ("easy", "easy"),
    ("简单", "easy"),
)

#: 模型**没给量**时的显式说明（与"字段缺失"是两件事：报表要能区分）
MISSING_NOT_QUANTIFIED = "模型未给量"

#: 代码侧条目的 `missing_note`（这些条目本来就**不是**缺口计数）
MISSING_NOT_A_GAP = "非缺口条目（计数见 surplus / rejected / moved 等字段）"

#: 卡位饱和导致 hard 缺口 —— **代码能独立复核**的那一种
#:
#: `_CardPlacer.exhausted()` 为真 ⇒ 本组**再也放不进任何一道题**（每个还开着的槽
#: 所在卡都已达到 `per_card`）⇒ 本组内不可能再落一道 hard。
#: 这与 `HARD_SHORTAGE_REASON`（卡片不够厚）是**两条不同**的供给事实，此前只在
#: 模型自己的措辞里出现过，代码从未记账。
#:
#: ⚠️ 判据曾是 `not empty_cards()`。**它对 hard 这一档是对的**：`empty_cards()` 为空
#: = 每个槽都被用掉 ⇒ 道数维度没有缺口，而难度维度仍可缺（槽被 medium 占了、hard
#: 没位）。**它漏的是另外两件事**（见 `CARD_EXHAUSTED_SHORTAGE_REASON`）：
#: ① 非 hard 的难度缺口在那个 `for level` 循环里被 `continue` 掉了；
#: ② `per_card >= 2` 时"槽还开着，但那几张卡都已被别的题型组用到上限"这一形态
#:    `empty_cards()` 判不出来（它非空），而 `exhausted()` 判得出。
#: `exhausted()` 是 `empty_cards() 为空` 的**超集**（槽全填满 ⇒ `exhausted()` 必真），
#: 所以换过来既不放松、又补上这两条。
CARD_CAP_SHORTAGE_REASON = "本组卡位已全部用满（每卡上限 {per_card} 道），本组内已无卡片可承载剩余的 {level}"

#: 卡位饱和导致的**与难度档无关**的缺口 —— 同一条代码事实的另一种口径
#:
#: 为什么必须单列（真库 943 条 `shortfall` 回量的结论）：
#: `CARD_CAP_SHORTAGE_REASON` 只在 `level == "hard"` 的分支里写过，循环对 medium/easy
#: 直接 `continue` —— 于是"medium 那 2 道没落地、因为本组卡位已用满"这件事代码
#: **一条账都不记**，只有模型的措辞里有（真库原文："该卡已出1道 medium 题，达到每卡
#: 1道上限"）。而这件事代码完全算得出来：
#: `missing_type = count - len(kept)`（还缺几道）+ `placer.exhausted()`（还能不能放）。
#: 两个同时成立 ⇒ 这 N 道缺口的**约束性理由**是卡位饱和，不是模型没本事。
CARD_EXHAUSTED_SHORTAGE_REASON = (
    "本组卡位已全部用满（每卡上限 {per_card} 道，{cards} 张卡的额度都用尽），"
    "剩下的 {missing} 道 {question_type} 在本组内已无处可放"
)

#: 难度配额在"按题型分组再分摊"时被取整吃掉 —— **代码能独立复核**的那一种
#:
#: ⚠️ 2026-11-23（K1）**这条账已经不是常态**：分配改由
#: `_allocate_difficulty_by_group()` 整批一次完成（逐档合计 == 生效配额），
#: "三组各自取整"那条路径不再存在。这里保留判据与两条 reason 是**防回归**：
#: 一旦 `allocated_diffs` 与 `effective_difficulties` 不等（分配器被改坏、或
#: 某个组被跳过），差额仍然会被记进 `shortfall`，而不是重新变成"一条说明都没有"。
#: 历史现场（改造前，真库 `5dd2c8ce` 批次 4）：`eff_hard=1 → act=0`、`shortfall=[]`。
GROUP_ROUNDING_SHORTAGE_REASON = (
    "按题型分组再分摊时 {level} 配额被取整吃掉 {missing} 道"
    "（批次级生效配额 {level}={want}，各组按本组道数再分配后合计 {allocated}；"
    "每个组不足 1 道即取整为 0，于是提示词里没有任何组收到 {level} 请求）"
)

#: 上一条的**另一面**：被吃掉的那一档会并入别的档（`_allocate_quota` 的溢出并入）
#:
#: 只记"hard 少了 1 道"是不够的：同一件事会让 medium 多出 1 道，而报表会把它
#: 读成"模型多产出了 1 道 medium" —— 那是**重新贴标**，不是模型多做。
#: 与 `GROUP_ROUNDING_SHORTAGE_REASON` 同批：改造后常态下不该出现，只作防回归。
GROUP_ROUNDING_SURPLUS_REASON = (
    "分组取整把 {moved} 道并入 {level}（各组按本组道数再分配时取整所致）："
    "{level} 的分组配额 {allocated} 道多于批次生效配额 {want} 道"
    " —— 这是重新贴标，不是模型多产出"
)


def _int_or_none(raw: Any) -> Optional[int]:
    """把"可能是数字的字段"收成 `int`；布尔、空、非数字一律 `None`（**不猜**）"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw)
    text = str(raw).strip()
    return int(text) if text.isdigit() else None


def _level_in(text: str) -> Optional[str]:
    """文本里最先出现的难度档（`hard` / `medium` / `easy`），没有则 `None`"""
    best: Optional[Tuple[int, str]] = None
    for word, level in _LEVEL_WORDS:
        pos = text.find(word)
        if pos < 0:
            continue
        if best is None or pos < best[0]:
            best = (pos, level)
    return best[1] if best else None


#: 代码侧事实（**代码自己就能算**，模型复述它没有信息量）
CODE_CLAIMS: Tuple[str, ...] = ("card_cap", "slot_exhausted", "group_scope")

#: 模型侧判断（**代码算不出来**，只能由模型说）
MODEL_JUDGEMENTS: Tuple[str, ...] = (
    "hops_insufficient",
    "content_insufficient",
    "tested_point_overlap",
    "type_difficulty_conflict",
)


def _claims_of(reason: str) -> List[str]:
    """这条原文断言了**哪些代码侧事实**（顺序即优先级）"""
    found: List[str] = []
    if _CARD_CAP_RE.search(reason):
        found.append("card_cap")
    if _SLOT_EXHAUSTED_RE.search(reason):
        found.append("slot_exhausted")
    if _GROUP_SCOPE_RE.search(reason):
        found.append("group_scope")
    return found


def _judgements_of(reason: str) -> List[str]:
    """这条原文提出了**哪些模型侧判断**（顺序即优先级）"""
    found: List[str] = []
    if _TYPE_DIFF_CONFLICT_RE.search(reason):
        found.append("type_difficulty_conflict")
    if _OVERLAP_RE.search(reason):
        found.append("tested_point_overlap")
    if _HOPS_RE.search(reason):
        found.append("hops_insufficient")
    if _INFO_RE.search(reason):
        found.append("content_insufficient")
    return found


def _corroborate(
    claim: str,
    entry: Dict[str, Any],
    *,
    per_card: int,
    used_by_card: Optional[Dict[int, int]],
    slots_exhausted: Optional[bool],
    scope_declared: bool,
    planned_slots: Optional[Dict[Any, Dict[str, int]]] = None,
) -> Tuple[Optional[bool], Optional[str]]:
    """这条"代码侧事实"**代码能不能独立复核**？返回 `(结论, 依据)`

    `(None, None)` = 无从复核（判不了就别判）。`依据` 有三个取值：

    | 依据 | 含义 | 用在哪 |
    |---|---|---|
    | `runtime` | 运行时的 `_CardPlacer.shared` / `exhausted()` | 在线记账（`_generate_type_group`） |
    | `plan` | 题单结构（`plan_meta.card_slots`：这张卡**本来**就只给了 `per_card` 个槽） | 离线回量（只有库，没有运行时） |
    | `None` | 核不了（自报卡号不在题单里 / 上下文没给） | ⇒ `unverifiable=True` |

    ⚠️ `slots_exhausted` 的语义是"**本组再也放不进任何题**"（每个还开着的槽所在卡
    都已达到 `per_card`），**不是** `empty_cards()` 为空（那是"槽都填上了"，
    恰好是**没有缺口**的那一边）。这条曾被写错（见 `_CardPlacer.exhausted()`）。
    """
    if claim == "group_scope":
        return (True, "runtime") if scope_declared else (None, None)
    card_index = _int_or_none(entry.get("card_index"))
    #: 卡号必须是**可能的卡号**（1-based）。真库里有 `card_index: 0` 的自报（模型把
    #: 编号数错），而 `shared.get(0)` 恒为 0 —— 拿它去否定"已达上限"是**假证据**
    #: （0 号卡本来就不存在），所以这种情况退回"核不了"。
    valid_card = card_index is not None and card_index >= 1
    # `card_cap` 是**卡级**事实：自报了卡号就只看那张卡，别拿组级饱和替它背书。
    if claim == "card_cap" and valid_card and used_by_card is not None:
        return used_by_card.get(card_index, 0) >= max(1, per_card), "runtime"
    # `slot_exhausted` 是**组级**事实（也可能来自没自报卡号的 `card_cap`）：
    # 只有 `exhausted()` 能判，卡号与它无关。
    if claim in ("card_cap", "slot_exhausted") and slots_exhausted is not None:
        return bool(slots_exhausted), "runtime"
    if claim == "card_cap" and valid_card and planned_slots:
        planned = planned_slots.get(card_index)
        if planned is None:
            planned = planned_slots.get(str(card_index))
        if planned is not None:
            return sum(int(v or 0) for v in planned.values()) >= max(1, per_card), "plan"
    # 离线判 "本组已无处可放" 需要**每卡实际用量**（`_CardPlacer.shared`），而它不在库里
    # （行上没有 `card_index`，`plan_meta` 只有题单结构）⇒ 老实说核不了。
    return None, None


def classify_shortfall_entry(
    entry: Dict[str, Any],
    *,
    question_type: str,
    per_card: int,
    used_by_card: Optional[Dict[int, int]] = None,
    slots_exhausted: Optional[bool] = None,
    scope_declared: bool = False,
    planned_slots: Optional[Dict[Any, Dict[str, int]]] = None,
) -> Dict[str, Any]:
    """把一条 `shortfall` 归一成账本条目（`source` / `dim` / `cause` / 可复核性）

    ## 判据（四条，都能在用例里钉死）

    1. **先分「谁的事实」，再看「归谁的账」**：

       | 原文 | 种类 | `cause` |
       |---|---|---|
       | 每卡上限 / 该卡已出过 N 道 / 卡位已用尽 / 本组只负责知识点 a–b | **代码侧事实**（`claims`） | `card_cap` / `slot_exhausted` / `group_scope` |
       | 卡片信息量不足 / hops 达不到 / 与已出题共用 tested_point / `short_answer×easy` 互斥 | **模型侧判断**（`judgements`） | `hops_insufficient` / `content_insufficient` / `tested_point_overlap` / `type_difficulty_conflict` |

       一个条目里可以同时出现两类（真库里 **~40%** 的 `code_cap` 条目是"已达每卡
       上限；且卡片只有两处信息"这种混合句）。**不合并**：`claims` / `judgements`
       两个字段把两半都留下来（`mixed=True` 表示确实同时有）。

    2. **`dim` 只看原文在说哪个格子**（不是"这条出现在哪个题型组"）：

       | 原文信号 | `dim` | `key` |
       |---|---|---|
       | 带缺口语义的难度词（`补 hard` / `hard × 1` / `hard 缺口`） | `difficulty_mix` | 该档（缺省 `hard`） |
       | 卡位 / 每卡上限 / 已出过题 / 本组只负责知识点 a–b | `card_slots` | `card_slots.{题型}` |
       | 其它 | `question_types` | 当前题型 |

    3. **`source` 看这笔账该记在谁的头上**：正文**断言了代码侧事实**且该事实
       **代码复核通过**（`corroborated is True`）⇒ `code`。混合句也算 `code`：
       它的**约束性理由**是代码给的（`per_card=1` 时"这张卡不能再出"与模型怎么
       看内容无关）；模型补的那半句由 `judgements` 保留、由 `mixed` 标出来。
       复核不通过或核不了 ⇒ `source="model"` + `unverifiable=True`（见判据 4）。
       `origin` 永远记"谁写的"。

    4. **`unverifiable`**：正文说了代码侧事实，但代码**核不了/核不过**时为 `True`。
       真库现场：模型自报 `card_index=0`、或指向本组之外的卡，而那张卡在本组用量
       是 0 ⇒ "到底谁对"代码判不了，只能标出来，**不许**默认记到代码名下。

    ## `missing` 一定存在

    模型给了可解析的数字就用它，否则 **`None` + `missing_note="模型未给量"`** ——
    字段缺失与"给了 null"在报表上是两件事。

    ⚠️ 同一条事实可能同时留下两条（模型自述 + 代码量化），用 `origin` 区分：
    模型说的是"已达每卡上限"，代码另外算得出"缺 1 道 hard"。**不合并**是刻意的 ——
    合并就要丢掉原文（审计 §2.4 那三条样例正是靠原文才看清模型在复述什么）。
    新跑批里这类重复会消失：代码自己写这些事实（`_generate_type_group` 的两支
    `CARD_CAP_SHORTAGE_REASON` / `CARD_EXHAUSTED_SHORTAGE_REASON`），提示词也点名
    要求模型别再复述（见 `_build_cards_text` / `_plan_repair_prompt`）。

    Args:
        entry: 模型 `shortfall` 里的一条（原样）；离线回量时同样用它（纯函数）
        question_type: 本组题型（`question_types` 维度的 key）
        per_card: 本批每卡题数上限（复核 `card_cap` 用）
        used_by_card: 本组结束时的每卡用量（`_CardPlacer` 的 `shared`）；`None` = 没有运行时
        slots_exhausted: 本组**再也放不进任何题**（`_CardPlacer.exhausted()`）；
            `None` = 不知道。⚠️ 不是 `empty_cards()` 为空 —— 那是相反的一边
        scope_declared: 本次 user 文本里是否真的声明过"本组负责哪些知识点"
        planned_slots: 题单结构 `{卡号: {题型: 槽数}}`（`plan_meta.card_slots`），
            只在**没有运行时上下文**时用来复核"这张卡的额度就是上限"（离线回量）

    Returns:
        `{"source","origin","dim","bucket","key","question_type","card_index",
          "cause","also","corroborated","corroborated_via","claims","judgements",
          "mixed","unverifiable","reason","missing"[,"missing_note"]}`
    """
    reason = str(entry.get("reason") or "").strip()
    claims = _claims_of(reason)
    judgements = _judgements_of(reason)
    ordered = claims + judgements
    cause = ordered[0] if ordered else "unknown"
    also = ordered[1:]

    corroborated: Optional[bool] = None
    via: Optional[str] = None
    for claim in claims:
        verdict, claim_via = _corroborate(
            claim,
            entry,
            per_card=per_card,
            used_by_card=used_by_card,
            slots_exhausted=slots_exhausted,
            scope_declared=scope_declared,
            planned_slots=planned_slots,
        )
        if verdict:
            corroborated, via = verdict, claim_via
            break
        if corroborated is None:
            corroborated, via = verdict, claim_via

    diff_gap = _DIFF_GAP_RE.search(reason)
    if diff_gap:
        dim, key = "difficulty_mix", (_level_in(diff_gap.group(0)) or "hard")
    elif cause in ("card_cap", "slot_exhausted", "group_scope"):
        dim, key = "card_slots", f"card_slots.{question_type}"
    else:
        dim, key = "question_types", question_type
    # `card_slots` 的 key 自带维度前缀（与代码侧条目的既有口径一致：
    # `key == bucket == "card_slots.{题型}"`），其余维度是 `{维度}.{取值}`。
    bucket = key if key.startswith(f"{dim}.") else f"{dim}.{key}"

    missing = _int_or_none(entry.get("missing"))
    if missing is None:
        for alt in ("missing_count", "count", "n"):
            missing = _int_or_none(entry.get(alt))
            if missing is not None:
                break

    out: Dict[str, Any] = {
        "source": "code" if (claims and corroborated) else "model",
        "origin": "model",
        "dim": dim,
        "bucket": bucket,
        "key": key,
        "question_type": question_type,
        "card_index": entry.get("card_index"),
        "cause": cause,
        "corroborated": corroborated,
        "corroborated_via": via,
        "claims": list(claims),
        "judgements": list(judgements),
        "mixed": bool(claims) and bool(judgements),
        # 说了代码侧事实却核不了/核不过 ⇒ 报表能把"模型说的"与"代码复核不了的"
        # 分开（审计 §14.3 缺陷 1 的第三条修法）
        "unverifiable": bool(claims) and corroborated is not True,
        "reason": reason or "（模型未说明原因）",
        "missing": missing,
    }
    if also:
        out["also"] = also
    if missing is None:
        out["missing_note"] = MISSING_NOT_QUANTIFIED
    return out


def _finalize_shortfall(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """给整批条目补齐 `source` / `origin` / 可复核五件套（**幂等**）

    代码自己写的条目也走这里，于是"每条都能被报表按同样六个字段统计"
    （`source` / `origin` / `dim` / `cause` / `missing` / `unverifiable`）这条
    不变量**只有一处**保证。代码侧条目**不可能**是 `unverifiable` —— 它写的就是
    代码自己算出来的东西，所以缺省 `False`。
    """
    for entry in entries:
        entry.setdefault("origin", "code")
        entry.setdefault("source", "code")
        entry.setdefault("cause", "unknown")
        if "dim" not in entry:
            entry["dim"] = "question_types"
        if "missing" not in entry:
            entry["missing"] = None
        entry.setdefault("unverifiable", False)
        if entry["missing"] is None and "missing_note" not in entry:
            entry["missing_note"] = MISSING_NOT_A_GAP
    return entries


# ===========================================================================
# 任务级账本：`task_runs.metadata`（审计 §14.3 缺陷 3）
# ===========================================================================
#
# ## 为什么必须有（真库实测）
#
# 改造前 `shortfall` **唯一的落点**是 `quiz_items.metadata`（逐行写），而
# `task_runs` 表根本没有 metadata/result 列、`notes.metadata` 0 篇含 shortfall
# ⇒ 一个任务的 28 个批次只能靠 `(note_id, batch)` **从行上去重拼**回来，
# 而 `task_runs` 里 15 条出题任务全 `succeeded`、`error` 为空 —— 从任务表
# 完全看不出任何"填不满"。更糟的是"整批一条账都没有"时（`5dd2c8ce` 批次 4）
# 行上也没有任何东西可拼。
#
# ## 形状（每批一条，**不是逐题重复**）
#
# ```
# {"quiz_generation": {
#    "schema": 1, "note_id": …, "prompt_version": "6", "quota_mode": true,
#    "batches_total": 4, "batches_recorded": 4, "failed_batches": [],
#    "questions_total": 94,
#    "api_calls": 19,                       # 实际请求数（Σ batches[].plan_meta.api_calls）
#    "hard_chain": {"requested": …, "capped_to": …, "effective": …,
#                   "allocated_to_groups": …, "actual": …},
#    "shortfall": {"total": …, "by_source": …, "by_origin": …, "by_dim": …,
#                  "by_cause": …, "unquantified": …, "unverifiable": …,
#                  "mixed": …, "missing": {"difficulty_mix.hard": 1}},
#    "promotion": {…},                      # 转正结果（成功路径才有）
#    "batches": [{"batch": 1, "status": "ok", "questions": 30,
#                 "plan": {…}, "actual": {…}, "plan_meta": {…},
#                 "group_difficulty_mix": {…}, "card_coverage": {…},
#                 "shortfall": {"total": 24, "by_source": {…}, "by_dim": {…},
#                               "by_cause": {…}, "unquantified": 20,
#                               "missing": {…}}}]}}
# ```
#
# 逐条原文**不**进这里：它已经在 `quiz_items.metadata.shortfall` 里（逐行、
# 含 `reason` 全文）。这里要回答的是"**这一批**漏了几格、为什么、有没有说明"，
# 而按批次汇总正好是行上拼不出来的那一半。

#: 任务级账本在 `task_runs.metadata` 里的键（固定键 ⇒ 重复跑是覆盖而不是追加）
TASK_LEDGER_KEY = "quiz_generation"

#: 账本形状版本（改形状时 +1，读报表的人才知道怎么解析）
TASK_LEDGER_SCHEMA = 1


def _sum_by(entries: List[Dict[str, Any]], field: str) -> Dict[str, int]:
    """`[{field: 取值}]` ⇒ `{取值: 条数}`（计数与排序无关）"""
    counts: Dict[str, int] = {}
    for entry in entries:
        key = str(entry.get(field) or "unknown")
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


def _shortfall_summary(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """一批（或整个任务）的 `shortfall` 汇总：按来源/维度/归因计数 + 可量化缺口

    `missing` 只累计**量化过**的缺口（`missing` 是整数的那些）；模型没给量的
    条目单独数进 `unquantified` —— 把"没给量"混进 `missing: 0` 会让报表
    把"未知"读成"没有缺口"。

    `unverifiable` / `mixed`（2026-11-24，S2）回答的是**两个不同的问题**：

    - `unverifiable`：有几条是"**模型说了代码侧事实、代码却核不了/核不过**"。
      这批账无法归到代码名下，也不该直接信模型 —— 单独计数，让报表能说
      "59 条里 7 条是模型自报卡号对不上的"。它**不**与 `by_source` 相加，
      因为同一条既在 `by_source["model"]` 里、也在 `unverifiable` 里。
    - `mixed`：有几条**同时**含代码侧事实与模型侧判断（"已达每卡上限；且卡片只有
      两处信息"）。它们的 `source` 是 `code`（约束性理由是代码给的），但模型那半句
      在 `judgements` 里，用这个计数才看得出"代码约束 + 内容判断"混着说了多少。
    """
    missing: Dict[str, int] = {}
    unquantified = 0
    unverifiable = 0
    mixed = 0
    for entry in entries:
        value = entry.get("missing")
        if isinstance(value, int) and not isinstance(value, bool):
            key = f"{entry.get('dim')}.{entry.get('key')}"
            missing[key] = missing.get(key, 0) + value
        else:
            unquantified += 1
        if entry.get("unverifiable"):
            unverifiable += 1
        if entry.get("mixed"):
            mixed += 1
    return {
        "total": len(entries),
        "by_source": _sum_by(entries, "source"),
        "by_origin": _sum_by(entries, "origin"),
        "by_dim": _sum_by(entries, "dim"),
        "by_cause": _sum_by(entries, "cause"),
        "unquantified": unquantified,
        "unverifiable": unverifiable,
        "mixed": mixed,
        "missing": dict(sorted(missing.items())),
    }


def _build_task_ledger(
    *,
    note_id: str,
    prompt_version: str,
    quota_mode: bool,
    batch_total: int,
    plan_summary: List[Dict[str, Any]],
    failed_batches: List[int],
    questions_total: int,
    promotion: Optional[Dict[str, Any]] = None,
    call_errors: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """把逐批摘要拼成**任务级**账本（纯函数：同一份输入 ⇒ 同一份输出）"""
    batches: List[Dict[str, Any]] = []
    all_entries: List[Dict[str, Any]] = []
    hard_chain = {"requested": 0, "capped_to": 0, "effective": 0, "allocated_to_groups": 0, "actual": 0}
    #: **实际发出的请求数**（Σ 各批 `plan_meta.api_calls`，含差额重问）。
    #:
    #: 2026-11-23（M3）：与 `questions_total` 并列放在任务级，是因为"这一次花了
    #: 几次请求"是成本归因的唯一入口；旧账本只有 `batches[].plan_meta.sub_calls`
    #: （子调用**格数**），重问过的那几次在汇总层完全看不见
    #: （真库单篇实测：账本 18 次、`llm_calls` 19 条）。
    api_calls_total = 0
    for item in plan_summary:
        entries = list(item.get("shortfall") or [])
        all_entries.extend(entries)
        meta = item.get("plan_meta") or {}
        allocated = dict(item.get("group_difficulty_mix") or {})
        api_calls_total += int(meta.get("api_calls") or 0)
        hard_chain["requested"] += int(meta.get("hard_requested") or 0)
        hard_chain["capped_to"] += int(meta.get("hard_cap") or 0)
        hard_chain["effective"] += int((meta.get("effective_difficulty_mix") or {}).get("hard", 0) or 0)
        hard_chain["allocated_to_groups"] += int(allocated.get("hard", 0) or 0)
        hard_chain["actual"] += int(((item.get("actual") or {}).get("difficulty_mix") or {}).get("hard", 0) or 0)
        batches.append(
            {
                "batch": item.get("batch"),
                "status": "failed" if item.get("batch") in failed_batches else "ok",
                "questions": int(item.get("questions") or 0),
                "plan": item.get("plan"),
                "actual": item.get("actual"),
                "plan_meta": meta or None,
                "group_difficulty_mix": allocated,
                "card_coverage": item.get("card_coverage"),
                # 2026-11-23：这一批的**子调用**明细（每次带几张卡、各要几道、成败）
                "calls": list(item.get("calls") or []),
                "shortfall": _shortfall_summary(entries),
            }
        )
    # 失败批次没有摘要（它在配额循环里就 `continue` 了）—— 但它们**必须**在账本里
    # 出现：否则"4 个批次只记了 3 个"这件事本身无处表达，而那正是"任务 failed
    # 但看不出为什么"的原形。
    recorded = {item.get("batch") for item in plan_summary}
    for batch_no in sorted(failed_batches):
        if batch_no in recorded:
            continue
        batches.append(
            {
                "batch": batch_no,
                "status": "failed",
                "questions": 0,
                "plan": None,
                "actual": None,
                "plan_meta": None,
                "group_difficulty_mix": {},
                "card_coverage": None,
                "shortfall": _shortfall_summary([]),
            }
        )
    batches.sort(key=lambda item: (item.get("batch") is None, item.get("batch")))
    doc: Dict[str, Any] = {
        "schema": TASK_LEDGER_SCHEMA,
        "note_id": note_id,
        "prompt_version": prompt_version,
        "quota_mode": bool(quota_mode),
        "batches_total": batch_total,
        "batches_recorded": len(batches),
        "failed_batches": sorted(failed_batches),
        "questions_total": int(questions_total),
        # 实际请求次数（含差额重问）；`batches[].plan_meta.sub_calls` 是子调用格数
        "api_calls": api_calls_total,
        "hard_chain": hard_chain,
        "shortfall": _shortfall_summary(all_entries),
        "batches": batches,
    }
    if promotion:
        doc["promotion"] = dict(promotion)
    if call_errors:
        # ★ 2026-11-23（K2 §7.4）：失败调用的**异常类型**必须有落点。
        # 失败批次不写 `quiz_items` 行 ⇒ 行级账本里没有它；`task_runs.metadata`
        # 是任务级的唯一位置（`task_id=None` 时退化为只看日志，但日志里现在
        # 也带着 `类名: 消息` 了）。形状：`[{batch, question_type, cards, span, error}]`。
        doc["call_errors"] = [dict(item) for item in call_errors]
    return doc


async def _write_task_ledger(task_id: Optional[str], ledger: Dict[str, Any]) -> None:
    """把任务级账本**幂等**写进 `task_runs.metadata`（失败只告警，不影响出题）

    幂等：固定键 `TASK_LEDGER_KEY` 覆盖写，重复跑同一任务（Celery 重试）得到
    同一份文档；同时**保留** `metadata` 里别的键（该列不只属于出题任务）。
    """
    if not task_id:
        return
    try:
        from ..models.task_run import TaskRun

        session_factory = _get_understand_session()
        async with session_factory() as session:
            run = (await session.execute(select(TaskRun).where(TaskRun.task_id == task_id))).scalars().first()
            if run is None:
                logger.warning("任务级账本跳过：task_runs 里没有 task_id=%s（任务未接入追踪）", task_id)
                return
            doc = dict(run.metadata_ or {})
            doc[TASK_LEDGER_KEY] = ledger
            run.metadata_ = doc
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - 账本写失败不许拖垮出题
        logger.warning("任务级账本写入失败（不影响出题）: task_id=%s err=%s", task_id, exc)


def _allocate_quota(mix: Dict[str, int], total: int) -> Dict[str, int]:
    """把 `total` 道题按 `mix` 的**比例**分配到各格（最大余数法）

    为什么不用 `round(total * v / weight)`：取整误差会让总额不等于 `total`
    （8 道题按 2:1:1 分得到 4/2/2 没问题，但 5 道题按 3:1:1 会得到 3/1/1=5、
    10 道题按 2:2:1 可能得到 4/4/2 或 4/5/1 这种摇摆）。配额必须**确定**：
    同一批卡片 + 同一份配比，两次运行的题单必须一模一样，否则"计划 vs 实际"
    这个对比本身就成了随机数。最大余数法保证 `sum(result) == total` 且可复现。
    """
    items = [(k, int(v)) for k, v in (mix or {}).items() if v and int(v) > 0]
    if not items or total <= 0:
        return {}
    weight = sum(v for _, v in items)
    raw = {k: total * v / weight for k, v in items}
    quota = {k: int(x) for k, x in raw.items()}
    remainder = total - sum(quota.values())
    # 余数大的先补；完全并列时按 `mix` 的**声明顺序**（`dict` 保序）——
    # 这是唯一稳定的 tie-break，不能依赖哈希顺序。
    order = sorted(items, key=lambda kv: (-(raw[kv[0]] - quota[kv[0]]), list(mix).index(kv[0])))
    for i in range(max(0, remainder)):
        quota[order[i % len(order)][0]] += 1
    return {k: v for k, v in quota.items() if v > 0}


def _spread_hard_across_groups(
    group_sizes: List[int],
    hard_total: int,
    caps: Optional[List[int]] = None,
) -> List[int]:
    """把批次级 `hard` 配额分到各题型组：最大余数法 + **每组容量上限**

    ## 为什么 hard 必须**单独先分**

    `hard` 是唯一**有容量上限**的一档：`_cap_difficulty` 会把落在薄卡
    （`< HARD_MIN_CONTENT_CHARS`）上的 hard 降成 medium，所以"分给一个只有薄卡槽的组"
    等于没分。若三档一起按比例分，一个只有 1 个槽的组可能先用它**唯一**的槽吃掉 easy，
    把本批**唯一那张厚卡**的槽占掉 ⇒ hard 无处可去。那会造出一个由分配算法自己
    造成的"卡片不够厚"假象（A-13 的形态：代码自己造成、报表记成供给不足）。
    所以先分受约束的那一维（最受限的先分配），再分其余两档。

    ## 容量从哪来

    `caps[i]` = 第 i 组落在**厚卡**上的槽数（`QuestionPlan.hard_slots_by_type`）：
    这是"这一组最多能交出几道**活下来的** hard"，不是"该组题数"。
    `caps=None` ⇒ 无约束（调用方不知道容量，例如直接用 `QuestionPlan(...)` 构造的用例）。

    ## 退化行为（容量不够时）

    `sum(caps) < hard_total`（正常不可达：`hard_cap` 与"厚卡槽数"同源，都按
    `per_card × 厚卡数` 算）⇒ 放宽容量约束、按纯余数分，并记一条 WARNING。
    此时 hard 会落到薄卡槽上，由 `_cap_difficulty` 兜底降级并记 `content_insufficient`
    —— 账本说的是实话（那张卡确实不够厚），但这一档本来就不该派给那个组，
    所以这条 WARNING 是"分配器的容量口径与 `hard_cap` 漂移了"的信号。
    """
    n = len(group_sizes)
    alloc = [0] * n
    if hard_total <= 0 or n == 0:
        return alloc
    total = sum(int(size) for size in group_sizes)
    if total <= 0:
        return alloc
    limit = (
        [max(0, int(size)) for size in group_sizes]
        if caps is None
        else [min(max(0, int(c or 0)), max(0, int(size))) for c, size in zip(caps, group_sizes, strict=True)]
    )
    rem = [0] * n
    for i, size in enumerate(group_sizes):
        num = int(size) * hard_total
        alloc[i] = min(num // total, limit[i])
        rem[i] = num % total
    left = hard_total - sum(alloc)
    # ① 最大余数：每个组至多 +1（与 `_allocate_quota` 同一手法、同一 tie-break 方向）
    for i in sorted(range(n), key=lambda k: (-rem[k], k)):
        if left <= 0:
            break
        if alloc[i] < limit[i]:
            alloc[i] += 1
            left -= 1
    # ② 余数补不动（容量/行和卡住）⇒ 按**剩余容量**从大到小继续补（并列取小下标）
    while left > 0:
        open_rows = [i for i in range(n) if alloc[i] < limit[i]]
        if not open_rows:
            break
        pick = max(open_rows, key=lambda k: (limit[k] - alloc[k], -k))
        alloc[pick] += 1
        left -= 1
    # ③ 容量真的不够 ⇒ 放宽到"只受行和约束"（仍不许超过该组题数）
    if left > 0:
        if caps is not None:
            logger.warning(
                "hard 配额 %d 道超出各组厚卡槽总量 %d 道，已放宽容量约束（各组题数=%s）",
                hard_total,
                sum(limit),
                group_sizes,
            )
        while left > 0:
            open_rows = [i for i in range(n) if alloc[i] < int(group_sizes[i])]
            if not open_rows:
                break
            pick = max(open_rows, key=lambda k: (int(group_sizes[k]) - alloc[k], -k))
            alloc[pick] += 1
            left -= 1
    return alloc


def _spread_remainder_2d(row_totals: List[int], col_totals: List[int]) -> List[List[int]]:
    """二维最大余数法：行和 == `row_totals`、列和 == `col_totals`、同输入同输出

    纯整数运算（不用浮点，避免"两个 0.5 谁大"这种实现相关的比较）：格子的理想份额是
    `row[i] * col[j] / total`，先取下整，再把余数逐格 +1 —— 每轮挑**余数最大**且
    行列都还没补满的格子（并列取先出现的行、再先出现的列）。

    ## 为什么不能"先按档分到组、再组内分"

    先分列（每档精确）会破坏行和，先分行（每组精确）会破坏列和，需要来回"修复"
    才收敛，而修复顺序本身就是一个新的、说不清的策略。二维余数补齐**一次成型**，
    两条不变量都由构造保证：`sum(matrix, axis=1) == row_totals`、
    `sum(matrix, axis=0) == col_totals`（前提 `sum(row_totals) == sum(col_totals)`）。
    """
    n, m = len(row_totals), len(col_totals)
    matrix = [[0] * m for _ in range(n)]
    total = sum(int(v) for v in row_totals)
    if n == 0 or m == 0 or total <= 0 or total != sum(int(v) for v in col_totals):
        return matrix
    rem = [[0] * m for _ in range(n)]
    for i in range(n):
        for j in range(m):
            num = int(row_totals[i]) * int(col_totals[j])
            matrix[i][j] = num // total
            rem[i][j] = num % total
    row_def = [int(row_totals[i]) - sum(matrix[i]) for i in range(n)]
    col_def = [int(col_totals[j]) - sum(matrix[i][j] for i in range(n)) for j in range(m)]
    left = sum(row_def)
    while left > 0:
        best: Optional[Tuple[int, int, int]] = None
        for i in range(n):
            if row_def[i] <= 0:
                continue
            for j in range(m):
                if col_def[j] <= 0:
                    continue
                key = (-rem[i][j], i, j)
                if best is None or key < best:
                    best = key
        if best is None:  # 不可达：`sum(row_def) == sum(col_def)` 保证每轮都有候选
            break
        matrix[best[1]][best[2]] += 1
        row_def[best[1]] -= 1
        col_def[best[2]] -= 1
        left -= 1
    return matrix


def _allocate_difficulty_by_group(
    types: Dict[str, int],
    effective: Dict[str, int],
    hard_slots: Optional[Dict[str, int]] = None,
) -> Dict[str, Dict[str, int]]:
    """批次级生效配额 → **各组配额**：`{题型: {难度: 道数}}`

    ## 它修的是什么（审计丙 C-12 / i2 §(d) 的遗留）

    原先 `QuestionPlan.difficulty_quota_for()` 给**每个题型组各算一次**
    `_allocate_quota`，三组各自取整 ⇒ 批次生效配额被三次独立取整打散。
    真库 `5dd2c8ce` 批次 4（4 卡 / `per_card=1` / 生效 `{easy:1, medium:2, hard:1}`）：

    | 组（本组道数） | 改造前各组配额 | 合计 |
    |---|---|---|
    | choice（2） | `{easy:1, medium:1}` | |
    | fill_blank（1） | `{medium:1}` | |
    | short_answer（1） | `{medium:1}` | **hard=0 / medium=3** |

    ⇒ 提示词里没有任何组收到 hard，模型当然一道都不交，`eff_hard=1 → act=0`。

    真库 28 批**离线复算**（`_agenttmp/ai-audit/_k1_probe_db.py`，只读，
    逐批从 `quiz_items.metadata` 的 `plan` / `plan_meta` 还原）：

    | 档 | 生效配额 | 改造前各组实收 | 改造后 |
    |---|---|---|---|
    | easy | 163 | 167（多派 4） | 163 |
    | medium | 363 | 369（多派 6） | 363 |
    | **hard** | **90** | **80（少 10）** | **90** |

    15 个「批次×档位」被这样吃掉、15/28 个批次受影响。（i2 的批次账本记的是
    `effective 90 → allocated_to_groups 76`，比我的复算再少 4；`effective` 两边逐字相同，
    差额口径见 K1 汇报的"待证"一条。）

    ## 三条不变量（都由构造保证，不靠调用方自觉）

    1. `sum_g result[g][level] == effective[level]`（逐档；批次生效配额一分不丢）
    2. `sum_level result[g] == types[g]`（每组拿到的道数不变）
    3. 同输入 ⇒ 同输出（纯整数运算 + 固定 tie-break）

    ## 单组：**逐字**走老路径

    只有一个组时直接 `_allocate_quota(effective, count)`（与改造前同一个调用）：
    组间没有可分的对象，容量约束也无处施力（唯一那个组必须接住全部配额），
    所以这一条既是语义结论、也是"单组零回归"的保证。

    ## 退化行为

    - `sum(types) != sum(effective)`（生产不可达：两者都由 `total` 派生）⇒ 退回
      "每组各算一次"的旧行为并记 WARNING —— 此时不变量 1、2 无法同时成立，
      不静默改语义比硬凑更重要；
    - hard 容量不足 ⇒ 见 `_spread_hard_across_groups` 的退化说明。
    """
    groups = [(g, int(c)) for g, c in (types or {}).items() if int(c or 0) > 0]
    levels = [(level, int(value)) for level, value in (effective or {}).items() if int(value or 0) > 0]
    if not groups:
        return {}
    if not levels:
        return {name: {} for name, _ in groups}
    if len(groups) == 1:
        return {groups[0][0]: _allocate_quota(effective, groups[0][1])}
    row_total = sum(count for _, count in groups)
    col_total = sum(value for _, value in levels)
    if row_total != col_total:
        logger.warning(
            "分组难度分配：题型总道数 %d 与生效难度总道数 %d 不相等，退回每组各算一次（旧行为）",
            row_total,
            col_total,
        )
        return {name: _allocate_quota(effective, count) for name, count in groups}

    names = [name for name, _ in groups]
    sizes = [count for _, count in groups]
    level_names = [level for level, _ in levels]
    totals = [value for _, value in levels]

    matrix = [[0] * len(levels) for _ in groups]
    hard_col = level_names.index("hard") if "hard" in level_names else None
    if hard_col is not None:
        caps = None if not hard_slots else [int((hard_slots or {}).get(name, 0) or 0) for name in names]
        for i, value in enumerate(_spread_hard_across_groups(sizes, totals[hard_col], caps)):
            matrix[i][hard_col] = value

    rest_cols = [j for j in range(len(levels)) if j != hard_col]
    if rest_cols:
        rest = _spread_remainder_2d(
            [sizes[i] - matrix[i][hard_col] for i in range(len(groups))] if hard_col is not None else list(sizes),
            [totals[j] for j in rest_cols],
        )
        for i in range(len(groups)):
            for k, j in enumerate(rest_cols):
                matrix[i][j] = rest[i][k]

    return {
        names[i]: {level_names[j]: matrix[i][j] for j in range(len(levels)) if matrix[i][j] > 0}
        for i in range(len(groups))
    }


def _hard_slots_by_type(
    card_slots: Dict[int, Dict[str, int]],
    batch: List[dict],
) -> Dict[str, int]:
    """各题型落在**厚卡**上的槽数：`{题型: 槽数}`

    `_cap_difficulty` 只让 `>= HARD_MIN_CONTENT_CHARS` 的卡撑住 hard，所以"这一组
    最多能交出几道**活下来的** hard" == 该组落在厚卡上的槽数。分配 hard 时以它为
    每组的容量上限（见 `_allocate_difficulty_by_group`）。

    ⚠️ 这是**上界**不是保证：模型仍可能把 hard 题自报挂在薄卡上（那样会被
    `_cap_difficulty` 降级，并记 `content_insufficient`）—— 那是模型的行为，
    与"分配器把 hard 派给了没有厚卡槽的组"是两件事，账本上必须能分开。
    """
    counts: Dict[str, int] = {}
    for card_index, slots in (card_slots or {}).items():
        if not (1 <= int(card_index) <= len(batch)):
            continue
        if not _is_thick_card(batch[int(card_index) - 1]):
            continue
        for question_type, count in (slots or {}).items():
            if int(count or 0) > 0:
                counts[question_type] = counts.get(question_type, 0) + int(count)
    return counts


def _allocate_card_slots(
    card_count: int,
    per_card: int,
    types: Dict[str, int],
) -> Dict[int, Dict[str, int]]:
    """把题型配额摊到**卡**上：`{卡号(1-based): {题型: 道数}}`

    ## 为什么题单必须有这一维（审计甲 A-02，P0）

    改造前题单只有"总共 3 道 choice / 2 道 fill_blank"这种**题型 × 难度**两维，
    卡维度没有实现。于是三个题型组各建一个会话、各自从 0 计数，模型把题集中
    挂在前几张卡上时，代码只按"组内计数"放行：

    | 情形 | 改造前实测 |
    |---|---|
    | 5 卡 × 每卡 1 道 × 2:1:1 | `{卡1:3, 卡2:1, 卡3:1, 卡4:0, 卡5:0}` |
    | 30 卡 × 每卡 1 道 | 30 道题只落在 **15 张卡**上（其中 8 张超上限、15 张 0 道） |

    而 v4 提示词明写"每个知识点最多 1 道"（`prompts.py:1310`、`:1148-1151`）——
    承诺在提示词里，执行却没进代码。这个函数把"第 k 张卡该拿到哪几道题"算出来，
    `_generate_type_group` 再按它落位（见 `_CardPlacer`）。

    ## 算法（确定性 + 覆盖保证 + 每卡不超过上限）

    逐题型、逐槽位地挑**当前最空**的卡；并列时从 `cursor` 轮转，保证每张卡都能轮到。
    三条性质都由构造保证，不依赖模型：

    - **行和**：`sum(types)` == `card_count * per_card` ⇒ 每张卡恰好 `per_card` 个槽；
    - **列和**：每个题型分到的槽数 == `types[该题型]`（逐槽递减，不会多发）；
    - **确定性**：同一批卡片 + 同一份配比 ⇒ 同一个映射（"计划 vs 实际"才可比）。

    ⚠️ 题型是**成块**落在卡上的（per_card=1 时前 15 张卡归 choice、16–23 归 fill_blank…）。
    没有做"题型交错铺开"：交错只是观感，代价是算法失去可复算性，
    而"覆盖"这件事与交错无关。若以后要交错，改这里一处即可。
    """
    slots: Dict[int, Dict[str, int]] = {k: {} for k in range(1, card_count + 1)}
    if card_count <= 0 or per_card <= 0:
        return slots

    filled = {k: 0 for k in range(1, card_count + 1)}
    cursor = 1
    left_over = 0
    for qtype, count in types.items():
        remaining = int(count or 0)
        while remaining > 0:
            open_cards = [k for k in range(1, card_count + 1) if filled[k] < per_card]
            if not open_cards:
                left_over += remaining
                remaining = 0
                break
            fewest = min(filled[k] for k in open_cards)
            pool = [k for k in open_cards if filled[k] == fewest]
            ahead = [k for k in pool if k >= cursor]
            pick = ahead[0] if ahead else pool[0]
            slots[pick][qtype] = slots[pick].get(qtype, 0) + 1
            filled[pick] += 1
            cursor = pick + 1 if pick < card_count else 1
            remaining -= 1

    if left_over:
        # 只可能出现在"配额总量 > 卡数 × 每卡上限"时（`build_question_plan` 按
        # `len(batch) * per_card` 算 total，正常不会发生）。不静默吞掉：
        # 这批槽位缺口会在题单里少掉，`plan.total` 与实际可放置量对不上时必须可见。
        logger.warning(
            "卡槽分配不足：%d 个槽位没有卡可放（卡数=%d 每卡上限=%d 题型配额=%s）",
            left_over,
            card_count,
            per_card,
            types,
        )
    return slots


@dataclass(frozen=True)
class QuestionPlan:
    """一批卡片的**显式题单**（题型 × 难度 × 每卡上限 × **卡槽**）

    这是 B2 的"权威计划"：既下发给模型（配比段），又是事后比对的基准。
    落库时整个 `as_dict()` 会写进每一行 `quiz_items.metadata`——因为
    `quiz_items` 现在**没有任何字段能回答"计划几个 hard"**（审计 §6.3-B2 第 3 条），
    而加列不在本轮范围（用已有的 `metadata` JSON 列，不动 schema）。

    Attributes:
        types: `{题型: 道数}`（已按比例分配到本批卡片数）
        difficulties: **请求的**难度配额（模型看到的上限来自 `effective_difficulties`）
        effective_difficulties: 按卡片信息量**封顶后**真正下发的配额
        per_card: 每卡题数上限
        total: 本批计划出多少道
        hard_requested / hard_cap: 请求的 hard 数 / 卡片能支撑的 hard 上限
        card_slots: `{卡号: {题型: 道数}}` —— 回答"第 k 张卡该拿到哪几道题"
    """

    types: Dict[str, int]
    difficulties: Dict[str, int]
    effective_difficulties: Dict[str, int]
    per_card: int
    total: int
    hard_requested: int
    hard_cap: int
    #: `{卡号(1-based): {题型: 道数}}` —— 题单的**卡维度**（审计甲 A-02）
    #:
    #: 前三维（题型 × 难度 × 每卡上限）能回答"出几道 choice"，
    #: 但回答不了"**第 k 张卡**该拿到哪几道题"；而后者才是"每张卡都有题"的执行依据。
    #: 由 `_allocate_card_slots` 按构造保证：每张卡恰好 `per_card` 个槽、每个题型列和不变。
    card_slots: Dict[int, Dict[str, int]] = field(default_factory=dict)

    #: 各题型组落在**厚卡**上的槽数：`{题型: 槽数}`（`hard` 分配时的容量上限）
    #:
    #: `_cap_difficulty` 只让 `>= HARD_MIN_CONTENT_CHARS` 的卡撑住 hard，所以
    #: "这一组最多能交出几道**活下来的** hard" == 该组落在厚卡上的槽数。
    #: 分配 hard 时以它为上限（`_allocate_difficulty_by_group`），否则 hard 会派给
    #: 只有薄卡槽的组、被降级后又把账记到"卡片不够厚"头上 —— 那是分配器自己造的假红。
    #:
    #: 空 dict = "调用方没给容量" ⇒ 不设约束（直接用 `QuestionPlan(...)` 构造的用例）。
    hard_slots_by_type: Dict[str, int] = field(default_factory=dict)

    def plan_dims(self) -> Dict[str, Dict[str, int]]:
        """落库用的 `plan`：**只有配额维度**，且是"模型真正被要求的那一份"

        形状刻意对齐 D2 的 `quiz_plan_vs_actual` 契约（`tests/prompteval/checks.py`）：
        `plan` / `actual` 必须是 `{维度: {取值: 计数}}`，维度名只认
        `question_types` / `difficulty_mix`，**不许夹带整数**（夹带整数会让
        `_as_dimension_map` 认不出形状、整条检查退化成 `na`）。

        ⚠️ `difficulty_mix` 放的是**封顶后的**配额（`effective_difficulties`），
        而不是调用方最初请求的那一份。理由：`plan` 的含义是"模型被要求出什么"——
        拿一份没人执行的计划去比实际，比出来的差额没有解释价值。
        最初的请求与封顶量都在 `plan_meta()` 里留痕。
        """
        return {
            "question_types": dict(self.types),
            "difficulty_mix": dict(self.effective_difficulties or self.difficulties),
        }

    def plan_meta(self) -> Dict[str, Any]:
        """落库用的补充信息（**不进** `plan`：见 `plan_dims` 的说明）

        这些字段回答的是"计划是怎么算出来的"，尤其是
        `hard_requested > hard_cap` 这一对 —— 它是"卡片信息量是 hard 的供给上限"
        这条审计结论在每一行数据上的可复算形式。

        `card_slots`（A-02）是**卡维度**的计划：`{"3": {"choice": 1}}` 的含义是
        "第 3 张卡计划拿到 1 道 choice"。没有它，"第 k 张卡有没有题"这件事在库里
        无从复核 —— 只能靠逐行数 `card_id`，而逐行数**看不出"本该有却没有"**。
        """
        return {
            "per_card": self.per_card,
            "total": self.total,
            "requested_difficulty_mix": dict(self.difficulties),
            "effective_difficulty_mix": dict(self.effective_difficulties),
            "hard_requested": self.hard_requested,
            "hard_cap": self.hard_cap,
            # 只留非空槽位：`per_card=1` 的 30 卡批次 = 30 条 `{"k": {"type": 1}}`
            "card_slots": {str(k): dict(v) for k, v in self.card_slots.items() if v},
            "cards_with_slots": len(self.covered_cards()),
            "cards_without_slots": [k for k, v in self.card_slots.items() if not v],
            # hard 的**分组容量**：`{"choice": 2, "fill_blank": 0}` 的含义是
            # "choice 有 2 个槽落在厚卡上、fill_blank 一个都没有"。分配 hard 时以它为
            # 上限（见 `difficulty_quota_by_group`），所以"这一档为什么落在这个组"
            # 事后能从这里复算 —— 否则只能看到一个 hard 配额凭空换了组。
            "hard_slots_by_type": dict(self.hard_slots_by_type),
            # 各组**实际被要求**的难度配额：`{"choice": {"medium": 1, "hard": 1}}`。
            # 逐档列和恒等于 `effective_difficulty_mix`（`difficulty_quota_by_group`
            # 的不变量①），所以"这一批的 hard 有没有真的派给某个组"在行上就能复核 ——
            # 否则只能去 `task_runs.metadata` 的批次账本里找 `group_difficulty_mix`。
            "difficulty_quota_by_group": {
                group: dict(quota) for group, quota in self.difficulty_quota_by_group().items() if quota
            },
        }

    def slots_for(self, question_type: str) -> Dict[int, int]:
        """该题型在本批的**卡槽表**：`{卡号: 该题型要出几道}`

        这是 `_generate_type_group` 的 `card_quota`：一个题型组只能落在自己的槽上，
        于是"三个组各自从 0 数"这件事在结构上不可能再发生（A-02 的修法）。
        """
        return {
            k: int(v.get(question_type, 0) or 0)
            for k, v in sorted(self.card_slots.items())
            if int(v.get(question_type, 0) or 0) > 0
        }

    def covered_cards(self) -> List[int]:
        """题单给到了题（至少 1 个槽）的卡号，升序"""
        return [k for k, v in sorted(self.card_slots.items()) if sum(v.values()) > 0]

    def difficulty_quota_by_group(self) -> Dict[str, Dict[str, int]]:
        """**整批一次算好**的各组难度配额：`{题型: {难度: 道数}}`

        与旧 `difficulty_quota_for()` 的差别不是写法而是**语义**：那个是"逐组各算一次
        `_allocate_quota`"，三次独立取整会把批次生效配额打散（`5dd2c8ce` b4：
        生效 hard=1，三组合计 hard=0）；这里是二维一次成型，
        `sum_g result[g][level] == effective[level]` 由构造保证。

        `hard` 还额外受**该组落在厚卡上的槽数**约束（`hard_slots_by_type`）——
        否则 hard 会派给只有薄卡槽的组，被 `_cap_difficulty` 降级后又把账记到
        "卡片不够厚"头上，等于让分配器自己造一个假红。
        """
        return _allocate_difficulty_by_group(
            self.types,
            self.effective_difficulties,
            self.hard_slots_by_type,
        )

    def difficulty_quota_for(self, question_type: str) -> Dict[str, int]:
        """该题型应分摊到的难度配额（= `difficulty_quota_by_group()` 里那一行）

        保留方法名只为不让"单组"调用方（用例、直调）改成两步；实现已改为
        **整批一次分配后取行** —— "逐组取整"那条路径不再存在（C-12）。
        """
        return self.difficulty_quota_by_group().get(question_type, {})


def _group_rounding_deltas(
    plan: "QuestionPlan",
    allocated_diffs: Dict[str, int],
) -> Dict[str, int]:
    """批次级难度配额 vs 各题型组实际收到的合计：`{难度: 差值}`（差 0 的不出现）

    负数 = 这一档被分组取整**吃掉**（提示词里没有它，模型交不出来）；
    正数 = 这一档**接盘**了别的档（`_allocate_quota` 把溢出的那道并了进来）。

    纯计算、无副作用：同一份 `plan` + 同一份 `allocated_diffs` ⇒ 同一份结果，
    所以"这一批的取整账"可复算（改造前真库 `5dd2c8ce` b4 就是 hard −1 / medium +1）。

    ⚠️ 2026-11-23 起这是**防回归**判据：分配由 `_allocate_difficulty_by_group()` 整批
    一次完成，正常调用下 `allocated_diffs` 与 `effective_difficulties` 逐档相等 ⇒
    本函数返回空 dict。它仍然保留，因为"三组实际收到的合计 == 生效配额"这条不变量
    只有在**运行时**才复核得到（静态看代码看不出某个组被跳过）。
    """
    deltas: Dict[str, int] = {}
    levels = set(plan.effective_difficulties or {}) | set(allocated_diffs or {})
    for level in levels:
        want = int((plan.effective_difficulties or {}).get(level, 0) or 0)
        got = int((allocated_diffs or {}).get(level, 0) or 0)
        if got != want:
            deltas[level] = got - want
    return deltas


def _per_card_limit(batch: List[dict], target_categories: Optional[list], target_difficulty: Optional[str]) -> int:
    """本批的每卡题数上限 = 各卡需求数的**最大**值

    定向出题时 `_questions_for_card` 会给盲点卡 2 道（1 中 + 1 难）、拓展卡 1 道（难）；
    普通卡片 1 道。取最大值的含义是"任何一张卡都不该超过这个数"，
    而实际能出几道仍由题型/难度配额决定（两个约束取交集）。
    """
    limit = DEFAULT_PER_CARD_LIMIT
    if not target_categories:
        return limit
    for card in batch:
        reqs = _questions_for_card(card, target_categories, target_difficulty)
        limit = max(limit, sum(int(r.get("count") or 0) for r in reqs))
    return max(1, limit)


def build_question_plan(
    batch: List[dict],
    question_types: Dict[str, int],
    difficulty_mix: Dict[str, int],
    per_card: int,
) -> QuestionPlan:
    """算出一批卡片的显式题单（**难度按卡封顶**也在这里）

    ## 难度封顶的判据（不是拍脑袋）
    真库 3632 道题按卡片 `content` 长度分组：`<30 字` hard **0/1130**、
    `30–59` **0.25%**、`60–119` **0.95%**、`≥120 字` **4.2%**（17 倍）。
    转折点在 ≈120 字 = 当前均值（49.6 字）的 2.4 倍 ⇒ `HARD_MIN_CONTENT_CHARS = 120`。

    所以"这张卡最多能支撑到哪一档"是**可算的**：
    - `len(content) < 120` ⇒ 天花板 `medium`，请求的 hard 配额**退回 medium**
      并在 `shortfall` 里写明 `HARD_SHORTAGE_REASON`；
    - `len(content) ≥ 120` ⇒ 允许 hard，但仍需模型给出 `hops ≥ 3`
      （由 `_cap_difficulty` 逐条复核）。

    ⚠️ 退回 medium 而不是"照旧请求 hard"：后者会让模型在短卡上硬凑 hard，
    而那正是"假难度"的产生方式（标签题被标成 hard）。
    """
    total = len(batch) * max(1, per_card)
    types = _allocate_quota(question_types, total)
    requested = _allocate_quota(difficulty_mix, total)
    hard_requested = int(requested.get("hard", 0) or 0)
    hard_cap = max(1, per_card) * sum(1 for card in batch if _is_thick_card(card))
    effective = dict(requested)
    if hard_requested > hard_cap:
        overflow = hard_requested - hard_cap
        effective["hard"] = hard_cap
        # 溢出量并入 medium：medium 是"信息量不足"时唯一站得住的档
        effective["medium"] = int(effective.get("medium", 0) or 0) + overflow
        effective = {k: v for k, v in effective.items() if v > 0}
    # A-02：卡维度配额。**与 `types` 同源**（列和 == types），所以
    # "按卡执行"不会改变题型配额 —— 它只是把配额摊到了卡上。
    card_slots = _allocate_card_slots(len(batch), max(1, per_card), types)
    return QuestionPlan(
        types=types,
        difficulties=requested,
        effective_difficulties=effective,
        per_card=max(1, per_card),
        total=total,
        hard_requested=hard_requested,
        hard_cap=hard_cap,
        card_slots=card_slots,
        # hard 的分组容量：哪些题型组的槽落在厚卡上（见 `difficulty_quota_by_group`）。
        # 与 `hard_cap` 同源（都是 `per_card × 厚卡数`），两者漂移时分配器会 WARNING。
        hard_slots_by_type=_hard_slots_by_type(card_slots, batch),
    )


# ===========================================================================
# 2026-11-23（K2 实测之后）：**一次 LLM 调用最多带几张卡**
# ===========================================================================
#
# ## 为什么必须拆（不是"把超时调大"）
#
# K2 的逐环实验（`_agenttmp/ai-audit/k2-full-rerun/REPORT.md` §7.1）把因果钉死在三处：
#
# | 实验 | 结果 |
# |---|---|
# | 应用**真实发出**的请求体（30 卡 / `max_tokens=16384` / `response_format` 照旧） | **900s ReadTimeout** |
# | 同一 body，只把 `max_tokens` 调小 | 64→4.5s / 1024→13.5s / 4096→48.6s，**三次 `content` 都是 0**、`finish=length` |
# | 同一 system prompt、题单一个字没动，只把**卡片 30 → 3** | **200 / 58.1s / content 1930 字符 / JSON 合法** |
#
# ⇒ 模型把整个预算烧在 `reasoning_content` 上、正文一个字不吐；而"几张卡"是
# **唯一被实测过能跑通的那个旋钮**（注意第三行：题数没变、只有卡片数变了）。
# 所以这里给"一次调用带几张卡"加一个显式上限（`settings.llm_quiz_max_cards_per_call`），
# 默认 3 = 那条实验的可跑通点。
#
# ## 拆的是"调用"，不是"批"
#
# | 层 | 语义 | 拆批之后 |
# |---|---|---|
# | 批（`QUIZ_BATCH_SIZE=30`） | 一次理解的产出覆盖的卡片集合 | **不变** |
# | 题单 `QuestionPlan` | 整批的 `{题型:道数} × {难度:道数} × 每卡槽位` | **不变**（仍按整批算） |
# | 一次 LLM 调用 | 一次 API 请求 | 拆成 ≤N 张卡的**子批**（本节的活） |
# | `plan` / `actual`（落库） | 计划 / 实得 | **仍是整批口径**（见 `_generate_questions` 的说明） |
#
# 于是"逐档配额、卡槽、覆盖补齐、shortfall 记账"全都还在整批层面生效 ——
# 子批只是把同一份计划**分组执行**。代价是每次子调用都要重付一份 system prompt
# （v4 ≈ 1.2k tokens），换来的是"不再必然超时"。
#
# ## 为什么子批按**连续卡号**切，而不是"每 N 张抽一张"
#
# 确定性要求"同样输入 ⇒ 同样子批"，而交错切法会让"哪张卡和哪张卡同批"随
# `per_card`/配比漂移；连续切片只有一个参数（N），且与题单的卡槽块（
# `_allocate_card_slots` 本来就把题型成块铺在卡上）对齐。

#: 子批里没有一张厚卡时，hard 被退回 medium 的 `shortfall.reason`
#:
#: 为什么需要**单独**一条 reason 而不是复用 `HARD_SHORTAGE_REASON`：
#: 那条的判据是"这张卡（单卡）撑不住 hard"，而这里说的是"**这一小批**里一张厚卡
#: 都没有" —— 两者在报表上的处置不同，混成一条会让"分配器把 hard 派错了地方"
#: （代码缺陷，要修）与"这批卡确实不够厚"（供给事实，要记账）看起来一模一样。
CHUNK_HARD_SUPPLY_REASON = (
    "本子批只带 {cards} 张卡、其中没有一张 ≥{floor} 字的卡：hard 要求 hops≥3，"
    "薄卡上不可能满足，故**未向模型请求** hard（原本的 {moved} 道改要 medium）"
)


def _describe_exception(exc: BaseException) -> str:
    """异常的可诊断描述：`类名: 消息`（消息为空时用 `repr` 兜底）

    ## 为什么需要它（K2 §7.4 的现场）

    `httpx.ReadTimeout` / `ConnectTimeout` 这类异常的 `str()` **是空串**，
    而这里此前把 `error = str(exc)` 当成"失败原因"一路传到日志与结果里 ——
    于是真库里留下 `success=0 / error=NULL`、日志里写成 `error=` 的空白，
    排查时只能靠 monkeypatch 打探针才知道是超时。异常**类型**恰恰是那一行
    唯一能指出方向的信息，不能丢。
    """
    name = type(exc).__name__
    message = str(exc).strip()
    return f"{name}: {message}" if message else f"{name}: {exc!r}"


def _is_thick_card(card: dict) -> bool:
    """这张卡够不够厚（`>= HARD_MIN_CONTENT_CHARS`）—— hard 的**必要**条件

    单点定义：`build_question_plan` 的 `hard_cap`、`_hard_slots_by_type` 的容量、
    子批的 hard 容量三处用的是同一句话，不许各写一份长度判断。
    """
    return len(str(card.get("content") or "")) >= HARD_MIN_CONTENT_CHARS


def _chunk_card_numbers(card_numbers: List[int], limit: int) -> List[List[int]]:
    """把卡号切成**连续**的、每块 ≤ `limit` 张的子批（确定性，空输入 ⇒ 空列表）

    `[1..15] × limit=3` ⇒ `[[1,2,3],[4,5,6],[7,8,9],[10,11,12],[13,14,15]]`
    """
    size = max(1, int(limit or 1))
    ordered = [int(k) for k in card_numbers]
    return [ordered[i : i + size] for i in range(0, len(ordered), size)]


def _format_card_span(card_numbers: List[int]) -> str:
    """卡号列表 → 人读区间（`[1,2,3]` ⇒ `"1–3"`，跳号时逐段逗号分隔）"""
    ordered = sorted(int(k) for k in card_numbers)
    if not ordered:
        return "（空）"
    runs: List[Tuple[int, int]] = []
    start = prev = ordered[0]
    for number in ordered[1:]:
        if number == prev + 1:
            prev = number
            continue
        runs.append((start, prev))
        start = prev = number
    runs.append((start, prev))
    return "、".join(f"{a}" if a == b else f"{a}–{b}" for a, b in runs)


@dataclass(frozen=True)
class CardChunkCall:
    """**一次 LLM 调用**的输入规格（子批）——`_generate_group_in_chunks` 的执行单位

    Attributes:
        question_type: 本子批的题型（一个子批只问一个题型，理由见 `_generate_type_group`）
        batch: 子批的卡片（原 dict 的切片，`card_index` 在提示词里是**子批内**序号）
        card_indices: 子批内序号 → **整批**卡号（1-based）；结果回写用它换回全局口径
        card_quota: `{子批内卡号: 本组在该卡上的槽数}`（喂给 `_CardPlacer`）
        count: 本次要出的道数（== `sum(card_quota.values())`）
        difficulty_quota: 本次要的难度配额（子批级；各子批之和 == 该组配额）
        hard_suppressed: 因"本子批没有厚卡"而未请求的 hard 道数（>0 时必有 shortfall 条目）
    """

    question_type: str
    batch: List[dict]
    card_indices: List[int]
    card_quota: Dict[int, int]
    count: int
    difficulty_quota: Dict[str, int]
    hard_suppressed: int = 0

    @property
    def span(self) -> str:
        """人读的卡号区间（日志与账本用）"""
        return _format_card_span(self.card_indices)


def _plan_chunked_calls(
    *,
    question_type: str,
    group_quota: Dict[str, int],
    group_slots: Dict[int, int],
    batch: List[dict],
    max_cards: int,
) -> Tuple[List[CardChunkCall], List[Dict[str, Any]]]:
    """把一个"批次 × 题型"组切成若干**子批调用**，并把难度配额**无损地**分下去

    ## 两条不变量（都由构造保证）

    1. **道数不丢**：`sum(call.count for call in calls) == sum(group_slots.values())`
       —— 子批的道数就是它自己那些槽的数量；
    2. **配额不丢**：逐档 `sum(call.difficulty_quota[level]) == group_quota[level]`
       —— 由 `_allocate_difficulty_by_group` 的列和不变量保证（除非下面的
       "hard 供给"分支主动退回，那时会**同时**记一条 shortfall，账不会消失）。

    ## hard 的容量按**子批**算（这是本轮新增的一层，也是 §7.1 的病根）

    `hard_slots_by_type` 只约束到"哪个**题型组**拿到 hard"，约束不到"组里**哪几张卡**"。
    30 卡批次的真实形态（`9948c4e1` 批次 1，离线复算）：choice 组 15 个槽里
    只有第 3、8 张是厚卡（162 / 124 字），其余 13 张是 30–119 字的薄卡；
    提示词却只说"hard × 2" —— 模型既不知道那 2 道该落在哪两张卡，也没有别的线索，
    只能对着 15 张薄卡反复权衡（这正是它烧光 reasoning 预算的地方）。
    拆成 3 张卡一个子批之后，容量可以按子批算：**没有厚卡的子批一道 hard 都不请求**，
    hard 只会出现在真的含厚卡的那几个子批里。

    Returns:
        `(calls, adjustments)`；`adjustments` 是"因供给不足而未请求 hard"的
        `shortfall` 条目（由调用方并入批次账本，`source="code"`、可复核）。
    """
    cards = [int(k) for k, v in sorted((group_slots or {}).items()) if int(v or 0) > 0]
    if not cards:
        return [], []
    chunks = _chunk_card_numbers(cards, max_cards)
    names = [f"chunk{i}" for i in range(len(chunks))]
    sizes = [sum(int(group_slots[k] or 0) for k in chunk) for chunk in chunks]
    #: 每个子批**落在厚卡上的槽数** = 该子批最多能交出几道"活下来的" hard
    caps = [sum(int(group_slots[k] or 0) for k in chunk if _is_thick_card(batch[k - 1])) for chunk in chunks]
    split = _allocate_difficulty_by_group(
        {name: size for name, size in zip(names, sizes, strict=True)},
        dict(group_quota or {}),
        {name: cap for name, cap in zip(names, caps, strict=True)},
    )

    calls: List[CardChunkCall] = []
    adjustments: List[Dict[str, Any]] = []
    for index, chunk in enumerate(chunks):
        quota = {level: int(want) for level, want in (split.get(names[index]) or {}).items() if int(want or 0) > 0}
        suppressed = 0
        if caps[index] <= 0 and int(quota.get("hard", 0) or 0) > 0:
            # 子批里没有一张厚卡 ⇒ **不请求 hard**（模型请求了也只会被 `_cap_difficulty` 降级）。
            # 正常不可达（`_spread_hard_across_groups` 会先尊重容量），走到这里说明
            # 该组的 hard 配额本身就超出了它自己的厚卡容量 —— 所以既退回 medium，也记账。
            suppressed = int(quota.pop("hard"))
            quota["medium"] = int(quota.get("medium", 0) or 0) + suppressed
            adjustments.append(
                {
                    "source": "code",
                    "origin": "code",
                    "cause": "content_insufficient",
                    "corroborated": True,
                    "bucket": "difficulty_mix.hard",
                    "dim": "difficulty_mix",
                    "key": "hard",
                    "question_type": question_type,
                    "difficulty": "hard",
                    "missing": suppressed,
                    "reason": CHUNK_HARD_SUPPLY_REASON.format(
                        cards=len(chunk),
                        floor=HARD_MIN_CONTENT_CHARS,
                        moved=suppressed,
                    ),
                    "detail": f"子批卡号 {_format_card_span(chunk)}；本子批厚卡数 0",
                }
            )
        calls.append(
            CardChunkCall(
                question_type=question_type,
                batch=[batch[k - 1] for k in chunk],
                card_indices=chunk,
                card_quota={i + 1: int(group_slots[k] or 0) for i, k in enumerate(chunk)},
                count=sizes[index],
                difficulty_quota=quota,
                hard_suppressed=suppressed,
            )
        )
    return calls, adjustments


def _quiz_max_cards_per_call() -> int:
    """一次出题调用最多带几张卡（配置 → 钳位，缺字段时回落到代码默认值）

    为什么钳位而不是直接信任配置：这个值决定"一个批次要发几次请求"，
    取 0 会让分块算法切出空子批（`_chunk_card_numbers` 的 `max(1, …)` 已经兜住，
    但"每块 1 张"与"每块 0 张"是两种完全不同的成本形态，不该由一次手滑决定）。
    """
    raw = getattr(settings, "llm_quiz_max_cards_per_call", 3)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = 3
    return max(1, min(value, QUIZ_BATCH_SIZE))


def _warn_if_hard_without_supply(
    plan: QuestionPlan,
    group_quotas: Dict[str, Dict[str, int]],
    note_id: str,
    batch_no: int,
) -> None:
    """自检：整批没有厚卡、却仍有题型组被要求出 hard ⇒ 容量约束被绕过了

    ## 它回答的是"挡了没有"这个可复核的问题

    `hard` 的容量在**三处**依次收窄：`build_question_plan`（`hard_cap` 把整批的
    hard 压到 `per_card × 厚卡数`）、`_hard_slots_by_type` + `_spread_hard_across_groups`
    （只把 hard 派给**真的持有厚卡槽**的题型组）、`_plan_chunked_calls`（子批级容量）。
    三层都成立时，`hard_cap == 0` ⇒ 任何组都拿不到 hard。

    所以一旦这里亮 WARNING，说明其中一层被改坏或被人绕过 —— 那时 hard 会落到
    薄卡上、被 `_cap_difficulty` 逐条降级，账本还会把原因记成"卡片信息量不足"
    （把代码缺陷写成供给事实）。留一个**只在运行时**才能复核的判据，
    比在代码里读一遍三条不变量更可靠。
    """
    if plan.hard_cap > 0:
        return
    offenders = {
        group: int((quota or {}).get("hard", 0) or 0)
        for group, quota in (group_quotas or {}).items()
        if int((quota or {}).get("hard", 0) or 0) > 0
    }
    if offenders:
        logger.error(
            "笔记 %s 批次 %d 整批没有 ≥%d 字的卡（hard_cap=0），却仍有组被要求 hard=%s "
            "—— hard 的分组/子批容量约束至少被绕过了一层",
            note_id[:8],
            batch_no,
            HARD_MIN_CONTENT_CHARS,
            offenders,
        )


def _remap_chunk_items(items: List[Dict[str, Any]], card_indices: List[int]) -> List[Dict[str, Any]]:
    """把子批产物里的**子批内卡号**换回**整批卡号**（`card_index` 与 `card_index_declared`）

    不换会怎样：子批 2 的第 1 张卡在整批里是第 4 张，写库时 `_card_for(batch, 1)` 会把
    题挂到**第 1 张卡**上 —— 题与卡片内容错配，而且账本（`difficulty_ceiling` /
    `card_id`）会按那张错的卡复算。所以换回必须是逐条、无例外的。
    """
    out: List[Dict[str, Any]] = []
    for data in items:
        mapped = dict(data)
        for key in ("card_index", "card_index_declared"):
            local = _int_or_none(mapped.get(key))
            if local is not None and 1 <= local <= len(card_indices):
                mapped[key] = card_indices[local - 1]
        out.append(mapped)
    return out


def _remap_chunk_entries(
    entries: List[Dict[str, Any]],
    card_indices: List[int],
) -> List[Dict[str, Any]]:
    """`shortfall` 条目里的 `card_index` 同样要换成整批卡号（其余字段原样保留）"""
    out: List[Dict[str, Any]] = []
    for entry in entries:
        mapped = dict(entry)
        local = _int_or_none(mapped.get("card_index"))
        if local is not None and 1 <= local <= len(card_indices):
            mapped["card_index"] = card_indices[local - 1]
        out.append(mapped)
    return out


def _hops_of(data: Dict[str, Any]) -> Optional[int]:
    """从题目的 `difficulty_features.hops` 里取整数（容忍 `"3+"` / `"2"` / 缺失）"""
    features = data.get("difficulty_features") or {}
    if not isinstance(features, dict):
        return None
    raw = features.get("hops")
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return int(raw)
    digits = [c for c in str(raw) if c.isdigit()]
    return int("".join(digits)) if digits else None


def _cap_difficulty(data: Dict[str, Any], card: dict) -> Tuple[Dict[str, Any], Optional[str]]:
    """**难度按卡封顶**：把支撑不住的 `hard` 降成 `medium`，并返回原因

    判据（B2 第 4 条 / `07-prompt-drafts.md` §A 的硬规则）：

    - `len(卡片 content) < 120` ⇒ 一律封在 `medium`，原因 `HARD_SHORTAGE_REASON`
      （实测：这一档的 hard 产出率是 0/1130 —— **供给为 0**，不是模型不努力）；
    - `len ≥ 120` 但模型给的 `hops < 3` ⇒ 同样封在 `medium`，原因
      `HOPS_SHORTAGE_REASON`（`≥120` 的卡也只有 4.2% 是 hard，说明"厚"是必要条件
      不是充分条件，必须再看信息跨度）。

    ⚠️ `hops` **缺失时不因此降级**（只按长度判）：v2/v3 的产物根本没有
    `difficulty_features` 字段，拿"缺失"当"不达标"会把 A3′ 的对照组数据也一起改掉，
    而那正是"判不了就别判"该避免的。
    """
    if str(data.get("difficulty") or "") != "hard":
        return data, None
    content_len = len(str(card.get("content") or ""))
    features_present = isinstance(data.get("difficulty_features"), dict) and bool(data.get("difficulty_features"))
    hops = _hops_of(data)
    reason: Optional[str] = None
    if content_len < HARD_MIN_CONTENT_CHARS:
        reason = HARD_SHORTAGE_REASON
    elif features_present and hops is not None and hops < 3:
        reason = HOPS_SHORTAGE_REASON
    if not reason:
        return data, None
    capped = dict(data)
    capped["difficulty"] = "medium"
    capped["difficulty_capped_from"] = "hard"
    return capped, reason


def _card_for(batch: List[dict], card_index: Any) -> Tuple[int, dict]:
    """`card_index`（1-based）→ `(合法下标, 卡片)`；越界收敛到第 1 张

    越界**不丢题目**（生产上宁可把题挂到本批第 1 张卡，也不能让一道做出来的题消失），
    但越界这件事必须可见 —— 由 `card_index_range` 在 D2 的 harness 里报警。
    """
    if isinstance(card_index, int) and 1 <= card_index <= len(batch):
        return card_index, batch[card_index - 1]
    return 1, batch[0]


class _CardPlacer:
    """把本组产出的题目**落到本组的卡槽**上 —— 卡维度配额的执行器（审计甲 A-02）

    ## 它修的是什么

    题单现在知道"第 k 张卡该拿到哪几道题"（`QuestionPlan.card_slots`），
    但模型回的是"一组题 + 自报的 `card_index`"。两者要对上只有两条路：
    让模型精确落位，或由代码落位。前者不可靠（实测模型会把题集中挂在前几张卡上：
    30 卡批次里 30 道题只落在 15 张卡上），而且**错误形态是静默的**
    （超出的题被 `per_card_count` 直接丢掉，缺的卡没有任何说明）。

    所以落位进代码，规则两条：

    1. 自报的 `card_index` **仍在本组未用完的槽里** ⇒ 尊重它（正常路径，
       这样"题与卡对得上"，模型写的是哪张卡的内容就挂在哪张卡上）；
    2. 否则落到本组的**下一个空槽**，并把 `from → to` 记进 `reassigned`。
       重定位**不是静默的**：被改挂的行会写 `card_index_declared`，
       批次账本里也有一条 `source="code"` 的重定位说明。

    ## 为什么第 2 条不能换成"直接拒收"

    拒收会让"模型挂错卡"变成"用户少了题"：题已经付过钱，而且**考点内容往往还在
    本批别的卡上**（模型把 30 张卡的题一口气写在前 8 张卡的编号下，就是这么产生的）。
    反过来，"改挂"的风险是题挂到了内容不同的卡上 —— 所以每一处改挂都留痕，
    而不是把风险藏进"每张卡都有题"这个绿灯里。

    ## 每卡上限在这里而不是在提示词里

    `slots` 的列和就是本组配额（`types[qtype]`），每张卡的槽数就是该卡的额度；
    `shared` 是**跨组共享**的批次级计数（A-02 的核心：三个题型组不许各数各的）。
    两个约束都满了 ⇒ `place()` 返回 `None`，调用方拒收并**计入 `shortfall`**
    （`dim="card_slots"`、`source="code"`；只有 `capped` 计数是不够的，见 C-02）。
    """

    def __init__(self, slots: List[int], per_card: int, shared: Dict[int, int]):
        self.remaining: Dict[int, int] = {}
        for card_index in slots:
            self.remaining[card_index] = self.remaining.get(card_index, 0) + 1
        #: 落位顺序（同一个卡号只出现一次，按题单顺序）
        self.order: List[int] = list(self.remaining)
        self.per_card = max(1, int(per_card or 1))
        self.shared = shared
        self.reassigned: List[Dict[str, int]] = []

    def place(self, declared: int) -> Optional[int]:
        """给一条题目分配卡号；本组没有可用的槽时返回 `None`（= 拒收）"""
        if self.remaining.get(declared, 0) > 0 and self.shared.get(declared, 0) < self.per_card:
            self.remaining[declared] -= 1
            self.shared[declared] = self.shared.get(declared, 0) + 1
            return declared
        for card_index in self.order:
            if self.remaining.get(card_index, 0) > 0 and self.shared.get(card_index, 0) < self.per_card:
                self.remaining[card_index] -= 1
                self.shared[card_index] = self.shared.get(card_index, 0) + 1
                self.reassigned.append({"from": int(declared), "to": card_index})
                return card_index
        return None

    def empty_cards(self) -> List[int]:
        """本组还有槽但没被填上的卡（= 这批还会缺题的位置）"""
        return [k for k in self.order if self.remaining.get(k, 0) > 0]

    def exhausted(self) -> bool:
        """本组**再也放不进任何题**：还开着的槽，所在卡都已达到 `per_card`

        ## 它与 `empty_cards()` 是**两件事**（此前只用了后者）

        | 判据 | 含义 | 对应的账 |
        |---|---|---|
        | `empty_cards()` 非空 | 本组还有槽**没填上** | 道数维度存在缺口 |
        | `empty_cards()` 为空 | 每个槽都被用掉 | 道数维度**没有**缺口；难度维度仍可缺 |
        | `exhausted()` | 本组**放不进任何新题**（`place()` 一定返回 `None`） | 缺口是代码侧的卡位饱和造成的 ⇒ 代码记账 |

        `exhausted()` 是"`empty_cards()` 为空"的**超集**：所有槽都被用掉时，
        `remaining` 本来就没有正数项，`any(...)` 必为假。反过来不成立 ——
        `per_card >= 2` 时，槽可能还开着（`remaining > 0`），但那几张卡已被**别的
        题型组**用到 `shared >= per_card`，于是 `place()` 对任何卡号都返回 `None`。
        旧代码只看 `empty_cards()`，这种形态一条账都不记。

        判据与 `place()` 的第二轮循环**逐字同源**（`remaining > 0 and shared < per_card`），
        所以"`exhausted()` 为真 ⇒ `place()` 必返回 `None`"由构造保证。
        """
        return not any(self.remaining.get(k, 0) > 0 and self.shared.get(k, 0) < self.per_card for k in self.order)


def _question_key(question: str, answer: str, question_type: str) -> str:
    """题目的去重键（与影子转正用的是同一套指纹，口径不许两样）"""
    from ..models.quiz_item import QuestionType
    from ..services.shadow_promotion import quiz_content_hash

    try:
        qtype = QuestionType(str(question_type))
    except ValueError:
        qtype = QuestionType.choice
    return quiz_content_hash(question or "", answer or "", qtype)


def _parse_questions_payload(response: str) -> Tuple[list, list]:
    """解析 `{"questions": [...], "shortfall": [...]}`

    兼容只有数组的老形状（v1/v2/v3 不写 `shortfall`）。
    `shortfall` 解析失败**不影响**题目解析 —— 它是"填不满的说明"，
    不是产物的前置条件。
    """
    from ..services.llm_service import parse_json_tolerant

    items = _parse_questions_response(response)
    shortfall: list = []
    result, _info = parse_json_tolerant(response)
    if isinstance(result, dict):
        raw = result.get("shortfall")
        if isinstance(raw, list):
            shortfall = [entry for entry in raw if isinstance(entry, dict)]
    return items, shortfall


def _plan_repair_prompt(
    *,
    question_type: str,
    missing_type: int,
    diff_missing: Dict[str, int],
    produced: List[Dict[str, Any]],
    per_card: int,
    model_shortfall: List[Dict[str, Any]],
) -> str:
    """差额重问的追问文本（**带已出题干**，避免模型重出/重考同一个点）

    这是 B2 第 2 条"校验即修复"的实际载体。三个细节都有理由：

    - **只补缺的**，不复述整批卡片的原文：cards 已经在会话历史里（同一窗口），
      重贴一遍只是重复付输入费；
    - **列出已出题干**：不给的话模型会"再想一遍"，大概率把同一道题换个说法再出一次
      （v1 时代真库里同题干重复就是这么来的）；
    - **点名缺口在哪个格子**（题型/难度）：只写"还差 2 道"时模型会挑最容易的题型补，
      于是缺口永远落在最难的格子上。
    """
    lines = ["上一批还没填满题单，请**只补充缺的那几道**（不要重复已出的题目）："]
    if missing_type > 0:
        lines.append(f"· 还缺 {question_type} × {missing_type} 道")
    if diff_missing:
        detail = "、".join(f"{level} × {count}" for level, count in diff_missing.items())
        lines.append(f"· 难度缺口：{detail}")
    if produced:
        lines.append("已经出过的题干（不要重复，也不要共用同一个 tested_point）：")
        for i, data in enumerate(produced[:20], start=1):
            stem = str(data.get("question") or "").strip().replace("\n", " ")[:60]
            lines.append(f"  {i}. [{data.get('difficulty')}/{data.get('question_type')}] {stem}")
    if model_shortfall:
        reasons = "; ".join(str(entry.get("reason") or "")[:60] for entry in model_shortfall[:5])
        lines.append(f"你上一轮给出的 shortfall 原因：{reasons}")
    lines.append(
        f"每个知识点最多 {per_card} 道题。若确实填不满，**不要硬凑**，"
        "把原因写进 shortfall 即可。JSON 形状与上一次完全相同（questions + shortfall）。"
    )
    # ★ 2026-11-23（审计 §14.3）：追问也要收窄，否则模型继续复述代码约束。
    #
    # ★ 2026-11-24（S2）：与 `_build_cards_text` 逐条对齐（同样四类 + 空数组出口）。
    # 两处措辞必须一致：模型在**第一轮**看到宽的说法、在**追问**里看到窄的说法时，
    # 会按第一轮学到的习惯答，追问的收窄等于没用（真库 943 条里 **319 条**就是这样
    # 留在 "首轮宽、追问窄" 的缝里）。
    lines.append(
        "shortfall 里**不要**复述这四类（系统记账）：① 某卡已出几道/是否到每卡上限；"
        "② 本组卡位是否用尽；③ 本组负责哪些知识点；④ 还差几道 hard/medium。"
        "只写**只有你知道**的原因：卡片信息量不足以支撑该难度 / 卡片信息与已出题重叠到"
        "无法换角度 / 题型与难度在这张卡上无法同时成立。没有就写空数组。"
    )
    return "\n".join(lines)


async def _generate_type_group(
    *,
    session,
    batch: List[dict],
    cards_text: str,
    question_type: str,
    count: int,
    difficulty_quota: Dict[str, int],
    plan: QuestionPlan,
    note_id: str,
    batch_no: int,
    card_quota: Optional[Dict[int, int]] = None,
    shared_counts: Optional[Dict[int, int]] = None,
    repair_rounds: int = MAX_PLAN_REPAIR_ROUNDS,
    seen: Optional[set] = None,
) -> Dict[str, Any]:
    """一个"批次 × 题型"生成组：初次 + 至多 `repair_rounds` 轮差额重问

    Returns:
        `{"items": [...], "shortfall": [...], "rounds": int, "error": str|None,
           "downgraded": [...], "rejected": int, "capped": int,
           "mismatched": int, "reassigned": [...]}`

    ## 为什么按题型分组（而不是一次问全部题型）

    **样例是最强指令**（本仓实测结论，`docs/ai-audit-2026-11.md` §9.3-4）：
    v2 的样例按"配比里第一个题型"取，于是配比里明明有 `fill_blank`，
    模型也照着 choice 的样例填。按题型分组之后，每个会话的系统提示词里
    **样例、题型规则、配比**三处说的是同一个题型，没有可对照错的第二份刻度。

    代价是输入 token 变成"每批每题型一份 system prompt"（v4 ≈ 1.2k tokens）。
    这笔钱换来的是"配比可执行"，而配比正是本轮要解决的那件事。

    ## 卡维度（审计甲 A-02）：`card_quota` + `shared_counts`

    改造前这里只有组内的 `per_card_count` ⇒ 三个组各从 0 数，模型把题集中挂在
    前几张卡时，每组前 N 张卡各吃 1 道，剩下的卡一道没有（30 卡批次实测
    15 张 0 道）。现在：

    - `card_quota`：本组**允许落在哪些卡**（来自 `QuestionPlan.slots_for`），
      由 `_CardPlacer` 执行 —— 槽用完了就拒收（`capped`），不许超发；
    - `shared_counts`：**批次级共享**计数（三个组同一个 dict），保证
      "每张卡的总题数 ≤ `plan.per_card`"是跨组性质，而不是组内性质；
    - 传 `None`（不传）时退回旧行为（只用组内计数），供单组直调的调用方使用。

    ## 拒收要进账本（C-02，2026-11-22 复审）

    `capped` 这个计数本身**不是**账本：它只被调用方写成一行 INFO 日志，而
    `metadata.shortfall` 里一条都没有 ⇒ "计划 3 / 实得 1"在库里无从解释。
    现在按**自报卡**聚合成 `source="code"` + `dim="card_slots"` 的条目
    （题型不符另记一条 `dim="question_types"`），原因只写代码能独立复核的事实。

    ## `seen`：去重键可以**跨子批**共享（2026-11-23 拆批之后）

    拆批之后同一个题型组会被调用多次（`_generate_group_in_chunks`），若每个子调用
    各自从空集合开始去重，两个子批就可能各出一道**内容完全相同**的题。
    传同一个 `set` 进来 ⇒ "同一批内不重复"这条不变量仍在**整批**层面成立
    （`promote_shadow_quizzes` 的 `deduped` 是最后一道网，不该靠它兜）。
    传 `None` ⇒ 保持单次调用的旧行为。
    """
    kept: List[Dict[str, Any]] = []
    shortfall: List[Dict[str, Any]] = []
    downgraded: List[Dict[str, Any]] = []
    model_shortfall: List[Dict[str, Any]] = []
    seen: set = set() if seen is None else seen
    per_card_count: Dict[int, int] = {}
    rounds = 0
    error: Optional[str] = None
    rejected_total = 0
    capped_total = 0
    mismatched = 0
    #: 被**卡槽**拒收的题（C-02）：`{自报卡号: 道数}`，跨轮累加。
    #: 只记代码能独立复核的事实（"本组槽位已满"），不替模型编原因。
    capped_by_card: Dict[int, int] = {}
    prompt_text = cards_text

    shared: Dict[int, int] = shared_counts if shared_counts is not None else {}
    placer: Optional[_CardPlacer] = None
    if card_quota is not None:
        slot_list: List[int] = []
        for card_index in sorted(card_quota):
            slot_list.extend([int(card_index)] * max(0, int(card_quota[card_index] or 0)))
        placer = _CardPlacer(slots=slot_list, per_card=plan.per_card, shared=shared)

    def _rule(index: int, item) -> list:
        """逐条的可判规则（难度供给 / 选项形状 / 考点归属 / 绝对化措辞）"""
        _idx, card = _card_for(batch, getattr(item, "card_index", 1))
        return quiz_rule_issues(item, card_content=str(card.get("content") or ""), index=index)

    for attempt in range(max(0, repair_rounds) + 1):
        rounds = attempt + 1
        try:
            response = await session.ask(prompt_text)
        except Exception as exc:  # noqa: BLE001 - 单组失败由调用方决定批次是否作废
            # K2 §7.4：`str(httpx.ReadTimeout())` 是空串 ⇒ 只剩 `error=` 一行空白。
            # 异常**类型**是这一行唯一能指出方向的信息，必须写进结果与日志。
            error = _describe_exception(exc)
            logger.error(
                "笔记 %s 批次 %d 题型 %s 子批 %d 张卡 生成失败（第 %d 轮）: %s",
                note_id[:8],
                batch_no,
                question_type,
                len(batch),
                rounds,
                error,
            )
            break

        raw_items, sf = _parse_questions_payload(response)
        model_shortfall.extend(sf)
        validation = validate_items(
            raw_items,
            QuizQuestion,
            source=f"generate_questions:{question_type}",
            rules=(_rule,),
        )
        rejected_total += validation.rejected_count
        if validation.flagged:
            # flag 不是丢弃：题目仍然入库（门槛/规则都不该悄悄吞掉一道做出来的题），
            # 但它违反约束这件事必须可见 —— 这是"这一版提示词有没有被执行"的指标。
            logger.warning(
                "笔记 %s 批次 %d 题型 %s 有 %d 条规则告警: %s",
                note_id[:8],
                batch_no,
                question_type,
                validation.flagged_count,
                "; ".join(str(i) for i in validation.flagged[:3]),
            )

        for item in validation.valid:
            data = item.model_dump()
            if str(data.get("question_type") or "") != question_type:
                # 分组调用之后，**题型本身也是配额**：这一组要的是 fill_blank，
                # 模型给 choice 只能算"没做到"。若不在这里挡，配比就会被
                # "题型的名字"而不是"题型的数量"满足 —— 那正是改造前的病。
                mismatched += 1
                continue
            key = _question_key(
                str(data.get("question") or ""),
                str(data.get("answer") or ""),
                str(data.get("question_type") or ""),
            )
            if key in seen:
                # 去重放在落位**之前**：重复题若先占了一个槽，会让同一张卡
                # 少掉一道本该有的题（而重复题的代价只是"多问了一句"）。
                continue
            card_index, card = _card_for(batch, data.get("card_index"))
            data["card_index"] = card_index
            capped, reason = _cap_difficulty(data, card)
            if reason:
                downgraded.append({"card_index": card_index, "reason": reason})
                data = capped
            if placer is not None:
                # A-02：按**题单的卡槽**落位（跨组共享计数 + 本组额度）
                placed = placer.place(card_index)
                if placed is None:
                    # 本组额度 / 每卡上限都满了：超出的题目**直接不收**
                    # （否则"额度"这个词没有意义）。计数而不是静默丢弃。
                    capped_total += 1
                    # C-02：计数必须**进账本**（调用方只写一行 INFO = 对报表静默）
                    capped_by_card[card_index] = capped_by_card.get(card_index, 0) + 1
                    continue
                if placed != card_index:
                    # 改挂必须留痕：行上写 `card_index_declared`，
                    # 否则"这道题为什么挂在这张卡上"事后无从复核。
                    data["card_index_declared"] = card_index
                    data["card_index"] = placed
                    card_index = placed
                    # C-01：封顶必须按**最终落到的卡**重判一次。
                    #
                    # 上面那次 `_cap_difficulty` 用的是模型自报的卡 —— 改挂之后它已经不是
                    # 这道题挂的那张卡了。不重判就会出现"厚卡自报 hard ⇒ 落位到 16 字的薄卡
                    # ⇒ difficulty 仍是 hard"，而账本（`difficulty_ceiling` / `card_id`）
                    # 会按同一张薄卡写成"ceiling=medium"，自相矛盾。
                    recapped, recap_reason = _cap_difficulty(data, batch[placed - 1])
                    if recap_reason:
                        downgraded.append({"card_index": placed, "reason": recap_reason})
                        data = recapped
            elif per_card_count.get(card_index, 0) >= plan.per_card:
                # 旧行为（调用方没给 `card_quota`）：组内每卡上限
                capped_total += 1
                capped_by_card[card_index] = capped_by_card.get(card_index, 0) + 1
                continue
            seen.add(key)
            if placer is None:
                per_card_count[card_index] = per_card_count.get(card_index, 0) + 1
            kept.append(data)

        missing_type = count - len(kept)
        actual_diffs: Dict[str, int] = {}
        for data in kept:
            level = str(data.get("difficulty") or "")
            actual_diffs[level] = actual_diffs.get(level, 0) + 1
        diff_missing = {
            level: want - actual_diffs.get(level, 0)
            for level, want in difficulty_quota.items()
            if want - actual_diffs.get(level, 0) > 0
        }
        if missing_type <= 0 and not diff_missing:
            break
        if attempt >= max(0, repair_rounds):
            break
        if placer is not None and placer.exhausted():
            # ★ 2026-11-24（S2 根治）：**本组再也放不进任何题** ⇒ 不要再问。
            #
            # 此前这里会照旧发一轮"还缺 N 道"的追问，而 `_CardPlacer.place()` 对
            # 任何自报卡号都只能返回 `None`（每张还开着的卡都已到 `per_card`）：
            # 模型被追问一件**它做不到**的事，唯一诚实的回答就是"已达每卡上限"——
            # 于是每一轮都把一条**代码事实**写进 `shortfall`。这就是模型反复复述
            # 卡位约束的产生机制（提示词再怎么收窄也堵不住"被追问一件做不到的事"）。
            # 现在：不再问，改成下面由代码自己记账（`CARD_EXHAUSTED_SHORTAGE_REASON`）。
            break
        prompt_text = _plan_repair_prompt(
            question_type=question_type,
            missing_type=max(0, missing_type),
            diff_missing=diff_missing,
            produced=kept,
            per_card=plan.per_card,
            model_shortfall=model_shortfall,
        )

    # ---- 差额 → shortfall（**禁止硬凑**：宁可少出，也要把原因说清楚）----
    #
    # ## `source` 字段：为什么每条都要标来源
    #
    # "填不满必须有说明"这条承诺有一个会退化成**自己给自己发合格证**的形态：
    # 若"计划 5 实得 3 ⇒ 代码自动补一句差额"，那验收器永远看不到"没有说明"，
    # 于是它测的其实是代码会不会算数（必然通过），而不是"模型有没有拒绝硬凑"。
    #
    # 所以两种证据分开标记（D2 的 `quiz_plan_vs_actual` 可以只看 `source="model"`）：
    # - `source="model"`：**只有模型知道**的事（"这张卡的信息量出不了达标题"）；
    # - `source="code"`：代码能**独立复核**的事实（供给封顶 / 卡位饱和 / 多产出）；
    # - **没有来源 = 没解释**：类型/难度差额若两边都没说，这里**不补**
    #   —— 让它保持"未被覆盖"，验收器才会真的红。
    #
    # ⚠️ 2026-11-23 修正（审计 §14.3）：`source` **不再等于"谁写的"**。真库 258 条
    # `source="model"` 里 242 条在复述代码约束（每卡上限 / 本组范围），按"谁写的"记账
    # 等于把代码自己的账记到模型头上。现在由 `classify_shortfall_entry()` 读原文判归属，
    # 且必须 `corroborated=True` 才敢写 `code`；"谁写的"留在 `origin` 里不丢。
    actual_by_diff: Dict[str, int] = {}
    for data in kept:
        level = str(data.get("difficulty") or "")
        actual_by_diff[level] = actual_by_diff.get(level, 0) + 1
    missing_type = count - len(kept)

    # 复核上下文：卡位是否已饱和、每卡用量（`shared` 是**跨组共享**的批次级计数，
    # 与 `_CardPlacer` 判"超上限"用的是同一个口径）。
    used_by_card: Dict[int, int] = dict(shared) if placer is not None else dict(per_card_count)
    #: `None` = 这条路径没有"本组槽"的概念（旧行为 / 覆盖补齐之外的调用方）
    #:
    #: ⚠️ 2026-11-24（S2）：判据从 `not placer.empty_cards()` 换成 `exhausted()`。
    #: 前者对 hard 那一档是对的（槽都用掉 ⇒ hard 无处可落），但它只是"再也放不进"
    #: 的**特例**；`exhausted()` 把 `per_card >= 2` 时"槽还开着、卡却已满"也覆盖住。
    slots_exhausted: Optional[bool] = None if placer is None else placer.exhausted()
    scope_declared = card_quota is not None

    for entry in model_shortfall:
        shortfall.append(
            classify_shortfall_entry(
                entry,
                question_type=question_type,
                per_card=plan.per_card,
                used_by_card=used_by_card,
                slots_exhausted=slots_exhausted,
                scope_declared=scope_declared,
            )
        )

    if missing_type < 0:
        # 多产出：模型给得比配比多。**不丢题**（那是已经付过钱的结果），但账本
        # 必须写明 —— 否则"计划 3 实得 6"在报表里看起来像计划写错了。
        shortfall.append(
            {
                "source": "code",
                "origin": "code",
                "cause": "surplus",
                "bucket": f"question_types.{question_type}",
                "dim": "question_types",
                "key": question_type,
                "question_type": question_type,
                "surplus": -missing_type,
                "reason": f"模型多产出 {-missing_type} 道（已全部入库）",
            }
        )

    if placer is not None and placer.reassigned:
        # 卡维度的重定位：代码**确实做过**这件事（可复核），所以可以写 `source="code"`。
        # 它不是"模型没解释"的替代品 —— 每一条被改挂的行上都留了
        # `card_index_declared`，事后能逐条复算"题原本自报挂在哪张卡上"。
        shortfall.append(
            {
                "source": "code",
                "origin": "code",
                "cause": "card_scope",
                "corroborated": True,
                "bucket": f"card_slots.{question_type}",
                "dim": "card_slots",
                "key": f"card_slots.{question_type}",
                "question_type": question_type,
                "moved": len(placer.reassigned),
                "reason": (
                    f"模型自报卡位不在本组题单里 {len(placer.reassigned)} 道，"
                    "已按题单重定位（行上留 card_index_declared）"
                ),
            }
        )

    # C-02（2026-11-22 复审）：**被拒收的题必须进账本**，否则 `plan=3 / actual=1` 在库里
    # 无从解释 —— 那正是审计 A-13 的"代码自己造成、报表却读成模型没解释"。
    #
    # 只写代码能独立复核的事实：本组配额几道、每卡上限几道、哪张卡上超了几道。
    # **不**替模型编原因（"它没写够" / "它挂错了卡"都不是代码能证明的）。
    #
    # 为什么不逐题一条：账本每批只多 0–N 条（按卡聚合），而逐题一条会把
    # `metadata` 撑大却没多出任何信息（同一句原因重复 N 遍）。
    for card_no in sorted(capped_by_card):
        rejected_here = capped_by_card[card_no]
        shortfall.append(
            {
                "source": "code",
                "origin": "code",
                "cause": "card_cap",
                "corroborated": True,
                "bucket": f"card_slots.{question_type}",
                "dim": "card_slots",
                "key": f"card_slots.{question_type}",
                "question_type": question_type,
                "card_index": card_no,
                "rejected": rejected_here,
                "reason": (
                    f"卡槽满额拒收 {rejected_here} 道（按交付次数计，与 `capped` 同口径）："
                    f"本组配额 {count} 道、每卡上限 {plan.per_card} 道都已用尽，"
                    f"自报卡 {card_no} 的题找不到空槽（这些题既没入库，也没有替换品）"
                ),
            }
        )

    if mismatched:
        # 题型不符是**代码拒收**（模型回了 `question_type != 本组`），与"没产出"不同：
        # 不记账的话，`question_types` 维度的差额只能被读成"模型没写够"。
        shortfall.append(
            {
                "source": "code",
                "origin": "code",
                "cause": "type_mismatch",
                "corroborated": True,
                "bucket": f"question_types.{question_type}",
                "dim": "question_types",
                "key": question_type,
                "question_type": question_type,
                "rejected": mismatched,
                "reason": (
                    f"题型不符拒收 {mismatched} 道：本组只要 {question_type}，"
                    "模型在这些题的 question_type 上写了别的题型"
                ),
            }
        )

    for level, want in difficulty_quota.items():
        got = actual_by_diff.get(level, 0)
        if got >= want:
            continue
        if level != "hard":
            # 非 hard 的缺口没有"供给"可推：要么模型没做到（它该在 shortfall 里说），
            # 要么代码把它降级了（下面单独记）。
            #
            # ⚠️ 2026-11-24（S2）：**卡位饱和那一类不再走这里** —— 见紧随其后的
            # `CARD_EXHAUSTED_SHORTAGE_REASON` 分支（它是与难度档无关的组级事实）。
            continue
        # hard 的缺口先看能不能归因到**供给**（卡片不够厚 / hops 不到 3）。
        # 这两条都能被代码独立复核（`len(content)` 与 `hops`），不是模型的自述。
        supply_reasons = {entry["reason"] for entry in downgraded}
        reason = ""
        cause = ""
        if plan.hard_cap <= 0:
            reason, cause = HARD_SHORTAGE_REASON, "content_insufficient"
        elif HARD_SHORTAGE_REASON in supply_reasons:
            reason, cause = HARD_SHORTAGE_REASON, "content_insufficient"
        elif HOPS_SHORTAGE_REASON in supply_reasons:
            reason, cause = HOPS_SHORTAGE_REASON, "hops_insufficient"
        elif slots_exhausted:
            # ★ 根治（审计 §14.3 缺陷 1）：**本组卡位已全部用满**是代码已知的事实
            # （`_CardPlacer.exhausted()`：每个还开着的槽所在卡都已到 `per_card`），
            # 此前只在模型自己的措辞里出现过（真库 319/943 条 model 条目在说这句话）。
            # 现在由代码自己记，模型不用复述 —— 提示词也已按此收窄。
            #
            # ⚠️ 判据曾是 `empty_cards()` 为空（= 槽都填上了 = **没有缺口**），
            # 那是相反的一边，所以这一支在真库里几乎从不触发。
            reason = CARD_CAP_SHORTAGE_REASON.format(per_card=plan.per_card, level=level)
            cause = "card_cap"
        if reason:
            shortfall.append(
                {
                    "source": "code",
                    "origin": "code",
                    "cause": cause,
                    "corroborated": True,
                    "bucket": f"difficulty_mix.{level}",
                    "dim": "difficulty_mix",
                    "key": level,
                    "question_type": question_type,
                    "difficulty": level,
                    "missing": want - got,
                    "reason": reason,
                }
            )

    # ---- 卡位饱和导致的**组级**缺口（与难度档无关）----
    #
    # ★ 2026-11-24（S2 根治）：这是 319 条 `model|code_cap` 里占比最大的一种事实。
    # 真库原话（5 条原文样例见汇报 §①）：
    #
    #   「该卡已出1道 medium 题，达到每卡1道上限」
    #   「本组只负责知识点1–9，且每张卡本批最多出1道题；知识点2已出过题，不能再补新题。」
    #
    # 这两句说的都是**代码自己造成的**局面：`per_card=1` + 按题型分组 + 题单只覆盖
    # 一部分卡。代码在整组跑完之后**完全算得出**：
    #   `missing_type = count - len(kept)`（还缺几道）与
    #   `placer.exhausted()`（本组还能不能放题）。
    # 两个同时成立 ⇒ 这 N 道缺口的**约束性理由**是卡位饱和，不是模型没本事。
    # 此前只在 `level == "hard"` 的分支里写过（`CARD_CAP_SHORTAGE_REASON`），
    # 于是 medium/easy 那几道缺口一条账都没有，只剩模型的自述 ⇒ `source="model"`。
    if placer is not None and missing_type > 0 and slots_exhausted:
        shortfall.append(
            {
                "source": "code",
                "origin": "code",
                "cause": "card_cap",
                "corroborated": True,
                "bucket": f"card_slots.{question_type}",
                "dim": "card_slots",
                "key": f"card_slots.{question_type}",
                "question_type": question_type,
                "missing": missing_type,
                "cards_used": len(placer.order),
                "reason": CARD_EXHAUSTED_SHORTAGE_REASON.format(
                    per_card=plan.per_card,
                    cards=len(placer.order),
                    missing=missing_type,
                    question_type=question_type,
                ),
            }
        )

    for level, got in actual_by_diff.items():
        want = difficulty_quota.get(level, 0)
        if got > want:
            shortfall.append(
                {
                    "source": "code",
                    "origin": "code",
                    "cause": "surplus",
                    "corroborated": True,
                    "bucket": f"difficulty_mix.{level}",
                    "dim": "difficulty_mix",
                    "key": level,
                    "question_type": question_type,
                    "difficulty": level,
                    "surplus": got - want,
                    "reason": f"模型多产出 {got - want} 道 {level}（已全部入库）",
                }
            )

    return {
        "items": kept,
        "shortfall": _finalize_shortfall(shortfall),
        "rounds": rounds,
        "error": error,
        "downgraded": downgraded,
        "rejected": rejected_total,
        "mismatched": mismatched,
        "capped": capped_total,
        "reassigned": list(placer.reassigned) if placer is not None else [],
        "empty_cards": placer.empty_cards() if placer is not None else [],
    }


async def _generate_group_in_chunks(
    *,
    llm_service,
    prompt_version: str,
    batch: List[dict],
    plan: QuestionPlan,
    question_type: str,
    count: int,
    group_quota: Dict[str, int],
    group_slots: Dict[int, int],
    shared_counts: Dict[int, int],
    note_id: str,
    batch_no: int,
    max_cards: int,
    target_categories: Optional[list] = None,
    target_difficulty: Optional[str] = None,
    prompt_prefix_fn=None,
    session_per_card: Optional[int] = None,
    repair_rounds: int = MAX_PLAN_REPAIR_ROUNDS,
) -> Dict[str, Any]:
    """一个"批次 × 题型"组，按**子批**（≤`max_cards` 张卡）拆成多次调用并聚合

    ## 它替掉的是什么

    改造前这里是"一个组 = 一次会话 = 一次调用"，30 卡批次的 choice 组一口气把
    **15 张卡的 15 道题**塞进一次请求 —— 而这正是 K2 实测里 900s 超时的那一次请求
    （`_agenttmp/ai-audit/k2-full-rerun/captured_request.json`）。现在同一个组会拆成
    `ceil(15 / N)` 次调用，每次只带 N 张卡。

    ## 聚合口径（**必须无损**，否则账本就比不上改造前）

    | 项 | 口径 |
    |---|---|
    | `items` | 各子批产物的并集，`card_index` 已换回**整批**卡号 |
    | `shortfall` | 各子批条目 + "hard 供给不足"调整条目，`card_index` 同样换回全局 |
    | `shared_counts` | **整批级**，跨子批累加（每卡 ≤ `plan.per_card` 仍是批次性质） |
    | `seen` | **整批级**去重键（子批之间不许出同一道题） |
    | `capped` / `rejected` / `mismatched` / `reassigned` / `empty_cards` | 逐子批求和 / 拼接 |
    | `error` | 第一个失败子批的 `类名: 消息`；**一旦失败就不再发后续子批**（省钱也不空转） |
    | `calls` | 每个子批一条 `{question_type, cards, span, count, difficulty}`，进任务账本 |

    ## 为什么失败就停（而不是"跳过这个子批继续"）

    批次失败的口径没变（`_generate_questions` 第 5 步：有旧题时**整批作废、旧题原样保留**），
    所以继续发后续子批只会让"这一批注定作废"的调用也付钱 —— 而 K2 现场的形态是
    **每次都要等满 600s**。停手把"每篇 10 小时"压回"几分钟内失败并留下原因"。
    """
    calls, adjustments = _plan_chunked_calls(
        question_type=question_type,
        group_quota=group_quota,
        group_slots=group_slots,
        batch=batch,
        max_cards=max_cards,
    )
    if not calls:
        return {
            "items": [],
            "shortfall": _finalize_shortfall(list(adjustments)),
            "rounds": 0,
            "error": None,
            "turns": 0,
            "capped": 0,
            "rejected": 0,
            "mismatched": 0,
            "reassigned": [],
            "downgraded": [],
            "empty_cards": [],
            "calls": [],
            "call_count": 0,
            "errors": [],
        }

    if len(calls) > 1:
        # 运维口径：这一批到底拆成了几次、每次带哪几张卡（写成一行就够 grep）
        logger.info(
            "笔记 %s 批次 %d 题型 %s：%d 道题按每次 ≤%d 张卡拆成 %d 次调用（卡号 %s）",
            note_id[:8],
            batch_no,
            question_type,
            count,
            max_cards,
            len(calls),
            "；".join(call.span for call in calls),
        )

    items: List[Dict[str, Any]] = []
    shortfall: List[Dict[str, Any]] = list(adjustments)
    reassigned: List[Dict[str, int]] = []
    downgraded: List[Dict[str, Any]] = []
    empty_cards: List[int] = []
    call_log: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    turns = 0
    capped = 0
    rejected = 0
    mismatched = 0
    error: Optional[str] = None
    #: **整批级**去重键：子批之间不许出同一道题（见 `_generate_type_group` 的 `seen`）
    seen: set = set()

    for call in calls:
        # 子批内的共享计数：以整批计数为起点，调用结束后**写回整批**。
        # `_CardPlacer` 只认子批内卡号，而"每张卡 ≤ per_card"是整批性质 —— 这个
        # 换算是"拆批之后每卡上限仍然跨子批成立"的唯一保证。
        chunk_shared = {i + 1: int(shared_counts.get(k, 0) or 0) for i, k in enumerate(call.card_indices)}
        prefix = prompt_prefix_fn(call) if prompt_prefix_fn is not None else ""
        cards_text = prefix + _build_cards_text(
            call.batch,
            target_categories=target_categories,
            target_difficulty=target_difficulty,
            per_card=plan.per_card,
            type_slots=call.card_quota,
            question_type=question_type,
        )
        session = llm_service.create_question_session(
            question_types={question_type: call.count},
            difficulty_mix=call.difficulty_quota,
            per_card=plan.per_card if session_per_card is None else session_per_card,
            prompt_version=prompt_version,
        )
        group = await _generate_type_group(
            session=session,
            batch=call.batch,
            cards_text=cards_text,
            question_type=question_type,
            count=call.count,
            difficulty_quota=call.difficulty_quota,
            plan=plan,
            note_id=note_id,
            batch_no=batch_no,
            card_quota=call.card_quota,
            shared_counts=chunk_shared,
            repair_rounds=repair_rounds,
            seen=seen,
        )
        for local, value in chunk_shared.items():
            shared_counts[call.card_indices[local - 1]] = int(value or 0)
        turns += int(getattr(session, "turn_count", 0) or 0)
        call_log.append(
            {
                "question_type": question_type,
                "cards": len(call.card_indices),
                "span": call.span,
                "count": call.count,
                "difficulty": dict(call.difficulty_quota),
                "items": len(group["items"]),
                "rounds": int(group.get("rounds") or 0),
                "error": group.get("error"),
            }
        )
        if group.get("error"):
            error = group["error"]
            errors.append(
                {
                    "question_type": question_type,
                    "cards": len(call.card_indices),
                    "span": call.span,
                    "error": group["error"],
                }
            )
            # 已经失败 ⇒ 后面的子批不再发（这一批注定作废，见 docstring）
            break
        items.extend(_remap_chunk_items(group["items"], call.card_indices))
        shortfall.extend(_remap_chunk_entries(group["shortfall"], call.card_indices))
        reassigned.extend(
            {
                "from": call.card_indices[item["from"] - 1]
                if 1 <= item["from"] <= len(call.card_indices)
                else item["from"],
                "to": call.card_indices[item["to"] - 1] if 1 <= item["to"] <= len(call.card_indices) else item["to"],
            }
            for item in group["reassigned"]
        )
        downgraded.extend(_remap_chunk_entries(group["downgraded"], call.card_indices))
        empty_cards.extend(
            call.card_indices[k - 1] if 1 <= k <= len(call.card_indices) else k for k in group["empty_cards"]
        )
        capped += int(group["capped"] or 0)
        rejected += int(group["rejected"] or 0)
        mismatched += int(group["mismatched"] or 0)

    return {
        "items": items,
        "shortfall": _finalize_shortfall(shortfall),
        "rounds": sum(int(item.get("rounds") or 0) for item in call_log),
        "error": error,
        "errors": errors,
        "turns": turns,
        "capped": capped,
        "rejected": rejected,
        "mismatched": mismatched,
        "reassigned": reassigned,
        "downgraded": downgraded,
        "empty_cards": empty_cards,
        "calls": call_log,
        "call_count": len(call_log),
    }


def _format_slot_scope(type_slots: Dict[int, int]) -> str:
    """把卡槽表压成一句"哪些知识点、各几道"（连续同额度的压成区间）

    `{1:1, 2:1, 3:1, 4:1, 5:1}` ⇒ `"知识点 1–5（各 1 道）"`
    `{1:1, 2:2, 4:1}`          ⇒ `"知识点 1（各 1 道）、知识点 2（各 2 道）、知识点 4（各 1 道）"`

    压区间的唯一理由是 token（逐张列 15 条要 ~180 字，压完 14 字），
    语义不变：这是一句给人（模型）看的声明，执行在 `_CardPlacer`。
    """
    items = sorted((int(k), int(v or 0)) for k, v in (type_slots or {}).items() if int(v or 0) > 0)
    if not items:
        return "（空）"
    runs: List[Tuple[int, int, int]] = []
    start = prev = items[0][0]
    count = items[0][1]
    for card_no, slot in items[1:]:
        if card_no == prev + 1 and slot == count:
            prev = card_no
            continue
        runs.append((start, prev, count))
        start = prev = card_no
        count = slot
    runs.append((start, prev, count))
    parts = []
    for first, last, slot in runs:
        span = f"知识点 {first}" if first == last else f"知识点 {first}–{last}"
        parts.append(f"{span}（各 {slot} 道）")
    return "、".join(parts)


def _build_cards_text(
    batch: List[dict],
    *,
    target_categories: Optional[list] = None,
    target_difficulty: Optional[str] = None,
    per_card: Optional[int] = None,
    type_slots: Optional[Dict[int, int]] = None,
    question_type: Optional[str] = None,
) -> str:
    """拼本批的 user 文本：**旧形状逐字节不变** + 卡维度的题单标注（A-02）

    ## 两个"不许动"

    1. `tests/prompteval/promptsources.py` 的 `PRODUCTION_SCAFFOLDS` 盯着
       `--- 知识点 {i + 1} ---` / `标题：` / `内容：` 三个锚点，改形状会让
       eval harness 当场红 —— 所以这三行一个字节都没动；
    2. 无配额的旧路径（`per_card=None` 且 `type_slots=None`）必须与改造前
       **逐字节相同**（A3′ 的对照组），所以配额段与卡位段的每一句都在
       显式开关后面。

    ## 卡位标注为什么写进 user 文本（而不是提示词里）

    `prompts.py` 不在本批的改动范围（改了就要停下来记 FINDINGS），而"本组负责
    哪几张卡"是**每批每题型都不一样**的事实 —— 它本来就属于 per-call 的 user
    文本（`target_categories` 的每卡提示也在这里）。所以：

    - 一行组级声明：本组只负责哪些知识点、各几道（连续同额度的压成区间）；
    - 一行卡级标注：`[本组题数：N]`，**只标本组负责的卡** —— 没标的那几张归
      别的题型组，声明行里写死"不要为它们出题"。

    ## 为什么要把区间压起来（token 是实付的）

    逐张列 15 个"知识点 k（1 道）"要 ~180 字，压成"知识点 1–15（各 1 道）"要 ~14 字。
    30 卡批次实测：不压时三个题型组的 user 文本共 +1351 字（+20.7%），
    压过之后 +约 570 字（+8.7%）。这笔钱买的是"模型知道该给哪张卡出题"，
    而它不改变任何执行语义（执行在 `_CardPlacer`）。

    ⚠️ 这是**提示**，不是执行：执行在 `_CardPlacer`（代码落位 + 超发拒收）。
    提示只是让模型少走冤路 —— 它不照做，题也不会丢，也不会让某张卡超出上限。
    """
    text = ""
    if per_card is not None:
        # 配额路径：把本批的**数量事实**写在最前面
        text += f"[本批共 {len(batch)} 个知识点；题型与道数见系统提示词的配比段；每个知识点最多 {per_card} 道题]\n"
    if type_slots is not None:
        scope = f"本组（{question_type}）" if question_type else "本组"
        text += (
            f"[题单卡位] {scope}只负责 {_format_slot_scope(type_slots)}；"
            "没有「本组题数」标注的知识点归其它题型组，**不要为它们出题**。\n"
        )
        # ★ 2026-11-23（审计 §14.3）：把"哪些话不必说"也写明。
        #
        # 真库回量：`shortfall` 里 258 条模型自述有 242 条（93.8%）是在复述**代码
        # 已经知道**的事实（"已达每卡上限 / 本组只负责知识点 1–7 / 每卡最多 1 道"），
        # 而真正只有模型能判断的"这张卡的信息量撑不住这个难度"只占 4 条。原因就是
        # 上面那两行——把范围与上限讲给模型听，它当然会照着复述一遍。
        #
        # ★ 2026-11-24（S2）：**逐类点名**。上一版只有一句"不要报告卡位、每卡上限、
        # 哪些知识点归本组"，而真库 943 条里仍有 381 条（40.4%）在复述代码约束、
        # 其中 319 条账面还是 `model`。按 319 条原文归纳，模型实际报的是**四类**
        # 代码事实（不止那三类），所以逐条列出、并说明"谁在记"：
        #
        # | 模型爱报的 | 归谁 | 代码在哪记 |
        # |---|---|---|
        # | 该卡已出 N 道 / 达到每卡上限 | 代码 | `_CardPlacer.place()` + `CARD_CAP_SHORTAGE_REASON` |
        # | 本组卡位/名额用尽、无剩余可出题卡 | 代码 | `_CardPlacer.exhausted()` + `CARD_EXHAUSTED_SHORTAGE_REASON` |
        # | 本组只负责知识点 a–b、其余归其它题型组 | 代码 | `_allocate_card_slots` / 本段上一行的题单声明 |
        # | 还差 hard×N / 配额满没满 | 代码 | 逐档差额（`_generate_type_group`）+ `_shortfall_summary` |
        text += (
            "[填不满时] **不要**报告下面这四类 —— 它们由系统记账，你说了只会与账本重复：\n"
            "  ① 某张卡已出几道、是否达到每卡上限；\n"
            "  ② 本组卡位/名额是否用尽、还有没有可出题的卡；\n"
            "  ③ 本组负责哪几个知识点、哪些卡归其它题型组；\n"
            "  ④ 还差几道 hard/medium、配额满没满。\n"
            "**只写只有你知道的原因**：这张卡的信息量不足以支撑所要求的难度、"
            "卡片信息与已出题重叠到无法换角度、或题型与难度在这张卡上无法同时成立。\n"
            '确实没有这样的原因就写空数组（`"shortfall": []`）—— 那比复述一遍代码事实有用。\n'
        )
    for i, card in enumerate(batch):
        text += f"\n--- 知识点 {i + 1} ---\n"
        text += f"标题：{card['title']}\n"
        text += f"类型：{card['card_type']}\n"
        if target_categories:
            # 定向出题模式：追加类别与题数/难度提示
            text += f"类别：{card['card_category']}\n"
        text += f"内容：{card['content'][:500]}\n"
        if type_slots is not None:
            # 每卡最多印**一个**数字：本组在这张卡上的额度（不归本组就不印）。
            # 与 `_questions_for_card` 的"整卡额度"并列印两遍会让模型看到两个
            # 互相矛盾的数字（一个是整卡、一个是本组）。
            slot = int(type_slots.get(i + 1, 0) or 0)
            if slot > 0:
                text += f"[本组题数：{slot}]\n"
        elif target_categories:
            reqs = _questions_for_card(card, target_categories, target_difficulty)
            total_q = sum(r["count"] for r in reqs)
            diff_hint = ",".join(r["difficulty"] for r in reqs if r["difficulty"]) or "自动"
            if per_card is not None:
                # 配额路径**只给题数**，不给难度倾向：难度由系统提示词的
                # 难度映射表 + 配额段决定，这里再写一句"倾向 medium/hard"
                # 会与配额打架（v4 明确要求"难度必须由特征推出，不许直接点名"）。
                text += f"[本知识点需生成 {total_q} 道题]\n"
            else:
                text += f"[本知识点需生成 {total_q} 道题，难度倾向：{diff_hint}]\n"
    return text


def _uncovered_cards(plan: QuestionPlan, shared_counts: Dict[int, int], card_count: int) -> List[int]:
    """题单要求有题、但最终一道题都没有的卡号（升序）

    "至少 1 道"是覆盖保证（审计甲 A-02 第 1 条）：`per_card >= 1` 时每张卡都该有题，
    所以判据是"共享计数 == 0"，与它是哪个题型组的槽无关。
    """
    if plan.per_card < 1:
        return []
    return [k for k in range(1, card_count + 1) if shared_counts.get(k, 0) < 1]


def _coverage_question_type(
    plan: QuestionPlan,
    produced: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """覆盖补齐用哪个题型：**缺口最大**的那个（并列取配比里声明靠前的）

    为什么不是"随便挑一个"或"一次问三种"：
    - 一次问多种题型会让 v4 的样例重新变成"第一个题型的样例"（A3′ 的老病），
      而补齐只有 1 轮，付不起这个错配；
    - 挑缺口最大的那个题型，补齐的题**同时**在补题型配额 —— 一份钱办两件事；
    - 确定性（同输入同输出），否则"计划 vs 实际"的账本不可复算。
    """
    if not plan.types:
        return "choice"
    actual: Dict[str, int] = {}
    for data in produced or []:
        key = str(data.get("question_type") or "")
        actual[key] = actual.get(key, 0) + 1
    declared = list(plan.types)
    gaps = {qtype: int(want or 0) - actual.get(qtype, 0) for qtype, want in plan.types.items()}
    positive = {qtype: gap for qtype, gap in gaps.items() if gap > 0}
    pool = positive or {qtype: int(want or 0) for qtype, want in plan.types.items()}
    return max(pool.items(), key=lambda kv: (kv[1], -declared.index(kv[0])))[0]


async def _fill_uncovered_cards(
    *,
    llm_service,
    prompt_version: str,
    batch: List[dict],
    plan: QuestionPlan,
    shared_counts: Dict[int, int],
    question_type: str,
    target_categories: Optional[list] = None,
    target_difficulty: Optional[str] = None,
    note_id: str,
    batch_no: int,
    max_cards: int,
) -> Dict[str, Any]:
    """**覆盖补齐**：只补"题单里有槽、最后一题没拿到"的卡，1 轮上限（A-02 第 2 条）

    ## 为什么需要这一轮（而不是"落位已经保证覆盖了"）

    槽位落位只能保证"题不超发"，不能保证"槽都填上" —— 模型少给几道（JSON 截断、
    只答前几张卡）时，某些卡就是空的。审计甲 A-02 的原话是"有 30 张卡就该有 30 道题"：
    所以再来**一次**调用，只点名缺的那几张卡，各 1 道。

    ## 代价（可量化）

    - **不触发时零成本**：`missing` 为空 ⇒ 直接返回，不建会话、不发请求；
    - 触发时 **+ceil(缺卡数/N) 次调用/批次**（N = `max_cards`；缺 1 张卡时仍是 **1 次**），
      且 `repair_rounds=0` —— 不进入"初次 + 2 轮重问"的循环，最多再付一次输入；
    - 补齐仍然失败的卡**不静默留空**：批次账本里会有 `source="code"` +
      `reason=CARD_UNCOVERED_REASON` 的条目（见 `_generate_questions` 第 4 步）。

    ## 2026-11-23：补齐也受**每次调用卡数**约束

    这一轮同样会一次带 30 张卡（最坏情况"整批都没出题"），所以它必须和正装调用走
    同一个闸门；否则"正装拆了、补齐没拆"会让超时从一个入口搬到另一个入口。
    """
    missing = _uncovered_cards(plan, shared_counts, len(batch))
    if not missing:
        return {
            "items": [],
            "shortfall": [],
            "rounds": 0,
            "error": None,
            "errors": [],
            "cards": [],
            "turns": 0,
            "capped": 0,
            "reassigned": [],
            "calls": [],
            "call_count": 0,
        }

    slots = {k: 1 for k in missing}

    def _prefix(call: "CardChunkCall") -> str:
        """补齐的那句点名 —— 用**子批内**卡号（与卡片块的编号一致）

        ⚠️ 子批文本里的知识点序号是**子批内**的（`_build_cards_text` 从 1 数起），
        所以这句话也必须用子批内的号；否则模型看到"知识点 17"，而文本里只有 1–3，
        它只能瞎猜（旧行为恰好是"整批 == 一个子批"，两套编号重合，所以以前没暴露）。
        """
        local = ", ".join(f"知识点 {i + 1}" for i in range(len(call.card_indices)))
        return (
            f"【覆盖补齐】以下知识点还没有题：{local}。"
            f"请为它们各出 1 道 {question_type} 题（card_index 用它们的编号，不要动别的知识点）。\n"
        )

    group = await _generate_group_in_chunks(
        llm_service=llm_service,
        prompt_version=prompt_version,
        batch=batch,
        plan=plan,
        question_type=question_type,
        count=len(missing),
        # 补齐不要求任何难度档（`difficulty_quota={}`）⇒ 也不可能请求 hard
        group_quota={},
        group_slots=slots,
        shared_counts=shared_counts,
        note_id=note_id,
        batch_no=batch_no,
        max_cards=max_cards,
        target_categories=target_categories,
        target_difficulty=target_difficulty,
        prompt_prefix_fn=_prefix,
        session_per_card=1,
        # 1 轮上限：覆盖补齐是"补最后一格"，不是"再跑一次配额循环"
        repair_rounds=0,
    )
    group["cards"] = missing
    return group


async def _generate_questions(
    note_id: str,
    target_categories: Optional[list] = None,
    target_difficulty: Optional[str] = None,
    question_prompt_version: Optional[str] = None,
    task_id: Optional[str] = None,
    user_id: Optional[str] = None,
):
    """
    执行题目生成的核心逻辑

    ## 两条路径（由**提示词版本**决定，见 `PLAN_CAPABLE_QUESTION_VERSIONS`）

    | 路径 | 何时 | 行为 |
    |---|---|---|
    | **旧路径** | 版本 `"1"`（当前默认）；或 v2/v3 且没给 `target_categories` | 一个会话、逐批追问一次 —— **与改造前逐字节相同**（这是"改造不动存量"的保证，也是 A3′ 的对照组） |
    | **配额路径** | v4（`"6"`）；或 v2/v3 + 显式 `target_categories` | 逐批算**题单**（`{题型:道数}` × `{难度:道数}` × 每卡上限）→ 按题型**分组调用** → 差额**带已出题干重问**（≤`MAX_PLAN_REPAIR_ROUNDS` 轮）→ 仍填不满写 `shortfall`（禁止硬凑）→ 落库时把 `plan`/`actual`/`shortfall` 写进 `metadata` |

    两条路径的**收尾**是同一套（B1 影子机制）：新题一律 `is_shadow=True`，
    全部批次成功后由 `promote_shadow_quizzes` 单事务转正；失败只删影子。

    完整流程：
    1. 从数据库获取笔记关联的所有知识卡片
    2. 清理上次运行残留的影子题
    3. 决定题单与路径（会话级：题型/难度/每卡上限都写在 system prompt 里）
    4. 分批（每批 30 张卡）生成题目 → 校验 → 落库（影子）
    5. 转正 / 清理（唯一的"旧题存亡"决策点）

    ## 配额路径的"卡维度"（审计甲 A-02，2026-11-22）

    `plan` 现在有**第四维** `card_slots`（第 k 张卡该拿到哪几道题），执行三件事：

    | # | 做什么 | 在哪 |
    |---|---|---|
    | 1 | 每个题型组只落自己那几张卡的槽（跨组共享计数） | `_CardPlacer` + `shared_counts` |
    | 2 | 所有组跑完后，只补"空卡"，1 轮上限 | `_fill_uncovered_cards` |
    | 3 | 还是空的卡写 `source="code"` + `CARD_UNCOVERED_REASON` | 本函数第 4 步 |

    为什么不是"每卡一次请求"（最不会错配的形态）：真库单笔记最高 **356 张卡**，
    逐卡调用 = 356 次/篇，成本不可接受。**2026-11-23 起**的形态是
    `Σ_题型 ceil(该题型槽数 / llm_quiz_max_cards_per_call)` 次/批（默认 N=3：30 卡批
    拆成 **11 次**，15 卡批 **7 次**；改造前是 3 次 —— 那一次就是 900s 超时的那一次，
    见 `_plan_chunked_calls` 的说明），只在"模型少给题导致有空卡"时多付
    **ceil(缺卡数/N)** 次（`repair_rounds=0`，不跑重问循环）。

    ## `plan` / `actual` 是**整批**口径（拆批不改它们）

    `plan` = 整批的 `{题型:道数} × {难度:道数}`；`actual` = **整批**实得（各子批并起来数）。
    子调用次数与每次带哪几张卡写在 `plan_meta`（`cards_per_call` / `sub_calls` /
    `sub_calls_by_type`），任务账本里还有逐次明细（`batches[].calls`）。
    这样"计划 30 道 / 实得 30 道"仍然是一次可读的对比，而"为什么花了 11 次请求"也查得到。

    Args:
        note_id: 笔记 ID
        target_categories: 目标卡片类别列表，如 ["blind_spot"]、["extension"]；默认 None
        target_difficulty: 目标难度倾向；默认 None。**A3′ 起它能真正决定会话级
            难度配比**（此前只写进卡片文本、没人保证生效）
        question_prompt_version: 显式指定提示词版本；`None` ⇒ 用
            `DEFAULT_QUESTION_PROMPT_VERSION`。**配额路径只在 v2+ 上开启**
            （v1 的样例写死 choice/easy，配比对它无效）。
        task_id: Celery 任务 ID。给了它才会把**任务级账本**写进
            `task_runs.metadata`（`TASK_LEDGER_KEY`）；`None` = 直接调用（脚本/用例）
            ⇒ 逐行账本照旧，跳过任务级那一份。
        user_id: 这次出题属于**谁**（2026-11-25，成本审计 P0-A）。

            ## 为什么这个参数曾经缺失，以及缺失的代价

            出题是整条链路里**最贵**的一段：真库 `llm_calls` 中 `generate_questions`
            场景 **1696/1696 行 `user_id` 为 NULL**，占已知花费的 **75.4%**。
            于是 `summarize_usage(user_id=…)` 只算得出该用户 24.6% 的钱，
            而 `check_quota` 仍然报 `cost_enforceable=True` —— 闸看着生效，
            实际只保护四分之一的支出（审计 P0-A）。

            ## `None` 时**从笔记反查**，而不是放弃归属

            所有既有的派发点（`api/cards.py`、`api/knowledge.py`、理解完成后自动触发）
            都不知道 `user_id`，改它们既超出本次范围、也会引入"某处忘了传"的新缺口。
            而**笔记有主**（`notes.user_id` 非空），出题的花费天然属于笔记所有者 ——
            所以这里在既有的"查笔记是否属于回收站"那一次查询里顺手取主。
            显式传入优先（脚本/对照实验要能把成本记到别处）。
    """
    from ..models.knowledge_card import KnowledgeCard
    from ..models.quiz_item import QuizItem, QuestionType, DifficultyLevel
    from ..services.llm_service import LLMService
    from ..services.shadow_promotion import (
        cleanup_shadow_quizzes,
        promote_shadow_quizzes,
        quiz_content_hash,
    )

    # 检查笔记是否已被删除/移入回收站（2026-11 审计 01-B2，判据改看 trashed_at）
    session_factory = _get_understand_session()
    async with session_factory() as session:
        note = await session.get(Note, note_id)
        if not note or note.trashed_at is not None:
            logger.info(f"笔记 {note_id} 已在回收站或已删除，跳过题目生成任务")
            return
        # 归属：显式传入优先；否则取笔记所有者（`notes.user_id` 非空）。
        # 就在这一次查询里取 —— 多一次 `session.get` 只是为了一个已有的字段，
        # 而"忘了取"的代价是这一整篇笔记的花费从此不可归因（审计 P0-A）。
        owner_id = user_id or note.user_id

    llm_service = LLMService()

    # 1. 获取知识卡片（立即提取属性值，避免 commit 后延迟加载问题）
    async with session_factory() as session:
        result = await session.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == note_id))
        cards = result.scalars().all()

        if not cards:
            logger.info(f"笔记 {note_id} 没有知识卡片，跳过题目生成")
            return

        # 立即提取所有属性值到字典列表，避免 commit 后延迟加载
        cards_data = [
            {
                "id": card.id,
                "user_id": card.user_id,
                "title": card.title,
                "content": card.content,
                "card_type": card.card_type.value,
                "card_category": card.card_category.value,
            }
            for card in cards
        ]

    # 2. 旧题**不再预删**（B1 影子机制，2026-11 AI 审计 P1-6 / §6.3）
    #
    # 改造前（至 2026-11-21）这里是：
    #     old_quiz_ids = select(QuizItem.id).where(note_id==…)
    #     delete(ReviewLog).where(quiz_id in old_quiz_ids)   # ← 复习历史
    #     delete(QuizItem).where(note_id==…)
    #     commit()
    # 真库实测代价（`mode=ro` 只读核对）：**243 条 review_logs 一次性丢光**，
    # 且有 1081 行 `ReviewState(item_type='quiz')` 会在新题 `next_review_at=NULL`
    # 之后变成孤儿 —— 调度进度归零。卡片侧早有影子保护（`shadow_promotion`），
    # 题目侧独缺这一层。
    #
    # 改造后：新题带 `is_shadow=True` 生成（对用户不可见、不进复习队列），
    # 全部批次成功后由 `promote_shadow_quizzes` **单事务**决定"哪些旧题保留
    # （同内容，复习记录跟着走）/ 哪些 stale 题删除（连同其 ReviewState）"。
    # 失败只删影子，旧题与旧复习记录一条不少。
    async with session_factory() as session:
        old_quiz_count = (
            await session.execute(
                select(func.count())
                .select_from(QuizItem)
                .where(
                    QuizItem.note_id == note_id,
                    QuizItem.is_shadow.is_(False),
                )
            )
        ).scalar() or 0
        # 上一次运行残留的影子题（worker 被杀 / 重试耗尽 / 进程崩溃时
        # `cleanup_shadow_quizzes` 没跑到）必须**先清掉**：
        # 否则本次转正会把上一版的影子题一起转正（内容可能是旧的，且会造成重复题）。
        # 「影子只属于当前这一次运行」这条不变量必须由入口保证。
        #
        # ⚠️ 残留前提是"同一笔记上一次没跑完"。若同一笔记被**并发**触发两次
        # （`begin_task_run` 只做取消检查、不做互斥），这里会删掉另一路正在生成的
        # 影子题 —— 那个场景在改造前就是"两边都先删光旧题"的更差形态，未处理（待证/遗留）。
        leftover_shadow = await cleanup_shadow_quizzes(session, note_id)
        if leftover_shadow:
            logger.warning("笔记 %s 发现上次残留的影子题 %d 道，已清理", note_id, leftover_shadow)

    # 3. 题单（plan）与会话
    #
    # ⚠️ A3′（2026-10-22）：会话的**系统提示词**里写着题型与难度配比，
    # 而它是**会话级**的（`ConversationSession` 只在创建时设一次）。
    # 所以配比必须在这里决定，而不是逐批拼进卡片文本 ——
    # 改造前正是后者：`target_categories` 只往卡片文本里追加
    # `[本知识点需生成 N 道题，难度倾向：…]`，而系统提示词仍写着
    # "生成选择题" + 样例写死 `easy`，局部提示压不过全局指令，
    # 于是实测 3358 道题**全是 choice**。
    #
    # 没传 `target_categories` 时 `question_types` / `difficulty_mix` 都是 None，
    # 会话退回默认版本（`DEFAULT_QUESTION_PROMPT_VERSION = "1"`）⇒ **行为逐字节不变**。
    question_types, difficulty_mix = _question_plan_for(target_categories, target_difficulty)
    #: **实际用**的那一版（写进 `QuizItem.prompt_version` 的也是它）。
    #: 写成 `question_prompt_version or DEFAULT` 而不是再来一次
    #: `prompt_version("question_session")`：后者的语义是"当前默认版"，
    #: 不是"这一次用的版" —— A3′ 的对比实验就差这一个字。
    effective_question_prompt_version = question_prompt_version or DEFAULT_QUESTION_PROMPT_VERSION

    # B2（2026-11-22）：配额机制只在"提示词支持题型配比"的版本上开启。
    #
    # | 版本 | 配额机制 | 为什么 |
    # |---|---|---|
    # | `"1"` | **关** | 样例写死 `"question_type": "choice"` / `"difficulty": "easy"`，配比对它无效；跑配额只会得到 100% shortfall（A3′ 里 v1 的 300 道题 100% 是 choice，这就是实证） |
    # | `"4"` / `"5"` | 仅当调用方给了 `target_categories` | 它们是 A3′ 的对照组，必须保持"不传配比 ⇒ 不写配比段"的可复现性 |
    # | `"6"` | **总是开** | v4 的样例不再有任何真实枚举值，配额就是默认行为（B3 切默认后，新导入的笔记自动享受配额） |
    plan_capable = effective_question_prompt_version in PLAN_CAPABLE_QUESTION_VERSIONS
    if plan_capable and not question_types and effective_question_prompt_version in QUOTA_BY_DEFAULT_VERSIONS:
        question_types = dict(DEFAULT_QUESTION_TYPE_MIX)
        difficulty_mix = difficulty_mix or dict(DEFAULT_DIFFICULTY_MIX)
    quota_mode = bool(plan_capable and question_types)

    #: 旧路径（无配额）用的单一会话。配额路径按"批次 × 题型"各建一个。
    question_session = None
    if not quota_mode:
        question_session = llm_service.create_question_session(
            question_types=question_types,
            difficulty_mix=difficulty_mix,
            prompt_version=effective_question_prompt_version,
        )
    logger.info(
        "出题会话: note=%s prompt_version=%s 配额机制=%s 题型=%s 难度=%s",
        note_id,
        effective_question_prompt_version,
        "开" if quota_mode else "关",
        question_types or "继承默认",
        difficulty_mix or "继承默认",
    )

    # 4. 分批生成题目
    total_questions = 0
    #: **一批**的卡片数（批次语义的单位：题单、卡槽、逐档配额都按它算）
    batch_size = QUIZ_BATCH_SIZE
    #: **一次 LLM 调用**最多带几张卡（子批；见 `_plan_chunked_calls`）
    #:
    #: 两者是不同的东西：`batch_size=30` 是"这一批要覆盖 30 张卡"（计划口径），
    #: `max_cards=3` 是"这一批要拆成多少次调用"（执行口径）。
    #: `max_cards >= batch_size` ⇒ 退回改造前的"一批一次调用"。
    max_cards = _quiz_max_cards_per_call()
    batch_total = (len(cards_data) + batch_size - 1) // batch_size
    #: 失败批次（异常或"整批 0 道有效题"）——转正前要看它，见下方第 5 步
    failed_batches: list[int] = []
    #: **每一次子调用**失败的原因（`{batch, question_type, cards, span, error}`）
    #:
    #: 为什么要单独收集：失败批次不写任何 `quiz_items` 行，行级账本里没有落点；
    #: 而 `task_runs.metadata` 只对"接了任务追踪"的调用方存在。日志与任务账本
    #: （`_build_task_ledger(call_errors=…)`）是仅剩的两个出口，都不能是空串
    #: （K2 §7.4：`error=` 为空时，只能靠探针才知道那是 ReadTimeout）。
    call_errors: List[Dict[str, Any]] = []
    turn_total = 0
    #: 各批次的 plan / actual / shortfall 汇总（写日志 + 验收指标）
    plan_summary: List[Dict[str, Any]] = []

    # F-W2-2（2026-11-22）：在**整个出题过程**外面声明"这一次用的是哪一版提示词"。
    #
    # 为什么需要它：`llm_calls.prompt_version` 由网关按 `scene` 反查
    # （`prompt_version_for_scene("generate_questions")` ⇒ 恒为登记默认版 "1"），
    # 而 `ConversationSession` 只透传 `scene`、拿不到版本号 —— 于是 A3′ 用
    # `"4"/"5"/"6"` 跑出来的每一次调用，账本上都写着 "1"，成本与质量都无法按版本归因。
    # `llm_context(prompt_version=...)` 的优先级高于 scene 推导值，正好补这个洞。
    #
    # 2026-11-25（成本审计 P0-A）：这个 `llm_context` 同时承担**归属**声明。
    # 出题是链路上最贵的一段（真库 `generate_questions` 1696/1696 行 user_id 为 NULL，
    # 占已知花费 75.4%），而它此前**只**声明了 `prompt_version` —— 于是那段钱
    # 在闸里、在 `/usage` 里都看不见。`user_id` / `note_id` / `task` 三件必须在这里
    # 一起声明：**所有** `generate_questions` 场景的调用都发生在下面这个循环里
    # （含 `_fill_uncovered_cards` 的补齐调用），循环外面没有任何一次 LLM 调用。
    from ..services.llm_accounting_service import llm_context

    with llm_context(
        user_id=owner_id,
        note_id=note_id,
        task="generate_questions",
        prompt_version=effective_question_prompt_version,
    ):
        for batch_start in range(0, len(cards_data), batch_size):
            batch_no = batch_start // batch_size + 1
            batch = cards_data[batch_start : batch_start + batch_size]
            plan = build_question_plan(
                batch,
                question_types or {},
                difficulty_mix or {},
                _per_card_limit(batch, target_categories, target_difficulty),
            )
            try:
                # 构建本批知识点文本。
                #
                # ⚠️ 三条形状约束（见 `_build_cards_text` 的说明）：
                # 1. 无配额的旧路径必须与改造前**逐字节相同**（A3′ 的对照组，
                #    也是 `tests/prompteval/promptsources.py` 的锚点所在）；
                # 2. 配额路径的批次头一句不能改（它回答"本批多少张卡"）；
                # 3. 卡位标注（A-02）**只**加在配额路径，而且每个题型组各一份
                #    —— 同一份文本发给三个组，等于让模型自己猜哪张卡归谁，
                #    那正是"每卡上限失效"的现场。
                if not quota_mode:
                    # ---- 旧路径：一个会话、一次追问（行为与改造前一致）----
                    cards_text = _build_cards_text(
                        batch,
                        target_categories=target_categories,
                        target_difficulty=target_difficulty,
                    )
                    response = await question_session.ask(cards_text)
                    questions = _parse_questions_response(response)
                    validation = validate_items(questions, QuizQuestion, source="generate_questions")
                    if validation.issues:
                        logger.warning(
                            "笔记 %s 批次 %d 题目校验: %s",
                            note_id,
                            batch_no,
                            validation.summary(),
                        )
                    payload = [item.model_dump() for item in validation.valid]
                    for data in payload:
                        card_index, card = _card_for(batch, data.get("card_index"))
                        data["card_index"] = card_index
                        if not data.get("difficulty"):
                            if target_categories:
                                reqs = _questions_for_card(card, target_categories, target_difficulty)
                                data["difficulty"] = (
                                    reqs[0]["difficulty"] if reqs and reqs[0]["difficulty"] else "medium"
                                )
                            else:
                                data["difficulty"] = "medium"
                    batch_shortfall: List[Dict[str, Any]] = []
                    turn_total += getattr(question_session, "turn_count", 0)
                    batch_calls: List[Dict[str, Any]] = []
                else:
                    # ---- 配额路径：按题型分组 + 差额重问 + 覆盖补齐 ----
                    payload = []
                    batch_shortfall = []
                    group_failed = False
                    #: **批次级**每卡计数（A-02）：三个题型组共享这一个 dict。
                    #: 改造前它是 `_generate_type_group` 的局部变量 ⇒ 每组各从 0 数
                    #: ⇒ 每卡上限只在组内成立（30 卡批次实测 15 张卡 0 道题）。
                    shared_counts: Dict[int, int] = {}
                    #: 各题型组**实际收到的**难度配额合计（`{难度: 道数}`）
                    #:
                    #: 为什么仍然单独收集：改造前 `difficulty_quota_for()` 给每个题型组
                    #: **各算一次**分配，组内道数不足 1 道就取整为 0 —— 于是一批
                    #: "生效配额 hard=1" 可能三个组都没收到 hard（真库 `5dd2c8ce` 批次 4：
                    #: `eff_hard=1 → act=0`）。现在配额由 `difficulty_quota_by_group()`
                    #: **整批一次**分好（逐档合计 == 生效配额），这个合计就成了那条
                    #: 不变量的**运行时复核点**：它一旦与 `effective_difficulties` 不等，
                    #: 下面的 `group_rounding` 块会把差额记进账本（防回归，不是常态）。
                    allocated_diffs: Dict[str, int] = {}
                    #: 整批一次算好的各组配额（同一份矩阵，三组共用 ⇒ 不存在"每组各取整一次"）
                    group_quotas = plan.difficulty_quota_by_group()
                    #: 本批**每一次子调用**的摘要（进 `plan_meta` 与任务账本）
                    batch_calls: List[Dict[str, Any]] = []
                    _warn_if_hard_without_supply(plan, group_quotas, note_id, batch_no)
                    for qtype, count in plan.types.items():
                        group_quota = group_quotas.get(qtype, {})
                        group_slots = plan.slots_for(qtype)
                        for level, n in group_quota.items():
                            allocated_diffs[level] = allocated_diffs.get(level, 0) + int(n or 0)
                        # 2026-11-23：**一个组**不再等于**一次调用** —— 按 ≤ max_cards 张卡
                        # 拆成多次子调用（见 `_plan_chunked_calls`），结果在这里聚合回整批。
                        group = await _generate_group_in_chunks(
                            llm_service=llm_service,
                            prompt_version=effective_question_prompt_version,
                            batch=batch,
                            plan=plan,
                            question_type=qtype,
                            count=count,
                            group_quota=group_quota,
                            group_slots=group_slots,
                            shared_counts=shared_counts,
                            note_id=note_id,
                            batch_no=batch_no,
                            max_cards=max_cards,
                            target_categories=target_categories,
                            target_difficulty=target_difficulty,
                        )
                        turn_total += int(group.get("turns") or 0)
                        payload.extend(group["items"])
                        batch_shortfall.extend(group["shortfall"])
                        batch_calls.extend(group["calls"])
                        if group["capped"] or group["reassigned"]:
                            logger.info(
                                "笔记 %s 批次 %d 题型 %s 卡维度：拒收 %d 道（超每卡上限/本组额度）、重定位 %d 道（%d 次子调用）",
                                note_id[:8],
                                batch_no,
                                qtype,
                                group["capped"],
                                len(group["reassigned"]),
                                group["call_count"],
                            )
                        if group["error"]:
                            group_failed = True
                            call_errors.extend({"batch": batch_no, **err} for err in group["errors"])
                    if group_failed:
                        # 任一题型组的调用失败 ⇒ 这一批算失败（B1 的口径：宁可这次
                        # 不出题，也不动用户的复习历史；见第 5 步的三分支表）。
                        failed_batches.append(batch_no)
                        continue

                    # **覆盖补齐**（A-02 第 1 条）：每张卡至少 1 道。
                    # 只在真有卡空着时才发请求（不缺就零成本）。
                    coverage = await _fill_uncovered_cards(
                        llm_service=llm_service,
                        prompt_version=effective_question_prompt_version,
                        batch=batch,
                        plan=plan,
                        shared_counts=shared_counts,
                        question_type=_coverage_question_type(plan, payload),
                        target_categories=target_categories,
                        target_difficulty=target_difficulty,
                        note_id=note_id,
                        batch_no=batch_no,
                        max_cards=max_cards,
                    )
                    turn_total += int(coverage.get("turns") or 0)
                    payload.extend(coverage["items"])
                    batch_shortfall.extend(coverage["shortfall"])
                    batch_calls.extend(coverage.get("calls") or [])
                    if coverage["items"]:
                        logger.info(
                            "笔记 %s 批次 %d 覆盖补齐：补了 %d 道（缺卡 %s）",
                            note_id[:8],
                            batch_no,
                            len(coverage["items"]),
                            coverage["cards"],
                        )
                    if coverage.get("error"):
                        # 补齐失败**不**把整批判失败：这一批已经有题入库，
                        # 判失败会把它们（以及旧题的转正）一起丢掉。缺的卡由
                        # 下面的"未覆盖"条目如实记账。
                        logger.warning(
                            "笔记 %s 批次 %d 覆盖补齐调用失败（缺卡 %s）: %s",
                            note_id[:8],
                            batch_no,
                            coverage["cards"],
                            coverage["error"],
                        )
                        call_errors.extend(
                            {"batch": batch_no, "stage": "coverage", **err} for err in coverage.get("errors") or []
                        )

                    # ---- 卡维度账本（A-02 第 3 条）：代码能**独立复核**的事实 ----
                    #
                    # 判据只有一条："这张卡最后一题都没拿到"。它不需要解释模型的动机，
                    # 所以可以写 `source="code"`。而"卡片信息量不足"只能由模型说
                    # （`source="model"`）—— 代码不许替它编原因（B2 第 5 条 / A-13）。
                    #
                    # 模型自述过的卡直接跳过：那条 `source="model"` 的说明已经在账本里，
                    # 再补一条"未覆盖"会变成同一件事记两遍（A-13 的形态）。
                    model_claimed_cards = {
                        entry.get("card_index")
                        for entry in batch_shortfall
                        # `origin` = 谁写的（`source` 现在是"这笔账归谁"，见
                        # `classify_shortfall_entry`）。跳过"模型自述过的卡"必须看
                        # `origin`，否则被改归代码的模型条目会让同一张卡记两遍。
                        if entry.get("origin", entry.get("source")) == "model" and entry.get("card_index")
                    }
                    for card_no in range(1, len(batch) + 1):
                        if shared_counts.get(card_no, 0) > 0 or card_no in model_claimed_cards:
                            continue
                        batch_shortfall.append(
                            {
                                "source": "code",
                                "origin": "code",
                                "cause": "card_coverage",
                                "corroborated": True,
                                "bucket": f"card_coverage.{card_no}",
                                "dim": "card_coverage",
                                "key": f"card_coverage.{card_no}",
                                "card_index": card_no,
                                "missing": 1,
                                "reason": CARD_UNCOVERED_REASON,
                            }
                        )

                    # **难度按卡封顶**的差额必须在 shortfall 里留痕（B2 第 4 条）。
                    #
                    # 为什么要单独记一条（而不是等"实际 vs 计划"自己露出来）：
                    # 封顶之后**计划本身**已经退到 medium 了，于是"计划 hard=0、实际
                    # hard=0"看起来"完全达标" —— 那是本批最会骗人的一种绿灯。
                    # 这条记录回答的是"**原本**要几个 hard、为什么一个都没要"。
                    if plan.hard_requested > plan.hard_cap:
                        batch_shortfall.append(
                            {
                                "source": "code",
                                "origin": "code",
                                "cause": "content_insufficient",
                                "corroborated": True,
                                "bucket": "difficulty_mix.hard",
                                "dim": "difficulty_mix",
                                "key": "hard",
                                "difficulty": "hard",
                                "missing": plan.hard_requested - plan.hard_cap,
                                "reason": HARD_SHORTAGE_REASON,
                                "detail": (
                                    f"本批仅 {plan.hard_cap} 个「卡片×每卡额度」达到 "
                                    f"{HARD_MIN_CONTENT_CHARS} 字下限，请求的 "
                                    f"{plan.hard_requested} 道 hard 中有 "
                                    f"{plan.hard_requested - plan.hard_cap} 道被退回 medium"
                                ),
                            }
                        )

                    # ---- 分组取整吃掉配额：**防回归**判据（2026-11-23 起常态下为空） ----
                    #
                    # 改造前 `QuestionPlan.difficulty_quota_for()` 给**每个题型组**各算一次
                    # `_allocate_quota`，组内道数不足 1 道即取整为 0 ⇒ 一批
                    # "生效配额 hard=1" 在三个组里都变成 hard=0：提示词里根本没有
                    # hard，模型当然一道都不交，而账本上**一条说明都没有**。
                    #
                    # 真库现场（`5dd2c8ce` 批次 4，4 卡 / per_card=1 / eff hard=1）：
                    # `group_difficulty_mix` = {choice:{easy:1,medium:1},
                    # fill_blank:{medium:1}, short_answer:{medium:1}} ⇒ 合计 hard=0，
                    # 而 `shortfall=[]`。审计把它记成"1 个批次 shortfall 完全为空"。
                    #
                    # ⚠️ 分配已改为 `difficulty_quota_by_group()` 整批一次成型（逐档合计
                    # == 生效配额），所以**这一段正常情况下不再产生条目**。保留它是因为
                    # 这条不变量现在只能靠运行时复核：`allocated_diffs` 是"三组实际收到的
                    # 配额之和"，一旦分配器被改坏或某个组被跳过，差额仍然会进账本，
                    # 而不是又退回"计划 hard=1、实际 hard=0、无人解释"。
                    #
                    # 两个方向都要记：丢的那一档（`missing`）与**接盘**的那一档
                    # （`surplus`）—— 只记一边的话，"计划 medium=2 / 实得 medium=3"
                    # 仍会被读成"模型多产出了 1 道 medium"，而事实是那 1 道是
                    # 取整从 hard 挪过来的**重新贴标**，不是模型多做的。
                    for level, moved in _group_rounding_deltas(plan, allocated_diffs).items():
                        detail = {"group_difficulty_mix": dict(allocated_diffs)}
                        if moved < 0:
                            batch_shortfall.append(
                                {
                                    "source": "code",
                                    "origin": "code",
                                    "cause": "group_rounding",
                                    "corroborated": True,
                                    "bucket": f"difficulty_mix.{level}",
                                    "dim": "difficulty_mix",
                                    "key": level,
                                    "difficulty": level,
                                    "missing": -moved,
                                    "reason": GROUP_ROUNDING_SHORTAGE_REASON.format(
                                        level=level,
                                        missing=-moved,
                                        want=int((plan.effective_difficulties or {}).get(level, 0) or 0),
                                        allocated=int(allocated_diffs.get(level, 0) or 0),
                                    ),
                                    "detail": detail,
                                }
                            )
                        else:
                            batch_shortfall.append(
                                {
                                    "source": "code",
                                    "origin": "code",
                                    "cause": "group_rounding",
                                    "corroborated": True,
                                    "bucket": f"difficulty_mix.{level}",
                                    "dim": "difficulty_mix",
                                    "key": level,
                                    "difficulty": level,
                                    "surplus": moved,
                                    "reason": GROUP_ROUNDING_SURPLUS_REASON.format(
                                        moved=moved,
                                        level=level,
                                        allocated=int(allocated_diffs.get(level, 0) or 0),
                                        want=int((plan.effective_difficulties or {}).get(level, 0) or 0),
                                    ),
                                    "detail": detail,
                                }
                            )

                # ---- 落库（两种路径共用）：plan / actual / shortfall 一起进 metadata ----
                #
                # ## 形状为什么长这样（对齐 D2 的 `quiz_plan_vs_actual` 契约）
                #
                # `tests/prompteval/checks.py` 的判据是"计划与实得**逐格**比对，
                # 不一致时必须被 shortfall 覆盖"，它认的形状是
                # `{维度: {取值: 计数}}`，维度名只认 `question_types` / `difficulty_mix`。
                # 所以：`plan` / `actual` 里**只放这两个维度**（夹带整数会让它判 `na`），
                # "计划是怎么算出来的"（每卡额度 / hard 上限 / 最初请求）放 `plan_meta`。
                actual_types: Dict[str, int] = {}
                actual_diffs: Dict[str, int] = {}
                for data in payload:
                    t = str(data.get("question_type") or "")
                    d = str(data.get("difficulty") or "")
                    actual_types[t] = actual_types.get(t, 0) + 1
                    actual_diffs[d] = actual_diffs.get(d, 0) + 1
                actual = {"question_types": actual_types, "difficulty_mix": actual_diffs}
                plan_dict = plan.plan_dims() if quota_mode else None
                plan_meta = plan.plan_meta() if quota_mode else None
                if plan_meta is not None:
                    # ★ 2026-11-23：`plan` / `actual` 是**整批**口径（拆批不改它们），
                    # 而"这一批拆成了几次调用"必须另有落点 —— 否则"为什么这一批
                    # 花了 11 次请求"只能去翻日志。三个键都很小（int / 小 dict）。
                    plan_meta["cards_per_call"] = max_cards
                    plan_meta["sub_calls"] = len(batch_calls)
                    per_type: Dict[str, int] = {}
                    for call in batch_calls:
                        key = str(call.get("question_type") or "")
                        per_type[key] = per_type.get(key, 0) + 1
                    plan_meta["sub_calls_by_type"] = dict(sorted(per_type.items()))
                    # ★ 2026-11-23（M3 真跑账本少报）：`sub_calls` 数的是**子调用格**
                    # （每题型的每个拆批一次），而一次子调用里可能还发了不止一个
                    # 真实请求 —— `_generate_type_group` 的差额重问（初次 + 至多
                    # `MAX_PLAN_REPAIR_ROUNDS` 轮）逐格记在 `calls[].rounds` 上。
                    # 真库单篇实测：账本 18 次、`llm_calls` 19 条，差的 1 次就是
                    # 某一格重问过一轮。汇总层此前看不到这个差额，于是"花了多少钱"
                    # 与"账本说发了几次"永远差一个说不清的数。
                    #
                    # 只**新增**汇总字段，不改 `sub_calls` 的语义（它仍是"子调用格数"）：
                    #   `sub_calls`   = 计划层面的子调用次数（几格）
                    #   `api_calls`   = 实际发出的请求次数（Σ rounds，含差额重问）
                    # 没有 `rounds` 键的老形状按 1 次算（一次子调用至少发过一个请求）。
                    plan_meta["api_calls"] = sum(max(1, int(call.get("rounds") or 1)) for call in batch_calls)
                plan_summary.append(
                    {
                        "batch": batch_no,
                        "plan": plan_dict,
                        "actual": actual,
                        # 任务级账本要用它回答"计划是怎么算出来的"（每卡额度 / hard 上限）
                        "plan_meta": plan_meta,
                        # 各题型组**实际收到的**难度配额合计（= `difficulty_quota_by_group()`
                        # 的列和；改造后与 `plan_meta.effective_difficulty_mix` 逐档相等，
                        # 所以 `hard_chain.allocated_to_groups` 不再小于 `effective`）
                        "group_difficulty_mix": dict(allocated_diffs) if quota_mode else {},
                        "questions": len(payload),
                        "shortfall": _finalize_shortfall(batch_shortfall),
                        # 2026-11-23：**子调用**明细（只在任务账本里，不进行级 metadata ——
                        # 每批 10 余条 × 30 行会把行撑大而信息重复）
                        "calls": list(batch_calls),
                        # A-02：卡维度覆盖率（"30 张卡是不是真有 30 道题"）
                        "card_coverage": {
                            "with_questions": (
                                sum(1 for k in range(1, len(batch) + 1) if shared_counts.get(k, 0) > 0)
                                if quota_mode
                                else None
                            ),
                            "total": len(batch),
                        },
                    }
                )

                async with session_factory() as session:
                    for data in payload:
                        # C-01（2026-11-22 复审）：这一行的 `card_id` 就由这里的
                        # `card_index` 决定，所以"这张卡的正文多长 / 最多支撑到哪一档"
                        # 必须按**同一张卡**算。重定位过的题，`card_index` 已经是落位卡
                        # ⇒ 直接用 `card`；`card_index_declared` 只记"模型自报挂在哪张卡"，
                        # **不是**这两个字段的口径（旧注释把方向写反了：按自报卡算才会
                        # 出现"ceiling=hard 而 card_id 指向 16 字的薄卡"）。
                        card_index, card = _card_for(batch, data.get("card_index"))
                        question_type = QuestionType(str(data.get("question_type") or "choice"))
                        diff_str = data.get("difficulty") or "medium"
                        try:
                            difficulty = DifficultyLevel(str(diff_str))
                        except ValueError:
                            difficulty = DifficultyLevel.medium
                        card_chars = len(str(card.get("content") or ""))
                        metadata: Dict[str, Any] = {
                            "batch": batch_no,
                            "card_content_chars": card_chars,
                            "difficulty_ceiling": "hard" if card_chars >= HARD_MIN_CONTENT_CHARS else "medium",
                        }
                        if quota_mode:
                            # 三元组**逐行都写**（而不是只写批内第一行）：
                            # 影子转正会按内容复用/丢弃行，若只在首行写，首行被复用时
                            # 整批的账本会一起消失。代价是"多行合并"时计数会被行数放大
                            # （已知，见 IMPL-FINDINGS F-W2-6；按 `batch` 去重即可）。
                            metadata["plan"] = plan_dict
                            metadata["actual"] = actual
                            metadata["shortfall"] = batch_shortfall
                            metadata["plan_meta"] = plan_meta
                        for key in (
                            "tested_point",
                            "difficulty_features",
                            "option_error_types",
                            "self_check",
                        ):
                            if data.get(key):
                                metadata[key] = data[key]
                        if data.get("difficulty_capped_from"):
                            metadata["difficulty_capped_from"] = data["difficulty_capped_from"]
                        if data.get("card_index_declared"):
                            # A-02：模型自报的卡位与被落位的卡不同 —— 必须留痕。
                            # `card_index` 已经指向**实际**挂的卡（`card_id` 由它决定），
                            # 这一行回答"题原本说自己属于哪张卡"。
                            metadata["card_index_declared"] = data["card_index_declared"]

                        session.add(
                            QuizItem(
                                user_id=card["user_id"],
                                card_id=card["id"],
                                note_id=note_id,
                                question_type=question_type,
                                difficulty=difficulty,
                                question=str(data.get("question") or ""),
                                answer=str(data.get("answer") or ""),
                                options=(
                                    json.dumps(data.get("options"), ensure_ascii=False) if data.get("options") else None
                                ),
                                explanation=data.get("explanation"),
                                # 阶段 4.6：这道题是哪一版提示词产出的（溯源）
                                #
                                # ⚠️ A3′（2026-10-22）：这里**必须记"实际用的那一版"**，
                                # 不能记 `prompt_version("question_session")`（那个常量恒为
                                # 默认版）。否则 A3′ 跑完 v2/v3 之后，库里每一行都写着
                                # "1" —— `prompt_version_report_service` 的分组报表会把
                                # 三版混成一组，**对比实验的结论直接作废**，而界面看不出异常。
                                prompt_version=effective_question_prompt_version,
                                # B1 影子机制：新题一律先落成影子。`promote_shadow_quizzes`
                                # 在本函数末尾单事务转正；中途失败/批次不全时由
                                # `cleanup_shadow_quizzes` 只删影子，旧题原样保留。
                                is_shadow=True,
                                # 指纹在**写入时**就算好，而不是转正时再补：
                                # 转正只看库里的行，"行上有没有指纹"不该成为分支条件。
                                content_hash=quiz_content_hash(
                                    str(data.get("question") or ""),
                                    str(data.get("answer") or ""),
                                    question_type,
                                ),
                                # B2：`quiz_items` 没有任何字段能回答"计划几个 hard"，
                                # 而加列不在本轮范围 ⇒ 用已有的 `metadata` JSON 列。
                                metadata_=metadata,
                            )
                        )
                        total_questions += 1

                    await session.commit()
                    logger.info(
                        "笔记 %s 批次 %d 题目生成: %d 道 (累计 %d) plan=%s actual=%s shortfall=%d 卡覆盖=%s",
                        note_id,
                        batch_no,
                        len(payload),
                        total_questions,
                        plan_dict,
                        actual,
                        len(batch_shortfall),
                        (
                            f"{sum(1 for k in range(1, len(batch) + 1) if shared_counts.get(k, 0) > 0)}/{len(batch)}"
                            if quota_mode
                            else "n/a"
                        ),
                    )
                    # 任务级账本：**每批结束就落一次**（不是等整个任务跑完）。
                    # 半途崩掉时，已经跑完的批次仍然能在 `task_runs.metadata` 里查到
                    # "这一批漏了几格、为什么" —— 逐行账本做不到这件事。
                    await _write_task_ledger(
                        task_id,
                        _build_task_ledger(
                            note_id=note_id,
                            prompt_version=effective_question_prompt_version,
                            quota_mode=quota_mode,
                            batch_total=batch_total,
                            plan_summary=plan_summary,
                            failed_batches=failed_batches,
                            questions_total=total_questions,
                            call_errors=call_errors,
                        ),
                    )

            except Exception as e:
                logger.error(
                    f"为笔记 {note_id} 批次 {batch_no} 生成题目失败: {_describe_exception(e)}",
                    exc_info=True,
                )
                failed_batches.append(batch_no)
                continue
            else:
                if not payload:
                    # 整批 0 道有效题 == 这一批什么都没产出（JSON 坏了/字段被拒光）。
                    # 当成失败批次：否则"部分批次静默为空 + 转正"会把这一批的旧题
                    # 判成 stale 删掉，正是本次改造要消灭的损失形态。
                    failed_batches.append(batch_no)

    logger.info(
        "笔记 %s 题目生成完成: %d 道题, 共 %d 轮对话；配额里程碑: %s",
        note_id,
        total_questions,
        turn_total,
        [
            {
                "batch": item["batch"],
                "plan": (item["plan"] or {}).get("question_types"),
                "actual": item["actual"].get("question_types"),
                "shortfall": len(item["shortfall"]),
                # `origin` = 谁写的（模型自述几条）；`source` = 这笔账记在谁头上。
                # 2026-11-23 起两者会分叉：模型复述的代码约束记 `code`（审计 §14.3），
                # 所以日志必须报两个数，否则"from_model=0"会被误读成"模型什么都没说"。
                "from_model": sum(1 for e in item["shortfall"] if e.get("origin") == "model"),
                "model_fact_as_code": sum(
                    1 for e in item["shortfall"] if e.get("origin") == "model" and e.get("source") == "code"
                ),
                "cards": item["card_coverage"]["with_questions"],
                "cards_total": item["card_coverage"]["total"],
                # 2026-11-23：这一批拆成了几次调用（每次 ≤ `llm_quiz_max_cards_per_call` 张卡）
                "calls": len(item.get("calls") or []),
            }
            for item in plan_summary
        ],
    )

    # 5. 转正 / 清理（B1）：**这是唯一的"旧题存亡"决策点**
    #
    # 三种收尾，规则只有一条 —— **宁可这次不出题，也不动用户的复习历史**：
    #
    # | 情形 | 动作 |
    # |---|---|
    # | 有旧题，且批次不全/一题没出 | 删影子、**抛异常**（任务标失败，可重试），旧题与其复习记录一条不少 |
    # | 首次出题（无旧题），一题没出 | 删影子、正常返回（旧行为：没有可丢的东西） |
    # | 其余（含首次出题的部分失败） | `promote_shadow_quizzes` 单事务转正 |
    #
    # ⚠️ 为什么"批次不全 + 有旧题"要抛异常而不是静默保留旧题：静默会让
    # `generate_questions_task` 标成功，用户/运维都以为这次重跑生效了，
    # 而实际上什么都没变 —— 与"重跑是破坏性操作"同源的第二种谎言。
    #
    # ⚠️ 为什么首次出题的**部分**失败仍然转正：没有旧题可丢，转正只是把
    # 已生成的题落成正式题；不转正就等于把模型已经付过钱的结果扔掉。
    async with session_factory() as session:
        if failed_batches and old_quiz_count:
            await cleanup_shadow_quizzes(session, note_id)
            # 失败也要把账本落下：否则「任务 failed + 库里没有新题」时，
            # "哪几批没跑成、已经跑成的批次漏了几格"两件事都无处可查。
            await _write_task_ledger(
                task_id,
                _build_task_ledger(
                    note_id=note_id,
                    prompt_version=effective_question_prompt_version,
                    quota_mode=quota_mode,
                    batch_total=batch_total,
                    plan_summary=plan_summary,
                    failed_batches=failed_batches,
                    questions_total=total_questions,
                    promotion={"status": "rolled_back", "reason": "批次不完整且存在旧题"},
                    call_errors=call_errors,
                ),
            )
            raise QuizGenerationIncomplete(
                f"笔记 {note_id} 出题不完整（{len(failed_batches)}/{batch_total} 个批次失败或为空），"
                "已删除本次影子题；旧题与复习记录保持不变"
            )
        if total_questions == 0:
            await cleanup_shadow_quizzes(session, note_id)
            logger.warning("笔记 %s 出题未产出任何题目，已清理影子（无旧题可保留）", note_id)
            await _write_task_ledger(
                task_id,
                _build_task_ledger(
                    note_id=note_id,
                    prompt_version=effective_question_prompt_version,
                    quota_mode=quota_mode,
                    batch_total=batch_total,
                    plan_summary=plan_summary,
                    failed_batches=failed_batches,
                    questions_total=total_questions,
                    promotion={"status": "cleaned", "reason": "一题未出且无旧题"},
                    call_errors=call_errors,
                ),
            )
            return
        promo = await promote_shadow_quizzes(session, note_id)

    logger.info(
        "笔记 %s 题目转正: promoted=%d reused=%d old_deleted=%d kept=%d deduped=%d",
        note_id,
        promo["promoted"],
        promo["reused"],
        promo["old_deleted"],
        promo["kept"],
        promo["deduped"],
    )
    # 终版账本（含转正结果）：批次失败的**首次出题**也会走到这里，所以
    # `failed_batches` 在文档里照实列出。
    await _write_task_ledger(
        task_id,
        _build_task_ledger(
            note_id=note_id,
            prompt_version=effective_question_prompt_version,
            quota_mode=quota_mode,
            batch_total=batch_total,
            plan_summary=plan_summary,
            failed_batches=failed_batches,
            questions_total=total_questions,
            promotion={
                "status": "promoted",
                "promoted": promo["promoted"],
                "reused": promo["reused"],
                "old_deleted": promo["old_deleted"],
                "kept": promo["kept"],
                "deduped": promo["deduped"],
            },
            call_errors=call_errors,
        ),
    )


def _parse_questions_response(response: str) -> list:
    """
    解析题目生成的 JSON 响应

    预期格式：{"questions": [{card_index, question_type, ...}, ...]}
    包含容错处理，应对 LLM 返回格式不规范的情况。

    Args:
        response: LLM 返回的原始文本

    Returns:
        list: 题目列表
    """
    from ..services.llm_service import parse_json_tolerant

    # 健壮 JSON 解析（围栏剥离 + 尾缀杂文 + 截断抢救）——
    # 出题批量输出被 max_tokens 截断时，抢救出已生成完整的题目而非整批丢弃，见 docs/decisions.md#F-33。
    result, info = parse_json_tolerant(response)
    if info.get("status") == "partial":
        logger.warning(f"题目生成响应 JSON 被截断，已完成部分数据抢救: {info.get('detail', '')}")
    elif result is None:
        logger.warning(f"题目生成响应 JSON 解析失败: {response[:200]}")
        return []

    if isinstance(result, dict):
        for key in ["questions", "items", "data"]:
            if key in result and isinstance(result[key], list):
                items = result[key]
                if len(items) > 0 and isinstance(items[0], dict):
                    return items
                return items
        # 尝试找到第一个列表值
        for v in result.values():
            if isinstance(v, list) and len(v) > 0 and isinstance(v[0], dict):
                return v
        logger.warning(f"未找到有效的题目列表，响应键: {list(result.keys())}")
        return []
    if isinstance(result, list):
        if len(result) > 0 and isinstance(result[0], dict):
            return result
        return []
    return []


@celery_app.task(
    bind=True,
    max_retries=2,
    default_retry_delay=60,
    rate_limit="3/m",
    # 长文件：30+ 批 LLM 调用，单批可达数分钟
    time_limit=LONG_TASK_TIME_LIMIT,
    soft_time_limit=LONG_TASK_SOFT_TIME_LIMIT,
)
def understand_document_task(self, note_id: str, shadow: bool = False):
    """
    Celery 任务：文档理解

    作为 Celery 异步任务执行，由用户手动触发。

    阶段 4.5：整个任务体（含任务追踪的读写）共用**一个**事件循环，
    见 `tasks/loop.py`。改造前这里有 5 次 `asyncio.run()`。

    Args:
        self: Celery 任务实例
        note_id: 笔记 ID
        shadow: C4 影子模式（重跑理解不再"先删光再跑"——
            新卡带标记生成，成功后转正，失败只删影子）
    """
    task_id = _task_id_of(self)
    with _task_loop("understand_document"):
        if not _begin_task_run(self, note_id):
            return

        try:
            _run_async(_update_note_status(note_id, NoteStatus.learning))
            _run_async(_report_progress(task_id, 0.1, "正在抽取知识点"))
            _run_async(_understand_document(note_id, task_id=task_id, shadow=shadow))
            _run_async(_report_progress(task_id, 0.8, "正在建立卡片关联"))
            # 收尾口径（2026-11 审计 01-M3/06-M5）：内层失败只置 learning_failed 后
            # return，外层此前无条件标成功 → /ready 失败数恒低估。按笔记终态分流。
            try:
                final_status = _run_async(_get_note_status(note_id))
            except Exception:
                final_status = None
            if final_status == NoteStatus.learning_failed:
                # C4：影子模式下内层失败 → 清影子、保旧卡
                if shadow:
                    _run_async(_cleanup_shadow_on_failure(note_id))
                _mark_task_failed(self, "理解失败：笔记终态为 learning_failed（详见笔记状态说明）")
            else:
                _mark_task_succeeded(self)
        except Exception as exc:
            logger.error(f"理解任务异常 (note_id={note_id}): {exc}", exc_info=True)
            try:
                self.retry(exc=exc)
            except Retry:
                # 正常重试调度：交给 Celery 框架，不标记失败
                raise
            except Exception:
                # Celery retry() 重试耗尽时重新抛出原始异常而非
                # MaxRetriesExceededError，旧代码捕获不到导致笔记永久停留在
                # learning 状态。进入此分支即表示重试次数用尽，标记失败状态（见 docs/decisions.md#F-30）。
                try:
                    _run_async(
                        _update_note_status(
                            note_id,
                            NoteStatus.learning_failed,
                            error_message=f"理解任务重试失败: {str(exc)}",
                        )
                    )
                except Exception as update_err:
                    logger.error(f"更新笔记状态失败 (note_id={note_id}): {update_err}")
                # C4：影子模式 + 重试耗尽 → 清影子、保旧卡
                if shadow:
                    try:
                        _run_async(_cleanup_shadow_on_failure(note_id))
                    except Exception as cleanup_err:
                        logger.error(f"影子清理失败 (note_id={note_id}): {cleanup_err}")
                _mark_task_failed(self, f"理解任务重试失败: {exc}")
        finally:
            _clear_progress_cache(task_id)


@celery_app.task(bind=True, max_retries=2, default_retry_delay=60)
def generate_questions_task(
    self,
    note_id: str,
    target_categories: Optional[list] = None,
    target_difficulty: Optional[str] = None,
    question_prompt_version: Optional[str] = None,
    user_id: Optional[str] = None,
):
    """
    Celery 任务：题目生成

    由理解任务完成后自动触发，也可由用户手动触发。

    Args:
        self: Celery 任务实例
        note_id: 笔记 ID
        target_categories: 目标卡片类别列表，如 ["blind_spot"]、["extension"]；默认 None（兼容原行为）
        target_difficulty: 目标难度倾向；默认 None。**A3′ 起它能真正决定会话级
            难度配比**（此前只写进卡片文本、没人保证生效）
        question_prompt_version: 出题提示词版本 `"1"` / `"4"` / `"5"` / `"6"`
            （v1 / v2 / v3 / v4）；`None` = 用
            `prompts.DEFAULT_QUESTION_PROMPT_VERSION`（当前 `"1"`）。
            **A3′ 的多版对比靠它**，也让"改了默认版之后仍能跑旧版"成为可能。
            `"6"`（v4）会**自动开启配额机制**（题单 + 差额重问 + 难度按卡封顶）。
        user_id: 这次出题算谁的（2026-11-25，成本审计 P0-A）。`None` ⇒ 由
            `_generate_questions` 从笔记反查所有者 —— 既有派发点都不传它，
            而"不传就丢归属"正是那 1696 行 `user_id IS NULL` 的来源。
    """
    try:
        with _task_loop("generate_questions"):
            # C9（2026-11 审计 06-m7）：接入任务追踪——此前"三无"（无 task_runs 行、
            # 无进度、笔记状态不变），/ready 的 running 统计里看不到它。
            if not _begin_task_run(self, note_id):
                return
            try:
                _run_async(
                    _generate_questions(
                        note_id,
                        target_categories,
                        target_difficulty,
                        question_prompt_version,
                        task_id=_task_id_of(self),
                        user_id=user_id,
                    )
                )
                _mark_task_succeeded(self)
            except Exception:
                # 收尾口径（与 convert/clean/understand 同判）：内层可能已更新笔记状态
                try:
                    final_status = _run_async(_get_note_status(note_id))
                except Exception:
                    final_status = None
                if final_status == NoteStatus.learning_failed:
                    _mark_task_failed(self, "出题失败：笔记终态为 learning_failed（详见笔记状态说明）")
                else:
                    _mark_task_failed(self, "出题任务异常（详见日志）")
    except Exception as exc:
        logger.error(f"题目生成任务异常 (note_id={note_id}): {exc}", exc_info=True)
        try:
            self.retry(exc=exc)
        except Retry:
            # 正常重试调度：交给 Celery 框架
            raise
        except Exception:
            # retry() 重试耗尽时重新抛出原始异常（见 docs/decisions.md#F-30）
            logger.error(f"题目生成任务重试失败 (note_id={note_id}): {exc}")
