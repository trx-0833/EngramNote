"""
AI 理解管道服务模块

本模块提供 Markdown 文档的章节切分、摘要生成和知识点提取功能，
是 AI 理解管道的核心业务逻辑层。

主要职责：
- 将 Markdown 文本按标题层级切分为章节
- 使用多轮对话会话在同一窗口内依次处理每个章节
- 对每个章节合并生成摘要和提取知识点（1次 API 调用完成两项任务）
- 将知识点存入数据库
- 检测知识卡片之间的重复

设计决策：
- 章节切分基于 Markdown 标题（#、##、###、####），不依赖 NLP
- 没有标题的文本归入"未命名章节"
- 所有章节在同一对话窗口内处理，LLM 可参考之前结果避免重复
- 摘要和知识点提取合并为一次 API 调用，减少请求次数
- 知识点提取结果为结构化 JSON，直接存入 KnowledgeCard 表
- **JSON 被截断时，抢救出的只是前缀**：`parsed["partial"]` 必须一路传成账本事件
  （P0-B，2026-11-25）—— 否则"响应里没生成到的章节"会被影子转正当成
  "新理解不再产出它们"，把旧卡连同题目与复习记录级联删掉。
  见 `_chapters_to_protect_after_truncation` 与 `process_note_understanding` 的截断守卫。
- **完全解析不出来时，这不等于"没有知识点"**（决定二，2026-11-26）：
  `parse_json_tolerant` 判 `failed` / `empty` ⇒ 这一批**所有**章节都没有结果 ⇒
  整批旧卡不判 stale。判决通过 `_parse_understanding_response` 的**出参**带出，
  **返回值形状一个字不改**（`tests/test_fixes.py:535` 逐字断言那个形状）。
  见 `_UNUSABLE_PARSE_STATUSES` 与 `_protect_untrusted_chapters`。
"""

import logging
import re
from typing import TYPE_CHECKING, Any, Dict, List, Optional

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查
    from .card_intake_service import SaveOutcome, Tuple

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, or_

from ..models.knowledge_card import KnowledgeCard
from ..models.note import Note
from ..services.llm.prompts import prompt_version
from ..services.llm_service import LLMService

logger = logging.getLogger(__name__)

#: 抽卡侧"违反可判规则"后的**最大重问轮数**（B4，2026-11-22）
#:
#: ## 为什么是 1 而不是更多
#:
#: 与出题侧对称，但抽卡的成本结构不同：一次理解调用带 3 个章节的原文（可达 24k 字），
#: 重问一轮就是**再付一次全额输入**。而收益上限很明确 —— C1/C4 违规是"局部可改"的
#: （把复述标题的一句删掉、把出处换成逐字片段），模型要么一轮就能改对，要么是
#: 它没读懂约束（再多问几轮也一样）。第 2 轮的边际收益接近 0，成本却是 100%。
#:
#: **仍改不对的不许硬凑**：那部分留在库里 + `metadata.rule_flags` 里，
#: 由 `outcome.flagged` 汇总成比例 —— 这是"这一版提示词有没有被执行"的度量。
#:
#: ⚠️ 2026-11-22（审计 A-01，P0）：重问结果**逐字段**合并回原条目，并且"合并后仍
#: 过不了入库门"的那一张**回退成原始未修正版本**（不是丢弃、不是残卡入库）。
#: 理由见 `_merge_repaired_points` 的 docstring：残卡（例如只剩 `title`+`content`）
#: 会被入库门拒收，而转正时"新理解不再产出"的旧卡会连同题目与复习记录级联删除
#: ⇒ 一次"修一张卡"会变成"删一张卡和它的复习历史"。
CARD_REPAIR_ROUNDS = 1


#: 解析判决里哪些意味着"这一批**完全没有可用结果**"（决定二，2026-11-26）
#:
#: 取值来自 `parse_json_tolerant`（`services/llm/json_parse.py:118`）：
#: `ok` / `ok_with_tail` / `partial` / `failed` / `empty`。这里收两个：
#:
#: - `failed`：连截断抢救都抢救不出前缀（例如模型回了一段散文）⇒ **整批**没拿到；
#: - `empty`：网关回了空串 ⇒ 同样是整批没拿到（不是"这一批没有知识点"）。
#:
#: `partial` **不在**这里：它只丢"响应没生成到的那几章"，粒度是章节，走
#: `_chapters_to_protect_after_truncation`（P0-B）。混进来会把"一部分章节"
#: 升级成"整批保护"，让过期卡的清理永远不收敛。
_UNUSABLE_PARSE_STATUSES = frozenset({"failed", "empty"})


def _card_rule_violations(points: List[Dict[str, Any]], chapter_text: str) -> List[tuple]:
    """用**与入库门同一套**可判规则找出违规条目

    返回 `[(原始下标, 该条 dict, 原因)]`。

    ⚠️ 必须复用 `structured.card_rule_factory`：如果重问用的是"另一套判据"，
    那就会出现"重问说改好了、入库时又被 flag"的循环，而日志里两边都说自己对。
    """
    from .llm.structured import CardPoint, card_rule_factory, validate_items

    if not points or not chapter_text:
        return []
    validation = validate_items(
        points,
        CardPoint,
        source="understand_repair",
        rules=(card_rule_factory(chapter_text),),
    )
    out: List[tuple] = []
    for issue in validation.flagged:
        if 0 <= issue.index < len(points):
            out.append((issue.index, points[issue.index], issue.reason))
    return out


def _repair_request_text(
    batch: List[Dict[str, Any]], chapters_data: List[Dict[str, Any]], problems: List[tuple]
) -> str:
    """拼"只修正这几条"的追问文本（带章节标题与逐条原因）"""
    lines = [
        "上一批里有几个知识点违反了【可检验条件】，请**只输出修正后**的知识点，不要重复未列出的知识点：",
    ]
    by_chapter: Dict[int, List[tuple]] = {}
    for chapter_index, point, reason in problems:
        by_chapter.setdefault(chapter_index, []).append((point, reason))
    for chapter_index in sorted(by_chapter):
        title = (
            (chapters_data[chapter_index] or {}).get("chapter_title")
            or batch[chapter_index].get("chapter_title")
            or f"第 {chapter_index + 1} 章"
        )
        lines.append(f"\n章节 {chapter_index + 1}：{title}")
        for point, reason in by_chapter[chapter_index]:
            point_title = str((point or {}).get("title") or "").strip()
            lines.append(f"  · 「{point_title}」：{reason}")
    lines.append(
        "\n修正要求：C1 的正文不得复述标题（把标题那句去掉，改成完整的陈述句）；"
        "C4 的 source_text 必须从本章正文里**逐字复制一段连续文字**（不改写、不拼接）。"
    )
    # S3（2026-11-24）：厚度那几条的修法与 C1/C4 不同 —— 它们不是"改一处措辞"，
    # 而是"把同一条规定的另一半也搬进来"。所以必须逐条给出**往哪个方向改**，
    # 否则模型会把正文写长（注水）而不是把出处扩到覆盖完整规定。
    lines.append(
        "T1 的正文必须 130–180 字（硬下限 120，别贴着写）：**不要靠加形容词变长**，而是把这条规定的"
        "判据/阈值、成因、处置顺序、适用边界四处**从原文里补齐**（正文的每一句都要能"
        "在 source_text 里指认出来）；只写了一句「是什么」的卡要补成一张完整的卡。\n"
        "T4 的 source_text 必须 100–200 字，并且要**同时覆盖判据与处置**两处 —— "
        "只引半句就会导致正文只能写半条，这是 T1 过薄的**根因**，先扩出处再改正文。\n"
        "T3 的 standalone_questions 必须是两条**问不同信息要素**的问题：一条问「是什么/怎么判」，"
        "一条问「为什么/怎么办/什么条件下不成立」。**共用主语与前缀是允许的** —— 要换的是要素"
        "本身（判据 / 成因 / 处置 / 边界），不是主语，也不是问句骨架；被判「判不了」的那条是"
        "**太短**（去标点后不足 3 个字），把它写完整，不要靠换主语来躲开判重。\n"
        "W1 是反注水：正文不得明显超出你所引的原文（≤1.8 倍）。命中它时把出处扩到覆盖完整规定，"
        "**不要靠加句子**。整章所有卡的正文加起来不得超过章节正文的 60%（超过就是抄段，不是提炼）。"
    )
    lines.append(
        "严格按下面的 JSON 形状返回（章节顺序与本消息一致）：\n"
        '{"chapters": [{"chapter_title": "<对应章节标题>", "points": [<修正后的 points>]}]}'
    )
    return "\n".join(lines)


