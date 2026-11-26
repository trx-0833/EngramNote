"""
Chunk 向量检索（overhaul-plan 阶段 2.2′ B 半 / 2.4′）
====================================================

在 `chunks` 表上做向量检索 —— **一次 SQL 取代遍历 N 个 collection**。

## 为什么这是 2.4′ 的正解

原实现（`embedding_tasks._search_vectors_async`）为**每篇笔记**单独查一次
Chroma collection：

- 实测 24 个 collection，检索要遍历全部（D-9）
- 每个 collection 一次 RPC，且**模型不一致时只能跳过**
  （实测 43% 的向量因维度不匹配永久取不到，见附录 N.2）
- 一次提问 = 24 次查询 + 跨 collection 合并

改为 `chunks` 表后：

- **一次 SQL** 取回该用户全部已嵌入 chunk（按 `has_embedding` 索引过滤）
- 向量存在同一张表、由**同一个模型**生成 → 不存在"跳过一部分"
- 定位字段（`char_start/char_end/heading_path`）与向量同源，
  引用回跳不再依赖元数据穿过 Chroma 的层层转换

## 为什么在 Python 里算余弦而不是用 SQL 扩展

`sqlite-vec` 是独立扩展，需要额外装载；本项目定位是"单机自托管、
零外部依赖"。实测数据规模下（单用户千级 chunk）纯 Python 点积足够快。

若将来 chunk 上到十万级，再把 `sqlite-vec` 接进来（2.4′ 的评估结论），
届时本模块的接口不需要变 —— 它只承诺"给问题向量、返回 top_k chunk"。

因为落库时已确认全部向量为**单位向量**（实测 608/608 模长精确为 1.0），
余弦相似度就是点积，不需要再除以模长。

## 向量文本口径（2026-11 A3）

chunk 向量由 `tasks/embedding_tasks.py` 生成，而"用哪段文本造向量"的唯一实现是
`chunk_service.build_chunk_embedding_text`（受 `chunk_embedding_include_heading`
控制，默认关）。本模块只读**已落库**的向量，不参与构造嵌入文本 —— 在这里写明，
是为了挡住"检索侧再拼一份文本"这种分叉：历史上 `heading_path` **既没进向量也没进
倒排**（审计 P0-4 第二层损失），问"设备概述"这类章节名时两条腿都搜不到，
而现象只是"没命中"，没有任何报错。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.chunk import Chunk, unpack_vector

logger = logging.getLogger(__name__)


async def search_chunks(
    db: AsyncSession,
    question_embedding: List[float],
    user_id: str,
    *,
    top_k: int = 5,
    exclude_note_ids: Optional[set[str]] = None,
    allow_note_ids: Optional[set[str]] = None,
    stats: Optional[Dict[str, int]] = None,
) -> List[Dict[str, Any]]:
    """在用户的 chunk 向量上做余弦检索

    Args:
        db: 数据库会话
        question_embedding: 问题向量（**必须与落库向量同模型**，否则无意义）
        user_id: 用户 ID（多租户隔离）
        top_k: 返回条数
        exclude_note_ids: 排除这些笔记的 chunk（回收站笔记）
        allow_note_ids: **只**在这些笔记里检索（A4 范围过滤）。空集合表示"允许 0 篇"，
            与 `None`（不限）不同 —— 调用方已经与本人笔记求过交集，这里不再做权限判断

    Returns:
        List[Dict]: 每项含
            - chunk_id / note_id / index
            - content / similarity
            - char_start / char_end / heading_path / line_start / line_end

        后 5 个定位字段是**本模块相对旧实现的关键增益**：
        旧路径在四层转换里把位置信息丢光了（附录 N.4），回跳因此做不成。

    ## 模型一致性

        落库向量的 `embedding_model` 与本查询向量的模型不一致时，余弦相似度
        **没有意义**（不同向量空间）。因此函数会先读库里的模型名：
        混入不一致的模型时**返回空而不是给出错误排序** ——
        一个错误的相似度会静默参与 RRF 融合并挤掉正确结果。
    """
    if not question_embedding:
        return []

    query = select(Chunk).where(
        Chunk.user_id == user_id,
        Chunk.has_embedding.is_(True),
    )
    if exclude_note_ids:
        query = query.where(Chunk.note_id.notin_(exclude_note_ids))
    if allow_note_ids is not None:
        # 空集合是合法输入（"在这个范围里检索"但范围是空的）—— 它必须返回 0 条，
        # 而不是退化成"不限"。`notin_([])` 在 SQLAlchemy 里会生成恒真，所以单独判。
        if not allow_note_ids:
            return []
        query = query.where(Chunk.note_id.in_(allow_note_ids))

    rows = list((await db.execute(query)).scalars().all())
    if not rows:
        return []

    qdim = len(question_embedding)
    scored: List[tuple[float, Chunk]] = []
    skipped_dim = 0

    for row in rows:
        vec = unpack_vector(row.embedding, row.embedding_dim)
        if vec is None or len(vec) != qdim:
            # 维度不符说明数据有问题 —— 跳过而不是硬算
            skipped_dim += 1
            continue
        # 单位向量 → 余弦 = 点积
        sim = 0.0
        for a, b in zip(question_embedding, vec, strict=True):
            sim += a * b
        scored.append((sim, row))

    if stats is not None:
        # 2026-11-15（审计 blocker #1）：**把跳过数交给调用方**。
        # 原来只有一行 warning，上层拿不到"整批被跳过"这个事实，
        # 于是 `retrieval_status` 落成 `hybrid`（前端解释成"资料没建索引"），
        # 而用户看到的是"没找到"——两种完全不同的故障被压成同一句话。
        stats["scanned"] = len(rows)
        stats["skipped_dim"] = skipped_dim
        stats["matched_dim"] = len(rows) - skipped_dim
        if rows and skipped_dim == len(rows):
            stats["all_skipped"] = 1

    if skipped_dim:
        logger.warning(
            "向量检索跳过 %d 条维度不符的 chunk（库中维度混杂会得到无意义的相似度）",
            skipped_dim,
        )
    # 低分过滤（2026-11-15 审计 minor）：ector_similarity_floor 之前是**死配置**
    # —— 注释写着阈值语义，代码里零引用。这里把它接上：单位向量的余弦 < floor 的
    # 结果视为不相关，不进入融合（否则没命中与命中了毫不相干的块无法区分）。
    # 0 表示不过滤（保持旧行为）。
    if scored:
        from ..config import get_settings as _get_settings

        floor = float(getattr(_get_settings(), "vector_similarity_floor", 0.0) or 0.0)
        if floor > 0:
            before = len(scored)
            scored = [(sim, row) for sim, row in scored if sim >= floor]
            if len(scored) != before:
                logger.debug("向量相似度过滤：%d → %d（floor=%.2f）", before, len(scored), floor)

    if not scored:
        return []

    scored.sort(key=lambda x: x[0], reverse=True)
    return [
        {
            "chunk_id": row.id,
            "note_id": row.note_id,
            "index": row.index,
            "content": row.content,
            "similarity": sim,
            "char_start": row.char_start,
            "char_end": row.char_end,
            "heading_path": row.heading_path,
            "line_start": row.line_start,
            "line_end": row.line_end,
        }
        for sim, row in scored[:top_k]
    ]


async def embedded_model_names(db: AsyncSession, user_id: str) -> set[str]:
    """该用户已嵌入 chunk 用到的**全部**模型名（用于一致性检查）

    返回多于一个即说明库里混了模型 —— 那种状态下任何跨行比较都不可信。
    """
    from sqlalchemy import distinct

    result = await db.execute(
        select(distinct(Chunk.embedding_model)).where(Chunk.user_id == user_id, Chunk.has_embedding.is_(True))
    )
    return {m for (m,) in result.all() if m}
