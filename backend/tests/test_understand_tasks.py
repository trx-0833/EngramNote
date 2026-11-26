"""B1 题目侧影子机制：重跑出题不再"先删后建"（2026-11 AI 审计 P1-6 / §6.3）

历史事故：`_generate_questions` 的开头是

    delete(ReviewLog).where(quiz_id in 本篇的旧题)   # ← 复习历史
    delete(QuizItem).where(note_id == 本篇)
    commit()

真库实测代价：**243 条 review_logs 一次性丢光**，且 1081 行
`ReviewState(item_type='quiz')` 在新题 `next_review_at=NULL` 之后变孤儿
（调度进度归零）。卡片侧早有 `shadow_promotion` 保护，题目侧独缺这一层。

改造后：新题带 `is_shadow=True` 生成，全部批次成功后 `promote_shadow_quizzes`
单事务转正；**指纹（题目+答案+题型）相同 ⇒ 复用旧行**（复习记录跟着走），
指纹不在新产物里 ⇒ 删除该题并**同事务**删其 `ReviewState(quiz)`。

守五件事（对应用例编号）：
1. 同内容重跑：题 id 不变 / `ReviewLog` 保留 / SM-2 三个字段保留；
2. 内容变了：旧题删、旧 `ReviewState(quiz)` 同事务删（不留孤儿）；
3. 生成失败：旧题与旧 `ReviewLog` 一条不少、影子题被清掉；
4. 孤儿计数不上升；
5. 影子题不出现在复习队列（列表与计数两处）。
"""

import asyncio
import json
import logging
import sqlite3
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import pytest
from sqlalchemy import func, select

from app.models.knowledge_card import CardType, KnowledgeCard
from app.models.note import Note, NoteStatus, SourceType
from app.models.quiz_item import DifficultyLevel, QuestionType, QuizItem
from app.models.review_log import ReviewLog
from app.models.review_state import ITEM_TYPE_QUIZ, ReviewState
from app.models.user import User
from app.services.shadow_promotion import quiz_content_hash

# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


async def _seed_note(test_db) -> tuple:
    """用户 + 一张卡片 + 一篇 archived 笔记（出题入口的前置条件）"""
    uid = str(uuid.uuid4())
    nid = str(uuid.uuid4())
    cid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            User(
                id=uid,
                email=f"quizshadow{uid[:8]}@example.com",
                username=f"u{uid[:8]}",
                hashed_password="x",
                is_active=True,
            )
        )
        await db.commit()
    async with test_db() as db:
        db.add(Note(id=nid, user_id=uid, title="阀门规程", source_type=SourceType.pdf, status=NoteStatus.archived))
        await db.commit()
    # 卡片单独一个事务：同一层 flush 里 SQLAlchemy 不保证 notes 先于 knowledge_cards
    # （两者之间没有 relationship，只有裸外键），会撞 `FOREIGN KEY constraint failed`
    async with test_db() as db:
        db.add(
            KnowledgeCard(
                id=cid,
                user_id=uid,
                note_id=nid,
                card_type=CardType.concept,
                title="阀门开闭的判定",
                content="阀门开闭状态由阀位指示器判定：指示器与管道平行表示开启，垂直表示关闭。",
            )
        )
        await db.commit()
    return uid, nid, cid


async def _add_quiz(
    test_db,
    uid: str,
    nid: str,
    cid: str,
    question: str,
    answer: str,
    *,
    question_type: QuestionType = QuestionType.choice,
    content_hash: str | None | bool = False,
    is_shadow: bool = False,
    difficulty: DifficultyLevel = DifficultyLevel.easy,
    interval: int = 1,
    repetition: int = 0,
    easiness_factor: float = 2.5,
    next_review_at: datetime | None = None,
) -> str:
    """插入一道题；`content_hash=False` 表示"按内容算好"，`None` 表示历史行（无指纹）"""
    qid = str(uuid.uuid4())
    if content_hash is False:
        content_hash = quiz_content_hash(question, answer, question_type)
    async with test_db() as db:
        db.add(
            QuizItem(
                id=qid,
                user_id=uid,
                card_id=cid,
                note_id=nid,
                question_type=question_type,
                difficulty=difficulty,
                question=question,
                answer=answer,
                options=json.dumps(["开启", "关闭", "不确定", "无指示器"], ensure_ascii=False),
                explanation="旧解析",
                content_hash=content_hash,
                is_shadow=is_shadow,
                interval=interval,
                repetition=repetition,
                easiness_factor=easiness_factor,
                next_review_at=next_review_at,
                review_count=repetition,
            )
        )
        await db.commit()
    return qid