async def repair_card_rule_violations(
    session,
    batch: List[Dict[str, Any]],
    chapters_data: List[Dict[str, Any]],
    *,
    gate_config: Any = None,
) -> Dict[str, Any]:
    """B4：把"只报告"升级为"报告 + 可重问"（抽卡侧）

    ## 为什么抽卡侧也需要重问，而不只是 flag

    提示词换成了可检验判据（C1–C4），但**提示词永远只能表达"应该"**。
    若违规只进日志，那"改了提示词"与"没改"在数据上完全一样 —— 这正是
    P0-3 的原始形态（`每个知识点应独立完整` 从来没人能判真假）。
    所以违规必须产生**动作**：一轮定向重问（只重问违规的那几条，不重出整批）。

    ## ⚠️ "修不好"的兜底是**保原卡**，不是丢卡（审计 A-01）

    重问结果按 `_merge_repaired_points` 逐字段合并；若合并后仍过不了入库门，
    那一条**回退成原始未修正版本**并记 warning。原因不是保守：残卡会被入库门
    拒收，于是它对应的旧卡在转正时被判"新理解不再产出"⇒ 连同题目与复习记录
    级联删除。**"因为修不好所以被删"在这个系统里是最贵的失败模式。**

    Args:
        session: `ConversationSession`（同一窗口追问，模型能看到自己刚写的东西）
        batch: 本批章节（含 `chapter_title` / `content` 原文）
        chapters_data: 解析出的章节结果（**原地**修改 `points`）
        gate_config: 入库门配置（`GateConfig`）；缺省从 settings 读。
            必须与真正入库时用**同一个**配置，否则"这里判过得了门、入库时被拒"
            会出现同一张卡的两种判决。

    Returns:
        `{"violations": 违规条数, "repaired": 真的改掉的条数, "remaining": 仍然违规的条数,
        "reverted": 因合并后仍过不了门而回退成原卡的条数,
        "source_flagged": 采用了"不是本章原文子串"的出处（C-04：采用 + 交给 C4 flag）,
        "kept_unfixed": [回退条目标题]}`
    """
    stats: Dict[str, Any] = {
        "violations": 0,
        "repaired": 0,
        "remaining": 0,
        "reverted": 0,
        #: C-04：采用了"不是本章原文子串"的出处（交给 C4 flag，不静默丢弃）
        "source_flagged": 0,
        "kept_unfixed": [],
    }
    problems: List[tuple] = []
    for index, chapter_data in enumerate(chapters_data[: len(batch)]):
        points = chapter_data.get("points")
        if not isinstance(points, list) or not points:
            continue
        chapter_text = str(batch[index].get("content") or "")
        for _raw_index, point, reason in _card_rule_violations(points, chapter_text):
            problems.append((index, point, reason))
    stats["violations"] = len(problems)
    if not problems or session is None:
        return stats

    for round_no in range(CARD_REPAIR_ROUNDS):
        request = _repair_request_text(batch, chapters_data, problems)
        try:
            response = await session.ask(request)
        except Exception as exc:  # noqa: BLE001 - 重问失败不该让整批理解失败
            logger.warning("抽卡规则重问失败（第 %d 轮）: %s", round_no + 1, exc)
            break
        repaired = _parse_understanding_response(response).get("chapters") or []
        if not isinstance(repaired, list) or not repaired:
            logger.warning("抽卡规则重问未解析出章节（第 %d 轮）", round_no + 1)
            break
        merge_stats = _merge_repaired_points(chapters_data, repaired, batch, gate_config=gate_config)
        stats["reverted"] += int(merge_stats.get("reverted") or 0)
        stats["kept_unfixed"].extend(merge_stats.get("kept_unfixed") or [])
        stats["source_flagged"] += int(merge_stats.get("source_flagged") or 0)
        # 重新判一遍：只剩真的改对了的，才不会无限重问
        problems = []
        for index, chapter_data in enumerate(chapters_data[: len(batch)]):
            points = chapter_data.get("points")
            if not isinstance(points, list) or not points:
                continue
            chapter_text = str(batch[index].get("content") or "")
            for _raw_index, point, reason in _card_rule_violations(points, chapter_text):
                problems.append((index, point, reason))
        stats["remaining"] = len(problems)
        stats["repaired"] = stats["violations"] - stats["remaining"]
        if not problems:
            break

    logger.info(
        "抽卡规则修复: 违规 %d 条 → 重问 %d 轮 → 仍违规 %d 条"
        "（其中 %d 条因'合并后仍过不了入库门'回退成原卡，这些已入库并记在 metadata.rule_flags；"
        "%d 条采用了不是本章原文子串的 source_text —— 交给 C4 flag，不再静默丢弃）",
        stats["violations"],
        CARD_REPAIR_ROUNDS,
        stats["remaining"],
        stats["reverted"],
        stats["source_flagged"],
    )
    return stats


def _model_returned(value: Any) -> bool:
    """模型这一轮**真的回了**这个字段吗？（A-01 的空值判据，唯一入口）

    判据：`None` / 空串 / 纯空白串 / 空 dict / 空 list ⇒ **算"没回"**，
    合并时沿用原值。

    为什么把 `""` 判成"没回"而不是"回了但内容为空"：

    - 本函数据以合并的"原值"是**已经通过入库门的值**（它就在 `points` 里）；
      空值在卡片 schema 里没有一个是**合法**的修改 —— `source_text` 是必填
      （`reject_reason` 会因为空出处直接拒卡），`title`/`content` 空同样进不了门，
      `self_check` 空字典等于"自检没填"（不是"自检全否"）。
      ⚠️ 但 `self_check` 是**唯一有合法空容器**的字段，"没填"这个判决在这里
      只能用来决定"要不要覆盖"，不能用来决定"沿用旧值" —— 见下一条。
    - 反过来，把 `""` 当"回了"，模型随口补一句 `"source_text": ""` 就会把
      原出处擦掉 ⇒ 必须依赖下面的"回退成原卡"来兜底，等于**白扔一次修复**：
      C1 的正文改好了、却因为一个空出处整条回退。
    - 真正的"清空"需求不存在：卡片没有"删除出处后仍然合规"这种状态。

    ⚠️ 例外：**布尔 `False` 是回值**（`is_key_point=False` / `is_difficulty=False`
    是有意义的修正）。所以这里刻意不用 `if not value` —— 那会把 `False` 与
    `0` 一起吃掉，而 `0` 在 `hops` 之类的整数上同样是回值。

    ## ⚠️ C-09（2026-11-23）：`self_check: {}` 走的是**另一条**路，本函数不替它决定

    `self_check` 是本函数遇到的唯一**合法的空容器**：`{}` 的语义是"这一轮我一条
    自检都没通过"（或干脆没填），而它是对**这一轮新正文**的断言。本函数把它判成
    "没回"是对的（**逐字段合并**这条路上没有别的合法空值可类比），但
    **"没回 ⇒ 沿用原值"这一步不能套在 `self_check` 上**：沿用旧值等于把上一代
    正文的 5 个自评布尔贴到新正文上，而 `metadata.self_check` 是
    "模型自称 vs 代码判决"的幻觉率指标的唯一分子 —— 混两代文本之后这个指标就
    既不是旧正文的、也不是新正文的，且落库后再没有任何标记能区分。

    ⇒ `_merge_one_point` 的合并循环里给 `self_check` 留了**唯一一处例外**：
    空 dict ⇒ `merged.pop("self_check", None)`（清掉，不沿用）。落库侧因此
    **不写** `metadata.self_check`（`card_intake_service.py:632-634` 的
    `if self_check:` 正是想要的形状：没有自评就不要有自评字段）。
    """
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (dict, list, tuple, set)):
        return len(value) > 0
    return True


def _source_text_is_verbatim(source_text: Any, chapter_text: str) -> bool:
    """模型给的 `source_text` 是不是本章原文的**连续子串**（C4 口径）

    刻意复用 `structured.normalize_for_rule`：如果这里用"另一套判据"，
    就会出现"重问说改好了、入库时又被 flag C4"的循环，而日志里两边都说自己对
    （`_card_rule_violations` 的说明里是同一条理由）。
    """
    from .llm.structured import normalize_for_rule

    source = normalize_for_rule(None if source_text is None else str(source_text))
    if not source:
        # 空值在 `_model_returned` 那一步就被判成"没回"了；走到这里说明是纯空白
        return False
    chapter = normalize_for_rule(chapter_text)
    if not chapter:
        # 判不了就别判（与 C4 同口径）
        return True
    return source in chapter


def _gate_reject_reason(point: Dict[str, Any], gate_config: Any = None) -> Optional[str]:
    """这张（合并后的）卡过不过得了**入库门的必填检查**；`None` = 过

    只问 `card_intake_service.reject_reason`，**不问** C1/C4：那两条是
    `flagged`（"可用但违规"），把它们做成回退判据会让修复能力直接归零
    （见 `reject_reason` 的说明：门决定"扔不扔"，不决定"生不生得出好的"）。
    """
    from .card_intake_service import GateConfig, reject_reason

    config = gate_config if gate_config is not None else GateConfig.from_settings()
    return reject_reason(point, config)


def _merge_one_point(
    old_point: Dict[str, Any],
    new_point: Dict[str, Any],
    chapter_text: str,
) -> Dict[str, Any]:
    """逐字段合并：只覆盖"模型真的回了"的字段（返回新 dict，不改 `old_point`）

    ## `source_text` 为什么**采用**错的出处（C-04，2026-11-22 复审改）

    模型回了一个不是本章原文子串的出处时，**照样采用**它，只在这里记一条 warning。
    理由不是"错的也对"，而是**可判性**：

    - 丢弃它 ⇒ 旧出处留下、新正文生效 ⇒ 过得了入库门、也过得了 C4（旧出处对旧正文
      逐字成立）⇒ 库里出现"正文讲 A、出处指 B"，而且**一个告警都没有**；
    - 采用它 ⇒ 下一轮 `_card_rule_violations` 立刻按 C4 判出违规（重问会带上原因），
      入库时 `card_intake_service` 也会把它记进 `metadata.rule_flags` ⇒ 这件事
      **判得出来、看得见**。

    这正是改造前（整段替换）的行为，也是"能自检出来"比"靠人看日志"强的方向。
    代价：一张卡可能带着错误出处入库 —— 但它带着 `rule_flags` 的标记入库，
    而不是伪装成一张干净的卡。

    ## C-09（2026-11-23）：`self_check: {}` 必须**清掉**旧值，而不是"沿用"

    `self_check` 是本函数据以合并的字段里**唯一**有合法空容器的：`{}` 的语义是
    "这一轮我一条自检都没通过"。而 `_model_returned` 的统一判据把空 dict 算成
    "没回" ⇒ 旧值（关于**上一代正文**的 5 个 true）被沿用 ⇒ 落进
    `metadata.self_check` 之后就成了对新正文的自评，而那一列是
    "模型自称 vs 代码判决"的幻觉率指标（`title_not_in_content` /
    `source_verbatim` 两条要与代码对判）的唯一分子。混两代文本以后这个指标
    既不是旧正文的、也不是新正文的，且**落库后没有任何标记能区分**。

    ⇒ 合并循环里给它**唯一一处例外**：空 dict ⇒ `merged.pop("self_check", None)`。

    为什么是"清掉"而不是"写成 `{}`"：落库侧是
    `self_check = point.get("self_check") or {}` + `if self_check:`
    （`card_intake_service.py:632-634`）⇒ `{}` 与"缺键"**都不写** metadata，
    正是想要的形状"没有自评就不要有自评字段"。而"沿用旧值"会写进去。
    """
    merged = dict(old_point or {})
    for key, value in (new_point or {}).items():
        # ★ C-09：`self_check: {}` 是**合法空容器**（"这一轮一条自检都没通过"），
        # 它是对**新正文**的断言 ⇒ 必须清掉旧值。交给下面的通用判据会把它当成
        # "没回"，于是上一代正文的 5 个自评布尔被沿用到新卡上（幻觉率指标混两代）。
        # 清掉（而不是写成 `{}`）与落库侧 `if self_check:` 的形状对齐：不写 metadata。
        if key == "self_check" and isinstance(value, dict) and not value:
            merged.pop(key, None)
            continue
        if not _model_returned(value):
            continue
        if key == "source_text" and not _source_text_is_verbatim(value, chapter_text):
            logger.warning(
                "抽卡重问给出的 source_text 不是本章原文的连续子串（C4）⇒ **仍然采用**，"
                "交由 C4 在重问复检与入库时 flag（丢弃会让『正文已换、出处留旧』变成不可判）：%r",
                str(value)[:120],
            )
        merged[key] = value
    return merged


