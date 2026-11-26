"""
问答历史服务层（docs/qa-history-plan.md §3 / §6）

本模块是**问答历史**的唯一读写入口：会话创建、轮次追加、列表与详情、软删与硬删、
以及保留期清理。端点层（`api/qa.py`）与流式落库（`api/understanding.py` /
`api/notes/ask.py`）都只调这里。

## 为什么把"落库"做成服务而不是散在端点里

两个 `ask/stream` 端点都要落库（全库问答与笔记浮层），而它们的异常分支、
中止处理、字段来源**完全一样**。散在端点里写两遍，迟早出现"一处修了另一处没修"。
本项目的 `pending_embedding_chunks`（`api/notes/list_detail.py`）就是同一思路的先例。

## 三条硬约束

1. **写入失败绝不能穿出去**：问答的主流程是"把答案发出去"，历史只是附加。
   `record_turn` 内部把异常转成 `logger.warning`，返回 `None`。
2. **会话归属必须校验**：`session_id` 来自客户端，可能属于别人 —— 一律按
   `(session_id, user_id)` 查，查不到按"不存在"处理（不泄露 id 是否存在）。
3. **软删的会话不再参与写入**：往已删会话里追加轮次会让"删了却还在长"成为现实。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import and_, delete, func, literal_column, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..models.qa_history import (
    SURFACE_GLOBAL,
    SURFACE_NOTE,
    TURN_STATUS_OK,
    TURN_STATUS_SUPERSEDED,
    QASession,
    QATurn,
)

logger = logging.getLogger(__name__)

#: 标题截断长度（`qa_sessions.title` 是 120，留余量给"…"）
TITLE_MAX_CHARS = 80
#: `last_question` 截断长度（列表副标题，一行放得下）
LAST_QUESTION_MAX_CHARS = 80
#: 软删后多久硬删（天）。与计划 §6.2 一致：给用户"误删后悔"的窗口
SOFT_DELETE_GRACE_DAYS = 30


def _now() -> datetime:
    return datetime.now(timezone.utc)


def insert_seq():
    """`qa_turns` / `qa_sessions` 的**单调序**：SQLite 的 `rowid`

    ## 为什么"最新"不能只按 `created_at` 定义（2026-11-23，M1 P1）

    本机 Windows 的时钟粒度实测约 **15.6 ms**：连续两次 `datetime.now(utc)`
    取值**逐字节相同**（2000/2000 采样）。于是同一个时钟刻度里写入的多行
    `created_at` 完全并列，`ORDER BY created_at DESC` 的"第一行"就由
    扫描顺序决定 —— 而不是插入顺序。原来的兜底是 `(created_at DESC, id DESC)`，
    而 `id` 是**随机 UUID**：同一刻度内等于按随机数排 ⇒ "最新一条"可能在
    几行之间随机命中，"最近 N 条"每页顺序不同、翻页会重复或漏行。

    `rowid` 是 SQLite 的真插入序：单调递增、与时钟分辨率无关、**零迁移**
    （`id` 是 VARCHAR 主键，SQLite 只在 `INTEGER PRIMARY KEY` 时才把它当
    rowid 的别名，所以这几张表仍有真 rowid —— 同一件事在 `database.py:327`
    与 `models/chunk.py:115` 都记过）。

    ## 为什么仍然把 `created_at` 放在第一个排序键

    它是对外的语义（"按时间"）。`rowid` 只作**同一刻度的 tiebreak**：
    调用方看到的仍是时间序，只是并列时的顺序从"随机"变成"插入序"。
    因此**不要**把 `created_at` 从查询里删掉 —— 删了就没法回答"早于某时刻"。

    ⚠️ 两条已知边界（写进交付说明的「未解决风险」）：
    ① 语义绑定 SQLite（本仓只用 SQLite，见 AGENTS.md §3；换库时这里要跟着换）；
    ② `VACUUM` 有权重编号无 `INTEGER PRIMARY KEY` 表的 rowid —— 实测相对插入序
       保持（VACUUM 按 rowid 序重建），但 SQLite 文档不承诺这一点（`待证`）。

    ⚠️ 多表 JOIN 时必须写**表名前缀**（`literal_column("qa_turns.rowid")`）：
    裸 `rowid` 在两张表都有的 JOIN 里是 ambiguous column，直接报错。
    本模块的查询都是单表，因此这里用裸 `rowid`。
    """
    return literal_column("rowid")


#: `rowid` 作为显式列取出来时的标签（只在本模块内部用）
_SEQ_LABEL = "seq"


async def _cursor_key(
    db: AsyncSession,
    turn_id: str,
    *,
    session_id: Optional[str] = None,
) -> Optional[tuple[datetime, int]]:
    """取某轮的游标键 `(created_at, rowid)`；不存在（或不在该会话里）返回 `None`

    游标比较的**唯一**实现：`count_turns_before` / `recent_ok_turns` /
    `get_session_with_turns` 三处都走它。三处口径一旦分叉，"还有更多"与
    真的翻页就会互相矛盾（一个说还有，翻过去却是空页）。
    """
    stmt = select(QATurn.created_at, insert_seq().label(_SEQ_LABEL)).select_from(QATurn).where(QATurn.id == turn_id)
    if session_id is not None:
        stmt = stmt.where(QATurn.session_id == session_id)
    row = (await db.execute(stmt)).first()
    if row is None:
        return None
    return row[0], int(row[1])


def _truncate(text: str, limit: int) -> str:
    """按字符截断（不做词边界处理：中文没有空格，按词切会切在词中间）"""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


# ---------------------------------------------------------------------------
# 会话与轮次
# ---------------------------------------------------------------------------


async def get_or_create_session(
    db: AsyncSession,
    *,
    user_id: str,
    surface: str = SURFACE_GLOBAL,
    session_id: Optional[str] = None,
    note_id: Optional[str] = None,
    first_question: Optional[str] = None,
    expect_note_id: Optional[str] = None,
) -> Optional[QASession]:
    """取会话；给了 `session_id` 但取不到（不存在/别人的/已软删/surface 不符/note 不符）返回 `None`

    **不静默新建**：调用方要能区分"续聊"与"会话已消失"，前者该继续追加，
    后者要回 `404`（与计划 §4.4 最后一行一致：删了却不报错会让人以为还在写）。

    ## `surface` 是**校验**而不只是过滤（2026-11-13 审计 M1）

    端点各自声明自己面向哪个入口，续聊时必须对得上：拿一个 `surface=note`
    的会话 id 来全库问答，会让"笔记浮层的对话"里混进不属于任何笔记的轮次，
    之后按 `surface` 过滤出来的数据也不再可信。不匹配一律按"取不到"处理（404 口径），
    而不是静默新建 —— 静默新建会让前端以为续聊成功，`?s=` 指向一个空会话。

    ## `expect_note_id` 同理（2026-11-13 第二轮审计 MINOR-1）

    笔记浮层的会话还绑着 `note_id`。只校验 surface 不够：拿 note A 的会话 id
    去问 note B，会把 B 的内容写进"A 的对话"里，之后 `get_or_create_session_for_note`
    按 `note_id` 复用会话时还会继续往同一条里塞 —— 数据归属错位。
    给了 `expect_note_id` 时一并 `where`，不匹配同样按"取不到"处理。

    不给 `session_id` 时新建一个会话（`title` 取首个问题截断）。
    """
    if session_id:
        stmt = select(QASession).where(
            QASession.id == session_id,
            QASession.user_id == user_id,
            QASession.deleted_at.is_(None),
        )
        if surface:
            stmt = stmt.where(QASession.surface == surface)
        if expect_note_id is not None:
            stmt = stmt.where(QASession.note_id == expect_note_id)
        return (await db.execute(stmt)).scalars().first()

    session = QASession(
        user_id=user_id,
        surface=surface,
        note_id=note_id if surface == SURFACE_NOTE else None,
        title=_truncate(first_question, TITLE_MAX_CHARS) if first_question else None,
        turn_count=0,
        last_question=_truncate(first_question, LAST_QUESTION_MAX_CHARS) if first_question else None,
    )
    db.add(session)
    await db.flush()
    return session


async def get_session_by_id(
    db: AsyncSession,
    *,
    user_id: str,
    session_id: str,
) -> Optional[QASession]:
    """只按 `(id, user_id, 未删)` 取会话，**不过滤 surface / note_id**

    存在的意义只有一个（2026-11-13 第二轮审计 MINOR-4）：端点在"取不到"时
    要能区分两种原因 —— 会话真的不在（该说"已被删除"）与**会话在、但不是这个入口的**
    （该说"属于另一个入口"）。两种都回 404 不泄露存在性，但文案不同，
    否则用户会被告知"对话已被删除"，转头却在另一个入口看见它。
    """
    stmt = select(QASession).where(
        QASession.id == session_id,
        QASession.user_id == user_id,
        QASession.deleted_at.is_(None),
    )
    return (await db.execute(stmt)).scalars().first()


async def record_turn(
    db: AsyncSession,
    *,
    user_id: str,
    session: QASession,
    question: str,
    answer: Optional[str],
    status: str = TURN_STATUS_OK,
    error_code: Optional[str] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    prompt_version: Optional[str] = None,
    retrieval_status: Optional[str] = None,
    retrieval_query: Optional[str] = None,
    sources: Optional[Sequence[Dict[str, Any]]] = None,
    context_turns: int = 0,
    source_span_start: Optional[int] = None,
    source_span_end: Optional[int] = None,
    source_hash: Optional[str] = None,
    latency_ms: Optional[int] = None,
    scope_note_ids: Optional[Sequence[str]] = None,
    citation_audit: Optional[Dict[str, Any]] = None,
) -> Optional[QATurn]:
    """追加一轮并刷新会话的 `updated_at` / `turn_count` / `last_question`

    ## 失败只 warning，不抛

    历史是附加功能：写不进去不该让用户拿不到已经生成好的答案
    （与 `pending_embedding_chunks` 同一条原则）。所以这里 `try/except` 全包，
    异常转成 `logger.warning` 并返回 `None`。

    ## `sources` 的片段在这里截断

    `snippet` 限 200 字：历史里的引用是"提示是哪一段"，不是"把笔记复制一份"。
    截断放在服务层而不是端点层，是为了让所有调用方口径一致。
    """
    try:
        clipped_sources = None
        if sources:
            # 检索层给的字段名是 `relevant_text`（见 api/understanding.py 里
            # `AnswerSource(relevant_text=s["relevant_text"])`）；早期草稿以为叫
            # `snippet`，只截那一个键等于**什么都没截**。两个都处理，前端不必关心来源。
            clipped_sources = []
            for item in sources:
                entry = dict(item)
                for key in ("relevant_text", "snippet"):
                    if entry.get(key):
                        entry[key] = _truncate(str(entry[key]), 200)
                clipped_sources.append(entry)
        turn = QATurn(
            session_id=session.id,
            user_id=user_id,
            # `created_at` 由**应用侧**写入（第二轮审计"疑点 2"：SQLite 的
            # `CURRENT_TIMESTAMP` 只有秒级精度，同一秒内的多轮 `created_at` 完全相同，
            # 于是 `order_by(created_at, id)` 退化成按 UUID 排 —— 等价于随机）。
            # 微秒精度记下来，同一秒内的顺序才是确定的；历史行仍可能是秒级值，
            # 混排时秒级更旧，符合直觉。
            #
            # ⚠️ 但它**不是**顺序的**唯一**依据（2026-11-23，M1 P1）：Windows 时钟粒度
            # 约 15.6ms，同一刻度内的几轮 `created_at` 仍会逐字节相同。所有定序/游标
            # 查询都必须再带插入序 `rowid` 作 tiebreak（见 `insert_seq()`）——
            # 这一列只负责"时间"这层对外语义。
            created_at=_now(),
            question=question,
            answer=answer,
            status=status,
            error_code=error_code,
            provider=provider,
            model=model,
            prompt_version=prompt_version,
            retrieval_status=retrieval_status,
            retrieval_query=retrieval_query,
            sources_json=json.dumps(clipped_sources, ensure_ascii=False) if clipped_sources else None,
            # A2：引用审计（coverage / invalid_refs / cited_count / source_count）。
            # 由调用方在答案完整之后算出（`citation_contract.audit_citation`），
            # 本层只负责序列化 —— 服务层不该知道"多少算合格"。
            citation_audit=(json.dumps(citation_audit, ensure_ascii=False) if citation_audit else None),
            # B4：生效后的检索范围（调用方已做越权交集）。`None` = 不限范围。
            scope_json=(json.dumps(sorted(scope_note_ids), ensure_ascii=False) if scope_note_ids is not None else None),
            context_turns=max(0, int(context_turns)),
            source_span_start=source_span_start,
            source_span_end=source_span_end,
            source_hash=source_hash,
            latency_ms=latency_ms,
        )
        db.add(turn)
        # `turn_count` 用 **SQL 级自增**而不是"读出来 +1 再写回"（第二轮审计 §4 疑点 1）：
        # 两个并发追问各自在独立 session 里读到同一个旧值再各自 +1，会丢更新 ——
        # 表现为列表里的轮次数比实际少，而且**不报错**，只能靠人去数。
        # `UPDATE ... SET turn_count = turn_count + 1` 交给数据库做，天然不丢。
        #
        # 三种状态都计（第三轮审计 m2）：`failed` / `aborted` 的轮次在历史里**可见**
        # （M4 整改后还有专门样式），只数 ok 会出现"封面写 0 轮、点开有 1 条"。
        # 上下文预算那条（`recent_ok_turns`）仍只取 ok，与这一列无关。
        #
        # `updated_at` 显式给值（第三轮审计 m5）：Core UPDATE 同样触发
        # `BaseModel.updated_at` 的 `onupdate=func.now()`，而 SQLite 的 CURRENT_TIMESTAMP
        # 只有秒级精度 —— 不显式给就会把应用侧刚写好的微秒覆盖掉，同一秒内两个会话的
        # 排序随之退化成按 UUID（列表还是 offset/limit 分页，跨页会重复或漏行）。
        touched_at = _now()
        await db.execute(
            update(QASession)
            .where(QASession.id == session.id)
            .values(
                turn_count=QASession.turn_count + 1,
                last_question=_truncate(question, LAST_QUESTION_MAX_CHARS),
                updated_at=touched_at,
            )
        )
        session.updated_at = touched_at
        # "最后问过什么"永远跟着最近一轮走（三种状态都算）：失败的那一轮也是用户问过的，
        # 副标题只说明"最后一句问的是什么"，不是"答成了没有"。
        if not session.title:
            session.title = _truncate(question, TITLE_MAX_CHARS)
        await db.flush()
        # 自增之后把内存里的对象对齐（`flush` 不会重新读这一列）；
        # 不刷新的话，同一事务里后续读 `session.turn_count` 会拿到旧值。
        await db.refresh(session, attribute_names=["turn_count"])
        return turn
    except Exception as exc:  # noqa: BLE001 - 附加功能不该拖垮主流程
        # 必须 rollback（2026-11-13 审计 n3）：异常后 session 处于 need-rollback 状态，
        # 调用方接着 `commit()` 会再抛一次 `PendingRollbackError`，把真正的约束/锁错误
        # 淹成第二条 warning —— 排障时看到的永远是那条没信息量的。
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001 - 连回滚都失败就只能记日志
            logger.debug("问答历史写入失败后的 rollback 也失败", exc_info=True)
        logger.warning(
            "问答历史写入失败（忽略继续）: session=%s | %s: %s", (session.id or "")[:8], type(exc).__name__, exc
        )
        return None


#: 笔记浮层复用会话的时间窗（分钟）
#:
#: 浮层不做历史 UI，如果每问一次都新建会话，用户的历史列表会被一串
#: "只剩一句问答"的碎片会话淹没。30 分钟是"还在读同一篇资料"的合理窗口。
NOTE_SESSION_REUSE_MINUTES = 30


async def get_or_create_session_for_note(
    db: AsyncSession,
    *,
    user_id: str,
    note_id: str,
    question: str,
    now: Optional[datetime] = None,
) -> QASession:
    """笔记浮层用：同一篇笔记 30 分钟内复用上一个会话，否则新建

    与 `get_or_create_session` 的区别是"没有 session_id 时该不该新建"：
    全局问答每次不带 id 都是一次全新的对话（用户明确点了"新建对话"或刚进来），
    而浮层是随手问，30 分钟内归到同一会话更符合直觉。
    """
    when = now or _now()
    cutoff = when - timedelta(minutes=NOTE_SESSION_REUSE_MINUTES)
    stmt = (
        select(QASession)
        .where(
            QASession.user_id == user_id,
            QASession.surface == SURFACE_NOTE,
            QASession.note_id == note_id,
            QASession.deleted_at.is_(None),
            QASession.updated_at >= cutoff,
        )
        # `updated_at` 会并列（同一 15.6ms 刻度内连着聊两篇不同的笔记时，
        # "最后一次真的聊过"可以完全相同）⇒ 复用目标必须是确定的，否则同一个
        # 用户对同一篇笔记会时而复用到 A 会话、时而复用到 B。tiebreak 用插入序
        # `rowid`（见 `insert_seq()`）：并列时取**最近创建**的那个会话。
        .order_by(QASession.updated_at.desc(), insert_seq().desc())
        .limit(1)
    )
    recent = (await db.execute(stmt)).scalars().first()
    if recent is not None:
        return recent
    return await get_or_create_session(
        db, user_id=user_id, surface=SURFACE_NOTE, note_id=note_id, first_question=question
    )


async def count_turns_before(db: AsyncSession, *, session_id: str, turn: QATurn) -> int:
    """这一轮之前还有多少轮（给详情的 `has_more` 用）

    用 `count()` 而不是"再取一页看看"：前者是一条聚合查询、不传正文，
    后者会把最多 `limit` 轮的 `answer` 与 `sources_json` 白白读进内存。

    ## 游标键必须是 `(created_at, rowid)`，不能是 `(created_at, id)`

    与 `get_session_with_turns` 的游标口径**必须逐字一致**（两处不一致时
    "还有更多"与真的翻页会互相矛盾）。`id` 是随机 UUID，同一时钟刻度内
    按它比大小等于按随机数比大小 ⇒ 计数与翻页各数一份（见 `insert_seq`）。
    """
    key = await _cursor_key(db, turn.id, session_id=session_id)
    if key is None:
        return 0
    cursor_at, cursor_seq = key
    stmt = select(func.count(QATurn.id)).where(
        QATurn.session_id == session_id,
        or_(
            QATurn.created_at < cursor_at,
            and_(QATurn.created_at == cursor_at, insert_seq() < cursor_seq),
        ),
    )
    return int((await db.execute(stmt)).scalar() or 0)


async def rename_session(db: AsyncSession, *, user_id: str, session_id: str, title: str) -> Optional[QASession]:
    """重命名会话；别人的/已删的返回 `None`（端点转 404）

    **不动 `updated_at`**：这一列是"最后一次真的聊过"，改个名字不该把会话顶到
    列表最前面，也不该影响保留期清理的判定（`purge_expired_sessions` 按它算）。
    """
    session = (
        (
            await db.execute(
                select(QASession).where(
                    QASession.id == session_id,
                    QASession.user_id == user_id,
                    QASession.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .first()
    )
    if session is None:
        return None
    await db.execute(
        update(QASession).where(QASession.id == session.id).values(title=title.strip(), updated_at=QASession.updated_at)
    )
    await db.refresh(session, attribute_names=["title", "updated_at"])
    await db.flush()
    return session


async def get_turn(db: AsyncSession, *, user_id: str, turn_id: str) -> Optional[QATurn]:
    """取一轮（校验归属）；别人的/不存在返回 `None`"""
    return (await db.execute(select(QATurn).where(QATurn.id == turn_id, QATurn.user_id == user_id))).scalars().first()


async def is_latest_turn(db: AsyncSession, *, session_id: str, turn_id: str) -> bool:
    """这一轮是不是该会话里**最新的**那一轮（`superseded` 不算）

    只允许对最新一轮"重新生成"（2026-11-15 产品决定）：对历史轮替换会牵扯
    "它之后的轮次怎么办"—— 后面那些轮次是基于旧回答的追问，替换后就成了悬空引用。
    第一版把范围收在最新一轮，代价可控。

    ⚠️ "最新"的 tiebreak 是 `rowid`（插入序），不是 `id`（随机 UUID）：
    同一时钟刻度里写入的几轮 `created_at` 完全并列，按 UUID 排等于按随机数排，
    于是"最新一轮"会随机落在其中一轮上 —— 表现是「重新生成」对某几轮时灵时不灵。
    见 `insert_seq()`。
    """
    latest_id = (
        (
            await db.execute(
                select(QATurn.id)
                .where(QATurn.session_id == session_id, QATurn.status != TURN_STATUS_SUPERSEDED)
                .order_by(QATurn.created_at.desc(), insert_seq().desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    return latest_id == turn_id


async def supersede_turn(db: AsyncSession, *, session_id: str, turn_id: str) -> bool:
    """把一轮标成 `superseded`，并把会话的 `turn_count` 减 1

    `turn_count` 要跟着减：它表示"这个对话有几轮"，重新生成是**替换**而不是新增，
    不减的话封面数字会一轮一轮往上飘。用 SQL 级自减，避免读-改-写丢更新
    （与 `record_turn` 的自增同一口径）。
    """
    result = await db.execute(
        update(QATurn)
        .where(QATurn.id == turn_id, QATurn.status != TURN_STATUS_SUPERSEDED)
        .values(status=TURN_STATUS_SUPERSEDED)
    )
    if int(result.rowcount or 0) == 0:
        return False
    await db.execute(
        update(QASession)
        .where(QASession.id == session_id)
        .values(turn_count=func.max(QASession.turn_count - 1, 0), updated_at=QASession.updated_at)
    )
    await db.flush()
    return True


async def recent_ok_turns(
    db: AsyncSession,
    *,
    session_id: str,
    user_id: str,
    limit: int,
    before_turn_id: Optional[str] = None,
) -> List[QATurn]:
    """取最近 `limit` 条**成功**轮次（按时间升序返回，便于直接拼 `messages`）

    只取 `status='ok'`：失败轮次没有答案、中止轮次只有半截答案
    （计划 §4.4 —— 把半截答案当事实继承，比不给上下文更糟）。

    ## `before_turn_id`：只取**这一轮之前**的若干轮

    「重新生成」时上下文必须排除目标轮本身（否则模型看着自己上一版回答再答一遍）。
    这个过滤**必须留在 SQL 里**并走 `(created_at, rowid)` 游标：
    改造前是端点拿 Python 做 `t.created_at < retry_target.created_at`，
    而同一时钟刻度内两轮 `created_at` **逐字节相同** ⇒ 目标轮之前、但落在
    同一刻度的那些轮次被一起判成"不早于目标"而丢掉 —— 表现是"重新生成时
    前面几轮上下文凭空消失"，且只在快机器/快夹具上出现。

    ## 排序键

    `(created_at, rowid)`：时间序仍然是第一语义，`rowid` 作同一刻度的
    tiebreak（插入序，单调、与时钟分辨率无关）。见 `insert_seq()`。
    """
    if limit <= 0:
        return []
    stmt = select(QATurn).where(
        QATurn.session_id == session_id,
        QATurn.user_id == user_id,
        QATurn.status == TURN_STATUS_OK,
    )
    if before_turn_id:
        key = await _cursor_key(db, before_turn_id, session_id=session_id)
        if key is None:
            # 游标不在这个会话里：当作"没有更早的"，而不是悄悄返回最新一页
            return []
        cursor_at, cursor_seq = key
        stmt = stmt.where(
            or_(
                QATurn.created_at < cursor_at,
                and_(QATurn.created_at == cursor_at, insert_seq() < cursor_seq),
            )
        )
    stmt = stmt.order_by(QATurn.created_at.desc(), insert_seq().desc()).limit(int(limit))
    rows = (await db.execute(stmt)).scalars().all()
    return list(reversed(list(rows)))


async def persist_turn(
    *,
    user_id: str,
    session_id: str,
    surface: str,
    question: str,
    answer: Optional[str],
    status: str,
    error_code: Optional[str] = None,
    provider: Optional[str] = None,
    prompt_version: Optional[str] = None,
    retrieval_status: Optional[str] = None,
    retrieval_query: Optional[str] = None,
    sources: Optional[Sequence[Dict[str, Any]]] = None,
    context_turns: int = 0,
    source_span_start: Optional[int] = None,
    source_span_end: Optional[int] = None,
    source_hash: Optional[str] = None,
    latency_ms: Optional[int] = None,
    scope_note_ids: Optional[Sequence[str]] = None,
    citation_audit: Optional[Dict[str, Any]] = None,
) -> Optional[QATurn]:
    """把一轮问答落库（**打开自己的 DB 会话**，与请求生命周期解耦）

    ## 为什么在服务层而不是各端点各写一份（第二轮审计 NIT-1）

    两个 `ask/stream` 端点原本各有一个 `_persist_completed_turn`，逻辑几乎逐字相同，
    但**已经分叉**：`surface` 一处显式传、一处靠默认值 —— 而默认值 `global`
    会把笔记浮层的会话过滤掉，表现为"那一轮静默不落库"（上一轮真踩过）。
    收进这里之后 `surface` 是**必填关键字**，两个调用点都得说清自己是谁。

    ## 为什么不复用请求作用域的 session

    流式生成器可能比 `Depends(get_db)` 活得更久（客户端慢速读取、断开后仍在收尾）。
    独立 session 让"写历史"与"请求生命周期"解耦，这也是能安全处理 `CancelledError`
    的前提（取消时调用方用 `asyncio.shield` 包住本函数）。

    ## 失败只 warning

    历史是附加功能：写不进去不该让用户拿不到已经生成好的答案。
    `record_turn` 内部已 rollback，这里再兜一层异常。
    """
    from ..database import get_session_factory

    try:
        factory = get_session_factory()
        async with factory() as write_db:
            target = await get_or_create_session(write_db, user_id=user_id, session_id=session_id, surface=surface)
            if target is None:
                return None
            turn = await record_turn(
                write_db,
                user_id=user_id,
                session=target,
                question=question,
                answer=answer or None,
                status=status,
                error_code=error_code,
                provider=provider,
                prompt_version=prompt_version,
                retrieval_status=retrieval_status,
                retrieval_query=retrieval_query,
                sources=sources,
                context_turns=context_turns,
                source_span_start=source_span_start,
                source_span_end=source_span_end,
                source_hash=source_hash,
                latency_ms=latency_ms,
                scope_note_ids=scope_note_ids,
                citation_audit=citation_audit,
            )
            await write_db.commit()
            return turn
    except Exception as exc:  # noqa: BLE001 - 附加功能绝不打断回答
        logger.warning("问答历史落库失败（忽略继续）: %s: %s", type(exc).__name__, exc)
        return None


async def list_sessions(
    db: AsyncSession,
    *,
    user_id: str,
    page: int = 1,
    page_size: int = 20,
    keyword: Optional[str] = None,
    surface: Optional[str] = None,
    now: Optional[datetime] = None,
) -> tuple[List[QASession], int]:
    """列表（按 `updated_at` 倒序），返回 `(items, total)`

    `keyword` 同时匹配 `title` / `last_question` 与**该会话内任意轮次的问答正文**
    —— 用户记住的往往是"答案里的那句话"，只搜标题等于搜不到。
    """
    page = max(1, int(page))
    page_size = max(1, min(100, int(page_size)))

    stmt = select(QASession).where(
        QASession.user_id == user_id,
        QASession.deleted_at.is_(None),
    )
    if surface:
        stmt = stmt.where(QASession.surface == surface)
    if keyword:
        # LIKE 通配符必须转义（2026-11-13 审计 MINOR-3）：`keyword="%"` 或 `"_"`
        # 原本会命中**全部**会话（`%%` / `__`），用户看到"搜索像是失效了"；
        # 纯空白条 `strip()` 后同样是 `%%`，所以先判空。
        raw = keyword.strip()
        if not raw:
            keyword = None
        else:
            escaped = raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{escaped}%"
            # 子查询：该会话里有轮次命中 question/answer
            matched_ids = select(QATurn.session_id).where(
                QATurn.user_id == user_id,
                or_(
                    QATurn.question.ilike(like, escape="\\"),
                    QATurn.answer.ilike(like, escape="\\"),
                ),
            )
            stmt = stmt.where(
                or_(
                    QASession.title.ilike(like, escape="\\"),
                    QASession.last_question.ilike(like, escape="\\"),
                    QASession.id.in_(matched_ids),
                )
            )

    total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    # 列表是 **offset/limit 分页**，所以排序必须是**全序**：`updated_at` 会并列
    # （`record_turn` 用应用侧 `_now()` 写它，同一 15.6ms 刻度内的两个会话完全相同；
    # 从未追加过轮次的会话更是 `server_default` 的秒级值），并列时 offset 分页
    # 会跨页重复或漏行。tiebreak 同样用插入序 `rowid`（见 `insert_seq()`）。
    rows = (
        (
            await db.execute(
                stmt.order_by(QASession.updated_at.desc(), insert_seq().desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )
    return list(rows), int(total)


async def get_session_with_turns(
    db: AsyncSession,
    *,
    user_id: str,
    session_id: str,
    turns_limit: Optional[int] = None,
    before_turn_id: Optional[str] = None,
) -> Optional[tuple[QASession, List[QATurn]]]:
    """取会话 + 其轮次（升序）。别人的/已删的返回 `None`（端点转 404）

    `turns_limit` 给了就只取**最近**这么多轮（仍按升序返回）：会话没有自动切分，
    长会话可达上千轮，一次性载入会把内存与响应体都撑大（审计 MINOR-6）。
    实现方式是"倒序取 N 条再反转"，这样不会先扫全表再切片。
    """
    stmt = select(QASession).where(
        QASession.id == session_id,
        QASession.user_id == user_id,
        QASession.deleted_at.is_(None),
    )
    session = (await db.execute(stmt)).scalars().first()
    if session is None:
        return None
    # `superseded` 是「被重新生成替换掉」的旧轮（阶段 3）：留在库里可追溯，
    # 但用户不该在列表/详情里看到两份同样的问答。
    turn_stmt = select(QATurn).where(QATurn.session_id == session.id, QATurn.status != TURN_STATUS_SUPERSEDED)
    if before_turn_id:
        # 游标分页（阶段 2）：取这一轮**之前**的 N 轮。
        #
        # ⚠️ 游标键是 `(created_at, rowid)`，**不是** `(created_at, id)`（2026-11-23，M1）：
        # 本机 Windows 时钟粒度约 15.6ms，同一刻度内多轮 `created_at` **逐字节相同**，
        # 而 `id` 是随机 UUID ⇒ 按它比大小等于按随机数比大小，翻页会重复/漏行
        # （"加载更早"偶尔跳出一条已经看过的，偶尔一条都取不到）。
        # `rowid` 是插入序，单调且与时钟分辨率无关，见 `insert_seq()`。
        key = await _cursor_key(db, before_turn_id, session_id=session.id)
        if key is None:
            # 游标不在这个会话里：当作"没有更早的"，而不是悄悄返回最新一页
            # （后者会让前端点一次「加载更早」原地不动，看起来像 bug）。
            return session, []
        cursor_at, cursor_seq = key
        turn_stmt = turn_stmt.where(
            or_(
                QATurn.created_at < cursor_at,
                and_(QATurn.created_at == cursor_at, insert_seq() < cursor_seq),
            )
        )
    if turns_limit is not None and turns_limit > 0:
        recent = (
            (
                await db.execute(
                    turn_stmt.order_by(QATurn.created_at.desc(), insert_seq().desc()).limit(int(turns_limit))
                )
            )
            .scalars()
            .all()
        )
        turns = list(reversed(list(recent)))
        return session, turns
    turns = (await db.execute(turn_stmt.order_by(QATurn.created_at.asc(), insert_seq().asc()))).scalars().all()
    return session, list(turns)


async def soft_delete_session(
    db: AsyncSession,
    *,
    user_id: str,
    session_id: str,
    now: Optional[datetime] = None,
) -> bool:
    """软删（`deleted_at` 置当前时间）。返回是否真的删掉了一条"""
    stmt = select(QASession).where(
        QASession.id == session_id,
        QASession.user_id == user_id,
        QASession.deleted_at.is_(None),
    )
    session = (await db.execute(stmt)).scalars().first()
    if session is None:
        return False
    session.deleted_at = now or _now()
    await db.flush()
    return True


async def soft_delete_all_sessions(
    db: AsyncSession,
    *,
    user_id: str,
    surface: Optional[str] = None,
    now: Optional[datetime] = None,
) -> int:
    """清空该用户的全部会话（软删），返回行数 —— "清空全部问答历史"入口用

    ## 一条 `UPDATE` 而不是"全量加载 + 逐行赋值"（2026-11-13 审计 MINOR-7）

    原写法 `select(...).scalars().all()` 会把这个用户的**每个**会话都读进内存再改，
    并发 N 条 `UPDATE`，且每条都被 `BaseModel.updated_at` 的 `onupdate` 顺带刷新 ——
    在 SQLite 单写者下是一条很长的写事务，还会把"最后活跃时间"改成删除时间。
    改成单条 `UPDATE ... WHERE deleted_at IS NULL` 后：一次往返、行数取 `rowcount`、
    `updated_at` 也能显式沿用同一次赋值口径（这里刻意不写它 ——
    删除时间记在 `deleted_at` 上，`updated_at` 保留"最后一次真的聊过"的语义）。
    """
    compact = now or _now()
    # `surface` 必须能选（第三轮审计 M1）：抽屉只列 `surface=global`，而这里原来把
    # `surface=note` 的浮层会话一并软删 —— 确认框按 global 的条数问"全部 1 个"，
    # 实际却删了 2 个（多出的那个在界面上**没有任何入口**能看到）。
    # 不传仍是"真·全部"（运维/脚本用），但 UI 必须显式传自己那一维。
    stmt = update(QASession).where(QASession.user_id == user_id, QASession.deleted_at.is_(None))
    if surface:
        stmt = stmt.where(QASession.surface == surface)
    # `updated_at=self`（第三轮审计 m5）：这一列的语义是"最后一次真的聊过"，
    # 删除时刻记在 `deleted_at` 上；不显式写就会被 `onupdate=func.now()` 顶到删除那一刻。
    result = await db.execute(stmt.values(deleted_at=compact, updated_at=QASession.updated_at))
    await db.flush()
    return int(result.rowcount or 0)


# ---------------------------------------------------------------------------
# 保留期清理（Beat 任务调用，见 tasks/maintenance_tasks.py）
# ---------------------------------------------------------------------------


async def purge_soft_deleted(
    db: AsyncSession,
    *,
    grace_days: int = SOFT_DELETE_GRACE_DAYS,
    now: Optional[datetime] = None,
) -> int:
    """硬删"软删已超过宽限期"的会话（轮次由外键级联删除）

    宽限期存在的原因：删会话是**用户可见的破坏性动作**，留 30 天给"后悔"；
    而超过宽限期还留着，只是把敏感文本无限期留在库里。
    """
    cutoff = (now or _now()) - timedelta(days=max(0, int(grace_days)))
    # 一条 Core DELETE（2026-11-13 审计 MINOR-7）：原写法先把**全部**命中 id 读成
    # Python list 再拼 `IN (...)`。`IN` 的参数个数有驱动级上限（标准 SQLite 构建是
    # 32766），超了就整批失败，而任务只记 error 日志 —— 表现为"清理从此静默不生效"。
    # 轮次由外键 `ON DELETE CASCADE` 带走（`PRAGMA foreign_keys=ON`，已被用例钉住）。
    result = await db.execute(delete(QASession).where(QASession.deleted_at.is_not(None), QASession.deleted_at < cutoff))
    await db.flush()
    return int(result.rowcount or 0)


async def purge_expired_sessions(
    db: AsyncSession,
    *,
    retention_days: Optional[int] = None,
    now: Optional[datetime] = None,
) -> int:
    """硬删超过保留期的会话（含未软删的），返回行数

    `retention_days <= 0` 表示**永久保留**（与 `purge_old_calls` 同一口径）：
    删掉的是用户自己的对话，默认值必须保守，想永久留就配 0。
    """
    if retention_days is None:
        settings = get_settings()
        retention_days = int(getattr(settings, "qa_history_retention_days", 90) or 0)
    if retention_days <= 0:
        return 0
    cutoff = (now or _now()) - timedelta(days=int(retention_days))
    # 同上：一条 Core DELETE，不把 id 读进内存（审计 MINOR-7）。
    result = await db.execute(delete(QASession).where(QASession.updated_at < cutoff))
    await db.flush()
    return int(result.rowcount or 0)


async def strip_snippets_for_note(db: AsyncSession, *, note_id: str, user_id: Optional[str] = None) -> int:
    """笔记被 purge 后，清空历史里引用它的 `snippet`（保留 `chunk_id` 作墓碑）

    为什么不连轮次一起删：那是**用户自己的问与答**，不该因为笔记被删而消失；
    但片段是笔记正文的副本，笔记已经彻底删除时它必须跟着走（计划 §6.3）。
    """
    # `user_id` 过滤不是可选项的"优化"，而是**范围界定**（第二轮审计 §4 疑点 4）：
    # 引用这篇笔记的轮次只可能属于笔记的所有者。不加它，删一篇笔记就要扫
    # **全部用户**的全部轮次（`LIKE '%id%'` 走不了索引）；加了至少能先用
    # `ix_qa_turns_user_created` 把范围收窄到一个人。
    stmt = select(QATurn).where(
        QATurn.sources_json.is_not(None),
        QATurn.sources_json.like(f"%{note_id}%"),
    )
    if user_id is not None:
        stmt = stmt.where(QATurn.user_id == user_id)
    turns = (await db.execute(stmt)).scalars().all()
    changed = 0
    for turn in turns:
        try:
            items = json.loads(turn.sources_json or "[]")
        except (TypeError, ValueError):
            continue
        touched = False
        for item in items:
            if not isinstance(item, dict) or item.get("note_id") != note_id:
                continue
            # 两个键都清：检索层用 `relevant_text`，早期实现用 `snippet`
            for key in ("relevant_text", "snippet"):
                if item.get(key):
                    item[key] = ""
                    touched = True
        if touched:
            turn.sources_json = json.dumps(items, ensure_ascii=False)
            changed += 1
    if changed:
        await db.flush()
    return changed
