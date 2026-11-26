"""
嵌入模型异步任务模块

本模块将 BGE-M3 嵌入模型加载与向量搜索隔离到 Celery worker 进程中执行，
避免在 FastAPI 主进程中加载大模型导致段错误（0xC0000005）。

主要职责：
- 在 Celery worker 中加载 BGE-M3 模型并编码文本
- 在 Celery worker 中跨用户笔记 collection 执行向量搜索
- 通过模块级单例缓存模型实例，避免重复加载 ~2.2GB 模型
- 通过进程级 LRU 缓存避免重复编码相同文本

设计决策：
- 嵌入模型必须在 Celery worker 中加载，不在 FastAPI 主进程中加载
- 使用模块级单例 _embedding_service 缓存 EmbeddingService 实例
- 使用 functools.lru_cache(maxsize=1024) 缓存单条文本的编码结果，
  缓存键为 sha256(text)[:16]，减少内存占用并避免重复计算
- 任务使用 acks_late=True + task_reject_on_worker_lost=True 确保可靠性，
  worker 崩溃时任务会被重新投递
- Celery 任务为同步函数；`encode_text` **不需要**事件循环（只做模型加载与编码，
  不碰数据库）。`embed_cards` 例外 —— 它要把向量写回库，因此用
  `tasks/loop.py` 的 `task_loop` + `run_async`（与 `clean_tasks` 同一套）
"""

from __future__ import annotations

from typing import Any

import functools
import hashlib
import logging
from typing import Dict, List, Optional, Tuple


from .celery_app import celery_app
from .loop import run_async, task_loop
from ..config import get_settings

settings = get_settings()
logger = logging.getLogger(__name__)

# 每篇笔记在向量检索阶段取的候选块数。
# 旧值为 min(3, count)：一篇 300 页文档约 600 个 chunk，每篇笔记只捞 3 个，
# 原文级细节几乎不可能命中。改为按候选集召回后再由相似度地板过滤，
# 「召回广 + 过滤严」比「召回窄 + 不过滤」更接近正确做法。
_VECTOR_CANDIDATES_PER_NOTE = 8

# 模块级单例：缓存 EmbeddingService 实例
# 避免每次任务调用都重新加载 ~2.2GB 的 BGE-M3 模型
_embedding_service = None

# 哈希到原文的注册表，配合 lru_cache 使用
# lru_cache 以 text_hash 为键，需要通过注册表回查原文进行编码
_hash_to_text_registry: Dict[str, str] = {}

#: 注册表容量上限（2026-11 审计 04-R03）：此前只进不出，长跑 worker 的
#: 每次编码都让它缓慢膨胀。容量与 lru_cache(1024) 同量级并留余量；
#: 超限按插入序淘汰——被淘汰项只是丢缓存，不影响正确性。
_HASH_REGISTRY_MAX = 4096


def _register_text(text_hash: str, text: str) -> None:
    """把哈希→原文登记进注册表（有界：超限按插入序淘汰最旧项）"""
    if len(_hash_to_text_registry) >= _HASH_REGISTRY_MAX:
        _hash_to_text_registry.pop(next(iter(_hash_to_text_registry)))
    _hash_to_text_registry[text_hash] = text


def _get_embedding_service():
    """
    延迟初始化嵌入服务（模块级单例）

    首次调用时创建 EmbeddingService 实例并缓存到模块级变量，
    后续调用直接复用，避免重复加载模型。
    EmbeddingService 内部也会缓存 SentenceTransformer 模型实例。

    Returns:
        EmbeddingService: 嵌入服务实例
    """
    global _embedding_service
    if _embedding_service is None:
        # 延迟导入，避免在模块加载时就触发 sentence-transformers 依赖检查
        from ..services.embedding_service import EmbeddingService

        _embedding_service = EmbeddingService()
    return _embedding_service


