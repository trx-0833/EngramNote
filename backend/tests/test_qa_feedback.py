"""B2（`qa_turns.feedback` 列）+ B4（`qa_turns.scope_json` 列）的用例。

两列都是**新加的表结构**（AGENTS §2：可空、旧行不回填、回退 = 保留列不读）。
2026-11-19 C1：feedback 的 HTTP 端点作为孤儿删除（前端按钮从未开工），
但**列与模型字段保留**——这里继续守"迁移真的把两列加进了 qa_turns"
（防止"模型加了列但迁移漏了"）。端点本身的用例（写/改/取消/越权 404/非法值
422）随端点归档，复活配方见 docs/orphan-endpoints-archive.md §2.6。
"""

from __future__ import annotations

import pytest
from sqlalchemy import insert, text

from app.models.qa_history import QASession, QATurn
from app.models.user import User

_ME = "user-fb-me"
_OTHER = "user-fb-other"


async def _seed_turn(db) -> str:
    for uid, email in ((_ME, "fb-me@t.local"), (_OTHER, "fb-other@t.local")):
        await db.execute(insert(User).values(id=uid, email=email, username=uid, hashed_password="x", is_active=True))
    # qa_turns.session_id 有 FK —— 先种会话，否则 FK 约束失败
    await db.execute(
        insert(QASession).values(
            id="sess-fb-1",
            user_id=_ME,
            surface="global",
            title="反馈测试",
        )
    )
    await db.execute(
        insert(QATurn).values(
            id="turn-fb-1",
            user_id=_ME,
            session_id="sess-fb-1",
            question="浮充是什么",
            answer="长期恒压",
            status="ok",
        )
    )
    await db.commit()
    return "turn-fb-1"


def _auth(uid: str) -> dict:
    from app.services.auth_service import create_access_token

    return {"Authorization": f"Bearer {create_access_token(uid)}"}


@pytest.mark.asyncio
class TestColumnsExist:
    async def test_migration_added_both_columns(self, test_db):
        """B2/B4 的列必须真的被迁移加上（模型加列 + 迁移漏了 = 上线即 500）"""
        async with test_db() as db:
            await _seed_turn(db)
            rows = (await db.execute(text("PRAGMA table_info(qa_turns)"))).all()
        cols = {r[1] for r in rows}
        assert "feedback" in cols, f"迁移没加 feedback（现有列：{sorted(cols)}）"
        assert "scope_json" in cols, f"迁移没加 scope_json（现有列：{sorted(cols)}）"