async def _add_review_log(test_db, uid: str, nid: str, cid: str, qid: str) -> str:
    lid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            ReviewLog(
                id=lid,
                user_id=uid,
                quiz_id=qid,
                card_id=cid,
                note_id=nid,
                user_answer="开启",
                is_correct=True,
                quality=5,
                grading_method="choice",
                review_at=datetime.now(timezone.utc) - timedelta(days=2),
            )
        )
        await db.commit()
    return lid


async def _add_review_state(test_db, uid: str, qid: str, interval_days: int = 6, repetition: int = 3) -> str:
    sid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            ReviewState(
                id=sid,
                user_id=uid,
                item_type=ITEM_TYPE_QUIZ,
                item_id=qid,
                interval_days=interval_days,
                repetition=repetition,
                easiness_factor=2.7,
                next_review_at=datetime.now(timezone.utc) + timedelta(days=interval_days),
                review_count=repetition,
                lapses=0,
            )
        )
        await db.commit()
    return sid


def _questions_json(items: list) -> str:
    return json.dumps({"questions": items}, ensure_ascii=False)


def _item(question: str, answer: str, *, question_type: str = "choice", difficulty: str = "medium") -> dict:
    return {
        "card_index": 1,
        "question_type": question_type,
        "difficulty": difficulty,
        "question": question,
        "answer": answer,
        "options": ["开启", "关闭", "不确定", "无指示器"],
        "explanation": "新解析",
    }


class _FakeQuestionSession:
    """替身会话：按调用次序返回预设响应；响应是 Exception 时抛出"""

    def __init__(self, responses: list):
        self._responses = list(responses)
        self.turn_count = 0

    async def ask(self, _cards_text: str) -> str:
        index = self.turn_count
        self.turn_count += 1
        if index >= len(self._responses):
            raise RuntimeError(f"替身会话没有第 {index + 1} 个响应")
        response = self._responses[index]
        if isinstance(response, Exception):
            raise response
        return response


def _patch_llm(monkeypatch, responses: list) -> dict:
    """把 `LLMService.create_question_session` 换成替身（不触网、不读缓存）"""
    from app.services.llm_service import LLMService

    holder: dict = {}

    def _fake_create(_self, **_kwargs):
        session = _FakeQuestionSession(responses)
        holder["session"] = session
        return session

    monkeypatch.setattr(LLMService, "create_question_session", _fake_create)
    return holder


async def _run_generate(note_id: str, *, version: Optional[str] = None) -> None:
    """跑一次出题（`version=None` ⇒ 用当前默认版）

    ## 为什么可以指定版本（2026-11-22）
    B3 把默认版切到 v4（`"6"`），而 v4 走**配额路径**：默认每卡 1 道题、按
    `tested_point` 去重、难度按卡封顶。本文件测的是 **B1 的影子机制**
    （复用/转正/删除的事务边界），与"这一版出几道题、什么难度"无关 ——
    所以这些用例显式钉在 `version="1"`（无配额、每卡 1 道、难度照抄模型），
    让它们专注在 B1 该守的东西上。配额与难度封顶的用例在 `test_quiz_quota.py`。
    """
    from app.tasks.understand_tasks import _generate_questions

    await _generate_questions(note_id, question_prompt_version=version)


async def _snapshot(test_db, nid: str) -> dict:
    async with test_db() as db:
        quizzes = (await db.execute(select(QuizItem).where(QuizItem.note_id == nid))).scalars().all()
        logs = (await db.execute(select(ReviewLog).where(ReviewLog.note_id == nid))).scalars().all()
        states = (await db.execute(select(ReviewState).where(ReviewState.item_type == ITEM_TYPE_QUIZ))).scalars().all()
        return {
            "quizzes": quizzes,
            "logs": logs,
            "states": states,
            "shadow_count": sum(1 for q in quizzes if q.is_shadow),
        }


async def _orphan_quiz_states(test_db) -> int:
    from app.services.review_state_service import count_orphan_quiz_states

    async with test_db() as db:
        return await count_orphan_quiz_states(db)


# ---------------------------------------------------------------------------
# 1. 同内容重跑：复习记录 / 调度参数 / 题 id 全保留
# ---------------------------------------------------------------------------


