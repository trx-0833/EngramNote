#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""存量题目按目标提示词版本重跑（**真库**，B1 影子机制保护）—— 可中断、有前后对照

## 为什么不能直接用 `scripts/rerun_understanding.py`

那个脚本是 A2/A3′ 的**副本实验**驱动器：它守着一份 `data/_*` 下的可弃副本，
调的是 `POST /understanding/{note_id}/start`（**连卡片一起重建**），
并硬拒绝真库（`resolve_copy_db`）。

本脚本解决的是**另一件事**：真库里 **3632 道存量题**（`prompt_version`
是 `'1'` 或 `NULL`；`'6'` 那 616 道已经是 v4）需要按 v4 重出。要件是：

1. **只重出题目，不动卡片** —— 卡片侧重跑会连带重建 4365 张卡与 1173 行
   `ReviewState(card)`，那是 B4（把卡写厚）的活，不是本任务；
2. 走**生产同一条代码路径**（`tasks/understand_tasks.py:_generate_questions`），
   于是 B1 的影子转正 / stale 清理 / `QuizGenerationIncomplete` 全部原样生效；
3. 每篇跑前跑后**快照 + 逐项对照**，把"复习记录有没有丢"变成数字而不是印象。

## 复习记录会怎样（这是本脚本存在的理由）

B1 的判据是**内容寻址**（`services/shadow_promotion.py:534-713`）：

| 旧题 | 动作 | 复习记录 |
|---|---|---|
| 指纹 ∈ 影子题指纹集合（同内容） | **复用**（行 id 不变） | 保留：`interval`/`repetition`/`EF`/`next_review_at`/`ReviewLog` 全留 |
| 指纹 ∉ 影子题指纹集合（内容变了） | **删除**（同事务删 `ReviewLog` + `ReviewState(quiz)`） | **随题消失**（"复习进度跟着内容走"） |

⇒ 一次重跑**必然**会让"内容被改写"的那些旧题连同其复习历史消失。
这不是 bug，是 B1 的设计取舍；**但**它意味着全量重跑会把 `ReviewState(quiz)`
里那 1081 行的一部分抹掉。所以本脚本把两类事情分开报：

- **`reviewed_deleted`**：有复习记录的旧题被删了几道（设计上会发生）；
- **`reuse_missed`**：被删的旧题里，**本次真的产出/复用了这道内容**却没有走复用分支
  的有几道（这一项**必须为 0** —— 非 0 说明复用判据失效，那才是 B1 的 bug）；
- **`duplicates_in_store`**：被删的旧题里，扣子被"**库里本来就有同内容重复行**"解释的
  有几道（**只报告、不阻断**）。这一项是 2026-11-24 `db9d15b8` 假阳的产物：
  `shadow_promotion.py:616-622` 的"宁多勿删"会让重复旧题留下，留下那道的指纹
  以前被当成"新题集合里有这道内容"的证据 ⇒ `reuse_missed` 必亮 ⇒ 整批中止。
  判据的 **判据**（哪一份指纹算"本次产出"）见 `diff_snapshots` 里的说明。

`--stop-on-reviewed-loss`（**默认开**）在 `reviewed_deleted > 0` 时**立刻停手**并写
`ABORT.json`：那 243 条 `ReviewLog` 与对应的调度进度是真资产，
"先停下问主人"比"跑完再解释"便宜得多。

### 关掉复习记录门禁：`--no-stop-on-reviewed-loss`

**为什么默认停**：上面那张表的第 2 行不是 bug，是 B1 的设计取舍；但它的代价是
**用户练过的题连同其 `ReviewLog` / 调度进度一起消失**，而这是全库最不可再生的
数据（243 条 `review_logs`、231 行 `review_count>0` 的 quiz 状态）。脚本宁可把
"要不要付这个代价"留给主人，也不替主人决定。

**什么时候才能关**：只有当主人**已明确批准"接受复习记录清零"**（2026-11-23 的
批准原文是「① 给驱动器加显式开关关闭"复习记录丢失就停手"」）。除此之外的任何
场景都该保持默认 —— 这不是"以后方便了"的开关，是一次性的授权。

**关掉之后仍然会停的形态（别把它理解成"什么错都不停"）**：

| 来源 | 判据 | 为什么它不属于"复习记录代价" |
|---|---|---|
| 题数异常 | 跑完这一篇 `after_total == 0` 而此前有题（`quiz_count_anomaly`） | 这是**整篇题被清空**，不是"内容改写导致复习历史跟着走" |
| 该出题却没出 | 跑前 0 题、**有卡**、生成没抛错，却仍然 0 题（`quiz_generation_empty`） | 0 题笔记是唯一**没有异常保护**的形态（生产那条分支静默 `return`），见 §「缺陷 B」 |
| 外键错 | `PRAGMA foreign_key_check` 的**违规行数较跑前上涨**（`fk_violations_up`） | schema/写入路径错了，与 B1 取舍无关 |
| 孤儿上涨 | **全库**孤儿状态/日志 id 集合里出现**跑前没有的**（`orphan_states_up` / `orphan_logs_up`，见 §「缺陷 C」） | 删题没删状态 ⇒ 永久脏数据 |
| B1 判据失效 | `reuse_missed`（同内容却被删）/ `scheduling_changed`（复用路径动了调度字段）/ `shadows_after`（影子残留） | 这三条是**判据本身错了**，不是取舍 |
| 超预算 | 给了 `--max-cost-usd` 且累计花费（**已知 + 未知行估算**）越过阈值 | 与 B1 完全无关的花费闸 |

（`duplicates_in_store` —— "库里本来就有同内容重复题" —— **不在**上表：它只报告。
把它做成阻断就是 2026-11-24 `db9d15b8` 那次整批中止的复现，见 `diff_snapshots`
的「判据的证据口径」。）

也就是说：**关掉的只是"复习记录变少"这一条**；任何"库的结构或数量坏掉"仍然
立刻停手。四条硬不变量走 `judge()` 的 `blocking`，题数异常与外键上涨也在那里，
超预算在 `_run()` 的循环尾部 —— 五类共用一个出口（`summary["aborted"]` + 返回码 4）。

## 用法

    # 0) 只读：看清单与规模（不花 token、不改库）
    python scripts/rerun_quiz_questions.py --plan
    python scripts/rerun_quiz_questions.py --plan --only-reviewed

    # 1) 单篇验证（B1 保护验证就是这一步）
    python scripts/rerun_quiz_questions.py --apply --note-id 5ea5d3dd-...

    # 2) 全量（分批、可中断；中断后 `--resume` 接着跑）
    python scripts/rerun_quiz_questions.py --apply --all --batch 5
    python scripts/rerun_quiz_questions.py --apply --all --resume
    #    `--all` == `--min-quizzes 0`：**0 存量题但有卡的笔记**也进候选
    #    （否则真库 50 篇里 43 篇被默认值 1 挡在门外，`quiz_generation_empty` 永不触发）

    # 3) 主人已批准"接受复习记录清零"时（仍然停题数异常/外键错/孤儿/超预算）
    python scripts/rerun_quiz_questions.py --apply --all --no-stop-on-reviewed-loss \
        --max-cost-usd 25

产物落在 `_agenttmp/ai-audit/i5-rerun/<时间戳>/`：`note-<id>.json`（逐篇前后对照）、
`progress.jsonl`（一行一篇，供 `--resume` 与失败清单）、`run.json`（汇总）。
`--note-id` 点名的笔记**一篇都没被选中**时退出码是 **2**（不是 0），见下面的缺陷 A。

## 两条「假绿」的修法（2026-11-25 实测）

这个仓反复在打的一种形态是**假绿**：命令没做成事，却返回成功。本脚本撞到过两条，
都被"`--note-id` + 0 题笔记"这一对条件触发。

### 缺陷 A · `--note-id` 的过滤顺序反了 ⇒ 静默空转 + 退出码 0

实测：对一篇**存量题 0 道**的笔记执行 `--plan --note-id 9a1215fc-... --target-version 6`，
输出 **`候选 0 篇 / 存量题 0 道 / 退出码 0`** —— 什么都没做，而且说自己成功。

根因是过滤顺序：旧 `list_candidates` 先按 `legacy_quizzes < min_quizzes`（默认 1）
`continue`，**之后**才看 `--note-id`。于是"用户点名了这一篇"与"这篇没有存量题"
两件事分不开：默认值 1 把显式点名否决掉了。

**修法**（`select_candidates`）：

| # | 规则 | 为什么 |
|---|---|---|
| 1 | 显式 `--note-id` **豁免** `min_quizzes` | `min_quizzes` 是"批量挑谁"的规模旋钮，默认 1 不是用户的决定 ⇒ 默认值不许否决显式点名 |
| 2 | `--only-reviewed` **不豁免** | 它没有默认值（只有显式输入才存在），是用户的第二条决定；两条显式意图冲突时不替用户选 |
| 3 | 每一条排除都带 `reason`/`hint`，被打印**并**写进 `run.json` 的 `selection` | 排除可以有，**静默**排除不行 |
| 4 | `--note-id` 点名的笔记一篇都没选中 ⇒ 退出码 **2** | 空转必须是显式的；`0 篇候选 + 退出码 0` 就是这条缺陷本身 |

### 缺陷 B · `quiz_count_anomaly` 对 0 题笔记是盲区

旧判据是 `before_total > 0 且 after_total == 0`。跑前就是 0 题的笔记，**即使生成彻底
失败也不会停手**：一篇有 12 张卡、0 道题的笔记跑完还是 0 道，判据不亮、退出码 0、
`run.json` 里一切正常。

为什么这是**真的**失败而不是"这篇没得可出"：生产实现在
`understand_tasks.py:3989-4006` 有一条**静默返回**分支 —— `total_questions == 0` 时
删影子、写账本（`promotion.status = "cleaned"`）、然后 `return`，**不抛异常**。
（有旧题时它反而会抛 `QuizGenerationIncomplete`，见 `:3967-3988`：那条路径被
"批次失败 + 旧题保留"保护着。）⇒ **跑前 0 题的笔记恰恰是唯一没有异常保护的形态**。

**新判据**（`quiz_generation_empty`，在 `judge()` 里）：

    before_total == 0
    且 after_total == 0
    且 expected_quizzes（= 这一篇"该出题"，见 `generation_expectation`）
    ⇒ blocking（不受 `--no-stop-on-reviewed-loss` 管辖）

`expected_quizzes` 的判据（顺序即优先级；任一条命中即定论，方向是**宁可漏报不误报**）：

| # | 条件 | 为什么预期成立 / 不成立 |
|---|---|---|
| 1 | `before_total > 0` ⇒ False | 旧判据 `quiz_count_anomaly` 已经管这一形态，不重复计 |
| 2 | 生成本身抛了异常 ⇒ False | 那是"响着失败"（进 `failures` + `task_runs` 失败态），不是本条要抓的**静默**形态 |
| 3 | 本篇**没有知识卡片** ⇒ False | `understand_tasks.py:3289-3291` 直接 `return`；"没卡"的笔记 0 题是唯一正确结果 |
| 4 | 账本可读且 `promotion.status == "cleaned"` ⇒ **True** | 生产实现**自己说**了"一题未出且无旧题"，这是最硬的证据 |
| 5 | 账本可读且 `promotion.status == "promoted"` ⇒ True | 它自称转正了却 0 题 —— 矛盾状态，必须亮 |
| 6 | 账本可读但**没有** `quiz_generation` 键 ⇒ False | 说明这次没走到第 5 步（笔记在跑中被删/进回收站等）⇒ 不是"该出题却没出" |
| 7 | 账本**不可读**（无 `task_id` / 无 `metadata` 列 / 行缺失）⇒ True | 推断：有卡、没抛错、跑完仍 0 题 ⇒ `total_questions == 0` 那条静默返回是唯一路径 |

⇒ 第 4 与第 6 条一起回答了"不能误报"：**账本能读时以生产实现的自述为准**，
读不到时才退回推断（第 7 条），而推断的两条前提（有卡 + 无异常）已经排除了
"没卡"与"响着失败"两种合法形态。

### 缺陷 C · 孤儿门禁**结构性恒空**（2026-11-25 审计）

旧快照的 `review_states` / `review_logs` 查询都带"**本篇现存题**"这层过滤：

    WHERE rs.item_id IN (SELECT id FROM quiz_items WHERE note_id = ?)

而孤儿状态的定义正是"该 `item_id` **在 `quiz_items` 里不存在**" ⇒ 两者互斥 ⇒
`orphan_states_after` **永远 `[]`**，`judge()` 的 `orphan_states_after` /
`orphan_logs_after` 两个键永远不会非空。于是这道门禁从来没拦过任何东西。

真库实测已有**1 条**它本该抓到的孤儿：`review_states.item_id=d26823c3-…`、
`review_count=1`（用户真复习过）、`next_review_at=2026-11-08`；
`PRAGMA foreign_key_list(review_states)` 是**空**（没有任何外键兜底）；
`quiz_count_anomaly` 只看数量；`reviewed_deleted` 只数"跑前在、跑后被删"的题，
而这条孤儿**跑前就已经不在 `quiz_items` 里** ⇒ 三条门禁全漏。
更糟的是单测手搓了一个生产永远产不出来的快照形状喂给判据 ⇒ **测试绿、门禁死**。

**修法**（与 `fk_violation_count` 同一手法：全库 + 增量）：

| 步骤 | 口径 |
|---|---|
| 快照 | `orphan_states` = 全库 `review_states(item_type='quiz')` 里 `NOT EXISTS → quiz_items` 的 `item_id` 列表；`orphan_logs` 同（**必须** `quiz_id IS NOT NULL`：真库 9 条日志里 7 条是卡复习，`quiz_id` 本来就是 `NULL`） |
| 判据 | `orphan_states_new = after − before` **非空**才 blocking（键名 `orphan_states_up`）；`orphan_logs_new` 同 |

**绝对值非零不许停手**：真库基线就是 1 条孤儿（与本次重跑无关），用"非空即拦"
会让第一次跑停在一笔历史旧账上（与 `fk_violations_up` 完全同理）。

### 缺陷 D · 全批失败仍 `return 0`（2026-11-25 审计）

`_run()` 把生成异常记进 `summary["failures"]`（`:1920`），而 `main()` 打印完
`失败 N 篇` 之后**照样 `return 0`**。已复现：`✘ 任务异常：RuntimeError: simulated
LLM outage` + `失败 1 篇` + **`RC = 0`**，同时 `task_runs` 那几行是 `status='failed'`。

上面那张"关掉开关后仍然会停的形态"容易被读成"其他失败都会停"——**生成异常本来
就不是停手条件**（一批里挂一篇不该把剩下几十篇一起掐死），它该做的是把**退出码**
改对。所以新增"部分失败"码 **3**。

**退出码语义表**（`main()` 的唯一出口；`run.json` 里也写 `exit_code`）：

