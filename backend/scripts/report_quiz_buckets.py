#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""重跑后的**分桶判据**报表（只读，零 token）

主人 2026-11-23 批准把 `hard ≥ 5%`（全库）换成分桶判据：
`≥120 字卡 hard ≥ 25%` 且 `<120 字卡 hard = 0`（审计 §14.5：全库 5% 这条
结构上限只有 16.2%，用全库口径卡它只会把 B4 的活误判成 v4 的锅）。

本脚本给三条指标（对应审计 §14.2），并按 `prompt_version` 分组对照：

| 指标 | 口径 |
|---|---|
| hard 占比 | 按**卡正文长度**分桶（`<120` / `≥120`）：桶内 hard 数 / 桶内题数 |
| `shortfall` 归属 | **读行上的结构化字段**（`source` / `cause` / `origin` / `claims` / `judgements` / `mixed` / `unverifiable` / `corroborated_via`），没结构才算仲裁（见下） |
| `hops≥3 且 <120` 违规数 | 难度特征里 `hops>=3` 但卡正文 <120 字的题数（**该为 0**：那是封顶兜底在起作用） |

# `shortfall` 归属：**读结构，不猜关键词**（2026-11-25，V2 重写）

旧版本（`:50-87` 的 `_CODE_CAP_PATTERNS`）用正则猜一条 `shortfall` 是"代码约束"还是
"模型判断"，于是产出了「语义 `code_cap` 381（40.4%）」这个数。S2 逐条读原文后确认它
**不应再被引用**，真库（942 条）实测三条硬缺陷：

| 缺陷 | 真库实测 |
|---|---|
| 关键词把**纯模型判断**算成 `code_cap` | **93 条**：正文在说"信息量不足 / hops 达不到 / `short_answer×easy` 互斥"，只因句子里带「上限 / 最多 / 本组 / 配额」就被判成代码约束 |
| **legacy 行被折进某一侧** | **370 条**连 `cause` 字段都没有（`classify_shortfall_entry` 从未跑过它们），旧口径按关键词猜、S2 的离线重算按分类器猜 —— 两条路都在替这些行"代填"归属 |
| 只说"谁多谁少"，不说**证据强弱** | `plan` 级复核只证"额度就是 `per_card`"，**不证**"确实已用满"；把它当强证据读，就会把弱证据读成定论 |

现在的判据（顺序即优先级）：

1. **读行上已有的结构化字段**（`source` / `cause` / `origin` / `claims` / `judgements` /
   `mixed` / `unverifiable` / `corroborated_via`）—— 主口径只有这一个；
2. **没有 `cause` 的 legacy 行单列 `legacy_untriaged`**，不并进 `code` 也不并进 `model`：
   它们既不是"模型判断"也不是"代码约束"，是"**分类器没跑过**"，混进任何一侧都是伪造；
3. **关键词表降级为仲裁**：只对"行上没有任何结构化字段"的条目生效，输出一律带
   `(keyword-inferred, 不可作为语义口径)`；旧口径**改名**成 `code_cap_by_keyword`，
   让名字自己说明它不是语义口径（旧名 `classify_shortfall_reason` 已删除 ——
   名字里不带 `by_keyword` 正是它被当成语义口径用的原因）；
4. **必须带 `corroborated_via` 分布**，并把"断言了代码侧事实却核不了"与"本来就没有
   代码侧断言、不需要复核"**分开**数：前者是 `unverifiable`，后者不是。

行上缺 `claims` / `judgements` / `mixed` / `unverifiable` / `corroborated_via` 时
（真库现在**全部**缺 —— 这五个字段是 2026-11-24 那批改动才加的，存量行没有），
报表用 S2 的**唯一**实现 `app.tasks.understand_tasks.classify_shortfall_entry` 重算，
来源标成 `recomputed`：**不自造第二套判据**，也不再拿关键词当真值。

## 与 S2 离线回量的**口径对照**（真库 2026-11-25 实测，942 条）

| 口径 | code | model | legacy | 说明 |
|---|---|---|---|---|
| 旧报表（关键词） | — | — | — | 「语义 `code_cap` 381（40.4%）」← **关键词推断，不可引用** |
| 改前账面（行上 `source` 一列到底） | 409 | 533 | （折进两侧） | 942 条 |
| S2 离线回量 | **668** | 275 | （折进 code） | `942 = 668 + 275`；**668 里含 370 条 legacy** |
| **本报表（读结构）** | **297** | **275** | **370** | `942 = 297 + 275 + 370` |

