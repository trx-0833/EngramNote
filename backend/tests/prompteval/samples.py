"""样本：从真库**只读**导出、落盘成 JSON，供用例引用

## 为什么样本要落盘成 JSON，而不是让用例直接读真库

1. **CI 里没有真库**（`backend/data/db/engramnote.db` 是本机数据，不入库），
   而 replay 必须在默认 `pytest` 里秒级跑通；
2. 用例输入必须是**可审计的常量**：如果每次跑都从库里有（可能已变的）行取，
   "基线 vs 现状"的对比就失去意义；
3. 真库一律 `mode=ro` 打开（`file:...?mode=ro`），本模块**没有任何写路径**。

## 脱敏口径（按 `AGENTS.md` §本机项目）

- **保留**笔记/章节原文与卡片文本：这是本机项目的真实资料，去掉电站名会让
  `source_text ⊆ 章节原文` 这类断言失去意义（审计 §6.5 D2 明确要求"样本从真库取"）；
- **剔除**：`user_id`、`session_id`、邮箱、文件名、任何密钥/路径以外的东西。
  `_RO` 查询里逐列点名，不用 `select *`，就是为了让"不会带出用户列"这件事**结构性成立**。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

#: 样本文件与用例目录同级（`tests/evalsets/samples/`）
SAMPLES_DIRNAME = "samples"

#: 选样清单：**人工挑的 5 个（笔记, 章节）组合**，理由见 `evalsets/README.md`。
#: 选择判据（不是随机）：该章节的卡片数 ≥3、章节原文长度 335–1900 字、
#: 且卡片 `chapter_title` 能在 `chunks.heading_path` 里唯一对上。
#: 元组 = (样本键, notes.id 前缀, 章节 short_title, 这一档用来测什么)
SAMPLE_CHAPTERS: Tuple[Tuple[str, str, str, str], ...] = (
    ("autodev-sync", "641aac17", "4.1.1 机组同期装置", "抽卡·原文子串 6/6 命中（可 gate）"),
    ("diesel-run", "d11d8f48", "5.1.2 运行规定", "抽卡·长章节（1850 字，源文本 5/6 命中）"),
    ("dcsys-ops", "35ee2162", "5.2 运行规定", "抽卡/出题·源文本 1/6 命中（只报）"),
    ("dcsys-fault", "35ee2162", "8 故障及事故处理", "抽卡/出题·源文本 4/6 命中"),
    ("battery-ch1", "f23c454a", "第一章 蓄电池基础概念", "抽卡·小章节（335 字）"),
)


class SampleError(RuntimeError):
    """样本缺失（没跑 `--dump-samples` 或样本被删）"""


def _ro_connect(db_path: Path) -> sqlite3.Connection:
    """只读连接（`mode=ro`）：本模块**不允许**写真库，连接层就锁死"""
    if not db_path.is_file():
        raise SampleError(f"真库不存在: {db_path}")
    return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)


def _chapter_groups(conn: sqlite3.Connection, note_id: str) -> "Dict[str, List[str]]":
    """把某笔记的 chunks 按 `heading_path` 分组（保持 chunk 顺序）"""
    groups: Dict[str, List[str]] = {}
    for heading, content in conn.execute(
        "select heading_path, content from chunks where note_id = ? order by [index]", (note_id,)
    ):
        groups.setdefault(heading or "(未命名章节)", []).append(content or "")
    return groups


def _pick_note_id(conn: sqlite3.Connection, prefix: str) -> str:
    row = conn.execute("select id from notes where id like ? limit 1", (prefix + "%",)).fetchone()
    if not row:
        raise SampleError(f"真库里找不到 id 前缀为 {prefix} 的笔记")
    return row[0]


def dump_samples(db_path: Path, out_dir: Path) -> List[Path]:
    """从真库只读导出样本（`--dump-samples` 的实体）

    产出 4 个文件：`notes.json` / `cards.json` / `quiz_items.json` / `qa_turns.json`。
    幂等：同样的库导出同样的输入（`generated_at` 会变，其它不变）。
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    conn = _ro_connect(Path(db_path))
    written: List[Path] = []
    try:
        notes: Dict[str, Any] = {}
        cards_buckets: Dict[str, List[Dict[str, Any]]] = {}
        for key, note_prefix, short_title, _use in SAMPLE_CHAPTERS:
            note_id = _pick_note_id(conn, note_prefix)
            title = conn.execute("select title from notes where id = ?", (note_id,)).fetchone()[0]
            groups = _chapter_groups(conn, note_id)
            heading = _match_heading(groups, short_title)
            if heading is None:
                raise SampleError(f"{key}: 笔记 {note_id[:8]} 里找不到章节 {short_title!r}")
            text = "".join(groups[heading])
            notes.setdefault(note_id, {"note_id": note_id, "note_title": title, "chapters": {}})
            notes[note_id]["chapters"][heading] = {
                "heading": heading,
                "short_title": heading.split(">")[-1].strip(),
                "text": text,
                "chars": len(text),
            }
            cards_buckets[key] = _dump_cards(conn, note_id, short_title)

        notes_payload = {
            "generated_at": _now(),
            "source": "backend/data/db/engramnote.db (mode=ro)；剔除 user_id/session_id/邮箱",
            "notes": notes,
        }
        cards_payload = {
            "generated_at": _now(),
            "source": "knowledge_cards（prompt_version='1' 的真模型产物，已剔 user_id）",
            "groups": cards_buckets,
        }
        quiz_payload = {
            "generated_at": _now(),
            "source": "quiz_items（真模型产物，已剔 user_id）",
            "by_card": _dump_quiz_items(conn, cards_buckets),
        }
        qa_payload = {
            "generated_at": _now(),
            "source": "qa_turns（流式问答真回答；已剔 user_id/session_id，保留 sources 计数）",
            "turns": _dump_qa_turns(conn),
        }
    finally:
        conn.close()

    for name, payload in (
        ("notes.json", notes_payload),
        ("cards.json", cards_payload),
        ("quiz_items.json", quiz_payload),
        ("qa_turns.json", qa_payload),
    ):
        path = out_dir / name
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        written.append(path)
    return written


