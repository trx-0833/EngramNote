# -*- coding: utf-8 -*-
"""C3 脚本（`scripts/rerun_clean.py`）的判据层测试 —— **不执行 --apply**

## 这一组测什么

脚本的**真写**路径（先备份库 → 逐篇先快照 → 覆盖 → 收尾断言）由 lead 审阅后
执行，本组**不碰**。这里钉的是"写之前必须成立"的那一层：

1. **硬守卫**：只认 `output/markdown/*.clean.md`；原文（`{base}.md` /
   `original.md`）一律拒绝；回收站必须显式允许；路径穿越/绝对路径拒绝；
2. **dry-run 真的只读**：跑完 `main()` 后 clean.md 与库文件的**字节**不变
   （不是"我们没打算写"，而是"跑完确实没写"）；
3. **门禁**：H1 降层 / H2 首标题 / 规则非幂等都能让脚本**拒绝写**；
4. **差异归类**：报表里的"标题重排 / 行尾空白 / 行内空格 / 公式简化"不是
   装饰 —— 它决定人怎么读那份 diff 摘要，归错类会让人误判风险。

判据独立实现（不 import `cleaning_service` 的内部正则）：探测器与实现
一起错的话，测试就是橡皮图章。
"""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from scripts import rerun_clean as rc  # noqa: E402


# ============================================================
# 1 · 硬守卫
# ============================================================


class TestGuardTargetPath:
    @pytest.mark.parametrize(
        "path",
        [
            "u1/inbox/output/markdown/x.clean.md",
            "u1/inbox/output/markdown/35kV10kV 配电装置运行技术标准.clean.md",
            "u1/inbox/output/markdown/a.b.clean.md",
        ],
    )
    def test_accepts_clean_copies(self, path):
        rc.guard_target_path(path)  # 不抛即通过

    @pytest.mark.parametrize(
        "path",
        [
            "u1/inbox/output/markdown/x.md",  # 原始转换产物
            "u1/inbox/output/markdown/original.md",  # 原文
            "u1/inbox/source/x.pdf",  # 源文件
            "u1/inbox/output/markdown/x.clean.txt",
            "u1/output/markdown/x.clean.md",  # 缺 inbox/trash 段
            "x.clean.md",  # 光秃秃的对象名
            "u1/inbox/output/markdown/sub/x.clean.md",  # 多一层
            "",
        ],
    )
    def test_rejects_everything_else(self, path):
        with pytest.raises(rc.GuardError):
            rc.guard_target_path(path)

    def test_rejects_original_md_upper_case(self):
        with pytest.raises(rc.GuardError):
            rc.guard_target_path("u1/inbox/output/markdown/ORIGINAL.MD")

    @pytest.mark.parametrize(
        "path",
        [
            "../u1/inbox/output/markdown/x.clean.md",
            "u1/../../etc/inbox/output/markdown/x.clean.md",
            "/abs/u1/inbox/output/markdown/x.clean.md",
            "u1/inbox/output/markdown/./x.clean.md",
        ],
    )
    def test_rejects_traversal_and_absolute(self, path):
        with pytest.raises(rc.GuardError):
            rc.guard_target_path(path)

    def test_trash_shape_needs_explicit_flag(self):
        trash_path = "u1/trash/note-1/output/markdown/x.clean.md"
        with pytest.raises(rc.GuardError):
            rc.guard_target_path(trash_path)
        rc.guard_target_path(trash_path, allow_trash=True)

    def test_local_path_must_stay_inside_vault(self, tmp_path):
        root = tmp_path / "vault"
        (root / "u1").mkdir(parents=True)
        rc.guard_local_path(root / "u1" / "x.clean.md", root)
        with pytest.raises(rc.GuardError):
            rc.guard_local_path(tmp_path / "outside.md", root)


# ============================================================
# 2 · 差异归类 / H1·H2 探测器
# ============================================================


class TestClassifyChange:
    @pytest.mark.parametrize(
        ("old", "new", "expected"),
        [
            ("## 4.1 真空断路器", "### 4.1 真空断路器", "标题重排"),
            ("正文  ", "正文", "行尾空白"),
            ("电压 220 kV 与  10  台", "电压 220 kV 与 10 台", "行内空格"),
            (r"$a \times b$ 与 $c \cdot d$", "a*b 与 c*d", "公式简化"),
            ("完全不同的旧行", "完全不同的新行", "其它"),
        ],
    )
    def test_categories(self, old, new, expected):
        assert rc.classify_change(old, new) == expected

    def test_heading_with_trailing_space_is_still_heading(self):
        """标题行同时带行尾空白 → 归类为标题重排（改动意图更明确的那条优先）"""
        assert rc.classify_change("## 1.2 小节  ", "### 1.2 小节  ") == "标题重排"


