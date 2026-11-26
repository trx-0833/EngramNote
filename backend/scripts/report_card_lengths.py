#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""卡片**厚度**报表（只读，零 token）：B4「把知识卡写厚」的验收读数

## 这个脚本回答的问题

「**卡够厚了吗**」—— 在此之前没有人能回答它：B4（把知识卡写厚）落地了提示词、
落地了 `min(15, ceil(正文字数/300))` 的数量上限，却**没有任何门禁**能说
"卡还不够厚"。本脚本给出三条可复算的指标，并把它算成一个**可执行的判定**。

## 三条指标的精确口径（分子 / 分母 / 单位）

| 指标 | 分子 | 分母 | 说明 |
|---|---|---|---|
| 卡长 `p50` / `p75` / `p90` | ——（分位数；每个观测值 = 一张卡的 `len(content)`） | 卡数 | 线性插值，与 `checks._percentile` 同一个实现 |
| `≥120 字占比`（= **可支撑 hard 的卡占比**） | `len(content) >= 120` 的卡数 | 卡数 | 120 就是 `structured.HARD_MIN_CONTENT_CHARS`，不是新定的数 |
| 数量上限遵守率 | 实际卡数 `<= min(15, ceil(章节正文字数/300))` 的**章节**数 | **有卡的章节**数 | 单位是**章节**（提示词原话"每个章节最多提取…"），不是篇 |

两条必须写清楚的口径：

1. **`p50 ≥ 120` 与 `≥120 占比 ≥ 50%` 是同一件事的两种写法**（偶数样本在 120
   附近有半张卡的差）。报表两条都印、互为校验；判据只用 `≥120 占比`，因为它就是
   审计 §14.5 分桶判据里那个量。
2. **"章节正文字数"取生产 `split_into_chapters(note.clean_md)` 的 `content` 长度**
   —— 那是模型**实际看到**的正文（`>8000` 字会被拆成 `(续N)`，逐段算 cap）。
   取不到 markdown 时退回 `chunks.heading_path` 分组（口径不同，报表里标明）；
   没有任何卡的章节**不进分母**。

## 卡片 → 章节的归属规则（`unattributed` 桶的意义）

`knowledge_cards.chapter_title` 与章节标题**精确相等且在本笔记里唯一命中**才算归属。
零命中/多重命中的一律进 `unattributed`，**不进分子也不进分母** ——
"匹配不上就当成遵守"是这类指标最容易犯的假绿。

## 用法

```powershell
python scripts/report_card_lengths.py                  # 真库只读，打印报表（退出码恒 0）
python scripts/report_card_lengths.py --json           # 同上，输出 JSON（给别的脚本吃）
python scripts/report_card_lengths.py --gate           # 判据不达标 ⇒ 退出码 1（未来的 CI 门禁）
python scripts/report_card_lengths.py --versions 2     # 只看某个 prompt_version
python scripts/report_card_lengths.py --exclude-trashed
```

## ⚠️ 只读

连接用 `mode=ro`（与 `report_card_quality.py` / `report_quiz_buckets.py` 同一条理由：
`mode=ro` 由 SQLite 自己强制，比"我保证不写"可靠）。本脚本**没有任何写路径**。

阈值与判定逻辑**不在这里**：它们与 `tests/test_card_length_gate.py` 共用
`tests.prompteval.checks` 里同一组函数（`evaluate_card_thickness` /
`chapter_card_cap` / `CARD_THICK_CHARS`）—— 两个工具说出两个数是这个仓库反复踩过的坑。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.prompteval.checks import (  # noqa: E402
    CARD_CAP_CHARS_PER_CARD,
    CARD_CAP_MAX,
    CARD_GATE_MIN_CHAPTER_CHARS,
    CARD_THICK_CHARS,
    CARD_THICKNESS_MIN_SAMPLE,
    CARD_THICKNESS_STEP1,
    CardThicknessThresholds,
    card_length_percentiles,
    card_long_share,
    chapter_card_cap,
    evaluate_card_thickness,
)