class TestSameContentKeepsReviewHistory:
    @pytest.mark.asyncio
    async def test_rerun_same_content_keeps_id_and_review_history(self, test_db, monkeypatch):
        uid, nid, cid = await _seed_note(test_db)
        future = datetime.now(timezone.utc) + timedelta(days=9)
        qid = await _add_quiz(
            test_db,
            uid,
            nid,
            cid,
            "阀位指示器与管道平行表示什么？",
            "开启",
            interval=9,
            repetition=4,
            easiness_factor=2.8,
            next_review_at=future,
        )
        await _add_review_log(test_db, uid, nid, cid, qid)
        await _add_review_state(test_db, uid, qid, interval_days=9, repetition=4)

        # 模型重跑：同一个问法/答案，只有难度、选项顺序、解析变了
        new_item = _item("阀位指示器与管道平行表示什么？", "开启", difficulty="hard")
        new_item["options"] = ["关闭", "开启", "不确定", "无指示器"]
        _patch_llm(monkeypatch, [_questions_json([new_item])])

        await _run_generate(nid, version="1")

        snap = await _snapshot(test_db, nid)
        assert len(snap["quizzes"]) == 1, "同内容重跑不应多出一道题"
        assert snap["shadow_count"] == 0, "转正后不应残留影子题"
        quiz = snap["quizzes"][0]
        assert quiz.id == qid, "同内容必须复用旧行（题 id 不变）"
        assert quiz.interval == 9, "复习间隔必须保留"
        assert quiz.repetition == 4, "连续正确次数必须保留"
        assert quiz.easiness_factor == pytest.approx(2.8), "舒适度因子必须保留"
        assert quiz.next_review_at is not None, "下次复习时间不能被清空（原实现会归零）"
        assert quiz.difficulty == DifficultyLevel.hard, "内容之外的字段应更新为本次产出"
        assert len(snap["logs"]) == 1, "ReviewLog 必须保留"

    @pytest.mark.asyncio
    async def test_legacy_row_without_hash_still_reused(self, test_db, monkeypatch):
        """历史行（`content_hash IS NULL`，真库 3632 道**全部**如此）也走复用

        若照抄卡片侧"无指纹 ⇒ 宁多勿删"，第一次重跑会把旧题全留下、新题全转正
        ⇒ 题目翻倍；而按"现算指纹"判定，历史行同样保住复习记录。
        """
        uid, nid, cid = await _seed_note(test_db)
        qid = await _add_quiz(
            test_db,
            uid,
            nid,
            cid,
            "阀位指示器与管道垂直表示什么？",
            "关闭",
            content_hash=None,
            interval=5,
            repetition=2,
        )
        await _add_review_log(test_db, uid, nid, cid, qid)

        _patch_llm(monkeypatch, [_questions_json([_item("阀位指示器与管道垂直表示什么？", "关闭")])])

        await _run_generate(nid, version="1")

        snap = await _snapshot(test_db, nid)
        assert len(snap["quizzes"]) == 1
        quiz = snap["quizzes"][0]
        assert quiz.id == qid
        assert quiz.interval == 5 and quiz.repetition == 2
        assert quiz.content_hash == quiz_content_hash("阀位指示器与管道垂直表示什么？", "关闭", QuestionType.choice), (
            "复用时应把现算的指纹补写到旧行上（下次重跑不必再算）"
        )
        assert len(snap["logs"]) == 1


# ---------------------------------------------------------------------------
# 2. 内容变了：旧题删 + 同事务删 ReviewState（不留孤儿）+ 4. 孤儿计数不上升
# ---------------------------------------------------------------------------