| 码 | 含义 | 触发点 |
|---|---|---|
| **0** | 成功 / 只读 | 全部篇无事且无失败；`--plan`；`--resume` 已跳过全部；`--batch` 截到 0 |
| **1** | 读不到库 | `--db` 指向的路径不存在（连清单都读不到） |
| **2** | 点名空转 | `--note-id` 点名的笔记**一篇都没被选中**（缺陷 A） |
| **3** | **部分失败**（新增） | 跑完了，但 `summary["failures"]` 非空：至少一篇生成本身抛了异常 / `task_runs` 落失败态。**不停手**，把失败清单打出来再以 3 收场 |
| **4** | 停手 | 库不变量被违反（B1 判据 / 孤儿新增 / 影子残留 / 题数异常 / 该出题却没出 / 外键上涨）· 复习记录丢失（默认开）· 超预算 |

优先级 **4 > 3 > 0**：停手是更强的信号（库已经坏了），所以退出码先报它。

### 顺带修的四条（同一份审计的 P1）

| # | 缺陷 | 修法 |
|---|---|---|
| 1 | `--all` 是**死参数**：只在 parser 注册（`:2046`），全文无 `args.all` ⇒ "全量"实为默认 `min_quizzes=1` ⇒ 真库 50 篇里 43 篇"0 存量题但有卡"被挡在门外 ⇒ V1 刚补的 `quiz_generation_empty` 在默认批量模式下**永不触发** | `--all` ⇒ `min_quizzes=0`；与 `--min-quizzes` 同时给时 `--all` 优先并打印告警；`selection.stats.all_notes` 进 `run.json` |
| 2 | 快照不筛 `is_shadow` ⇒ 跑前残留影子被入口 `cleanup_shadow_quizzes` 删掉后算进 `deleted`，本轮又产出同内容 ⇒ `reuse_missed` **假阳** ⇒ 整批中止（rc 4）且 `ABORT.json` 写"B1 判据失效"（**错误诊断**） | 快照的 quiz 查询加 `AND is_shadow=0`；影子行单独进 `snapshot["shadows"]`（`shadows_after` 判据不变） |
| 3 | `no_progress` 缺失：`added=0 and deleted=0 and survived_reused=0` 时全绿 | 新增 `no_progress` blocking；`duplicate_groups_before` 非空是唯一豁免，且只在 `before_total>0` 时判（理由见 `judge()`） |
| 4 | `quizzes_without_state` 只报不拦 | `added>0` 且**新增行里**有题没有状态 ⇒ blocking；`added==0`（或只是历史脏行）保持只报告（理由见 `judge()`） |

## 任务级账本（`task_runs.metadata`）

每一篇都会先建一条 `task_runs` 行（`task_id = rerun-quiz-<uuid>`，
`task_name = app.scripts.rerun_quiz_questions`），**再把这个 id 传给
`_generate_questions(..., task_id=...)`** —— 生产链路上 `task_id` 来自
`self.request.id`，而驱动器不经过 Celery，拿不到它；而
`_write_task_ledger()` 的第一行就是 `if not task_id: return`，
所以不给 id 时 `task_runs.metadata["quiz_generation"]` 永远是空的。

⚠️ 这一列在写入它之前必须存在：老库要先跑一次 `init_db()`（幂等、只加列），
否则 `_write_task_ledger` 只会在日志里留一条 warning 而**不落库**。
驱动器的 `--db` 会同时把 `app.database` 的 engine 指到同一个文件
（`_point_app_at_db`）—— 否则"在副本上跑"会变成"快照读副本、写入进真库"。

## 花费闸（`--max-cost-usd`）：口径必须**不骗人**

改造前按 `coalesce(sum(cost),0)` 算 —— NULL 行贡献 0。真库实测（2026-11-24）：
`llm_calls` 3923 行里只有 **1850 行**有 `cost`，其余 2073 行是 NULL
（其中 2024 行的模型名 `deepseek-v4-flash` **不在** `config.LLM_DEFAULT_PRICE_TABLE` 里）。
⇒ 一段"一行价都没有"的调用算出来是 **$0**，闸永远不响。**这比没有闸更危险。**

现在的口径（详见 §「花费口径」）三层：

| 层 | 来源 | 进闸 |
|---|---|---|
| `cost_known_usd` | 台账里真有 `cost` 的行 | ✅ |
| `cost_estimated_usd` | `cost IS NULL` 的行按价表 + token 估算（**峰时价 = 上界**，一律标 `[est]`） | ✅ |
| `unpriced_calls` | `cost IS NULL` 且价表里没有这个 `(provider, model)` | ❌ 但**必须报告** |

**不给历史 NULL 行补 `cost`**：那会凭空造出"当时没记的钱"（已定决策）。本脚本对
`llm_calls` 只有 `SELECT`，估算值只活在内存与产物 json 里。

给了闸时，开跑前一定打印"闸能覆盖多少调用"（`announce_cost_gate`）；覆盖不到 100%
时明说 **「本次预算闸只能覆盖 X% 的调用」** —— 那是下限保护，不是精确预算。

## 它**不**做的事

- 不重建卡片、不动 `knowledge_cards` / `card_relations`；
- 不改任何 `app/**` 代码（只 import）；
- 不删/不改 `ReviewState(card)`；
- **不**提供"什么错都不停"的开关：`--no-stop-on-reviewed-loss` 关掉的只有
  "复习记录变少"这一条；题数异常 / 外键上涨 / 孤儿上涨 / B1 判据失效 /
  超预算五类**照旧停手**（见 §「关掉复习记录门禁之后」）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4

# backend/scripts/rerun_quiz_questions.py -> backend/
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

REPO_ROOT = BACKEND_DIR.parent
DEFAULT_DB = BACKEND_DIR / "data" / "db" / "engramnote.db"
DEFAULT_OUT = REPO_ROOT / "_agenttmp" / "ai-audit" / "i5-rerun"

#: v4 的版本号（`prompts.question_session` 的 v4 = `"6"`）
DEFAULT_TARGET_VERSION = "6"

#: 存量题的版本值：`'1'`（2574 行）与 `NULL`（1058 行）= 4248 - 616
LEGACY_VERSIONS = ("1", None)


def _log(msg: str) -> None:
    print(f"[rerun-quiz] {msg}", flush=True)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _ro(db_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)


def fk_violation_count(db_path: Path) -> int:
    """全库 `PRAGMA foreign_key_check` 的违规行数（只读；真库基线是 1）

    为什么按**全库**而不是按这篇笔记：`PRAGMA foreign_key_check` 只支持"整表"粒度
    （`foreign_key_check(quiz_items)`），没有"按 note_id"的口径。而这一项要回答的
    问题是"这次重跑有没有把引用关系弄坏" —— 那是全库性质。

    ⚠️ 真库本来就有 **1 条**历史违规（`note_material_links.rowid=3 → users.id`，
    2026-11-23 实测，与本次重跑无关）。所以判据必须是**上涨**而不是"非 0"，
    否则第一次跑就在一个与它无关的旧账上停手。

    代价实测 ~20 ms/次（52 MB 库），每篇两次（跑前/跑后），可忽略。
    """
    con = _ro(db_path)
    try:
        return len(con.execute("PRAGMA foreign_key_check").fetchall())
    finally:
        con.close()


# ==========================================================================
# 只读快照 / 候选清单
# ==========================================================================


def quiz_hash(question: str, answer: str, question_type: str) -> str:
    """题目的稳定指纹 —— 与 `shadow_promotion.quiz_content_hash` **同一实现**

    直接 import 那个函数会让本脚本的"只读 --plan"也要拉起 SQLAlchemy；
    而"被判据自己算的指纹"才是可对照的那一份。这里懒 import 并断言两侧一致
    （见 `test_driver_hash_equals_service_hash`），避免抄错一份实现后永远看不出来。
    """
    from app.services.shadow_promotion import quiz_content_hash

    return quiz_content_hash(question, answer, question_type)


def snapshot_note(db_path: Path, note_id: str) -> Dict[str, Any]:
    """这篇笔记的题目 + 复习记录快照（只读；跨两次调用做前后对照）

    记录的是**判据需要的最小集**，不是全表：题干/答案用于重算指纹，
    调度字段用于证明"没被动过"，`review_logs`/`review_states` 用于证明
    "复习历史跟着题走"，`fk_violations` 用于证明"引用关系没被弄坏"。

    ## 三个**全库**口径（判断题是"增量"不是"绝对值"）

    | 键 | 口径 | 真库基线 |
    |---|---|---|
    | `fk_violations` | `PRAGMA foreign_key_check` 行数 | **1**（`note_material_links` 的历史旧账） |
    | `orphan_states` | 全库 `review_states(item_type='quiz')` 里 `quiz_items` 已不存在的 `item_id` | **1**（`d26823c3-…`，用户真复习过） |
    | `orphan_logs` | 全库 `review_logs` 里 `quiz_id` 已不存在的 `quiz_id`（`quiz_id IS NOT NULL`） | **0**（9 条日志里 7 条是卡复习，`quiz_id` 本来就 `NULL`） |

    ⚠️ 后两条**必须**全库：旧实现写成"本篇 + 现存题"的交集
    （`rs.item_id IN (SELECT id FROM quiz_items WHERE note_id=?)`），而孤儿的定义
    就是"不在 `quiz_items` 里"⇒ 两者互斥 ⇒ 永远为空（见模块 docstring §「缺陷 C」）。

    ## 为什么题查询要 `AND is_shadow=0`

    跑前残留的影子行会被入口 `cleanup_shadow_quizzes` 删掉。若不筛，它进 `before`
    而不进 `after` ⇒ 算进 `deleted`；而本轮很可能又产出同一内容 ⇒ 它的指纹落在
    `promoted_hashes` 里 ⇒ `reuse_missed` **假阳** ⇒ 整批中止（rc 4）且
    `ABORT.json` 诊断成"B1 判据失效"——那是**错误诊断**（见模块 docstring §「顺带修」第 2 条）。
    影子行改由 `shadows` 单独承载，`shadows_after` 判据不受影响。
    """
    con = _ro(db_path)
    try:
        c = con.cursor()
        rows = c.execute(
            """SELECT id, question_type, difficulty, prompt_version, is_shadow,
                      interval, repetition, easiness_factor, next_review_at,
                      last_reviewed_at, review_count, question, answer,
                      json_extract(metadata, '$.difficulty_capped_from')
               FROM quiz_items WHERE note_id = ? AND is_shadow = 0""",
            (note_id,),
        ).fetchall()
        quizzes: Dict[str, Any] = {}
        for r in rows:
            quizzes[r[0]] = {
                "question_type": r[1],
                "difficulty": r[2],
                "prompt_version": r[3],
                "is_shadow": bool(r[4]),
                "interval": r[5],
                "repetition": r[6],
                "easiness_factor": r[7],
                "next_review_at": r[8],
                "last_reviewed_at": r[9],
                "review_count": r[10] or 0,
                "hash": quiz_hash(r[11] or "", r[12] or "", r[1]),
                "excerpt": (r[11] or "")[:60],
                "capped_from": r[13],
            }
        logs = c.execute(
            """SELECT rl.quiz_id, count(*) FROM review_logs rl
               WHERE rl.quiz_id IN (SELECT id FROM quiz_items WHERE note_id=? AND is_shadow=0)
               GROUP BY rl.quiz_id""",
            (note_id,),
        ).fetchall()
        states = c.execute(
            """SELECT rs.item_id, rs.review_count, rs.interval_days, rs.repetition,
                      rs.easiness_factor, rs.next_review_at
               FROM review_states rs WHERE rs.item_type='quiz'
                 AND rs.item_id IN (SELECT id FROM quiz_items WHERE note_id=? AND is_shadow=0)""",
            (note_id,),
        ).fetchall()
        # 影子行（跑前残留 / 本轮中途）：单独承载，既不进 `quizzes`（那会让
        # `shadows_after` 恒为 0），也不进 `review_logs`/`review_states`（它们应与
        # `quizzes` 同域，否则"本篇状态 ⊄ 本篇题"会看起来像孤儿）。
        shadows = [
            r[0]
            for r in c.execute(
                "SELECT id FROM quiz_items WHERE note_id = ? AND is_shadow != 0 ORDER BY id",
                (note_id,),
            ).fetchall()
        ]
        # 全库孤儿（`NOT EXISTS`，与 `fk_violation_count` 同一手法）：判据是**增量**
        orphan_states = [
            r[0]
            for r in c.execute(
                """SELECT DISTINCT rs.item_id FROM review_states rs
                   WHERE rs.item_type='quiz'
                     AND NOT EXISTS (SELECT 1 FROM quiz_items q WHERE q.id = rs.item_id)
                   ORDER BY rs.item_id"""
            ).fetchall()
        ]
        orphan_logs = [
            r[0]
            for r in c.execute(
                """SELECT DISTINCT rl.quiz_id FROM review_logs rl
                   WHERE rl.quiz_id IS NOT NULL
                     AND NOT EXISTS (SELECT 1 FROM quiz_items q WHERE q.id = rl.quiz_id)
                   ORDER BY rl.quiz_id"""
            ).fetchall()
        ]
        return {
            "note_id": note_id,
            "taken_at": utc_now_iso(),
            "quizzes": quizzes,
            # 本篇的影子行 id（不进 `quizzes`；`shadows_after` 只数这个键）
            "shadows": shadows,
            "review_logs": {r[0]: r[1] for r in logs},
            "review_states": {
                r[0]: {
                    "review_count": r[1],
                    "interval_days": r[2],
                    "repetition": r[3],
                    "easiness_factor": r[4],
                    "next_review_at": r[5],
                }
                for r in states
            },
            # 全库孤儿（跑前/跑后的**集合差**才是判据；真库基线见 docstring 的表）
            "orphan_states": orphan_states,
            "orphan_logs": orphan_logs,
            # 全库外键违规数（判据是**跑前/跑后的差**，不是绝对值：真库基线是 1）
            "fk_violations": fk_violation_count(db_path),
        }
    finally:
        con.close()


#: 排除原因代码（进 `--plan` 输出与 `run.json` 的 `selection`；别的脚本可按码统计）
EXCLUDED_MIN_QUIZZES = "min_quizzes"
EXCLUDED_ONLY_REVIEWED = "only_reviewed"
EXCLUDED_MISSING = "missing"

#: `run.json` 里最多记几条排除原因（真库上"0 题笔记"可能上千篇，产物不该被它撑爆）
EXCLUDED_REPORT_LIMIT = 200

#: 日志里最多逐条打印几条排除原因（其余只报数，完整清单在 `run.json`）
EXCLUDED_PRINT_LIMIT = 20