#: 真库（只读打开；机器上没有就是 CI/新机器，脚本会明确说"跳过"而不是崩）
DEFAULT_DB = BACKEND_DIR / "data" / "db" / "engramnote.db"
#: 笔记 markdown 的根（`notes.clean_md_path` 是相对它的路径）
DEFAULT_STORAGE = BACKEND_DIR / "data" / "storage"


# ---------------------------------------------------------------------------
# 只读加载（列/表可能不存在 ⇒ 逐项探测，不假设 schema 版本）
# ---------------------------------------------------------------------------


def open_ro(db_path: Path) -> sqlite3.Connection:
    """只读连接：`mode=ro` 由 SQLite 强制，脚本没有写路径"""
    if not Path(db_path).is_file():
        raise FileNotFoundError(f"库不存在: {db_path}")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _table_names(conn: sqlite3.Connection) -> set:
    return {str(row[0]) for row in conn.execute("select name from sqlite_master where type='table'")}


def _columns(conn: sqlite3.Connection, table: str) -> set:
    return {str(row[1]) for row in conn.execute(f"pragma table_info({table})")}


def load_notes(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """笔记清单：`id` / `title` / markdown 相对路径 / 是否在回收站"""
    if "notes" not in _table_names(conn):
        return []
    cols = _columns(conn, "notes")
    wanted = [c for c in ("id", "title", "clean_md_path", "original_md_path", "trashed_at") if c in cols]
    rows = conn.execute(f"select {', '.join(wanted)} from notes").fetchall()
    notes = []
    for row in rows:
        record = {key: row[key] for key in wanted}
        notes.append(
            {
                "note_id": record.get("id") or "",
                "title": record.get("title") or "",
                "md_path": record.get("clean_md_path") or record.get("original_md_path") or "",
                "trashed": record.get("trashed_at") is not None,
            }
        )
    return notes


def load_cards(conn: sqlite3.Connection, *, versions: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """卡片清单（**含正文**；卡长在这里算，不交给 SQL 的 `length()`）"""
    if "knowledge_cards" not in _table_names(conn):
        raise SystemExit("❌ 库里没有 knowledge_cards 表 —— 这不是 EngramNote 的库？")
    cols = _columns(conn, "knowledge_cards")
    has_shadow = "is_shadow" in cols
    has_version = "prompt_version" in cols
    version_expr = "prompt_version" if has_version else "null as prompt_version"
    shadow_expr = "is_shadow" if has_shadow else "0 as is_shadow"
    rows = conn.execute(
        f"select id, note_id, chapter_title, content, {version_expr}, {shadow_expr} from knowledge_cards"
    ).fetchall()
    cards = []
    for row in rows:
        # 影子卡是"还没转正的草稿"：与正式卡混在一起会把同一张卡算两遍
        if int(row["is_shadow"] or 0) != 0:
            continue
        version = row["prompt_version"]
        version = "None" if version is None else str(version)
        if versions and version not in versions:
            continue
        cards.append(
            {
                "card_id": row["id"],
                "note_id": row["note_id"] or "",
                "chapter_title": (row["chapter_title"] or "").strip(),
                "chars": len(row["content"] or ""),
                "prompt_version": version,
            }
        )
    return cards


# ---------------------------------------------------------------------------
# 章节单位：优先用生产切分器（口径 = 模型实际看到的正文），退回 chunks 分组
# ---------------------------------------------------------------------------


def _load_splitter():
    """生产章节切分器（`split_into_chapters`）；导入失败返回 `(None, 原因)`"""
    try:
        from app.services.understanding_service import split_into_chapters

        return split_into_chapters, ""
    except Exception as exc:  # noqa: BLE001 - 报表不该因为一个可选依赖挂掉
        return None, f"{type(exc).__name__}: {exc}"


def _chunk_units(conn: sqlite3.Connection) -> Dict[str, List[Tuple[str, int]]]:
    """兜底口径：`chunks` 按 `heading_path` 分组，取最后一级作章节标题

    同名标题（一篇笔记里出现两次）的字数**相加** —— 宁可把上限算宽一点，也不要在
    这种地方悄悄把"超了"算成"没超"。
    """
    if "chunks" not in _table_names(conn):
        return {}
    grouped: Dict[str, Dict[str, int]] = {}
    order = " order by [index]" if "index" in _columns(conn, "chunks") else ""
    for row in conn.execute(f"select note_id, heading_path, content from chunks{order}"):
        note_id = row["note_id"] or ""
        heading = row["heading_path"] or "(未命名章节)"
        title = heading.split(">")[-1].strip() or "(未命名章节)"
        bucket = grouped.setdefault(note_id, {})
        bucket[title] = bucket.get(title, 0) + len(row["content"] or "")
    return {note_id: sorted(bucket.items()) for note_id, bucket in grouped.items()}


def chapter_units(
    conn: sqlite3.Connection, notes: List[Dict[str, Any]], storage_dir: Path
) -> Tuple[Dict[str, List[Tuple[str, int]]], Dict[str, Any]]:
    """每篇笔记的章节单位：`[(章节标题, 正文字数), ...]` + 来源统计"""
    splitter, import_error = _load_splitter()
    units: Dict[str, List[Tuple[str, int]]] = {}
    meta: Dict[str, Any] = {
        "splitter": "split_into_chapters（生产）"
        if splitter
        else f"chunks.heading_path（兜底，导入失败: {import_error}）",
        "notes_from_markdown": 0,
        "notes_from_chunks": 0,
        "notes_without_text": 0,
    }
    fallback = _chunk_units(conn)
    for note in notes:
        note_id = note["note_id"]
        resolved: Optional[List[Tuple[str, int]]] = None
        if splitter is not None and note["md_path"]:
            path = Path(storage_dir) / str(note["md_path"]).replace("/", os.sep)
            if path.is_file():
                try:
                    text = path.read_text(encoding="utf-8")
                except OSError:
                    text = ""
                if text.strip():
                    resolved = [(str(ch["chapter_title"]), len(str(ch["content"]))) for ch in splitter(text)]
        if resolved is not None:
            units[note_id] = resolved
            meta["notes_from_markdown"] += 1
        elif note_id in fallback:
            units[note_id] = fallback[note_id]
            meta["notes_from_chunks"] += 1
        else:
            meta["notes_without_text"] += 1
    return units, meta


def attribute_cards(
    cards: List[Dict[str, Any]], units: Dict[str, List[Tuple[str, int]]]
) -> Tuple[Dict[Tuple[str, str], int], List[Dict[str, Any]]]:
    """卡片 → 章节：标题精确相等**且唯一**命中才算；其余进 `unattributed`"""
    per_chapter: Dict[Tuple[str, str], int] = {}
    unattributed: List[Dict[str, Any]] = []
    for card in cards:
        chapter_list = units.get(card["note_id"])
        title = card["chapter_title"]
        hits = [unit for unit in (chapter_list or []) if unit[0] == title]
        if not title or len(hits) != 1:
            unattributed.append(
                {
                    "card_id": card["card_id"],
                    "note_id": card["note_id"][:8],
                    "chapter_title": title[:40],
                    "reason": "章节标题为空" if not title else f"命中 {len(hits)} 个章节",
                }
            )
            continue
        key = (card["note_id"], title)
        per_chapter[key] = per_chapter.get(key, 0) + 1
    return per_chapter, unattributed


def annotate_chapter_chars(
    cards: List[Dict[str, Any]], units: Dict[str, List[Tuple[str, int]]]
) -> List[Dict[str, Any]]:
    """给每张卡补上"它所属章节的正文字数"（**就地**写 `chapter_chars`，判不了记 0）

    ## 为什么需要这一列（S3，2026-11-24）

    分档验收线（`--min-chapter-chars`）要回答的是"在有材料可写厚的章节里，
    提示词做到了没有"。而"有没有材料"只能用**这张卡所在章节的正文字数**去判 ——
    用全库均值或按篇判都会把"小节写得厚"和"大章里有小节"混为一谈。

    归属口径与 `attribute_cards` **完全一致**（标题精确相等且唯一命中），
    否则两个数会用两个分母：`chapters_with_cards` 数一个、分档读数量另一个 ——
    这个仓库反复踩过的坑（`report_card_quality.py` 的模块说明同一句）。
    """
    for card in cards:
        chapter_list = units.get(card["note_id"]) or []
        title = card["chapter_title"]
        hits = [unit for unit in chapter_list if unit[0] == title]
        card["chapter_chars"] = hits[0][1] if len(hits) == 1 else 0
    return cards


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------


def _adherence(
    per_chapter: Dict[Tuple[str, str], int],
    units: Dict[str, List[Tuple[str, int]]],
    cards: List[Dict[str, Any]],
    *,
    only_version: Optional[str] = None,
) -> Dict[str, Any]:
    """上限遵守率：`(遵守的章节数, 有卡的章节数)` + 超限样例

    `only_version` 给定时，只统计"该章节的卡**全部**来自这个版本"的章节 ——
    混版章节的上限无法归因到某一版提示词（旧版卡还在里面），算进去会污染读数。
    """
    version_of: Dict[Tuple[str, str], Counter] = {}
    for card in cards:
        key = (card["note_id"], card["chapter_title"])
        if key in per_chapter:
            version_of.setdefault(key, Counter())[card["prompt_version"]] += 1
    chars_of = {(note_id, title): chars for note_id, items in units.items() for title, chars in items}

    total = ok = 0
    over: List[Dict[str, Any]] = []
    for key, count in per_chapter.items():
        if only_version is not None:
            versions = version_of.get(key) or Counter()
            if set(versions) != {only_version}:
                continue
        chars = chars_of.get(key, 0)
        cap = chapter_card_cap(chars)
        total += 1
        if count <= cap:
            ok += 1
        else:
            over.append(
                {
                    "note_id": key[0][:8],
                    "chapter_title": key[1][:40],
                    "cards": count,
                    "cap": cap,
                    "chars": chars,
                    "versions": dict(version_of.get(key) or {}),
                }
            )
    over.sort(key=lambda item: item["cards"] - item["cap"], reverse=True)
    return {
        "chapters_with_cards": total,
        "adherent": ok,
        "ratio": (ok / total) if total else None,
        "over_cap_samples": over[:10],
    }


def _stage(
    cards: List[Dict[str, Any]],
    per_chapter: Dict[Tuple[str, str], int],
    units: Dict[str, List[Tuple[str, int]]],
    *,
    versions: Optional[List[str]],
    thresholds: Optional[CardThicknessThresholds] = None,
    only_version: Optional[str] = None,
) -> Dict[str, Any]:
    """一个"群体"的完整读数：三项指标 + 判定 + 上限遵守率明细"""
    subset = [card for card in cards if only_version is None or card["prompt_version"] == only_version]
    lengths = [card["chars"] for card in subset]
    adherence = _adherence(per_chapter, units, cards, only_version=only_version)
    report = evaluate_card_thickness(lengths, cap_adherence=adherence["ratio"], thresholds=thresholds)
    report["adherence_detail"] = adherence
    report["population"] = {
        "cards": len(subset),
        "versions": versions if versions else "all",
        "only_version": only_version,
    }
    return report


def _coverage(cards: List[Dict[str, Any]], units: Dict[str, List[Tuple[str, int]]]) -> Dict[str, Any]:
    """**章节级**反抄段读数：章节内卡片总字数 ÷ 章节正文字数

    ## 这条读数回答的问题（S3，2026-11-24）

    "把整段抄成一张卡"在**卡片级**是判不出来的：一节只有 200 字时，`ceil(200/300) = 1`
    —— 那一章只装得下一个知识点名额，把整段写成一张卡是**唯一**写法。所以判据只能
    落在章节级：**这一章的卡合起来有没有把原文抄一遍**。

    - 分子 = 该章节所有卡 `len(content)` 之和（只算**唯一命中**该章节的卡，与
      `attribute_cards` 同一口径：匹配不上就不进分子也不进分母）；
    - 分母 = `split_into_chapters` 的章节正文字数（模型实际看到的正文）；
    - 上界 = `structured.CARD_MAX_CHAPTER_RATIO = 0.6`。

    ⚠️ 它是**读数**，不参与 `evaluate_card_thickness` 的三条验收线：把两条判据塞进
    同一个判定会让"卡够厚了吗"与"卡是不是抄的"互相掩盖差距。报表两条并排印。
    """
    from app.services.llm.structured import CARD_MAX_CHAPTER_RATIO, CARD_WATER_RATIO_MIN_CHAPTER_CHARS

    totals: Dict[Tuple[str, str], int] = {}
    for card in cards:
        if not card.get("chapter_chars"):
            continue
        key = (card["note_id"], card["chapter_title"])
        totals[key] = totals.get(key, 0) + int(card["chars"])
    chars_of = {(note_id, title): chars for note_id, items in units.items() for title, chars in items}

    rows = []
    unjudged = 0
    for key, card_chars in totals.items():
        chapter_chars = int(chars_of.get(key, 0))
        if chapter_chars <= 0:
            continue
        if chapter_chars < CARD_WATER_RATIO_MIN_CHAPTER_CHARS:
            # 判不了就别判：60% 的章节比一张卡还短时，比值高是算术必然，不是抄段。
            # 门槛推导见 `structured.CARD_WATER_RATIO_MIN_CHAPTER_CHARS`。
            unjudged += 1
            continue
        rows.append(
            {
                "note_id": key[0][:8],
                "chapter_title": key[1][:40],
                "cards": len([c for c in cards if (c["note_id"], c["chapter_title"]) == key]),
                "card_chars": card_chars,
                "chapter_chars": chapter_chars,
                "ratio": round(card_chars / chapter_chars, 4),
            }
        )
    rows.sort(key=lambda item: item["ratio"], reverse=True)
    over = [row for row in rows if row["ratio"] > CARD_MAX_CHAPTER_RATIO]
    total_cards = sum(row["card_chars"] for row in rows)
    total_chapter = sum(row["chapter_chars"] for row in rows)
    return {
        "threshold": CARD_MAX_CHAPTER_RATIO,
        "min_chapter_chars": CARD_WATER_RATIO_MIN_CHAPTER_CHARS,
        "chapters": len(rows),
        "chapters_unjudged": unjudged,
        "chapters_over": len(over),
        "share_over": round(len(over) / len(rows), 4) if rows else None,
        "overall_ratio": round(total_cards / total_chapter, 4) if total_chapter else None,
        "over_samples": over[:8],
    }


def collect(
    db_path: Path,
    *,
    storage_dir: Optional[Path] = None,
    exclude_trashed: bool = False,
    versions: Optional[List[str]] = None,
    notes_limit: int = 10,
    min_chapter_chars: int = 0,
) -> Dict[str, Any]:
    """读库并算出整份报表（纯只读；`--json` 与 pytest 都吃这个返回值）

    `min_chapter_chars > 0` 时**只统计**"所属章节正文 ≥ 该字数"的卡（分档口径，
    见 `checks.CARD_GATE_MIN_CHAPTER_CHARS`）。默认 0 = 全库口径，一个卡都不筛。
    """
    db_path = Path(db_path)
    storage_dir = Path(storage_dir) if storage_dir else db_path.parent.parent / "storage"
    conn = open_ro(db_path)
    try:
        notes = load_notes(conn)
        cards = load_cards(conn, versions=versions)
        units, units_meta = chapter_units(conn, notes, storage_dir)
    finally:
        conn.close()
    annotate_chapter_chars(cards, units)

    trashed_ids = {note["note_id"] for note in notes if note["trashed"]}
    cards_in_trashed = sum(1 for card in cards if card["note_id"] in trashed_ids)
    population = cards
    if exclude_trashed:
        population = [card for card in cards if card["note_id"] not in trashed_ids]
    min_chapter_chars = max(0, int(min_chapter_chars or 0))
    cards_below_layer = 0
    if min_chapter_chars:
        kept = [card for card in population if int(card.get("chapter_chars") or 0) >= min_chapter_chars]
        cards_below_layer = len(population) - len(kept)
        population = kept

    per_chapter, unattributed = attribute_cards(population, units)

    all_versions = sorted(Counter(card["prompt_version"] for card in population))
    by_version = {
        version: _stage(population, per_chapter, units, versions=versions, only_version=version)
        for version in all_versions
    }

    # 阶梯一：用"当前抽卡提示词版本"实测到的水平做对照（**不是 gate**）
    current_card_prompt_version = _current_card_prompt_version()
    step1 = None
    if current_card_prompt_version and current_card_prompt_version in by_version:
        step1 = dict(by_version[current_card_prompt_version])
        step1["thresholds"] = dict(CARD_THICKNESS_STEP1)
        step1["evaluated_against_step1"] = evaluate_card_thickness(
            [c["chars"] for c in population if c["prompt_version"] == current_card_prompt_version],
            cap_adherence=(by_version[current_card_prompt_version]["adherence_detail"]["ratio"]),
            thresholds=CardThicknessThresholds(**CARD_THICKNESS_STEP1),
        )

    by_note = []
    for note in notes:
        note_cards = [card for card in population if card["note_id"] == note["note_id"]]
        if not note_cards:
            continue
        lengths = [card["chars"] for card in note_cards]
        thick, share = card_long_share(lengths)
        by_note.append(
            {
                "note_id": note["note_id"][:8],
                "title": note["title"][:40],
                "trashed": note["trashed"],
                "cards": len(lengths),
                "p50": card_length_percentiles(lengths)["p50"],
                "thick": thick,
                "long_share": round(share, 4),
            }
        )
    by_note.sort(key=lambda item: (item["long_share"], item["p50"]))

    overall = _stage(population, per_chapter, units, versions=versions)
    return {
        "db": str(db_path),
        "storage_dir": str(storage_dir),
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "threshold_chars": CARD_THICK_CHARS,
        "cap_formula": f"min({CARD_CAP_MAX}, ceil(正文字数 / {CARD_CAP_CHARS_PER_CARD}))",
        #: 分档口径（0 = 全库，不筛）：见 `checks.CARD_GATE_MIN_CHAPTER_CHARS` 的推导
        "min_chapter_chars": min_chapter_chars,
        "cards_below_layer": cards_below_layer,
        "population": {
            "cards": len(population),
            "excluded_trashed_cards": cards_in_trashed if exclude_trashed else 0,
            "cards_in_trashed_notes": cards_in_trashed,
            "notes_with_cards": sum(1 for item in by_note),
            "versions": all_versions,
            "min_sample_for_verdict": CARD_THICKNESS_MIN_SAMPLE,
        },
        "chapters": {
            **units_meta,
            "chapters_with_cards": overall["adherence_detail"]["chapters_with_cards"],
            "cards_attributed": sum(per_chapter.values()),
            "cards_unattributed": len(unattributed),
            "unattributed_samples": unattributed[:5],
        },
        "overall": overall,
        "coverage": _coverage(population, units),
        "by_version": by_version,
        "by_prompt_version_adherence": {
            version: dict(by_version[version]["adherence_detail"], only_version=version) for version in all_versions
        },
        "step1_reference": step1,
        "by_note": by_note[: max(0, int(notes_limit))] if notes_limit else by_note,
        "by_note_total": len(by_note),
    }


def _current_card_prompt_version() -> str:
    """生产里抽卡提示词的版本号（读不到就返回空串，报表照出）"""
    try:
        from app.services.llm import prompts as prompts_mod

        return str(getattr(prompts_mod, "PROMPT_VERSIONS", {}).get("understanding_session") or "")
    except Exception:  # noqa: BLE001 - 报表不该因为 import 失败而崩
        return ""


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------


def _fmt_ratio(value: Optional[float]) -> str:
    if value is None:
        return "—"
    return f"{value:.2%}"


def render(report: Dict[str, Any]) -> str:
    """人读报表：先全库判定与差距，再按版本拆，再按笔记拆"""
    lines: List[str] = []
    overall = report["overall"]
    metrics = overall["metrics"]
    thresholds = overall["thresholds"]
    population = report["population"]
    chapters = report["chapters"]

    lines.append("卡片厚度报表（只读）")
    lines.append(f"  库: {report['db']}")
    lines.append(f"  生成: {report['generated_at']}")
    lines.append(
        f"  口径: 卡长 = len(content)（界 {report['threshold_chars']} 字）；"
        f"章节上限 = {report['cap_formula']}；章节正文来源 = {chapters['splitter']}"
    )
    lines.append(
        f"  样本: 卡 {population['cards']} 张 · 有卡的章节 {chapters['chapters_with_cards']} 个 · "
        f"归属失败 {chapters['cards_unattributed']} 张"
        + (
            f" · 回收站笔记的卡 {population['cards_in_trashed_notes']} 张（默认计入）"
            if population["cards_in_trashed_notes"]
            else ""
        )
    )
    lines.append("")

    lines.append("① 全库：卡长分位与 ≥120 字占比")
    if report.get("min_chapter_chars"):
        lines.append(
            f"  ⚠️ 这是**分档口径**：只统计「所属章节正文 ≥ {report['min_chapter_chars']} 字」的卡"
            f"（筛掉 {report.get('cards_below_layer', 0)} 张住在更短章节里的卡）"
            "—— 见 `checks.CARD_GATE_MIN_CHAPTER_CHARS` 的推导"
        )
        lines.append("")
    lines.append(
        f"  N={int(metrics['n'])}  mean={metrics['mean']:.1f}  p50={metrics['p50']:.1f}  "
        f"p75={metrics['p75']:.1f}  p90={metrics['p90']:.1f}  "
        f"≥{report['threshold_chars']}字={metrics['thick_cards']}（{_fmt_ratio(metrics['long_share'])}）"
    )
    lines.append(
        f"  上限遵守率: {_fmt_ratio(metrics['cap_adherence'])}"
        f"（{overall['adherence_detail']['adherent']}/{overall['adherence_detail']['chapters_with_cards']} 章节）"
        if metrics["cap_adherence"] is not None
        else "  上限遵守率: —（拿不到章节正文）"
    )
    # 判据与差距：这一段是"离验收线还有多远"的正身
    verdict_mark = {"pass": "✅ pass", "fail": "❌ fail", "na": "·  na"}[overall["verdict"]]
    lines.append(f"  判定（验收线）: {verdict_mark}")
    lines.append(
        f"    判据: p50 ≥ {thresholds['p50_min']:.0f} 字 · ≥{report['threshold_chars']} 字占比 ≥ "
        f"{thresholds['long_share_min']:.0%} · 上限遵守率 ≥ {thresholds['cap_adherence_min']:.0%}"
        if thresholds["cap_adherence_min"] is not None
        else f"    判据: p50 ≥ {thresholds['p50_min']:.0f} 字 · 占比 ≥ {thresholds['long_share_min']:.0%}"
    )
    for failure in overall["failures"]:
        lines.append(f"    未达标: {failure}")
    for note in overall["unmet"]:
        lines.append(f"    ⚠️ {note}")
    lines.append("  说明: p50 ≥ 120 ⇔ 至少一半卡 ≥ 120（同一件事的两种写法，两条并列便于互相校验）")
    lines.append("")

    lines.append("② 按 prompt_version（同一组阈值；版本之间可比）")
    for version, stage in report["by_version"].items():
        m = stage["metrics"]
        mark = {"pass": "✅", "fail": "❌", "na": "·"}[stage["verdict"]]
        lines.append(
            f"  pv={version:<5} {mark} n={int(m['n']):>5}  p50={m['p50']:>6.1f}  p75={m['p75']:>6.1f}"
            f"  p90={m['p90']:>6.1f}  ≥120={m['thick_cards']:>4}（{_fmt_ratio(m['long_share'])}）"
            f"  遵守率={_fmt_ratio(m['cap_adherence'])}"
        )
    step1 = report.get("step1_reference")
    if step1:
        m = step1["metrics"]
        lines.append(
            f"  阶梯一（**只报不卡**，取当前生产提示词版本 pv={step1['population']['only_version']} 的实测值）: "
            f"p50={m['p50']:.1f}  ≥120={_fmt_ratio(m['long_share'])}  遵守率={_fmt_ratio(m['cap_adherence'])}"
        )
        lines.append("    含义: 让全库追平新提示词**自己已经做到**的水平（这三个数是测出来的，不是定的）")
    lines.append("")

    lines.append("③ 上限遵守率按版本组成拆（因果证据：红的是「存量没重产」，不是「提示词守不住上限」）")
    for version, detail in report["by_prompt_version_adherence"].items():
        lines.append(
            f"  仅 pv={version:<5} {detail['adherent']:>4}/{detail['chapters_with_cards']:<4} "
            f"= {_fmt_ratio(detail['ratio'])}"
        )
    over = report["overall"]["adherence_detail"]["over_cap_samples"]
    if over:
        lines.append("  超限最严重的章节（卡数 / 上限 / 正文字数）:")
        for item in over[:5]:
            lines.append(
                f"    {item['cards']:>3} / {item['cap']:>3} / {item['chars']:>5} 字  "
                f"{item['note_id']}  {item['chapter_title']!r}  版本={item['versions']}"
            )
    lines.append("")

    coverage = report.get("coverage") or {}
    if coverage.get("chapters"):
        lines.append(f"④ 反抄段读数（**章节级**：章节内卡总字数 ÷ 章节正文字数，上界 {coverage['threshold']}）")
        lines.append(
            f"  超界章节 {coverage['chapters_over']}/{coverage['chapters']}"
            f"（{_fmt_ratio(coverage['share_over'])}）· 全库合计 {_fmt_ratio(coverage['overall_ratio'])}"
        )
        for sample in coverage["over_samples"][:5]:
            lines.append(
                f"    {sample['ratio']:>6.2f}  {sample['cards']:>2} 张共 {sample['card_chars']:>5} 字 /"
                f" 章节 {sample['chapter_chars']:>5} 字  {sample['note_id']}  {sample['chapter_title']!r}"
            )
        lines.append("")

    lines.append(f"⑤ 按笔记（最薄的 {len(report['by_note'])}/{report['by_note_total']} 篇）")
    for item in report["by_note"]:
        flag = "🗑" if item["trashed"] else "  "
        lines.append(
            f" {flag}{item['note_id']}  卡={item['cards']:>4}  p50={item['p50']:>6.1f}  "
            f"≥120={item['thick']:>3}（{_fmt_ratio(item['long_share'])}）  {item['title']!r}"
        )
    if report["chapters"]["cards_unattributed"]:
        lines.append("")
        lines.append(f"  归属失败样例（{report['chapters']['cards_unattributed']} 张，不进分子/分母）:")
        for sample in report["chapters"]["unattributed_samples"]:
            lines.append(f"    {sample['note_id']} {sample['chapter_title']!r} —— {sample['reason']}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="卡片厚度报表（只读，零 token）")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="数据库路径（mode=ro 打开）")
    parser.add_argument("--storage", default="", help="笔记 markdown 根目录（默认 <db>/../../storage）")
    parser.add_argument("--versions", default="", help="只看这些 prompt_version（逗号分隔；空 = 全部）")
    parser.add_argument("--exclude-trashed", action="store_true", help="排除回收站笔记的卡")
    parser.add_argument("--notes", type=int, default=10, help="报表里列多少篇笔记（0 = 全列）")
    parser.add_argument("--json", action="store_true", help="输出 JSON（不打印人读报表）")
    parser.add_argument("--gate", action="store_true", help="判定不达标 ⇒ 退出码 1（给 CI 用）")
    parser.add_argument(
        "--min-chapter-chars",
        type=int,
        default=0,
        help=(
            "分档口径：只统计所属章节正文 ≥ 该字数的卡（0 = 全库，不筛）。"
            f"推荐 {CARD_GATE_MIN_CHAPTER_CHARS}（= 数量上限公式的一个名额预算，见 checks 的推导）"
        ),
    )
    args = parser.parse_args(argv)

    versions = [item.strip() for item in args.versions.split(",") if item.strip()] or None
    db_path = Path(args.db)
    if not db_path.is_file():
        message = f"⚠️ 库不存在: {db_path}（本机无真库；CI 上正常）—— 报表跳过"
        print(message, file=sys.stderr)
        return 2 if args.gate else 0

    report = collect(
        db_path,
        storage_dir=Path(args.storage) if args.storage else None,
        exclude_trashed=args.exclude_trashed,
        versions=versions,
        notes_limit=args.notes,
        min_chapter_chars=args.min_chapter_chars,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else render(report))
    if args.gate:
        verdict = report["overall"]["verdict"]
        if verdict != "pass":
            print(f"\n❌ 卡片厚度门禁未通过（verdict={verdict}）", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
