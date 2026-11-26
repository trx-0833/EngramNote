"""插入序（insertion order）—— "最新 / 最旧 / 翻页" 的**唯一**定义处（2026-11-23）

## 问题：`created_at` 不是全序

本机 Windows 的系统时钟粒度实测约 **15.6 ms**：连续两次
`datetime.now(timezone.utc)` 取值**逐字节相同**（2000/2000 采样，见
`docs/ai-audit-2026-11.md` §17）。于是同一刻度内写入的多行
`created_at` 完全并列，而 SQL 的 `ORDER BY created_at DESC` 在并列行之间
**不承诺任何顺序**：

| 用法 | 并列时的表现 |
|---|---|
| `.first()` / `LIMIT 1`（"取最新一条"） | 在几条并列行里**随机**命中一条 |
| `OFFSET/LIMIT` 分页 | 每页的并列行顺序可能不同 ⇒ **跨页重复或漏行** |
| `LIMIT N`（"最近 N 条"） | 同一批数据每次取到的子集不同 |

SQLite 实际给的是 rowid 序，但那是**实现细节**，一旦查询计划变化
（走索引、反向扫描、JOIN 重排）就会变。所以并列必须显式定序。

## 为什么是 `rowid`

`rowid` 是 SQLite 的**真插入序**：单调递增、与时钟分辨率无关、**零迁移**。

本仓所有业务表的主键都是 `VARCHAR` 的 `id`（随机 UUID）。SQLite 只在
`INTEGER PRIMARY KEY` 时才把主键当 rowid 的别名（同一个事实记在
`database.py:327` 与 `models/chunk.py:115`），因此这些表**仍有真 rowid**。

被否掉的两个替代：

- **`id` 兜底**：`id` 是随机 UUID，同一刻度内按它排等于按随机数排 ——
  看起来"稳定"，实际是把随机性写死进了顺序。
- **加一个自增序列列**：要迁移（`database.py` 不在本轮可写范围），
  而"半套 DDL"比不改更糟；且 rowid 已经提供了同样的语义。

## 为什么仍然把时间列放在**第一个**排序键

时间是**对外语义**（"按时间倒序"是用户与接口的约定），rowid 只做
**同一刻度的 tiebreak**。调用方看到的仍是时间序，只是并列时从"随机"
变成"插入序"。因此不要把时间列删掉 —— 删了就没法回答"早于某时刻"。

（`llm_accounting_service.call_sequence()` 是刻意的例外：那里问的是
"我刚插入的是哪一行"，纯 rowid 更直接。本模块不改变它的口径。）

## ⚠️ 多表 JOIN 必须带**表名前缀**

```python
insert_seq("knowledge_cards")   # ORDER BY knowledge_cards.rowid
```

裸 `rowid` 在"两张表都有 rowid"的 JOIN 里是 `ambiguous column name`，
**直接报错**（实测含 `LEFT OUTER JOIN`，见 §17）。本仓已知的三处
JOIN 定序：`api/cards.py`（`knowledge_cards` / `quiz_items`）、
`project_service.py`（`notes`）。

## 边界（不是缺陷，别顺手改）

`created_at >= cutoff`、`date(created_at)` 按天分组、`updated_at` 展示
之类**不是定序**，它们不读"哪一行更早/更新"的先后，不需要 tiebreak。
本模块只负责排序键。

## 已知风险

① 绑定 SQLite（本仓只用它，见 `AGENTS.md` §3）—— 换库时本模块要跟着换；
② `VACUUM` 有权重编号**没有** `INTEGER PRIMARY KEY` 的表的 rowid。实测
   相对插入序保持（VACUUM 按 rowid 序重建），但 SQLite 文档不承诺：`待证`；
③ rowid 会**复用**（删掉最大 rowid 的行后再插会拿到同一个值）⇒ 只能当
   **查询期** tiebreak，**不要**当对外 id 或跨请求持久化的游标。
"""

from __future__ import annotations

from typing import Optional, Tuple

from sqlalchemy import literal_column
from sqlalchemy.sql.elements import ColumnClause, ColumnElement

__all__ = ["insert_seq", "newest_first", "oldest_first"]


def insert_seq(table: Optional[str] = None) -> ColumnClause:
    """插入序排序键（SQLite `rowid`）

    Args:
        table: 表名。单表查询可省略；**多表 JOIN 必须给**，否则
            `ambiguous column name: rowid`。

    Returns:
        可直接放进 `order_by()` 的 `literal_column("rowid")` /
        `literal_column("table.rowid")`。
    """
    if table is None:
        return literal_column("rowid")
    return literal_column(f"{table}.rowid")


def newest_first(column: ColumnElement, table: Optional[str] = None) -> Tuple[ColumnElement, ColumnClause]:
    """`最新在前` 的排序键：`(column DESC, rowid DESC)`

    用法：`.order_by(*newest_first(Note.created_at))`

    Args:
        column: 时间列（第一个排序键，对外语义）。
        table: JOIN 时的表名（见 `insert_seq`）。
    """
    return (column.desc(), insert_seq(table).desc())


def oldest_first(column: ColumnElement, table: Optional[str] = None) -> Tuple[ColumnElement, ColumnClause]:
    """`最早在前` 的排序键：`(column ASC, rowid ASC)`

    用法：`.order_by(*oldest_first(QuizItem.created_at))`

    ⚠️ 顺序本身是语义的一部分：`shadow_promotion` 里"哪几张先转正"就
    取决于这个顺序，并列时按 rowid 排 = 按真正插入的先后排。

    Args:
        column: 时间列（第一个排序键，对外语义）。
        table: JOIN 时的表名（见 `insert_seq`）。
    """
    return (column.asc(), insert_seq(table).asc())
