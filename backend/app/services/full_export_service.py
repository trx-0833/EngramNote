"""全数据导出服务（审计缺口：学习历史无出口 = 个人知识库工具的信任底线）

## 这个模块为什么存在

`GET /notes/export`（B4）导的是**笔记正文**；卡片、题目、复习记录、
复习状态、学习目标、问答历史都没有出口。其中 `review_logs` 是
**最不可再生的学习资产**：`predicted_retention` 只能在复习那一刻写下
（见 `models/review_log.py` 的列注释），删库后无法重建 ——
一个本地单用户工具必须让用户能把**全部**属于自己的数据搬走。

## 形态：一个 ZIP，每实体一个 JSONL

- 文件名 = 数据库表名（`notes.jsonl`、`review_logs.jsonl`…），
  用户拿到手就能按表对号入座，不需要学第二套命名。
- 字段名**跟模型列**（数据库列名，如 `metadata` 而不是 Python 侧的
  `metadata_`）—— 这份导出面向的是"搬走 / 离线分析"，忠于存储比忠于
  ORM 属性名更有用。
- `manifest.json` 记导出时间、各实体行数、格式版本 —— 行数是对账的
  唯一凭据，"导出完成"必须可验证而不是口头承诺。

## 两条刻意的排除

1. **向量列不导出**（`knowledge_cards.embedding`）：数百 KB/行的 BLOB
   会让 ZIP 膨胀一个数量级，而向量由 `embedding_model` 重建即可，
   不是"用户的记忆"。`embedding_model/dim/has_embedding` 保留 ——
   它们记录"当时用哪个模型嵌的"，是溯源信息不是向量本身。
2. **不做筛选、不失败**：这是"全部数据"的导出，行数为零的实体照样
   写文件（空文件）并计入 manifest —— 用户要的是"确凿地拿到了全部"，
   缺一个文件会让人怀疑漏了什么。

## 查询分批

SQLite 单写者模型下一次 `SELECT` 几万行虽然只读，但 ORM 实体化整批
会占内存；按 500 行分页（`id` 排序保证分页确定性），与列表接口的
分页模式同构。
"""

from __future__ import annotations

import json
import tempfile
import zipfile
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, AsyncIterator, Dict, List, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.knowledge_card import KnowledgeCard
from ..models.learning_goal import LearningGoal
from ..models.note import Note
from ..models.qa_history import QASession, QATurn
from ..models.quiz_item import QuizItem
from ..models.review_log import ReviewLog
from ..models.review_state import ReviewState

#: 导出格式版本：字段集合/语义变化时 +1，导入方据此分流
EXPORT_FORMAT_VERSION = 1

#: 每批查询行数：与列表接口分页同一量级，避免一次实体化全部行
BATCH_SIZE = 500

