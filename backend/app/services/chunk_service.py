"""
Chunk 索引服务（overhaul-plan 阶段 2.2′ / 2.3）
==============================================

把一篇笔记的 Markdown 切成 chunk 并落库，使"检索单元"保持与原文同步。

## 为什么必须是服务、并由清洗流程调用

`chunks` 表是**派生数据**：它由 `notes` 的 Markdown 算出。派生数据最容易
出现的失效方式是"原文变了、索引没重建"—— 这正是 A-18
（"用户编辑笔记后向量永久陈旧"）那一类缺陷。

先前只有 `scripts/index_chunks.py` 一个手动入口。手动入口意味着：
**新笔记清洗完成后不会进索引**，直到有人记得去跑脚本。
结果是"新上传的资料问不出来"，而用户完全不知道原因。

因此把逻辑收进服务，由 `clean_tasks` 在清洗完成后直接调用。
脚本退化为它的薄 CLI 外壳。

## 与向量嵌入的分工

本服务只负责**文本与定位信息**（A 半），不写向量（B 半，需加载 4.3GB 模型，
不能放在清洗流程里同步做）。`has_embedding=False` 的行需由
`scripts/embed_chunks.py` 补嵌入。

这个分工是有意的：清洗任务是高并发的用户路径，嵌入是一次性的重量级操作。
`_get_user_chunks` 只取 `has_embedding=True` 的行，因此未嵌入的新笔记
暂时只被 BM25 通道检索到 —— **降级可用，而不是完全查不到**。

## 可检索文本的口径（2026-11 A3）

"这一段 chunk 应该用哪段文本去建向量 / 建倒排"有一处**唯一**定义：
`build_chunk_embedding_text`。默认口径是**纯正文**（与历史数据一致），
章节路径只在开关 `chunk_embedding_include_heading` 打开后才拼进来。
那个开关是**数据开关**（打开后必须重跑索引与嵌入脚本才会生效），
不是"改一下配置立刻变聪明"的调参项 —— 详见函数自身的 docstring。
"""

from __future__ import annotations

import dataclasses
import hashlib
import logging
from typing import Any, Dict, List, Optional

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.chunk import Chunk

logger = logging.getLogger(__name__)


def chunk_embedding_includes_heading() -> bool:
    """是否把章节路径拼进 chunk 的**可检索文本**（向量嵌入 + FTS 倒排）

    ## 为什么是开关，且默认关

    打开它改的不是"代码行为"而是**数据**：`chunks.grams`（FTS5 倒排）与 chunk
    向量都会随之改变，必须按顺序跑
    `scripts/index_chunks.py --no-carry-embeddings` **再**跑
    `scripts/embed_chunks.py`（**1464 条向量全部重算**）才会生效；
    不重跑就打开开关，库里仍是旧值 —— 开关看起来生效了，实际什么都没变。

    ⚠️ `--no-carry-embeddings` **不能省**：默认的向量保全按"正文逐字节相等"把旧向量
    搬回新行（`scripts/index_chunks.py::_carry_embeddings`），而本开关只改 `grams` 与
    嵌入文本、**不改 `content`** ⇒ 旧向量会被当成合格向量搬回来、`has_embedding=1`
    且模型没变 ⇒ `embed_chunks.py` 一条都不会重算，库里永久停在"倒排含标题、
    向量不含"。那正是本模块 docstring 警告的分叉，而且**不会报错**。

    两侧都已接上（2026-11-23 任务 C）：倒排在 `index_note_chunks` 里走本模块的
    `build_chunk_embedding_text`，向量在 `tasks/embedding_tasks._embed_chunks_async`
    里走**同一个**函数 —— 此前向量侧只取 `content`，打开开关会造出"倒排含标题、
    向量不含"的分叉（正是本模块 docstring 警告的那种无法解释的检索行为）。

    默认关 = 现有库里的产物（以及 `to_bigrams(content)` 的逐字节输出）不变。
    这是数据动作，是否执行由 lead 单独决定（2026-11 审计 §6.2 A3 第 3 条）。

    ## 为什么要准备这条路

    审计 P0-4 的第二层损失：`heading_path` **既没进向量也没进倒排**
    （嵌入只取 `Chunk.content`，`grams` 只由 `content` 生成），于是问「设备概述」
    这类**章节名**时两条腿都搜不到 —— 章节标题不在任何 chunk 正文里。
    卡片路早就这么做（`embedding_tasks:278` 的 `build_text(title, content)`），
    chunk 路是对齐它，不是发明新口径。

    ## 配置项从哪来

    读 `settings.chunk_embedding_include_heading`，缺省 **False**。用 `getattr` 而不是
    属性直取：该字段需要由配置层（`app/config.py`，**不属本模块所有**）新增，
    未登记时按"关"处理，行为与本改动之前完全一致。
    """
    from ..config import get_settings

    return bool(getattr(get_settings(), "chunk_embedding_include_heading", False))


