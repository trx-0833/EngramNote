"""
卡片入库门（overhaul-plan 阶段 4.8 / 4.9）

## 这一层解决两个问题

### 4.8 重跑理解的幂等：不产生重复卡片（症状 A-10）

改造前的 `save_knowledge_cards` **只看输入、不看库里**：

    for point in knowledge_points:
        db.add(KnowledgeCard(...))       # 无条件插入
    await db.commit()

于是"重新理解这篇笔记"这个按钮按一次，这篇笔记的卡片就**翻一倍**。
而卡片是复习与图谱的锚点 —— 重复卡片会让复习队列里出现两道一模一样的题，
让知识图谱长出一堆孪生节点，而用户很难理解为什么。

**本项目的做法：内容寻址复用，只补差集，永不删除。**

- 新卡先算 `content_hash`；
- 该笔记下已有同哈希的卡 → **复用**（不插入），返回已存在的行；
- 没有 → 插入；
- 库里存在但这次没抽出来的卡 → **保留**（"只补差集"）。

⚠️ 最后一条是刻意的：**不做删除**。旧卡片上挂着 `review_states`
（唯一约束是 `(user_id, item_type, item_id)`），删掉卡片就等于
把用户的复习进度变成孤儿行 —— 而"重跑一次理解，复习进度全没了"
正是 overhaul-plan 症状 D-3 的形态。宁可留下几张用户已经不再需要的卡，
也不能让学习记录凭空消失。

### 4.9 质量门：脏卡片不入库

`content=""`、`title` 缺失、没有 `source_text` 的卡片一旦入库，
就会进入复习队列与知识图谱 —— 用户会看到一张写着"未命名知识点"、
正文空白的卡片，而它**没有任何办法被自动清理掉**（我们刚刚才承诺不删卡片）。
所以必须在入口挡住。判据见 `reject_reason`。

### 4.10 门拒**不等于**"这张卡该消失"（C-05，2026-11-23）

"重新理解"走影子转正，转正侧删旧卡的唯一判据是"旧卡指纹不在本轮
`hashes_confirmed` 里"。于是 `reject_reason` 拒收一条**新内容**时，同名**旧卡**
会被判 stale，连同 `QuizItem` / `ReviewLog` / `ReviewState` 一起级联删除 ——
而新内容根本没入库，等于"一次重跑把这张卡和它的复习历史一起弄丢"。

所以这里补一条兜底（判据与取舍见 `_keep_old_cards_for_gate_rejected`）：
**门拒 + 本篇有同名旧卡** ⇒ 把旧卡的指纹计入 `hashes_confirmed` ⇒ 旧卡保留。
这条只在门拒时生效；新卡过得了门就照旧按指纹删旧卡（内容真的变了）。

### 4.11 截断是同一个洞的**第二个入口**（2026-11-23，审计 C-repair-logic §3-7）

`max_new_cards_per_run`（默认 500）截断时，那条新卡**同样不会落库**。原先
`hashes_confirmed.add(digest)` 写在截断判定**之前**，于是这个集合里会出现
"库里并不存在的内容" —— 而它正是 `promote_shadow_cards` 的删除判据。

两半都要改，缺一不成立：

1. **口径**：确认只在真的落库之后才算（复用/新建两条路径各确认一次）；
2. **兜底**：没落库 ⇒ 与门拒同形 ⇒ 本篇若有**同名旧卡**必须保住
   （`_keep_old_cards_for_truncated`），否则"改了内容 + 被截断"就是
   **新卡没落库、旧卡被判 stale 删掉**的双重损失。

⚠️ 两半必须同批落地，但**第 2 半才是真正止血的那一半**：
只做第 1 半只是把账本改对（截断的条目不再进 `hashes_confirmed`），
而"改了内容 + 被截断"这条双重损失**一点没动** —— 被截断的是**新**内容的 digest，
它本来就不等于旧卡的指纹，删不删旧卡取决于第 2 半。

真库影响面（只读实测，2026-11-23 09:56）：`knowledge_cards` 最多的一篇 **356 张**
（< 500），2026-11-22 那次真跑单篇最多新增 **94 张** ⇒ 当前**不可达**，属预防性修复。

### 4.12 JSON 截断是**第三个入口**（P0-B，2026-11-25）

上面两条的触发点都是"条目被门拒"或"超单次上限"，共同点是**调用方知道哪些条目没落库**。
JSON 截断不同：`parse_json_tolerant` 抢救出的只是**前缀**，前缀之外的章节在数据里
**根本不存在** —— 调用方连"缺了哪几张卡"都不知道，只知道"缺了哪几章"。

所以这一条的兜底按**章节**判，而不是按条目：`protect_old_cards_of_missing_chapters`
把"没有完整结果的章节"里的旧卡指纹直接计入 `hashes_confirmed`。
入口在 `understanding_service.process_note_understanding` 的截断守卫（`status ==
"partial"` 时调用），不在本模块的入库循环里 —— 那里没有"章节完整性"这个信息。

⚠️ 粒度刻意**不是**"整轮不判 stale"：见
`understanding_service._chapters_to_protect_after_truncation` 的 docstring
（整体跳过会让 30 章笔记里一批截断冻住全部过期卡的清理）。

### 4.13 整批解析失败是**第四个**入口（决定二，2026-11-26）

上面三条的触发点都还能说清"缺了哪些条目/章节"。第四条连这个都没有：
`parse_json_tolerant` 判 `status == "failed"`（连截断抢救都救不出前缀）或
`"empty"`（网关回空串）时，那一批**一个字都没有**，而
`_parse_understanding_response` 只能返回 `{"summary": "", "points": []}` ——
与"模型认为这些章节没知识点"逐字不可区分 ⇒ 整批旧卡照旧判 stale 删。

兜底仍是**同一个** `protect_old_cards_of_missing_chapters`（按章节），
只是 `missing_chapter_titles` 变成**整批**章节的标题；入口在
`understanding_service.process_note_understanding` 的 `parse_failed` 分支
（判决经 `_parse_understanding_response` 的**出参**带出，返回值形状不变 ——
`tests/test_fixes.py:535` 逐字断言了那个形状）。

⚠️ 仍然是"改判据的输入"，不是"改判据"：能解析的响应照旧按指纹删旧卡
（`tests/test_quiz_shadow.py::TestParseFailedKeepsWholeBatch` 的反向护栏）。

## 真库实测（2026-09-11）：这两条目前都是**预防性**的

| 事实 | 实测值 |
|---|---|
| 卡片总数 | 1183（分布在 17 篇笔记上） |
| **跨多天创建过卡片的笔记** | **0 篇** —— 重跑理解从未发生过 |
| 完全重复的 `(title, content)` | **0 行** |
| 会被质量门拦下的存量卡片 | 内容 < 10 字 4 张（0.3%）、无 `source_text` 2 张 |

也就是说：**这次没有清理掉任何存量数据**。价值在于
"谁都可以按那个按钮" —— 按下去之后卡片不会翻倍、脏卡片不会入库。
把这条说成"清理了 N 条重复数据"是不诚实的，所以写在这里。
"""