class TestChangedContentDeletesWithState:
    @pytest.mark.asyncio
    async def test_changed_content_deletes_quiz_log_and_state(self, test_db, monkeypatch):
        uid, nid, cid = await _seed_note(test_db)
        old_qid = await _add_quiz(test_db, uid, nid, cid, "旧问法：阀位怎么读？", "看指示器")
        await _add_review_log(test_db, uid, nid, cid, old_qid)
        await _add_review_state(test_db, uid, old_qid)

        _patch_llm(monkeypatch, [_questions_json([_item("新问法：指示器与管道平行代表？", "开启")])])

        await _run_generate(nid, version="1")

        snap = await _snapshot(test_db, nid)
        assert len(snap["quizzes"]) == 1
        new_quiz = snap["quizzes"][0]
        assert new_quiz.id != old_qid, "内容变了 ⇒ 新题新行"
        assert new_quiz.question.startswith("新问法")
        assert new_quiz.is_shadow is False
        # 旧题的复习记录与复习状态都必须随题一起消失（同事务）
        assert [log.quiz_id for log in snap["logs"]] == [], "旧题已删，其 ReviewLog 不应留着"
        assert [s.item_id for s in snap["states"]] == [new_quiz.id], (
            "旧题的 ReviewState 必须同事务删掉（否则是孤儿）；**新题的状态必须在转正时**"
            "建出来 —— 否则 next_review_at 全 NULL、review_states 0 行，"
            "任何以 review_states 为口径的读路径都看不到这批新题（M3 真跑实测的空窗）"
        )
        assert await _orphan_quiz_states(test_db) == 0, "孤儿计数必须不上升"

    @pytest.mark.asyncio
    async def test_orphan_counter_actually_detects_orphans(self, test_db):
        """反向验证：真正造一条孤儿，审计函数必须能数出来

        没有这一条，"孤儿计数 == 0"可能只是函数恒返回 0（假绿灯）。
        """
        uid, _nid, _cid = await _seed_note(test_db)
        dangling = str(uuid.uuid4())
        await _add_review_state(test_db, uid, dangling)

        assert await _orphan_quiz_states(test_db) == 1

    @pytest.mark.asyncio
    async def test_mixed_rerun_keeps_matched_and_drops_rest(self, test_db, monkeypatch):
        """一篇笔记里既有"同内容"也有"变了"的题：两边各自处理正确"""
        uid, nid, cid = await _seed_note(test_db)
        kept_qid = await _add_quiz(test_db, uid, nid, cid, "保持不变的问法", "答案甲", interval=12, repetition=5)
        dropped_qid = await _add_quiz(test_db, uid, nid, cid, "会被替换的问法", "答案乙")
        await _add_review_log(test_db, uid, nid, cid, kept_qid)
        await _add_review_log(test_db, uid, nid, cid, dropped_qid)
        await _add_review_state(test_db, uid, kept_qid, interval_days=12, repetition=5)
        await _add_review_state(test_db, uid, dropped_qid)

        _patch_llm(
            monkeypatch,
            [
                _questions_json(
                    [
                        _item("保持不变的问法", "答案甲", difficulty="hard"),
                        _item("换掉的新问法", "答案丙"),
                    ]
                )
            ],
        )

        await _run_generate(nid, version="1")

        snap = await _snapshot(test_db, nid)
        by_question = {q.question: q for q in snap["quizzes"]}
        assert set(by_question) == {"保持不变的问法", "换掉的新问法"}
        assert by_question["保持不变的问法"].id == kept_qid
        assert by_question["保持不变的问法"].interval == 12
        assert all(q.id != dropped_qid for q in snap["quizzes"])
        assert [log.quiz_id for log in snap["logs"]] == [kept_qid], "只保留未变题目的复习记录"
        # 未变的题保留**原来那条**状态（进度不重置）；换掉的新题在转正时补建状态
        # —— 后者是 2026-11-23 的修复：此前新题 0 行状态（M3 真跑实测）。
        new_qid = by_question["换掉的新问法"].id
        assert {s.item_id for s in snap["states"]} == {kept_qid, new_qid}, (
            f"状态集合应当是'保留的旧题 + 补建的新题'：{[(s.item_id, s.interval_days) for s in snap['states']]}"
        )
        kept_state = next(s for s in snap["states"] if s.item_id == kept_qid)
        assert kept_state.interval_days == 12, "复用路径不该动调度进度"
        assert await _orphan_quiz_states(test_db) == 0


# ---------------------------------------------------------------------------
# 3. 生成失败：旧题与旧 ReviewLog 一条不少、影子题被清掉
# ---------------------------------------------------------------------------


class TestGenerationFailureKeepsEverything:
    @pytest.mark.asyncio
    async def test_llm_exception_keeps_old_quizzes(self, test_db, monkeypatch):
        from app.tasks.understand_tasks import QuizGenerationIncomplete

        uid, nid, cid = await _seed_note(test_db)
        qid = await _add_quiz(test_db, uid, nid, cid, "旧问法", "旧答案", interval=7, repetition=3)
        await _add_review_log(test_db, uid, nid, cid, qid)
        await _add_review_state(test_db, uid, qid, interval_days=7, repetition=3)

        _patch_llm(monkeypatch, [RuntimeError("LLM 网关瞬时失败（模拟）")])

        with pytest.raises(QuizGenerationIncomplete):
            await _run_generate(nid, version="1")

        snap = await _snapshot(test_db, nid)
        assert [q.id for q in snap["quizzes"]] == [qid], "失败后旧题必须原样保留"
        assert snap["shadow_count"] == 0, "影子题必须被清干净（否则用户会看到重复题）"
        assert len(snap["logs"]) == 1, "失败后旧 ReviewLog 一条不少"
        assert [s.item_id for s in snap["states"]] == [qid], "失败后旧 ReviewState 也不能动"
        assert await _orphan_quiz_states(test_db) == 0

    @pytest.mark.asyncio
    async def test_zero_valid_questions_keeps_old_quizzes(self, test_db, monkeypatch):
        """整批 0 道有效题（JSON 坏了 / 字段被拒光）等价于失败"""
        from app.tasks.understand_tasks import QuizGenerationIncomplete

        uid, nid, cid = await _seed_note(test_db)
        qid = await _add_quiz(test_db, uid, nid, cid, "旧问法", "旧答案")
        await _add_review_log(test_db, uid, nid, cid, qid)

        _patch_llm(monkeypatch, [_questions_json([])])

        with pytest.raises(QuizGenerationIncomplete):
            await _run_generate(nid, version="1")

        snap = await _snapshot(test_db, nid)
        assert [q.id for q in snap["quizzes"]] == [qid]
        assert len(snap["logs"]) == 1

    @pytest.mark.asyncio
    async def test_first_run_partial_still_promotes(self, test_db, monkeypatch):
        """首次出题（无旧题）即使 0 道也不报错：没有旧数据可丢

        反向约束：不能为了"安全"把首次出题也判失败 —— 那会让新导入的笔记
        永远出不了题（用户看到的是"生成失败"，而库里其实一题都没有）。
        """
        _uid, nid, _cid = await _seed_note(test_db)
        _patch_llm(monkeypatch, [_questions_json([])])

        await _run_generate(nid, version="1")  # 不抛异常

        snap = await _snapshot(test_db, nid)
        assert snap["quizzes"] == []
        assert snap["shadow_count"] == 0

    @pytest.mark.asyncio
    async def test_leftover_shadow_from_crashed_run_is_cleaned_first(self, test_db, monkeypatch):
        """上一次运行残留的影子题（worker 被杀）必须在本次生成前清掉

        否则本次转正会把上一版的影子一起转正 ⇒ 旧内容复活 + 重复题。
        """
        uid, nid, cid = await _seed_note(test_db)
        kept_qid = await _add_quiz(test_db, uid, nid, cid, "旧问法", "旧答案")
        stale_shadow = await _add_quiz(test_db, uid, nid, cid, "上次残留的影子题", "残留答案", is_shadow=True)

        _patch_llm(monkeypatch, [_questions_json([_item("旧问法", "旧答案")])])

        await _run_generate(nid, version="1")

        snap = await _snapshot(test_db, nid)
        questions = {q.question for q in snap["quizzes"]}
        assert questions == {"旧问法"}, "残留影子题不能活到转正之后"
        assert kept_qid in {q.id for q in snap["quizzes"]}
        assert stale_shadow not in {q.id for q in snap["quizzes"]}
        assert snap["shadow_count"] == 0


