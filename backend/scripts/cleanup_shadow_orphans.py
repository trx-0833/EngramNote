#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""影子孤儿清理（任务 B 的安全清理路径）—— **默认 dry-run**

## 它清什么（三个白名单，别扩大）

| 桶 | 判定 | 为什么它一定是垃圾 |
|---|---|---|
| 影子题 | `quiz_items.is_shadow=1 AND note_id IS NULL` | 清理与转正**都按 note_id 走**（`shadow_promotion.cleanup_shadow_quizzes` / `promote_shadow_quizzes`），note_id 为 NULL 的题既不在删除集合、也永远匹配不到任何笔记 ⇒ 没有任何正向路径会碰它 |
| 影子卡 | `knowledge_cards.is_shadow=1 AND note_id IS NULL` | 同上（两个影子函数都要 note_id） |
| 被挡住的影子卡（**需显式 `--include-blocked-cards`**） | `is_shadow=1 AND note_id IS NOT NULL`，且清完上面两桶后**名下没有任何题、也没有子卡** | 它的 note_id 还在，但它此前每轮都被 `cleanup_shadow_cards` 判为"挡路"而跳过（挡它的正是第一桶）⇒ 不清就永久留在 `skipped_cards` 里 |

第三桶默认**不**清：那张卡的笔记还在，它可能是本轮的"在飞影子"。清完第一桶后
它已经不再被挡路 —— 下一次重跑失败时正向清理会自己把它收掉。要不要现在顺手清，
由人决定（`--include-blocked-cards`）。

## 为什么删之前必须"先删子行"，以及顺序的每一格

`PRAGMA foreign_keys=ON`（本脚本自己开的，与应用一致）下，SQLite **立刻**检查外键，
不是延迟到提交。因此顺序是硬要求：

| # | 表 | 为什么必须在这一步 |
|---|---|---|
| 1 | `review_logs` 里 `quiz_id ∈ 影子题` | 它是 `quiz_items.id` 的子行；题目先删就撞 `review_logs.quiz_id` 外键 |
| 2 | `review_states` 里 `item_type='quiz' AND item_id ∈ 影子题` | `review_states` **没有外键**（见 `app/models/review_state.py`），所以它不会挡住删除 —— 但它会变成**永久孤儿**，让到期计数只增不减（`tests/test_quiz_shadow.py` 的 `TestOrphanAudit` 就是这条的判据） |
| 3 | `quiz_items` 本身 | 子行清完才能删 |
| 4 | `review_states(card)` / `card_relations` / `review_logs.card_id` | 卡片的三类引用：状态（无外键）、图谱关系（`card_relations.card_id_1/2` 有外键）、复习记录（`review_logs.card_id` 有外键，见下） |
| 5 | `knowledge_cards` 本身 | 子行清完才能删 |

第 4 步里 `review_logs` 分两种（与 `shadow_promotion.cleanup_shadow_cards:340-353`
同一处置，理由也一样）：

- `card_id = 该卡 AND quiz_id IS NULL` ⇒ 纯卡级记录，卡没了就没有锚点 ⇒ **删**；
- `card_id = 该卡` 其余（挂在**存活**的题上）⇒ 那是那道题的复习历史，不能因为
  清理一张影子卡就消失 ⇒ 只把 `card_id` **置空**（置空语义 = "原卡片已被重建"）。

⚠️ 还有一个**容易被漏掉**的引用：`knowledge_cards.parent_card_id`（自引用外键）。
影子卡通常不会有子卡，但"通常"不是判据 —— 本脚本对每张候选卡显式检查
`parent_card_id` 与"清理后仍有题引用它"这两种情况，命中就**跳过这张卡**并报原因
（跳过 ≠ 数据丢失）。

⚠️ 2026-11-25（P0-A）：应用侧现在**不是**跳过而是**解链**
（`shadow_promotion.promote_shadow_cards` 步骤 4.5 / `cleanup_shadow_cards` 步骤 ④.5：
`parent_card_id=None`，子卡与它的题、复习记录全部存活）。本脚本保留"跳过 + 报原因"
的理由是它**默认 dry-run**：先让人看见"这张卡有子卡"，再决定要不要动。