- `668 = 297 + 370 + 1` —— S2 记的是 **943** 条，比本库多 1 条 **code 侧**行（`待证`：库内
  定位不到，`task_runs` 账本口径不同，metadata 无坏 JSON）；
- `model 275` **两条独立路径同值**（行上记账 / 分类器重算），是这批数字里最硬的一个；
- `mixed 183` / `unverifiable 1` / `corroborated_via: runtime 22 / plan 342 / None 578`
  全部可在"重算口径"复现（见 ④）；
- 结论：**S2 的 668 不是错的，它是"把 370 条 legacy 折进 code"的口径**；换个名字
  （`legacy_untriaged`）之后，同一个库给出的是 297 / 275 / 370。

## 可审计

脚本把每类的**样本原文**打出来，人能一眼看出归类对不对；关键词口径与结构口径的
**冲突条数**（`keyword_code_cap_but_pure_judgement`）也单独打，于是"旧数字为什么错"
本身是可复算的。
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

BACKEND_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB = BACKEND_DIR / "data" / "db" / "engramnote.db"

#: 卡正文长度分桶的界（主人批准的口径：120 字）
SHORT_CARD_CHARS = 120

#: JSON 输出的结构版本：2 = 归属改成"读结构"（旧版是关键词猜测）
SCHEMA = 2

#: legacy 桶名（**没有 `cause` 字段**的行：分类器从未跑过它们）
LEGACY_BUCKET = "legacy_untriaged"

#: 行上可能出现的**结构化归属字段**。报表读这些字段，不猜关键词
STRUCTURED_FIELDS: Tuple[str, ...] = (
    "source",
    "cause",
    "origin",
    "claims",
    "judgements",
    "mixed",
    "unverifiable",
    "corroborated_via",
    "corroborated",
)

#: 五件套里"改后新增、存量行没有"的那几个字段（缺它们才走重算）
DERIVED_FIELDS: Tuple[str, ...] = ("claims", "judgements", "mixed", "unverifiable", "corroborated_via")

#: 关键词推断的**统一标注**：凡由关键词得出的数字都必须带它
KEYWORD_DISCLAIMER = "(keyword-inferred, 不可作为语义口径)"

#: 没有 `per_card` 时的兜底（与 `understand_tasks.DEFAULT_PER_CARD_LIMIT` 同值）
_FALLBACK_PER_CARD = 1

# ---------------------------------------------------------------------------
# 关键词表 —— **已降级为仲裁**（只在"行上没有任何结构化字段"时用）
# ---------------------------------------------------------------------------

#: `shortfall` 原文里的代码约束关键词（顺序即优先级：先判 code_cap）
_KEYWORD_CODE_CAP = (
    r"每卡",
    r"每张卡",
    r"本组",
    r"上限",
    r"最多",
    r"只负责",
    r"不再追加",
    r"已达",
    r"配额",
    r"超出",
    r"不再生成",
)
#: `shortfall` 原文里的"信息量不足"关键词
_KEYWORD_INSUFFICIENT = (
    r"信息量不足",
    r"无法出题",
    r"内容太少",
    r"信息不足",
    r"不足以",
    r"不支撑",
    r"缺少",
    r"无法从中",
    r"过短",
    r"太少",
)

#: 关键词仲裁的四个取值（名字自带 `_by_keyword`：见模块文档第 3 条）
KEYWORD_CODE_CAP_BUCKET = "code_cap_by_keyword"
KEYWORD_INSUFFICIENT_BUCKET = "insufficient_by_keyword"
KEYWORD_OTHER_BUCKET = "other_by_keyword"
KEYWORD_EMPTY_BUCKET = "empty_by_keyword"


def classify_shortfall_reason_by_keyword(reason: str) -> str:
    """按**关键词**猜一条 `shortfall` 的归属 —— **仲裁用，不是语义口径**

    ⚠️ 只在"行上没有任何结构化字段"时才允许调用；返回值自带 `_by_keyword`
    后缀，任何用它算出来的计数都必须带 :data:`KEYWORD_DISCLAIMER`。
    旧名 `classify_shortfall_reason` 已删除：那个名字看不出它是关键词推断。
    """
    text = (reason or "").strip()
    if not text:
        return KEYWORD_EMPTY_BUCKET
    if any(re.search(p, text) for p in _KEYWORD_CODE_CAP):
        return KEYWORD_CODE_CAP_BUCKET
    if any(re.search(p, text) for p in _KEYWORD_INSUFFICIENT):
        return KEYWORD_INSUFFICIENT_BUCKET
    return KEYWORD_OTHER_BUCKET


