"""task_runs.user_id 存量回填（2026-11 审计 01-B1 配套脚本）

背景：2026-11 审计发现 `begin_task_run` 从不传 user_id，导致 task_runs.user_id
恒 NULL，api/tasks.py 的归属校验形同虚设。修复已让新行带归属、旧规则
「NULL 一律拒绝」生效 —— 本脚本把**存量行**按笔记归属补齐，让历史任务
记录重新对主人可见。

做法：
1. 先做 WAL checkpoint 并把当前库完整快照一份（data/db/*.pre-backfill-<ts>.db）；
2. UPDATE task_runs SET user_id = (SELECT user_id FROM notes ...)
   WHERE user_id IS NULL AND note_id IS NOT NULL（仅补有笔记可查的行）；
3. 报告：回填条数、无可回填行数（笔记已删）、本就合法的 NULL 行数
   （note_id 为空的 Beat 定时任务，没有归属语义）。

用法（backend/ 下）：
    python scripts/backfill_task_run_user_id.py           # 干跑，只打印将改多少
    python scripts/backfill_task_run_user_id.py --apply   # 实际写库（先快照）
"""

import argparse
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB = BACKEND_DIR / "data" / "db" / "engramnote.db"


def _db_path_from_env_file() -> Path:
    """从 backend/.env 的 DATABASE_URL 推 sqlite 文件路径（不 import app，零依赖）"""
    env_file = BACKEND_DIR / ".env"
    if not env_file.exists():
        return DEFAULT_DB
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line.startswith("DATABASE_URL") or "=" not in line:
            continue
        value = line.split("=", 1)[1].strip().strip('"').strip("'")
        if "sqlite" not in value:
            continue
        # 形如 sqlite+aiosqlite:///./data/db/engramnote.db 或 sqlite:///D:/abs/path.db
        path_part = value.split("///", 1)[-1]
        candidate = Path(path_part)
        if not candidate.is_absolute():
            candidate = (BACKEND_DIR / path_part.lstrip("./")).resolve()
        return candidate
    return DEFAULT_DB


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="实际写库（默认只干跑）")
    args = parser.parse_args()

    db_path = _db_path_from_env_file()
    if not db_path.exists():
        print(f"[ERROR] 数据库不存在: {db_path}")
        return 1

    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        # 快照前先 checkpoint：把 WAL 里的内容并进主库文件，保证拷贝完整
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        total = conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0]
        null_with_note = conn.execute(
            "SELECT COUNT(*) FROM task_runs WHERE user_id IS NULL AND note_id IS NOT NULL"
        ).fetchone()[0]
        fixable = conn.execute(
            """
            SELECT COUNT(*) FROM task_runs
            WHERE user_id IS NULL AND note_id IS NOT NULL
              AND EXISTS (SELECT 1 FROM notes WHERE notes.id = task_runs.note_id)
            """
        ).fetchone()[0]
        orphan = null_with_note - fixable
        no_note = conn.execute("SELECT COUNT(*) FROM task_runs WHERE note_id IS NULL").fetchone()[0]

        print(f"数据库: {db_path}")
        print(f"task_runs 总行数: {total}")
        print(f"待回填（user_id IS NULL 且有 note_id）: {null_with_note}")
        print(f"  其中笔记仍存在、可回填: {fixable}")
        print(f"  笔记已删除、无法回填: {orphan}")
        print(f"note_id 为空的行（Beat 定时任务，无归属语义，不动）: {no_note}")

        if not args.apply:
            print("\n[DRY-RUN] 未写库。加 --apply 执行回填（会先做快照）。")
            return 0

        # 快照：回填前把整库拷一份到同目录（与备份策略同一位置，便于发现）
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        snapshot = db_path.parent / f"{db_path.stem}.pre-backfill-{ts}.db"
        shutil.copy2(db_path, snapshot)
        print(f"\n快照完成: {snapshot}")

        cur = conn.execute(
            """
            UPDATE task_runs
            SET user_id = (SELECT notes.user_id FROM notes WHERE notes.id = task_runs.note_id)
            WHERE user_id IS NULL AND note_id IS NOT NULL
              AND EXISTS (SELECT 1 FROM notes WHERE notes.id = task_runs.note_id)
            """
        )
        conn.commit()
        print(f"回填写库完成: {cur.rowcount} 行")

        remaining = conn.execute(
            "SELECT COUNT(*) FROM task_runs WHERE user_id IS NULL AND note_id IS NOT NULL"
        ).fetchone()[0]
        print(f"剩余 NULL（笔记已删，无归属可补，API 侧按未归属拒绝）: {remaining}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
