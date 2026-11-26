"""
Chunk 表测试（overhaul-plan 阶段 2.2′ A 半）

## 这张表为什么需要测试

`chunks` 表把"检索单元"从**每次重建的中间产物**变成**可引用的一等实体**。
一旦落库，`char_start/char_end` 就成了长期契约：引用回跳（2.7）按它切片，
清单元数据按 `line_start/line_end` 定位。写错之后**没有任何东西会报错** ——
前端只是高亮到错误的位置，而用户会以为系统在胡说。

因此这里重点锁三类性质：

1. **不变量**：`text[char_start:char_end] == content`
   （该不变量在开发过程中被违反过两次，各 1318 个分段，见附录 L.2）
2. **向量打包往返**，以及"维度不符时返回 None 而不是硬解读"
3. **落库幂等性**：按 `(note_id, index)` 重建不产生重复行
"""

import os

import pytest
from sqlalchemy import select

from app.models.chunk import Chunk, pack_vector, unpack_vector
from app.models.note import Note
from app.services.fts_search_service import to_bigrams


class TestVectorPacking:
    """向量 BLOB 的打包/解包（B 半要用，先把契约固定下来）"""

    def test_round_trip(self):
        values = [0.1, -0.25, 3.5, 0.0, -1.0]
        packed = pack_vector(values)
        assert len(packed) == len(values) * 4, "float32 应为每维 4 字节"
        back = unpack_vector(packed, len(values))
        assert back is not None
        assert len(back) == len(values)
        for a, b in zip(values, back, strict=True):
            assert abs(a - b) < 1e-6

    def test_dimension_mismatch_returns_none(self):
        """维度与 `embedding_dim` 不符时必须返回 None，而不是硬解读

        长度不对的向量拿去算余弦会得到**无意义的数字**，并且会静默参与排序 ——
        比"没有向量"更糟。这里锁住"宁可不给"的行为。
        """
        packed = pack_vector([1.0, 2.0, 3.0])
        assert unpack_vector(packed, 3) is not None
        assert unpack_vector(packed, 5) is None, "维度不符时不得硬解读"
        assert unpack_vector(packed, 2) is None

    def test_empty_inputs(self):
        assert unpack_vector(None, 3) is None
        assert unpack_vector(b"", 3) is None

    def test_unpack_without_dim_trusts_length(self):
        """`embedding_dim` 为空时按实际长度解（历史数据可能没记维度）"""
        packed = pack_vector([1.0, 2.0])
        assert unpack_vector(packed, None) == [1.0, 2.0]