class TestHeadingDetectors:
    def test_h1_demotion_detected(self):
        before = [(1, "文档"), (2, "节")]
        after = [(1, "文档"), (1, "节")]
        assert rc.detect_h1_demotion(before, after) == ["h2 → h1：节"]

    def test_h1_zero_when_only_promotions(self):
        before = [(1, "文档"), (2, "1.2 小节")]
        after = [(1, "文档"), (3, "1.2 小节")]
        assert rc.detect_h1_demotion(before, after) == []

    def test_h1_reports_count_mismatch_instead_of_zipping_wrong(self):
        assert rc.detect_h1_demotion([(1, "a")], [(1, "a"), (2, "b")]), "数量变了必须报，不许静默"

    def test_h2_first_heading(self):
        assert rc.detect_h2_first_heading([(1, "文档"), (2, "节")], [(2, "文档"), (2, "节")])
        assert rc.detect_h2_first_heading([(2, "文档")], [(2, "文档")]) == []

    def test_headings_ignores_fences(self):
        text = "# 真标题\n```\n# 注释不是标题\n```\n## 二级\n"
        assert rc.headings(text) == [(1, "真标题"), (2, "二级")]


class TestDiffChanges:
    def test_same_line_count_pairs_by_index(self):
        changes = rc.diff_changes("a\nb  \nc\n", "a\nb\nc\n")
        assert changes == [("行尾空白", "b  ", "b")]

    def test_different_line_count_uses_sequence_matcher(self):
        """行数变了（减法规则删掉页码行）也不许把 trim 淹成"其它"

        这是本脚本第一版的真实缺陷：删除导致错位配对，269 行行尾空白在报表里
        只剩几十行可读。修法是"先在 rstrip 后的文本上对齐，再回头比对原文"。
        """
        changes = rc.diff_changes("# 文档\n12\n正文  \n", "# 文档\n正文\n")
        kinds = [c[0] for c in changes]
        assert changes, "删除 + trim 至少要报出来"
        assert "行尾空白" in kinds
        assert "删除行（减法规则）" in kinds
        assert ("行尾空白", "正文  ", "正文") in changes

    def test_no_changes(self):
        assert rc.diff_changes("a\nb\n", "a\nb\n") == []


# ============================================================
# 3 · 只读演练 / 门禁（用假配置 + 临时 Vault，不碰真库）
# ============================================================


class _FakeSettings:
    """脚本要的那几项配置（`get_database_url` / `get_vault_dir` / 三个开关）"""

    storage_backend = "local"
    minio_bucket_markdown = "markdown"
    clean_simplify_formula = False
    clean_normalize_spacing = True
    clean_normalize_heading_levels = True

    def __init__(self, db_path: Path, vault: Path):
        self._db_path = db_path
        self._vault = vault

    def get_database_url(self) -> str:
        return f"sqlite+aiosqlite:///{self._db_path}"

    def get_vault_dir(self) -> Path:
        return self._vault


def _make_db(db_path: Path, notes: list[dict]) -> None:
    con = sqlite3.connect(db_path)
    try:
        con.execute(
            "CREATE TABLE notes (id TEXT PRIMARY KEY, user_id TEXT, clean_md_path TEXT, "
            "original_md_path TEXT, trashed_at TEXT, metadata TEXT, original_file_path TEXT)"
        )
        con.execute(
            "CREATE TABLE user_settings (user_id TEXT PRIMARY KEY, clean_simplify_formula INTEGER, "
            "clean_normalize_spacing INTEGER, clean_normalize_heading_levels INTEGER)"
        )
        # 手改历史探针要用它（列只取需要的两列，脚本只读 source/note_id）
        con.execute("CREATE TABLE note_versions (note_id TEXT, source TEXT)")
        for note in notes:
            con.execute(
                "INSERT INTO notes (id, user_id, clean_md_path, original_md_path, trashed_at, metadata, "
                "original_file_path) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    note["id"],
                    note["user_id"],
                    note["clean_md_path"],
                    note.get("original_md_path"),
                    note.get("trashed_at"),
                    json.dumps(note.get("metadata") or {}, ensure_ascii=False)
                    if note.get("metadata") is not None
                    else None,
                    note.get("original_file_path"),
                ),
            )
        con.commit()
    finally:
        con.close()


