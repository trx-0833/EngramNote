#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""题目侧孤儿审计（B1 门禁）—— **只读**

## 为什么需要这个脚本

`review_states` 没有外键（卡片/题目会被重建，状态要能跨重建保留，见
`app/models/review_state.py` 的模块说明）。代价是：删除学习项时必须**手工**
同步删状态，漏一次就留下**永久孤儿** —— 那行会一直计入 due 计数
（`note_service.py:657-659` 记的就是这个病），用户看到的到期总数只增不减。

`note_service.purge_note:662-670` 早就按这条口径清理，**"重跑出题"这条路
一直漏着**：`tasks/understand_tasks.py` 旧代码先 `delete(ReviewLog)` +
`delete(QuizItem)` 再生成，`ReviewState(item_type='quiz')` 不动。
B1 把删除路径改成 `shadow_promotion.promote_shadow_quizzes`（同事务删状态）之后，
**本脚本就是那条改造的回归判据**：重跑导致孤儿数上升 ⇒ 有删除路径又漏了。

## 基线

2026-11-22 实测真库（`mode=ro`）：`item_type='quiz'` 共 **1081** 行，
其中真孤儿 **1** 行（指向已被删除的题目）。那个 1 是历史遗留，所以默认
`--max-orphans 1`；它**只允许不增**，不允许被当成"正常"。

把"重跑导致孤儿数上升"做成门禁而不是靠人记得：重跑前后各跑一次，
第二次的退出码就是结论。

## 影子孤儿（2026-11-23 任务 B）—— **单独口径，默认不判**

| 桶 | 判定 | 为什么清不掉 |
|---|---|---|
| `shadow_quiz_without_note` | `quiz_items` 里 `is_shadow=1 AND note_id IS NULL` | 清理与转正**都按 note_id 走**；note_id 为 NULL 的题既不在删除集合、也永远匹配不到任何笔记 |
| `shadow_card_without_note` | `knowledge_cards` 里 `is_shadow=1 AND note_id IS NULL` | 同上（两个影子函数都要 note_id） |
| `shadow_card_blocked` | 影子卡 `note_id` 尚存，但名下挂着至少一道上面那种题 | `cleanup_shadow_cards` 把这类题算"挡路"⇒ 每轮跳过 ⇒ 永久留在 `skipped_cards` 里 |

⚠️ **这三桶不进 `--max-orphans` 的门槛**，理由是不能把两件事的量纲混起来：

- `--max-orphans` 数的是"`review_states` 指向已删题目"（B1 的回归判据，基线 1）；
- 影子孤儿数的是"影子行没有归属、谁也清不掉"（数据卫生，2026-11-23 真库实测
  **0**）。

把影子孤儿并进 1 会让**门禁口径变宽**（多出几行也不会红），并进 0 会让它变严
（B1 的历史 1 行与影子无关）。所以：分开报，且影子侧的门槛要**显式开启**
（`--max-shadow-orphans N`），默认只报不判；开启后它用**独立的退出码 4**，
不会与 B1 的回归（1）混淆。

清理路径见 `scripts/cleanup_shadow_orphans.py`（默认 dry-run，真库需显式解锁）。

## 用法

    python scripts/audit_quiz_orphans.py                      # 基线 1，超了才红
    python scripts/audit_quiz_orphans.py --max-orphans 0      # 一次性把门槛收紧到 0
    python scripts/audit_quiz_orphans.py --max-shadow-orphans 0   # 额外把影子孤儿也纳入门禁
    python scripts/audit_quiz_orphans.py --json               # 给 CI / 脚本消费

退出码：

- `0` 未超过基线
- `1` **回归**（B1 孤儿数 > `--max-orphans`）
- `3` 库读不到（"没测到"必须与"没问题"分开 —— 与 `/ready` 同一条原则）
- `4` 影子孤儿超过 `--max-shadow-orphans`（**只在显式给出该参数时**才可能出现）

## 它**不**做什么

只读：用 `file:...?mode=ro` 打开，一行都不改。清理孤儿属于"删数据"，
要么由正向路径（purge / 重跑转正）在事务里做，要么由人单独批准。
"""

import argparse
import json
import os
import sqlite3
import sys

DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "db", "engramnote.db")

#: 2026-11-22 真库实测基线：`item_type='quiz'` 的真孤儿 1 行（历史遗留）
DEFAULT_MAX_ORPHANS = 1

#: 影子孤儿的参考基线（2026-11-23 真库实测 **0**）。
#:
#: ⚠️ 它**不是**默认门槛：默认 `--max-shadow-orphans=None`（只报不判）。要入门禁
#: 必须显式传参，见模块 docstring 的"影子孤儿"一节（两个量纲不能混）。
DEFAULT_MAX_SHADOW_ORPHANS = 0

#: 孤儿判定：状态行指向的题目**不存在**。
#: ⚠️ 不 join `is_shadow`：这一列是 2026-11 才加的，老库上可能还没有，
#: 而"孤儿"的定义与影子无关（影子题也是题目，指向它的状态不是孤儿）。
_ORPHAN_QUIZ_SQL = """
SELECT count(*) FROM review_states rs
WHERE rs.item_type = 'quiz'
  AND NOT EXISTS (SELECT 1 FROM quiz_items qi WHERE qi.id = rs.item_id)
