"""影子卡片转正与清理（C4，2026-11-20）

重跑理解的原子替换：新卡片以 `is_shadow=True` 标记生成（对用户不可见），
生成**成功**后一次性转正（去标记 + 清旧卡），**失败**则只删影子、旧卡原封不动。

与 `card_intake_service.save_cards_idempotent` 的内容寻址复用互补：
同内容卡片在影子模式下仍复用旧卡（不创建影子副本），复习记录保留。

## 转正的判定逻辑

`save_cards_idempotent` 返回 `SaveOutcome.hashes_confirmed`——本批次
"确认仍在产出中"的内容指纹集合（含复用 + 新建两种）。转正函数据此判定：

| 旧卡（is_shadow=False） | 判定 | 动作 |
|---|---|---|
| `card_category = 'extension'` | **拓展卡：不参与 stale 判定**（见下节） | **保留**（复习记录跟着走） |
| content_hash ∈ confirmed_hashes | 新理解确认了这个内容 | **保留**（复习记录跟着走） |
| content_hash ∉ confirmed_hashes | 新理解不再产出这个内容 | **删除**（含依赖的题目与图谱关系） |
| content_hash IS NULL | 历史行，无法判定 | **保留**（宁多勿删） |

## 拓展卡不参与 stale 判定（2026-11-26）

### 缺陷形态

理解管道（`card_intake_service.save_cards_idempotent`）**从不产出**拓展卡；
拓展卡只由 `knowledge_link_service.generate_extension`（`:536-548`）在
"父卡掌握度 ≥ 80 后人工/半自动触发"时产出。于是重跑理解时它们的指纹
**永远**不在 `confirmed_hashes` 里 ⇒ 走上面第 2 行 ⇒ 被删 ⇒
它们名下的题目（真库 6/6 各 1 道）与复习历史一起级联删。

改造前这条被 **`content_hash IS NULL` 那一行**意外挡住了（`knowledge_link_service`
写卡时不写指纹）。真库 `5ea5d3dd` 的指纹已被迁移**回填**（只读实测 2026-11-26：
6 张拓展卡指纹**非空**）⇒ 这道意外的护栏没了，第一次重跑理解就会删掉
6 张卡 + 6 道题 + 它们的复习历史。

### 判据：`card_category`，不是 `parent_card_id`

真库取值分布（只读实测 2026-11-26，`knowledge_cards` 共 4368 行）：

| `card_category` | 行数 | `parent_card_id IS NOT NULL` |
|---|---|---|
| `regular` | 4362 | **0** |
| `blind_spot` | 0 | 0 |
| `extension` | **6** | **6** |

- `card_category` 是 `models/knowledge_card.py:98-100` 的列，**NOT NULL、
  默认 `'regular'`**，枚举 `regular / blind_spot / extension`；
- 理解管道**不写**这一列 ⇒ 管道产出的卡全部是 `'regular'`（默认值），
  所以"这条判据会不会把管道自己的卡也豁免掉"的答案是**不会**；
- `parent_card_id IS NOT NULL` 今天与 `extension` **等价**（6/6，
  且反向 0 行），但它是**结构**而不是**语义**：将来任何一条"普通子卡"
  的写路径都会把它拖进豁免区。所以判据取 `card_category == 'extension'`，
  `parent_card_id` 只用来在日志里说明"其中几张还挂着父卡"。

**反向护栏**：`regular` 卡（含 `parent_card_id` 有值的普通子卡）照旧按指纹
判 stale —— 修一个豁免不许把删除判据整体废掉
（`tests/test_quiz_shadow.py::TestExtensionCardStaleExemption` 三条用例）。

`待证`：`knowledge_link_service` 若哪天产出 `card_category='extension'` 但
**父卡为空**的卡，它同样被豁免（按语义这是对的：它仍不是理解管道的产物）。

| 影子卡（is_shadow=True） | 判定 | 动作 |
|---|---|---|
| 任何 | 新理解产出 | **转正**（is_shadow=False） |

## 门拒 ⇒ 不删旧卡（C-05，2026-11-23）

这里的删除判据只有一条：旧卡 `content_hash ∉ confirmed_hashes`。因此本函数**分不清**
"新内容没被产出"与"新内容产出了但被入库门拒收"—— 两种都会让旧卡被判 stale。

兜底落在判据的**输入侧**，不在本函数：`card_intake_service.save_cards_idempotent`
在一条新内容被门拒收、且本篇存在**同名旧卡**时，会把那张旧卡的指纹加进
`hashes_confirmed`（`_keep_old_cards_for_gate_rejected`，判据写在那里）。
于是旧卡到本函数这里就已经是"仍被产出"⇒ 保留，题目与复习记录一条不动。

**为什么不在本函数里再判一次同名**：入参只有 `confirmed_hashes`（
`tasks/understand_tasks.py:220-222`），被拒的条目从未落库、库里没有痕迹；
唯一知道"同名新卡被拒"的地方是门的现场。在这里加同名判断只会写成死代码。

## `parent_card_id`：两条自动删卡路径都漏了这个自引用外键（P0-A，2026-11-25）

`knowledge_cards.parent_card_id` 是指向**本表**的外键（`models/knowledge_card.py:105-107`，
`ondelete` 缺省 = **NO ACTION**），而 `PRAGMA foreign_keys=ON`（`database.py`）下
SQLite **逐行立即检查**外键。于是删一张父卡时，只要**还有一张留下的子卡**
（`parent_card_id = 父卡`）指着它 ⇒ `IntegrityError: FOREIGN KEY constraint failed`
⇒ 本函数的单事务**整笔回滚**。

另外两条删卡路径**早就有这一步**：

| 路径 | 解链语句 |
|---|---|
| `api/cards.py:241-244`（用户手删一张卡） | `update(KnowledgeCard).where(parent_card_id == card_id).values(parent_card_id=None)` |
| `note_service.py:680-686`（物理删笔记） | `update(KnowledgeCard).where(parent_card_id.in_(card_ids)).values(parent_card_id=None)` |
| **`promote_shadow_cards`（本文件，改造前缺）** | 见「级联清理」第 4.5 步 |
| **`cleanup_shadow_cards`（本文件，改造前缺）** | 见该函数步骤 ④.5 |

仓库自己写过这道守卫 —— `scripts/cleanup_shadow_orphans.py:37-40` 明写
"还有一个**容易被漏掉**的引用：`knowledge_cards.parent_card_id`（自引用外键）"，
但那次只进了**手工脚本**，两个自动跑的函数都没有。

### 为什么重跑理解**必然**踩上（真库 `5ea5d3dd`，6 行活数据）

拓展卡的产出路径是 `knowledge_link_service.py:536-548`：它写 `parent_card_id`、
**不写 `content_hash`** ⇒ 转正时走"指纹为 NULL ⇒ 保留"那一支 ⇒ 子卡**留下**。
父卡一旦内容变化就判 stale ⇒ 要删 ⇒ 上条形态成立 ⇒ 整笔回滚。
`tasks/understand_tasks.py:231-232` 没有 try/except，异常一路上传到
`self.retry` ⇒ **每次重试都重跑整条 LLM 理解管道**（花钱、花时间，且仍然会失败）。

⚠️ 2026-11-26 起这段"必然性"由**两条**判据各自兜住，别再把它当成只有一条：

| 兜底 | 判据 | 说明 |
|---|---|---|
| 上面那段 | `content_hash IS NULL ⇒ 保留` | 迁移**回填前**的拓展卡靠这一条活下来 |
| 「拓展卡不参与 stale 判定」一节 | `card_category = 'extension'` | 回填**之后**（真库 6/6 指纹非空）靠这一条 |

真正决定"这张卡会不会被删"的是第二条；第一条只是历史形态下**碰巧**也成立。

### 为什么是"解链"而不是"像脏题那样跳过这张卡"

`cleanup_shadow_cards` 对"名下挂着非影子题"的卡选择**跳过**，理由是另一个选择
（删那些题）是**数据丢失**。这里没有这个取舍：解链之后子卡、它的题、它的复习
记录**全部原样存活**，只是不再指向一张不存在的父卡（与 `review_logs.card_id=None`
同一语义："原卡片已被重建/删除"）。跳过反而是纯损失 —— 那张卡会永久留在库里，
每一轮重来一次。

## 单事务保障

转正和清理都走**一个事务**：要么全部完成，要么全部回滚——不存在
"删了一半旧卡然后崩溃"的中间状态。

## 题目侧（B1，2026-11-22 补齐）

`quiz_items` 此前**没有这一层**：`tasks/understand_tasks.py` 的"重新生成题目"
先 `delete(ReviewLog)` + `delete(QuizItem)`（旧 404-412 行）再跑生成，真库实测
一次丢光 **243 条复习历史**，并留下 **1081 行** `ReviewState(item_type='quiz')`
孤儿（新题 `next_review_at=NULL` ⇒ 调度进度归零）。`promote_shadow_quizzes` /
`cleanup_shadow_quizzes` 就是把上面这套搬到题目侧。

差别只有一处：卡片由调用方把 `confirmed_hashes` 传进来（内容寻址在
`save_cards_idempotent` 里做），题目则**从落库的影子行自算指纹**——题目+答案+
题型都在行上，不需要第二份入参。

| 旧题（`is_shadow=False`） | 判定 | 动作 |
|---|---|---|
| 指纹 ∈ 影子题指纹集合 | 同内容 | **复用**：保留 `interval`/`repetition`/`easiness_factor`/`next_review_at` 与该题的 `ReviewLog`，只更新其余字段 |
| 指纹 ∉ 影子题指纹集合 | 内容变了 | **删除**，并**同事务**删其 `ReviewLog` 与 `ReviewState(item_type='quiz')` |
| 指纹为空（历史行） | **现算**再判定 | 与"有指纹"同路：字段都在行上，"无法判定"在这里不成立 |

> 卡片侧对 `content_hash IS NULL` 是"宁多勿删"，题目侧**不能照抄这一条**：
> 真库 3632 道题**全部没有指纹**，若按"无法判定 ⇒ 保留"，第一次重跑就会
> 把旧题全留下、新题全转正 ⇒ 题目数量翻倍。而按"现算指纹"判定，历史行
> 同内容直接复用 —— 这恰好是这条改造要保护的那 243 条复习记录。

### 转正后**补建复习状态**（2026-11-23 M3 真跑实测）

删旧题会**同事务**删掉它的 `ReviewState(quiz)`（上面第 2 行，正确），而新题此前
**不建**状态 ⇒ 真跑 `9948c4e1` 留下的形态是"45 道新题、`next_review_at` 全 NULL、
`review_states(quiz)` 0 行"。用户的答题队列当时看不出问题（`/api/review/due`
查的是 `quiz_items.next_review_at`，NULL = 立即可复习），但状态表是调度进度的
**权威表**：以 `review_states` 为口径的读路径（`list_due_states`、统计、校准）
会整整少一个批次，直到用户答了其中一道题才被惰性补建。

所以转正函数的最后一步（仍在**同一个事务**里）对"本篇所有活着、但缺状态的题"
补建状态：新转正的那些写 `next_review_at = 转正时刻`（语义仍是"立即可复习"，
但有值，既有查询看得见），复用/保留的那些按旧字段原样复制（不造进度）。
幂等：已有状态的行不动 —— 因此下一次重跑会自动收敛历史遗留的缺口。
"""

