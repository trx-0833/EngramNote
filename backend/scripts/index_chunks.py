#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Chunk 索引脚本（overhaul-plan 阶段 2.2′ 的 A 半）
================================================

把每篇笔记的 Markdown 用统一分块器切成 chunk，连同**字符偏移**与
**标题路径**落进 `chunks` 表，使"检索单元"成为可引用的一等实体。

## 这一步解决什么

引用回跳（2.7）此前无处可跳：chunk 的位置信息在检索链路上被逐层丢弃
（附录 N.4 记录了四层里丢三层）。落库之后，回跳变成
**按 chunk_id 查偏移**，不再依赖 Chroma 的元数据能否穿过每一层。

⚠️ **"稳定指称"只在"不重建"的前提下成立**：`index_note_chunks` 是**先删后插**，
所以每重建一次，全部 chunk 都换成新 `id`（2026-11-22 那次：892 个新 id、894 个消失，
只有 3 条回收站行保留 id）。于是 `qa_turns.sources_json` 里的历史 `chunk_id`
**全部失效**（53/53 指向不存在的行）；今天没有活的反查（前端只把 `chunk_id` 当
React key），所以没有用户可见故障 —— 但"chunk_id 是稳定指称"这句话对重建后的库
不成立，要保住它得另做 id 映射（复审 D-13，尚未做）。

同时它也是 2.3（语料切换）的基础：有了 chunk 表，
"检索命中哪一段原文"才有稳定的指称。

## 写路径**只有一处**：`chunk_service.index_note_chunks`

2026-11-22（R3，AI 审计 P0-1）：本脚本此前**自己**拼了一遍 `Chunk(...)` 插入，
于是与清洗流程用的服务悄悄分叉 —— 脚本写的行**没有 `grams`**
（FTS5 倒排的唯一来源），也不触发 `reindex_note`，且 `content_hash` 算法
与 `chunk_service.chunk_hash` 是两份拷贝。用脚本重索引一次，后果是
"偏移修好了、词法检索全哑了"，而且不会有任何报错。

现在脚本只做服务**不做**的那部分（CLI、范围筛选、向量保全、测量），
写入一律交给 `index_note_chunks`：

    分段 / 不变量自证 / 落库 / grams / FTS 同步  →  chunk_service
    CLI / 范围筛选 / 向量保全 / 测量 / 校验       →  本脚本

## 向量为什么会被"搬回来"

`index_note_chunks` 先删后插，新行一律 `has_embedding=False`（服务的分工：
向量是 B 半的活）。但维护脚本重索引的典型场景是"原文变了、偏移漂移了"，
大多数 chunk 的**正文逐字节没变** —— 那些行的向量仍然有效
（默认口径下嵌入文本就是 `content` 本身，见 `build_chunk_embedding_text`），
没有理由为了偏移变化重烧一遍 bge-m3（4.3GB 模型、897 条）。

因此重建前把 `content → (embedding, model, dim)` 快照下来，重建后按**内容逐字节相等**
回填。内容真的变了的行保持 `has_embedding=0`，留给 `scripts/embed_chunks.py` 续跑 ——
"向量与正文不一致"不会被静默保留成一条看起来正常的旧向量。

⚠️ **`--dry-run` 的那两个数必须与真写同源**（2026-11-23 复审 D-07）：
改造前 dry-run 分支里另写了一套估算（`pending_embedding = len(chunks)`），
于是报「待重嵌入 892」，而真实结果是「639 搬回 + 253 待补」。
现在两边都走 `_carry_decisions`（同一份快照 + 同一条判据），dry-run 只是不落库；
汇总的动词也跟着模式走（`计划写入` vs `写入`），见 `summary_lines`。

⚠️ **"留给 `embed_chunks.py` 续跑"在当前部署下是关着的门**（2026-11-23 复审 D-06）：
脚本要求可用内存 ≥ 5.0GB 而本机只有 3.12GB；自动 `backfill-embeddings`（每 30 分钟）
又因 worker 载的是降级模型 `bge-small-zh` 而 `skipped_reason=fallback_model`、一条不写。
所以真实结果是"这批 chunk 只有词法通道"（真库 253 条 / 活跃 892 条的 28.4%），
不是"待机时跑一次即可"。三条恢复路径与代价见 `docs/ai-audit-2026-11.md` §12.6.1。

## `chunk_size` 为什么可以按篇推断

库里同时存在两套分块粒度（500 与 800 字符，见 `--chunk-size` 的说明）。
**重建不等于重新定调参**：把 8 篇 800 字符的笔记顺手改成 500，会让
它们的 chunk 数从 210 涨到 331、向量全部失效，而那是"改产品语义"，
不属于"修复偏移"的授权范围。因此默认按篇**沿用**它原来的粒度。

判据是硬证据而非猜测：分块器的 limit 是硬上限
（`markdown_segmenter.split_oversized_block`），所以某篇只要有一行
`char_count > 500`，它当初就不可能是 500。