@pytest.mark.asyncio
class TestChunkPersistence:
    """落库与查询"""

    async def test_insert_and_read_back(self, test_db):
        uid, nid = await _make_user_and_note(test_db)
        segments = _segments("# 标题\n\n正文内容。\n\n## 小节\n\n更多内容。")

        async with test_db() as db:
            db.add_all(
                [
                    Chunk(
                        user_id=uid,
                        note_id=nid,
                        index=s["index"],
                        content=s["content"],
                        char_start=s["char_start"],
                        char_end=s["char_end"],
                        heading_path=s["heading_context"] or None,
                        line_start=s["start_line"],
                        line_end=s["end_line"],
                        char_count=s["char_count"],
                        has_embedding=False,
                    )
                    for s in segments
                ]
            )
            await db.commit()

        async with test_db() as db:
            from sqlalchemy import select

            rows = list(
                (await db.execute(select(Chunk).where(Chunk.note_id == nid).order_by(Chunk.index))).scalars().all()
            )

        assert len(rows) == len(segments)
        assert [r.index for r in rows] == list(range(len(segments)))
        assert all(r.has_embedding is False for r in rows), "A 半不应写入向量标记"

    async def test_note_index_unique_constraint(self, test_db):
        """`(note_id, index)` 唯一：重建索引不得产生重复行

        没有这个约束，"全量重建"失败一次就会留下重复 chunk，
        检索时同一段内容出现多次、挤掉别的结果。
        """
        from sqlalchemy.exc import IntegrityError

        uid, nid = await _make_user_and_note(test_db)

        async with test_db() as db:
            for _ in range(2):
                db.add(
                    Chunk(
                        user_id=uid,
                        note_id=nid,
                        index=0,
                        content="x",
                        char_start=0,
                        char_end=1,
                        line_start=0,
                        line_end=0,
                        char_count=1,
                        has_embedding=False,
                    )
                )
            with pytest.raises(IntegrityError):
                await db.commit()

    async def test_rebuild_replaces_not_appends(self, test_db):
        """按 (note_id, index) 重建：先删后插后行数不变（幂等）"""
        from sqlalchemy import delete, func, select

        uid, nid = await _make_user_and_note(test_db)

        async def write(n_rows: int):
            async with test_db() as db:
                await db.execute(delete(Chunk).where(Chunk.note_id == nid))
                db.add_all(
                    [
                        Chunk(
                            user_id=uid,
                            note_id=nid,
                            index=i,
                            content=f"内容{i}",
                            char_start=i,
                            char_end=i + 3,
                            line_start=0,
                            line_end=0,
                            char_count=3,
                            has_embedding=False,
                        )
                        for i in range(n_rows)
                    ]
                )
                await db.commit()

        await write(5)
        await write(3)

        async with test_db() as db:
            n = (await db.execute(select(func.count()).select_from(Chunk).where(Chunk.note_id == nid))).scalar()
            contents = list(
                (await db.execute(select(Chunk.content).where(Chunk.note_id == nid).order_by(Chunk.index)))
                .scalars()
                .all()
            )

        assert n == 3, f"重建后应剩 3 行，实际 {n}（旧行未被清除）"
        assert contents == ["内容0", "内容1", "内容2"]

    async def test_isolated_per_user_query(self, test_db):
        """按 user_id 过滤时必须只取到自己的 chunk（多租户隔离）"""
        from sqlalchemy import select

        uid_a, nid_a = await _make_user_and_note(test_db)
        uid_b, nid_b = await _make_user_and_note(test_db)

        async with test_db() as db:
            db.add_all(
                [
                    Chunk(
                        user_id=uid_a,
                        note_id=nid_a,
                        index=0,
                        content="A",
                        char_start=0,
                        char_end=1,
                        line_start=0,
                        line_end=0,
                        char_count=1,
                        has_embedding=False,
                    ),
                    Chunk(
                        user_id=uid_b,
                        note_id=nid_b,
                        index=0,
                        content="B",
                        char_start=0,
                        char_end=1,
                        line_start=0,
                        line_end=0,
                        char_count=1,
                        has_embedding=False,
                    ),
                ]
            )
            await db.commit()

        async with test_db() as db:
            rows = list((await db.execute(select(Chunk).where(Chunk.user_id == uid_a))).scalars().all())

        assert [r.content for r in rows] == ["A"]


@pytest.mark.asyncio
class TestIndexerHash:
    """索引脚本的指纹逻辑（决定 `--only-stale` 是否会漏重建）"""

    async def test_hash_changes_when_content_changes(self):
        from scripts.index_chunks import _chunk_hash

        base = _segments("# 甲\n\n原文内容。")
        changed = _segments("# 甲\n\n原文内容改了。")
        assert _chunk_hash(base, "a.md") != _chunk_hash(changed, "a.md")

    async def test_hash_changes_when_source_path_changes(self):
        """来源对象名变了，指纹必须变

        `clean_md_path` 从无到有时，偏移的**参照物**变了 ——
        内容可能碰巧一样，但索引必须重建。
        """
        from scripts.index_chunks import _chunk_hash

        base = _segments("# 甲\n\n原文内容。")
        assert _chunk_hash(base, "a/original.md") != _chunk_hash(base, "a/clean.md")

    async def test_hash_is_stable_for_same_input(self):
        """同样输入必须得到同样指纹（否则 `--only-stale` 永不命中）"""
        from scripts.index_chunks import _chunk_hash

        base = _segments("# 甲\n\n原文内容。")
        again = _segments("# 甲\n\n原文内容。")
        assert _chunk_hash(base, "a.md") == _chunk_hash(again, "a.md")


