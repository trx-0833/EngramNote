# -*- coding: utf-8 -*-
"""B2：出题配额进代码（2026-11 AI 审计 P0-2 / §6.3-B2）

## 这一组盯的是什么

改造前"按比例出题"**只是提示词里的一句话**，没有任何代码保证它发生：真库 3632 道题
**100% 是 choice**、easy 78%、hard 0.5%。A3′ 三版对比的报告自己承认"真正的修法要能让
模型按指定比例出题，而不是靠提示词里加一句『按比例分布』"。

B2 做三件事（本文件逐条验收）：

| # | 做的事 | 对应用例 |
|---|---|---|
| 1 | **题单（plan）是权威**：`{题型:道数}` × `{难度:道数}` × 每卡上限，按题型分组调用 | `TestPlanIsAuthoritative` |
| 2 | **校验即修复**：比对 plan / actual，缺 k 道就带"已出题干"再问，最多 N 轮 | `TestRepairLoop` |
| 3 | **难度按卡封顶**：`len<120` ⇒ 封 medium + `shortfall.reason`；`hard` 还要 `hops≥3` | `TestDifficultyCeiling` |
| 4 | **落库带 plan/actual/shortfall**（用已有的 `metadata` JSON 列，不加列） | `TestMetadataCarriesThePlan` |
| 5 | **卡维度配额**（审计甲 A-02）：题单回答"第 k 张卡该拿到哪几道题"，每卡上限跨题型组共享，覆盖保证 + 缺口留痕 | `TestCardQuota` |

## A-02（P0，2026-11-22 审计甲）为什么单列一节

`per_card_count` 曾经是 `_generate_type_group` 的**局部变量**，而三个题型各建一个会话
⇒ 每个组都从 0 开始数。实测（审计 §5.1 的探针，本文件 `TestCardQuota` 是它的回归）：

| 情形 | 改造前 | 改造后 |
|---|---|---|
| 5 卡 × 每卡 1 道 × 2:1:1 | `{卡1:3, 卡2:1, 卡3:1, 卡4:0, 卡5:0}` | 每张卡恰好 1 道 |
| 30 卡 × 每卡 1 道 | 30 道题只落在 **15 张卡**上（8 张超上限） | 每张卡恰好 1 道 |
| 5 卡 × 每卡 2 道 | `{卡1:3, 卡2:3, 卡3:2, 卡4:1, 卡5:1}` | 每张卡恰好 2 道 |

而 v4 提示词明写"每个知识点最多 1 道"（`prompts.py:1310`、`:1148-1151`）——
承诺在提示词里，执行却不在代码里，这就是 A-02 的全部。

## 为什么"只做配额"不行（这条决定 B2 必须与 B4 同批）

真库实测：`<30 字` 的卡 hard **0/1130**、`≥120 字` **4.2%（17 倍）**。
所以短卡上硬配 hard，模型只会把标签题**标成** hard —— 假难度一旦进 FSRS 的调度
就不可纠正（`D` 是后验量，不是自报标签）。反过来只改卡片不动配额，题型仍 100% choice。
本文件第 3 条（难度封顶）就是"只做配额"的反面证据。

## 替身怎么造

`_FakePlanSession` 从**系统提示词**里解析本次要求的「题型 × 道数」与「难度配额」，
像真模型那样照着配比产出 —— 这样"按题型分组调用"这件事本身也被测到了
（分组错了 ⇒ 解析出来的题型就错了）。用**全局计数器**模拟轮次，可以精确断言
"第 1 轮只给 choice ⇒ 第 2 轮补上 fill_blank"。
"""

from __future__ import annotations

import json
import re
import uuid
from collections import Counter
from typing import Dict, List, Optional, Tuple

import pytest
from sqlalchemy import select

from app.models.knowledge_card import CardCategory, CardType, KnowledgeCard
from app.models.note import Note, NoteStatus, SourceType
from app.models.quiz_item import QuizItem
from app.models.user import User
from app.services.llm.structured import HARD_MIN_CONTENT_CHARS, HARD_SHORTAGE_REASON, HOPS_SHORTAGE_REASON
from app.tasks.understand_tasks import (
    CARD_UNCOVERED_REASON,
    CHUNK_HARD_SUPPLY_REASON,
    DEFAULT_DIFFICULTY_MIX,
    DEFAULT_QUESTION_TYPE_MIX,
    MAX_PLAN_REPAIR_ROUNDS,
    QuestionPlan,
    _allocate_card_slots,
    _allocate_difficulty_by_group,
    _allocate_quota,
    _build_cards_text,
    _chunk_card_numbers,
    _generate_type_group,
    _group_rounding_deltas,
    _plan_chunked_calls,
    _quiz_max_cards_per_call,
    build_question_plan,
)

# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


def _short_content(i: int) -> str:
    """< 120 字的"标签型"卡片（真库 P50 是 39 字 —— 这才是常态）"""
    return f"第 {i} 条运行规定：设备投运前应核对保护压板位置，确认无异常后送电。"


def _thick_content(i: int) -> str:
    """>= 120 字的卡片（hard 的供给前提）"""
    return (
        f"第 {i} 条运行规定：设备投运前应核对保护压板位置与定值单一致，"
        "确认直流母线电压在额定值 ±10% 以内、充电装置运行正常、蓄电池组端电压无异常；"
        "随后按顺序投入整流模块、合上直流馈线开关，并监视 10 分钟内无接地告警与电压跌落；"
        "若出现母线电压低于整定值，应立即切至备用充电装置并记录当时的负荷电流与告警内容。"
    )


async def _seed(test_db, *, contents: List[str], category: CardCategory = CardCategory.regular) -> tuple:
    uid = str(uuid.uuid4())
    nid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            User(
                id=uid,
                email=f"quota{uid[:8]}@example.com",
                username=f"q{uid[:8]}",
                hashed_password="x",
                is_active=True,
            )
        )
        await db.commit()
    async with test_db() as db:
        db.add(
            Note(id=nid, user_id=uid, title="直流系统运行规程", source_type=SourceType.pdf, status=NoteStatus.archived)
        )
        await db.commit()
    async with test_db() as db:
        for i, content in enumerate(contents, start=1):
            db.add(
                KnowledgeCard(
                    id=str(uuid.uuid4()),
                    user_id=uid,
                    note_id=nid,
                    card_type=CardType.concept,
                    card_category=category,
                    title=f"运行规定 {i}",
                    content=content,
                    content_hash=f"hash{i}-{nid[:6]}",
                )
            )
        await db.commit()
    return uid, nid


# ---------------------------------------------------------------------------
# 替身：从系统提示词解析配比，照着产出
# ---------------------------------------------------------------------------


_TYPE_RE = re.compile(r"-\s*(choice|fill_blank|short_answer)\s*[×x]\s*(\d+)")
_DIFF_RE = re.compile(r"-\s*(easy|medium|hard)\s*[×x]\s*(\d+)")


class _FakePlanSession:
    """按系统提示词里的配比产出题目；`responder` 可以改写某一轮的行为

    ## `call_seq`：让**不同会话**产出不同题干（2026-11-23 拆批之后必需）

    替身此前只按 `(题型, 轮次, 第几题)` 编号题干，于是同一题型的**第 2 次调用**
    会逐字重出第 1 次的那几道题。改造前"一个组 = 一次调用"，这个缺陷不会被触发；
    拆批之后一个组会调多次，而代码侧的去重键是**内容哈希且跨子批共享**
    （见 `_generate_type_group` 的 `seen`）⇒ 第 2..N 个子批的题会被当成重复题丢掉，
    用例就会看到"30 张卡只出了 24 道"，而真模型不会对不同卡片说同一句话。
    """

    def __init__(self, system_prompt: str, responder=None, call_seq: int = 0):
        self._system = system_prompt
        self._responder = responder
        self.call_seq = call_seq
        self.turn_count = 0
        self.asked: List[str] = []
        match = _TYPE_RE.search(system_prompt)
        self.question_type = match.group(1) if match else "choice"
        self.count = int(match.group(2)) if match else 1
        self.difficulty_quota = {m.group(1): int(m.group(2)) for m in _DIFF_RE.finditer(system_prompt)}

    def _difficulty_sequence(self) -> List[str]:
        seq: List[str] = []
        for level in ("easy", "medium", "hard"):
            seq.extend([level] * self.difficulty_quota.get(level, 0))
        while len(seq) < self.count:
            seq.append("medium")
        return seq[: self.count]

    def _payload(self, round_index: int) -> str:
        seq = self._difficulty_sequence()
        items = []
        for i in range(self.count):
            level = seq[i]
            items.append(
                {
                    "card_index": i + 1,
                    "tested_point": "设备投运前应核对保护压板位置",
                    "question_type": self.question_type,
                    "difficulty_features": {
                        "answer_in_source": level != "hard",
                        "hops": 3 if level == "hard" else 1,
                        "needs_outside_knowledge": False,
                    },
                    "difficulty": level,
                    "question": (
                        f"[{self.question_type}/c{self.call_seq}/{round_index}] 第 {i + 1} 题的题干足够长吗？"
                    ),
                    "answer": f"答案{i + 1}",
                    "options": (["A.甲", "B.乙", "C.丙", "D.丁"] if self.question_type == "choice" else []),
                    "option_error_types": (
                        ["correct", "概念混淆", "条件错配"] if self.question_type == "choice" else []
                    ),
                    "explanation": "解析",
                    "self_check": {
                        "single_point": True,
                        "no_absolute_words": True,
                        "options_parallel": True,
                        "no_all_none_of_above": True,
                        "distractors_same_category": True,
                    },
                }
            )
        return json.dumps({"questions": items, "shortfall": []}, ensure_ascii=False)

    async def ask(self, text: str) -> str:
        round_index = self.turn_count
        self.turn_count += 1
        self.asked.append(text)
        if self._responder is not None:
            payload = self._responder(self, round_index)
            if payload is not None:
                return payload
        return self._payload(round_index)


class _PlanAwareFactory:
    """`create_question_session` 的替身：会话共享一个"轮次账本"

    ⚠️ 必须共享轮次：B2 的实现是"每个批次 × 每个题型各建一个会话"，
    若每个会话各自从第 0 轮开始，就无法表达"第 1 轮只给 choice、第 2 轮补上"。
    """

    def __init__(self, responder=None):
        self.responder = responder
        self.sessions: List[_FakePlanSession] = []
        self.rounds: Dict[str, int] = {}
        #: 第几次 `create_question_session`（拆批之后一个组会有多次；见 `_FakePlanSession`）
        self.call_seq = 0

    def create(self, **kwargs) -> _FakePlanSession:
        from app.services.llm.prompts import question_session_prompt

        system_prompt = question_session_prompt(
            question_types=kwargs.get("question_types"),
            difficulty_mix=kwargs.get("difficulty_mix"),
            per_card=kwargs.get("per_card"),
            version=kwargs.get("prompt_version"),
        )
        self.call_seq += 1
        session = _FakePlanSession(system_prompt, self._shared_request, call_seq=self.call_seq)
        self.sessions.append(session)
        return session

    def _shared_request(self, session: _FakePlanSession, round_index: int) -> Optional[str]:
        # 轮次按"题型"记账（同一题型的第 1 次、第 2 次…）
        seen = self.rounds.get(session.question_type, 0)
        self.rounds[session.question_type] = seen + 1
        if self.responder is None:
            return None
        return self.responder(session, seen)


def _patch(monkeypatch, responder=None) -> _PlanAwareFactory:
    """把 `LLMService.create_question_session` 换成"按题型产出"的替身

    ⚠️ 必须用**函数**去 patch（不能用可调用对象）：类的属性若是普通对象，
    属性查询不会做描述符绑定 ⇒ `llm_service.create_question_session(...)`
    不会把 `self` 传进来，替身第一次调用就 `TypeError`（本文件实测踩过）。
    """
    from app.services.llm_service import LLMService

    factory = _PlanAwareFactory(responder)

    def _create(_self, **kwargs):
        return factory.create(**kwargs)

    monkeypatch.setattr(LLMService, "create_question_session", _create)
    return factory


async def _run(
    note_id: str,
    *,
    version: str = "6",
    target_categories=None,
    target_difficulty=None,
    task_id: Optional[str] = None,
):
    from app.tasks.understand_tasks import _generate_questions

    await _generate_questions(
        note_id,
        target_categories=target_categories,
        target_difficulty=target_difficulty,
        question_prompt_version=version,
        task_id=task_id,
    )


async def _rows(test_db, nid: str) -> List[QuizItem]:
    async with test_db() as db:
        return list((await db.execute(select(QuizItem).where(QuizItem.note_id == nid))).scalars().all())


# ---------------------------------------------------------------------------
# 0. 题单算法本身（确定性是可复现的前提）
# ---------------------------------------------------------------------------


class TestPlanAllocation:
    def test_allocation_sums_to_total_exactly(self):
        """★ 最大余数法：总和**必须**等于 total（否则"计划 vs 实际"本身就在漂）"""
        cases = [
            ({"choice": 2, "fill_blank": 1, "short_answer": 1}, 8),
            ({"choice": 2, "fill_blank": 2, "short_answer": 1}, 5),
            ({"choice": 3, "fill_blank": 1, "short_answer": 1}, 7),
            ({"choice": 2}, 3),
        ]
        for mix, total in cases:
            quota = _allocate_quota(mix, total)
            assert sum(quota.values()) == total, f"{mix} × {total} ⇒ {quota}"
            assert all(v > 0 for v in quota.values())

    def test_allocation_is_deterministic(self):
        """同一输入两次必须得到同一份题单（否则验收指标是随机数）"""
        mix = {"choice": 2, "fill_blank": 1, "short_answer": 1}
        assert _allocate_quota(mix, 29) == _allocate_quota(mix, 29)

    def test_empty_plan_stays_empty(self):
        assert _allocate_quota({}, 10) == {}
        assert _allocate_quota({"choice": 0}, 10) == {}
        assert _allocate_quota({"choice": 2}, 0) == {}

    def test_plan_caps_hard_by_card_supply(self):
        """★ 难度按卡封顶：没有 ≥120 字的卡 ⇒ hard 配额必须归零

        依据：真库 `<30 字` 的卡 hard 产出率 **0/1130**（供给为 0）。
        在供给为 0 的格子上请求 hard，只会得到"短卡上硬凑的 hard"。
        """
        batch = [{"content": _short_content(i)} for i in range(1, 5)]
        plan = build_question_plan(batch, DEFAULT_QUESTION_TYPE_MIX, DEFAULT_DIFFICULTY_MIX, per_card=1)
        assert plan.hard_requested > 0, "默认配比里本来就有 hard"
        assert plan.hard_cap == 0
        assert plan.effective_difficulties.get("hard", 0) == 0
        # 溢出量并入 medium，而不是凭空消失
        assert sum(plan.effective_difficulties.values()) == plan.total

    def test_plan_allows_hard_when_cards_are_thick(self):
        batch = [{"content": _thick_content(i)} for i in range(1, 5)]
        plan = build_question_plan(batch, DEFAULT_QUESTION_TYPE_MIX, DEFAULT_DIFFICULTY_MIX, per_card=1)
        assert plan.hard_cap == 4
        assert plan.effective_difficulties.get("hard", 0) == plan.hard_requested