# ---------------------------------------------------------------------------
# S2 的分类器（唯一实现，只在"行上缺字段"时用来重算）
# ---------------------------------------------------------------------------

#: 代码侧事实的 `cause`（与 `understand_tasks.CODE_CLAIMS` 同义；用常量避免再导入一次）
_CODE_CAUSES = frozenset({"card_cap", "slot_exhausted", "group_scope"})
#: 模型侧判断的 `cause`（与 `understand_tasks.MODEL_JUDGEMENTS` 同义）
_MODEL_CAUSES = frozenset(
    {"hops_insufficient", "content_insufficient", "tested_point_overlap", "type_difficulty_conflict"}
)


def _load_classifier() -> Tuple[Optional[Callable[..., Dict[str, Any]]], int, Optional[str]]:
    """取 `understand_tasks.classify_shortfall_entry`（**不复制一份判据**）

    Returns:
        `(分类函数, per_card 缺省值, 失败原因)`；导入失败时函数为 `None`，
        报表会把"重算"那一栏标成 `unavailable` 而不是静默降级成关键词。
    """
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))
    try:
        from app.tasks.understand_tasks import (  # noqa: PLC0415 - 延迟导入：脚本要能单独跑
            DEFAULT_PER_CARD_LIMIT,
            classify_shortfall_entry,
        )
    except Exception as exc:  # pragma: no cover - 只在依赖缺失/环境损坏时触发
        return None, _FALLBACK_PER_CARD, f"{type(exc).__name__}: {exc}"
    return classify_shortfall_entry, int(DEFAULT_PER_CARD_LIMIT), None


def _keyword_count(n: int, **extra: Any) -> Dict[str, Any]:
    """关键词推断的计数**载荷**：数字与"它不可引用"这件事绑在同一个对象里

    只给数字加一行注脚不够 —— 有人 `jq .shortfall.keyword.counts` 就能把裸数字
    抓走当真值。把标注做成字段的一部分之后，取数的人必然看到
    `"inferred_by": "keyword"` 与 `"usable_as_semantic": false`。
    """
    payload: Dict[str, Any] = {
        "count": n,
        "inferred_by": "keyword",
        "usable_as_semantic": False,
        "note": KEYWORD_DISCLAIMER,
    }
    payload.update(extra)
    return payload


def _card_len(con: sqlite3.Connection, card_id: Optional[str]) -> int:
    if not card_id:
        return 0
    row = con.execute("SELECT length(content) FROM knowledge_cards WHERE id=?", (card_id,)).fetchone()
    return int(row[0] or 0) if row else 0


def _load_meta(raw: Any) -> Dict[str, Any]:
    """`quiz_items.metadata` → dict（坏 JSON 当空，与旧版行为一致）"""
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        loaded = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _per_card_of(plan_meta: Dict[str, Any], fallback: int) -> int:
    """题单里的 `per_card`（离线复核"这张卡的额度就是上限"要用它）"""
    raw = (plan_meta or {}).get("per_card")
    if isinstance(raw, bool) or not isinstance(raw, int):
        return fallback
    return raw if raw > 0 else fallback