@functools.lru_cache(maxsize=1024)
def _cached_encode(text_hash: str) -> Tuple[List[float]]:
    """
    以 sha256(text)[:16] 为键的缓存编码

    使用 functools.lru_cache 装饰器，进程级缓存最近 1024 条文本的编码结果。
    通过 text_hash 作为键，避免在缓存键中存储完整文本，减少内存占用。
    原文通过 _hash_to_text_registry 注册表回查。

    Args:
        text_hash: sha256(text)[:16] 的十六进制字符串

    Returns:
        Tuple[List[float]]: 单元素元组，包含嵌入向量
            （使用元组包装以确保可哈希和 lru_cache 兼容）

    Raises:
        KeyError: text_hash 未在注册表中注册时
    """
    text = _hash_to_text_registry.get(text_hash)
    if text is None:
        raise KeyError(f"未注册的文本哈希: {text_hash}")
    service = _get_embedding_service()
    embeddings = service.encode([text])
    return (embeddings[0],)


@celery_app.task(acks_late=True, task_reject_on_worker_lost=True)
def encode_text(texts: List[str]) -> List[List[float]]:
    """
    Celery 任务：将文本列表编码为嵌入向量列表

    在 Celery worker 进程中加载 BGE-M3 模型，避免在 FastAPI 主进程中
    加载导致段错误。使用进程级 LRU 缓存避免重复编码相同文本。

    任务配置：
    - acks_late=True：任务执行完成后才确认，避免 worker 崩溃时任务丢失
    - task_reject_on_worker_lost=True：worker 异常退出时重新投递任务

    Args:
        texts: 待编码的文本列表

    Returns:
        List[List[float]]: 嵌入向量列表，每个向量是一个浮点数列表，
            顺序与输入 texts 一致。编码失败的文本返回空列表。
    """
    if not texts:
        return []

    # 2026-11 审计 04-R02：未命中缓存的文本合并成**一次**批量 forward——
    # 此前逐条 encode，backfill 100 条就是 100 次单文本前向，
    # embedding_batch_size 的配置形同虚设（CPU 上批量对 500 字文本通常 2~4× 吞吐）。
    hashes: List[str] = []
    seen: Dict[str, List[float]] = {}
    misses: List[str] = []
    miss_hashes: List[str] = []
    for text in texts:
        text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        _register_text(text_hash, text)
        hashes.append(text_hash)
        try:
            embedding = _cached_encode(text_hash)
            seen[text_hash] = embedding[0]
        except Exception:
            misses.append(text)
            miss_hashes.append(text_hash)

    if misses:
        try:
            service = _get_embedding_service()
            batch_embeddings = service.encode(misses)
            if len(batch_embeddings) != len(misses):
                raise RuntimeError(f"批量编码返回 {len(batch_embeddings)} 条，输入 {len(misses)} 条")
            for text_hash, emb in zip(miss_hashes, batch_embeddings, strict=True):
                seen[text_hash] = emb or []
        except Exception as batch_err:
            logger.warning(f"批量编码失败，回退到逐条: {batch_err}")
            for text, text_hash in zip(misses, miss_hashes, strict=True):
                try:
                    service = _get_embedding_service()
                    emb = service.encode([text])
                    seen[text_hash] = emb[0] if emb else []
                except Exception as fallback_err:
                    logger.error(f"直接编码也失败: {fallback_err}")
                    seen[text_hash] = []

    return [seen[h] for h in hashes]


#: `embed_cards` 单批处理多少张卡。
#:
#: 为什么是 200 而不是全量：编码本身约 0.37 秒/张（实测 1181 张 275 秒），
#: 一次 200 张约 75 秒 —— 与 `MAX_CARDS_FOR_SUGGEST` 同量级，任务不会长到
#: 让 worker 看起来像卡死。调用方循环投递即可推进全量。
EMBED_CARDS_BATCH = 200