# ---------------------------------------------------------------------------
# 1. 用例①：plan 声明 {choice:2, fill_blank:2, short_answer:1} ⇒ 实际与 plan 一致
# ---------------------------------------------------------------------------


class TestPlanIsAuthoritative:
    @pytest.mark.asyncio
    async def test_actual_matches_declared_type_plan(self, test_db, monkeypatch):
        """★ 用例①：题单是权威 —— 实际产出与 plan **逐格**一致

        真库现状是 100% choice（3632/3632）。这条用例证明"配比"从此是**代码保证**的，
        不再是提示词里的一句请求。
        """
        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 6)])
        factory = _patch(monkeypatch)

        await _run(nid, version="6", target_categories=["blind_spot"])

        rows = await _rows(test_db, nid)
        actual: Dict[str, int] = {}
        for row in rows:
            actual[row.question_type.value] = actual.get(row.question_type.value, 0) + 1
        # 5 张卡 × 每卡 1 道 = 5 道；默认题型配比 2:1:1 ⇒ choice 3 / fill 1 / short 1
        plan = build_question_plan(
            [{"content": _short_content(i)} for i in range(1, 6)],
            DEFAULT_QUESTION_TYPE_MIX,
            DEFAULT_DIFFICULTY_MIX,
            per_card=1,
        )
        assert actual == plan.types, f"实际 {actual} 与题单 {plan.types} 不一致"
        assert sum(actual.values()) == plan.total
        # 三种题型都必须真的出现（只有 choice 就等于没修）
        assert set(actual) == {"choice", "fill_blank", "short_answer"}
        # 分组调用真的按题型分了（每个会话的系统提示词只带一个题型）
        assert {s.question_type for s in factory.sessions} == {"choice", "fill_blank", "short_answer"}

    @pytest.mark.asyncio
    async def test_declared_explicit_mix_is_respected(self, test_db, monkeypatch):
        """显式声明 `{choice:2, fill_blank:2, short_answer:1}` ⇒ 按声明产出"""
        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 6)])
        _patch(monkeypatch)
        from app.tasks.understand_tasks import _generate_questions

        # 直接调用内部函数并显式给配比（`_question_plan_for` 只认 target_categories，
        # 这里绕过它验证"题单跟着配比走"这一层）
        import app.tasks.understand_tasks as tasks

        original = tasks._question_plan_for
        tasks._question_plan_for = lambda *_a, **_k: (
            {"choice": 2, "fill_blank": 2, "short_answer": 1},
            dict(DEFAULT_DIFFICULTY_MIX),
        )
        try:
            await _generate_questions(nid, question_prompt_version="6")
        finally:
            tasks._question_plan_for = original

        rows = await _rows(test_db, nid)
        actual: Dict[str, int] = {}
        for row in rows:
            actual[row.question_type.value] = actual.get(row.question_type.value, 0) + 1
        assert actual == {"choice": 2, "fill_blank": 2, "short_answer": 1}, actual


# ---------------------------------------------------------------------------
# 2. 用例②：模型只给 choice ⇒ 触发重问，第二轮补上
# ---------------------------------------------------------------------------


class TestRepairLoop:
    @pytest.mark.asyncio
    async def test_wrong_type_triggers_repair_round(self, test_db, monkeypatch):
        """★ 用例②：模型只给 choice ⇒ **触发重问**，第二轮补上 fill_blank

        这是 B2 第 2 条"校验即修复"的核心：`validate_items` 原来只
        `logger.warning` 就完了，于是"模型没做到"永远不会被纠正。
        """

        def responder(session: _FakePlanSession, round_index: int) -> Optional[str]:
            if session.question_type == "fill_blank" and round_index == 0:
                # 第 1 轮"只会四选一"：题型全写成 choice（这正是真库的病症）
                payload = json.loads(session._payload(round_index))
                for item in payload["questions"]:
                    item["question_type"] = "choice"
                return json.dumps(payload, ensure_ascii=False)
            return None

        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 5)])
        factory = _patch(monkeypatch, responder)

        await _run(nid, version="6", target_categories=["blind_spot"])

        rows = await _rows(test_db, nid)
        types = [row.question_type.value for row in rows]
        assert "fill_blank" in types, f"重问之后仍然没有填空题：{types}"
        # 真的重问了：fill_blank 那个会话被问了 2 次以上
        fill_sessions = [s for s in factory.sessions if s.question_type == "fill_blank"]
        assert fill_sessions and max(s.turn_count for s in fill_sessions) >= 2
        # 重问时**带上了已出题干**（否则模型会重出同一批题）
        repair_texts = [text for s in fill_sessions for text in s.asked[1:]]
        assert repair_texts, "没有发出重问请求"
        assert any("已经出过的题干" in text or "不要重复" in text for text in repair_texts)
        # 轮数上限被遵守（初次 + MAX_PLAN_REPAIR_ROUNDS）
        assert max(s.turn_count for s in fill_sessions) <= MAX_PLAN_REPAIR_ROUNDS + 1

    @pytest.mark.asyncio
    async def test_unfillable_plan_records_shortfall_instead_of_padding(self, test_db, monkeypatch):
        """★ 填不满 ⇒ 写 `shortfall`，**禁止硬凑**（v3 失败的直接原因）"""

        def responder(session: _FakePlanSession, round_index: int) -> Optional[str]:
            if session.question_type == "short_answer":
                return json.dumps({"questions": [], "shortfall": [{"card_index": 1, "reason": "卡片信息量不足"}]})
            return None

        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 5)])
        _patch(monkeypatch, responder)

        await _run(nid, version="6", target_categories=["blind_spot"])

        rows = await _rows(test_db, nid)
        assert all(row.question_type.value != "short_answer" for row in rows), "模型没给简答题，库里就不该有"
        meta = rows[0].metadata_ or {}
        shortfall = meta.get("shortfall") or []
        assert any(entry.get("question_type") == "short_answer" for entry in shortfall), shortfall
        assert all("reason" in entry for entry in shortfall), "每条 shortfall 都要说明原因"


# ---------------------------------------------------------------------------
# 3. 用例③④：难度按卡封顶
# ---------------------------------------------------------------------------


class TestDifficultyCeiling:
    @pytest.mark.asyncio
    async def test_short_card_never_yields_hard_and_says_why(self, test_db, monkeypatch):
        """★ 用例③：`<120 字` 的卡 ⇒ 不产出 hard，且 `shortfall.reason` 命中"信息量不足"

        真库实测：`<30 字` 的卡 hard **0/1130**。配额若照旧请求 hard，
        只会把标签题标成 hard —— 那就是假难度。
        """
        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 3)])
        _patch(monkeypatch)

        await _run(nid, version="6", target_categories=["blind_spot"], target_difficulty="hard")

        rows = await _rows(test_db, nid)
        assert rows, "应当仍然出题（只是不允许 hard）"
        assert all(row.difficulty.value != "hard" for row in rows), (
            "短卡产出了 hard —— 这是假难度（会污染 FSRS 的 D 标定）"
        )
        shortfall = (rows[0].metadata_ or {}).get("shortfall") or []
        assert any(HARD_SHORTAGE_REASON in str(entry.get("reason") or "") for entry in shortfall), shortfall
        # 每个题的 metadata 都能回答"这张卡最多能支撑到哪一档"
        assert all(row.metadata_.get("difficulty_ceiling") == "medium" for row in rows)

    @pytest.mark.asyncio
    async def test_thick_card_without_hops_is_still_not_hard(self, test_db, monkeypatch):
        """★ 用例④：`len≥120` 但 `hops<3` ⇒ **仍然不产出 hard**

        "厚"是必要条件不是充分条件：真库 ≥120 字的卡也只有 4.2% 是 hard。
        """

        def responder(session: _FakePlanSession, round_index: int) -> Optional[str]:
            payload = json.loads(session._payload(round_index))
            for item in payload["questions"]:
                # 硬把难度写成 hard，但特征说只有 1 跳（模型自评与特征矛盾）
                item["difficulty"] = "hard"
                item["difficulty_features"] = {
                    "answer_in_source": True,
                    "hops": 1,
                    "needs_outside_knowledge": False,
                }
            return json.dumps(payload, ensure_ascii=False)

        _uid, nid = await _seed(test_db, contents=[_thick_content(1), _thick_content(2)])
        _patch(monkeypatch, responder)

        await _run(nid, version="6", target_categories=["blind_spot"], target_difficulty="hard")

        rows = await _rows(test_db, nid)
        assert all(row.difficulty.value != "hard" for row in rows), "hops<3 却产出了 hard"
        metas = [row.metadata_ or {} for row in rows]
        assert all(meta.get("difficulty_capped_from") == "hard" for meta in metas if meta.get("difficulty_capped_from"))
        shortfall = [entry for meta in metas for entry in (meta.get("shortfall") or [])]
        assert any(
            HOPS_SHORTAGE_REASON in str(entry.get("reason") or "")
            or HARD_SHORTAGE_REASON in str(entry.get("reason") or "")
            for entry in shortfall
        ), shortfall

    @pytest.mark.asyncio
    async def test_thick_card_with_three_hops_can_be_hard(self, test_db, monkeypatch):
        """反向约束：`len≥120` **且** `hops≥3` 时 hard 必须真的能落地

        没有这一条，"不产出 hard"可能只是"永远产不出 hard"（那同样是坏结果：
        B2 的目标是让 hard 的**供给**被看见，而不是把它永久封死）。
        """
        _uid, nid = await _seed(test_db, contents=[_thick_content(1), _thick_content(2)])
        _patch(monkeypatch)

        await _run(nid, version="6", target_categories=["blind_spot"], target_difficulty="hard")

        rows = await _rows(test_db, nid)
        assert any(row.difficulty.value == "hard" for row in rows), (
            f"厚卡 + hard 配比却没出一道 hard：{[r.difficulty.value for r in rows]}"
        )


# ---------------------------------------------------------------------------
# 4. 用例⑦：metadata 里 plan / actual / shortfall 三键都在
# ---------------------------------------------------------------------------


class TestMetadataCarriesThePlan:
    @pytest.mark.asyncio
    async def test_metadata_has_plan_actual_shortfall(self, test_db, monkeypatch):
        """★ 用例⑦：`quiz_items.metadata` 必须能回答"计划几个 hard"

        改造前 `quiz_items` **没有任何字段**能回答这件事（审计 §6.3-B2 第 3 条）。
        加列不在本轮范围，所以用已有的 `metadata` JSON 列存
        `{"plan": …, "actual": …, "shortfall": […]}`。
        """
        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 4)])
        _patch(monkeypatch)

        await _run(nid, version="6")

        rows = await _rows(test_db, nid)
        assert rows
        for row in rows:
            meta = row.metadata_ or {}
            assert set(meta) >= {"plan", "actual", "shortfall"}, meta
            assert meta["plan"]["question_types"], "plan 里必须有题型配额"
            assert meta["plan"]["difficulty_mix"], "plan 里必须有难度配额"
            # D2 的契约：`plan`/`actual` 只能有配额维度（夹带整数会让它判 `na`）
            assert set(meta["plan"]) == {"question_types", "difficulty_mix"}
            assert set(meta["actual"]) == {"question_types", "difficulty_mix"}
            # 供给上限必须可复算
            assert {"hard_requested", "hard_cap", "per_card"} <= set(meta["plan_meta"])
            assert isinstance(meta["shortfall"], list)
            # 每条 shortfall 都要能区分"模型说的"与"代码算的"
            assert all(entry.get("source") in {"model", "code"} for entry in meta["shortfall"]), meta["shortfall"]

    @pytest.mark.asyncio
    async def test_v1_rows_do_not_claim_a_plan(self, test_db, monkeypatch):
        """v1（默认版）不跑配额 ⇒ metadata 里**不许**出现三元组

        为什么不是"写一个空三元组"：D2 的 `quiz_plan_vs_actual` 会把
        「有 `plan` 但计划为空」读成"计划 0 道、实得 N 道 ⇒ 差额没解释"，
        于是一批**本来就没计划**的 v1 行会集体假红。诚实做法是不写这三键
        （检查会如实报"账本还不存在"）。
        """
        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 3)])

        from app.services.llm_service import LLMService

        class _Legacy:
            def __init__(self):
                self.turn_count = 0

            async def ask(self, _text):
                self.turn_count += 1
                return json.dumps(
                    {
                        "questions": [
                            {
                                "card_index": 1,
                                "question_type": "choice",
                                "difficulty": "easy",
                                "question": "v1 的题干可以短一些吗？",
                                "answer": "A",
                                "options": ["A.甲", "B.乙", "C.丙", "D.丁"],
                                "explanation": "",
                            }
                        ]
                    },
                    ensure_ascii=False,
                )

        monkeypatch.setattr(LLMService, "create_question_session", lambda _self, **_k: _Legacy())

        await _run(nid, version="1")  # v1 ⇒ 配额机制关闭

        rows = await _rows(test_db, nid)
        assert rows
        meta = rows[0].metadata_ or {}
        assert not ({"plan", "actual", "shortfall"} & set(meta)), (
            f"v1 路径不该写三元组（会被验收器读成「计划 0 实得 N」）：{sorted(meta)}"
        )
        # 逐题的事实仍然要留（它们与配额无关）
        assert meta.get("batch") == 1
        assert "difficulty_ceiling" in meta


# ---------------------------------------------------------------------------
# 5. F-W2-2：账本要能记到"这一次用的是哪一版"
# ---------------------------------------------------------------------------


class TestLedgerVersion:
    @pytest.mark.asyncio
    async def test_prompt_version_is_declared_to_the_ledger_context(self, test_db, monkeypatch):
        """★ `llm_context(prompt_version=…)` 必须把**实际版本**声明进作用域

        为什么需要它：`ConversationSession` 只透传 `scene`，网关按
        `prompt_version_for_scene("generate_questions")` 反查 ⇒ 恒为登记默认版 "1"。
        A3′ 用 `"4"/"5"/"6"` 跑出来的调用在账本上全写 "1"，成本与质量都无法按版本归因。
        """
        from app.services.llm_accounting_service import current_context

        _uid, nid = await _seed(test_db, contents=[_short_content(1)])
        seen: List[Optional[str]] = []

        def responder(session: _FakePlanSession, round_index: int) -> Optional[str]:
            seen.append(current_context().prompt_version)
            return None

        _patch(monkeypatch, responder)

        await _run(nid, version="6")

        assert seen, "没有发生任何 LLM 调用"
        assert set(seen) == {"6"}, f"账本里记的是 {set(seen)}，应当是实际用的那一版"


# ---------------------------------------------------------------------------
# 6. A-02：卡维度配额 —— 题单要回答"第 k 张卡该拿到哪几道题"
# ---------------------------------------------------------------------------
#
# 审计甲 §2 A-02（P0）：`per_card_count` 只是 `_generate_type_group` 的局部变量，
# 而三个题型各建一个会话 ⇒ 每组都从 0 开始数。实测 30 卡批次：
# `{1:3,2:3,…,7:3,8:2,9..15:1}` —— 30 道题只落在 15 张卡上、8 张超上限、15 张 0 道。
#
# 下面 6 组断言分别钉住：题单的卡维度、30 卡/5 卡的覆盖、per_card 的额度、
# 覆盖补齐（含"补不上要留痕"）、**断死常量**（防半自证）、单卡超上限拒收。