def _secondary_view(
    entry: Dict[str, Any],
    *,
    question_type: str,
    plan_meta: Dict[str, Any],
    classify: Optional[Callable[..., Dict[str, Any]]],
    per_card_fallback: int,
) -> Dict[str, Any]:
    """`claims` / `judgements` / `mixed` / `unverifiable` / `corroborated_via` 的视图

    **字段级优先读行**：行上有 `claims`+`judgements` 就用行的（那是 S2 记账时判的），
    否则用 `classify_shortfall_entry` 重算。二者不混用、不取并集 —— 混起来会让
    "这一条到底是谁判的"没法回答。
    """
    has_row_claims = "claims" in entry and "judgements" in entry
    recomputed: Optional[Dict[str, Any]] = None
    classify_error: Optional[str] = None
    if (not has_row_claims or "corroborated_via" not in entry or "unverifiable" not in entry) and classify is not None:
        planned = (plan_meta or {}).get("card_slots") or None
        try:
            recomputed = classify(
                entry,
                question_type=question_type,
                per_card=_per_card_of(plan_meta, per_card_fallback),
                planned_slots=planned,
                # 离线没有运行时 `_CardPlacer`：配额模式下"本组负责哪些知识点"由题单
                # （`plan_meta.card_slots`）声明，于是 `scope_declared` 可复现。
                scope_declared=bool(planned),
            )
        except Exception as exc:  # pragma: no cover - 只在一行畸形/分类器被改签名时触发
            # 一行怪数据不该让整份审计跑不出来；但不许静默 —— 计数并打到报表上
            classify_error = f"{type(exc).__name__}: {exc}"

    if has_row_claims:
        claims = [str(x) for x in (entry.get("claims") or [])]
        judgements = [str(x) for x in (entry.get("judgements") or [])]
        claims_prov = "row"
    elif recomputed is not None:
        claims = [str(x) for x in (recomputed.get("claims") or [])]
        judgements = [str(x) for x in (recomputed.get("judgements") or [])]
        claims_prov = "recomputed"
    else:
        claims, judgements, claims_prov = [], [], "unavailable"

    if "mixed" in entry:
        mixed = bool(entry.get("mixed"))
    else:
        mixed = bool(claims) and bool(judgements)

    if "corroborated" in entry:
        corroborated = entry.get("corroborated")
    elif recomputed is not None:
        corroborated = recomputed.get("corroborated")
    else:
        corroborated = None

    if "unverifiable" in entry:
        unverifiable = bool(entry.get("unverifiable"))
    elif recomputed is not None:
        unverifiable = bool(recomputed.get("unverifiable"))
    else:
        unverifiable = bool(claims) and corroborated is not True

    if "corroborated_via" in entry:
        via = entry.get("corroborated_via")
        via_prov = "row"
    elif recomputed is not None:
        via = recomputed.get("corroborated_via")
        via_prov = "recomputed"
    else:
        via, via_prov = None, "unavailable"

    return {
        "claims": claims,
        "judgements": judgements,
        "claims_provenance": claims_prov,
        "mixed": mixed,
        "unverifiable": unverifiable,
        "corroborated": corroborated,
        "corroborated_via": via,
        "corroborated_via_provenance": via_prov,
        "classify_error": classify_error,
    }


def _primary_bucket(entry: Dict[str, Any]) -> str:
    """主归属：**没有 `cause` ⇒ legacy**；有则读行上的 `source`（不猜）"""
    if "cause" not in entry:
        return LEGACY_BUCKET
    source = entry.get("source")
    if source in ("code", "model"):
        return str(source)
    # `source` 缺失时只允许一个兜底：**代码自己写的**条目（`origin=code`）归代码。
    # 反之 `origin=model` 而无 `source` ⇒ "归谁的账"行上没写，不替它决定。
    if entry.get("origin") == "code":
        return "code"
    cause = str(entry.get("cause") or "")
    if cause in _CODE_CAUSES:
        return "code"
    if cause in _MODEL_CAUSES:
        return "model"
    return "unclassified"


