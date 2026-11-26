"""B1 题目侧影子机制——单元层（指纹 / 清理 / 孤儿审计）+ 卡片侧影子数据安全

端到端（重跑成功/失败/半途）在 `tests/test_understand_tasks.py`；
本文件守的是三个**纯函数级**契约，任何一条坏了端到端用例都会以难以归因的方式红：

1. `quiz_content_hash` 的稳定性：只改空白/全角半角**不算**内容变化
   （否则模型每次重跑都像"内容变了" ⇒ 复习记录全丢，改造等于没做）；
2. `cleanup_shadow_quizzes` 只删影子题，旧题与其复习记录一条不碰
   （失败路径的最后一道防线）；
3. `count_orphan_states` 真的能数出孤儿、且对未知 `item_type` 报错而不是回 0
   （门禁指标最怕"恒为 0 的假绿灯"）。

§4（文件末尾）是 2026-11-23 审计的三条**数据丢失级**缺陷的回归：
D-02（影子清理删真题）、D-03（卡级 ReviewLog 让清理整笔回滚）、
C-05（门拒 ⇒ 同名旧卡连同题目与复习记录被级联删）。

§5 是同一轮收紧的两条写路径契约：影子卡清不掉时**逐张跳过**（D-02 的
"整笔回滚"改成"跳过这一张、其余照清"），以及 `submit_answer` 对影子题
**在任何写之前拒绝**（A-06 遗留的第二条写路径）。
"""

import json
import logging
import os
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import select, text

from app.models.knowledge_card import CardCategory, CardType, KnowledgeCard
from app.models.note import Note, NoteStatus, SourceType
from app.models.quiz_item import DifficultyLevel, QuestionType, QuizItem
from app.models.review_log import ReviewLog
from app.models.review_state import ITEM_TYPE_CARD, ITEM_TYPE_QUIZ, ReviewState, ReviewStateKind
from app.models.user import User
from app.services.card_intake_service import GateConfig, card_content_hash, save_cards_idempotent
from app.services.review_state_service import count_orphan_quiz_states, count_orphan_states
from app.services.shadow_promotion import (
    cleanup_shadow_cards,
    cleanup_shadow_quizzes,
    promote_shadow_cards,
    quiz_content_hash,
)


# ---------------------------------------------------------------------------
# 1. 指纹
# ---------------------------------------------------------------------------


class TestQuizContentHash:
    def test_whitespace_and_fullwidth_do_not_change_hash(self):
        """只改空白/全角半角 ⇒ 同一指纹（否则重跑必删旧题）"""
        base = quiz_content_hash("阀位指示器与管道平行表示什么？", "开启", QuestionType.choice)
        variant = quiz_content_hash("  阀位指示器与管道平行表示什么？\n", "开启  ", "choice")
        assert base == variant
        # NFKC：全角问号/括号折成半角
        assert quiz_content_hash("问题（甲）？", "答案", "choice") == quiz_content_hash("问题(甲)?", "答案", "choice")

    def test_type_and_answer_change_hash(self):
        question = "阀位指示器与管道平行表示什么？"
        choice = quiz_content_hash(question, "开启", QuestionType.choice)
        fill = quiz_content_hash(question, "开启", QuestionType.fill_blank)
        other_answer = quiz_content_hash(question, "关闭", QuestionType.choice)
        assert len({choice, fill, other_answer}) == 3, "题型或答案变了必须是另一道题"

    def test_options_are_not_part_of_the_hash(self):
        """选项**不**参与指纹：选项顺序/措辞变化不该被当成"内容变了"

        理由见 `quiz_content_hash` 的 docstring：选项是呈现方式，算进去会让
        "同题必删"，而选项本来就会在复用时被就地更新。
        """
        h1 = quiz_content_hash("问", "答", QuestionType.choice)
        h2 = quiz_content_hash("问", "答", QuestionType.choice)
        assert h1 == h2
        assert len(h1) == 32, "与 quiz_items.content_hash 的列宽（VARCHAR(32)）一致"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


async def _seed(test_db) -> tuple:
    uid = str(uuid.uuid4())
    nid = str(uuid.uuid4())
    cid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            User(
                id=uid,
                email=f"qshadow{uid[:8]}@example.com",
                username=f"u{uid[:8]}",
                hashed_password="x",
                is_active=True,
            )
        )
        await db.commit()
    async with test_db() as db:
        db.add(Note(id=nid, user_id=uid, title="t", source_type=SourceType.pdf, status=NoteStatus.archived))
        await db.commit()
    # 卡片单独一个事务：同一层 flush 里 notes 与 knowledge_cards 没有 relationship，
    # SQLAlchemy 不保证先后，会撞 `FOREIGN KEY constraint failed`
    async with test_db() as db:
        db.add(
            KnowledgeCard(
                id=cid,
                user_id=uid,
                note_id=nid,
                card_type=CardType.concept,
                title="阀门开闭",
                content="阀位指示器与管道平行表示开启，垂直表示关闭。",
            )
        )
        await db.commit()
    return uid, nid, cid


async def _add_quiz(test_db, uid, nid, cid, question, answer, *, is_shadow=False):
    qid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            QuizItem(
                id=qid,
                user_id=uid,
                note_id=nid,
                card_id=cid,
                question_type=QuestionType.choice,
                difficulty=DifficultyLevel.easy,
                question=question,
                answer=answer,
                options=json.dumps(["A", "B"], ensure_ascii=False),
                is_shadow=is_shadow,
                content_hash=quiz_content_hash(question, answer, QuestionType.choice),
            )
        )
        await db.commit()
    return qid


class TestPromotionGuards:
    @pytest.mark.asyncio
    async def test_promote_without_shadow_deletes_nothing(self, test_db):
        """没有影子题时转正是空操作，**不能**把旧题全判成 stale 删掉

        防一次误调用（或未来新调用方）把整个题库连同复习历史清空。
        """
        from datetime import datetime, timezone

        from app.services.shadow_promotion import promote_shadow_quizzes

        uid, nid, cid = await _seed(test_db)
        qid = await _add_quiz(test_db, uid, nid, cid, "旧题", "旧答")
        async with test_db() as db:
            db.add(
                ReviewLog(
                    user_id=uid,
                    quiz_id=qid,
                    card_id=cid,
                    note_id=nid,
                    user_answer="旧答",
                    is_correct=True,
                    quality=5,
                    grading_method="choice",
                    review_at=datetime.now(timezone.utc),
                )
            )
            await db.commit()

        async with test_db() as db:
            result = await promote_shadow_quizzes(db, nid)

        assert result == {"promoted": 0, "reused": 0, "old_deleted": 0, "kept": 1, "deduped": 0}
        async with test_db() as db:
            quizzes = (await db.execute(select(QuizItem).where(QuizItem.note_id == nid))).scalars().all()
            logs = (await db.execute(select(ReviewLog).where(ReviewLog.note_id == nid))).scalars().all()
        assert [q.id for q in quizzes] == [qid], "空转正的误调用不得删题"
        assert len(logs) == 1


class TestPromotionWithReviewLog:
    """★ 影子行**带** ReviewLog 时：转正不能失败，且那条日志必须被清掉

    ## 为什么这条用例必须存在（2026-11 AI 审计 A-06）

    "影子题不该有复习记录"是**设计意图**，不是数据库保证。修复前
    `api/quick_review.py` 的列表会返回影子题、提交路径只按 id 取题 ⇒ 用户能对
    影子题作答并写出 `ReviewLog`。而 `review_logs.quiz_id` 是 **NO ACTION** 外键
    （`models/review_log.py`），`PRAGMA foreign_keys=ON`（`database.py:131`）下
    删影子行会抛 `IntegrityError` ⇒ **整笔转正回滚**：刚转正的题、刚复用的旧题、
    刚删掉的 stale 题全部退回，用户只看到"重跑失败"。

    对照：`cleanup_shadow_quizzes`（`:567`）一直删子行，只有"转正删被吞并的影子行"
    这一处漏了 —— 本用例钉的就是这一处。
    """

    @pytest.mark.asyncio
    async def test_promotion_survives_and_clears_shadow_review_log(self, test_db):
        from datetime import datetime, timezone

        from app.services.shadow_promotion import promote_shadow_quizzes

        uid, nid, cid = await _seed(test_db)
        old_qid = await _add_quiz(test_db, uid, nid, cid, "旧题", "旧答")
        # 同内容 ⇒ 影子行会被"复用"吞并并删除；它身上带着一条复习记录（异常数据）
        shadow_qid = await _add_quiz(test_db, uid, nid, cid, "旧题", "旧答", is_shadow=True)

        async with test_db() as db:
            # 前提：外键真的开着 —— 否则删子行的顺序对不对都无所谓，用例就是空转
            fk_on = (await db.execute(text("PRAGMA foreign_keys"))).scalar()
            assert fk_on == 1, "测试库没开 PRAGMA foreign_keys，这条用例什么都没证明"
            for quiz_id in (old_qid, shadow_qid):
                db.add(
                    ReviewLog(
                        user_id=uid,
                        quiz_id=quiz_id,
                        card_id=cid,
                        note_id=nid,
                        user_answer="旧答",
                        is_correct=True,
                        quality=5,
                        grading_method="choice",
                        review_at=datetime.now(timezone.utc),
                    )
                )
            await db.commit()

        # ① 不抛异常（不抛 = 没有回滚）
        async with test_db() as db:
            result = await promote_shadow_quizzes(db, nid)

        assert result == {"promoted": 0, "reused": 1, "old_deleted": 0, "kept": 1, "deduped": 0}, result

        async with test_db() as db:
            quizzes = (await db.execute(select(QuizItem).where(QuizItem.note_id == nid))).scalars().all()
            logs = (await db.execute(select(ReviewLog).where(ReviewLog.note_id == nid))).scalars().all()

        # ② 影子行没了、旧题还在
        assert [q.id for q in quizzes] == [old_qid]
        # ③ 影子题那条日志被清、旧题那条保留（复习历史是**不可再生**的，不能多删）
        assert [log.quiz_id for log in logs] == [old_qid], "被吞并影子行的 ReviewLog 没清干净"

    @pytest.mark.asyncio
    async def test_cleanup_shadow_cards_clears_quiz_review_logs(self, test_db):
        """同一类缺陷的另一处：`cleanup_shadow_cards` 删影子卡名下的题，也要先删日志

        不删的后果不是"多一行日志"，而是**重跑失败后影子卡永远清不掉**
        （每次清理都整笔回滚），于是影子卡与它的题永久留在库里。
        """
        from datetime import datetime, timezone

        from app.models.knowledge_card import CardType, KnowledgeCard
        from app.services.shadow_promotion import cleanup_shadow_cards

        uid, nid, _cid = await _seed(test_db)
        shadow_cid = str(uuid.uuid4())
        async with test_db() as db:
            db.add(
                KnowledgeCard(
                    id=shadow_cid,
                    user_id=uid,
                    note_id=nid,
                    card_type=CardType.concept,
                    title="影子卡",
                    content="影子卡的内容",
                    is_shadow=True,
                )
            )
            await db.commit()

        shadow_qid = await _add_quiz(test_db, uid, nid, shadow_cid, "影子卡下的题", "答", is_shadow=True)
        async with test_db() as db:
            fk_on = (await db.execute(text("PRAGMA foreign_keys"))).scalar()
            assert fk_on == 1, "测试库没开 PRAGMA foreign_keys"
            db.add(
                ReviewLog(
                    user_id=uid,
                    quiz_id=shadow_qid,
                    card_id=shadow_cid,
                    note_id=nid,
                    user_answer="答",
                    is_correct=True,
                    quality=4,
                    grading_method="choice",
                    review_at=datetime.now(timezone.utc),
                )
            )
            await db.commit()

        async with test_db() as db:
            result = await cleanup_shadow_cards(db, nid)

        assert result["deleted"] == 1
        assert result["skipped"] == 0
        async with test_db() as db:
            quizzes = (await db.execute(select(QuizItem).where(QuizItem.id == shadow_qid))).scalars().all()
            logs = (await db.execute(select(ReviewLog).where(ReviewLog.quiz_id == shadow_qid))).scalars().all()
        assert quizzes == [], "影子卡下的题没删掉"
        assert logs == [], "影子卡下题目的 ReviewLog 没删掉（下次清理仍会撞外键）"


# ---------------------------------------------------------------------------
# 2. 失败路径：cleanup 只删影子
# ---------------------------------------------------------------------------


class TestCleanupShadowQuizzes:
    @pytest.mark.asyncio
    async def test_cleanup_deletes_only_shadow_quizzes(self, test_db):
        uid, nid, cid = await _seed(test_db)
        old_qid = await _add_quiz(test_db, uid, nid, cid, "旧题", "旧答")
        shadow_qid = await _add_quiz(test_db, uid, nid, cid, "影子题", "影子答", is_shadow=True)

        # 旧题的复习记录与状态必须活下来
        async with test_db() as db:
            from datetime import datetime, timezone

            db.add(
                ReviewLog(
                    user_id=uid,
                    quiz_id=old_qid,
                    card_id=cid,
                    note_id=nid,
                    user_answer="旧答",
                    is_correct=True,
                    quality=5,
                    grading_method="choice",
                    review_at=datetime.now(timezone.utc),
                )
            )
            db.add(
                ReviewState(
                    user_id=uid,
                    item_type=ITEM_TYPE_QUIZ,
                    item_id=old_qid,
                    interval_days=4,
                    repetition=2,
                    easiness_factor=2.6,
                    review_count=2,
                    lapses=0,
                )
            )
            await db.commit()

        async with test_db() as db:
            deleted = await cleanup_shadow_quizzes(db, nid)

        assert deleted == 1
        async with test_db() as db:
            quizzes = (await db.execute(select(QuizItem).where(QuizItem.note_id == nid))).scalars().all()
            logs = (await db.execute(select(ReviewLog).where(ReviewLog.note_id == nid))).scalars().all()
            states = (
                (await db.execute(select(ReviewState).where(ReviewState.item_type == ITEM_TYPE_QUIZ))).scalars().all()
            )
        assert [q.id for q in quizzes] == [old_qid]
        assert len(logs) == 1
        assert [s.item_id for s in states] == [old_qid]

    @pytest.mark.asyncio
    async def test_cleanup_without_shadow_is_noop(self, test_db):
        uid, nid, cid = await _seed(test_db)
        await _add_quiz(test_db, uid, nid, cid, "旧题", "旧答")

        async with test_db() as db:
            deleted = await cleanup_shadow_quizzes(db, nid)

        assert deleted == 0


# ---------------------------------------------------------------------------
# 3. 孤儿审计
# ---------------------------------------------------------------------------


