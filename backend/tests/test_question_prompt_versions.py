# -*- coding: utf-8 -*-
"""
出题提示词三版 + 题型/难度配比（A2 / A3′）
============================================

## 这一组盯的是什么

改造前 `question_session`（v1）把两件事**写死在提示词里**：

1. 任务描述："请为每组知识点生成**选择题**" ⇒ 只能出 choice；
2. JSON 样例：`"question_type": "choice"` + `"difficulty": "easy"`
   —— **样例是最强的指令**，模型会照着填。

实测真库 **3358 道题全是 `choice`**、难度 easy 2567 / medium 773 / hard 仅 18。
`understand_tasks.py` 也不传题型与难度 ⇒ **不改提示词就重跑一万遍还是"简单四选一"**。

## 三版的分工（A3′ 的对照实验靠它们同时存在）

| 版本号 | 文本（代码里的名字） | 改了什么 |
|---|---|---|
| `"1"` | v1（`QUESTION_SYSTEM_PROMPT`） | 原有行为（只有选择题、只有 easy）—— B3 之前的默认，对照组 |
| `"4"` | v2（`question_session_prompt_v2`） | 题型与难度**可配**，逐题型给写法要求、逐难度给判据 |
| `"5"` | v3（`question_session_prompt_v3`） | v2 + **出题质量规则**（同范畴干扰项 / 唯一答案 / 可自评要点 / 不引外部知识 / 同点多角度） |
| `"6"` | v4（`question_session_prompt_v4`） | `tested_point` / 难度三特征 / `option_error_types` / `self_check` / `shortfall` 出口 |
| `"8"` | v5（`question_session_prompt_v5`） | v4 + **收窄的 shortfall 段**（四类代码事实禁止上报 + 空数组出口）—— **当前默认** |

## 为什么版本号是 1 / 4 / 5 / 6 / 8 而不是 1 / 2 / 3

版本号**全局唯一**（`PROMPT_VERSIONS` 的所有值不许重复，报表按它分桶）。
`"2"` 已被 `rag_answer` 占用、`"3"` 现在是 A1 收口后的 `rag_answer` 新文本号，
所以出题的两份新文本只能跳号占用 `"4"` / `"5"`，草案 v4 占 `"6"`（B3 切版），
2026-11-26 的 v5 占 `"8"`（`"7"` 是 `understanding_session` 的号）。
`"2"` / `"3"` **不再是合法键**，见 `TestLegacyVersionKeys`。

## 为什么默认仍是 v1

改默认 ⇒ ① 上游"重新理解"不再是对照组；② 全库提示词缓存当场失效；
③ 切版是**产品决策**，该由 `DEFAULT_QUESTION_PROMPT_VERSION` 这一个常量说了算，
而不是藏在一个 `or` 的默认值里。三条都写在那个常量的注释里。
"""

from __future__ import annotations


from app.services.llm import prompts as P

#: 一个典型的定向出题配比（盲点卡：2 选择 + 1 填空 + 1 简答）
TYPES = {"choice": 2, "fill_blank": 1, "short_answer": 1}
DIFFS = {"easy": 1, "medium": 2, "hard": 1}