"""

_ORPHAN_CARD_SQL = """
SELECT count(*) FROM review_states rs
WHERE rs.item_type = 'card'
  AND NOT EXISTS (SELECT 1 FROM knowledge_cards kc WHERE kc.id = rs.item_id)
"""

#: 影子孤儿三桶（`is_shadow` 列在老库上可能不存在 ⇒ 由 `collect` 先探测再取）
_SHADOW_QUIZ_WITHOUT_NOTE_SQL = "SELECT count(*) FROM quiz_items WHERE is_shadow = 1 AND note_id IS NULL"
_SHADOW_CARD_WITHOUT_NOTE_SQL = "SELECT count(*) FROM knowledge_cards WHERE is_shadow = 1 AND note_id IS NULL"
#: 被"永久挡路"的影子卡：自己有 note_id，但名下挂着 note_id 为 NULL 的影子题
#: （`cleanup_shadow_cards` 的挡路判据里就有这一支 ⇒ 这张卡每轮都会被跳过）
_SHADOW_CARD_BLOCKED_SQL = """
SELECT count(*) FROM knowledge_cards kc
WHERE kc.is_shadow = 1
  AND kc.note_id IS NOT NULL
  AND EXISTS (
      SELECT 1 FROM quiz_items qi
      WHERE qi.card_id = kc.id
        AND qi.is_shadow = 1
        AND qi.note_id IS NULL
  )
