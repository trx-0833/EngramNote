"""清洗向量顺手落库回归（2026-11 审计 04-U05/W01）

历史事故：清洗任务已加载 4.3GB 嵌入模型、把全部 chunk 编码了一遍，
结果只拿去去重就丢弃；落库向量反而等 Beat 每 30 分钟的 backfill 重编
—— 每 chunk 编码成本 ×2、上传后语义检索空窗最长 30 分钟。

修复后按**内容寻址**把已算好的向量写进刚建的 chunk 行：内容完全一致
才写，分块出入自动放弃该条；降级模型一条都不写（与 backfill 护栏同口径）。
"""

import asyncio
import uuid

from sqlalchemy import select

from app.config import get_settings
from app.models.chunk import Chunk
from app.models.note import Note, SourceType
from app.models.user import User
from app.tasks.clean_tasks import _persist_fresh_embeddings


async def _seed(session_factory):
    uid = str(uuid.uuid4())
    nid = str(uuid.uuid4())
    async with session_factory() as db:
        db.add(
            User(
                id=uid,
                email=f"embed{uid[:8]}@example.com",
                username=f"u{uid[:8]}",
                hashed_password="x",
                is_active=True,
            )
        )
        await db.commit()
    async with session_factory() as db:
        db.add(Note(id=nid, user_id=uid, title="t", source_type=SourceType.pdf))
        await db.commit()
    return uid, nid


async def _add_chunk(session_factory, uid: str, nid: str, content: str, index: int) -> str:
    cid = str(uuid.uuid4())
    async with session_factory() as db:
        db.add(
            Chunk(
                id=cid,
                user_id=uid,
                note_id=nid,
                index=index,
                content=content,
                char_start=0,
                char_end=len(content),
            )
        )
        await db.commit()
    return cid


def _persist(test_db, nid: str, uid: str, vectors: dict, model: str) -> int:
    async def _run() -> int:
        async with test_db() as db:
            return await _persist_fresh_embeddings(
                db,
                note_id=nid,
                user_id=uid,
                vectors_by_content=vectors,
                model_name=model,
            )

    return asyncio.run(_run())


def _load_chunk(test_db, cid: str):
    async def _run():
        async with test_db() as db:
            row = (await db.execute(select(Chunk).where(Chunk.id == cid))).scalars().first()
            return row.has_embedding, row.embedding_dim, row.embedding_model, row.embedding

    return asyncio.run(_run())


class TestPersistFreshEmbeddings:
    def test_content_addressed_write(self, test_db):
        """★ 内容一致才写：命中 2/3，未命中的保持未嵌入（交给 backfill）"""
        uid, nid = asyncio.run(_seed(test_db))
        a = asyncio.run(_add_chunk(test_db, uid, nid, "alpha", index=0))
        b = asyncio.run(_add_chunk(test_db, uid, nid, "beta", index=1))
        c = asyncio.run(_add_chunk(test_db, uid, nid, "gamma", index=2))

        model = get_settings().embedding_model
        written = _persist(
            test_db,
            nid,
            uid,
            {"alpha": [0.1, 0.2], "beta": [0.3, 0.4]},
            model,
        )
        assert written == 2

        for cid in (a, b):
            has, dim, model_name, blob = _load_chunk(test_db, cid)
            assert has is True, cid
            assert dim == 2, cid
            assert model_name == model, cid
            assert blob, "向量 BLOB 必须真的写进去"

        has, dim, _model, blob = _load_chunk(test_db, c)
        assert has is False and dim is None and blob is None, "未命中的行必须保持未嵌入——绝不张冠李戴"

    def test_degraded_model_refuses_to_write(self, test_db):
        """★ 降级模型一条都不写（与 backfill 的拒写护栏同口径）"""
        uid, nid = asyncio.run(_seed(test_db))
        a = asyncio.run(_add_chunk(test_db, uid, nid, "alpha", index=0))

        written = _persist(
            test_db,
            nid,
            uid,
            {"alpha": [0.1, 0.2]},
            "bge-small-degraded-fallback",
        )
        assert written == 0

        has, _dim, _model, _blob = _load_chunk(test_db, a)
        assert has is False, "降级模型的向量绝不能混进库（混杂维度比缺向量更难收拾）"