def _per_card_counts(rows: List[QuizItem]) -> Dict[str, int]:
    """每张卡拿到几道题（按 `card_id` 数）"""
    return dict(Counter(row.card_id for row in rows))


class _SlotStubSession:
    """把本组全部题目挂在**同一张卡**上的桩会话（"单卡吃掉额度"的形态）"""

    def __init__(self, count: int, card_index: int = 1):
        self.count = count
        self.card_index = card_index
        self.turn_count = 0

    async def ask(self, _text: str) -> str:
        self.turn_count += 1
        items = [
            {
                "card_index": self.card_index,
                "question_type": "choice",
                "difficulty": "easy",
                "difficulty_features": {
                    "answer_in_source": True,
                    "hops": 1,
                    "needs_outside_knowledge": False,
                },
                "question": f"第 {i + 1} 道题的题干够长吗？",
                "answer": "A",
                "options": ["A.甲", "B.乙", "C.丙", "D.丁"],
                "option_error_types": ["correct", "概念混淆", "条件错配"],
                "tested_point": "设备投运前应核对保护压板位置",
            }
            for i in range(self.count)
        ]
        return json.dumps({"questions": items, "shortfall": []}, ensure_ascii=False)


def _bare_batch(size: int) -> List[dict]:
    """`_generate_type_group` 只需要 `content`（其余字段由 DB 侧提供）"""
    return [{"content": _short_content(i)} for i in range(1, size + 1)]


class TestCardSlotsInPlan:
    """题单本身：`card_slots` 是不是真的回答了"第 k 张卡拿到几道题"""

    def test_every_card_gets_exactly_per_card_slots(self):
        """★ 行和 == per_card、列和 == 题型配额（覆盖是**构造保证**，不靠模型）"""
        for card_count, per_card in ((5, 1), (30, 1), (5, 2), (7, 2), (30, 3)):
            types = _allocate_quota(DEFAULT_QUESTION_TYPE_MIX, card_count * per_card)
            slots = _allocate_card_slots(card_count, per_card, types)
            assert len(slots) == card_count
            assert all(sum(v.values()) == per_card for v in slots.values()), (
                f"{card_count} 卡 × {per_card}：槽位行和不是 {per_card}：{slots}"
            )
            column = Counter()
            for counts in slots.values():
                column.update(counts)
            assert dict(column) == types, f"槽位列和走了题型配额：{dict(column)} != {types}"

    def test_plan_exposes_slots_per_type(self):
        """★ `plan.slots_for(题型)` 就是"这个组能落哪几张卡、各几道" """
        batch = _bare_batch(5)
        plan = build_question_plan(batch, DEFAULT_QUESTION_TYPE_MIX, DEFAULT_DIFFICULTY_MIX, per_card=1)
        assert plan.types == {"choice": 3, "fill_blank": 1, "short_answer": 1}
        assert plan.slots_for("choice") == {1: 1, 2: 1, 3: 1}
        assert plan.slots_for("fill_blank") == {4: 1}
        assert plan.slots_for("short_answer") == {5: 1}
        # 题单能回答"第 k 张卡该拿到哪几道题"：每张卡 1 个槽、没有空卡
        assert plan.covered_cards() == [1, 2, 3, 4, 5]
        assert plan.plan_meta()["cards_without_slots"] == []
        assert len(plan.plan_meta()["card_slots"]) == 5

    def test_cards_text_marks_which_cards_this_group_owns(self):
        """★ user 文本里每张卡最多印**一个**数字，且只标本组负责的卡"""
        batch = [dict(card, title=f"规定{i}", card_type="concept") for i, card in enumerate(_bare_batch(5), start=1)]
        plan = build_question_plan(batch, DEFAULT_QUESTION_TYPE_MIX, DEFAULT_DIFFICULTY_MIX, per_card=1)
        text = _build_cards_text(
            batch,
            per_card=plan.per_card,
            type_slots=plan.slots_for("fill_blank"),
            question_type="fill_blank",
        )
        assert "[题单卡位]" in text and "fill_blank" in text
        # 组级声明把"哪些卡、各几道"压成区间（token 是实付的）
        assert "知识点 4（各 1 道）" in text
        # 卡级标注只出现在本组负责的那一张卡上
        assert text.count("[本组题数：") == 1
        assert "[本组题数：0]" not in text
        # 旧形状（无卡位标注）必须逐字节保持 —— prompt-eval 的锚点盯着它
        legacy = _build_cards_text(batch, target_categories=None)
        assert "[题单卡位]" not in legacy and "[本组题数" not in legacy
        assert "--- 知识点 1 ---" in legacy and "内容：" in legacy

    def test_slot_scope_is_compressed_into_ranges(self):
        """★ 区间压缩：`{1..15:1}` ⇒ `知识点 1–15（各 1 道）`（30 卡批次 +7.6% 而不是 +20%）"""
        from app.tasks.understand_tasks import _format_slot_scope

        assert _format_slot_scope({k: 1 for k in range(1, 16)}) == "知识点 1–15（各 1 道）"
        assert _format_slot_scope({1: 1, 2: 2, 4: 1}) == (
            "知识点 1（各 1 道）、知识点 2（各 2 道）、知识点 4（各 1 道）"
        )
        assert _format_slot_scope({}) == "（空）"


class TestCardQuota:
    """A-02 的直接回归：每张卡都要有题，且不超上限"""

    @pytest.mark.asyncio
    async def test_thirty_cards_each_get_exactly_one_question(self, test_db, monkeypatch):
        """★ A-02 的主回归：30 卡 × 每卡 1 道 ⇒ **每张卡恰好 1 道**（改造前 15 张卡 0 道）"""
        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 31)])
        _patch(monkeypatch)

        await _run(nid, version="6")

        rows = await _rows(test_db, nid)
        counts = _per_card_counts(rows)
        assert len(rows) == 30, f"30 张卡应当出 30 道题，实际 {len(rows)}"
        assert len(counts) == 30, f"只有 {len(counts)} 张卡拿到题（A-02 的现场是 15 张）"
        assert set(counts.values()) == {1}, f"有不等于 1 的卡：{sorted(counts.values())}"
        # 题单的卡维度也必须是 30/30 —— 否则"有题"只是碰巧
        meta = rows[0].metadata_ or {}
        assert meta["plan_meta"]["cards_with_slots"] == 30
        assert meta["plan_meta"]["cards_without_slots"] == []
        assert meta["plan_meta"]["card_slots"]
        # 没有任何卡因为"没题"被记账
        assert not [e for e in meta["shortfall"] if str(e.get("dim")) == "card_coverage"], meta["shortfall"]

    @pytest.mark.asyncio
    async def test_five_cards_two_one_one_each_card_exactly_one(self, test_db, monkeypatch):
        """★ 审计实测的第一个情形：5 卡 × 每卡 1 道 × 2:1:1

        改造前 `{卡1:3, 卡2:1, 卡3:1, 卡4:0, 卡5:0}`（卡 4/5 一道没有）。
        """
        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 6)])
        _patch(monkeypatch)

        await _run(nid, version="6")

        rows = await _rows(test_db, nid)
        counts = _per_card_counts(rows)
        assert len(counts) == 5, f"有卡没有题：{sorted(counts)}"
        assert set(counts.values()) == {1}, f"每卡 ≤1 且 ≥1，实际 {sorted(counts.values())}"
        assert dict(Counter(r.question_type.value for r in rows)) == {
            "choice": 3,
            "fill_blank": 1,
            "short_answer": 1,
        }

    @pytest.mark.asyncio
    async def test_per_card_two_gives_every_card_two(self, test_db, monkeypatch):
        """★ `per_card=2` ⇒ 每卡 **≤2 且 ≥1**（审计实测改造前是 `{3,3,2,1,1}`）"""
        _uid, nid = await _seed(
            test_db,
            contents=[_short_content(i) for i in range(1, 6)],
            category=CardCategory.blind_spot,
        )
        _patch(monkeypatch)

        # `blind_spot` 的目标额度就是 2 道/卡（`_questions_for_card`）
        await _run(nid, version="6", target_categories=["blind_spot"])

        rows = await _rows(test_db, nid)
        counts = _per_card_counts(rows)
        assert len(counts) == 5, f"有卡没有题：{sorted(counts)}"
        assert max(counts.values()) <= 2, f"有卡超上限：{counts}"
        assert min(counts.values()) >= 1, f"有卡没题：{counts}"
        assert len(rows) == 10, f"5 卡 × 2 道 = 10 道，实际 {len(rows)}"

    @pytest.mark.asyncio
    async def test_under_covering_model_triggers_coverage_pass(self, test_db, monkeypatch):
        """★ 模型只覆盖前几张卡 ⇒ **触发覆盖补齐**，最终每卡都有题

        构造：`short_answer` 组一口都不给（模拟"模型只答了前几张卡"）。
        它占的卡（第 5 张）就只能靠补齐那一轮补上。
        """

        def responder(session: _FakePlanSession, round_index: int) -> Optional[str]:
            if session.question_type == "short_answer" and "【覆盖补齐】" not in session.asked[-1]:
                return json.dumps({"questions": [], "shortfall": []})
            return None

        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 6)])
        factory = _patch(monkeypatch, responder)

        await _run(nid, version="6")

        rows = await _rows(test_db, nid)
        counts = _per_card_counts(rows)
        assert len(counts) == 5, f"覆盖补齐没把空卡补上：{sorted(counts)} （5 张卡）"
        assert set(counts.values()) == {1}, counts
        # 补齐真的发生了：有一个会话收到的文本带着补齐标记
        coverage_sessions = [s for s in factory.sessions if s.asked and "【覆盖补齐】" in s.asked[0]]
        assert len(coverage_sessions) == 1, f"补齐轮应当恰好 1 次，实际 {len(coverage_sessions)}"
        # 补上了就不该再有"未覆盖"的记账
        shortfall = (rows[0].metadata_ or {}).get("shortfall") or []
        assert not [e for e in shortfall if str(e.get("dim")) == "card_coverage"], shortfall

    @pytest.mark.asyncio
    async def test_uncoverable_card_is_recorded_not_left_silent(self, test_db, monkeypatch):
        """★ 补齐也补不上 ⇒ 每张缺卡都要有 `shortfall`（**不许静默留空**）

        这条盯的是 A-02 的另一半：改造前"某张卡没有题"在账本里**一个字都没有**，
        于是 D2 会把代码自己造成的缺口读成"模型没解释"（A-13 的假红）。
        """

        def responder(session: _FakePlanSession, round_index: int) -> Optional[str]:
            if session.question_type == "short_answer":
                # 连补齐那一轮也不给 —— 这张卡确实出不了题
                return json.dumps({"questions": [], "shortfall": []})
            return None

        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 6)])
        _patch(monkeypatch, responder)

        await _run(nid, version="6")

        rows = await _rows(test_db, nid)
        shortfall = (rows[0].metadata_ or {}).get("shortfall") or []
        uncovered = [e for e in shortfall if str(e.get("dim")) == "card_coverage"]
        assert len(uncovered) == 1, f"缺 1 张卡应当有 1 条说明，实际 {uncovered}"
        entry = uncovered[0]
        assert entry.get("source") == "code", "这张卡为什么没题，代码只能陈述『未覆盖』，不能替模型编原因"
        assert entry.get("card_index") == 5
        assert CARD_UNCOVERED_REASON in str(entry.get("reason") or "")
        assert entry.get("bucket") == "card_coverage.5"
        # 账本里每条都要能分辨"模型说的"与"代码算的"
        assert all(e.get("source") in {"model", "code"} for e in shortfall), shortfall

    @pytest.mark.asyncio
    async def test_literal_counts_are_frozen(self, test_db, monkeypatch):
        """★ **断死常量**：5 卡 ⇒ 5 道 / 10 道，题型 3:1:1 与 5:3:2（与实现解耦）

        为什么这条必须写死数字：`test_actual_matches_declared_type_plan:313` 是**半自证**
        —— 它拿 `build_question_plan` 现算的 `plan.types` 去比实际，而替身又是照着
        系统提示词产出。把 `build_question_plan` 的 `total` 改成忽略 `per_card`
        （`len(batch)`），两边会**同时**变小、仍然全绿。

        这里的三组数字与实现无关：5 卡 × 每卡 1 道 = 5 道、2:1:1 ⇒ 3/1/1；
        5 卡 × 每卡 2 道 = 10 道、2:1:1 ⇒ 5/3/2。
        """
        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 6)])
        _patch(monkeypatch)

        await _run(nid, version="6")
        rows = await _rows(test_db, nid)
        assert len(rows) == 5, f"5 卡 × 每卡 1 道 = 5 道，实际 {len(rows)}"
        assert dict(Counter(r.question_type.value for r in rows)) == {
            "choice": 3,
            "fill_blank": 1,
            "short_answer": 1,
        }

        uid2, nid2 = await _seed(
            test_db,
            contents=[_short_content(i) for i in range(1, 6)],
            category=CardCategory.blind_spot,
        )
        assert uid2 and nid2
        await _run(nid2, version="6", target_categories=["blind_spot"])
        rows2 = await _rows(test_db, nid2)
        assert len(rows2) == 10, f"5 卡 × 每卡 2 道 = 10 道（total 忽略 per_card 就会变成 5），实际 {len(rows2)}"
        assert dict(Counter(r.question_type.value for r in rows2)) == {
            "choice": 5,
            "fill_blank": 3,
            "short_answer": 2,
        }

    @pytest.mark.asyncio
    async def test_single_card_over_limit_is_rejected(self):
        """★ 单卡超上限必须被拒（原有行为不能回退）

        5 道题全部自报挂在第 1 张卡上，而第 1 张卡的额度是 1 ⇒ 只能收 1 道。
        两种入口都要拒：新的卡槽落位（`card_quota`）与旧的组内计数（不传 `card_quota`）。

        `repair_rounds=0`：只断言**一轮**的拒收数（重问轮会把同一批题再交一次，
        拒收计数会按轮累加 —— 那是重问的账，不是每卡上限的账）。
        """
        batch = _bare_batch(3)
        plan = build_question_plan(batch, {"choice": 3}, {"easy": 3}, per_card=1)

        with_slots = await _generate_type_group(
            session=_SlotStubSession(5),
            batch=batch,
            cards_text="x",
            question_type="choice",
            count=3,
            difficulty_quota={"easy": 3},
            plan=plan,
            note_id="n" * 8,
            batch_no=1,
            card_quota={1: 1},
            shared_counts={},
            repair_rounds=0,
        )
        assert len(with_slots["items"]) == 1, f"卡 1 的额度是 1，收了 {len(with_slots['items'])} 道"
        assert with_slots["capped"] == 4, f"超出的 4 道必须被拒收并计数，实际 {with_slots['capped']}"

        legacy = await _generate_type_group(
            session=_SlotStubSession(5),
            batch=batch,
            cards_text="x",
            question_type="choice",
            count=3,
            difficulty_quota={"easy": 3},
            plan=plan,
            note_id="n" * 8,
            batch_no=1,
            repair_rounds=0,
        )
        assert len(legacy["items"]) == 1, f"旧路径也必须拒到 1 道，实际 {len(legacy['items'])}"
        assert legacy["capped"] == 4

    @pytest.mark.asyncio
    async def test_every_question_lands_on_the_card_the_plan_gave_it(self, test_db, monkeypatch):
        """★ 拆批之后：题**直接落在题单给的那张卡上**，配额路径上不再发生改挂

        ## 为什么这条用例的口径变了（2026-11-23）

        改造前的现场是"模型把 30 张卡的题一口气挂在前 8 张卡上" ⇒ 大量**重定位**，
        于是"改挂必须留痕"必须端到端钉住。拆批之后每个子批**只带本组自己的那几张卡**
        （`_plan_chunked_calls`），而子批里的 `[题单卡位]` 声明用的就是**子批内编号** ——
        模型自报"知识点 1"在它看到的文本里就是本组第 1 张卡，天然落在槽位里。
        重定位因此在配额路径上**不可达**（这是拆批的副作用，而且是好的那一种：
        模型不再需要猜哪张卡归谁）。

        留痕机制本身仍然服务于"调用方给了比 batch 更窄的 `card_quota`"这条路径，
        由 `test_rehoming_is_recorded_in_the_ledger` 直接打 `_generate_type_group` 覆盖。
        """
        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 6)])
        _patch(monkeypatch)

        await _run(nid, version="6")

        rows = await _rows(test_db, nid)
        counts = _per_card_counts(rows)
        # 落位正确 ⇒ 每张卡恰好 1 道、没有任何题需要改挂
        assert len(counts) == 5 and set(counts.values()) == {1}, counts
        assert not [row for row in rows if (row.metadata_ or {}).get("card_index_declared")], (
            "配额路径上不该出现 card_index_declared（子批只带本组自己的卡）"
        )
        shortfall = (rows[0].metadata_ or {}).get("shortfall") or []
        assert not [e for e in shortfall if str(e.get("dim")) == "card_slots"], shortfall

    @pytest.mark.asyncio
    async def test_rehoming_is_recorded_in_the_ledger(self):
        """★ 改挂不是静默的：条目 + 行上都留痕（**直接打组**，`card_quota` 比 batch 窄）

        为什么不端到端：见上一条。留痕机制仍要有人钉住，否则"题挂到了内容不同的卡上"
        会重新变成静默行为。这里给 `_generate_type_group` 一个只有第 3 张卡的
        `card_quota`，而模型自报第 2 张 ⇒ 必须改挂到 3、并在行与账本上留下证据。
        """
        batch = _bare_batch(3)
        plan = build_question_plan(batch, {"choice": 3}, {"easy": 3}, per_card=1)

        group = await _generate_type_group(
            session=_SlotStubSession(1, card_index=2),
            batch=batch,
            cards_text="x",
            question_type="choice",
            count=1,
            difficulty_quota={"easy": 1},
            plan=plan,
            note_id="n" * 8,
            batch_no=1,
            card_quota={3: 1},
            shared_counts={},
            repair_rounds=0,
        )

        items = group["items"]
        assert len(items) == 1, items
        assert items[0]["card_index"] == 3, "题必须落到题单给的卡上"
        assert items[0]["card_index_declared"] == 2, "改挂必须留痕（模型原本自报哪张卡）"
        assert group["reassigned"] == [{"from": 2, "to": 3}], group["reassigned"]
        entries = [e for e in group["shortfall"] if str(e.get("dim")) == "card_slots" and e.get("moved")]
        assert entries, group["shortfall"]
        assert entries[0]["source"] == "code" and entries[0]["moved"] == 1, entries[0]