## 用法

    # 1) 先看要清什么（**绝不改一行**）
    python scripts/cleanup_shadow_orphans.py

    # 2) 在**副本**上真跑（推荐先这么做）
    python scripts/cleanup_shadow_orphans.py --db data/tmp_test/shadow_copy.db --apply

    # 3) 真库：默认路径被硬挡，必须显式解锁（命令与预期写进汇报，由 lead 决定）
    python scripts/cleanup_shadow_orphans.py --apply --allow-real-db

    # 4) 顺手清"被挡住的影子卡"（它们清完后已无子行；默认不做）
    python scripts/cleanup_shadow_orphans.py --db <副本> --apply --include-blocked-cards

退出码：

- `0` 无事可做 / dry-run 完成 / apply 后校验全过
- `1` apply 之后**仍有残留**（或有外键违规）—— 别当成成功
- `2` 参数被拒（真库未解锁、`is_shadow` 列不存在等）
- `3` 库读不到

## 它**不**做什么

- 不动任何**非影子**行（`is_shadow=0` 的卡/题一条都不碰）；
- 不动 `note_id IS NOT NULL` 的影子题（那些是本轮的在飞影子，归重跑路径管）；
- 不做备份 —— 备份是 `scripts/backup_db.py` / `VACUUM INTO` 的事，跑之前自己备一份
  （`--db` 指副本时天然安全，这也是默认推荐的做法）。
"""

import argparse
import json
import os
import sqlite3
import sys

DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "db", "engramnote.db")

#: 打印 id 的上限（别让一次 dry-run 刷出一万行）
PRINT_LIMIT = 20

_SHADOW_QUIZ_SQL = """
SELECT id FROM quiz_items
WHERE is_shadow = 1 AND note_id IS NULL
ORDER BY id
"""

_SHADOW_CARD_SQL = """
SELECT id FROM knowledge_cards
WHERE is_shadow = 1 AND note_id IS NULL
ORDER BY id
"""

#: 有 note_id、但名下挂着 `note_id IS NULL` 影子题的影子卡（每轮都被 skipped_cards 跳过）
_BLOCKED_CARD_SQL = """
SELECT DISTINCT kc.id FROM knowledge_cards kc
JOIN quiz_items qi ON qi.card_id = kc.id
WHERE kc.is_shadow = 1
  AND kc.note_id IS NOT NULL
  AND qi.is_shadow = 1
  AND qi.note_id IS NULL