class TestInvariantIsEnforcedBeforeWrite:
    """落库前必须自证不变量（错误偏移比缺失更糟）"""

    def test_text_slices_match_content(self):
        doc = "# 第一章\n\n引言。\n\n## 1.1 甲\n\n甲的内容。\n\n```\ncode\n```\n\n结尾。"
        for limit in (10, 30, 80, 500):
            for s in _segments(doc, limit):
                assert doc[s["char_start"] : s["char_end"]] == s["content"], f"limit={limit} 时不变量被破坏"

    def test_char_count_matches_content(self):
        doc = "# 标题\n\n一些内容。\n\n另一些内容。"
        for s in _segments(doc, 20):
            assert s["char_count"] == len(s["content"])

    def test_line_range_is_ordered(self):
        doc = "# 标题\n\n内容甲。\n\n内容乙。"
        for s in _segments(doc, 15):
            assert s["start_line"] <= s["end_line"]


# ---------------------------------------------------------------------------
# 2026-11-23 任务 A：分块粒度按笔记持久化（重新清洗不许悄悄换粒度）
# ---------------------------------------------------------------------------

#: 300 字一段。以 500 为上限时一段一块（两段就会超限），以 800 为上限时两段一块。
#: 于是"6 段"在两种粒度下分别是 **6 块 / 3 块**，块数与 `max(char_count)` 都能区分。
_PARA_300 = "水导轴承温度不得超过七十五摄氏度。" + "甲" * 285


def _doc_300(n_para: int = 6) -> str:
    return "# 第一章 总则\n\n" + "\n\n".join([_PARA_300] * n_para) + "\n"


@pytest.mark.asyncio
class TestChunkGranularityStamp:
    """粒度戳：读戳优先、无戳用 settings、无戳但有更大块证据时不缩小

    ## 这条用例要防的事故（审计 §12.4 / §12.6.1，D-06 同源）

    库里有 8 篇当初按 800 切，而 `clean_tasks` 一律读 `settings.chunk_size=500`。
    于是**任何一次重新清洗**都会把它们改成 500：块 895→1016、已嵌入 642→529
    （净丢 113 条向量），而症状只是"问答变差"，没有任何报错。
    """

    async def test_stamped_800_is_honoured_on_reclean(self, test_db):
        """① 有戳 800 的笔记重新清洗后仍按 800 切（不是 settings 的 500）"""
        from app.tasks import clean_tasks as ct

        uid, nid, md_path = await _make_note_with_md(test_db, _doc_300(), metadata={"chunk_size": 800})

        # 前置：此刻这篇**还没有任何 chunk 行**，所以判定只能来自戳（不是反推）
        async with test_db() as db:
            decision = await ct.resolve_note_chunk_size(db, nid)
        assert decision.size == 800, f"有戳 800 却判成 {decision.size}"
        assert decision.basis == "stamp", f"依据必须是戳，实际 {decision.basis}（{decision.detail}）"

        # **不传 chunk_size**：让重建路径自己判 —— 这正是"重新清洗"的那条路
        ok, err = await ct._rebuild_chunk_index_with_retry(
            note_id=nid,
            user_id=uid,
            clean_md_path=md_path,
            original_md_path="",
        )
        assert ok, err

        async with test_db() as db:
            rows = list(
                (await db.execute(select(Chunk).where(Chunk.note_id == nid).order_by(Chunk.index))).scalars().all()
            )
        assert len(rows) == 3, f"800 粒度应切成 3 块，实际 {len(rows)}（退回 500 会变 6 块）"
        assert max(r.char_count for r in rows) > 500, "800 粒度的块必须能超过 500 字"
        # 对照组：同一份文档按 settings=500 切会得到 6 块 —— 证明"3 块"不是巧合
        assert len(_segments(_doc_300(), 500)) == 6

    async def test_unstamped_note_uses_settings(self, test_db):
        """② 无戳、也无更大块证据 ⇒ 用 settings（行为与改造前逐字节一致）"""
        from app.config import get_settings
        from app.tasks import clean_tasks as ct

        uid, nid, md_path = await _make_note_with_md(test_db, _doc_300(), metadata=None)

        async with test_db() as db:
            decision = await ct.resolve_note_chunk_size(db, nid)
        assert decision.size == get_settings().chunk_size
        assert decision.basis == "default", f"无戳无证据时依据应是 settings，实际 {decision.basis}"

        ok, err = await ct._rebuild_chunk_index_with_retry(
            note_id=nid, user_id=uid, clean_md_path=md_path, original_md_path=""
        )
        assert ok, err
        async with test_db() as db:
            rows = list((await db.execute(select(Chunk).where(Chunk.note_id == nid))).scalars().all())
        assert len(rows) == 6, f"settings=500 应切成 6 块，实际 {len(rows)}"
        assert max(r.char_count for r in rows) <= get_settings().chunk_size

    async def test_backfill_infers_800_from_existing_chunk_and_is_idempotent(self, test_db, capsys):
        """③ 回填判据：造一个 `char_count=800` 的库 ⇒ 推断出 800，且重复跑不改动

        判据不猜：`max(char_count) > settings.chunk_size` 说明当初的 limit
        **不可能**是 settings（limit 是硬上限）。这里把"当年切出来的行"造成
        `char_count=800`，然后跑真实脚本。
        """
        import argparse

        from scripts.backfill_chunk_size_stamp import run as run_backfill

        uid, nid = await _make_user_and_note(test_db)
        content = "乙" * 800
        async with test_db() as db:
            db.add(
                Chunk(
                    user_id=uid,
                    note_id=nid,
                    index=0,
                    content=content,
                    char_start=0,
                    char_end=800,
                    line_start=0,
                    line_end=0,
                    char_count=800,
                    grams=to_bigrams(content),
                    has_embedding=False,
                )
            )
            await db.commit()

        args = argparse.Namespace(dry_run=False, note=[nid], json_out="")
        assert await run_backfill(args) == 0
        out = capsys.readouterr().out
        assert "max_char_count= 800" in out, f"回填必须打印推断依据，实际输出: {out}"
        assert "(inferred)" in out, f"依据必须是 inferred（从 chunks 反推），实际输出: {out}"

        async with test_db() as db:
            note = (await db.execute(select(Note).where(Note.id == nid))).scalars().first()
        assert (note.metadata_ or {}).get("chunk_size") == 800, f"戳没打上: {note.metadata_}"

        # 幂等：再跑一次，一行都不该改
        before = dict(note.metadata_ or {})
        assert await run_backfill(args) == 0
        out2 = capsys.readouterr().out
        assert "打戳 0" in out2, f"第二次跑不该再改任何行，实际输出: {out2}"
        async with test_db() as db:
            again = (await db.execute(select(Note).where(Note.id == nid))).scalars().first()
        assert (again.metadata_ or {}) == before