@celery_app.task(acks_late=True, task_reject_on_worker_lost=True)
def embed_cards(user_id: str, limit: int = EMBED_CARDS_BATCH) -> Dict[str, int]:
    """给**还没有向量**的卡片补向量并写回库（关系判定提速的前提）

    ## 为什么需要这个任务

    关系建议原本每次点击都现算向量：200 张 73 秒、全量 1181 张 275 秒，
    而 `POST /graph/suggest` 的 Celery `task.get` 超时是 180 秒 ——
    于是候选池被死死压在 200 张，**904 张卡片根本进不了候选池**
    （孤点 1061 张里占 85.2%）。

    把向量存进 `knowledge_cards.embedding` 之后，每次点击只做 numpy
    （1181² 余弦矩阵实测 10 ms），候选池才有可能放开到全量。

    ## 只处理 `has_embedding=False` 的行

    已嵌入的卡片**不重算** —— 嵌入模型换了要重算时，把 `has_embedding`
    置回 False（或按 `embedding_model` 过滤）另行处理，不在这个任务里做。
    重算全量是 275 秒，不该混进"补缺失"这条日常路径。

    ## 向量文本口径必须与 `graph_service._build_card_embedding_text` 一致

    否则库里存的向量与"现算"的向量不是同一个东西，相似度就没有可比性。
    这里**直接 import 那个函数**，不另写一份。

    Args:
        user_id: 用户 ID
        limit: 本批最多处理多少张（默认 200）

    Returns:
        dict: `{"scanned": 扫描到的待嵌入卡片数, "embedded": 实际写入数,
               "failed": 编码失败数, "remaining": 本批之后还剩多少}
    """
    from ..services.graph_service import _build_card_embedding_text

    with task_loop("embed_cards"):
        return run_async(_embed_cards_async(user_id, limit, _build_card_embedding_text))


async def _embed_cards_async(user_id: str, limit: int, build_text) -> Dict[str, int]:
    """`embed_cards` 的异步主体（要读写库，因此必须跑在任务事件循环里）"""
    from sqlalchemy import func, select, update

    from ..models.chunk import pack_vector
    from ..models.knowledge_card import KnowledgeCard
    from ..models.note import Note
    from .common import get_sync_session

    session_factory = get_sync_session()
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(KnowledgeCard.id, KnowledgeCard.title, KnowledgeCard.content)
                .where(
                    KnowledgeCard.user_id == user_id,
                    # 2026-11-15 第二轮审计 m1′：只看 has_embedding 时，降级写入的卡片
                    # 永远"已完成"，两种维度永久混存；模型不符也算待补。
                    _needs_embed_clause(
                        settings.embedding_model,
                        KnowledgeCard.has_embedding,
                        KnowledgeCard.embedding_model,
                    ),
                    Note.not_trashed(KnowledgeCard.note_id),
                )
                .order_by(KnowledgeCard.updated_at.desc())
                .limit(limit)
            )
        ).all()

        if not rows:
            return {"scanned": 0, "embedded": 0, "failed": 0, "remaining": 0}

        # 与 chunk 侧同一个守卫，且放在**编码之前**（审计 m1′/m2′）：
        # 降级态下卡片照写会把 512 维向量混进 1024 维库，检索时整批跳过；
        # 写到编码之后就是"白编码再丢掉"。
        model_name = _model_name()
        if model_name and model_name != settings.embedding_model:
            logger.warning(
                "嵌入模型已降级为 %s（配置 %s），本轮跳过 %d 张卡片（不编码、不写入）",
                model_name,
                settings.embedding_model,
                len(rows),
            )
            return {
                "scanned": 0,
                "embedded": 0,
                "failed": 0,
                "remaining": len(rows),
                "model": model_name,
                "skipped_reason": "fallback_model",
            }

        texts = [build_text(title, content) for _cid, title, content in rows]
        vectors = encode_text(texts)

        # M4（round4）：与 chunk 侧同一条护栏 —— 编码**前**取的 model_name 在冷 worker 上
        # 可能还是配置名（模型尚未加载），编码时才真正加载并降级。若此时照写，库里就是
        # "配置名 + 降级维度"，而且 `_pending_counts` 会认为模型相符 ⇒ **永不重算**。
        # 代价是浪费这一轮编码；换来的是不会留下永久错标。
        model_after = _model_name()
        if model_after and model_after != settings.embedding_model:
            logger.warning(
                "卡片编码后才确认模型降级为 %s（配置 %s），本轮丢弃 %d 张结果不写库",
                model_after,
                settings.embedding_model,
                len(rows),
            )
            return {
                "scanned": 0,
                "embedded": 0,
                "failed": 0,
                "remaining": len(rows),
                "model": model_after,
                "skipped_reason": "fallback_model",
            }

        embedded = failed = 0
        # strict=True：`encode_text` 保证一条文本一个向量，长度不等说明任务坏了，
        # 宁可让任务报错，也不能悄悄少写几张卡（那会让它们永远没有向量）
        for (card_id, _title, _content), vec in zip(rows, vectors, strict=True):
            if not vec:
                failed += 1
                continue
            await session.execute(
                update(KnowledgeCard)
                .where(KnowledgeCard.id == card_id)
                .values(
                    embedding=pack_vector(vec),
                    embedding_dim=len(vec),
                    embedding_model=model_name,
                    has_embedding=True,
                )
            )
            embedded += 1
        await session.commit()

        remaining = (
            await session.execute(
                select(func.count())
                .select_from(KnowledgeCard)
                .where(
                    _needs_embed_clause(
                        settings.embedding_model,
                        KnowledgeCard.has_embedding,
                        KnowledgeCard.embedding_model,
                    ),
                    Note.not_trashed(KnowledgeCard.note_id),
                )
            )
        ).scalar_one()

    logger.info(
        "embed_cards: user=%s 扫描 %d 张 → 写入 %d、失败 %d，剩余 %d",
        user_id,
        len(rows),
        embedded,
        failed,
        remaining,
    )
    return {
        "scanned": len(rows),
        "embedded": embedded,
        "failed": failed,
        "remaining": remaining,
    }