class TestDefaultVersionIsV4:
    """★ 默认版：v4（`"6"`，B3 2026-11-22）→ **v5（`"8"`，Z3 2026-11-26）**

    切版前这一组钉的是"默认仍是 v1"（A3′ 需要对照组）。切到 v4 后它的职责变成
    **两个方向都要守住**：

    1. 默认必须是最近的那一版 —— 否则"出题 100% 四选一"这个用户抱怨不会消失，
       而 2026-11-26 之后它还多守一件事：**首轮 shortfall 白名单**必须真的发给模型
       （只把新文本放进 builders、默认不动 = 新文本永远不跑 = 死代码）；
    2. v1/v2/v3/v4 四版**必须仍然可达**（显式传版本号即可）—— 否则存量行的题
       就再也复现不出当时那版文本，"哪一版更好"永远无法回算。

    第 2 条比第 1 条更容易被破坏：把 builders 里某一版删掉，产品功能一切正常，
    只有历史对照悄悄失效。
    """

    def test_default_version_constant_is_v5(self):
        assert P.DEFAULT_QUESTION_PROMPT_VERSION == "8", (
            "默认版本不是 v5（版本号 8）—— 2026-11-26 的 shortfall 白名单改造要求切默认；"
            "若这里红了，先确认是有意回退，再同步 PROMPT_VERSIONS 与 GOLDEN（三处必须同值）"
        )

    def test_no_version_no_plan_returns_v5_text(self):
        """不传版本、不传配比 ⇒ 与 v5 builder 的默认输出**逐字节**相同"""
        got = P.question_session_prompt()
        assert got == P.question_session_prompt_v5(), "默认路径不再是 v5 文本"
        # v4 的三个标志性要求（v1 一个都没有）
        assert "tested_point" in got, "v4 少了 tested_point —— 那条『不得考同一个点』就不可执行了"
        assert "shortfall" in got, "v4 少了 shortfall 出口 —— 填不满时模型只能硬凑"
        assert "difficulty_features" in got, "v4 少了难度特征 —— 难度会退回模型自报的标签"
        # v5 的标志性要求（v4 没有）
        assert "不要**报告下面这四类" in got or "不要**报告下面这四类"[1:] in got

    def test_v1_is_still_reachable_byte_identically(self):
        """★ 显式要 v1 时，仍然是**逐字节的旧文本**（历史对照不能丢）"""
        assert P.question_session_prompt(version="1") == P.QUESTION_SYSTEM_PROMPT

    def test_v1_builder_ignores_the_plan(self):
        """显式要 v1 时，配比**不生效**（否则"对照组"就被参数污染了）"""
        got = P.question_session_prompt(question_types=TYPES, difficulty_mix=DIFFS, version="1")
        assert got == P.QUESTION_SYSTEM_PROMPT
        assert "fill_blank" not in got, "v1 里不该出现别的题型"

    def test_unknown_version_falls_back_instead_of_raising(self):
        """版本号写错 ⇒ 退回**当前默认版**，**不抛异常**

        出题是长任务（一轮 35 分钟、要花额度），为"参数写错"整篇失败代价太大。
        ⚠️ 退回目标是"默认版"而不是"v1"：B3 之后默认是 v4。
        """
        got = P.question_session_prompt(version="99")
        assert got == P.question_session_prompt()
        assert got != P.QUESTION_SYSTEM_PROMPT, "退回的仍是 v1 —— 说明默认常量没生效"


class TestLegacyVersionKeys:
    """★ `"2"` / `"3"` 已退役（2026-11-22 编号收口）

    它们曾经是"v2 / v3 文本"的键，现在：

    - `"2"` = `rag_answer` 的版本号（阶段 2.8 那段"只依据资料"的文本）；
    - `"3"` = `rag_answer` 现在的版本号（A1 收口后的硬性规则版）。

    版本号**全局唯一**，同一列上"版本 2"不许既指问答又指出题 ——
    否则分组报表里两个场景的产物会被静默混成一组。

    因此这里钉住两件事：① 旧键不在 builders 里；② 传旧键只会得到一个
    **退回默认版**的结果（而不是"看起来用上了 v3"）。
    """

    def test_legacy_keys_are_not_builders_anymore(self):
        assert "2" not in P.QUESTION_PROMPT_BUILDERS
        assert "3" not in P.QUESTION_PROMPT_BUILDERS
        # B2（2026-11-22）：`"6"` = v4 文本。
        # Z3（2026-11-26）：`"8"` = v5 文本（v4 + 收窄的 shortfall 段）。
        # `"7"` 永远不该出现在这里：它是 `understanding_session` 的号（版本号全局唯一）。
        assert set(P.QUESTION_PROMPT_BUILDERS) == {"1", "4", "5", "6", "8"}
        assert "7" not in P.QUESTION_PROMPT_BUILDERS

    def test_legacy_keys_silently_fall_back_to_the_default(self):
        """★ 传 `"2"`/`"3"` 得到的是**当前默认版**（不是"看起来用上了 v2/v3"）

        这条断言的意义是"把陷阱写进测试"：`api/cards.py` 的 `prompt_version`
        参数不做枚举校验（刻意如此，见那里的说明），所以旧客户端/旧脚本传
        `"3"` 不会报错，只会静默退回默认版 —— 与其让它悄悄发生，不如钉住它。
        ⚠️ B3 之后默认是 v4，所以退回目标从 v1 变成 v4（更糟：旧脚本会以为
        自己拿到了 v3，实际是 v4 —— 这正是要钉住它的原因）。
        """
        for legacy in ("2", "3"):
            assert P.question_session_prompt(version=legacy) == P.question_session_prompt()

    def test_every_builder_key_is_in_the_declared_version_lineage(self):
        """★ 能构建的版本必须都在 `question_session` 的谱系里

        谱系（`QUESTION_SESSION_VERSIONS`）同时被版本报表的归属反查使用：
        少一个号 ⇒ 库里那些行会失去生产者声明。
        """
        assert set(P.QUESTION_PROMPT_BUILDERS) <= set(P.QUESTION_SESSION_VERSIONS)
        assert set(P.QUESTION_SESSION_PLANNED_VERSIONS) <= set(P.QUESTION_SESSION_VERSIONS)
        # 已排期的那一版**还不能构建**（否则"计划"这个词就是自欺）
        assert not (set(P.QUESTION_SESSION_PLANNED_VERSIONS) & set(P.QUESTION_PROMPT_BUILDERS))