# ---------------------------------------------------------------------------
# 3′. 失败可诊断（K2 §7.4）：`error=` 空串等于没有信息
# ---------------------------------------------------------------------------
#
# K2 现场的 `llm_calls` 那一行是 `success=0 / error=NULL`，日志里只写 `error=`；
# 排查时是靠 monkeypatch 打探针才知道那是 `httpx.ReadTimeout`（超时）。
# `str(httpx.ReadTimeout())` **就是空串** —— 所以"写异常消息"这个做法在这里等于没写。
# 下面钉三件事：结果字段带类型、日志带类型、任务账本有落点。


class TestFailureDiagnostics:
    @pytest.mark.asyncio
    async def test_empty_message_exception_is_described_by_type(self, caplog):
        """★ `str(exc)` 为空串的异常 ⇒ 结果必须写成 `类名: …`（K2 现场是 `ReadTimeout`）

        不用 `httpx.ReadTimeout` 本身：`tests/conftest.py` 会把源码里出现 `httpx.`
        且不含 mock 的用例判成 integration 并跳过。这里用同形状的本地异常就够 ——
        要钉的是"消息为空时别丢掉类型"，与具体库无关
        （`httpx.ReadTimeout()` 的 `str()` 同样是空串，见 `_describe_exception` 的说明）。
        """
        from app.tasks.understand_tasks import _generate_type_group, build_question_plan

        class _SilentError(Exception):
            """`str()` 为空串的异常（`httpx.ReadTimeout()` 就是这个形状）"""

        class _Raising:
            turn_count = 0

            async def ask(self, _text: str) -> str:
                self.turn_count += 1
                raise _SilentError()

        batch = [{"content": "短卡正文只有十几个字。"}, {"content": "另一张短卡也只有十几个字。"}]
        plan = build_question_plan(batch, {"choice": 2}, {"easy": 2}, per_card=1)

        with caplog.at_level(logging.ERROR):
            group = await _generate_type_group(
                session=_Raising(),
                batch=batch,
                cards_text="x",
                question_type="choice",
                count=2,
                difficulty_quota={"easy": 2},
                plan=plan,
                note_id="n" * 8,
                batch_no=1,
                card_quota={1: 1, 2: 1},
                shared_counts={},
                repair_rounds=0,
            )

        assert group["error"], "失败必须留原因"
        assert group["error"].startswith("_SilentError"), group["error"]
        assert len(group["error"]) > len("_SilentError"), "只有类名不够：还要带上可读的那半"
        messages = [record.getMessage() for record in caplog.records if "生成失败" in record.getMessage()]
        assert messages, "失败必须有一行 ERROR 日志"
        assert "_SilentError" in messages[0], f"日志里只有消息就会是空串：{messages[0]!r}"

    def test_call_errors_land_in_the_task_ledger(self):
        """★ 失败调用的类型要有**账本**落点（失败批次不写行 ⇒ 行级账本里没有它）"""
        from app.tasks.understand_tasks import _build_task_ledger

        ledger = _build_task_ledger(
            note_id="n" * 8,
            prompt_version="6",
            quota_mode=True,
            batch_total=2,
            plan_summary=[],
            failed_batches=[1],
            questions_total=0,
            call_errors=[{"batch": 1, "question_type": "choice", "cards": 3, "span": "1–3", "error": "ReadTimeout: x"}],
        )
        assert ledger["call_errors"] == [
            {"batch": 1, "question_type": "choice", "cards": 3, "span": "1–3", "error": "ReadTimeout: x"}
        ]
        # 没有失败时不写这个键（老形状不变，读报表的人不会看到空列表）
        clean = _build_task_ledger(
            note_id="n" * 8,
            prompt_version="6",
            quota_mode=True,
            batch_total=1,
            plan_summary=[],
            failed_batches=[],
            questions_total=0,
        )
        assert "call_errors" not in clean


