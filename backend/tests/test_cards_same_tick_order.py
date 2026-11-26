"""同刻多行 ⇒ 顺序必须按**插入序**（rowid）：卡片列表分页与"最新一条"缓存

## 为什么这几条用例存在（2026-11-23，M1 P1 余量：卡片侧）

本机 Windows 的系统时钟粒度实测约 **15.6 ms**：连续两次 `datetime.now(utc)`
取值**逐字节相同**，而理解管道一次写几十张卡，`created_at` 更是同批同刻。
原先这些查询只写 `ORDER BY created_at`，没有 tiebreak。

## ★ 关键实测：这不是"理论上可能"，而是确定性取到**最旧**的那一行

去掉 tiebreak 在 SQLite 上并不会退化成随机 —— 它更糟：真实 schema 上的
查询计划是「SEARCH … USING INDEX ix_xxx_user_id + USE TEMP B-TREE FOR
ORDER BY」，临时 B 树按**扫描顺序（rowid 升序）** 稳定输出并列行，
**与 DESC 无关**。实测（三行同刻、行 id 与插入序反向）：

    ORDER BY created_at DESC  ⇒  zzz-old, mmm-mid, aaa-new   （最旧在前！）

于是"最新在前"的列表页第 1 页显示的是**最旧**的那几张；
`LIMIT 1` 的"取最新一条"取到的是**最旧**的那条缓存。

## 为什么 `id` 刻意与插入序**反向**

先插入的取名 `zzz-…`、后插入的取名 `aaa-…`：任何"按 id 排"的实现都会把
**更旧**的行排在前面，于是"顺序对不对"是**确定性**可断言的（真实 UUID 是
随机数，靠它复现等于赌运气）。`created_at` 同样显式钉成同一个值 ——
靠"两次 now() 恰好同刻度"是赌时钟，慢机器上用例会退化成"跑了个寂寞"。

## 撤掉修复就红（实测过，见 §17）

- `api/cards.py` 的 `newest_first(…, "knowledge_cards")` 换回
  `KnowledgeCard.created_at.desc()` ⇒ `test_first_page_is_the_newest` 红
  （第 1 页变成最旧的两张）。
- `knowledge_link_service._latest_combined_cache` 的 `newest_first(…)` 换回
  `created_at.desc()` ⇒ `test_latest_cache_is_the_last_inserted` 红
  （命中最旧的那条缓存）。
"""

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.models.assessment import AssessmentResult
from app.models.knowledge_card import KnowledgeCard
from app.models.note import Note, NoteRole, NoteStatus, SourceType
from app.models.user import User

#: 三行共用的同一个时刻（带微秒，与 SQLite 里存的值格式一致）
SAME_TICK_TS = datetime(2026, 11, 23, 9, 34, 31, 215844, tzinfo=timezone.utc)

#: 先插入的那行（id 故意最大 ⇒ 任何"按 id 排"都会把它排在最前）
OLD_ID = "zzz-old-first-inserted"
MID_ID = "mmm-mid-second-inserted"
#: 最后插入的那行（id 故意最小）
NEW_ID = "aaa-new-last-inserted"


async def _make_user(session_factory, email: str = "sametick-card@example.com") -> str:
    uid = str(uuid.uuid4())
    async with session_factory() as db:
        db.add(User(id=uid, email=email, username=f"u{uid[:8]}", hashed_password="x", is_active=True))
        await db.commit()
    return uid


async def _make_note(session_factory, user_id: str, note_id: str = None, title: str = "n") -> str:
    nid = note_id or str(uuid.uuid4())
    async with session_factory() as db:
        db.add(
            Note(
                id=nid,
                user_id=user_id,
                title=title,
                status=NoteStatus.converted,
                source_type=SourceType.pdf,
                note_role=NoteRole.material,
                created_at=SAME_TICK_TS,
                updated_at=SAME_TICK_TS,
            )
        )
        await db.commit()
    return nid


@pytest.mark.asyncio
class TestSameTickCardPagination:
    """`api/cards.py` 的卡片列表分页（JOIN notes 取标题）

    ⚠️ 这条分页查询 JOIN 了 `notes`：`rowid` **必须**写表名前缀
    （`knowledge_cards.rowid`），裸 `rowid` 在两张表都有的 JOIN 里是
    `ambiguous column name`，端点直接 500。本用例走端点的**真实函数**，
    所以那个错误也会在这里红。
    """

    async def _three_cards_same_tick(self, test_db) -> str:
        uid = await _make_user(test_db)
        nid = await _make_note(test_db, uid)
        async with test_db() as db:
            # 插入序 = 列表顺序：zzz → mmm → aaa；rowid 1/2/3，id 与它反向
            for cid, title in ((OLD_ID, "最旧"), (MID_ID, "中间"), (NEW_ID, "最新")):
                db.add(
                    KnowledgeCard(
                        id=cid,
                        user_id=uid,
                        note_id=nid,
                        card_type="concept",
                        title=title,
                        content=f"content-{title}",
                        created_at=SAME_TICK_TS,
                        updated_at=SAME_TICK_TS,
                    )
                )
            await db.commit()

        async with test_db() as db:
            stamps = (
                (await db.execute(select(KnowledgeCard.created_at).where(KnowledgeCard.user_id == uid))).scalars().all()
            )
        assert len(stamps) == 3, f"夹具前提不成立：应当有 3 张卡，实际 {len(stamps)}"
        assert len(set(stamps)) == 1, f"夹具前提不成立：三张卡的 created_at 应当完全相同，实际 {stamps}"
        return uid

    async def test_first_page_is_the_newest(self, test_db):
        """★ 第 1 页必须是**最新**的两张卡，第 2 页是最旧的那张

        撤掉修复（回归成 `ORDER BY created_at DESC`）后第 1 页会变成
        `[zzz-old, mmm-mid]` —— 用户打开卡片列表看到的是最旧的卡片。
        """
        from app.api.cards import get_all_cards

        uid = await self._three_cards_same_tick(test_db)

        async with test_db() as db:
            current_user = await db.get(User, uid)
            assert current_user is not None, "夹具前提不成立：用户不存在"

            # 直接调用端点函数（不走 HTTP）：这里测的是 SQL 定序，
            # 不必经过鉴权/限流。⚠️ `note_id`/`keyword` 必须显式给值 ——
            # 函数签名里的默认值是 FastAPI 的 `Query(...)` 对象。
            page1 = await get_all_cards(
                current_user=current_user, db=db, page=1, page_size=2, note_id=None, keyword=None
            )
            page2 = await get_all_cards(
                current_user=current_user, db=db, page=2, page_size=2, note_id=None, keyword=None
            )

        ids1 = [item.id for item in page1.items]
        ids2 = [item.id for item in page2.items]

        assert ids1 == [NEW_ID, MID_ID], f"第 1 页必须最新在前，实际 {ids1}（回归 = 最旧在前）"
        assert ids2 == [OLD_ID], f"第 2 页应当只剩最旧的那张，实际 {ids2}"
        assert page1.total == 3
        # 分页契约：两页不重不漏
        assert set(ids1) | set(ids2) == {OLD_ID, MID_ID, NEW_ID}
        assert not (set(ids1) & set(ids2)), f"跨页重复：{ids1} ∩ {ids2}"