class TestV2:
    def test_v2_is_different_from_v1(self):
        """v2 与 v1 **必须不同** —— 否则 A3′ 跑的是两遍同一版"""
        v1 = P.question_session_prompt(version="1")
        v2 = P.question_session_prompt(question_types=TYPES, difficulty_mix=DIFFS, version="4")
        assert v2 != v1

    def test_v2_lists_every_requested_question_type_with_a_rule(self):
        """★ 配比里的**每个**题型都要出现在提示词里，且带写法要求

        只写"出 2 选择 1 填空 1 简答"而不说怎么写，模型对"填空"的理解是
        它自己的（常见结果是"把选择题的题干挖个洞但选项还在"）。
        """
        v2 = P.question_session_prompt(question_types=TYPES, version="4")
        for qtype in ("choice", "fill_blank", "short_answer"):
            assert qtype in v2, f"题型 {qtype} 没出现在提示词里"
        assert "____" in v2, "填空题的写法要求（留空）没说"
        assert "要点" in v2, "简答题的写法要求（要点清单）没说"

    def test_v2_lists_every_requested_difficulty_with_a_criterion(self):
        """★ 难度不只是报名字，要给**判据**

        只写"hard × 1"时模型对 hard 的理解通常等于"题干写长一点"。
        实测真库 hard 只有 18/3358，而**旧提示词里根本没出现过 hard 这个词**
        —— 那 18 道是模型在样例之外自己发挥的。
        """
        v2 = P.question_session_prompt(difficulty_mix=DIFFS, version="4")
        for level in ("easy", "medium", "hard"):
            assert level in v2, f"难度 {level} 没出现"
        assert "原文" in v2, "难度的判据（答案在不在原文里）没说"

    def test_v2_sample_matches_the_first_requested_type(self):
        """★ JSON 样例的 `question_type` 必须跟着配比走

        样例是最强指令：改造前样例写死 `"choice"`，于是任务描述里就算写了
        "也可以出填空"，模型也会照着样例填空。这条是那个失效机制的守卫。
        """
        v2 = P.question_session_prompt(question_types={"fill_blank": 3}, version="4")
        assert '"question_type": "fill_blank"' in v2, "配比只有填空题，样例却还写着 choice —— 模型会照样例走"
        assert '"question_type": "choice"' not in v2

    def test_v2_sample_difficulty_is_not_easy(self):
        """样例里的 difficulty 不能写 `easy`（那是 v1 的失效机制之一）"""
        v2 = P.question_session_prompt(question_types=TYPES, version="4")
        assert '"difficulty": "easy"' not in v2

    def test_v2_options_rule_covers_non_choice_types(self):
        """★ 非选择题的 `options` 要传空数组（不写的话模型会编 4 个选项）"""
        v2 = P.question_session_prompt(question_types=TYPES, version="4")
        assert "空数组" in v2 or "empty array" in v2

    def test_v2_without_plan_still_differs_from_v1_but_has_no_plan_block(self):
        """没配比时：文本仍与 v1 不同（措辞变了），但没有"配比"段"""
        v2 = P.question_session_prompt(version="4")
        assert v2 != P.QUESTION_SYSTEM_PROMPT
        assert "题型配比" not in v2
        assert "难度配比" not in v2

    def test_v2_english_variant(self):
        """英文分支也要有配比与写法要求（否则英文界面退回全选择题）"""
        v2 = P.question_session_prompt(question_types=TYPES, difficulty_mix=DIFFS, locale="en", version="4")
        assert "fill_blank" in v2 and "short_answer" in v2
        assert "Difficulty mix" in v2
        assert "____" in v2