#: `embed_chunks` 单批处理多少条 chunk。
#:
#: 与 `EMBED_CARDS_BATCH` 取同一个量级的理由相同：编码约 0.37 秒/张（实测），
#: 一批 200 条约 75 秒 —— 任务不会长到让 worker 看起来像卡死。
#: 注意 chunk 的文本比卡片长（500 字上限 vs 卡片正文），所以实际会更慢一些。
EMBED_CHUNKS_BATCH = 200


@celery_app.task(acks_late=True, task_reject_on_worker_lost=True)
def embed_chunks(limit: int = EMBED_CHUNKS_BATCH) -> Dict[str, int]:
    """给**还没有向量**的 chunk 补向量并写回库（B2：自动补嵌入闭环）

    ## 为什么需要这个任务（而不是继续用脚本）

    这是 `docs/overhaul-plan.md` 附录 BN.3 里**仅有的两条「确实影响使用」**
    之一（丙-2）：清洗路径**刻意不写向量**（要加载 4.3GB 模型，不能放在
    高并发的用户路径里，见 `services/chunk_service.py:20-28`），
    而补嵌入此前**只有人工脚本** `scripts/embed_chunks.py`，
    且 `tasks/celery_app.py` 的 `beat_schedule` 里**没有**这个任务。

    后果是**用户侧看不见的降级**：新导入的笔记在有人手工跑脚本之前，
    问答**只能用 BM25**（换个说法/同义的问题答不出或答歪），
    而界面上只有 SSE 的 `meta.retrieval_status` 写着 `hybrid` ——
    `/ready` 的 `pending_embeddings` 是给运维看的探针，用户不会去读。
    实测真库 **210/818 chunk 无向量**。

    ## 与脚本的关系

    脚本 `scripts/embed_chunks.py` 仍是"没有 worker 时也能补"的入口，
    它的编码循环现在**复用这个任务**（同一份实现，不再是两份）。
    脚本的 `--check` / 内存安全线语义由它自己保留。

    ## 只处理 `has_embedding=False` 的行

    已嵌入的**不重算** —— 换模型要重算时把 `has_embedding` 置回 False
    另行处理（与 `embed_cards` 同一条口径）。

    ## 嵌入文本的口径（2026-11-23，任务 C）

    文本一律走 `services.chunk_service.build_chunk_embedding_text(heading_path, content)`，
    与 FTS 的 `grams` **同源**：

    - 开关 `chunk_embedding_include_heading` **默认关** ⇒ 返回 `content` 原文，
      与本次改动之前逐字节相同（今天是 1464 条向量、单一模型 `bge-m3`）；
    - 打开后才把章节路径拼进去。⚠️ 但"打开开关"**本身不会**让本任务重算旧行
      （`has_embedding` 仍是 True、"模型"也没变 ⇒ 不在待补集合里）：
      必须先跑 `scripts/index_chunks.py --no-carry-embeddings` —— 它重建 chunk 行，
      且**不**把旧向量搬回来，新行 `has_embedding=False`，本任务才看得见它们。
      `--no-carry-embeddings` 不能省：默认的向量保全按"正文逐字节相等"搬回旧向量，
      而本开关不改正文 ⇒ 旧向量会被当成合格向量留下来，向量侧永远停在旧口径。

    Args:
        limit: 本批最多处理多少条（默认 200）

    Returns:
        dict: `{"scanned": 扫描到的待嵌入数, "embedded": 实际写入数,
               "failed": 编码失败数, "remaining": 本批之后还剩多少,
               "model": 实际使用的模型名}`
    """
    with task_loop("embed_chunks"):
        return run_async(_embed_chunks_async(limit))


