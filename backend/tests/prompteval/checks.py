"""断言注册表：确定性断言 / 负面断言 / 只报不卡

## 三类，不许混

| 类 | 位置 | 是否 gate | 判据来源 |
|---|---|---|---|
| 确定性断言 | `CHECKS`（用例 `must:`） | 是 | 结构/长度/枚举/集合关系 —— 全部可由代码判定 |
| 负面断言 | 用例 `must_not` / `must_contain` / `lines_forbid` / `section_rules` | 是 | 字面串与行/段约束 —— 本项目病根都是"模型多做了" |
| 只报不卡 | `ADVISORY_ONLY_CHECKS`（用例 `advisory:`） | **否** | 契约尚未落地 / 需要人的口味 |

`advisory:` 里**也可以**写 `CHECKS` 里的名字 —— 那表示"这条先只记录，基线稳定后再升级为 gate"
（审计 §6.5 D2 的"其余先只记录不卡"就是这个机制）。

## 显式不断言的东西（必须有理由）

- **难度"难不难"**：`difficulty` 只在枚举层面断言（easy/medium/hard），不断言"这条够不够 hard"——
  同一道题在不同模型看来难度不同，没有确定性判据。
- **干扰项"好不好"**：需要判断"是否能靠'看起来不像'排除"，这只能人判。
- **引文"是否真的支撑结论"**：这是 RAG 忠实度，需要第二个模型或人（见 `advisory.semantic_support`，
  本包**故意不实现**）。
- **任何 LLM-judge 分数**：MT-Bench（`2306.05685`）与自我偏好（`2404.13076`）记录的
  位置/长度/自我增强偏差会让分数不稳定；本项目语义质量只用 20–30 条人工校准集
  **只报一致率、永不 gate**（`_agenttmp/ai-audit/05-prompt-craft.md` §5.4）。
- **卡片"够不够厚"（B4）**：它是**分布类**判据，而一条抽卡用例只带 6–8 张卡
  （`samples.py` 的 `limit 8`）—— 8 张卡算 p50 与抛硬币没区别。所以
  `card_thickness` **只按"只报不卡"注册**，真正的门槛在
  `tests/test_card_length_gate.py`（真库全量、只读、与
  `scripts/report_card_lengths.py` 共用同一组函数）。理由与口径见本模块
  "B4 的验收器"一节的表格。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from .schema import EvalCase, RecordedResponse

PASS = "pass"
FAIL = "fail"
NA = "na"  # 不适用：既不是通过也不是失败，报告里单独统计


@dataclass
class CheckResult:
    name: str
    status: str
    detail: str = ""
    #: 比例类断言的实测值（0–1），便于报告里对齐"一致率"
    ratio: Optional[float] = None
    #: 是否参与门槛（`advisory` 里的检查 `gated=False`）
    gated: bool = True
    #: 具体的失败样例（最多前 5 条，避免报告被长文本淹没）
    samples: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status != FAIL


@dataclass
class CheckContext:
    """一次断言需要的全部材料（由 `runner.py` 组装）"""

    case: EvalCase
    recorded: RecordedResponse
    #: 模型原始响应全文
    text: str
    #: 生产解析器解析出的结构（抽卡：{chapters:[...]}；出题：[QuizQuestion.model_dump()]；问答：None）
    parsed: Any
    #: 待逐条断言的记录（抽卡：卡片 dict；出题：题目 dict；问答：空）
    items: List[Dict[str, Any]] = field(default_factory=list)
    #: 第 i 条记录对应的章节原文（`source_text ⊆ 章节原文` 用；缺省为空串）
    chapter_text_for_item: List[str] = field(default_factory=list)
    #: 来自样本的事实（cards、source_count、chapters…）
    facts: Dict[str, Any] = field(default_factory=dict)
    #: 当前用例应该发出的 messages 摘要（None = 无法构造，例如流式 endpoint 内联 prompt 抽取失败）
    current_digest: Optional[str] = None


# ---------------------------------------------------------------------------
# 文本归一化：负面断言必须容忍 markdown 强调与空白差异
# ---------------------------------------------------------------------------


_MARKDOWN_NOISE = re.compile(r"[*_`#>]+")
_ESCAPE = re.compile(r"\\([~*_\[\]\\])")
_WS = re.compile(r"\s+")


def normalize(text: str) -> str:
    """归一化后再做字面匹配

    为什么必须归一化：真库实测模型会写 `**基于我自己的知识**`（markdown 加粗），
    而提示词禁止的是"基于我自己的知识"这几个字。不归一化的话那条 must_not
    永远匹配不上 —— 一个永远绿的负面断言等于没有。
    同时去掉 `\\~` 这类 markdown 转义（显示层产物，不是内容错误）。
    """
    if not text:
        return ""
    text = _ESCAPE.sub(r"\1", text)
    text = _MARKDOWN_NOISE.sub("", text)
    return _WS.sub("", text).lower()


def _is_empty(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict, set)):
        return len(value) == 0
    return False


# ---------------------------------------------------------------------------
# 确定性断言
# ---------------------------------------------------------------------------


def check_json_parsable(ctx: CheckContext, param: Any = True) -> CheckResult:
    """响应必须能被**生产解析器**解析出结构（不是"看起来像 JSON"）"""
    if ctx.items:
        return CheckResult("json_parsable", PASS, f"解析出 {len(ctx.items)} 条记录")
    if isinstance(ctx.parsed, dict) and ctx.parsed:
        return CheckResult("json_parsable", PASS, f"解析出键 {sorted(ctx.parsed)}")
    if ctx.text.strip():
        return CheckResult(
            "json_parsable",
            FAIL,
            "生产解析器没解析出任何条目（响应可能被截断或不是 JSON）",
            samples=[ctx.text[:160]],
        )
    return CheckResult("json_parsable", FAIL, "响应为空")


def check_required_fields(ctx: CheckContext, fields: List[str]) -> CheckResult:
    """每条记录都必须含这些字段且**非空**"""
    missing: List[str] = []
    for index, item in enumerate(ctx.items):
        for name_ in fields:
            if _is_empty(item.get(name_)):
                missing.append(f"#{index + 1} 缺 {name_}")
    if missing:
        return CheckResult(
            "required_fields",
            FAIL,
            f"{len(missing)} 处必填字段缺失/为空",
            samples=missing[:5],
        )
    return CheckResult("required_fields", PASS, f"{len(ctx.items)} 条记录 × {len(fields)} 字段齐")


def check_enum(ctx: CheckContext, spec: Dict[str, List[str]]) -> CheckResult:
    """枚举白名单（`question_type` / `verdict` / `card_type` / `difficulty`…）"""
    bad: List[str] = []
    for index, item in enumerate(ctx.items):
        for name_, allowed in spec.items():
            value = item.get(name_)
            if value not in allowed:
                bad.append(f"#{index + 1} {name_}={value!r} ∉ {allowed}")
    if bad:
        return CheckResult("enum", FAIL, f"{len(bad)} 处取值越界", samples=bad[:5])
    return CheckResult("enum", PASS, f"枚举全在 {sorted(spec)} 的白名单内")


def check_min_chars(ctx: CheckContext, spec: Dict[str, int]) -> CheckResult:
    """字段最短长度（按 `len()` 计字符数，中文按字计）"""
    bad: List[str] = []
    for index, item in enumerate(ctx.items):
        for name_, minimum in spec.items():
            value = item.get(name_) or ""
            if len(value) < int(minimum):
                bad.append(f"#{index + 1} {name_} 只有 {len(value)} 字 < {minimum}: {value[:24]!r}")
    if bad:
        return CheckResult("min_chars", FAIL, f"{len(bad)} 处过短", samples=bad[:5])
    return CheckResult("min_chars", PASS, f"全部满足 {spec}")


def _percentile(values: List[float], q: float) -> float:
    """线性插值分位数（q ∈ [0,1]）；空列表返回 0"""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * q
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    frac = pos - low
    return float(ordered[low] * (1 - frac) + ordered[high] * frac)


def check_p10_chars(ctx: CheckContext, spec: Dict[str, Any]) -> CheckResult:
    """字段长度的 **P10** 必须 ≥ 阈值

    为什么用 P10 而不是平均值：P0-3 的病是"卡片是 49.6 字的标签"，
    平均 49.6 完全可能由少数长卡片拉起来；P10 抓的是**最差的那一成**。
    """
    name_ = spec["field"]
    minimum = int(spec["min"])
    lengths = [len(item.get(name_) or "") for item in ctx.items]
    if not lengths:
        return CheckResult("p10_chars", NA, "没有记录可比")
    p10 = _percentile(lengths, 0.10)
    status = PASS if p10 >= minimum else FAIL
    return CheckResult(
        "p10_chars",
        status,
        f"{name_} P10={p10:.1f} 字（min={min}，n={len(lengths)}，整体 min={min(lengths)}/max={max(lengths)}）",
    )


def check_title_not_in_content(ctx: CheckContext, param: Any = True) -> CheckResult:
    """`title` 不得是 `content` 的子串（B4 C1「无指代」的可判定化）

    判据：一张卡如果正文里复述了标题，读者拿到的就是"标签 + 标签的展开"，
    而不是"独立完整、不依赖上下文的知识点"。
    """
    bad: List[str] = []
    for index, item in enumerate(ctx.items):
        title = normalize(item.get("title") or "")
        content = normalize(item.get("content") or "")
        if title and title in content:
            bad.append(f"#{index + 1} 标题出现在正文里: {item.get('title')!r}")
    if bad:
        return CheckResult("title_not_in_content", FAIL, f"{len(bad)}/{len(ctx.items)} 条正文复述标题", samples=bad[:5])
    return CheckResult("title_not_in_content", PASS, f"{len(ctx.items)} 条的正文都不含标题")


def check_source_text_substring(ctx: CheckContext, param: Any = True) -> CheckResult:
    """`source_text` 必须非空且是**章节原文**的子串（B4 C4「逐字出处」）

    口径说明（这是比审计原文**更宽松**的一条，必须写清楚）：
    - 审计要求"`source_text ⊆ 章节原文`"，这里的"章节原文"取该卡片所属章节的
      chunk 拼接文本（`chunks.heading_path` 分组）；
    - 比较前只做三件事：去 markdown 转义、去强调符号、压掉全部空白。
      **不做**同义改写/模糊匹配 —— 那样这条断言就失去意义。
    """
    ok = 0
    bad: List[str] = []
    for index, item in enumerate(ctx.items):
        source = normalize(item.get("source_text") or "")
        chapter = normalize(ctx.chapter_text_for_item[index]) if index < len(ctx.chapter_text_for_item) else ""
        if not source:
            bad.append(f"#{index + 1} source_text 为空")
            continue
        if not chapter:
            bad.append(f"#{index + 1} 找不到所属章节原文（样本缺该章节）")
            continue
        if source in chapter:
            ok += 1
        else:
            bad.append(f"#{index + 1} 出处不在本章节原文中: {(item.get('source_text') or '')[:40]!r}")
    ratio = ok / len(ctx.items) if ctx.items else 0.0
    status = PASS if not bad else FAIL
    return CheckResult(
        "source_text_substring_of_chapter",
        status,
        f"{ok}/{len(ctx.items)} 条的 source_text 逐字出现在章节原文里（ratio={ratio:.2f}）",
        ratio=ratio,
        samples=bad[:5],
    )


def check_unique_ratio(ctx: CheckContext, spec: Dict[str, Any]) -> CheckResult:
    """某字段的去重率 ≥ 阈值（`title` 唯一 / `question` 唯一）"""
    name_ = spec["field"]
    minimum = float(spec.get("min", 1.0))
    values = [normalize(item.get(name_) or "") for item in ctx.items]
    values = [v for v in values if v]
    if not values:
        return CheckResult("unique_ratio", NA, f"没有 {name_} 可比")
    ratio = len(set(values)) / len(values)
    status = PASS if ratio >= minimum else FAIL
    dupes = len(values) - len(set(values))
    return CheckResult(
        "unique_ratio",
        status,
        f"{name_} 唯一率 {ratio:.3f}（阈值 {minimum}，重复 {dupes}/{len(values)}）",
        ratio=ratio,
    )


def check_choice_options_count(ctx: CheckContext, expected: int) -> CheckResult:
    """选择题选项数必须等于 `expected`；非选择题 `options` 必须为**空数组**

    两半都要：只查"选择题有 4 个"会漏掉"填空题也塞了 4 个选项"这种情况。
    """
    expected = int(expected)
    bad: List[str] = []
    for index, item in enumerate(ctx.items):
        qtype = item.get("question_type")
        options = item.get("options") or []
        if qtype == "choice":
            if len(options) != expected:
                bad.append(f"#{index + 1} choice 有 {len(options)} 个选项（要求 {expected}）")
        elif options:
            bad.append(f"#{index + 1} {qtype} 不该带选项，却有 {len(options)} 个")
    if bad:
        return CheckResult("choice_options_count", FAIL, f"{len(bad)} 处选项数不符", samples=bad[:5])
    return CheckResult("choice_options_count", PASS, f"选择题 {expected} 个选项、非选择题空数组")


def check_card_index_range(ctx: CheckContext, param: Any = True) -> CheckResult:
    """`card_index` 必须落在 1..本批知识点数（越界在生产里会**静默**落到 batch[0]）"""
    total = int(ctx.facts.get("card_count") or 0)
    if total <= 0:
        return CheckResult("card_index_range", NA, "facts 里没有 card_count")
    bad: List[str] = []
    for index, item in enumerate(ctx.items):
        value = item.get("card_index")
        if not isinstance(value, int) or not 1 <= value <= total:
            bad.append(f"#{index + 1} card_index={value!r} ∉ 1..{total}")
    if bad:
        return CheckResult("card_index_range", FAIL, f"{len(bad)} 处越界", samples=bad[:5])
    return CheckResult("card_index_range", PASS, f"全部落在 1..{total}")


_CITATION = re.compile(r"\[(\d+)\]")


def check_citation_range(ctx: CheckContext, param: Any = True) -> CheckResult:
    """答案里所有 `[n]` 必须满足 1 ≤ n ≤ N（N = 本轮检索到的片段数）

    越界的 `[7]` 是最坏的一种"看起来有据"：用户点不到第 7 段，却以为它存在。
    """
    total = int(ctx.facts.get("source_count") or 0)
    found = sorted({int(m) for m in _CITATION.findall(ctx.text or "")})
    if total <= 0:
        return CheckResult(
            "citation_range",
            NA if not found else FAIL,
            f"N=0（本轮无检索依据）；答案里的 [n]={found}" if found else "N=0（本轮无检索依据），答案无引用",
        )
    bad = [n for n in found if not 1 <= n <= total]
    if bad:
        return CheckResult(
            "citation_range",
            FAIL,
            f"越界引用 {bad}（N={total}，实际出现 {found}）",
            samples=[ctx.text[:160]],
        )
    return CheckResult("citation_range", PASS, f"引用 {found} 全部落在 1..{total}")


def check_non_empty(ctx: CheckContext, param: Any = True) -> CheckResult:
    if (ctx.text or "").strip():
        return CheckResult("non_empty", PASS, f"{len(ctx.text)} 字")
    return CheckResult("non_empty", FAIL, "响应为空")


def check_plan_distribution(ctx: CheckContext, param: Any = True) -> CheckResult:
    """题目数量与题型的**配比**必须与用例声明的 plan 一致

    只在用例显式声明了 `question_types` / `difficulty_mix` 时才有意义；
    没声明 → `na`（v1 的默认行为是"只出选择题"，没有配比可对）。
    """
    plan_types = (ctx.case.inputs or {}).get("question_types") or {}
    plan_diffs = (ctx.case.inputs or {}).get("difficulty_mix") or {}
    if not plan_types and not plan_diffs:
        return CheckResult("plan_distribution", NA, "用例没声明配比（v1 默认行为）")
    actual_types: Dict[str, int] = {}
    actual_diffs: Dict[str, int] = {}
    for item in ctx.items:
        t = item.get("question_type") or "?"
        d = item.get("difficulty") or "?"
        actual_types[t] = actual_types.get(t, 0) + 1
        actual_diffs[d] = actual_diffs.get(d, 0) + 1
    problems: List[str] = []
    for name_, plan in (("题型", plan_types), ("难度", plan_diffs)):
        for key, want in (plan or {}).items():
            got = (actual_types if name_ == "题型" else actual_diffs).get(key, 0)
            if int(want) != got:
                problems.append(f"{name_} {key}: 声明 {want} 实际 {got}")
    if problems:
        return CheckResult(
            "plan_distribution",
            FAIL,
            f"配比不一致（实际题型 {actual_types} 难度 {actual_diffs}）",
            samples=problems[:5],
        )
    return CheckResult("plan_distribution", PASS, f"配比一致：题型 {actual_types} 难度 {actual_diffs}")


def check_tested_point_subset(ctx: CheckContext, param: Any = True) -> CheckResult:
    """`tested_point ⊆ content`（B4 拟新增字段）

    **当前提示词与 `QuizQuestion` 都没有 `tested_point`**（全仓 0 命中）⇒
    全部记录都缺该字段时返回 `na` 并写明原因。等 B4 落地后这条会自动开始生效，
    不需要改用例。
    """
    present = [item for item in ctx.items if (item.get("tested_point") or "").strip()]
    if not present:
        return CheckResult(
            "tested_point_subset_content",
            NA,
            "字段尚不存在（B4/`QuizQuestion` 待落地，全仓 0 命中）——自动跳过，B4 落地后本检查开始生效",
        )
    bad: List[str] = []
    for item in present:
        point = normalize(item["tested_point"])
        content = normalize(item.get("content") or item.get("source_content") or "")
        if not content:
            bad.append(f"缺 content 无法比对: {item['tested_point'][:24]!r}")
        elif point not in content:
            bad.append(f"tested_point 不在 content 中: {item['tested_point'][:24]!r}")
    if bad:
        return CheckResult("tested_point_subset_content", FAIL, f"{len(bad)} 处不成立", samples=bad[:5])
    return CheckResult("tested_point_subset_content", PASS, f"{len(present)} 处成立")


# ---------------------------------------------------------------------------
# B2 的验收器：`plan` / `actual` / `shortfall` 三元组
# ---------------------------------------------------------------------------
#
# 与 `check_plan_distribution` 的**分工**（两条不能混，名字也不许混）：
#
# | 检查 | 输入 | 回答什么 |
# |---|---|---|
# | `plan_distribution` | 用例声明的配比 vs 回放出的题目 | "这一版提示词遵守配比了吗" |
# | `quiz_plan_vs_actual` | 生产**记账**里的 `plan`/`actual`/`shortfall` | "生产说它计划了什么、实际得到什么、有没有交代差额" |
#
# 后者是 **B2（代码侧配额 + shortfall 账本）的验收器**：配额机制的核心承诺是
# "填不满就写 shortfall 说明，而不是硬凑"（`07-prompt-drafts.md` §2.2 的"配比兜底"
# 一行）。因此判据是**记账自洽性**：配比不一致时，账本里必须有 shortfall 说明。
#
# 三元组的落地形态（B2 写入 `quiz_items.metadata`，本模块从基线的 `extra` /
# 用例的 `facts` / 行级 `metadata` 三处读，任一存在即生效）：
#
# ```json
# {"plan":   {"question_types": {"choice": 8}, "difficulty_mix": {"easy": 3, "medium": 5}},
#  "actual": {"question_types": {"choice": 8}, "difficulty_mix": {"easy": 8}},
#  "shortfall": [{"bucket": "difficulty_mix.medium", "reason": "卡片信息量不足以支撑 hard"}]}
# ```
#
# 宽容处（写在这里是为了让下一个人知道边界）：
# - `plan`/`actual` 也接受**扁平**形态（`{"choice": 8}`），按 `question_types` 处理；
# - `shortfall` 可以是列表 / 单对象 / 一句话字符串；条目带 `bucket`（或 `key`/`dim`）
#   时要求**逐项覆盖**差额，不带时按"全局说明"处理；
# - 形状认不出来（值不是整数）时返回 `na` 并打印原样，**不**判失败 ——
#   宁可说"我看不懂"，也不要把一份格式不同但内容正确的账本判红。

#: 三元组在 `facts` / `recorded.extra` 里的键名
PLAN_VS_ACTUAL_KEY = "plan_vs_actual"

#: 认得出名字的配比维度（顺序即报告里的顺序）
_PLAN_DIMENSIONS = ("question_types", "difficulty_mix")


def _merge_count_maps(left: Dict[str, Any], right: Dict[str, Any]) -> Dict[str, Any]:
    """递归合并两份"维度 → 计数"映射（同键相加；子字典递归）"""
    merged = dict(left)
    for key, value in right.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_count_maps(merged[key], value)
        elif isinstance(value, (int, float)) and isinstance(merged.get(key), (int, float)):
            merged[key] = merged[key] + value
        else:
            merged[key] = value
    return merged


def _merge_plan_trios(trios: List[Dict[str, Any]]) -> Dict[str, Any]:
    """把多批次的账本三元组合并成一份（计数相加、`shortfall` 串起来）

    为什么需要合并：一次出题是**多批**调用，每批各自记账；而用例的基线是整篇的
    产出。比较"整篇的计划 vs 整篇的实得"才有意义（单批的差额会被别的批次掩盖）。
    """
    merged: Dict[str, Any] = {}
    shortfalls: List[Any] = []
    for trio in trios:
        for key, value in trio.items():
            if key == "shortfall":
                if isinstance(value, list):
                    shortfalls.extend(value)
                elif value:
                    shortfalls.append(value)
                continue
            merged[key] = _merge_count_maps(merged.get(key) or {}, value) if isinstance(value, dict) else value
    if shortfalls:
        merged["shortfall"] = shortfalls
    return merged


def _plan_trio_from_items(ctx: CheckContext) -> Optional[Dict[str, Any]]:
    """从逐条记录的 `metadata`（`quiz_items.metadata` 的行级形态）里重建三元组"""
    trios = []
    for item in ctx.items:
        metadata = item.get("metadata") if isinstance(item, dict) else None
        if isinstance(metadata, dict) and any(k in metadata for k in ("plan", "actual", "shortfall")):
            trios.append({k: metadata[k] for k in ("plan", "actual", "shortfall") if k in metadata})
        elif isinstance(item, dict) and any(k in item for k in ("plan", "actual")):
            trios.append({k: item[k] for k in ("plan", "actual", "shortfall") if k in item})
    return _merge_plan_trios(trios) if trios else None


def extract_plan_trio(ctx: CheckContext) -> Tuple[Optional[Dict[str, Any]], str]:
    """找三元组，返回 `(三元组, 来源说明)`；找不到返回 `(None, "")`"""
    for label, container in (("用例 facts", ctx.facts), ("基线 extra", ctx.recorded.extra or {})):
        value = (container or {}).get(PLAN_VS_ACTUAL_KEY)
        if isinstance(value, dict) and value:
            return value, label
    from_items = _plan_trio_from_items(ctx)
    if from_items:
        return from_items, "行级 metadata（`quiz_items.metadata`）"
    return None, ""


def _as_dimension_map(raw: Any) -> Optional[Dict[str, Dict[str, int]]]:
    """把 `plan` / `actual` 归一成 `{维度: {取值: 计数}}`

    认不出来（值既不是整数也不是"取值→整数"的字典）时返回 `None`，
    由调用方判 `na` —— 见本节开头"宽容处"第 3 条。
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        return None
    if not raw:
        return {}
    if all(isinstance(v, dict) for v in raw.values()):
        out: Dict[str, Dict[str, int]] = {}
        for dim, counts in raw.items():
            if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in counts.values()):
                return None
            out[str(dim)] = {str(k): int(v) for k, v in counts.items()}
        return out
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in raw.values()):
        # 扁平形态：`{"choice": 8}` ⇒ 当作题型配比
        return {"question_types": {str(k): int(v) for k, v in raw.items()}}
    return None