# ---------------------------------------------------------------------------
# C-01 / C-02（2026-11-22 复审）：封顶按**落位卡**、拒收**进账本**
# ---------------------------------------------------------------------------

#: 薄卡（复审探针 `_c_probe5.py` 里"被落位到的那张短卡"的等价物）：远小于 `HARD_MIN_CONTENT_CHARS`
THIN_CONTENT = "短卡正文只有十几个字。"


def _assert_thin_card() -> None:
    assert len(THIN_CONTENT) < HARD_MIN_CONTENT_CHARS, "夹具前提：这张卡撑不住 hard"


class _HardOnCardSession:
    """把所有题都自报挂在 `card_index` 上、难度一律 `hard` + `hops=3` 的桩会话

    用途：制造"模型自报厚卡 ⇒ 落位到薄卡"的形态（C-01 的触发条件）。
    """

    def __init__(self, count: int, *, card_index: int = 1, question_type: str = "choice"):
        self.count = count
        self.card_index = card_index
        self.question_type = question_type
        self.turn_count = 0

    async def ask(self, _text: str) -> str:
        self.turn_count += 1
        items = [
            {
                "card_index": self.card_index,
                "question_type": self.question_type,
                "difficulty": "hard",
                "difficulty_features": {
                    "answer_in_source": False,
                    "hops": 3,
                    "needs_outside_knowledge": False,
                },
                "question": f"第 {i + 1} 道题的题干够长吗？",
                "answer": "A",
                "options": ["A.甲", "B.乙", "C.丙", "D.丁"],
                "option_error_types": ["correct", "概念混淆", "条件错配"],
                "tested_point": "设备投运前应核对保护压板位置",
            }
            for i in range(self.count)
        ]
        return json.dumps({"questions": items, "shortfall": []}, ensure_ascii=False)


class TestC01CapFollowsTheLandedCard:
    """C-01：重定位之后，难度封顶必须按**题目最终落到的卡**重判一次

    缺陷形态（复审实测）：厚卡上自报 `hard` ⇒ 落位把题改挂到 16 字的薄卡 ⇒
    `difficulty` 仍是 `hard`、账本上写着 `ceiling=hard`（按自报卡复算）而
    `card_id` 指向那张 16 字的卡。难度封顶被新分支绕开，账本还替它背书。
    """

    @pytest.mark.asyncio
    async def test_relocation_recaps_the_difficulty_on_the_landed_card(self):
        """★ 直接打 `_generate_type_group`：厚卡 hard 合法保留、改挂到薄卡必须封 medium"""
        _assert_thin_card()
        batch = [{"content": _thick_content(1)}, {"content": THIN_CONTENT}]
        plan = build_question_plan(batch, {"choice": 2}, {"hard": 2}, per_card=1)

        group = await _generate_type_group(
            session=_HardOnCardSession(2, card_index=1),
            batch=batch,
            cards_text="x",
            question_type="choice",
            count=2,
            difficulty_quota={"hard": 2},
            plan=plan,
            note_id="n" * 8,
            batch_no=1,
            card_quota={1: 1, 2: 1},
            shared_counts={},
            repair_rounds=0,
        )

        items = group["items"]
        assert len(items) == 2, f"两道题都该留下（改挂不是拒收），实际 {len(items)}"
        by_card = {int(item["card_index"]): item for item in items}

        # 厚卡上的 hard **不许**被误封（反向护栏：别把封顶做成"一律降级"）
        assert by_card[1]["difficulty"] == "hard"
        assert "difficulty_capped_from" not in by_card[1]

        moved = by_card[2]
        assert moved["card_index_declared"] == 1, "改挂必须留痕"
        assert moved["difficulty"] != "hard", f"★ 16 字薄卡上留了 hard：{moved['difficulty']}"
        assert moved["difficulty"] == "medium"
        assert moved["difficulty_capped_from"] == "hard", "封顶必须留下'从哪一档降下来'"
        assert any(
            int(entry.get("card_index") or 0) == 2 and entry.get("reason") == HARD_SHORTAGE_REASON
            for entry in group["downgraded"]
        ), group["downgraded"]

    @pytest.mark.asyncio
    async def test_ceiling_and_chars_follow_the_card_id_on_the_row(self, test_db, monkeypatch):
        """★ 端到端：`difficulty_ceiling` / `card_content_chars` 必须与 `card_id` 指向的卡一致

        判据与卡序无关（两张卡一厚一薄即可）：只要账本按"自报卡"复算，
        被改挂的那一行就会与它自己的 `card_id` 对不上 —— 这正是 C-01。

        ⚠️ 2026-11-23（拆批之后）：端到端**不再产生**改挂（见
        `test_every_question_lands_on_the_card_the_plan_gave_it`），所以这条用例
        断言的是"每一行的 ceiling/chars 与它自己的 `card_id` 一致"这条**不变量本身**；
        "改挂之后必须按落位卡重判"那一半由
        `test_relocation_recaps_the_difficulty_on_the_landed_card` 直接打组覆盖。
        """

        def _hard_on_card_one(session, round_index):
            if round_index > 0:
                # 重问轮直接交白卷（只留模型自述），免得额外题目把账搅浑
                return json.dumps(
                    {"questions": [], "shortfall": [{"card_index": 1, "reason": "这张卡出不了更难的题"}]},
                    ensure_ascii=False,
                )
            payload = json.loads(session._payload(round_index))
            for item in payload["questions"]:
                item["card_index"] = 1
                item["difficulty"] = "hard"
                item["difficulty_features"]["hops"] = 3
            return json.dumps(payload, ensure_ascii=False)

        _assert_thin_card()
        _uid, nid = await _seed(test_db, contents=[_thick_content(1), THIN_CONTENT])
        _patch(monkeypatch, _hard_on_card_one)

        await _run(nid, version="6")

        rows = await _rows(test_db, nid)
        assert rows, "这一批必须真的出题（否则断言是空的）"
        # 前提：这一批里**确实**有一张薄卡被出了 hard（否则下面的循环是空转）
        assert any((row.metadata_ or {}).get("difficulty_capped_from") == "hard" for row in rows), [
            row.metadata_ for row in rows
        ]
        async with test_db() as db:
            cards = {
                card.id: card.content
                for card in (await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid)))
                .scalars()
                .all()
            }
        for row in rows:
            content = cards[row.card_id]
            meta = row.metadata_ or {}
            assert meta.get("card_content_chars") == len(content), (
                f"账本里的正文长度不是 card_id 那张卡的（行 {row.id}）"
            )
            expected = "hard" if len(content) >= HARD_MIN_CONTENT_CHARS else "medium"
            assert meta.get("difficulty_ceiling") == expected, (
                f"difficulty_ceiling 与 card_id 指向的卡不一致（行 {row.id}）"
            )
            if expected == "medium":
                assert row.difficulty.value != "hard", "★ 薄卡上出现了 hard（封顶被重定位绕开）"


class TestC02RejectionsEnterTheLedger:
    """C-02：被拒收 / 被截断的题必须进 `shortfall`（`source="code"` + `dim` + 可读原因）

    缺陷形态（复审实测）：5 道题抢 1 个槽 ⇒ `kept=1 capped=4`，但 `shortfall=[]`，
    调用方只写一行 INFO ⇒ 库里 `plan=3 / actual=1` 无从解释（A-13 的假红）。
    """

    @pytest.mark.asyncio
    async def test_rejected_questions_are_recorded_in_the_ledger(self):
        """★ 5 题抢 1 槽 ⇒ 一条 `dim=card_slots` / `source=code` 的账，原因可读"""
        batch = _bare_batch(3)
        plan = build_question_plan(batch, {"choice": 3}, {"easy": 3}, per_card=1)

        group = await _generate_type_group(
            session=_SlotStubSession(5),
            batch=batch,
            cards_text="x",
            question_type="choice",
            count=3,
            difficulty_quota={"easy": 3},
            plan=plan,
            note_id="n" * 8,
            batch_no=1,
            card_quota={1: 1},
            shared_counts={},
            repair_rounds=0,
        )
        assert len(group["items"]) == 1 and group["capped"] == 4, group["capped"]

        entries = [e for e in group["shortfall"] if str(e.get("dim")) == "card_slots" and e.get("rejected")]
        assert len(entries) == 1, f"被拒收的题必须进账本（实际 shortfall={group['shortfall']}）"
        entry = entries[0]
        assert entry["source"] == "code", "这是代码能独立复核的事实，不是模型的解释"
        assert int(entry["card_index"]) == 1
        assert entry["rejected"] == 4, entry
        assert entry["bucket"] == "card_slots.choice"
        assert "拒收" in entry["reason"] and "1" in entry["reason"], entry["reason"]

    @pytest.mark.asyncio
    async def test_legacy_cap_is_recorded_too(self):
        """旧路径（不传 `card_quota`）的每卡上限拒收同样要进账本"""
        batch = _bare_batch(3)
        plan = build_question_plan(batch, {"choice": 3}, {"easy": 3}, per_card=1)

        legacy = await _generate_type_group(
            session=_SlotStubSession(5),
            batch=batch,
            cards_text="x",
            question_type="choice",
            count=3,
            difficulty_quota={"easy": 3},
            plan=plan,
            note_id="n" * 8,
            batch_no=1,
            repair_rounds=0,
        )
        assert legacy["capped"] == 4
        entries = [e for e in legacy["shortfall"] if str(e.get("dim")) == "card_slots" and e.get("rejected")]
        assert len(entries) == 1 and entries[0]["rejected"] == 4, legacy["shortfall"]

    @pytest.mark.asyncio
    async def test_normal_batch_has_no_rejection_entries(self, test_db, monkeypatch):
        """反向护栏（端到端）：5 卡 × 每卡 1 道、题量刚好 ⇒ 账本里没有 `rejected` 条目"""
        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 6)])
        _patch(monkeypatch)

        await _run(nid, version="6")

        rows = await _rows(test_db, nid)
        assert rows
        shortfall = [entry for row in rows for entry in ((row.metadata_ or {}).get("shortfall") or [])]
        assert not [e for e in shortfall if e.get("rejected")], shortfall
        assert all(e.get("source") in {"model", "code"} for e in shortfall), shortfall


# ---------------------------------------------------------------------------
# 8. 账本归因（2026-11-23 审计 §14.3 缺陷 1/2）：`source`/`dim` 读原文，`missing` 显式
# ---------------------------------------------------------------------------
#
# 真库回量（616 道 v4 题 / 371 条去重条目）：按 `source` 字段统计是 model 258 /
# code 113，但 258 条 model 里 **242 条（93.8%）** 的原文在说"已达每卡上限 /
# 本组只负责知识点 1–7"——那是**代码约束**；`dim` 还全填成 `question_types`，
# 于是"缺的是难度还是题型"这个问题按字段永远读不出来。
#
# 下面钉三件事：
# 1. 复述代码约束的条目 ⇒ `source="code"` + `cause` + `origin` 仍是 `model`；
# 2. 说难度缺口的条目 ⇒ `dim="difficulty_mix"`（不再是 `question_types`）；
# 3. `missing` 键**一定存在**；模型没给量 ⇒ `None` + `missing_note`（显式，不是缺失）。


class _ScriptedSession:
    """按脚本返回 `{"questions": [...], "shortfall": [...]}` 的桩会话"""

    def __init__(self, items: List[dict], shortfall: Optional[List[dict]] = None):
        self._items = list(items)
        self._shortfall = list(shortfall or [])
        self.turn_count = 0

    async def ask(self, _text: str) -> str:
        self.turn_count += 1
        return json.dumps({"questions": self._items, "shortfall": self._shortfall}, ensure_ascii=False)