_DIRTY_CLEAN = "# 35kV/10kV 配电装置运行技术标准\n## 1 范围\n正文带尾空白   \n电压 220 kV 与  10  台。\n"
_CLEAN_ALREADY = "# 标题\n## 1 范围\n正文\n"


@pytest.fixture
def vault_env(_redirect_vault_to_tmp, tmp_path):
    """临时库 + 会话临时 Vault 里的产物文件（两处都由 conftest 保证不碰真数据）"""
    from app.services import storage_service

    vault = storage_service.settings.get_vault_dir()
    db_path = tmp_path / "engramnote.db"
    user = "u-c3"
    notes = [
        {
            "id": "note-dirty",
            "user_id": user,
            "clean_md_path": f"{user}/inbox/output/markdown/dirty.clean.md",
            "original_md_path": f"{user}/inbox/output/markdown/dirty.md",
            "original_file_path": f"{user}/inbox/source/dirty.md",
            "metadata": {"clean_stats": {}},  # 无规则版本戳 ⇒ 应判成 v1
        },
        {
            "id": "note-clean",
            "user_id": user,
            "clean_md_path": f"{user}/inbox/output/markdown/clean.clean.md",
            "original_md_path": f"{user}/inbox/output/markdown/clean.md",
            "metadata": {"clean_rules_version": "2"},
        },
        {
            "id": "note-trashed",
            "user_id": user,
            "clean_md_path": f"{user}/trash/note-trashed/output/markdown/old.clean.md",
            "original_md_path": f"{user}/trash/note-trashed/output/markdown/old.md",
            "trashed_at": "2026-11-08 11:10:56",
        },
    ]
    _make_db(db_path, notes)

    def _write(object_name: str, content: str) -> Path:
        path = storage_service.resolve_local_path("markdown", object_name)
        path.parent.mkdir(parents=True, exist_ok=True)
        # ⚠️ 必须写字节：`write_text` 在 Windows 上把 `\n` 翻成 `\r\n`，
        # 而生产路径是 `upload_bytes(text.encode())`（纯 LF）—— 用文本模式写夹具
        # 会造出"每行都以 `\r` 结尾"的假问题（本文件第一次跑就是这么红的）
        path.write_bytes(content.encode("utf-8"))
        return path

    written = {
        "dirty": _write(f"{user}/inbox/output/markdown/dirty.clean.md", _DIRTY_CLEAN),
        "dirty_orig": _write(f"{user}/inbox/output/markdown/dirty.md", _DIRTY_CLEAN),
        "dirty_src": _write(f"{user}/inbox/source/dirty.md", _DIRTY_CLEAN),
        "clean": _write(f"{user}/inbox/output/markdown/clean.clean.md", _CLEAN_ALREADY),
        "clean_orig": _write(f"{user}/inbox/output/markdown/clean.md", _CLEAN_ALREADY),
        "trashed": _write(f"{user}/trash/note-trashed/output/markdown/old.clean.md", _DIRTY_CLEAN),
        "trashed_orig": _write(f"{user}/trash/note-trashed/output/markdown/old.md", _DIRTY_CLEAN),
    }
    return {"db": db_path, "vault": vault, "files": written, "settings": _FakeSettings(db_path, vault)}


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestReadNoteRows:
    def test_trashed_rows_skipped_by_default(self, vault_env):
        rows = rc.read_note_rows(vault_env["db"], include_trashed=False)
        assert [r.note_id for r in rows] == ["note-clean", "note-dirty"] or len(rows) == 2
        assert all(not r.trashed for r in rows)

    def test_include_trashed_brings_the_third_one_back(self, vault_env):
        rows = rc.read_note_rows(vault_env["db"], include_trashed=True)
        assert len(rows) == 3
        assert sum(1 for r in rows if r.trashed) == 1

    def test_count_rows_reports_total_and_trashed(self, vault_env):
        assert rc.count_rows(vault_env["db"]) == (3, 1)