# ---------------------------------------------------------------------------
# 2026-11-23 任务 C：回填 grams 之后必须重建 chunks_fts 倒排
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestGramsBackfillRebuildsFts:
    """`init_db()` 只在**实际回填了行**时 rebuild 倒排，而一旦回填就必须 rebuild

    ## 为什么这条用例必须存在（复审 D-01 的连带发现）

    `init_db()` → `_migrate_sqlite()` 每次启动都把空 `grams` 从 `content` 回填，
    但 `chunks_fts` 是**外部内容表**：倒排是独立的一份数据，补 `grams` 不会
    自动生效。改造前只在虚拟表**新建时** rebuild，于是"回填看起来修好了、
    倒排其实没更新"——`grams` 有值、`--verify` 全绿、FTS 却搜不到。
    这条用例把这个形态造成来：先让 FTS 索引建立在"空 grams"上，再 init_db。
    """

    async def test_init_db_makes_backfilled_grams_searchable(self, test_db):
        from sqlalchemy import text as sql_text

        from app import database as db_mod

        uid, nid = await _make_user_and_note(test_db)
        token = "水导"
        async with test_db() as db:
            db.add(
                Chunk(
                    user_id=uid,
                    note_id=nid,
                    index=0,
                    content="水导轴承温度不得超过七十五摄氏度",
                    char_start=0,
                    char_end=15,
                    line_start=0,
                    line_end=0,
                    char_count=15,
                    grams="",  # ← 旧写路径漏写 grams 的形态
                    has_embedding=False,
                )
            )
            await db.commit()
            # 让倒排"建立在空 grams 之上"：此时索引里没有任何词
            await db.execute(sql_text("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')"))
            await db.commit()

            hits = (
                await db.execute(sql_text("SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH :q"), {"q": token})
            ).scalar()
        assert hits == 0, "前置：grams 为空时倒排里不该有这个词（否则用例测的不是这件事）"

        # 真正的动作：init_db() → 回填 grams → 必须顺带 rebuild 倒排
        await db_mod.init_db()

        async with test_db() as db:
            grams = (await db.execute(sql_text("SELECT grams FROM chunks WHERE note_id = :n"), {"n": nid})).scalar()
            hits_after = (
                await db.execute(sql_text("SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH :q"), {"q": token})
            ).scalar()
        assert grams, "init_db() 应回填 grams"
        assert int(hits_after) == 1, f"回填 grams 后 FTS 仍搜不到（hits={hits_after}）—— 倒排没跟着重建"


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def _segments(text: str, limit: int = 500) -> list[dict]:
    from app.services.markdown_segmenter import segment_with_offsets, to_retrieval_chunks

    return to_retrieval_chunks(segment_with_offsets(text, limit))