## 校验：`--verify`（可复用）

`verify_chunks()` 重新读取落库内容并断言核心不变量：

    text[char_start:char_end] == content

这条不变量在开发过程中被违反过**两次**（各 1318 个分段，见附录 L.2），
两次都是靠"跑遍全部真实文件"发现的。落库链路同样要能自证。

除偏移外它还查**倒排**（`grams` → `chunks_fts`），因为"偏移对、词法检索全哑"
是同一个动作的另一半结果：`grams` 为空/NULL 本身即判失败（2026-11-23 复审 D-01：
此前"挑不到 token 就跳过"的写法，恰好漏掉"整表 `grams` 全空"这一种 —— 而它
正是旧脚本重索引后产生的形态）。

**2026-11-22 的教训**：C3 重跑了 24 篇 `clean.md` 却没有重建 chunks，
全库 897 个 chunk 里 693 个的偏移已不等于自身内容 —— 而当时**没有任何门禁**
会发现这件事（`--verify` 存在，但没人在重跑清洗后跑它）。
因此除 CLI 外，`verify_chunks()` 也是回归用例
（`tests/test_chunk_reindex.py`）唯一调用的入口：用例要能用同一份判据
断言"脱节会被发现、重建后会归零"，否则修的是一次性动作而不是机制。

⚠️ **`--note` 指定的范围一片都没校验到，本身就算失败**（2026-11-23 复审 D-08）：
改造前拼错一个 id 会打印「0 篇 / 0 个 chunk」+「全部通过」、退出码 0 ——
门禁空转却报绿。判据在 `verify_scope_problem`，由 `verify_chunks` 落到
`problems` 里（不是只在 CLI 里判：判据只能有一份）。

⚠️ **回滚 `clean.md` 之后同样要重建并跑 `--verify`**：偏移是按**当前**正文算的，
把文本换回旧版而不重建，等于把不变量重新弄坏（见 `scripts/rerun_clean.py`
`rollback_instructions()` 的第三步）。

用法：
    python scripts/index_chunks.py --dry-run         # 只看会发生什么
    python scripts/index_chunks.py                   # 落库
    python scripts/index_chunks.py --verify          # 校验不变量 / 覆盖率 / 倒排
    python scripts/index_chunks.py --only-stale      # 只重建原文变了的笔记
    python scripts/index_chunks.py --user <user_id>  # 只处理某用户
    python scripts/index_chunks.py --note <id> --note <id2>   # 只处理指定笔记
    python scripts/index_chunks.py --chunk-size 500  # 强制统一粒度（默认按篇沿用）
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

#: 库里出现过的 `chunk_size` 取值（配置默认 500；8 篇存量笔记是 800）。
#: 只用它们做"沿用原粒度"的判定，不代表允许在这里新增粒度。
KNOWN_CHUNK_SIZES: tuple[int, ...] = (500, 800)

#: 覆盖率下限：分段应覆盖原文。低于它说明有大段内容压根没落库
#: （丢失内容**不违反**不变量，见附录 L.3，所以单独一条判据）
MIN_COVERAGE_RATIO = 0.98


def _log(msg: str) -> None:
    print(msg, flush=True)


async def _load_markdown(note) -> tuple[str | None, str | None]:
    """读取笔记的 Markdown（优先 clean_md_path），返回 (文本, 对象名)"""
    from app.config import get_settings
    from app.services.storage_service import get_object_bytes

    settings = get_settings()
    for path in (note.clean_md_path, note.original_md_path):
        if not path:
            continue
        try:
            data = get_object_bytes(settings.minio_bucket_markdown, path)
            return data.decode("utf-8"), path
        except Exception:
            continue
    return None, None


def _chunk_hash(chunks: list[dict], source_path: str | None) -> str:
    """整篇的分块指纹（内容 + 来源对象名 + 定位区间）

    覆盖来源对象名是必要的：`clean_md_path` 从 original 换成 clean 副本时
    内容可能碰巧相同，但"这段来自哪个文件"变了，偏移的参照物也就变了。

    实现**委托** `chunk_service.chunk_hash`：两份拷贝是本次事故的同款成因
    （`only_stale` 用脚本的指纹、清洗流程写服务的指纹，两边一旦不一致，
    去重判据就永远命中不了或永远命中 —— 都不报错）。
    """
    from app.services.chunk_service import chunk_hash

    return chunk_hash(chunks, source_path)