def _merge_repaired_points(
    chapters_data: List[Dict[str, Any]],
    repaired: List[Dict[str, Any]],
    batch: List[Dict[str, Any]],
    *,
    gate_config: Any = None,
) -> Dict[str, Any]:
    """把重问结果**逐字段合并**回原条目（不是整段替换，也不是无条件覆盖）

    ## 真实保证（审计 A-01 修复后，2026-11-22）

    1. **只覆盖模型这一轮真的回了的字段**。`source_text` / `is_key_point` /
       `is_difficulty` / `card_type` / `standalone_question` / `self_check`
       在重问响应里缺席时**沿用原值** —— 而"只回我改的那两个字段"正是模型
       最自然的回答方式（`_repair_request_text` 要的就是"只输出修正后的知识点"）。
    2. **空值 = 没回**（判据与理由见 `_model_returned`）：空串 / 空白 / 空容器
       一律沿用原值；布尔 `False` 例外，它是回值。**唯一例外是
       `self_check: {}`** —— 它清掉旧值而不是沿用（C-09；理由与落库形状见
       `_merge_one_point` 的 docstring）。
    3. **模型回的 `source_text` 不满足 C4（不是本章原文的连续子串）时仍然采用**，
       但会被 C4 判出来（重问复检 + 入库 `metadata.rule_flags`）。这是 C-04 的取舍：
       把错的出处丢掉，留下的是一个"正文已换、出处指旧内容"的**不可判**的卡片；
       采用它，至少 `source_text_substring_of_chapter` 这条判据能红。口径与
       `structured.card_rule_issues` 的 C4 同源。
    4. **合并后仍过不了入库门（`reject_reason` 非空）⇒ 这一张回退成原始未修复
       版本**，并记一条 warning。**绝不允许"因为修不好所以被删"**：被判
       "新理解不再产出"的旧卡会连同 `QuizItem` / `ReviewLog` / `ReviewState`
       一起级联删除（`shadow_promotion.promote_shadow_cards` 第 1 步），而
       残卡（例如缺 `source_text`，只剩 `['content','title']`）恰好是入库门
       必拒的形状 ⇒ 一次"修一张卡"就会变成"删掉这张卡和它的复习历史"
       （审计 A-01；真库 `knowledge_cards.content_hash` 非空 3749/3749，
       没有"无指纹宁多勿删"这条缓冲）。
    5. **新增条目**（标题不在原条目里，多见于模型改写了标题）同样要过门，
       过不了就丢弃：它本来也会在入库时被拒，且不影响旧卡的"仍被产出"判定。

    ## 级联删除究竟什么时候发生（写清楚，免得下次把正常行为当 bug）

    转正时删旧卡的唯一判据是"旧卡的 `content_hash` 不在本轮
    `confirmed_hashes` 里"。所以删除**只在"新理解不再产出同名同内容的卡"时发生**：

    - 修好了 / 修不好但回退成原卡 ⇒ 原条目（`title`+`content`）仍在 `points` 里
      ⇒ 指纹仍在 `confirmed_hashes` ⇒ 旧卡保留，复习记录跟着走；
    - 模型**真的改了**标题或正文（且新内容成功入库）⇒ 旧卡被判 stale 删除。
      那是内容寻址的设计，不是本函数的误删 —— 此时新内容已经在库里。

    Returns:
        `{"merged": 覆盖的条数, "added": 新增条数,
        "reverted": 因"合并后仍过不了门"回退成原卡的条数,
        "dropped": 因过不了门被丢弃的**新增**条数,
        "source_flagged": 采用了"不是本章原文子串"的 `source_text` 的条数（C-04：
        采用 + 交给 C4 判，不再静默丢弃）,
        "kept_unfixed": [回退条目的标题]}`（供日志与用例断言）
    """
    stats: Dict[str, Any] = {
        "merged": 0,
        "added": 0,
        "reverted": 0,
        "dropped": 0,
        "source_flagged": 0,
        "kept_unfixed": [],
    }
    for position, chapter_data in enumerate(repaired):
        if not isinstance(chapter_data, dict):
            continue
        target = _match_chapter(chapters_data, chapter_data, batch, position)
        if target is None:
            continue
        new_points = chapter_data.get("points")
        if not isinstance(new_points, list):
            continue
        old_points = target.get("points")
        if not isinstance(old_points, list):
            old_points = []
            target["points"] = old_points
        chapter_text = _chapter_text_for(chapters_data, target, batch)
        by_title = {str((p or {}).get("title") or "").strip(): i for i, p in enumerate(old_points)}
        for point in new_points:
            if not isinstance(point, dict):
                continue
            title = str(point.get("title") or "").strip()
            if title and title in by_title:
                index = by_title[title]
                old_point = old_points[index] if isinstance(old_points[index], dict) else {}
                # C-04：这一条回了一个"不是本章原文子串"的出处吗？
                # 判据与 `_merge_one_point` 同源（`normalize_for_rule` + 子串），
                # 只是这里要**计数**：采用 + 可判 = 有账，静默丢弃 = 没账。
                returned_source = point.get("source_text")
                source_is_bad = _model_returned(returned_source) and not _source_text_is_verbatim(
                    returned_source, chapter_text
                )
                candidate = _merge_one_point(old_point, point, chapter_text)
                reason = _gate_reject_reason(candidate, gate_config)
                if reason:
                    # ★ 修不好 ⇒ 保原卡（原 dict 不替换，指纹与"仍被产出"判定都不变）
                    stats["reverted"] += 1
                    stats["kept_unfixed"].append(title)
                    original_reason = _gate_reject_reason(old_point, gate_config)
                    if original_reason:
                        # 说实话：原条目自己就过不了门，这张卡本轮本来也进不了库。
                        # 不这么写日志的话，运维会以为是"重问把好卡弄坏了"。
                        logger.warning(
                            "抽卡重问结果**不予采用**：标题「%s」合并后仍过不了入库门（%s）⇒ 保留原条目；"
                            "⚠️ 原条目自己也过不了门（%s），这张卡本轮本来就不会入库（不是重问造成的）",
                            title,
                            reason,
                            original_reason,
                        )
                    else:
                        logger.warning(
                            "抽卡重问结果**不予采用**：标题「%s」合并后仍过不了入库门（%s）"
                            " ⇒ 保留原卡未修正（换成残卡会让转正把它连同题目与复习记录级联删除）",
                            title,
                            reason,
                        )
                    continue
                old_points[index] = candidate
                stats["merged"] += 1
                if source_is_bad:
                    stats["source_flagged"] += 1
            else:
                reason = _gate_reject_reason(point, gate_config)
                if reason:
                    stats["dropped"] += 1
                    logger.warning(
                        "抽卡重问结果里的**新增**条目「%s」过不了入库门（%s）⇒ 丢弃（旧卡不受影响）",
                        title or "<无标题>",
                        reason,
                    )
                    continue
                old_points.append(point)
                stats["added"] += 1
                if _model_returned(point.get("source_text")) and not _source_text_is_verbatim(
                    point.get("source_text"), chapter_text
                ):
                    stats["source_flagged"] += 1
    return stats


def _chapter_text_for(
    chapters_data: List[Dict[str, Any]],
    target: Dict[str, Any],
    batch: List[Dict[str, Any]],
) -> str:
    """取某个章节结果对应的**原文**（C4 的比对基准）

    ## 为什么不能只按位置（C-11，2026-11-23）

    `chapters_data` 与 `batch` 同序是 `process_note_understanding` 的**意图**，
    不是**保证**：唯一强制映射的地方是保存循环里的 `if i >= len(batch): break`。
    于是模型少返中间一章时整批错位 ⇒ 合法的出处被拿去和邻章比对 ⇒ 判 False ⇒
    静默沿用旧值（日志还会冤枉模型"出处不是本章原文"）。

    ## 三级取法（顺序即优先级）

    1. **标题唯一 ⇒ 按标题**：`target.chapter_title` 在 `batch` 里**恰好出现一次**
       时按标题取原文 —— 这一档抗"少返一章导致的整批错位"；
    2. **否则按位置**：`target` 在 `chapters_data` 里的下标 `i`，**强制
       `0 <= i < len(batch)`**（越界就是"模型多返了章节"，不能拿邻章顶替）；
    3. **都失败 ⇒ 返回本批全部章节正文的拼接**（并记 WARNING 说明"出处改按
       『任一章节』比对"）。**绝不返回空串**：`_source_text_is_verbatim` 对空原文
       是**无条件放行**（"判不了就别判"），而 `structured.card_rule_issues` 的 C4
       同样在 `chapter` 为空时跳过 ⇒ 空串等于让 C4 静默失效（C4 形同虚设）。

    Returns:
        本章原文；**只有"本批章节正文一个字都没有"** 时才会是空串（此时没有任何
        可比对的文本，调用方与 C4 的口径一致：判不了就别判）。
    """
    # ① 标题唯一 ⇒ 按标题（抗整批错位）
    wanted = str((target or {}).get("chapter_title") or "").strip()
    if wanted:
        same_title = [
            index
            for index, chapter in enumerate(batch or [])
            if str((chapter or {}).get("chapter_title") or "").strip() == wanted
        ]
        if len(same_title) == 1:
            return str(batch[same_title[0]].get("content") or "")
    # ② 位置（强制 0 <= index < len(batch)）
    for index, chapter_data in enumerate(chapters_data or []):
        if chapter_data is target:
            if 0 <= index < len(batch):
                return str(batch[index].get("content") or "")
            break
    # ③ 都失败 ⇒ 全部 batch 正文拼接（绝不因为"位置对不上"就返回空串）
    joined = "\n".join(str((chapter or {}).get("content") or "") for chapter in (batch or []))
    if joined:
        logger.warning(
            "章节原文映射失败（C-11）：目标章节 %r 既无唯一标题、位置也不在本批范围内"
            "（chapters_data=%d 条 / batch=%d 章）⇒ 出处改按『任一章节』比对"
            "（拼接本批全部正文；不返回空串——空原文会让 C4 无条件放行）",
            wanted or "<无标题>",
            len(chapters_data or []),
            len(batch or []),
        )
        return joined
    logger.warning(
        "章节原文映射失败且本批章节正文全为空（C-11）：目标章节 %r 无任何可比对的原文 ⇒ "
        "出处判据无从执行（与 C4 同口径：判不了就别判）",
        wanted or "<无标题>",
    )
    return ""