def _easy_item(card_index: int, *, difficulty: str = "easy", tag: str = "a") -> dict:
    return {
        "card_index": card_index,
        "question_type": "choice",
        "difficulty": difficulty,
        "difficulty_features": {"answer_in_source": True, "hops": 1, "needs_outside_knowledge": False},
        "question": f"第 {card_index} 张卡的题干（{tag}）？",
        "answer": f"答案{card_index}",
        "options": ["A.甲", "B.乙", "C.丙", "D.丁"],
        "option_error_types": ["correct", "概念混淆", "条件错配"],
        "tested_point": f"考点{card_index}",
    }


class TestShortfallAttribution:
    """判据本身（`classify_shortfall_entry`）：读原文、要复核、`missing` 显式"""

    def test_card_cap_restatement_is_credited_to_code(self):
        """★ 复述"已达每卡上限"的模型条目 ⇒ 记在 `code` 名下，`origin` 仍是 `model`"""
        from app.tasks.understand_tasks import classify_shortfall_entry

        entry = classify_shortfall_entry(
            {"card_index": 3, "reason": "本组知识点 1–7 均已各出 1 道题，达到每卡上限，无法再补。"},
            question_type="choice",
            per_card=1,
            used_by_card={3: 1},
            slots_exhausted=True,
            scope_declared=True,
        )
        assert entry["source"] == "code", entry
        assert entry["origin"] == "model", "原文是谁说的不能丢（origin）"
        assert entry["cause"] == "card_cap"
        assert entry["corroborated"] is True
        assert entry["corroborated_via"] == "runtime"
        assert entry["dim"] == "card_slots", "这条说的是卡位/上限，不是题型缺口"
        assert entry["bucket"] == "card_slots.choice"
        assert entry["unverifiable"] is False

    def test_difficulty_gap_moves_dim_to_difficulty_mix(self):
        """★ 说难度缺口的条目 ⇒ `dim="difficulty_mix"`（真库里 65.5% 的条目被记成了题型）"""
        from app.tasks.understand_tasks import classify_shortfall_entry

        entry = classify_shortfall_entry(
            {"reason": "本组 8 个知识点已各出 1 道，hard × 2 缺口无法补齐，不硬凑。"},
            question_type="fill_blank",
            per_card=1,
            slots_exhausted=True,
            scope_declared=True,
        )
        assert entry["dim"] == "difficulty_mix", entry
        assert entry["key"] == "hard"
        assert entry["bucket"] == "difficulty_mix.hard"
        assert entry["source"] == "code"

    def test_model_only_judgement_stays_with_the_model(self):
        """★ 只有模型知道的事（信息量不足）**不许**被记到代码名下"""
        from app.tasks.understand_tasks import classify_shortfall_entry

        entry = classify_shortfall_entry(
            {"reason": "这张卡只有一条处置步骤，构不成 hops≥3 的独立断言。"},
            question_type="short_answer",
            per_card=1,
            slots_exhausted=True,
            scope_declared=True,
        )
        assert entry["source"] == "model", entry
        assert entry["cause"] == "hops_insufficient"
        assert entry["corroborated"] is None, "代码无从复核 ⇒ 判不了就别判"
        assert entry["origin"] == "model"
        # 纯模型判断**不**进 `unverifiable`：那一位只表示"模型说了代码侧事实却核不了"
        assert entry["unverifiable"] is False, entry
        assert entry["mixed"] is False, entry

    def test_unverifiable_card_claim_is_not_signed_by_code(self):
        """★ 卡位没饱和时，"已达每卡上限"就只是模型的断言 ⇒ 仍记 `model` + `unverifiable`"""
        from app.tasks.understand_tasks import classify_shortfall_entry

        entry = classify_shortfall_entry(
            {"card_index": 1, "reason": "该卡已达每卡上限 1 道，不能再出。"},
            question_type="choice",
            per_card=1,
            used_by_card={1: 0},
            slots_exhausted=False,
            scope_declared=True,
        )
        assert entry["corroborated"] is False, entry
        assert entry["source"] == "model", "代码复核不通过 ⇒ 不许拿代码的名义背书"
        assert entry["unverifiable"] is True, "核不过的代码侧断言必须能被报表单独数出来"

    def test_card_index_outside_the_plan_is_unverifiable(self):
        """★ 根治第 4 条：模型自报卡号不在题单里 ⇒ 谁对判不了，记 `model` + `unverifiable`

        真库现场：模型自报 `card_index=0`，或指向别的题型组的卡，而那张卡在本组用量
        是 0 —— 代码**没有**判据能说"模型错了"，所以既不能归代码，也不能算空口白话。
        """
        from app.tasks.understand_tasks import classify_shortfall_entry

        entry = classify_shortfall_entry(
            {"card_index": 0, "reason": "该卡已达每卡上限，无法再加。"},
            question_type="choice",
            per_card=1,
            used_by_card={},
            slots_exhausted=None,
            scope_declared=True,
        )
        assert entry["corroborated"] is None, entry
        assert entry["source"] == "model"
        assert entry["unverifiable"] is True

    def test_mixed_entry_is_credited_to_code_but_keeps_the_model_half(self):
        """★ 混合句（"已达每卡上限；且卡片只有两处信息"）⇒ `source=code` + `mixed=True`

        为什么混合句也归代码：**约束性理由**是代码给的（`per_card=1` 时这张卡本来就
        不能再出），模型补的内容判断由 `judgements` 保留 —— 两件事都不丢。
        """
        from app.tasks.understand_tasks import classify_shortfall_entry

        entry = classify_shortfall_entry(
            {
                "card_index": 5,
                "reason": (
                    "本卡已出 1 道 medium 题，已达到每卡上限；"
                    "卡片仅有两项处置措施，信息量不足以支撑 hops≥3 的 hard 题。"
                ),
            },
            question_type="short_answer",
            per_card=1,
            used_by_card={5: 1},
            slots_exhausted=True,
            scope_declared=True,
        )
        assert entry["source"] == "code", entry
        assert entry["mixed"] is True, entry
        assert entry["claims"] == ["card_cap"], entry
        assert "hops_insufficient" in entry["judgements"], entry
        assert entry["unverifiable"] is False

    def test_slot_exhausted_is_a_code_claim_not_a_state_claim(self):
        """★ 卡位用尽（组级事实）与"某张卡到上限"（卡级事实）分开记"""
        from app.tasks.understand_tasks import classify_shortfall_entry

        entry = classify_shortfall_entry(
            {"reason": "本组已无剩余可出题卡，无法再补。"},
            question_type="fill_blank",
            per_card=1,
            slots_exhausted=True,
            scope_declared=True,
        )
        assert entry["cause"] == "slot_exhausted", entry
        assert entry["source"] == "code"
        assert entry["corroborated_via"] == "runtime"

    def test_offline_plan_slots_corroborate_the_cap(self):
        """★ 离线回量：没有运行时上下文时，用题单结构（`card_slots`）复核

        库里只有 `plan_meta.card_slots`（`{"3": {"choice": 1}}`）。"这张卡本来就只有
        `per_card` 个槽"是可以从它读出来的；超出题单的卡号则读不出来（⇒ `unverifiable`）。
        """
        from app.tasks.understand_tasks import classify_shortfall_entry

        inside = classify_shortfall_entry(
            {"card_index": 3, "reason": "该卡已出 1 道题，达到每卡上限。"},
            question_type="choice",
            per_card=1,
            planned_slots={"3": {"choice": 1}},
            scope_declared=True,
        )
        assert inside["source"] == "code", inside
        assert inside["corroborated_via"] == "plan"

        outside = classify_shortfall_entry(
            {"card_index": 9, "reason": "该卡已出 1 道题，达到每卡上限。"},
            question_type="choice",
            per_card=1,
            planned_slots={"3": {"choice": 1}},
            scope_declared=True,
        )
        assert outside["source"] == "model", outside
        assert outside["unverifiable"] is True

    def test_type_difficulty_conflict_is_a_model_judgement(self):
        """★ `short_answer × easy` 互斥：代码判不了（没有"能否拆成 2 条判分点"判据）"""
        from app.tasks.understand_tasks import classify_shortfall_entry

        entry = classify_shortfall_entry(
            {
                "reason": (
                    "easy 档要求 answer_in_source=true 且 hops=1，即答案只需从卡片取一处信息；"
                    "而 short_answer 要求 answer 含 2–5 条各自可独立判分的要点，天然需要至少两处信息。"
                ),
            },
            question_type="short_answer",
            per_card=1,
            slots_exhausted=False,
            scope_declared=True,
        )
        assert entry["source"] == "model", entry
        assert entry["cause"] == "type_difficulty_conflict", entry
        assert entry["unverifiable"] is False, "这不是代码侧断言，不该进 unverifiable"

    @pytest.mark.asyncio
    async def test_model_entry_carries_an_explicit_null_missing(self):
        """★ 模型没给量 ⇒ `missing: None` + `missing_note`（**不是**字段缺失）

        真库 258 条 model 条目 **0 条**有 `missing` —— 报表于是无法区分
        "缺口为 0"与"模型没给量"。
        """
        batch = _bare_batch(2)
        plan = build_question_plan(batch, {"choice": 2}, {"easy": 2}, per_card=1)

        group = await _generate_type_group(
            session=_ScriptedSession(
                [_easy_item(1)],
                [{"card_index": 2, "reason": "这张卡的信息量不足以支撑第二道题。"}],
            ),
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

        model_entries = [e for e in group["shortfall"] if e.get("origin") == "model"]
        assert model_entries, group["shortfall"]
        for entry in model_entries:
            assert "missing" in entry, f"`missing` 键不许缺失：{entry}"
            assert entry["missing"] is None, entry
            assert entry["missing_note"] == "模型未给量", entry


class _RoundScriptSession:
    """按**轮次**给不同脚本的桩会话（第 k 次 `ask` 返回第 k 个脚本）

    `_ScriptedSession` 每轮都返回同一份脚本，于是"追问是否真的发出"只能靠
    `turn_count` 判；而"追问**有效**"必须让第二轮交出别的内容，否则去重会把它
    全吃掉、看不出"槽还开着时追问是有用的"。两者的区别正是本轮要钉住的护栏。
    """

    def __init__(self, rounds: List[Tuple[List[dict], List[dict]]]):
        self._rounds = list(rounds)
        self.turn_count = 0

    async def ask(self, _text: str) -> str:
        index = min(self.turn_count, len(self._rounds) - 1)
        self.turn_count += 1
        items, shortfall = self._rounds[index]
        return json.dumps({"questions": items, "shortfall": shortfall}, ensure_ascii=False)


class TestCodeGeneratesTheCardCapFact:
    """★ 根治（审计 §14.3 缺陷 1 的第 2 条修法）：卡位饱和这件事由**代码**记账

    改造前它只存在于模型的措辞里（真库 242/258 条都在复述它）；模型一旦不说，
    这一批就"没有任何说明"。现在：`_CardPlacer` 的槽用尽 + 有缺口 ⇒ 代码
    自己写一条 `source="code"` / `cause="card_cap"` 的账，**不指望模型复述**。

    ★ 2026-11-24（S2）：判据从 `empty_cards()` 为空 改成 `exhausted()`，并且
    **不再只管 hard** —— 真库 319 条 `model|code_cap` 里绝大多数说的是
    "该卡已出 1 道 medium/easy 题，达到每卡上限"，而这一支当时一条账都不记。
    """

    @pytest.mark.asyncio
    async def test_saturated_slots_produce_a_code_entry_for_the_hard_gap(self):
        """★ 两道题刚好填满两个槽、hard 缺口 1 ⇒ 代码自己记 `card_cap`"""
        batch = [{"content": _thick_content(1)}, {"content": _thick_content(2)}]
        plan = build_question_plan(batch, {"choice": 2}, {"easy": 1, "hard": 1}, per_card=1)

        group = await _generate_type_group(
            session=_ScriptedSession(
                # 模型交的是 medium（不是 hard），且**一句 shortfall 都没说**
                [_easy_item(1, difficulty="medium"), _easy_item(2, difficulty="medium", tag="b")],
                [],
            ),
            batch=batch,
            cards_text="x",
            question_type="choice",
            count=2,
            difficulty_quota={"easy": 1, "hard": 1},
            plan=plan,
            note_id="n" * 8,
            batch_no=1,
            card_quota={1: 1, 2: 1},
            shared_counts={},
            repair_rounds=0,
        )

        entries = [e for e in group["shortfall"] if e.get("cause") == "card_cap"]
        assert entries, f"卡位饱和 + hard 缺口必须由代码记账：{group['shortfall']}"
        entry = [e for e in entries if e["dim"] == "difficulty_mix"][0]
        assert entry["source"] == "code" and entry["origin"] == "code"
        assert entry["dim"] == "difficulty_mix" and entry["key"] == "hard"
        assert entry["missing"] == 1, entry
        assert entry["corroborated"] is True
        assert "卡位" in entry["reason"], entry["reason"]

    @pytest.mark.asyncio
    async def test_non_difficulty_gap_at_exhausted_slots_is_also_code_written(self):
        """★ 根治：**没有难度缺口**、只是道数没填够，也由代码记账（`card_slots` 维）

        真库原文（`5dd2c8ce` 等）："该卡已出1道 medium 题，达到每卡1道上限" ——
        这是 `per_card=1` 的直接后果，代码算得出来：本组 2 个槽、模型只交了 1 道，
        而唯一的空槽所在卡已被别的题型组用掉 1 道（`shared`）⇒ 再也放不进。
        """
        batch = [{"content": _thick_content(1)}, {"content": _thick_content(2)}]
        plan = build_question_plan(batch, {"choice": 2}, {"easy": 2}, per_card=1)

        group = await _generate_type_group(
            session=_ScriptedSession([_easy_item(1)], []),
            batch=batch,
            cards_text="x",
            question_type="choice",
            count=2,
            difficulty_quota={"easy": 2},
            plan=plan,
            note_id="n" * 8,
            batch_no=1,
            card_quota={1: 1, 2: 1},
            # 卡 2 已被**别的题型组**用掉 1 道 ⇒ 本组的槽还在、但再也放不进题
            shared_counts={2: 1},
            repair_rounds=0,
        )

        slots_entries = [e for e in group["shortfall"] if e.get("cause") == "card_cap" and e.get("dim") == "card_slots"]
        assert slots_entries, f"卡位饱和导致的道数缺口必须由代码写：{group['shortfall']}"
        entry = slots_entries[0]
        assert entry["source"] == "code" and entry["origin"] == "code"
        assert entry["key"] == "card_slots.choice", entry
        assert entry["missing"] == 1, entry
        assert "无处可放" in entry["reason"], entry["reason"]

    @pytest.mark.asyncio
    async def test_exhausted_slots_stop_the_repair_rounds(self):
        """★ 根治：本组再也放不进题时**不再追问**（省一次请求，也不逼模型复述代码事实）

        追问一件做不到的事，模型唯一诚实的回答就是"已达每卡上限"—— 那正是真库里
        319 条 `model|code_cap` 的来源。
        """
        batch = [{"content": _thick_content(1)}, {"content": _thick_content(2)}]
        plan = build_question_plan(batch, {"choice": 2}, {"easy": 2}, per_card=1)
        session = _ScriptedSession([_easy_item(1)], [])

        group = await _generate_type_group(
            session=session,
            batch=batch,
            cards_text="x",
            question_type="choice",
            count=2,
            difficulty_quota={"easy": 2},
            plan=plan,
            note_id="n" * 8,
            batch_no=1,
            card_quota={1: 1, 2: 1},
            shared_counts={2: 1},
            repair_rounds=MAX_PLAN_REPAIR_ROUNDS,
        )

        assert session.turn_count == 1, f"卡位已饱和 ⇒ 不该再发追问（实际发了 {session.turn_count} 次）"
        assert group["rounds"] == 1, group

    @pytest.mark.asyncio
    async def test_open_slots_still_get_the_repair_round(self):
        """反向护栏：槽还开着 ⇒ 追问照旧（不许把"省一次请求"当成默认行为）"""
        batch = [{"content": _thick_content(1)}, {"content": _thick_content(2)}]
        plan = build_question_plan(batch, {"choice": 2}, {"easy": 2}, per_card=1)
        session = _RoundScriptSession(
            [
                ([_easy_item(1)], []),  # 第 1 轮只交了 1 道
                ([_easy_item(2, tag="b")], []),  # 追问后补上第 2 道
            ]
        )

        group = await _generate_type_group(
            session=session,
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
            repair_rounds=MAX_PLAN_REPAIR_ROUNDS,
        )

        assert session.turn_count == 2, f"槽还开着 ⇒ 必须追问一次（实际 {session.turn_count} 次）"
        assert len(group["items"]) == 2, group["items"]

    @pytest.mark.asyncio
    async def test_empty_slots_do_not_produce_the_card_cap_entry(self):
        """反向护栏：槽还空着 ⇒ **不许**记"卡位已用满"（判不了就别判）"""
        batch = [{"content": _thick_content(i)} for i in range(1, 4)]
        plan = build_question_plan(batch, {"choice": 3}, {"easy": 1, "hard": 1}, per_card=1)

        group = await _generate_type_group(
            session=_ScriptedSession([_easy_item(1, difficulty="medium")], []),
            batch=batch,
            cards_text="x",
            question_type="choice",
            count=3,
            difficulty_quota={"easy": 1, "hard": 1},
            plan=plan,
            note_id="n" * 8,
            batch_no=1,
            card_quota={1: 1, 2: 1, 3: 1},
            shared_counts={},
            repair_rounds=0,
        )

        assert not [e for e in group["shortfall"] if e.get("cause") == "card_cap"], group["shortfall"]


class TestTaskLevelLedger:
    """★ 审计 §14.3 缺陷 3：任务级账本落 `task_runs.metadata`

    改造前 `shortfall` 唯一落点是 `quiz_items.metadata`（逐行），一个任务的 28 个
    批次只能靠 `(note_id, batch)` 从行上去重拼；`task_runs` 里 15 条出题任务全
    `succeeded`、`error` 为空 ⇒ 从任务表看不出任何"填不满"。
    """

    @staticmethod
    async def _make_task_run(test_db, note_id: str, task_id: str) -> None:
        from app.models.task_run import TaskRun, TaskStatus

        async with test_db() as db:
            db.add(
                TaskRun(
                    task_id=task_id,
                    task_name="app.tasks.understand_tasks.generate_questions_task",
                    note_id=note_id,
                    status=TaskStatus.running,
                    progress=0.1,
                    stage="正在出题",
                )
            )
            await db.commit()

    @staticmethod
    async def _ledger(test_db, task_id: str) -> dict:
        from app.models.task_run import TaskRun

        async with test_db() as db:
            row = (await db.execute(select(TaskRun).where(TaskRun.task_id == task_id))).scalars().first()
            assert row is not None, "task_runs 行不见了"
            return (row.metadata_ or {}).get("quiz_generation") or {}

    @pytest.mark.asyncio
    async def test_hard_chain_allocated_equals_effective(self, test_db, monkeypatch):
        """★ 任务级账本：`hard_chain.allocated_to_groups` 必须等于 `effective`

        这是任务 A 的真库口径（i2 的遗留）：改造前真库 28 批上
        `effective 90 → allocated_to_groups 76`（本仓离线复算是 90 → 80，
        差额口径见汇报）—— "生效配额"与"真的派到组上"之间有一道**只发生在代码里**
        的漏损，而账本把它记成 `group_rounding`。分配改成整批一次之后，两者逐档相等。

        夹具：4 张厚卡 ⇒ `hard_cap=4`，请求 1 道 hard ⇒ 生效 1 道，必须真的派出去。
        """
        contents = [_thick_content(i) for i in range(1, 5)]
        _uid, nid = await _seed(test_db, contents=contents)
        task_id = "task-ledger-hard-chain"
        await TestTaskLevelLedger._make_task_run(test_db, nid, task_id)
        _patch(monkeypatch)

        await _run(nid, version="6", task_id=task_id)

        ledger = await TestTaskLevelLedger._ledger(test_db, task_id)
        chain = ledger["hard_chain"]
        assert chain["effective"] == 1, chain
        assert chain["allocated_to_groups"] == chain["effective"], (
            f"★ 生效配额没落到组上：{chain}（改造前 hard 就是在这里被三次独立取整吃掉的）"
        )
        # 逐档都对（不只 hard）：账本里的 `group_difficulty_mix` 就是逐档列和
        batch = ledger["batches"][0]
        by_level = batch["group_difficulty_mix"]
        assert by_level == batch["plan"]["difficulty_mix"], (
            f"各组实收 {by_level} 与生效配额 {batch['plan']['difficulty_mix']} 不等"
        )

    @pytest.mark.asyncio
    async def test_batch_summary_lands_in_task_runs_metadata(self, test_db, monkeypatch):
        """★ 端到端：每批 plan_meta + shortfall 汇总写进 `task_runs.metadata`"""
        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 4)])
        task_id = "task-ledger-0001"
        await self._make_task_run(test_db, nid, task_id)
        _patch(monkeypatch)

        await _run(nid, version="6", task_id=task_id)

        ledger = await self._ledger(test_db, task_id)
        assert ledger, "任务级账本没落库"
        assert ledger["schema"] == 1
        assert ledger["note_id"] == nid
        assert ledger["quota_mode"] is True
        assert ledger["batches_total"] == 1 and ledger["batches_recorded"] == 1
        assert ledger["questions_total"] == 3

        batch = ledger["batches"][0]
        assert batch["batch"] == 1 and batch["status"] == "ok"
        # 「该批的 plan_meta」—— 不是逐题重复
        assert batch["plan_meta"]["per_card"] == 1
        assert {"hard_requested", "hard_cap"} <= set(batch["plan_meta"])
        # 「该批的 shortfall 汇总」—— 按来源/维度/归因计数 + 可量化缺口
        sf = batch["shortfall"]
        assert sf["total"] >= 1, "3 张薄卡 + 1 道 hard 配额 ⇒ 至少一条说明"
        assert set(sf) >= {"total", "by_source", "by_dim", "by_cause", "unquantified", "missing"}
        assert sf["by_source"].get("code"), sf
        assert sf["missing"].get("difficulty_mix.hard") == 1, sf
        # 汇总**不是**逐题重复：条目本身不进任务级账本（它在 quiz_items.metadata 里）
        assert "entries" not in sf
        # 供需链（hard: 请求 → 封顶 → 生效 → 分组 → 实际）
        assert ledger["hard_chain"]["requested"] == 1
        assert ledger["hard_chain"]["actual"] == 0

    @pytest.mark.asyncio
    async def test_task_ledger_is_idempotent_and_keeps_other_keys(self, test_db, monkeypatch):
        """★ 幂等：同一份账本写两次 ⇒ 同一份文档（覆盖，不追加）；别的键不被抹掉"""
        from app.models.task_run import TaskRun
        from app.tasks.understand_tasks import _build_task_ledger, _write_task_ledger

        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 3)])
        task_id = "task-ledger-0002"
        await self._make_task_run(test_db, nid, task_id)
        async with test_db() as db:
            row = (await db.execute(select(TaskRun).where(TaskRun.task_id == task_id))).scalars().first()
            row.metadata_ = {"other_writer": {"kept": True}}  # 别的写入方
            await db.commit()
        _patch(monkeypatch)

        await _run(nid, version="6", task_id=task_id)
        first = await self._ledger(test_db, task_id)

        ledger = _build_task_ledger(
            note_id=nid,
            prompt_version="6",
            quota_mode=True,
            batch_total=1,
            plan_summary=[],
            failed_batches=[],
            questions_total=0,
        )
        await _write_task_ledger(task_id, ledger)
        await _write_task_ledger(task_id, ledger)
        async with test_db() as db:
            row = (await db.execute(select(TaskRun).where(TaskRun.task_id == task_id))).scalars().first()
            doc = dict(row.metadata_ or {})
        assert doc["quiz_generation"] == ledger, "覆盖写：第二次写入必须逐字等于第一次"
        assert doc["other_writer"] == {"kept": True}, f"metadata 里别的键被抹掉了：{doc}"
        assert first and first["note_id"] == nid

    @pytest.mark.asyncio
    async def test_batch_without_task_id_still_writes_row_ledger(self, test_db, monkeypatch):
        """反向护栏：没有 task_id（脚本/直调）⇒ 逐行账本照旧、任务级那份跳过"""
        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 3)])
        _patch(monkeypatch)

        await _run(nid, version="6")  # 不传 task_id

        rows = await _rows(test_db, nid)
        assert rows
        assert (rows[0].metadata_ or {}).get("shortfall") is not None

    def test_failed_batches_are_listed_in_the_ledger(self):
        """★ 失败批次也必须出现在账本里（"4 批只记了 3 批"本身就是要记账的事实）"""
        from app.tasks.understand_tasks import _build_task_ledger

        ledger = _build_task_ledger(
            note_id="note-x",
            prompt_version="6",
            quota_mode=True,
            batch_total=2,
            plan_summary=[
                {
                    "batch": 1,
                    "plan": {"question_types": {"choice": 1}, "difficulty_mix": {"easy": 1}},
                    "actual": {"question_types": {"choice": 1}, "difficulty_mix": {"easy": 1}},
                    "plan_meta": {"per_card": 1, "hard_requested": 0, "hard_cap": 0},
                    "group_difficulty_mix": {"easy": 1},
                    "questions": 1,
                    "shortfall": [],
                    "card_coverage": {"with_questions": 1, "total": 1},
                }
            ],
            failed_batches=[2],
            questions_total=1,
        )

        assert [b["batch"] for b in ledger["batches"]] == [1, 2], ledger["batches"]
        assert ledger["batches"][1]["status"] == "failed"
        assert ledger["batches"][1]["questions"] == 0
        assert ledger["batches_recorded"] == 2, "失败批次也算'记到了'（否则总数永远对不上）"
        assert ledger["failed_batches"] == [2]