async def _make_note_with_md(session_factory, md_text: str, *, metadata: dict | None = None) -> tuple[str, str, str]:
    """建用户 + 笔记 + 把 Markdown 写进临时 Vault，返回 (user_id, note_id, 对象名)"""
    import uuid

    from sqlalchemy import insert

    from app.config import get_settings
    from app.models.note import Note, NoteStatus, SourceType
    from app.models.user import User
    from app.services.storage_service import upload_bytes

    uid = str(uuid.uuid4())
    nid = str(uuid.uuid4())
    md_path = f"{uid}/inbox/output/markdown/{nid}.clean.md"
    async with session_factory() as db:
        await db.execute(
            insert(User).values(
                id=uid,
                email=f"{uid[:8]}@example.com",
                username=f"u{uid[:8]}",
                hashed_password="x",
                is_active=True,
            )
        )
        await db.execute(
            insert(Note).values(
                id=nid,
                user_id=uid,
                title=f"笔记 {nid[:6]}",
                source_type=SourceType.pdf.value,
                status=NoteStatus.cleaned.value,
                clean_md_path=md_path,
                metadata_=metadata,
            )
        )
        await db.commit()
    upload_bytes(get_settings().minio_bucket_markdown, md_path, md_text.encode("utf-8"))
    return uid, nid, md_path


async def _make_user_and_note(session_factory) -> tuple[str, str]:
    """建用户 + 笔记（显式按依赖顺序落库，避免 ORM flush 顺序不确定）"""
    import uuid

    from sqlalchemy import insert

    from app.models.note import Note, NoteStatus, SourceType
    from app.models.user import User

    uid = str(uuid.uuid4())
    nid = str(uuid.uuid4())
    async with session_factory() as db:
        await db.execute(
            insert(User).values(
                id=uid,
                email=f"{uid[:8]}@example.com",
                username=f"u{uid[:8]}",
                hashed_password="x",
                is_active=True,
            )
        )
        await db.execute(
            insert(Note).values(
                id=nid,
                user_id=uid,
                title=f"笔记 {nid[:6]}",
                source_type=SourceType.pdf.value,
                status=NoteStatus.cleaned.value,
            )
        )
        await db.commit()
    return uid, nid


def test_scripts_dir_is_importable():
    """`scripts` 必须可作为包导入（测试要 import index_chunks）"""
    assert os.path.isdir(os.path.join(os.path.dirname(__file__), "..", "scripts"))


# ---------------------------------------------------------------------------
# 2026-11-23 任务 C：`chunk_embedding_include_heading` 把**向量侧**接上
#
# 改动前是**半接线**：FTS 的 `grams` 已消费这个开关（`index_note_chunks` 走
# `build_chunk_embedding_text`），但 `embedding_tasks._embed_chunks_async` 只取
# `Chunk.content` ⇒ 打开开关正好造出"倒排含标题、向量不含标题"的分叉 ——
# 也就是 `build_chunk_embedding_text` 自己 docstring 警告的那种**不会报错**的
# 检索行为（向量搜不到章节名、关键词搜得到）。
#
# 这一组盯四件事：
#   1. 开关关 ⇒ 嵌入文本 == content（与改动前逐字节相同）；
#   2. 开关开 ⇒ 含 heading_path（且与 FTS 侧调的是**同一个**函数）；
#   3. `chunk_hash` 在两种状态下不同（否则 `--only-stale` 判不出脏）；
#   4. 开关关时的指纹与**改动前的算法**逐字节相同（否则现库全部指纹失效 ⇒
#      下一次 `--only-stale` 重建全部 chunk、清空 1464 条向量）。
# ---------------------------------------------------------------------------