def build_chunk_embedding_text(heading_path: Optional[str], content: str) -> str:
    """chunk 的**嵌入 / 倒排**文本口径（唯一定义处）

    ## 为什么只留一处

    索引侧（`tasks/embedding_tasks.py` 造向量）与倒排侧（本模块造 `grams`）必须用
    **同一段文本**：口径分叉过一次就会得到"向量搜得到、关键词搜不到"这种无法解释的
    检索行为，而它不会报错。因此两边都调用本函数，而不是各拼一份。

    ## 返回值

    Args:
        heading_path: 该 chunk 的章节路径（`chunks.heading_path`，可能为 None）
        content: chunk 正文（`chunks.content`，**不含**标题）

    Returns:
        - 开关关（默认）：`content` 原样返回 —— 与改动之前**逐字节相同**
        - 开关开且有章节路径：``章节路径 + 换行 + content``
        - 开关开但无章节路径：仍返回 `content`（不造"未知章节"这种伪词，
          否则每条无章节的 chunk 都会共享同一个可检索词，凭空制造假命中）

    ⚠️ 打开开关后必须按顺序重跑 `scripts/index_chunks.py --no-carry-embeddings`
    与 `scripts/embed_chunks.py`，否则库里 1464 条向量与全部 `grams` 仍是旧口径
    （见 `chunk_embedding_includes_heading` 的说明 —— 尤其"为什么不能省
    `--no-carry-embeddings`"）。
    """
    text_value = content or ""
    if not chunk_embedding_includes_heading():
        return text_value
    heading = (heading_path or "").strip()
    if not heading:
        return text_value
    return f"{heading}\n{text_value}"


# ---------------------------------------------------------------------------
# 分块粒度：按笔记持久化（2026-11-23 主人批准）
# ---------------------------------------------------------------------------


#: `notes.metadata_` 里存"这篇当初按多大切块"的键名。
CHUNK_SIZE_METADATA_KEY = "chunk_size"

#: 库里真实出现过的粒度取值（500 = `settings.chunk_size` 的默认值；800 = 8 篇存量笔记）。
#:
#: ⚠️ `scripts/index_chunks.py:116` 有一份同名常量的副本 —— 那个文件本轮不在我的
#: 独占名单内（"只读诊断"），因此**未动**。两处必须同值：否则会出现"脚本按 800
#: 沿用、清洗流程按 500 重建"的分叉，而分叉的形态正是"向量全废且不报错"。
KNOWN_CHUNK_SIZES: tuple[int, ...] = (500, 800)


@dataclasses.dataclass(frozen=True)
class ChunkSizeDecision:
    """一篇笔记"这次该按多大切块"的判定结果（**带依据**）

    回填脚本要"打印每篇的推断依据"、清洗流程要把它写进日志 ——
    两者都需要知道"这个数字是怎么来的"，所以依据与数字**一起返回**，
    而不是让调用方自己再猜一遍。
    """

    size: int
    #: `stamp` = 用了持久化的戳；`inferred` = 无戳、从现存行反推；`default` = 无戳无证据 ⇒ settings
    basis: str
    #: 给人看的一句话依据（进日志 / 回填打印）
    detail: str