def _match_chapter(
    chapters_data: List[Dict[str, Any]],
    repaired_chapter: Dict[str, Any],
    batch: List[Dict[str, Any]],
    position: int,
) -> Optional[Dict[str, Any]]:
    """重问结果 → 原章节：**标题唯一才用标题，否则按位置**

    ## 为什么"标题优先"必须加"唯一"这个前提（C-10，2026-11-23）

    真库 `641aac17…` 有 **3 个同名章节 `a) 现象`**，其中一批（连续 3 章）正好
    含重复。按标题匹配的话三章的修复**全部并进第一章**：第 2/3 章保持未修复，
    第 1 章被追加"属于别章"的条目（它们的 `source_text` 不在本章原文里 ⇒
    入库时被 C4 flag）。标题**可重复**，位置唯一 —— 所以标题这一档必须加
    "本批与原结果里都恰好出现一次"这个前提。

    三条路径的顺序：

    1. `chapter_title` 在 `batch` 与 `chapters_data` 里都**恰好出现一次**
       ⇒ 按标题（抗"模型少返一章"造成的整批错位）；
    2. 否则按 `position`（`0 <= position < len(chapters_data)`）；
    3. 都不成立 ⇒ `None`（该条无处可并，调用方跳过）。

    ⚠️ 旧实现在标题命中 `chapters_data` 之后还有一段"先去 `batch` 找标题、
    再回 `chapters_data` 找一遍"的循环 —— 两轮用的是同一个判据，
    第二轮的结果与第一轮完全相同，是**死代码**（C-10 已删）。
    """
    wanted = str(repaired_chapter.get("chapter_title") or "").strip()
    if wanted:
        in_batch = [
            index
            for index, chapter in enumerate(batch or [])
            if str((chapter or {}).get("chapter_title") or "").strip() == wanted
        ]
        in_data = [
            index
            for index, chapter_data in enumerate(chapters_data or [])
            if str((chapter_data or {}).get("chapter_title") or "").strip() == wanted
        ]
        if len(in_batch) == 1 and len(in_data) == 1:
            return chapters_data[in_data[0]]
    if 0 <= position < len(chapters_data or []):
        return chapters_data[position]
    return None


def split_into_chapters(markdown_text: str) -> List[Dict[str, Any]]:
    """
    根据 Markdown 标题层级切分章节

    切分策略：
    - 按 #、##、###、#### 标题切分
    - 没有标题的文本作为"未命名章节"
    - 每个章节保留标题和内容
    - 记录章节在原文中的位置索引
    - 跟踪标题层级路径（hierarchical_path）
    - 合并短章节（内容 < 200 字符）
    - 拆分长章节（内容 > 8000 字符）

    Args:
        markdown_text: Markdown 格式的文本

    Returns:
        List[Dict]: 章节列表，每个包含：
            - chapter_index: 章节索引（从0开始）
            - chapter_title: 章节标题
            - content: 章节内容（不含标题行）
            - level: 标题层级（1-4，0表示未命名章节）
            - hierarchical_path: 标题层级路径（如 "一级 > 二级 > 三级"）
    """
    if not markdown_text or not markdown_text.strip():
        return []

    lines = markdown_text.split("\n")
    chapters: List[Dict[str, Any]] = []
    heading_stack: List[Tuple[int, str]] = []  # [(level, title), ...]
    current_chapter: Optional[Dict[str, Any]] = None
    unnamed_index = 0

    # 匹配 Markdown 标题行（# 到 ####）
    heading_pattern = re.compile(r"^(#{1,4})\s+(.+)$")

    for line in lines:
        match = heading_pattern.match(line)
        if match:
            # 遇到标题，保存上一个章节并开始新章节
            if current_chapter and current_chapter["content"].strip():
                chapters.append(current_chapter)

            level = len(match.group(1))
            title = match.group(2).strip()

            # 更新标题栈：弹出同级或更深层的标题
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, title))
            hierarchical_path = " > ".join(h[1] for h in heading_stack)

            current_chapter = {
                "chapter_index": len(chapters),
                "chapter_title": title,
                "content": "",
                "level": level,
                "hierarchical_path": hierarchical_path,
            }
        else:
            # 非标题行，追加到当前章节
            if current_chapter is None:
                # 标题前的文本，归入未命名章节
                chapter_title = f"未命名章节_{unnamed_index}"
                heading_stack_copy = heading_stack.copy()
                heading_stack_copy.append((0, chapter_title))
                hierarchical_path = " > ".join(h[1] for h in heading_stack_copy)
                current_chapter = {
                    "chapter_index": 0,
                    "chapter_title": chapter_title,
                    "content": "",
                    "level": 0,
                    "hierarchical_path": hierarchical_path,
                }
                unnamed_index += 1
            current_chapter["content"] += line + "\n"

    # 保存最后一个章节
    if current_chapter and current_chapter["content"].strip():
        chapters.append(current_chapter)

    # 重新编号
    for i, chapter in enumerate(chapters):
        chapter["chapter_index"] = i

    # 如果没有切分出任何章节，将整个文本作为一个章节
    if not chapters and markdown_text.strip():
        chapters.append(
            {
                "chapter_index": 0,
                "chapter_title": "全文",
                "content": markdown_text,
                "level": 0,
                "hierarchical_path": "全文",
            }
        )

    # 合并短章节：**只合并"未命名"的散落文本**，不合并有自己标题的章节。
    #
    # 旧规则是"内容 < 200 字符就并入前一个章节"，不看该章节是否带标题。
    # 后果：文档里两个短小节（例如只有两行的 3.1 与 3.2）会被并成一章，
    # 于是 3.1 的摘要与知识点全部挂到 3.2 名下 —— 而 summary 会被写进
    # **该章节的每一张卡片**（见 card_intake_service.save_cards_idempotent），
    # 错误因此沿
    # 卡片 → 题目 → 复习记录整条链路传播，且日志上看不出异常。
    # 标题是作者给出的结构信息，比 200 字符阈值更可信，必须尊重。
    merged: List[Dict[str, Any]] = []
    for chapter in chapters:
        is_unnamed = chapter.get("level") == 0 or str(chapter.get("chapter_title", "")).startswith("未命名章节")
        if merged and is_unnamed and len(chapter["content"].strip()) < 200:
            # 无标题的零散文本并入前一章节
            merged[-1]["content"] += "\n\n" + chapter["content"]
        else:
            merged.append(chapter)

    # 合并后重新编号
    for i, chapter in enumerate(merged):
        chapter["chapter_index"] = i
    chapters = merged

    # 拆分长章节（内容 > 8000 字符）
    # 改用"结构感知分段"——按 Markdown 块（标题/段落/列表/表格/代码块/引用）切分，
    # 单个块超限时在安全边界内拆（表格按行、列表按项、段落按句），
    # 未消费尾部自动续接到下一段，避免从句子/表格行/代码块中间截断造成上下文断裂，见 docs/decisions.md#F-34。
    from ..services.markdown_segmenter import make_segments, split_markdown_blocks

    result: List[Dict[str, Any]] = []
    for chapter in chapters:
        if len(chapter["content"]) > 8000:
            blocks = split_markdown_blocks(chapter["content"])
            sub_parts = make_segments(blocks, 8000)
            for idx, part in enumerate(sub_parts):
                suffix = f" (续{idx + 1})" if len(sub_parts) > 1 else ""
                result.append(
                    {
                        "chapter_index": len(result),
                        "chapter_title": chapter["chapter_title"] + suffix,
                        "content": part,
                        "level": chapter["level"],
                        "hierarchical_path": chapter["hierarchical_path"] + suffix,
                    }
                )
        else:
            chapter["chapter_index"] = len(result)
            result.append(chapter)

    return result


async def generate_chapter_summary(
    chapter: Dict[str, Any],
    llm_service: LLMService,
) -> str:
    """
    生成章节摘要

    Args:
        chapter: 章节字典，包含 chapter_title 和 content
        llm_service: LLM 服务实例

    Returns:
        str: 章节摘要文本
    """
    try:
        summary = await llm_service.summarize_chapter(
            chapter["chapter_title"],
            chapter["content"],
        )
        return summary
    except Exception as e:
        logger.error(f"生成章节摘要失败 (chapter={chapter['chapter_title']}): {e}")
        return f"摘要生成失败: {str(e)}"


async def extract_knowledge_points_from_chapter(
    chapter: Dict[str, Any],
    llm_service: LLMService,
) -> List[Dict[str, Any]]:
    """
    从章节中提取知识点

    Args:
        chapter: 章节字典，包含 chapter_title 和 content
        llm_service: LLM 服务实例

    Returns:
        List[Dict]: 知识点列表
    """
    try:
        points = await llm_service.extract_knowledge_points(
            chapter["chapter_title"],
            chapter["content"],
        )
        return points
    except Exception as e:
        logger.error(f"提取知识点失败 (chapter={chapter['chapter_title']}): {e}")
        return []


async def save_knowledge_cards(
    db: AsyncSession,
    user_id: str,
    note_id: str,
    chapter: Dict[str, Any],
    summary: str,
    knowledge_points: List[Dict[str, Any]],
    *,
    already_created: int = 0,
    prompt_version: Optional[str] = None,
    config=None,
    shadow: bool = False,
) -> "SaveOutcome":
    """
    将知识点存入数据库（阶段 4.8/4.9：质量门 + 内容寻址去重）

    ⚠️ 改造前这里是**无条件插入** —— "重新理解这篇笔记"按一次，卡片就翻一倍
    （症状 A-10），而重复卡片会进复习队列与知识图谱。

    现在返回 `SaveOutcome`（新建 / 复用 / 被拒 / 截断四个计数），
    而不是只返回新建的卡片：重跑一次理解时，正确答案通常是
    "复用 50、新增 0"，只报新建数会让人以为抽取出错了。
    判据与设计理由见 `card_intake_service` 的模块说明。

    `prompt_version`（阶段 4.6）由调用方给出：它知道自己是走
    "理解会话"还是"联合分析会话"，而这一层只负责写库。
    """
    from .card_intake_service import save_cards_idempotent

    return await save_cards_idempotent(
        db,
        user_id,
        note_id,
        chapter,
        summary,
        knowledge_points,
        already_created=already_created,
        prompt_version=prompt_version,
        config=config,
        shadow=shadow,
    )


def _parsed_payload(payload: Dict[str, Any], *, truncated: bool) -> Dict[str, Any]:
    """解析结果 + 截断标记（P0-B）

    **只在截断时加键**：其余形状一字不变，这样
    `test_fixes::test_parse_understanding_response_robust` 那些"截断到无法抢救 ⇒
    返回空结构"的用例、以及 `prompts` 评测脚本（`tests/prompteval/runner.py:137`）
    看到的旧形状完全不受影响。调用方必须用 `parsed.get("partial")` 读它 ——
    "没有这个键"与"这个键是 False"语义相同（都是"响应完整"）。

    为什么不叫 `truncated`：`last_truncated`（`ConversationSession` 上那个）说的是
    "网关按 max_tokens 截断了输出"，而这里的 `partial` 说的是"**解析层**只抢救出了
    前缀"—— 两者可以同时为真，但不是同一个量。名字不同才不会有人把它们接错。
    """
    if truncated:
        payload["partial"] = True
    return payload