_HEADING = "第一章 设备概述 > 1.2 保护配置"


def _unique_content(tag: str) -> str:
    """每处用不同的正文：`encode_text` 的进程级 lru_cache 以文本哈希为键，
    两个用例用同一段文本会互相命中缓存（假服务就收不到那次编码）"""
    return f"{tag} 的正文内容（{tag}-{os.getpid()}）"


class TestChunkEmbeddingTextSwitch:
    """嵌入 / 倒排文本口径的开关语义（唯一定义处：`build_chunk_embedding_text`）"""

    def test_switch_off_returns_content_verbatim(self):
        """★ 默认关 ⇒ 原样返回 content（现有库产物一个字节都不变）"""
        from app.services.chunk_service import build_chunk_embedding_text

        assert build_chunk_embedding_text(_HEADING, "正文甲。") == "正文甲。"

    def test_switch_on_prepends_heading(self, monkeypatch):
        """★ 打开后必须把章节路径拼进来（问「设备概述」这类章节名才搜得到）"""
        from app.services import chunk_service

        monkeypatch.setattr(chunk_service, "chunk_embedding_includes_heading", lambda: True)

        assert chunk_service.build_chunk_embedding_text(_HEADING, "正文甲。") == f"{_HEADING}\n正文甲。"

    def test_switch_on_without_heading_does_not_invent_words(self, monkeypatch):
        """开关开、但这块没章节路径 ⇒ 仍是 content

        不造"未知章节"这种伪词：那会让每条无章节的 chunk 共享同一个可检索词，
        凭空制造假命中（函数 docstring 里写的就是这条）。
        """
        from app.services import chunk_service

        monkeypatch.setattr(chunk_service, "chunk_embedding_includes_heading", lambda: True)

        assert chunk_service.build_chunk_embedding_text(None, "正文乙。") == "正文乙。"
        assert chunk_service.build_chunk_embedding_text("   ", "正文乙。") == "正文乙。"

    def test_flag_is_read_from_settings_not_hardcoded(self, monkeypatch):
        """★ 判据真的读配置（`Settings.chunk_embedding_include_heading`）

        只 patch 上面那个函数的话，"配置项接线"这件事根本没被测到 ——
        配置改了却没人读，是最典型的"开关看起来生效、实际什么都没发生"。
        """
        import app.config as config_mod
        from app.services import chunk_service

        on = config_mod.Settings(chunk_embedding_include_heading=True)
        monkeypatch.setattr(config_mod, "get_settings", lambda: on)
        assert chunk_service.chunk_embedding_includes_heading() is True

        off = config_mod.Settings(chunk_embedding_include_heading=False)
        monkeypatch.setattr(config_mod, "get_settings", lambda: off)
        assert chunk_service.chunk_embedding_includes_heading() is False

    def test_chunk_hash_differs_between_switch_states(self, monkeypatch):
        """★ 开关状态必须进指纹，否则打开后 `--only-stale` 判不出脏

        chunk 行本身（content / char_start / char_end）一个字都没变 ——
        只看内容与偏移的话，"打开开关"这件事对指纹完全不可见。
        """
        from app.services import chunk_service

        chunks = _segments("# 甲\n\n正文内容。")
        monkeypatch.setattr(chunk_service, "chunk_embedding_includes_heading", lambda: False)
        off = chunk_service.chunk_hash(chunks, "a.md")
        monkeypatch.setattr(chunk_service, "chunk_embedding_includes_heading", lambda: True)
        on = chunk_service.chunk_hash(chunks, "a.md")

        assert off != on, "开关翻转后指纹没变 ⇒ --only-stale 会认为没脏"
        # 同状态稳定（否则 `--only-stale` 永不命中）
        assert chunk_service.chunk_hash(chunks, "a.md") == on

    def test_chunk_hash_off_matches_legacy_formula(self, monkeypatch):
        """★★ 默认关时指纹必须与**改动前**的算法逐字节相同

        这条是本组最重要的一条：若把 `off` 也编进指纹（写个 `'0'` 标记），
        现库里的 `content_hash` 会全部失效 ⇒ 下一次 `--only-stale` 重建每一篇
        chunk 行，而 `index_note_chunks` 是**先删后插**、新行
        `has_embedding=False` ⇒ **1464 条向量全部清空**，要再跑一次 752s 的
        补嵌入才回来。默认关的语义是"库里的产物不变"，不是"看起来没变"。
        """
        import hashlib

        from app.services import chunk_service

        chunks = _segments("# 甲\n\n正文内容。")
        monkeypatch.setattr(chunk_service, "chunk_embedding_includes_heading", lambda: False)

        digest = hashlib.sha256()
        digest.update(b"a.md")
        for c in chunks:
            digest.update(c["content"].encode())
            digest.update(f"{c['char_start']}:{c['char_end']}".encode())

        assert chunk_service.chunk_hash(chunks, "a.md") == digest.hexdigest()