def _match_heading(groups: Dict[str, List[str]], short_title: str) -> Optional[str]:
    """`short_title` → 唯一 `heading_path`（后缀匹配；必须唯一）"""
    hits = [h for h in groups if h == short_title or h.split(">")[-1].strip() == short_title]
    if len(hits) == 1:
        return hits[0]
    return None


def _dump_cards(conn: sqlite3.Connection, note_id: str, short_title: str) -> List[Dict[str, Any]]:
    rows = conn.execute(
        """
        select id, title, content, source_text, chapter_title, card_type, created_at
        from knowledge_cards
        where note_id = ? and chapter_title = ? and prompt_version = '1'
        order by created_at, id
        limit 8
        """,
        (note_id, short_title),
    ).fetchall()
    return [
        {
            "card_id": cid,
            "title": title or "",
            "content": content or "",
            "source_text": source_text or "",
            "chapter_title": chapter_title or "",
            "card_type": card_type or "",
            "note_id": note_id,
            "created_at": str(created_at or ""),
        }
        for cid, title, content, source_text, chapter_title, card_type, created_at in rows
    ]


def _dump_quiz_items(
    conn: sqlite3.Connection, cards_buckets: Dict[str, List[Dict[str, Any]]]
) -> Dict[str, List[Dict[str, Any]]]:
    by_card: Dict[str, List[Dict[str, Any]]] = {}
    seen: Iterable[str] = [c["card_id"] for group in cards_buckets.values() for c in group]
    # `metadata` 列是 B2 的配额账本落点；老库可能还没有它（靠 `_migrate_sqlite` 补）
    # ⇒ 先探一眼列，没有就退回不含它的 SELECT，而不是让整次导出失败。
    columns = {str(row[1]) for row in conn.execute("pragma table_info(quiz_items)")}
    meta_expr = "metadata" if "metadata" in columns else "null as metadata"
    for card_id in dict.fromkeys(seen):
        rows = conn.execute(
            f"""
            select question_type, difficulty, question, answer, options, explanation,
                   prompt_version, created_at, {meta_expr}
            from quiz_items where card_id = ? order by created_at, id
            """,
            (card_id,),
        ).fetchall()
        if rows:
            by_card[card_id] = [
                {
                    "question_type": qt,
                    "difficulty": diff,
                    "question": q or "",
                    "answer": a or "",
                    "options": json.loads(opts) if opts else [],
                    "explanation": exp or "",
                    "prompt_version": pv,
                    "created_at": str(created_at or ""),
                    # B2 的配额账本（`{"plan":…,"actual":…,"shortfall":…}`）就落在这列里。
                    # 老库可能没有该列（select 到的会是 None）⇒ 保持 None，不臆造空字典。
                    "metadata": _loads_or_none(meta),
                }
                for qt, diff, q, a, opts, exp, pv, created_at, meta in rows
            ]
    return by_card