class TestGroupQuotaLandsOnGroups:
    """★ 批次生效配额**必须真的落到组上**（审计丙 C-12 / i2 §(d) 的遗留）

    ## 缺陷形态

    `QuestionPlan.difficulty_quota_for()` 原先给**每个题型组各算一次** `_allocate_quota`，
    三组各自取整 ⇒ 批次生效配额被三次独立取整打散。真库现场（`5dd2c8ce` 批次 4）：
    4 卡 / `per_card=1` / 生效 `{easy:1, medium:2, hard:1}`，

    | 组（本组道数） | 改造前各组配额 |
    |---|---|
    | choice（2） | `{easy:1, medium:1}` |
    | fill_blank（1） | `{medium:1}` |
    | short_answer（1） | `{medium:1}` |
    | **合计** | **hard=0 / medium=3** |

    ⇒ 提示词里没有任何组收到 hard，模型当然一道都不交，`eff_hard=1 → act=0`、
    `shortfall=[]`。真库 28 个批次里 15 个「批次×档位」被这样吃掉（hard 少 11 处），
    `hard_chain` 上表现为 `effective 90 → allocated_to_groups 76`。

    ## 修法（本类逐条钉住）

    `_allocate_difficulty_by_group()` **整批一次**分配（二维最大余数法），
    `hard` 还受"该组落在厚卡上的槽数"约束（否则派给只有薄卡槽的组，会被
    `_cap_difficulty` 降级 = 等于没分）。

    | 判据 | 用例 |
    |---|---|
    | ① 逐档：各组之和 == 生效配额 | `test_column_sums_equal_the_batch_quota` |
    | ② 逐组：各档之和 == 该组题数 | `test_row_sums_equal_the_group_size` |
    | ③ 确定性：同输入同输出 | `test_allocation_is_deterministic` |
    | ④ 单组：与改造前**逐字相同** | `test_single_group_is_byte_identical_to_the_old_call` |
    | hard 派给**有厚卡槽**的组 | `test_hard_goes_to_a_group_that_owns_thick_slots` |
    | 退化：容量不够 ⇒ 放宽 + WARNING | `test_capacity_shortage_relaxes_instead_of_dropping` |
    | 端到端：配额进提示词、实际产出 hard | `test_hard_quota_reaches_the_model_and_survives` |
    | 账本：配额落地时**不再**有 `group_rounding` 条目 | `test_no_group_rounding_entry_when_the_quota_lands` |
    """

    #: 真库 `5dd2c8ce` 批次 4 的形状（4 卡 / per_card=1 / 生效 {easy:1, medium:2, hard:1}）
    REAL_CASE = (
        {"choice": 2, "fill_blank": 1, "short_answer": 1},
        {"easy": 1, "medium": 2, "hard": 1},
    )

    def _column_sums(self, result: Dict[str, Dict[str, int]]) -> Dict[str, int]:
        cols: Dict[str, int] = {}
        for quota in result.values():
            for level, count in quota.items():
                cols[level] = cols.get(level, 0) + int(count)
        return cols

    def test_column_sums_equal_the_batch_quota(self):
        """★ 不变量①：逐档 `sum_g 各组配额 == effective[档]`（配额一分不丢）"""
        cases = [
            self.REAL_CASE,
            ({"choice": 2, "fill_blank": 1, "short_answer": 1}, {"easy": 2, "medium": 1, "hard": 1}),
            ({"choice": 3, "fill_blank": 3, "short_answer": 3}, {"easy": 3, "medium": 3, "hard": 3}),
            ({"choice": 5, "fill_blank": 2}, {"easy": 1, "medium": 5, "hard": 1}),
            ({"choice": 10, "fill_blank": 1, "short_answer": 1}, {"medium": 9, "hard": 3}),
            ({"choice": 4, "fill_blank": 4}, {"easy": 4, "medium": 4}),
        ]
        for types, effective in cases:
            result = _allocate_difficulty_by_group(types, effective, None)
            assert self._column_sums(result) == effective, f"{types} × {effective} ⇒ {result}"

    def test_row_sums_equal_the_group_size(self):
        """★ 不变量②：逐组 `sum_档 该组配额 == types[组]`（每组道数不变）"""
        cases = [
            self.REAL_CASE,
            ({"choice": 2, "fill_blank": 1, "short_answer": 1}, {"easy": 2, "medium": 1, "hard": 1}),
            ({"choice": 3, "fill_blank": 3, "short_answer": 3}, {"easy": 3, "medium": 3, "hard": 3}),
            ({"choice": 5, "fill_blank": 2}, {"easy": 1, "medium": 5, "hard": 1}),
            ({"choice": 10, "fill_blank": 1, "short_answer": 1}, {"medium": 9, "hard": 3}),
            ({"choice": 4, "fill_blank": 4}, {"easy": 4, "medium": 4}),
        ]
        for types, effective in cases:
            result = _allocate_difficulty_by_group(types, effective, None)
            rows = {group: sum(quota.values()) for group, quota in result.items()}
            assert rows == types, f"{types} × {effective} ⇒ {result}"

    def test_column_sums_do_not_depend_on_the_capacity_weights(self):
        """★ 不变量①的**容量无关性**：换任何一份容量表，逐档合计都不变

        为什么这条重要：真库 28 批的**离线复算**只能拿到 `types` 与
        `effective_difficulties`（`quiz_items.metadata` 里没有"批内第 k 张卡是哪张"
        的映射 ⇒ 复算不出 `hard_slots_by_type`）。如果容量会影响列和，
        "改造后 `allocated_to_groups == effective`"这句话就只对**能算容量**的场景成立，
        真库复算也就无从谈起。这条用例把它钉成"与容量无关"。
        """
        types, effective = self.REAL_CASE
        cap_vectors = [
            None,
            {"choice": 0, "fill_blank": 0, "short_answer": 0},
            {"choice": 1, "fill_blank": 0, "short_answer": 0},
            {"choice": 0, "fill_blank": 1, "short_answer": 0},
            {"choice": 2, "fill_blank": 1, "short_answer": 1},
            {"choice": 1, "fill_blank": 1, "short_answer": 1},
        ]
        for caps in cap_vectors:
            result = _allocate_difficulty_by_group(types, effective, caps)
            assert self._column_sums(result) == effective, f"caps={caps} ⇒ {result}"
            rows = {group: sum(quota.values()) for group, quota in result.items()}
            assert rows == types, f"caps={caps} ⇒ {result}"

    def test_allocation_is_deterministic(self):
        """★ 不变量③：同一输入两次必须得到同一份配额（否则"计划 vs 实际"是随机数）"""
        types, effective = self.REAL_CASE
        first = _allocate_difficulty_by_group(types, effective, {"choice": 1})
        second = _allocate_difficulty_by_group(types, effective, {"choice": 1})
        assert first == second
        # 键序也要稳定（`plan.types` 的声明顺序决定模型看到的顺序）
        assert list(first) == list(types)

    def test_single_group_is_byte_identical_to_the_old_call(self):
        """★ 不变量④：单组时与改造前**逐字相同** —— 走的是同一个 `_allocate_quota` 调用

        单组没有"组间"可分，容量约束也无处施力（唯一那个组必须接住全部配额），
        所以这里刻意保留老路径：这一条是"改造不动存量"的防回归线。
        """
        cases = [
            ({"choice": 4}, {"easy": 1, "medium": 2, "hard": 1}),
            ({"choice": 4}, {"easy": 3, "medium": 3, "hard": 1}),  # 总和不等于组内道数
            ({"choice": 7}, {"easy": 1, "medium": 2, "hard": 1}),
            ({"choice": 30}, {"easy": 8, "medium": 15, "hard": 7}),
            ({"choice": 3}, {"hard": 5}),
        ]
        for types, effective in cases:
            count = sum(types.values())
            old = _allocate_quota(effective, count)
            new = _allocate_difficulty_by_group(types, effective, {"choice": 0})
            assert new == {"choice": old}, f"单组回归：{types} × {effective} ⇒ {new}，改造前是 {old}"

    def test_hard_goes_to_a_group_that_owns_thick_slots(self):
        """★ hard 派给**有厚卡槽**的组：否则 `_cap_difficulty` 会把它降级 = 等于没分

        夹具刻意让"纯边际分配"与"有容量约束的分配"给出**不同答案**，否则这条用例
        对"摘掉容量约束"这种改法没有牙（实测：只用 `REAL_CASE` 时摘掉约束仍然全绿）：

        | 组 | 题数 | 纯边际法给 hard？ | 厚卡槽数 |
        |---|---|---|---|
        | `choice` | 3 | **是**（余数 3 最大、下标最小） | **0**（3 个槽全在薄卡上） |
        | `fill_blank` | 1 | 否 | **1** |

        ⇒ 4 卡（前 3 张薄、第 4 张厚）× 每卡 1 道时，`choice` 的槽全在薄卡上，
        hard 必须改派 `fill_blank`。不这样做的话，分配器会把 hard 派给薄卡组、
        被 `_cap_difficulty` 降级后又把账记到 `content_insufficient`
        （"卡片不够厚"）头上 —— 那是分配器自己造的假红。
        """
        result = _allocate_difficulty_by_group(
            {"choice": 3, "fill_blank": 1},
            {"easy": 1, "medium": 2, "hard": 1},
            {"choice": 0, "fill_blank": 1},
        )
        assert result["fill_blank"].get("hard") == 1, f"hard 派给了没有厚卡槽的组：{result}"
        assert "hard" not in result["choice"], result
        assert sum(result["choice"].values()) == 3 and sum(result["fill_blank"].values()) == 1, result

        # 反向基准：真库 `5dd2c8ce` b4 的形状 —— 只有 `choice` 有厚卡槽，hard 就落在 `choice`
        types, effective = self.REAL_CASE
        landed = _allocate_difficulty_by_group(types, effective, {"choice": 1, "fill_blank": 0, "short_answer": 0})
        assert landed["choice"].get("hard") == 1, landed
        assert "hard" not in landed["fill_blank"], landed
        assert "hard" not in landed["short_answer"], landed

    def test_capacity_shortage_relaxes_instead_of_dropping(self, caplog):
        """★ 退化行为：容量之和 < hard 配额 ⇒ 放宽约束并 WARNING（**不许**静默丢配额）

        正常不可达（`hard_cap` 与"厚卡槽数"同源，都按 `per_card × 厚卡数` 算），
        但分配器被改坏 / `_allocate_card_slots` 留下缺口时会走到这里：
        宁可把 hard 派到一个撑不住它的组（下游 `_cap_difficulty` 会降级并记账），
        也不能让"生效配额 1 道 hard"凭空消失。
        """
        types, effective = self.REAL_CASE
        with caplog.at_level("WARNING"):
            result = _allocate_difficulty_by_group(types, effective, {"choice": 0, "fill_blank": 0, "short_answer": 0})
        assert self._column_sums(result) == effective, f"配额被吞了：{result}"
        assert any("放宽容量约束" in record.getMessage() for record in caplog.records), [
            record.getMessage() for record in caplog.records
        ]

    def test_size_mismatch_falls_back_to_the_old_behaviour(self, caplog):
        """退化行为：`sum(types) != sum(effective)` ⇒ 退回"每组各算一次"并 WARNING

        生产不可达（两者都由 `total` 派生），但一旦不成立，不变量①②无法同时满足；
        此时**不静默改语义**，退回改造前的逐组行为，让差额继续由
        `group_rounding` 记账（而不是硬凑一个看起来合规的矩阵）。
        """
        types = {"choice": 2, "fill_blank": 1, "short_answer": 1}
        effective = {"easy": 1, "medium": 2, "hard": 1}  # 合计 4 == 4，先确认基线成立
        assert _allocate_difficulty_by_group(types, effective, None)
        with caplog.at_level("WARNING"):
            result = _allocate_difficulty_by_group(types, {"easy": 1, "medium": 2, "hard": 3}, None)
        expected = {
            group: _allocate_quota({"easy": 1, "medium": 2, "hard": 3}, count) for group, count in types.items()
        }
        assert result == expected, result
        assert any("退回每组各算一次" in record.getMessage() for record in caplog.records)

    @pytest.mark.asyncio
    async def test_hard_quota_reaches_the_model_and_survives(self, test_db, monkeypatch):
        """★ 端到端：4 张厚卡 ⇒ hard 配额真的进提示词，且实际产出 1 道 hard

        改造前同一夹具（生效 `{easy:1, medium:2, hard:1}`、题型 2:1:1）：
        `choice` 拿到 `{easy:1, medium:1}`、另两组各 `{medium:1}` ⇒ **hard=0**，
        模型一道 hard 都不会交。改造后 hard 落在 `choice`，`choice` 的两个槽都在厚卡上
        ⇒ 交出来的 hard 撑得住 `_cap_difficulty`，`actual.hard == 1`。
        """
        contents = [_thick_content(i) for i in range(1, 5)]
        _uid, nid = await _seed(test_db, contents=contents)
        factory = _patch(monkeypatch)

        await _run(nid, version="6")

        rows = await _rows(test_db, nid)
        assert rows
        meta = rows[0].metadata_ or {}
        assert meta["plan"]["difficulty_mix"].get("hard") == 1, f"夹具前提：生效配额里必须有 1 道 hard：{meta['plan']}"
        # 配额真的下发了：`plan_meta` 里逐组配额，逐档列和 == 生效配额
        by_group = (meta.get("plan_meta") or {}).get("difficulty_quota_by_group") or {}
        cols: Dict[str, int] = {}
        for quota in by_group.values():
            for level, count in quota.items():
                cols[level] = cols.get(level, 0) + count
        assert cols == meta["plan"]["difficulty_mix"], f"配额没落到组上：{by_group}"
        assert cols.get("hard") == 1, f"hard 配额没落到任何组上：{by_group}"
        # 提示词里真的出现了 hard（模型看得到的才算下发）——
        # 替身从**系统提示词**里解析配额，所以"某个会话被告知 hard×1"就是证据。
        assert any(session.difficulty_quota.get("hard") == 1 for session in factory.sessions), [
            session.difficulty_quota for session in factory.sessions
        ]
        # 实际产出
        actual = meta["actual"]["difficulty_mix"]
        assert actual.get("hard") == 1, f"生效配额 hard=1，实际 {actual}（改造前这里是 0）"

    @pytest.mark.asyncio
    async def test_no_group_rounding_entry_when_the_quota_lands(self, test_db, monkeypatch):
        """★ 账本：配额真的落地时**不该**再有 `group_rounding` 条目（别重复记）

        i2 加的 `group_rounding` 账是"分配器把配额吃掉"的**防回归**判据。
        分配修好之后它必须为空 —— 否则同一件事会被记两遍：一遍"取整吃掉 hard"、
        一遍"卡片不够厚"，而后者才是真的（如果模型把 hard 挂在薄卡上的话）。
        """
        contents = [_thick_content(1)] + [_short_content(i) for i in range(2, 5)]
        _uid, nid = await _seed(test_db, contents=contents)
        _patch(monkeypatch)

        await _run(nid, version="6")

        rows = await _rows(test_db, nid)
        assert rows
        meta = rows[0].metadata_ or {}
        assert meta["plan"]["difficulty_mix"].get("hard") == 1, f"夹具前提：{meta['plan']}"
        entries = [e for e in (meta.get("shortfall") or []) if e.get("cause") == "group_rounding"]
        assert entries == [], f"配额已经落地，不该再记取整账：{entries}"
        # 反过来确认"落地"这件事本身：逐档列和 == 生效配额
        by_group = (meta.get("plan_meta") or {}).get("difficulty_quota_by_group") or {}
        cols: Dict[str, int] = {}
        for quota in by_group.values():
            for level, count in quota.items():
                cols[level] = cols.get(level, 0) + count
        assert cols == meta["plan"]["difficulty_mix"], by_group