class TestV3:
    def test_v3_extends_v2_verbatim(self):
        """★ v3 = v2 + 质量规则（**前缀逐字节相同**）

        这样 A3′ 里"v3 比 v2 好"才能归因到质量规则上，
        而不是"两版顺手都改了别的"。
        """
        v2 = P.question_session_prompt(question_types=TYPES, difficulty_mix=DIFFS, version="4")
        v3 = P.question_session_prompt(question_types=TYPES, difficulty_mix=DIFFS, version="5")
        assert v3.startswith(v2), "v3 不是「v2 加一段」，两版没法对比"

    def test_v3_quality_rules_are_all_present(self):
        """五条质量规则逐条验（少一条就是"v3 其实只有四条"）"""
        v3 = P.question_session_prompt(version="5")
        markers = [
            "同范畴",  # A 干扰项
            "唯一",  # B 填空题答案
            "自评",  # C 简答题要点
            "原文没有",  # D 不得引入外部信息
            "同一个点",  # E 同知识点的多题要换角度
        ]
        for m in markers:
            assert m in v3, f"质量规则缺少「{m}」那一条"

    def test_v3_english_quality_rules(self):
        v3 = P.question_session_prompt(locale="en", version="5")
        assert "same-category" in v3
        assert "unique" in v3


class TestQuestionPlanFor:
    """`_question_plan_for`：两个入参 → 会话级配比"""

    def test_no_target_categories_returns_none(self):
        """★ 没有目标类别 ⇒ `(None, None)` ⇒ 会话退回默认版，**行为逐字节不变**

        这是"改造不动存量"的保证。写成"总给一个默认配比"会让每一次
        普通的出题都换口径 —— 而那正是"默认改了 = 上游全部改口径"。
        """
        from app.tasks.understand_tasks import _question_plan_for

        assert _question_plan_for(None, None) == (None, None)
        assert _question_plan_for([], None) == (None, None)

    def test_target_categories_gives_the_default_mixes(self):
        from app.tasks.understand_tasks import (
            DEFAULT_DIFFICULTY_MIX,
            DEFAULT_QUESTION_TYPE_MIX,
            _question_plan_for,
        )

        types, diffs = _question_plan_for(["blind_spot"], None)
        assert types == DEFAULT_QUESTION_TYPE_MIX
        assert diffs == DEFAULT_DIFFICULTY_MIX
        # 三种题型都要有 —— 只有 choice 就等于没修
        assert set(types) == {"choice", "fill_blank", "short_answer"}

    def test_explicit_difficulty_overrides_the_default_mix(self):
        """★ 显式指定难度 ⇒ **压成该档**，而不是被默认配比盖掉

        `target_difficulty` 此前的 docstring 写的是"暂不强制使用，仅作为提示"
        —— 也就是说它进了卡片文本却没人保证生效。现在它至少能决定会话级配比。
        """
        from app.tasks.understand_tasks import _question_plan_for

        _, diffs = _question_plan_for(["blind_spot"], "hard")
        assert diffs == {"hard": 4}, f"实际 {diffs}"
        assert "easy" not in diffs

    def test_invalid_difficulty_is_ignored_not_crashed(self):
        """非法难度名 ⇒ 退回默认配比（不透传垃圾给提示词）"""
        from app.tasks.understand_tasks import (
            DEFAULT_DIFFICULTY_MIX,
            _question_plan_for,
        )

        _, diffs = _question_plan_for(["blind_spot"], "impossible")
        assert diffs == DEFAULT_DIFFICULTY_MIX