@pytest.mark.asyncio
class TestSameTickLatestCombinedCache:
    """`knowledge_link_service` 的"取最新一条联合分析缓存"（本轮 `:237`）

    13 处里唯一一处"取最新一条"的**真缺陷**：命中的是旧缓存 ⇒ 用户拿到
    上一次的联合分析结果，而且只要两次缓存的 `created_at` 同刻度就**稳定**
    复现（不是偶发）。
    """

    async def _two_caches_same_tick(self, test_db, signature: str) -> str:
        uid = await _make_user(test_db, "sametick-link@example.com")
        async with test_db() as db:
            # 先插 zzz-old、后插 aaa-new，两行 created_at 完全相同
            for aid, marker in ((OLD_ID, "old"), (NEW_ID, "new")):
                db.add(
                    AssessmentResult(
                        id=aid,
                        user_id=uid,
                        material_note_ids=[],
                        personal_note_ids=[],
                        mode="combined_extract",
                        scores={"marker": marker},
                        overall_score=0,
                        suggestions="",
                        link_signature=signature,
                        is_stale=False,
                        created_at=SAME_TICK_TS,
                        updated_at=SAME_TICK_TS,
                    )
                )
            await db.commit()

        async with test_db() as db:
            stamps = (
                (await db.execute(select(AssessmentResult.created_at).where(AssessmentResult.user_id == uid)))
                .scalars()
                .all()
            )
        assert len(stamps) == 2 and len(set(stamps)) == 1, f"夹具前提不成立：两行应当同刻，实际 {stamps}"
        return uid

    async def test_latest_cache_is_the_last_inserted(self, test_db):
        """★ "最新缓存"必须是**最后插入**的那条

        撤掉修复后这里取到 `zzz-old…`（最旧那条）—— 用户看到的是过期的
        联合分析结果。
        """
        from app.services.knowledge_link_service import _latest_combined_cache

        signature = "sig-same-tick"
        uid = await self._two_caches_same_tick(test_db, signature)

        async with test_db() as db:
            latest = await _latest_combined_cache(db, user_id=uid, link_signature=signature)

        assert latest is not None, "夹具前提不成立：缓存应当命中"
        assert latest.id == NEW_ID, f"必须取最后插入的那条缓存，实际取到 {latest.id}（回归 = 最旧那条）"
        assert latest.scores == {"marker": "new"}

    async def test_stale_cache_is_ignored(self, test_db):
        """反向判据：已失效的缓存不能被当成"最新"

        否则 tiebreak 修好了、缓存的**过滤**口径又对不上（把一条本该重算的
        旧缓存当成命中）。
        """
        from app.services.knowledge_link_service import _latest_combined_cache

        signature = "sig-stale"
        uid = await self._two_caches_same_tick(test_db, signature)
        async with test_db() as db:
            for aid in (OLD_ID, NEW_ID):
                row = await db.get(AssessmentResult, aid)
                row.is_stale = True
            await db.commit()

        async with test_db() as db:
            assert await _latest_combined_cache(db, user_id=uid, link_signature=signature) is None


class TestInsertOrderHelper:
    """`app/utils/insert_order.py` —— "插入序"的**唯一**定义处

    13 处各写一份 `literal_column("rowid")` 时最容易错的是 JOIN **忘了表名
    前缀**（直接 `ambiguous column name`）。口径收在一处之后，这里守住它
    生成的表达式形状就守住了全部调用点。
    """

    def test_bare_rowid_for_single_table(self):
        from app.utils.insert_order import insert_seq

        assert str(insert_seq()) == "rowid"
        assert str(insert_seq().desc()) == "rowid DESC"

    def test_prefixed_rowid_for_join(self):
        from app.utils.insert_order import insert_seq

        assert str(insert_seq("knowledge_cards")) == "knowledge_cards.rowid"

    def test_newest_and_oldest_helpers_shape(self):
        from app.models.note import Note
        from app.utils.insert_order import newest_first, oldest_first

        new = newest_first(Note.created_at, "notes")
        old = oldest_first(Note.created_at)
        assert [str(clause) for clause in new] == ["notes.created_at DESC", "notes.rowid DESC"]
        assert [str(clause) for clause in old] == ["notes.created_at ASC", "rowid ASC"]