def _loads_or_none(raw: Any) -> Optional[Any]:
    """JSON 列 → Python 对象；空值或坏 JSON 一律 `None`（不猜）"""
    if raw is None or raw == "":
        return None
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _dump_qa_turns(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    turns: List[Dict[str, Any]] = []
    for question, answer, sources_json, retrieval_status, status, created_at in conn.execute(
        """
        select question, answer, sources_json, retrieval_status, status, created_at
        from qa_turns order by created_at
        """
    ):
        try:
            source_count = len(json.loads(sources_json)) if sources_json else 0
        except (TypeError, ValueError):
            source_count = 0
        turns.append(
            {
                "question": question or "",
                "answer": answer or "",
                "source_count": source_count,
                "retrieval_status": retrieval_status or "",
                "status": status or "",
                "created_at": str(created_at),
            }
        )
    return turns


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 加载（replay 只用这一半：不碰真库）
# ---------------------------------------------------------------------------


class Samples:
    """`tests/evalsets/samples/*.json` 的只读视图"""

    def __init__(self, root: Path):
        self.root = Path(root) / SAMPLES_DIRNAME
        self._cache: Dict[str, Dict[str, Any]] = {}

    def _load(self, name: str) -> Dict[str, Any]:
        if name not in self._cache:
            path = self.root / name
            if not path.is_file():
                raise SampleError(f"样本缺失: {path} —— 先跑 `python scripts/eval_prompt_outputs.py --dump-samples`")
            self._cache[name] = json.loads(path.read_text(encoding="utf-8"))
        return self._cache[name]

    def chapter_text(self, note_key: str, short_title: str) -> str:
        notes = self._load("notes.json")["notes"]
        hits = [
            chapter
            for note in notes.values()
            for chapter in note["chapters"].values()
            if chapter["short_title"] == short_title
        ]
        if not hits:
            raise SampleError(f"notes.json 里没有章节 {note_key}/{short_title}")
        if len({h["text"] for h in hits}) > 1:
            # 两篇笔记有同名章节时**不猜**：`source_text ⊆ 章节原文` 会因此悄悄判错
            raise SampleError(
                f"章节 {short_title!r} 在多篇笔记里同名且内容不同（{len(hits)} 处）——"
                "请在 `SAMPLE_CHAPTERS` 里改用不重名的元素，或扩展 look-up 键"
            )
        return hits[0]["text"]

    def chapters(self, note_key: str, short_titles: Iterable[str]) -> List[Dict[str, str]]:
        """按给定顺序返回章节 [{heading, short_title, text}]"""
        notes = self._load("notes.json")["notes"]
        wanted = list(short_titles)
        found: Dict[str, Dict[str, str]] = {}
        for note in notes.values():
            for chapter in note["chapters"].values():
                if chapter["short_title"] in wanted:
                    found[chapter["short_title"]] = chapter
        missing = [t for t in wanted if t not in found]
        if missing:
            raise SampleError(f"notes.json 缺章节 {missing}")
        return [found[t] for t in wanted]

    def cards(self, group_key: str) -> List[Dict[str, Any]]:
        groups = self._load("cards.json")["groups"]
        if group_key not in groups:
            raise SampleError(f"cards.json 里没有分组 {group_key}（现有 {sorted(groups)}）")
        return list(groups[group_key])

    def cards_for(self, inputs: Dict[str, Any]) -> List[Dict[str, Any]]:
        """按用例的 `inputs` 取卡片，并应用 `max_cards`（批次大小这一维）

        `max_cards` 让"同一章节、不同批次大小"成为可比较的用例 ——
        提示词里"每章 5–15 个"的数量压力正是靠这一维暴露的。
        """
        cards = self.cards(inputs["cards"])
        limit = inputs.get("max_cards")
        if limit:
            cards = cards[: int(limit)]
        return cards

    def quiz_items_for(self, card_id: str) -> List[Dict[str, Any]]:
        return list(self._load("quiz_items.json")["by_card"].get(card_id, []))

    def qa_turns(self) -> List[Dict[str, Any]]:
        return list(self._load("qa_turns.json")["turns"])


def load_samples(evalsets_root: Path) -> Samples:
    return Samples(Path(evalsets_root))