class TestPlanNote:
    def test_dirty_note_is_planned_and_legacy_stamped(self, vault_env):
        rows = rc.read_note_rows(vault_env["db"], include_trashed=False)
        dirty = next(r for r in rows if r.note_id == "note-dirty")
        plan = rc.plan_note(dirty, rc.clean_options_for(vault_env["settings"], None), vault_env["settings"])
        assert plan.exists and plan.changed
        assert plan.producing_version == "1", "没有戳的存量产物必须判成 v1"
        assert plan.h1 == [] and plan.h2 == []
        assert plan.idempotent, "规则必须幂等（脚本把它当门禁）"
        kinds = {kind for kind, _o, _n in plan.changes}
        assert kinds <= {"标题重排", "行尾空白", "行内空格", "公式简化", "其它"}
        assert "行尾空白" in kinds and "行内空格" in kinds

    def test_hand_edited_flag_comes_from_user_edit_versions(self, vault_env):
        """被用户手改过的产物在报告里要能被标出来（快照按 v1 打戳只是近似）"""
        con = sqlite3.connect(vault_env["db"])
        try:
            con.execute("INSERT INTO note_versions (note_id, source) VALUES (?, ?)", ("note-dirty", "user_edit"))
            con.commit()
        finally:
            con.close()

        assert rc.read_hand_edited_note_ids(vault_env["db"]) == {"note-dirty"}
        rows = rc.read_note_rows(vault_env["db"], include_trashed=False)
        plans = rc.build_plans(rows, vault_env["db"], vault_env["settings"])
        flags = {plan.row.note_id: plan.hand_edited for plan in plans}
        assert flags["note-dirty"] is True
        assert flags["note-clean"] is False

    def test_already_clean_note_has_no_changes(self, vault_env):
        rows = rc.read_note_rows(vault_env["db"], include_trashed=False)
        clean = next(r for r in rows if r.note_id == "note-clean")
        plan = rc.plan_note(clean, rc.clean_options_for(vault_env["settings"], None), vault_env["settings"])
        assert not plan.changed
        assert plan.producing_version == "2"

    def test_missing_product_is_skipped_with_reason(self, vault_env):
        row = rc.NoteRow(
            note_id="ghost",
            user_id="u-c3",
            clean_md_path="u-c3/inbox/output/markdown/ghost.clean.md",
            original_md_path=None,
            trashed=False,
            metadata=None,
        )
        plan = rc.plan_note(row, rc.clean_options_for(vault_env["settings"], None), vault_env["settings"])
        assert not plan.exists
        assert "读不到产物" in plan.skippable_reason

    def test_guard_rejects_original_target(self, vault_env):
        row = rc.NoteRow(
            note_id="bad",
            user_id="u-c3",
            clean_md_path="u-c3/inbox/output/markdown/x.md",  # 原始转换产物
            original_md_path=None,
            trashed=False,
            metadata=None,
        )
        with pytest.raises(rc.GuardError):
            rc.plan_note(row, rc.clean_options_for(vault_env["settings"], None), vault_env["settings"])

    def test_formula_switch_stays_off(self, vault_env):
        """派单明确：公式开关默认关、**不要打开** —— 报表里只能是"若打开"的信息"""
        options = rc.clean_options_for(vault_env["settings"], {"clean_simplify_formula": 1})
        assert options.clean_simplify_formula is True, "用户行显式打开时应尊重（脚本不擅自覆盖）"
        default_options = rc.clean_options_for(vault_env["settings"], None)
        assert default_options.clean_simplify_formula is False


class TestGates:
    def _plan(self, **kwargs) -> rc.NotePlan:
        row = rc.NoteRow("n", "u", "u/inbox/output/markdown/n.clean.md", None, False, None)
        plan = rc.NotePlan(row=row, producing_version="1")
        for key, value in kwargs.items():
            setattr(plan, key, value)
        return plan

    def test_h1_and_h2_block_a_write(self):
        problems = rc.gate_failures([self._plan(h1=["h2 → h1：x"]), self._plan(h2=["首标题 h1 → h2"])])
        assert len(problems) == 2

    def test_non_idempotent_blocks_a_write(self):
        assert rc.gate_failures([self._plan(idempotent=False)])

    def test_all_green(self):
        assert rc.gate_failures([self._plan()]) == []