def _as_positive_int(raw: Any) -> Optional[int]:
    """宽松地读一个正整数（JSON 里可能是 int，也可能是 '800' 这种字符串）"""
    if isinstance(raw, bool):  # bool 是 int 的子类，先排掉
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str) and raw.strip().isdigit():
        value = int(raw.strip())
        return value if value > 0 else None
    return None


def stamped_chunk_size(metadata_: Optional[Dict[str, Any]]) -> Optional[int]:
    """读这篇笔记持久化的分块粒度；没有戳（或戳非法）返回 None

    ## 为什么戳放在 `notes.metadata_` 而不是新列

    1. **不用改库结构**：真库 53 篇 + 每个 worker/测试临时库都由 `create_all` 建。
       新列要同时改模型、`_migrate_sqlite` 的 ALTER 与 `create_all` 两路 DDL，
       而项目自己已经踩过"`create_all` 与迁移两路默认值不一致"（审计 D-09/B7）。
       这里要存的是**溯源信息**，不值得为它引入一条新的 schema 双路径。
    2. **有先例且合并语义已就位**：同一张表的 `clean_rules_version`（C2）就走
       `metadata_`，而 `tasks/common.py:update_note_status` 对 `metadata_` 做的是
       **字段级合并**（`merged.update(value)`），所以清洗流程每次重写 metadata 时
       不会把这个键抹掉。已核对全仓写点（`api/cleaning.py:163`、
       `api/upload.py:492`、`convert_tasks.py:82`、`understand_tasks.py:253`）
       全是"复制后改键"，没有整包替换的写法。
    3. **语义相符**：它是"这篇产物是怎么切出来的"的产地信息，与
       `clean_stats`/`copy_stats`/`total_chunks` 同类；今天没有任何按粒度筛选/
       统计的查询需求（真需要时再加列不迟，先有数据后有列比反过来安全）。

    ## ⚠️ 没有戳时的默认值 = **settings**，这对那 8 篇等于"仍会回退"

    单靠"无戳 ⇒ 500"这一条，8 篇 800 粒度的笔记在第一次重新清洗时仍会退回 500
    （正是要修的那个 bug）。因此有**两道**防线：

    - **回填**（`scripts/backfill_chunk_size_stamp.py`）：按 `chunks` 反推
      （`max(char_count) > 500` ⇒ 当初是 800）给存量笔记打戳，一次性把
      "无戳"状态清掉；
    - **反推兜底**（`resolve_chunk_size` 的第 2 条判据）：即使某篇漏了回填，
      只要它**现存行**里有 `char_count > default`，就说明当初的 limit 不可能
      是 default（limit 是硬上限），此时按更粗的一档走并**打戳**，不会缩小。

    两道防线的取舍：回填负责"把状态改对"，反推负责"即使状态没改对也不自伤"。
    """
    return _as_positive_int((metadata_ or {}).get(CHUNK_SIZE_METADATA_KEY))


def coarser_chunk_size(default: int, observed_max: int = 0) -> int:
    """比 `default` 更粗的那一档粒度（推断用）

    Args:
        default: `settings.chunk_size`
        observed_max: 现存行里最大的 `char_count`

    Returns:
        最小的、比 `max(default, observed_max)` 更大的已知粒度；
        已知粒度里没有更大的（例如 default 已经被配成 1000）时返回观测值本身 ——
        **绝不返回比观测值更小的数**，否则"推断"本身就成了新的缩小动作。
    """
    bigger = [size for size in KNOWN_CHUNK_SIZES if size > max(default, observed_max)]
    if bigger:
        return min(bigger)
    return max(default, observed_max)