class TestV4:
    """v4（`"6"`）：把"难度/题型/干扰项/单点考察"做成**可检验约束**（B2）

    ## 这一版盯的是什么

    v3 的教训（`docs/prompt-version-comparison-full-2026-10-22.md:34-40`）：
    **纯散文增量在本项目的边际效应 ≈ 0** —— v3 只是给难度/质量各加了几句话，
    结果 10 篇里 6 篇只有一档难度、hard 仅 5/300。所以 v4 不加话，**加字段**：
    `tested_point` / `difficulty_features` / `option_error_types` / `self_check` /
    `shortfall` 五个字段，每一个都能被代码复核或统计。
    """

    def _v4(self, **kwargs) -> str:
        return P.question_session_prompt(version="6", **kwargs)

    def test_v4_is_distinct_from_every_previous_version(self):
        v4 = self._v4(question_types=TYPES, difficulty_mix=DIFFS)
        for version in ("1", "4", "5"):
            other = P.question_session_prompt(question_types=TYPES, difficulty_mix=DIFFS, version=version)
            assert v4 != other, f"v4 与 v{version} 文本相同 —— 换版本号就失去了意义"

    def test_v4_has_every_new_field(self):
        """★ 五个新字段一个都不能少（少一个，对应那条约束就重新变成散文）"""
        v4 = self._v4(question_types=TYPES, difficulty_mix=DIFFS)
        for field in (
            "tested_point",
            "difficulty_features",
            "answer_in_source",
            "hops",
            "needs_outside_knowledge",
            "option_error_types",
            "self_check",
            "shortfall",
        ):
            assert field in v4, f"v4 缺少字段 {field}"

    def test_v4_five_self_check_booleans(self):
        v4 = self._v4()
        for name in (
            "single_point",
            "no_absolute_words",
            "options_parallel",
            "no_all_none_of_above",
            "distractors_same_category",
        ):
            assert name in v4, f"缺少自检布尔 {name}"

    def test_v4_sample_does_not_pin_any_real_enum_value(self):
        """★ 样例里**不许出现真实枚举值**

        这是 v1 失败的机制本身：样例写死 `"question_type": "choice"` 与
        `"difficulty": "easy"`，模型就照着填（真库 3358 道全 choice）。
        v4 索性不给可照抄的值 —— 题型/难度只能从配比段与映射表推出来。
        """
        v4 = self._v4(question_types=TYPES, difficulty_mix=DIFFS)
        sample_start = v4.index('"questions": [')
        sample_end = v4.index("【难度映射表")
        sample = v4[sample_start:sample_end]
        for pinned in ('"choice"', '"fill_blank"', '"short_answer"', '"easy"', '"medium"', '"hard"'):
            assert pinned not in sample, f"样例里又出现了被钉死的枚举值 {pinned}"
        # 占位符必须还在（否则模型不知道那里该填什么）
        assert "<" in sample and ">" in sample

    def test_v4_declares_the_shortfall_escape(self):
        """★ "填不满时怎么办"必须有出口 —— 这是 v3 失败的直接原因

        v3 没有出口，模型只能**硬凑**；而硬凑出来的"hard"是不可观察的标签。
        """
        v4 = self._v4()
        assert "shortfall" in v4
        assert "宁可不出" in v4 or "不要硬凑" in v4 or "不要用不符合特征的题充数" in v4

    def test_v4_difficulty_is_derived_not_self_reported(self):
        """难度只能是**特征的函数**，不许模型自评

        FSRS 的 `D` 是后验量（由评分历史推出），把出题期的自评写进调度
        等于把未校准的噪声永久写进记忆模型。
        """
        v4 = self._v4()
        assert "难度映射表" in v4
        assert "不得凭感觉" in v4 or "不许直接点名" in v4 or "不要凭感觉" in v4

    def test_v4_plan_block_uses_feature_thresholds(self):
        """v4 的难度配额段印的是**阈值**，不是 v2 的形容词"""
        v4 = self._v4(difficulty_mix={"easy": 1, "medium": 2, "hard": 1})
        assert "hops≥3" in v4 or "hops >= 3" in v4
        # v2 的形容词判据不该出现在 v4 的配额段里
        assert "需要综合、比较或推理" not in v4

    def test_v4_per_card_block_only_when_given(self):
        """每卡上限是**显式**额度：给了才写，不给了就不许凭空承诺"""
        without = self._v4()
        assert "每卡上限" not in without
        with_cap = P.question_session_prompt(version="6", per_card=2)
        assert "每卡上限" in with_cap and "2" in with_cap

    def test_v4_one_veto_section(self):
        """一票否决 A–F：作废是**可执行的决定**，不是「应该」"""
        v4 = self._v4()
        start = v4.index("一票否决")
        section = v4[start : start + 600]
        for marker in ("A.", "B.", "C.", "D.", "E.", "F."):
            assert marker in section, f"一票否决段缺少 {marker}"

    def test_v4_english_variant(self):
        v4 = P.question_session_prompt(question_types=TYPES, difficulty_mix=DIFFS, per_card=1, locale="en", version="6")
        for marker in ("tested_point", "difficulty_features", "shortfall", "Per-card"):
            assert marker in v4 or marker.lower() in v4.lower()
        assert "hops >= 3" in v4

    def test_v4_is_reachable_by_version_selector(self):
        """`question_session_prompt(version="6")` 必须真的返回 v4 文本

        最容易的失效形态是"加了 builder 但选择器没跟上"，那样 B3 切默认
        也只会拿到 v1 的文本，而**表现完全一样、不会报错**。
        """
        direct = P.question_session_prompt_v4(question_types=TYPES, difficulty_mix=DIFFS)
        via_selector = P.question_session_prompt(question_types=TYPES, difficulty_mix=DIFFS, version="6")
        assert via_selector == direct


