"""
chunks 与 clean.md 脱节的回归（2026-11-22 AI 审计 P0-1 的防复发机制）
=====================================================================

## 这条用例要防的事故

C3 重跑了 24 篇 `clean.md`（标题层级、行尾空白、行内空格都变了），却**没有**
重建 `chunks`。结果是全库 897 个 chunk 里 693 个（审计在 24 篇口径内量到
662/740）的 `char_start:char_end` 已不等于自身内容：

    text[char_start:char_end] != content

后果不是"索引慢"，而是引用回跳、`relevant_text` 高亮、`chunk_hash` 的
`only_stale` 判定全部指向不存在的文本 —— 而**没有任何门禁会报错**。
`scripts/index_chunks.py --verify` 当时已经存在，但没人跑它；更糟的是
该脚本自己的写路径漏写 `grams`（FTS5 倒排的唯一来源），用它重索引一次会
"偏移修好、词法检索全哑"。

因此本文件锁三件事，缺一条这条事故就能复发：

1. **漂移必须被发现**：改了 `clean.md` 之后 `verify_chunks()` 要报违规，
   重建之后要归零 —— 这是审计 P0-1 的验收判据本身；
2. **重建必须同时修好倒排**：`grams` 非空且 FTS 能搜到（防"漏写 grams"复发）；
   **反向也要锁**：`grams` 被清空 / 置 NULL 时 `--verify` 必须报问题、退出码非 0
   （2026-11-23 复审 D-01：守卫先挑 token、挑不到就整段跳过 ⇒ 恰好漏掉这个形态）；
3. **重建不该白烧算力**：正文逐字节未变的行，原向量要保留下来。

用例全部跑在 `test_db`（临时库）+ 会话临时 Vault 上，不碰真实库。
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import insert, select

from app.models.chunk import Chunk, pack_vector
from app.models.note import Note, NoteStatus, SourceType
from app.models.user import User
from app.services.fts_search_service import to_bigrams
from app.services.storage_service import upload_bytes
from scripts.index_chunks import (
    NoteResult,
    infer_chunk_size,
    reindex_note,
    run_verify,
    summary_lines,
    verify_chunks,
    verify_scope_problem,
)

#: 三段各 300 字。以 500 为上限时必然切成 3 块（任意两块加起来就超限）
_BLOCK_A = "水导轴承温度不得超过七十五摄氏度。" + "甲" * 285
_BLOCK_B = "乙" * 300
_BLOCK_C = "丙" * 300


def _doc(*blocks: str, title: str = "# 第一章 总则") -> str:
    return title + "\n\n" + "\n\n".join(blocks) + "\n"


@pytest.mark.asyncio
class TestCleanMdDriftRegression:
    """原文变了但索引没重建 —— 必须能被发现，重建后必须归零"""

    async def test_drift_is_detected_and_rebuild_clears_it(self, test_db):
        uid, nid, md_path = await _make_indexed_note(test_db, _doc(_BLOCK_A, _BLOCK_B))

        async with test_db() as db:
            note = (await db.execute(select(Note).where(Note.id == nid))).scalars().first()

        first = await reindex_note(test_db, note, chunk_size=500)
        assert first.status == "ok", first.detail
        assert first.chunks == 2, f"预期切成 2 块，实际 {first.chunks}"

        report = await verify_chunks(test_db, [nid])
        assert report.ok, f"刚落库就自证不通过: {report.problems}"

        # ---- 模拟 C3 重跑：标题层级变了、开头多了一段 ⇒ 全篇偏移漂移 ----
        await _write_md(md_path, _doc(_BLOCK_A, _BLOCK_B, title="# 第一章 总则（修订）") + "\n新增的导语段落。\n")

        drifted = await verify_chunks(test_db, [nid])
        assert not drifted.ok, "原文改过而索引未重建，verify 必须报问题"
        assert drifted.violations >= 1, f"应报不变量违规，实际 {drifted.violations} 条"

        # ---- 重建：必须归零 ----
        second = await reindex_note(test_db, note, chunk_size=500)
        assert second.status == "ok", second.detail

        healed = await verify_chunks(test_db, [nid])
        assert healed.ok, f"重建后仍有问题: {healed.problems}"
        assert healed.violations == 0, f"不变量违规应从 {drifted.violations} 归零，实际 {healed.violations}"

        # 归零不是"少校验了"，而是真的逐字节相等
        text = _doc(_BLOCK_A, _BLOCK_B, title="# 第一章 总则（修订）") + "\n新增的导语段落。\n"
        async with test_db() as db:
            rows = list(
                (await db.execute(select(Chunk).where(Chunk.note_id == nid).order_by(Chunk.index))).scalars().all()
            )
        assert rows, "重建后不应没有任何 chunk"
        for row in rows:
            assert text[row.char_start : row.char_end] == row.content, (
                f"#{row.index} 的偏移与正文不符（chars {row.char_start}-{row.char_end}）"
            )
            assert row.char_count == len(row.content)

    async def test_verify_flags_hand_edited_content(self, test_db):
        """手工改过 `content`（偏移没动）也必须被同一条判据抓到

        这类"只改正文、不改偏移"的改动最像真实事故：偏移看着合法，切片却
        指向另一段文字。判据必须是 `切片 == content`，而不是"范围在文内"。
        """
        _uid, nid, _path = await _make_indexed_note(test_db, _doc(_BLOCK_A, _BLOCK_B))
        async with test_db() as db:
            note = (await db.execute(select(Note).where(Note.id == nid))).scalars().first()
        assert (await reindex_note(test_db, note, chunk_size=500)).status == "ok"
        assert (await verify_chunks(test_db, [nid])).ok

        async with test_db() as db:
            row = (await db.execute(select(Chunk).where(Chunk.note_id == nid, Chunk.index == 0))).scalars().first()
            row.content = row.content + "被手工改过"
            await db.commit()

        report = await verify_chunks(test_db, [nid])
        assert report.violations >= 1, "content 被手工改动后必须报不变量违规"


@pytest.mark.asyncio
class TestRebuildKeepsLexicalIndex:
    """重建必须同时修好倒排 —— 这是 2026-11-22 差点踩到的第二个坑"""

    async def test_grams_written_and_fts_searchable(self, test_db):
        """`grams` 必须非空且与 `to_bigrams(content)` 逐字节一致

        历史事故：脚本自己的写路径**没有**写 `grams`（只有清洗流程用的
        `chunk_service.index_note_chunks` 写）。于是用脚本重索引一次，
        偏移全部正确、`chunks` 行行完整，而 FTS5 倒排全是 NULL ——
        检索静默退化为"只命中 0 条"，不会报错。
        """
        _uid, nid, _path = await _make_indexed_note(test_db, _doc(_BLOCK_A, _BLOCK_B))
        async with test_db() as db:
            note = (await db.execute(select(Note).where(Note.id == nid))).scalars().first()
        assert (await reindex_note(test_db, note, chunk_size=500)).status == "ok"

        async with test_db() as db:
            rows = list((await db.execute(select(Chunk).where(Chunk.note_id == nid))).scalars().all())
            assert rows
            for row in rows:
                assert row.grams, f"#{row.index} 的 grams 为空 —— 倒排会静默失效"
                assert row.grams == to_bigrams(row.content), (
                    f"#{row.index} 的 grams 与 to_bigrams(content) 不一致（口径分叉）"
                )

    async def test_fts_match_hits_after_rebuild(self, test_db):
        """重建后 `chunks_fts` 必须能按真实词搜到（外部内容表 JOIN 回 chunks）"""
        from sqlalchemy import text as sql_text

        _uid, nid, _path = await _make_indexed_note(test_db, _doc(_BLOCK_A, _BLOCK_B))
        async with test_db() as db:
            note = (await db.execute(select(Note).where(Note.id == nid))).scalars().first()
        assert (await reindex_note(test_db, note, chunk_size=500)).status == "ok"

        async with test_db() as db:
            has_fts = (
                await db.execute(sql_text("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks_fts'"))
            ).first()
            if not has_fts:  # 精简 SQLite 构建可能没有 FTS5
                pytest.skip("当前 SQLite 构建没有 FTS5")
            hits = (
                await db.execute(
                    sql_text(
                        "SELECT COUNT(*) FROM chunks_fts f JOIN chunks c ON c.chunk_rowid = f.rowid "
                        "WHERE chunks_fts MATCH :q"
                    ),
                    {"q": '"水导"'},
                )
            ).scalar()
        assert hits and hits >= 1, "重建后 FTS 搜不到原本存在的词（倒排未同步）"


@pytest.mark.asyncio
class TestVerifyCatchesDeadLexicalIndex:
    """`grams` 空了 = 倒排不可用 —— 这正是旧脚本重索引后产生的形态（2026-11-23 复审 D-01）

    守卫本体（`grams` 有值但 FTS 命中 0 条）此前是有效的（DROP 掉 FTS 索引能红），
    坏的是**入口判据**：它先在 `WHERE grams <> ''` 里挑 token、挑不到就整段跳过 ⇒
    整表 `grams` 为空时它一句话都不说，还打印"不变量与覆盖率全部通过"、退出码 0。
    而"整表 `grams` 为空"恰好就是它要挡的那次事故（旧脚本 `Chunk(...)` 不带 `grams`）。

    所以这里钉两件事：空/NULL **本身**必须报问题；CLI 的**退出码**必须非 0。
    """

    async def test_empty_grams_is_reported(self, test_db):
        from sqlalchemy import text as sql_text

        _uid, nid, _path = await _make_indexed_note(test_db, _doc(_BLOCK_A, _BLOCK_B))
        async with test_db() as db:
            note = (await db.execute(select(Note).where(Note.id == nid))).scalars().first()
        assert (await reindex_note(test_db, note, chunk_size=500)).status == "ok"
        assert (await verify_chunks(test_db, [nid])).ok, "前置：刚重建完必须是绿的"

        # `NULL` 是历史事故的原样（旧脚本插入时不带 grams），`''` 是同义形态
        for expr in ("NULL", "''"):
            async with test_db() as db:
                await db.execute(sql_text(f"UPDATE chunks SET grams = {expr} WHERE note_id = :nid"), {"nid": nid})
                await db.commit()

            report = await verify_chunks(test_db, [nid])
            assert not report.ok, f"grams = {expr} 时 verify 必须报问题（此前会静默通过）"
            assert any("倒排不可用" in p for p in report.problems), report.problems

    async def test_cli_verify_exits_nonzero(self, test_db, capsys):
        """门禁命令是 `python scripts/index_chunks.py --verify`，退出码必须跟着问题走"""
        import argparse

        from sqlalchemy import text as sql_text

        _uid, nid, _path = await _make_indexed_note(test_db, _doc(_BLOCK_A, _BLOCK_B))
        async with test_db() as db:
            note = (await db.execute(select(Note).where(Note.id == nid))).scalars().first()
        assert (await reindex_note(test_db, note, chunk_size=500)).status == "ok"

        code_ok = await run_verify(argparse.Namespace(note=[nid]))
        assert code_ok == 0, "前置：干净的库上 --verify 必须退出 0"
        assert "全部通过" in capsys.readouterr().out

        async with test_db() as db:
            await db.execute(sql_text("UPDATE chunks SET grams = '' WHERE note_id = :nid"), {"nid": nid})
            await db.commit()

        code_bad = await run_verify(argparse.Namespace(note=[nid]))
        out = capsys.readouterr().out
        assert code_bad != 0, "grams 全空时 --verify 必须非 0（否则门禁是假绿）"
        assert "倒排不可用" in out, f"红的理由必须是倒排不可用，实际输出: {out}"
        assert "全部通过" not in out


@pytest.mark.asyncio
class TestRebuildPreservesEmbeddings:
    """正文逐字节未变的行，向量不该被丢掉"""

    async def test_unchanged_contents_keep_their_vectors(self, test_db):
        """在**文末**追加内容：前两块正文不变 ⇒ 它们的向量应被原地保留

        为什么这条重要：重建走的是 `chunk_service.index_note_chunks` 的
        "先删后插"，新行一律 `has_embedding=False`。若不回填，每次修一次偏移
        都要把全库 897 条向量重算一遍（bge-m3 4.3GB，本机余量不足时根本跑不了），
        于是"修偏移"在实践中就变成了"不敢修"。
        """
        _uid, nid, _path = await _make_indexed_note(test_db, _doc(_BLOCK_A, _BLOCK_B, _BLOCK_C))
        async with test_db() as db:
            note = (await db.execute(select(Note).where(Note.id == nid))).scalars().first()
        assert (await reindex_note(test_db, note, chunk_size=500)).status == "ok"

        blob = pack_vector([0.1, 0.2, 0.3, 0.4])
        async with test_db() as db:
            rows = list(
                (await db.execute(select(Chunk).where(Chunk.note_id == nid).order_by(Chunk.index))).scalars().all()
            )
            assert len(rows) == 3, f"预期 3 块，实际 {len(rows)}"
            for row in rows:
                row.embedding = blob
                row.embedding_model = "test-model"
                row.embedding_dim = 4
                row.has_embedding = True
            await db.commit()

        # 文末追加一小段：会并进最后一块，前两块正文逐字节不变
        await _write_md(_path, _doc(_BLOCK_A, _BLOCK_B, _BLOCK_C) + "\n附：一段补充说明。\n")
        result = await reindex_note(test_db, note, chunk_size=500)
        assert result.status == "ok", result.detail
        assert result.carried == 2, f"应保留 2 条向量，实际 {result.carried}"
        assert result.pending_embedding == 1, f"应有 1 条待重嵌入，实际 {result.pending_embedding}"

        async with test_db() as db:
            rows = list(
                (await db.execute(select(Chunk).where(Chunk.note_id == nid).order_by(Chunk.index))).scalars().all()
            )
        assert [r.has_embedding for r in rows] == [True, True, False], (
            f"向量保留标记不符: {[r.has_embedding for r in rows]}"
        )
        assert rows[0].embedding == blob and rows[1].embedding == blob
        assert rows[2].embedding is None, "正文变了的行必须留空，不能留旧向量"
        assert rows[2].embedding_model is None


class TestInferChunkSize:
    """分块粒度按篇沿用，不擅自改检索粒度"""

    def test_row_over_hard_limit_proves_larger_size(self):
        """有一行 `char_count > 500` ⇒ 当初的 limit 不可能是 500（limit 是硬上限）"""
        assert infer_chunk_size(max_char_count=800, existing_rows=53, rows_at_default=87, default=500) == 800

    def test_rows_not_fewer_than_default_keeps_default(self):
        """按默认粒度重新分段不会比现有行更少 ⇒ 当初就是默认粒度"""
        assert infer_chunk_size(max_char_count=497, existing_rows=28, rows_at_default=26, default=500) == 500

    def test_unknown_when_fewer_rows_than_default(self):
        """现有行数少于默认粒度下的行数 ⇒ 说明当初的块更大"""
        assert infer_chunk_size(max_char_count=480, existing_rows=10, rows_at_default=18, default=500) == 800


# ---------------------------------------------------------------------------
# 2026-11-23 复审 D-08：`--note` 拼错 ⇒ 不许报绿
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestVerifyScopeIsNotEmpty:
    """`--verify --note <拼错的 id>` 曾经打印"0 篇 / 0 个 chunk 全部通过"、exit 0

    `--verify` 是这条链上**唯一**的门禁，而作用域参数可以让它校验 0 条：
    一个手滑的 id 就换来一个与"全部检查通过"无法区分的绿色。空范围不是
    "没什么可查"，是**查了个寂寞** —— 判据必须落在代码里。
    """

    async def test_unknown_note_id_is_a_problem(self, test_db):
        _uid, nid, _path = await _make_indexed_note(test_db, _doc(_BLOCK_A))
        async with test_db() as db:
            note = (await db.execute(select(Note).where(Note.id == nid))).scalars().first()
        assert (await reindex_note(test_db, note, chunk_size=500)).status == "ok"
        assert (await verify_chunks(test_db, [nid])).ok, "前置：正常的库必须是绿的"

        report = await verify_chunks(test_db, ["这是拼错的-id"])
        assert not report.ok, "指定的笔记一篇都没匹配到，verify 不许报绿"
        assert report.notes_checked == 0
        assert report.requested_missing == ["这是拼错的-id"]
        assert any("--note" in p and "都没被校验" in p for p in report.problems), report.problems

    async def test_cli_verify_exits_nonzero_on_typo(self, test_db, capsys):
        """门禁命令的**退出码**是最终判据：拼错 id 必须非 0"""
        import argparse

        code = await run_verify(argparse.Namespace(note=["拼错的-note-id"]))
        out = capsys.readouterr().out
        assert code != 0, f"--note 拼错时 --verify 必须非 0，实际 {code}；输出: {out}"
        assert "都没被校验" in out, f"红得要说清理由，实际输出: {out}"
        assert "全部通过" not in out

    async def test_partial_miss_is_a_warning_not_a_failure(self, test_db, capsys):
        """只有一个 id 写错时：其余篇照样校验（绿），但要警告少查了哪些

        否则"少查一篇"会静默通过 —— 判据就会从"拼错就红"退化成
        "只要有一个 id 对就绿"，那等于把 D-08 换个形状搬回来。
        """
        import argparse

        _uid, nid, _path = await _make_indexed_note(test_db, _doc(_BLOCK_A))
        async with test_db() as db:
            note = (await db.execute(select(Note).where(Note.id == nid))).scalars().first()
        assert (await reindex_note(test_db, note, chunk_size=500)).status == "ok"

        code = await run_verify(argparse.Namespace(note=[nid, "拼错的-note-id"]))
        out = capsys.readouterr().out
        assert code == 0, f"有一篇真校验到、且它干净 ⇒ 绿；输出: {out}"
        assert "[警告]" in out and "拼错的-note-id" in out, f"少查的那篇必须点名，实际: {out}"


class TestVerifyScopeJudgement:
    """判据本体 + 接线（同步用例，不需要数据库）"""

    def test_scope_judgement_unit(self):
        """只有"指定了范围却没有一篇被校验"才算失败"""
        assert verify_scope_problem(None, 0) is None, "全库校验 0 篇是合法状态（空库/首次部署）"
        assert verify_scope_problem([], 0) is None
        assert verify_scope_problem(["a"], 1) is None
        problem = verify_scope_problem(["a", "b"], 0)
        assert problem and "--note" in problem and "a" in problem

    def test_scope_judgement_is_wired_into_verify(self):
        """接线守卫：判据必须由 `verify_chunks` 调用

        只写一个纯函数而不调用，等于什么都没做；这条静态断言让"撤掉那行调用"
        直接变红（`tests/test_cleaning_rule_version_rerun_script.py` 同款手法）。
        """
        import inspect

        assert "verify_scope_problem(" in inspect.getsource(verify_chunks)


# ---------------------------------------------------------------------------
# 2026-11-23 复审 D-07：dry-run 的汇总必须与真实执行同源
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestDryRunSummaryMatchesRealRun:
    """`--dry-run` 曾报"写入 34 篇 / 892 chunk / **待重嵌入 892**"，
    而真实结果是"639 搬回 + 253 待补"

    原因不是数据错，而是 dry-run 分支里**另写了一套估算**
    （`pending_embedding = len(chunks)`），与真写路径的判据不是同一份。
    改法是复用真写路径的判断（`_carry_decisions`），dry-run 只是不落库。
    """

    async def test_dry_run_reports_the_same_split_as_the_real_run(self, test_db):
        _uid, nid, path = await _make_indexed_note(test_db, _doc(_BLOCK_A, _BLOCK_B, _BLOCK_C))
        async with test_db() as db:
            note = (await db.execute(select(Note).where(Note.id == nid))).scalars().first()
        assert (await reindex_note(test_db, note, chunk_size=500)).status == "ok"

        blob = pack_vector([0.1, 0.2, 0.3, 0.4])
        async with test_db() as db:
            rows = list(
                (await db.execute(select(Chunk).where(Chunk.note_id == nid).order_by(Chunk.index))).scalars().all()
            )
            assert len(rows) == 3
            for row in rows:
                row.embedding = blob
                row.embedding_model = "test-model"
                row.embedding_dim = 4
                row.has_embedding = True
            await db.commit()

        # 文末追加一小段：前两块正文逐字节不变、最后一块变 ⇒ 真实结果 2 搬回 / 1 待补
        await _write_md(path, _doc(_BLOCK_A, _BLOCK_B, _BLOCK_C) + "\n附：一段补充说明。\n")

        dry = await reindex_note(test_db, note, chunk_size=500, dry_run=True)
        assert (dry.carried, dry.pending_embedding) == (2, 1), (
            f"dry-run 必须给出与真实执行相同的拆分，实际 搬回 {dry.carried} / 待补 {dry.pending_embedding}"
            "（旧实现是 搬回 0 / 待补 3）"
        )

        # dry-run 不许改库：行数、向量标记、正文都没变
        async with test_db() as db:
            after_dry = list(
                (await db.execute(select(Chunk).where(Chunk.note_id == nid).order_by(Chunk.index))).scalars().all()
            )
        assert len(after_dry) == 3
        assert all(r.has_embedding for r in after_dry), "dry-run 不该动向量标记"

        real = await reindex_note(test_db, note, chunk_size=500)
        assert real.status == "ok", real.detail
        assert (real.carried, real.pending_embedding) == (dry.carried, dry.pending_embedding), (
            "同一批数据、同一条判据 ⇒ dry-run 与真写的两个数必须一致"
        )


class TestSummaryLinesWording:
    """汇总的**动词**也不能骗人：dry-run 一行都没写，就不许用完成时态说"写入" """

    def _results(self, **overrides) -> list[NoteResult]:
        base = dict(
            note_id="n1",
            title="t",
            chunk_size=500,
            chunks=892,
            old_rows=892,
            carried=639,
            pending_embedding=253,
            status="ok",
        )
        base.update(overrides)
        return [NoteResult(**base)]

    def _text(self, **kwargs) -> str:
        return "\n".join(summary_lines(self._results(), **kwargs))

    def test_dry_run_does_not_claim_a_write(self):
        text = self._text(dry_run=True, only_stale=False)
        assert "计划写入 1 篇 / 892 个 chunk" in text, text
        assert "完成: 写入" not in text, f"dry-run 什么都没写，不许说『完成: 写入』: {text}"
        assert "dry-run" in text, "同一行里就要标明这是演练，不要让人读到末尾才发现"

    def test_real_run_says_written(self):
        text = self._text(dry_run=False, only_stale=False)
        assert "完成: 写入 1 篇 / 892 个 chunk" in text, text
        assert "dry-run" not in text

    def test_both_modes_report_identical_vector_numbers(self):
        """两种模式的**向量拆分**必须逐字相同（口径同源，D-07 的核心主张）"""
        line = "向量: 原样保留 639 条，待重嵌入 253 条"
        assert line in self._text(dry_run=True, only_stale=False)
        assert line in self._text(dry_run=False, only_stale=False)


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


async def _make_indexed_note(session_factory, md_text: str) -> tuple[str, str, str]:
    """建用户 + 笔记 + clean.md，返回 (user_id, note_id, 对象名)"""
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
            )
        )
        await db.commit()

    await _write_md(md_path, md_text)
    return uid, nid, md_path


async def _write_md(object_name: str, md_text: str) -> None:
    """把 Markdown 写进**临时 Vault**（conftest 已把 VAULT_DIR 指向 tmp 目录）"""
    from app.config import get_settings

    upload_bytes(get_settings().minio_bucket_markdown, object_name, md_text.encode("utf-8"))