"""

_SHADOW_TOTALS_SQL = "SELECT count(*) FROM quiz_items WHERE is_shadow = 1"


def _has_column(con: sqlite3.Connection, table: str, column: str) -> bool:
    """表上有没有这一列（`is_shadow` 是 2026-11 才加的，老库/老副本上可能没有）"""
    try:
        rows = con.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:  # pragma: no cover - 表不存在时由调用方处理
        return False
    return any(row[1] == column for row in rows)


def _scalar(con: sqlite3.Connection, sql: str, default: int = 0) -> int:
    row = con.execute(sql).fetchone()
    return int(row[0]) if row and row[0] is not None else default


def collect(db_path: str) -> dict:
    """把判定需要的数字一次读全（全部只读）"""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        stats = {
            "db": os.path.abspath(db_path),
            "quiz_items": _scalar(con, "SELECT count(*) FROM quiz_items"),
            "review_logs": _scalar(con, "SELECT count(*) FROM review_logs"),
            "quiz_states": _scalar(con, "SELECT count(*) FROM review_states WHERE item_type = 'quiz'"),
            "card_states": _scalar(con, "SELECT count(*) FROM review_states WHERE item_type = 'card'"),
            "orphan_quiz_states": _scalar(con, _ORPHAN_QUIZ_SQL),
            # 卡片侧孤儿只报不断言：B1 只改题目侧，把卡片的既有 1 行当红会误伤
            "orphan_card_states": _scalar(con, _ORPHAN_CARD_SQL),
            "orphan_review_logs": _scalar(
                con,
                """
                SELECT count(*) FROM review_logs rl
                WHERE rl.quiz_id IS NOT NULL
                  AND NOT EXISTS (SELECT 1 FROM quiz_items qi WHERE qi.id = rl.quiz_id)
                """,
            ),
        }

        # ---- 影子孤儿（任务 B，单独口径）----
        # 老库没有 `is_shadow` 列时给 None（"测不到"），不是 0 —— 与 /ready 同一条原则。
        has_shadow = _has_column(con, "quiz_items", "is_shadow") and _has_column(con, "knowledge_cards", "is_shadow")
        stats["shadow_columns_present"] = has_shadow
        if has_shadow:
            stats["shadow_quiz_total"] = _scalar(con, _SHADOW_TOTALS_SQL)
            stats["shadow_quiz_without_note"] = _scalar(con, _SHADOW_QUIZ_WITHOUT_NOTE_SQL)
            stats["shadow_card_without_note"] = _scalar(con, _SHADOW_CARD_WITHOUT_NOTE_SQL)
            stats["shadow_card_blocked"] = _scalar(con, _SHADOW_CARD_BLOCKED_SQL)
            stats["shadow_orphan_total"] = stats["shadow_quiz_without_note"] + stats["shadow_card_without_note"]
        else:
            for key in (
                "shadow_quiz_total",
                "shadow_quiz_without_note",
                "shadow_card_without_note",
                "shadow_card_blocked",
                "shadow_orphan_total",
            ):
                stats[key] = None
        return stats
    finally:
        con.close()


def render_text(stats: dict, max_orphans: int, failed: bool, max_shadow_orphans: int | None = None) -> str:
    orphans = stats["orphan_quiz_states"]
    lines = [
        "题目侧孤儿审计（B1 门禁 · 只读）",
        f"库: {stats['db']}",
        "",
        f"  quiz_items                      {stats['quiz_items']:>8}",
        f"  review_logs                     {stats['review_logs']:>8}",
        f"  review_states(item_type=quiz)   {stats['quiz_states']:>8}",
        f"  其中指向已删题目的孤儿           {orphans:>8}   （基线 {max_orphans}）",
        f"  review_states(item_type=card)   {stats['card_states']:>8}"
        f"   （孤儿 card {stats['orphan_card_states']}，仅供参考）",
        f"  review_logs 指向已删题目         {stats['orphan_review_logs']:>8}",
        "",
    ]

    # ---- 影子孤儿：**独立一段**，不并入上面的基线判定 ----
    lines.append("影子孤儿（单独口径；默认只报不判，不并入上面的基线）")
    if not stats.get("shadow_columns_present", False):
        lines.append("  库上没有 is_shadow 列 ⇒ 测不到（不是 0）")
    else:
        shadow_total = stats["shadow_orphan_total"]
        shadow_quiz = stats["shadow_quiz_without_note"]
        shadow_card = stats["shadow_card_without_note"]
        blocked = stats["shadow_card_blocked"]
        lines.append(
            f"  影子题(is_shadow=1)              {stats['shadow_quiz_total']:>8}   其中 note_id IS NULL {shadow_quiz}"
        )
        lines.append(f"  影子卡 note_id IS NULL           {shadow_card:>8}")
        lines.append(f"  被影子题永久挡住的影子卡         {blocked:>8}   （每轮都会被 skipped_cards 跳过）")
        gate = "仅报告" if max_shadow_orphans is None else f"门槛 {max_shadow_orphans}"
        lines.append(f"  影子孤儿合计（题+卡）             {shadow_total:>8}   （{gate}）")
        if shadow_total or blocked:
            lines.append(
                "  ⇒ 清理: python scripts/cleanup_shadow_orphans.py --db <库> [--apply]"
                "（默认 dry-run；真库需 --allow-real-db）"
            )
        else:
            lines.append("  ⇒ 今天无需清理（清理路径仍然保留：这类行由'笔记被物理删除时 note_id 置 NULL'产生）")
    lines.append("")

    if failed:
        lines.append("判定: 库读不到（不是 0，是没测到）")
    elif orphans > max_orphans:
        lines.append(
            f"判定: **回归** —— 孤儿 {orphans} > 基线 {max_orphans}。"
            "有删除路径漏了同事务清理 review_states（见 shadow_promotion.promote_shadow_quizzes）"
        )
    else:
        lines.append(f"判定: OK（孤儿 {orphans} <= 基线 {max_orphans}）")

    if not failed and max_shadow_orphans is not None and stats.get("shadow_columns_present", False):
        shadow_total = int(stats.get("shadow_orphan_total") or 0)
        if shadow_total > max_shadow_orphans:
            lines.append(
                f"影子判定: **超门槛** —— 影子孤儿 {shadow_total} > {max_shadow_orphans}"
                "（独立口径，退出码 4；不改变上面的 B1 结论）"
            )
    return "\n".join(lines)


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description="题目侧孤儿状态审计（只读，B1 门禁）")
    parser.add_argument("--db", default=DEFAULT_DB, help="数据库路径（只读打开）")
    parser.add_argument(
        "--max-orphans",
        type=int,
        default=DEFAULT_MAX_ORPHANS,
        help=f"允许的孤儿上限（默认 {DEFAULT_MAX_ORPHANS} = 2026-11-22 真库基线）",
    )
    parser.add_argument(
        "--max-shadow-orphans",
        type=int,
        default=None,
        help=(
            "影子孤儿的门槛（**默认不判**）。显式给出才纳入门禁，超了用退出码 4 ——"
            f" 参考基线 {DEFAULT_MAX_SHADOW_ORPHANS}（2026-11-23 真库实测 0）"
        ),
    )
    parser.add_argument("--json", action="store_true", help="输出 JSON（脚本/CI 消费）")
    args = parser.parse_args(argv)

    failed = False
    try:
        stats = collect(args.db)
    except sqlite3.Error as exc:
        failed = True
        stats = {"db": os.path.abspath(args.db), "error": str(exc)}

    shadow_gate_failed = (
        not failed
        and args.max_shadow_orphans is not None
        and bool(stats.get("shadow_columns_present", False))
        and int(stats.get("shadow_orphan_total") or 0) > args.max_shadow_orphans
    )

    if args.json:
        payload = dict(stats)
        payload.update(
            {
                "max_orphans": args.max_orphans,
                "ok": (not failed) and int(stats.get("orphan_quiz_states", 0)) <= args.max_orphans,
                # 影子侧单独三个字段：`max_shadow_orphans` 为 null 表示"只报不判"
                "max_shadow_orphans": args.max_shadow_orphans,
                "shadow_ok": None if args.max_shadow_orphans is None else (not shadow_gate_failed),
            }
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(render_text(stats, args.max_orphans, failed, args.max_shadow_orphans))

    if failed:
        return 3
    if int(stats["orphan_quiz_states"]) > args.max_orphans:
        return 1
    if shadow_gate_failed:
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