async def _embed_chunks_async(limit: int) -> Dict[str, int]:
    """`embed_chunks` 的异步主体（要读写库，因此必须跑在任务事件循环里）"""
    from sqlalchemy import func, select, update

    from ..models.chunk import Chunk, pack_vector
    from ..models.note import Note
    from ..services.chunk_service import build_chunk_embedding_text
    from .common import get_sync_session

    session_factory = get_sync_session()
    async with session_factory() as session:
        # 与 `_pending_counts` 同一判据：模型不符的也要重算
        expected_model = settings.embedding_model
        rows = (
            await session.execute(
                # 2026-11-23（任务 C）：`heading_path` 也要取出来 —— 嵌入文本的口径
                # 由 `build_chunk_embedding_text` 唯一定义（与 FTS 的 `grams` 同源）。
                # 此前这里只取 `content`，于是开关 `chunk_embedding_include_heading`
                # 打开时**只有倒排变了、向量没变** ⇒ 正是那个函数 docstring 警告的
                # "FTS 与向量分叉"（向量搜不到章节名、关键词搜得到，反之亦然）。
                select(Chunk.id, Chunk.content, Chunk.heading_path)
                .where(
                    # n3（round3）：「统一判据」原来只覆盖 7 处里的 4 处，这里仍内联复制
                    # `or_(...)` —— 下次改判据还会分叉。现在全部走同一个 helper。
                    _needs_embed_clause(expected_model, Chunk.has_embedding, Chunk.embedding_model),
                    # 与 _pending_counts 一致：回收站里的不算待补（审计 m6）
                    Chunk.note_id.notin_(
                        select(Note.id).where(
                            Note.user_id == Chunk.user_id,
                            Note.trashed_at.is_not(None),
                        )
                    ),
                )
                .order_by(Chunk.note_id, Chunk.index)
                .limit(limit)
            )
        ).all()

        if not rows:
            return {"scanned": 0, "embedded": 0, "failed": 0, "remaining": 0, "model": ""}

        # 先判模型再编码（2026-11-15 第二轮审计）：上一版是编码完再拒写，
        # 于是每 30 分钟白编码 100 条再丢掉。_model_name() 只读已加载的服务实例，
        # 不额外加载模型；降级态直接返回，一条都不编码。
        model_name = _model_name()
        if model_name and model_name != settings.embedding_model:
            logger.warning(
                "嵌入模型已降级为 %s（配置 %s），本轮跳过 %d 条待补（不编码、不写入）",
                model_name,
                settings.embedding_model,
                len(rows),
            )
            return {
                "scanned": 0,
                "embedded": 0,
                "failed": 0,
                "remaining": len(rows),
                "model": model_name,
                "skipped_reason": "fallback_model",
            }

        texts = [build_chunk_embedding_text(heading_path, content) for _cid, content, heading_path in rows]
        vectors = encode_text(texts)

        # 冷启动失明（2026-11-16 第三轮审计）：编码**前**取的 _model_name() 在模型尚未
        # 加载时返回配置名，守卫因此通过；编码时才加载、才发现是降级模型。若此时直接写库，
        # 就会得到"配置名 + 降级维度"这种最难查的组合。代价是浪费这一轮编码。
        model_after = _model_name()
        if model_after and model_after != settings.embedding_model:
            logger.warning(
                "编码后才确认模型降级为 %s（配置 %s），本轮丢弃 %d 条结果不写库",
                model_after,
                settings.embedding_model,
                len(rows),
            )
            return {
                "scanned": 0,
                "embedded": 0,
                "failed": 0,
                "remaining": len(rows),
                "model": model_after,
                "skipped_reason": "fallback_model",
            }

        # 降级态**拒写**（审计 blocker #2）：内存不足时 `EmbeddingService` 会从
        # bge-m3 降到 bge-small-zh（1024 → 512 维）。照写会让库里出现第二种维度，
        # 检索时整批跳过 —— 而且有上面那条判据之后会变成"每轮重写一遍"。
        # 这里的取舍：**宁可不补，也不要写进不同维度**（写错比不写更难发现）。
        if model_name and model_name != settings.embedding_model:
            logger.warning(
                "嵌入模型已降级为 %s（配置 %s），本轮拒绝写入以免产生混杂维度；请释放内存后重跑 backfill",
                model_name,
                settings.embedding_model,
            )
            return {
                "scanned": len(rows),
                "embedded": 0,
                "failed": 0,
                "remaining": len(rows),
                "model": model_name,
                "skipped_reason": "fallback_model",
            }

        embedded = failed = 0
        # strict=True：`encode_text` 保证一条文本一个向量，长度不等说明任务坏了，
        # 宁可让任务报错，也不能悄悄少写几条（那会让它们永远没有向量）
        for (chunk_id, _content, _heading_path), vec in zip(rows, vectors, strict=True):
            if not vec:
                failed += 1
                continue
            await session.execute(
                update(Chunk)
                .where(Chunk.id == chunk_id)
                .values(
                    embedding=pack_vector(vec),
                    embedding_model=model_name,
                    embedding_dim=len(vec),
                    has_embedding=True,
                )
            )
            embedded += 1
        await session.commit()

        # A4：与 _pending_counts 同源（原来这里是 has_embedding=False，
        # 全库模型不符时日志会写"剩余 0"而实际 897）
        remaining = (
            await session.execute(
                select(func.count())
                .select_from(Chunk)
                .where(
                    _needs_embed_clause(settings.embedding_model, Chunk.has_embedding, Chunk.embedding_model),
                    # A4 第三处（第三轮审计）：remaining 也要排除回收站，
                    # 否则与 _pending_counts 仍不同源，日志继续撒谎。
                    Chunk.note_id.notin_(
                        select(Note.id).where(Note.user_id == Chunk.user_id, Note.trashed_at.is_not(None))
                    ),
                )
            )
        ).scalar_one()

    logger.info(
        "embed_chunks: 扫描 %d 条 → 写入 %d、失败 %d，剩余 %d（模型 %s）",
        len(rows),
        embedded,
        failed,
        remaining,
        model_name,
    )
    return {
        "scanned": len(rows),
        "embedded": embedded,
        "failed": failed,
        "remaining": remaining,
        "model": model_name,
    }