import hashlib
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.knowledge_card import CardType, KnowledgeCard
from .llm.structured import CardPoint, card_rule_factory, validate_items

logger = logging.getLogger(__name__)

#: 指纹长度（sha256 前 32 个十六进制字符 = 128 位）
#:
#: 不用完整 64 位十六进制：碰撞概率在这个量级上早已可以忽略，
#: 而短一半的列宽更省索引空间。真要碰撞，代价也只是"两张几乎相同的卡被当成一张"，
#: 而这本来就是这里想要的效果。
_HASH_LEN = 32

_WS_RE = re.compile(r"\s+")


def normalize_card_text(text: Optional[str]) -> str:
    """卡片的规范化文本（指纹的输入）

    三步，都是为了让"同一次抽取的同一张卡"稳定得到同一个指纹：

    1. **NFKC 归一**：全角/半角、兼容字符统一（LLM 两次输出可能混用）；
    2. **空白压缩**：换行/多空格折叠成一个空格（排版差异不该算不同卡）；
    3. **首尾去空白**。

    ⚠️ 刻意**不做**模糊匹配（不改标点、不做同义替换）：
    那属于 `detect_card_duplicates` 的职责（向量/文本相似度）。
    这里的语义是"**这是同一张卡**"，不是"这两张卡很像" ——
    把两者混为一谈会让重跑时**误删**掉内容相近但不同的卡。
    """
    if not text:
        return ""
    normalized = unicodedata.normalize("NFKC", str(text))
    return _WS_RE.sub(" ", normalized).strip()


def card_content_hash(title: Optional[str], content: Optional[str]) -> str:
    """卡片的稳定指纹（阶段 4.8 的去重键）

    输入是 `标题 + 分隔符 + 正文`：只用正文会让"同一段正文配不同标题"的两张卡
    互相顶掉；只用标题则会撞上大量同名不同义的卡。
    """
    payload = f"{normalize_card_text(title)}\n{normalize_card_text(content)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:_HASH_LEN]


# ---------------------------------------------------------------------------
# 质量门（4.9）
# ---------------------------------------------------------------------------


@dataclass
class GateConfig:
    """质量门阈值（来自 `config`，这里显式列出便于测试与阅读）

    ## ⚠️ `min_content_chars` 为什么是 10 而不是 40/60（唯一被回收的实验结论）

    2026-10-22 那次 LLM 语义打分（`docs/card-quality-llm-report-2026-10-22.md`，
    服务已归档到 `app/services/_archive/`）与规则版做了交叉验证，结论是
    **43.9% 一致率**：规则版标记为"形态可疑"的 1135 张卡里，**只有 498 张**
    LLM 也判低分 —— 另外 637 张 LLM 认为**有复习价值**。

    也就是说 **「短」不等于「差」**：真库卡片 content 长度 p50 = 39 字、
    mean = 49.6 字，而"短"正是规则版最主要的命中理由。所以：

    - **不能**把门槛提到 40 / 60 字。实测按真库重算，40 字会拒掉 50.6% 的卡
      （1898 张），并因"重新理解"走影子转正级联，等效删掉 1855 道题（51%）
      + 751 行复习状态（`_agenttmp/ai-audit/04b-rebuttal.md` §C）——
      而复习历史是这个产品**最不可再生**的数据。
    - 该改的是**抽取约束**（提示词要求信息量/自足性/给判据，见 B4 落地版），
      不是把门抬高一刀切。**门只决定"扔不扔"，不决定"生不生得出好的"。**

    ⇒ 这段注释是那次 2.63M tokens 实验唯一被产品采纳的产出。门槛本身
    **一个字没改**（B4 刚确认过不动入库门）。
    """

    #: 正文最少字符数（规范化后）
    #:
    #: ⚠️ 别调高：见类文档字符串（43.9% 一致率 = 「短 ≠ 差」）。
    min_content_chars: int = 10
    #: 正文最少字符数（标题）
    min_title_chars: int = 2
    #: 是否要求有原文出处
    require_source_text: bool = True
    #: 单次抽取最多入库多少张**新**卡（0 = 不限）。防一次跑飞的抽取灌进来几千张。
    max_new_cards_per_run: int = 500

    @classmethod
    def from_settings(cls, settings=None) -> "GateConfig":
        if settings is None:
            from ..config import get_settings

            settings = get_settings()
        return cls(
            min_content_chars=int(getattr(settings, "card_min_content_chars", 10)),
            min_title_chars=int(getattr(settings, "card_min_title_chars", 2)),
            require_source_text=bool(getattr(settings, "card_require_source_text", True)),
            max_new_cards_per_run=int(getattr(settings, "card_max_new_per_run", 500)),
        )