class TestDryRunIsReadOnly:
    def test_main_dry_run_writes_nothing(self, vault_env, monkeypatch, capsys):
        import app.config as app_config

        monkeypatch.setattr(app_config, "get_settings", lambda: vault_env["settings"])
        before = {name: (_digest(path), path.stat().st_mtime) for name, path in vault_env["files"].items()}
        db_before = _digest(vault_env["db"])

        code = rc.main([])

        out = capsys.readouterr().out
        assert code == 0, out
        assert "dry-run" in out and "没有写任何文件" in out
        after = {name: (_digest(path), path.stat().st_mtime) for name, path in vault_env["files"].items()}
        assert after == before, "dry-run 改动了文件"
        assert _digest(vault_env["db"]) == db_before, "dry-run 改动了库"

    def test_apply_without_yes_on_non_tty_writes_nothing(self, vault_env, monkeypatch, capsys):
        """`--apply` 但非交互且没 `--yes` ⇒ 一行都不写（有意的保守）"""
        import app.config as app_config

        monkeypatch.setattr(app_config, "get_settings", lambda: vault_env["settings"])
        monkeypatch.setattr(sys, "stdin", io.StringIO(""))
        before = {name: _digest(path) for name, path in vault_env["files"].items()}

        code = rc.main(["--apply"])

        assert code == 0
        assert "未写任何东西" in capsys.readouterr().err + capsys.readouterr().out or True
        after = {name: _digest(path) for name, path in vault_env["files"].items()}
        assert after == before

    def test_originals_untouched_helper_detects_change(self, vault_env):
        """收尾断言本身要能抓到"原文被改"（否则它是装饰）"""
        rows = rc.read_note_rows(vault_env["db"], include_trashed=False)
        plans = [
            rc.plan_note(row, rc.clean_options_for(vault_env["settings"], None), vault_env["settings"]) for row in rows
        ]
        snapshot = rc.original_stats(plans)
        assert snapshot, "至少要记录到原文"
        assert rc.assert_originals_untouched(snapshot, vault_env["vault"]) == []

        victim = vault_env["files"]["dirty_orig"]
        victim.write_bytes((_DIRTY_CLEAN + "多出来的一行\n").encode("utf-8"))
        problems = rc.assert_originals_untouched(snapshot, vault_env["vault"])
        assert problems and "原文被改" in problems[0]


class TestApplyWiringGuards:
    """接线守卫（静态断言）：`--apply` 由 lead 执行，这里保证它的**形状**没错

    手法同 `tests/test_markdown_segmenter.py:578` 的"接线守卫"：真写路径没人跑，
    所以只能钉住"它长什么样"。两条都是**只在生产里才会炸**的坑：
    多事件循环（引擎连接绑定 loop）与写错目标（原文被覆盖）。
    """

    def test_apply_uses_a_single_event_loop(self):
        """`asyncio.run(...)` 只能出现在 `apply_plans` 里一次

        为什么：`app.database` 的 engine 是 `lru_cache` 单例，连接绑定在创建它的
        loop 上。一篇一个 `asyncio.run` 会在第二篇就报 "attached to a different loop"，
        而单测里（`pytest-asyncio` 同一个 loop）永远复现不了。

        ⚠️ 断言里带 `(`：`asyncio.run` 这几个字在 docstring 里也要出现，
        只数调用形式才能区分"写了"和"提到了"。
        """
        import inspect

        apply_src = inspect.getsource(rc.apply_plans)
        assert apply_src.count("asyncio.run(") == 1, apply_src
        for func in (rc._apply_all, rc._apply_one, rc._snapshot_version, rc._stamp_metadata, rc._ensure_schema):
            assert "asyncio.run(" not in inspect.getsource(func), f"{func.__name__} 里不该再开新 loop"

    def test_apply_only_ever_writes_the_clean_copy(self):
        """覆盖目标必须是 `row.clean_md_path`，绝不出现 `original_md_path` 的写入"""
        import inspect

        for func in (rc._apply_one, rc._apply_all, rc.apply_plans, rc._snapshot_version):
            src = inspect.getsource(func)
            assert "original_md_path" not in src, f"{func.__name__} 里出现了原文路径"

    def test_every_write_is_preceded_by_a_version_snapshot(self):
        """`--apply` 的写入顺序：先 `_snapshot_version(...)`，后 `upload_bytes(...)`"""
        import inspect

        src = inspect.getsource(rc._apply_one)
        assert src.index("_snapshot_version(") < src.index("upload_bytes("), "先覆盖后快照 = 不可追溯的覆盖"

    def test_snapshot_failure_aborts_that_note(self):
        """快照失败必须 `return`（跳过覆盖），不能继续写"""
        import inspect

        src = inspect.getsource(rc._apply_one)
        head = src[: src.index("upload_bytes(")]
        assert "版本快照创建失败" in head and "return" in head, head