import hashlib
import logging
import re
import unicodedata
from typing import Any, Dict, List, Optional, Set

from sqlalchemy import delete as sql_delete, or_, select, update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.card_relation import CardRelation
from ..models.knowledge_card import CardCategory, KnowledgeCard
from ..models.quiz_item import QuizItem
from ..models.review_log import ReviewLog
from ..models.review_state import ReviewState
from ..utils.insert_order import oldest_first

logger = logging.getLogger(__name__)

#: 与 api/understanding.py 的 ITEM_TYPE_* 常量同源（不 import 避免循环依赖）
_QUIZ = "quiz"
_CARD = "card"

#: 拓展卡的 `card_category` 取值（判据的来源见模块 docstring 的「拓展卡」一节）
#:
#: ⚠️ 用枚举而不是裸字符串 `"extension"`：这一列是 `Enum(CardCategory)`，
#: 裸字符串比较会在"哪天枚举值被改动"时静默失效（豁免悄悄消失，删卡照旧）。
_EXTENSION = CardCategory.extension

#: 指纹长度：与 `card_intake_service._HASH_LEN` 对齐（sha256 十六进制前 32 位）。
#: 题目侧另有硬约束：`quiz_items.content_hash` 是 `VARCHAR(32)`（见 models/quiz_item.py），
#: 改这里必须同步改列宽，否则 SQLite 会静默截断（PG 直接报错）。
_HASH_LEN = 32
_WS_RE = re.compile(r"\s+")


def _normalize_quiz_text(text: Optional[str]) -> str:
    """题目文本归一化（与 `card_intake_service.normalize_card_text` 同一套）

    为什么必须归一化：模型重跑时经常只改**空白**（多一个换行、行尾空格、
    全角/半角括号），而这些都是**同一个内容**。不归一化 ⇒ 指纹变 ⇒ 旧题被删 ⇒
    复习记录跟着消失，改造等于白做。NFKC 同时把全角字符折成半角。
    """
    if not text:
        return ""
    normalized = unicodedata.normalize("NFKC", str(text))
    return _WS_RE.sub(" ", normalized).strip()