def reject_reason(point: Dict[str, Any], config: GateConfig) -> Optional[str]:
    """这张卡该不该被拒；`None` 表示通过

    返回值是**给日志与统计用的一句话原因**，不是一个布尔 —— 因为
    "被拒了多少张"没有用，"因为什么被拒"才有用（才能判断是提示词退化
    还是模型偶发抽风）。

    刻意**不**在这里兜底造数据：`title` 缺失就拒，而不是填一个
    "未命名知识点"。占位标题会让一张本该被丢弃的脏卡片看起来像正常卡片，
    而它一旦入库就再也清理不掉了（本模块承诺不删卡片，见模块说明）。

    ## ⚠️ B4 的两条新规则（C1 `title ⊆ content` / C4 `source_text` 不是原文子串）
    ## **刻意不进这个函数**

    它们由 `validate_items(rules=[card_rule_factory(chapter_text)])` 判，
    结果是 `action="flagged"`（**报告 + 可重问**），不是"拒收"。
    理由是本轮审计的实测结论（`_agenttmp/ai-audit/04b-rebuttal.md` §C）：

    - 本门只拦**新建**，但"重新理解"默认走影子模式，转正时会把"新理解不再产出的
      旧卡"连同其 `QuizItem` / `ReviewLog` / `ReviewState` **级联删除**；
    - 40 字门槛的实测影响是拒掉 1898/3749（50.6%）⇒ 等效删 **1855 道题 + 751 行
      复习状态**。C1/C4 一旦做成门槛，受力面与它同阶（"复述标题"的卡在真库里是
      常见形态，battery 章实测就有 1/6）。

    **门决定"扔不扔"，不决定"生不生得出好的"** —— 所以改约束（提示词）+ 改代码
    的可判检查（flag + 重问），不动门。`card_min_content_chars` 保持 10。

    ## 被拒之后**不再**等于"这张卡该消失"（C-05，2026-11-23）

    本函数拒的是一条**新内容**。若本篇存在**同名旧卡**，`save_cards_idempotent`
    会把那张旧卡的指纹计入 `hashes_confirmed`（见 `_keep_old_cards_for_gate_rejected`），
    于是影子转正不会把旧卡判 stale ⇒ 旧卡的题目与复习记录都不会被连带删除。
    换句话说：**拒收的级联代价已经被门后面的兜底切断了**，但这不是把门抬高的理由。
    """
    title = normalize_card_text(point.get("title"))
    content = normalize_card_text(point.get("content"))
    source = normalize_card_text(point.get("source_text"))

    if len(content) < config.min_content_chars:
        return f"正文过短（{len(content)} < {config.min_content_chars} 字）"
    if len(title) < config.min_title_chars:
        return f"标题缺失或过短（{len(title)} < {config.min_title_chars} 字）"
    if config.require_source_text and not source:
        return "缺少原文出处（source_text）"
    return None


# ---------------------------------------------------------------------------
# 入库 / 去重
# ---------------------------------------------------------------------------