# ---------------------------------------------------------------------------
# 校验（可复用：CLI 与回归用例用同一份判据）
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class VerifyReport:
    """`verify_chunks()` 的结果

    `problems` 为空即通过。**不返回 bool**：调用方需要看到前几条具体问题
    才能判断"是整篇性漂移还是某一行手工改过"（两者的处置完全不同）。
    """

    notes_checked: int = 0
    chunks_checked: int = 0
    notes_skipped: list[str] = dataclasses.field(default_factory=list)
    problems: list[str] = dataclasses.field(default_factory=list)
    #: `--note` 里那些**没有任何 chunk 行**的 id（不存在 / 在回收站 / 还没建索引）。
    #: 与 `problems` 分开：部分 id 写错时其余篇照样校验，只有"一篇都没匹配到"
    #: 才算失败（见 `verify_scope_problem`）。
    requested_missing: list[str] = dataclasses.field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    @property
    def violations(self) -> int:
        """不变量违规条数（`不变量被破坏` 前缀的问题数）

        与 `len(problems)` 不同：覆盖率不足、无法读取 Markdown 等
        属于另一类问题。汇报里"662 → 0"指的是这个数。
        """
        return sum(1 for p in self.problems if "不变量被破坏" in p)


def verify_scope_problem(note_ids: list[str] | None, notes_checked: int) -> str | None:
    """`--note` 指定的范围**一篇都没校验到** ⇒ 返回问题文案（否则 None）

    ## 为什么"0 篇 0 chunk"必须算失败（2026-11-23 复审 D-08）

    改造前：`--verify --note <拼错的 id>` 会打印
    「校验完成: 0 篇 / 0 个 chunk」+「不变量与覆盖率全部通过」、**退出码 0**。
    而 `--verify` 是这条链上唯一的门禁 —— 一个拼错的 id 就能让门禁空转，
    报出的绿色与"全部检查通过"无法区分。空范围不是"没什么可查"，是
    **查了个寂寞**：判据必须落在这里，而不是靠人记得核对篇数。

    Args:
        note_ids: 用户显式指定的 note 列表（None/空 = 全库，不适用本条）
        notes_checked: 真正被校验到的篇数

    Returns:
        问题文案；不该判失败时 None
    """
    if not note_ids or notes_checked > 0:
        return None
    shown = ", ".join(str(n) for n in list(note_ids)[:5])
    more = "" if len(note_ids) <= 5 else f" …（共 {len(note_ids)} 个）"
    return (
        f"指定的 --note 一篇都没被校验（0 篇 / 0 个 chunk）：{shown}{more} —— "
        "这些 id 不存在、在回收站、或还没有 chunk 行。"
        "空范围不能算通过：请核对 id（或去掉 --note 校验全库）"
    )