def resolve_chunk_size(
    metadata_: Optional[Dict[str, Any]],
    *,
    default: int,
    max_existing_char_count: Optional[int] = None,
) -> ChunkSizeDecision:
    """判定"这篇笔记这次该按多大切块"（戳优先，无戳才用 settings）

    判据顺序（前一条命中即返回，全是硬证据，不猜）：

    1. **有戳且合法** ⇒ 用戳。它是"这篇当初就是这么切的"的唯一直接证据。
    2. **无戳，但现存行里有 `char_count > default`** ⇒ 当初的 limit 不可能是
       `default`（limit 是硬上限）⇒ 按 `coarser_chunk_size` 走，并在调用方打戳。
       这一条是**反推兜底**：即使回填没跑过，也不会把 800 的笔记悄悄改成 500。
    3. **都没有** ⇒ `default`（= `settings.chunk_size`）。新笔记、薄笔记、
       历史 500 笔记都落在这里，行为与本改动之前**逐字节一致**。

    Args:
        metadata_: `notes.metadata_`（可能为 None / 不含该键）
        default: `settings.chunk_size`
        max_existing_char_count: 该篇现存 chunk 的最大 `char_count`
            （None / 0 = 没有现存行，跳过第 2 条）

    Returns:
        `ChunkSizeDecision`（粒度 + 依据 + 依据的人读说明）
    """
    stamped = stamped_chunk_size(metadata_)
    if stamped is not None:
        return ChunkSizeDecision(
            size=stamped,
            basis="stamp",
            detail=f"沿用持久化粒度 {stamped}",
        )
    observed = int(max_existing_char_count or 0)
    if observed > default:
        inferred = coarser_chunk_size(default, observed)
        return ChunkSizeDecision(
            size=inferred,
            basis="inferred",
            detail=(f"无戳；现存行最大 char_count={observed} > default={default}（limit 是硬上限）⇒ 反推为 {inferred}"),
        )
    return ChunkSizeDecision(
        size=default,
        basis="default",
        detail=f"无戳且无更大块证据（max char_count={observed}）⇒ 用 settings={default}",
    )


def stamp_metadata(metadata_: Optional[Dict[str, Any]], size: int) -> Dict[str, Any]:
    """返回**带戳**的 metadata 副本（不改入参）

    调用方用它落库。返回副本而不是原地改：`metadata_` 是 SQLAlchemy 的 JSON 列，
    原地改不会触发变更检测（全仓已有两处为此显式 `dict(...)` 的注释）。
    """
    merged = dict(metadata_ or {})
    merged[CHUNK_SIZE_METADATA_KEY] = int(size)
    return merged


async def note_max_char_count(db: AsyncSession, note_id: str) -> int:
    """该篇现存 chunk 的最大 `char_count`（0 = 一行都没有）

    只取一列一行的聚合，代价可以忽略；`resolve_chunk_size` 的第 2 条判据靠它。
    """
    from sqlalchemy import func

    value = (await db.execute(select(func.max(Chunk.char_count)).where(Chunk.note_id == note_id))).scalar()
    return int(value or 0)


def chunk_hash(chunks: List[Dict[str, Any]], source_path: Optional[str]) -> str:
    """整篇的分块指纹（内容 + 来源对象名 + 定位区间 [+ 可检索文本口径]）

    必须覆盖来源对象名：`clean_md_path` 从 original 换成 clean 副本时，
    内容可能碰巧相同，但偏移的**参照物**变了。也必须覆盖定位区间：
    同样的文本在不同位置出现，偏移不同，索引必须重建。

    ## 为什么还要覆盖 `chunk_embedding_include_heading`（2026-11-23，任务 C）

    那个开关改的是 `grams`（倒排）与向量的**文本口径**，而 chunk 行本身
    （content / char_start / char_end）**一个字都不变**。只看内容与偏移时，
    打开开关后 `index_chunks.py --only-stale` 会把每一篇都判成"没变" ⇒
    开关看起来生效了、库里仍是旧口径（`chunk_embedding_includes_heading`
    的 docstring 里写的正是这个坑）。把开关状态编进指纹之后，"打开"这一次
    会让全部笔记判为脏，索引与向量才会真的按新口径重建。

    ## ⚠️ 只在**打开**时追加标记，关闭时不写 `'0'`

    这是个刻意的非对称：

    - 写 `'0'` 会让现库里的**每一条** `content_hash` 一次性失效（默认关的状态下
      指纹也变了）⇒ 下一次 `--only-stale` 会把 49 篇 / 1461 个 chunk 全部重建。
      而重建**不会**把向量算对：默认的向量保全按"正文逐字节相等"把旧向量搬回新行
      （`scripts/index_chunks.py::_carry_embeddings`），开关又不改正文 ⇒ 旧向量被标成
      `has_embedding=1` 且模型没变 ⇒ `embed_chunks.py` 一条都不重算。也就是说着一次
      全量重建既没换到新口径、又把行全换了 —— 纯代价；
    - 默认关的语义必须与改动之前**逐字节相同**（库里的产物不变、指纹一个都不变）；
    - 打开时追加标记就足够让 `--only-stale` 判出脏 —— 判据只需要"两种状态可分"。

    代价是"开→关"这一次翻转不会让指纹变回旧值（指纹里仍带着标记），
    因此关掉开关后也需要重跑一次索引才能回到纯正文口径 —— 这是**安全方向**
    的代价：多重建一次，而不是"静默留着打开时的形态"。
    """
    digest = hashlib.sha256()
    digest.update((source_path or "").encode())
    if chunk_embedding_includes_heading():
        digest.update(b"|embedding_text=heading_path+content")
    for c in chunks:
        digest.update(c["content"].encode())
        digest.update(f"{c['char_start']}:{c['char_end']}".encode())
    return digest.hexdigest()