@dataclass
class SaveOutcome:
    """一次入库的结果

    四个计数缺一不可：只报 `created` 会让人以为"这次抽到 50 张 = 新增 50 张"，
    而重跑一次理解时正确答案通常是"复用 50、新增 0"。
    被拒的卡片必须出现在这里（而不是只进日志），否则"脏卡片不入库"
    会变成"静默少了几张卡"。

    `coerced`（阶段 4.1 收尾：结构化校验）是第五类，与 `rejected` **必须分开**：
    被拒的是"这条不能用"，被修正的是"这条能用，但模型写的枚举值不认识，
    已按默认值处理"。混在一起就看不出"模型开始在 card_type 上胡说"这个信号 ——
    而那正是提示词需要调整的前兆。
    """

    created: List[KnowledgeCard] = field(default_factory=list)
    reused: List[KnowledgeCard] = field(default_factory=list)
    rejected: List[Tuple[str, str]] = field(default_factory=list)  # (标题, 原因)
    truncated: int = 0
    coerced: List[Tuple[str, str]] = field(default_factory=list)  # (标题, 说明)
    #: B4（2026-11-22）：违反**可判规则**（C1/C4）但**仍然入库**的卡片。
    #: 与 `rejected` 必须分开：`rejected` 是"这张不能用"，这里是"这张能用，
    #: 但它违反了可判约束" —— 后者是提示词/重问轮的输入，不是丢弃的理由。
    flagged: List[Tuple[str, str]] = field(default_factory=list)  # (标题, 规则说明)
    #: C-05（2026-11-23）：**被入库门拒收、但因"同名旧卡"而被保住指纹**的条目。
    #: 与 `rejected` 不重复：同一条会同时出现在两处，含义不同 ——
    #: `rejected` 说"这条新内容没入库"，这里说"那张旧卡**不许**被判 stale 删掉"。
    #: 判据见 `_keep_old_cards_for_gate_rejected`。
    gate_kept: List[Tuple[str, str]] = field(default_factory=list)  # (旧卡标题, 拒收原因)
    #: 2026-11-23（审计 C-repair-logic §3-7）：**超过单次新建上限、本轮没入库**、
    #: 但因"同名旧卡"而被保住指纹的条目。与 `truncated` 不重复：同一条会同时出现在
    #: 两处 —— `truncated` 说"这张新卡没落库"，这里说"那张旧卡**不许**被判 stale 删掉"。
    #: 判据见 `_keep_old_cards_for_truncated`。
    truncated_kept: List[Tuple[str, str]] = field(default_factory=list)  # (旧卡标题, 未入库原因)
    #: C4（2026-11-20）：本批次**确认仍在产出中**的内容指纹集合——
    #: 含复用（老卡的 hash）与新建（影子卡的 hash）两种。
    #: 转正函数据此判定"哪些老卡的内容已不在新理解里 → 该删"。
    #:
    #: C-05（2026-11-23）：还含**"同名新卡没通过门"时被保住的旧卡指纹**
    #: （见 `_keep_old_cards_for_gate_rejected`）。转正侧的判据一个字都没改 ——
    #: 改的是喂给它的输入：一张本来会被删的旧卡，其指纹在这里被确认。
    #:
    #: 2026-11-23（§3-7）：**只收真的落库的内容**（复用 / 新建）。被截断的条目
    #: 不进这个集合 —— 它是删除判据，不许对着库里不存在的行说"这个内容还在"；
    #: 而"没落库"这一半由 `_keep_old_cards_for_truncated` 把**同名旧卡**保住。
    #:
    #: P0-B（2026-11-25）：这个集合在**调用方**还会被并入第三类指纹 ——
    #: JSON 截断时"没有完整结果的章节"里那些旧卡的指纹
    #: （`protect_old_cards_of_missing_chapters`）。它不经过本 dataclass，
    #: 因为那件事的信息（哪几章没拿到）在入库循环里根本不存在。
    hashes_confirmed: set = field(default_factory=set)

    @property
    def rejected_reasons(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for _title, reason in self.rejected:
            counts[reason] = counts.get(reason, 0) + 1
        return counts

    @property
    def flagged_reasons(self) -> Dict[str, int]:
        """规则说明 → 次数（C1/C4 各多少）——日志与对账用"""
        counts: Dict[str, int] = {}
        for _title, reason in self.flagged:
            counts[reason] = counts.get(reason, 0) + 1
        return counts

    @property
    def gate_kept_reasons(self) -> Dict[str, int]:
        """拒收原因 → 次数（**被保住的旧卡**这一侧）——日志与对账用"""
        counts: Dict[str, int] = {}
        for _title, reason in self.gate_kept:
            counts[reason] = counts.get(reason, 0) + 1
        return counts

    @property
    def truncated_kept_reasons(self) -> Dict[str, int]:
        """未入库原因 → 次数（截断侧被保住的旧卡）——日志与对账用"""
        counts: Dict[str, int] = {}
        for _title, reason in self.truncated_kept:
            counts[reason] = counts.get(reason, 0) + 1
        return counts


async def _existing_hashes(db: AsyncSession, user_id: str, note_id: str) -> Dict[str, KnowledgeCard]:
    """该笔记下已有的 卡片指纹 → 卡片 映射

    只查 `id/title/content/content_hash` 四列：这里要的是判定依据，
    把整行（含 5000 字的 `source_text` 与向量）读出来纯属浪费。
    `content_hash IS NULL` 的历史行不参与判定（见模型里的说明）。
    """
    rows = (
        await db.execute(
            select(
                KnowledgeCard.id,
                KnowledgeCard.title,
                KnowledgeCard.content,
                KnowledgeCard.content_hash,
            ).where(
                KnowledgeCard.user_id == user_id,
                KnowledgeCard.note_id == note_id,
                KnowledgeCard.content_hash.is_not(None),
                # C4（2026-11-20）：影子模式的复用判定只看非影子卡——
                # 不能拿上一轮失败的影子残留当"已有卡"来复用
                KnowledgeCard.is_shadow.is_(False),
            )
        )
    ).all()
    existing: Dict[str, KnowledgeCard] = {}
    for card_id, title, content, content_hash in rows:
        # 用 `content_hash` 作键，值只放 id（够用来"复用"：调用方需要的是
        # 这张卡确实存在且是哪一张）。需要整行时再按 id 取。
        existing.setdefault(content_hash, _Stub(id=card_id, title=title, content=content))
    return existing


@dataclass
class _Stub:
    """复用时的轻量占位（避免为每张已存在的卡读整行）"""

    id: str
    title: str
    content: str


def _index_existing_by_title(existing: Dict[str, _Stub]) -> Dict[str, List[str]]:
    """`{规范化标题: [content_hash, ...]}`（本篇、非影子、**有指纹**的老卡）

    键与 `normalize_card_text` 同源（NFKC + 压空白 + 去首尾空白），值是
    `knowledge_cards.content_hash` 的**列值**（不重算）—— 转正侧比对的正是这一列。

    只服务 C-05 的兜底判据（"同名旧卡"），**不参与入库去重**：去重仍严格按指纹走
    （标题相同但正文不同 = 两张不同的卡，那是内容寻址的设计，不是缺陷）。
    """
    index: Dict[str, List[str]] = {}
    for content_hash, stub in existing.items():
        key = normalize_card_text(getattr(stub, "title", None))
        if key:
            index.setdefault(key, []).append(content_hash)
    return index


def _keep_old_cards_for_gate_rejected(
    point: Dict[str, Any],
    existing_by_title: Dict[str, List[str]],
    outcome: SaveOutcome,
    reason: str,
) -> None:
    """★ C-05 兜底（2026-11-23）：新卡过不了门时，别让**同名旧卡**跟着被判 stale 删掉

    ## 判据 ——"同名新卡没通过门" = 下面三条同时成立

    1. **本批次这条条目被入库门拒收**（`reject_reason(point, config)` 非空）⇒
       它的标题+正文**不会**被写进库；
    2. 它的标题非空，且规范化（`normalize_card_text`）后与**同一篇笔记里一张已存在
       的非影子卡**的标题逐字相同（本函数只收到这种卡的索引）；
    3. 那张旧卡有 `content_hash`（`_existing_hashes` 只捞有指纹的行）。
       无指纹的行转正侧本来就"宁多勿删"（`shadow_promotion.py` 第 1 步），不需要兜底。

    成立时把**旧卡的 `content_hash` 加进 `outcome.hashes_confirmed`**：
    `promote_shadow_cards` 第 1 步的判据是"旧卡指纹在不在 confirmed 里"，
    所以这一条动作等价于"这张旧卡本轮仍被产出" ⇒ 旧卡保留，它的
    `QuizItem` / `ReviewLog` / `ReviewState` / `CardRelation` 一条都不动。

    ## 为什么必须落在**这里**（而不是在转正函数里再判一次同名）

    转正函数的入参只有 `confirmed_hashes`（`tasks/understand_tasks.py:220-222`），
    **看不到**被门拒的条目 —— 那些条目从未落库，库里没有任何痕迹。唯一知道
    "同名新卡被拒"的地方是门的现场（本函数）。所以兜底只能落在转正判据的
    **输入侧**：改的是"谁被确认"，不是"谁该被删"的算法。

    ## 代价（刻意的保守，别当成 bug）

    旧卡会留下来，于是这篇笔记可能同时存在"旧卡"与"下一轮才修好的新卡"。
    这是刻意的：**"多一张卡"远比"少一张卡 + 丢它的复习历史"便宜**
    （与模块说明 4.8 段"宁可留下几张用户不再需要的卡，也不能让学习记录凭空消失"
    同一条取舍）。

    反向约束：这条只在**门拒**时生效。新卡过得了门 ⇒ 什么都不加，
    转正照旧按指纹删旧卡（`test_gate_passed_replacement_still_deletes_old_card`）。
    """
    title_key = normalize_card_text(point.get("title"))
    if not title_key:
        return
    hashes = existing_by_title.get(title_key)
    if not hashes:
        return
    for content_hash in hashes:
        outcome.hashes_confirmed.add(content_hash)
    title = str(point.get("title") or "")[:60]
    outcome.gate_kept.append((title, reason))
    logger.warning(
        "入库门拒收「%s」（%s），但本篇有 %d 张**同名旧卡** ⇒ 保住旧卡、不判 stale"
        "（已把旧卡的 content_hash 计入 confirmed）。不这么做的话，影子转正会把旧卡"
        "连同题目与复习记录一起级联删掉，而这次的新内容**并没有入库**（审计 C-05）",
        title,
        reason,
        len(hashes),
    )


def _keep_old_cards_for_truncated(
    point: Dict[str, Any],
    existing_by_title: Dict[str, List[str]],
    outcome: SaveOutcome,
) -> None:
    """★ 截断兜底（2026-11-23）：这张新卡**没落库**（超单次新建上限）⇒ 别删同名旧卡

    ## 为什么它与"门拒兜底"是同一件事

    两个触发点对转正侧而言完全相同：**这条新内容不会落库**。而
    `promote_shadow_cards` 删旧卡的唯一判据是"旧卡的 `content_hash` 不在
    `confirmed_hashes` 里" —— 它分不清"模型没产出"与"产出了但没入库"。

    于是"改了内容 + 本轮被截断"就会双重损失：
    旧卡被判 stale（连 `QuizItem` / `ReviewLog` / `ReviewState` 一起删），
    而替代它的新卡从未落库。这与 C-05（门拒）是**同一个洞的第二个入口**
    （审计 `C-repair-logic.md` §3-7）。

    ## 为什么只在"同名旧卡"上兜底

    只有同名旧卡是"同一张卡的上一个版本"。其余旧卡本轮确实没被产出，
    照旧按指纹删（内容寻址的设计）。代价与 C-05 相同：这篇笔记可能同时留着
    "旧卡"和"下一轮才补上的新卡" —— **"多一张卡"远比"少一张卡 + 丢复习历史"便宜**。

    ## 反向约束

    没被截断的卡**不**走这里（它真的落库了）⇒ 旧卡照旧按指纹删
    （`tests/test_quiz_shadow.py::TestC06TruncatedKeepsOldCard` 的反向护栏）。

    ## 它与"移走 `hashes_confirmed.add`"各修的是什么

    | 改动 | 修的是 | 不修的是 |
    |---|---|---|
    | `add` 移到截断之后 | 账本口径：`confirmed` 里不再出现库里没有的行 | "改了内容 + 被截断"的双重损失（被截断的是**新** digest，不等于旧卡指纹） |
    | 本函数 | 上面那条双重损失（保住同名旧卡） | 账本口径 |
    """
    title_key = normalize_card_text(point.get("title"))
    if not title_key:
        return
    hashes = existing_by_title.get(title_key)
    if not hashes:
        return
    for content_hash in hashes:
        outcome.hashes_confirmed.add(content_hash)
    title = str(point.get("title") or "")[:60]
    reason = "超过单次新建上限（未入库）"
    outcome.truncated_kept.append((title, reason))
    logger.warning(
        "「%s」超过单次新建上限、本轮**未入库**（本次调用已入库 %d 张），但本篇有 %d 张同名旧卡"
        " ⇒ 保住旧卡、不判 stale（已把旧卡的 content_hash 计入 confirmed）。"
        "不这么做的话，影子转正会把旧卡连同题目与复习记录一起级联删掉，"
        "而这次的新内容**从未落库**（审计 C-repair-logic §3-7）",
        title,
        len(outcome.created),
        len(hashes),
    )


async def protect_old_cards_of_missing_chapters(
    db: AsyncSession,
    user_id: str,
    note_id: str,
    missing_chapter_titles: Iterable[str],
) -> Set[str]:
    """★ P0-B 兜底（2026-11-25）：响应被截断 ⇒ 没收到的章节，旧卡**不判 stale**

    ## 判据 —— 三条同时成立才保住

    1. **本批响应被截断抢救**（`parse_json_tolerant` 的 `status == "partial"`，
       由 `understanding_service._parse_understanding_response` 带成
       `parsed["partial"]`，再由 `process_note_understanding` 的截断守卫调到这里）；
    2. 本批送进提示词的章节里，有几章**在响应中根本没有出现**（截断点之前就结束了）；
    3. 本篇笔记里**非影子、有 `content_hash`** 的旧卡，`chapter_title` 落在第 2 条那几章里。

    成立时把这些旧卡的 `content_hash` **交给调用方**计入 `hashes_confirmed`。
    `promote_shadow_cards` 删旧卡的唯一判据是"旧卡指纹在不在 confirmed 里"，
    所以这一条动作等价于"这些卡本轮不算'不再产出'" ⇒ 旧卡与它的 `QuizItem` /
    `ReviewLog` / `ReviewState` / `CardRelation` 一条都不动。

    ## 为什么这是"改输入"而不是"改判据"

    与 `_keep_old_cards_for_gate_rejected`（C-05）/ `_keep_old_cards_for_truncated`
    （§3-7）落在**同一处**：转正函数分不清"模型没产出"与"产出了但没拿到"，
    而唯一知道现场情况的地方就是这里。删卡的判据一个字没改 —— 所以
    "内容真的不再产出"仍然删得掉（`status="complete"` 时本函数**根本不会被调用**）。

    真库复现（2026-11-25 审计）：4 章响应截断到 62% ⇒ 抢救出 2 章 ⇒ 第 3、4 章
    在新数据里**不存在** ⇒ 它们的卡指纹进不了 confirmed ⇒ 判 stale ⇒ 连复习历史
    一起级联删。这不是"内容消失"，是"响应没生成完"。

    ## 为什么只在 `chapter_title` 上匹配，**不**保护无章节归属的卡

    能归到"没拿到的章节"才叫"没有证据表明它不再产出"。`chapter_title IS NULL`
    的卡（典型是拓展卡）与本章成败无关，它们该不该留由 `content_hash IS NULL`
    那条判据管（`promote_shadow_cards` 第 1 步），不在这里改判。

    Args:
        db: 数据库会话（只读，不提交任何东西）
        user_id: 用户 ID（与 `_existing_hashes` 同口径，防止跨用户同名章误保）
        note_id: 笔记 ID
        missing_chapter_titles: 本轮**没有完整结果**的章节标题（`batch` 里的原值）

    Returns:
        需要计入 `hashes_confirmed` 的旧卡指纹集合（没有命中时是空集）
    """
    wanted = {normalize_card_text(title) for title in missing_chapter_titles if normalize_card_text(title)}
    if not wanted:
        return set()

    rows = (
        await db.execute(
            select(
                KnowledgeCard.id,
                KnowledgeCard.title,
                KnowledgeCard.chapter_title,
                KnowledgeCard.content_hash,
            ).where(
                KnowledgeCard.user_id == user_id,
                KnowledgeCard.note_id == note_id,
                KnowledgeCard.content_hash.is_not(None),
                # 与 `_existing_hashes` 同一条：影子残留不是"旧卡"，不能拿它当证据
                KnowledgeCard.is_shadow.is_(False),
            )
        )
    ).all()

    protected: Set[str] = set()
    kept: List[tuple] = []
    for card_id, title, chapter_title, content_hash in rows:
        if normalize_card_text(chapter_title) not in wanted:
            continue
        protected.add(content_hash)
        kept.append((card_id, title, chapter_title))

    if protected:
        logger.warning(
            "笔记 %s 的响应被截断、这 %d 章没有完整结果（%s）⇒ 保住它们的 %d 张旧卡、不判 stale"
            "（已把旧卡的 content_hash 计入 confirmed）。截断不是'内容不再产出'的证据；"
            "不这么做的话，影子转正会把这些卡连同题目与复习记录一起级联删掉（P0-B）: %s",
            note_id[:8],
            len(wanted),
            sorted(wanted)[:5],
            len(protected),
            [(title[:24], chapter_title) for _card_id, title, chapter_title in kept[:5]],
        )
    return protected


async def save_cards_idempotent(
    db: AsyncSession,
    user_id: str,
    note_id: str,
    chapter: Dict[str, Any],
    summary: str,
    knowledge_points: List[Dict[str, Any]],
    *,
    config: Optional[GateConfig] = None,
    already_created: int = 0,
    prompt_version: Optional[str] = None,
    shadow: bool = False,
) -> SaveOutcome:
    """质量门 + 内容寻址去重之后的入库（阶段 4.8 / 4.9）

    Args:
        knowledge_points: 本次抽取出的知识点（LLM 原始输出）
        config: 质量门配置；缺省从 settings 读
        already_created: 本次理解流程**已经**新建了多少张卡（用于跨章节累计
            单次上限；见 `GateConfig.max_new_cards_per_run`）
        prompt_version: 产出这批卡的提示词版本（阶段 4.6）；
            缺省 None 表示"未知"，**不要**在这里兜底成某一版
        shadow: C4 影子模式——新卡带 `is_shadow=True` 标记创建（对用户不可见），
            由调用方在确认生成成功后统一转正。同内容卡片仍**复用**已有非影子卡
            （不创建影子副本），复习记录保留。

    Returns:
        `SaveOutcome`
    """
    config = config or GateConfig.from_settings()
    outcome = SaveOutcome()
    existing = await _existing_hashes(db, user_id, note_id)
    # C-05（2026-11-23）：门拒兜底要按**标题**找到"同名旧卡"，所以另建一份标题索引。
    # 它只用于"别删旧卡"，不参与去重（去重仍按 content_hash 走）。
    existing_by_title = _index_existing_by_title(existing)
    # 同一批里也要去重：LLM 偶尔会在一个批次里把同一个知识点写两遍
    seen_in_batch: Dict[str, Dict[str, Any]] = {}

    # 阶段 4.1 收尾：**先过结构化校验**（Pydantic），再进质量门。
    #
    # 顺序有意义：校验管的是"字段形状/枚举取值"，质量门管的是"内容够不够格"
    # （正文过短、无 source_text）。一条缺 title 的条目本来就过不了门，
    # 但让校验先拒它，日志里给出的原因是"缺 title"而不是"标题过短"——
    # 后者会把排查方向指错。
    #
    # B4（2026-11-22）：这里多传一条**可判规则**（C1 正文复述标题 / C4 出处不是
    # 原文子串）。规则的产物是 `flagged`（可用但违规），不是 `rejected`——
    # 见 `reject_reason` 的说明（门槛的级联代价已实测否决）。
    chapter_text = str(chapter.get("content") or "")
    validation = validate_items(
        knowledge_points,
        CardPoint,
        source="card_intake",
        rules=(card_rule_factory(chapter_text),) if chapter_text else (),
    )
    for issue in validation.issues:
        if issue.action == "rejected":
            outcome.rejected.append(
                ("<无标题>" if issue.index < 0 else "<校验未通过>", f"schema:{issue.field} {issue.reason}")
            )
        elif issue.action == "flagged":
            outcome.flagged.append(("<规则>", f"{issue.field} {issue.reason}"))
        else:
            outcome.coerced.append(("<校验修正>", f"{issue.field} {issue.reason}"))

    #: 下标 → 该条目的规则告警（写进卡片 metadata，供 D2 做"自称 true 实为 false"对账）
    flags_by_index: Dict[int, List[str]] = {}
    for issue in validation.flagged:
        flags_by_index.setdefault(issue.index, []).append(f"{issue.field} {issue.reason}")

    for item, raw_index in zip(validation.valid, validation.valid_indexes, strict=False):
        point = item.model_dump()
        reason = reject_reason(point, config)
        if reason:
            outcome.rejected.append((str(point.get("title") or "")[:60], reason))
            # ★ C-05（2026-11-23）：门拒 ⇒ 这张卡的内容**不会入库**。若本篇有同名旧卡，
            # 必须把它保住（否则转正会把它连同题目与复习记录删掉，而新内容并不存在）。
            # 详见 `_keep_old_cards_for_gate_rejected` 的判据。
            _keep_old_cards_for_gate_rejected(point, existing_by_title, outcome, reason)
            continue

        digest = card_content_hash(point.get("title"), point.get("content"))
        if digest in seen_in_batch:
            # 同一批里的重复条目：第一份已经落库（新建/复用），这里只是不再重复插入。
            # 它不必再确认一次 —— 第一份落库时已经把这个 digest 加进 `hashes_confirmed` 了。
            # （被**截断**的条目不在 `seen_in_batch` 里，重复出现时仍会各记一次 truncated，
            #  与改造前的计数口径一致。）
            outcome.reused.append(_Stub(id="", title=point.get("title", ""), content=""))
            continue
        if digest in existing:
            # 复用旧卡 ⇒ 这个 hash 确实"仍被新理解产出"⇒ 确认
            outcome.hashes_confirmed.add(digest)
            outcome.reused.append(existing[digest])
            continue

        if config.max_new_cards_per_run > 0:
            if already_created + len(outcome.created) >= config.max_new_cards_per_run:
                outcome.truncated += 1
                # ★ 2026-11-23（审计 C-repair-logic §3-7）：原先 `hashes_confirmed.add`
                # 在截断判定**之前**，于是"从未落库的卡"也被记成"已确认"——
                # 那个集合是给 `promote_shadow_cards` 做删除判据的，它对着库里
                # 不存在的行说"这个内容还在"。现在只在真的落库之后才确认。
                #
                # 而"没落库"这一半必须**同一处**兜住：本篇若有同名旧卡，把它保住
                # （见 `_keep_old_cards_for_truncated`），否则"改了内容 + 被截断"
                # 就是双重损失。
                _keep_old_cards_for_truncated(point, existing_by_title, outcome)
                continue

        # ★ 只有真的落库（复用上面已确认 / 新建到下面）的卡才算"已确认"
        outcome.hashes_confirmed.add(digest)

        seen_in_batch[digest] = point

        card_type_str = point.get("card_type", "concept")
        try:
            card_type = CardType(card_type_str)
        except ValueError:
            card_type = CardType.concept

        source_text = point.get("source_text", "") or ""
        if len(source_text) > 5000:
            source_text = source_text[:5000]

        # B4（2026-11-22）：把"模型自评"与"代码的判决"一起落进 `metadata`。
        #
        # 为什么值得存：`self_check` 里有两条**能与代码对判**（`title_not_in_content` /
        # `source_verbatim`）。把两者一起存下来，"模型自称 true 而代码判 false"的比例
        # 就成了这一版提示词的**幻觉率指标** —— 而它只能在数据里算，不能靠人抽样。
        # 若第一周对账发现比例超过 20%，就把该字段从"给下游用"降级成"只记日志"
        # （`07-prompt-drafts.md` Q1 预留的降级路径）。
        metadata: Dict[str, Any] = {}
        self_check = point.get("self_check") or {}
        if self_check:
            metadata["self_check"] = dict(self_check)
        if point.get("standalone_question"):
            metadata["standalone_question"] = point["standalone_question"]
        # S3（2026-11-24）：T3 的"两问"。落库的理由与 `self_check` 同源 ——
        # 它是**代码可判**的（`structured._thickness_issues` 的 T3），
        # 存下来之后"这一版提示词有没有真的写出两个问题"就能在数据里算比例，
        # 而不是靠抽样。字段名与提示词的 JSON 键逐字一致，避免两套命名漂移。
        if point.get("standalone_questions"):
            metadata["standalone_questions"] = list(point["standalone_questions"])
        flags = flags_by_index.get(raw_index) or []
        if flags:
            metadata["rule_flags"] = list(flags)

        card = KnowledgeCard(
            user_id=user_id,
            note_id=note_id,
            card_type=card_type,
            title=point.get("title", ""),
            content=point.get("content", ""),
            summary=summary,
            chapter_title=chapter.get("chapter_title", ""),
            source_text=source_text,
            content_hash=digest,
            prompt_version=prompt_version,
            metadata_=metadata or None,
            # C4（2026-11-20）：影子模式下新卡带标记——转正前对用户不可见
            is_shadow=shadow,
        )
        db.add(card)
        outcome.created.append(card)

    await db.commit()
    for card in outcome.created:
        await db.refresh(card)

    if outcome.rejected:
        logger.warning(
            "卡片质量门拦下 %d 张（笔记 %s，章节 %r）: %s",
            len(outcome.rejected),
            note_id[:8],
            chapter.get("chapter_title"),
            outcome.rejected_reasons,
        )
    if outcome.coerced:
        # 被修正的条目**仍然入库**，但必须可见：枚举值开始被模型写错
        # 是提示词需要调整的前兆（配合 4.6 的 prompt_version 可按版本量化）
        logger.warning(
            "卡片字段被校验修正 %d 处（笔记 %s，章节 %r）: %s",
            len(outcome.coerced),
            note_id[:8],
            chapter.get("chapter_title"),
            outcome.coerced[:3],
        )
    if outcome.flagged:
        # B4：C1/C4 违规**不拒收**（门槛的级联代价见 `reject_reason` 的说明），
        # 但必须可见 —— 它们的比例就是这一版提示词"约束有没有被执行"的指标。
        logger.warning(
            "卡片违反可判规则 %d 处（笔记 %s，章节 %r）: %s。"
            "这些卡**已入库**（规则只 flag 不拒），若比例高应先检查提示词版本与重问轮",
            len(outcome.flagged),
            note_id[:8],
            chapter.get("chapter_title"),
            outcome.flagged_reasons,
        )
    if outcome.truncated:
        logger.warning(
            "单次抽取数量上限 %d 已达，另有 %d 张新卡未入库（笔记 %s）——"
            "这不是数据丢失，重跑理解会按内容寻址补上；"
            "但若频繁出现，应检查分段是否过粗或提示词是否失控",
            config.max_new_cards_per_run,
            outcome.truncated,
            note_id[:8],
        )
    if outcome.truncated_kept:
        # 截断侧的账本条目，与上面那条 warning 说的不是一件事：
        # 那条说"新卡没入库"，这条说"旧卡被保住了、没有被判 stale 删掉"。
        logger.warning(
            "截断但保住了**同名旧卡** %d 张（笔记 %s，章节 %r）: %s。"
            "这些旧卡不会被判 stale —— 新内容没入库，删旧卡就是纯损失",
            len(outcome.truncated_kept),
            note_id[:8],
            chapter.get("chapter_title"),
            outcome.truncated_kept_reasons,
        )
    if outcome.gate_kept:
        # C-05：**账本条目**。与上面那条 `rejected` 的 warning 说的不是一件事：
        # 那条说"新内容没入库"，这条说"旧卡被保住了、没有被判 stale 删掉"。
        logger.warning(
            "门拒但保住了**同名旧卡** %d 张（笔记 %s，章节 %r）: %s。"
            "这些旧卡不会被判 stale —— 新内容没入库，删旧卡就是纯损失",
            len(outcome.gate_kept),
            note_id[:8],
            chapter.get("chapter_title"),
            outcome.gate_kept_reasons,
        )
    return outcome


__all__ = [
    "GateConfig",
    "SaveOutcome",
    "card_content_hash",
    "normalize_card_text",
    "protect_old_cards_of_missing_chapters",
    "reject_reason",
    "save_cards_idempotent",
]