#: `backfill_embeddings` 单轮最多处理多少条/张。
#:
#: 比单任务的批次小：这一轮是**周期任务**，只要每轮能清掉一批、
#: 且不会长时间占住 worker 就够了。剩下的下一轮继续。
BACKFILL_ROUND_LIMIT = 100


@celery_app.task(acks_late=True, task_reject_on_worker_lost=True)
def backfill_embeddings(limit: int = BACKFILL_ROUND_LIMIT) -> Dict[str, object]:
    """周期性地把"缺向量"的 chunk 与卡片补齐（B2）

    ## 为什么是一个编排任务，而不是两条 Beat 项

    两条 Beat 项会在**两个 worker 进程**里各加载一次 4.3GB 的嵌入模型
    （`_embedding_service` 是**进程内**单例）。一条编排任务串行调用两者，
    模型只加载一次 —— 这是本项目"资源约束"下唯一合理的选择
    （见 `AGENTS.md` §3：嵌入模型必须隔离在异步 worker 进程）。

    ## 为什么先 chunk 后卡片

    chunk 是**检索通道**（问答/原文回跳），卡片是**关系判定通道**。
    前者影响用户每一次提问，后者只影响图谱建议的候选池。
    一轮做不完时，先把影响面大的那条做完。

    ## 空转保护

    两条都没有待办时**一次数据库查询都不发**（先各查一次计数），
    且不加载模型 —— 周期任务最常见的情况就是"没有活干"，
    那种情况下不该让 worker 去读 4.3GB 权重。

    Args:
        limit: 每一类本轮最多处理多少（默认 100）

    Returns:
        dict: `{"chunks": {...}, "cards": {...}}`，各自是子任务的结果字典；
              没有活干时是 `{"chunks": {"skipped": true}, "cards": {"skipped": true}}`
    """
    with task_loop("backfill_embeddings"):
        return run_async(_backfill_embeddings_async(limit))