# ---------------------------------------------------------------------------
# 5. 影子题不进复习队列（列表 / 计数 / 状态表三条口径）
# ---------------------------------------------------------------------------


class TestShadowQuizzesStayInvisible:
    @pytest.mark.asyncio
    async def test_shadow_quiz_not_in_due_queue_nor_counts(self, test_db):
        from app.services import review_service, review_state_service

        uid, normal_id = await _shadow_vs_normal_fixture(test_db)

        async with test_db() as db:
            now = datetime.now(timezone.utc)
            items = await review_service._query_due_quizzes(db, uid, now, 50)
            stats = await review_service.get_review_stats(uid, db, daily_max=20)
            states = await review_state_service.list_due_states(db, uid, item_type=ITEM_TYPE_QUIZ)
            state_ids = [s.item_id for s in states]

        assert len(items) == 1, "影子题不能出现在到期列表里"
        assert items[0].is_shadow is False
        assert stats["due_count"] == 1, "到期计数必须与列表同口径"
        assert stats["total_quizzes"] == 1, "题库总数不该把影子题算进去"
        assert state_ids == [normal_id], "影子题的状态行也不进状态消费方（正式题的仍在）"

    @pytest.mark.asyncio
    async def test_shadow_quiz_hidden_from_due_endpoint(self, test_db):
        """HTTP 层：`/api/review/due` 只返回转正题"""
        from fastapi.testclient import TestClient

        from app.main import app

        client = TestClient(app)
        suffix = uuid.uuid4().hex[:8]
        resp = client.post(
            "/api/auth/register",
            json={
                "email": f"quizshadow+{suffix}@example.com",
                "username": f"qs{suffix}",
                "password": "QuizShadow123!",
            },
        )
        assert resp.status_code in (200, 201), resp.text
        token = resp.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        uid = client.get("/api/auth/me", headers=headers).json()["id"]

        await _seed_quiz_pair(test_db, uid)

        body = client.get("/api/review/due", headers=headers).json()
        questions = [item["question"] for item in body["items"]]
        assert questions == ["正式题"], f"影子题不得出现在 /api/review/due：{questions}"

        stats = client.get("/api/review/stats", headers=headers).json()
        assert stats["due_count"] == 1
        assert stats["total_quizzes"] == 1


async def _seed_quiz_pair(test_db, uid: str) -> None:
    """同一用户下一道正式题 + 一道影子题（都到期），用于 HTTP 层队列/计数断言

    `card_id` / `note_id` 都带真值，但**不是因为契约要求**：`DueQuizResponse.card_id`
    与 `DueQuizResponse.note_id` 自 2026-11-23 起都是 `Optional[str]`
    （`schemas/review.py`；库里 `quiz_items.card_id` / `note_id` 本来就可空，
    分别由"重跑理解置空"与 `ON DELETE SET NULL` 造出 NULL）。

    这里仍带真值是为了让本文件的断言只关于**影子过滤/计数**：
    NULL 那两条路径由 `tests/test_review_due_schema.py` 专门盯（含 HTTP 层 200 断言）。
    """
    nid = str(uuid.uuid4())
    cid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(Note(id=nid, user_id=uid, title="t", source_type=SourceType.pdf, status=NoteStatus.archived))
        await db.commit()
    async with test_db() as db:
        db.add(
            KnowledgeCard(
                id=cid,
                user_id=uid,
                note_id=nid,
                card_type=CardType.concept,
                title="阀门开闭",
                content="阀位指示器与管道平行表示开启。",
            )
        )
        await db.commit()
    async with test_db() as db:
        db.add(
            QuizItem(
                user_id=uid,
                note_id=nid,
                card_id=cid,
                question_type=QuestionType.choice,
                difficulty=DifficultyLevel.easy,
                question="正式题",
                answer="A",
                content_hash=quiz_content_hash("正式题", "A", QuestionType.choice),
                is_shadow=False,
            )
        )
        db.add(
            QuizItem(
                user_id=uid,
                note_id=nid,
                card_id=cid,
                question_type=QuestionType.choice,
                difficulty=DifficultyLevel.easy,
                question="影子题",
                answer="B",
                content_hash=quiz_content_hash("影子题", "B", QuestionType.choice),
                is_shadow=True,
            )
        )
        await db.commit()