#: 每个实体的 (ORM 属性名, 导出字段名) 列表。
#:
#: - 导出字段名 = **数据库列名**（`metadata_` → `metadata`）。
#: - 向量列（`KnowledgeCard.embedding`）刻意缺席 —— 见模块 docstring。
#: - 顺序照抄模型定义，方便人工与表结构对照。
_FIELDS: Dict[str, Tuple[type, List[Tuple[str, str]]]] = {
    "notes": (
        Note,
        [
            ("id", "id"),
            ("user_id", "user_id"),
            ("title", "title"),
            ("source_type", "source_type"),
            ("original_file_path", "original_file_path"),
            ("original_md_path", "original_md_path"),
            ("clean_md_path", "clean_md_path"),
            ("status", "status"),
            ("file_size", "file_size"),
            ("page_count", "page_count"),
            ("error_message", "error_message"),
            ("folder_id", "folder_id"),
            ("note_role", "note_role"),
            ("metadata_", "metadata"),
            ("trashed_at", "trashed_at"),
            ("created_at", "created_at"),
            ("updated_at", "updated_at"),
        ],
    ),
    "knowledge_cards": (
        KnowledgeCard,
        [
            ("id", "id"),
            ("user_id", "user_id"),
            ("note_id", "note_id"),
            ("card_type", "card_type"),
            ("title", "title"),
            ("content", "content"),
            ("summary", "summary"),
            ("chapter_title", "chapter_title"),
            ("source_text", "source_text"),
            ("metadata_", "metadata"),
            ("card_category", "card_category"),
            ("is_key_point", "is_key_point"),
            ("is_difficulty", "is_difficulty"),
            ("mastery_level", "mastery_level"),
            ("source_note_ids", "source_note_ids"),
            ("parent_card_id", "parent_card_id"),
            ("content_hash", "content_hash"),
            ("prompt_version", "prompt_version"),
            # embedding（BLOB 向量）刻意不导出；下面三个是溯源元数据，保留
            ("embedding_model", "embedding_model"),
            ("embedding_dim", "embedding_dim"),
            ("has_embedding", "has_embedding"),
            ("created_at", "created_at"),
            ("updated_at", "updated_at"),
        ],
    ),
    "quiz_items": (
        QuizItem,
        [
            ("id", "id"),
            ("user_id", "user_id"),
            ("card_id", "card_id"),
            ("note_id", "note_id"),
            ("question_type", "question_type"),
            ("difficulty", "difficulty"),
            ("question", "question"),
            ("answer", "answer"),
            ("options", "options"),
            ("explanation", "explanation"),
            ("metadata_", "metadata"),
            ("prompt_version", "prompt_version"),
            ("interval", "interval"),
            ("repetition", "repetition"),
            ("easiness_factor", "easiness_factor"),
            ("next_review_at", "next_review_at"),
            ("last_reviewed_at", "last_reviewed_at"),
            ("review_count", "review_count"),
            ("created_at", "created_at"),
            ("updated_at", "updated_at"),
        ],
    ),
    "review_logs": (
        ReviewLog,
        [
            # 复习记录是**最不可再生的学习资产**：predicted_retention 事后
            # 无法重建（见 models/review_log.py）。全量导出，一个字段都不少。
            ("id", "id"),
            ("user_id", "user_id"),
            ("quiz_id", "quiz_id"),
            ("card_id", "card_id"),
            ("note_id", "note_id"),
            ("user_answer", "user_answer"),
            ("is_correct", "is_correct"),
            ("quality", "quality"),
            ("self_rating", "self_rating"),
            ("grading_method", "grading_method"),
            ("grading_detail", "grading_detail"),
            ("time_spent_ms", "time_spent_ms"),
            ("rating", "rating"),
            ("predicted_retention", "predicted_retention"),
            ("item_type", "item_type"),
            ("review_at", "review_at"),
            ("created_at", "created_at"),
            ("updated_at", "updated_at"),
        ],
    ),
    "review_states": (
        ReviewState,
        [
            ("id", "id"),
            ("user_id", "user_id"),
            ("item_type", "item_type"),
            ("item_id", "item_id"),
            ("interval_days", "interval_days"),
            ("repetition", "repetition"),
            ("easiness_factor", "easiness_factor"),
            ("stability", "stability"),
            ("difficulty", "difficulty"),
            ("next_review_at", "next_review_at"),
            ("last_reviewed_at", "last_reviewed_at"),
            ("lapses", "lapses"),
            ("state", "state"),
            ("review_count", "review_count"),
            ("created_at", "created_at"),
            ("updated_at", "updated_at"),
        ],
    ),
    "learning_goals": (
        LearningGoal,
        [
            ("id", "id"),
            ("user_id", "user_id"),
            ("name", "name"),
            ("type", "type"),
            ("scope_notes", "scope_notes"),
            ("scope_folders", "scope_folders"),
            ("target_mastery", "target_mastery"),
            ("deadline", "deadline"),
            ("status", "status"),
            ("progress_cache", "progress_cache"),
            ("last_progress_refresh", "last_progress_refresh"),
            ("created_at", "created_at"),
            ("updated_at", "updated_at"),
        ],
    ),
    "qa_sessions": (
        QASession,
        [
            ("id", "id"),
            ("user_id", "user_id"),
            ("surface", "surface"),
            ("note_id", "note_id"),
            ("title", "title"),
            ("turn_count", "turn_count"),
            ("last_question", "last_question"),
            ("deleted_at", "deleted_at"),
            ("created_at", "created_at"),
            ("updated_at", "updated_at"),
        ],
    ),
    "qa_turns": (
        QATurn,
        [
            ("id", "id"),
            ("session_id", "session_id"),
            ("user_id", "user_id"),
            ("question", "question"),
            ("answer", "answer"),
            ("status", "status"),
            ("error_code", "error_code"),
            ("provider", "provider"),
            ("model", "model"),
            ("prompt_version", "prompt_version"),
            ("retrieval_status", "retrieval_status"),
            ("retrieval_query", "retrieval_query"),
            ("sources_json", "sources_json"),
            ("feedback", "feedback"),
            ("scope_json", "scope_json"),
            ("context_turns", "context_turns"),
            ("source_span_start", "source_span_start"),
            ("source_span_end", "source_span_end"),
            ("source_hash", "source_hash"),
            ("latency_ms", "latency_ms"),
            ("created_at", "created_at"),
            ("updated_at", "updated_at"),
        ],
    ),
}


