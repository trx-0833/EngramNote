# -*- coding: utf-8 -*-
"""B4：卡片抽取约束重写（2026-11 AI 审计 P0-3 / §6.3-B4）

## 这一组盯的是什么

真库 3749 张卡 `content` 均值 **49.6 字**、最短 **9 字**（`阀门：开启、关闭。`），
单笔记最高 **356 张**。根因是三条**不可检验**的约束：唯一的约束是祈使句
（"每个知识点应独立完整"）、样例是 5 字占位符、数量下限 5 逼着"多而短"。

B4 把它们换成可判据（本文件逐条验收）：

| 判据 | 谁可以判 | 用例 |
|---|---|---|
| C1 无指代 + `title` 不是 `content` 的子串 | **代码** | `TestCardRulesAreJudgeable` |
| C4 `source_text` 是章节原文的连续子串 | **代码** | 同上 |
| C2 删除测试 / C3 `standalone_question` + `answerable` | 模型自评 + 抽样 | `TestPromptBecomesCheckable` |
| 数量上限公式 `min(15, ceil(字数/300))`、**取消下限** | 代码（字数可算） | 同上 |
| 5 条排除清单 + 80–160 字真实样例 | 人一眼可判 | 同上 |

## ⚠️ 两条规则只 flag、**不拒收**（这一点是本轮的硬结论）

`reject_reason` 里**没有** C1/C4。理由：入库门只拦新建，但"重新理解"默认走影子模式，
转正时会把"新理解不再产出的旧卡"连同题目与复习状态**级联删除**。审计实测：
40 字门会拒掉 1898/3749（50.6%）⇒ 等效删 1855 道题 + 751 行复习状态。
**门决定"扔不扔"，不决定"生不生得出好的"** —— 所以新规则只做"报告 + 重问"。
用例 `TestFlaggedButStillSaved` 钉住这件事（谁把 C1 加进门槛，这条会红）。
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List

import pytest
from sqlalchemy import select

from app.models.knowledge_card import CardType, KnowledgeCard
from app.models.note import Note, NoteStatus, SourceType
from app.models.quiz_item import DifficultyLevel, QuestionType
from app.models.user import User
from app.services.llm.structured import (
    CARD_SELF_CHECK_FIELDS,
    CardPoint,
    card_rule_factory,
    validate_items,
)

#: 章节原文（C4 的比对基准）。样例里的"逐字出处"必须真的出现在这里。
#:
#: ⚠️ S3（2026-11-24）：这段从 105 字扩到 **321 字**，理由是厚度规则有了
#: **章节长度前置**（`CARD_THICKNESS_MIN_CHAPTER_CHARS = 300`）：章节正文不到 300 字
#: 时 T1/T4 的下界与 W2 一律"判不了就别判"，于是"合格卡片零告警"这条基准
#: 就测不到真正的判定路径。扩到 321 字之后，下面这张 `GOOD_CARD` 是在
#: **规则真的生效**的条件下零告警的。
CHAPTER_TEXT = (
    "直流母线电压偏离额定值 ±10% 即判为异常。电压偏高多因充电装置整定过高或蓄电池组开路，"
    "偏低多因充电模块掉线或直流负荷突增。处置顺序是：先核对监控告警与实测值是否一致，"
    "再切至备用充电装置，最后核对蓄电池组端电压并记录。告警与实测值不一致时，不得停用原充电装置，"
    "应先用标准表复测并检查测量回路。同一段母线同时出现偏高与偏低报警时，先查电压互感器二次回路，"
    "再查蓄电池组端电压；两项都正常才按充电装置整定值异常处理。"
    "蓄电池组端电压低于额定值的 90% 时，应检查单体电池电压并记录最低的三节，"
    "单节低于 1.8V 的电池必须退出运行并更换，不得用均充方式强行恢复。"
    "以上判据与处置顺序同样适用于 220V 直流系统，记录内容应包含时间、部位与处置人。"
)

#: 合格卡片（S3 口径）：正文 ≥120 字（判据 + 成因 + 处置 + 边界四处都在）、
#: 出处 ≥100 字且逐字、两个不同的问题、标题不出现在正文里。
GOOD_CARD = {
    "card_type": "concept",
    "title": "直流母线电压异常的判据与处置顺序",
    "content": (
        "直流母线电压偏离额定值 ±10% 即判为异常。电压偏高多因充电装置整定过高或蓄电池组开路，"
        "偏低多因充电模块掉线或直流负荷突增。处置顺序是：先核对监控告警与实测值是否一致，"
        "再切至备用充电装置，最后核对蓄电池组端电压并记录。告警与实测值不一致时不得停用原充电装置，"
        "应先用标准表复测并检查测量回路。"
    ),
    "source_text": (
        "直流母线电压偏离额定值 ±10% 即判为异常。电压偏高多因充电装置整定过高或蓄电池组开路，"
        "偏低多因充电模块掉线或直流负荷突增。处置顺序是：先核对监控告警与实测值是否一致，"
        "再切至备用充电装置，最后核对蓄电池组端电压并记录。告警与实测值不一致时，不得停用原充电装置"
    ),
    "standalone_question": "直流母线电压异常怎么判定，先做什么？",
    "standalone_questions": [
        "直流母线电压异常怎么判定？",
        "告警与实测值不一致时先做什么，为什么不能直接停用充电装置？",
    ],
    "self_check": {name: True for name in CARD_SELF_CHECK_FIELDS},
}


def _card(**overrides) -> Dict[str, Any]:
    card = dict(GOOD_CARD)
    card["self_check"] = dict(GOOD_CARD["self_check"])
    card.update(overrides)
    return card


# ---------------------------------------------------------------------------
# A-01（P0，数据丢失级）的素材
#
# 缺陷形态：`_merge_repaired_points` 用**整段替换**合并"定向重问"的结果 ⇒
# 模型只回它被要求改的字段时，该点只剩 `['content','title']` ⇒ 入库门判
# "缺少原文出处（source_text）" ⇒ 这张卡不入库；而影子转正会把**同名旧卡**
# 连同 `QuizItem` / `ReviewLog` / `ReviewState` 级联删除。
# ⇒ 一次"修一张不合规的卡"变成"删掉这张卡和它的复习历史"。
# ---------------------------------------------------------------------------

#: C1 违规的正文（复述了标题），但**正文长度与出处都合法** ⇒ 它自己过得了入库门。
#: 这一点是回退判据的前提：回退只能因为"重问结果"触发，不能因为素材本身不合规。
C1_VIOLATING_CONTENT = "直流母线电压异常的判据与处置顺序：偏离额定值 ±10% 即判为异常，偏高多因充电装置整定过高。"

#: 修好的正文：标题不出现在正文里（C1 通过），长度也过门
FIXED_CONTENT = "电压偏离额定值 ±10% 即判为异常；处置顺序是核对告警与实测值、切至备用充电装置、核对端电压。"

#: 另一段**确实逐字**的出处（与 `GOOD_CARD` 的不同），用来证明"整段回全字段"仍然生效
ALT_SOURCE_TEXT = "处置顺序是：先核对监控告警与实测值是否一致，再切至备用充电装置"

#: S3（2026-11-24）：厚度规则生效后，"修好的正文 / 新出处"必须是**厚**的 ——
#: 否则重问复检会把它继续判成违规（47 字正文在 321 字的章节里必然触发 T1）。
#: 这两个常量是 `THICK_*` 而不是改 `FIXED_CONTENT`：后者仍被一批"只关心正文换没换"
#: 的用例使用，它们不该被迫一起变厚。
THICK_FIXED_CONTENT = (
    "电压偏离额定值 ±10% 即判为异常，偏高多因充电装置整定过高、偏低多因充电模块掉线或负荷突增。"
    "处置顺序为先核对告警与实测值是否一致，再切至备用充电装置，最后核对蓄电池组端电压并记录；"
    "告警与实测值不一致时不得停用原充电装置，应先用标准表复测并检查测量回路。"
)
#: 与 `THICK_FIXED_CONTENT` 配套的逐字出处（123 字，`CHAPTER_TEXT` 的连续片段，与 `GOOD_CARD` 的出处不同）
THICK_ALT_SOURCE_TEXT = (
    "处置顺序是：先核对监控告警与实测值是否一致，再切至备用充电装置，最后核对蓄电池组端电压并记录。"
    "告警与实测值不一致时，不得停用原充电装置，应先用标准表复测并检查测量回路。"
    "同一段母线同时出现偏高与偏低报警时，先查电压互感器二次回路，再查蓄电池组端电压"
)

#: 模型自己改写、**不在原文里**的出处（C4 违规）
WRONG_SOURCE_TEXT = "模型改写的出处：电压异常时应当先检查充电装置（这句话原文里没有）"


# ---------------------------------------------------------------------------
# 5/6. 用例⑤⑥：C1 / C4 是可判的（validate_items 能报出来）
# ---------------------------------------------------------------------------


class TestCardRulesAreJudgeable:
    def test_good_card_is_clean(self):
        """反向基准：合格卡片一条告警都不该有（否则规则只会制造噪声）"""
        outcome = validate_items(
            [_card()],
            CardPoint,
            source="b4",
            rules=(card_rule_factory(CHAPTER_TEXT),),
        )
        assert outcome.flagged_count == 0, [str(i) for i in outcome.issues]
        assert len(outcome.valid) == 1

    def test_c1_title_restated_in_content_is_flagged(self):
        """★ 用例⑤：`title` 是 `content` 的子串 ⇒ C1 违规被报出（且**不拒收**）

        "每个知识点应独立完整"之所以从未兑现，就是因为没人能判它真假。
        `title ⊆ content` 是它最容易判的那一半：正文复述标题 ⇒ 读者拿到的
        是"标签 + 标签的展开"。
        """
        bad = _card(
            content=(
                "直流母线电压异常的判据与处置顺序：电压偏离额定值 ±10% 即判为异常，"
                "偏高多因整定过高，偏低多因充电模块掉线；处置时先核对告警与实测值。"
            )
        )
        outcome = validate_items([bad], CardPoint, source="b4", rules=(card_rule_factory(CHAPTER_TEXT),))
        reasons = [i.reason for i in outcome.flagged]
        assert any("C1" in reason for reason in reasons), reasons
        assert outcome.rejected_count == 0, "C1 只 flag，不拒收（拒收会触发影子级联删除）"
        assert len(outcome.valid) == 1
        # 能定位到是**哪一条**出了什么问题（重问要按条目点名）
        assert outcome.flagged_indexes == [0]

    def test_c4_source_not_in_chapter_is_flagged(self):
        """★ 用例⑥：`source_text` 不是章节原文的连续子串 ⇒ C4 违规

        "source_text 应尽量引用原文"里的"尽量"是建议；C4 要的是**逐字**。
        判据就是子串（压空白后），代码可判。
        """
        bad = _card(source_text="直流母线电压偏离额定值 10% 就一定是异常（这是模型自己改写的说法）")
        outcome = validate_items([bad], CardPoint, source="b4", rules=(card_rule_factory(CHAPTER_TEXT),))
        reasons = [i.reason for i in outcome.flagged]
        assert any("C4" in reason for reason in reasons), reasons
        assert outcome.rejected_count == 0

    def test_c4_tolerates_whitespace_differences(self):
        """口径说明：只压空白，不做同义/模糊匹配

        真实模型常在 `±10%` 前后加空格；那不是"改写"，不该判违规。
        反过来，任何**同义改写**都必须判违规 —— 否则这条断言就没意义了。
        """
        spaced = _card(
            source_text=(
                "直流母线电压偏离额定值±10%即判为异常。电压偏高多因充电装置整定过高或蓄电池组开路，"
                "偏低多因充电模块掉线或直流负荷突增。处置顺序是：先核对监控告警与实测值是否一致，"
                "再切至备用充电装置，最后核对蓄电池组端电压并记录。告警与实测值不一致时，不得停用原充电装置"
            )
        )
        outcome = validate_items([spaced], CardPoint, source="b4", rules=(card_rule_factory(CHAPTER_TEXT),))
        assert outcome.flagged_count == 0, [str(i) for i in outcome.issues]

    def test_self_check_is_coerced_to_booleans(self):
        """模型把布尔写成 `"true"` / `"是"` 也必须能存（形状坏不该毁掉一条可用的卡）"""
        card = _card(self_check={name: "true" for name in CARD_SELF_CHECK_FIELDS})
        outcome = validate_items([card], CardPoint, source="b4")
        assert outcome.valid[0].self_check == {name: True for name in CARD_SELF_CHECK_FIELDS}

    def test_broken_self_check_does_not_kill_the_card(self):
        """`self_check` 写成字符串 ⇒ 置空而不是拒条（它是统计字段，不是内容）"""
        card = _card(self_check="全部为 true")
        outcome = validate_items([card], CardPoint, source="b4")
        assert outcome.valid and outcome.valid[0].self_check == {}

    def test_rules_are_optional(self):
        """不传 `rules` 时行为与改造前一致（老调用点不受影响）"""
        bad = _card(content="直流母线电压异常的判据与处置顺序：偏离额定值 ±10% 即判为异常。")
        outcome = validate_items([bad], CardPoint, source="b4")
        assert outcome.flagged_count == 0


# ---------------------------------------------------------------------------
# S3（2026-11-24）：厚度判据 T1 / T3 / T4 / W1 / W2 —— 每一条都必须**代码可判**
#
# 这一组的判据不是"应当写厚"这种祈使句，而是"给一条模型产物，回答它越过哪条界"：
# T1 字数上下界 / T3 两个不同的问题 / T4 出处长度 / W1 正文÷出处 > 1.8（注水）/
# W2 正文 > 章节 × 0.6（抄段）。**每一条都只 flag、不拒收** —— 拒收会通过影子
# 转正的级联删除把同名旧卡的题目与复习记录一起删掉（见 `card_rule_issues` 说明）。
# ---------------------------------------------------------------------------

_PAD = "本条规定适用于全部直流系统并应记录处置时间与部位。"


def _chapter_of(source: str, *, total: int) -> str:
    """造一段**包含** `source` 的章节正文，并把总字数撑到 ≥ `total`

    `source` 必须是章节原文的连续子串（C4 的前提），所以两侧补的是填充句，
    而不是把 source 拆开 —— 拆开就变成"跨段引用"，C4 会先报出来。
    """
    need = max(0, total - len(source))
    front = _PAD * (need // (2 * len(_PAD)) + 1)
    return front + source + front


def _thickness_flags(card: Dict[str, Any], chapter: str) -> List[str]:
    outcome = validate_items([card], CardPoint, source="s3", rules=(card_rule_factory(chapter),))
    return [issue.reason for issue in outcome.flagged]


def _codes(reasons: List[str]) -> set:
    """把 reason 前缀（T1 / T3 / T4 / W1 / W2 / C1 / C4）抽成集合"""
    return {reason.split(" ")[0] for reason in reasons}


class TestS3ThicknessRules:
    def test_thin_content_is_flagged_t1(self):
        """★ T1 过薄：321 字的章节里写 47 字 ⇒ flag（并报出差额）"""
        thin = _card(content="电压偏离额定值 ±10% 即判为异常。")
        reasons = _thickness_flags(thin, CHAPTER_TEXT)
        assert "T1" in _codes(reasons), reasons
        assert any("< 120 字" in reason for reason in reasons), reasons
        assert any("321 字" in reason for reason in reasons), "差距里必须给出章节正文字数（判得动的依据）"

    def test_t1_lower_bound_is_skipped_on_a_short_chapter(self):
        """★ 判不了就别判：120 字的章节里写 40 字的卡 ⇒ **不**报 T1

        这一条是"不逼模型编造"的那一半：短章节里要求 120 字只有一种办法 ——
        注水或编造。所以 T1 的下界只在章节 ≥300 字（= 一个知识点名额的预算）时生效。
        """
        short_chapter = _chapter_of(GOOD_CARD["source_text"], total=120)
        assert len(short_chapter) < 300, len(short_chapter)
        thin = _card(content="电压偏离额定值 ±10% 即判为异常。", source_text=short_chapter[:80])
        reasons = _thickness_flags(thin, short_chapter)
        assert "T1" not in _codes(reasons), reasons

    def test_over_thick_content_is_flagged_t1(self):
        """T1 过厚：正文 >180 字 ⇒ flag（"这不是一张卡，是一段抄录"），上界**恒判**"""
        fat = _card(content="电压偏离额定值 ±10% 即判为异常。" * 20, source_text=THICK_ALT_SOURCE_TEXT)
        reasons = _thickness_flags(fat, CHAPTER_TEXT)
        assert "T1" in _codes(reasons), reasons
        assert any("> 180 字" in reason for reason in reasons), reasons

    def test_short_source_is_flagged_t4(self):
        """★ T4 出处过短：只引半句（31 字）⇒ flag —— 这是 81 字天花板的根因"""
        half = _card(
            content=THICK_FIXED_CONTENT,
            source_text="处置顺序是：先核对监控告警与实测值是否一致，再切至备用充电装置",
        )
        reasons = _thickness_flags(half, CHAPTER_TEXT)
        assert "T4" in _codes(reasons), reasons
        assert any("< 100 字" in reason for reason in reasons), reasons

    def test_long_source_is_flagged_t4(self):
        """T4 出处过长：越过上界（220 字）⇒ flag（引文要能逐字比对）"""
        from app.services.llm.structured import CARD_MAX_SOURCE_CHARS

        long_source = (CHAPTER_TEXT + _PAD * 3)[: CARD_MAX_SOURCE_CHARS + 40]
        card = _card(source_text=long_source)
        reasons = _thickness_flags(card, long_source)
        assert "T4" in _codes(reasons), reasons
        assert any(f"> {CARD_MAX_SOURCE_CHARS} 字" in reason for reason in reasons), reasons

    def test_w1_water_is_flagged(self):
        """★ W1 反注水：正文 128 字 / 出处 40 字 = 3.2 倍 ⇒ flag

        这是"靠加句子凑长度"的唯一可判形态：出处没扩，正文却长了 ——
        多出来的那部分在原文里指认不出来。
        """
        watered = _card(content=THICK_FIXED_CONTENT, source_text=CHAPTER_TEXT[:40])
        reasons = _thickness_flags(watered, CHAPTER_TEXT)
        assert "W1" in _codes(reasons), reasons
        assert any("疑似注水" in reason for reason in reasons), reasons

    def test_w1_does_not_fire_on_an_honest_rewrite(self):
        """正文是出处的 1.3 倍（正常改写）⇒ 不报 W1（阈值不许误伤）"""
        card = _card()
        ratio = len(card["content"]) / len(card["source_text"])
        assert 1.0 <= ratio <= 1.5, f"基准卡片的正文/出处是 {ratio:.2f}，与分析结论不一致"
        assert "W1" not in _codes(_thickness_flags(card, CHAPTER_TEXT))

    def test_w2_is_a_chapter_level_reading_not_a_card_rule(self):
        """★ W2（防"把整段抄成一张卡"）**故意不是卡片级规则** —— 实测决定的

        2026-11-25 的有界真跑里，卡片级 W2 在"228 字的章节里写一张 152 字的卡（67%）"
        上误报：那一章只装得下一个知识点名额（`ceil(228/300) = 1`），把整段写成一张卡
        是**唯一**写法，报它只会白付一轮重问且模型改不对（改成 130 字就是另一张薄卡）。

        所以这条判据落在**章节级**：`CARD_MAX_CHAPTER_RATIO` 由
        `report_card_lengths.py` 的 `coverage` 一栏读，`test_card_length_gate` 钉住它。
        这里守住"它没有偷偷回到卡片级"：一个吃掉 90% 章节的卡**不会被 flag**。
        """
        from app.services.llm import structured as S

        chapter = _chapter_of(THICK_ALT_SOURCE_TEXT[:120], total=200)
        assert 200 <= len(chapter) < 300, len(chapter)
        hungry = _card(content="电压偏离额定值 ±10% 即判为异常。" * 8, source_text=THICK_ALT_SOURCE_TEXT[:120])
        assert len(hungry["content"]) > len(chapter) * S.CARD_MAX_CHAPTER_RATIO, "构造前提不成立"
        codes = _codes(_thickness_flags(hungry, chapter))
        assert "W2" not in codes, f"W2 又回到卡片级了：{codes}"
        # 它仍然是一条**有判据**的读数（不是被删掉）
        assert S.CARD_MAX_CHAPTER_RATIO == 0.6
        assert S.CARD_WATER_RATIO_MIN_CHAPTER_CHARS == 200

    def test_missing_second_question_is_flagged_t3(self):
        """★ T3 缺问题：只写一条问题（v2 的形态）⇒ flag"""
        only_one = _card(standalone_questions=["直流母线电压异常怎么判定？"])
        reasons = _thickness_flags(only_one, CHAPTER_TEXT)
        assert "T3" in _codes(reasons), reasons
        assert any("只有 1 个" in reason for reason in reasons), reasons

    def test_duplicate_questions_are_flagged_t3(self):
        """★ T3 两问重复：同一要素换说法 ⇒ flag

        ⚠️ 2026-11-26 之前这条的 docstring 写的是"阈值 0.6 是实测校准出来的：
        `电压异常怎么判定？` vs `电压异常怎样判定？` 的 Jaccard = 0.60"——
        而那正是**方向性错误**的一部分：判据压在阈值边界上，改一个标点结论就翻转。
        现在这两句走的是"同一要素（判据）+ 去骨架词后完全相同"⇒ 相似度 1.0 ⇒ flag，
        与阈值边界无关（边界的处理见 `TestT3SimilarityDirection`）。
        """
        same = _card(standalone_questions=["电压异常怎么判定？", "电压异常怎样判定？"])
        reasons = _thickness_flags(same, CHAPTER_TEXT)
        assert "T3" in _codes(reasons), reasons
        assert any("太像" in reason for reason in reasons), reasons

    def test_good_card_has_no_thickness_flags(self):
        """反向基准：合格厚卡五条判据一条都不该命中（否则规则只是噪声）"""
        assert _thickness_flags(_card(), CHAPTER_TEXT) == []

    def test_every_thickness_rule_only_flags_never_rejects(self):
        """★★ 五条厚度判据**都只 flag**：违例卡仍然 `valid`、`rejected_count == 0`

        这是最贵的一条：规则做成入库门 ⇒ 被拒卡不入库 ⇒ 它的 digest 进不了
        `hashes_confirmed` ⇒ 影子转正把同名旧卡连同题目/复习记录级联删除。
        而"卡太薄"恰恰是存量卡的普遍状态（真库 p50=43 字）。
        """
        from app.services.llm.structured import (
            CARD_MAX_CHAPTER_RATIO,
            CARD_MAX_CONTENT_CHARS,
            CARD_MAX_SOURCE_CHARS,
            CARD_MAX_SOURCE_RATIO,
            CARD_MIN_CONTENT_CHARS,
            CARD_MIN_SOURCE_CHARS,
            CARD_WATER_RATIO_MIN_CHAPTER_CHARS,
        )

        worst = _card(
            content="电压偏离额定值 ±10% 即判为异常。" * 20,
            source_text=CHAPTER_TEXT + _PAD,
            standalone_questions=[],
        )
        outcome = validate_items([worst], CardPoint, source="s3", rules=(card_rule_factory(CHAPTER_TEXT),))
        assert outcome.rejected_count == 0, "厚度判据被做成了入库门 —— 那会级联删掉复习历史"
        assert len(outcome.valid) == 1
        assert outcome.flagged_count >= 2
        # 常量之间的联立关系必须成立，否则"合法角落"是空的（自相矛盾的判据）
        assert CARD_MIN_CONTENT_CHARS == 120
        assert CARD_MAX_CONTENT_CHARS == 180
        assert CARD_MIN_SOURCE_CHARS == 100
        assert CARD_MAX_SOURCE_CHARS == 220, "上界是实测校准值（模型会写出 204/207 字）"
        assert CARD_MAX_SOURCE_RATIO == 1.8
        assert CARD_MAX_CONTENT_CHARS <= CARD_MAX_SOURCE_RATIO * CARD_MIN_SOURCE_CHARS, (
            "180 / 100 = 1.8 —— 这两个界必须联立，否则「正文 180 + 出处 100」就成了会被 W1 判违规的合法角落"
        )
        assert CARD_WATER_RATIO_MIN_CHAPTER_CHARS * CARD_MAX_CHAPTER_RATIO >= CARD_MIN_CONTENT_CHARS, (
            "W2 的生效门槛必须装得下一整张卡（否则这条规则恒真/恒假）"
        )

    def test_repair_request_names_the_fix_direction(self):
        """★ 重问话术必须给出**往哪个方向改**：扩出处 / 补四类信息 / 不许加形容词

        只说"太薄"会让模型把正文写长（注水），而根因在出处只截了半句 ——
        v2 的 81 字就是这么来的。
        """
        from app.services.understanding_service import _repair_request_text

        text = _repair_request_text(
            [{"chapter_title": "C", "content": CHAPTER_TEXT}],
            [{"chapter_title": "C", "points": []}],
            [(0, {"title": "T"}, "T1 过薄：正文 47 字 < 120 字")],
        )
        for marker in ("T1 的正文必须 130–180 字", "不要靠加形容词变长", "先扩出处再改正文", "standalone_questions"):
            assert marker in text, f"重问话术缺少 {marker}"
        assert "W1 是反注水" in text
        assert "不得超过章节正文的 60%" in text

    def test_signal_word_list_is_measured_not_a_rule(self):
        """★ 词表（T2 的机器读数）**不参与判定** —— 这是实测决定的，不是遗漏

        `_agenttmp/_s3_diag/diag81b.py` Q3：80–100 字卡命中 ≥3 组 3.1%、
        120–160 字卡 5.4% ⇒ 这组词区分不出厚薄。把它做成判据会让几乎所有卡被标记，
        白付一轮重问。所以它只是报表读数：`card_signal_groups` 可调，但
        `card_rule_issues` 不读它。
        """
        from app.services.llm import structured as S

        assert S.card_signal_groups("直流母线电压偏离额定值 ±10% 即判为异常，先核对告警再切备用装置")
        assert S.card_signal_groups("") == []
        # 一句没有任何信号词的正文：不因"信号少"被 flag（T2 不参与判定）
        signal_free = _card(
            content=(
                "电压偏离额定值一定范围即判为异常，偏高多为整定过高、偏低多为模块掉线或负荷突增。"
                "该判据同样用于直流系统，记录内容包含时间与部位。"
            ),
            source_text=THICK_ALT_SOURCE_TEXT,
        )
        assert not S.card_signal_groups(signal_free["content"])
        assert "T2" not in _codes(_thickness_flags(signal_free, CHAPTER_TEXT))


# ---------------------------------------------------------------------------
# 「报告 + 可重问」：重问真的能把违规改掉，且不会误删合格卡片
# ---------------------------------------------------------------------------


class _FakeUnderstandingSession:
    """替身会话：按次序返回预设响应，并记录每次追问的文本"""

    def __init__(self, responses: List[str]):
        self._responses = list(responses)
        self.turn_count = 0
        self.asked: List[str] = []

    async def ask(self, text: str) -> str:
        self.asked.append(text)
        index = self.turn_count
        self.turn_count += 1
        if index >= len(self._responses):
            raise RuntimeError(f"替身会话没有第 {index + 1} 个响应")
        response = self._responses[index]
        if isinstance(response, Exception):
            raise response
        return response


def _chapters_payload(points: List[Dict[str, Any]]) -> str:
    return json.dumps(
        {"chapters": [{"chapter_title": "8 故障及事故处理", "summary": "摘要", "points": points}]},
        ensure_ascii=False,
    )


class TestT3SimilarityDirection:
    """★ Z3（2026-11-26）：T3 判重的**方向**修正（P0：合规被判违规、违规被判合规）

    ## 审计实测（`_agenttmp/x3/card_probe.py` 逐对打表，原串搬进本类）

    | 配对 | 旧判据（字二元组 Jaccard `>= 0.6`） | 现在 |
    |---|---|---|
    | 「浮充怎么判」/「浮充怎么办」＝**提示词 T3 要求的**那一对 | 0.6000 ⇒ 判违规 | 合规 |
    | 同一对，各加一个「？」 | 0.4286 ⇒ 放过 | 合规（结论不再随标点翻转） |
    | 「浮充的运行方式怎么判断」/「怎样判断浮充这种运行方式」（真同义改写） | 0.3125 ⇒ **漏判** | 判重复 |
    | `["？","。"]` | bigram 为空 ⇒ 静默通过 | 判「判不了」（要报） |
    | 长主语合规对「直流母线电压异常怎么判定」/「…怎么办」 | 0.7000 ⇒ 误判 | 合规 |

    ## 为什么旧判据必然是反的

    提示词 T3 要求的两问**本来就共用主语与前缀**，只在"问的是哪个信息要素"上分叉
    （怎么判 / 怎么办）—— 那两个问法只差一个字。任何**面**相似度都会把这种共用
    前缀判成重复，调阈值躲不开（0.6 这个数正好压在它上面）。所以主判据换成要素，
    面相似度只在同一要素内部用（去标点 + 去骨架词之后再比）。

    三处修法缺一不可，逐条对着下面 4 条用例（撤掉任意一处就会红，见每条的说明）。
    """

    #: 提示词 T3 要求的配对（无标点版本 = 审计打表里恰好 0.6000 的那一对）
    REQUIRED_PAIR = ("浮充怎么判", "浮充怎么办")
    #: 审计打表里的真同义改写（旧读数 0.3125 ⇒ 漏判）
    PARAPHRASE = ("浮充的运行方式怎么判断", "怎样判断浮充这种运行方式")

    # --- 用例 1：合规形态不再被判违规 -------------------------------------

    @pytest.mark.parametrize("with_marks", [False, True])
    def test_case1_prompt_required_pair_is_not_flagged(self, with_marks):
        """★ 用例 1：「怎么判 / 怎么办」（含 / 不含问号）⇒ **不再**判 too_similar

        撤掉修复就红：旧判据下无标点版本 J = 0.6000 且判据是 `>=` ⇒ 被判重复，
        而重问话术又要求它"换掉其中一个" ⇒ 模型只能把问题改得离题更远。
        """
        from app.services.llm import structured as S

        left, right = self.REQUIRED_PAIR
        if with_marks:
            left, right = left + "？", right + "？"
        assert S.questions_too_similar(left, right) is False
        detail = S.question_similarity_detail(left, right)
        assert detail is not None, "合规配对不该被判「判不了」"
        assert detail["different_elements"] is True
        assert detail["kinds_left"] != detail["kinds_right"]
        # 卡片级：这条卡不该因此被 flag（T1/T4/W1 都由 GOOD_CARD 满足）
        reasons = _thickness_flags(_card(standalone_questions=[left, right]), CHAPTER_TEXT)
        assert not any("T3" in reason for reason in reasons), reasons

    def test_case1b_long_subject_pair_is_not_flagged(self):
        """用例 1 的现实形态：主语很长（真卡都是这样），旧判据 0.70 ⇒ 误判

        这条比「浮充怎么判」更贴近真库：主语越长，面相似度的伪高就越严重。
        """
        from app.services.llm import structured as S

        left, right = "直流母线电压异常怎么判定？", "直流母线电压异常怎么办？"
        assert S.questions_too_similar(left, right) is False
        reasons = _thickness_flags(_card(standalone_questions=[left, right]), CHAPTER_TEXT)
        assert not any("T3" in reason for reason in reasons), reasons

    # --- 用例 2：真同义改写必须抓住 ---------------------------------------

    def test_case2_true_paraphrase_is_flagged(self):
        """★ 用例 2：真同义改写（旧 J = 0.3125）⇒ **判** too_similar

        撤掉修复就红：旧判据漏判（0.3125 < 0.6）。现在它靠两件事被抓到：
        ① 两问都在问同一个要素（判据）；② 同一要素内比
        `max(Jaccard 0.4167, 短句覆盖率 0.625) = 0.625 > 0.6`。
        **覆盖率这一半不能省** —— 只留 Jaccard 仍是 0.4167 ⇒ 继续漏判。
        """
        from app.services.llm import structured as S

        left, right = self.PARAPHRASE
        assert S.questions_too_similar(left, right) is True
        detail = S.question_similarity_detail(left, right)
        assert detail is not None
        assert detail["different_elements"] is False
        assert detail["containment"] > detail["jaccard"], "覆盖率高过 Jaccard 才是「长短悬殊的改写」的样子"
        assert detail["score"] > S.CARD_QUESTION_MAX_SIMILARITY
        reasons = _thickness_flags(_card(standalone_questions=[left, right]), CHAPTER_TEXT)
        assert any("T3" in reason and "太像" in reason for reason in reasons), reasons

    # --- 用例 3：判不了要说话 ---------------------------------------------

    def test_case3_too_short_questions_are_reported_not_passed(self):
        """★ 用例 3：`len(bigram) < 3` ⇒ 判「判不了」，**不**静默通过

        撤掉修复就红：旧实现在 bigram 为空时 `return False`（= 通过），
        于是 `["？","。"]` 这种占位句 0 条 flag（审计实测）。
        """
        from app.services.llm import structured as S

        assert S.question_similarity_detail("？", "。") is None
        assert S.question_similarity("？", "。") is None
        # 两字问句也只有 1 个 bigram ⇒ 判不了
        assert S.question_similarity_detail("浮充", "浮充怎么办") is None
        reasons = _thickness_flags(_card(standalone_questions=["？", "。"]), CHAPTER_TEXT)
        assert any("T3" in reason and "判不了" in reason for reason in reasons), reasons

    # --- 用例 4：阈值边界 --------------------------------------------------

    def test_case4_exactly_at_threshold_is_not_flagged(self):
        """★ 用例 4：相似度**恰好 0.6** ⇒ **不**判 too_similar（判据是 `>` 而不是 `>=`）

        构造：两句各 5 个内容 bigram、共享 3 个 ⇒ 短句覆盖率 = 3/5 = 0.6000（恰好压线）。
        为什么必须写成"不判"：0.6 这个数原本正好压在**提示词要求的合规配对**上，
        `>=` 于是把"照提示词写"判成违规。结论写在本用例名里：等于阈值 = 通过。
        """
        from app.services.llm import structured as S

        left, right = "电压偏高先查", "电压偏高后换"
        detail = S.question_similarity_detail(left, right)
        assert detail is not None
        assert detail["different_elements"] is False, "两句都识别不出要素 ⇒ 走面相似度这条路"
        assert detail["score"] == pytest.approx(0.6), f"构造前提不成立：score={detail['score']}"
        assert S.questions_too_similar(left, right) is False, "等于阈值不该判重复（判据是 > 而不是 >=）"
        assert S.questions_too_similar(left, right, threshold=0.59) is True, "构造本身要能判重复，否则这条断言是空转"

    def test_case4b_same_question_twice_is_still_flagged(self):
        """对照组（唯一一格旧判据本来也判对的）：同一问句写两遍 ⇒ 判重复"""
        from app.services.llm import structured as S

        assert S.questions_too_similar("浮充怎么判", "浮充怎么判") is True
        reasons = _thickness_flags(_card(standalone_questions=["浮充怎么判", "浮充怎么判"]), CHAPTER_TEXT)
        assert any("T3" in reason and "太像" in reason for reason in reasons), reasons

    def test_the_audit_table_replays_as_expected(self):
        """把审计的 5 组读数原样重放一遍（防"改回去"时没人发现）

        期望值是**新判据**的结论；旧判据在这 5 组里有 3 组是反的
        （合规判违规 / 违规判放过 / 垃圾静默通过）。
        """
        from app.services.llm import structured as S

        assert S.questions_too_similar(*self.REQUIRED_PAIR) is False
        assert S.questions_too_similar(*(q + "？" for q in self.REQUIRED_PAIR)) is False
        assert S.questions_too_similar(*self.PARAPHRASE) is True
        assert S.questions_too_similar("？", "。") is False and S.question_similarity("？", "。") is None
        assert S.questions_too_similar("浮充怎么判", "浮充怎么判") is True


class TestRepairRound:
    @pytest.mark.asyncio
    async def test_repair_is_wired_into_the_pipeline(self, test_db, monkeypatch):
        """★ 端到端：`process_note_understanding` 里**真的**会重问一次

        只测 helper 是不够的：最容易的失效形态是"函数写好了但没人调用"，
        那样 `outcome.flagged` 会一直有值，而"改了提示词"与"没改"在数据上
        依然分不出来。
        """
        from app.services.llm_service import LLMService
        from app.services.understanding_service import process_note_understanding

        uid, nid = await _seed_user_note(test_db)
        violating = _card(
            content="直流母线电压异常的判据与处置顺序：偏离额定值 ±10% 即判为异常，偏高多因整定过高。",
            source_text="模型改写的出处，不在原文里",
        )
        session = _FakeUnderstandingSession([_chapters_payload([violating]), _chapters_payload([_card()])])
        monkeypatch.setattr(LLMService, "create_understanding_session", lambda _self: session)

        markdown = f"# 8 故障及事故处理\n\n{CHAPTER_TEXT}\n"

        async with test_db() as db:
            await process_note_understanding(db, note_id=nid, user_id=uid, markdown_content=markdown)

        assert session.turn_count == 2, f"没有发生重问（轮次={session.turn_count}）"
        async with test_db() as db:
            cards = list((await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars().all())
        assert len(cards) == 1
        assert "偏离额定值 ±10% 即判为异常。电压偏高" in cards[0].content, (
            "入库的是**没修正**的卡片 —— 重问结果没有合并回去"
        )
        metadata = cards[0].metadata_ or {}
        assert "rule_flags" not in metadata, f"修正后的卡片仍被 flag：{metadata.get('rule_flags')}"

    @pytest.mark.asyncio
    async def test_violations_trigger_one_repair_round_and_get_fixed(self):
        """★ 用例⑤的"可重问"一半：违规 ⇒ 定向重问一轮 ⇒ 修正后的卡片替换原卡片

        只 flag 不重问的话，"改了提示词"与"没改"在数据上完全一样 ——
        那正是 P0-3 的原始形态。
        """
        from app.services.understanding_service import repair_card_rule_violations

        violating = _card(
            content="直流母线电压异常的判据与处置顺序：偏离额定值 ±10% 即判为异常。",
            source_text="模型改写的出处，不在原文里",
        )
        batch = [{"chapter_title": "8 故障及事故处理", "content": CHAPTER_TEXT}]
        chapters_data = [{"chapter_title": "8 故障及事故处理", "summary": "s", "points": [violating]}]
        session = _FakeUnderstandingSession([_chapters_payload([_card()])])

        stats = await repair_card_rule_violations(session, batch, chapters_data)

        assert stats["violations"] >= 2, "C1 与 C4 都该被报出来"
        assert stats["remaining"] == 0, f"重问后仍有违规：{stats}"
        assert len(chapters_data[0]["points"]) == 1
        fixed = chapters_data[0]["points"][0]
        assert "偏离额定值" in fixed["content"]
        # 重问文本必须点名"哪一条、违反了哪一条规则"（否则模型无所适从）
        request = session.asked[-1]
        assert "C1" in request or "C4" in request
        assert "逐字复制" in request

    @pytest.mark.asyncio
    async def test_repair_merges_by_title_and_keeps_good_cards(self):
        """重问只该改**违规的那几条**，不许把合格卡片一起丢掉

        丢掉 = 转正时被当 stale 删除（连同题目与复习状态）——
        在这个系统里"少一张卡"的代价远大于"多一张卡"。
        """
        from app.services.understanding_service import repair_card_rule_violations

        good = _card()
        violating = _card(title="第二个知识点", content="第二个知识点：电压偏离 ±10% 即异常。", source_text="")
        batch = [{"chapter_title": "C", "content": CHAPTER_TEXT}]
        chapters_data = [{"chapter_title": "C", "summary": "s", "points": [good, violating]}]
        session = _FakeUnderstandingSession([_chapters_payload([_card(title="第二个知识点")])])

        await repair_card_rule_violations(session, batch, chapters_data)

        titles = [point["title"] for point in chapters_data[0]["points"]]
        assert "直流母线电压异常的判据与处置顺序" in titles, "合格卡片被重问误删了"
        assert len(chapters_data[0]["points"]) == 2

    @pytest.mark.asyncio
    async def test_repair_failure_does_not_break_the_batch(self):
        """重问本身失败（异常）不许影响主流程 —— 它是增量动作"""
        from app.services.understanding_service import repair_card_rule_violations

        violating = _card(content="直流母线电压异常的判据与处置顺序：偏离 ±10% 即异常。")
        batch = [{"chapter_title": "C", "content": CHAPTER_TEXT}]
        chapters_data = [{"chapter_title": "C", "summary": "s", "points": [violating]}]
        session = _FakeUnderstandingSession([RuntimeError("网关瞬时失败（模拟）")])

        stats = await repair_card_rule_violations(session, batch, chapters_data)

        assert stats["violations"] >= 1
        assert chapters_data[0]["points"], "重问失败后原数据必须还在"

    @pytest.mark.asyncio
    async def test_no_violation_means_no_extra_call(self):
        """没有违规就不许重问（多余的一次调用是真金白银）"""
        from app.services.understanding_service import repair_card_rule_violations

        batch = [{"chapter_title": "C", "content": CHAPTER_TEXT}]
        chapters_data = [{"chapter_title": "C", "summary": "s", "points": [_card()]}]
        session = _FakeUnderstandingSession([])  # 一次都不该被调用

        stats = await repair_card_rule_violations(session, batch, chapters_data)

        assert stats["violations"] == 0
        assert session.turn_count == 0


# ---------------------------------------------------------------------------
# 只 flag、不拒收：入库路径的硬约束
# ---------------------------------------------------------------------------


async def _seed_user_note(test_db) -> tuple:
    uid = str(uuid.uuid4())
    nid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            User(
                id=uid,
                email=f"b4{uid[:8]}@example.com",
                username=f"b{uid[:8]}",
                hashed_password="x",
                is_active=True,
            )
        )
        await db.commit()
    async with test_db() as db:
        db.add(
            Note(
                id=nid,
                user_id=uid,
                title="直流系统",
                source_type=SourceType.pdf,
                status=NoteStatus.archived,
            )
        )
        await db.commit()
    return uid, nid


class TestFlaggedButStillSaved:
    @pytest.mark.asyncio
    async def test_card_with_rule_violation_is_saved_and_flagged(self, test_db):
        """★ C1/C4 违规的卡片**仍然入库**，但在 `metadata.rule_flags` 里留痕

        这条是"门决定扔不扔"的护栏：谁把 C1 加进 `reject_reason`，这里就会红。
        """
        from app.services.card_intake_service import save_cards_idempotent

        uid, nid = await _seed_user_note(test_db)
        violating = _card(
            content="直流母线电压异常的判据与处置顺序：偏离额定值 ±10% 即判为异常，偏高多因整定过高。",
            source_text="模型改写的出处，不在原文里",
        )
        async with test_db() as db:
            outcome = await save_cards_idempotent(
                db,
                uid,
                nid,
                {"chapter_title": "C", "content": CHAPTER_TEXT},
                "摘要",
                [violating],
                prompt_version="2",
            )

        assert len(outcome.created) == 1, "违规卡片被拒收了 —— 门槛会通过影子转正级联删题"
        assert outcome.rejected == [], outcome.rejected
        assert outcome.flagged, "违规没有留痕"
        card = outcome.created[0]
        metadata = card.metadata_ or {}
        assert metadata.get("rule_flags"), metadata
        assert metadata.get("self_check"), "自检布尔必须落库（D2 要做「自称 true 实为 false」对账）"
        assert metadata.get("standalone_question")

    @pytest.mark.asyncio
    async def test_good_card_has_self_check_without_flags(self, test_db):
        from app.services.card_intake_service import save_cards_idempotent

        uid, nid = await _seed_user_note(test_db)
        async with test_db() as db:
            outcome = await save_cards_idempotent(
                db,
                uid,
                nid,
                {"chapter_title": "C", "content": CHAPTER_TEXT},
                "摘要",
                [_card()],
                prompt_version="2",
            )
        assert outcome.flagged == []
        metadata = outcome.created[0].metadata_ or {}
        assert set(metadata["self_check"]) == set(CARD_SELF_CHECK_FIELDS)
        assert "rule_flags" not in metadata

    @pytest.mark.asyncio
    async def test_min_content_chars_gate_is_unchanged(self, test_db):
        """★ 入库门**没有**被抬高：40 字卡仍然能进（B4 的核心否决项）

        审计实测：40 字门会拒掉 1898/3749（50.6%），因影子转正级联 ⇒ 等效删
        1855 道题 + 751 行复习状态。所以本轮只改约束、不改门。
        """
        from app.services.card_intake_service import GateConfig, save_cards_idempotent

        assert GateConfig().min_content_chars == 10, "入库门被改了 —— 这是一条已否决的方向"
        uid, nid = await _seed_user_note(test_db)
        short = _card(
            title="短卡",
            content="直流母线电压偏离 ±10% 即判为异常。",
            source_text="直流母线电压偏离额定值 ±10% 即判为异常",
        )
        async with test_db() as db:
            outcome = await save_cards_idempotent(
                db,
                uid,
                nid,
                {"chapter_title": "C", "content": CHAPTER_TEXT},
                "摘要",
                [short],
                prompt_version="2",
            )
        assert len(outcome.created) == 1, "40 字以下的卡被拒了 —— 门槛不许动"


# ---------------------------------------------------------------------------
# 提示词侧：可判据是否真的写进了文本（版本号 2）
# ---------------------------------------------------------------------------


class TestPromptBecomesCheckable:
    """B4 的文本侧验收：每条判据都要能在提示词里指认出来（S3 起同时管厚度判据）"""

    def setup_method(self):
        from app.services.llm import prompts as P

        self.P = P
        self.text = P.UNDERSTANDING_SYSTEM_PROMPT

    def test_version_bumped(self):
        """改文本必升版（否则同一列上两种文本共用一个版本号，分组报表作废）

        ⚠️ S3：版本号是 **"7"** 不是 "3" —— 版本号**全局唯一**，`"3"` 已被
        `rag_answer` 占用（`qa_turns.prompt_version`）。撞号会让报表把"卡片"与
        "问答"混进同一个桶，而那正是 `prompt_version_report_service` 要报的缺陷。
        """
        assert self.P.PROMPT_VERSIONS["understanding_session"] == "7"
        # golden 与版本必须成对（`test_prompt_version` 的判据同源）
        from tests.test_prompt_golden import GOLDEN

        assert GOLDEN["understanding_session"][0] == "7"
        # 号不许与别的提示词撞（全局唯一规则的机器检查）
        others = {k: v for k, v in self.P.PROMPT_VERSIONS.items() if k != "understanding_session"}
        assert "7" not in set(others.values()), f"版本号 7 与别的提示词撞了：{others}"

    def test_four_checkable_conditions_present(self):
        for marker in ("C1 无指代", "C2 最小完备", "C3 可独立成题", "C4 出处逐字"):
            assert marker in self.text, f"缺少判据 {marker}"

    def test_c1_names_the_code_checkable_half(self):
        """C1 必须写明"title 不能是 content 的子串"—— 那是**代码**判的那一半"""
        assert "title 不能是 content 的子串" in self.text

    def test_c3_outputs_a_visible_judgement(self):
        assert "standalone_questions" in self.text
        assert "answerable" in self.text

    def test_t1_to_t4_thickness_criteria_present(self):
        """★ S3：厚度判据 T1–T4 必须都在文本里，且**数字与代码常量能对上**

        数字对不上的后果不是"提示词写得松"，而是模型被要求写 80 字、代码判 120 字
        ⇒ 每一张卡都被 flag ⇒ 每批都付一轮无效重问。

        ⚠️ T1 的**写作目标**是 130–180（比代码下限 120 高 10 字），这是实测校准：
        2026-11-25 的有界真跑里模型写出了 **119 字**（差 1 字被 flag），因为
        "120" 这个下界被它当成了目标值。硬下限仍写在文本里（可追溯），但目标是 130。
        """
        from app.services.llm import structured as S

        assert "T1 字数" in self.text and "T2 合链" in self.text
        assert "T3 两问" in self.text and "T4 出处覆盖" in self.text
        assert f"content **130–{S.CARD_MAX_CONTENT_CHARS} 字**" in self.text
        assert f"硬下限是 {S.CARD_MIN_CONTENT_CHARS}" in self.text, "硬下限必须仍然可追溯"
        assert f"（{S.CARD_MIN_SOURCE_CHARS}–200 字）" in self.text
        # 数量与厚度必须写成"同一笔预算"，否则模型会靠多切卡来凑厚度
        assert "数量与厚度是**同一笔预算**" in self.text
        assert "不得超过章节正文的 60%" in self.text

    def test_quantity_formula_replaces_five_to_fifteen(self):
        """★ "每章节 5–15 个" 换成了**上限公式** + 明确取消下限"""
        assert "min(15, ceil(正文字数 ÷ 300))" in self.text
        assert "少于 5 个是允许的" in self.text
        assert "5-15" not in self.text, "旧的下限说法还在 —— 那是「多而短」的激励源"
        assert "coverage_note" in self.text

    def test_exclusion_rules_now_include_split_cards(self):
        """排除清单从 5 条加到 6 条：第 6 条专门排除"把一条规定拆成两张卡" """
        start = self.text.index("排除清单")
        section = self.text[start : start + 700]
        for marker in ("1.", "2.", "3.", "4.", "5.", "6."):
            assert marker in section, f"排除清单缺少第 {marker} 条"
        assert "拆条型" in section, "第 6 条必须是「把一条完整规定拆成两张卡」"

    def test_sample_is_a_thin_vs_thick_contrast(self):
        """★ 样例从"一张 80–160 字的合格卡"换成**薄卡 ✗ / 厚卡 ✓ 对照**

        样例是最强指令：v2 的样例写着「正文 80–160 字」，实测 p50 就是 **81 字**
        （`_agenttmp/_s3_diag/diag81*.py`）。所以新样例把锚点挪到厚卡上，
        并且**必须同时给出薄卡**，否则模型不知道"哪一头是下限"。
        """
        start = self.text.index("【样例")
        sample = self.text[start : start + 1600]
        assert "✗ 薄卡" in sample and "✓ 厚卡" in sample
        thick_body = sample.split("✓ 厚卡")[1].split("正文：")[1].split("\n")[0]
        assert 120 <= len(thick_body) <= 180, f"厚卡样例正文 {len(thick_body)} 字，不在 120–180 之间"
        thin_body = sample.split("✗ 薄卡")[1].split("正文：")[1].split("\n")[0]
        assert len(thin_body) < 60, "薄卡样例太长，起不到「反面」的作用"
        # 样例自己必须遵守 C1（标题不能出现在正文里）
        title = sample.split("✓ 厚卡")[1].split("标题：")[1].split("\n")[0]
        assert title not in thick_body, "样例自己就违反了 C1"
        # 厚卡样例的出处必须落在 T4 的区间里
        source = sample.split("出处（逐字")[1].split("：", 1)[1].split("\n")[0]
        assert 100 <= len(source) <= 200, f"厚卡样例出处 {len(source)} 字，不在 100–200 之间"

    def test_five_self_check_booleans_in_output_shape(self):
        for name in CARD_SELF_CHECK_FIELDS:
            assert name in self.text, f"输出形状缺少自检布尔 {name}"

    def test_english_variant_is_aligned(self):
        """英文侧必须同形升级（否则英文用户拿到的是旧规则）"""
        en = self.P.system_prompt_for("understanding_session", locale="en")
        for marker in (
            "C1 No anaphora",
            "C2 Minimal completeness",
            "C3 Independently answerable",
            "C4 Verbatim source",
            "T1 Length",
            "T2 Chaining",
            "T3 Two questions",
            "T4 Source coverage",
            "standalone_questions",
        ):
            assert marker in en, f"英文版缺少 {marker}"
        assert "min(15, ceil(body characters / 300))" in en


# ---------------------------------------------------------------------------
# A-01 前半：逐字段合并（只覆盖模型真的回了的字段）
# ---------------------------------------------------------------------------


class TestBatchHeaderCarriesTheCap:
    """★ S3：名额必须**算好塞进 prompt**，而不是让模型自己做算术

    实测代价：B4 只把公式写进提示词时 pv=2 的上限遵守率是 90.8%，而 S3 把卡写厚之后
    掉到 50%–62%（`_agenttmp/_s3_diag/run3.log`）—— 模型为了让每张卡 ≥130 字，
    把 220 字的章节切成 3 张（名额只有 1）。把算好的数放进标题行就消掉了这次算术。
    """

    def test_cap_formula_matches_the_shared_harness_function(self):
        """与 `tests.prompteval.checks.chapter_card_cap` **同一个数**（两个工具不许说两个数）"""
        from app.services.understanding_service import _chapter_point_cap
        from tests.prompteval.checks import chapter_card_cap

        for chars in (0, 1, 94, 220, 276, 299, 300, 301, 600, 1916, 4200, 4500, 99999):
            assert _chapter_point_cap(chars) == chapter_card_cap(chars), chars

    def test_batch_header_shows_chars_and_cap(self):
        """批次的章节标题行必须同时给出**正文字数**与**名额**（模型两个都需要）"""
        from app.services.understanding_service import _chapter_point_cap

        text = (
            f"--- 章节 1.1: 3 操作术语和定义（本章正文字数 220，最多 {_chapter_point_cap(220)} 个知识点）---\n正文\n\n"
        )
        assert "本章正文字数 220" in text
        assert "最多 1 个知识点" in text

    def test_prompt_points_at_the_header_number(self):
        """提示词必须告诉模型"按标题行里那个数执行"，而不是自己算"""
        from app.services.llm import prompts as P

        text = P.UNDERSTANDING_SYSTEM_PROMPT
        assert "每章的标题行里已经写好了这个数" in text
        assert "不要自己重算" in text
        # 短章节的优先级：名额优先，长度让位（否则模型只能靠拆卡来满足 T1）
        assert "章节正文不足 300 字时" in text
        assert "绝对不要为了凑长度而拆成多张" in text

    """审计 A-01（P0）：重问结果**逐字段**合并，不允许整段替换

    审计甲实测：`_merge_repaired_points` + `reject_reason` → 合并后键只有
    `['content','title']`、`reject_reason="缺少原文出处（source_text）"`。
    这一组用例把"逐字段"钉成行为：谁再改回 `old_points[i] = point`，全红。
    """

    @staticmethod
    def _chapter(points: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [{"chapter_title": "C", "summary": "s", "points": points}]

    def test_omitted_source_text_is_kept(self):
        """★ 用例①：模型只回 `title`+`content` ⇒ 合并结果**仍带原 `source_text`** 且过得了门

        这是 A-01 的最小复现：整段替换后这个点会只剩两个键，入库门直接拒卡，
        而转正会把它当"新理解不再产出"的对照物 —— 于是旧卡连题目一起没了。
        """
        from app.services.card_intake_service import GateConfig, reject_reason
        from app.services.understanding_service import _merge_repaired_points

        original = _card()
        chapters_data = self._chapter([original])
        repaired = [{"chapter_title": "C", "points": [{"title": original["title"], "content": FIXED_CONTENT}]}]

        stats = _merge_repaired_points(
            chapters_data,
            repaired,
            [{"chapter_title": "C", "content": CHAPTER_TEXT}],
        )

        merged = chapters_data[0]["points"][0]
        assert merged["content"] == FIXED_CONTENT, "模型回了的字段没覆盖上（修复能力失效）"
        assert merged["source_text"] == GOOD_CARD["source_text"], "★ 原出处丢了 —— 这正是 A-01"
        # 其余"没回"的字段一律沿用原值
        assert merged["card_type"] == GOOD_CARD["card_type"]
        assert merged["standalone_question"] == GOOD_CARD["standalone_question"]
        assert merged["self_check"] == GOOD_CARD["self_check"]
        assert reject_reason(merged, GateConfig()) is None, "合并结果过不了入库门 ⇒ 会触发级联删除"
        assert stats["merged"] == 1 and stats["reverted"] == 0, stats

    def test_wrong_source_text_is_adopted_and_left_to_c4(self):
        """★ 用例②（C-04，2026-11-22 复审改语义）：错的出处**采用**，交给 C4 判

        改造前（本轮修复的第一版）：丢这个字段、保留原出处 ⇒ 旧出处对旧正文逐字成立，
        C4 抓不到；于是"正文讲 A、出处指 B"过门、过 C4、**零告警**入库
        （`C-repair-logic.md` C-04 实测）。可判的错被换成了不可判的错。

        现在：采用模型给的出处，代价是 C4 会红 —— 这正是我们要的"可判"。
        正文修复仍然生效（不能因为一个坏字段把整次修复扔掉）。
        """
        from app.services.card_intake_service import GateConfig, reject_reason
        from app.services.understanding_service import _merge_repaired_points

        original = _card()
        chapters_data = self._chapter([original])
        repaired = [
            {
                "chapter_title": "C",
                "points": [
                    {
                        "title": original["title"],
                        "content": FIXED_CONTENT,
                        "source_text": WRONG_SOURCE_TEXT,
                    }
                ],
            }
        ]

        stats = _merge_repaired_points(
            chapters_data,
            repaired,
            [{"chapter_title": "C", "content": CHAPTER_TEXT}],
        )

        merged = chapters_data[0]["points"][0]
        assert merged["source_text"] == WRONG_SOURCE_TEXT, "★ 采用 + 交给 C4（静默丢弃 = 不可判）"
        assert merged["content"] == FIXED_CONTENT, "一个坏出处把整次修复带走了"
        assert stats["reverted"] == 0, "这种情形不该回退（正文是好的）"
        assert stats["source_flagged"] == 1, stats
        assert reject_reason(merged, GateConfig()) is None, "门只判必填形状；C4 是 flag 不是拒收"
        # ★ C4 必须真的抓得住它（这就是"可判"）
        outcome = validate_items([merged], CardPoint, source="c04", rules=(card_rule_factory(CHAPTER_TEXT),))
        assert any("C4" in issue.reason for issue in outcome.flagged), [issue.reason for issue in outcome.issues]

    def test_empty_value_semantics_are_documented(self):
        """空值判据：`None` / 空串 / 纯空白 / 空容器 = **没回**；`False` / `0` = **回了**

        选"`\"\"` 算没回"的理由见 `_model_returned` 的 docstring：原值是已经过门的
        值，而卡片没有"清空出处/清空标题后仍然合规"这种状态；把它当"回了"只会
        依赖回退兜底，等于白扔一次修复。布尔 `False` 是有意义的修正，不能被吃掉。
        """
        from app.services.understanding_service import _model_returned

        for empty in (None, "", "   \n\t", [], {}, (), set()):
            assert _model_returned(empty) is False, f"{empty!r} 应判成'没回'"
        for returned in (False, 0, 0.0, True, "x", ["a"], {"k": True}):
            assert _model_returned(returned) is True, f"{returned!r} 应判成'回了'"


# ---------------------------------------------------------------------------
# A-01 后半：修不好 ⇒ 保原卡（绝不允许"因为修不好所以被删"）
# ---------------------------------------------------------------------------


class TestA01KeepsCardWhenRepairFails:
    @pytest.mark.asyncio
    async def test_unfixable_card_stays_byte_identical(self, caplog):
        """★ 用例③：重问后仍不合规 ⇒ **原卡字段一字不变**、不被判成"新理解不再产出"、日志有记录

        "修不好就换个残卡上去"是最贵的失败模式：残卡的指纹从 `confirmed_hashes`
        里消失 ⇒ 转正时同名卡连同题目与复习记录一起删。回退之后指纹必须**与原来
        一模一样**，那样旧卡才算"仍被产出"。
        """
        from app.services.card_intake_service import GateConfig, card_content_hash, reject_reason
        from app.services.understanding_service import repair_card_rule_violations

        violating = _card(content=C1_VIOLATING_CONTENT)
        assert reject_reason(violating, GateConfig()) is None, "素材自己必须过得了门（否则回退判据没意义）"
        snapshot = json.loads(json.dumps(violating, ensure_ascii=False))
        original_hash = card_content_hash(violating["title"], violating["content"])

        batch = [{"chapter_title": "8 故障及事故处理", "content": CHAPTER_TEXT}]
        chapters_data = [{"chapter_title": "8 故障及事故处理", "summary": "s", "points": [violating]}]
        # 重问只回了一个**过短**的正文（4 字）⇒ 合并后仍过不了门（正文过短）
        session = _FakeUnderstandingSession([_chapters_payload([{"title": violating["title"], "content": "看这里。"}])])

        with caplog.at_level(logging.WARNING, logger="app.services.understanding_service"):
            stats = await repair_card_rule_violations(session, batch, chapters_data)

        points = chapters_data[0]["points"]
        assert len(points) == 1, "回退不许删掉条目"
        assert points[0] is violating, "原卡被合并结果替换了（那会把旧卡判成 stale）"
        assert points[0] == snapshot, "原卡字段被改动了"
        assert card_content_hash(points[0]["title"], points[0]["content"]) == original_hash, (
            "指纹变了 ⇒ 转正时会判成'新理解不再产出'"
        )
        assert stats["reverted"] == 1, stats
        assert stats["kept_unfixed"] == [violating["title"]], stats
        assert stats["remaining"] >= 1, "仍违规的条目应该还数得出来（它已入库并记 flag）"
        assert any("保留原卡未修正" in record.getMessage() for record in caplog.records), [
            record.getMessage() for record in caplog.records
        ]


# ---------------------------------------------------------------------------
# A-01 端到端：一次真实的理解 + 重问 + 影子转正，卡片不许消失
# ---------------------------------------------------------------------------


async def _seed_card(
    test_db,
    uid: str,
    nid: str,
    title: str,
    content: str,
    *,
    source_text: str = GOOD_CARD["source_text"],
    chapter_title: str | None = None,
) -> str:
    """直接放一张**非影子**旧卡（模拟"上一次理解产出的卡"，用户已经复习过）

    `chapter_title` 是 P0-B 的判据：响应被截断时，转正侧要靠它把"没有完整结果的
    章节"里的旧卡捞出来保住（见 `card_intake_service.protect_old_cards_of_missing_chapters`）。
    """
    from app.services.card_intake_service import card_content_hash

    cid = str(uuid.uuid4())
    async with test_db() as db:
        db.add(
            KnowledgeCard(
                id=cid,
                user_id=uid,
                note_id=nid,
                card_type=CardType.concept,
                title=title,
                content=content,
                source_text=source_text,
                content_hash=card_content_hash(title, content),
                chapter_title=chapter_title,
            )
        )
        await db.commit()
    return cid


class TestA01EndToEnd:
    @pytest.mark.asyncio
    async def test_card_survives_repair_that_omits_source_text(self, test_db, monkeypatch):
        """★ 用例④（A-01 的直接回归）：C1 违规 + "只回两个字段"的重问 ⇒ **该卡仍在库**

        走的是生产链路：影子生成 → 逐字段合并 → 入库门 → 影子转正（含删过期旧卡）。
        老实现下这条会红两处：① 合并后的残卡被入库门拒收（`rejected_cards=1`）；
        ② `confirmed_hashes` 为空 ⇒ 转正把旧卡删掉 ⇒ **这篇笔记一张卡都不剩**。
        """
        from app.services.card_intake_service import card_content_hash
        from app.services.llm_service import LLMService
        from app.services.shadow_promotion import promote_shadow_cards
        from app.services.understanding_service import process_note_understanding

        uid, nid = await _seed_user_note(test_db)
        title = GOOD_CARD["title"]
        await _seed_card(
            test_db,
            uid,
            nid,
            title,
            "上一次理解产出的旧正文：偏离 ±10% 即判为异常，用户已经复习过这张卡。",
        )

        # 第一轮：模型重出这张卡时写成了 C1 违规；第二轮（重问）：**只回两个字段**
        broken = _card(content=C1_VIOLATING_CONTENT)
        session = _FakeUnderstandingSession(
            [_chapters_payload([broken]), _chapters_payload([{"title": title, "content": FIXED_CONTENT}])]
        )
        monkeypatch.setattr(LLMService, "create_understanding_session", lambda _self: session)

        markdown = f"# 8 故障及事故处理\n\n{CHAPTER_TEXT}\n"
        async with test_db() as db:
            result = await process_note_understanding(
                db,
                note_id=nid,
                user_id=uid,
                markdown_content=markdown,
                shadow=True,
            )

        assert session.turn_count == 2, f"没有发生重问（轮次={session.turn_count}）"
        assert result["rejected_cards"] == 0, "合并结果被入库门拒收 —— A-01 的老路径"
        new_hash = card_content_hash(title, FIXED_CONTENT)
        assert new_hash in result["confirmed_hashes"], "新卡指纹不在 confirmed 里 ⇒ 转正会把它当 stale"

        async with test_db() as db:
            await promote_shadow_cards(db, nid, result["confirmed_hashes"])

        async with test_db() as db:
            cards = list((await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars().all())

        assert len(cards) == 1, f"卡片没保住（库里剩 {len(cards)} 张）—— A-01 的后果"
        card = cards[0]
        assert card.title == title
        assert card.content == FIXED_CONTENT, "修好的正文没有入库"
        assert card.source_text == GOOD_CARD["source_text"], "source_text 没有沿用原值（逐字段合并失效）"
        assert card.content_hash == new_hash
        assert card.is_shadow is False, "影子卡没有转正"


# ---------------------------------------------------------------------------
# 反过度保守：整段回全字段的路径行为不变
# ---------------------------------------------------------------------------


class TestA01FullResponseStillApplies:
    @pytest.mark.asyncio
    async def test_full_field_repair_overwrites_every_field(self):
        """★ 用例⑤：模型**整段回全字段**时，每个字段都要被采用（修复能力不许被废掉）

        逐字段合并的失败形态有两种：丢字段（A-01）和"什么都不覆盖"（修复形同虚设）。
        这条盯后者：`is_key_point` / `is_difficulty` 这类布尔**必须是回值**，
        不能被"空值判据"吃掉。
        """
        from app.services.understanding_service import repair_card_rule_violations

        violating = _card(content=C1_VIOLATING_CONTENT, is_key_point=True, is_difficulty=True)
        full = _card(
            content=THICK_FIXED_CONTENT,
            source_text=THICK_ALT_SOURCE_TEXT,
            standalone_question="电压异常时，处置顺序是什么？",
            standalone_questions=["电压异常时先做什么？", "告警与实测值不一致时为什么不能停用充电装置？"],
            is_key_point=False,
            is_difficulty=False,
        )
        full["self_check"] = {name: False for name in CARD_SELF_CHECK_FIELDS}
        batch = [{"chapter_title": "C", "content": CHAPTER_TEXT}]
        chapters_data = [{"chapter_title": "C", "summary": "s", "points": [violating]}]
        session = _FakeUnderstandingSession([_chapters_payload([full])])

        stats = await repair_card_rule_violations(session, batch, chapters_data)

        merged = chapters_data[0]["points"][0]
        assert merged == full, f"整段回全字段时没有全部覆盖：{merged}"
        assert merged["source_text"] == THICK_ALT_SOURCE_TEXT, "逐字的新出处没有被采用"
        assert merged["is_key_point"] is False and merged["is_difficulty"] is False, "布尔回值被当成'没回'"
        assert stats["reverted"] == 0 and stats["remaining"] == 0, stats


# ---------------------------------------------------------------------------
# C-04（2026-11-22 复审）：错的出处**不许静默入库**
# ---------------------------------------------------------------------------


class TestC04WrongSourceIsJudgeable:
    """模型回的出处不属本章 ⇒ **采用**并在入库时被 C4 flag（而不是丢字段、零告警）

    复审实测的两种结果：
    - 采用错出处（本轮之前）⇒ 入库时 C4 flag（可判、可见）；
    - 丢弃错出处（本轮修复的第一版）⇒ 旧出处对旧正文逐字成立，C4 静默通过
      ⇒ 库里"正文讲 A、出处指 B"，一个告警都没有。
    现在回到第一种，并把它钉死：**"不会静默入库"** 是本用例的唯一判据。
    """

    @pytest.mark.asyncio
    async def test_wrong_source_from_repair_is_flagged_not_swallowed(self, test_db, monkeypatch):
        from app.services.llm_service import LLMService
        from app.services.understanding_service import process_note_understanding

        uid, nid = await _seed_user_note(test_db)
        title = GOOD_CARD["title"]

        # 第一轮：C1 违规（正文复述标题），出处正常 ⇒ 触发定向重问
        broken = _card(content=C1_VIOLATING_CONTENT)
        # 重问：正文修好了，但出处是模型改写的（不是本章原文的连续子串）
        repaired = {"title": title, "content": FIXED_CONTENT, "source_text": WRONG_SOURCE_TEXT}
        session = _FakeUnderstandingSession([_chapters_payload([broken]), _chapters_payload([repaired])])
        monkeypatch.setattr(LLMService, "create_understanding_session", lambda _self: session)

        markdown = f"# 8 故障及事故处理\n\n{CHAPTER_TEXT}\n"
        async with test_db() as db:
            await process_note_understanding(db, note_id=nid, user_id=uid, markdown_content=markdown)

        assert session.turn_count == 2, f"没有发生重问（轮次={session.turn_count}）"
        async with test_db() as db:
            cards = list((await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars().all())

        assert len(cards) == 1, f"卡片没入库（剩 {len(cards)} 张）—— 静默丢弃出处又吞了整张卡"
        card = cards[0]
        assert card.content == FIXED_CONTENT, "正文修复仍然生效"
        assert card.source_text == WRONG_SOURCE_TEXT, "★ 错出处必须被采用，否则 C4 判不到它"
        flags = (card.metadata_ or {}).get("rule_flags") or []
        assert any("C4" in str(flag) for flag in flags), (
            f"★ 错出处**静默**入库了（metadata.rule_flags={flags}）—— C-04 的原始形态"
        )


# ---------------------------------------------------------------------------
# C-09（2026-11-23 复审）：`self_check: {}` 必须**清掉**旧值，不许沿用旧卡的自评
# ---------------------------------------------------------------------------


def _chapters_payload_for(chapters: List[Dict[str, Any]]) -> str:
    """多章节响应（`_chapters_payload` 只能拼一章，同名章节的用例需要它）"""
    return json.dumps({"chapters": chapters}, ensure_ascii=False)


class TestC09EmptySelfCheckClearsOldValue:
    """`self_check` 是**唯一合法的空容器**，`{}` 的语义是"这一轮一条自检都没通过"

    缺陷形态（审计 C-09）：`_model_returned({})` ⇒ False ⇒ 判成"没回" ⇒ 沿用旧卡的
    5 个 true。而正文已经被重写，那 5 个 true 是关于**旧正文**的断言；它落进
    `metadata.self_check` 之后就是对新正文的自评，而那一列是"模型自称 vs 代码判决"
    这个幻觉率指标的**唯一分子**。
    """

    def test_empty_self_check_is_cleared_not_kept(self):
        """★ 显式回 `{}` ⇒ 合并结果里**没有** `self_check` 键"""
        from app.services.understanding_service import _merge_one_point

        original = _card()
        assert original["self_check"], "素材必须自带旧自评（否则这句话没有意义）"

        merged = _merge_one_point(original, {"self_check": {}}, CHAPTER_TEXT)

        assert "self_check" not in merged, (
            "★ C-09：`self_check: {}` 被当成'没回' ⇒ 旧卡的自评被沿用到新正文上"
            f"（merged['self_check']={merged.get('self_check')}）"
        )
        assert merged["content"] == original["content"], "清空自评不该顺手改别的字段"
        assert original["self_check"], "不许原地改入参（`_merge_one_point` 返回新 dict）"

    def test_omitted_self_check_still_keeps_old_value(self):
        """对照：**缺席**（不是显式 `{}`）仍算"没回"，必须沿用原值

        没有这一条，"把 `{}` 与缺席一视同仁地清掉"也能让上一条绿 ——
        那会把"模型整段回全字段时漏写 self_check"变成一次静默的清空。
        """
        from app.services.understanding_service import _merge_one_point

        original = _card()
        merged = _merge_one_point(original, {"content": FIXED_CONTENT}, CHAPTER_TEXT)

        assert merged["self_check"] == GOOD_CARD["self_check"], "缺席 ≠ 显式空：缺席必须沿用原值"
        assert merged["content"] == FIXED_CONTENT

    @pytest.mark.asyncio
    async def test_empty_self_check_does_not_reach_metadata(self, test_db, monkeypatch):
        """★ 端到端：重问回 `self_check: {}` ⇒ 新卡的 `metadata` 里**没有** `self_check`

        落库侧是 `self_check = point.get("self_check") or {}` + `if self_check:`
        （`card_intake_service.py:632-634`）⇒ "清掉"与"不写"同形：没有自评就不要
        有自评字段。旧行为下这里会是**旧卡**的 5 个 true。
        """
        from app.services.llm_service import LLMService
        from app.services.understanding_service import process_note_understanding

        uid, nid = await _seed_user_note(test_db)
        # 第一轮：C1 违规（正文复述标题）⇒ 触发重问；自评全是 True（关于这张旧正文）
        broken = _card(content=C1_VIOLATING_CONTENT)
        # 重问：正文改好了、显式回 `self_check: {}`（"我这轮没自检"）
        repaired = {"title": broken["title"], "content": FIXED_CONTENT, "self_check": {}}
        session = _FakeUnderstandingSession([_chapters_payload([broken]), _chapters_payload([repaired])])
        monkeypatch.setattr(LLMService, "create_understanding_session", lambda _self: session)

        markdown = f"# 8 故障及事故处理\n\n{CHAPTER_TEXT}\n"
        async with test_db() as db:
            await process_note_understanding(db, note_id=nid, user_id=uid, markdown_content=markdown)

        assert session.turn_count == 2, f"没有发生重问（轮次={session.turn_count}）"
        async with test_db() as db:
            cards = list((await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars().all())

        assert len(cards) == 1, f"卡片没入库（剩 {len(cards)} 张）"
        card = cards[0]
        assert card.content == FIXED_CONTENT, "正文修复仍然生效"
        metadata = card.metadata_ or {}
        assert "self_check" not in metadata, (
            f"★ C-09：旧正文的自评被写进新卡 metadata（{metadata.get('self_check')}）—— 幻觉率指标混两代文本"
        )


# ---------------------------------------------------------------------------
# C-10（2026-11-23 复审）：同名章节的修复必须各落各章
# ---------------------------------------------------------------------------


class TestC10DuplicateChapterTitlesStayInTheirOwnChapter:
    """真库 `641aac17…` 有 **3 个同名章节 `a) 现象`** 且同批（连续 3 章）

    旧实现"标题优先"⇒ 三章的 `points` 全部并进**第一章**：第 2/3 章保持未修复，
    第 1 章被追加"属于别章"的条目（其 `source_text` 不在本章原文里 ⇒ 入库时被 C4 flag）。
    """

    CHAPTER_TITLE = "a) 现象"

    #: (章节原文, 卡片标题, 修复后的正文, 修复后采用的**只在本文**出现的逐字出处)
    CASES = [
        (
            "现象甲：直流母线电压偏高，多因充电装置整定过高。",
            "现象甲判据",
            "先核对充电装置整定值，再切至备用充电装置。",
            "直流母线电压偏高，多因充电装置整定过高",
        ),
        (
            "现象乙：充电模块掉线导致母线电压偏低。",
            "现象乙判据",
            "先确认充电模块在离线列表里，再检查模块供电。",
            "充电模块掉线导致母线电压偏低",
        ),
        (
            "现象丙：蓄电池组开路引起母线电压波动。",
            "现象丙判据",
            "先核对接线端子紧固与内阻测试记录，再更换开路单节。",
            "蓄电池组开路引起母线电压波动",
        ),
    ]

    @pytest.mark.asyncio
    async def test_three_same_titled_chapters_get_their_own_repairs(self):
        from app.services.understanding_service import repair_card_rule_violations

        batch = [{"chapter_title": self.CHAPTER_TITLE, "content": text} for text, *_ in self.CASES]
        chapters_data = []
        for text, title, _fixed_content, _fixed_source in self.CASES:
            # 原始卡：正文复述标题（C1 违规）⇒ 三章都会触发重问；出处逐字、过得了门
            original = _card(title=title, content=f"{title}：{text}", source_text=text)
            chapters_data.append({"chapter_title": self.CHAPTER_TITLE, "summary": "s", "points": [original]})

        repaired_chapters = [
            {
                "chapter_title": self.CHAPTER_TITLE,
                "points": [{"title": title, "content": fixed_content, "source_text": fixed_source}],
            }
            for _text, title, fixed_content, fixed_source in self.CASES
        ]
        session = _FakeUnderstandingSession([_chapters_payload_for(repaired_chapters)])

        stats = await repair_card_rule_violations(session, batch, chapters_data)

        points_per_chapter = [len(chapter_data["points"]) for chapter_data in chapters_data]
        assert points_per_chapter == [1, 1, 1], f"★ C-10：多章的修复被并进了同一章（每章条数={points_per_chapter}）"
        for index, (_text, title, fixed_content, fixed_source) in enumerate(self.CASES):
            merged = chapters_data[index]["points"][0]
            assert merged["title"] == title, f"第 {index + 1} 章的条目被换成了别章的"
            assert merged["content"] == fixed_content, f"第 {index + 1} 章没拿到自己的修复"
            assert merged["source_text"] == fixed_source, (
                f"第 {index + 1} 章的出处比对用了别章的原文（`_chapter_text_for` 映射错了）"
            )
        assert stats["repaired"] == 3 and stats["reverted"] == 0, stats
        assert stats["source_flagged"] == 0, f"合法的逐字出处被判成'不是本章原文'：{stats}"
        assert stats["remaining"] == 0, f"三章都该修好了：{stats}"


# ---------------------------------------------------------------------------
# C-11（2026-11-23 复审）：章节原文映射必须强制，且**绝不返回空串**
# ---------------------------------------------------------------------------


class TestC11ChapterTextMapping:
    """`_chapter_text_for` 三级：① 标题唯一 ⇒ 按标题 ② 位置（强制越界检查）③ 拼接全部

    判据空档的代价写在函数 docstring 里：空原文对 `_source_text_is_verbatim` 是
    **无条件放行**，而 `structured.card_rule_issues` 的 C4 同样在 `chapter` 为空时
    跳过 ⇒ "多返一章"会让 C4 静默失效（形同虚设）。
    """

    def test_unique_title_wins_over_position(self):
        """① 标题唯一 ⇒ 按标题（抗"整批错位"）"""
        from app.services.understanding_service import _chapter_text_for

        batch = [
            {"chapter_title": "A", "content": "甲章正文"},
            {"chapter_title": "B", "content": "乙章正文"},
            {"chapter_title": "C", "content": "丙章正文"},
        ]
        # 模型把章节顺序返成 C / A / B（位置与标题不一致）
        chapters_data = [
            {"chapter_title": "C", "points": []},
            {"chapter_title": "A", "points": []},
            {"chapter_title": "B", "points": []},
        ]

        assert _chapter_text_for(chapters_data, chapters_data[0], batch) == "丙章正文", (
            "★ 标题唯一时必须按标题取原文（按位置会拿到甲章 ⇒ 合法出处被判 False）"
        )
        assert _chapter_text_for(chapters_data, chapters_data[1], batch) == "甲章正文"

    def test_duplicate_titles_fall_back_to_position(self):
        """② 标题不唯一 ⇒ 按位置（同名章节不能都取第一章）"""
        from app.services.understanding_service import _chapter_text_for

        batch = [{"chapter_title": "a) 现象", "content": f"第{i}章正文"} for i in range(3)]
        chapters_data = [{"chapter_title": "a) 现象", "points": []} for _ in range(3)]

        texts = [_chapter_text_for(chapters_data, chapter_data, batch) for chapter_data in chapters_data]
        assert texts == ["第0章正文", "第1章正文", "第2章正文"], f"同名章节按位置取错：{texts}"

    def test_out_of_range_position_returns_all_chapter_texts(self, caplog):
        """③ 位置越界（模型多返章节）⇒ 拼接本批全部正文 + WARNING，**绝不返回 `""`**"""
        from app.services.understanding_service import _chapter_text_for

        batch = [
            {"chapter_title": "A", "content": "甲章正文"},
            {"chapter_title": "B", "content": "乙章正文"},
        ]
        chapters_data = [
            {"chapter_title": "A", "points": []},
            {"chapter_title": "B", "points": []},
            {"chapter_title": "C", "points": []},
        ]

        with caplog.at_level(logging.WARNING, logger="app.services.understanding_service"):
            text = _chapter_text_for(chapters_data, chapters_data[2], batch)

        assert text != "", "★ 返回空串 ⇒ `_source_text_is_verbatim` 无条件放行 ⇒ C4 形同虚设"
        assert text == "甲章正文\n乙章正文", f"第三级应拼接本批全部正文，实际 {text!r}"
        messages = [record.getMessage() for record in caplog.records]
        assert any("任一章节" in message for message in messages), messages

    def test_never_returns_empty_string_for_any_target(self):
        """③ 的边界：只要本批有正文，任何 target 都必须拿到**非空**原文"""
        from app.services.understanding_service import _chapter_text_for

        batch = [{"chapter_title": "a) 现象", "content": "甲章正文"} for _ in range(2)]
        chapters_data = [{"chapter_title": "a) 现象", "points": []} for _ in range(4)]  # 多返 2 章

        for chapter_data in chapters_data:
            assert _chapter_text_for(chapters_data, chapter_data, batch), "某一章拿到了空原文"

    def test_bogus_source_of_extra_chapter_is_flagged(self, caplog):
        """③ 的功能判据：位置越界时，**不在任何一章**的出处必须被 flag（老行为是 0 条）"""
        from app.services.understanding_service import _merge_repaired_points

        batch = [
            {"chapter_title": "A", "content": "甲章正文：母线电压偏高。"},
            {"chapter_title": "B", "content": "乙章正文：充电模块掉线。"},
        ]
        chapters_data = [
            {"chapter_title": "A", "summary": "s", "points": []},
            {"chapter_title": "B", "summary": "s", "points": []},
            {"chapter_title": "C", "summary": "s", "points": []},
        ]
        repaired = [
            {"chapter_title": "A", "points": []},
            {"chapter_title": "B", "points": []},
            {
                "chapter_title": "C",
                "points": [
                    {
                        "title": "多出来的第三张",
                        "content": "修复后的正文，长度足够过入库门。",
                        "source_text": "这句话不在本批任何一章的正文里",
                    }
                ],
            },
        ]

        with caplog.at_level(logging.WARNING, logger="app.services.understanding_service"):
            stats = _merge_repaired_points(chapters_data, repaired, batch)

        assert stats["source_flagged"] == 1, (
            f"★ 老行为下这里返回空串 ⇒ 任意出处都放行（source_flagged={stats['source_flagged']}）"
        )
        assert chapters_data[2]["points"][0]["source_text"] == "这句话不在本批任何一章的正文里"

    @pytest.mark.asyncio
    async def test_missing_middle_chapter_still_lands_on_the_right_chapter(self):
        """① 少返一章（标题保持）⇒ 修复必须落到**它自己的**章节，不是按位置落到邻章

        这是"少返 ⇒ 整批错位"的回归保护：纯按位置映射时，`repaired[1]`（属于丙章）
        会落到 `chapters_data[1]`（乙章）⇒ 丙章的修复写进乙章、丙章保持违规。
        标题唯一 ⇒ 走第①级，位置偏移不影响。
        """
        from app.services.understanding_service import repair_card_rule_violations

        batch = [
            {"chapter_title": "甲", "content": "甲章正文：母线电压偏高。"},
            {"chapter_title": "乙", "content": "乙章正文：充电模块掉线。"},
            {"chapter_title": "丙", "content": "丙章正文：蓄电池组开路。"},
        ]
        chapters_data = [
            {
                "chapter_title": title,
                "summary": "s",
                "points": [_card(title=f"{title}章判据", content=f"{title}章判据：{content}", source_text=content)],
            }
            for title, content in (
                ("甲", "甲章正文：母线电压偏高。"),
                ("乙", "乙章正文：充电模块掉线。"),
                ("丙", "丙章正文：蓄电池组开路。"),
            )
        ]
        # 重问只回了甲、丙两章（少了中间的乙章），标题保持原样
        repaired = [
            {"chapter_title": "甲", "points": [{"title": "甲章判据", "content": "修复甲：先核对母线电压实测值。"}]},
            {"chapter_title": "丙", "points": [{"title": "丙章判据", "content": "修复丙：先查蓄电池组端电压。"}]},
        ]
        session = _FakeUnderstandingSession([_chapters_payload_for(repaired)])

        stats = await repair_card_rule_violations(session, batch, chapters_data)

        assert chapters_data[0]["points"][0]["content"] == "修复甲：先核对母线电压实测值。", "甲章没拿到自己的修复"
        assert chapters_data[2]["points"][0]["content"] == "修复丙：先查蓄电池组端电压。", (
            "★ 丙章的修复按位置落到了乙章（少返一章 ⇒ 整批错位）"
        )
        assert chapters_data[1]["points"][0]["content"].startswith("乙章判据"), "乙章的卡被别章的修复覆盖了"
        assert stats["repaired"] == 2, f"只回了 2 章，不该有第 3 条修复：{stats}"
        assert stats["remaining"] == 1, f"乙章仍违规（模型没回它）：{stats}"

    @pytest.mark.asyncio
    async def test_extra_chapter_from_model_is_warned_not_silently_dropped(self, test_db, monkeypatch, caplog):
        """`process_note_understanding` 的 `if i >= len(batch): break` 必须留痕

        旧实现静默丢弃"多返的章节"⇒ 运维只看到"卡比预期少几张"，与"模型没抽到"
        无法区分（C-11 后半）。
        """
        from app.services.llm_service import LLMService
        from app.services.understanding_service import process_note_understanding

        uid, nid = await _seed_user_note(test_db)
        payload = _chapters_payload_for(
            [
                {"chapter_title": "8 故障及事故处理", "summary": "s", "points": [_card()]},
                {"chapter_title": "模型多返的章节", "summary": "s", "points": [_card(title="多余卡片")]},
            ]
        )
        session = _FakeUnderstandingSession([payload])
        monkeypatch.setattr(LLMService, "create_understanding_session", lambda _self: session)

        markdown = f"# 8 故障及事故处理\n\n{CHAPTER_TEXT}\n"
        with caplog.at_level(logging.WARNING, logger="app.services.understanding_service"):
            async with test_db() as db:
                await process_note_understanding(db, note_id=nid, user_id=uid, markdown_content=markdown)

        async with test_db() as db:
            cards = list((await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars().all())
        assert len(cards) == 1, f"多返的那张卡不该入库（库里 {len(cards)} 张）"

        messages = [record.getMessage() for record in caplog.records]
        assert any("多出的 1 个结果" in message for message in messages), messages
        assert any("模型多返的章节 1 个" in message for message in messages), f"本轮汇总里没有这个计数：{messages}"


# ---------------------------------------------------------------------------
# P0-B（2026-11-25）：截断抢救出的"半个 JSON"**不许**用来判 stale
# ---------------------------------------------------------------------------
#
# 缺陷形态（真库复现：4 章响应被截断到 62%）：
#   `parse_json_tolerant` 第三级容错把缺闭合括号的响应补成合法 JSON，返回**前缀**
#   并标 `status="partial"`；改前这个信号只写了一条 WARNING，
#   `_parse_understanding_response` 交给调用方的 dict 与"完整响应"**无法区分**。
#   于是响应里没出现的章节 = "本轮没有产出" ⇒ 它们的卡指纹进不了
#   `hashes_confirmed` ⇒ 影子转正判 stale ⇒ 旧卡连 `QuizItem` / `ReviewLog` /
#   `ReviewState` 一起级联删。第 3、4 章就这样**静默消失**。
#
# 唯一现存的截断兜底 `card_intake_service._keep_old_cards_for_truncated` 触发条件是
# `max_new_cards_per_run` 超限，与"JSON 被截断"不是同一件事；`last_truncated`
# 全仓只被一条日志读（`understanding_service.py` 的重试告警）。
#
# 修法（判据一个字不改，改的是喂给判据的输入）：`status == "partial"` 提升成与
# "门拒"同级的**账本事件** ⇒ 没有完整结果的那些章节，其旧卡指纹计入
# `hashes_confirmed`（`protect_old_cards_of_missing_chapters`）。
#
# 本节钉四件事：
#   ① 截断 ⇒ 没收到的章节的旧卡/旧题/复习记录**一条不动**，且账本可见；
#   ② 粒度是"只保护没拿到的章节"，不是整体跳过（收到的章节照旧按指纹判）；
#   ③ 反向：`status == "complete"` + 内容真变了 ⇒ **仍然删**（stale 判据不许被废掉）；
#   ④ 解析层：截断时 `parsed["partial"] is True`，完整时**没有这个键**。

#: P0-B 的三章（`batch_size=3` ⇒ 它们同属**一个**批次）
P0B_CHAPTERS = ("8 故障及事故处理", "9 母线电压监视", "10 蓄电池维护")


def _p0b_markdown() -> str:
    """三章 markdown：一个批次，才有"响应截断掉第三、四章"这个形态"""
    return (
        f"# {P0B_CHAPTERS[0]}\n\n{CHAPTER_TEXT}\n"
        f"# {P0B_CHAPTERS[1]}\n\n继电保护与自动装置的投退顺序应逐条核对，投退前后都要记录时间。\n"
        f"# {P0B_CHAPTERS[2]}\n\n蓄电池组每季度做一次核对性放电，单体电压低于 1.8V 必须退出运行并更换。\n"
    )


def _p0b_truncated_payload(points_first_chapter: List[Dict[str, Any]]) -> str:
    """截断响应：前两章 **JSON 完整**，第三章在字符串中间被切断（`finish_reason=length`）

    形态与真库一致：抢救（`_salvage_json_prefix`）只在真实的 `}`/`]` 处切开，
    且只接受栈深 ≤ 2 的闭合点 ⇒ 正好停在第二章收尾处 ⇒ **抢救出 2 章**。
    """
    two = _chapters_payload_for(
        [
            {"chapter_title": P0B_CHAPTERS[0], "summary": "摘要甲", "points": points_first_chapter},
            {"chapter_title": P0B_CHAPTERS[1], "summary": "摘要乙", "points": []},
        ]
    )
    assert two.endswith("]}"), two[-20:]
    # 去掉 `]}` 之后接一个"写到一半"的第三章：截断点落在一个字符串里
    return two[:-2] + f', {{"chapter_title": "{P0B_CHAPTERS[2]}", "summary": "摘要丙", "points": [{{"card_type": "conc'


def _p0b_parse_check():
    """自检：这串东西真的走"截断抢救"并且**只**抢救出 2 章（否则下面的用例是空转）"""
    from app.services.understanding_service import _parse_understanding_response

    parsed = _parse_understanding_response(_p0b_truncated_payload([_card()]))
    assert parsed.get("partial") is True, parsed
    assert [c["chapter_title"] for c in parsed["chapters"]] == list(P0B_CHAPTERS[:2]), parsed["chapters"]
    return parsed


class TestP0BTruncatedResponseKeepsHistory:
    @pytest.mark.asyncio
    async def test_truncated_response_keeps_unfinished_chapters(self, test_db, monkeypatch, caplog):
        """★ 用例③：`status="partial"` ⇒ 没收到的章节，旧卡/旧题/复习记录**一条不动**

        撤掉修复会红在哪：`promo["old_deleted"]` 从 0 变 2，下面四条"一条不少"
        全红 —— 第 3 章的两张旧卡、它们名下的题、`ReviewLog`、两个 `ReviewState`
        一起消失。而这一章的内容**根本没变**，只是响应被 max_tokens 截断在它之前。

        账本可见性也在这里钉住：`partial_batches` / `partial_protected_cards`
        两个计数 + 一条写明"保住了几张旧卡"的 WARNING + `chapters` 里给丢掉的
        章节补的那条摘要（改前连这条摘要都没有，"静默消失"在返回值上不可察）。
        """
        from app.models.quiz_item import QuizItem
        from app.models.review_log import ReviewLog
        from app.models.review_state import ITEM_TYPE_CARD, ITEM_TYPE_QUIZ, ReviewState
        from app.services.llm_service import LLMService
        from app.services.shadow_promotion import promote_shadow_cards
        from app.services.understanding_service import process_note_understanding

        _p0b_parse_check()  # 前提：这段响应真的是"截断抢救出 2 章"

        uid, nid = await _seed_user_note(test_db)
        # 第 3 章（本轮**没有完整结果**的那章）里有两张旧卡，用户都复习过
        old_a = await _seed_card(
            test_db,
            uid,
            nid,
            "蓄电池组核对性放电判据",
            "单体电压低于 1.8V 必须退出运行并更换。",
            chapter_title=P0B_CHAPTERS[2],
        )
        old_b = await _seed_card(
            test_db,
            uid,
            nid,
            "蓄电池组季度试验周期",
            "每季度做一次核对性放电，全年共四次。",
            chapter_title=P0B_CHAPTERS[2],
        )
        async with test_db() as db:
            quiz = QuizItem(
                id=str(uuid.uuid4()),
                user_id=uid,
                note_id=nid,
                card_id=old_a,
                question_type=QuestionType.choice,
                difficulty=DifficultyLevel.easy,
                question="单体电压低于多少必须更换？",
                answer="1.8V",
                is_shadow=False,
            )
            db.add(quiz)
            await db.commit()
            quiz_id = quiz.id
            db.add(
                ReviewLog(
                    user_id=uid,
                    quiz_id=quiz_id,
                    card_id=old_a,
                    note_id=nid,
                    user_answer="1.8V",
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
                    item_id=quiz_id,
                    interval_days=9,
                    repetition=3,
                    easiness_factor=2.6,
                )
            )
            db.add(
                ReviewState(
                    user_id=uid,
                    item_type=ITEM_TYPE_CARD,
                    item_id=old_a,
                    interval_days=9,
                    repetition=3,
                    easiness_factor=2.6,
                )
            )
            await db.commit()

        session = _FakeUnderstandingSession([_p0b_truncated_payload([_card()])])
        monkeypatch.setattr(LLMService, "create_understanding_session", lambda _self: session)

        caplog.set_level(logging.WARNING)
        async with test_db() as db:
            result = await process_note_understanding(
                db, note_id=nid, user_id=uid, markdown_content=_p0b_markdown(), shadow=True
            )

        # ── 账本 ──
        assert result["partial_batches"] == 1, result
        assert result["partial_protected_cards"] == 2, f"没把第 3 章的两张旧卡保住：{result}"
        assert P0B_CHAPTERS[2] in result["partial_chapter_titles"], result["partial_chapter_titles"]
        assert "响应被截断" in caplog.text, f"没有可读的 warning：{caplog.text[-500:]}"
        missing_summaries = [c for c in result["chapters"] if c["chapter_title"] == P0B_CHAPTERS[2]]
        assert missing_summaries and "截断" in missing_summaries[0]["summary"], (
            f"★ 丢掉的章节在 `chapters` 里没有痕迹（改前它连一条摘要都没有）：{result['chapters']}"
        )

        # ── 转正：一条都不许删 ──
        async with test_db() as db:
            promo = await promote_shadow_cards(db, nid, result["confirmed_hashes"])

        assert promo["old_deleted"] == 0, f"★ 截断把第 3 章的旧卡判成 stale 删掉了：{promo}"
        async with test_db() as db:
            cards = {
                c.id: c for c in (await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars()
            }
            quizzes = (await db.execute(select(QuizItem).where(QuizItem.note_id == nid))).scalars().all()
            logs = (await db.execute(select(ReviewLog).where(ReviewLog.note_id == nid))).scalars().all()
            states = {(s.item_type, s.item_id) for s in (await db.execute(select(ReviewState))).scalars()}

        assert old_a in cards, "★ 第 3 章的旧卡被删了（复习历史跟着没了）"
        assert old_b in cards, "★ 第 3 章的第二张旧卡被删了"
        assert [q.id for q in quizzes] == [quiz_id], "★ 旧题被删了"
        assert len(logs) == 1, "★ 复习记录被删了（不可再生）"
        assert (ITEM_TYPE_QUIZ, quiz_id) in states, "★ 题的复习状态被删了（孤儿会计入 due）"
        assert (ITEM_TYPE_CARD, old_a) in states, "★ 卡的复习状态被删了"
        # 第 1 章的新卡照常转正（截断不许把整轮的工作一起废掉）
        assert any(c.is_shadow is False and c.chapter_title == P0B_CHAPTERS[0] for c in cards.values()), (
            f"第 1 章的影子卡没转正：{[(c.title, c.is_shadow, c.chapter_title) for c in cards.values()]}"
        )

    @pytest.mark.asyncio
    async def test_partial_still_deletes_cards_of_fully_received_chapter(self, test_db, monkeypatch):
        """★ 用例③的粒度：**收到完整结果**的章节里，内容真变了的旧卡**仍然删**

        这条守的是"别把粒度做成整体跳过"：一个 30 章的笔记里只要有一批截断，
        "整轮不判 stale"会让所有章节的过期卡都留着，下一轮还截断就永远不收敛。
        抢救出来的章节是 **JSON 完整**的对象（`_salvage_json_prefix` 只在真实的
        `}`/`]` 处切开）⇒ 它这一章的"内容变了"是真证据，照删。
        """
        from app.models.knowledge_card import KnowledgeCard as Card
        from app.models.review_log import ReviewLog
        from app.services.card_intake_service import card_content_hash
        from app.services.llm_service import LLMService
        from app.services.shadow_promotion import promote_shadow_cards
        from app.services.understanding_service import process_note_understanding

        _p0b_parse_check()

        uid, nid = await _seed_user_note(test_db)
        # 第 1 章（本轮**拿到完整结果**）里内容已变的旧卡
        old_received = await _seed_card(
            test_db,
            uid,
            nid,
            "旧的母线电压判据",
            "偏离额定值 ±15% 才判为异常（旧阈值，本轮已被替换）。",
            chapter_title=P0B_CHAPTERS[0],
        )
        # 第 3 章（没拿到结果）里的旧卡
        old_missing = await _seed_card(
            test_db,
            uid,
            nid,
            "蓄电池组核对性放电判据",
            "单体电压低于 1.8V 必须退出运行并更换。",
            chapter_title=P0B_CHAPTERS[2],
        )
        async with test_db() as db:
            db.add(
                ReviewLog(
                    user_id=uid,
                    quiz_id=None,
                    card_id=old_received,
                    note_id=nid,
                    user_answer="x",
                    is_correct=True,
                    quality=4,
                    grading_method="manual",
                    review_at=datetime.now(timezone.utc),
                )
            )
            await db.commit()

        session = _FakeUnderstandingSession([_p0b_truncated_payload([_card()])])
        monkeypatch.setattr(LLMService, "create_understanding_session", lambda _self: session)

        async with test_db() as db:
            result = await process_note_understanding(
                db, note_id=nid, user_id=uid, markdown_content=_p0b_markdown(), shadow=True
            )

        protected = {card_content_hash("蓄电池组核对性放电判据", "单体电压低于 1.8V 必须退出运行并更换。")}
        assert protected <= result["confirmed_hashes"], "没拿到结果的章节的旧卡没被保住"
        assert result["partial_protected_cards"] == 1, result

        async with test_db() as db:
            promo = await promote_shadow_cards(db, nid, result["confirmed_hashes"])

        assert promo["old_deleted"] == 1, f"★ 收到完整结果那章的 stale 旧卡没删（粒度退化成整体跳过）：{promo}"
        async with test_db() as db:
            cards = {c.id for c in (await db.execute(select(Card).where(Card.note_id == nid))).scalars()}
            logs = (await db.execute(select(ReviewLog).where(ReviewLog.note_id == nid))).scalars().all()
        assert old_received not in cards, "★ 收到完整结果的章节里，内容真变了的旧卡该删"
        assert old_missing in cards, "★ 没拿到结果的章节的旧卡被误删"
        assert [log.card_id for log in logs] == [None] or [log.card_id for log in logs] == [], (
            "旧卡删了，它的复习记录该被置空/删除（不是留着指向不存在的卡）"
        )

    @pytest.mark.asyncio
    async def test_complete_response_still_deletes_changed_cards(self, test_db, monkeypatch):
        """★ 用例④（反向护栏）：`status="complete"` + 内容真变了 ⇒ **仍然删**

        防"修 A 把 stale 判据废掉"：截断守卫只在 `parsed["partial"]` 为真时触发；
        完整响应下内容真变了的旧卡照旧按指纹删（连同题目与复习记录），
        否则"真的不再产出"永远删不掉、同一张卡会永远留两份。
        """
        from app.models.review_log import ReviewLog
        from app.models.review_state import ITEM_TYPE_CARD, ReviewState
        from app.services.llm_service import LLMService
        from app.services.shadow_promotion import promote_shadow_cards
        from app.services.understanding_service import process_note_understanding

        uid, nid = await _seed_user_note(test_db)
        old_cid = await _seed_card(
            test_db,
            uid,
            nid,
            "旧的母线电压判据",
            "偏离额定值 ±15% 才判为异常（旧阈值，本轮已被替换）。",
            chapter_title=P0B_CHAPTERS[0],
        )
        async with test_db() as db:
            db.add(
                ReviewState(
                    user_id=uid,
                    item_type=ITEM_TYPE_CARD,
                    item_id=old_cid,
                    interval_days=6,
                    repetition=2,
                    easiness_factor=2.5,
                )
            )
            await db.commit()

        session = _FakeUnderstandingSession([_chapters_payload([_card()])])
        monkeypatch.setattr(LLMService, "create_understanding_session", lambda _self: session)

        markdown = f"# {P0B_CHAPTERS[0]}\n\n{CHAPTER_TEXT}\n"
        async with test_db() as db:
            result = await process_note_understanding(
                db, note_id=nid, user_id=uid, markdown_content=markdown, shadow=True
            )

        assert result["partial_batches"] == 0, "完整响应不该触发截断守卫"
        assert result["partial_protected_cards"] == 0, result
        assert result["partial_chapter_titles"] == [], result

        async with test_db() as db:
            promo = await promote_shadow_cards(db, nid, result["confirmed_hashes"])

        assert promo["old_deleted"] == 1, f"★ 内容真的变了却不删（stale 判据被截断守卫废掉了）：{promo}"
        assert promo["promoted"] == 1, promo
        async with test_db() as db:
            cards = {
                c.id for c in (await db.execute(select(KnowledgeCard).where(KnowledgeCard.note_id == nid))).scalars()
            }
            logs = (await db.execute(select(ReviewLog).where(ReviewLog.note_id == nid))).scalars().all()
            states = (await db.execute(select(ReviewState))).scalars().all()
        assert old_cid not in cards, "★ 旧卡没删（stale 清理失效）"
        assert old_cid not in {s.item_id for s in states}, "旧卡的状态没跟着删"


class TestP0BParseFlag:
    """解析层：`partial` 标记只在截断时出现，其余形状一字不变"""

    def test_truncated_response_is_marked_partial(self):
        from app.services.understanding_service import _parse_understanding_response

        parsed = _parse_understanding_response(_p0b_truncated_payload([_card()]))
        assert parsed.get("partial") is True
        assert len(parsed["chapters"]) == 2, "抢救出的章节数变了（判据的分母）"

    def test_complete_response_has_no_partial_key(self):
        """★ 形状护栏：完整响应**不许**多出 `partial` 键

        改前 `test_fixes::test_parse_understanding_response_robust` 断言
        `_parse_understanding_response(截断到无法抢救) == {"summary": "", "points": []}`
        —— 形状一改就红。所以 `partial` 只在**截断**这条路径上加。
        """
        from app.services.understanding_service import _parse_understanding_response

        complete = _parse_understanding_response(
            _chapters_payload_for([{"chapter_title": P0B_CHAPTERS[0], "summary": "s", "points": []}])
        )
        assert "partial" not in complete, complete
        assert complete["chapters"][0]["chapter_title"] == P0B_CHAPTERS[0]

        failed = _parse_understanding_response(
            '{"chapters": [{"chapter_title": "1 范围", "points": [{"card_type": "conc'
        )
        assert failed == {"summary": "", "points": []}, failed