async def index_note_chunks(
    db: AsyncSession,
    *,
    note_id: str,
    user_id: str,
    text: str,
    source_path: Optional[str],
    chunk_size: int,
    only_stale: bool = False,
) -> int:
    """为单篇笔记重建 chunk 行，返回写入条数

    ## 为什么"先删后插"而不是 upsert

    分块结果的长度会变（原文被编辑后 chunk 数可能减少）。只做 upsert
    会留下上一轮的**多余行**，那些行的偏移指向已不存在的位置，
    却仍会被检索到 —— 比"少几行"危险得多。先删后插在同一个事务里完成，
    不会出现"半新半旧"。

    ## 不变量校验放在写入之前

        text[char_start:char_end] == content

    这条不变量在开发中被违反过**两次**（各 1318 个分段，见附录 L.2）。
    落库比"分段算错"严重：偏移一旦写进库就成了长期契约，
    2.7 的回跳会一直按它切片，而错误是静默的。
    因此校验不过**拒绝整篇落库**（返回 0 并记 error），不跳过单行 ——
    L.2 的两次失效都是整篇性系统漂移，只丢一行会掩盖问题。

    Args:
        db: 数据库会话（**不在此提交**，由调用方决定事务边界）
        note_id / user_id: 归属
        text: 笔记 Markdown（应为 `source_path` 指向的那份内容）
        source_path: 来源对象名（clean_md_path 优先）
        chunk_size: 分块字符上限
        only_stale: 指纹未变时跳过（避免重复写同内容）

    Returns:
        int: 写入的 chunk 条数；因不变量失败或指纹未变时为 0
    """
    from .markdown_segmenter import segment_with_offsets, to_retrieval_chunks
    from .fts_search_service import to_bigrams

    chunks = to_retrieval_chunks(segment_with_offsets(text, chunk_size))
    fingerprint = chunk_hash(chunks, source_path)

    if only_stale:
        existing = (
            (await db.execute(select(Chunk.content_hash).where(Chunk.note_id == note_id, Chunk.index == 0)))
            .scalars()
            .first()
        )
        have = (await db.execute(select(Chunk.id).where(Chunk.note_id == note_id))).scalars().all()
        if existing == fingerprint and len(have) == len(chunks):
            return 0

    # 写入前自证不变量
    for c in chunks:
        if text[c["char_start"] : c["char_end"]] != c["content"]:
            logger.error(
                "拒绝写入 chunk：不变量被破坏 note_id=%s idx=%s chars=%s-%s",
                note_id,
                c["index"],
                c["char_start"],
                c["char_end"],
            )
            return 0

    await db.execute(delete(Chunk).where(Chunk.note_id == note_id))
    db.add_all(
        [
            Chunk(
                user_id=user_id,
                note_id=note_id,
                index=c["index"],
                content=c["content"],
                char_start=c["char_start"],
                char_end=c["char_end"],
                heading_path=c["heading_context"] or None,
                line_start=c["start_line"],
                line_end=c["end_line"],
                char_count=c["char_count"],
                source_md_path=source_path,
                content_hash=fingerprint,
                # bigram 切词（阶段 2.5′）：FTS5 外部内容表按此列建倒排索引
                #
                # 2026-11 A3：文本口径走 `build_chunk_embedding_text`（唯一定义处）。
                # 开关 `chunk_embedding_include_heading` **默认关** ⇒ 这里等价于
                # `to_bigrams(content)`，逐字节不变；打开后才把章节路径一起进倒排。
                grams=to_bigrams(build_chunk_embedding_text(c["heading_context"], c["content"])),
                has_embedding=False,
            )
            for c in chunks
        ]
    )
    # flush 让新行的 rowid 可用，才能在同一事务里同步 FTS 索引
    await db.flush()
    from .fts_search_service import fts5_available, reindex_note

    if await fts5_available(db):
        await reindex_note(db, note_id)
    return len(chunks)