def _serialize(value: Any) -> Any:
    """把 ORM 属性值转成 JSON 可序列化的标量

    - datetime/date → ISO 字符串（TZDateTime 列本身带 tzinfo，isoformat 保留时区）
    - Enum → value（str 枚举直接得到可读字符串）
    - Decimal → float（JSON 没有原生小数）
    - 其余（str/int/float/bool/None/dict/list）原样通过
    """
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Decimal):
        return float(value)
    return value


async def _iter_rows(db: AsyncSession, model: type, user_id: str) -> AsyncIterator[Any]:
    """按 `id` 排序分批取出该用户的全部行（只读，不分摊长事务）"""
    offset = 0
    while True:
        result = await db.execute(
            select(model).where(model.user_id == user_id).order_by(model.id).limit(BATCH_SIZE).offset(offset)
        )
        rows = result.scalars().all()
        if not rows:
            return
        for row in rows:
            yield row
        if len(rows) < BATCH_SIZE:
            return
        offset += BATCH_SIZE


async def build_full_export_archive(
    db: AsyncSession,
    user_id: str,
) -> Tuple[Any, Dict[str, Any]]:
    """组装全数据导出 ZIP

    Returns:
        (spool, manifest)：spool 是定位到偏移 0 的 `SpooledTemporaryFile`
        （小库在内存、大库自动落盘），调用方负责流式读出后 close；
        manifest 与 ZIP 内的 `manifest.json` 同构。

    生成方式与批量笔记导出（`api/notes/list_detail.py` 的 B4）同一模式：
    `SpooledTemporaryFile` 先写内存（1MB 阈值），超了自动落盘 ——
    小库不碰磁盘，大库不占内存。
    """
    from ..version import __version__

    spool = tempfile.SpooledTemporaryFile(max_size=1 << 20, mode="w+b")
    counts: Dict[str, int] = {}

    try:
        with zipfile.ZipFile(spool, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, (model, fields) in _FIELDS.items():
                written = 0
                # ⚠️ 必须用 `zf.open(..., "w")` 流式写：`writestr` 对**同名**
                # 条目不追加而是重复建档 —— 分批 writestr 同一个文件名会得到
                # N 个同名条目（解压工具行为未定义），这个坑只有行数超过
                # 单批缓冲时才会暴露。
                with zf.open(f"{name}.jsonl", "w") as out:
                    async for row in _iter_rows(db, model, user_id):
                        record = {out_name: _serialize(getattr(row, attr)) for attr, out_name in fields}
                        out.write((json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))
                        written += 1
                # 没有行的实体也写**空文件**并计入 manifest：缺文件会让人
                # 怀疑"是不是漏了"，空文件 + count=0 是确凿的"确实没有"。
                counts[name] = written

            manifest = {
                "format": "engramnote-full-export",
                "version": EXPORT_FORMAT_VERSION,
                "exported_at": datetime.now().astimezone().replace(microsecond=0).isoformat(),
                "user_id": user_id,
                "app_version": __version__,
                "counts": counts,
            }
            # manifest 最后写：行数是**实际写进去的**，先写就只能写计划数
            zf.writestr(
                "manifest.json",
                (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
            )
    except Exception:
        # 生成中途失败时不能把半截临时文件留给调用方（它不会 close）
        spool.close()
        raise

    spool.seek(0)
    return spool, manifest


__all__ = [
    "EXPORT_FORMAT_VERSION",
    "BATCH_SIZE",
    "build_full_export_archive",
]