def _empty_grams_before_init(note_ids: list[str] | None = None) -> int:
    """在 `init_db()` **之前**数一遍 `grams` 为空/NULL 的 chunk 行（只读直连 SQLite）

    ## 为什么取样必须抢在 `init_db()` 前面（2026-11-23 复审 D-01 的连带发现）

    `init_db()` → `_migrate_sqlite()` **每次启动**都会把空的 `grams` 从 `content`
    回填（`app/database.py:1160-1176`，`LIMIT 5000`，异常只告警），而
    `_ensure_fts_index()` **只在虚拟表新建时** rebuild（`:357-368`）。
    于是"先 init_db、再查空 grams"这道判据**永远绿** —— 它看到的不是要校验的
    那个状态，而是被迁移顺手补过的状态。要发现"写路径漏写 grams"这类事故，
    取样必须在迁移之前。

    Returns:
        空 `grams` 行数。库文件/表还不存在、或连接串不是 SQLite 文件时返回 0
        （首次部署不该被这条判据误伤）。纯空白的 `content`（`to_bigrams` 也是空串）
        同样会被计入 —— 那类行本来就搜不到任何词，计进去是噪声而非误伤。
    """
    import sqlite3

    from app.config import get_settings

    url = get_settings().get_database_url()
    if not url.startswith("sqlite"):
        return 0
    db_file = url.split("///", 1)[-1]
    scoped_sql = ""
    params: tuple[str, ...] = ()
    if note_ids:
        scoped_sql = f" AND note_id IN ({', '.join('?' * len(note_ids))})"
        params = tuple(note_ids)
    try:
        con = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
        try:
            row = con.execute(
                "SELECT COUNT(*) FROM chunks WHERE (grams IS NULL OR grams = '')" + scoped_sql, params
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            con.close()
    except sqlite3.Error:
        return 0


async def verify_chunks(
    session_factory,
    note_ids: list[str] | None = None,
    *,
    empty_grams_before_init: int = 0,
) -> VerifyReport:
    """校验落库内容的正确性：不变量 + 覆盖率 + FTS 倒排可用性

    Args:
        session_factory: 异步会话工厂（`app.database.get_session_factory()`）
        note_ids: 只校验这些笔记；None 表示**全库**（与历史行为一致）
        empty_grams_before_init: CLI 在 `init_db()` **之前**取到的空 `grams` 行数
            （见 `_empty_grams_before_init`）。迁移会回填空值但不重建 FTS 倒排，
            所以这个数不能省 —— 否则门禁看到的永远是"补过之后"的状态。

    Returns:
        VerifyReport
    """
    from sqlalchemy import select, text as sql_text

    from app.models.chunk import Chunk
    from app.models.note import Note

    report = VerifyReport()

    async with session_factory() as db:
        q = select(Chunk.note_id).group_by(Chunk.note_id)
        if note_ids is not None:
            q = q.where(Chunk.note_id.in_(list(note_ids)))
        target_ids = list((await db.execute(q)).scalars().all())

    if note_ids is not None:
        # 显式指定的 id 里哪些没有任何 chunk 行 —— 部分写错时只是警告，
        # "一篇都没匹配到"则由 `verify_scope_problem` 记成问题（D-08）。
        found = set(target_ids)
        report.requested_missing = [nid for nid in note_ids if nid not in found]

    for note_id in target_ids:
        async with session_factory() as db:
            note = (await db.execute(select(Note).where(Note.id == note_id))).scalars().first()
            chunks = list(
                (await db.execute(select(Chunk).where(Chunk.note_id == note_id).order_by(Chunk.index))).scalars().all()
            )

        if note is None:
            report.problems.append(f"{note_id}: 笔记已不存在但 chunk 仍在（孤儿行）")
            continue

        md_text, _src = await _load_markdown(note)
        if md_text is None:
            report.problems.append(f"{note_id}: 无法读取 Markdown，无法校验")
            continue

        report.notes_checked += 1
        covered = 0
        for c in chunks:
            report.chunks_checked += 1
            # 核心不变量
            if md_text[c.char_start : c.char_end] != c.content:
                report.problems.append(f"{note_id}#{c.index}: 不变量被破坏 (chars {c.char_start}-{c.char_end})")
            if c.char_count != len(c.content):
                report.problems.append(f"{note_id}#{c.index}: char_count 不符")
            if c.line_start > c.line_end:
                report.problems.append(f"{note_id}#{c.index}: 行号区间倒置")
            covered += c.char_end - c.char_start

        # 覆盖率：分段必须覆盖原文（丢失内容**不违反**不变量，见附录 L.3）
        ratio = covered / len(md_text) if md_text else 1.0
        if ratio < MIN_COVERAGE_RATIO:
            report.problems.append(f"{note_id}: 覆盖率仅 {ratio:.0%}（有内容未落库）")

    # 倒排可用性：**两条**判据，对应两种不同的失效形态
    #
    # (a) `grams` 为空/NULL —— 旧脚本漏写 `grams` 的形态（`grams` 是 `chunks_fts`
    #     倒排**唯一**的来源列）。必须按**行数**判定：整表 `grams` 全空时根本挑不出
    #     token，若写成"先挑 token、挑不到就跳过"，恰好把它要挡的那次事故整段漏掉
    #     （2026-11-23 复审 D-01：对副本执行 `update chunks set grams=''` 后
    #     `--verify` 退出码 0、还打印"全部通过"）。**空就是坏**，不是"没得测"。
    # (b) `grams` 有值但 MATCH 一条都不命中 ⇒ 重建时漏了 FTS 同步
    #     （`chunks_fts` 是外部内容表，`COUNT(*)` 恒等于 chunks 行数，查不出这种失效）。
    #
    # 为什么要 JOIN 回 chunks：索引若停留在**旧的 rowid** 上（chunks 先删后插换了
    # rowid 而没 rebuild），FTS 自己能命中一批悬空项，只有 JOIN 才会暴露出来。
    #
    # 为什么要挑 `isalnum()` 的词：`grams` 是 bigram 序列，Markdown 标题会在其中留下
    # `##` 这类纯标号 —— unicode61 分词器不索引纯标点，拿它去 MATCH 必然 0 命中。
    # 校验器**不能**有这种假阳性，否则它自己就成了噪音源。
    try:
        async with session_factory() as db:
            has_fts = (
                await db.execute(sql_text("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks_fts'"))
            ).first()
            if has_fts:
                # 作用域与上半段一致：用 `--note` 只校验某几篇时，别把别处的历史脏行
                # 算进这几篇的判决里（判决要指得出"改哪篇会红"）。
                scoped_sql = ""
                scoped_params: dict[str, str] = {}
                if note_ids:
                    holders = ", ".join(f":n{i}" for i in range(len(note_ids)))
                    scoped_sql = f" AND note_id IN ({holders})"
                    scoped_params = {f"n{i}": nid for i, nid in enumerate(note_ids)}
                empty_now = (
                    await db.execute(
                        sql_text("SELECT COUNT(*) FROM chunks WHERE (grams IS NULL OR grams = '')" + scoped_sql),
                        scoped_params,
                    )
                ).scalar() or 0
                # 取两者较大值：`init_db()` 会把空 grams 从 content 回填，但**不重建**
                # `chunks_fts`；迁移前取到的那个数才是"要校验的真实状态"，不能丢。
                empty_grams = max(int(empty_now), int(empty_grams_before_init))
                if empty_grams:
                    report.problems.append(
                        f"倒排不可用：{empty_grams} 个 chunk 的 grams 为空/NULL"
                        "（FTS5 倒排只由 grams 生成，这些行在任何词上都命不中）。"
                        "空值通常意味着写路径漏写 grams；`init_db()` 会从 content 回填，"
                        "但**不重建** `chunks_fts`，所以不能算已修好"
                    )
                candidates = (
                    await db.execute(
                        sql_text("SELECT grams FROM chunks WHERE grams IS NOT NULL AND grams <> '' LIMIT 200")
                    )
                ).all()
                token = None
                for (grams_value,) in candidates:
                    for tok in (grams_value or "").split():
                        if len(tok) >= 2 and tok.isalnum():
                            token = tok
                            break
                    if token:
                        break
                if token:
                    hits = (
                        await db.execute(
                            sql_text(
                                "SELECT COUNT(*) FROM chunks_fts f "
                                "JOIN chunks c ON c.chunk_rowid = f.rowid "
                                "WHERE chunks_fts MATCH :q"
                            ),
                            {"q": f'"{token}"'},
                        )
                    ).scalar()
                    if not hits:
                        report.problems.append(f'chunks_fts 倒排不可用：MATCH "{token}" 与 chunks JOIN 命中 0 条')
    except Exception as exc:  # noqa: BLE001 —— 校验器不该因为探测失败而崩
        report.problems.append(f"chunks_fts 探测失败: {exc}")

    # 作用域判据（D-08）放在**最后**：`notes_checked` 到这里才是终值。
    # 放在这里而不是 CLI 里，是为了让所有入口（CLI、回归用例、将来的巡检脚本）
    # 拿到同一份判决 —— 判据只能有一份。
    scope_problem = verify_scope_problem(note_ids, report.notes_checked)
    if scope_problem:
        report.problems.append(scope_problem)

    return report


# ---------------------------------------------------------------------------
# 分块粒度：按篇沿用原粒度（不擅自改变检索粒度）
# ---------------------------------------------------------------------------


def infer_chunk_size(max_char_count: int, existing_rows: int, rows_at_default: int, default: int) -> int:
    """推断某篇笔记**当初**用的 `chunk_size`

    Args:
        max_char_count: 该篇现有 chunk 的最大 `char_count`
        existing_rows: 该篇现有 chunk 行数
        rows_at_default: 用当前原文按 `default` 重新分段得到的行数
        default: 配置里的 `settings.chunk_size`

    Returns:
        推断出的粒度（命中不到就用 `default`）

    判据顺序（都是硬证据，不猜）：
        1. 有任何一行 `char_count > 500` ⇒ 当初的 limit 不可能是 500（limit 是硬上限）
        2. 现有行数 ≥ 按 `default` 重新分段的行数 ⇒ 当初就是 `default`
           （原文被改过时行数只会变多不会变少：现在的原文是超集/异集，
           若当初用的是更大的 limit，现有行数会明显更少）
        3. 否则用候选里更大的那个
    """
    candidates = sorted({default, *KNOWN_CHUNK_SIZES})
    bigger = candidates[-1]
    if max_char_count > min(KNOWN_CHUNK_SIZES):
        return bigger
    if existing_rows >= rows_at_default:
        return default
    return bigger


# ---------------------------------------------------------------------------
# 向量保全
# ---------------------------------------------------------------------------


async def _load_embedding_index(db, note_id: str) -> dict[str, tuple[bytes, str | None, int | None]]:
    """快照该笔记**已嵌入**行的 `content → (blob, model, dim)`

    以内容为键是刻意的：默认口径下嵌入文本就是 `content`
    （`build_chunk_embedding_text` 在开关关闭时原样返回），
    因此"内容逐字节相同"等价于"向量仍然有效"，与偏移变化无关。
    """
    from sqlalchemy import select

    from app.models.chunk import Chunk

    rows = (
        await db.execute(
            select(Chunk.content, Chunk.embedding, Chunk.embedding_model, Chunk.embedding_dim).where(
                Chunk.note_id == note_id,
                Chunk.has_embedding.is_(True),
                Chunk.embedding.is_not(None),
            )
        )
    ).all()
    index: dict[str, tuple[bytes, str | None, int | None]] = {}
    for content, blob, model, dim in rows:
        if content is not None and blob:
            index.setdefault(content, (blob, model, dim))
    return index


def _carry_decisions(contents, index: dict[str, tuple[bytes, str | None, int | None]]) -> list[bool]:
    """每一行能否按内容把向量搬回 —— **唯一**的判据来源

    dry-run 与真写都调它（2026-11-23 复审 D-07）：

        改造前 dry-run 里写的是 `pending_embedding = len(chunks); carried = 0`
        —— 一套**另写在 dry-run 分支里的估算**。于是同一批数据，dry-run 报
        "待重嵌入 892"，真实结果是"639 搬回 + 253 待补"，差 3.5 倍。
        数据没错、逻辑没错，错的是"同一件事有两套口径"。

    判据本身只有一条：内容**逐字节相等**（见 `_carry_embeddings` 的说明）。
    这里把它抽成纯函数，两个入口就不可能再漂。

    Args:
        contents: 新行的正文（dry-run 传分段结果，真写传库里刚插进去的行）
        index: `content → (blob, model, dim)` 快照

    Returns:
        与 `contents` 等长的布尔列表；True = 这一行的向量能搬回来
    """
    return [c is not None and c in index for c in contents]


async def _carry_embeddings(
    db, note_id: str, index: dict[str, tuple[bytes, str | None, int | None]]
) -> tuple[int, int]:
    """把快照里的向量回填到内容相同的**新行**

    Returns:
        (回填条数, 需要重新嵌入的条数)

    为什么只认**逐字节相等**：差一个换行也是另一个字符串，向量不再是从这段
    正文算出来的。宁可让它显示为"待嵌入"（`has_embedding=0`，`embed_chunks.py`
    会续跑），也不要把一条看起来正常的旧向量留在新正文旁边。
    """
    from sqlalchemy import select, update

    from app.models.chunk import Chunk

    rows = (await db.execute(select(Chunk.chunk_rowid, Chunk.content).where(Chunk.note_id == note_id))).all()
    decisions = _carry_decisions([content for _rowid, content in rows], index)
    carried = 0
    pending = 0
    for (rowid, content), can_carry in zip(rows, decisions, strict=True):
        if not can_carry:
            pending += 1
            continue
        blob, model, dim = index[content]
        await db.execute(
            update(Chunk)
            .where(Chunk.chunk_rowid == rowid)
            .values(embedding=blob, embedding_model=model, embedding_dim=dim, has_embedding=True)
        )
        carried += 1
    return carried, pending


# ---------------------------------------------------------------------------
# 单篇重建
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class NoteResult:
    """单篇重建的结果（供 `run()` 汇总与 dry-run 打印）"""

    note_id: str
    title: str
    chunk_size: int = 0
    chunks: int = 0
    old_rows: int = 0
    carried: int = 0
    pending_embedding: int = 0
    status: str = "ok"  # ok / skipped-fresh / skipped-missing / error
    detail: str = ""


async def reindex_note(
    session_factory,
    note,
    *,
    chunk_size: int,
    dry_run: bool = False,
    only_stale: bool = False,
    carry_embeddings: bool = True,
) -> NoteResult:
    """重建单篇笔记的 chunk（含 grams / FTS 同步 / 向量回填）

    **不做**分段、不变量检查与落库本身 —— 那是 `chunk_service.index_note_chunks`
    的职责（唯一写路径）。这里只负责：范围决策、dry-run、向量保全、计数。
    """
    from sqlalchemy import func, select

    from app.models.chunk import Chunk
    from app.services.chunk_service import index_note_chunks
    from app.services.markdown_segmenter import segment_with_offsets, to_retrieval_chunks

    res = NoteResult(note_id=note.id, title=note.title, chunk_size=chunk_size)

    text, source_path = await _load_markdown(note)
    if text is None:
        res.status = "skipped-missing"
        res.detail = f"clean={bool(note.clean_md_path)} orig={bool(note.original_md_path)}"
        return res

    chunks = to_retrieval_chunks(segment_with_offsets(text, chunk_size))
    fingerprint = _chunk_hash(chunks, source_path)

    async with session_factory() as db:
        res.old_rows = (
            await db.execute(select(func.count()).select_from(Chunk).where(Chunk.note_id == note.id))
        ).scalar() or 0

        if only_stale:
            stored = (
                (await db.execute(select(Chunk.content_hash).where(Chunk.note_id == note.id, Chunk.index == 0)))
                .scalars()
                .first()
            )
            if stored == fingerprint and res.old_rows == len(chunks):
                res.status = "skipped-fresh"
                res.chunks = len(chunks)
                return res

        res.chunks = len(chunks)
        if dry_run:
            # dry-run **不另算一套**：拿与真写完全相同的快照 + 相同的判据
            # （`_carry_decisions`），只是不落库（复审 D-07）。
            index = await _load_embedding_index(db, note.id) if carry_embeddings else {}
            decisions = _carry_decisions([c["content"] for c in chunks], index)
            res.carried = sum(1 for can in decisions if can)
            res.pending_embedding = len(decisions) - res.carried
            return res

        index = await _load_embedding_index(db, note.id) if carry_embeddings else {}
        written = await index_note_chunks(
            db,
            note_id=note.id,
            user_id=note.user_id,
            text=text,
            source_path=source_path,
            chunk_size=chunk_size,
        )
        if written != len(chunks):
            # 服务在不变量被破坏时返回 0（拒绝落库错误偏移）；口径漂移也会落到这里
            await db.rollback()
            res.status = "error"
            res.detail = f"服务写入 {written} 条，期望 {len(chunks)} 条（不变量被破坏？已回滚）"
            return res

        if carry_embeddings and index:
            res.carried, res.pending_embedding = await _carry_embeddings(db, note.id, index)
        else:
            res.pending_embedding = written
        await db.commit()

    return res


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def summary_lines(results: list[NoteResult], *, dry_run: bool, only_stale: bool) -> list[str]:
    """收尾汇总的行（`run()` 只负责打印）

    ## 为什么抽成函数（2026-11-23 复审 D-07）

    改造前 dry-run 的汇总自相矛盾：先打印「完成: **写入** 34 篇 / 892 个 chunk」
    与「待重嵌入 **892** 条」，最后一行才补一句「dry-run：未写入任何数据」。
    两个问题：

    1. **口径**：`carried/pending` 是 dry-run 分支里另写的估算（见
       `_carry_decisions`），与真实执行差 3.5 倍；
    2. **动词**：什么都没写却以完成时态说"写入 34 篇"。

    现在两个数来自与真写**同一条**判据，动词也跟着模式走（`计划写入` vs `写入`），
    并且在**同一行**里就标明这是 dry-run —— 让人不必读到末尾才知道。

    Returns:
        要打印的行（空行也在里面：打印侧不拼文案）
    """
    written = [r for r in results if r.status == "ok"]
    missing = [r for r in results if r.status == "skipped-missing"]
    fresh = [r for r in results if r.status == "skipped-fresh"]

    done = "完成（dry-run，未写入任何数据）" if dry_run else "完成"
    verb = "计划写入" if dry_run else "写入"
    lines = [
        "",
        f"{done}: {verb} {len(written)} 篇 / {sum(r.chunks for r in written)} 个 chunk",
        f"  跳过（Markdown 读不到）: {len(missing)}",
    ]
    if only_stale:
        lines.append(f"  跳过（内容未变）: {len(fresh)}")
    if written:
        lines.append(
            f"  向量: 原样保留 {sum(r.carried for r in written)} 条，"
            f"待重嵌入 {sum(r.pending_embedding for r in written)} 条"
            f"（需跑 scripts/embed_chunks.py）"
        )
        if sum(r.pending_embedding for r in written):
            # 行内提示必须说实话：这扇门在今天部署下是锁着的（D-06），
            # 照着"跑一次脚本"去做的人会撞上 5.0GB 内存门槛。
            lines.append(
                "  ⚠️ 当前部署下这条续跑通道是关着的：embed_chunks.py 要求可用内存 ≥5.0GB，"
                "自动回填又因 worker 用的是降级模型而跳过（见 docs/ai-audit-2026-11.md §12.6.1）"
            )
    return lines


async def run(args) -> int:
    from sqlalchemy import case, func, select

    from app import database as db_mod
    from app.config import get_settings
    from app.models.chunk import Chunk
    from app.models.note import Note
    from app.services.markdown_segmenter import segment_with_offsets, to_retrieval_chunks

    settings = get_settings()
    # 这里**不**取"迁移前的空 grams 计数"：`run()` 是重建路径，重建本身就会写
    # `grams` 并同步 FTS —— 把开工前的脏状态计入收尾自检，会让一次成功的修复
    # 被报成失败。要查现状请用 `--verify`（那里必须抢在 `init_db()` 之前取样）。
    await db_mod.init_db()
    session_factory = db_mod.get_session_factory()

    # ---- 1. 选出要处理的笔记 ----
    async with session_factory() as db:
        query = select(Note).where(Note.trashed_at.is_(None))
        if args.user:
            query = query.where(Note.user_id == args.user)
        wanted = [n.strip() for n in (args.note or []) if n.strip()]
        if wanted:
            query = query.where(Note.id.in_(wanted))
        notes = list((await db.execute(query)).scalars().all())

        existing: dict[str, tuple[int, int, int]] = {}
        for note_id, n_rows, max_chars, n_emb in (
            await db.execute(
                select(
                    Chunk.note_id,
                    func.count(),
                    func.max(Chunk.char_count),
                    func.sum(case((Chunk.has_embedding.is_(True), 1), else_=0)),
                ).group_by(Chunk.note_id)
            )
        ).all():
            existing[note_id] = (int(n_rows or 0), int(max_chars or 0), int(n_emb or 0))

    _log(
        f"待处理笔记: {len(notes)} 篇   chunk_size={args.chunk_size or settings.chunk_size}"
        f"{'（强制）' if args.chunk_size else '（有现存行的按篇沿用）'}"
    )
    if wanted and len(notes) < len(wanted):
        found = {n.id for n in notes}
        missing = [w for w in wanted if w not in found]
        if missing:
            _log(f"  [警告] 这些 note id 未找到或已在回收站: {missing}")

    results: list[NoteResult] = []
    for note in notes:
        n_rows, max_chars, _n_emb = existing.get(note.id, (0, 0, 0))
        if args.chunk_size:
            size = args.chunk_size
        elif n_rows == 0:
            size = settings.chunk_size
        else:
            text, _src = await _load_markdown(note)
            rows_at_default = (
                len(to_retrieval_chunks(segment_with_offsets(text, settings.chunk_size))) if text else n_rows
            )
            size = infer_chunk_size(max_chars, n_rows, rows_at_default, settings.chunk_size)

        res = await reindex_note(
            session_factory,
            note,
            chunk_size=size,
            dry_run=args.dry_run,
            only_stale=args.only_stale,
            carry_embeddings=not args.no_carry_embeddings,
        )
        results.append(res)

        if res.status == "ok":
            _log(
                f"  [重建] {note.title[:40]!r}: {res.old_rows} → {res.chunks} 个 chunk "
                f"(size={res.chunk_size}, 向量保留 {res.carried}, 待嵌入 {res.pending_embedding})"
            )
        elif res.status == "skipped-fresh":
            _log(f"  [跳过] 指纹未变: {note.title[:40]!r} ({res.chunks} 个 chunk)")
        elif res.status == "skipped-missing":
            _log(f"  [跳过] 无法读取 Markdown: {note.title[:40]!r} ({res.detail})")
        else:
            _log(f"  [中止] {note.title[:40]!r}: {res.detail}")

    # ---- 2. 汇总 ----
    # 口径只存在于 `summary_lines`：dry-run 与真写**不许**各有一套统计（D-07）。
    failed = [r for r in results if r.status == "error"]
    for line in summary_lines(results, dry_run=args.dry_run, only_stale=args.only_stale):
        _log(line)

    if failed:
        for r in failed:
            _log(f"  [失败] {r.title[:40]!r}: {r.detail}")
        return 2

    # ---- 3. 落库后自检：跑一遍**同一份**校验判据 ----
    async with session_factory() as db:
        rows = (await db.execute(select(func.count()).select_from(Chunk))).scalar() or 0
        embedded = (
            await db.execute(select(func.count()).select_from(Chunk).where(Chunk.has_embedding.is_(True)))
        ).scalar() or 0
    _log(f"chunks 表现有行数: {rows}（已嵌入 {embedded}）")

    if args.dry_run:
        return 0

    report = await verify_chunks(session_factory)
    _log("")
    _log(
        f"自检 --verify: {report.notes_checked} 篇 / {report.chunks_checked} 个 chunk，"
        f"不变量违规 {report.violations} 条，其他问题 {len(report.problems) - report.violations} 条"
    )
    for p in report.problems[:10]:
        _log(f"  - {p}")
    return 0 if report.ok else 1


async def run_verify(args) -> int:
    from app import database as db_mod

    wanted = [n.strip() for n in (args.note or []) if n.strip()] or None
    # 取样必须在这里：`init_db()` 会把空 grams 从 content 回填，但**不重建** FTS 倒排。
    # 放到 init_db 之后，这条判据就永远绿（D-01 的形态会在门禁上消失）。
    empty_grams_before_init = _empty_grams_before_init(wanted)
    await db_mod.init_db()
    session_factory = db_mod.get_session_factory()

    report = await verify_chunks(session_factory, wanted, empty_grams_before_init=empty_grams_before_init)

    _log(f"校验 {report.notes_checked} 篇笔记的 chunk …")
    _log("")
    if report.requested_missing:
        # 部分 id 写错：其余篇照样校验，但要说出来（不静默少查几篇）
        _log(f"  [警告] 这些 note id 没有任何 chunk 行（不存在/在回收站/还没建索引）: {report.requested_missing}")
    _log(f"校验完成: {report.notes_checked} 篇 / {report.chunks_checked} 个 chunk")
    if report.problems:
        _log(f"发现 {len(report.problems)} 处问题（前 10）:")
        for p in report.problems[:10]:
            _log(f"  - {p}")
        return 1
    _log("不变量 / 覆盖率 / 倒排全部通过。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Chunk 索引（阶段 2.2′ A 半）")
    ap.add_argument("--user", default="", help="只处理该用户的笔记")
    ap.add_argument("--note", action="append", default=[], help="只处理指定笔记（可重复/可逗号分隔）")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不写库")
    ap.add_argument("--only-stale", action="store_true", help="跳过 content_hash 未变的笔记")
    ap.add_argument("--verify", action="store_true", help="只校验已落库内容，不做索引")
    ap.add_argument(
        "--chunk-size",
        type=int,
        default=0,
        help="强制统一分块粒度（默认 0 = 有现存行的笔记沿用原粒度，新笔记用 settings.chunk_size）",
    )
    ap.add_argument(
        "--no-carry-embeddings",
        action="store_true",
        help="不回填向量（默认会把正文逐字节未变的行的向量搬回来，避免白烧算力）",
    )
    args = ap.parse_args()
    # `--note a,b` 与 `--note a --note b` 都接受
    args.note = [part for raw in args.note for part in str(raw).split(",") if part.strip()]

    if args.verify:
        return asyncio.run(run_verify(args))
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