async def _shadow_vs_normal_fixture(test_db) -> str:
    """一道正式题 + 一道影子题（同用户、同笔记、都已到期）+ 影子题的状态行"""
    uid = str(uuid.uuid4())
    nid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            User(
                id=uid,
                email=f"qs{uid[:8]}@example.com",
                username=f"u{uid[:8]}",
                hashed_password="x",
                is_active=True,
            )
        )
        await db.commit()

    normal_id = str(uuid.uuid4())
    shadow_id = str(uuid.uuid4())
    async with test_db() as db:
        db.add(Note(id=nid, user_id=uid, title="t", source_type=SourceType.pdf, status=NoteStatus.archived))
        db.add(
            QuizItem(
                id=normal_id,
                user_id=uid,
                note_id=nid,
                question_type=QuestionType.choice,
                difficulty=DifficultyLevel.easy,
                question="正式题",
                answer="A",
                is_shadow=False,
            )
        )
        db.add(
            QuizItem(
                id=shadow_id,
                user_id=uid,
                note_id=nid,
                question_type=QuestionType.choice,
                difficulty=DifficultyLevel.easy,
                question="影子题",
                answer="B",
                is_shadow=True,
            )
        )
        # 影子题**理论上**没有状态；`get_state(create_from_legacy=True)` 却能从
        # quiz_items 补建出来，所以要有一条真的影子状态来验证读路径确实排除它。
        db.add(
            ReviewState(
                user_id=uid,
                item_type=ITEM_TYPE_QUIZ,
                item_id=shadow_id,
                interval_days=1,
                repetition=0,
                easiness_factor=2.5,
                next_review_at=None,
                review_count=0,
                lapses=0,
            )
        )
        # 对照组：正式题的状态行（必须被读到，否则"排除影子"可能只是"全没读"）
        db.add(
            ReviewState(
                user_id=uid,
                item_type=ITEM_TYPE_QUIZ,
                item_id=normal_id,
                interval_days=3,
                repetition=1,
                easiness_factor=2.5,
                next_review_at=None,
                review_count=1,
                lapses=0,
            )
        )
        await db.commit()
    return uid, normal_id


# ---------------------------------------------------------------------------
# 附加：转正过程本身的计数与去重（便于运维读日志）
# ---------------------------------------------------------------------------


class TestPromotionBookkeeping:
    @pytest.mark.asyncio
    async def test_promote_counts_reported(self, test_db, monkeypatch):
        uid, nid, cid = await _seed_note(test_db)
        await _add_quiz(test_db, uid, nid, cid, "保持不变的问法", "答案甲")
        await _add_quiz(test_db, uid, nid, cid, "会被替换的问法", "答案乙")

        from app.services.shadow_promotion import promote_shadow_quizzes

        async with test_db() as db:
            db.add(
                QuizItem(
                    user_id=uid,
                    note_id=nid,
                    card_id=cid,
                    question_type=QuestionType.choice,
                    difficulty=DifficultyLevel.medium,
                    question="保持不变的问法",
                    answer="答案甲",
                    is_shadow=True,
                    content_hash=quiz_content_hash("保持不变的问法", "答案甲", QuestionType.choice),
                )
            )
            db.add(
                QuizItem(
                    user_id=uid,
                    note_id=nid,
                    card_id=cid,
                    question_type=QuestionType.choice,
                    difficulty=DifficultyLevel.medium,
                    question="全新的问法",
                    answer="答案丙",
                    is_shadow=True,
                    content_hash=quiz_content_hash("全新的问法", "答案丙", QuestionType.choice),
                )
            )
            await db.commit()

        async with test_db() as db:
            result = await promote_shadow_quizzes(db, nid)

        assert result == {"promoted": 1, "reused": 1, "old_deleted": 1, "kept": 1, "deduped": 0}

        async with test_db() as db:
            quizzes = (await db.execute(select(QuizItem).where(QuizItem.note_id == nid))).scalars().all()
            total = (await db.execute(select(func.count()).select_from(QuizItem))).scalar()
        assert total == 2, "转正后库里应只剩两道非影子题"
        assert all(q.is_shadow is False for q in quizzes)