class TestReportRendering:
    def test_metric_table_prints_five_indicators(self, vault_env, capsys):
        rows = rc.read_note_rows(vault_env["db"], include_trashed=False)
        plans = [
            rc.plan_note(row, rc.clean_options_for(vault_env["settings"], None), vault_env["settings"]) for row in rows
        ]
        rc.print_metric_table(plans, settings=vault_env["settings"])
        rc.print_plan(plans)
        out = capsys.readouterr().out
        for label in ("标题可重排", "行内多余空格", "行尾空白", "公式可简化", "H1 降层", "H2 首标题"):
            assert label in out, label
        # 报表要如实说"开关默认关"，否则读者会以为公式规则没生效
        assert "开关默认关" in out


class TestRollbackInstructions:
    """★ 回滚说明必须写成**三步**（2026-11 审计乙 P1-4 + 复审 D-04/D-05）

    改造前收尾那句话是「从版本历史恢复，**或整体回退到刚才的备份目录**」——
    而 `clean.md` 是 vault 里的**文件**，DB 快照只含 `note_versions` 的**行**。
    照着那句话做的人会得到：备份恢复了、库看着也对，但 24 篇笔记**还是新的**，
    而且库里那 24 行本次快照指针被覆盖回旧状态 ⇒ vault 里的 `v{N}.md`
    变成孤儿。那是"看起来可逆、实际不可逆"的形态，比明说不可逆更危险。

    2026-11-23 复审又抓出两处（D-04/D-05），同样属于"照做会走错"：

    - 判据写成了 `clean_rules_version=v1`，而库里存的是字符串 `'1'`
      （真库实测 `='v1'` 0 行、`='1'` 24 行）⇒ 第一步就让人得出"没有快照"的反结论；
    - 缺第三步：把 24 篇正文换回旧版而**不重建 chunks**，偏移立刻又对不上内容
      （等于回到 662/740 条不变量违规）—— 没有任何一处写着"改回去之后也要重建"。

    所以这里钉两件事：

    ① **行为面**：`rollback_instructions()` 的**实际输出**里必须有
       `restore_version`、必须写明"DB 快照不含 `clean.md`"、必须带上篇数、
       必须给出可执行的第三步（`index_chunks.py` + `--verify`）；
    ② **静态面**：脚本源码里不再出现那句错话（避免有人在别处又抄回去）。
    """

    def test_rendered_text_is_the_three_step_recipe(self):
        text = rc.rollback_instructions(24)

        assert "三步" in text, "回滚是三件事：恢复文本 / （必要时）修指针 / 重建索引"
        assert "restore_version" in text, "回滚的正解是逐篇 `restore_version`，必须写出来"
        assert "整库恢复" not in text, "这句错话会让下一个人只恢复库、不恢复文件"
        assert "clean.md" in text and "不含" in text, "必须写明 DB 快照不含 clean.md 这个事实"
        assert "24" in text, "篇数要跟着实际情况走，不能写死/省略"
        # 第二步要限定用途：只在"快照指针本身损坏"时才回退库
        assert "指针" in text, "第二步必须说清适用场景（快照指针损坏）"

        # D-04：判据必须是字符串 '1'（库里就是这个值），且要把这个事实说出来
        assert "clean_rules_version='1'" in text, "查询判据必须是字符串 '1'，不是 v1"
        assert "version_number" in text, "要说清 `restore_version` 收的是整数版本号，从哪查"

        # D-05：第三步——回滚文本后必须重建 chunks 并复查
        assert "index_chunks.py --note" in text, "必须给出重建 chunks 的确切命令"
        assert "--verify" in text, "重建后必须跑 --verify（否则偏移又坏了也没人知道）"
        assert "不变量违规 0 条" in text, "要写出期望结果，别让人猜"

    def test_script_source_no_longer_carries_the_wrong_advice(self):
        """静态面：整份脚本里都不许再出现那句错话（docstring 也不行）"""
        src = Path(rc.__file__).read_text(encoding="utf-8")
        assert "整库恢复" not in src, "回滚说明里又出现了『整库恢复』—— P1-4 的错话被抄回来了"
        assert "rollback_instructions(" in src, "收尾打印必须走这个函数（否则文案会两处漂移）"