class TestGroupRoundingLedgerIsDefensive:
    """`_group_rounding_deltas` 保留为**防回归**判据（分配器被改坏时差额仍要进账本）

    改造后 `allocated_diffs` 与 `effective_difficulties` 逐档相等 ⇒ 这个函数在正常
    调用下返回空 dict。但它不能删：那条不变量只有**运行时**才复核得到
    （静态看代码看不出"某个组被跳过"）。
    """

    def _plan(self, effective: Dict[str, int]) -> QuestionPlan:
        return QuestionPlan(
            types={"choice": 2, "fill_blank": 1, "short_answer": 1},
            difficulties=dict(effective),
            effective_difficulties=dict(effective),
            per_card=1,
            total=sum(effective.values()),
            hard_requested=effective.get("hard", 0),
            hard_cap=effective.get("hard", 0),
        )

    def test_no_delta_when_the_quota_lands(self):
        """正常路径：实收 == 生效 ⇒ 没有条目"""
        plan = self._plan({"easy": 1, "medium": 2, "hard": 1})
        assert _group_rounding_deltas(plan, {"easy": 1, "medium": 2, "hard": 1}) == {}

    def test_both_directions_are_reported(self):
        """两个方向都要报：丢的那一档（负数）与接盘的那一档（正数）

        真库改造前的现场就是这个形状（`5dd2c8ce` b4：hard −1 / medium +1）。
        只报一边的话，"计划 medium=2 / 实得 medium=3"会被读成"模型多产出了 1 道"。
        """
        plan = self._plan({"easy": 1, "medium": 2, "hard": 1})
        deltas = _group_rounding_deltas(plan, {"easy": 1, "medium": 3})
        assert deltas == {"medium": 1, "hard": -1}, deltas


# ---------------------------------------------------------------------------
# 9. 2026-11-23（K2 §7.1 实测之后）：**一次 LLM 调用最多带几张卡**
# ---------------------------------------------------------------------------
#
# ## 为什么单列一节
#
# K2 的逐环实验把因果钉死：**真实发出的那个请求体**（30 卡 / `max_tokens=16384`）
# 直连重放 900s 也没返回；同一 system prompt 只把知识点从 15 降到 3 ⇒ 58.1s 拿到
# 合法 JSON（`_agenttmp/ai-audit/k2-full-rerun/REPORT.md` §7.1）。
# ⇒ 旋钮是"一次请求带几张卡"，不是超时、不是 `max_tokens`、不是 `response_format`。
#
# 这一节钉四件事：
# 1. 切法**确定**（同输入同子批）且连续；
# 2. 拆批**不丢账**：道数与逐档配额在子批之间逐档守恒；
# 3. `hard` 只出现在**真的含厚卡**的子批里（子批级容量）—— 这也是本轮对
#    `hard_slots_by_type` 那层"只约束到题型组"的补位；
# 4. 调用次数可量化（15 卡 / 30 卡，改造前 vs 改造后）。