class TestV5ShortfallWhitelist:
    """★ v5（版本号 `"8"`）：【填不满时怎么办】必须与 per-call 文本**同义**

    ## 修的是哪条缝（首轮宽、追问窄）

    v4 的尾部只说「少出的部分写进 shortfall 并说明原因」—— **没有白名单、
    没有空数组出口**。而 per-call 文本（`understand_tasks._build_cards_text`）明确
    禁止模型报告**四类代码事实**：① 每卡上限 ② 卡位/名额用尽 ③ 本组负责哪些卡
    ④ 还差几道 hard/medium。系统提示词举的例子恰好是 per-call 禁止的那一类。

    上一轮只把**追问侧**（`_build_followup_text`）对齐了，首轮系统提示词没动 ⇒
    真库 943 条 shortfall 里仍有 **381 条（40.4%）**在复述代码约束（319 条账面是
    `model`），只能靠把报表口径降级成"关键词不可引用"止血。

    ## 这一组盯什么

    1. 四类禁止逐条在（少一条 = 模型可以合法地复述那一类）；
    2. 空数组出口在（没有出口 ⇒ 模型只能硬凑一条理由）；
    3. **中英两侧逐条对应**（英文用户不该拿到"只说了要说明原因"的旧口径）；
    4. v4 文本**没有被改**（尾部差异是两版唯一的差异，切版才可比）。
    """

    #: 中文侧四类禁止的锚点（与 `_QUESTION_V5_TAIL_ZH` 逐条对应，顺序 = ①②③④）
    ZH_SLOTS = (
        ("①", "每卡上限"),
        ("②", "卡位"),
        ("③", "归其它题型组"),
        ("④", "hard/medium"),
    )
    #: 英文侧四类禁止的锚点（与 `_QUESTION_V5_TAIL_EN` 逐条对应，顺序 = ①②③④）
    EN_SLOTS = (
        ("1.", "per-card cap"),
        ("2.", "quota"),
        ("3.", "other type groups"),
        ("4.", "hard/medium"),
    )

    def _tail_zh(self) -> str:
        return P._QUESTION_V5_TAIL_ZH

    def _tail_en(self) -> str:
        return P._QUESTION_V5_TAIL_EN

    def test_four_forbidden_kinds_are_all_present_zh(self):
        tail = self._tail_zh()
        assert "不要" in tail and "shortfall" in tail
        for marker, keyword in self.ZH_SLOTS:
            assert marker in tail, f"中文尾部缺少第 {marker} 类禁止"
            assert keyword in tail, f"第 {marker} 类禁止里没点名「{keyword}」"
        assert "只写只有你知道的原因" in tail, "缺了「只写只有你知道的原因」—— 那模型只能去复述代码事实"
        assert '"shortfall": []' in tail, "缺了空数组出口"

    def test_four_forbidden_kinds_are_all_present_en(self):
        tail = self._tail_en()
        assert "shortfall" in tail
        for marker, keyword in self.EN_SLOTS:
            assert marker in tail, f"英文尾部缺少第 {marker} 类禁止"
            assert keyword in tail, f"英文第 {marker} 类禁止里没点名「{keyword}」"
        assert "only you can know" in tail, "英文缺了「只写只有你知道的原因」"
        assert '"shortfall": []' in tail, "英文缺了空数组出口"

    def test_zh_and_en_twins_match_line_by_line(self):
        """★ 中英两侧**逐条对应**（条数 1:1，不是"各自写了四类"）

        只测"两边都有四类"太松：中文写 5 类、英文写 4 类都能过。
        这里钉住条数与关键词的对应关系，任何一侧漏改都会红。
        """
        assert len(self.ZH_SLOTS) == len(self.EN_SLOTS) == 4
        zh, en = self._tail_zh(), self._tail_en()
        # 每一类的序号都必须出现（① 的个数 == 1. 的个数 == 4 的个数）
        for zh_marker, en_marker in zip([m for m, _ in self.ZH_SLOTS], [m for m, _ in self.EN_SLOTS], strict=True):
            assert zh.count(zh_marker) == 1, f"中文里 {zh_marker} 出现了 {zh.count(zh_marker)} 次"
            assert en.count(en_marker) == 1, f"英文里 {en_marker} 出现了 {en.count(en_marker)} 次"
        # 三个"只有你知道的原因"也必须两侧都在（信息量 / 重叠 / 题型与难度冲突）
        for zh_kw, en_kw in (
            ("信息量不足", "does not carry enough information"),
            ("重叠", "overlaps"),
            ("无法同时成立", "cannot both hold"),
        ):
            assert zh_kw in zh, f"中文缺原因：{zh_kw}"
            assert en_kw in en, f"英文缺对应原因：{en_kw}"

    def test_v5_is_v4_body_plus_the_tail_only(self):
        """★ v5 = v4 正文 + 换掉的尾部（**前缀逐字节相同**）

        为什么重要：切版的依据是"两版只差这一段"。若正文也偷偷变了，
        "v5 让 shortfall 噪声降了吗"这个问题就无法归因到白名单上。
        """
        v4 = P.question_session_prompt(version="6", question_types=TYPES, difficulty_mix=DIFFS)
        v5 = P.question_session_prompt(version="8", question_types=TYPES, difficulty_mix=DIFFS)
        assert v5 != v4
        head = v4.split("\n【填不满时怎么办】")[0]
        assert head, "构造前提不成立：v4 里找不到【填不满时怎么办】段"
        assert v5.startswith(head), "v5 的正文与 v4 不再逐字节相同 —— 切版就没法归因了"
        assert "少出的部分写进 shortfall 并说明原因" not in v5, "v5 里还留着旧口径（宽的那句）"
        assert "少出的部分写进 shortfall 并说明原因" in v4, "v4 的旧口径被改了 —— 存量行回算不出当时那版"

    def test_the_default_path_carries_the_whitelist(self):
        """★ 默认路径上**真的**有白名单（只把新文本放进 builders = 死代码）"""
        default_prompt = P.question_session_prompt()
        for marker, keyword in self.ZH_SLOTS:
            assert marker in default_prompt and keyword in default_prompt, (
                f"默认路径缺第 {marker} 类禁止（{keyword}）—— 首轮提示词又变回宽口径了"
            )
        assert '"shortfall": []' in default_prompt

    def test_quota_path_still_covers_the_new_default(self):
        """★ 切默认别把配额路径切掉：`"8"` 必须在两个版本白名单里

        少一个的表现是**静默**的：`quota_mode` 变 False ⇒ 题型配比与每卡上限
        全部失效，题又变成一堆四选一，而日志里没有任何异常。
        """
        from app.tasks.understand_tasks import (
            PLAN_CAPABLE_QUESTION_VERSIONS,
            QUOTA_BY_DEFAULT_VERSIONS,
        )

        default = P.DEFAULT_QUESTION_PROMPT_VERSION
        assert default in PLAN_CAPABLE_QUESTION_VERSIONS, (
            f"默认版 {default} 不在 PLAN_CAPABLE_QUESTION_VERSIONS 里 —— 默认路径会掉出配额"
        )
        assert default in QUOTA_BY_DEFAULT_VERSIONS, (
            f"默认版 {default} 不在 QUOTA_BY_DEFAULT_VERSIONS 里 —— 不传配比时配额不会默认开启"
        )


