#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""给存量笔记回填「分块粒度戳」（2026-11-23 任务 A 第 3 条）

## 为什么需要这个脚本

`clean_tasks` 原先一律用 `settings.chunk_size=500` 重建 chunk，而库里有 8 篇
当初是按 800 切的。后果不是"索引慢"，而是**下一次重新清洗就把它们悄悄改成 500**：
chunk 边界全变 ⇒ 已算好的向量因 `content` 逐字节不同**全部作废**，而且不报错
（审计实测：块 895→1016、已嵌入 642→529，净丢 113 条）。

修法是在 `notes.metadata_["chunk_size"]` 里持久化"这篇当初按多大切"。
本脚本负责把**存量**笔记的戳补上：从 `chunks` 反推，而不是从 settings 复制 ——
复制 settings 会把那 8 篇亲手写成 500，等于把要修的 bug 刻进数据。

## 推断判据（硬证据，不猜）

    max(char_count) > settings.chunk_size  ⇒  当初的 limit 不可能是 settings
                                             （limit 是硬上限）⇒ 取更粗的那一档

与 `chunk_service.resolve_chunk_size` 是**同一个函数**（判据只有一处），
本脚本只负责"读库、打印依据、落库"。

## 幂等

已经打过戳且与推断一致的笔记计为 `unchanged`，不写库；重复跑不会产生任何改动，
也不会把人工改过的戳覆盖回去（有戳时判据第 1 条即命中，与推断无关）。

## 用法

    python scripts/backfill_chunk_size_stamp.py --dry-run     # 只看推断依据
    python scripts/backfill_chunk_size_stamp.py               # 真写
    python scripts/backfill_chunk_size_stamp.py --note <id>   # 只处理指定笔记

## 为什么**不**调用 `init_db()`

本脚本只读写 `notes.metadata_` 与 `chunks.char_count`，不需要建表；而 `init_db()`
会顺带跑迁移路径（含 `grams` 回填与 FTS 重建）。回填戳这件事没有必要去碰那些
写路径 —— 少一个写者，少一类意外。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))


def _log(msg: str) -> None:
    print(msg, flush=True)


async def run(args) -> int:
    from sqlalchemy import func, select

    from app import database as db_mod
    from app.config import get_settings
    from app.models.chunk import Chunk
    from app.models.note import Note
    from app.services.chunk_service import (
        CHUNK_SIZE_METADATA_KEY,
        KNOWN_CHUNK_SIZES,
        resolve_chunk_size,
        stamped_chunk_size,
        stamp_metadata,
        note_max_char_count,
    )

    settings = get_settings()
    default = settings.chunk_size
    session_factory = db_mod.get_session_factory()

    _log(f"settings.chunk_size = {default}（无戳且无更大块证据时用它）")
    _log(f"已知粒度候选        = {KNOWN_CHUNK_SIZES}")
    _log(f"模式                = {'dry-run（不写库）' if args.dry_run else '真写'}")

    wanted = [n.strip() for n in (args.note or []) if n.strip()]

    async with session_factory() as db:
        query = select(Note).order_by(Note.created_at)
        if wanted:
            query = query.where(Note.id.in_(wanted))
        notes = list((await db.execute(query)).scalars().all())

    if wanted:
        found = {n.id for n in notes}
        missing = [w for w in wanted if w not in found]
        if missing:
            _log(f"  [警告] 这些 note id 未找到: {missing}")

    stamped = unchanged = skipped_no_rows = 0
    rows_out: list[dict] = []

    for note in notes:
        async with session_factory() as db:
            live = await db.get(Note, note.id)
            if live is None:  # 并发删除
                continue
            before = stamped_chunk_size(live.metadata_)
            observed = await note_max_char_count(db, live.id)
            n_rows = int(
                (await db.execute(select(func.count()).select_from(Chunk).where(Chunk.note_id == live.id))).scalar()
                or 0
            )

            decision = resolve_chunk_size(live.metadata_, default=default, max_existing_char_count=observed)

            record = {
                "note_id": live.id,
                "title": (live.title or "")[:40],
                "trashed": live.trashed_at is not None,
                "rows": n_rows,
                "max_char_count": observed,
                "stamp_before": before,
                "size": decision.size,
                "basis": decision.basis,
                "detail": decision.detail,
                "status": "",
            }

            if n_rows == 0 and before is None:
                # 没有 chunk 行 ⇒ 没有可反推的证据；也不必编一个戳（首次清洗会自打戳）
                record["status"] = "skipped_no_rows"
                skipped_no_rows += 1
            elif before == decision.size:
                record["status"] = "unchanged"
                unchanged += 1
            else:
                if not args.dry_run:
                    live.metadata_ = stamp_metadata(live.metadata_, decision.size)
                    await db.commit()
                record["status"] = "stamped"
                stamped += 1
            rows_out.append(record)

        flag = "TRASH" if record["trashed"] else "     "
        _log(
            f"  [{record['status']:<15}] {record['note_id'][:8]} {flag} "
            f"rows={record['rows']:>3} max_char_count={record['max_char_count']:>4} "
            f"stamp={record['stamp_before']} → {record['size']}  ({record['basis']}) "
            f"{record['title']}"
        )
        _log(f"        依据: {record['detail']}")

    _log("")
    _log(
        f"完成: 共 {len(rows_out)} 篇 → 打戳 {stamped} / 已一致 {unchanged} / "
        f"无 chunk 行跳过 {skipped_no_rows}" + ("（dry-run：未写入任何数据）" if args.dry_run else "")
    )
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump(rows_out, f, ensure_ascii=False, indent=2)
        _log(f"逐篇明细已写入 {args.json_out}")
    _log(f"下次读戳的键: notes.metadata_['{CHUNK_SIZE_METADATA_KEY}']")

    # 自证：真写模式下重新读一遍，确认 53 篇里每篇的戳都等于本次判定值
    if not args.dry_run:
        async with session_factory() as db:
            bad = []
            for rec in rows_out:
                if rec["status"] == "skipped_no_rows":
                    continue
                live = await db.get(Note, rec["note_id"])
                if live is None:
                    continue
                now = stamped_chunk_size(live.metadata_)
                if now != rec["size"]:
                    bad.append((rec["note_id"][:8], now, rec["size"]))
        if bad:
            _log(f"⚠️ 回读不一致 {len(bad)} 篇: {bad}")
            return 1
        _log("回读自证: 每篇的戳都等于本次判定值 ✓")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="回填笔记的分块粒度戳（任务 A）")
    ap.add_argument("--dry-run", action="store_true", help="只打印推断依据，不写库")
    ap.add_argument("--note", action="append", default=[], help="只处理指定 note id（可重复）")
    ap.add_argument("--json-out", default="", help="把逐篇明细写成 JSON 到该路径")
    args = ap.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