def _deviation_keys(plan: Dict[str, Dict[str, int]], actual: Dict[str, Dict[str, int]]) -> List[str]:
    """`维度.取值` 形式的差异清单（计划外多出的也算差异 —— 多出同样要交代）"""
    keys: List[str] = []
    for dim in sorted(set(plan) | set(actual)):
        planned = plan.get(dim) or {}
        got = actual.get(dim) or {}
        for bucket in sorted(set(planned) | set(got)):
            if planned.get(bucket, 0) != got.get(bucket, 0):
                keys.append(f"{dim}.{bucket}")
    return keys


def _shortfall_entries(shortfall: Any) -> List[Dict[str, Any]]:
    """把 `shortfall` 归一成条目列表（列表 / 单对象 / 字符串三种形态都收）"""
    if not shortfall:
        return []
    if isinstance(shortfall, str):
        return [{"reason": shortfall}]
    if isinstance(shortfall, dict):
        return [shortfall]
    if isinstance(shortfall, list):
        return [entry if isinstance(entry, dict) else {"reason": str(entry)} for entry in shortfall if entry]
    return [{"reason": str(shortfall)}]


def _bucket_of(entry: Dict[str, Any]) -> str:
    """条目若指明了差额的位置（`bucket` / `key` / `dim`），取出来"""
    for key in ("bucket", "key", "dim"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _shortfall_covers(shortfall: Any, deviations: List[str]) -> Tuple[bool, str]:
    """差额是否被 `shortfall` 交代清楚：返回 `(是否覆盖, 说明)`

    两种口径，按条目内容自动选：
    - 条目**指得出位置**（带 `bucket`/`key`/`dim`）⇒ 每个差额都要被覆盖（严格）；
    - 条目只是**一句说明** ⇒ 按"全局说明"接受（宽松，形状未知时不自作判断）。
    """
    entries = _shortfall_entries(shortfall)
    if not entries:
        return False, "账本里没有 `shortfall`（不一致却没有任何说明）"
    located = [(entry, _bucket_of(entry)) for entry in entries]
    located = [(entry, bucket) for entry, bucket in located if bucket]
    if not located:
        return True, f"有 {len(entries)} 条全局说明（未指明具体差额位置）"
    missing = []
    for deviation in deviations:
        covered = any(
            bucket == deviation or bucket in deviation or deviation.endswith(bucket) for _entry, bucket in located
        )
        if not covered:
            missing.append(deviation)
    if missing:
        return False, f"`shortfall` 没覆盖这些差额：{missing}"
    return True, f"`shortfall` 覆盖了全部 {len(deviations)} 处差额"


def check_quiz_plan_vs_actual(ctx: CheckContext, param: Any = True) -> CheckResult:
    """**B2 的验收器**：账本里的 `plan` 与 `actual` 不一致时，必须有 `shortfall` 说明

    现在 `na`（`quiz_items.metadata` 还没写这三样）—— 字段出现后**自动生效**，
    不需要改用例。以后 `--baseline-from-db` 会把 `quiz_items.metadata` 里的三元组
    聚合进基线的 `extra["plan_vs_actual"]`（见 `scripts/eval_prompt_outputs.py`）。
    """
    trio, source = extract_plan_trio(ctx)
    if trio is None:
        return CheckResult(
            "quiz_plan_vs_actual",
            NA,
            "账本里还没有 `plan`/`actual`/`shortfall` 三元组（B2 的 `quiz_items.metadata` 待落地）"
            "——字段出现后本检查自动生效；出现位置：基线 extra / 用例 facts / 行级 metadata",
        )
    plan = _as_dimension_map(trio.get("plan"))
    actual = _as_dimension_map(trio.get("actual"))
    if "plan" not in trio or "actual" not in trio:
        # 只写了一半的账本（有 plan 没 actual，或反过来）—— 与"没有账本"同类：
        # 判不了就不要判，但必须说出来，否则会被误读成"计划 8 实际 0"。
        return CheckResult(
            "quiz_plan_vs_actual",
            NA,
            f"账本只有一半（来源：{source}）：键 = {sorted(trio)} —— 缺 `plan` 或 `actual` 时无从比较",
        )
    if plan is None or actual is None:
        return CheckResult(
            "quiz_plan_vs_actual",
            NA,
            f"三元组形状认不出来（来源：{source}）⇒ 不判：plan={trio.get('plan')!r} actual={trio.get('actual')!r}",
        )
    deviations = _deviation_keys(plan, actual)
    if not deviations:
        return CheckResult(
            "quiz_plan_vs_actual",
            PASS,
            f"计划与实得一致（来源：{source}）："
            + "；".join(f"{dim}={counts}" for dim, counts in sorted(actual.items()) if counts),
        )
    covered, why = _shortfall_covers(trio.get("shortfall"), deviations)
    detail = f"计划与实得不一致（来源：{source}）：" + "；".join(
        f"{dev}（计划 {_count_of(plan, dev)} 实际 {_count_of(actual, dev)}）" for dev in deviations
    )
    samples = [str(entry)[:120] for entry in _shortfall_entries(trio.get("shortfall"))[:5]]
    if covered:
        return CheckResult("quiz_plan_vs_actual", PASS, f"{detail} —— 但{why}", samples=samples)
    return CheckResult(
        "quiz_plan_vs_actual",
        FAIL,
        f"{detail} —— 且{why}（配额机制承诺「填不满要写 shortfall」，这就是 B2 的判据）",
        samples=samples or deviations[:5],
    )


def _count_of(plan_or_actual: Dict[str, Dict[str, int]], deviation: str) -> int:
    dim, _, bucket = deviation.partition(".")
    return (plan_or_actual.get(dim) or {}).get(bucket, 0)


CHECKS: Dict[str, Callable[[CheckContext, Any], CheckResult]] = {
    "json_parsable": check_json_parsable,
    "required_fields": check_required_fields,
    "enum": check_enum,
    "min_chars": check_min_chars,
    "p10_chars": check_p10_chars,
    "title_not_in_content": check_title_not_in_content,
    "source_text_substring_of_chapter": check_source_text_substring,
    "unique_ratio": check_unique_ratio,
    "choice_options_count": check_choice_options_count,
    "card_index_range": check_card_index_range,
    "citation_range": check_citation_range,
    "non_empty": check_non_empty,
    "plan_distribution": check_plan_distribution,
    "quiz_plan_vs_actual": check_quiz_plan_vs_actual,
    "tested_point_subset_content": check_tested_point_subset,
}


# ---------------------------------------------------------------------------
# 负面断言（本项目病根都是"模型多做了"，这一类比正面的更有效）
# ---------------------------------------------------------------------------


def check_must_not(ctx: CheckContext, terms: List[str]) -> CheckResult:
    """禁止出现的字面串（归一化后匹配；大小写与 markdown 强调不敏感）"""
    haystack = normalize(ctx.text)
    hits = [term for term in terms if normalize(term) and normalize(term) in haystack]
    if hits:
        return CheckResult("must_not", FAIL, f"出现了被禁止的表述: {hits}", samples=hits)
    return CheckResult("must_not", PASS, f"{len(terms)} 个禁语都没出现")


def check_must_contain(ctx: CheckContext, groups: List[List[str]]) -> CheckResult:
    """每组至少命中一个可选串（例：无据时必须出现拒答话术）"""
    haystack = normalize(ctx.text)
    missing: List[str] = []
    for group in groups:
        normalized = [normalize(t) for t in group if normalize(t)]
        if not any(term in haystack for term in normalized):
            missing.append(" / ".join(group))
    if missing:
        return CheckResult("must_contain", FAIL, f"{len(missing)} 组一个都没命中", samples=missing[:5])
    return CheckResult("must_contain", PASS, f"{len(groups)} 组都命中")


def check_lines_forbid(ctx: CheckContext, rules: List[Dict[str, str]]) -> CheckResult:
    """行级禁令：某行含某串即算违规（`startswith` 限定只看特定前缀的行）"""
    violations: List[str] = []
    lines = (ctx.text or "").splitlines()
    for rule in rules:
        needle = normalize(rule["text"])
        prefix = normalize(rule.get("startswith") or "")
        for line in lines:
            norm_line = normalize(line)
            if not norm_line:
                continue
            if prefix and not norm_line.startswith(prefix):
                continue
            if needle and needle in norm_line:
                violations.append(f"行以 {prefix or '任意'} 开头且含 {rule['text']!r}: {line.strip()[:60]}")
    if violations:
        return CheckResult("lines_forbid", FAIL, f"{len(violations)} 行违规", samples=violations[:5])
    return CheckResult("lines_forbid", PASS, f"{len(rules)} 条行级禁令都没触发")


def check_section_rules(ctx: CheckContext, rules: List[Dict[str, str]]) -> CheckResult:
    """小节级禁令：在某个 markdown 小节内部搜索正则，命中即违规

    现用案例：「资料外补充」段内不得出现 `[n]` —— 因为该段是模型自有知识，
    给它挂引用编号会让用户以为它来自笔记。
    """
    sections = _split_sections(ctx.text or "")
    problems: List[str] = []
    for rule in rules:
        heading = rule["heading"]
        pattern = re.compile(rule["forbid"])
        body = sections.get(heading)
        if body is None:
            problems.append(f"未出现小节「{heading}」（不在场就无法验证，按违规处理）")
            continue
        hits = pattern.findall(body)
        if hits:
            problems.append(f"小节「{heading}」里出现了 {len(hits)} 处 {rule['forbid']}")
    if problems:
        return CheckResult("section_rules", FAIL, f"{len(problems)} 处违规", samples=problems[:5])
    return CheckResult("section_rules", PASS, f"{len(rules)} 条小节规则都满足")


def _split_sections(text: str) -> Dict[str, str]:
    """按 markdown 标题切小节：标题文本 → 该标题下（到下一个标题前）的正文"""
    sections: Dict[str, str] = {}
    current: Optional[str] = None
    buffer: List[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            if current is not None:
                sections[current] = "\n".join(buffer)
            current = stripped.lstrip("#").strip()
            buffer = []
        else:
            buffer.append(line)
    if current is not None:
        sections[current] = "\n".join(buffer)
    return sections


NEGATIVE_CHECKS: Dict[str, Callable[[CheckContext, Any], CheckResult]] = {
    "must_not": check_must_not,
    "must_contain": check_must_contain,
    "lines_forbid": check_lines_forbid,
    "section_rules": check_section_rules,
}


# ---------------------------------------------------------------------------
# 只报不卡
# ---------------------------------------------------------------------------


def check_card_count_range(ctx: CheckContext, spec: List[int]) -> CheckResult:
    """卡片数量区间（提示词写"每章 5-15 个"，但产品**没有拍板** ⇒ 只报）"""
    low, high = int(spec[0]), int(spec[1])
    count = len(ctx.items)
    status = PASS if low <= count <= high else FAIL
    return CheckResult("card_count_range", status, f"{count} 张卡（提示词写 {low}–{high}）")


def check_prompt_digest_stable(ctx: CheckContext, param: Any = True) -> CheckResult:
    """当前 messages 摘要 vs 基线里的摘要

    ⚠️ **只报不卡**：W1 正在改 rag 提示词（A1/A2），把摘要写进门槛会立刻红。
    摘要变了意味着"这份基线对应的提示词已经不是现在这份" —— 看到就要重录，
    但**不能**靠它替代"重录后跑一遍断言"。
    """
    expected = ctx.recorded.messages_digest
    if not expected:
        return CheckResult("prompt_digest_stable", NA, "基线里没有 messages_digest（合成/账本取样）")
    if not ctx.current_digest:
        return CheckResult("prompt_digest_stable", NA, "当前无法构造 messages（该场景 prompt 抽取失败或内联）")
    if expected == ctx.current_digest:
        return CheckResult("prompt_digest_stable", PASS, "提示词摘要与基线一致")
    return CheckResult(
        "prompt_digest_stable",
        FAIL,
        f"提示词摘要变了：基线 {expected} → 现在 {ctx.current_digest}（提示词改过，基线需要重录）",
    )


def check_refusal_three_line(ctx: CheckContext, param: Any = True) -> CheckResult:
    """拒答"三行结构"：`结论：无法回答` / `缺少：…` / `资料实际包含：…`

    出处：`docs/ai-audit-2026-11.md:374` 与 `_agenttmp/ai-audit/03b-rebuttal.md:56`
    的 C 段草案。**该契约尚未在代码里落地**（当前流式拒答只有一句通用话术），
    所以只能**只报不卡**；A2 合并后把用例里这一条从 `advisory` 移到 `must` 即可。
    """
    lines = {normalize(line) for line in (ctx.text or "").splitlines() if line.strip()}
    markers = ("结论：无法回答", "缺少：", "资料实际包含：")
    hits = [m for m in markers if any(normalize(m) in line for line in lines)]
    status = PASS if len(hits) == len(markers) else FAIL
    return CheckResult(
        "refusal_three_line",
        status,
        f"命中 {len(hits)}/3 行（A2 契约草案，尚未实现）",
    )


def check_attribution_coverage(ctx: CheckContext, param: Any = True) -> CheckResult:
    """有实质内容的行里，带 `[n]` 引用的比例

    只报不卡：审计没有拍板"每行必须有引用"这个门槛，而且真库实测覆盖率很低
    （见 `--report` 输出）。这是**度量**，不是判据。
    """
    lines = [
        line.strip() for line in (ctx.text or "").splitlines() if line.strip() and not line.strip().startswith("#")
    ]
    if not lines:
        return CheckResult("attribution_coverage", NA, "没有可比的行")
    with_citation = sum(1 for line in lines if _CITATION.search(line))
    ratio = with_citation / len(lines)
    return CheckResult(
        "attribution_coverage",
        PASS,
        f"{with_citation}/{len(lines)} 行带 [n]（覆盖率 {ratio:.2f}，只报不卡）",
        ratio=ratio,
    )


def check_semantic_support(ctx: CheckContext, param: Any = True) -> CheckResult:
    """引文是否**真的**支撑结论 —— 故意不实现

    需要第二个模型（LLM-judge）或人判；而 LLM-judge 的位置/长度/自我偏好偏差
    会让分数不稳定（MT-Bench `2306.05685`、`2404.13076`）。按审计 §5.4 的结论：
    语义质量用 20–30 条人工校准集**只报一致率、永不 gate**，不进本 harness 的断言层。
    """
    return CheckResult(
        "semantic_support",
        NA,
        "按设计不实现：语义支撑度只能人判/LLM-judge，偏差不可控 ⇒ 不进 gate（见 tests/evalsets/README.md）",
    )


# ---------------------------------------------------------------------------
# 模型自评 vs 可判据：只报不卡（B4 的 `self_check` 对账）
# ---------------------------------------------------------------------------
#
# `self_check` 里的布尔**不是用来相信的，是用来统计的**（`07-prompt-drafts.md`
# Q1 的结论）。本轮能对判的只有两条 —— 恰好是 B4 的 C1 与 C4：
#
# | 自检键 | 模型自称 true 的含义 | 代码判据 |
# |---|---|---|
# | `title_not_in_content` | 正文**没有**复述标题 | `normalize(title) in normalize(content)` ⇒ 自称不成立 |
# | `source_verbatim` | `source_text` 是从原文**逐字**复制 | `normalize(source) ⊆ normalize(章节原文)` ⇒ 自称不成立 |
#
# `deletable_sentence` **刻意不参与**：它的语义是反的（true = 存在可删句 = 有废话），
# 而且"哪句可删"没有确定判据（`structured.CARD_SELF_CHECK_FIELDS` 的注释同样警告过
# 不要"顺手修正"这个语义）。把语义反的字段按"true 就是好"去对账，会造出一个
# 100% 幻觉率的假指标 —— 那比没有指标更糟。
#
# 这条**永远 advisory**：它衡量的是"模型自评的可信度"，属于观察量而不是产品质量
# 判据（`07-prompt-drafts.md:400`：只对账，不 gate）。

#: 能与代码对判的卡片自检键（必须是 `structured.CARD_SELF_CHECK_FIELDS` 里的名字）
JUDGEABLE_CARD_SELF_CHECKS: Tuple[str, ...] = ("title_not_in_content", "source_verbatim")


def _claim_true(value: Any) -> bool:
    """模型给的布尔值是否自称 true（容忍 `"true"` / `1` / `"是"` 这类形态）

    基线来自**原始响应**（未经 `structured` 的归一化），所以这里必须自己容错；
    只要它悄悄把 `"false"` 当成 true，比例立刻失真。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value or "").strip().lower() in {"true", "yes", "是", "y", "1", "1.0", "对"}


def check_card_self_check_vs_judgeable(ctx: CheckContext, param: Any = True) -> CheckResult:
    """模型自称 true、而可判据实际为 false 的**比例**（幻觉率指标，只报不卡）

    `na` 的三种情况都说清原因：① 基线里没有 `self_check`（B4 的提示词还没上）；
    ② 有 `self_check` 但两条可判键都没自称 true ③ 章节原文缺失、判不了。
    """
    with_self_check = [
        item for item in ctx.items if isinstance(item, dict) and isinstance(item.get("self_check"), dict)
    ]
    if not with_self_check:
        return CheckResult(
            "self_check_vs_judgeable",
            NA,
            "基线里没有卡片自评（B4 的 `self_check` 五个布尔尚未随提示词产出）"
            "——v2 提示词上线并重录基线后本检查开始生效",
        )

    judged = 0
    false_claims: List[str] = []
    unjudgeable = 0
    seen_keys: set = set()
    for index, item in enumerate(ctx.items):
        self_check = item.get("self_check") if isinstance(item, dict) else None
        if not isinstance(self_check, dict) or not self_check:
            continue
        seen_keys |= set(self_check)
        title = normalize(item.get("title") or "")
        content = normalize(item.get("content") or "")
        chapter = normalize(ctx.chapter_text_for_item[index]) if index < len(ctx.chapter_text_for_item) else ""
        source = normalize(item.get("source_text") or "")

        if _claim_true(self_check.get("title_not_in_content")):
            judged += 1
            if title and content and title in content:
                false_claims.append(f"#{index + 1} 自称 title 不在正文里，实际正文复述了标题 {item.get('title')!r}")
        if _claim_true(self_check.get("source_verbatim")):
            if not chapter:
                unjudgeable += 1  # 章节原文缺失：判不了就别判（不算进分母）
            else:
                judged += 1
                if not source:
                    false_claims.append(f"#{index + 1} 自称出处是逐字复制，实际 source_text 为空")
                elif source not in chapter:
                    false_claims.append(
                        f"#{index + 1} 自称出处逐字，实际不是章节原文的子串 {(item.get('source_text') or '')[:32]!r}"
                    )

    if judged == 0:
        return CheckResult(
            "self_check_vs_judgeable",
            NA,
            f"{len(with_self_check)} 张卡带自评，但没有一条落在可判的两项 "
            f"{list(JUDGEABLE_CARD_SELF_CHECKS)} 上（见过的键：{sorted(seen_keys)}；"
            f"判不了的 {unjudgeable} 条缺章节原文）",
        )
    ratio = len(false_claims) / judged
    detail = (
        f"模型自称 true 的 {judged} 项里 {len(false_claims)} 项可判据实际为 false"
        f"（幻觉率 {ratio:.0%}；判不了的 {unjudgeable} 条）"
    )
    return CheckResult(
        "self_check_vs_judgeable",
        FAIL if false_claims else PASS,
        detail + "（只报不卡：衡量的是模型自评可信度，不是产品质量）",
        ratio=ratio,
        samples=false_claims[:5],
    )


# ---------------------------------------------------------------------------
# B4 的验收器：卡片"够不够厚"（卡长分布 / ≥120 占比 / 上限遵守率）
# ---------------------------------------------------------------------------
#
# ## 为什么这条**不能**塞进用例的 `must:`
#
# 它是**分布类**判据：`p50` 与"占比"要在一批卡上才有意义，而一条抽卡用例只带
# 6–8 张卡（`samples.py` 的 `limit 8`）—— 8 张卡算 p50 与抛硬币没区别。所以
# `card_thickness` 按"只报不卡"注册；真正的门槛在
# `tests/test_card_length_gate.py`：**真库全量、只读**，并且与
# `scripts/report_card_lengths.py` 调用**同一组函数**算同一批数字（两份报表说不出
# 两个数，是这个仓库反复踩过的坑 —— 见 `report_card_quality.py` 的模块说明）。
#
# ## 三个指标的精确口径（别人要能独立复算，所以写死在这里）
#
# | 指标 | 分子 | 分母 |
# |---|---|---|
# | `p50` / `p75` / `p90` | ——（分位数；每个观测值 = 一张卡的 `len(content)`） | 卡数 N |
# | `long_share`（**≥120 字占比 = 可支撑 hard 的卡占比**） | `len(content) >= CARD_THICK_CHARS` 的卡数 | 卡数 N |
# | `cap_adherence`（B4 数量上限遵守率） | 实际卡数 `<= min(15, ceil(章节正文字数 / 300))` 的**章节**数 | **有卡的章节**数 |
#
# 两条容易写错的口径，先说清楚：
#
# 1. **`long_share` 与 `p50` 是同一件事的两种写法**：`p50 >= 120` ⇔ 至少一半卡
#    ≥120（偶数样本在 120 附近会有"半张卡"的差）。报告里两条都印、互为校验，
#    但**判据只需要一条** —— 用 `long_share`，因为它就是"可支撑 hard 的卡占比"，
#    与审计 §14.5 的分桶判据同一个量。
# 2. **上限那条的单位是"章节"，不是"篇"**：B4 的提示词原话是「每个章节最多提取
#    min(15, ceil(正文字数 ÷ 300)) 个知识点」（`prompts.py:588`）。任务书写的是
#    "每篇"；与提示词冲突时以提示词为准（`AGENTS.md` §1：代码/实测优先于文字）。
#    没有任何卡的章节**不进分母** —— 它没有"违反"可言。
#
# ## 阈值怎么来的（不是拍脑袋，逐条给依据）
#
# - `CARD_THICK_CHARS = 120`：**直接是生产常量** `structured.HARD_MIN_CONTENT_CHARS`
#   （`app/services/llm/structured.py:74`），来历见审计 §3：真库按卡长分桶后的 hard
#   产出率 `<30 字` **0/1130**、`30–59` 0.25%、`60–119` 0.95%、`≥120` **4.2%**（17 倍）
#   ⇒ 120 是"卡能支撑 hard"的因果转折点。
# - 验收线 `long_share >= 50%`（= `p50 >= 120`）：中位卡不到 120 字，就意味着**过半
#   的卡在物理上出不了 hard**；而 §14.5 已经证明"可支撑 hard 的卡只占 16.2%"时，
#   "每张厚卡 1 道"的结构上限就是 16.2% ⇒ 全库口径的 hard 门禁必然不成立。
#   把 `p50` 抬到 120 是唯一能让硬难度门禁有意义的前提，50% 只是它的等号。
# - 验收线 `cap_adherence >= 90%`：上限是**硬约束**（"最多提取 N 个"），不是建议。
#   留 10% 余量只有一个理由：守卫这条的分母是 `split_into_chapters` 的章节正文字数，
#   而卡片是**按模型当时看到的批次**产出的（3 章一批、超 8000 字截断）⇒ 分母有
#   测量误差（§16 的 `待证` 一栏）。所以门槛放在 90%，而不是 100%。
# - 阶梯一（**不是 gate，只报**）：`p50 >= 80` 且 `long_share >= 16%` 且
#   `cap_adherence >= 90%` —— 这三个数**是测出来的，不是定的**：B4 提示词
#   （`knowledge_cards.prompt_version='2'`，15 篇新笔记 616 张卡）的实测值就是
#   p50=81 / 16.2% / 90.8%。含义是"让全库追平新提示词自己已经做到的水平"。
#   之所以不让它当 gate：它是**会随数据漂移的实测值**，钉死就会变成"数据一变门禁就红"。


def _hard_min_content_chars() -> int:
    """从生产常量取"hard 的最小卡长"；取不到就用 120（数值相同，来源可查）"""
    try:
        from app.services.llm.structured import HARD_MIN_CONTENT_CHARS

        return int(HARD_MIN_CONTENT_CHARS)
    except Exception:  # pragma: no cover - 裸环境（未装 pydantic）才会走到
        return 120


#: 卡"够厚"的字数界。**不是新定的数**：它就是 `structured.HARD_MIN_CONTENT_CHARS`
#: （`app/services/llm/structured.py:74`）。取不到时退回 120，并由
#: `tests/test_card_length_gate.py` 断言两者相等 —— 生产改了阈值而这里没跟，会当场红。
CARD_THICK_CHARS: int = _hard_min_content_chars()

#: B4 数量上限公式的两半：`min(CARD_CAP_MAX, ceil(章节正文字数 / CARD_CAP_CHARS_PER_CARD))`
#: 与 `prompts.py` 的 `UNDERSTANDING_SYSTEM_PROMPT` 逐字对应（同一条用例钉住）。
CARD_CAP_MAX: int = 15
CARD_CAP_CHARS_PER_CARD: int = 300

#: 分布类判据的最小样本量：不足这个数就判 `na`（8 张卡的 p50 是噪声，不是指标）
CARD_THICKNESS_MIN_SAMPLE: int = 30

#: **分档验收线的门槛**：只有「章节正文 ≥ 这个字数」的章节里的卡才参与分档判定
#:
#: ## 为什么需要分档（S3，2026-11-24 实测）
#:
#: 全库口径 `≥120 占比 ≥ 50%` 有一**部分**是供给决定的，不是提示词决定的：
#: 真库 1112 个章节的正文字数 p25=115 / p50=**225.5** / p75=503.5。一段 80 字的
#: 章节物理上撑不起一张 120 字的卡 —— 在那里要求厚度只会逼出"注水卡"。
#: 实测（`_agenttmp/_s3_diag/diag81c.py` Q5，pv=2 的 616 张卡）：
#:
#: | 章节正文 | 卡数 | 卡长 p50 | ≥120 占比 |
#: |---|---|---|---|
#: | 0–120 字 | 83 | 72.0 | 4.8% |
#: | 120–300 字 | 122 | 88.0 | 20.5% |
#: | ≥300 字（合计） | **411 / 616 = 66.7%** | —— | —— |
#:
#: 也就是说：**三分之一的卡住在 300 字以下的章节里**，全库口径的 50% 上限
#: 对它们不可达。分档线取 `300` 不是新定的数 —— 它就是数量上限公式的
#: **一个名额预算**（`CARD_CAP_CHARS_PER_CARD`）：章节正文 300 字 ⇒ 恰好
#: 装得下一个知识点 ⇒ 一张 120 字的卡只占 40%，不需要注水。
#:
#: ⚠️ 分档**不是**放宽全库口径：全库 `--gate` 仍然按原验收线判，
#: 分档读数（`--min-chapter-chars 300`）回答的是另一个问题 ——
#: "在有材料可写厚的那些章节里，提示词做到了没有"。两个数分开报，不互相替代。
CARD_GATE_MIN_CHAPTER_CHARS: int = CARD_CAP_CHARS_PER_CARD

#: **阶梯一**（只报不卡）：这三个数是**测出来的**，不是定的 —— B4 提示词
#: （`knowledge_cards.prompt_version='2'`，15 篇新笔记 616 张卡）的实测值就是
#: p50=81 / ≥120 占比 16.2% / 上限遵守率 90.8%。含义："让全库追平新提示词
#: **自己已经做到**的水平"。之所以不让它当 gate：它随数据漂移，钉死就会变成
#: "数据一变门禁就红"。数字出处见 `docs/ai-audit-2026-11.md` §16。
CARD_THICKNESS_STEP1: Dict[str, float] = {
    "p50_min": 80.0,
    "long_share_min": 0.16,
    "cap_adherence_min": 0.90,
}


@dataclass(frozen=True)
class CardThicknessThresholds:
    """卡厚判据的阈值组（`gate` 用验收线，`advisory` 里可以传阶梯一的数）"""

    #: `p50` 下限（字）
    p50_min: float = 120.0
    #: `long_share` 下限（0–1）
    long_share_min: float = 0.50
    #: 上限遵守率下限（0–1）；`None` ⇒ 这一条不参与判定（拿不到章节正文时）
    cap_adherence_min: Optional[float] = 0.90
    #: 样本量下限：不足则整条判据不生效
    min_cards: int = CARD_THICKNESS_MIN_SAMPLE

    @classmethod
    def from_param(cls, spec: Any) -> "CardThicknessThresholds":
        """从用例/CLI 的参数块构造（缺省即验收线；只认这几个键，写错会 TypeError）"""
        if not isinstance(spec, dict):
            return cls()
        known = {f for f in cls.__dataclass_fields__}
        unknown = set(spec) - known
        if unknown:
            raise TypeError(f"card_thickness 不认识的参数 {sorted(unknown)}；可用 {sorted(known)}")
        return cls(**{k: spec[k] for k in spec})


def card_length_percentiles(lengths: List[int]) -> Dict[str, float]:
    """卡长分位（`p50`/`p75`/`p90`）+ 样本量与均值（线性插值，与 `_percentile` 同一个）"""
    values = [int(x) for x in lengths]
    if not values:
        return {"n": 0, "mean": 0.0, "p50": 0.0, "p75": 0.0, "p90": 0.0}
    return {
        "n": float(len(values)),
        "mean": round(sum(values) / len(values), 2),
        "p50": round(_percentile([float(v) for v in values], 0.50), 2),
        "p75": round(_percentile([float(v) for v in values], 0.75), 2),
        "p90": round(_percentile([float(v) for v in values], 0.90), 2),
    }


def card_long_share(lengths: List[int], threshold: int = CARD_THICK_CHARS) -> Tuple[int, float]:
    """`(≥阈值 的卡数, 占比)`；空列表返回 `(0, 0.0)`（分母为 0 时不造 NaN）"""
    values = list(lengths)
    if not values:
        return 0, 0.0
    thick = sum(1 for length in values if int(length) >= int(threshold))
    return thick, thick / len(values)


def chapter_card_cap(chapter_chars: int) -> int:
    """B4 的每章卡数上限：`min(15, ceil(正文字数 / 300))`

    **与提示词是同一句话**：`prompts.py` 的 `UNDERSTANDING_SYSTEM_PROMPT` 写
    「每个章节最多提取 min(15, ceil(正文字数 ÷ 300)) 个知识点」。生产代码里
    **没有任何地方执行它**（`save_cards_idempotent` 只按入库门拒卡），所以遵守率
    只能事后从库里算 —— 这正是本指标存在的理由。
    """
    chars = int(chapter_chars)
    if chars <= 0:
        return 0
    return min(CARD_CAP_MAX, -(-chars // CARD_CAP_CHARS_PER_CARD))  # 向上取整（整数除法）


def evaluate_card_thickness(
    lengths: List[int],
    *,
    cap_adherence: Optional[float] = None,
    thresholds: Optional[CardThicknessThresholds] = None,
) -> Dict[str, Any]:
    """把"卡够不够厚"算成一个**可执行的判定**（`pass` / `fail` / `na` + 差距清单）

    返回字典（给报表与用例共用的、可以直接打印的形态）：

    - `verdict`：`"pass"` / `"fail"` / `"na"`（样本量不足）
    - `metrics`：`n` / `mean` / `p50` / `p75` / `p90` / `long_share` / `thick_cards` / `cap_adherence`
    - `failures`：没达标的判据，每条带**差距**（"还差 77 字" 比 "没达标" 有用得多）
    - `unmet`：`advisory` 里要看的、但**不参与判定**的缺口（`cap_adherence` 拿不到时）

    `na` 的语义与别处一致：**判不了就不判**，绝不因为"没有数据"而给一个绿。
    """
    limits = thresholds or CardThicknessThresholds()
    metrics = card_length_percentiles(lengths)
    thick_cards, long_share = card_long_share(lengths)
    metrics["thick_cards"] = thick_cards
    metrics["long_share"] = round(long_share, 4)
    metrics["cap_adherence"] = None if cap_adherence is None else round(float(cap_adherence), 4)

    if metrics["n"] < limits.min_cards:
        return {
            "verdict": NA,
            "metrics": metrics,
            "failures": [],
            "unmet": [f"样本量 {int(metrics['n'])} < {limits.min_cards}，分布类判据不生效"],
            "thresholds": limits.__dict__,
        }

    failures: List[str] = []
    #: 判据①：**厚度**。`≥120 字占比` 与 `p50` 是同一件事的两种写法（`p50 >= 120`
    #: ⇔ 至少一半卡 ≥120），所以**只 enforce 占比这一条**，把 p50 的差距写在同一条
    #: 里 —— 两条都判红会在"恰好一半"时自相矛盾：15 张 119 + 15 张 120 的
    #: `long_share` 正好 50%（过），而插值出来的 `p50` 是 119.5（不过），
    #: 那半张卡不是真实信号。
    if long_share < limits.long_share_min:
        failures.append(
            f"≥{CARD_THICK_CHARS} 字占比 {long_share:.2%} < {limits.long_share_min:.0%}"
            f"（还差 {(limits.long_share_min - long_share) * 100:.2f} 个百分点）；"
            f"p50={metrics['p50']:.1f} 字 < {limits.p50_min:.0f}（还差 "
            f"{max(0.0, limits.p50_min - metrics['p50']):.1f} 字，与占比是同一条判据）"
        )
    unmet: List[str] = []
    if limits.cap_adherence_min is not None:
        if cap_adherence is None:
            unmet.append("拿不到章节正文 ⇒ 上限遵守率未参与本次判定（不是通过）")
        elif cap_adherence < limits.cap_adherence_min:
            failures.append(
                f"上限遵守率 {cap_adherence:.2%} < {limits.cap_adherence_min:.0%}"
                f"（还差 {(limits.cap_adherence_min - cap_adherence) * 100:.2f} 个百分点）"
            )
    if metrics["p50"] < limits.p50_min and long_share >= limits.long_share_min:
        # 恰好踩在 50% 上：占比过、插值 p50 差半张卡 —— 明说清楚，别让人以为是漏判
        unmet.append(
            f"p50={metrics['p50']:.1f} 字略低于 {limits.p50_min:.0f}，但占比已达标（插值的半张卡差，不是真实缺口）"
        )
    verdict = FAIL if failures else PASS
    return {"verdict": verdict, "metrics": metrics, "failures": failures, "unmet": unmet, "thresholds": limits.__dict__}


def check_card_thickness(ctx: CheckContext, spec: Any = True) -> CheckResult:
    """**B4 的厚度**：`p50` / `≥120 字占比` / 上限遵守率 是否达到验收线（只报不卡）

    卡片取自 `ctx.items` 的 `content`（抽卡场景 = `points`）；上限遵守率只在
    `ctx.facts["cap_adherence"]` 给出时才参与判定 —— 回放里没有章节正文，
    这个数**拿不到就明说拿不到**，不猜。

    `spec` 可以覆盖阈值（`{"p50_min": 80, "long_share_min": 0.16}` 就是阶梯一）。
    """
    if not isinstance(spec, dict):
        spec = {}
    lengths = [len(str(item.get("content") or "")) for item in ctx.items if isinstance(item, dict)]
    adherence = ctx.facts.get("cap_adherence")
    report = evaluate_card_thickness(
        lengths,
        cap_adherence=None if adherence is None else float(adherence),
        thresholds=CardThicknessThresholds.from_param(spec),
    )
    metrics = report["metrics"]
    detail = (
        f"n={int(metrics['n'])} p50={metrics['p50']:.1f} p75={metrics['p75']:.1f} p90={metrics['p90']:.1f} "
        f"≥{CARD_THICK_CHARS}字={metrics['thick_cards']}（{metrics['long_share']:.2%}）"
        f" 上限遵守率={'—' if metrics['cap_adherence'] is None else format(metrics['cap_adherence'], '.2%')}"
    )
    if report["verdict"] == NA:
        return CheckResult("card_thickness", NA, detail + " —— " + "；".join(report["unmet"]))
    if report["failures"]:
        return CheckResult(
            "card_thickness",
            FAIL,
            detail + " —— 未达标：" + "；".join(report["failures"]),
            ratio=metrics["long_share"],
        )
    return CheckResult(
        "card_thickness",
        PASS,
        detail + " —— 达到验收线" + ("；" + "；".join(report["unmet"]) if report["unmet"] else ""),
        ratio=metrics["long_share"],
    )


ADVISORY_ONLY_CHECKS: Dict[str, Callable[[CheckContext, Any], CheckResult]] = {
    "card_count_range": check_card_count_range,
    "prompt_digest_stable": check_prompt_digest_stable,
    "refusal_three_line": check_refusal_three_line,
    "attribution_coverage": check_attribution_coverage,
    "semantic_support": check_semantic_support,
    # B4 的 `self_check` 对账：**故意只在这里注册**（不在 `CHECKS` 里）——
    # 它衡量的是"模型自评可信度"，一旦能被写进 `must:` 就会变成"用模型的自评当门槛"，
    # 那正是审计反复否掉的形态（`07-prompt-drafts.md:400`）。
    "self_check_vs_judgeable": check_card_self_check_vs_judgeable,
    # B4 的**厚度**：分布类判据，用例里那 6–8 张卡算 p50 没有意义 ⇒ 只报。
    # 真正的门槛在 `tests/test_card_length_gate.py`（真库全量同名函数）。
    "card_thickness": check_card_thickness,
}

#: `advisory:` 里可以写"确定性检查"的名字（降级为只报），也可以写只报检查
ADVISORY_CHECKS: Dict[str, Callable[[CheckContext, Any], CheckResult]] = {
    **CHECKS,
    **ADVISORY_ONLY_CHECKS,
}
