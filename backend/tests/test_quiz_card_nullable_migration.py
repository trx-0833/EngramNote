# -*- coding: utf-8 -*-
"""`quiz_items.card_id` 改可空 —— 重建逻辑的测试

## 为什么补这条测试

第一版重建**把副本的 schema 搞坏了**，而**没有任何测试拦住它** ——
是靠「跑真实数据」才暴露的。损坏形态（实测）：

| 症状 | 实测 |
|---|---|
| 旧表没删掉 | `_quiz_items_pre013` 仍有 3523 行 |
| 新表没数据 | `quiz_items` 0 行 |
| **外键被改写** | `review_logs.quiz_id` 指向了临时表 |
| 产生悬空 | 178 条 `review_logs` 对不上 `quiz_items` |

根因：SQLite 在 `ALTER TABLE ... RENAME TO` 时**改写其它表里指向它的外键**。

## ★ 样本用**合成 schema**，不用真库（2026-10-22 改）

原先直接拿真库当样本，前置断言「真库当前是 NOT NULL」。
**真库已经迁移过了** ⇒ 那个前置条件不再成立。

与其删掉断言（那就变成空转），改成**自己造样本**。合成 schema 比真库**更好**：
这三个 SQLite 行为只取决于**结构特征**，与业务列无关 ——

1. 一张有 `card_id NOT NULL` 的表；
2. **另一张表有指向它的外键**（触发「外键被改写」）；
3. **表上有索引**（触发「索引撞名」）。

（第一版曾试图「复制真库再把 NOT NULL 加回去」，那条正则把 DDL 改坏了 ——
合成 schema 没有这个问题。）

## 被测的是哪个实现

`_migrate_sqlite`（开发态启动迁移）里那段重建**已经删掉**了 ——
它在真实 schema 上连撞 SQLite 三个特有行为，改成只记 WARNING。
真正的重建实现在 `backend/scripts/make_quiz_card_id_nullable.py`，
这条测试**直接调它的 `migrate()`** —— 被测的就是会跑的那份代码。
"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]

#: 合成样本：结构与真实 schema 的**关键特征**一致
SCHEMA = """
CREATE TABLE knowledge_cards (id VARCHAR NOT NULL PRIMARY KEY, note_id VARCHAR);
CREATE TABLE quiz_items (
    id VARCHAR NOT NULL PRIMARY KEY,
    card_id VARCHAR NOT NULL REFERENCES knowledge_cards(id),
    question TEXT NOT NULL,
    interval INTEGER DEFAULT 0
);
CREATE INDEX ix_quiz_items_card_id ON quiz_items (card_id);
CREATE INDEX ix_quiz_items_question ON quiz_items (question);
CREATE TABLE review_logs (
    id VARCHAR NOT NULL PRIMARY KEY,
    quiz_id VARCHAR REFERENCES quiz_items(id),
    card_id VARCHAR REFERENCES knowledge_cards(id)
);
"""


def _load_script():
    """按路径加载 `scripts/make_quiz_card_id_nullable.py`

    ⚠️ 不能 `import scripts.xxx`：`scripts/` 不是包（没有 `__init__.py`）。
    """
    path = BACKEND / "scripts" / "make_quiz_card_id_nullable.py"
    spec = importlib.util.spec_from_file_location("_mk_nullable", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_mk_nullable"] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_sample(dst: Path) -> None:
    """造一份待迁移的样本（`card_id` 是 NOT NULL，且有入向外键与索引）"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(dst)
    try:
        con.executescript(SCHEMA)
        con.execute("INSERT INTO knowledge_cards (id, note_id) VALUES ('k1', 'n1')")
        for i in range(5):
            con.execute(
                "INSERT INTO quiz_items (id, card_id, question, interval) VALUES (?,?,?,?)",
                (f"q{i}", "k1", f"题目{i}", i),
            )
        con.execute("INSERT INTO review_logs (id, quiz_id, card_id) VALUES ('r1','q0','k1')")
        con.commit()
    finally:
        con.close()


def _table_names(con: sqlite3.Connection) -> set[str]:
    return {
        r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'") if not r[0].startswith("sqlite_")
    }


def _fk_map(con: sqlite3.Connection) -> dict[str, str]:
    out: dict[str, str] = {}
    for t in _table_names(con):
        for fk in con.execute(f'PRAGMA foreign_key_list("{t}")'):
            out[f"{t}.{fk[3]}"] = fk[2]
    return out