class TestCardChunks:
    """纯函数层：切法与配额分配"""

    @staticmethod
    def _batch(thick: set[int], size: int = 30) -> List[dict]:
        """`thick` 里的卡号是 ≥120 字的厚卡，其余是 44 字的薄卡"""
        return [{"content": _thick_content(i) if i in thick else _short_content(i)} for i in range(1, size + 1)]

    def test_sub_batches_are_consecutive_and_deterministic(self):
        """★ 切法：连续、每块 ≤ N、同输入同输出（否则"计划 vs 实际"不可复算）"""
        numbers = list(range(1, 16))
        for limit in (1, 3, 4, 5, 30):
            chunks = _chunk_card_numbers(numbers, limit)
            assert [k for chunk in chunks for k in chunk] == numbers, "必须是把原序列按序切开"
            assert all(len(chunk) <= limit for chunk in chunks), (limit, chunks)
            assert max(len(chunk) for chunk in chunks) == min(limit, len(numbers))
            assert _chunk_card_numbers(numbers, limit) == chunks, "两次调用的切法必须一样"

    def test_quota_is_conserved_across_sub_calls(self):
        """★ 拆批不丢账：逐档 `sum(子批配额) == 该组配额`、`sum(子批道数) == 槽数`

        真库形态（`9948c4e1` 批次 1 的离线复算）：30 卡里只有第 3/8/23/25/29 张
        是厚卡，组配额 `choice{easy4, medium9, hard2}` / `fill{easy2,med5,hard1}` /
        `short{easy2,med3,hard2}`。
        """
        batch = self._batch({3, 8, 23, 25, 29})
        plan = build_question_plan(batch, dict(DEFAULT_QUESTION_TYPE_MIX), dict(DEFAULT_DIFFICULTY_MIX), per_card=1)
        group_quotas = plan.difficulty_quota_by_group()
        for qtype, count in plan.types.items():
            slots = plan.slots_for(qtype)
            calls, adjustments = _plan_chunked_calls(
                question_type=qtype, group_quota=group_quotas[qtype], group_slots=slots, batch=batch, max_cards=3
            )
            assert sum(call.count for call in calls) == count, (qtype, [c.count for c in calls], count)
            assert sum(call.count for call in calls) == sum(slots.values()), "道数必须等于槽数"
            for level, want in group_quotas[qtype].items():
                got = sum(int(call.difficulty_quota.get(level, 0) or 0) for call in calls)
                assert got == want, f"{qtype} 的 {level} 配额在子批之间丢了：{got} != {want}"
            assert adjustments == [], f"这一批每个子批都有厚卡可放 hard，不该有调整条目：{adjustments}"

    def test_hard_only_lands_on_sub_batches_with_thick_cards(self):
        """★ 子批级容量：**没有厚卡的子批一道 hard 都不请求**

        这是本轮新增的那一层。`hard_slots_by_type` 只回答"哪个**题型组**有厚卡槽"，
        回答不了"组里**哪几张卡**" —— 30 卡批次的 choice 组拿到 `hard×2`，而 15 个槽里
        只有 2 张卡是厚的，模型无从知道那 2 道该落在哪。拆到 3 张卡一个子批之后，
        "这一小批里有没有厚卡"就是可判的，于是 hard 只会出现在含厚卡的子批里。
        """
        batch = self._batch({3, 8, 23, 25, 29})
        plan = build_question_plan(batch, dict(DEFAULT_QUESTION_TYPE_MIX), dict(DEFAULT_DIFFICULTY_MIX), per_card=1)
        group_quotas = plan.difficulty_quota_by_group()
        for qtype in plan.types:
            calls, _ = _plan_chunked_calls(
                question_type=qtype,
                group_quota=group_quotas[qtype],
                group_slots=plan.slots_for(qtype),
                batch=batch,
                max_cards=3,
            )
            for call in calls:
                thick_inside = [
                    k for k in call.card_indices if len(str(batch[k - 1]["content"])) >= HARD_MIN_CONTENT_CHARS
                ]
                if int(call.difficulty_quota.get("hard", 0) or 0) > 0:
                    assert thick_inside, f"子批 {call.span} 没有厚卡却被要求出 hard"

    def test_thin_only_group_never_asks_for_hard(self):
        """★ 用例（b）：**全薄卡**的组 ⇒ 请求里 `hard=0`（整批 + 每个子批都是 0）"""
        batch = self._batch(set())
        plan = build_question_plan(batch, dict(DEFAULT_QUESTION_TYPE_MIX), dict(DEFAULT_DIFFICULTY_MIX), per_card=1)
        assert plan.hard_cap == 0, "夹具前提：这批卡一张厚卡都没有"
        for qtype in plan.types:
            calls, adjustments = _plan_chunked_calls(
                question_type=qtype,
                group_quota=plan.difficulty_quota_by_group()[qtype],
                group_slots=plan.slots_for(qtype),
                batch=batch,
                max_cards=3,
            )
            assert all(int(c.difficulty_quota.get("hard", 0) or 0) == 0 for c in calls), (
                f"{qtype} 在薄卡组上请求了 hard：{[c.difficulty_quota for c in calls]}"
            )
            assert adjustments == [], "整批配额里本来就没有 hard ⇒ 不需要额外的调整条目"

    def test_one_thick_card_caps_hard_at_one(self):
        """★ 用例（b）的另一半：子批里**含 1 张厚卡** ⇒ 该子批的 `hard ≤ 1`（per_card=1）"""
        batch = self._batch({1}, size=5)
        # 5 卡、每卡 1 道、只要 choice ⇒ 题单把 5 个槽全给 choice（1..5）
        plan = build_question_plan(batch, {"choice": 5}, {"easy": 4, "hard": 1}, per_card=1)
        calls, adjustments = _plan_chunked_calls(
            question_type="choice",
            group_quota={"easy": 4, "hard": 1},
            group_slots=plan.slots_for("choice"),
            batch=batch,
            max_cards=3,
        )
        assert [c.span for c in calls] == ["1–3", "4–5"], [c.span for c in calls]
        hard_by_call = [int(c.difficulty_quota.get("hard", 0) or 0) for c in calls]
        # 厚卡只有第 1 张、且落在第一个子批 ⇒ hard 只能给第一个子批 1 道（不超过它的厚卡槽数）
        assert hard_by_call == [1, 0], hard_by_call
        assert sum(hard_by_call) == 1
        assert adjustments == []

    def test_hard_on_a_thin_chunk_is_suppressed_and_booked(self):
        """★ 兜底：子批里**没有厚卡**而配额里有 hard ⇒ 不请求，并记一条 `source="code"` 的账

        正常不可达（容量分配会先把 hard 派给含厚卡的子批）；这条钉的是"万一分配器
        漂移/被改坏"，也钉住**账不会凭空消失**：hard 退回 medium，同时进 `shortfall`。
        """
        batch = [{"content": _short_content(i)} for i in range(1, 4)]
        calls, adjustments = _plan_chunked_calls(
            question_type="choice",
            group_quota={"medium": 2, "hard": 1},
            group_slots={1: 1, 2: 1, 3: 1},
            batch=batch,
            max_cards=3,
        )
        assert len(calls) == 1
        assert int(calls[0].difficulty_quota.get("hard", 0) or 0) == 0, calls[0].difficulty_quota
        assert calls[0].difficulty_quota.get("medium") == 3, "退回的那 1 道并入 medium（不许凭空消失）"
        assert calls[0].hard_suppressed == 1
        assert len(adjustments) == 1, adjustments
        entry = adjustments[0]
        assert entry["source"] == "code" and entry["dim"] == "difficulty_mix" and entry["key"] == "hard"
        assert entry["missing"] == 1
        assert CHUNK_HARD_SUPPLY_REASON.split("{")[0].strip() in entry["reason"], entry["reason"]

    def test_call_count_matrix_is_frozen(self):
        """★ 成本量化：15 卡 / 30 卡两种批次的**调用次数**（改造前 vs 改造后）

        改造前：每批恰好 `len(plan.types)` 次（= 3 次，不含覆盖补齐）。
        改造后：`Σ_题型 ceil(该题型槽数 / N)`（N = 3，默认）。

        为什么写死数字：它就是"这一批要花多少钱/多久"的口径，随任何一次算法改动都会变。
        """
        assert _quiz_max_cards_per_call() == 3, "默认值变了 ⇒ 下表全部作废，请重算"
        expected = {
            # 卡数: (改造前, 改造后 N=3)
            15: (3, 7),
            30: (3, 11),
        }
        for card_count, (before, after) in expected.items():
            batch = self._batch({3, 8} if card_count == 15 else {3, 8, 23, 25, 29}, size=card_count)
            plan = build_question_plan(batch, dict(DEFAULT_QUESTION_TYPE_MIX), dict(DEFAULT_DIFFICULTY_MIX), per_card=1)
            total = 0
            for qtype in plan.types:
                calls, _ = _plan_chunked_calls(
                    question_type=qtype,
                    group_quota=plan.difficulty_quota_by_group()[qtype],
                    group_slots=plan.slots_for(qtype),
                    batch=batch,
                    max_cards=3,
                )
                total += len(calls)
            assert len(plan.types) == before, f"{card_count} 卡：改造前应为 {before} 次"
            assert total == after, f"{card_count} 卡：改造后应为 {after} 次，实际 {total}"
            # 拆得比 3 次多、但每次只带 ≤3 张卡：这就是"用调用次数换不再超时"的定价
            assert total > before

    def test_max_cards_is_clamped(self):
        """配置越界要被**钳位**（不是让 0 张/负数进入分块算法）"""
        from app.config import QUIZ_BATCH_SIZE, Settings

        assert Settings(llm_quiz_max_cards_per_call=0).llm_quiz_max_cards_per_call == 1
        assert Settings(llm_quiz_max_cards_per_call=999).llm_quiz_max_cards_per_call == QUIZ_BATCH_SIZE


class TestChunkingEndToEnd:
    """端到端：每个请求真的只带 ≤N 张卡，而 `plan`/`actual` 仍是**整批**口径"""

    @pytest.mark.asyncio
    async def test_every_request_carries_at_most_max_cards(self, test_db, monkeypatch):
        """★ 30 卡批次 ⇒ 每个会话的**首条** user 文本里 ≤3 个知识点（K2 的超时就是 30 个）"""
        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 31)])
        factory = _patch(monkeypatch)

        await _run(nid, version="6")

        limit = _quiz_max_cards_per_call()
        assert factory.sessions, "没有发生任何 LLM 调用"
        widths = [session.asked[0].count("--- 知识点 ") for session in factory.sessions]
        assert max(widths) <= limit, f"有请求带了 {max(widths)} 张卡（上限 {limit}）：{widths}"
        # 每张卡都在**某个**请求里出现过（拆批没有漏卡）
        assert sum(widths) >= 30 * 3 or sum(widths) >= 30, widths
        # 真正拆开了：30 卡 × 2:1:1 ⇒ 11 次（3 个题型组被切成 5/3/3）
        assert len(factory.sessions) == 11, [s.question_type for s in factory.sessions]

    @pytest.mark.asyncio
    async def test_plan_and_actual_are_still_batch_level(self, test_db, monkeypatch):
        """★ `plan` / `actual` 仍是**整批**口径，子调用次数只在 `plan_meta` 里

        为什么必须保持整批：`quiz_items.metadata.plan` 的形状是 D2 的
        `quiz_plan_vs_actual` 契约，按"子调用"记账会让同一批的 30 行各带一份不同的
        小计划，"计划 30 道 / 实得 30 道"这条对比就再也比不出来。
        """
        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 31)])
        _patch(monkeypatch)

        await _run(nid, version="6")

        rows = await _rows(test_db, nid)
        assert len(rows) == 30, f"30 张卡应当出 30 道题，实际 {len(rows)}"
        meta = rows[0].metadata_ or {}
        assert sum(meta["plan"]["question_types"].values()) == 30, meta["plan"]
        assert sum(meta["actual"]["question_types"].values()) == 30, meta["actual"]
        # 拆批的事实写在 plan_meta（子调用次数 > 题型组数 = 拆过）
        assert meta["plan_meta"]["cards_per_call"] == _quiz_max_cards_per_call()
        assert meta["plan_meta"]["sub_calls"] == 11, meta["plan_meta"]["sub_calls"]
        assert set(meta["plan_meta"]["sub_calls_by_type"]) == {"choice", "fill_blank", "short_answer"}


# ---------------------------------------------------------------------------
# 10. （2026-11-23 M3）账本少报：`sub_calls`（子调用格）≠ `api_calls`（实际请求数）
# ---------------------------------------------------------------------------
#
# ## 缺陷形态
#
# `sub_calls` 数的是**子调用格**（每题型的每个拆批算一次）。但一次子调用里可能
# 还发了不止一个请求：`_generate_type_group` 的**差额重问**（初次 + 至多
# `MAX_PLAN_REPAIR_ROUNDS` 轮）逐格记在 `calls[].rounds` 上。
#
# 真库单篇实测（`9948c4e1`）：账本 18 次、`llm_calls` 19 条 —— 差的 1 次就是
# 某一格重问过一轮。汇总层（`plan_meta`）此前只有 `sub_calls`，于是"花了多少钱"
# 与"账本说发了几次"永远差一个说不清的数。
#
# 修法：**只新增** `api_calls = Σ calls[].rounds`，`sub_calls` 的语义一个字不动。
# 两条用例分别钉住"重问要算进去"与"没重问时两者相等"（否则一个恒等式的实现
# 也能让第一条绿）。


class TestApiCallsAccounting:
    @pytest.mark.asyncio
    async def test_repair_round_is_counted_as_an_api_call(self, test_db, monkeypatch):
        """★ 有一格重问过 ⇒ `api_calls` 比 `sub_calls` 多 1（真库 18 vs 19 的形状）"""

        def responder(session: _FakePlanSession, round_index: int) -> Optional[str]:
            if session.question_type == "fill_blank" and round_index == 0:
                # 第 1 轮"只会四选一" ⇒ 题型不符 ⇒ 触发差额重问（同一格第 2 次请求）
                payload = json.loads(session._payload(round_index))
                for item in payload["questions"]:
                    item["question_type"] = "choice"
                return json.dumps(payload, ensure_ascii=False)
            return None

        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 6)])
        task_id = "task-ledger-api-calls"
        await TestTaskLevelLedger._make_task_run(test_db, nid, task_id)
        _patch(monkeypatch, responder)

        await _run(nid, version="6", task_id=task_id)

        rows = await _rows(test_db, nid)
        assert rows
        plan_meta = (rows[0].metadata_ or {})["plan_meta"]
        # 5 卡 × 每卡 1 道 × 默认 2:1:1 ⇒ 3 个子调用格（choice 3 卡一格、fill 1 卡、short 1 卡）
        assert plan_meta["sub_calls"] == 3, plan_meta["sub_calls"]
        # fill_blank 那格重问过一轮 ⇒ 实际 4 次请求。旧账本只会说 3。
        assert plan_meta["api_calls"] == 4, plan_meta["api_calls"]
        assert plan_meta["api_calls"] > plan_meta["sub_calls"], (
            "重问没进汇总层 —— 这正是 M3 抓到的'实际 19 次、账本 18 次'"
        )
        # 任务级账本同样要能直接读到这个数（不用跨批次手工求和）
        ledger = await TestTaskLevelLedger._ledger(test_db, task_id)
        assert ledger["api_calls"] == 4, ledger.get("api_calls")

    @pytest.mark.asyncio
    async def test_without_repair_the_two_counts_agree(self, test_db, monkeypatch):
        """反向：没有重问时 `api_calls == sub_calls`（不是恒等式的实现才绿得了两条）"""
        _uid, nid = await _seed(test_db, contents=[_short_content(i) for i in range(1, 6)])
        _patch(monkeypatch)

        await _run(nid, version="6")

        rows = await _rows(test_db, nid)
        plan_meta = (rows[0].metadata_ or {})["plan_meta"]
        assert plan_meta["sub_calls"] == 3, plan_meta["sub_calls"]
        assert plan_meta["api_calls"] == 3, plan_meta["api_calls"]