def _record_parse_status(info: Optional[Dict[str, Any]], parse_info: Optional[Dict[str, Any]]) -> None:
    """把解析判决抄进调用方的出参（`info=None` ⇒ 什么也不做）

    ## 为什么要 `clear()` 再 `update()`

    重试路径会对**同一个** `info` 调用本函数两次（第一次 → 重试）。语义必须是
    **最后一次覆盖前一次**：第一次 `status="failed"`、重试 `status="ok"` ⇒ 判决是
    ok（这一批其实拿到了完整结果），反过来也是。只 `update()` 不 `clear()` 的话，
    第一次的 `detail` 会与新 `status` 混在一起，读日志的人会看到
    "ok + unparseable: …" 这种自相矛盾的一行。
    """
    if info is None:
        return
    info.clear()
    info.update(dict(parse_info or {}))


def _parse_understanding_response(response: str, info: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    解析理解管道的 JSON 响应

    支持两种格式：
    1. 多章节格式（新版）：{"chapters": [{"chapter_title": "...", "summary": "...", "points": [...]}, ...]}
    2. 单章节格式（兼容旧版）：{"summary": "...", "points": [{...}, ...]}

    容错（JSON 截断修复）：
    - 剥离 LLM 偶尔添加的 markdown 代码块包裹（```json ... ```）
    - 正则提取 JSON 对象
    - 检测"疑似截断"（响应以未闭合的 { 开头且无配对 }），记录明确告警
      （此前 max_tokens=4096 时响应被硬截断，json.loads 失败导致整批章节 0 知识点）

    ## P0-B（2026-11-25）：截断抢救的产物**必须自己承认是半成品**

    截断抢救（`parse_json_tolerant` 第三级）会把"缺几个闭合括号"的前缀补成合法 JSON
    并返回**部分数据**，`status="partial"`。改前这个信号只写了一条 WARNING
    （本文件 `:889-893`），调用方拿到的 dict 与"完整响应"**完全无法区分** ⇒
    响应里没出现的章节被当成"新理解不再产出它们" ⇒ 转正把它们的旧卡连同
    `QuizItem` / `ReviewLog` / `ReviewState` 一起级联删掉（真库复现：4 章响应截断到
    62%，第 3、4 章静默消失）。

    现在截断时返回的 dict 里多一个 `"partial": True`，由
    `process_note_understanding` 接成账本事件（见该函数的「截断守卫」）。

    ## 决定二（2026-11-26）：`status == "failed"` 是同一个洞的**第三个入口**

    完全不可抢救时 `parse_json_tolerant` 返回 `(None, {"status": "failed"})`，
    本函数于是返回 `{"summary": "", "points": []}` —— 调用方**只看到"这批什么都没
    抽出来"**，与"模型确实认为这些章节没知识点"逐字不可区分 ⇒ 整批章节的旧卡照旧
    判 stale 删。`test_fixes.py:535` 又**逐字断言**了这个形状
    （`assert r2 == {"summary": "", "points": []}`），所以信号**不能**塞进返回值。

    ⇒ 用**出参**（`info`）带出判决，返回值一个字不改：

    | 调用方式 | 返回 dict | 判决 |
    |---|---|---|
    | `_parse_understanding_response(text)`（既有调用方/用例） | 与改造前**逐字相同** | 拿不到判决（不需要） |
    | `_parse_understanding_response(text, info)` | 与改造前**逐字相同** | `info` 被填成 `{"status": ..., "detail": ...}` |

    为什么是出参而不是"给 dict 加一个键"或"dict 子类带属性"：

    - 加键 ⇒ `test_fixes.py:535` 的 `==` 直接红（那条断言不许改）；
    - dict 子类带属性 ⇒ `==` 仍然绿，但**绿的原因**是"`dict.__eq__` 不看属性"，
      而 JSON 序列化会把属性丢掉 ⇒ 下一个人看不出这层耦合；
    - 出参 ⇒ 信号在**调用点**可见，而且"没有 info 就什么也不发生"这件事是显式的。

    Args:
        response: LLM 返回的原始文本
        info: 可选**出参**。非 None 时被清空并填入 `parse_json_tolerant` 的判决
            （`{"status": "ok" | "ok_with_tail" | "partial" | "failed" | "empty",
            "detail": str}`）。**最后一次调用覆盖前一次** —— 重试路径要的正是这个
            语义（第一次失败、重试成功 ⇒ 判决是 ok，不许按失败处理）。

    Returns:
        Dict: 格式一 {"chapters": [{"chapter_title": str, "summary": str, "points": list}]}
              格式二 {"summary": str, "points": list}
              **截断时**上述任一形状再带 `"partial": True`

              ⚠️ 这个形状**不随 `info` 变化** —— 传不传出参，返回的 dict 逐字节相同。
              这是本函数对 `test_fixes.py:535` 那条逐字断言的硬承诺。
    """
    if not response or not response.strip():
        logger.warning("理解响应为空")
        # 空响应**没有**走 `parse_json_tolerant`（它自己也会给 empty），
        # 但那条路只有进了函数才有 —— 这里必须显式给判决，否则
        # "网关吐了空串"在调用方看起来是"解析成功、只是没有内容"。
        _record_parse_status(info, {"status": "empty", "detail": "empty response"})
        return {"summary": "", "points": []}

    # 解析升级为健壮 JSON 解析（围栏剥离 + 尾缀杂文 + 截断抢救），
    # 即使输出被 max_tokens 截断也能抢救出已生成完整的章节/知识点，而非整批丢弃，见 docs/decisions.md#F-33。
    from ..services.llm_service import parse_json_tolerant

    result, parse_info = parse_json_tolerant(response)
    _record_parse_status(info, parse_info)
    truncated = parse_info.get("status") == "partial"
    if truncated:
        # 截断抢救：记录实际抢救出的内容规模，供排查
        recovered = parse_info.get("detail", "")
        logger.warning(f"理解响应 JSON 被截断，已完成部分数据抢救: {recovered} | head={response[:120]!r}")
    elif result is None:
        logger.warning(f"理解响应 JSON 解析失败: {response[:200]!r}")
        return _parsed_payload({"summary": "", "points": []}, truncated=False)

    if not isinstance(result, dict):
        # 兼容 LLM 直接返回数组（知识点列表）
        if isinstance(result, list):
            return _parsed_payload({"summary": "", "points": result}, truncated=truncated)
        logger.warning("理解响应 JSON 不是对象或数组")
        return _parsed_payload({"summary": "", "points": []}, truncated=truncated)

    # 新版多章节格式
    chapters = result.get("chapters")
    if isinstance(chapters, list) and len(chapters) > 0:
        return _parsed_payload({"chapters": chapters}, truncated=truncated)

    # 旧版单章节格式（兼容）
    summary = result.get("summary", "")
    if not isinstance(summary, str):
        summary = str(summary)

    points = []
    for key in ["points", "knowledge_points", "items", "data"]:
        if key in result and isinstance(result[key], list):
            points = result[key]
            break
    else:
        for v in result.values():
            if isinstance(v, list) and len(v) > 0 and isinstance(v[0], dict):
                points = v
                break

    return _parsed_payload({"summary": summary, "points": points}, truncated=truncated)


def _chapters_to_protect_after_truncation(
    batch: List[Dict[str, Any]],
    chapters_data: List[Dict[str, Any]],
    *,
    single_chapter_shape: bool,
) -> tuple:
    """截断抢救后：哪几章"没有完整结果"（P0-B 的粒度判据）

    ## 为什么"抢救出的章节"是可信的，而后面的章节不是

    `_salvage_json_prefix`（`services/llm/json_parse.py:37-100`）只在**响应里真实存在的**
    `}` / `]` 处切开，并把栈深度 ≤ 2 的闭合点当作候选（对 `{"chapters": [...]}` 来说，
    深 2 = 刚好一个章节对象收尾）。所以：

    - 抢救**返回**的每个章节对象都是 **JSON 完整**的 → 它这一章的产出是可信证据；
    - 响应**没生成到**的章节（截断点在它们之前）在数据里**根本不存在** →
      "没拿到" ≠ "新理解不再产出它们的内容"。

    改前这两件事在调用方无法区分 ⇒ 前缀之外的章节被判 stale ⇒ 旧卡连同题目与复习
    记录一起删（真库复现：4 章响应截断到 62%，第 3、4 章静默消失）。

    ## 粒度：**只保护没有完整结果的章节**，不是整批跳过

    | 方案 | 后果 |
    |---|---|
    | 整体跳过（一个批次截断 ⇒ 本轮所有旧卡都不判 stale） | 30 章的笔记里有一批截断 ⇒ **全部**章节的过期卡都留着；下一轮仍截断就永远不收敛 |
    | **只保护没有完整结果的章节**（本实现） | 收到的章节照常按指纹判 stale（那是**真证据**），没收到的章节不判 |

    反向约束：`status == "complete"` 时**这条守卫完全不触发** ⇒ 内容真的变了的旧卡
    照旧被删（`tests/test_understanding_service_card_rules.py` 的
    `TestP0BTruncatedResponseKeepsHistory::test_complete_response_still_deletes_changed_cards`
    与 `::test_partial_still_deletes_cards_of_fully_received_chapter` 是两条反向护栏）。

    ## 这个函数**只**管截断（`partial`）

    决定二（2026-11-26）的"整批完全不可解析"（`status in _UNUSABLE_PARSE_STATUSES`）
    是另一个入口：它没有"哪几章被抢救出来"这个问题（一章都没有），所以
    `process_note_understanding` 直接 `untrusted = list(batch)`，**不**进本函数。
    把那种情况硬塞进来（传 `single_chapter_shape=True`）会得到
    `unreported = batch[1:]` —— 第 1 章会被主循环写一条"摘要为空"的假账。

    ## 旧版单章节格式（兼容分支）为什么整批都保护

    那一支把抢救出的 `points` 塞进 `batch[0]`（`process_note_understanding` 的
    `if not chapters_data` 回退）。截断点是按**知识点对象**切的（深 3+），
    "拿到几个 `points`"不等于"这一章的产出已经完整"—— 谁被截掉无从判断，
    所以整批按"没有完整结果"处理（宁多勿删）。

    Args:
        batch: 本批送进提示词的章节（`split_into_chapters` 的产物）
        chapters_data: 解析出来的章节结果（**已**做过单章节回退）
        single_chapter_shape: 解析结果里有没有 `chapters` 键

    Returns:
        `(untrusted, unreported)`：两个 `batch` 里的章节 dict 列表。
        `untrusted` = 没有完整结果的章节（它们的旧卡**不许**判 stale）；
        `unreported` = 连摘要都没有的章节（要给 `chapter_summaries` 补一条，
        否则"第 3、4 章静默消失"在返回值里也看不见）。两者只差一个元素：
        单章节格式下 `batch[0]` 的摘要由主循环写，其余章节则两条都缺。
    """
    if single_chapter_shape:
        return list(batch), list(batch[1:])
    covered = min(len(chapters_data), len(batch))
    missing = list(batch[covered:])
    return missing, list(missing)


async def _protect_untrusted_chapters(
    db: AsyncSession,
    user_id: str,
    note_id: str,
    untrusted: List[Dict[str, Any]],
) -> tuple:
    """把"没有完整结果"的章节里那些旧卡指纹捞出来（转正判据的**输入侧**）

    ## 为什么抽成函数（决定二，2026-11-26）

    两个入口要做**逐字相同**的三件事：`parse_json_tolerant` 判决涉及"整批没有
    可用结果"（`status in _UNUSABLE_PARSE_STATUSES`）与"截断只抢救出前缀"
    （`status == "partial"`）。两处各写一遍的话，下一个人改其中一处（例如漏掉
    `user_id` 参数）就会让两条入口的保护强度不一样，而日志里两边都说自己做了。

    ⚠️ 它**不改删除判据**：`promote_shadow_cards` 的判据仍是"旧卡指纹在不在
    `confirmed_hashes` 里"，本函数只决定"谁被算作仍然被产出"
    （与 `_keep_old_cards_for_gate_rejected` / `_keep_old_cards_for_truncated` 同一做法，
    见 `card_intake_service.protect_old_cards_of_missing_chapters` 的说明）。

    Args:
        db: 数据库会话（函数内只读）
        user_id: 用户 ID（与旧卡查询同口径，防跨用户同名章误保）
        note_id: 笔记 ID
        untrusted: **没有完整结果**的章节（`batch` 里的原 dict）

    Returns:
        `(protected_hashes, chapter_titles)` —— 前者要并进本轮 `confirmed_hashes`，
        后者进返回值/日志（"哪几章被保护"必须能回答）
    """
    from .card_intake_service import protect_old_cards_of_missing_chapters

    titles = [str(chapter["chapter_title"]) for chapter in untrusted]
    protected = await protect_old_cards_of_missing_chapters(db, user_id, note_id, titles)
    return protected, titles


def _chapter_point_cap(chapter_chars: int) -> int:
    """本章的知识点**名额**：`min(15, ceil(章节正文字数 / 300))`
    ## 为什么这个数要**算好塞进 prompt**（S3，2026-11-24）

    B4 把上限公式写进了提示词（「每个章节最多提取 min(15, ceil(正文字数 ÷ 300)) 个」），
    但那是**要模型自己做算术**，而且它看不到"正文字数"这个量 —— 实测结果：
    pv=2 的上限遵守率 90.8%，而 S3 把卡写厚之后掉到 **50%–62%**（`_agenttmp/_s3_diag/run3.log`）：
    模型为了让每张卡都 ≥130 字，把一个 220 字的章节切成 3 张（名额只有 1）。

    所以这里把**已经算好的数**放进章节标题行（`（本章正文字数 N，最多 K 个知识点）`）：
    模型不再需要估算，提示词里的公式与代码就成了同一个数。

    ⚠️ 与 `prompts.UNDERSTANDING_SYSTEM_PROMPT` 的公式**必须同源**：改一边就要改另一边，
    `tests/test_understanding_service_card_rules.py::TestBatchHeaderCarriesTheCap` 钉住。

    `chapter_chars <= 0`（空章节，理论上进不来）返回 0：不臆造一个下限。
    """
    chars = int(chapter_chars)
    if chars <= 0:
        return 0
    return min(15, -(-chars // 300))  # 向上取整（整数除法）


async def process_note_understanding(
    db: AsyncSession,
    note_id: str,
    user_id: str,
    markdown_content: str,
    *,
    max_new_cards_per_run: Optional[int] = None,
    progress_cb=None,
    shadow: bool = False,
) -> Dict[str, Any]:
    """
    处理笔记的完整理解流程（多轮对话 + 批次处理模式）

    使用 ConversationSession 在同一对话窗口内分批处理章节，
    LLM 可以参考之前已提取的知识点，避免重复提取。

    每 3 个章节合并为一次 API 请求，从原来的 N 次降为 ceil(N/3) 次。

    流程：
    1. 切分章节
    2. 创建多轮对话会话
    3. 将章节每 3 个一组，在同一窗口中追问合并的章节内容
    4. 解析返回的多章节 JSON，分别存入数据库

    Args:
        db: 数据库会话
        note_id: 笔记 ID
        user_id: 用户 ID
        markdown_content: 清洗后的 Markdown 内容
        max_new_cards_per_run: 本次理解允许新建的卡片上限（None 用配置默认）
        progress_cb: 可选异步回调 (progress, stage_msg) → Awaitable。
            2026-11 审计 01-M8：每完成一个章节批次就上报真实进度
            （0.1 + 0.65 × 已完成批次数/总批数），成功与失败的批次都推进
            —— 失败批次也算"过了一遍"，进度绝不倒退。任务侧用它接
            report_task_progress，长文档的心跳由此持续刷新。

    Returns:
        Dict: 处理结果，包含章节摘要和知识点统计
    """
    llm_service = LLMService()
    from .card_intake_service import GateConfig

    gate_config = GateConfig.from_settings()
    if max_new_cards_per_run is not None:
        gate_config.max_new_cards_per_run = int(max_new_cards_per_run)

    # 1. 切分章节
    chapters = split_into_chapters(markdown_content)
    logger.info(f"笔记 {note_id} 切分为 {len(chapters)} 个章节")

    # 2. 创建多轮对话会话（所有批次共用同一窗口）
    session = llm_service.create_understanding_session()

    total_cards = 0
    reused_cards = 0
    truncated_cards = 0
    rejected_cards: List[tuple] = []
    chapter_summaries = []
    batch_size = 3
    # C4（2026-11-20）：跨章节累计所有批次确认的内容指纹
    # （复用的老卡 + 新建的影子卡），转正函数据此判定哪些旧卡该删
    all_confirmed_hashes: set = set()
    #: P0-B（2026-11-25）：被截断的 **响应** 批次（`parsed["partial"]`）。
    #: 与 `dropped_chars` / `extra_chapters_dropped` 一样是"代码侧丢了东西"的账，
    #: 但它的后果不在本轮返回值里，而在**转正的 stale 判据**上 —— 所以它同时
    #: 有两条留痕：下面三个计数 + 一条把"保住了几张旧卡"写清 WARNING。
    partial_batches = 0
    partial_protected_cards = 0
    partial_chapter_titles: List[str] = []
    #: ★ 决定二（2026-11-26）：**整批**完全不可解析的批次数（`status in
    #: (_UNUSABLE_PARSE_STATUSES)`）。与上面三个是**兄弟**，不是同一个计数器：
    #: 那条说"响应只生成了一半"，这条说"响应一个字都没解析出来"——
    #: 两者的粒度不同（章级 vs 批级），混在一起会让人以为截断守卫改成了整批跳过。
    parse_failed_batches = 0
    parse_failed_protected_cards = 0
    parse_failed_chapter_titles: List[str] = []

    # 3. 将章节每 batch_size 个一组，合并发送
    # 长文件审计：如实统计被丢弃的字符与章节（原实现只把剩余量写进日志，等于静默丢弃）
    dropped_chars = 0
    dropped_chapters: set[str] = set()
    #: C-11（2026-11-23）：模型**多返**的章节数（`len(chapters_data) > len(batch)`）。
    #: 那些结果没有章节可落、只能丢弃 —— 以前是静默 `break`，现在计数 + warning，
    #: 并在本轮结束时汇总（否则"卡比预期少"与"模型没抽到"无法区分）。
    extra_chapters_dropped = 0

    for batch_start in range(0, len(chapters), batch_size):
        batch = chapters[batch_start : batch_start + batch_size]

        # 构建合并的章节内容
        combined_content = ""
        for chapter in batch:
            chapter_title = chapter["chapter_title"]
            chapter_content = chapter["content"]
            max_content = 8000
            if len(chapter_content) > max_content:
                # 防御性截断：按块边界，不切破段落/表格/代码块。
                #
                # ⚠️ 2026-11-18 长文件审计：这里原来说"剩余部分按块顺延"——
                # **那是假的**：`_rest` 只进了日志，全仓没有任何消费方。
                # 500 页文档会静默丢掉大量内容，用户只看到一条 warning 和"理解完成"。
                # 现在改为**如实丢弃并计数**（`dropped_chars`），由上层汇报给用户。
                from ..services.markdown_segmenter import truncate_to_complete_blocks

                _prefix, _rest = truncate_to_complete_blocks(chapter_content, max_content)
                if not _prefix and _rest:
                    from ..services.markdown_segmenter import split_oversized_block

                    _chunks = split_oversized_block(chapter_content, max_content)
                    _prefix = _chunks[0] if _chunks else chapter_content[:max_content]
                    _rest = chapter_content[len(_prefix) :]
                # 探针实测过的坑：`truncate_to_complete_blocks` 可能返回满额 prefix，
                # 此时 `_rest` 为空但内容**并没有被截断**——不要在这种情况记"丢弃"。
                if len(_prefix) > max_content:
                    # 单块本身超限且无法按块边界切开：如实记录"整块送入"，
                    # 因为再切就会切破表格/代码块。
                    logger.info(
                        "章节 %r 含超长原子块（%d 字），整块送入提示词（不切，避免破坏表格/代码）",
                        chapter_title,
                        len(_prefix),
                    )
                    _rest = ""
                chapter_content = _prefix
                if _rest:
                    dropped_chars += len(_rest)
                    dropped_chapters.add(chapter_title)
                    logger.warning(
                        "章节 %r 超出单批上限 %d 字：**已丢弃 %d 字**（不再声称“顺延”）",
                        chapter_title,
                        max_content,
                        len(_rest),
                    )
            combined_content += (
                f"--- 章节 {batch_start // batch_size + 1}.{batch.index(chapter) + 1}: {chapter_title}"
                f"（本章正文字数 {len(chapter_content)}，最多 {_chapter_point_cap(len(chapter_content))} 个知识点）---\n"
                f"{chapter_content}\n\n"
            )

        try:
            # ★ 决定二（2026-11-26）：`parse_info` 是 `_parse_understanding_response`
            # 的**出参**（判决不塞进返回值 —— `test_fixes.py:535` 逐字断言那个形状）。
            # 重试会覆盖它，所以这里读到的**永远是最后一次尝试**的判决。
            parse_info: Dict[str, Any] = {}
            response = await session.ask(combined_content)
            parsed = _parse_understanding_response(response, parse_info)

            # JSON 截断/解析失败时重试一次（重试时提大 max_tokens——
            # 网关按 max_tokens 精确截断（finish_reason=length），提大即可拿全；
            # 重试后仍为空则接受该批为空，避免无限重试），见 docs/decisions.md#F-33。
            if not parsed.get("chapters") and not parsed.get("summary"):
                from ..config import get_settings as _get_settings

                _sf = _get_settings()
                _cur = getattr(session, "_max_tokens", 0) or _sf.llm_json_max_tokens
                escalated = min(max(_cur * 2, _sf.llm_json_max_tokens), _sf.llm_json_max_tokens_ceiling)
                logger.warning(
                    f"笔记 {note_id} 批次 {batch_start // batch_size + 1} "
                    f"解析为空（截断={getattr(session, 'last_truncated', False)}），"
                    f"重试一次并放大 max_tokens={escalated} (对话轮次={session.turn_count})"
                )
                response = await session.ask(combined_content, max_tokens=escalated)
                parsed = _parse_understanding_response(response, parse_info)

            # ★ 决定二（2026-11-26）：**整批**没有可用结果（`failed` / `empty`）
            #
            # 与 P0-B（截断）是同一个洞的第三个入口，但**粒度不同**：
            # `partial` 只丢"响应没生成到的那几章"（章级，见下一个分支）；
            # `failed`/`empty` 是"整批一个字都没拿到" ⇒ 这一批**所有**章节都没有结果，
            # 它们的旧卡都不许判 stale。改前这里拿到的是 `{"summary":"","points":[]}`，
            # 与"模型认为这些章节没知识点"逐字不可区分 ⇒ 整批旧卡照旧被判 stale 删。
            parse_failed = str(parse_info.get("status") or "") in _UNUSABLE_PARSE_STATUSES

            # 解析多章节或单章节响应
            chapters_data = parsed.get("chapters", [])
            #: 旧版单章节格式（响应里没有 `chapters` 键）。截断守卫要用它区分粒度：
            #: 那一支的 `points` 可能只是本章的一部分，见 `_chapters_to_protect_after_truncation`。
            single_chapter_shape = not chapters_data
            if parse_failed:
                # ★ 关键：**不许**走下面的单章节回退。
                #
                # 那个回退会把 `{"summary": "", "points": []}` 包装成
                # "`batch[0]` 有结果（摘要为空、0 个知识点）" —— 一个没拿到任何东西的
                # 批次于是留下一条"第 1 章处理完了、只是没抽出卡"的账，而第 2..N 章
                # 连账都没有。清空 `chapters_data` 让主循环一次都不跑，再把整批交给
                # 下面的 `unreported_chapters` 逐章写明"响应无法解析"。
                chapters_data = []
                single_chapter_shape = False
            elif single_chapter_shape:
                # 兼容旧版单章节格式
                chapters_data = [
                    {
                        "chapter_title": batch[0]["chapter_title"],
                        "summary": parsed.get("summary", ""),
                        "points": parsed.get("points", []),
                    }
                ]

            # B4（2026-11-22）：可判规则（C1/C4）违规 ⇒ **定向重问一轮**，只重问违规的那几条。
            #
            # 位置很关键：必须在"入库"之前。入库门只 flag 不拒（门槛的级联代价见
            # `card_intake_service.reject_reason`），所以真正能"修好卡片"的动作只有
            # 这一次重问 —— 放在入库之后就成了"先记脏数据再问"。
            #
            # A-01（2026-11-22）：必须把**真正入库用的同一个** `gate_config` 传下去 ——
            # 重问的合并结果要在这里先过一次门，过不了就回退成原卡（见
            # `_merge_repaired_points`）。两边用不同配置会出现"这里过了、入库被拒"
            # 的同卡两判，而那正是级联删除的入口。
            try:
                await repair_card_rule_violations(session, batch, chapters_data, gate_config=gate_config)
            except Exception as exc:  # noqa: BLE001 - 重问是增量动作，失败不改主流程结果
                logger.warning("笔记 %s 抽卡规则重问异常（不影响入库）: %s", note_id[:8], exc)

            # 为批次中的每个章节分配结果
            #
            # C-11（2026-11-23）：`chapters_data` 比 `batch` 长 = 模型多返了章节。
            # 多出来的结果**没有章节可落**（不是"按位置就近"，更不是"并进最后一章"），
            # 旧实现的 `break` 把它们**静默丢弃** —— 运维只看到"卡比预期少几张"，
            # 与"模型没抽到"无法区分。现在计数 + 一条带标题的 warning。
            extra_chapters = 0
            if len(chapters_data) > len(batch):
                extra_chapters = len(chapters_data) - len(batch)
                extra_chapters_dropped += extra_chapters
                logger.warning(
                    "笔记 %s 本次响应返回 %d 个章节，本批只有 %d 章 ⇒ 多出的 %d 个结果"
                    "**被丢弃**（它们的知识点不会入库；多返的章节标题: %s）",
                    note_id[:8],
                    len(chapters_data),
                    len(batch),
                    extra_chapters,
                    [
                        str((chapter_data or {}).get("chapter_title") or "<无标题>")
                        for chapter_data in chapters_data[len(batch) :]
                    ],
                )
            # ★ P0-B（2026-11-25）：截断抢救出的"半个 JSON"**不许**用来判 stale
            #
            # `parse_json_tolerant` 的第三级容错会把缺闭合括号的响应补成合法 JSON，
            # 返回**前缀**并标 `status="partial"`，而 `_parse_understanding_response`
            # 现在把这个信号带成 `parsed["partial"]`。前缀里的章节是 **JSON 完整**的
            # （抢救只在真实的 `}`/`]` 处切开），**后面的章节在响应里根本没生成** ——
            # 于是它们的卡指纹进不了 `hashes_confirmed` ⇒ 影子转正判它们 stale ⇒
            # 旧卡连同 `QuizItem` / `ReviewLog` / `ReviewState` 一起删。
            #
            # 真库复现（2026-11-25 审计）：4 章响应截断到 62% ⇒ 抢救出 2 章 ⇒
            # 第 3、4 章**静默消失**。唯一现存的截断兜底
            # `card_intake_service._keep_old_cards_for_truncated` 触发条件是
            # `max_new_cards_per_run` 超限，与"JSON 被截断"不是同一件事。
            #
            # 修法：把"这一批被截断"提升成**账本事件**（与 C-05 的门拒同级），
            # **判据一个字不改** —— 改的是喂给判据的输入：没有完整结果的章节里
            # 那些旧卡的指纹，在这里计入 `all_confirmed_hashes`（"宁多勿删"）。
            # 这与 `_keep_old_cards_for_gate_rejected` / `_keep_old_cards_for_truncated`
            # 落在"判据的输入侧"是同一个做法（见 `card_intake_service` 模块说明）。
            #
            # ⚠️ 粒度是"**只保护没有完整结果的章节**"，不是整体跳过 —— 收到完整
            # 结果的章节照常按指纹判 stale（那是真证据）。理由与反向约束见
            # `_chapters_to_protect_after_truncation` 的 docstring。
            unreported_chapters: List[Dict[str, Any]] = []
            #: 给 `unreported_chapters` 里那几条摘要用的原因（决定二：两个入口文案不同）
            unreported_reason = "本轮响应被截断：该章结果没有完整拿到（截断抢救只覆盖响应前缀）"
            if parse_failed:
                # ★ 决定二（2026-11-26）：整批不可抢救 ⇒ **整批**章节都没有结果。
                #
                # 这不是"整体跳过"那种反模式（那个被否决过，见 `_chapters_to_protect_after_truncation`
                # 的表）：这里的**整批**是客观事实 —— 这一批送进去的每一章都在同一个
                # 响应里，响应一个字都解析不出来。而截断只丢响应后半段，所以那一支仍按章判。
                parse_failed_batches += 1
                untrusted = list(batch)
                unreported_chapters = list(batch)
                unreported_reason = (
                    "本轮响应无法解析（JSON 完全不可抢救，已被重试一次）：该章结果没有拿到（旧卡本轮**不判** stale）"
                )
                protected_hashes, untrusted_titles = await _protect_untrusted_chapters(db, user_id, note_id, untrusted)
                all_confirmed_hashes |= protected_hashes
                parse_failed_protected_cards += len(protected_hashes)
                parse_failed_chapter_titles.extend(untrusted_titles)
                logger.warning(
                    "笔记 %s 批次 %d 的响应**完全无法解析**（status=%s，已重试一次）：本批 %d 章"
                    "（%s）全部没有结果。已把它们名下 %d 张旧卡的指纹计入 confirmed ⇒ 转正不判"
                    "这些旧卡 stale，题目与复习记录一条不动（'解析失败'不是'内容不再产出'的证据）",
                    note_id[:8],
                    batch_start // batch_size + 1,
                    parse_info.get("status"),
                    len(untrusted),
                    untrusted_titles[:5],
                    len(protected_hashes),
                )
            elif parsed.get("partial"):
                partial_batches += 1
                untrusted, unreported_chapters = _chapters_to_protect_after_truncation(
                    batch, chapters_data, single_chapter_shape=single_chapter_shape
                )
                if untrusted:
                    protected_hashes, untrusted_titles = await _protect_untrusted_chapters(
                        db, user_id, note_id, untrusted
                    )
                    all_confirmed_hashes |= protected_hashes
                    partial_protected_cards += len(protected_hashes)
                    partial_chapter_titles.extend(untrusted_titles)
                    salvaged_chapters = 1 if single_chapter_shape else len(chapters_data)
                    logger.warning(
                        "笔记 %s 批次 %d 的响应被截断：只抢救出 %d/%d 章 ⇒ 第 %d 章（%s）本轮"
                        "**没有完整结果**。已把它们名下 %d 张旧卡的指纹计入 confirmed ⇒ 转正不判"
                        "这些旧卡 stale，题目与复习记录一条不动（截断不是'内容不再产出'的证据）",
                        note_id[:8],
                        batch_start // batch_size + 1,
                        salvaged_chapters,
                        len(batch),
                        len(untrusted),
                        untrusted_titles[:5],
                        len(protected_hashes),
                    )

            for i, chapter_data in enumerate(chapters_data):
                if i >= len(batch):
                    break
                chapter = batch[i]
                summary = chapter_data.get("summary", "")
                knowledge_points = chapter_data.get("points", [])
                if not isinstance(knowledge_points, list):
                    knowledge_points = []

                # B4：`coverage_note` / `skipped_duplicates` 让"为什么这么少"可追溯
                # （数量上限公式取消了 5 个的下限，就必须能回答"是不是漏抽了"）
                coverage_note = str(chapter_data.get("coverage_note") or "").strip()
                skipped = chapter_data.get("skipped_duplicates")
                if coverage_note or skipped is not None:
                    logger.info(
                        "笔记 %s 章节 '%s' 数量依据: %s（跳过重复 %s 个）",
                        note_id[:8],
                        chapter["chapter_title"],
                        coverage_note or "（未说明）",
                        skipped,
                    )

                logger.info(
                    f"笔记 {note_id} 章节 '{chapter['chapter_title']}' "
                    f"提取完成: 摘要={len(summary)}字, 知识点={len(knowledge_points)}个 "
                    f"(对话轮次={session.turn_count})"
                )

                # 存入数据库（阶段 4.8/4.9：质量门 + 内容寻址去重）
                if knowledge_points:
                    outcome = await save_knowledge_cards(
                        db,
                        user_id,
                        note_id,
                        chapter,
                        summary,
                        knowledge_points,
                        already_created=total_cards,
                        # 阶段 4.6：这条路走的是理解会话，版本取自它用的提示词
                        prompt_version=prompt_version("understanding_session"),
                        config=gate_config,
                        # C4：影子模式下新卡带 is_shadow=True 标记
                        shadow=shadow,
                    )
                    total_cards += len(outcome.created)
                    reused_cards += len(outcome.reused)
                    rejected_cards.extend(outcome.rejected)
                    truncated_cards += outcome.truncated
                    # C4：收集本批次确认的内容指纹（含复用 + 新建）
                    all_confirmed_hashes.update(outcome.hashes_confirmed)
                    # 注意：`card_count` 报的是**新入库**的张数。
                    # 重跑理解时它会是 0，而这不是失败 —— 结果里的
                    # `reused_cards` 才是"这次没白跑"的证据。
                    card_count = len(outcome.created)
                else:
                    card_count = 0
                    logger.info(f"章节 '{chapter['chapter_title']}' 未提取到知识点")

                chapter_summaries.append(
                    {
                        "chapter_index": chapter["chapter_index"],
                        "chapter_title": chapter["chapter_title"],
                        "summary": summary,
                        "card_count": card_count,
                    }
                )

            # P0-B（2026-11-25）：截断丢掉的章节要在返回值里**看得见**。
            #
            # 改前它们连 `chapter_summaries` 都没有一条（那个列表只按
            # `chapters_data` 写），于是"第 3、4 章静默消失"在返回值上完全不可察
            # —— 与失败批次（下面 `except` 里逐章写"摘要生成失败"）的处理不一致。
            #
            # 决定二（2026-11-26）：`unreported_reason` 是**每个入口自己的文案**
            # （截断 / 完全解析失败），因为"只抢救出前缀"与"一个字都没拿到"
            # 对运维是两件事，写同一句话会让人查错方向。
            for chapter in unreported_chapters:
                chapter_summaries.append(
                    {
                        "chapter_index": chapter["chapter_index"],
                        "chapter_title": chapter["chapter_title"],
                        "summary": unreported_reason,
                        "card_count": 0,
                    }
                )

        except Exception as e:
            logger.error(
                f"处理批次 {batch_start // batch_size + 1} 失败: {e}",
                exc_info=True,
            )
            for chapter in batch:
                chapter_summaries.append(
                    {
                        "chapter_index": chapter["chapter_index"],
                        "chapter_title": chapter["chapter_title"],
                        "summary": f"摘要生成失败: {str(e)}",
                        "card_count": 0,
                    }
                )

        # 2026-11 审计 01-M8：按真实批次上报（放在 try/except 之后——成功与
        # 失败的批次都推进，进度绝不倒退）。0.1 是任务入口的基线，0.65 是
        # 章节理解段在整条任务里的权重，收尾的 0.8 由任务层接管。
        if progress_cb is not None:
            total_batches = (len(chapters) + batch_size - 1) // batch_size
            done_batches = batch_start // batch_size + 1
            frac = done_batches / total_batches if total_batches else 0
            await progress_cb(
                0.1 + 0.65 * min(1.0, max(0.0, frac)),
                f"正在理解章节（{done_batches}/{total_batches} 批）",
            )

    logger.info(
        f"笔记 {note_id} 理解完成: {len(chapters)} 个章节, {total_cards} 个知识卡片, 共 {session.turn_count} 轮对话"
    )

    # C-11（2026-11-23）：这两类"丢了但没入账"的计数以前**只增不报**（`dropped_chars`
    # / `dropped_chapters` 全仓零消费者，`extra_chapters_dropped` 同源）。它们的语义
    # 都是"本批确实丢了东西"，因此必须与"模型没抽到"可区分 —— 否则一篇笔记少了几张卡
    # 时，运维无法判断是提示词退化还是代码自己丢的。
    if dropped_chars or dropped_chapters or extra_chapters_dropped:
        logger.warning(
            "笔记 %s 有内容被丢弃（非模型原因，代码侧丢的）: 超长截断 %d 字 / 涉及 %d 章 %s；"
            "模型多返的章节 %d 个（无章节可落）",
            note_id[:8],
            dropped_chars,
            len(dropped_chapters),
            sorted(dropped_chapters)[:5],
            extra_chapters_dropped,
        )

    # 阶段 4.8/4.9：复用、拒收、截断都必须**可见**。
    #
    # 只报 total_cards 会有两种误导：
    #   - 重跑理解时 total_cards=0，看起来像"什么都没做"，实际是复用了全部；
    #   - 脏卡片被质量门拦下时完全不出现，"不入库"就变成了"静默少了几张"。
    if reused_cards or rejected_cards or truncated_cards:
        logger.info(
            "笔记 %s 卡片入库明细: 新建=%d 复用=%d 被拒=%d 超限未入库=%d",
            note_id[:8],
            total_cards,
            reused_cards,
            len(rejected_cards),
            truncated_cards,
        )
    if rejected_cards:
        reasons: Dict[str, int] = {}
        for _title, reason in rejected_cards:
            reasons[reason] = reasons.get(reason, 0) + 1
        logger.warning(
            "笔记 %s 有 %d 张卡片未通过质量门: %s。若比例很高，应先检查提示词或分段，而不是放宽质量门",
            note_id[:8],
            len(rejected_cards),
            reasons,
        )

    # P0-B（2026-11-25）：截断的**账本**。与上面那条 C-11 的 warning 是同一族
    # （"代码侧丢了东西"），但后果不同：C-11 丢的是"模型多返的章节"，这里丢的是
    # **本轮响应的后半段**，而后者会被转正的 stale 判据当成"内容不再产出"。
    # 所以这条必须同时写明"保住了多少张旧卡"，否则运维只看到"截断了"却不知道
    # 数据面是否安全。
    if partial_batches:
        logger.warning(
            "笔记 %s 有 %d 个批次的响应被截断（JSON 只抢救出前缀）：%d 个章节没有完整结果 %s；"
            "已把它们名下 %d 张旧卡的指纹计入 confirmed ⇒ 本轮不判这些旧卡 stale"
            "（题目与复习记录一条不动）。下一轮拿到完整响应后会照常收敛",
            note_id[:8],
            partial_batches,
            len(partial_chapter_titles),
            partial_chapter_titles[:5],
            partial_protected_cards,
        )
    # ★ 决定二（2026-11-26）：整批不可解析的汇总账。与上面那条分开报，
    # 因为"哪几批连一个字都没拿到"是另一种处置（重试也救不回来，
    # 要去看网关/模型，而不是等下一轮"拿到完整响应"）。
    if parse_failed_batches:
        logger.warning(
            "笔记 %s 有 %d 个批次的响应**完全无法解析**（重试一次仍失败）：%d 个章节没有结果 %s；"
            "已把它们名下 %d 张旧卡的指纹计入 confirmed ⇒ 本轮不判这些旧卡 stale"
            "（题目与复习记录一条不动）。⚠️ 这一轮**没有**从这些章节抽出任何卡 ——"
            "先查网关/响应体，别把'本批一张卡都没有'当成提示词退化",
            note_id[:8],
            parse_failed_batches,
            len(parse_failed_chapter_titles),
            parse_failed_chapter_titles[:5],
            parse_failed_protected_cards,
        )

    return {
        "note_id": note_id,
        "chapter_count": len(chapters),
        "total_cards": total_cards,
        "reused_cards": reused_cards,
        "rejected_cards": len(rejected_cards),
        "truncated_cards": truncated_cards,
        "chapters": chapter_summaries,
        # C4（2026-11-20）：跨章节累计的全部确认指纹——
        # 任务侧传给 shadow_promotion.promote_shadow_cards
        "confirmed_hashes": all_confirmed_hashes,
        # P0-B（2026-11-25）：截断账本（新增键，向后兼容——调用方全部用 `.get`）。
        # `partial_protected_cards` 是"因为截断而被保住、本轮不判 stale 的旧卡数"，
        # 不含 `confirmed_hashes` 里那些正常复用/新建的卡。
        "partial_batches": partial_batches,
        "partial_protected_cards": partial_protected_cards,
        "partial_chapter_titles": partial_chapter_titles,
        # ★ 决定二（2026-11-26）：整批不可解析的账本（同样只新增键）。
        # 与上面三个**互斥**：同一批次不可能既是 partial 又是 failed。
        "parse_failed_batches": parse_failed_batches,
        "parse_failed_protected_cards": parse_failed_protected_cards,
        "parse_failed_chapter_titles": parse_failed_chapter_titles,
    }


async def detect_card_duplicates(
    db: AsyncSession,
    user_id: str,
    card: KnowledgeCard,
    threshold: int = 5,
) -> List[Dict[str, Any]]:
    """
    检测单张卡片与用户已有卡片之间的重复

    不使用嵌入模型（避免段错误），使用 n-gram 关键词匹配方式，
    与 rag_service.py 的策略一致。

    Args:
        db: 异步数据库会话
        user_id: 用户 ID
        card: 待检测的知识卡片
        threshold: 匹配分数阈值，高于此值视为重复候选

    Returns:
        List[Dict]: 重复候选列表，每个包含 existing_card_id, existing_title, similarity
    """
    result = await db.execute(
        select(KnowledgeCard)
        .where(
            KnowledgeCard.user_id == user_id,
            KnowledgeCard.id != card.id,
            # 回收站笔记的卡片不参与重复检测（独立/提升卡片保留）
            or_(
                KnowledgeCard.note_id.is_(None),
                select(Note.id).where(Note.id == KnowledgeCard.note_id, Note.trashed_at.is_(None)).exists(),
            ),
        )
        .limit(500)
    )
    existing_cards = result.scalars().all()
    if not existing_cards:
        return []

    card_text = f"{card.title} {card.content}".lower()
    card_keywords = set()
    for length in range(4, 1, -1):
        for i in range(len(card_text) - length + 1):
            card_keywords.add(card_text[i : i + length])
    card_keywords = {kw for kw in card_keywords if len(kw) >= 2}

    duplicates = []
    for existing in existing_cards:
        existing_text = f"{existing.title} {existing.content}".lower()
        score = 0
        for kw in card_keywords:
            if kw in existing_text:
                score += len(kw)
        if score > threshold:
            duplicates.append(
                {
                    "existing_card_id": existing.id,
                    "existing_title": existing.title,
                    "similarity": min(score / 100.0, 1.0),
                    "score": score,
                }
            )

    duplicates.sort(key=lambda x: x["score"], reverse=True)
    return duplicates[:5]
