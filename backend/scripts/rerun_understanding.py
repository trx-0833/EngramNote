# -*- coding: utf-8 -*-
"""A2 + A3′ 的重跑驱动器（**只在副本上跑**）

## 这个脚本存在的理由

计划要"三版提示词 × 全量重跑"，而 `backend/scripts/_e2e_full_runner.py` 是给
Playwright 当 `webServer` 用的监督器 —— 它起栈、被探活、然后被 Playwright 杀掉。
重跑需要的是"起栈 → 逐笔记驱动 → 收数据 → 出报告"，所以这里复用它的
**env 约定**（`ENGRAMNOTE_E2E_TMP` 指副本根）并自己按需起停。

## 🔴 硬守卫：指向真库就退出

`POST /understanding/{note_id}/start` 会删掉该笔记的**全部卡片 / 题目 /
复习记录 / 图谱关系**（`backend/app/api/understanding.py:165-190`）。
真库现有 3469 卡片 / 3358 题目 / 604 关系 —— 真跑就是清空重来。

所以脚本第一件事是解析 `--tmp` 下的 db 路径并**逐字比对真库路径**，
相同即 `SystemExit`。**不提供 `--force`**：一个能被绕过的守卫等于没有守卫。

## ⚠️ 一张笔记会同时存在**多版**题目（B1 之后）—— 必须逐版快照

改造前（至 2026-11-21）`start` 会先删旧题，所以"跑完 v2，库里只有 v2"。
B1 影子机制（`services/shadow_promotion.py:534-713`）之后**旧题不再预删**：
v2 的题转正时只删"内容不再产出"的 stale 旧题，**同内容的旧题被复用保留**。
于是同一篇笔记的 `quiz_items` 会同时含 v1/v2/v3 多版行。

⇒ "三版对照"仍然必须**每版跑完立刻快照**，但快照的**口径变了**：
分布只能按 `prompt_version == 本版` 且 `is_shadow = 0` 的行统计（`snapshot_note`），
否则第二版开始 `by_type` / `by_difficulty` 就是在混合多版 —— 结论会反过来。

## 完成判据（B1 之后重写，F-B1-3）

**改前**（`wait_for_questions` 第一版）：`count(quiz_items WHERE note_id=?)`
"连续两次相同且 > 0" 即判完成。它的 docstring 自己写明前提是 **`start` 会先删旧题**。
B1 之后旧题不删 ⇒ 计数**开局就 > 0** ⇒ 脚本立刻判"完成"，
然后拿**旧题**（上一版提示词的产物）去做分布比较 —— 版本对比作废，且看不出来。

**改后**（本版）：
1. **影子必须清零**（`is_shadow=1` 的行 = 本轮还在写库，或上次被杀的残留）；
2. 且"这一轮真的跑过"有证据：见过影子行 / 出现了本次触发的 `task_runs` 行 /
   目标版本的正式题数比触发前涨了；
3. 且 `task_runs` 的出题任务不是终态失败（`failed` / `cancelled` / `stale`）——
   这一条把"等 300s 超时"换成"立刻知道失败"，失败清单才有意义。

返回值也随之改口径：**目标版本已转正的题数**（不是全表计数）。
判据的单元测试在 `tests/test_rerun_understanding.py`（含"旧判据会误判"的反证）。

## 用法

    python scripts/rerun_understanding.py --tmp data/_uxwalk --limit 3 --versions 1,2,3
    python scripts/rerun_understanding.py --tmp data/_uxwalk --versions 1,2,3 --skip-done

产物：`<tmp>/rerun/snapshot-v{N}.json`（逐笔记落盘，中断可续）
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

BACKEND_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = BACKEND_ROOT / "scripts"

#: 真库路径（**守卫的比对基准**）。任何解析结果等于它就退出。
REAL_DB = (BACKEND_ROOT / "data" / "db" / "engramnote.db").resolve()

#: 与 `_e2e_full_runner.py` 的默认值保持一致，可用环境变量覆盖
API_PORT = int(os.environ.get("ENGRAMNOTE_E2E_API_PORT", "4382"))
CONTROL_PORT = int(os.environ.get("ENGRAMNOTE_E2E_CONTROL_PORT", "4383"))
#: 监督器写死的 throwaway 密钥（`_e2e_full_runner.py:324`）—— 本脚本签 token 要用同一个
JWT_SECRET = "e2e-full-throwaway-secret-not-used-anywhere-else-0123456789"

#: 轮询上限：单篇理解 + 出题在 31 篇的库里最慢的实测是分钟级
POLL_TIMEOUT_S = 1800
POLL_INTERVAL_S = 5
#: 网关限流（C-1 记的 10 RPM）⇒ 串行 + 退避
RETRY_MAX = 5
RETRY_BASE_S = 4.0

#: 出题任务的 Celery 名字 —— `task_runs.task_name` 存的就是它
#: （`tasks/common.py:224-230` 的 `ensure_task_run(task_id, celery_task.name, ...)`）
QUIZ_TASK_NAME = "app.tasks.understand_tasks.generate_questions_task"
#: `task_runs.status` 里"这一轮已经死了"的三个终态（`models/task_run.py:51-56`）。
#: 出现它们时**不该**再等到超时：F-B1-4 之后失败会抛 `QuizGenerationIncomplete`，
#: 任务行就是那条"失败了"的唯一留痕。
TASK_DEAD_STATUSES = ("failed", "cancelled", "stale")


def _log(msg: str) -> None:
    print(f"[rerun] {msg}", flush=True)


# --------------------------------------------------------------------------
# 守卫
# --------------------------------------------------------------------------


def resolve_copy_db(tmp_root: Path) -> Path:
    """解析副本 db 路径并**硬守卫**

    ## ⚠️ 第一版这个守卫是**空转的**，已改成正向要求

    第一版写的是"解析出的 db == 真库路径就退出"。实测**永远不会触发**：
    真库叫 `data/db/engramnote.db`，而副本叫 `<tmp>/db/engram.db` ——
    **文件名不同**，路径相等这一条不可能成立。一个永不触发的守卫等于没有守卫，
    而它还会让人以为"有保护"。

    改成**正向要求**（比否定式强得多）：目标必须在仓库约定的**可弃副本目录**里，
    即 `data/` 下**以 `_` 开头**的那几个（`_uxwalk` / `_a1p0_probe` /
    `_understand_test_tmp` —— 这是本仓库既有的命名约定）。
    另外显式拒绝真库目录与真库文件名，两层都要过。
    """
    db = (tmp_root / "db" / "engram.db").resolve()
    real_dir = REAL_DB.parent.resolve()

    # ① 显式拒绝真库所在目录（含它下面任何东西）
    if real_dir == db.parent or real_dir in db.parents:
        raise SystemExit(
            f"[rerun] 拒绝执行：目标在真库目录里（{db}）。\n"
            f"        真库目录：{real_dir} —— 重跑会删除卡片/题目/复习记录/图谱关系。"
        )
    # ② 显式拒绝真库文件名
    if db.name == REAL_DB.name:
        raise SystemExit(f"[rerun] 拒绝执行：目标文件名与真库同名（{db.name}）")
    # ③ 正向要求：必须在 `data/` 下以 `_` 开头的可弃副本目录里
    data_dir = (BACKEND_ROOT / "data").resolve()
    if data_dir in db.parents:
        rel = db.parent.relative_to(data_dir)
        top = rel.parts[0] if rel.parts else ""
        if not top.startswith("_"):
            raise SystemExit(
                f"[rerun] 拒绝执行：{db.parent} 不在可弃副本目录里。\n"
                f"        本仓库的约定是副本目录以 `_` 开头（如 data/_uxwalk）。\n"
                f"        真库是 {REAL_DB}，重跑会清空该笔记的全部学习成果。"
            )
    if not db.exists():
        raise SystemExit(f"[rerun] 副本数据库不存在：{db}")
    return db


# --------------------------------------------------------------------------
# 隔离栈
# --------------------------------------------------------------------------


def port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def start_stack(tmp_root: Path, python_exe: str) -> subprocess.Popen:
    """起隔离栈（uvicorn + worker），返回监督器进程"""
    env = dict(os.environ)
    env.update(
        {
            "ENGRAMNOTE_E2E_TMP": str(tmp_root),
            "ENGRAMNOTE_E2E_KEEP": "1",
            "ENGRAMNOTE_E2E_API_PORT": str(API_PORT),
            "ENGRAMNOTE_E2E_CONTROL_PORT": str(CONTROL_PORT),
            "ENGRAMNOTE_E2E_PYTHON": python_exe,
            "PYTHONIOENCODING": "utf-8",
        }
    )
    proc = subprocess.Popen(
        [python_exe, str(SCRIPTS_DIR / "_e2e_full_runner.py")],
        cwd=str(BACKEND_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    _log(f"已起隔离栈（监督器 pid={proc.pid}），等控制口 {CONTROL_PORT} 就绪…")
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out = (proc.stdout.read() if proc.stdout else b"").decode("utf-8", "replace")
            raise SystemExit(f"[rerun] 监督器提前退出（code={proc.returncode}）：\n{out[-2000:]}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{CONTROL_PORT}/health", timeout=2) as r:
                if r.status == 200:
                    _log("隔离栈就绪（API + worker 都在）")
                    return proc
        except Exception:
            pass
        time.sleep(2)
    proc.terminate()
    raise SystemExit("[rerun] 等隔离栈就绪超时（300s）")


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


def api(method: str, path: str, token: str, body: Optional[dict] = None) -> Any:
    """调一次 API，带退避重试（限流/5xx）"""
    url = f"http://127.0.0.1:{API_PORT}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    last_err: Optional[str] = None
    for attempt in range(RETRY_MAX):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {token}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read().decode("utf-8")
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            body_txt = e.read().decode("utf-8", "replace")
            # 4xx（除 429）是确定性错误，重试无意义
            if e.code != 429 and e.code < 500:
                raise RuntimeError(f"{method} {path} → {e.code} {body_txt[:300]}") from None
            last_err = f"{e.code} {body_txt[:200]}"
        except Exception as e:  # noqa: BLE001
            last_err = f"{type(e).__name__}: {e}"
        wait = RETRY_BASE_S * (2**attempt)
        _log(f"  重试 {attempt + 1}/{RETRY_MAX}（{last_err}），等 {wait:.0f}s")
        time.sleep(wait)
    raise RuntimeError(f"{method} {path} 连续失败：{last_err}")


def mint_token(user_id: str) -> str:
    """用监督器那套 throwaway 密钥签一个 token（只在进程内，不写盘）"""
    os.environ["JWT_SECRET_KEY"] = JWT_SECRET
    sys.path.insert(0, str(BACKEND_ROOT))
    from app.services.auth_service import create_access_token

    return create_access_token(user_id)


# --------------------------------------------------------------------------
# 快照
# --------------------------------------------------------------------------


def snapshot_note(db_path: Path, note_id: str, version: str) -> Dict[str, Any]:
    """直接从副本库里读这篇笔记的产物分布（只读连接）

    ⚠️ **必须在跑下一版之前调用** —— 参考数据（尤其是 tokens）不等人。

    ## 分布的口径是**本版**，不是全表（B1 之后必须这样，F-B1-3）

    改前：`SELECT question_type, difficulty FROM quiz_items WHERE note_id=?`
    —— 那时 `start` 先删旧题，全表 == 本版，口径没问题。

    B1 之后旧题不删（同内容复用、内容变了才删），同一篇笔记会同时存在
    v1/v2/v3 多版行。若仍按全表统计，第二版开始 `by_type` / `by_difficulty`
    就是**多版混合**：看上去"题型没变"，实际是本版的题被旧版稀释了。

    现在分三层返回，各回答一个问题：

    | 键 | 口径 | 回答 |
    |---|---|---|
    | `quizzes_target` / `by_type` / `by_difficulty` | `prompt_version=本版 AND is_shadow=0` | **本版**产出了什么（对照实验要的就是它） |
    | `quizzes` / `by_prompt_version` | `is_shadow=0`（全部正式题） | 库里现在还剩几版、旧题有没有被 stale 清理 |
    | `shadows` | `is_shadow=1` | 有没有残留影子（> 0 说明本轮没跑干净，`tasks/understand_tasks.py` 入口下次会清） |
    """
    import sqlite3

    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        c = con.cursor()
        cards = c.execute("SELECT count(*) FROM knowledge_cards WHERE note_id=?", (note_id,)).fetchone()[0]
        rows = c.execute(
            """SELECT question_type, difficulty, prompt_version, is_shadow
               FROM quiz_items WHERE note_id=?""",
            (note_id,),
        ).fetchall()
        rels = c.execute(
            """SELECT count(*) FROM card_relations r
               WHERE r.card_id_1 IN (SELECT id FROM knowledge_cards WHERE note_id=?)
                  OR r.card_id_2 IN (SELECT id FROM knowledge_cards WHERE note_id=?)""",
            (note_id, note_id),
        ).fetchone()[0]
        promoted = [r for r in rows if not r[3]]
        target = [r for r in promoted if r[2] == version]
        return {
            "note_id": note_id,
            "version": version,
            "cards": cards,
            "quizzes": len(promoted),
            "quizzes_target": len(target),
            "shadows": len(rows) - len(promoted),
            "relations": rels,
            "by_type": dict(Counter(r[0] for r in target)),
            "by_difficulty": dict(Counter(r[1] for r in target)),
            "by_prompt_version": dict(Counter(str(r[2]) for r in promoted)),
        }
    finally:
        con.close()


def usage_delta(db_path: Path, since_iso: str) -> Dict[str, Any]:
    """这一版期间新产生的 LLM 调用（用于额度记账）

    ## ⚠️ `since_iso` 必须是 **UTC** —— 第一版用本地时间，结果恒为 0

    `llm_calls.created_at` 由 SQLite 的 `server_default=func.now()` 生成
    （`app/models/base.py:75-78`），而 SQLite 的 `now()` 是 **UTC**。
    第一版传的是 `time.strftime(...)`（本地时间，UTC+8），比真实值**晚 8 小时**
    ⇒ `created_at >= since` 永远不成立 ⇒ 每次快照都记 `tokens=0`。

    实测证据：跑小样时本地是 `11:42`，副本里刚落库的那条是 `03:42` —— 正好差 8 小时。
    """
    import sqlite3

    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        c = con.cursor()
        row = c.execute(
            """SELECT count(*), coalesce(sum(total_tokens),0), coalesce(sum(cached),0)
               FROM llm_calls WHERE created_at >= ?""",
            (since_iso,),
        ).fetchone()
        return {"calls": row[0], "tokens": row[1], "cached_hits": row[2]}
    finally:
        con.close()


def utc_now_iso() -> str:
    """UTC 时间戳（与 `llm_calls.created_at` 同一时区，见 `usage_delta`）"""
    import datetime as _dt

    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def count_quizzes(
    db_path: Path,
    note_id: str,
    *,
    prompt_version: Optional[str] = None,
    shadow: Optional[bool] = None,
) -> int:
    """这篇笔记当前有几道题 —— 可按「是否影子」「提示词版本」过滤

    ## 为什么要过滤（B1 之后的语义，F-B1-3）

    三个口径回答三个不同的问题，混用就会得出相反结论：

    | 口径 | 回答的问题 | 用它判"出题完成"会怎样 |
    |---|---|---|
    | 不过滤（改前的用法） | 这篇笔记一共有几道题 | **必错**：旧题还在库里 ⇒ 开局 > 0 ⇒ 立刻判完成 |
    | `shadow=False` | 用户**看得见**几道题 | 只能判"有没有题"，判不了"这一版跑完了没有"（旧版也是非影子） |
    | `shadow=False, prompt_version=<目标版>` | **这一版**转正了几道 | ✅ 只有转正那一刻才涨，是真正的完成信号 |

    Args:
        db_path: 副本数据库（只读打开）
        note_id: 笔记 ID
        prompt_version: 只数这一版（`None` = 不按版本过滤）
        shadow: `True` 只数影子题 / `False` 只数正式题 / `None` 不区分
    """
    import sqlite3

    sql = "SELECT count(*) FROM quiz_items WHERE note_id=?"
    params: List[Any] = [note_id]
    if shadow is not None:
        sql += " AND is_shadow=?"
        params.append(1 if shadow else 0)
    if prompt_version is not None:
        sql += " AND prompt_version=?"
        params.append(prompt_version)

    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return int(con.execute(sql, params).fetchone()[0])
    finally:
        con.close()


def quiz_run_state(db_path: Path, note_id: str, prompt_version: str, since_iso: str) -> Dict[str, Any]:
    """判"这一次出题跑完了没有"所需的全部事实（一次连接，只读）

    改前的判据只需要一个数字（全表计数），所以 B1 一改语义就失效。
    现在需要四件事，缺一件就会误判：

    | 键 | 语义 | 缺了它会怎样 |
    |---|---|---|
    | `shadow` | 当前影子题数 | > 0 说明本轮仍在写库 ⇒ 快照会抓半份；上次被杀留下的残留也会卡住这里（先由 `tasks/understand_tasks.py` 入口清） |
    | `promoted_target` | 已是正式题**且版本=目标版**的题数 | 这是唯一的"转正"信号：`promote_shadow_quizzes` 单事务提交，提交前恒为旧值 |
    | `new_runs` | `since_iso` 之后新建的出题任务行状态 | 没有它就只能靠"等 300s 超时"发现失败（F-B1-4：现在失败会抛 `QuizGenerationIncomplete`） |
    | `promoted_all` | 全部正式题数（含旧版） | **不参与判定**，只用于汇报"旧题还在不在"（B1 的可见后果） |

    Args:
        db_path: 副本数据库
        note_id: 笔记 ID
        prompt_version: 目标版本（`quiz_items.prompt_version` 的值，v4 是 `"6"`）
        since_iso: 触发时刻（**UTC**，与 `task_runs.created_at` 同一时区）
    """
    import sqlite3

    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        c = con.cursor()
        shadow = int(
            c.execute(
                "SELECT count(*) FROM quiz_items WHERE note_id=? AND is_shadow=1",
                (note_id,),
            ).fetchone()[0]
        )
        promoted_target = int(
            c.execute(
                "SELECT count(*) FROM quiz_items WHERE note_id=? AND is_shadow=0 AND prompt_version=?",
                (note_id, prompt_version),
            ).fetchone()[0]
        )
        promoted_all = int(
            c.execute(
                "SELECT count(*) FROM quiz_items WHERE note_id=? AND is_shadow=0",
                (note_id,),
            ).fetchone()[0]
        )
        new_runs = [
            r[0]
            for r in c.execute(
                """SELECT status FROM task_runs
                   WHERE note_id=? AND task_name=? AND created_at >= ?
                   ORDER BY created_at ASC""",
                (note_id, QUIZ_TASK_NAME, since_iso),
            ).fetchall()
        ]
        return {
            "shadow": shadow,
            "promoted_target": promoted_target,
            "promoted_all": promoted_all,
            "new_runs": new_runs,
        }
    finally:
        con.close()


def wait_for_questions(
    db_path: Path,
    note_id: str,
    *,
    prompt_version: str,
    since_iso: str,
    baseline_target: int = 0,
    timeout_s: int = 300,
    interval_s: int = 3,
) -> Dict[str, Any]:
    """等这一版出题**转正**落库（B1 语义，F-B1-3 的修复点）

    ## 为什么必须等 —— 第一版没等，快照全是 0 题

    `POST /understanding/{note_id}/generate-questions` 是
    **`generate_questions_task.delay(...)` 后立即返回**（`api/understanding.py:774-782`），
    返回体里的 `question_count` 恒为 **0**（字段语义是"已触发"不是"已生成"）。
    第一版紧接着就查库 ⇒ 每次都记到 0 题 ⇒ **小样的全部意义（验证题型分布）
    直接落空**。

    ## 为什么"计数稳定"不再成立（改前 → 改后）

    | | 改前 | 改后 |
    |---|---|---|
    | 判据 | `count(note_id)` 连续两次相同且 > 0 | `shadow == 0` **且**本轮有开始/结束的证据 **且**任务不是终态失败 |
    | 前提 | `start` 先删旧题（`api/understanding.py:188`，B1 已移除） | 影子题转正（`shadow_promotion.promote_shadow_quizzes`） |
    | B1 之后的表现 | 开局计数就是旧题的 356 ⇒ **立刻**判完成，拿旧题算分布 | 等到转正那一笔提交，拿**目标版本**的题算分布 |
    | 失败发现 | 等满 300s 超时，然后当 0 题重试 | `task_runs` 一出现 `failed/cancelled/stale` 就返回（失败清单立刻可见） |

    ## "本轮真的跑过"怎么证明（三条任一）

    1. 轮询期间**见到过**影子行（`shadow > 0`）—— 分批写入时必然出现；
    2. `since_iso` 之后出现了 `task_runs` 行 —— 走 Celery 时一定有（`common.py:224-230`）；
    3. `promoted_target > baseline_target` —— 已在版本上的笔记重跑（内容全同）时，
       只有这一条能证明跑过，因为转正前后数字相同。

    Returns:
        `{"promoted_target", "promoted_all", "shadow", "task_status", "started",
          "done", "reason"}` —— `done=True` 表示"已转正且没有残留影子"，
        调用方据此决定快照；`task_status` 为 `failed/cancelled/stale` 时
        `done=False` 且 `reason` 写明（此时**不该**拿库里数字当本版结果）。
    """
    deadline = time.monotonic() + timeout_s
    baseline_target = max(baseline_target, 0)
    last: Dict[str, Any] = {
        "promoted_target": 0,
        "promoted_all": 0,
        "shadow": 0,
        "task_status": None,
        "started": False,
        "done": False,
        "reason": "未开始轮询",
    }
    stable = 0
    seen_shadow = False

    while time.monotonic() < deadline:
        state = quiz_run_state(db_path, note_id, prompt_version, since_iso)
        seen_shadow = seen_shadow or state["shadow"] > 0
        runs = state["new_runs"]
        task_status = runs[-1] if runs else None
        started = seen_shadow or bool(runs) or state["promoted_target"] > baseline_target
        last = {**state, "task_status": task_status, "started": started, "done": False, "reason": ""}

        if task_status in TASK_DEAD_STATUSES and state["shadow"] == 0:
            last["reason"] = f"出题任务终态 {task_status}（影子已清），本轮作废"
            return last

        if started and state["shadow"] == 0:
            stable += 1
            if stable >= 2:
                last["done"] = True
                last["reason"] = "已转正且无残留影子"
                return last
        else:
            stable = 0
        time.sleep(interval_s)

    last["reason"] = f"等待 {timeout_s}s 超时（shadow={last.get('shadow')}，started={last.get('started')}）"
    return last


def generate_questions_with_retry(
    db_path: Path,
    note_id: str,
    version: str,
    token: str,
    *,
    attempts: int = 4,
    wait_s: int = 300,
) -> Dict[str, Any]:
    """触发出题，并在**这一版没转正出题**时重新入队

    ## 为什么需要这层重试 —— 实跑踩到

    出题任务会因为**瞬时 DNS 失败**整体失败：
    `[Errno 11001] getaddrinfo failed` ⇒ 网关调用重试 5 次仍失败
    ⇒ `generate_questions_task` 每个批次都失败 ⇒ 该版本产出 **0 道题**。

    实测证据（`data/_uxwalk/logs/errors.log`，2026-10-22 12:13）：同一笔记的
    批次 1/2/3 全部「LLM API 调用失败，重试 5 次后仍出错」。而同期从**新进程**
    连测 30 次 DNS 是 30/30 成功 —— 说明是 worker 进程在负载下的瞬时解析失败，
    不是配置错误。

    ## 重试的**判据**随 B1 改了（F-B1-3）

    改前：`count(全部题目) > 0` 就算成功 —— B1 之后旧题还在，这条**恒成立**，
    于是"这一版一道题都没出"会被当成成功，快照记下的是旧题的分布。
    改后：判据是 `wait_for_questions` 的 `done`（影子清零 + 本轮有证据 +
    任务不是终态失败）。失败时不是"0 道"，而是**有明确的 reason**。

    另外：`start` 不再删旧题（B1），所以"这一版 0 题"**不再意味着这篇笔记没有产物**
    —— 旧题与其复习记录都还在。这一点让重试更安全：最坏结果是"这一版没生效"，
    而不是"旧产物没了"。
    """
    state: Dict[str, Any] = {}
    for attempt in range(1, attempts + 1):
        # 每一轮都要重取两个基线：`since_iso` 判"这一轮有没有新任务行"，
        # `baseline_target` 判"这一轮有没有把目标版本的题数推上去"
        since_iso = utc_now_iso()
        baseline_target = count_quizzes(db_path, note_id, prompt_version=version, shadow=False)
        api(
            "POST",
            f"/api/understanding/{note_id}/generate-questions?prompt_version={version}",
            token,
        )
        state = wait_for_questions(
            db_path,
            note_id,
            prompt_version=version,
            since_iso=since_iso,
            baseline_target=baseline_target,
            timeout_s=wait_s,
        )
        if state.get("done"):
            if attempt > 1:
                _log(f"    出题在第 {attempt} 次尝试后转正：{state['promoted_target']} 道（v{version}）")
            return state
        if attempt < attempts:
            _log(f"    ⚠ 本轮未转正（{state.get('reason')}），重新入队…")
    _log(f"    ✘ 出题 {attempts} 次尝试后仍未转正（最后一次：{state.get('reason')}）")
    return state


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------


def pick_notes(
    db_path: Path,
    owner_id: str,
    limit: Optional[int],
    min_cards: int = 0,
    note_id: str = "",
    only_ids: Optional[List[str]] = None,
) -> List[Dict[str, str]]:
    """挑要重跑的笔记：**按卡片数升序**取前 N（小样先挑小的，快且省）

    ## 为什么要 `--min-cards`

    实测副本里有 **4 篇 `cleaned` 且 0 卡**的笔记（从未跑过理解）。
    不加下限时 `--limit 3` 会正好挑中它们 —— 那种小样**验证不了任何东西**：
    没有旧产物就无从对比"题型是不是变了"，而小样的全部意义就是
    "先确认提示词真的修好了再烧那 9M"（计划原文：**不修就白跑**）。
    所以小样应当挑**有产物但体量小**的笔记（实测 14 / 23 / 26 卡那几篇）。
    """
    import sqlite3

    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        c = con.cursor()
        sql = """SELECT n.id, n.title, n.status,
                        (SELECT count(*) FROM knowledge_cards k WHERE k.note_id=n.id) AS nc
                 FROM notes n
                 WHERE n.user_id=? AND n.trashed_at IS NULL
                   AND (SELECT count(*) FROM knowledge_cards k WHERE k.note_id=n.id) >= ?
                   AND (? = '' OR n.id = ?)
                 ORDER BY nc ASC"""
        rows = c.execute(sql, (owner_id, min_cards, note_id, note_id)).fetchall()
        out = [{"id": r[0], "title": r[1], "status": r[2], "cards": r[3]} for r in rows]
        # `only_ids`：**在同一批语料上做三版对照**。重跑会改变卡片数，所以
        # "再取前 N 篇"取到的不是同一批 —— 必须显式指定，否则版本差异与
        # 笔记差异混在一起，结论无效。
        if only_ids:
            order = {nid: i for i, nid in enumerate(only_ids)}
            out = [r for r in out if r["id"] in order]
            out.sort(key=lambda r: order[r["id"]])
        return out[:limit] if limit else out
    finally:
        con.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="A2+A3′ 重跑驱动器（只跑副本）")
    ap.add_argument("--tmp", required=True, help="副本根（含 db/engram.db）")
    ap.add_argument("--owner", default="7775422b-ca78-4389-8bea-051a149e9cad", help="笔记归属用户")
    ap.add_argument("--versions", default="1,2,3", help="要跑的提示词版本，逗号分隔")
    ap.add_argument("--limit", type=int, default=None, help="只跑前 N 篇（按卡片数升序）")
    ap.add_argument(
        "--min-cards",
        type=int,
        default=0,
        help="只跑卡片数 >= N 的笔记（小样应当设成 10 左右，见 pick_notes 的说明）",
    )
    ap.add_argument("--skip-done", action="store_true", help="快照里已有该版本就跳过")
    ap.add_argument("--note-id", default="", help="只跑这一篇（验证修复 / 补跑个别笔记）")
    ap.add_argument(
        "--note-ids-from",
        default="",
        help="从已有快照 JSON 里读 note_id 列表，只跑这些（保证三版对照是同一批语料）",
    )
    ap.add_argument("--no-stack", action="store_true", help="栈已在跑（不自己起）")
    args = ap.parse_args()

    tmp_root = Path(args.tmp).resolve()
    db_path = resolve_copy_db(tmp_root)
    _log(f"副本数据库：{db_path}")
    _log(f"真库（只用于比对，绝不写入）：{REAL_DB}")

    out_dir = tmp_root / "rerun"
    out_dir.mkdir(parents=True, exist_ok=True)

    versions = [v.strip() for v in args.versions.split(",") if v.strip()]
    only_ids: Optional[List[str]] = None
    if args.note_ids_from:
        src = Path(args.note_ids_from)
        assert src.exists(), f"找不到快照文件：{src}"
        snap = json.loads(src.read_text(encoding="utf-8"))
        only_ids = [r["note_id"] for r in snap.get("runs", []) if r.get("note_id")]
        # 只保留成功的那些（失败轮不该进对照组）
        only_ids = [r["note_id"] for r in snap.get("runs", []) if r.get("note_id") and "error" not in r]
        _log(f"从 {src.name} 读到 {len(only_ids)} 篇（仅成功轮）")

    notes = pick_notes(db_path, args.owner, args.limit, args.min_cards, args.note_id, only_ids)
    _log(f"要重跑 {len(notes)} 篇 × {len(versions)} 版 = {len(notes) * len(versions)} 轮")
    for n in notes:
        _log(f"  · {n['title'][:34]:36s} 卡片={n['cards']:4d} 状态={n['status']}")

    stack: Optional[subprocess.Popen] = None
    if not args.no_stack:
        stack = start_stack(tmp_root, sys.executable)

    try:
        token = mint_token(args.owner)
        _log("已签发 token")

        grand: Dict[str, Any] = {"versions": versions, "notes": notes, "runs": []}

        for version in versions:
            snap_path = out_dir / f"snapshot-v{version}.json"
            done_ids = set()
            if args.skip_done and snap_path.exists():
                prev = json.loads(snap_path.read_text(encoding="utf-8"))
                done_ids = {r["note_id"] for r in prev.get("runs", [])}
                grand["runs"].extend(prev.get("runs", []))
                _log(f"v{version}：已有快照，跳过 {len(done_ids)} 篇")

            _log(f"===== 版本 v{version} =====")
            for i, note in enumerate(notes, 1):
                if note["id"] in done_ids:
                    continue
                t0 = time.monotonic()
                started_iso = utc_now_iso()  # ⚠️ UTC：llm_calls.created_at 是 UTC，见 usage_delta
                _log(f"[v{version} {i}/{len(notes)}] {note['title'][:30]} 开始理解…")
                try:
                    api(
                        "POST",
                        f"/api/understanding/{note['id']}/start",
                        token,
                        {"confirm": True},
                    )
                    # 轮询到终态
                    deadline = time.monotonic() + POLL_TIMEOUT_S
                    status = None
                    while time.monotonic() < deadline:
                        st = api("GET", f"/api/understanding/{note['id']}/status", token)
                        status = (st or {}).get("status")
                        if status in ("archived", "cleaned", "learning_failed", "cleaning_failed"):
                            break
                        time.sleep(POLL_INTERVAL_S)
                    _log(f"    理解终态：{status}")
                    if status not in ("archived", "cleaned"):
                        raise RuntimeError(f"理解未成功，终态 {status}")

                    state = generate_questions_with_retry(db_path, note["id"], version, token)
                    _log(
                        f"    出题转正：本版 {state.get('promoted_target', 0)} 道"
                        f"（全库正式题 {state.get('promoted_all', 0)} 道）"
                        f" reason={state.get('reason')}"
                    )
                    if not state.get("done"):
                        raise RuntimeError(f"本版未转正：{state.get('reason')}")
                    snap = snapshot_note(db_path, note["id"], version)
                    snap["usage"] = usage_delta(db_path, started_iso)
                    snap["elapsed_s"] = round(time.monotonic() - t0, 1)
                    snap["title"] = note["title"]
                    snap["task_status"] = state.get("task_status")
                    grand["runs"].append(snap)
                    _log(
                        f"    ✔ 卡片={snap['cards']} 本版题目={snap['quizzes_target']}"
                        f" 正式题总数={snap['quizzes']} 影子残留={snap['shadows']} "
                        f"题型={snap['by_type']} 难度={snap['by_difficulty']} "
                        f"tokens={snap['usage']['tokens']} {snap['elapsed_s']}s"
                    )
                except Exception as e:  # noqa: BLE001
                    _log(f"    ✘ 失败：{e}")
                    grand["runs"].append(
                        {
                            "note_id": note["id"],
                            "title": note["title"],
                            "version": version,
                            "error": str(e),
                        }
                    )
                # 逐笔记落盘：中断可续，且**绝不在跑下一版前丢掉这一版的数据**
                snap_path.write_text(
                    json.dumps(
                        {"version": version, "runs": [r for r in grand["runs"] if r.get("version") == version]},
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )

        (out_dir / "all-runs.json").write_text(json.dumps(grand, ensure_ascii=False, indent=2), encoding="utf-8")
        _log(f"全部完成，原始数据：{out_dir / 'all-runs.json'}")
        return 0
    finally:
        if stack is not None:
            _log("停隔离栈…")
            stack.terminate()
            try:
                stack.wait(timeout=20)
            except subprocess.TimeoutExpired:
                stack.kill()


if __name__ == "__main__":
    sys.exit(main())