# ---------------------------------------------------------------------------
# 任务级账本的前提：`task_runs.metadata` 的两条建表路径必须**逐列等价**
# ---------------------------------------------------------------------------
#
# 2026-11-23（AI 审计 §14.3 缺陷 3）：`shortfall` 此前只有逐行落点，任务表里
# 看不出任何"填不满"，所以给 `task_runs` 加了 `metadata` 列（JSON）。
#
# schema 有**两条路**，而本仓已经因它们不等价踩过坑（`quiz_items.is_shadow`：
# 老库 `NOT NULL DEFAULT 0` / 全新库 `NOT NULL` 无默认 ⇒ 同一条裸 INSERT 在
# 开发库炸 IntegrityError、在生产库成功）：
#
#   全新库  ── `create_all` 按 ORM 建表（新机器 / 开发库 / 每个测试库）
#   老库    ── `_migrate_sqlite` 用 `ALTER TABLE ... ADD COLUMN` 补列（真库）
#
# 所以这里不比"某条路能跑"，而是**逐列比** `PRAGMA table_info` 的
# `(type, notnull, dflt_value)`，再各做一次**绕过 ORM 的裸 INSERT**（故意不写
# `metadata`），断言两边都成功、都填 NULL。


def _task_runs_db_url(path: Path) -> str:
    return f"sqlite+aiosqlite:///{path.as_posix()}"


async def _build_task_runs_schema(path: Path, *, then_migrate: bool) -> None:
    """建库：`create_all` 建全量 schema，可选地"退回本列之前"再跑补列迁移"""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    import app.models  # noqa: F401 — 注册全部表定义（Base.metadata 只含已导入的模型）
    from app.database import Base, _migrate_sqlite

    def _drop_metadata_column(sync_conn) -> None:
        sync_conn.execute(text('ALTER TABLE task_runs DROP COLUMN "metadata"'))

    engine = create_async_engine(_task_runs_db_url(path))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            if then_migrate:
                await conn.run_sync(_drop_metadata_column)
                # ⚠️ 生产启动路径用的是同一个函数（`init_db()` → `_migrate_sqlite`）。
                # 自己另写一份 ALTER 就等于测"我的副本"而不是"会跑的那份代码"。
                await _migrate_sqlite(conn)
                # 幂等：第二次再跑一遍，什么都不该发生（也不该抛）
                await _migrate_sqlite(conn)
    finally:
        await engine.dispose()


def _task_runs_table_info(path: Path) -> dict[str, dict]:
    """`{列名: {"type", "notnull", "dflt"}}` —— 与 `PRAGMA table_info` 一一对应"""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return {
            row[1]: {"type": row[2], "notnull": int(row[3]), "dflt": row[4]}
            for row in con.execute('PRAGMA table_info("task_runs")')
        }
    finally:
        con.close()


def _bare_task_run_insert(path: Path) -> object:
    """绕过 ORM 的裸 INSERT（**故意不写** `metadata`），返回落库后的值"""
    con = sqlite3.connect(str(path))
    try:
        con.execute(
            "INSERT INTO task_runs "
            "(id, task_id, task_name, status, progress, stage, attempt, max_attempts) "
            "VALUES ('t1', 'celery-1', 'app.tasks.understand_tasks.generate_questions_task', "
            "'running', 0.0, '正在出题', 1, 3)"
        )
        con.commit()
        return con.execute("SELECT metadata FROM task_runs WHERE id = 't1'").fetchone()[0]
    finally:
        con.close()


def test_task_runs_metadata_column_is_equivalent_on_both_schema_paths():
    """★ 两条路建出来的 `task_runs.metadata` 必须**逐列**等价（类型/可空/默认值）"""
    with tempfile.TemporaryDirectory() as tmp:
        fresh = Path(tmp) / "fresh.db"
        old = Path(tmp) / "old.db"
        asyncio.run(_build_task_runs_schema(fresh, then_migrate=False))
        asyncio.run(_build_task_runs_schema(old, then_migrate=True))

        fresh_cols = _task_runs_table_info(fresh)
        old_cols = _task_runs_table_info(old)

        # 反空转：老库那一列确实是**被迁移补回来**的（否则两个库一样，比了个寂寞）
        assert "metadata" in fresh_cols, "全新库里都没有 metadata 列 —— 样本有问题"
        assert "metadata" in old_cols, "`_migrate_sqlite` 没把 task_runs.metadata 补回来"
        assert set(fresh_cols) == set(old_cols), (
            f"列集合不等价：只在全新库 {sorted(set(fresh_cols) - set(old_cols))}，"
            f"只在迁移后 {sorted(set(old_cols) - set(fresh_cols))}"
        )
        diff = {name: (fresh_cols[name], old_cols[name]) for name in old_cols if fresh_cols[name] != old_cols[name]}
        assert not diff, f"两条路径不等价（全新库 vs ALTER 补列）：{diff}"

        # 逐列对齐的判据：JSON 类型（不是 TEXT）、可空、无默认值
        assert fresh_cols["metadata"] == {"type": "JSON", "notnull": 0, "dflt": None}, fresh_cols["metadata"]

        # 用户可见形态：不写 metadata 的裸 INSERT 在两条路上都必须成功，且值为 NULL
        assert _bare_task_run_insert(fresh) is None
        assert _bare_task_run_insert(old) is None