def _needs_embed_clause(model: Any, has_embedding: Any, embedding_model: Any):
    """「这一行需要（重新）算向量」的统一判据

    2026-11-15 第二轮审计 m1′/m2′：这条判据原来散在三处，口径各不相同 ——
    改了一处、漏了另两处，于是日志里的 `remaining` 与新判据说的不是一件事
    （全库 `has_embedding=1` 但模型不符时，日志写"剩余 0"，实际待补 897）。

    统一为：没算过 **或** 算过的模型与当前配置不一致。
    调用方负责再叠加"排除回收站"（各表关联方式不同）。
    """
    from sqlalchemy import or_ as _or

    return _or(
        has_embedding.is_(False),
        embedding_model.is_(None),
        embedding_model != model,
    )


async def _pending_counts() -> Dict[str, int]:
    """两类待补数量（chunk 全库、卡片按用户）"""
    from sqlalchemy import func, select

    from ..models.chunk import Chunk
    from ..models.knowledge_card import KnowledgeCard
    from ..models.note import Note
    from .common import get_sync_session

    session_factory = get_sync_session()
    async with session_factory() as session:
        # 2026-11-15（审计 blocker #2）：**模型不符也算待补**。
        # 只看 `has_embedding` 时，"512 维但 has_embedding=1"的行永远不会被重算，
        # 库里两种维度永久混存，检索每次整批跳过其中一种。
        expected_model = settings.embedding_model
        needs_embed = _needs_embed_clause(expected_model, Chunk.has_embedding, Chunk.embedding_model)
        # 回收站笔记的 chunk 不算待补（2026-11-15 审计 m6）：卡片计数已排除，
        # chunk 这边没有 —— 结果是持续给已删除内容算向量，纯浪费算力。
        in_trash = select(Note.id).where(Note.user_id == Chunk.user_id, Note.trashed_at.is_not(None))
        chunks = (
            await session.execute(
                select(func.count()).select_from(Chunk).where(needs_embed, Chunk.note_id.notin_(in_trash))
            )
        ).scalar_one()
        cards = (
            await session.execute(
                select(func.count())
                .select_from(KnowledgeCard)
                .where(
                    # 2026-11-16 第三轮审计：这里原来只看 has_embedding，
                    # 于是周期任务在**门口**就被判"无待补 ⇒ skipped"，
                    # A3 的降级守卫与新判据永远跑不到（实测编码 0 次）。
                    _needs_embed_clause(
                        expected_model,
                        KnowledgeCard.has_embedding,
                        KnowledgeCard.embedding_model,
                    ),
                    Note.not_trashed(KnowledgeCard.note_id),
                )
            )
        ).scalar_one()
    return {"chunks": int(chunks), "cards": int(cards)}


