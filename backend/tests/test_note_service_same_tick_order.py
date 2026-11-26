"""笔记列表分页：同刻多篇 ⇒ 顺序必须按**插入序**（rowid）

## 这是用户能直接看到的那一处（`note_service.get_notes_list`，本轮 `:116`）

本机 Windows 的系统时钟粒度实测约 **15.6 ms**：连着建/导入两篇笔记，
`created_at` 可以**逐字节相同**。原来只有 `ORDER BY created_at DESC`，
没有 tiebreak。

## ★ 实测：并列时 SQLite 稳定给出**最旧在前**（不是随机）

真实 schema 的查询计划是「SEARCH notes USING INDEX ix_notes_user_id
+ USE TEMP B-TREE FOR ORDER BY」——临时 B 树按扫描顺序（rowid 升序）
输出并列行，与 DESC 无关。于是 `page=1&page_size=2` 变成"最旧的两篇"：

    ORDER BY created_at DESC            ⇒  zzz-first, mmm-second  （第 1 页 = 最旧）
    ORDER BY created_at DESC, rowid DESC ⇒  aaa-third, mmm-second  （第 1 页 = 最新）

## 撤掉修复就红

把 `get_notes_list` 的 `newest_first(Note.created_at)` 换回
`Note.created_at.desc()` ⇒ `test_first_page_is_the_newest` 红。
"""

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.models.note import Note, NoteRole, NoteStatus, SourceType
from app.models.user import User

#: 三篇笔记共用的同一个时刻
SAME_TICK_TS = datetime(2026, 11, 23, 9, 34, 31, 215844, tzinfo=timezone.utc)

#: 先插入的那篇（id 故意最大 ⇒ 任何"按 id 排"都会把它排到最前）
OLD_ID = "zzz-old-first-inserted"
MID_ID = "mmm-mid-second-inserted"
#: 最后插入的那篇（id 故意最小）
NEW_ID = "aaa-new-last-inserted"


async def _three_notes_same_tick(session_factory) -> str:
    uid = str(uuid.uuid4())
    async with session_factory() as db:
        db.add(
            User(id=uid, email=f"{uid[:8]}@example.com", username=f"u{uid[:8]}", hashed_password="x", is_active=True)
        )
        await db.commit()

    async with session_factory() as db:
        for nid, title in ((OLD_ID, "最旧"), (MID_ID, "中间"), (NEW_ID, "最新")):
            db.add(
                Note(
                    id=nid,
                    user_id=uid,
                    title=title,
                    status=NoteStatus.converted,
                    source_type=SourceType.pdf,
                    note_role=NoteRole.material,
                    created_at=SAME_TICK_TS,
                    updated_at=SAME_TICK_TS,
                )
            )
        await db.commit()

    async with session_factory() as db:
        stamps = (await db.execute(select(Note.created_at).where(Note.user_id == uid))).scalars().all()
    assert len(stamps) == 3, f"夹具前提不成立：应当有 3 篇笔记，实际 {len(stamps)}"
    assert len(set(stamps)) == 1, f"夹具前提不成立：三篇笔记的 created_at 应当完全相同，实际 {stamps}"
    return uid


@pytest.mark.asyncio
class TestSameTickNotePagination:
    async def test_first_page_is_the_newest(self, test_db):
        """★ 第 1 页 = 最新的两篇，第 2 页 = 最旧的那篇，且两页不重不漏"""
        from app.services.note_service import get_notes_list

        uid = await _three_notes_same_tick(test_db)

        async with test_db() as db:
            page1, total = await get_notes_list(db, uid, page=1, page_size=2)
            page2, _ = await get_notes_list(db, uid, page=2, page_size=2)

        ids1 = [n.id for n in page1]
        ids2 = [n.id for n in page2]

        assert total == 3
        assert ids1 == [NEW_ID, MID_ID], f"第 1 页必须最新在前，实际 {ids1}（回归 = 最旧在前）"
        assert ids2 == [OLD_ID], f"第 2 页应当只剩最旧的那篇，实际 {ids2}"
        assert set(ids1) | set(ids2) == {OLD_ID, MID_ID, NEW_ID}, "分页漏行"
        assert not (set(ids1) & set(ids2)), f"跨页重复：{ids1} ∩ {ids2}"

    async def test_newest_n_is_by_insertion_order(self, test_db):
        """ "最近 N 篇"（`page=1` 截断）同样必须按插入序取**

        等价于 `LIMIT n`：并列时不 tiebreak，取到的是**最旧**的 N 篇。
        """
        from app.services.note_service import get_notes_list

        uid = await _three_notes_same_tick(test_db)

        async with test_db() as db:
            recent, _ = await get_notes_list(db, uid, page=1, page_size=1)

        assert [n.id for n in recent] == [NEW_ID], "'最近 1 篇'必须是最后插入的那篇（回归 = 最旧那篇）"

    async def test_pagination_is_stable_across_repeated_calls(self, test_db):
        """同一页连查两次必须给出**逐字节相同**的顺序

        并列行顺序不稳时，这是最直接的症状（前端每次刷新列表都在抖）。
        """
        from app.services.note_service import get_notes_list

        uid = await _three_notes_same_tick(test_db)

        orders = []
        for _ in range(3):
            async with test_db() as db:
                notes, _ = await get_notes_list(db, uid, page=1, page_size=3)
            orders.append([n.id for n in notes])

        assert orders[0] == orders[1] == orders[2], f"同一页的顺序不稳定：{orders}"
        assert orders[0] == [NEW_ID, MID_ID, OLD_ID]