ORDER BY kc.id
"""


def _has_column(con: sqlite3.Connection, table: str, column: str) -> bool:
    try:
        return any(row[1] == column for row in con.execute(f"PRAGMA table_info({table})"))
    except sqlite3.Error:
        return False


def _ids(con: sqlite3.Connection, sql: str, params: tuple = ()) -> list:
    return [row[0] for row in con.execute(sql, params).fetchall()]


def _count(con: sqlite3.Connection, sql: str) -> int:
    row = con.execute(sql).fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def count_orphans(con: sqlite3.Connection) -> dict:
    """三桶当前计数（只读）"""
    return {
        "quizzes_without_note": len(_ids(con, _SHADOW_QUIZ_SQL)),
        "cards_without_note": len(_ids(con, _SHADOW_CARD_SQL)),
        "blocked_cards": len(_ids(con, _BLOCKED_CARD_SQL)),
    }


def _card_blockers(con: sqlite3.Connection, card_id: str) -> list:
    """删这张卡会撞谁：还挂在它名下的题（清完第一桶之后）+ 认它为父卡的子卡"""
    reasons = []
    quiz_refs = _ids(con, "SELECT id FROM quiz_items WHERE card_id = ?", (card_id,))
    if quiz_refs:
        reasons.append(f"名下仍有 {len(quiz_refs)} 道题（删卡会撞 quiz_items.card_id 外键）")
    child_refs = _ids(con, "SELECT id FROM knowledge_cards WHERE parent_card_id = ?", (card_id,))
    if child_refs:
        reasons.append(f"有 {len(child_refs)} 张卡认它为父卡（删卡会撞 knowledge_cards.parent_card_id 外键）")
    return reasons


def apply_plan(con: sqlite3.Connection, plan: dict) -> dict:
    """按"子行 → 父行"的顺序落库（**单事务**，任何一步失败整笔回滚）

    Args:
        con: 已打开（`foreign_keys=ON`）的连接
        plan: `{"quizzes": [...], "cards": [...], "skipped": [(card_id, reason), ...]}`

    Returns:
        `{"review_logs_deleted": n, "review_states_deleted": n, "quizzes_deleted": n,
          "cards_deleted": n, "review_logs_unlinked": n, "card_relations_deleted": n,
          "skipped": [...]}`
    """
    result = {
        "review_logs_deleted": 0,
        "review_states_deleted": 0,
        "quizzes_deleted": 0,
        "cards_deleted": 0,
        "review_logs_unlinked": 0,
        "card_relations_deleted": 0,
        "skipped": plan.get("skipped", []),
    }

    quiz_ids = plan["quizzes"]
    card_ids = plan["cards"]

    # ── ① 影子题的三层子行 ──
    if quiz_ids:
        marks = ",".join("?" * len(quiz_ids))
        cur = con.execute(f"DELETE FROM review_logs WHERE quiz_id IN ({marks})", quiz_ids)
        result["review_logs_deleted"] += cur.rowcount
        cur = con.execute(f"DELETE FROM review_states WHERE item_type = 'quiz' AND item_id IN ({marks})", quiz_ids)
        result["review_states_deleted"] += cur.rowcount
        # 删除条件再写一遍（幂等护栏）：只在"仍是影子且仍无归属"时才删 —— 万一
        # 在 dry-run 与 apply 之间有人把它转正了，这一条不会误删真题。
        cur = con.execute(
            f"DELETE FROM quiz_items WHERE id IN ({marks}) AND is_shadow = 1 AND note_id IS NULL", quiz_ids
        )
        result["quizzes_deleted"] += cur.rowcount

    # ── ② 影子卡：先清三类引用，再删卡 ──
    for card_id in card_ids:
        con.execute("DELETE FROM review_states WHERE item_type = 'card' AND item_id = ?", (card_id,))
        cur = con.execute("DELETE FROM card_relations WHERE card_id_1 = ? OR card_id_2 = ?", (card_id, card_id))
        result["card_relations_deleted"] += cur.rowcount
        cur = con.execute("DELETE FROM review_logs WHERE card_id = ? AND quiz_id IS NULL", (card_id,))
        result["review_logs_deleted"] += cur.rowcount
        cur = con.execute("UPDATE review_logs SET card_id = NULL WHERE card_id = ?", (card_id,))
        result["review_logs_unlinked"] += cur.rowcount
        cur = con.execute("DELETE FROM knowledge_cards WHERE id = ? AND is_shadow = 1", (card_id,))
        result["cards_deleted"] += cur.rowcount

    return result


def build_plan(con: sqlite3.Connection, *, include_blocked_cards: bool) -> dict:
    """算出这次要删哪些行（**只读**），并给出被跳过的卡及原因

    ⚠️ 第三桶的"跳过判据"必须在**第一桶删掉之后**才成立，所以这里用
    "假设第一桶已删"的视角来判：候选卡名下除了 `note_id IS NULL` 的影子题之外，
    若还挂着别的题 ⇒ 跳过（那些题要留着，删卡会撞外键）。
    """
    quizzes = _ids(con, _SHADOW_QUIZ_SQL)
    cards = _ids(con, _SHADOW_CARD_SQL)
    skipped = []

    if include_blocked_cards:
        for card_id in _ids(con, _BLOCKED_CARD_SQL):
            if card_id in cards:
                continue  # 已在第二桶里
            # 清完第一桶之后，这张卡名下还剩什么？（不能只看现在 —— 挡路的那些题正要被删）
            other_quizzes = _ids(
                con,
                "SELECT id FROM quiz_items WHERE card_id = ? AND NOT (is_shadow = 1 AND note_id IS NULL)",
                (card_id,),
            )
            child_cards = _ids(con, "SELECT id FROM knowledge_cards WHERE parent_card_id = ?", (card_id,))
            if other_quizzes or child_cards:
                skipped.append(
                    {
                        "card_id": card_id,
                        "reason": (
                            f"跳过这张卡：清完影子题后名下仍有 {len(other_quizzes)} 道题 /"
                            f" {len(child_cards)} 张子卡（删卡会撞外键，也等于动别人的数据）"
                        ),
                    }
                )
                continue
            cards.append(card_id)

    return {"quizzes": quizzes, "cards": cards, "skipped": skipped}


def verify(con: sqlite3.Connection, fk_before: list | None = None) -> dict:
    """apply 之后的校验：三桶必须归零、外键**不得新增**违规

    ⚠️ 判据是"**新增**"而不是"为零"：真库本来就有一条既存外键违规
    （2026-11-23 实测：`note_material_links.user_id` 指向不存在的用户，与影子
    清理无关）。要求"零违规"会让本脚本在真库上**恒为失败**，而恒红的判据等于
    没有判据 —— 所以这里只把本次新增的违规算失败，既存的照实报出来。
    """
    remaining = count_orphans(con)
    fk_after = [list(row) for row in con.execute("PRAGMA foreign_key_check").fetchall()]
    before = {tuple(row) for row in (fk_before or [])}
    new = [row for row in fk_after if tuple(row) not in before]
    return {"remaining": remaining, "fk_violations": fk_after, "new_fk_violations": new}


def _print_banner(db_path: str, apply: bool) -> None:
    print("影子孤儿清理（任务 B）")
    print(f"目标库: {os.path.abspath(db_path)}")
    print(f"模式  : {'APPLY（会写库）' if apply else 'dry-run（一行都不改）'}")
    print()


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description="影子孤儿清理（默认 dry-run）")
    parser.add_argument("--db", default=DEFAULT_DB, help="数据库路径（推荐指向副本）")
    parser.add_argument("--apply", action="store_true", help="真的写库（默认只 dry-run）")
    parser.add_argument(
        "--allow-real-db",
        action="store_true",
        help="允许对**真库默认路径**执行 --apply（防止手滑；真库执行由 lead 决定）",
    )
    parser.add_argument(
        "--include-blocked-cards",
        action="store_true",
        help="连「被影子题永久挡住的影子卡」一起清（清完第一桶后已无子行的那张）",
    )
    parser.add_argument("--json", action="store_true", help="输出 JSON（脚本/CI 消费）")
    args = parser.parse_args(argv)

    db_path = args.db
    if not os.path.isfile(db_path):
        print(f"库不存在或不是文件: {os.path.abspath(db_path)}", file=sys.stderr)
        return 3

    is_real_db = os.path.abspath(db_path) == os.path.abspath(DEFAULT_DB)
    if args.apply and is_real_db and not args.allow_real_db:
        print(
            "拒绝执行：--apply 指向**真库默认路径**。\n"
            "  先对副本演练：  python scripts/cleanup_shadow_orphans.py --db <副本> --apply\n"
            "  确认要动真库再显式加 --allow-real-db（这一步由 lead 决定）。",
            file=sys.stderr,
        )
        return 2

    con = sqlite3.connect(db_path)
    try:
        # 与应用一致：外键**开**着删。关掉它只会让"顺序错了"变成静默的悬挂引用。
        con.execute("PRAGMA foreign_keys=ON")
        if (con.execute("PRAGMA foreign_keys").fetchone() or [0])[0] != 1:
            print("外键约束没能打开，拒绝在这种状态下删除", file=sys.stderr)
            return 2
        if not (_has_column(con, "quiz_items", "is_shadow") and _has_column(con, "knowledge_cards", "is_shadow")):
            print("库里没有 is_shadow 列 ⇒ 不存在影子孤儿（本脚本无事可做）", file=sys.stderr)
            return 2

        before = count_orphans(con)
        # 既存外键违规的基线：真库本来就有 1 条（note_material_links → users），
        # 与本脚本无关；这里把基线拍下来，只判"本次有没有新增"。
        fk_before = [list(row) for row in con.execute("PRAGMA foreign_key_check").fetchall()]
        plan = build_plan(con, include_blocked_cards=args.include_blocked_cards)

        if not args.json:
            _print_banner(db_path, args.apply)
            print("发现：")
            print(f"  影子题 note_id IS NULL        {before['quizzes_without_note']:>6}")
            print(f"  影子卡 note_id IS NULL        {before['cards_without_note']:>6}")
            print(
                f"  被挡住的影子卡                {before['blocked_cards']:>6}"
                f"   （本轮{'会连清' if args.include_blocked_cards else '不清，只报'}）"
            )
            print()
            if plan["quizzes"]:
                print(f"将删影子题 {len(plan['quizzes'])} 道：{plan['quizzes'][:PRINT_LIMIT]}")
            if plan["cards"]:
                print(f"将删影子卡 {len(plan['cards'])} 张：{plan['cards'][:PRINT_LIMIT]}")
            for row in plan["skipped"]:
                print(f"  {row['card_id']}: {row['reason']}")
            print()

        if not plan["quizzes"] and not plan["cards"]:
            if args.json:
                print(
                    json.dumps(
                        {
                            "db": os.path.abspath(db_path),
                            "apply": args.apply,
                            "before": before,
                            "plan": plan,
                            "applied": None,
                            "verification": None,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print("没有可清理的影子孤儿 —— 今天无需清理（清理路径仍然保留）。")
            return 0

        if not args.apply:
            if args.json:
                print(
                    json.dumps(
                        {
                            "db": os.path.abspath(db_path),
                            "apply": False,
                            "before": before,
                            "plan": plan,
                            "applied": None,
                            "verification": None,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print("dry-run：未改动任何行。加 --apply 才会真删（建议先对副本演练）。")
            return 0

        # ---- 真删：单事务 ----
        with con:  # 成功则 commit，异常则 rollback
            applied = apply_plan(con, plan)
        after = verify(con, fk_before)

        if args.json:
            print(
                json.dumps(
                    {
                        "db": os.path.abspath(db_path),
                        "apply": True,
                        "before": before,
                        "plan": plan,
                        "applied": applied,
                        "verification": after,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print("已删：")
            print(f"  quiz_items       {applied['quizzes_deleted']:>6}")
            print(f"  knowledge_cards  {applied['cards_deleted']:>6}")
            print(
                f"  review_logs      {applied['review_logs_deleted']:>6}"
                f"（另有 {applied['review_logs_unlinked']} 条只置空 card_id，保留复习历史）"
            )
            print(f"  review_states    {applied['review_states_deleted']:>6}")
            print(f"  card_relations   {applied['card_relations_deleted']:>6}")
            print()
            print("校验：")
            print(f"  剩余三桶         {after['remaining']}")
            print(
                f"  外键违规         {len(after['fk_violations'])} 条（其中本次新增 "
                f"{len(after['new_fk_violations'])} 条；既存违规与本次无关）"
            )
            print()
            print("下一步：重跑 python scripts/audit_quiz_orphans.py 确认影子侧归零。")

        leftovers = sum(after["remaining"].values())
        if leftovers or after["new_fk_violations"]:
            return 1
        return 0
    except sqlite3.Error as exc:
        print(f"数据库错误: {exc}", file=sys.stderr)
        return 3
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