def collect(
    db_path: Path,
    *,
    versions: Optional[List[str]] = None,
    classify: Optional[Callable[..., Dict[str, Any]]] = None,
    per_card_fallback: int = _FALLBACK_PER_CARD,
) -> Dict[str, Any]:
    """跑一遍统计（**只读**；`mode=ro`）

    Args:
        db_path: 库文件
        versions: 只看这些 `prompt_version`（空 = 全部）
        classify: `classify_shortfall_entry`（缺省自动从 `app.tasks` 取）
        per_card_fallback: 题单没写 `per_card` 时的兜底
    """
    classifier_note: Optional[str] = None
    if classify is None:
        classify, per_card_fallback, classifier_note = _load_classifier()

    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        con.row_factory = sqlite3.Row
        where = "q.is_shadow = 0"
        params: List[Any] = []
        if versions:
            where += f" AND q.prompt_version IN ({','.join('?' * len(versions))})"
            params.extend(versions)
        rows = con.execute(
            f"""SELECT q.id, q.note_id, q.card_id, q.question_type, q.difficulty,
                       q.prompt_version, q.metadata, q.review_count
                FROM quiz_items q WHERE {where}""",
            params,
        ).fetchall()

        buckets: Dict[str, Dict[str, Any]] = defaultdict(
            lambda: {"by_difficulty": Counter(), "n": 0, "closures_violating": 0}
        )
        per_version: Dict[str, Dict[str, Any]] = defaultdict(
            lambda: {
                "n": 0,
                "by_difficulty": Counter(),
                "by_type": Counter(),
                "buckets": defaultdict(lambda: {"hard": 0, "n": 0}),
            }
        )
        capped = Counter()
        hops_violations = []

        # ── `shortfall` 归属（读结构） ──────────────────────────────────
        primary = Counter()
        primary_before = Counter()
        fields_present = Counter()
        by_origin = Counter()
        by_cause = Counter()
        legacy_by_recorded_source = Counter()
        legacy_by_keyword = Counter()
        keyword_all = Counter()
        keyword_conflict = Counter()
        secondary = Counter()
        provenance = Counter()
        via = Counter()
        via_by_bucket: Dict[str, Counter] = defaultdict(Counter)
        strength = Counter()
        samples_legacy: List[str] = []
        samples_conflict: List[str] = []
        #: 分类器重算时报错的条目（一行怪数据不该让整份审计跑不出来，但必须计数）
        classify_errors: Counter = Counter()
        #: `shortfall` 是**批次级**的：同一批的每道题都带着同一份清单
        #: （§14.3 第 3 条），按 `(note_id, batch)` 去重才是"条数"
        seen_batches: set = set()
        batch_count = 0
        entry_count = 0

        for r in rows:
            meta = _load_meta(r["metadata"])
            clen = _card_len(con, r["card_id"])
            bucket = "short" if clen < SHORT_CARD_CHARS else "long"
            diff = r["difficulty"]
            ver = str(r["prompt_version"])

            b = buckets[bucket]
            b["by_difficulty"][diff] += 1
            b["n"] += 1

            pv = per_version[ver]
            pv["n"] += 1
            pv["by_difficulty"][diff] += 1
            pv["by_type"][r["question_type"]] += 1
            pv["buckets"][bucket]["n"] += 1
            if diff == "hard":
                pv["buckets"][bucket]["hard"] += 1

            if meta.get("difficulty_capped_from"):
                capped[meta["difficulty_capped_from"]] += 1

            # 违规 = 短卡 + `hops>=3` + **最终难度仍是 hard**
            # （`hops>=3` 本身不是违规：封顶会把它降成 medium，§14.2 的
            #  "无封顶会漏 47" 就是这个降档动作救下的 47 道）
            features = meta.get("difficulty_features") or {}
            hops = features.get("hops")
            if isinstance(hops, int) and hops >= 3 and clen < SHORT_CARD_CHARS and diff == "hard":
                hops_violations.append({"quiz_id": r["id"], "card_len": clen, "hops": hops, "version": ver})

            batch_key = (r["note_id"], meta.get("batch"))
            if batch_key in seen_batches:
                continue
            seen_batches.add(batch_key)
            batch_count += 1
            plan_meta = meta.get("plan_meta") or {}
            for entry in meta.get("shortfall") or []:
                if not isinstance(entry, dict):
                    continue
                entry_count += 1
                question_type = str(entry.get("question_type") or r["question_type"] or "unknown")
                for field in STRUCTURED_FIELDS:
                    if field in entry:
                        fields_present[field] += 1

                # ① 主归属：没有 `cause` ⇒ legacy；有则读行上 `source`
                primary[_primary_bucket(entry)] += 1
                # 改前账面：旧报表就是按行上 `source` 一列到底（legacy 折进某一侧）
                primary_before[str(entry.get("source"))] += 1
                if "origin" in entry:
                    by_origin[str(entry.get("origin"))] += 1
                if "cause" in entry:
                    by_cause[str(entry.get("cause"))] += 1

                # ② 关键词：**只对没有结构字段的条目**用（仲裁），并且全库另算一份
                #    旧口径 —— 后者只为历史对照，名字自带 `_by_keyword`
                reason = str(entry.get("reason") or "")
                keyword_kind = classify_shortfall_reason_by_keyword(reason)
                keyword_all[keyword_kind] += 1
                if "cause" not in entry:
                    legacy_by_keyword[keyword_kind] += 1
                    legacy_by_recorded_source[str(entry.get("source"))] += 1
                    if len(samples_legacy) < 3:
                        samples_legacy.append(reason[:160])

                # ③ 五件套：行上有就读行，没有才用 S2 的分类器重算
                view = _secondary_view(
                    entry,
                    question_type=question_type,
                    plan_meta=plan_meta,
                    classify=classify,
                    per_card_fallback=per_card_fallback,
                )
                provenance[f"claims:{view['claims_provenance']}"] += 1
                provenance[f"via:{view['corroborated_via_provenance']}"] += 1
                if view["classify_error"]:
                    classify_errors[str(view["classify_error"])[:160]] += 1
                secondary["mixed"] += 1 if view["mixed"] else 0
                secondary["unverifiable"] += 1 if view["unverifiable"] else 0
                secondary["claims_entries"] += 1 if view["claims"] else 0
                secondary["pure_judgement_entries"] += 1 if not view["claims"] else 0
                via_key = str(view["corroborated_via"])
                via[via_key] += 1
                via_by_bucket[_primary_bucket(entry)][via_key] += 1
                if view["corroborated_via"] == "runtime":
                    strength["strong_runtime"] += 1
                elif view["corroborated_via"] == "plan":
                    strength["weak_plan"] += 1
                elif view["claims"] and view["corroborated"] is True:
                    # 行上说"复核过了"，却没记依据（`corroborated_via` 缺）⇒ 强度判不了。
                    # 既不能算强证据，也不该混进"核不了" —— 单列。
                    strength["corroborated_via_unknown"] += 1
                elif view["claims"]:
                    strength["unverifiable"] += 1
                else:
                    strength["not_applicable"] += 1

                # ④ 关键词 × 结构 的冲突（旧数字为什么错，可复算）
                if keyword_kind == KEYWORD_CODE_CAP_BUCKET:
                    if not view["claims"]:
                        keyword_conflict["keyword_code_cap_but_pure_judgement"] += 1
                        if len(samples_conflict) < 3:
                            samples_conflict.append(reason[:160])
                    if "cause" not in entry:
                        keyword_conflict["keyword_code_cap_on_legacy_row"] += 1

        def _rate(counter: Counter) -> float:
            n = sum(counter.values())
            return round(100.0 * counter.get("hard", 0) / n, 1) if n else 0.0

        keyword_code_cap = keyword_all.get(KEYWORD_CODE_CAP_BUCKET, 0)
        return {
            "schema": SCHEMA,
            "db": str(db_path),
            "versions": versions or "all",
            "total": len(rows),
            "buckets": {
                k: {
                    "n": v["n"],
                    "hard": v["by_difficulty"].get("hard", 0),
                    "hard_pct": _rate(v["by_difficulty"]),
                    "by_difficulty": dict(v["by_difficulty"]),
                }
                for k, v in buckets.items()
            },
            "per_version": {
                k: {
                    "n": v["n"],
                    "by_difficulty": dict(v["by_difficulty"]),
                    "by_type": dict(v["by_type"]),
                    "hard_pct": _rate(v["by_difficulty"]),
                    "buckets": {bk: dict(bv) for bk, bv in v["buckets"].items()},
                }
                for k, v in sorted(per_version.items())
            },
            "capped_from": dict(capped),
            "hops_violations": hops_violations,
            "shortfall": {
                "batches": batch_count,
                "total": entry_count,
                "classifier": "ok" if classify is not None else f"unavailable（{classifier_note}）",
                # 主口径：读结构
                "primary": dict(primary),
                # 改前账面（旧报表口径：按行上 `source` 一列到底）
                "primary_before": dict(primary_before),
                "field_coverage": {f: fields_present.get(f, 0) for f in STRUCTURED_FIELDS},
                "derived_fields_missing": {f: entry_count - fields_present.get(f, 0) for f in DERIVED_FIELDS},
                "by_origin": dict(by_origin),
                "by_cause_structured": dict(by_cause),
                "legacy": {
                    "n": primary.get(LEGACY_BUCKET, 0),
                    "by_recorded_source": dict(legacy_by_recorded_source),
                    # 关键词推断 —— 数字自带"不可引用"载荷
                    "by_keyword": {k: _keyword_count(v) for k, v in sorted(legacy_by_keyword.items())},
                },
                "secondary": {
                    "mixed": secondary["mixed"],
                    "unverifiable": secondary["unverifiable"],
                    "claims_entries": secondary["claims_entries"],
                    "pure_judgement_entries": secondary["pure_judgement_entries"],
                    "corroborated_via": dict(via),
                    "corroborated_via_by_primary": {k: dict(v) for k, v in via_by_bucket.items()},
                    "strength": dict(strength),
                    "provenance": dict(provenance),
                    "classifier_errors": dict(classify_errors),
                },
                "keyword": {
                    "scope": "全库逐条（历史对照专用，已降级为仲裁）",
                    "counts": {k: _keyword_count(v) for k, v in sorted(keyword_all.items())},
                    # 旧报表那个「语义 code_cap 40.4%」就是这一条：载荷里带着
                    # `usable_as_semantic: false`，取数的人不会只拿到裸数字
                    "code_cap_by_keyword": _keyword_count(
                        keyword_code_cap,
                        pct=round(100.0 * keyword_code_cap / entry_count, 1) if entry_count else 0.0,
                    ),
                    "disclaimer": KEYWORD_DISCLAIMER,
                    "conflict": dict(keyword_conflict),
                },
                "samples": {"legacy": samples_legacy, "keyword_conflict": samples_conflict},
            },
        }
    finally:
        con.close()