def _candidate_rows(db_path: Path, target_version: str) -> List[Dict[str, Any]]:
    """所有**未进回收站**的笔记 + 重跑相关的几个计数（只读，**不做任何过滤**）

    刻意**不按卡片数排序**：全量重跑要的是"每一篇都跑到"，排序只会让
    中断后的续跑变得难以解释。`--batch` 按 note_id 稳定排序切片，续跑可复现。

    过滤交给 `select_candidates` 做，而且它必须**逐条记原因** —— 见那边的说明。
    """
    con = _ro(db_path)
    try:
        rows = con.execute(
            """SELECT n.id, n.title,
                      (SELECT count(*) FROM knowledge_cards k WHERE k.note_id=n.id) AS cards,
                      (SELECT count(*) FROM quiz_items q
                        WHERE q.note_id=n.id AND q.is_shadow=0
                          AND (q.prompt_version IS NULL OR q.prompt_version != ?)) AS legacy,
                      (SELECT count(*) FROM quiz_items q
                        WHERE q.note_id=n.id AND q.is_shadow=0) AS total,
                      (SELECT count(*) FROM quiz_items q
                        WHERE q.note_id=n.id AND q.is_shadow=0
                          AND (q.prompt_version IS NULL OR q.prompt_version != ?)
                          AND (q.review_count > 0
                               OR EXISTS (SELECT 1 FROM review_logs rl WHERE rl.quiz_id=q.id)
                               OR EXISTS (SELECT 1 FROM review_states rs
                                           WHERE rs.item_type='quiz' AND rs.item_id=q.id
                                             AND (rs.review_count > 0 OR rs.last_reviewed_at IS NOT NULL)))) AS legacy_reviewed,
                      (SELECT count(*) FROM quiz_items q
                        WHERE q.note_id=n.id AND q.is_shadow=0
                          AND (q.prompt_version IS NULL OR q.prompt_version != ?)
                          AND EXISTS (SELECT 1 FROM review_states rs
                                       WHERE rs.item_type='quiz' AND rs.item_id=q.id)) AS legacy_scheduled
               FROM notes n
               WHERE n.trashed_at IS NULL
               ORDER BY n.id ASC""",
            (target_version, target_version, target_version),
        ).fetchall()
    finally:
        con.close()
    return [
        {
            "note_id": r[0],
            "title": r[1],
            "cards": r[2],
            "legacy_quizzes": r[3],
            "quizzes": r[4],
            "legacy_reviewed": r[5],
            "legacy_scheduled": r[6],
        }
        for r in rows
    ]