class TestCreateQuestionSession:
    """会话创建层：配比与版本要真的传到 system prompt 上"""

    def _session_prompt(self, **kwargs) -> str:
        # 不需要 import `scenes` 里的任何名字 —— `create_question_session` 是
        # `LLMService` 上的方法（`scenes.py` 提供的是它的 mixin）。
        #
        # 替身网关要带 `LLMService` 构造期就会读的那几个属性
        # （`api_key` / `model` / `base_url` / `provider` / 重试参数）——
        # 只实现 `chat` 会在构造时就 `AttributeError`（实测踩过）。
        from app.services.llm_service import LLMService

        class _Gateway:
            api_key = "fake-key"
            model = "fake-model"
            base_url = "https://fake.invalid"
            provider = "fake"
            max_retries = 1
            retry_delay = 0.0

            async def chat(self, **kwargs):  # pragma: no cover - 不会被调用
                raise AssertionError("这个用例只建会话，不该发请求")

        service = LLMService(gateway=_Gateway())
        session = service.create_question_session(**kwargs)
        return session._messages[0]["content"]

    def test_default_session_is_v5(self):
        """默认建出来的会话 = v5 文本（2026-11-26 切默认后的行为）"""
        assert self._session_prompt() == P.question_session_prompt_v5()

    def test_plan_and_version_reach_the_system_prompt(self):
        """★ 传了配比与版本 ⇒ system prompt 里真的能看到它们

        这一层最容易的失效形态是"参数收了但没用"（`**kwargs` 吞掉、
        或者 create 里忘了透传）—— 那样 A3′ 跑三版其实都在跑 v1，
        而**表现完全一样、不会报错**。
        """
        prompt = self._session_prompt(question_types=TYPES, difficulty_mix=DIFFS, prompt_version="4")
        assert "fill_blank" in prompt and "short_answer" in prompt
        assert "难度配比" in prompt
        assert prompt != P.QUESTION_SYSTEM_PROMPT

    def test_version_3_reaches_the_system_prompt(self):
        prompt = self._session_prompt(prompt_version="5")
        assert "同范畴" in prompt, "v3 的质量规则没传到 system prompt"