class TestOrphanAudit:
    @pytest.mark.asyncio
    async def test_counts_dangling_quiz_and_card_states(self, test_db):
        uid, _nid, _cid = await _seed(test_db)
        async with test_db() as db:
            db.add(
                ReviewState(
                    user_id=uid,
                    item_type=ITEM_TYPE_QUIZ,
                    item_id=str(uuid.uuid4()),  # 指向不存在的题目
                    interval_days=1,
                    repetition=0,
                    easiness_factor=2.5,
                    review_count=0,
                    lapses=0,
                )
            )
            db.add(
                ReviewState(
                    user_id=uid,
                    item_type=ITEM_TYPE_CARD,
                    item_id=str(uuid.uuid4()),  # 指向不存在的卡片
                    interval_days=1,
                    repetition=0,
                    easiness_factor=2.5,
                    review_count=0,
                    lapses=0,
                )
            )
            await db.commit()

        async with test_db() as db:
            assert await count_orphan_quiz_states(db) == 1
            assert await count_orphan_states(db, ITEM_TYPE_QUIZ) == 1
            assert await count_orphan_states(db, ITEM_TYPE_CARD) == 1

    @pytest.mark.asyncio
    async def test_unknown_item_type_raises(self, test_db):
        """未知口径必须报错：静默回 0 会让"查错了"看起来像"没有孤儿\""""
        async with test_db() as db:
            with pytest.raises(ValueError):
                await count_orphan_states(db, "unknown_kind")


# ---------------------------------------------------------------------------
# 4. 卡片侧影子数据安全（2026-11-23 审计 D-02 / D-03 / C-05）
#
# 三条缺陷都长在"重跑失败"这条唯一兜底路径上，而且都是**数据丢失级**：
#
#   D-02  `cleanup_shadow_cards` 取"要删的题"时没有 `is_shadow` 过滤 ⇒ 影子卡
#         名下的**非影子**题连同 ReviewLog/ReviewState 被静默删除（返回 1、无异常）。
#         改前同场景会撞外键、整笔回滚（响亮失败）—— R5 把响亮换成了静默。
#   D-03  同一函数只清 `review_logs.quiz_id`、没清 `card_id` ⇒ 影子卡上有**卡级**
#         复习记录时删卡仍撞外键 ⇒ 整笔回滚 ⇒ 影子卡永久残留（它声称修好的症状）。
#   C-05  新卡被入库门拒收 ⇒ digest 进不了 `hashes_confirmed` ⇒ 转正把**同名旧卡**
#         连同题目与复习记录级联删掉，而新内容根本没入库。
#
# 每条用例的 docstring 写清"撤掉修复会红在哪"。
# ---------------------------------------------------------------------------

#: 门/规则判据用的卡（标题不是正文的子串 ⇒ 不触发 C1；正文 ≥10 字 ⇒ 过长度门）
CARD_TITLE = "直流母线电压异常判据"
OLD_CONTENT = "电压偏离额定值 ±10% 即判为异常，偏高多因充电装置整定过高。"
#: 同名但**换了正文**、且**没有出处** ⇒ 入库门必拒（C-05 的触发输入）
NEW_CONTENT = "母线电压异常的处置顺序：核对告警与实测值、切至备用充电装置。"
#: 本章原文 + 它能逐字引用的出处（C4 的比对基准）
CHAPTER_TEXT = "直流母线电压偏离额定值±10%即判为异常。处置顺序是：先核对监控告警与实测值是否一致，再切至备用充电装置。"
GOOD_SOURCE = "直流母线电压偏离额定值±10%即判为异常"


async def _add_card(
    test_db,
    uid,
    nid,
    title,
    content,
    *,
    is_shadow=False,
    created_at=None,
    parent_card_id=None,
    with_hash=True,
    chapter_title=None,
    card_category=None,
):
    """直接落一张卡（带正确指纹）—— 门/转正判据都认 `content_hash`

    `created_at` 可显式给：`cleanup_shadow_cards` 按 `(created_at, id)` 逐卡处理，
    用例要能钉住"处理顺序"，否则三张同 tick 写入的卡谁先谁后由 UUID 决定。

    `parent_card_id` / `with_hash` / `chapter_title` / `card_category` 是 P0-A / P0-B
    的用例要的（复刻真库形态）：
    - 拓展卡由 `knowledge_link_service.py:536-548` 产出，**写 `parent_card_id`、
      不写 `content_hash`、不写 `chapter_title`** ⇒ `with_hash=False`；
    - 真库 `5ea5d3dd` 的拓展卡指纹已被迁移**回填**（只读实测 2026-11-25）⇒
      两种形态（有/无指纹）都得测，`with_hash` 就是那个开关。
    """
    cid = str(uuid.uuid4())
    async with test_db() as db:
        card = KnowledgeCard(
            id=cid,
            user_id=uid,
            note_id=nid,
            card_type=CardType.concept,
            title=title,
            content=content,
            content_hash=card_content_hash(title, content) if with_hash else None,
            is_shadow=is_shadow,
            parent_card_id=parent_card_id,
            chapter_title=chapter_title,
        )
        if card_category is not None:
            card.card_category = card_category
        if created_at is not None:
            card.created_at = created_at
        db.add(card)
        await db.commit()
    return cid


async def _add_review_log(test_db, uid, nid, *, quiz_id=None, card_id=None):
    rid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            ReviewLog(
                id=rid,
                user_id=uid,
                quiz_id=quiz_id,
                card_id=card_id,
                note_id=nid,
                user_answer="答",
                is_correct=True,
                quality=4,
                grading_method="choice",
                review_at=datetime.now(timezone.utc),
            )
        )
        await db.commit()
    return rid


async def _add_review_state(test_db, uid, item_type, item_id):
    async with test_db() as db:
        db.add(
            ReviewState(
                user_id=uid,
                item_type=item_type,
                item_id=item_id,
                interval_days=3,
                repetition=1,
                easiness_factor=2.5,
                review_count=1,
                lapses=0,
            )
        )
        await db.commit()