def _snapshot(db: Path) -> dict:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return {
            "tables": _table_names(con),
            "fks": _fk_map(con),
            "rows": con.execute("SELECT count(*) FROM quiz_items").fetchone()[0],
            "card_notnull": {r[1]: r[3] for r in con.execute("PRAGMA table_info(quiz_items)")}["card_id"],
            "columns": {r[1] for r in con.execute("PRAGMA table_info(quiz_items)")},
            "indexes": {
                r[0]
                for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' "
                    "AND tbl_name='quiz_items' AND name NOT LIKE 'sqlite_%'"
                )
            },
            # 数据内容也要在（不只行数 —— 拷错列时行数是对的）
            "questions": sorted(r[0] for r in con.execute("SELECT question FROM quiz_items")),
        }
    finally:
        con.close()


def test_rebuild_makes_card_id_nullable_without_damage():
    """★ 反空转：七项都要查（可空 / 行数 / 内容 / 列 / 残留表 / 索引 / 外键指向）"""
    with tempfile.TemporaryDirectory() as tmp:
        scratch = Path(tmp) / "_scratch_copy" / "db" / "engram.db"
        _make_sample(scratch)

        before = _snapshot(scratch)
        # 前置：样本确实具备会触发那三个 bug 的结构（否则测试空转）
        assert before["card_notnull"] == 1, "样本不是 NOT NULL —— 会空转"
        assert before["rows"] == 5
        assert before["fks"].get("review_logs.quiz_id") == "quiz_items", (
            "样本缺少「别的表指向 quiz_items」的外键 —— 测不出外键被改写那个 bug"
        )
        assert len(before["indexes"]) == 2, "样本索引数不对"

        rc = _load_script().migrate(scratch)
        assert rc == 0, f"重建脚本返回 {rc}（非 0 表示它自己的自检没通过）"

        after = _snapshot(scratch)

        assert after["card_notnull"] == 0, "card_id 仍然 NOT NULL —— 重建没生效"
        assert after["rows"] == before["rows"], "行数变了 —— 数据没拷过去或拷重了"
        assert after["questions"] == before["questions"], "题目内容变了（拷错列？）"
        assert after["columns"] == before["columns"], (
            f"列集合变了：多了 {after['columns'] - before['columns']}，少了 {before['columns'] - after['columns']}"
        )
        assert after["tables"] == before["tables"], (
            f"表清单变了：多了 {after['tables'] - before['tables']}，少了 {before['tables'] - after['tables']}"
        )
        assert after["indexes"] == before["indexes"], (
            f"索引集合变了：多了 {after['indexes'] - before['indexes']}，少了 {before['indexes'] - after['indexes']}"
        )
        changed = {
            k: (before["fks"].get(k), after["fks"].get(k))
            for k in set(before["fks"]) | set(after["fks"])
            if before["fks"].get(k) != after["fks"].get(k)
        }
        assert not changed, (
            f"外键指向被改写了：{changed}\n"
            "  典型原因：`ALTER TABLE ... RENAME TO` 前没开 "
            "`PRAGMA legacy_alter_table=ON`。"
        )


def test_rebuild_is_idempotent():
    """已经可空时再跑一次不该有任何变化"""
    with tempfile.TemporaryDirectory() as tmp:
        scratch = Path(tmp) / "_scratch_copy" / "db" / "engram.db"
        _make_sample(scratch)
        mod = _load_script()

        assert mod.migrate(scratch) == 0
        first = _snapshot(scratch)
        assert mod.migrate(scratch) == 0
        second = _snapshot(scratch)
        assert first == second, "重复跑重建改变了数据库状态 —— 不幂等"


def test_script_refuses_real_db_without_confirmation():
    """★ 守卫：不显式确认时，指向真库必须拒绝（这是唯一会改 schema 的脚本）"""
    mod = _load_script()
    if not mod.REAL_DB.exists():
        pytest.skip("真库不存在")
    with pytest.raises(SystemExit):
        mod.migrate(mod.REAL_DB)
    with pytest.raises(SystemExit):
        mod.migrate(mod.REAL_DB, confirm_real_db="D:/some/wrong/path.db")