class _RecordingService:
    """`EmbeddingService` 的最小替身：记录**被编码的文本**，返回固定 4 维向量"""

    def __init__(self):
        from app.config import get_settings

        # 必须与配置一致：`_embed_chunks_async` 的降级守卫会比这两者
        self.loaded_model_name = get_settings().embedding_model
        self.calls: list = []

    def encode(self, texts):
        self.calls.append(list(texts))
        return [[0.1, 0.2, 0.3, 0.4] for _ in texts]


async def _seed_chunk_with_heading(test_db, *, content: str, heading: str | None) -> str:
    """建用户 + 笔记 + **一条未嵌入**的 chunk（带 heading_path）"""
    import uuid

    from app.models.chunk import Chunk

    uid, nid = await _make_user_and_note(test_db)
    cid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            Chunk(
                id=cid,
                user_id=uid,
                note_id=nid,
                index=0,
                content=content,
                heading_path=heading,
                char_start=0,
                char_end=len(content),
                line_start=0,
                line_end=0,
                char_count=len(content),
                has_embedding=False,
            )
        )
        await db.commit()
    return cid


class TestEmbedChunksConsumesSwitch:
    """`_embed_chunks_async` 必须与 FTS 同源（任务 C 的核心断言）"""

    @pytest.mark.asyncio
    async def test_switch_off_encodes_pure_content(self, test_db, monkeypatch):
        """★ 默认关：送进模型的文本就是 content（与改动前一致）"""
        from app.services import chunk_service
        from app.tasks import embedding_tasks as et

        content = _unique_content("off")
        await _seed_chunk_with_heading(test_db, content=content, heading=_HEADING)

        service = _RecordingService()
        monkeypatch.setattr(et, "_get_embedding_service", lambda: service)
        monkeypatch.setattr(chunk_service, "chunk_embedding_includes_heading", lambda: False)

        result = await et._embed_chunks_async(limit=10)

        assert result["embedded"] == 1, result
        assert service.calls == [[content]], f"编码的文本不是纯正文：{service.calls}"

    @pytest.mark.asyncio
    async def test_switch_on_encodes_heading_plus_content(self, test_db, monkeypatch):
        """★★ 打开开关：向量侧也要带上章节路径（此前只取 content ⇒ 两路分叉）

        撤掉修复（`_embed_chunks_async` 只取 `content`）这条会红：
        编码文本里没有 heading，而 FTS 的 `grams` 里有 —— 正是要消除的分叉。
        """
        from app.services import chunk_service
        from app.tasks import embedding_tasks as et

        content = _unique_content("on")
        await _seed_chunk_with_heading(test_db, content=content, heading=_HEADING)

        service = _RecordingService()
        monkeypatch.setattr(et, "_get_embedding_service", lambda: service)
        monkeypatch.setattr(chunk_service, "chunk_embedding_includes_heading", lambda: True)

        result = await et._embed_chunks_async(limit=10)

        assert result["embedded"] == 1, result
        assert service.calls == [[f"{_HEADING}\n{content}"]], (
            f"向量侧没消费开关（编码文本 = {service.calls}）—— 这会让倒排含标题、向量不含"
        )
        # 与 FTS 侧同源：同一个函数给倒排生成的就是这段文本
        assert service.calls[0][0] == chunk_service.build_chunk_embedding_text(_HEADING, content)