async def index_note_from_storage(
    db: AsyncSession,
    *,
    note_id: str,
    user_id: str,
    clean_md_path: Optional[str],
    original_md_path: Optional[str],
    chunk_size: int,
) -> int:
    """从对象存储读取 Markdown 后建索引（清洗完成后的便捷入口）

    读取顺序与检索一致：clean 副本优先，缺失时退回 original。
    Markdown 读不到时返回 0 并记 warning —— **不抛异常**：
    清洗流程的主产物是 clean.md 与状态，索引失败不应让整个清洗任务失败
    （检索层会退化为只用 BM25 通道，属于可用状态）。
    """
    from ..config import get_settings
    from .storage_service import get_object_bytes

    settings = get_settings()
    for path in (clean_md_path, original_md_path):
        if not path:
            continue
        try:
            data = get_object_bytes(settings.minio_bucket_markdown, path)
            text = data.decode("utf-8")
        except Exception as exc:
            logger.warning("建 chunk 索引时读取 Markdown 失败 path=%s: %s", path, exc)
            continue
        if not text.strip():
            continue
        return await index_note_chunks(
            db,
            note_id=note_id,
            user_id=user_id,
            text=text,
            source_path=path,
            chunk_size=chunk_size,
        )
    logger.warning("无可用的 Markdown，跳过 chunk 索引 note_id=%s", note_id)
    return 0


async def get_user_chunks(db: AsyncSession, user_id: str) -> List[Dict[str, Any]]:
    """取该用户的 chunk 语料（供 RAG 的 BM25 索引使用）

    只取 `has_embedding=True` 的行吗？**不** —— BM25 是纯词法检索，
    不需要向量。因此未嵌入的新 chunk 依然可被 BM25 检索到，
    这让"清洗完成但尚未跑嵌入"的窗口期仍可用（降级而非不可用）。

    回收站笔记的 chunk 不参与检索，与卡片语料的处理保持一致。
    """
    from ..models.note import Note

    result = await db.execute(
        # 2026-11 审计 04-U02：显式业务列，绝不 select(Chunk) 全实体——
        # 向量 BLOB（4KB/行）与 grams 会随全列一起拖出，实测全列比显式列慢
        # 3.1×，且每次问答至少跑一遍（BM25 语料根本不需要向量）。
        select(
            Chunk.id,
            Chunk.note_id,
            Chunk.index,
            Chunk.heading_path,
            Chunk.content,
            Chunk.char_start,
            Chunk.char_end,
            Chunk.line_start,
            Chunk.line_end,
        ).where(
            Chunk.user_id == user_id,
            select(Note.id).where(Note.id == Chunk.note_id, Note.trashed_at.is_(None)).exists(),
        )
    )
    return [
        {
            "chunk_id": r.id,
            "note_id": r.note_id,
            "index": r.index,
            "title": r.heading_path or "",
            "content": r.content or "",
            "chapter_title": r.heading_path,
            "char_start": r.char_start,
            "char_end": r.char_end,
            "heading_path": r.heading_path,
            "line_start": r.line_start,
            "line_end": r.line_end,
        }
        for r in result.all()
    ]