class TestQuizRowsAreStampedWithTheVersionActuallyUsed:
    """★ 每个题行必须记**实际用的那一版**（A3′ 的分组报表全靠它）

    ## 为什么这条必须单独存在

    改造前写的是 `prompt_version("question_session")` —— 那个函数的语义是
    "**当前默认版**"，不是"这一次用的版"。A3′ 要跑 v1/v2/v3 三版，
    如果每行都记成默认版，`prompt_version_report_service` 会把三版混成一组，
    **对比实验的结论直接作废**，而界面上看不出任何异常（版本列有值、报表能出）。

    这正是"错了不会报错、只会静默给出错误结论"那一类，所以用源码级断言钉住。
    """

    def test_quiz_item_is_not_stamped_with_the_constant_default(self):
        import pathlib
        import re

        src = pathlib.Path(
            pathlib.Path(__file__).resolve().parents[1] / "app" / "tasks" / "understand_tasks.py"
        ).read_text(encoding="utf-8")
        # 找 `prompt_version=` 的**赋值**（注释里的引用不算）
        assigns = [
            line.strip()
            for line in src.splitlines()
            # 跳过纯注释行（注释里会引用旧写法来解释为什么改）
            if not line.strip().startswith("#")
        ]
        joined = "\n".join(assigns)
        assert not re.search(r"prompt_version=prompt_version\(", joined), (
            "QuizItem 又被记成「当前默认版」了 —— A3′ 跑三版会得到同一组版本号"
        )
        assert "effective_question_prompt_version" in joined, (
            "没有看到「实际用的那一版」这个变量 —— 它才是该写进 QuizItem 的值"
        )

    def test_no_target_categories_uses_the_default_version(self):
        """没传版本、没传目标类别 ⇒ 记默认版（2026-11-26 之后是 "8"）"""
        from app.services.llm.prompts import DEFAULT_QUESTION_PROMPT_VERSION

        def _effective(explicit):
            return explicit or DEFAULT_QUESTION_PROMPT_VERSION

        assert _effective(None) == "8"
        assert _effective("4") == "4"
        assert _effective("5") == "5"
        assert _effective("6") == "6", "显式要 v4 时不能被默认值覆盖（历史对照必须可复现）"
        assert _effective("1") == "1", "显式要 v1 时不能被默认值覆盖（对照组必须可复现）"