class TestCleanupShadowCardsDataSafety:
    @pytest.mark.asyncio
    async def test_blocked_card_is_skipped_while_others_are_cleaned(self, test_db, caplog):
        """★★ B（2026-11-23）：3 张影子卡，**中间那张**挂 1 道非影子题

        ⇒ 另 2 张被清、中间那张保留、那道题与它的 `ReviewLog` / `ReviewState`
        一条不少；返回值里 `skipped == 1` 且原因可读；**没有整笔回滚**。

        三种做法的取舍（docstring 在 `shadow_promotion.cleanup_shadow_cards`）：
        为了删干净而删真题 → 数据丢失；整笔回滚（上一版）→ 一张也清不掉；
        逐张判、挡住的那张跳过 → 跳过的代价是"影子卡留着"，不是"数据丢了"。

        ## 撤掉/改坏会红在哪

        - 去掉"挡路先跳过"的判据 ⇒ 删中间那张卡撞 `quiz_items.card_id` 外键 ⇒
          `IntegrityError`（本用例不接异常，直接红）；
        - 为了"能删干净"顺手把非影子题删掉 ⇒ 下面三条"一条不少"红；
        - 跳过时提前 `return` / `raise`（整笔中断）⇒ `deleted` 停在 1（第三张没清）红；
        - 跳过时仍清它名下的子行（状态先删）⇒ `ReviewState` 缺失红。
        """
        uid, nid, _old_cid = await _seed(test_db)
        t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        c1 = await _add_card(
            test_db,
            uid,
            nid,
            "影子卡一",
            "第一张影子卡的正文内容",
            is_shadow=True,
            created_at=t0,
        )
        c2 = await _add_card(
            test_db,
            uid,
            nid,
            "影子卡二",
            "第二张影子卡的正文内容",
            is_shadow=True,
            created_at=t0.replace(second=1),
        )
        c3 = await _add_card(
            test_db,
            uid,
            nid,
            "影子卡三",
            "第三张影子卡的正文内容",
            is_shadow=True,
            created_at=t0.replace(second=2),
        )
        real_qid = await _add_quiz(test_db, uid, nid, c2, "影子卡二名下的一道真题", "答")
        log_id = await _add_review_log(test_db, uid, nid, quiz_id=real_qid, card_id=c2)
        await _add_review_state(test_db, uid, ITEM_TYPE_QUIZ, real_qid)
        await _add_review_state(test_db, uid, ITEM_TYPE_CARD, c2)

        async with test_db() as db:
            fk_on = (await db.execute(text("PRAGMA foreign_keys"))).scalar()
            assert fk_on == 1, "测试库没开 PRAGMA foreign_keys，这条用例什么都没证明"

        caplog.set_level(logging.WARNING)
        async with test_db() as db:
            result = await cleanup_shadow_cards(db, nid)  # 不抛 = 跳过而不是整笔回滚

        # ① 返回值：清 2 张、跳 1 张，且**为什么**可读
        assert result["deleted"] == 2, f"跳过之后没有继续清（deleted={result['deleted']}）"
        assert result["skipped"] == 1, result
        assert len(result["skipped_cards"]) == 1, result
        row = result["skipped_cards"][0]
        assert row["card_id"] == c2, "跳过的不是挂着真题的那张卡"
        assert row["blocking_quiz_ids"] == [real_qid], "没把挡路的题 id 记下来（运维只能猜）"
        assert "1 道非影子题" in row["reason"], f"原因不可读：{row['reason']}"
        assert "跳过" in caplog.text and c2[:8] in caplog.text, "跳过没有可读的 WARNING"

        # ② 卡的归属：c1/c3 清了，c2 还在（仍是影子）
        async with test_db() as db:
            cards = (await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars().all()
        card_ids = {c.id for c in cards}
        assert c1 not in card_ids and c3 not in card_ids, "能清的没清掉（跳过把其余卡也带坏了）"
        assert c2 in card_ids, "挡路的影子卡被删了（等于为了清残影丢了真题的锚点）"
        assert next(c for c in cards if c.id == c2).is_shadow is True, "跳过的卡不该被转正"

        # ③ 那道真题与它的复习记录/状态一条不少
        async with test_db() as db:
            quizzes = (await db.execute(select(QuizItem).where(QuizItem.id == real_qid))).scalars().all()
            logs = (await db.execute(select(ReviewLog).where(ReviewLog.id == log_id))).scalars().all()
            states = (
                (await db.execute(select(ReviewState).where(ReviewState.item_id.in_([real_qid, c2])))).scalars().all()
            )
        assert [q.id for q in quizzes] == [real_qid], "影子卡名下的**非影子**题被删了（D-02）"
        assert [log.id for log in logs] == [log_id], "真题的 ReviewLog 被删了（D-02）"
        assert [log.card_id for log in logs] == [c2], "真题复习记录的 card_id 被改了（等于动了用户数据）"
        assert {s.item_id for s in states} == {real_qid, c2}, "真题或跳过卡的 ReviewState 被删了"

    @pytest.mark.asyncio
    async def test_quiz_with_null_note_id_also_counts_as_blocking(self, test_db, caplog):
        """★ `note_id IS NULL` 的题同样算挡路（否则一张卡又挡住全部）

        为什么这条必须单独钉：`quiz_items.note_id` 可空（跨笔记引用的历史形态），
        而 SQL 的 `NULL != 'x'` 是 **NULL 而不是 TRUE**。只写
        `QuizItem.note_id != note_id` 时，这类题既不进挡路集合、也删不掉
        （删除侧要求 `note_id == note_id`）⇒ 删卡撞外键 ⇒ 整笔回滚 ⇒ 回到
        "一张卡挡住全部"。

        撤掉修复（去掉 `QuizItem.note_id.is_(None)` 这一支）会红在哪：
        `cleanup_shadow_cards` 抛 `IntegrityError`（本用例不接异常，直接红）。
        """
        uid, nid, _old_cid = await _seed(test_db)
        t0 = datetime(2026, 2, 1, tzinfo=timezone.utc)
        clean_cid = await _add_card(test_db, uid, nid, "干净的影子卡", "这张卡可以清掉", is_shadow=True, created_at=t0)
        weird_cid = await _add_card(
            test_db,
            uid,
            nid,
            "挂 NULL 笔记题的影子卡",
            "这张卡清不掉",
            is_shadow=True,
            created_at=t0.replace(second=1),
        )
        qid = str(uuid.uuid4())
        async with test_db() as db:
            db.add(
                QuizItem(
                    id=qid,
                    user_id=uid,
                    note_id=None,  # ← 关键：跨笔记历史形态
                    card_id=weird_cid,
                    question_type=QuestionType.choice,
                    difficulty=DifficultyLevel.easy,
                    question="这道题的 note_id 是 NULL",
                    answer="开启",
                    options=json.dumps(["开启", "关闭"], ensure_ascii=False),
                    is_shadow=True,
                    content_hash=quiz_content_hash("这道题的 note_id 是 NULL", "开启", QuestionType.choice),
                )
            )
            await db.commit()

        caplog.set_level(logging.WARNING)
        async with test_db() as db:
            result = await cleanup_shadow_cards(db, nid)  # 不抛 = NULL 那一支判对了

        assert result["deleted"] == 1, result
        assert result["skipped"] == 1, result
        skipped = result["skipped_cards"][0]
        assert skipped["card_id"] == weird_cid
        assert skipped["blocking_quiz_ids"] == [qid]
        async with test_db() as db:
            cards = (await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars().all()
            quiz = (await db.execute(select(QuizItem).where(QuizItem.id == qid))).scalars().first()
        assert clean_cid not in [c.id for c in cards], "能清的那张没清（NULL 一支把整笔带坏了）"
        assert weird_cid in [c.id for c in cards], "清不掉的卡被删了"
        assert quiz is not None, "note_id 为 NULL 的题被删了（删除侧本该按 note_id 限定）"

    @pytest.mark.asyncio
    async def test_card_level_review_log_does_not_block_cleanup(self, test_db):
        """★ D-03 直接回归：影子卡有**卡级** ReviewLog ⇒ 清理不撞外键、卡真的被删

        撤掉修复（不删/不置空 `review_logs.card_id`）会红在哪：
        `sqlite3.IntegrityError: FOREIGN KEY constraint failed`，影子卡与它的卡级
        记录永久留在库里 —— 正是这个函数声称要修好的"影子卡永久残留"。

        同时钉住三段判据（docstring 里的表）互不重叠、不误删：
        ① 纯卡级记录（`quiz_id IS NULL`）随卡删；
        ② 挂在**活题**上、但 `card_id` 指向影子卡的记录 ⇒ 只置空 `card_id`，行不许删；
        ③ 别的卡的卡级记录 ⇒ 一个字都不许动。
        """
        uid, nid, old_cid = await _seed(test_db)
        shadow_cid = await _add_card(test_db, uid, nid, "影子卡", "影子卡的内容在这里", is_shadow=True)
        live_qid = await _add_quiz(test_db, uid, nid, old_cid, "旧卡下的旧题", "旧答")

        shadow_level_log = await _add_review_log(test_db, uid, nid, quiz_id=None, card_id=shadow_cid)
        live_quiz_log = await _add_review_log(test_db, uid, nid, quiz_id=live_qid, card_id=shadow_cid)
        other_card_log = await _add_review_log(test_db, uid, nid, quiz_id=None, card_id=old_cid)
        await _add_review_state(test_db, uid, ITEM_TYPE_CARD, shadow_cid)
        await _add_review_state(test_db, uid, ITEM_TYPE_CARD, old_cid)

        async with test_db() as db:
            result = await cleanup_shadow_cards(db, nid)  # 不抛 = 外键干净了

        assert result["deleted"] == 1
        assert result["skipped"] == 0
        async with test_db() as db:
            cards = (await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars().all()
            logs = {
                log.id: log
                for log in (await db.execute(select(ReviewLog).where(ReviewLog.note_id == nid))).scalars().all()
            }
            card_states = [
                s.item_id
                for s in (await db.execute(select(ReviewState).where(ReviewState.item_type == ITEM_TYPE_CARD)))
                .scalars()
                .all()
            ]

        card_ids = [c.id for c in cards]
        assert shadow_cid not in card_ids, "影子卡没被删掉（清理没收敛）"
        assert old_cid in card_ids, "非影子卡被误删"
        assert shadow_level_log not in logs, "影子卡的卡级复习记录没随卡删掉"
        assert live_quiz_log in logs, "活题上的复习记录被删了（复习历史不可再生）"
        assert logs[live_quiz_log].card_id is None, "活题复习记录的 card_id 没置空 ⇒ 下次清理还会撞外键"
        assert logs[live_quiz_log].quiz_id == live_qid, "活题复习记录的 quiz_id 被改了"
        assert logs[other_card_log].card_id == old_cid, "误删/误改了**别的卡**的记录"
        assert shadow_cid not in card_states, "影子卡的 ReviewState(card) 没删（永久孤儿，会计入 due）"
        assert old_cid in card_states, "旧卡的 ReviewState(card) 被误删"


# --- C-05：门拒 ⇒ 同名旧卡不许被删 ------------------------------------------------


class _FakeUnderstandingSession:
    """替身理解会话：按次序返回预设响应，并记录每次追问的文本"""

    def __init__(self, responses):
        self._responses = list(responses)
        self.turn_count = 0
        self.asked = []

    async def ask(self, text, **_kwargs):
        self.asked.append(text)
        index = self.turn_count
        self.turn_count += 1
        if index >= len(self._responses):
            raise RuntimeError(f"替身会话没有第 {index + 1} 个响应")
        return self._responses[index]


def _chapters_payload(points):
    return json.dumps(
        {"chapters": [{"chapter_title": "8 故障及事故处理", "summary": "摘要", "points": points}]},
        ensure_ascii=False,
    )


class TestC05RootCause:
    @pytest.mark.asyncio
    async def test_first_round_missing_source_text_triggers_repair(self, test_db, monkeypatch):
        """★ C-05 根因面：第一轮就漏 `source_text` ⇒ C4 **flag** 它 ⇒ 触发定向重问

        撤掉修复（`card_rule_issues` 里恢复成 `if source and chapter and ...`）会红在哪：
        违规数 = 0 ⇒ **不重问**（`turn_count` 停在 1）⇒ 这张残卡被入库门拒收 ⇒
        真库实测那条链（门拒 → 指纹未确认 → 转正级联删同名旧卡）原样可复现。
        """
        from app.services.llm_service import LLMService
        from app.services.understanding_service import process_note_understanding

        uid, nid, _cid = await _seed(test_db)
        missing = {"title": CARD_TITLE, "content": OLD_CONTENT, "card_type": "concept", "source_text": ""}
        fixed = {**missing, "source_text": GOOD_SOURCE}

        session = _FakeUnderstandingSession([_chapters_payload([missing]), _chapters_payload([fixed])])
        monkeypatch.setattr(LLMService, "create_understanding_session", lambda _self: session)

        async with test_db() as db:
            await process_note_understanding(
                db,
                note_id=nid,
                user_id=uid,
                markdown_content=f"## 8 故障及事故处理\n\n{CHAPTER_TEXT}\n",
            )

        assert session.turn_count == 2, f"第一轮漏 source_text 没触发重问（轮次={session.turn_count}）"
        request = session.asked[1]
        assert "C4" in request and "缺失" in request, f"重问没点名'C4 缺失'：{request[:300]}"

        async with test_db() as db:
            cards = (await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars().all()
        saved = [c for c in cards if c.title == CARD_TITLE]
        assert len(saved) == 1, "重问修好的卡没有入库（门仍按'缺少出处'拒收它）"
        assert saved[0].source_text == GOOD_SOURCE, "重问给出的出处没有合并进去"


class TestC05GateRejectedKeepsOldCard:
    @pytest.mark.asyncio
    async def test_gate_rejected_replacement_keeps_old_card_and_history(self, test_db, caplog):
        """★ C-05 兜底面：新卡过不了门 + 同名旧卡有复习记录 ⇒ 旧卡与它的历史全在

        撤掉修复（`_keep_old_cards_for_gate_rejected` 不去保住旧卡指纹）会红在哪：
        `promote_shadow_cards` 把旧卡判 stale ⇒ 旧卡、它的题、ReviewLog、ReviewState
        全部消失 —— 而新内容根本没入库，等于一次重跑丢了这张卡和它的复习历史。
        """
        uid, nid, _cid = await _seed(test_db)
        old_cid = await _add_card(test_db, uid, nid, CARD_TITLE, OLD_CONTENT)
        old_hash = card_content_hash(CARD_TITLE, OLD_CONTENT)
        old_qid = await _add_quiz(test_db, uid, nid, old_cid, "旧卡下的旧题", "旧答")
        log_id = await _add_review_log(test_db, uid, nid, quiz_id=old_qid, card_id=old_cid)
        await _add_review_state(test_db, uid, ITEM_TYPE_QUIZ, old_qid)
        await _add_review_state(test_db, uid, ITEM_TYPE_CARD, old_cid)

        bad = {"title": CARD_TITLE, "content": NEW_CONTENT, "card_type": "concept", "source_text": ""}
        caplog.set_level(logging.WARNING)
        async with test_db() as db:
            outcome = await save_cards_idempotent(
                db,
                uid,
                nid,
                {"chapter_title": "8 故障及事故处理", "content": CHAPTER_TEXT},
                "摘要",
                [bad],
                config=GateConfig(),
                shadow=True,
            )

        assert outcome.created == [], "门没拒收这张卡（用例前提不成立）"
        assert len(outcome.rejected) == 1, outcome.rejected
        assert old_hash in outcome.hashes_confirmed, "同名旧卡的指纹没被保住 ⇒ 转正会判它 stale"
        assert outcome.gate_kept, "没有账本条目（`SaveOutcome.gate_kept` 为空）"
        assert "同名旧卡" in caplog.text, "没有可读的 warning"

        async with test_db() as db:
            promo = await promote_shadow_cards(db, nid, outcome.hashes_confirmed)

        assert promo["old_deleted"] == 0, "旧卡被判 stale 删掉了"
        async with test_db() as db:
            cards = (await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars().all()
            quizzes = (await db.execute(select(QuizItem).where(QuizItem.note_id == nid))).scalars().all()
            logs = (await db.execute(select(ReviewLog).where(ReviewLog.note_id == nid))).scalars().all()
            states = (
                (await db.execute(select(ReviewState).where(ReviewState.item_id.in_([old_qid, old_cid]))))
                .scalars()
                .all()
            )

        assert old_cid in [c.id for c in cards], "★ 旧卡没了（数据丢失）"
        assert [q.id for q in quizzes] == [old_qid], "★ 旧卡下的题没了"
        assert [log.id for log in logs] == [log_id], "★ 复习记录没了"
        assert {s.item_id for s in states} == {old_qid, old_cid}, "★ 复习状态没了"

    @pytest.mark.asyncio
    async def test_gate_passed_replacement_still_deletes_old_card(self, test_db):
        """反向：新卡过得了门 ⇒ 旧卡照旧被删（防"兜底"把 stale 清理废掉）

        内容真的变了、且新内容**已经入库** ⇒ 删旧卡是内容寻址的设计，
        兜底不许在这条路径上生效（否则同一张卡会永远留两份）。
        """
        uid, nid, _cid = await _seed(test_db)
        old_cid = await _add_card(test_db, uid, nid, CARD_TITLE, OLD_CONTENT)
        old_qid = await _add_quiz(test_db, uid, nid, old_cid, "旧卡下的旧题", "旧答")
        log_id = await _add_review_log(test_db, uid, nid, quiz_id=old_qid, card_id=old_cid)
        await _add_review_state(test_db, uid, ITEM_TYPE_QUIZ, old_qid)
        await _add_review_state(test_db, uid, ITEM_TYPE_CARD, old_cid)

        good = {"title": CARD_TITLE, "content": NEW_CONTENT, "card_type": "concept", "source_text": GOOD_SOURCE}
        async with test_db() as db:
            outcome = await save_cards_idempotent(
                db,
                uid,
                nid,
                {"chapter_title": "8 故障及事故处理", "content": CHAPTER_TEXT},
                "摘要",
                [good],
                config=GateConfig(),
                shadow=True,
            )

        new_hash = card_content_hash(CARD_TITLE, NEW_CONTENT)
        assert len(outcome.created) == 1, outcome.rejected
        assert outcome.gate_kept == [], "过得了门的卡不该触发兜底"
        assert outcome.hashes_confirmed == {new_hash}, "兜底把旧卡也算成 confirmed 了（过度保守）"

        async with test_db() as db:
            promo = await promote_shadow_cards(db, nid, outcome.hashes_confirmed)

        assert promo["old_deleted"] == 1, "内容真的变了、新卡也入库了 ⇒ 旧卡该删"
        assert promo["promoted"] == 1
        async with test_db() as db:
            cards = (await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars().all()
            quizzes = (await db.execute(select(QuizItem).where(QuizItem.id == old_qid))).scalars().all()
            logs = (await db.execute(select(ReviewLog).where(ReviewLog.id == log_id))).scalars().all()

        assert old_cid not in [c.id for c in cards], "旧卡没删掉（stale 清理失效了）"
        assert any(c.title == CARD_TITLE and c.is_shadow is False for c in cards), "新卡没转正"
        assert quizzes == [], "旧卡的题没跟着删"
        assert logs == [], "旧题的复习记录没跟着删"


# --- 截断：新卡没落库 ⇒ 同名旧卡不许被删（C-repair-logic §3-7，2026-11-23） --------
#
# 与 C-05 是**同一个洞的第二个入口**：`promote_shadow_cards` 删旧卡的判据只有
# "旧卡指纹不在 `confirmed_hashes` 里"，它分不清"模型没产出"与"产出了但没入库"。
# 门拒是后者的一种（C-05），超过单次新建上限被截断是另一种（本节）。
#
# 本节钉三件事：
#   ① 被截断的卡**不进** `hashes_confirmed`（那个集合是删除判据，不许对着库里
#      不存在的行说"这个内容还在"）；
#   ② 但**同名旧卡**必须被保住（否则"改了内容 + 被截断" = 双重损失）；
#   ③ 反向：没被截断的卡照旧确认、旧卡照旧按内容寻址删（兜底不许把 stale 清理废掉）。


def _card_point(title, content):
    """过得了门的条目（正文 ≥10 字、标题 ≥2 字、出处是本段原文的子串）"""
    return {"title": title, "content": content, "card_type": "concept", "source_text": GOOD_SOURCE}


class TestC06TruncatedKeepsOldCard:
    @pytest.mark.asyncio
    async def test_truncated_replacement_keeps_old_card_and_history(self, test_db, caplog):
        """★ 上限 2、一批 3 条：第 3 条被截断，而它是同名旧卡的新版本 ⇒ 旧卡与历史全在

        撤掉修复会红在哪：
        - 把 `hashes_confirmed.add(digest)` 挪回截断判定**之前** ⇒
          `new_hash not in outcome.hashes_confirmed` 红（账本说"库里有一张并不存在的卡"）；
        - 只挪 `add`、不加同名旧卡兜底（`_keep_old_cards_for_truncated`）⇒
          `old_hash in outcome.hashes_confirmed` 与 `promo["old_deleted"] == 0` 红，
          下面四条"一条不少"跟着红 —— 这正是**双重损失**：新卡没落库、旧卡被删。
        """
        uid, nid, _cid = await _seed(test_db)
        old_cid = await _add_card(test_db, uid, nid, CARD_TITLE, OLD_CONTENT)
        old_hash = card_content_hash(CARD_TITLE, OLD_CONTENT)
        old_qid = await _add_quiz(test_db, uid, nid, old_cid, "旧卡下的旧题", "旧答")
        log_id = await _add_review_log(test_db, uid, nid, quiz_id=old_qid, card_id=old_cid)
        await _add_review_state(test_db, uid, ITEM_TYPE_QUIZ, old_qid)
        await _add_review_state(test_db, uid, ITEM_TYPE_CARD, old_cid)

        filler = _card_point("占掉名额的另一张卡", "另一张卡的正文内容，占掉唯一的名额。")
        changed = _card_point(CARD_TITLE, NEW_CONTENT)  # 与旧卡同名、正文换了 ⇒ 新指纹
        caplog.set_level(logging.WARNING)
        async with test_db() as db:
            outcome = await save_cards_idempotent(
                db,
                uid,
                nid,
                {"chapter_title": "8 故障及事故处理", "content": CHAPTER_TEXT},
                "摘要",
                [filler, changed],
                config=GateConfig(max_new_cards_per_run=1),
                shadow=True,
            )

        # ① 前提：新版本真的被截断了（没落库）
        assert len(outcome.created) == 1, [c.title for c in outcome.created]
        assert outcome.truncated == 1, outcome.truncated
        new_hash = card_content_hash(CARD_TITLE, NEW_CONTENT)
        assert new_hash not in outcome.hashes_confirmed, "被截断的卡仍被算作'已确认'（§3-7 的原形态）"
        # ② 兜底：同名旧卡的指纹被保住，且有账本条目 + 可读日志
        assert old_hash in outcome.hashes_confirmed, "同名旧卡的指纹没被保住 ⇒ 转正会判它 stale"
        assert outcome.truncated_kept, "没有账本条目（`SaveOutcome.truncated_kept` 为空）"
        assert "同名旧卡" in caplog.text, "没有可读的 warning"

        async with test_db() as db:
            promo = await promote_shadow_cards(db, nid, outcome.hashes_confirmed)

        assert promo["old_deleted"] == 0, "旧卡被判 stale 删掉了"
        async with test_db() as db:
            cards = (await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars().all()
            quizzes = (await db.execute(select(QuizItem).where(QuizItem.note_id == nid))).scalars().all()
            logs = (await db.execute(select(ReviewLog).where(ReviewLog.note_id == nid))).scalars().all()
            states = (
                (await db.execute(select(ReviewState).where(ReviewState.item_id.in_([old_qid, old_cid]))))
                .scalars()
                .all()
            )
        assert old_cid in [c.id for c in cards], "★ 旧卡没了（数据丢失）"
        assert [q.id for q in quizzes] == [old_qid], "★ 旧卡下的题没了"
        assert [log.id for log in logs] == [log_id], "★ 复习记录没了"
        assert {s.item_id for s in states} == {old_qid, old_cid}, "★ 复习状态没了"

    @pytest.mark.asyncio
    async def test_truncated_card_without_same_title_old_card_confirms_nothing(self, test_db):
        """★ 没有同名旧卡时，被截断的卡**什么都不确认**（账本口径的最小形态）

        撤掉修复（`add` 回到截断判定之前）会红在 `truncated_hash not in ...`：
        那个集合是 `promote_shadow_cards` 的删除判据，"集合里有库里没有的内容"
        等于让判据对着空气说"这个内容还在"。
        """
        uid, nid, _cid = await _seed(test_db)
        first = _card_point("第一张新卡", "第一张新卡的正文内容，够长了。")
        second = _card_point("第二张新卡", "第二张新卡的正文内容，也够长。")
        async with test_db() as db:
            outcome = await save_cards_idempotent(
                db,
                uid,
                nid,
                {"chapter_title": "8 故障及事故处理", "content": CHAPTER_TEXT},
                "摘要",
                [first, second],
                config=GateConfig(max_new_cards_per_run=1),
                shadow=True,
            )

        first_hash = card_content_hash(first["title"], first["content"])
        truncated_hash = card_content_hash(second["title"], second["content"])
        assert len(outcome.created) == 1
        assert outcome.truncated == 1
        assert outcome.hashes_confirmed == {first_hash}, outcome.hashes_confirmed
        assert truncated_hash not in outcome.hashes_confirmed, "被截断的卡被算成了'已确认'"
        assert outcome.truncated_kept == [], "没有同名旧卡时不该有兜底条目"

    @pytest.mark.asyncio
    async def test_non_truncated_replacement_still_deletes_old_card(self, test_db):
        """反向护栏：没被截断 ⇒ 新卡真的落库 ⇒ 旧卡照旧按指纹删掉

        防"兜底"把 stale 清理整条废掉（那会让同一张卡永远留两份、指纹比对失效）。
        改坏法：把 `_keep_old_cards_for_truncated` 无条件调用（不看截断分支）⇒
        `outcome.hashes_confirmed == {new_hash}` 与 `promo["old_deleted"] == 1` 红。
        """
        uid, nid, _cid = await _seed(test_db)
        old_cid = await _add_card(test_db, uid, nid, CARD_TITLE, OLD_CONTENT)
        old_qid = await _add_quiz(test_db, uid, nid, old_cid, "旧卡下的旧题", "旧答")
        log_id = await _add_review_log(test_db, uid, nid, quiz_id=old_qid, card_id=old_cid)

        changed = _card_point(CARD_TITLE, NEW_CONTENT)
        async with test_db() as db:
            outcome = await save_cards_idempotent(
                db,
                uid,
                nid,
                {"chapter_title": "8 故障及事故处理", "content": CHAPTER_TEXT},
                "摘要",
                [changed],
                config=GateConfig(max_new_cards_per_run=5),
                shadow=True,
            )

        new_hash = card_content_hash(CARD_TITLE, NEW_CONTENT)
        assert outcome.truncated == 0
        assert outcome.truncated_kept == [], "没被截断的卡不该触发兜底"
        assert outcome.hashes_confirmed == {new_hash}, "兜底把旧卡也算成 confirmed 了（过度保守）"

        async with test_db() as db:
            promo = await promote_shadow_cards(db, nid, outcome.hashes_confirmed)

        assert promo["old_deleted"] == 1, "内容真的变了、新卡也入库了 ⇒ 旧卡该删"
        assert promo["promoted"] == 1
        async with test_db() as db:
            cards = (await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars().all()
            logs = (await db.execute(select(ReviewLog).where(ReviewLog.id == log_id))).scalars().all()
        assert old_cid not in [c.id for c in cards], "旧卡没删掉（stale 清理失效了）"
        assert any(c.title == CARD_TITLE and c.is_shadow is False for c in cards), "新卡没转正"
        assert logs == [], "旧题的复习记录没跟着删"


# ---------------------------------------------------------------------------
# 5. 提交路径：影子题不许被作答（2026-11-23，A-06 遗留的第二条写路径）
# ---------------------------------------------------------------------------
# 上一轮只堵了**快速复习**那条（`api/quick_review.py` 的 409）。普通复习
# `POST /api/review/submit` 仍可"知道 id 就作答"：影子题的 `next_review_at IS NULL`
# 会让到期校验走"立即可复习"那一支直接通过，于是写出 `ReviewLog` —— 而
# `review_logs.quiz_id` 是 NO ACTION 外键，转正删影子行时整笔回滚（A-06）。
#
# 这里守两条：
#   ① 拒绝**发生在任何写之前**（没有 ReviewLog，`review_count` / `next_review_at`
#      一个都不许动）—— 只断状态码的用例抓不到"先写库再抛错"；
#   ② 错误码 / 文案 / 状态码与快速复习那条**逐字一致**（改一侧就红）。


class TestSubmitAnswerRejectsShadowQuiz:
    @pytest.mark.asyncio
    async def test_shadow_quiz_submit_is_rejected_before_any_write(self, test_db):
        """★ 对影子题提交 ⇒ 409 `REVIEW_QUIZ_NOT_READY`，且**一行都没写**

        撤掉修复（把 `submit_answer` 里的 `if quiz.is_shadow:` 删掉）会红在哪：
        提交"成功"返回判分结果、写出 1 条 `ReviewLog`、`next_review_at` 被推到未来
        —— 也就是 A-06 的 FK 风险从"能写"变成"已经写了"（转正时整笔回滚）。
        """
        from app.core.app_error import REVIEW_QUIZ_NOT_READY, AppError
        from app.services import review_service

        uid, nid, cid = await _seed(test_db)
        shadow_qid = await _add_quiz(test_db, uid, nid, cid, "影子题：阀位怎么看？", "开启", is_shadow=True)

        async with test_db() as db:
            with pytest.raises(AppError) as excinfo:
                await review_service.submit_answer(shadow_qid, uid, "开启", 1200, db)

        assert excinfo.value.code == REVIEW_QUIZ_NOT_READY, excinfo.value.code
        assert excinfo.value.http_status == 409, excinfo.value.http_status
        assert excinfo.value.message == review_service.SHADOW_QUIZ_NOT_READY_MESSAGE

        # 没有 ReviewLog；调度字段一个都没动（影子题的 next_review_at 本来就为 NULL，
        # 所以"没推进"必须同时断 review_count / interval / repetition）
        async with test_db() as db:
            logs = (await db.execute(select(ReviewLog).where(ReviewLog.quiz_id == shadow_qid))).scalars().all()
            quiz = (await db.execute(select(QuizItem).where(QuizItem.id == shadow_qid))).scalars().first()
        assert logs == [], "被拒的提交写了 ReviewLog（A-06 的 FK 风险变成既成事实）"
        assert quiz.review_count == 0, "review_count 被推进了"
        assert quiz.next_review_at is None, "next_review_at 被推进了"
        assert (quiz.interval, quiz.repetition) == (1, 0), "SM-2 参数被改了"

    def test_rejection_text_matches_quick_review_path(self):
        """★ 错误码 / 文案 / 状态码必须与**快速复习**那一处逐字一致

        同一个处境给用户两句话，前端就分流不稳、翻译表也会长出两份近似文案。
        这条是机械对照（改任一侧都会红），不是对实现细节的断言：
        它比的是"两条拒绝路径对同一件事的说法"。
        """
        import inspect

        from app.api import quick_review
        from app.core.app_error import REVIEW_QUIZ_NOT_READY
        from app.services import review_service

        quick_src = inspect.getsource(quick_review.submit_quick_review_answer)
        service_src = inspect.getsource(review_service.submit_answer)

        assert review_service.SHADOW_QUIZ_NOT_READY_MESSAGE in quick_src, (
            "快速复习那条的文案与 review_service.SHADOW_QUIZ_NOT_READY_MESSAGE 不一致"
        )
        # 服务层必须**引用常量**而不是再写一遍字面量（写两遍就会各自漂）
        assert "SHADOW_QUIZ_NOT_READY_MESSAGE" in service_src, "服务层没用自己的常量（文案会漂）"
        assert "SHADOW_QUIZ_NOT_READY_STATUS" in service_src, "服务层没用自己的状态码常量"
        assert "REVIEW_QUIZ_NOT_READY" in quick_src, "快速复习那条没用自己的错误码常量"
        assert quick_src.count("409") >= 1, "快速复习那条的状态码变了"
        # 常量本身与错误码表里的 zh-CN 文案同源（翻译表不会出现第二个版本）
        from app.core.error_messages import ERROR_MESSAGES

        assert review_service.SHADOW_QUIZ_NOT_READY_MESSAGE == ERROR_MESSAGES[REVIEW_QUIZ_NOT_READY]["zh-CN"]
        assert review_service.SHADOW_QUIZ_NOT_READY_STATUS == 409

    @pytest.mark.asyncio
    async def test_non_shadow_quiz_still_submits_and_advances(self, test_db):
        """反向护栏：**非影子题**照常能提交并推进调度

        防"顺手把所有提交都拒了"这种过度收紧：拒绝的判据必须是 `is_shadow`，
        不是"这道题有 content_hash / 有 next_review_at / 属于某篇笔记"。
        """
        from app.services import review_service

        uid, nid, cid = await _seed(test_db)
        real_qid = await _add_quiz(test_db, uid, nid, cid, "真题：阀位怎么看？", "开启")

        async with test_db() as db:
            result = await review_service.submit_answer(real_qid, uid, "开启", 1200, db)

        assert "error" not in result, result
        assert result["is_correct"] is True
        async with test_db() as db:
            logs = (await db.execute(select(ReviewLog).where(ReviewLog.quiz_id == real_qid))).scalars().all()
            quiz = (await db.execute(select(QuizItem).where(QuizItem.id == real_qid))).scalars().first()
        assert len(logs) == 1, "真题的 ReviewLog 没写（过度收紧）"
        assert quiz.review_count == 1, "真题的 review_count 没推进"
        assert quiz.next_review_at is not None, "真题的 next_review_at 没推进"


class TestSubmitAnswerHttpContract:
    """端点级：服务层抛的 `AppError` 必须变成 **409 + REVIEW_QUIZ_NOT_READY**

    为什么服务层用例不够：`api/review.py` 里有一段 `if "error" in result:` 分流
    （限额 429 / 其余 404）。今天影子题是**抛异常**绕过它，但将来任何一次改动
    （例如把 raise 改回 `return {"error": ...}`）都会让用户看到 404「题目不存在」，
    而题其实是存在的。端点级用例钉住的是**用户看到的那个响应**。
    """

    def test_http_submit_rejects_shadow_quiz_with_409(self, test_db):
        """★ `POST /api/review/submit` 对影子题 ⇒ 409，且库里一行都没写

        撤掉修复 / 把 raise 改成 `return {"error": ...}` 会红在哪：
        状态码变 404 且 `error_code == REVIEW_QUIZ_NOT_FOUND`（用户被告知题不存在）。
        """
        import asyncio

        from fastapi.testclient import TestClient

        from app.core.app_error import REVIEW_QUIZ_NOT_READY
        from app.main import app
        from app.services.auth_service import create_access_token

        # ⚠️ 顺序有意义：TestClient 构造时跑 lifespan，`test_db` 已经把引擎指向临时库
        client = TestClient(app, client=("198.51.100.44", 9445))
        uid, nid, cid = asyncio.run(_seed(test_db))
        shadow_qid = asyncio.run(_add_quiz(test_db, uid, nid, cid, "影子题：阀位怎么看？", "开启", is_shadow=True))

        resp = client.post(
            "/api/review/submit",
            headers={"Authorization": f"Bearer {create_access_token(uid)}"},
            json={"quiz_id": shadow_qid, "user_answer": "开启", "time_spent_ms": 1000},
        )

        assert resp.status_code == 409, resp.text
        body = resp.json()
        assert body["error_code"] == REVIEW_QUIZ_NOT_READY, body
        assert "生成中" in body["detail"], body

        async def _check():
            async with test_db() as db:
                logs = (await db.execute(select(ReviewLog).where(ReviewLog.quiz_id == shadow_qid))).scalars().all()
                quiz = (await db.execute(select(QuizItem).where(QuizItem.id == shadow_qid))).scalars().first()
            return len(logs), quiz

        n_logs, quiz = asyncio.run(_check())
        assert n_logs == 0, "被拒的 HTTP 提交写了 ReviewLog"
        assert quiz.review_count == 0 and quiz.next_review_at is None, "被拒的 HTTP 提交推进了调度"


# ---------------------------------------------------------------------------
# §6（2026-11-23，任务 B）：影子孤儿的**可见化 + 清理**
#
# 病根：`note_id IS NULL` 的影子题既不在任何按 note_id 的删除集合里，又被
# `cleanup_shadow_cards` 算作"挡路" ⇒ 那张影子卡每轮都进 `skipped_cards`、
# 永久留着；而这条状态**没有任何可见面**（`/ready` 不数它，审计脚本只数
# `ReviewState` 孤儿）。
#
# 本节的判据分三层：
#   1. 审计脚本：三桶单独报，且**不并入** B1 的孤儿门槛（口径不能变）；
#   2. 清理脚本：默认 dry-run；真删时先删子行（外键顺序）；对照组一条不少；
#   3. 闸门：真库默认路径的 `--apply` 被硬挡（真库执行由 lead 决定）。
# ---------------------------------------------------------------------------


def _test_db_path() -> str:
    """临时库的文件路径（`test_db` fixture 通过 DATABASE_URL 指过来）"""
    return os.environ["DATABASE_URL"].split("sqlite+aiosqlite:///")[-1]


async def _add_shadow_quiz_without_note(test_db, uid, card_id, question="无归属的影子题"):
    """直接落一道 `is_shadow=1 AND note_id IS NULL` 的题（按 note_id 的路径永远删不到它）"""
    qid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            QuizItem(
                id=qid,
                user_id=uid,
                card_id=card_id,
                note_id=None,
                question_type=QuestionType.choice,
                difficulty=DifficultyLevel.medium,
                question=question,
                answer="答",
                is_shadow=True,
            )
        )
        await db.commit()
    return qid


class TestShadowOrphanVisibility:
    """§6.1 审计脚本：影子孤儿单独一行、单独口径、单独退出码"""

    @pytest.mark.asyncio
    async def test_audit_reports_shadow_buckets_separately(self, test_db):
        """★★ 三桶各自可数，且**不**污染 B1 的孤儿计数

        撤掉修复（把影子孤儿并进 `orphan_quiz_states`）会红在哪：本用例末尾那条
        `orphan_quiz_states` 断言会变成 4 而不是它原本的值 —— 那正是"门禁口径被
        悄悄改了"的形态，而改口径比改代码难查得多。
        """
        from scripts import audit_quiz_orphans as audit

        uid, nid, cid = await _seed(test_db)
        card_null = await _add_card(test_db, uid, None, "无归属影子卡", "这张卡没有 note_id", is_shadow=True)
        card_blocked = await _add_card(test_db, uid, nid, "被挡住的影子卡", "这张卡有 note_id", is_shadow=True)
        card_flying = await _add_card(test_db, uid, nid, "在飞影子卡", "这张卡的在飞题有 note_id", is_shadow=True)
        await _add_shadow_quiz_without_note(test_db, uid, card_null)
        await _add_shadow_quiz_without_note(test_db, uid, card_blocked)
        await _add_quiz(test_db, uid, nid, card_flying, "在飞影子题", "答", is_shadow=True)

        stats = audit.collect(_test_db_path())

        assert stats["shadow_columns_present"] is True, stats
        assert stats["shadow_quiz_without_note"] == 2, stats
        assert stats["shadow_card_without_note"] == 1, stats
        assert stats["shadow_card_blocked"] == 1, stats
        assert stats["shadow_orphan_total"] == 3, "影子孤儿合计必须是 题+卡（被挡住的卡单独一列）"
        # ⚠️ B1 的口径：这四条影子行都不是"状态指向已删题目"
        assert stats["orphan_quiz_states"] == 0, f"影子孤儿被算进了 B1 的孤儿数：{stats}"

    @pytest.mark.asyncio
    async def test_shadow_gate_is_opt_in_with_its_own_exit_code(self, test_db):
        """★ 默认只报不判；显式 `--max-shadow-orphans` 才入门禁，且用**退出码 4**

        为什么必须与 B1 的 1 分开：两种失败的含义完全不同（"有删除路径漏了清状态"
        vs "影子行没有归属"），混成一个码，CI 报红时没人知道该看哪里。
        """
        from scripts import audit_quiz_orphans as audit

        uid, nid, _cid = await _seed(test_db)
        card_blocked = await _add_card(test_db, uid, nid, "被挡住的影子卡", "这张卡有 note_id", is_shadow=True)
        await _add_shadow_quiz_without_note(test_db, uid, card_blocked)

        path = _test_db_path()
        assert audit.main(["--db", path]) == 0, "默认不该因为影子孤儿而红"
        assert audit.main(["--db", path, "--max-shadow-orphans", "0"]) == 4, "显式门槛应当用独立退出码 4"
        # B1 的退出码语义没被顺手改掉
        assert audit.main(["--db", path, "--max-orphans", "0"]) == 0, "B1 基线 0 时不该红"

    @pytest.mark.asyncio
    async def test_json_payload_carries_shadow_fields(self, test_db, capsys):
        """`--json` 也要带影子字段（CI/看板消费的是它，不是文本）"""
        import json as _json

        from scripts import audit_quiz_orphans as audit

        await _seed(test_db)
        audit.main(["--db", _test_db_path(), "--json"])
        payload = _json.loads(capsys.readouterr().out)
        for key in (
            "shadow_quiz_without_note",
            "shadow_card_without_note",
            "shadow_card_blocked",
            "shadow_orphan_total",
            "max_shadow_orphans",
            "shadow_ok",
        ):
            assert key in payload, key
        assert payload["max_shadow_orphans"] is None and payload["shadow_ok"] is None, "默认必须是'只报不判'"


class TestShadowOrphanCleanup:
    """§6.2 清理脚本：默认 dry-run、子行先删、对照组一条不少"""

    @pytest.mark.asyncio
    async def test_dry_run_changes_nothing(self, test_db):
        """★ 默认 dry-run：一行都不改（这是"默认安全"的判据本身）"""
        from scripts import cleanup_shadow_orphans as cleanup

        uid, nid, _cid = await _seed(test_db)
        card_null = await _add_card(test_db, uid, None, "无归属影子卡", "没有 note_id 的卡", is_shadow=True)
        await _add_shadow_quiz_without_note(test_db, uid, card_null)

        before = await _row_counts(test_db)
        assert cleanup.main(["--db", _test_db_path()]) == 0
        assert await _row_counts(test_db) == before, "dry-run 改了库"

    @pytest.mark.asyncio
    async def test_apply_removes_orphans_and_their_child_rows_only(self, test_db):
        """★★ `--apply`：孤儿题/卡与其子行被清，对照组一条不少

        撤掉"先删子行"的顺序会红在哪：`review_logs.quiz_id` / `review_states.item_id`
        指向已删题目 ⇒ 要么撞外键（整笔回滚，删不掉），要么留下一批**永久孤儿**状态
        （`TestOrphanAudit` 数的就是那种行）。
        """
        from scripts import cleanup_shadow_orphans as cleanup

        uid, nid, _cid = await _seed(test_db)
        card_null = await _add_card(test_db, uid, None, "无归属影子卡", "没有 note_id 的卡", is_shadow=True)
        orphan_quiz = await _add_shadow_quiz_without_note(test_db, uid, card_null)
        quiz_log = await _add_review_log(test_db, uid, nid, quiz_id=orphan_quiz, card_id=card_null)
        await _add_review_state(test_db, uid, ITEM_TYPE_QUIZ, orphan_quiz)
        card_log = await _add_review_log(test_db, uid, nid, card_id=card_null)
        await _add_review_state(test_db, uid, ITEM_TYPE_CARD, card_null)
        # 对照组：用户的真题 + 它在飞的影子 + 复习记录
        real_qid = await _add_quiz(test_db, uid, nid, _cid, "用户真题", "答")
        real_log = await _add_review_log(test_db, uid, nid, quiz_id=real_qid, card_id=_cid)
        await _add_review_state(test_db, uid, ITEM_TYPE_QUIZ, real_qid)

        assert cleanup.main(["--db", _test_db_path(), "--apply"]) == 0

        async with test_db() as db:
            cards = (await db.execute(select(KnowledgeCard.id))).scalars().all()
            quizzes = (await db.execute(select(QuizItem.id))).scalars().all()
            logs = (await db.execute(select(ReviewLog.id))).scalars().all()
            states = (await db.execute(select(ReviewState.item_id))).scalars().all()

        assert card_null not in cards, "无归属的影子卡没清掉"
        assert orphan_quiz not in quizzes, "无归属的影子题没清掉"
        assert real_qid in quizzes and _cid in cards, "对照组（用户真题/真题卡）被误删"
        assert real_log in logs, "真题的复习记录被误删"
        assert quiz_log not in logs and card_log not in logs, "孤儿子行没清（会撞外键或留下孤儿）"
        assert orphan_quiz not in states and card_null not in states, "孤儿的 ReviewState 没清 ⇒ 孤儿状态"
        assert real_qid in states, "真题的 ReviewState 被误删"

    @pytest.mark.asyncio
    async def test_blocked_cards_are_skipped_when_they_still_have_children(self, test_db):
        """★ 清完第一桶后名下还有题的影子卡必须**跳过**（不为了删干净而撞外键）"""
        from scripts import cleanup_shadow_orphans as cleanup

        uid, nid, _cid = await _seed(test_db)
        clean_card = await _add_card(test_db, uid, nid, "只被挡的卡", "清完就能删", is_shadow=True)
        busy_card = await _add_card(test_db, uid, nid, "被挡但还有在飞题", "不能删", is_shadow=True)
        await _add_shadow_quiz_without_note(test_db, uid, clean_card)
        await _add_shadow_quiz_without_note(test_db, uid, busy_card)
        flying_qid = await _add_quiz(test_db, uid, nid, busy_card, "在飞影子题", "答", is_shadow=True)

        assert cleanup.main(["--db", _test_db_path(), "--apply", "--include-blocked-cards"]) == 0

        async with test_db() as db:
            cards = (await db.execute(select(KnowledgeCard.id))).scalars().all()
            quizzes = (await db.execute(select(QuizItem.id))).scalars().all()

        assert clean_card not in cards, "该清的影子卡没清（清完已无子行）"
        assert busy_card in cards, "还有在飞题的影子卡被删了（等于动别人的数据）"
        assert flying_qid in quizzes, "在飞的影子题被删了"

    @pytest.mark.asyncio
    async def test_apply_on_real_db_path_is_refused_without_flag(self, test_db, monkeypatch):
        """★ 真库默认路径的 `--apply` 被硬挡（真库执行由 lead 单独决定）

        判据不是"文档里写了要先演练"，而是**不带 `--allow-real-db` 就跑不动**。
        """
        from scripts import cleanup_shadow_orphans as cleanup

        uid, nid, _cid = await _seed(test_db)
        card_null = await _add_card(test_db, uid, None, "无归属影子卡", "没有 note_id 的卡", is_shadow=True)
        await _add_shadow_quiz_without_note(test_db, uid, card_null)

        path = _test_db_path()
        # 把"真库默认路径"指到临时库：这样这条用例既验证闸门，又永远不会碰真库
        monkeypatch.setattr(cleanup, "DEFAULT_DB", path)

        before = await _row_counts(test_db)
        assert cleanup.main(["--db", path, "--apply"]) == 2, "没被拦下 —— 手滑就能动真库"
        assert await _row_counts(test_db) == before, "被拒绝却仍然写了库"


async def _row_counts(test_db) -> dict:
    """四张表的行数快照（dry-run 的"一行都没改"判据）"""
    from sqlalchemy import func

    async with test_db() as db:
        return {
            "cards": (await db.execute(select(func.count()).select_from(KnowledgeCard))).scalar_one(),
            "quizzes": (await db.execute(select(func.count()).select_from(QuizItem))).scalar_one(),
            "logs": (await db.execute(select(func.count()).select_from(ReviewLog))).scalar_one(),
            "states": (await db.execute(select(func.count()).select_from(ReviewState))).scalar_one(),
        }


# ---------------------------------------------------------------------------
# §7（2026-11-23，M3 单篇真跑）：转正当场**补建复习状态**
#
# 真跑现场（`9948c4e1`，45 卡 → 45 题）：旧题的 45 行 `ReviewState(quiz)` 随旧题
# 同事务删除（B1 设计，正确），而新转正的 45 道题 **0 行状态**、`next_review_at`
# 全为 NULL。答题队列当时看不出来（它查 `quiz_items.next_review_at`，NULL =
# 立即可复习），但状态表是调度进度的**权威表**：`list_due_states` / 统计 /
# 校准 / 未来的队列实现都会看不到这一整批，直到用户碰巧答了其中一道
# （`get_state(create_from_legacy=True)` 的惰性补建**只在作答时**发生）。
#
# 本节钉三件事：
#   ① 转正后新题**立刻**出现在 `list_due_states` 里，且 `next_review_at` 有值
#      （不靠 NULL 兜底），复习进度是"零"而不是"未知"；
#   ② 复用/保留的题若历史上就缺状态，同样在同一次转正里被补齐（自愈、幂等）；
#   ③ 已有状态一字不动（补建不许把用户的间隔重置成新题）。
# ---------------------------------------------------------------------------


class TestPromotionCreatesReviewStates:
    @pytest.mark.asyncio
    async def test_promoted_quiz_is_due_with_a_timestamp(self, test_db, caplog):
        """★ 新转正的题必须出现在 `list_due_states(quiz)` 里，且 `next_review_at` 有值

        撤掉修复（转正函数末尾不调 `ensure_quiz_states`）会红在哪：
        `list_due_states` 返回空列表 —— 即 M3 真跑看到的"45 道题 0 行状态"。
        注意这条**不能**用"打开 /api/review/due 看得见"来替代：那个队列查的是
        `quiz_items`，NULL 也照收（见 `review_service._query_due_quizzes`），
        所以它对本次缺陷是**盲的**。
        """
        from app.services.review_state_service import list_due_states
        from app.services.shadow_promotion import promote_shadow_quizzes

        uid, nid, cid = await _seed(test_db)
        old_qid = await _add_quiz(test_db, uid, nid, cid, "旧问法：阀位怎么读？", "看指示器")
        await _add_review_state(test_db, uid, ITEM_TYPE_QUIZ, old_qid)
        # 内容变了 ⇒ 旧题（连同它的状态）删除、新题转正
        new_qid = await _add_quiz(test_db, uid, nid, cid, "新问法：平行代表什么？", "开启", is_shadow=True)

        caplog.set_level(logging.INFO)
        async with test_db() as db:
            promo = await promote_shadow_quizzes(db, nid)

        assert promo["promoted"] == 1 and promo["old_deleted"] == 1, promo
        assert "states_created=1" in caplog.text, f"转正没建状态（日志里要能看见这件事）：{caplog.text[-500:]}"

        async with test_db() as db:
            due = await list_due_states(db, uid, item_type=ITEM_TYPE_QUIZ)
            old_states = (await db.execute(select(ReviewState).where(ReviewState.item_id == old_qid))).scalars().all()

        assert [s.item_id for s in due] == [new_qid], (
            "★ 转正后的新题不在 list_due_states 里 —— 这正是 M3 真跑的空窗（45 题 0 行）"
        )
        state = due[0]
        assert state.next_review_at is not None, "状态行的 next_review_at 必须是**有值**的（不靠 NULL 兜底）"
        assert (state.last_reviewed_at, state.review_count, state.lapses) == (None, 0, 0), "新题不许凭空有复习进度"
        assert state.state == ReviewStateKind.new
        assert old_states == [], "旧题的状态没随题删掉（孤儿行）"
        async with test_db() as db:
            assert await count_orphan_quiz_states(db) == 0

    @pytest.mark.asyncio
    async def test_reused_quiz_without_state_is_healed(self, test_db):
        """★ 复用路径自愈：历史上"转正过却没建状态"的题在同一次转正里补上

        这条守的是**收敛性**：本修复之前转正出来的题天然缺状态，下一次重跑若
        判成"同内容复用"，绝不能因为"走的是复用分支"就把缺口留着 —— 那样真库里
        的存量缺口永远补不上（每次都被复用路径绕过去）。
        """
        from app.services.review_state_service import list_due_states
        from app.services.shadow_promotion import promote_shadow_quizzes

        uid, nid, cid = await _seed(test_db)
        old_qid = await _add_quiz(test_db, uid, nid, cid, "同样的问法", "同样的答案")
        # 关键前提：旧题**没有**状态行（本修复之前的历史形态）
        await _add_quiz(test_db, uid, nid, cid, "同样的问法", "同样的答案", is_shadow=True)

        async with test_db() as db:
            promo = await promote_shadow_quizzes(db, nid)

        assert promo["reused"] == 1 and promo["promoted"] == 0, promo

        async with test_db() as db:
            due = await list_due_states(db, uid, item_type=ITEM_TYPE_QUIZ)
            all_states = (await db.execute(select(ReviewState))).scalars().all()

        assert [s.item_id for s in due] == [old_qid], "复用路径的题仍然缺状态（缺口永远不会收敛）"
        assert len(all_states) == 1, f"影子行（已被吞并删除）也被建了状态？{[s.item_id for s in all_states]}"
        # 状态是从题的旧字段**复制**的，不是凭空造一个进度
        state = due[0]
        assert (state.interval_days, state.repetition) == (1, 0), (state.interval_days, state.repetition)
        assert state.easiness_factor == 2.5, state.easiness_factor
        assert state.next_review_at is not None

    @pytest.mark.asyncio
    async def test_existing_state_is_not_overwritten(self, test_db):
        """★ 幂等：已有状态的行一个字都不许动（补建不许覆盖真实进度）

        反空转：如果 `ensure_quiz_states` 无视"已存在就跳过"，本用例会红在
        `interval_days` 从 7 变回 1 —— 那是比"缺状态"更坏的缺陷（把用户的复习间隔
        重置成新题）。
        """
        from app.services.shadow_promotion import promote_shadow_quizzes

        uid, nid, cid = await _seed(test_db)
        old_qid = await _add_quiz(test_db, uid, nid, cid, "同样的问法", "同样的答案", is_shadow=False)
        async with test_db() as db:
            db.add(
                ReviewState(
                    user_id=uid,
                    item_type=ITEM_TYPE_QUIZ,
                    item_id=old_qid,
                    interval_days=7,
                    repetition=3,
                    easiness_factor=2.7,
                    review_count=4,
                    lapses=1,
                    state=ReviewStateKind.review,
                )
            )
            await db.commit()
        await _add_quiz(test_db, uid, nid, cid, "同样的问法", "同样的答案", is_shadow=True)

        async with test_db() as db:
            await promote_shadow_quizzes(db, nid)

        async with test_db() as db:
            state = (await db.execute(select(ReviewState).where(ReviewState.item_id == old_qid))).scalars().one()
            total = len((await db.execute(select(ReviewState))).scalars().all())
        assert (state.interval_days, state.repetition, state.easiness_factor) == (7, 3, 2.7)
        assert (state.review_count, state.lapses) == (4, 1)
        assert total == 1, "补建多插了一行（唯一约束会炸，或库里出现两条状态）"


# ---------------------------------------------------------------------------
# 7. 存量"同内容重复旧题"：按设计保留，但必须**看得见**（2026-11-24 db9d15b8）
# ---------------------------------------------------------------------------
#
# 判据与"宁多勿删"是**结构性冲突**：留下那道重复行会让"被删旧题的指纹还在集合里"
# 成立，于是一个按"新题集合里有这个指纹"实现的判据必亮 ⇒ 整批中止。真跑 26 篇里
# 命中 1 次（`db9d15b8`：`7bb0874b` 与 `4f5fea87` 同内容，前者判 stale 被删）。
#
# 修判据的地方在驱动器（`tests/test_rerun_understanding_driver.py` 的
# `TestReuseMissedCriterion`）。这里守的是**生产实现侧**的两件事：
#   ① 行为不变（重复行仍然不删、不覆盖、不算 stale —— 删数据要主人点头）；
#   ② 保留这件事在日志里**说得出是哪几道**，否则下一个人只能靠猜。


class TestDuplicateOldQuizzesAreKept:
    @pytest.mark.asyncio
    async def test_duplicate_old_quiz_survives_and_is_named_in_the_log(self, test_db, caplog):
        from app.services.shadow_promotion import promote_shadow_quizzes

        uid, nid, cid = await _seed(test_db)
        first = await _add_quiz(test_db, uid, nid, cid, "排水泵的启动顺序？", "先开出口阀")
        twin = await _add_quiz(test_db, uid, nid, cid, "排水泵的启动顺序？", "先开出口阀")
        # 用户练过**早的那一行**：它是进入 `old_by_hash` 的那一行，会被判 stale 删掉
        async with test_db() as db:
            db.add(
                ReviewLog(
                    user_id=uid,
                    quiz_id=first,
                    card_id=cid,
                    note_id=nid,
                    user_answer="先开出口阀",
                    is_correct=True,
                    quality=5,
                    grading_method="choice",
                    review_at=datetime.now(timezone.utc),
                )
            )
            await db.commit()
        # 本轮影子产出的**是另一道题**
        await _add_quiz(test_db, uid, nid, cid, "集水坑液位高时先做什么？", "启泵", is_shadow=True)

        caplog.set_level(logging.INFO)
        async with test_db() as db:
            promo = await promote_shadow_quizzes(db, nid)

        assert promo == {"promoted": 1, "reused": 0, "old_deleted": 1, "kept": 1, "deduped": 0}, promo
        async with test_db() as db:
            left = (await db.execute(select(QuizItem).where(QuizItem.note_id == nid))).scalars().all()
        ids = {q.id for q in left}
        assert twin in ids, "重复行必须留下（宁多勿删）"
        assert first not in ids, "早的那一行是 `old_by_hash` 里的唯一代表，内容不再产出 ⇒ stale"
        assert "同内容重复旧题" in caplog.text, "保留重复题这件事必须在日志里说得出"
        assert twin[:8] in caplog.text, f"日志里要带上被保留的题 id：{caplog.text[-400:]}"

    @pytest.mark.asyncio
    async def test_duplicate_rows_are_not_deduped_even_when_content_is_reused(self, test_db):
        """影子**产出了**这道内容时：复用早的那行，重复行仍原样留下（不删、不改）"""
        from app.services.shadow_promotion import promote_shadow_quizzes

        uid, nid, cid = await _seed(test_db)
        first = await _add_quiz(test_db, uid, nid, cid, "同样的问法", "同样的答案")
        twin = await _add_quiz(test_db, uid, nid, cid, "同样的问法", "同样的答案")
        shadow = await _add_quiz(test_db, uid, nid, cid, "同样的问法", "同样的答案", is_shadow=True)
        # 版本号是这个用例唯一的可观察差异：复用会把影子的版本写到旧行上
        async with test_db() as db:
            for qid, version in ((first, "1"), (twin, "1"), (shadow, "6")):
                quiz = (await db.execute(select(QuizItem).where(QuizItem.id == qid))).scalar_one()
                quiz.prompt_version = version
            await db.commit()

        async with test_db() as db:
            promo = await promote_shadow_quizzes(db, nid)

        assert promo["reused"] == 1 and promo["old_deleted"] == 0 and promo["kept"] == 2, promo
        async with test_db() as db:
            left = {
                q.id: q for q in (await db.execute(select(QuizItem).where(QuizItem.note_id == nid))).scalars().all()
            }
        assert set(left) == {first, twin}, "重复行被顺手删了（那是改产品语义，要主人点头）"
        assert shadow not in left, "影子行应被吞并"
        assert left[first].prompt_version == "6", "被复用的那行要跟着影子题更新版本"
        assert left[twin].prompt_version == "1", "留下的重复行不许被覆盖成新版本（它没参与复用）"


# ---------------------------------------------------------------------------
# 8. P0-A（2026-11-25）：`knowledge_cards.parent_card_id` —— 自引用外键的解链
# ---------------------------------------------------------------------------
#
# 缺陷形态（真库 `5ea5d3dd`，2 张父卡 + 6 张拓展卡正踩在上面）：
#   `parent_card_id` 指向**本表**、`ondelete` 缺省 = NO ACTION，而
#   `PRAGMA foreign_keys=ON` 下 SQLite **逐行立即检查**。于是"父卡 stale 要删、
#   子卡（拓展卡）被保留"这一形态 ⇒ `IntegrityError: FOREIGN KEY constraint failed`
#   ⇒ 两条自动删卡路径（`promote_shadow_cards` / `cleanup_shadow_cards`）的
#   **单事务整笔回滚**。
#
# 为什么"一定"成立：拓展卡由 `knowledge_link_service.py:536-548` 产出、**不写
# `content_hash`** ⇒ 转正时走"指纹为 NULL ⇒ 保留"那一支 ⇒ 子卡一定活着。
# `tasks/understand_tasks.py:231-232` 又没有 try/except ⇒ 异常上传到 `self.retry`
# ⇒ **每次重试都重跑整条 LLM 理解管道**。
#
# 仓库自己写过这道守卫（`scripts/cleanup_shadow_orphans.py:37-40`），另两条删卡
# 路径也都有（`api/cards.py:241-244`、`note_service.py:680-686`），只有这两个
# 自动跑的函数漏了。三条用例各自"撤掉修复就红"的方式写在 docstring 里。


class TestP0AParentCardUnlink:
    @pytest.mark.asyncio
    async def test_stale_parent_with_live_child_does_not_raise(self, test_db):
        """★ P0-A 用例①：父卡 stale、子卡保留 ⇒ 不抛 IntegrityError，子卡只被解链

        撤掉修复会红在哪：`sqlite3.IntegrityError: FOREIGN KEY constraint failed`
        —— 抛在 `promote_shadow_cards` 的 `sql_delete(KnowledgeCard)` 上 ⇒ 整笔
        回滚 ⇒ 影子卡没转正、旧卡一张没删、复习状态一条没建，而
        `tasks/understand_tasks.py:231-232` 没有 try/except ⇒ 任务重试 ⇒
        **每次重试都重跑整条 LLM 理解管道**。

        同时还钉住了"解链不是删子卡"：子卡的题/复习记录/复习状态一条不少。
        """
        from app.services.shadow_promotion import promote_shadow_cards

        uid, nid, _seed_cid = await _seed(test_db)
        parent = await _add_card(
            test_db, uid, nid, "父卡（本轮内容已变）", "父卡的旧正文：技术供水系统的供水对象与方式。"
        )
        # 拓展卡形态：`parent_card_id` 有值、`content_hash` 为 NULL（`knowledge_link_service`
        # 的产物；迁移**回填前**的形态），`card_category=extension` 是那条产物路径的固定取值
        child = await _add_card(
            test_db,
            uid,
            nid,
            "拓展卡（本轮不再产出）",
            "拓展卡的正文：自流减压供水方式的原理与运行要点。",
            parent_card_id=parent,
            with_hash=False,
            card_category=CardCategory.extension,
        )
        parent_q = await _add_quiz(test_db, uid, nid, parent, "父卡下的旧题", "旧答")
        child_q = await _add_quiz(test_db, uid, nid, child, "拓展卡下的旧题", "旧答")
        parent_log = await _add_review_log(test_db, uid, nid, quiz_id=parent_q, card_id=parent)
        child_log = await _add_review_log(test_db, uid, nid, quiz_id=child_q, card_id=child)
        await _add_review_state(test_db, uid, ITEM_TYPE_QUIZ, parent_q)
        await _add_review_state(test_db, uid, ITEM_TYPE_QUIZ, child_q)
        await _add_review_state(test_db, uid, ITEM_TYPE_CARD, parent)
        await _add_review_state(test_db, uid, ITEM_TYPE_CARD, child)

        new_title = "本轮产出的新卡"
        new_content = "新卡正文：直流母线电压偏离额定值 ±10% 即判为异常。"
        await _add_card(test_db, uid, nid, new_title, new_content, is_shadow=True)
        confirmed = {card_content_hash(new_title, new_content)}

        # 前提：外键真的开着 —— 否则删父卡不会撞，这条用例就是空转
        async with test_db() as db:
            fk_on = (await db.execute(text("PRAGMA foreign_keys"))).scalar()
            assert fk_on == 1, "测试库没开 PRAGMA foreign_keys，这条用例什么都没证明"

        # ① 不抛异常（不抛 = 没有回滚）
        async with test_db() as db:
            promo = await promote_shadow_cards(db, nid, confirmed)

        # `_seed` 落的那张卡指纹为 NULL ⇒ 也算"无法判定 ⇒ 保留"
        # 子卡是 `extension` 类 ⇒ 另有 `extension_exempt` 计数（决定一）。
        assert promo == {"promoted": 1, "old_deleted": 1, "kept": 2, "extension_exempt": 1}, promo

        async with test_db() as db:
            cards = {
                c.id: c for c in (await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars()
            }
            quizzes = (await db.execute(select(QuizItem).where(QuizItem.note_id == nid))).scalars().all()
            logs = {log.id for log in (await db.execute(select(ReviewLog).where(ReviewLog.note_id == nid))).scalars()}
            states = {(s.item_type, s.item_id) for s in (await db.execute(select(ReviewState))).scalars()}

        # ② 父卡与它的题/日志/状态都删了
        assert parent not in cards, "★ 父卡没删掉（stale 清理失效）"
        assert parent_q not in {q.id for q in quizzes}, "父卡下的题没跟着删"
        assert parent_log not in logs, "父卡下题目的复习记录没跟着删"
        assert (ITEM_TYPE_QUIZ, parent_q) not in states, "父题的状态没删（孤儿会计入 due）"
        assert (ITEM_TYPE_CARD, parent) not in states, "父卡的状态没删"
        # ③ 子卡还在，且 `parent_card_id` 变 NULL（解链，不是删卡）
        assert child in cards, "★ 子卡被删了（解链不该动子卡）"
        assert cards[child].parent_card_id is None, "★ 子卡的 parent_card_id 没解链"
        # ④ 子卡的题/复习记录/状态一条不少
        assert child_q in {q.id for q in quizzes}, "子卡下的题被删了"
        assert child_log in logs, "★ 子卡的复习记录被删了（复习历史不可再生）"
        assert (ITEM_TYPE_QUIZ, child_q) in states, "子题的复习状态被删了"
        assert (ITEM_TYPE_CARD, child) in states, "子卡的状态被删了"

    @pytest.mark.asyncio
    async def test_cleanup_shadow_cards_unlinks_live_children(self, test_db):
        """★ P0-A 用例②：`cleanup_shadow_cards` 同形态也安全（影子父卡 + 活着的子卡）

        撤掉修复会红在哪：删影子卡时撞 `parent_card_id` 外键 ⇒ 整笔回滚 ⇒
        `result["deleted"]` 是 0/抛异常 —— 这正是本函数声称要修好的"重跑失败后
        影子卡永久残留"（与 D-03 同一症状、换了一条外键）。

        与"名下挂着非影子题就跳过"的区别：解链之后子卡、子卡的题、复习记录
        一条不少地活着，所以这里没有"数据丢失 vs 清不干净"的取舍。
        """
        from app.services.shadow_promotion import cleanup_shadow_cards

        uid, nid, _seed_cid = await _seed(test_db)
        shadow_parent = await _add_card(test_db, uid, nid, "影子父卡", "影子父卡的正文内容在这里。", is_shadow=True)
        live_child = await _add_card(
            test_db,
            uid,
            nid,
            "拓展卡（非影子）",
            "拓展卡的正文：双水源与供水联络总管的冗余设计。",
            parent_card_id=shadow_parent,
            with_hash=False,
        )
        child_q = await _add_quiz(test_db, uid, nid, live_child, "拓展卡下的题", "答")
        child_log = await _add_review_log(test_db, uid, nid, quiz_id=child_q, card_id=live_child)
        await _add_review_state(test_db, uid, ITEM_TYPE_CARD, live_child)

        async with test_db() as db:
            fk_on = (await db.execute(text("PRAGMA foreign_keys"))).scalar()
            assert fk_on == 1, "测试库没开 PRAGMA foreign_keys，这条用例什么都没证明"

        # 不抛 = 外键干净了（撤掉修复 ⇒ IntegrityError，影子卡永久残留）
        async with test_db() as db:
            result = await cleanup_shadow_cards(db, nid)

        assert result == {"deleted": 1, "skipped": 0, "skipped_cards": []}, result
        async with test_db() as db:
            cards = {
                c.id: c for c in (await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars()
            }
            quiz = (await db.execute(select(QuizItem).where(QuizItem.id == child_q))).scalars().first()
            log = (await db.execute(select(ReviewLog).where(ReviewLog.id == child_log))).scalars().first()
            state = (
                (
                    await db.execute(
                        select(ReviewState).where(
                            (ReviewState.item_type == ITEM_TYPE_CARD) & (ReviewState.item_id == live_child)
                        )
                    )
                )
                .scalars()
                .first()
            )

        assert shadow_parent not in cards, "★ 影子卡没删掉（清理没收敛）"
        assert live_child in cards, "★ 子卡被删了（解链不该动子卡）"
        assert cards[live_child].parent_card_id is None, "★ 子卡的 parent_card_id 没解链"
        assert quiz is not None, "子卡下的题被删了"
        assert log is not None, "子卡的复习记录被删了"
        assert state is not None, "子卡的复习状态被删了"

    @pytest.mark.asyncio
    async def test_real_db_5ea5d3dd_shape_promotes_without_error(self, test_db):
        """★ P0-A 用例⑤：真库形态回归（`5ea5d3dd`：2 张父卡 + 6 张拓展卡）

        结构与真库一致（只读实测 2026-11-25）：父卡有 `content_hash`、
        `chapter_title='未命名章节_0 (续1)'`；拓展卡 `card_category=extension`、
        `chapter_title IS NULL`、`parent_card_id` 指向父卡，且**不写 `content_hash`**
        （`knowledge_link_service.py:536-548` 的产物）⇒ 转正时走"指纹为 NULL ⇒ 保留"
        那一支 ⇒ 父卡 stale 时子卡**一定**还活着 ⇒ 撤掉修复必撞外键。

        跑一次 `promote_shadow_cards`，全程不许抛异常；且删除是**按指纹**发生的：
        stale 的父卡走、仍被产出的父卡留、6 张拓展卡一张不少。
        """
        from app.models.knowledge_card import CardCategory
        from app.services.shadow_promotion import promote_shadow_cards

        chapter = "未命名章节_0 (续1)"
        parent_kept_title = "技术供水系统供水对象与方式"
        parent_stale_title = "主轴密封供水水源与相关排水去向"

        uid, nid, _seed_cid = await _seed(test_db)
        parent_kept = await _add_card(
            test_db, uid, nid, parent_kept_title, "技术供水向机组各冷却器供水，并说明各对象。", chapter_title=chapter
        )
        parent_stale = await _add_card(
            test_db, uid, nid, parent_stale_title, "主轴密封供水取自技术供水，排水去渗漏集水井。", chapter_title=chapter
        )
        extensions = {}
        for index, code in enumerate(("自流减压供水", "双水源冗余", "冷却对象差异")):
            extensions[f"{code}-A"] = await _add_card(
                test_db,
                uid,
                nid,
                f"{code}的拓展（父卡甲）",
                f"{code}的拓展正文第 {index} 条：原理与运行要点。",
                parent_card_id=parent_stale,
                with_hash=False,
                card_category=CardCategory.extension,
            )
            extensions[f"{code}-B"] = await _add_card(
                test_db,
                uid,
                nid,
                f"{code}的拓展（父卡乙）",
                f"{code}的拓展正文第 {index} 条：原理与运行要点（另一父卡）。",
                parent_card_id=parent_kept,
                with_hash=False,
                card_category=CardCategory.extension,
            )
        assert len(extensions) == 6, "真库形态是 6 张拓展卡"

        # 父卡与一张拓展卡上都有复习历史（都要活下来 / 都要按判据走）
        stale_q = await _add_quiz(test_db, uid, nid, parent_stale, "stale 父卡下的旧题", "旧答")
        stale_log = await _add_review_log(test_db, uid, nid, quiz_id=stale_q, card_id=parent_stale)
        await _add_review_state(test_db, uid, ITEM_TYPE_CARD, parent_stale)
        kept_ext = extensions["自流减压供水-B"]
        ext_q = await _add_quiz(test_db, uid, nid, kept_ext, "拓展卡下的旧题", "旧答")
        ext_log = await _add_review_log(test_db, uid, nid, quiz_id=ext_q, card_id=kept_ext)
        await _add_review_state(test_db, uid, ITEM_TYPE_CARD, kept_ext)

        new_title = "本轮重新理解产出的新卡"
        new_content = "新卡正文：本章重新抽取出的知识点，内容与父卡都不同。"
        await _add_card(test_db, uid, nid, new_title, new_content, is_shadow=True)
        # 仍被产出的父卡乙 + 新卡 ⇒ 本轮确认；父卡甲不在里面 ⇒ stale
        confirmed = {
            card_content_hash(parent_kept_title, "技术供水向机组各冷却器供水，并说明各对象。"),
            card_content_hash(new_title, new_content),
        }

        # 全程不许抛异常（撤掉修复 ⇒ 删父卡甲时撞 FK ⇒ 整笔回滚）
        async with test_db() as db:
            promo = await promote_shadow_cards(db, nid, confirmed)

        # stale 的父卡删 1 张；其余旧卡（父卡乙 + 6 张拓展卡 + `_seed` 那张无指纹卡）全保留
        assert promo["old_deleted"] == 1, promo
        assert promo["promoted"] == 1, promo
        assert promo["kept"] == 8, f"保留数不对（父卡乙 1 + 拓展卡 6 + 无指纹 seed 卡 1）：{promo}"
        assert promo["extension_exempt"] == 6, f"6 张拓展卡应各自报成'不参与 stale 判定'：{promo}"

        async with test_db() as db:
            cards = {
                c.id: c for c in (await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars()
            }
            logs = {log.id for log in (await db.execute(select(ReviewLog).where(ReviewLog.note_id == nid))).scalars()}

        assert parent_stale not in cards, "stale 父卡没删掉"
        assert parent_kept in cards, "仍被产出的父卡被删了"
        for code, card_id in extensions.items():
            assert card_id in cards, f"拓展卡 {code} 被删了（复习历史跟着没了）"
        for code, card_id in extensions.items():
            if code.endswith("-A"):
                assert cards[card_id].parent_card_id is None, f"拓展卡 {code} 的 parent_card_id 没解链"
            else:
                assert cards[card_id].parent_card_id == parent_kept, f"拓展卡 {code} 的父引用被误改"
        assert stale_q not in {
            q.id for q in (await db.execute(select(QuizItem).where(QuizItem.note_id == nid))).scalars()
        }
        assert stale_log not in logs, "stale 父卡的复习记录没跟着删"
        assert ext_q in {q.id for q in (await db.execute(select(QuizItem).where(QuizItem.note_id == nid))).scalars()}
        assert ext_log in logs, "★ 拓展卡的复习记录被删了"


# ===========================================================================
# 6. 决定一（2026-11-26）：拓展卡**不参与** stale 判定
# ===========================================================================
#
# ## 缺陷形态（真库 `5ea5d3dd`，只读实测 2026-11-26）
#
# | `card_category` | 行数 | 有 `parent_card_id` | `content_hash` 非空 |
# |---|---|---|---|
# | `regular` | 4362 | **0** | 4362 |
# | `extension` | **6** | **6** | **6** |
#
# 拓展卡由 `knowledge_link_service.py:536-548` 产出，**理解管道从不产出它们**
# ⇒ 重跑理解时它们的指纹永远不在 `confirmed_hashes` 里 ⇒ 走"指纹 ∉ confirmed
# ⇒ 判 stale"那一支 ⇒ 6 张卡 + 每张 1 道题 + 复习历史一起级联删。
#
# 改造前这条被 "`content_hash IS NULL` ⇒ 保留" **意外**挡住（写卡时不写指纹）；
# 迁移**回填**指纹之后那道意外的护栏没了 —— 第一次重跑就会删。
#
# 判据取 `card_category = 'extension'`：真库今天它与 `parent_card_id IS NOT NULL`
# 6/6 等价，但 `parent_card_id` 是**结构**（任何普通子卡都有），
# `card_category` 才是"这张卡是谁的产物"这个**语义**。
#
# 三条用例：
#   ① 带父卡 + **有指纹**的拓展卡 ⇒ 不删，且返回值/日志报数（修的就是这个形态）；
#   ② 普通卡（无父卡）内容变了 ⇒ **仍然删**（修①不许把删除判据整体废掉）；
#   ③ 普通**子**卡（`regular` + `parent_card_id` 有值）⇒ **不许**被豁免
#      （钉住"判据是 category 而不是 parent"）。


class TestExtensionCardStaleExemption:
    @pytest.mark.asyncio
    async def test_extension_card_with_hash_is_not_deleted(self, test_db, caplog):
        """★ 决定一用例①：带父卡 + 有指纹的拓展卡，指纹不在 confirmed ⇒ **不删**

        撤掉修复（把 `promote_shadow_cards` 里 `_is_extension_card` 那一支删掉，
        或把它挪到 `content_hash is None` 之后）会红在哪：

        - `promo["old_deleted"]` 从 0 变 1、`promo["extension_exempt"]` 从 1 变 0；
        - `ext in cards` 红（拓展卡被删）；
        - 它名下的题 / `ReviewLog` / 两个 `ReviewState` 一起消失 —— 与真库
          那 6 张卡第一次重跑理解时的形态逐字相同（复习历史不可再生）。
        """
        uid, nid, _seed_cid = await _seed(test_db)

        parent_title = "技术供水系统的供水对象与方式"
        parent_content = "技术供水向机组各冷却器供水，并说明各冷却对象的要求。"
        parent = await _add_card(test_db, uid, nid, parent_title, parent_content)
        # ★ 真库形态：拓展卡**有** `content_hash`（迁移回填）、`card_category=extension`
        ext_title = "自流减压供水方式的原理与运行要点"
        ext_content = "自流减压供水靠上游水压自流，运行要点是监视压力与流量。"
        ext = await _add_card(
            test_db,
            uid,
            nid,
            ext_title,
            ext_content,
            parent_card_id=parent,
            card_category=CardCategory.extension,
        )
        ext_q = await _add_quiz(test_db, uid, nid, ext, "拓展卡下的旧题", "旧答")
        ext_log = await _add_review_log(test_db, uid, nid, quiz_id=ext_q, card_id=ext)
        await _add_review_state(test_db, uid, ITEM_TYPE_QUIZ, ext_q)
        await _add_review_state(test_db, uid, ITEM_TYPE_CARD, ext)

        new_title = "本轮重新理解产出的新卡"
        new_content = "新卡正文：本轮重新抽取出的知识点，与父卡内容都不同。"
        await _add_card(test_db, uid, nid, new_title, new_content, is_shadow=True)
        # 只有父卡与新卡被"确认"；拓展卡**再怎么重跑理解也不会**出现在这里面
        confirmed = {card_content_hash(parent_title, parent_content), card_content_hash(new_title, new_content)}
        # 前提：拓展卡确实有指纹（否则这条用例走的是"指纹为 NULL ⇒ 保留"那条老路，什么都证明不了）
        assert card_content_hash(ext_title, ext_content) not in confirmed

        caplog.set_level(logging.WARNING)
        async with test_db() as db:
            promo = await promote_shadow_cards(db, nid, confirmed)

        # ① 返回值如实报数：一张都没删，其中 1 张是"不参与判定"的拓展卡
        assert promo["old_deleted"] == 0, f"★ 拓展卡被判 stale 删掉了：{promo}"
        assert promo["extension_exempt"] == 1, f"★ 没报出'1 张拓展卡不参与 stale 判定'：{promo}"
        assert promo["promoted"] == 1, promo
        # `kept` 口径不变（旧卡里活下来的总张数）：父卡 + 拓展卡 + `_seed` 的无指纹卡
        assert promo["kept"] == 3, promo
        # ② 日志里那句必须读得懂（不是只把数字塞进 INFO）
        assert "拓展卡" in caplog.text and "不参与" in caplog.text, f"没有可读的 warning：{caplog.text[-400:]}"

        async with test_db() as db:
            cards = {
                c.id: c for c in (await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars()
            }
            quizzes = {q.id for q in (await db.execute(select(QuizItem).where(QuizItem.note_id == nid))).scalars()}
            logs = {log.id for log in (await db.execute(select(ReviewLog).where(ReviewLog.note_id == nid))).scalars()}
            states = {(s.item_type, s.item_id) for s in (await db.execute(select(ReviewState))).scalars()}

        # ③ 卡片、父引用、题、复习记录、复习状态一条不少
        assert ext in cards, "★ 拓展卡被删了（这正是真库 6 张卡会遇到的形态）"
        assert cards[ext].parent_card_id == parent, "拓展卡的父引用被误改（它本轮没被判 stale，不该被解链）"
        assert ext_q in quizzes, "拓展卡下的题被删了"
        assert ext_log in logs, "★ 拓展卡的复习记录被删了（不可再生）"
        assert (ITEM_TYPE_QUIZ, ext_q) in states, "拓展题的状态被删了（孤儿会计入 due）"
        assert (ITEM_TYPE_CARD, ext) in states, "拓展卡的状态被删了"
        assert parent in cards, "被确认的父卡被删了"

    @pytest.mark.asyncio
    async def test_regular_card_with_changed_content_is_still_deleted(self, test_db):
        """★ 决定一用例②（反向）：普通卡内容变了 ⇒ **仍然删**

        守的是"修①不许把 stale 判据整体废掉"：豁免必须是**按类别**的，
        不能变成"这篇有拓展卡 ⇒ 整篇都不删"。

        撤掉/改坏会红在哪：把豁免条件写成"本篇存在拓展卡就跳过整个 stale 循环"
        （或把 `continue` 写成 `break`）⇒ `promo["old_deleted"]` 从 1 变 0，
        `changed` 那张普通卡还留在库里。
        """
        uid, nid, _seed_cid = await _seed(test_db)

        changed_title = "内容已经变了的普通卡"
        changed_content = "这张卡的正文本轮不再被产出，用户已经复习过它。"
        changed = await _add_card(test_db, uid, nid, changed_title, changed_content)
        changed_q = await _add_quiz(test_db, uid, nid, changed, "普通卡下的旧题", "旧答")
        await _add_review_log(test_db, uid, nid, quiz_id=changed_q, card_id=changed)

        # 同一篇里还有一张拓展卡（它必须活着，而普通卡必须死）
        ext = await _add_card(
            test_db,
            uid,
            nid,
            "同篇的拓展卡",
            "拓展卡正文：双水源与供水联络总管的冗余设计要点。",
            parent_card_id=changed,
            card_category=CardCategory.extension,
        )

        new_title = "本轮产出的新卡"
        new_content = "新卡正文：本轮重新抽取出的知识点，与那张普通卡都不同。"
        await _add_card(test_db, uid, nid, new_title, new_content, is_shadow=True)
        confirmed = {card_content_hash(new_title, new_content)}

        async with test_db() as db:
            promo = await promote_shadow_cards(db, nid, confirmed)

        assert promo["old_deleted"] == 1, f"★ 普通卡的 stale 判据被废掉了：{promo}"
        assert promo["extension_exempt"] == 1, promo

        async with test_db() as db:
            cards = {
                c.id: c for c in (await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars()
            }
            quizzes = {q.id for q in (await db.execute(select(QuizItem).where(QuizItem.note_id == nid))).scalars()}

        assert changed not in cards, "内容真的变了的普通卡没删（stale 判据失效）"
        assert ext in cards, "★ 拓展卡被一起删了（豁免没生效）"
        assert cards[ext].parent_card_id is None, "父卡被删后拓展卡没解链（会撞外键）"
        assert changed_q not in quizzes, "普通卡的题没跟着删"

    @pytest.mark.asyncio
    async def test_regular_child_card_is_not_exempted(self, test_db):
        """★ 决定一用例③：普通**子**卡（`regular` + 有 `parent_card_id`）不许被豁免

        这条钉的是**判据的选择**：如果哪天有人把判据从
        `card_category = 'extension'` 改成 `parent_card_id IS NOT NULL`
        （真库今天 6/6 等价，看着更省事），普通子卡就会一起被豁免 ——
        于是"父卡还在、子卡内容变了"这种形态永远删不掉。

        撤掉/改坏会红在哪：判据改成看 `parent_card_id` ⇒
        `promo["extension_exempt"]` 从 0 变 1、`child not in cards` 红。
        """
        uid, nid, _seed_cid = await _seed(test_db)

        parent_title = "父卡（本轮仍被产出）"
        parent_content = "父卡正文：技术供水系统的供水对象与冷却要求说明。"
        parent = await _add_card(test_db, uid, nid, parent_title, parent_content)
        # `regular` + 有父卡 = 普通子卡（`card_category` 缺省即 regular）
        child = await _add_card(
            test_db,
            uid,
            nid,
            "普通子卡（内容已变）",
            "普通子卡的旧正文：本轮不再产出这段内容。",
            parent_card_id=parent,
        )

        new_title = "本轮产出的新卡"
        new_content = "新卡正文：本轮重新抽取出的知识点，与前两张都不同。"
        await _add_card(test_db, uid, nid, new_title, new_content, is_shadow=True)
        confirmed = {card_content_hash(parent_title, parent_content), card_content_hash(new_title, new_content)}

        async with test_db() as db:
            promo = await promote_shadow_cards(db, nid, confirmed)

        assert promo["extension_exempt"] == 0, f"★ 普通子卡被当成了拓展卡（判据看错了字段）：{promo}"
        assert promo["old_deleted"] == 1, promo

        async with test_db() as db:
            cards = {
                c.id: c for c in (await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars()
            }
        assert child not in cards, "★ 普通子卡没删（豁免判据被放宽成 parent_card_id）"
        assert parent in cards, "被确认的父卡被删了"


# ===========================================================================
# 7. 决定二（2026-11-26）：`status == "failed"` ⇒ **整批**保护（第三个入口）
# ===========================================================================
#
# 与 C-05（门拒）/ §3-7（超上限）/ P0-B（截断）是**同一个洞的第四个入口**，
# 但它是唯一一个"连'缺了哪几张卡'都不知道"的入口：
# `parse_json_tolerant` 完全不可抢救时返回 `(None, status="failed")`，
# `_parse_understanding_response` 只能返回 `{"summary": "", "points": []}` ——
# 与"模型认为这些章节没知识点"**逐字不可区分** ⇒ 整批章节的旧卡照旧判 stale 删。
#
# `tests/test_fixes.py:535` 又**逐字断言**了那个形状，所以信号走**出参**
# （`_parse_understanding_response(resp, info)`），返回值一个字不改。

#: 两章：都在**同一批**（batch_size=3）里
PARSE_FAILED_CHAPTERS = ("3 技术供水", "4 主轴密封")
PARSE_FAILED_MARKDOWN = (
    f"## {PARSE_FAILED_CHAPTERS[0]}\n\n技术供水取自上游水库，经减压阀后向各冷却器供水。\n\n"
    f"## {PARSE_FAILED_CHAPTERS[1]}\n\n主轴密封水取自技术供水总管，排水进入渗漏集水井。\n"
)
#: 完全不可抢救的响应：连 `{` / `[` 都没有 ⇒ `parse_json_tolerant` 走不到截断抢救
UNPARSEABLE_RESPONSE = "抱歉，这一批我无法按要求输出。"


class TestParseFailedKeepsWholeBatch:
    @pytest.mark.asyncio
    async def test_unparseable_response_keeps_all_old_cards(self, test_db, monkeypatch, caplog):
        """★ 决定二用例：`status == "failed"` ⇒ 该批**所有**章节的旧卡都被保护

        撤掉修复（不给 `_parse_understanding_response` 传出参、或在
        `process_note_understanding` 里删掉 `parse_failed` 那一支）会红在哪：

        - `result["parse_failed_batches"]` / `parse_failed_protected_cards` 从 1/2 变 0/0；
        - `promo["old_deleted"]` 从 0 变 2：两章的旧卡、它们的题、`ReviewLog`、
          `ReviewState` 一起被级联删 —— 而这一轮**一个字都没解析出来**，
          "没拿到"被当成了"内容不再产出"。
        """
        from app.services.llm_service import LLMService
        from app.services.understanding_service import process_note_understanding

        uid, nid, _seed_cid = await _seed(test_db)
        old_a = await _add_card(
            test_db,
            uid,
            nid,
            "技术供水的减压阀整定",
            "减压阀出口压力整定为 0.35 MPa，超出即报警。",
            chapter_title=PARSE_FAILED_CHAPTERS[0],
        )
        old_b = await _add_card(
            test_db,
            uid,
            nid,
            "主轴密封水的排水去向",
            "主轴密封水排入渗漏集水井，不得直接排入尾水管。",
            chapter_title=PARSE_FAILED_CHAPTERS[1],
        )
        seed_failures: dict = {}
        for name, card_id in (("a", old_a), ("b", old_b)):
            qid = await _add_quiz(test_db, uid, nid, card_id, f"{name} 卡的旧题", "旧答")
            lid = await _add_review_log(test_db, uid, nid, quiz_id=qid, card_id=card_id)
            await _add_review_state(test_db, uid, ITEM_TYPE_QUIZ, qid)
            await _add_review_state(test_db, uid, ITEM_TYPE_CARD, card_id)
            seed_failures[name] = (qid, lid)

        # 两次都不可解析（第一次 + 放大 max_tokens 的重试）
        session = _FakeUnderstandingSession([UNPARSEABLE_RESPONSE, UNPARSEABLE_RESPONSE])
        monkeypatch.setattr(LLMService, "create_understanding_session", lambda _self: session)

        caplog.set_level(logging.WARNING)
        async with test_db() as db:
            result = await process_note_understanding(
                db,
                note_id=nid,
                user_id=uid,
                markdown_content=PARSE_FAILED_MARKDOWN,
                shadow=True,
            )

        # ① 前提：真的重试了，而且判决是"不可用"
        assert session.turn_count == 2, f"没走重试路径（轮次={session.turn_count}）"
        # ② 账本：整批失败被如实报出，且**不**混进"截断"那条账
        assert result["parse_failed_batches"] == 1, result
        assert result["parse_failed_protected_cards"] == 2, f"没有把两章的旧卡算进保护：{result}"
        assert sorted(result["parse_failed_chapter_titles"]) == sorted(PARSE_FAILED_CHAPTERS), result
        assert result["partial_batches"] == 0, "整批失败被记成了'截断'（粒度混淆）"
        assert "完全无法解析" in caplog.text, f"没有可读的 warning：{caplog.text[-500:]}"
        # ③ 没拿到的章节在 `chapters` 里**逐章**有痕迹（改前只会有第 1 章一条空摘要）
        failed_summaries = [c for c in result["chapters"] if c["chapter_title"] in PARSE_FAILED_CHAPTERS]
        assert len(failed_summaries) == 2, f"★ 没拿到的章节在返回值里没有痕迹：{result['chapters']}"
        assert all("无法解析" in c["summary"] for c in failed_summaries), failed_summaries
        assert result["total_cards"] == 0, "解析失败却报了新建卡片"

        # ④ 转正：一张旧卡都不许删
        async with test_db() as db:
            promo = await promote_shadow_cards(db, nid, result["confirmed_hashes"])
        assert promo["old_deleted"] == 0, f"★ 解析失败把整批旧卡判成 stale 删掉了：{promo}"

        async with test_db() as db:
            cards = {
                c.id: c for c in (await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars()
            }
            quizzes = {q.id for q in (await db.execute(select(QuizItem).where(QuizItem.note_id == nid))).scalars()}
            logs = {log.id for log in (await db.execute(select(ReviewLog).where(ReviewLog.note_id == nid))).scalars()}
            states = {(s.item_type, s.item_id) for s in (await db.execute(select(ReviewState))).scalars()}

        for name, card_id in (("a", old_a), ("b", old_b)):
            qid, lid = seed_failures[name]
            assert card_id in cards, f"★ {name} 卡的旧卡被删了（复习历史跟着没了）"
            assert qid in quizzes, f"{name} 卡的旧题被删了"
            assert lid in logs, f"★ {name} 卡的复习记录被删了（不可再生）"
            assert (ITEM_TYPE_QUIZ, qid) in states, f"{name} 卡的题状态被删了"
            assert (ITEM_TYPE_CARD, card_id) in states, f"{name} 卡的卡状态被删了"

    @pytest.mark.asyncio
    async def test_complete_response_still_deletes_changed_card(self, test_db, monkeypatch):
        """★ 决定二的反向护栏：**能解析**的响应不许被"整批保护"顺手放过

        整批保护只看解析判决，不看"这批有几张卡"。若把判据写宽（例如
        `parse_info` 没填时默认按失败处理、或把 `ok` 也算进
        `_UNUSABLE_PARSE_STATUSES`），那么**每一次**重跑都不会再删任何卡 ——
        内容寻址删除就彻底失效了，而日志里一切正常。

        撤掉/改坏会红在哪：`promo["old_deleted"]` 从 1 变 0、`old in cards` 红。
        """
        from app.services.llm_service import LLMService
        from app.services.understanding_service import process_note_understanding

        uid, nid, _seed_cid = await _seed(test_db)
        chapter = PARSE_FAILED_CHAPTERS[0]
        old = await _add_card(
            test_db,
            uid,
            nid,
            "技术供水的减压阀整定（旧）",
            "旧正文：减压阀出口压力整定为 0.35 MPa。",
            chapter_title=chapter,
        )

        point = {
            "title": "技术供水的减压阀整定",
            "content": "减压阀出口压力整定为 0.42 MPa，超出即报警并切至备用减压阀。",
            "card_type": "concept",
            "source_text": "技术供水取自上游水库，经减压阀后向各冷却器供水",
        }
        payload = json.dumps(
            {"chapters": [{"chapter_title": chapter, "summary": "摘要", "points": [point]}]},
            ensure_ascii=False,
        )
        session = _FakeUnderstandingSession([payload])
        monkeypatch.setattr(LLMService, "create_understanding_session", lambda _self: session)

        async with test_db() as db:
            result = await process_note_understanding(
                db,
                note_id=nid,
                user_id=uid,
                markdown_content=f"## {chapter}\n\n技术供水取自上游水库，经减压阀后向各冷却器供水。\n",
                shadow=True,
            )

        assert result["parse_failed_batches"] == 0, f"完整响应被记成了整批失败：{result}"
        assert result["total_cards"] == 1, f"新卡没入库：{result}"

        async with test_db() as db:
            promo = await promote_shadow_cards(db, nid, result["confirmed_hashes"])
        assert promo["old_deleted"] == 1, f"★ 内容真的变了却不删（整批保护把判据放过了）：{promo}"

        async with test_db() as db:
            cards = {
                c.id: c for c in (await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars()
            }
        assert old not in cards, "内容变了的旧卡还在库里"