def test_script_refuses_non_copy_dir():
    """守卫第二道：不在 `_` 开头的可弃目录里也要拒绝"""
    mod = _load_script()
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "not_a_copy" / "db" / "x.db"
        _make_sample(target)
        with pytest.raises(SystemExit):
            mod.migrate(target)


# ============================================================
# 4 · 迁移双路径等价（2026-11 审计乙 P1-6）
# ============================================================
#
# ## 这一组测什么
#
# schema 有**两条路**，而它们此前并不等价：
#
#   全新库  ── `create_all` 按 ORM 建表（新机器 / 开发库 / 每个测试库）
#   老库    ── `_migrate_sqlite` 用 `ALTER TABLE ... DEFAULT 0` 补列（真库）
#
# `quiz_items.is_shadow` 的两种建法在**列默认值**上分叉：老库
# `BOOLEAN NOT NULL DEFAULT 0`，全新库 `BOOLEAN NOT NULL`（没有默认）——
# 因为 ORM 侧原来只有 Python 的 `default=False`。审计实测的后果：
#
#   老库: INSERT INTO quiz_items(... 不写 is_shadow ...) → 成功，填 0
#   新库: 同一条 INSERT                                   → IntegrityError
#
# ORM 正常路径会显式带上该列，所以应用不炸；炸的是裸 SQL / `INSERT … SELECT` /
# 行拷贝 —— **开发库炸、生产库不炸**，最难查的一类偏差。
# `llm_calls.cached`（上一批的列）是同一个毛病，本组一并用同一把尺子量。
#
# ## 做法（与审计的离线实验同构）
#
# 两个**临时目录**里的库，跑同一个 `Base.metadata.create_all`：
#   - `fresh.db` 就停在 create_all 这一步；
#   - `old.db` 再把本批的列 `DROP COLUMN` 掉，然后跑**生产启动路径的同一个**
#     `database._migrate_sqlite` 把列补回来（= 真库当年经历的那次 ALTER）。
# 然后逐列比 `PRAGMA table_info` 的 `(type, notnull, dflt_value)`，最后各做一次
# **裸 INSERT**（绕过 ORM）。断言的是"两条路等价"，而不是"某条路能跑"。

#: 本批（A2 `qa_turns.citation_audit` / A4 `prompt_version` / B1 `is_shadow`+`content_hash` /
#: C2 `clean_rules_version`）新增的 7 列，外加上一批同病的 `llm_calls.cached`。
MIGRATED_COLUMNS: dict[str, list[str]] = {
    "llm_calls": ["prompt_version", "cached"],
    "llm_cache": ["scene", "prompt_version"],
    "quiz_items": ["is_shadow", "content_hash"],
    "note_versions": ["clean_rules_version"],
    "qa_turns": ["citation_audit"],
}

#: 已知有"列默认值"的列（`NOT NULL DEFAULT 0`）。其余补列都可空、无默认。
EXPECTED_SERVER_DEFAULTS = {
    ("quiz_items", "is_shadow"): "0",
    ("llm_calls", "cached"): "0",
}


def _db_url(path: Path) -> str:
    return f"sqlite+aiosqlite:///{path.as_posix()}"


async def _build_old_schema(path: Path, *, then_migrate: bool) -> None:
    """建库：`create_all` 建全量 schema，可选地"退回本批之前"再跑补列迁移"""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    import app.models  # noqa: F401 — 注册全部表定义（Base.metadata 只含已导入的模型）
    from app.database import Base, _migrate_sqlite

    def _drop_batch_columns(sync_conn) -> None:
        for table, columns in MIGRATED_COLUMNS.items():
            for column in columns:
                sync_conn.execute(text(f'ALTER TABLE {table} DROP COLUMN "{column}"'))

    engine = create_async_engine(_db_url(path))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            if then_migrate:
                await conn.run_sync(_drop_batch_columns)
                # ⚠️ 生产启动路径用的是同一个函数（`init_db()` → `_migrate_sqlite`）。
                # 自己另写一份 ALTER 就等于测"我的副本"而不是"会跑的那份代码"。
                await _migrate_sqlite(conn)
    finally:
        await engine.dispose()


def _table_info(path: Path, table: str) -> dict[str, dict]:
    """`{列名: {"type", "notnull", "dflt"}}` —— 与 `PRAGMA table_info` 一一对应"""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return {
            row[1]: {"type": row[2], "notnull": int(row[3]), "dflt": row[4]}
            for row in con.execute(f'PRAGMA table_info("{table}")')
        }
    finally:
        con.close()