def select_candidates(
    db_path: Path,
    *,
    target_version: str = DEFAULT_TARGET_VERSION,
    only_reviewed: bool = False,
    min_quizzes: int = 1,
    note_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """挑要重跑的笔记，并**逐条记下没被选中的原因**（缺陷 A 的修法）

    ## 为什么"静默过滤"是缺陷而不是优化（2026-11-25 实测）

    对一篇**存量题 0 道**的笔记执行 `--plan --note-id 9a1215fc-... --target-version 6`，
    旧实现输出 `候选 0 篇 / 存量题 0 道 / 退出码 0` —— 什么都没做，而且说自己成功。

    根因是**过滤顺序**：旧 `list_candidates` 先按 `legacy_quizzes < min_quizzes`
    （默认 1）`continue`，**之后**才看 `--note-id`。于是"用户点名了这一篇"与
    "这篇没有存量题"两件事分不开，一个**默认值**把用户的**显式点名**否决掉了。

    ## 三条规则（顺序即优先级）

    | # | 规则 | 为什么 |
    |---|---|---|
    | 1 | 显式 `--note-id` **豁免** `min_quizzes` | `min_quizzes` 是"批量挑谁"的规模旋钮，默认 1 不是用户的决定 ⇒ 默认值不许否决显式点名 |
    | 2 | `--only-reviewed` **不豁免** | 它没有默认值，只有用户显式输入才存在，是用户的第二条决定；两条显式意图冲突时不替用户选，但**必须报出来** |
    | 3 | 每一条排除都带 `reason` / `hint` | 排除可以有，**静默**排除不行（"0 篇候选"这个数字本身看不出是"库里真没有"还是"被默认值滤掉了"） |

    Args:
        note_ids: `--note-id` 给的清单；给了它 ⇒ 只关心这些笔记，其余笔记**不算被排除**
            （它们只是没被点名，记数即可，不进 `excluded`）

    Returns:
        `{"notes": [...],          # 选中（与旧 `list_candidates` 返回逐字同形）
          "excluded": [...],       # 被排除的（限 `EXCLUDED_REPORT_LIMIT` 条）
          "requested": [...],      # `--note-id` 每一篇的归宿（选中/排除/查无）
          "stats": {...}}`         # 计数（含被截断的排除条数）
    """
    items = _candidate_rows(db_path, target_version)
    wanted = [nid for nid in dict.fromkeys(note_ids or []) if nid]
    wanted_set = set(wanted)
    by_id = {item["note_id"]: item for item in items}

    notes: List[Dict[str, Any]] = []
    excluded: List[Dict[str, Any]] = []
    for item in items:
        explicit = item["note_id"] in wanted_set
        # 没被 `--note-id` 点名的笔记在"点名模式"下不是"被排除"，只是不在关注范围
        if wanted_set and not explicit:
            continue
        codes: List[str] = []
        reasons: List[str] = []
        hints: List[str] = []
        if only_reviewed and item["legacy_reviewed"] == 0:
            codes.append(EXCLUDED_ONLY_REVIEWED)
            reasons.append(
                f"没有复习过的存量题（--only-reviewed）：存量题 {item['legacy_quizzes']} 道，"
                f"复习过 {item['legacy_reviewed']} 道"
            )
            hints.append("去掉 --only-reviewed 才纳入")
        # ★ 缺陷 A：显式点名豁免 min_quizzes（默认值不许否决用户的明确决定）
        if not explicit and item["legacy_quizzes"] < min_quizzes:
            codes.append(EXCLUDED_MIN_QUIZZES)
            reasons.append(f"存量题 {item['legacy_quizzes']} < min_quizzes {min_quizzes}")
            hints.append(f"加 --min-quizzes {item['legacy_quizzes']} 可纳入")
        if not codes:
            notes.append(item)
            continue
        excluded.append(
            {
                "note_id": item["note_id"],
                "title": item["title"],
                "cards": item["cards"],
                "legacy_quizzes": item["legacy_quizzes"],
                "quizzes": item["quizzes"],
                "codes": codes,
                "reason": "；".join(reasons),
                "hint": "；".join(hints),
            }
        )

    excluded_by_id = {item["note_id"]: item for item in excluded}
    requested: List[Dict[str, Any]] = []
    for nid in wanted:
        if nid not in by_id:
            requested.append(
                {
                    "note_id": nid,
                    "title": "",
                    "selected": False,
                    "codes": [EXCLUDED_MISSING],
                    "reason": "库里没有这篇笔记，或它已进回收站（trashed_at 非空）",
                    "hint": "核对 id；回收站里的笔记（`notes.trashed_at` 非空）不参与重跑",
                    "legacy_quizzes": None,
                    "cards": None,
                }
            )
            continue
        item = by_id[nid]
        if nid in excluded_by_id:
            entry = dict(excluded_by_id[nid], selected=False)
        else:
            entry = {
                "note_id": nid,
                "title": item["title"],
                "selected": True,
                "codes": [],
                "reason": (
                    f"显式点名 ⇒ 不受 --min-quizzes {min_quizzes} 限制" if item["legacy_quizzes"] < min_quizzes else ""
                ),
                "hint": "",
                "legacy_quizzes": item["legacy_quizzes"],
                "cards": item["cards"],
            }
        requested.append(entry)

    by_code: Dict[str, int] = {}
    for entry in excluded:
        for code in entry["codes"]:
            by_code[code] = by_code.get(code, 0) + 1
    return {
        "notes": notes,
        "excluded": excluded,
        "requested": requested,
        "target_version": target_version,
        "stats": {
            "notes_total": len(items),
            "selected": len(notes),
            "excluded": len(excluded),
            "excluded_by_code": by_code,
            "requested": len(requested),
            "requested_missing": sum(1 for r in requested if EXCLUDED_MISSING in r["codes"]),
            "min_quizzes": min_quizzes,
            "only_reviewed": bool(only_reviewed),
            "note_ids": wanted,
            "legacy_quizzes": sum(n["legacy_quizzes"] for n in notes),
            "legacy_reviewed": sum(n["legacy_reviewed"] for n in notes),
        },
    }


def list_candidates(
    db_path: Path,
    *,
    target_version: str = DEFAULT_TARGET_VERSION,
    only_reviewed: bool = False,
    min_quizzes: int = 1,
    note_ids: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """只要"选中清单"（`select_candidates` 的向后兼容包装）

    ⚠️ 语义已随缺陷 A 一起改：**显式 `note_ids` 里的笔记不受 `min_quizzes` 约束**。
    需要排除原因时用 `select_candidates`（这个包装拿不到原因，别在需要可观测性的
    地方用它 —— "只要清单"正是当年那条静默空转的形状）。
    """
    return select_candidates(
        db_path,
        target_version=target_version,
        only_reviewed=only_reviewed,
        min_quizzes=min_quizzes,
        note_ids=note_ids,
    )["notes"]


def selection_report(selection: Dict[str, Any]) -> Dict[str, Any]:
    """`select_candidates` 的产物 → 可进 `run.json` 的形状（排除清单限长）"""
    excluded = selection["excluded"]
    return {
        "stats": dict(selection["stats"]),
        "selected": [
            {"note_id": n["note_id"], "title": n["title"], "cards": n["cards"], "legacy_quizzes": n["legacy_quizzes"]}
            for n in selection["notes"][:EXCLUDED_REPORT_LIMIT]
        ],
        "excluded": excluded[:EXCLUDED_REPORT_LIMIT],
        "excluded_total": len(excluded),
        "excluded_truncated": max(0, len(excluded) - EXCLUDED_REPORT_LIMIT),
        "requested": selection["requested"],
    }


def _report_selection(selection: Dict[str, Any], *, limit: int = EXCLUDED_PRINT_LIMIT) -> None:
    """把"选了谁 / 排除了谁 / 为什么"打到 stdout（缺陷 A 的可观测部分）

    为什么必须打印而不是只写进 `run.json`：`--plan` 不产生产物目录（它是只读入口），
    日志是这条命令一定会被看见的出口。旧实现在这里只打一个 `候选 0 篇` ——
    那个数字本身看不出"库里真没有"还是"被默认值滤掉了"。
    """
    st = selection["stats"]
    _log(
        f"候选 {st['selected']} 篇 / 存量题 {st['legacy_quizzes']} 道"
        f"（其中复习过的 {st['legacy_reviewed']} 道）/ 目标版本 v{selection['target_version']}"
    )
    _log(
        f"过滤：min_quizzes={st['min_quizzes']} only_reviewed={'开' if st['only_reviewed'] else '关'} "
        f"all={'开（--all ⇒ min_quizzes 0）' if st.get('all_notes') else '关'} "
        f"note_id={'不限' if not st['note_ids'] else str(len(st['note_ids'])) + ' 个（显式点名 ⇒ 豁免 min_quizzes）'}"
    )
    for n in selection["notes"][:40]:
        _log(
            f"  · {n['title'][:36]:38s} 卡片={n['cards']:4d} 存量={n['legacy_quizzes']:4d} 复习过={n['legacy_reviewed']:4d}"
        )
    if len(selection["notes"]) > 40:
        _log(f"  · … 其余 {len(selection['notes']) - 40} 篇略")

    excluded = selection["excluded"]
    if excluded:
        by_code = st["excluded_by_code"]
        detail = " / ".join(f"{code} {n} 篇" for code, n in sorted(by_code.items()))
        _log(f"排除 {len(excluded)} 篇（{detail}）—— 每一篇的原因如下：")
        for entry in excluded[:limit]:
            suffix = f" ⇒ {entry['hint']}" if entry["hint"] else ""
            _log(f"  ✘ 排除 {entry['note_id'][:8]}「{entry['title'][:24]}」：{entry['reason']}{suffix}")
        if len(excluded) > limit:
            _log(f"  · … 其余 {len(excluded) - limit} 篇排除原因略（完整清单见 run.json 的 selection.excluded）")

    if st["note_ids"]:
        selected = [r for r in selection["requested"] if r["selected"]]
        dropped = [r for r in selection["requested"] if not r["selected"]]
        _log(
            f"--note-id 点名 {len(selection['requested'])} 篇："
            f"选中 {len(selected)} / 排除 {len(dropped) - st['requested_missing']} / 查无 {st['requested_missing']}"
        )
        for entry in selection["requested"]:
            mark = "✔ 选中" if entry["selected"] else "✘ 排除"
            title = f"「{entry['title'][:24]}」" if entry["title"] else ""
            note = f"存量题 {entry['legacy_quizzes']} 道" if entry["legacy_quizzes"] is not None else "查无此笔记"
            reason = f" —— {entry['reason']}" if entry["reason"] else ""
            hint = f" ⇒ {entry['hint']}" if entry.get("hint") else ""
            _log(f"  {mark} {entry['note_id'][:8]}{title}：{note}{reason}{hint}")
        # 部分命中也要说：点名 2 篇只跑 1 篇时，"另一篇为什么没跑"必须留在日志里
        # （整篇都没命中时 `main()` 会以退出码 2 收场，见缺陷 A 的第 4 条规则）。
        if dropped and selected:
            _log(
                f"  ⚠ 点名的 {len(selection['requested'])} 篇里有 {len(dropped)} 篇没跑"
                f"（{', '.join(r['note_id'][:8] for r in dropped)}）—— 原因见上一行"
            )


# ==========================================================================
# 本轮"该不该出题"的证据（缺陷 B 的预期来源；只读）
# ==========================================================================


def read_generation_ledger(db_path: Path, task_id: Optional[str]) -> Dict[str, Any]:
    """读出**生产实现自己写的**出题账本（`task_runs.metadata["quiz_generation"]`，只读）

    ## 为什么"预期"必须来自生产实现的自述，而不是猜

    缺陷 B 要抓的是"这次该出题却没出"。而"该出题"这件事只有
    `understand_tasks._generate_questions` 自己知道：

    - 没卡 ⇒ `:3289-3291` 直接 `return`（**合法**的 0 题）；
    - 笔记进了回收站 ⇒ `:3278-3280` 直接 `return`（**合法**的 0 题）；
    - 一题未出且**无旧题** ⇒ `:3989-4006` 写 `promotion.status="cleaned"` 后静默
      `return`（**这就是要抓的**：不抛异常，调用方看不出任何失败）；
    - 一题未出但**有旧题** ⇒ `:3967-3988` 抛 `QuizGenerationIncomplete`（响着失败）。

    后两条在驱动器侧只能靠返回值区分（`error is None` 还是不是），而前两条与
    "cleaned" 的返回值**完全一样**。所以这里去读它写下的账本：那里有
    `promotion.status` 与 `questions_total` —— 生产实现亲口说的话，比推断强。

    Returns:
        `{"available": bool, "ledger": dict|None, "why": str}`
        `available=False` 表示**读不到**（无 `task_id` / 无 `metadata` 列 / 行缺失 /
        library 缺失），而不是"没有出题明细"—— 这两种情况在 `generation_expectation`
        里走不同的分支（读不到才退回推断）。
    """
    if not task_id:
        return {"available": False, "ledger": None, "why": "没有 task_id（本篇没建 task_runs 行）"}
    con = None
    try:
        con = _ro(db_path)
        row = con.execute("SELECT metadata FROM task_runs WHERE task_id = ?", (task_id,)).fetchone()
    except sqlite3.Error as exc:  # 老库没有这张表/这一列，或库文件不在
        return {"available": False, "ledger": None, "why": f"读不到 task_runs.metadata：{exc}"}
    finally:
        if con is not None:
            con.close()
    if not row or row[0] in (None, ""):
        return {
            "available": False,
            "ledger": None,
            "why": f"task_runs 里没有 task_id={task_id} 这一行（或 metadata 为空）",
        }
    raw = row[0]
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    try:
        doc = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError) as exc:
        return {"available": False, "ledger": None, "why": f"metadata 不是合法 JSON：{exc}"}
    if not isinstance(doc, dict):
        return {"available": False, "ledger": None, "why": "metadata 不是 JSON 对象"}
    ledger = doc.get("quiz_generation")
    if not isinstance(ledger, dict):
        # 读得到行，但里面**没有**出题明细 ⇒ 这次没走到第 5 步（例如跑中被删/回收站）
        return {"available": True, "ledger": None, "why": "metadata 里没有 quiz_generation 键"}
    return {"available": True, "ledger": ledger, "why": "ok"}


def generation_expectation(
    *,
    cards: int,
    before_total: int,
    error: Optional[str] = None,
    ledger_read: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """这一次"该不该出题" —— 缺陷 B 的**预期来源**（可解释、可复核）

    ## 判据（顺序即优先级；任一条命中即定论）

    方向是 **宁可漏报不误报**：默认 `expected=False`，只有拿到正证据才 `True`。

    | # | 条件 | expected | 理由 |
    |---|---|---|---|
    | 1 | `before_total > 0` | False | 旧判据 `quiz_count_anomaly` 已经管这一形态，不重复计 |
    | 2 | `error is not None` | False | "响着失败"（进 `failures` / `task_runs` 失败态），不是本条要抓的**静默**形态 |
    | 3 | `cards <= 0` | False | `understand_tasks.py:3289-3291` 直接 `return`；没卡的笔记 0 题是唯一正确结果 |
    | 4 | 账本可读 + `promotion.status == "cleaned"` | **True** | 生产实现自述"一题未出且无旧题"（`:3989-4006` 的静默返回） |
    | 5 | 账本可读 + `promotion.status == "promoted"` | **True** | 自称转正了却 0 题 —— 矛盾状态，必须亮 |
    | 6 | 账本可读但**没有**出题明细 | False | 没走到第 5 步（跑中被删/进回收站）⇒ 不是"该出题却没出" |
    | 7 | 账本**不可读** | **True** | 推断：有卡 + 没抛错 + 仍 0 题 ⇒ `total_questions == 0` 那条静默返回是唯一路径 |

    ⇒ 第 4/6 条一起构成"不误报"的保证：**账本能读时以生产实现的自述为准**；
    读不到时才退回推断（第 7 条），而推断的两条前提（有卡 + 无异常）已经把
    "没卡"与"响着失败"两种合法形态排除掉了。

    Returns:
        `{"expected": bool, "reason": str, "cards": int, "before_total": int,
          "error": str|None, "evidence": {...}}`（整份会被 `diff_snapshots` 记进产物）
    """
    base: Dict[str, Any] = {
        "cards": int(cards or 0),
        "before_total": int(before_total or 0),
        "error": error,
    }
    read = ledger_read or {"available": False, "ledger": None, "why": "未读取"}

    def _out(expected: bool, reason: str, **evidence: Any) -> Dict[str, Any]:
        return dict(base, expected=bool(expected), reason=reason, evidence=evidence)

    if base["before_total"] > 0:
        return _out(False, f"跑前有题（{base['before_total']} 道）⇒ 由 quiz_count_anomaly 覆盖，不重复计")
    if error:
        return _out(False, f'生成本身抛了异常（{error}）⇒ 属"响着失败"，已进 failures 与 task_runs 失败态')
    if base["cards"] <= 0:
        return _out(
            False,
            "本篇没有知识卡片 ⇒ understand_tasks.py:3289-3291 直接 return，0 题是唯一正确结果",
        )

    ledger = read.get("ledger")
    if read.get("available") and ledger is None:
        return _out(False, f'账本里没有出题明细（{read.get("why")}）⇒ 这次没走到第 5 步，不算"该出题却没出"')
    if isinstance(ledger, dict):
        promotion = ledger.get("promotion") if isinstance(ledger.get("promotion"), dict) else {}
        status = str(promotion.get("status") or "")
        evidence = {
            "ledger": "task_runs.metadata.quiz_generation",
            "promotion_status": status or None,
            "questions_total": ledger.get("questions_total"),
            "failed_batches": ledger.get("failed_batches"),
            "batches_total": ledger.get("batches_total"),
            "call_errors": len(ledger.get("call_errors") or []),
        }
        if status == "cleaned":
            return _out(
                True,
                "生产账本自述 promotion.status=cleaned（understand_tasks.py:3989-4006："
                "total_questions=0 且无旧题 ⇒ 删影子、写账本、**正常返回**）⇒ 有卡却没出题",
                **evidence,
            )
        if status == "promoted":
            return _out(
                True,
                f"生产账本自述 promotion.status=promoted（promoted={promotion.get('promoted')} "
                f"reused={promotion.get('reused')}）却 0 题 —— 矛盾状态",
                **evidence,
            )
        return _out(
            False,
            f'账本里的 promotion.status={status or "缺失"} 不足以判定"该出题"（既不是 cleaned 也不是 promoted）',
            **evidence,
        )

    return _out(
        True,
        "有卡、生成没抛错、跑完仍 0 题，且账本不可读 ⇒ "
        "understand_tasks.py:3989-4006 的 total_questions==0 静默返回是唯一可能路径",
        ledger="unavailable",
        ledger_why=read.get("why"),
    )


# ==========================================================================
# 前后对照（纯函数：输入两份快照，输出判据）
# ==========================================================================

#: 调度字段：重跑**绝不该**动它们（`_update_from_shadow` 明确不碰）
_SCHEDULING_FIELDS = ("interval", "repetition", "easiness_factor", "next_review_at", "last_reviewed_at")


def diff_snapshots(
    before: Dict[str, Any],
    after: Dict[str, Any],
    *,
    expectation: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """逐项对照：复习记录保住了没有、题被删/加了哪些、调度字段动没动

    判据分开报，因为它们的**严重性完全不同**：

    | 判据 | 期望 | 违反说明什么 |
    |---|---|---|
    | `scheduling_changed` | 空 | 复用路径写了调度字段 ⇒ 用户的复习进度被覆盖（B1 bug） |
    | `reuse_missed` | 0 | 被删的旧题**本轮确实产出了同内容**却没走复用 ⇒ 指纹判据失效（B1 bug） |
    | `duplicates_in_store` | 0（**只报告，不阻断**） | 被删的旧题与另一道旧题同内容（库里本来就有重复行）⇒ 存量数据问题，不是判据失效。理由见 `diff_snapshots` 里的「判据的**证据口径**」一节 |
    | `reviewed_deleted` | 0（否则停手） | 内容被改写的旧题按设计会删，但**这会丢复习历史** ⇒ 需要主人确认 |
    | `orphan_states_after` / `orphan_logs_after` | **全库** id 列表（真库基线 1 / 0） | 删题没删状态 ⇒ 永久孤儿。判据是 `*_new`（跑后新增），不是"列表非空"——见 `judge()`（缺陷 C） |
    | `quizzes_without_state` | 0（**只报告，不阻断**；`added>0` 且**新增行**缺状态才阻断） | 转正后题在 `review_states` 里不存在 ⇒ 题库与状态表脱钩（M3 真跑实测：45 道新题 0 行）。真库现有 693 道历史题没有状态行 ⇒ 绝对值不能当判据（会假停），见 `added_without_state` |
    | `no_progress` | 不成立 | `added==0 且 deleted==0 且 survived_reused==0` 而跑前**有题** ⇒ 这一次什么也没发生（`judge()` 判，`duplicate_groups_before` 非空是唯一豁免） |
    | `after_total` | >0（跑前有题时） | 跑完这一篇**一道题都不剩** ⇒ 整篇被清空（与"内容改写"不是一回事） |
    | `fk_violations_delta` | 0 | 全库外键违规数较跑前**上涨** ⇒ 引用关系被弄坏 |
    | `expected_quizzes` | —— | **这一篇该不该出题**（缺陷 B 的输入）：由调用方按 `generation_expectation` 算好传进来，本函数只如实记录，判定在 `judge()` |

    ⚠️ 后两条**不在** `--no-stop-on-reviewed-loss` 的作用域里：那个开关只关
    "复习记录变少"，而这两条说的是"库已经坏了"。

    ## 为什么"预期"用关键字参数传进来，而不是在这里猜

    "该不该出题"的判据需要三样本函数看不到的事实：**卡片数**、**生成本次抛没抛错**、
    **生产实现的出题账本**（见 `generation_expectation`）。把它们硬塞进快照里会
    让"纯函数"变成"半个驱动器"；塞进 `judge()` 的签名又会让调用方**可以忘传**
    （忘传 = 悄悄退回旧判据 = 缺陷 B 复活）。所以：传进来 ⇒ 记进 diff ⇒ `judge(diff)`
    一个参数看完所有证据，`run.json` 里也留得下这份预期。
    """
    b, a = before["quizzes"], after["quizzes"]
    before_ids, after_ids = set(b), set(a)
    survived = before_ids & after_ids
    deleted = sorted(before_ids - after_ids)
    added = sorted(after_ids - before_ids)

    scheduling_changed = []
    for qid in survived:
        changed = {f: (b[qid][f], a[qid][f]) for f in _SCHEDULING_FIELDS if b[qid][f] != a[qid][f]}
        if changed:
            scheduling_changed.append({"quiz_id": qid, "fields": changed})

    # 复用成功的标志：行还在、版本变成目标版、内容字段被影子覆盖
    survived_updated = [q for q in survived if a[q]["prompt_version"] == after["target_version"]]
    survived_stale = [q for q in survived if a[q]["prompt_version"] != after["target_version"]]

    # ── 判据的**证据口径**：哪些指纹才算"本轮真的产出/复用了这道内容" ──
    #
    # ## 旧口径为什么是错的（2026-11-24 真跑 `db9d15b8`，26 篇命中 1 次）
    #
    # 旧口径是 `{a[q]["hash"] for q in after_ids if not a[q]["is_shadow"]}` —— 即
    # "转正后正式题集合里的**所有**指纹"。而 `shadow_promotion.py:616-622`（"宁多勿删"）
    # 会把**库里本来就有的同内容重复旧题**原样留下：不删、不覆盖、也不算 stale。
    # 于是那份指纹一定还在集合里 ⇒ 被删掉的那一道重复行必被记成 `reuse_missed`
    # ⇒ `judge()` 判 B1 违规 ⇒ **整批中止**。但那一轮影子题里根本没有这道内容，
    # 复用分支没有任何可复用对象 —— 不是判据失效，是**存量数据里本来就有重复题**。
    #
    # ## 新口径：只有"本轮动过"的行才算证据
    #
    # | 行 | 什么情况 | 能否证明"本轮产出了这个指纹" |
    # |---|---|---|
    # | `added`（跑后才有的行） | 影子题转正成新行 | **能** |
    # | `survived` 且版本 `旧 → 目标版` | 影子题被复用（`_update_from_shadow` 写版本） | **能** |
    # | `survived` 且版本前后都是目标版 / 都不是 | 本轮没动它（含"宁多勿删"留下的重复行） | **不能** —— 只能证明"库里本来就有" |
    #
    # 后一类的指纹进 `carried_over_hashes`：它解释得了"被删的旧题与**另一道旧题**同内容"，
    # 解释不了"本轮产出了这道内容却没复用"。
    #
    # ## 真缺陷仍然抓得住（两种形态都会被这条判据撞红）
    #
    # ① 复用分支压根没跑到：影子转正成新行（`added` 给出 H），旧行同时被判 stale 删掉
    #    ⇒ 被删行给 H、`promoted_hashes` 也给 H ⇒ `reuse_missed` 非空；
    # ② 旧行 `content_hash` 列存着与内容不符的旧值：`promote_shadow_quizzes` 优先用
    #    存列（`:618`）、驱动器按内容现算 ⇒ 旧行按**错误指纹**判 stale 被删，内容却"还在"
    #    ⇒ 同样 `reuse_missed` 非空。
    reused_this_run_ids = {q for q in survived_updated if b[q]["prompt_version"] != after["target_version"]}
    added_id_set = set(added)
    promoted_hashes = {
        a[q]["hash"] for q in after_ids if not a[q]["is_shadow"] and (q in added_id_set or q in reused_this_run_ids)
    }
    carried_over_hashes = {a[q]["hash"] for q in survived if not a[q]["is_shadow"] and q not in reused_this_run_ids}

    # ── 被删的旧题里，哪些带"用户真的练过"的痕迹 ──
    #
    # 两个口径必须分开，否则第一次跑就会误报停手：
    #
    # | 口径 | 判据 | 含义 |
    # |---|---|---|
    # | `reviewed_deleted` | 有 `ReviewLog` / `quiz.review_count>0` / `state.review_count>0` | **用户答过** ⇒ 复习历史真的丢了 |
    # | `scheduled_deleted` | 只有 `ReviewState` 行、`review_count=0` | 只是进过复习队列（建题时排的队），没答过 |
    #
    # 真库实测（2026-11-23）：1081 行 `ReviewState(item_type='quiz')` 里，
    # 只有 231 行的 `review_count>0` —— 剩下的 850 行是"建题即排队"的产物。
    # 把两者混成一类，会让人觉得"重跑会丢 1081 条复习历史"，那是错的；
    # 反之只报 231 又会让"排队进度被清"变成看不见的副作用。
    def _really_reviewed(qid: str) -> bool:
        return bool(
            b[qid]["review_count"] > 0
            or before["review_logs"].get(qid, 0) > 0
            or (before["review_states"].get(qid) or {}).get("review_count", 0) > 0
        )

    reviewed_deleted = [q for q in deleted if _really_reviewed(q)]
    scheduled_deleted = [q for q in deleted if q not in reviewed_deleted and q in before["review_states"]]

    # ── 被删旧题的两种**完全不同的**解释 ──
    #
    # | 判据 | 条件 | 性质 |
    # |---|---|---|
    # | `reuse_missed` | 被删行的指纹 ∈ `promoted_hashes`（本轮新增/复用出来的） | **真缺陷**（阻断） |
    # | `duplicates_in_store` | 指纹 ∉ `promoted_hashes`，但 ∈ `carried_over_hashes`（另一道**旧**行携带） | **存量数据问题**（只报告） |
    #
    # 两者的先后**不能换**：先查"本轮产出"再查"存量携带"，否则"影子产出了 H、
    # 旧题有 H、却没复用"这种真缺陷会被一道无关的同内容旧行挡掉
    # （`test_promoted_row_wins_over_leftover_duplicate` 钉住了这一点）。
    reuse_missed = [q for q in deleted if b[q]["hash"] in promoted_hashes]
    duplicates_in_store = [
        q for q in deleted if b[q]["hash"] not in promoted_hashes and b[q]["hash"] in carried_over_hashes
    ]

    # 跑前本篇的"同内容重复组"（只报告：这是存量数据的形状，不是这次跑坏的）
    _before_by_hash: Dict[str, List[str]] = {}
    for qid in sorted(before_ids):
        _before_by_hash.setdefault(b[qid]["hash"], []).append(qid)
    duplicate_groups_before = [{"hash": h, "quiz_ids": ids} for h, ids in _before_by_hash.items() if len(ids) > 1]

    # ── 孤儿（缺陷 C）：**全库**口径 + **增量** ──────────────────────────────
    #
    # ## 旧口径为什么恒空（2026-11-25 审计）
    #
    # 旧实现是"本篇状态里、指向本篇已不存在的题"：
    #
    #     [qid for qid in after["review_states"] if qid not in after_ids]
    #
    # 而 `snapshot_note` 的 SQL 恰恰只取"`item_id IN (SELECT id FROM quiz_items
    # WHERE note_id=?)`"⇒ `review_states` 的键**必然是** `after_ids` 的子集
    # ⇒ 这个列表永远 `[]`。孤儿状态的**定义**就是"不在 `quiz_items` 里"，
    # 与那层过滤互斥。真库已有 1 条（`d26823c3-…`、`review_count=1`）它从未抓到。
    #
    # ## 新口径
    #
    # 快照给的是**全库**孤儿 id 列表（`NOT EXISTS`），这里只做集合差：
    # **跑后新增的**才算错。绝对值非零不停手（真库基线 1 条，与 `fk_violations`
    # 同一个理由：那是历史旧账，与本次重跑无关）。
    # 旧形状快照（用例手搓的 dict）没有这两个键 ⇒ 退回按本篇口径算，
    # 于是"没测"与"没涨"同形，而不是让 diff 在缺键时炸掉。
    def _orphans(snapshot: Dict[str, Any], keys, field: str, legacy_field: str) -> List[str]:
        if field in snapshot:
            return list(snapshot[field])
        return sorted(qid for qid in snapshot[legacy_field] if qid not in keys)

    orphan_states_before = _orphans(before, before_ids, "orphan_states", "review_states")
    orphan_states_after = _orphans(after, after_ids, "orphan_states", "review_states")
    orphan_logs_before = _orphans(before, before_ids, "orphan_logs", "review_logs")
    logs_after = after["review_logs"]
    orphan_logs_after = _orphans(after, after_ids, "orphan_logs", "review_logs")
    orphan_states_new = sorted(set(orphan_states_after) - set(orphan_states_before))
    orphan_logs_new = sorted(set(orphan_logs_after) - set(orphan_logs_before))

    # ── 转正后"没有状态行"的题（2026-11-23 M3 单篇真跑：45 道新题 0 行状态） ──
    #
    # ## 为什么单列这一项
    #
    # 这批题在 `/api/review/due` 里**看得见** —— 那个队列查的是
    # `quiz_items.next_review_at`，`NULL` 当"立即可复习"（见
    # `review_service._query_due_quizzes`），所以缺陷**不会**以"用户看不到题"
    # 的形式暴露，只会以"`review_states` 里凭空少一整批"的形式存在。
    # 而后者在旧代码里是**静默**的：账本上一个字都没有。
    #
    # 修复落在 `promote_shadow_quizzes` 的第 4.5 步（转正同事务补建），所以这一项
    # 修好后应恒为 0；它留在 diff 里是**下次真跑就能自己证明**的判据，而不是靠
    # 事后手工查表。
    #
    # `added_without_state` 单独算：真库现有 **693 道历史题没有状态行**（18 篇），
    # 若按"绝对值 > 0 就拦"会在这些笔记上假停（与孤儿/外键同一个纪律：只判本次
    # 新增的）。`judge()` 的 blocking 用的是这一份。
    states_after = set(after["review_states"])
    quizzes_without_state = [qid for qid in sorted(after_ids) if qid not in states_after]
    added_without_state = [qid for qid in added if qid not in states_after]

    # 影子残留（`shadows_after`）：只数快照专门承载影子的那个键。
    # 旧形状快照没有 `shadows` 键 ⇒ 退回数 `quizzes` 里的 `is_shadow`（老用例）。
    if "shadows" in after:
        shadows_after = len(after["shadows"])
    else:
        shadows_after = sum(1 for q in a.values() if q["is_shadow"])

    # 外键违规**增量**（真库基线 1 条：`note_material_links.rowid=3 → users.id`）。
    # 旧形状的快照没有这个键（用例里手搓的）⇒ `.get(..., 0)` 让"没测"与"没涨"同形，
    # 而不是让 diff 在缺键时炸掉。
    fk_before = int(before.get("fk_violations", 0) or 0)
    fk_after = int(after.get("fk_violations", 0) or 0)

    # 缺陷 B 的输入：这一篇"该不该出题"。没传 ⇒ `False`（不亮），
    # 于是**不传的调用方**拿到的仍是旧判据的全部行为（纯函数用例、老脚本）。
    expectation = dict(expectation or {})

    return {
        "before_total": len(b),
        "after_total": len(a),
        # 缺陷 B：跑前 0 题的笔记也可能"该出题却没出"（见 `judge` 的 quiz_generation_empty）
        "expected_quizzes": bool(expectation.get("expected")),
        "expectation": expectation,
        "survived": len(survived),
        "survived_reused": len(survived_updated),
        "survived_unreused": len(survived_stale),
        "deleted": len(deleted),
        "added": len(added),
        "deleted_ids": deleted,
        "added_ids": added,
        "reviewed_deleted": reviewed_deleted,
        "scheduled_deleted": scheduled_deleted,
        "reuse_missed": reuse_missed,
        # 只报告：被删旧题与另一道**旧**行同内容（存量重复题），不是判据失效
        "duplicates_in_store": duplicates_in_store,
        # 只报告：跑前本篇的同内容重复组（存量数据的形状）
        "duplicate_groups_before": duplicate_groups_before,
        "scheduling_changed": scheduling_changed,
        # 孤儿（缺陷 C）：**全库** id 列表 + 增量。blocking 只看 `*_new`，
        # 所以真库那 1 条历史孤儿不会让第一次跑就停手。
        "orphan_states_before": orphan_states_before,
        "orphan_states_after": orphan_states_after,
        "orphan_states_new": orphan_states_new,
        "orphan_logs_before": orphan_logs_before,
        "orphan_logs_after": orphan_logs_after,
        "orphan_logs_new": orphan_logs_new,
        "orphan_states_delta": len(orphan_states_new),
        # 转正后仍缺状态的题（=0 才说明"题库与状态表没脱钩"）
        "quizzes_without_state": len(quizzes_without_state),
        "quizzes_without_state_ids": quizzes_without_state,
        # 其中**本次新加**的（blocking 用这一份；绝对值会踩真库 693 道历史脏行）
        "added_without_state": added_without_state,
        "review_logs_before": sum(before["review_logs"].values()),
        "review_logs_after": sum(logs_after.values()),
        "quiz_states_before": len(before["review_states"]),
        "quiz_states_after": len(after["review_states"]),
        "target_version": after["target_version"],
        "shadows_after": shadows_after,
        "fk_violations_before": fk_before,
        "fk_violations_after": fk_after,
        "fk_violations_delta": fk_after - fk_before,
    }


def judge(diff: Dict[str, Any]) -> Dict[str, Any]:
    """把判据翻译成结论（给 driver 决定"继续 / 停手"）

    `pass_b1_invariants` 里的"B1"是历史名字：它现在装的是**所有"库坏了"的判据**
    （复用判据/调度字段/孤儿/影子残留 + 题数异常 + 外键上涨）。
    `--no-stop-on-reviewed-loss` **不碰**这一组 —— 那个开关只影响
    `reviewed_loss`（"复习记录变少"），见模块 docstring 的对照表。

    ⚠️ `duplicates_in_store` **有意不进** `hard_bugs`：它说的是"库里本来就有同内容
    重复题"（存量数据），删掉其中一道不是 B1 判据失效。把它做成阻断就是 2026-11-24
    `db9d15b8` 那次"整批中止"的复现。返回值的键集合是契约（用例钉了三个键），
    所以它只出现在 `diff` 里，不进 `verdict`。

    ## 题数异常的两条形态（缺陷 B：第二条是 2026-11-25 补的）

    | 键 | 判据 | 抓的是什么 |
    |---|---|---|
    | `quiz_count_anomaly` | `before_total > 0 且 after_total == 0` | 整篇题被清空 |
    | `quiz_generation_empty` | `before_total == 0 且 after_total == 0 且 expected_quizzes` | **跑前就 0 题的笔记这次该出题却没出** |

    第二条为什么必须存在：旧判据要求 `before_total > 0`，于是"0 题笔记"成了盲区 ——
    一篇有 12 张卡、0 道题的笔记，即使生成彻底失败（生产在
    `understand_tasks.py:3989-4006` 静默 `return`，**不抛异常**）也不会停手，
    退出码 0、`run.json` 一切正常。这正是本仓反复在打的"假绿"。

    第二条为什么**不会误报**：`expected_quizzes` 只由 `generation_expectation` 给出，
    而那一条在拿到正证据前恒为 `False` —— 没卡（`:3289-3291` 合法 return）、
    响着失败（进 `failures`）、账本说"没走到第 5 步"、跑前有题（第一条已管）
    四种形态全部落 `False`。

    ## 2026-11-25 补的三条（同一份审计）

    | 键 | 判据 | 为什么是这个口径 |
    |---|---|---|
    | `orphan_states_up` / `orphan_logs_up` | 全库孤儿集合里出现**跑前没有的** id | 真库基线本来就是 1 条孤儿；"非空即拦"会停在一笔历史旧账上（缺陷 C） |
    | `no_progress` | `before_total>0` 且 `added==0` 且 `deleted==0` 且 `survived_reused==0`，唯一豁免是 `duplicate_groups_before` 非空 | 一次"什么也没发生"的重跑（没删、没加、没复用）**和成功在产物里长得一模一样**；而跑前 0 题的形态由 `quiz_generation_empty` 管，不在这里重复计（否则 `--all` 会在 6 篇无卡笔记上假停） |
    | `quizzes_without_state` | `added>0` 且**新增行里**有题没有状态行 | 转正成功（`added>0`）却漏建状态 = M3 那个缺陷；但真库现有 693 道**历史**题没有状态行，按绝对值拦会假停（与孤儿同一个纪律：只判本次新增的） |

    ⇒ 三条都遵守同一条纪律：**判"这次跑坏了没有"，不判"库里本来干不干净"**。
    """
    hard_bugs: Dict[str, Any] = {
        "reuse_missed": diff["reuse_missed"],
        "scheduling_changed": diff["scheduling_changed"],
        "shadows_after": diff["shadows_after"],
    }
    # 孤儿**增量**（缺陷 C）：真库基线 1 条（`d26823c3-…`）⇒ 只判新增，
    # 否则第一次跑就停在一笔与本次重跑无关的历史旧账上。
    if diff.get("orphan_states_new"):
        hard_bugs["orphan_states_up"] = {
            "before": len(diff.get("orphan_states_before") or []),
            "after": len(diff.get("orphan_states_after") or []),
            "new_ids": diff["orphan_states_new"],
        }
    if diff.get("orphan_logs_new"):
        hard_bugs["orphan_logs_up"] = {
            "before": len(diff.get("orphan_logs_before") or []),
            "after": len(diff.get("orphan_logs_after") or []),
            "new_ids": diff["orphan_logs_new"],
        }
    # 题数异常（既有）：跑前有题、跑完 0 道。这一条**必须**独立于 `reviewed_deleted`——
    # 整篇清空时那些被删的题很可能一条复习记录都没有（所以 `reviewed_loss` 会是 0，
    # 门禁根本不会拦），而"一道题都不剩"本身已经是坏结果。
    before_total = int(diff.get("before_total", 0) or 0)
    after_total = int(diff.get("after_total", 0) or 0)
    if before_total > 0 and after_total == 0:
        hard_bugs["quiz_count_anomaly"] = {
            "before_total": diff["before_total"],
            "after_total": diff["after_total"],
        }
    # 题数异常（缺陷 B 的补丁）：跑前 0 题、**预期应出题**、跑完还是 0 题。
    # `expected_quizzes` 的判据见 `generation_expectation`（默认 False ⇒ 宁可漏报不误报）。
    expectation = diff.get("expectation") or {}
    if before_total == 0 and after_total == 0 and bool(diff.get("expected_quizzes")):
        hard_bugs["quiz_generation_empty"] = {
            "before_total": 0,
            "after_total": 0,
            "cards": expectation.get("cards"),
            "expected_because": expectation.get("reason"),
            "evidence": expectation.get("evidence"),
        }
    fk_delta = int(diff.get("fk_violations_delta", 0) or 0)
    if fk_delta > 0:
        hard_bugs["fk_violations_up"] = {
            "before": diff.get("fk_violations_before"),
            "after": diff.get("fk_violations_after"),
            "delta": fk_delta,
        }
    # `no_progress`：跑前有题，而这次**没删、没加、没复用** ⇒ 一次什么都没做的重跑。
    #
    # 为什么只在 `before_total > 0` 时判：跑前 0 题的形态由 `quiz_generation_empty`
    # （以及"没卡就是合法 0 题"）管；如果这里也判，`--all` 选中的 6 篇无卡笔记
    # 会立刻把整批停掉 —— 那正是本仓反复在打的假红。
    #
    # 为什么 `duplicate_groups_before` 是唯一豁免：跑前这篇本来就有同内容重复行时，
    # `promote_shadow_quizzes` 的"宁多勿删"可以让这一篇的计数停在原地（留下的重复
    # 行既不删也不算复用），"什么都没动"有**存量数据**这一种合法解释。
    if (
        before_total > 0
        and int(diff.get("added", 0) or 0) == 0
        and int(diff.get("deleted", 0) or 0) == 0
        and int(diff.get("survived_reused", 0) or 0) == 0
        and not diff.get("duplicate_groups_before")
    ):
        hard_bugs["no_progress"] = {
            "before_total": before_total,
            "after_total": after_total,
            "added": diff.get("added"),
            "deleted": diff.get("deleted"),
            "survived_reused": diff.get("survived_reused"),
        }
    # `quizzes_without_state`：只在**本次新增**的行缺状态时阻断（M3 缺陷）。
    # 修复后应恒为 0；`added==0` 或只有历史脏行时保持"只报告"。
    if int(diff.get("added", 0) or 0) > 0 and diff.get("added_without_state"):
        hard_bugs["quizzes_without_state"] = {
            "added": diff.get("added"),
            "added_without_state": diff["added_without_state"],
            "quizzes_without_state": diff.get("quizzes_without_state"),
        }
    blocking = {k: v for k, v in hard_bugs.items() if v}
    return {
        "pass_b1_invariants": not blocking,
        "blocking": blocking,
        "reviewed_loss": len(diff["reviewed_deleted"]),
    }


# ==========================================================================
# 真跑（生产同一条代码路径）
# ==========================================================================


#: 驱动器写进 `task_runs.task_name` 的名字
#:
#: ⚠️ 刻意**不含** `convert_document_task` / `clean_document_task` /
#: `understand_document_task` 任何一段子串：`task_run_service.task_name_to_note_stage()`
#: 用子串匹配决定"僵尸任务收尾时要不要改**笔记状态**"。这三段一旦出现在名字里，
#: 一条心跳超时的账本行就会把笔记改成 `failed` / `learning_failed` —— 驱动器
#: 明令"不动笔记状态"，所以名字必须落在那个映射之外。
RERUN_TASK_NAME = "app.scripts.rerun_quiz_questions"


def _note_user_id(db_path: Path, note_id: str) -> Optional[str]:
    """这篇笔记的归属用户（写进 `task_runs.user_id`；查不到就留空，不阻断）"""
    con = _ro(db_path)
    try:
        row = con.execute("SELECT user_id FROM notes WHERE id = ?", (note_id,)).fetchone()
        return row[0] if row else None
    finally:
        con.close()


def task_ledger_available(db_path: Path) -> bool:
    """`task_runs.metadata` 这一列在不在（缺了就别假装账本会落地）"""
    con = _ro(db_path)
    try:
        cols = {r[1] for r in con.execute('PRAGMA table_info("task_runs")')}
        return "metadata" in cols
    finally:
        con.close()


async def _begin_task_run_row(db_path: Path, note_id: str) -> Optional[str]:
    """为本篇建一条 `task_runs` 行，返回 `task_id`（失败返回 `None`）

    ## 为什么必须自己建

    `_write_task_ledger()` 的第一行是 `if not task_id: return`，而生产链路上这个
    id 来自 `self.request.id`（Celery）。驱动器不经过 Celery、没有 request，
    所以改造前它调的是 `_generate_questions(note_id, None, None, version)` ——
    **`task_id` 恒为 None ⇒ 任务级账本一行都没落过**（K2 报告 §7.2 的第 1 条）。

    这里复用同一层的 `ensure_task_run()`（幂等、同一张表、同一套列语义），
    只是 id 由驱动器自己生成；`user_id` 一并带上，因为 `task_runs.user_id`
    是 `api/tasks.py` 归属校验的依据（2026-11 审计 01-B1）。

    `max_attempts=1`：驱动器不重试，重跑一次就是一条新行 —— 账本是"这一次做了什么"，
    不是"同一个任务的第几次尝试"。
    """
    from app.services.task_run_service import ensure_task_run

    task_id = f"rerun-quiz-{uuid4()}"
    try:
        run = await ensure_task_run(
            task_id,
            RERUN_TASK_NAME,
            note_id=note_id,
            user_id=_note_user_id(db_path, note_id),
            max_attempts=1,
            stage="rerun_quiz_questions",
        )
    except Exception as exc:  # noqa: BLE001 - 账本建不起来不许拖垮重跑
        _log(f"    ⚠ 建 task_runs 行失败（本篇没有任务级账本）: {exc}")
        return None
    if run is None:
        _log("    ⚠ 建 task_runs 行失败（ensure_task_run 返回 None）⇒ 本篇没有任务级账本")
        return None
    return task_id


async def _finish_task_run_row(task_id: Optional[str], *, error: Optional[str]) -> None:
    """收尾这条 `task_runs` 行（成功/失败两个终态）

    为什么必须收尾：留成 `running` 的话，`reap_stale_tasks()` 会在心跳超时后把
    它判成 `stale`；虽然 `RERUN_TASK_NAME` 落在那张"笔记状态映射表"之外
    （不会误改笔记），但"库里躺着一条永远 running 的任务"本身就会污染
    `/ready` 的进行中统计。
    """
    if not task_id:
        return
    from app.services.task_run_service import mark_failed, mark_succeeded

    try:
        if error:
            await mark_failed(task_id, f"重跑驱动器：{error}")
        else:
            await mark_succeeded(task_id)
    except Exception as exc:  # noqa: BLE001 - 收尾失败只记日志
        _log(f"    ⚠ 收尾 task_runs 行失败（忽略）: {exc}")


async def _generate_for_note(note_id: str, version: str, task_id: Optional[str] = None) -> Optional[str]:
    """调生产实现重出题目；返回错误串（成功返回 None）

    `task_id` 是**任务级账本的门票**：透传给 `_generate_questions(..., task_id=...)`，
    它内部每次 `_write_task_ledger()` 才会真的写 `task_runs.metadata["quiz_generation"]`。
    给 `None` 时行为与改造前逐字相同（逐行账本照旧，任务级那份不写）。

    ⚠️ 必须在**同一个事件循环**里跑完所有笔记：`app.database` 的 engine /
    session factory 是 `lru_cache` 单例，连接池绑定在创建它的 loop 上
    （`scripts/rerun_clean.py:852-855` 记过同一个坑）。
    """
    from app.tasks.understand_tasks import _generate_questions

    try:
        await _generate_questions(note_id, None, None, version, task_id)
        return None
    except Exception as exc:  # noqa: BLE001 - 失败要进失败清单，不能吞
        return f"{type(exc).__name__}: {exc}"


# ==========================================================================
# 花费口径（预算闸必须"不骗人"）
# ==========================================================================
#
# ## 改造前为什么"闸看着生效、实际不生效"（2026-11-24 真库实测）
#
# 旧实现是 `coalesce(sum(cost),0)`：`cost` 为 NULL 的行**贡献 0**。而真库
# `llm_calls` 3923 行里只有 1850 行有 `cost`（2073 行 NULL，其中 2024 行是历史
# 模型名 `deepseek-v4-flash` —— 它**不在** `config.LLM_DEFAULT_PRICE_TABLE` 里）。
# 于是给了 `--max-cost-usd` 时，"DB 里一行价都没有的一段调用"算出来的花费是 $0，
# 闸永远不响。这比没有闸更危险：没有闸时人知道自己在裸奔。
#
# ## 口径（三层，缺一不可）
#
# | 层 | 含义 | 进不进闸 |
# |---|---|---|
# | `cost_known_usd` | 台账里**真有** `cost` 的行之和（历史事实） | 进 |
# | `cost_estimated_usd` | `cost IS NULL` 的行按 `LLM_DEFAULT_PRICE_TABLE` + token **估算**（标 `[est]`） | 进 |
# | `unpriced_calls` / `unpriced_tokens` | `cost IS NULL` **且**价表里查不到这个 `(provider, model)` ⇒ 算不出来 | 不进，但**必须报告** |
#
# ⇒ 闸值 `cost_usd = known + estimated`；`coverage = (calls - unpriced)/calls`。
# `coverage < 1` 时说清楚"闸只覆盖 X% 的调用"：那不是精确预算，是**下限保护**。
#
# ## 两条硬纪律
#
# 1. **不许给历史 NULL 行补 `cost`**（那会凭空造出"当时没记的钱"，已定决策）。
#    本文件对 `llm_calls` **只读**：不加 `UPDATE`，估算值只活在内存与产物 json 里。
# 2. **估算必须带标注**：日志与产物里一律 `[est]`，且估算按 **峰时价**（`at=None`）
#    ⇒ 是**上界**。闸宁可早停，不许晚停；而谷时真实价是峰时的一半，所以这个上界
#    最多把某段花费算成 2 倍（`config.price_period_at` 的时段规则见价表条目）——
#    对"别花超"这个用途是安全方向，对"别再花了"这个用途偏保守。

#: 估算时用的价档说明（写进日志/产物，别让人误以为是台账金额）
_ESTIMATE_NOTE = "估算[est]：价表峰时价 × token（上界，非台账金额）"


def estimate_unknown_row_cost(
    provider: Optional[str],
    model: Optional[str],
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int,
) -> Tuple[Optional[float], Optional[str]]:
    """把一行"没有 cost"的调用按现有价表折成金额；查不到价返回 `(None, None)`

    直接复用 `llm_accounting_service.estimate_cost`（**同一份价表、同一套命中/未命中
    拆分**），不在这里抄第二份公式 —— 抄一份的下场是"估算与台账口径不同步"，
    而那种错误只在有人算总账时才会暴露。

    `at=None` ⇒ 按**峰时**价（`estimate_cost` 的既有语义：没有时刻信息时取上界）。
    刻意**不**传 `created_at`：峰会跨时段的窗口里按行分组要再多一层 SQL 复杂度，
    而"上界"正是预算闸需要的方向。

    Returns:
        `(cost, currency)`；价表里没有这个 `(provider, model)` 时是 `(None, None)`
    """
    from app.services.llm_accounting_service import estimate_cost

    return estimate_cost(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cached_tokens=cached_tokens,
        provider=provider,
        model=model,
        at=None,
    )


def _llm_cost(db_path: Path, since_iso: str, version: str) -> Dict[str, Any]:
    """这一段窗口（`created_at >= since` 且 `prompt_version = version`）的**三层花费口径**

    两次只读查询：① 整段的 known/unpriced 计数；② 把 `cost IS NULL` 的行按
    `(provider, model)` 聚合后逐组估算（组数是个位数，比逐行联网/查表 2000 次便宜）。

    ⚠️ 只统计**本版提示词**的调用：`prompt_version` 为 NULL 的历史行属于"改造前
    根本不知道自己在跑哪版"的那一批，与本次重跑的花费无关；把它们算进来会让闸
    一启动就"已经超预算"。这条口径与 `_llm_delta` 一直以来的行为一致。
    """
    con = _ro(db_path)
    try:
        row = con.execute(
            """SELECT count(*), coalesce(sum(total_tokens),0), coalesce(sum(prompt_tokens),0),
                      coalesce(sum(completion_tokens),0), coalesce(sum(cached),0),
                      coalesce(sum(cost),0), sum(cost IS NOT NULL), sum(cost IS NULL)
               FROM llm_calls WHERE created_at >= ? AND prompt_version = ?""",
            (since_iso, version),
        ).fetchone()
        groups = con.execute(
            """SELECT provider, model, count(*),
                      coalesce(sum(prompt_tokens),0), coalesce(sum(completion_tokens),0),
                      coalesce(sum(cached_tokens),0)
               FROM llm_calls
               WHERE created_at >= ? AND prompt_version = ? AND cost IS NULL
               GROUP BY provider, model""",
            (since_iso, version),
        ).fetchall()
    finally:
        con.close()

    calls = int(row[0] or 0)
    known_usd = round(float(row[5] or 0.0), 6)
    rows_with_cost = int(row[6] or 0)
    rows_without_cost = int(row[7] or 0)

    estimated_usd = 0.0
    unpriced_calls = 0
    unpriced_tokens = 0
    unpriced_models: List[str] = []
    priced_groups: List[tuple] = []
    for provider, model, n, pt, ct, cached in groups:
        cost, currency = estimate_unknown_row_cost(provider, model, pt, ct, cached)
        if cost is None:
            unpriced_calls += int(n or 0)
            unpriced_tokens += int(pt or 0) + int(ct or 0)
            unpriced_models.append(f"{provider or '?'}/{model or '?'}")
            continue
        priced_groups.append((int(n or 0), int(pt or 0), int(ct or 0), currency, float(cost)))

    # 币种：估算只在**单一币种**时才并入闸值；出现两种币种就按 `_resolve_single_cost`
    # 的同一条理由（USD+CNY 相加没有意义）把这部分标成"算不出来"，而不是硬加成一个数字。
    estimated_currencies = {g[3] for g in priced_groups}
    if len(estimated_currencies) > 1:
        for n, pt, ct, _currency, _cost in priced_groups:
            unpriced_calls += n
            unpriced_tokens += pt + ct
        unpriced_models.append("多币种混合（估算不并入闸值）")
        currency_out = None
    else:
        estimated_usd = sum(g[4] for g in priced_groups)
        currency_out = next(iter(estimated_currencies), None)

    priced = calls - unpriced_calls
    return {
        "calls": calls,
        "tokens": int(row[1] or 0),
        "prompt_tokens": int(row[2] or 0),
        "completion_tokens": int(row[3] or 0),
        "cached_hits": int(row[4] or 0),
        # 台账事实（历史行只有这些）
        "cost_known_usd": known_usd,
        # 未知行按价表估算（上界；标 [est]）
        "cost_estimated_usd": round(estimated_usd, 6),
        # 闸口径 = 已知 + 估算
        "cost_usd": round(known_usd + estimated_usd, 6),
        "cost_currency": currency_out,
        "cost_rows_known": rows_with_cost,
        "cost_rows_unknown": rows_without_cost,
        "cost_rows_estimated": rows_without_cost - unpriced_calls,
        "unpriced_calls": unpriced_calls,
        "unpriced_tokens": unpriced_tokens,
        "unpriced_models": sorted(set(unpriced_models)),
        # 闸能覆盖的调用占比（1.0 = 这一段每一次调用都能定价）；没有调用时 None
        "cost_coverage": (round(priced / calls, 4) if calls else None),
    }


def _llm_delta(db_path: Path, since_iso: str, version: str) -> Dict[str, Any]:
    """这一篇期间的 v6 花费（`llm_calls.created_at` 是 UTC）

    ⚠️ `cost_usd` 自 2026-11-24 起是**闸口径**（已知 + 未知行估算），不是
    `sum(cost)` 了。理由见本文件 §「花费口径」：旧口径下 NULL 行贡献 0，
    闸看着生效、实际不生效。要旧口径的数字请读 `cost_known_usd`。
    """
    return _llm_cost(db_path, since_iso, version)


def cost_gate_value(usage: Dict[str, Any]) -> float:
    """闸用的花费数字：`已知 + 估算`（缺键时退回 `cost_usd`，兼容老形状的桩）"""
    if "cost_known_usd" in usage or "cost_estimated_usd" in usage:
        return round(float(usage.get("cost_known_usd") or 0.0) + float(usage.get("cost_estimated_usd") or 0.0), 6)
    return round(float(usage.get("cost_usd") or 0.0), 6)


def cost_gate_line(usage: Dict[str, Any]) -> str:
    """一行人类可读的花费口径（日志里**永远**要能看出"哪部分不是台账金额"）"""
    gate = cost_gate_value(usage)
    parts = [f"${gate}（已知 ${float(usage.get('cost_known_usd') or 0.0)}"]
    estimated = float(usage.get("cost_estimated_usd") or 0.0)
    parts.append(f" + {_ESTIMATE_NOTE} ${estimated}" if estimated else " + 估算 $0")
    text = "".join(parts) + "）"
    unpriced = int(usage.get("unpriced_calls") or 0)
    coverage = usage.get("cost_coverage")
    if unpriced:
        text += (
            f" ⚠ 另有 {unpriced} 次调用无法定价（{int(usage.get('unpriced_tokens') or 0)} tokens，"
            f"{'/'.join(usage.get('unpriced_models') or []) or '未知模型'}）⇒ 闸只覆盖"
            f"{_pct(coverage)}，真实花费可能更高"
        )
    return text


def _pct(value: Any) -> str:
    """0-1 的占比 → `xx.x%`（None 表示"没有调用"，不编造成 0%）"""
    if value is None:
        return "（无调用）"
    return f"{float(value) * 100:.1f}%"


def cost_coverage_report(db_path: Path, version: str) -> Dict[str, Any]:
    """开跑前的"闸能覆盖多少调用"体检（全库 + 本版本两档）

    为什么要有这个函数：`--max-cost-usd` 一旦给出，主人会**默认**它兜住了总额。
    而 2026-11-24 的真库形态是 2073/3923 行没有 `cost`、其中 2024 行的模型名
    （`deepseek-v4-flash`）根本不在价表里 ⇒ 那部分花费**在任何口径下都算不出来**。
    不把这句说出来，闸就是"看起来有、其实只有下限"。

    Returns:
        `{"all": {...}, "version": {...}}`，每项含 `calls` / `known_calls` /
        `estimated_calls` / `unpriced_calls` / `unpriced_models` / `coverage`
    """
    con = _ro(db_path)
    try:
        rows = con.execute(
            """SELECT provider, model, prompt_version, count(*),
                      coalesce(sum(prompt_tokens),0), coalesce(sum(completion_tokens),0),
                      coalesce(sum(cached_tokens),0), sum(cost IS NOT NULL), sum(cost IS NULL)
               FROM llm_calls GROUP BY provider, model, prompt_version"""
        ).fetchall()
    finally:
        con.close()

    def _bucket(*, only_version: Optional[str]) -> Dict[str, Any]:
        calls = known = unknown = unpriced = 0
        models: List[str] = []
        for provider, model, pv, n, pt, ct, cached, with_cost, without_cost in rows:
            if only_version is not None and (pv or "") != only_version:
                continue
            calls += int(n or 0)
            known += int(with_cost or 0)
            if not without_cost:
                continue
            unknown += int(without_cost or 0)
            cost, _currency = estimate_unknown_row_cost(provider, model, pt, ct, cached)
            if cost is None:
                unpriced += int(without_cost or 0)
                models.append(f"{provider or '?'}/{model or '?'}")
        return {
            "calls": calls,
            "known_calls": known,
            "estimated_calls": unknown - unpriced,
            "unpriced_calls": unpriced,
            "unpriced_models": sorted(set(models)),
            "coverage": (round((calls - unpriced) / calls, 4) if calls else None),
        }

    return {"all": _bucket(only_version=None), "version": _bucket(only_version=version)}


def announce_cost_gate(db_path: Path, version: str, max_cost_usd: Optional[float]) -> Dict[str, Any]:
    """开跑前把预算闸的口径与被覆盖面**打印出来**（并返回给 `run.json`）

    要求（本任务的硬条件）：**不许**让闸"看起来准"。所以这里至少说三件事：
    口径是什么、哪些行是估算、以及**覆盖不到的那部分有多大**。
    """
    report = cost_coverage_report(db_path, version)
    report["max_cost_usd"] = max_cost_usd
    report["estimate_note"] = _ESTIMATE_NOTE
    if max_cost_usd is None:
        return report

    _log(f"预算闸：上限 ${max_cost_usd}；口径 = 台账成本（known）+ 未知行按价表估算（{_ESTIMATE_NOTE}）")
    ver = report["version"]
    allr = report["all"]
    _log(
        f"  覆盖面（prompt_version={version}）：{ver['calls'] - ver['unpriced_calls']}/{ver['calls']} 次调用"
        f" = {_pct(ver['coverage'])}（有 cost {ver['known_calls']} / 估算 {ver['estimated_calls']}）"
    )
    _log(
        f"  覆盖面（全库）：{allr['calls'] - allr['unpriced_calls']}/{allr['calls']} 次调用"
        f" = {_pct(allr['coverage'])}（有 cost {allr['known_calls']} / 估算 {allr['estimated_calls']}"
        f" / 无法定价 {allr['unpriced_calls']}"
        + (f"：{'、'.join(allr['unpriced_models'])} 不在价表里" if allr["unpriced_models"] else "")
        + "）"
    )
    if ver["coverage"] is not None and ver["coverage"] < 1.0:
        _log(
            f"  ⚠ 本次预算闸只能覆盖 {_pct(ver['coverage'])} 的调用："
            f"{ver['unpriced_calls']} 次调用（{'、'.join(ver['unpriced_models'])}）不在价表里，"
            "这部分花费**任何口径下都算不出来** ⇒ 闸只是**下限**保护，超了会停、没超不代表没花"
        )
    return report


def _abort(
    out_dir: Path,
    summary: Dict[str, Any],
    note_id: str,
    title: str,
    reason: str,
    **extra: Any,
) -> None:
    """统一的停手出口：写 `summary["aborted"]` + `ABORT.json`，并打一行日志

    为什么五类停手共用一个出口：改造前只有"复习记录变少"那一条会写 `ABORT.json`，
    B1 不变量被违反时**什么都不留**（K2 报告 §7.3 记录的形态：库已经变了、证据
    却没有）。`--no-stop-on-reviewed-loss` 之后"停手"的理由变多了，若还各写各的，
    "这次为什么停"就得去读日志才知道。
    """
    summary["aborted"] = {"note_id": note_id, "reason": reason, **extra}
    _log(f"    ✘✘ {reason} —— 停手")
    (out_dir / "ABORT.json").write_text(
        json.dumps(
            {"at": utc_now_iso(), "title": title, **summary["aborted"]},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


async def _run(
    notes: List[Dict[str, Any]],
    db_path: Path,
    out_dir: Path,
    *,
    version: str,
    stop_on_reviewed_loss: bool,
    progress_path: Path,
    max_cost_usd: Optional[float] = None,
) -> Dict[str, Any]:
    summary = {
        "target_version": version,
        "adb": str(db_path),
        "started_at": utc_now_iso(),
        "notes": [],
        "failures": [],
        "aborted": None,
        "task_ledger": False,
        "spent_usd": 0.0,
        "spent_known_usd": 0.0,
        "spent_estimated_usd": 0.0,
        "unpriced_calls": 0,
        "cost_coverage": None,
        "max_cost_usd": max_cost_usd,
    }
    # 账本列在不在，开跑前就说清楚：缺列时 `_write_task_ledger` **只**在日志里
    # 留一条 warning，账本永远是空的 —— 那种"看起来跑了但什么都没记"最难查。
    summary["task_ledger"] = task_ledger_available(db_path)
    if not summary["task_ledger"]:
        _log("⚠ task_runs 没有 metadata 列 ⇒ 任务级账本不会落库（先跑一次 init_db()）")
    # 花费闸的口径与覆盖面：**开跑前**打印，而不是等跑完再说。给了 `--max-cost-usd`
    # 时这是"这道闸兜得住多少"的唯一证据（见 §「花费口径」）。
    #
    # ⚠️ 它只是**诊断**：算不出覆盖面不该拦住重跑（真库在 missing/损坏时另有明确报错，
    # 见 `main()` 的存在性检查）。所以这里降级成一条 warning + 产物里的 `error` 字段，
    # 而不是让它把整批带崩。闸值本身仍然按 已知+估算 算。
    try:
        summary["cost_gate"] = announce_cost_gate(db_path, version, max_cost_usd)
    except Exception as exc:  # noqa: BLE001 - 诊断失败不许拖垮重跑
        summary["cost_gate"] = {"error": f"{type(exc).__name__}: {exc}"}
        _log(f"⚠ 无法评估预算闸的覆盖面（{exc}）—— 闸值仍按 已知+估算 计算")

    spent = 0.0
    spent_known = 0.0
    spent_estimated = 0.0
    unpriced_total = 0
    calls_total = 0
    for i, note in enumerate(notes, 1):
        note_id, title = note["note_id"], note["title"]
        _log(
            f"[{i}/{len(notes)}] {title[:34]}：卡片={note['cards']} 存量题={note['legacy_quizzes']} 正式题={note['quizzes']}"
        )
        before = snapshot_note(db_path, note_id)
        before["target_version"] = version
        # 任务级账本的门票：先建行，再把 id 交给生产实现（见 `_begin_task_run_row`）
        task_id = await _begin_task_run_row(db_path, note_id)
        t0 = time.monotonic()
        started_iso = utc_now_iso()
        err = await _generate_for_note(note_id, version, task_id)
        elapsed = round(time.monotonic() - t0, 1)
        after = snapshot_note(db_path, note_id)
        after["target_version"] = version
        # 缺陷 B：先算"这一篇该不该出题"，再拿去和跑前/跑后的题数对照。
        #
        # 三样证据都在**跑完之后、收尾 `task_runs` 之前**读：生产实现写的出题账本
        # （`promotion.status="cleaned"` = 它自述"一题未出"）、卡片数、"生成抛没抛错"。
        # 缺一样就退回更保守的推断，见 `generation_expectation`。
        ledger_read = read_generation_ledger(db_path, task_id)
        expectation = generation_expectation(
            cards=note["cards"],
            before_total=len(before["quizzes"]),
            error=err,
            ledger_read=ledger_read,
        )
        diff = diff_snapshots(before, after, expectation=expectation)
        verdict = judge(diff)
        usage = _llm_delta(db_path, started_iso, version)
        # 闸口径 = 已知 + 估算（**不是** `coalesce(sum(cost),0)`：NULL 行不再贡献 0）
        note_gate = cost_gate_value(usage)
        spent = round(spent + note_gate, 6)
        spent_known = round(spent_known + float(usage.get("cost_known_usd") or 0.0), 6)
        spent_estimated = round(spent_estimated + float(usage.get("cost_estimated_usd") or 0.0), 6)
        unpriced_total += int(usage.get("unpriced_calls") or 0)
        calls_total += int(usage.get("calls") or 0)
        summary["spent_usd"] = spent
        summary["spent_known_usd"] = spent_known
        summary["spent_estimated_usd"] = spent_estimated
        summary["unpriced_calls"] = unpriced_total
        # 覆盖率按**累计**算（单篇的覆盖率只说明那一篇；run.json 要回答"整批"）
        summary["cost_coverage"] = round((calls_total - unpriced_total) / calls_total, 4) if calls_total else None
        # 账本写完（`_generate_questions` 内部已落）之后才收尾这一行：终态要反映
        # "这一篇成没成"，而不只是"行被创建过"。
        #
        # ⚠️ 库不变量被违反时**也标失败**：那一篇的出题调用可能没抛异常（B1 判据
        # 坏掉是"结果不对"而不是"过程报错"），若把行标成 succeeded，"任务表上全绿、
        # 库里却坏了"就又出现了 —— 正是这一列要消灭的那种绿灯。
        ledger_error = err
        if ledger_error is None and not verdict["pass_b1_invariants"]:
            ledger_error = f"库不变量被违反：{sorted(verdict['blocking'])}"
        await _finish_task_run_row(task_id, error=ledger_error)

        record = {
            "note_id": note_id,
            "title": title,
            "cards": note["cards"],
            "task_id": task_id,
            "error": err,
            "elapsed_s": elapsed,
            "usage": usage,
            "spent_usd": spent,
            "diff": diff,
            "verdict": verdict,
            "before": before,
            "after": after,
        }
        (out_dir / f"note-{note_id[:8]}.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        summary["notes"].append(
            {
                "note_id": note_id,
                "title": title,
                "task_id": task_id,
                "error": err,
                "elapsed_s": elapsed,
                "usage": usage,
                "diff": {k: v for k, v in diff.items() if not k.endswith(("_ids",))},
                "verdict": verdict,
            }
        )
        with progress_path.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "note_id": note_id,
                        "title": title,
                        "at": utc_now_iso(),
                        "task_id": task_id,
                        "error": err,
                        "deleted": diff["deleted"],
                        "added": diff["added"],
                        "reviewed_deleted": len(diff["reviewed_deleted"]),
                        # 只报告：被删旧题由"存量重复行"解释的有几道（非阻断）
                        "duplicates_in_store": len(diff["duplicates_in_store"]),
                        "survived": diff["survived"],
                        # 缺陷 B：这一篇"该不该出题"，以及由此判定的题数异常
                        "expected_quizzes": diff["expected_quizzes"],
                        "quiz_generation_empty": "quiz_generation_empty" in verdict["blocking"],
                        # 2026-11-25 补的三条（判据见 `judge()`）
                        "no_progress": "no_progress" in verdict["blocking"],
                        "quizzes_without_state": diff["quizzes_without_state"],
                        "added_without_state": len(diff["added_without_state"]),
                        "orphan_states_new": len(diff["orphan_states_new"]),
                        "orphan_logs_new": len(diff["orphan_logs_new"]),
                        "tokens": usage["tokens"],
                        # 闸口径（已知 + 估算），**不是** sum(cost)；分量见下面两个键
                        "cost_usd": usage["cost_usd"],
                        "cost_known_usd": usage.get("cost_known_usd"),
                        "cost_estimated_usd": usage.get("cost_estimated_usd"),
                        "cost_coverage": usage.get("cost_coverage"),
                        "unpriced_calls": usage.get("unpriced_calls"),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )

        _log(
            f"    ✔ 用时 {elapsed}s 题 {diff['before_total']}→{diff['after_total']}"
            f"（复用 {diff['survived_reused']} / 删 {diff['deleted']} / 加 {diff['added']}）"
            f" 复习记录丢 {len(diff['reviewed_deleted'])} 道 影子残留 {diff['shadows_after']}"
            f" 无状态题 {diff['quizzes_without_state']}"
            f" 外键违规 {diff['fk_violations_before']}→{diff['fk_violations_after']}"
            f" tokens={usage['tokens']} 花费 {cost_gate_line(usage)}（累计 ${spent}）"
        )
        # 存量重复题（**只报告**）：它解释了"被删的旧题里，有几道只是与另一道旧题同内容"。
        # 这一行存在的意义：下次有人看到 v1 重复题留在库里，能立刻知道这是"宁多勿删"
        # 的既定行为，而不是复用判据没生效。
        if diff["duplicates_in_store"] or diff["duplicate_groups_before"]:
            _log(
                f"    · 存量重复题：跑前同内容重复组 {len(diff['duplicate_groups_before'])} 组 / "
                f"被删旧题里由重复行解释 {len(diff['duplicates_in_store'])} 道"
                f"（{', '.join(q[:8] for q in diff['duplicates_in_store']) or '无'}）⇒ 非阻断"
            )
        # 跑完 0 题时把"预期"说出来：否则 `0→0` 这一行看不出是"这篇本来就没题可出"
        # 还是"这次该出题却没出"（缺陷 B 的症状，见 `generation_expectation`）。
        if diff["after_total"] == 0:
            _log(
                f"    · 跑完 0 题：{'★ 该出题却没出' if diff['expected_quizzes'] else '不在本条判据里'}"
                f"（卡片 {expectation.get('cards')} / 跑前 {expectation.get('before_total')} 题）"
                f" —— {expectation.get('reason')}"
            )
        if err:
            _log(f"    ✘ 任务异常：{err}")
            summary["failures"].append({"note_id": note_id, "title": title, "error": err})

        # ── 停手判据（顺序即优先级）──────────────────────────────────────
        # 1) "库坏了"：B1 判据失效 / 孤儿 / 影子残留 / **题数异常（含"该出题却没出"）**
        #    / **外键上涨** —— 这一组不归 `--no-stop-on-reviewed-loss` 管，任何开关都不放过。
        if not verdict["pass_b1_invariants"]:
            _abort(
                out_dir,
                summary,
                note_id,
                title,
                reason=(
                    "库不变量被违反（复用判据/调度字段/孤儿**新增**/影子残留/题数异常/"
                    "该出题却没出/无进展/新增题缺状态/外键上涨的任一）"
                ),
                blocking=verdict["blocking"],
            )
            break
        # 2) "复习记录变少"：默认停；主人已明确批准"接受复习记录清零"时才可关
        if stop_on_reviewed_loss and verdict["reviewed_loss"]:
            _abort(
                out_dir,
                summary,
                note_id,
                title,
                reason="有复习记录的旧题被删（内容被改写 ⇒ 按 B1 设计会删，但复习历史随之消失）",
                reviewed_deleted=diff["reviewed_deleted"],
                review_logs_before=diff["review_logs_before"],
                review_logs_after=diff["review_logs_after"],
            )
            break
        # 3) 花费闸（与 B1 无关）。只在调用方给了 `--max-cost-usd` 时生效。
        #
        # ⚠️ 比较的是 `spent`（= 已知 + 未知行估算），**不是** `coalesce(sum(cost),0)`。
        # 后者在 NULL 行上贡献 0 ⇒ 历史形态下闸永不响（真库 2073/3923 行 NULL）。
        # 未定价的部分**进不了闸**（算不出来），所以 `unpriced_calls > 0` 时闸只是
        # 下限保护 —— 这一点在开跑前由 `announce_cost_gate` 打印，不靠人猜。
        if max_cost_usd is not None and spent > float(max_cost_usd):
            _abort(
                out_dir,
                summary,
                note_id,
                title,
                reason=f"累计花费 ${spent} 已超预算 ${max_cost_usd}",
                spent_usd=spent,
                spent_known_usd=spent_known,
                spent_estimated_usd=spent_estimated,
                unpriced_calls=unpriced_total,
                max_cost_usd=max_cost_usd,
                cost_coverage=usage.get("cost_coverage"),
            )
            break

    summary["finished_at"] = utc_now_iso()
    return summary


# ==========================================================================
# 入口
# ==========================================================================


def _read_resume(progress_path: Path) -> List[str]:
    if not progress_path.exists():
        return []
    done: List[str] = []
    for line in progress_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            done.append(json.loads(line)["note_id"])
        except (json.JSONDecodeError, KeyError):
            continue
    return done


def _stamp_dir(base: Path, explicit: Optional[str]) -> Path:
    if explicit:
        path = Path(explicit).resolve()
    else:
        path = base / datetime.now().strftime("%Y%m%d-%H%M%S")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _point_app_at_db(db_path: Path) -> str:
    """把 `app.database` 的 engine 指到**同一个文件**，返回写进环境的 URL

    ## 为什么必须有这一步（改造前是个数据安全事故）

    `--db` 此前**只影响本脚本的只读快照与花费统计**：真正改库的是
    `app.tasks.understand_tasks._generate_questions`，它用的是
    `app.database` 的 engine —— 那个 engine 由 `Settings.database_url` 决定，
    与 `--db` 无关。于是"在副本上跑一小批"会变成：

        快照读副本.db（看起来一切安好） → 题目写进 **真库** → 对照全对/全错都是假的

    K2 的仓库外包装器正是这么跑的（它没传 `--db`，所以侥幸一致）。现在两条路
    用同一个文件：`DATABASE_URL` 就是 `Settings.database_url` 的环境变量名
    （`app/config.py:1452-1457` 没设 `env_prefix`，`.env:7` 也是这个键）。

    ⚠️ 必须在**任何 `app.*` 导入之前**调用：`get_settings()` 是 `lru_cache`，
    先导入就先固化。
    """
    url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    current = os.environ.get("DATABASE_URL", "").strip()
    if current and current.replace("\\", "/") != url.replace("\\", "/"):
        _log(f"⚠ 环境变量 DATABASE_URL 原指向 {current}，已按 --db 覆盖为 {url}")
    os.environ["DATABASE_URL"] = url
    return url


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="存量题目按目标提示词版本重跑（真库，B1 保护）")
    ap.add_argument("--db", default=str(DEFAULT_DB), help="数据库（默认真库）")
    ap.add_argument("--target-version", default=DEFAULT_TARGET_VERSION, help='目标提示词版本（默认 "6" = v4）')
    ap.add_argument("--plan", action="store_true", help="只读：列出候选、排除原因与规模后退出（不花 token）")
    ap.add_argument("--apply", action="store_true", help="真跑（没有它只做 --plan 那一步）")
    ap.add_argument(
        "--note-id",
        action="append",
        default=[],
        help="只跑这些笔记（可重复）。**显式点名优先于 --min-quizzes**；点名的笔记一篇都没选中时退出码 2",
    )
    ap.add_argument(
        "--all",
        action="store_true",
        help=(
            "全部候选：等价于 `--min-quizzes 0`，即 **0 存量题但有卡的笔记也纳入**。"
            "不给它时默认 `--min-quizzes 1`（只跑有存量题的笔记）——"
            "这正是 `quiz_generation_empty` 在默认批量模式下永不触发的原因"
        ),
    )
    ap.add_argument("--only-reviewed", action="store_true", help="只挑有复习记录的存量题所在笔记")
    ap.add_argument(
        "--min-quizzes",
        type=int,
        default=1,
        help="存量题数下限（批量的规模旋钮；**不作用于 --note-id 显式点名的笔记**）",
    )
    ap.add_argument("--batch", type=int, default=0, help="本次最多跑 N 篇（0 = 不限；分批可中断）")
    ap.add_argument("--resume", action="store_true", help="跳过 progress.jsonl 里已完成的笔记")
    ap.add_argument("--out", default=None, help="产物目录（默认 _agenttmp/ai-audit/i5-rerun/<时间戳>）")
    ap.add_argument(
        "--stop-on-reviewed-loss",
        dest="stop_on_reviewed_loss",
        action="store_true",
        default=True,
        help="有复习记录的旧题被删时立刻停手（默认开；这是主人要求的门禁）",
    )
    ap.add_argument(
        "--no-stop-on-reviewed-loss",
        dest="stop_on_reviewed_loss",
        action="store_false",
        help=(
            "关掉上面那道门禁（仅在主人**已明确批准**'接受复习记录清零'时使用）。"
            "关掉后仍然会停：题数异常 / 外键上涨 / 孤儿上涨 / B1 判据失效 / 超预算"
        ),
    )
    ap.add_argument(
        "--max-cost-usd",
        type=float,
        default=None,
        help=(
            "累计花费闸（USD，默认不设）。口径 = 台账 cost（known）+ 未知行按价表估算（上界，标 [est]）；"
            "越过即停手，与复习记录开关无关。价表里查不到的模型算不出来 ⇒ 开跑前会打印"
            "「闸只能覆盖 X% 的调用」，那部分只是下限保护"
        ),
    )
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    """入口：清单 → 真跑 → 退出码（**语义表见模块 docstring §「缺陷 D」**）

    | 码 | 含义 | 触发点 |
    |---|---|---|
    | **0** | 成功 / 只读 | 全部篇无事且无失败；`--plan`；`--resume` 全跳过；`--batch` 截到 0 |
    | **1** | 读不到库 | `--db` 不存在 |
    | **2** | 点名空转 | `--note-id` 一篇都没选中（缺陷 A） |
    | **3** | **部分失败** | 跑完了但 `summary["failures"]` 非空（生成抛异常 / `task_runs` 落失败态）。**不停手** |
    | **4** | 停手 | 库不变量 / 复习记录丢失（默认开）/ 超预算 |

    优先级 **4 > 3 > 0**；同一份码也写进 `run.json` 的 `exit_code`，
    免得"终端滚过去了就没人知道这次到底成没成"。
    """
    args = _build_parser().parse_args(argv)

    db_path = Path(args.db).resolve()
    if not db_path.exists():
        print(f"错误: 数据库不存在: {db_path}", file=sys.stderr)
        return 1
    # 先钉住 engine 指向（必须早于任何 app.* 导入）
    _point_app_at_db(db_path)

    # ★ `--all` 曾是**死参数**（只在 parser 注册，全文没有 `args.all`）：
    #   "全量"实际走的是默认 `min_quizzes=1` ⇒ 真库 50 篇里 43 篇"0 存量题但有卡"
    #   被挡在门外 ⇒ `quiz_generation_empty` 在默认批量模式下永不触发。
    #   现在它等价于 `--min-quizzes 0`；两者同时给时 `--all` 优先（并说出来）。
    min_quizzes = 0 if args.all else args.min_quizzes
    if args.all and args.min_quizzes != 1:
        _log(f"⚠ 同时给了 --all 与 --min-quizzes {args.min_quizzes}：--all 优先（等价 --min-quizzes 0）")

    selection = select_candidates(
        db_path,
        target_version=args.target_version,
        only_reviewed=args.only_reviewed,
        min_quizzes=min_quizzes,
        note_ids=args.note_id or None,
    )
    selection["stats"]["all_notes"] = bool(args.all)
    notes = selection["notes"]
    _log(f"库: {db_path}")
    # ★ 缺陷 A：候选/排除/点名结果**逐条带原因**打到 stdout（`--plan` 只有这一个出口）
    _report_selection(selection)

    # ★ 缺陷 A 的可观测底线：`--note-id` 点名的笔记一篇都没选中 ⇒ **不许** `退出码 0`。
    #   旧实现在这种情况下打印"候选 0 篇"然后返回 0 —— 什么都没做，却说自己成功。
    if args.note_id and not notes:
        asked = len(selection["requested"])
        why = "；".join(
            f"{r['note_id'][:8]}：{r['reason'] or r['hint'] or '未选中'}"
            for r in selection["requested"]
            if not r["selected"]
        )
        _log(f"✘ --note-id 点名的 {asked} 篇笔记一篇都没被选中 ⇒ 空转，退出码 2（不是 0）")
        _log(f"   原因：{why}")
        _log("   要跑这篇请先解决上面的原因（或确认 id 拼对了 / 笔记不在回收站里）")
        return 2

    if args.plan or not args.apply:
        if not args.plan:
            _log("未给 --apply ⇒ 只做清单（有意为之：真跑会花 token 且改库）")
        return 0

    out_dir = _stamp_dir(DEFAULT_OUT, args.out)
    progress_path = out_dir / "progress.jsonl"
    if args.resume:
        done = set(_read_resume(progress_path))
        if done:
            before_n = len(notes)
            notes = [n for n in notes if n["note_id"] not in done]
            _log(f"--resume：跳过已完成 {before_n - len(notes)} 篇")
    if args.batch:
        notes = notes[: args.batch]
    _log(f"本次真跑 {len(notes)} 篇，产物目录 {out_dir}")
    if not args.stop_on_reviewed_loss:
        # 关掉了门禁就必须**说清楚**开了什么：这是主人的一次性授权，
        # 而"仍然会停"的那五类写在模块 docstring 的表里。
        _log(
            "⚠ 复习记录门禁已关闭（--no-stop-on-reviewed-loss）："
            "复习记录变少不再停手；题数异常/外键上涨/孤儿上涨/B1 判据失效/超预算仍会停"
        )

    if not notes:
        # 能走到这里说明**选中**环节是非空的（`--note-id` 空转已在上面退出 2），
        # 排除项只可能来自 `--resume`（都跑完了）或 `--batch 0` ⇒ 退出码 0 是诚实的。
        _log("没有要跑的笔记（--resume 已跳过全部 / --batch 截断到 0；选中清单见上面的输出）")
        return 0

    summary = asyncio.run(
        _run(
            notes,
            db_path,
            out_dir,
            version=args.target_version,
            stop_on_reviewed_loss=args.stop_on_reviewed_loss,
            progress_path=progress_path,
            max_cost_usd=args.max_cost_usd,
        )
    )
    # 排除原因也进产物：`--plan` 的输出会随终端消失，`run.json` 才是事后可查的那一份。
    summary["selection"] = selection_report(selection)
    # ★ 缺陷 D：退出码必须在**写 run.json 之前**定好并落盘 ——
    #   旧实现在这里 `return 0`，于是"跑完了但全批失败"和"全成功"在退出码上同形
    #   （`task_runs` 里那几行还是 `status='failed'`）。优先级 4 > 3 > 0。
    exit_code = 4 if summary["aborted"] else (3 if summary["failures"] else 0)
    summary["exit_code"] = exit_code
    (out_dir / "run.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    total_calls = sum(n["usage"]["calls"] for n in summary["notes"])
    total_tokens = sum(n["usage"]["tokens"] for n in summary["notes"])
    # 闸口径（已知 + 估算）与它的分量：**不要**只报一个 `$` 数字，
    # 否则下一个人又要自己判断"这里面有多少是估的"（见 §「花费口径」）。
    total_cost = round(sum(cost_gate_value(n["usage"]) for n in summary["notes"]), 6)
    total_known = round(sum(float(n["usage"].get("cost_known_usd") or 0.0) for n in summary["notes"]), 6)
    total_est = round(sum(float(n["usage"].get("cost_estimated_usd") or 0.0) for n in summary["notes"]), 6)
    _log(
        f"本次：{len(summary['notes'])} 篇 / v{args.target_version} 调用 {total_calls} 次 / {total_tokens} tokens / "
        f"${total_cost}（已知 ${total_known} + {_ESTIMATE_NOTE} ${total_est}）"
        + (
            f"；⚠ {summary['unpriced_calls']} 次调用无法定价 ⇒ 闸只覆盖"
            f"{_pct((total_calls - summary['unpriced_calls']) / total_calls if total_calls else None)}，真实花费可能更高"
            if summary["unpriced_calls"]
            else ""
        )
    )
    # 任务级账本的落点必须能被一眼看见：每篇一条 task_runs 行，
    # `metadata["quiz_generation"]` 由 `_write_task_ledger` 写（缺列时不会写）。
    with_task = [n for n in summary["notes"] if n.get("task_id")]
    _log(
        f"任务级账本：{len(with_task)}/{len(summary['notes'])} 篇有 task_id"
        f"（task_runs.metadata 列{'在' if summary.get('task_ledger') else '**缺失**，账本不会落库'}）"
    )
    for n in with_task[:5]:
        _log(f"  · task_id={n['task_id']} ← {n['note_id'][:8]}")
    if summary["failures"]:
        _log(f"✘ 失败 {len(summary['failures'])} 篇（不停手，但退出码不会是 0）：")
        for f in summary["failures"]:
            _log(f"  ✘ {f['title'][:34]} {f['error']}")
    if summary["aborted"]:
        _log(f"已停手：{summary['aborted']['reason']} ⇒ 退出码 {exit_code}")
        return exit_code
    if summary["failures"]:
        _log(
            f"✘ 退出码 {exit_code}（部分失败）：{len(summary['failures'])}/{len(summary['notes'])} 篇失败 —— "
            "详见上面的失败清单与 run.json 的 failures"
        )
        return exit_code
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