async def _card_user_ids() -> List[str]:
    """有"待补向量的卡片"的用户 ID 列表（`embed_cards` 是 per-user 的）"""
    from sqlalchemy import distinct, select

    from ..models.knowledge_card import KnowledgeCard
    from ..models.note import Note
    from .common import get_sync_session

    session_factory = get_sync_session()
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(distinct(KnowledgeCard.user_id)).where(
                        # 同上（第三轮审计）：门也要用统一判据
                        _needs_embed_clause(
                            settings.embedding_model,
                            KnowledgeCard.has_embedding,
                            KnowledgeCard.embedding_model,
                        ),
                        Note.not_trashed(KnowledgeCard.note_id),
                    )
                )
            )
            .scalars()
            .all()
        )
    return [uid for uid in rows if uid]


async def _backfill_embeddings_async(limit: int) -> Dict[str, object]:
    result: Dict[str, object] = {}

    pending = await _pending_counts()

    # 空转保护：两条都没有待办 ⇒ 不加载模型、不再查库
    if pending["chunks"] == 0 and pending["cards"] == 0:
        logger.debug("backfill_embeddings: 无待补内容，跳过")
        return {"chunks": {"skipped": True}, "cards": {"skipped": True}}

    # 先 chunk（影响面大），再卡片
    if pending["chunks"] > 0:
        result["chunks"] = await _embed_chunks_async(limit)
    else:
        result["chunks"] = {"skipped": True}

    if pending["cards"] > 0:
        from ..services.graph_service import _build_card_embedding_text

        per_user: List[Dict[str, int]] = []
        for uid in await _card_user_ids():
            per_user.append(await _embed_cards_async(uid, limit, _build_card_embedding_text))
            # 一轮里每个用户最多处理 limit 张，避免用户多时单轮过长
        result["cards"] = {
            "users": len(per_user),
            "embedded": sum(u["embedded"] for u in per_user),
            "failed": sum(u["failed"] for u in per_user),
            "remaining": sum(u["remaining"] for u in per_user),
        }
    else:
        result["cards"] = {"skipped": True}

    logger.info("backfill_embeddings: 待补 chunk=%d 卡片=%d → %s", pending["chunks"], pending["cards"], result)
    return result


def _model_name() -> Optional[str]:
    """**实际加载的**嵌入模型名（写进 `embedding_model` 列）

    ⚠️ 必须用 `loaded_model_name` 而不是 `settings.embedding_model` ——
    `EmbeddingService` 在**可用内存不足时会自动降级**
    （`embedding_service.py:66` 的 `_pick_embedding_model_name`：主模型
    `BAAI/bge-m3`（1024 维）→ 降级 `BAAI/bge-small-zh-v1.5`（512 维））。
    这个降级不是理论情况 —— 本机跑端到端验证时**真的触发了**
    （"可用内存不足（2.5GB < 4.0GB）"）。

    第一次实现取的是 `getattr(service, "model_name", None) or settings.embedding_model`，
    而 `EmbeddingService` 根本没有 `model_name` 这个属性（只有 `_model_name` 与
    属性 `loaded_model_name`），于是**每一行都写成了配置值** —— 库里 512 维的向量
    被标成 `BAAI/bge-m3`。这一列存在的意义就是"将来按模型重算"，
    记错等于把它废掉。
    """
    service = _get_embedding_service()
    return getattr(service, "loaded_model_name", None) or settings.embedding_model