def _make_two_dbs(tmp: str) -> tuple[Path, Path]:
    import asyncio

    fresh = Path(tmp) / "fresh.db"
    old = Path(tmp) / "old.db"
    asyncio.run(_build_old_schema(fresh, then_migrate=False))
    asyncio.run(_build_old_schema(old, then_migrate=True))
    return fresh, old


def _bare_insert(path: Path) -> tuple[int, int]:
    """绕过 ORM 的裸 INSERT（**故意不写**那两列的默认值），返回落库后的值"""
    con = sqlite3.connect(str(path))
    try:
        con.execute(
            "INSERT INTO quiz_items "
            "(id, user_id, question, answer, question_type, difficulty, "
            " interval, repetition, easiness_factor, review_count) "
            "VALUES ('q1', 'u1', '题干', '答案', 'choice', 'medium', 1, 0, 2.5, 0)"
        )
        con.execute("INSERT INTO llm_calls (id, success) VALUES ('c1', 1)")
        con.commit()
        is_shadow = con.execute("SELECT is_shadow FROM quiz_items WHERE id = 'q1'").fetchone()[0]
        cached = con.execute("SELECT cached FROM llm_calls WHERE id = 'c1'").fetchone()[0]
        return int(is_shadow), int(cached)
    finally:
        con.close()


def test_alter_path_and_create_all_agree_column_by_column():
    """★ 两条路建出来的这几张表必须**逐列**等价

    反空转：先断言"确实把列 DROP 掉了"（否则老库就是全新库，比了个寂寞），
    再逐列比 `(type, notnull, dflt_value)`。
    """
    with tempfile.TemporaryDirectory() as tmp:
        fresh, old = _make_two_dbs(tmp)

        for table, batch_columns in MIGRATED_COLUMNS.items():
            fresh_cols = _table_info(fresh, table)
            old_cols = _table_info(old, table)

            # 前置：两边的列集合都齐（老库那几列确实是被迁移**补回来**的）
            for column in batch_columns:
                assert column in fresh_cols, f"{table}.{column} 在全新库里都没有 —— 样本有问题"
                assert column in old_cols, f"{table}.{column} 没被 `_migrate_sqlite` 补回来 —— 迁移漏了"
            assert set(fresh_cols) == set(old_cols), (
                f"{table} 列集合不等价：只在全新库 {sorted(set(fresh_cols) - set(old_cols))}，"
                f"只在迁移后 {sorted(set(old_cols) - set(fresh_cols))}"
            )

            diff = {name: (fresh_cols[name], old_cols[name]) for name in old_cols if fresh_cols[name] != old_cols[name]}
            assert not diff, (
                f"{table} 两条路径不等价（全新库 vs ALTER 补列）：{diff}\n"
                '  典型原因：ORM 缺 `server_default=text("0")` —— '
                "`PRAGMA table_info` 的 dflt_value 在全新库为 None、在老库为 0，"
                "于是不写该列的裸 INSERT 在开发库炸 IntegrityError、在生产库成功。"
            )

            for (expected_table, column), expected in EXPECTED_SERVER_DEFAULTS.items():
                if expected_table != table:
                    continue
                assert fresh_cols[column]["dflt"] == expected, f"{table}.{column} 全新库缺列默认 {expected}"
                assert old_cols[column]["dflt"] == expected, f"{table}.{column} 迁移后列默认不是 {expected}"


def test_bare_insert_omitting_defaulted_columns_works_on_both_paths():
    """★ 不写 `is_shadow` / `cached` 的裸 INSERT 在两条路上都必须成功

    这是 P1-6 的**用户可见形态**：同一句 SQL 在开发库炸、在生产库不炸。
    迁移前后都要成立，且填进去的值必须是 0（"非影子" / "未命中缓存"）。
    """
    with tempfile.TemporaryDirectory() as tmp:
        fresh, old = _make_two_dbs(tmp)

        fresh_values = _bare_insert(fresh)
        old_values = _bare_insert(old)

        assert fresh_values == (0, 0), f"全新库裸 INSERT 落库值不对: {fresh_values}"
        assert old_values == (0, 0), f"老库裸 INSERT 落库值不对: {old_values}"