def _fmt_counter(counter: Dict[str, Any]) -> str:
    if not counter:
        return "{}"
    return "  ".join(f"{k}={v}" for k, v in sorted(counter.items()))


def _fmt_counts(payloads: Dict[str, Dict[str, Any]]) -> str:
    """渲染 :func:`_keyword_count` 的载荷（键名自带 `_by_keyword`）"""
    if not payloads:
        return "{}"
    return "  ".join(f"{k}={v['count']}" for k, v in sorted(payloads.items()))


def render(report: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append(f"分桶判据报表（只读）  库: {report['db']}  版本: {report['versions']}")
    lines.append(f"  正式题（is_shadow=0）: {report['total']} 道")
    lines.append("")
    lines.append("① hard 占比（按卡正文长度分桶，界 = 120 字）")
    for name, label, gate in (
        ("long", "≥120 字卡", "判据 ≥ 25%"),
        ("short", "<120 字卡", "判据 = 0"),
    ):
        b = report["buckets"].get(name) or {"n": 0, "hard": 0, "hard_pct": 0.0, "by_difficulty": {}}
        if name == "long":
            verdict = "✅" if b["hard_pct"] >= 25.0 else "❌"
        else:
            verdict = "✅" if b["hard"] == 0 else "❌"
        lines.append(
            f"  {label:10s} n={b['n']:>5}  hard={b['hard']:>4}  {b['hard_pct']:>5.1f}%"
            f"   {gate} {verdict}   难度分布={b['by_difficulty']}"
        )
    lines.append("")
    lines.append("② 按 prompt_version 对照")
    for ver, d in report["per_version"].items():
        lines.append(
            f"  v{ver:<5} n={d['n']:>5} hard={d['by_difficulty'].get('hard', 0):>4}"
            f" ({d['hard_pct']:>4.1f}%) 题型={d['by_type']}"
        )
        for bk, bv in (d["buckets"] or {}).items():
            pct = round(100.0 * bv["hard"] / bv["n"], 1) if bv["n"] else 0.0
            lines.append(f"      {bk:<5} n={bv['n']:>4} hard={bv['hard']:>3} ({pct:>4.1f}%)")
    lines.append("")
    lines.append("③ hops≥3 且卡正文<120 的违规数（该为 0）")
    lines.append(
        f"  {len(report['hops_violations'])} 条"
        + (f" {report['hops_violations'][:5]}" if report["hops_violations"] else "")
    )
    lines.append(f"  封顶生效标记 difficulty_capped_from: {report['capped_from']}")

    sf = report["shortfall"]
    total = sf["total"]
    primary = sf["primary"]
    before = sf["primary_before"]
    legacy_n = sf["legacy"]["n"]
    lines.append("")
    lines.append(f"④ shortfall 归属（**读结构，不猜关键词**）  批次={sf['batches']}  条目={total}")
    lines.append("  口径：① 行上 source/cause/origin 优先；② 没有 cause 的行单列 legacy；③ 关键词只做仲裁")
    lines.append(
        f"  改后（主口径）: code {primary.get('code', 0)} / model {primary.get('model', 0)}"
        f" / legacy_untriaged {legacy_n}"
        + (f" / unclassified {primary['unclassified']}" if primary.get("unclassified") else "")
        + f"   = {total}"
    )
    lines.append(
        f"  改前（旧报表账面，同一份数据）: model {before.get('model', 0)} / code {before.get('code', 0)}"
        f"   （旧报表把 legacy 折进这两侧，且语义靠关键词猜 ⇒ 该数不应再被引用）"
    )
    cov = sf["field_coverage"]
    missing = sf["derived_fields_missing"]
    lines.append(
        f"  结构字段覆盖: source {cov['source']} / cause {cov['cause']} / origin {cov['origin']}"
        f" / corroborated {cov['corroborated']}   （n={total}）"
    )
    lines.append(
        "  五件套行上缺: "
        + "  ".join(f"{k} 缺 {v}" for k, v in missing.items())
        + f"   → 这一栏由 `classify_shortfall_entry` 重算（分类器: {sf['classifier']}）"
    )
    if sf["by_origin"]:
        lines.append(f"  origin 分布（谁写的）: {_fmt_counter(sf['by_origin'])}")
    if sf["by_cause_structured"]:
        lines.append(f"  结构行 cause 分布: {_fmt_counter(sf['by_cause_structured'])}")

    sec = sf["secondary"]
    lines.append("")
    lines.append(
        f"  重算口径: mixed {sec['mixed']} / unverifiable {sec['unverifiable']}"
        f" / 含代码侧断言 {sec['claims_entries']} / 纯模型判断 {sec['pure_judgement_entries']}"
    )
    vias = sec["corroborated_via"]
    lines.append(
        f"  corroborated_via: runtime {vias.get('runtime', 0)} / plan {vias.get('plan', 0)}"
        f" / None {vias.get('None', 0)}   （合计 {sum(vias.values())}）"
    )
    st = sec["strength"]
    strength_line = (
        f"    证据强度: 强(runtime) {st.get('strong_runtime', 0)}"
        f" ｜ 弱(plan) {st.get('weak_plan', 0)}"
        f" ｜ 核不了(断言了代码侧事实却没过复核) {st.get('unverifiable', 0)}"
        f" ｜ 不适用(无代码侧断言) {st.get('not_applicable', 0)}"
    )
    if st.get("corroborated_via_unknown"):
        strength_line += f" ｜ 依据未记(说核过但没记 corroborated_via) {st['corroborated_via_unknown']}"
    lines.append(strength_line)
    lines.append(
        "    ⚠ plan 只证「额度就是 per_card」，**不证**「确实已用满」 ⇒ 属弱证据；"
        "runtime 才是 `_CardPlacer.shared` / `exhausted()` 的强证据"
    )
    lines.append(
        "    ⚠ 离线时 group_scope 的 scope_declared 由 `plan_meta.card_slots` 是否存在推断，"
        "走 runtime 分支名，**不是**运行时 `shared`"
    )
    per_bucket = sec["corroborated_via_by_primary"]
    if per_bucket:
        detail = "；".join(
            f"{bk}: " + "/".join(f"{k} {v.get(k, 0)}" for k in ("runtime", "plan", "None"))
            for bk, v in sorted(per_bucket.items())
        )
        lines.append(f"    按主归属拆: {detail}")
    if sec.get("classifier_errors"):
        lines.append(f"    ❌ 分类器重算报错 {sum(sec['classifier_errors'].values())} 条: {sec['classifier_errors']}")

    lines.append("")
    lines.append(f"⑤ legacy_untriaged（{legacy_n} 条：行上没有 `cause`，分类器**从未跑过**它们）")
    lines.append(
        f"  行上记账 source: {_fmt_counter(sf['legacy']['by_recorded_source'])}   ← 这是旧代码写的标签，不是分类器判定"
    )
    lines.append(f"  关键词仲裁: {_fmt_counts(sf['legacy']['by_keyword'])}   {KEYWORD_DISCLAIMER}")
    lines.append("  ↑ 这 3 个数**不是**归属：legacy 既不是 model 也不是 code，是「没跑过分类器」")
    for s in sf["samples"]["legacy"]:
        lines.append(f"    [legacy] {s}")

    kw = sf["keyword"]
    lines.append("")
    lines.append("⑥ 关键词口径（**已降级：仅供历史对照，不可引用**）")
    lines.append(f"  {_fmt_counts(kw['counts'])}   {KEYWORD_DISCLAIMER}")
    lines.append(
        f"  code_cap_by_keyword {kw['code_cap_by_keyword']['count']}"
        f"（{kw['code_cap_by_keyword']['pct']}% = 旧报表那个「语义 code_cap 40.4%」）"
        f"   {KEYWORD_DISCLAIMER}"
    )
    conflict = kw["conflict"]
    if conflict:
        lines.append(
            f"  与结构冲突: 关键词判 code_cap 但结构上是**纯模型判断**"
            f" {conflict.get('keyword_code_cap_but_pure_judgement', 0)} 条"
            f"；落在 legacy 行上 {conflict.get('keyword_code_cap_on_legacy_row', 0)} 条"
        )
    lines.append("  ← 旧报表的「语义 `code_cap` 381（40.4%）」就是这一栏：**不应再被引用**")
    for s in sf["samples"]["keyword_conflict"]:
        lines.append(f"    [keyword≠structure] {s}")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="重跑后的分桶判据报表（只读）")
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--versions", default="", help="只看这些版本（逗号分隔；空 = 全部）")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    versions = [v.strip() for v in args.versions.split(",") if v.strip()] or None
    report = collect(Path(args.db).resolve(), versions=versions)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