def quiz_content_hash(
    question: Optional[str],
    answer: Optional[str],
    question_type: object,
) -> str:
    """题目的稳定指纹（B1 的"保留还是删除"判据）

    ## 为什么是"题目 + 答案 + 题型"

    这三样共同定义"这是不是同一道题"：

    - 只有题目 ⇒ 同一问法换答案（例如纠正了一个错答案）会被误判为同题，
      用户的复习记录会挂在**错误答案**上；
    - 加上题型 ⇒ 同一句话当选择题与当填空题是两种测法，记忆强度不可互换。

    ## 为什么**不含** `options`

    选项是"呈现方式"而不是"考什么"：重跑时选项顺序、干扰项措辞都会变，
    把它们算进指纹会让**同题必删**（工具化地毁掉复习记录）。而选项本身会在
    复用时被就地更新（见 `_update_from_shadow`），不会留下旧选项。

    Args:
        question: 题干
        answer: 答案
        question_type: 题型（`QuestionType` 成员或裸字符串）

    Returns:
        32 位十六进制指纹
    """
    type_value = getattr(question_type, "value", question_type)
    payload = "\n".join(
        [
            _normalize_quiz_text(question),
            _normalize_quiz_text(answer),
            _normalize_quiz_text(None if type_value is None else str(type_value)),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:_HASH_LEN]


def _is_extension_card(card_category: object) -> bool:
    """这张卡是不是**拓展卡**（`promote_shadow_cards` 里唯一需要豁免的类别）

    ## 为什么接受"枚举成员或裸值"两种形态

    判据来自一个 `Enum(CardCategory)` 列，但三种读法都会出现：

    - ORM 属性 / `select(KnowledgeCard.card_category)` ⇒ `CardCategory` 成员；
    - 原生 SQL 或某些方言下 ⇒ 裸字符串 `'extension'`；
    - 历史行/构造时漏传 ⇒ `None`（列 NOT NULL，理论上不会有）。

    `getattr(value, "value", value)` 把前两种折成同一个字符串比较，`None`
    走到 `== "extension"` 自然是 False（**不豁免**：判不出来时宁可走正常 stale
    判据，也不能凭"没读到分类"就认定它是拓展卡）。

    ## 为什么判 `card_category` 而不是 `parent_card_id`

    见模块 docstring 的「判据」一节：真库今天两者 6/6 等价，但 `parent_card_id`
    是结构（任何普通子卡都有它），`card_category` 才是"这张卡是谁的产物"这个语义。
    """
    return getattr(card_category, "value", card_category) == _EXTENSION.value


async def promote_shadow_cards(
    db: AsyncSession,
    note_id: str,
    confirmed_hashes: Set[str],
) -> Dict[str, int]:
    """影子转正 + 清理不再存在的旧卡（单事务）

    旧卡的三种去向（详细判据表见模块 docstring）：

    | 旧卡 | 动作 | 计入 |
    |---|---|---|
    | `card_category = extension` | **保留，不参与 stale 判定** | `kept` + `extension_exempt` |
    | `content_hash IS NULL` | 保留（宁多勿删） | `kept` |
    | 指纹 ∉ `confirmed_hashes` | 删除（含题目/复习记录/图谱关系） | `old_deleted` |
    | 指纹 ∈ `confirmed_hashes` | 保留 | `kept` |

    Args:
        db: 数据库会话（调用方负责提供，本函数管理事务边界）
        note_id: 笔记 ID
        confirmed_hashes: 新理解确认的内容指纹集合
            （来自 SaveOutcome.hashes_confirmed 的并集）

    Returns:
        `{"promoted": N, "old_deleted": N, "kept": N, "extension_exempt": N}`

        `extension_exempt`（2026-11-26 新增）= "本轮**不参与** stale 判定、
        因此一张都没删"的拓展卡张数。它们是 `kept` 的子集（`kept` 仍是
        "旧卡里活下来的总张数"，**口径没变**）—— 两个数并列才回答得了
        "为什么这篇有 6 张卡内容对不上却没被删"。
    """
    promoted = 0
    old_deleted = 0
    kept = 0
    extension_exempt = 0
    #: 拓展卡的 id（写日志用 —— 只报一个数的话，运维还得自己去库里找是哪 6 张）
    extension_exempt_ids: list[str] = []

    try:
        # ── 1. 清理旧卡（内容已不在新理解里） ──
        #
        # ★ 2026-11-26：多取 `card_category` 与 `parent_card_id` —— 前者是豁免判据，
        # 后者只进日志（说明"其中几张还挂着父卡"）。取列而不是再查一次，
        # 是因为这里**每一张**旧卡都要判一次，逐张回查会把 O(n) 变成 O(n) 次往返。
        old_cards = (
            await db.execute(
                select(
                    KnowledgeCard.id,
                    KnowledgeCard.content_hash,
                    KnowledgeCard.card_category,
                    KnowledgeCard.parent_card_id,
                ).where(
                    KnowledgeCard.note_id == note_id,
                    KnowledgeCard.is_shadow.is_(False),
                )
            )
        ).all()

        old_card_ids_to_delete: list[str] = []
        for card_id, content_hash, card_category, _parent_card_id in old_cards:
            if _is_extension_card(card_category):
                # ★ 拓展卡不参与 stale 判定（2026-11-26）。
                #
                # 它们**不是**理解管道的产物（`knowledge_link_service.py:536-548`
                # 单独产出），所以"本轮 confirmed 里没有它的指纹"证明不了
                # "它该消失" —— 一次重跑理解会删掉 6 张卡 + 6 道题 + 复习历史。
                # 判据、真库取值分布与反向护栏见模块 docstring 的「拓展卡」一节。
                #
                # ⚠️ 刻意**不**把它们的指纹塞进 `confirmed_hashes`：那是伪造证据
                # （"新理解产出了这个内容"是假的）。这里表达的是**另一个**语义:
                # "这张卡根本不参与这次判定"。前者会污染账本，后者不会。
                kept += 1
                extension_exempt += 1
                extension_exempt_ids.append(card_id)
                continue
            if content_hash is None:
                # 历史行（无指纹），无法判定 → 保留
                kept += 1
                continue
            if content_hash not in confirmed_hashes:
                # 新理解不再产出这个内容 → 删除
                old_card_ids_to_delete.append(card_id)
            else:
                # 新理解确认了这个内容 → 保留（复习记录跟着走）
                kept += 1

        if old_card_ids_to_delete:
            # 本笔记里引用这些旧卡的题目（用于级联清理复习记录与复习状态）
            stale_quiz_ids = list(
                (
                    await db.execute(
                        select(QuizItem.id).where(
                            QuizItem.card_id.in_(old_card_ids_to_delete),
                            QuizItem.note_id == note_id,
                        )
                    )
                )
                .scalars()
                .all()
            )

            # ── 级联清理（与旧删除路径同一善后清单） ──
            # 1. 复习记录：属于这些旧题的
            if stale_quiz_ids:
                await db.execute(sql_delete(ReviewLog).where(ReviewLog.quiz_id.in_(stale_quiz_ids)))
            # 2. 复习状态：旧题的 + 被删旧卡本身的（无外键、孤儿会永久计入 due 计数）
            if stale_quiz_ids:
                await db.execute(
                    sql_delete(ReviewState).where(
                        (ReviewState.item_type == _QUIZ) & ReviewState.item_id.in_(stale_quiz_ids)
                    )
                )
            await db.execute(
                sql_delete(ReviewState).where(
                    (ReviewState.item_type == _CARD) & ReviewState.item_id.in_(old_card_ids_to_delete)
                )
            )
            # 3. 图谱关系
            await db.execute(
                sql_delete(CardRelation).where(
                    (CardRelation.card_id_1.in_(old_card_ids_to_delete))
                    | (CardRelation.card_id_2.in_(old_card_ids_to_delete))
                )
            )
            # 4. 跨笔记外键置空（与旧删除路径同一语义，见 api/understanding.py
            #    的"断掉别的笔记引用本篇卡片的链"说明）：
            #    题目/复习记录可以引用别的笔记的卡片，删卡片时撞外键 ⇒ 500。
            #    置空而不是删除：那些行在别的笔记里，删了就是"重跑 A 导致 B 少题"。
            await db.execute(
                sql_update(QuizItem)
                .where(
                    QuizItem.card_id.in_(old_card_ids_to_delete),
                    QuizItem.note_id != note_id,
                )
                .values(card_id=None)
            )
            await db.execute(
                # ⚠️ 不加 note_id 过滤（review_logs.note_id 可空，NULL != x 为 NULL）
                sql_update(ReviewLog).where(ReviewLog.card_id.in_(old_card_ids_to_delete)).values(card_id=None)
            )
            # 4.5 ★ 解除子卡的自引用外键（P0-A，2026-11-25）
            #
            # `knowledge_cards.parent_card_id` 指向**本表**、`ondelete` 缺省 NO ACTION，
            # `PRAGMA foreign_keys=ON` 下 SQLite 逐行立即检查 ⇒ 删一张**还有子卡指着**
            # 的旧卡会抛 `IntegrityError: FOREIGN KEY constraint failed`，把整笔转正
            # （含刚转正的影子卡、刚补建的复习状态）全部回滚。
            #
            # 真库形态（`5ea5d3dd`，2 张父卡 + 6 张拓展卡）：拓展卡由
            # `knowledge_link_service.py:536-548` 产出、**不写 `content_hash`** ⇒ 走上面
            # "指纹为 NULL ⇒ 保留"那一支 ⇒ 父卡 stale 被删时子卡**一定**还活着。
            #
            # `in_(old_card_ids_to_delete)` 同时覆盖"父卡与子卡本轮都要删"的形态：
            # 同一批多行 DELETE 在 SQLite 的逐行外键检查下，删除顺序不受控，
            # 先删父卡就会撞这条外键（同一处坑见 `note_service.py:680-686`）。
            #
            # 与 `note_service.py:684` **逐字一致**——两条路径不能有两种判据。
            await db.execute(
                sql_update(KnowledgeCard)
                .where(KnowledgeCard.parent_card_id.in_(old_card_ids_to_delete))
                .values(parent_card_id=None)
            )

            # 5. 本笔记的旧题目 + 旧卡
            if stale_quiz_ids:
                await db.execute(sql_delete(QuizItem).where(QuizItem.id.in_(stale_quiz_ids)))
            await db.execute(
                sql_delete(KnowledgeCard).where(
                    KnowledgeCard.id.in_(old_card_ids_to_delete),
                    KnowledgeCard.note_id == note_id,
                    KnowledgeCard.is_shadow.is_(False),
                )
            )
            old_deleted = len(old_card_ids_to_delete)

        # ── 2. 转正影子卡 ──
        shadow_result = (
            (
                await db.execute(
                    select(KnowledgeCard).where(
                        KnowledgeCard.note_id == note_id,
                        KnowledgeCard.is_shadow.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )

        for card in shadow_result:
            card.is_shadow = False
            promoted += 1

        # ── 3. 单事务提交 ──
        await db.commit()

        logger.info(
            "影子转正完成: note_id=%s, promoted=%d, old_deleted=%d, kept=%d（其中 %d 张拓展卡**不参与** stale 判定）",
            note_id[:8],
            promoted,
            old_deleted,
            kept,
            extension_exempt,
        )
        if extension_exempt:
            # 单独一条 WARNING 而不是只把这数塞进上面那行 INFO：
            # 这是"本轮**没有**对这几张卡执行删除判据"的唯一痕迹。运维在查
            # "为什么这篇的卡内容对不上却没被删"时，必须一眼看到它；
            # 埋在 INFO 的一串数字里等于没有。
            logger.warning(
                "有 %d 张**拓展卡**不参与 stale 判定（已保留，题目与复习记录一条不动）: "
                "note_id=%s, ids=%s。它们是 `knowledge_link_service` 的产物、"
                "理解管道从不产出 ⇒ '本轮 confirmed 里没有它的指纹'不构成删除证据"
                "（判据见 shadow_promotion 模块 docstring 的「拓展卡」一节）",
                extension_exempt,
                note_id[:8],
                [card_id[:8] for card_id in extension_exempt_ids][:10],
            )
        return {
            "promoted": promoted,
            "old_deleted": old_deleted,
            "kept": kept,
            # 新增键（2026-11-26）：`kept` 的子集 —— 见本函数 docstring 的 Returns
            "extension_exempt": extension_exempt,
        }

    except Exception:
        await db.rollback()
        raise


async def cleanup_shadow_cards(db: AsyncSession, note_id: str) -> Dict[str, Any]:
    """影子清理——重跑失败时调用，**逐张**删影子卡及其依赖（单事务，跳过挡路的卡）

    Args:
        db: 数据库会话
        note_id: 笔记 ID

    Returns:
        `{"deleted": 清掉的影子卡数,
          "skipped": 本轮跳过的影子卡数,
          "skipped_cards": [{"card_id": …, "blocking_quiz_ids": [...], "reason": "…"}]}`

        三个键合起来才回答得了"清了几张、跳了几张、为什么"：
        只返回一个总数的话，"3 张影子卡清了 2 张"与"这篇只有 2 张影子卡"在
        返回值上完全一样，运维只能去翻日志。

    ## 删除范围（2026-11-23 审计 D-02 修正）

    本函数只删**影子**行：`is_shadow=True` 的卡、`is_shadow=True` 的题，
    以及它们自己的复习记录/复习状态/图谱关系。**非影子行一条都不动。**

    改前的写法漏了题的 `is_shadow` 过滤（只按 `card_id ∈ 影子卡` + `note_id` 取），
    于是影子卡名下若挂着**非影子**题，它会连同 `ReviewLog` / `ReviewState`
    被静默删除（返回 1、无异常）。改造前同场景会在删卡时撞外键 ⇒ 整笔回滚
    （响亮失败）。也就是说：先删子行的顺序修正把一次"响亮的回滚"换成了
    "静默的数据删除"。现在过滤补上，响亮的那一半回来了。

    ## 挡路的卡 ⇒ **跳过它、其余照清**（2026-11-23，主人的决定）

    如果某张影子卡名下还有**不会被删**的题（`is_shadow=False`，或别的笔记里的题），
    删这张卡会撞 `quiz_items.card_id` 外键。这里有三种做法，取舍如下：

    | 做法 | 结果 | 否决理由 |
    |---|---|---|
    | 为了"删干净"去删那些非影子题 | 影子卡清干净了 | **数据丢失**：那些题与它们的复习历史是用户资产，为了回收一张影子卡而删掉，代价完全不成比例 |
    | 整笔回滚、响亮失败（上一版） | 一张都不丢，但一张也清不掉 | 一张挡路的卡让**本篇所有**影子卡永久残留 ⇒ 每次都白跑一次清理，重跑失败后的残留无人回收 |
    | **逐张判、挡住的那张跳过、其余照清**（本版） | 挡路的那张留下，其余收敛 | 跳过的代价是"影子卡留着"，不是"数据丢了"；同一张卡下次仍会再来一遍 |

    ⇒ `skipped_cards` 里那几张是**已知残留**，不是异常：它们意味着"这张影子卡下
    挂着非影子题"这一历史状态还没人工处理掉（例如转正时序被打断）。
    `reason` 里写明挂着几道、id 是哪几个，**不需要再猜**。

    ⚠️ 跳过是**判据**（先查后删），不是异常处理：预料之外的失败仍会 `rollback`
    并一路抛出（那说明代码有 bug，不该被"跳过"掩盖）。

    ## `ReviewLog` 的两列都要清（2026-11-23 审计 D-03）

    `review_logs` 有**两个**指向本函数删除对象的外键：`quiz_id`（题目级）与
    `card_id`（卡片级，见 `models/review_log.py:67/78`）。改前只清了 `quiz_id`，
    于是影子卡上一旦有**卡级**复习记录（`quiz_id IS NULL`、`card_id` 指向该卡），
    删卡仍抛 `IntegrityError` ⇒ 整笔影子清理回滚 ⇒ **影子卡永久残留** ——
    正是本函数声称要修好的那个症状。清的判据见下面三段，互不重叠：

    | 行 | 归属 | 动作 |
    |---|---|---|
    | `quiz_id ∈ 影子题` | 随题删除 | **删**（先做，与 `cleanup_shadow_quizzes` 同口径） |
    | `card_id = 该卡` 且 `quiz_id IS NULL` | 纯卡级记录，卡没了就没有锚点 | **删** |
    | `card_id = 该卡` 其余（挂在**存活**的题上） | 那道题的复习历史，不能因为重跑失败而消失 | 只把 `card_id` **置空**（与 `promote_shadow_cards:220-227` 对旧卡同一处置） |

    被**跳过**的卡 `continue` 在上面任何一条之前 —— 它的复习记录与状态一个字都不动
    （否则"卡留着、状态没了"就是另一笔半截数据）。

    ## `parent_card_id`（P0-A，2026-11-25）

    第四条同样的外键：`knowledge_cards.parent_card_id`（自引用，NO ACTION）。
    影子卡下若有**活着的子卡**（`parent_card_id = 这张影子卡`），删卡仍抛
    `IntegrityError` ⇒ 整笔回滚 ⇒ 影子卡永久残留。处置是**解链**
    （`parent_card_id=None`，见步骤 ④.5），不是跳过 —— 解链之后子卡与它的题、
    复习记录一条不少地活着，跳过则是纯损失。理由与两条参考路径见模块 docstring
    的「`parent_card_id`」一节。
    """
    deleted = 0
    skipped_cards: List[Dict[str, Any]] = []
    try:
        # 确定性顺序："哪几张先转正"取决于这个顺序，而同一刻度写入的
        # created_at 可能**逐字节相同**（Windows 时钟粒度 ≈15.6ms）⇒ tiebreak
        # 必须是插入序 rowid，不是随机 UUID 的 id（见 `utils.insert_order`）
        shadow_ids = list(
            (
                await db.execute(
                    select(KnowledgeCard.id)
                    .where(
                        KnowledgeCard.note_id == note_id,
                        KnowledgeCard.is_shadow.is_(True),
                    )
                    .order_by(*oldest_first(KnowledgeCard.created_at))
                )
            )
            .scalars()
            .all()
        )

        for card_id in shadow_ids:
            # ── ① 先判"这张卡能不能删"：名下有没有**不会被删**的题 ──
            #
            # 三种都算挡路：
            #   - 非影子题（用户的真题）；
            #   - **别的笔记**里的题（删本篇卡片会撞那个笔记的 `quiz_items.card_id` 外键）；
            #   - `note_id IS NULL` 的题。
            #
            # ⚠️ 最后一条必须显式写出来：`note_id` 可空（见 `models/quiz_item.py:102-104`），
            # 而 SQL 里 `NULL != 'x'` 是 NULL（不是 TRUE）—— 只写 `note_id != note_id`
            # 会让这类题**既不进 blocking 集合、也删不掉**（删除侧要求
            # `note_id == note_id`），于是删卡撞外键 ⇒ 整笔回滚 ⇒ 又回到
            # "一张卡挡住全部"。本文件 `:243` 对 `review_logs.note_id` 早就踩过同一个坑。
            blocking_quiz_ids = list(
                (
                    await db.execute(
                        select(QuizItem.id)
                        .where(
                            QuizItem.card_id == card_id,
                            or_(
                                QuizItem.is_shadow.is_(False),
                                QuizItem.note_id.is_(None),
                                QuizItem.note_id != note_id,
                            ),
                        )
                        .order_by(QuizItem.id.asc())
                    )
                )
                .scalars()
                .all()
            )
            if blocking_quiz_ids:
                reason = (
                    f"这张卡本轮跳过：名下挂着 {len(blocking_quiz_ids)} 道非影子题"
                    f"（非影子题一律不删 ⇒ 删这张卡会撞 quiz_items.card_id 外键）"
                )
                logger.warning(
                    "影子清理跳过一张影子卡: note_id=%s, card_id=%s, 挡路的题=%d 道 %s。"
                    "跳过 ≠ 数据丢失：这张卡与那些题都原样留着，先把卡下的非影子题处理掉再清",
                    note_id[:8],
                    card_id[:8],
                    len(blocking_quiz_ids),
                    blocking_quiz_ids[:10],
                )
                skipped_cards.append(
                    {
                        "card_id": card_id,
                        "blocking_quiz_ids": blocking_quiz_ids,
                        "reason": reason,
                    }
                )
                continue

            # ── ② 这张卡可以删：先清它名下的**影子**题及其子行 ──
            shadow_quiz_ids = list(
                (
                    await db.execute(
                        select(QuizItem.id).where(
                            QuizItem.card_id == card_id,
                            QuizItem.note_id == note_id,
                            QuizItem.is_shadow.is_(True),
                        )
                    )
                )
                .scalars()
                .all()
            )
            if shadow_quiz_ids:
                await db.execute(sql_delete(ReviewLog).where(ReviewLog.quiz_id.in_(shadow_quiz_ids)))
                await db.execute(
                    sql_delete(ReviewState).where(
                        (ReviewState.item_type == _QUIZ) & ReviewState.item_id.in_(shadow_quiz_ids)
                    )
                )
                await db.execute(
                    sql_delete(QuizItem).where(
                        QuizItem.id.in_(shadow_quiz_ids),
                        QuizItem.note_id == note_id,
                        QuizItem.is_shadow.is_(True),
                    )
                )

            # ── ③ 卡片自己的复习状态与图谱关系 ──
            await db.execute(
                sql_delete(ReviewState).where((ReviewState.item_type == _CARD) & (ReviewState.item_id == card_id))
            )
            await db.execute(
                sql_delete(CardRelation).where(
                    (CardRelation.card_id_1 == card_id) | (CardRelation.card_id_2 == card_id)
                )
            )

            # ── ④ `review_logs` 的两列（顺序即判据，见 docstring 的表） ──
            await db.execute(
                sql_delete(ReviewLog).where(
                    ReviewLog.card_id == card_id,
                    ReviewLog.quiz_id.is_(None),
                )
            )
            await db.execute(sql_update(ReviewLog).where(ReviewLog.card_id == card_id).values(card_id=None))

            # ── ④.5 ★ 解除子卡的 `parent_card_id` 引用（P0-A，2026-11-25） ──
            #
            # 与上一步（`review_logs.card_id`）**同类**：都是"要删的卡还被一行活数据
            # 指着"。`knowledge_cards.parent_card_id` 指向本表、`ondelete` 缺省
            # NO ACTION，`PRAGMA foreign_keys=ON` 下删卡即撞
            # `IntegrityError: FOREIGN KEY constraint failed` ⇒ 本函数的单事务整笔回滚
            # ⇒ **影子卡永久残留** —— 正是本函数声称要修好的那个症状
            # （与 D-03 的症状一模一样，只是换了那条外键）。
            #
            # 为什么这里**解链**而不是像"名下挂着非影子题"那样**跳过**：
            # 那个 `skip` 是拿"删真题"换"清干净"，再怎么权衡都是数据丢失；
            # 这里解链之后子卡、子卡的题、子卡的复习记录**一条不少**地活着
            # （`parent_card_id=None` 的语义 = "原父卡已被删除/重建"，与
            # `review_logs.card_id=None` 同源）。跳过则是纯损失：这张影子卡会永久留下。
            #
            # 子卡本身也是影子卡时照样解链 —— 它随后自己那一轮循环里被删掉，
            # 先解链只是提前满足外键（同一批多行 DELETE 的顺序不受控）。
            await db.execute(
                sql_update(KnowledgeCard).where(KnowledgeCard.parent_card_id == card_id).values(parent_card_id=None)
            )

            # ── ⑤ 删卡本身 ──
            await db.execute(
                sql_delete(KnowledgeCard).where(
                    KnowledgeCard.id == card_id,
                    KnowledgeCard.is_shadow.is_(True),
                )
            )
            deleted += 1
        await db.commit()

        logger.info(
            "影子清理完成（重跑失败）: note_id=%s, deleted=%d, skipped=%d",
            note_id[:8],
            deleted,
            len(skipped_cards),
        )
        if skipped_cards:
            # 一次汇总，别让运维去数上面的逐条 warning
            logger.warning(
                "影子清理有 %d 张卡本轮跳过（其余 %d 张已清）: note_id=%s, %s",
                len(skipped_cards),
                deleted,
                note_id[:8],
                [(row["card_id"][:8], len(row["blocking_quiz_ids"])) for row in skipped_cards],
            )
        return {"deleted": deleted, "skipped": len(skipped_cards), "skipped_cards": skipped_cards}

    except Exception:
        await db.rollback()
        raise


# ===========================================================================
# 题目侧（B1）
# ===========================================================================


def _update_from_shadow(old: QuizItem, shadow: QuizItem, content_hash: str) -> None:
    """把影子题的内容字段覆盖到被复用的旧题上（**不碰调度字段**）

    调度字段（`interval` / `repetition` / `easiness_factor` /
    `next_review_at` / `last_reviewed_at` / `review_count`）**刻意留空**：
    它们是"这道题用户练到什么程度"，与内容是否重出不相关。这也正是
    "用户不会丢复习记录"的全部含义 —— 复习进度跟着**内容**走，不跟着行 id 走。
    """
    old.difficulty = shadow.difficulty
    old.options = shadow.options
    old.explanation = shadow.explanation
    old.metadata_ = shadow.metadata_
    old.prompt_version = shadow.prompt_version
    # 内容同 ⇒ 题型同（指纹里含题型）；显式写一次，避免旧值停留在非法枚举上
    old.question_type = shadow.question_type
    # 卡片可能已被重建（同内容卡复用后 id 不变；跨笔记引用则跟着新卡走）
    old.card_id = shadow.card_id
    old.note_id = shadow.note_id
    old.content_hash = content_hash
    old.is_shadow = False


async def promote_shadow_quizzes(db: AsyncSession, note_id: str) -> Dict[str, int]:
    """影子题转正 + 按内容指纹清理 stale 旧题（**单事务**）

    ## 事务边界（这是 B1 的核心）

    一次 `commit`：转正、复用、删 stale 题、删 stale 题的 `ReviewLog` 与
    `ReviewState(quiz)` **全在一个事务里**。不存在"旧题删了、复习记录还在"
    或"删了一半崩溃"的中间态。

    ## 三种去向

    | 影子题指纹 | 旧题里有同指纹？ | 动作 |
    |---|---|---|
    | 任意 | 有 | **复用**：内容字段写到旧行，删除影子行 ⇒ 题 id / 复习记录 / 调度进度全保留 |
    | 任意 | 没有 | **转正**：影子行 `is_shadow=False`，成为新题 |
    | — | 旧题指纹不在"影子指纹集合"里 | **stale**：删除题 + 其 `ReviewLog` + 其 `ReviewState(quiz)` |

    旧库里若存在**同内容重复**行（历史从未去重），只让"最早的一行"参与复用，
    其余同指纹行**原样保留**（`重复行` 的复习记录不该因为我们的一次重跑消失 ——
    宁多勿删，与卡片侧 `content_hash IS NULL` 同一取舍）。保留了几道会打一条
    INFO（`同内容重复旧题`），并附 `:616-622` 的实现位置。

    ⚠️ 保留行的**副作用**必须知道：它仍在"转正后正式题集合"里，所以任何
    "被删旧题的指纹还在集合里 ⇒ 复用判据失效"的判据都会在这类笔记上假阳
    （2026-11-24 真跑 `db9d15b8`，整批中止）。驱动器侧已经按"只有本轮新增/复用的
    行才算证据"改了口径（`scripts/rerun_quiz_questions.py::diff_snapshots`），
    并把这类删除单列为**非阻断**的 `duplicates_in_store`。改这里的行为前请先读那段。

    最后（同事务）给"本篇活着但缺状态的题"补建 `ReviewState`：新转正的写
    `next_review_at = 转正时刻`，复用/保留的按旧字段复制。没有它，一次"内容全变"
    的重跑会让整个批次的题在 `review_states` 里**不存在**（模块 docstring 的
    §「转正后补建复习状态」记的就是这个真跑缺陷）。返回值形状**不变**（有调用方
    按整字典比较），新建条数写日志 `states_created=N`。

    Args:
        db: 数据库会话（调用方提供，本函数管理事务边界）
        note_id: 笔记 ID

    Returns:
        {"promoted": 新题数, "reused": 复用旧题数, "old_deleted": 删掉的 stale 题数,
         "kept": 原地保留的旧题数, "deduped": 影子内部重复被吞并数}

        ⚠️ 形状**刻意不变**：有调用方（用例）按整个字典比较，加键会让它们红。
        "补建了几条复习状态"写在日志里（`states_created=N`）；需要程序化读取时
        用 `review_state_service.list_due_states` / 直接查 `review_states`。
    """
    promoted = 0
    reused = 0
    deduped = 0
    old_deleted = 0
    kept = 0

    try:
        # ── 1. 旧题（非影子）+ 指纹（历史行现算） ──
        old_quizzes: List[QuizItem] = list(
            (
                await db.execute(
                    select(QuizItem)
                    .where(
                        QuizItem.note_id == note_id,
                        QuizItem.is_shadow.is_(False),
                    )
                    # created_at 是 server_default（同一次 flush 可能逐字节相同），
                    # tiebreak 用插入序 rowid：这样"最早的一行"就是**真的**先插入
                    # 的那一行，而不是按随机 UUID 排出来的那一行
                    .order_by(*oldest_first(QuizItem.created_at))
                )
            )
            .scalars()
            .all()
        )

        old_by_hash: Dict[str, QuizItem] = {}
        duplicate_old_ids: List[str] = []
        for old in old_quizzes:
            old_hash = old.content_hash or quiz_content_hash(old.question, old.answer, old.question_type)
            if old_hash in old_by_hash:
                # 同内容重复行：不删、不覆盖、也不算 stale（宁多勿删）
                #
                # ⚠️ 它们会**留在库里**，于是"转正后的正式题集合"里一定含有它们的指纹。
                # 任何"被删旧题的指纹还在集合里 ⇒ 复用判据失效"的判据都必须先扣掉
                # 这一份，否则会在"库里本来就有重复题"的笔记上**假阳**
                # （2026-11-24 真跑 `db9d15b8` 正是这样中止了整批）。
                # 驱动器侧的口径见 `scripts/rerun_quiz_questions.py::diff_snapshots`
                # 的「判据的证据口径」。
                duplicate_old_ids.append(old.id)
                continue
            old_by_hash[old_hash] = old

        # ── 2. 影子题 ──
        shadow_quizzes: List[QuizItem] = list(
            (
                await db.execute(
                    select(QuizItem)
                    .where(
                        QuizItem.note_id == note_id,
                        QuizItem.is_shadow.is_(True),
                    )
                    .order_by(*oldest_first(QuizItem.created_at))
                )
            )
            .scalars()
            .all()
        )

        # 没有影子题 ⇒ 什么都不做（**不是**"全部旧题都是 stale"）。
        # 这一条是防御性的：`confirmed_hashes` 为空时若继续往下走，
        # `stale_quiz_ids` 会等于全部旧题 —— 一次误调用就会把整个题库连同复习
        # 历史删干净。正常调用方（`understand_tasks`）在这里总会有影子题。
        if not shadow_quizzes:
            logger.warning("题目转正被调用但本篇没有影子题，跳过（不删除任何旧题）: note_id=%s", note_id[:8])
            return {"promoted": 0, "reused": 0, "old_deleted": 0, "kept": len(old_by_hash), "deduped": 0}

        confirmed_hashes: Set[str] = {quiz_content_hash(q.question, q.answer, q.question_type) for q in shadow_quizzes}

        # ── 3. stale 旧题：内容不再产出 ⇒ 删除（含复习记录与复习状态） ──
        stale_quiz_ids = [q.id for h, q in old_by_hash.items() if h not in confirmed_hashes]
        stale_id_set = set(stale_quiz_ids)
        if stale_id_set:
            # 以下两条与 `promote_shadow_cards` 的「级联清理」第 1、2 步
            # （本文件上方）同一善后清单：复习记录属于这些旧题；复习状态没有
            # 外键，不删就是**永久孤儿**（`note_service.purge_note` 早就这么做，
            # 只有"重跑"这条路漏了）
            await db.execute(sql_delete(ReviewLog).where(ReviewLog.quiz_id.in_(stale_quiz_ids)))
            await db.execute(
                sql_delete(ReviewState).where(
                    (ReviewState.item_type == _QUIZ) & ReviewState.item_id.in_(stale_quiz_ids)
                )
            )
            # 走 ORM 删除而不是 bulk delete：这些行上面已按 ORM 身份加载，
            # bulk delete 会让 session 报"matched N rows"并留下过期身份
            for old in old_quizzes:
                if old.id in stale_id_set:
                    await db.delete(old)
            await db.flush()
            old_deleted = len(stale_id_set)

        # ── 4. 影子题：同内容复用旧题 / 否则转正 ──
        # 旧题里"指纹仍被产出"的行数（含同指纹重复行 —— 它们都还在库里）
        kept = len(old_quizzes) - old_deleted

        shadow_ids_to_drop: List[str] = []
        promoted_shadow_ids: Set[str] = set()
        for shadow in shadow_quizzes:
            content_hash = quiz_content_hash(shadow.question, shadow.answer, shadow.question_type)
            target = old_by_hash.get(content_hash)
            if target is not None:
                if target.id == shadow.id:  # pragma: no cover - 影子行不可能同时在旧集合里
                    continue
                shadow_ids_to_drop.append(shadow.id)
                if target.id in promoted_shadow_ids:
                    # 影子之间重复（同批模型产出了两道一样的题）：吞并且计 dedup
                    deduped += 1
                else:
                    reused += 1
                _update_from_shadow(target, shadow, content_hash)
                continue

            shadow.is_shadow = False
            shadow.content_hash = content_hash
            old_by_hash[content_hash] = shadow
            promoted_shadow_ids.add(shadow.id)
            promoted += 1

        if shadow_ids_to_drop:
            # 先删影子行再提交：它的内容已经写到被复用的旧行上了
            drop_set = set(shadow_ids_to_drop)
            # ★ 影子题的复习记录/状态必须**同事务先删**（2026-11 AI 审计 A-06）
            #
            # 影子题按设计不进复习队列，所以"影子题上有 ReviewLog"理论上不该存在。
            # 但 (1) 修复前 `api/quick_review.py` 的列表会返回影子题、提交路径只按
            # id 取题 ⇒ 用户能对它作答并写出 ReviewLog；(2) 任何未来的读点再漏一次
            # 过滤都会重新打开这条路。而 `review_logs.quiz_id` 是 **NO ACTION** 外键
            # （`models/review_log.py`），`PRAGMA foreign_keys=ON`（`database.py:131`）
            # 下删影子行会抛 `IntegrityError` ⇒ **整笔转正回滚**：这一批刚转正的题、
            # 刚复用的旧题、刚删掉的 stale 题全部退回，用户看到的是"重跑失败"。
            #
            # 善后清单与 stale 题（`:462-467`）、`cleanup_shadow_quizzes`（`:567-570`）
            # 保持完全一致：先子后父。
            await db.execute(sql_delete(ReviewLog).where(ReviewLog.quiz_id.in_(drop_set)))
            await db.execute(
                sql_delete(ReviewState).where((ReviewState.item_type == _QUIZ) & ReviewState.item_id.in_(drop_set))
            )
            for shadow in shadow_quizzes:
                if shadow.id in drop_set:
                    await db.delete(shadow)
            await db.flush()

        # ── 4.5 转正后**同事务**补建复习状态（2026-11-23 M3 单篇真跑实测） ──
        #
        # ## 缺陷形态（真跑，`9948c4e1`：45 卡 → 45 题）
        #
        # 旧题的 45 行 `ReviewState(item_type='quiz')` 随旧题同事务删除（B1 设计，
        # 正确），但**新转正的 45 道题一条状态都没有**：`quiz_items.next_review_at`
        # 全是 NULL、`review_states(quiz)` 0 行。用户侧的答题队列暂时不受影响
        # （`/api/review/due` 查的是 `quiz_items.next_review_at`，NULL = 立即可复习），
        # 但状态表是调度进度的**权威表** —— 它一旦与题库脱钩，任何以
        # `review_states` 为口径的读路径（`list_due_states`、统计、校准、
        # 未来的队列实现）都会看不到这些题，直到用户碰巧答了其中一道
        # （`review_service.submit_answer` 的 `get_state(create_from_legacy=True)`
        # 才会补建）。指望"用户先答题把状态建出来"不是修复。
        #
        # ## 为什么要连**复用/保留**的旧题一起看
        #
        # 只补"新转正"的那些是不够的：一条旧题若在上一次运行里就是"新转正"产出的
        # （即本条修复之前留下的行），它同样缺状态。`ensure_quiz_states` 幂等
        # （已存在的跳过），所以顺手把它们一起收敛 —— 下一次重跑就是自愈的。
        live_quizzes: List[QuizItem] = [q for q in old_quizzes if q.id not in stale_id_set]
        live_quizzes.extend(q for q in shadow_quizzes if q.id in promoted_shadow_ids)
        # 懒 import：`review_state_service` 会拉起 `scheduler_service`（FSRS），
        # 而本模块的调用方（`tasks/understand_tasks.py`）已经在函数内 import 本模块，
        # 这里再做模块级 import 会把"读调度表"与"写影子"两件事绑在同一个导入环上。
        from . import review_state_service

        states_created = await review_state_service.ensure_quiz_states(db, live_quizzes)

        # ── 5. 单事务提交 ──
        await db.commit()

        logger.info(
            "题目影子转正完成: note_id=%s, promoted=%d, reused=%d, old_deleted=%d, kept=%d, deduped=%d, "
            "states_created=%d",
            note_id[:8],
            promoted,
            reused,
            old_deleted,
            kept,
            deduped,
            len(states_created),
        )
        if duplicate_old_ids:
            # 一次汇总，别让运维（和下一个人）去猜"为什么库里还有同内容的两道题"。
            # 这不是缺陷：**存量数据本来就有重复**，"宁多勿删"是按设计保留它们。
            # 但它会让"被删旧题的指纹仍在集合里"这类判据假阳，所以必须能被一眼看见。
            logger.info(
                "本篇有 %d 道**同内容重复旧题**按'宁多勿删'保留（未复用/未删除）: note_id=%s, ids=%s",
                len(duplicate_old_ids),
                note_id[:8],
                [qid[:8] for qid in duplicate_old_ids],
            )
        return {
            "promoted": promoted,
            "reused": reused,
            "old_deleted": old_deleted,
            "kept": kept,
            "deduped": deduped,
        }

    except Exception:
        await db.rollback()
        raise


async def cleanup_shadow_quizzes(db: AsyncSession, note_id: str) -> int:
    """影子题清理——出题失败/不完整时调用，只删影子、旧题原样保留（单事务）

    ⚠️ 与卡片侧 `cleanup_shadow_cards` 的一处差异：那边会顺带删"影子卡名下的
    题目"，这边**只**删 `is_shadow=True` 的题目本身 —— 旧题及其复习记录一条
    都不碰。这正是"生成失败时用户不会丢复习记录"的实现点。

    Args:
        db: 数据库会话
        note_id: 笔记 ID

    Returns:
        删除的影子题数量
    """
    try:
        shadow_ids = list(
            (
                await db.execute(
                    select(QuizItem.id).where(
                        QuizItem.note_id == note_id,
                        QuizItem.is_shadow.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )

        if shadow_ids:
            # 影子题的复习记录/状态（理论上不会有——影子题不进复习队列，
            # 但防御性清理：`review_logs.quiz_id` 有外键，子行必须先删）
            await db.execute(sql_delete(ReviewLog).where(ReviewLog.quiz_id.in_(shadow_ids)))
            await db.execute(
                sql_delete(ReviewState).where((ReviewState.item_type == _QUIZ) & ReviewState.item_id.in_(shadow_ids))
            )
            await db.execute(
                sql_delete(QuizItem).where(
                    QuizItem.id.in_(shadow_ids),
                    QuizItem.is_shadow.is_(True),
                )
            )
        await db.commit()

        logger.info("题目影子清理完成（出题失败）: note_id=%s, deleted=%d", note_id[:8], len(shadow_ids))
        return len(shadow_ids)

    except Exception:
        await db.rollback()
        raise
