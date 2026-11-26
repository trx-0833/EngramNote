"""A1 / A2 / D3 的契约测试（2026-11-22，`docs/ai-audit-2026-11.md` §6.2）

## 这个文件守的是什么

改造前的病根不是"提示词写得不好"，而是**产品对模型说的话有两份、取向相反**：

| 位置 | 说了什么 | 产品里跑过吗 |
|---|---|---|
| `prompts.rag_answer` v2 | 「只依据参考资料…即使你确信那些知识是正确的」 | **没有**（`api/qa.ts:172` 全仓 0 调用点） |
| `qa_stream.py:627-636` | 「可以结合你自己的知识来回答」+「尽力提供有价值的回答」 | 是（问答页唯一入口） |

`services/llm/scenes.py:294-307` 早已把后两句判为「在明确指示模型编造」。
所以本文件的核心断言是**结构性的**，不是措辞好不好：

1. 有据分支的 system prompt **来自同一个常量**（流式 / 非流式 / 选区提问三处共享）；
2. 那两句"指示编造"的原话**不得**再出现在任何 RAG system prompt 里；
3. 拒答分因的文案与 `rag_service.answer_question`（非流式那套）**逐字一致** ——
   同一个产品的两处出口不能自相矛盾；
4. 引用判据（`answer_grounded` / 覆盖率 / 越界）只在一处定义（`citation_contract`），
   且历史 assistant 消息里的 `[n]` 在拼上下文前就被剥掉（不靠提示词）。

`rag_answer_stream` 此前**没有任何 golden 覆盖**（`gateway.py:541-543` 的流式不缓存
既是"改提示词零缓存代价"的原因，也是"改坏了没有成本信号"的原因），
所以这里补一条固定的摘要 —— 它等价于流式路径的 golden。
"""

from __future__ import annotations

import hashlib
import inspect
import json
import re
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import select, text

from app.services.citation_contract import (
    MIN_CITED_COVERAGE,
    MIN_QUOTE_CHARS,
    QUOTE_MAX_CHARS,
    RELEVANT_TEXT_LIMIT,
    audit_answer_format,
    audit_citation,
    audit_quotes,
    check_quote,
    cited_source_indexes,
    exclude_out_of_source_sections,
    extract_quotes,
    find_out_of_source_section,
    split_sentences,
    strip_citation_marks,
    strip_out_of_source_section,
)
from app.services.llm import prompts
from app.services.qa_context import assemble_messages

#: 流式有据分支交给模型的完整输出的摘要（sha256 前 32 位）
#:
#: 为什么钉死在测试里而不是 `test_prompt_golden.py`：那边的 harness 走
#: `LLMService.<method>()`，而流式 prompt 是端点自己拼的（历史要经
#: `assemble_messages`），没有对应的方法可驱动。口径与那边一致：
#: `sha256(json.dumps(messages, ensure_ascii=False, sort_keys=True))`。
#:
#: 2026-11-26 更新（旧值 `70e2427eab5dee19470193607bc14e3c`）：**推送前隐私净化** ——
#: 提示词正文里的具体项目名被换成中性占位符（等长替换，纯文本层面），
#: 因而摘要变化。**提示词的语义与判据一个字没改**，`PROMPT_VERSIONS` 也不变
#: （版本号标识的是"提示词行为"，而行为未变；这次只替换了专有名词）。
RAG_ANSWER_STREAM_GOLDEN = "7f928c678560395eea34bcf7f0967359"


def _digest(payload) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


STREAM_ARGS = {
    "question": "水导轴承有几块瓦？",
    "context": "[1] 来源：示例水电站运行技术标准（章节：第三章 > 3.2 水导轴承）\n水导轴承共 8 块瓦。",
    "degraded_notice": prompts.RETRIEVAL_DEGRADED_NOTICE["bm25_only"],
}

#: 每段提示词里必须出现的**判据关键词**（不是段标题）。
#:
#: 审计 A-04 用反改法证明过：只断言 `【A `…`【E ` 五个标题存在时，
#: **删掉 B 段正文（陈述/逐字引文/40 字）仍全绿**。所以这里钉正文里的判据。
_SECTION_CRITERIA: dict[str, tuple[str, ...]] = {
    "A": ("1..N", "元数据", "来源："),
    "B": ("逐字引文", "40"),
    "C": ("结论：无法回答", "缺少：", "资料实际包含："),
    "D": ("矛盾：", "前提不成立："),
    "E": ("（推断）", prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING, "整段剥离"),
}

#: 13 条判据里**不由 `citation_contract` 承担**的两条（附原因）。
#: `test_every_declared_criterion_has_an_implementation` 用它做双向覆盖检查：
#: 少一条实现会红，多一条也会红。
KNOWN_UNCHECKED: dict[str, str] = {
    "A③": "数据形状层面成立（`rag_service.build_context_and_sources` 不把「来源：」行写进 "
    "`relevant_text`），它不是校验器、没有可判的输入",
    "C②": "由 `prompts.RETRIEVAL_DEGRADED_NOTICE` + `qa_stream` 注入，"
    "由 `TestDegradedNoticeConsistency` 钉住（走提示词/端点，不走本模块）",
}


# ---------------------------------------------------------------------------
# 1. 共享常量：三处 RAG 提示词必须是同一段硬性规则
# ---------------------------------------------------------------------------


class TestSharedHardRules:
    def test_stream_prompt_is_built_from_the_constant(self):
        """★ 流式有据分支的正文 == `RAG_ANSWER_HARD_RULES` + 流式格式段"""
        assert prompts.RAG_ANSWER_STREAM_SYSTEM_PROMPT == (
            prompts.RAG_ANSWER_HARD_RULES + prompts.RAG_ANSWER_STREAM_FORMAT
        )

    def test_sync_prompt_is_built_from_the_constant(self):
        """★ 非流式同样拼接同一常量（它是 `test_prompt_golden` 里 `rag_answer` 的正文）"""
        assert prompts.RAG_ANSWER_SYNC_SYSTEM_PROMPT == (prompts.RAG_ANSWER_HARD_RULES + prompts.RAG_ANSWER_SYNC_FORMAT)

    def test_note_ask_prompt_is_built_from_the_constant(self):
        """★ 选区提问**共用**同一段硬性规则（改造前它也写着"可结合你自己的知识补充"）"""
        assert prompts.NOTE_ASK_STREAM_SYSTEM_PROMPT.startswith(prompts.RAG_ANSWER_HARD_RULES)

    def test_two_endpoints_differ_only_in_output_format(self):
        """两个端点的差异**只有**格式段 —— 删掉格式段后必须逐字相同

        这条是"只改一处、另一处忘了"的机械防线：任何一天有人只给流式加了规则，
        这里立刻红。
        """
        stream = prompts.RAG_ANSWER_STREAM_SYSTEM_PROMPT.replace(prompts.RAG_ANSWER_STREAM_FORMAT, "")
        sync = prompts.RAG_ANSWER_SYNC_SYSTEM_PROMPT.replace(prompts.RAG_ANSWER_SYNC_FORMAT, "")
        assert stream == sync == prompts.RAG_ANSWER_HARD_RULES

    @pytest.mark.parametrize("section", ["A", "B", "C", "D", "E"])
    def test_hard_rules_has_all_five_sections(self, section):
        """A–E 五段必须都在，**且每段的判据关键词都在**

        ## 为什么不能只查标题（审计 A-04 的空转证明）

        本用例原来只断言 `【A `…`【E ` 五个标题字符串存在。反改法：
        **把 B 段正文（陈述 + 逐字引文 + 40 字）整段删掉、只留标题** ⇒ 仍然全绿，
        而 B 段的两条判据就此消失。所以这里钉的是每段的**判据关键词**：
        删掉判据正文，这条立刻红。
        """
        rules = prompts.RAG_ANSWER_HARD_RULES
        assert f"【{section} " in rules
        for keyword in _SECTION_CRITERIA[section]:
            assert keyword in rules, f"【{section}】段缺少判据关键词 {keyword!r} —— 判据正文被删了？"

    def test_e3_basis_line_instruction_is_in_both_formats(self):
        """E③ 的输入是末行「依据编号：…」—— 两个端点的**格式段**都必须要求它

        判据在代码里（`audit_answer_format` 的 `e3_basis_line_matches_body`），
        但"模型得先被要求写这一行"才是可判的前提；这条就是那个前提的哨兵。
        """
        for segment in (prompts.RAG_ANSWER_STREAM_FORMAT, prompts.RAG_ANSWER_SYNC_FORMAT):
            assert "依据编号：" in segment

    def test_every_declared_criterion_has_an_implementation(self):
        """13 条判据里**每一条**都要么有实现、要么显式登记"为什么没有实现"

        这条是防"再许愿一次"的闸门：将来有人往 A–E 里加一条判据却忘了写代码，
        这里会红 —— 而不是又留一条"注释里的判据"。
        """
        implemented = {
            "A①": audit_citation,
            "A②": strip_citation_marks,
            "B①": audit_answer_format,
            "B②": check_quote,
            "B③": audit_citation,
            "C①": audit_answer_format,
            "D①": audit_answer_format,
            "D②": audit_answer_format,
            "E①": audit_answer_format,
            "E②": find_out_of_source_section,
            "E③": audit_answer_format,
        }
        all_criteria = {
            "A①",
            "A②",
            "A③",
            "B①",
            "B②",
            "B③",
            "C①",
            "C②",
            "D①",
            "D②",
            "E①",
            "E②",
            "E③",
        }
        assert set(implemented) | set(KNOWN_UNCHECKED) == all_criteria, "有判据既没实现、也没登记原因"
        assert not set(implemented) & set(KNOWN_UNCHECKED), "同一判据不能既算实现又算未实现"
        for name, fn in implemented.items():
            assert callable(fn), name

    def test_exclusive_wording_replaces_priority_wording(self):
        """★ 排他表述必须在，且**不得**出现"可以用自己的知识"的授权表述"""
        rules = prompts.RAG_ANSWER_HARD_RULES
        assert "资料之外的任何知识一律不得出现" in rules
        for forbidden in (
            "可以结合你自己的知识",
            "可结合你自己的知识",
            "尽力提供有价值的回答",
            "回答应详细有用",
            "优先使用参考资料",
        ):
            assert forbidden not in rules, f"排他版里出现了授权编造的表述：{forbidden}"

    def test_quarantine_section_heading_is_single_sourced(self):
        """E 段的违约收纳段标题必须来自常量（代码要能整段识别它）"""
        assert prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING in prompts.RAG_ANSWER_HARD_RULES

    def test_quote_limit_matches_contract(self):
        """提示词里的「40 字」**必须真的被校验函数用上**（不是两个常量互相背书）

        ## 反改法（证明这条不再空转）

        1. 把 `check_quote` 里的 `len(text) > max_chars` 删掉 ⇒ 41 字引文不再被抓 ⇒ 红；
        2. 把 `max_chars` 的默认值改成 50（不改提示词）⇒ 这里从常量反推提示词文本的
           那条断言 + 默认值断言同时红；
        3. 把降级分支的 `RELEVANT_TEXT_LIMIT` 换成写死的 300 ⇒ 下面两条
           （恰好 200 字 vs 199 字）状态会一起变成 `degraded_miss` ⇒ 红。

        原来这条只断言"提示词里有『不超过 40 字』"+"常量 == 40"+"40×5 ≤ 200"，
        **改坏什么都不用动**：当时根本没有任何代码校验引文（审计 A-04）。
        """
        rules = prompts.RAG_ANSWER_HARD_RULES
        # 提示词里的数字从常量反推 —— 常量一改，提示词没跟上就红
        assert f"不超过 {QUOTE_MAX_CHARS} 字" in rules, "提示词与 QUOTE_MAX_CHARS 漂移了"
        # 常量是 `check_quote` 的**默认参数**（不是文档里的一个数字）
        assert inspect.signature(check_quote).parameters["max_chars"].default == QUOTE_MAX_CHARS

        chunk = "甲" * QUOTE_MAX_CHARS + "乙"
        source = {"char_start": 0, "char_end": len(chunk), "relevant_text": chunk}
        assert check_quote(chunk[:QUOTE_MAX_CHARS], source, chunk).ok is True, "40 字必须通过"
        too_long = check_quote(chunk, source, chunk)
        assert too_long.ok is False and too_long.status == "too_long", "41 字必须被抓到"

        # `RELEVANT_TEXT_LIMIT` 只被降级分支消费：摘要顶到截断长度 ⇒ 只报"可能被截掉"
        missing_quote = "丙" * 10
        at_limit = check_quote(missing_quote, {"relevant_text": "丁" * RELEVANT_TEXT_LIMIT})
        below_limit = check_quote(missing_quote, {"relevant_text": "丁" * (RELEVANT_TEXT_LIMIT - 1)})
        assert at_limit.status == "degraded_truncated"
        assert below_limit.status == "degraded_miss"
        assert at_limit.degraded is True and below_limit.degraded is True


# ---------------------------------------------------------------------------
# 2. 流式提示词的 golden（此前零覆盖）
# ---------------------------------------------------------------------------


class TestStreamPromptGolden:
    def test_stream_messages_digest_is_pinned(self):
        messages = prompts.rag_answer_stream_messages(
            STREAM_ARGS["question"],
            STREAM_ARGS["context"],
            degraded_notice=STREAM_ARGS["degraded_notice"],
        )
        actual = _digest(messages)
        assert actual == RAG_ANSWER_STREAM_GOLDEN, (
            "流式 RAG 提示词变了 —— 这属于**换了一版提示词**（当前 "
            f"PROMPT_VERSIONS['rag_answer_stream']={prompts.PROMPT_VERSIONS['rag_answer_stream']}）。"
            f"\n  期望 {RAG_ANSWER_STREAM_GOLDEN}\n  实际 {actual}"
            "\n  有意改动请同时：更新本常量 + 升 prompts.PROMPT_VERSIONS['rag_answer_stream']"
        )

    def test_stream_prompt_mentions_n_and_metadata_line(self):
        """A 段必须点明两件事：编号范围 1..N、以及「来源：…」那行是元数据

        第二句是 A3 落地后新增的（`w1-retrieval` 的上下文段格式：编号与「来源：…」
        同一行）。它不在 `relevant_text` 里 ⇒ 引它必然过不了 `quote ⊆ relevant_text`。
        """
        rules = prompts.RAG_ANSWER_HARD_RULES
        assert "1..N" in rules
        assert "元数据" in rules and "来源：" in rules


# ---------------------------------------------------------------------------
# 3. 拒答分因：与 `rag_service.answer_question` 逐字一致
# ---------------------------------------------------------------------------

#: 每个成因子句都必须**同时**出现在
#: `prompts.RETRIEVAL_DEGRADED_NOTICE` 与 `rag_service.answer_question` 的**渲染结果**里。
#:
#: 只比对"成因子句"而不比对整段：非流式那段还带"所以没找到相关内容"，
#: 而流式会在"检索到了一点但降级"时也注入说明 —— 那时说"没找到"是假话。
_DEGRADED_CAUSE_FRAGMENTS = {
    "vector_dim_mismatch": [
        "向量检索当前不可用（索引与当前模型不一致）",
        "本次仅用关键词检索",
        "这不是「资料里没有」—— 索引需要重建后才能语义检索。",
    ],
    "bm25_only": [
        "向量检索当前不可用（问题编码失败）",
        "本次仅用关键词检索",
        "这与「资料里没有」不是一回事 —— 语义检索恢复后可能就找到了。",
    ],
}


async def _non_streaming_answer(monkeypatch, status: str) -> str:
    """跑一遍**真实**的 `RAGService.answer_question`，返回它渲染出的文案

    只桩掉 `retrieve_context`（不碰 LLM、不碰 DB）：`context` 为空时该函数在调用
    LLM **之前**就返回拒答文案，所以这里拿到的是非流式出口的**最终文本**。
    """
    from app.services.rag_service import RAGService

    svc = RAGService()

    async def _retrieve(_question, _user_id, **_kwargs):
        return {
            "context": "",
            "sources": [],
            "provider": "stub",
            "retrieval_status": status,
            "corpus_empty": False,
        }

    monkeypatch.setattr(svc, "retrieve_context", _retrieve)
    result = await svc.answer_question("随便问问", "u1")
    return result["answer"]


class TestDegradedNoticeConsistency:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", sorted(_DEGRADED_CAUSE_FRAGMENTS))
    async def test_cause_fragments_match_non_streaming_path(self, monkeypatch, status):
        """★ 两处出口的**最终文案**必须一致（同一个产品不能对同一次失败给两种解释）

        ## 为什么不再读 `inspect.getsource(...)`

        原用例断言"成因子句出现在 `RAGService.answer_question` 的**源码文本**里"。
        反改法：把那三句话搬进同函数**注释**、或塞进 `if False:` 分支 ⇒ 仍然全绿，
        而非流式实际已不再输出该文案（审计 A-04 列了这条空转）。

        现在断言的是**渲染结果**：
        1. `RETRIEVAL_DEGRADED_NOTICE[status]` 的内部结构 = 三个子句按 `，`/`。` 拼起来；
        2. 非流式出口的第一段以子句 1 + `，` 开头、含子句 2；
        3. 非流式出口的第二段**逐字等于**子句 3。
        ⇒ 改任一处措辞（提示词或 `rag_service`）都会红。
        """
        fragments = _DEGRADED_CAUSE_FRAGMENTS[status]
        notice = prompts.RETRIEVAL_DEGRADED_NOTICE[status]

        # ① 常量内部结构：三句拼接关系（不是"三句都出现过"这种松判据）
        assert notice == f"{fragments[0]}，{fragments[1]}。{fragments[2]}"

        # ②③ 非流式出口的渲染文本
        answer = await _non_streaming_answer(monkeypatch, status)
        paragraphs = [p for p in answer.split("\n\n") if p.strip()]
        assert paragraphs[0].startswith(f"{fragments[0]}，"), answer
        assert fragments[1] in paragraphs[0], answer
        assert fragments[2] in paragraphs, f"非流式出口第二段与常量漂移：{paragraphs!r}"
        # 系统侧故障不许说成"资料里没有"
        assert "在你的资料中没有找到" not in paragraphs[0]

    def test_only_system_side_failures_are_announced(self):
        """`hybrid` / `full_vector` / 空值不注入原因

        `hybrid` 的成因**不止一个**（语料没向量 / 有向量但都没过阈值），
        代码断言不了是哪一个 —— 界面上那句不断言因果的降级提示已经够了。
        """
        assert prompts.retrieval_degraded_notice("hybrid") is None
        assert prompts.retrieval_degraded_notice("full_vector") is None
        assert prompts.retrieval_degraded_notice("") is None
        assert prompts.retrieval_degraded_notice(None) is None

    def test_notice_is_injected_into_user_message_with_header(self):
        """成因说明进的是 **user 消息**，且带"系统注入、不是资料"的自我说明"""
        content = prompts.rag_answer_stream_user_content(
            "问题", "参考资料正文", degraded_notice=prompts.RETRIEVAL_DEGRADED_NOTICE["bm25_only"]
        )
        assert prompts.RETRIEVAL_DEGRADED_BLOCK_HEADER in content
        # 必须在问题**之前**：模型写答案前就得看到，否则它会先编一个原因
        assert content.index(prompts.RETRIEVAL_DEGRADED_BLOCK_HEADER) < content.index("问题：")


# ---------------------------------------------------------------------------
# 4. 引用契约（D3 的前端镜像见 `frontend/src/utils/citationContract.ts`）
# ---------------------------------------------------------------------------


class TestCitationContract:
    def test_sentence_split_is_the_documented_one(self):
        assert split_sentences("甲[1]。乙说[2]！丙？\n丁") == ["甲[1]", "乙说[2]", "丙", "丁"]
        assert split_sentences("") == []

    def test_invalid_numbers_are_counted_not_swallowed(self):
        audit = audit_citation("甲[1]，乙[9]，丙[0]。", 3)
        assert audit.invalid_refs == [9, 0]
        assert audit.cited_count == 1
        assert audit.answer_grounded is False, "有越界编号 ⇒ 不算有依据"

    def test_answer_grounded_needs_at_least_one_mark(self):
        """★ A2 的核心判据：0 条 `[n]` ⇒ 未标注（真库 4/10 轮就是这一格）"""
        assert audit_citation("没有标注来源的一段话。", 5).answer_grounded is False
        assert audit_citation("有标注[3]。", 5).answer_grounded is True

    def test_coverage_keeps_its_denominator(self):
        """ "比例必须带分母"（§1.3 第 10 条）：句子数一并返回"""
        assert audit_citation("甲[1]。乙。", 2).sentence_count == 2
        assert audit_citation("", 2).sentence_count == 0
        assert audit_citation("", 2).coverage == 0.0

    def test_no_sources_means_any_mark_is_out_of_range(self):
        audit = audit_citation("甲[1]。", 0)
        assert audit.invalid_refs == [1]
        assert audit.answer_grounded is False

    def test_as_dict_has_the_persisted_shape(self):
        """落库形状（`qa_turns.citation_audit`）必须含这四个审计字段"""
        payload = audit_citation("甲[1]，乙[9]。", 3).as_dict()
        assert set(payload) >= {"coverage", "invalid_refs", "cited_count", "source_count"}
        assert json.loads(json.dumps(payload)) == payload, "必须可 JSON 序列化（列是 TEXT）"

    def test_cited_indexes_are_one_based(self):
        assert cited_source_indexes("甲[1]乙[3]丙[9]", 3) == {1, 3}

    def test_strip_marks_keeps_the_sentences(self):
        assert strip_citation_marks("甲说[1]，乙说[12]。") == "甲说，乙说。"
        assert strip_citation_marks("没有编号") == "没有编号"


# ---------------------------------------------------------------------------
# 4a-2. 覆盖率门槛（2026-11-23 批准）：`answer_grounded` 的**第三半**
# ---------------------------------------------------------------------------


class TestCoverageGate:
    """一句 `[1]` 不许买通整段答案（`_agenttmp/ai-audit/review/C-repair-logic.md` C-07）

    改造前的判据是「正文至少一条 `[n]`」∧「整段没有越界编号」⇒ **一句 `[1]` + 19 句
    模型自己的话**也判 true。现在多第三半：**有引文的断言句 / 总断言句 ≥ 0.5**
    （`MIN_CITED_COVERAGE`）。分母仍是 `split_sentences` 的非空句数 —— 复用 `coverage`，
    不另算一套。
    """

    def test_one_mark_does_not_buy_twenty_sentences(self):
        """★ 加门槛要挡的那一格：1 句带标记 + 19 句自家话 ⇒ false"""
        audit = audit_citation("甲[1]。" + "乙。" * 19, 3)
        assert audit.sentence_count == 20
        assert audit.coverage == pytest.approx(0.05)
        assert audit.coverage_applicable is True
        assert audit.low_coverage is True
        assert audit.answer_grounded is False

    def test_threshold_is_inclusive(self):
        """边界是 `≥`：覆盖率恰好 0.5 **通过**（合规三段式正压在这个均衡点上）"""
        at_threshold = audit_citation("陈述：浮充是恒压。\n依据：「浮充是恒压」[1]", 2)
        assert at_threshold.coverage == pytest.approx(MIN_CITED_COVERAGE)
        assert at_threshold.low_coverage is False
        assert at_threshold.answer_grounded is True
        # 多一行不带标记的正文就把余量吃光（0.5 → 0.333）
        below = audit_citation("陈述：浮充是恒压。\n依据：「浮充是恒压」[1]\n浮充也用于均充。", 2)
        assert below.coverage == pytest.approx(1 / 3)
        assert below.low_coverage is True
        assert below.answer_grounded is False

    def test_zero_denominator_is_not_a_coverage_failure(self):
        """★ 分母为 0（答案里没有断言句）⇒ 门槛**不适用**

        - 不能因为 0/0 判 true：`answer_grounded` 仍是 False；
        - 也不能把 0/0 记成"覆盖率 0 < 0.5"这笔账：`coverage_applicable=False`、
          `low_coverage=False`（`coverage` 报的 `0.0` 是"没有分母"，不是"覆盖率为零"）；
        - 归因落在第 ① 半（被测文本里连一条 `[n]` 都没有），从 `cited_count == 0` 可读出。
        """
        for answer in ("", "。。！？", "\n\n"):
            audit = audit_citation(answer, 3)
            assert audit.sentence_count == 0
            assert audit.coverage == 0.0
            assert audit.coverage_applicable is False, "0 句不是 0% 覆盖"
            assert audit.low_coverage is False, "0/0 不许记成'覆盖率不足'"
            assert audit.answer_grounded is False, "没有断言句也不可能'有依据'"
            assert audit.cited_count == 0, "归因是'一条标记都没有'，不是覆盖率"

    def test_low_coverage_is_readable_outside_answer_grounded(self):
        """外部要能看出「+ 因为覆盖率不足而 false」，不能只体现在布尔翻转上"""
        payload = audit_citation("甲[1]。乙。丙。丁。", 3).as_dict()
        assert payload["answer_grounded"] is False
        assert payload["low_coverage"] is True
        assert payload["coverage_applicable"] is True
        assert payload["coverage"] == pytest.approx(0.25)
        assert payload["sentence_count"] == 4, "分母必须和比例在同一份审计里"
        assert json.loads(json.dumps(payload)) == payload, "必须可 JSON 序列化（列是 TEXT）"

    def test_high_coverage_with_invalid_ref_is_still_false(self):
        """★ 反向护栏：新门槛不许把旧判据挤掉 —— 覆盖率 100% + 一个越界编号 ⇒ 仍 false"""
        audit = audit_citation("甲[1]。乙[2][9]。", 3)
        assert audit.coverage == pytest.approx(1.0)
        assert audit.low_coverage is False, "这一轮的 false **不能**归因于覆盖率"
        assert audit.invalid_refs == [9]
        assert audit.answer_grounded is False, "★ 越界编号仍是硬信号"

    def test_unmarked_section_is_excluded_from_the_denominator(self):
        """★ 2026-11-23 批准项 ①：合规的收纳段**不进分母**（原来这里断言的是"被稀释"）

        改造前 E② 只在"段内出现 `[n]`"时剥离，于是**合规**的收纳段（段内没有 `[n]`）
        留在被测文本里：它那几句进分母却不带标记 ⇒ 合规三段式（2 句 / 1 句带标记
        = 恰好 `0.5`）加一个 2 句的合规收纳段就成了 `1/4 = 0.25 < 0.5`
        ⇒ **合规答案被判"没有依据"**。

        这条用例原来叫 `test_unmarked_section_dilutes_coverage`，断言的正是那个 bug；
        主人 2026-11-23 批准"分母排除该节全部句子（无条件）"后翻转成现在这个期望。
        """
        body = "陈述：浮充是恒压。\n依据：「浮充是恒压」[1]"
        with_section = f"{body}\n\n{prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING}\n这一段是模型自己的补充。"
        alone = audit_citation(body, 2)
        fixed = audit_citation(with_section, 2)
        assert alone.answer_grounded is True and alone.coverage == pytest.approx(0.5)
        assert fixed.out_of_source_present is True
        assert fixed.out_of_source_stripped is False, "段内没有 [n] ⇒ 不剥离（E② 判据不变）"
        assert fixed.stripped_chars == 0
        assert fixed.sentence_count == 2, "★ 收纳段的两句**不在**分母里（原来会是 4）"
        assert fixed.coverage == pytest.approx(0.5), "★ 合规答案不再被稀释"
        assert fixed.low_coverage is False
        assert fixed.answer_grounded is True, "★ 合规三段式 + 合规收纳段 = 有依据"


# ---------------------------------------------------------------------------
# 4a-3. 分母**排除**「资料外补充」整节（2026-11-23 批准项 ①）
# ---------------------------------------------------------------------------


class TestCoverageDenominator:
    """这一节的句子**既不在分母、也不在分子**（无条件）

    `docs/ai-audit-2026-11.md` §14 之后的批准项：合规的收纳段（段内没有 `[n]`）不该
    参与"引用密度"的计算。这里的用例把四个边界钉死：只有该节 / 该节在开头 /
    有两个该节 / 标题级别是 `###`（不认），外加"排除 ≠ 剥离"这条区别。
    """

    H = prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING
    BODY = "陈述：浮充是恒压。\n依据：「浮充是恒压」[1]"

    def test_headline_regression_compliant_answer_is_grounded_again(self):
        """★ 就是批准项 ① 要修的那一格：合规三段式 + 两句收纳段

        改造前：`1/4 = 0.25 < 0.5` ⇒ `answer_grounded=False`（合规答案被判未标注）。
        现在：分母只数正文两句 ⇒ `0.5` ⇒ `answer_grounded=True`。
        """
        answer = f"{self.BODY}\n\n{self.H}\n这一段是模型自己的补充。还有第二句。"
        audit = audit_citation(answer, 2)
        assert audit.sentence_count == 2
        assert audit.cited_sentence_count == 1
        assert audit.uncited_sentence_count == 1
        assert audit.coverage == pytest.approx(0.5)
        assert audit.coverage_applicable is True
        assert audit.low_coverage is False
        assert audit.answer_grounded is True

    def test_denominator_numerator_and_totals_are_consistent(self):
        """★ 三者口径自洽：`sentence_count == cited + uncited`，且分母只含正文

        同时钉住"该节句子既不在分母也不在分子"：把该节写成**两句**、正文写成
        **三句**（其中 1 句带标记）⇒ 分母必须是 3、分子必须是 1。
        """
        answer = f"甲[1]。乙。丙。\n\n{self.H}\n模型的话一。模型的话二。"
        audit = audit_citation(answer, 3)
        assert audit.sentence_count == 3, "分母 = 正文三句（收纳节的两句不算）"
        assert audit.cited_sentence_count == 1
        assert audit.uncited_sentence_count == 2
        assert audit.cited_sentence_count + audit.uncited_sentence_count == audit.sentence_count
        assert audit.coverage == pytest.approx(1 / 3)
        # 分母文本本身也不含该节：这是"不在分子/不在分母"的可判入口
        counted = split_sentences(exclude_out_of_source_sections(answer))
        assert counted == ["甲[1]", "乙", "丙"]
        assert not any("模型的话" in s for s in counted)

    def test_only_section_means_no_denominator(self):
        """边界①：答案里**只有**该节 ⇒ 分母为 0（0/0 不是"覆盖率 0"，门槛不适用）"""
        answer = f"{self.H}\n只有模型自己的话。"
        audit = audit_citation(answer, 2)
        assert audit.out_of_source_present is True
        assert audit.sentence_count == 0
        assert audit.cited_sentence_count == 0 and audit.uncited_sentence_count == 0
        assert audit.coverage == 0.0
        assert audit.coverage_applicable is False, "没有正文 ⇒ 不适用门槛"
        assert audit.low_coverage is False
        assert audit.answer_grounded is False, "正文里连一条 [n] 都没有"

    def test_section_at_the_beginning(self):
        """边界②：该节在**开头** ⇒ 同样排除，正文照常算"""
        answer = f"{self.H}\n模型自己的话。\n\n{self.BODY}"
        audit = audit_citation(answer, 2)
        assert audit.sentence_count == 2
        assert audit.coverage == pytest.approx(0.5)
        assert audit.answer_grounded is True

    def test_two_sections_are_both_excluded(self):
        """边界③：**两个**该节 ⇒ 两节都排除（改造前只认第一节）"""
        answer = f"{self.BODY}\n\n{self.H}\n补充一。\n\n{self.H}\n补充二。"
        audit = audit_citation(answer, 2)
        assert audit.out_of_source_present is True
        assert audit.out_of_source_stripped is False, "两节内都没有 [n] ⇒ 都不剥离"
        assert audit.sentence_count == 2, "两节共 4 句都不能进分母"
        assert audit.coverage == pytest.approx(0.5)
        assert audit.answer_grounded is True

    def test_two_sections_with_marks_are_both_stripped(self):
        """两个**都违约**（段内各有 `[n]`）⇒ 两节都剥，越界编号逐条记账"""
        answer = f"{self.BODY}\n\n{self.H}\n外部一[9]。\n\n{self.H}\n外部二[8]。"
        audit = audit_citation(answer, 2)
        assert audit.out_of_source_stripped is True
        assert audit.stripped_chars == len(answer) - len(strip_out_of_source_section(answer))
        assert audit.out_of_source_invalid_refs == [9, 8], "两节的越界编号都要按出现顺序留下"
        assert audit.invalid_refs == [9, 8], "剥离前口径（C-03）"
        assert audit.cited_count == 1
        assert audit.answer_grounded is False

    def test_level3_heading_is_not_recognized(self):
        """边界④：`### 资料外补充（不来自笔记）` ⇒ **不认**（如实报 present=False）

        提示词逐字要求 `## 资料外补充（不来自笔记）`（`prompts.RAG_ANSWER_HARD_RULES`
        第 9 条），所以三级标题是**模型的格式违约**，不是我们要猜的形态：
        模糊匹配会让"正文里正常提到这四个字"的段落被整段删掉（假阳性比漏判更贵）。
        代价钉在这里：`###` 写的收纳段**照旧进分母**（今天的暴露面 = 0，真库 12 轮里
        这一节出现 0 次）。
        """
        answer = f"### 资料外补充（不来自笔记）\n模型自己的话。\n\n{self.BODY}"
        audit = audit_citation(answer, 2)
        assert audit.out_of_source_present is False, "只认逐字 `## 资料外补充（不来自笔记）`"
        assert audit.sentence_count == 4, "不认 ⇒ 它照旧进分母（这条边界是**已知代价**）"
        assert audit.coverage == pytest.approx(0.25)
        assert audit.low_coverage is True

    def test_exclusion_is_not_stripping(self):
        """★ 两件事别混：**排除**无条件、**剥离**只在段内有 `[n]` 时发生

        | 输入 | 排除（分母） | 剥离（判据） |
        |---|---|---|
        | 合规收纳段（段内无 `[n]`） | **排除** | **不剥离**（`out_of_source_stripped=False`） |
        | 违约收纳段（段内有 `[n]`） | 排除 | 剥离 |

        并且提示词要求把这一节写在**末尾**（现实形态都是这样）⇒ 两者对 `[n]` 的处理
        一致，`cited_count` / `invalid_refs` 不受本次改动影响。
        """
        compliant = f"{self.BODY}\n\n{self.H}\n这一段是模型自己的补充。"
        violating = f"{self.BODY}\n\n{self.H}\n外部内容[2]。"

        # 合规：分母排除，但**不**剥离、`stripped_chars` 为 0
        assert exclude_out_of_source_sections(compliant) != compliant
        assert strip_out_of_source_section(compliant) == compliant
        assert find_out_of_source_section(compliant).stripped is False

        # 违约：两边都摘
        assert exclude_out_of_source_sections(violating) != violating
        assert strip_out_of_source_section(violating) != violating
        assert find_out_of_source_section(violating).stripped is True

        # 末尾形态下两边对 `[n]` 恒等 ⇒ 引用集合/越界不变
        from app.services.citation_contract import citation_marks

        for answer in (compliant, violating, self.BODY):
            assert citation_marks(strip_out_of_source_section(answer)) == citation_marks(
                exclude_out_of_source_sections(answer)
            )
        assert audit_citation(violating, 2).cited_count == 1
        assert audit_citation(compliant, 2).cited_count == 1

    def test_mid_answer_violation_keeps_the_body(self):
        """违约段在中间 + 正文在它后面：哨兵截住，段后正文照常进分母与引用集合

        （这条正是 C-06 报的那一格：改造前段尾 = 文末 ⇒ 段后正文整段消失。）
        """
        answer = f"{self.BODY}\n\n{self.H}\n外部内容[9]。\n陈述：均充是短时升压。\n依据：「均充是短时升压」[1]"
        stripped = strip_out_of_source_section(answer)
        assert "外部内容[9]" not in stripped
        assert "陈述：均充是短时升压。" in stripped and "依据：「均充是短时升压」[1]" in stripped
        audit = audit_citation(answer, 3)
        assert audit.sentence_count == 4, "正文四句（段前 2 + 段后 2）都在分母里"
        assert audit.coverage == pytest.approx(0.5)
        assert audit.invalid_refs == [9], "越界编号仍是硬信号（C-03 不受影响）"
        assert audit.answer_grounded is False

    def test_audit_fields_stay_in_json_shape(self):
        payload = audit_citation(f"{self.BODY}\n\n{self.H}\n补充。", 2).as_dict()
        assert payload["cited_sentence_count"] == 1
        assert payload["uncited_sentence_count"] == 1
        assert payload["sentence_count"] == 2
        assert json.loads(json.dumps(payload)) == payload


# ---------------------------------------------------------------------------
# 4a-4. 缝隙一（2026-11-26）：换行只有一套口径（`\n` / `\r\n` / 裸 `\r` 等价）
# ---------------------------------------------------------------------------


class TestLineEndingEquivalence:
    """★ 裸 `\\r` 曾经是**洗白通道**（P1，安全相关）

    2026-11-23 为了对齐前端把分行改成"只认 `\\n`"，代价是**裸 `\\r` 的答案里那一节
    根本不存在**：既不剥离（E② 不触发），也不进「排除」（分母不摘）。于是
    "正文一句都不标 + 把**合法**编号写进收纳段"可以同时骗过 `answer_grounded` 的三半：

    | 换行 | grounded | stripped | cited_count | sentence | coverage |
    |---|---|---|---|---|---|
    | `\\n` | False | True | 0 | 1 | 0.00 |
    | `\\r\\n` | False | True | 0 | 1 | 0.00 |
    | **裸 `\\r`** | **True** | False | **1** | 2 | **0.50** |

    修法：判据入口 `normalize_line_endings`（两端同改），三种写法走同一条路径。
    """

    H = prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING

    def test_bare_cr_cannot_launder_an_unmarked_body(self):
        """★ 要修的那一格：段内写**合法** `[1]` + 裸 `\\r` ⇒ 仍然是 False

        旧 fixture `bare_cr_is_not_a_line_break` 用**越界** `[9]` 钉的这件事 ⇒
        "越界那一半"替它挡住了洗白，换成合法编号就漏（两端一致地漏）。
        """
        answer = f"甲。\r{self.H}\r外部内容[1]。"
        audit = audit_citation(answer, 3)
        assert audit.out_of_source_present is True, "★ 归一后这一节必须存在（原来根本认不到）"
        assert audit.out_of_source_stripped is True, "★ 段内有 [n] ⇒ 整段剥离"
        assert audit.cited_count == 0, "★ 收纳段里的 [1] 不许冒充正文引用"
        assert audit.sentence_count == 1
        assert audit.coverage == pytest.approx(0.0)
        assert audit.low_coverage is True
        assert audit.answer_grounded is False, "★ 正文一句都没标 ⇒ 不可能有依据"
        # 反证：同一条答案换成 LF，结论必须一模一样（否则修的只是 `\r` 这一格）
        assert audit.as_dict() == audit_citation(answer.replace("\r", "\n"), 3).as_dict()

    def test_lf_crlf_and_bare_cr_are_equivalent(self):
        """★ 三半 + coverage + sentenceCount 逐字段相等（不是"看起来差不多"）"""
        base = f"陈述：浮充是恒压。\n依据：「浮充是恒压」[1]\n\n{self.H}\n补充一句[9]"
        lf = audit_citation(base, 3).as_dict()
        for sep in ("\r\n", "\r"):
            other = audit_citation(base.replace("\n", sep), 3).as_dict()
            assert other == lf, f"换行 {sep!r} 与 \\n 的判定不同：{other} != {lf}"
        # 钉住具体读数，避免"两边一起错"也算等价
        assert lf["answer_grounded"] is False
        assert lf["out_of_source_stripped"] is True
        assert lf["out_of_source_invalid_refs"] == [9]
        assert lf["stripped_chars"] == len(f"{self.H}\n补充一句[9]")

    def test_format_audit_uses_the_same_line_model(self):
        """★ 同一个模块里不许有两套分行：`audit_answer_format` 也按 `_line_spans` 走

        原来这里是 `text.splitlines()`（认 `\\r` / `\\v` / `\\f` / `\\u2028` / `\\x1c`），
        而段界用的是只认 `\\n` 的 `_line_spans` ⇒ 含裸 `\\r` 的答案"段界"与"行界"
        互相矛盾。归一到 `\\n` 之后两者是同一套模型。
        """
        base = "陈述：甲\n依据：「乙」[1]\n依据编号：[1]"
        lf = audit_answer_format(base, 3).as_dict()
        for sep in ("\r\n", "\r"):
            assert audit_answer_format(base.replace("\n", sep), 3).as_dict() == lf
        # 两行被裸 `\r` 分开 ⇒ 归一后就是**两行**（不是一行，也不是三行）
        two_lines = "陈述：甲\r依据：「乙」[1]"
        assert (
            audit_answer_format(two_lines, 3).as_dict()
            == audit_answer_format(two_lines.replace("\r", "\n"), 3).as_dict()
        )


# ---------------------------------------------------------------------------
# 4a-5. 缝隙二（2026-11-26）：首尾空白用**显式字符集**（两端逐码点一致）
# ---------------------------------------------------------------------------


class TestEdgeWhitespaceCharset:
    """★ `.strip()` 与 `.trim()` 是两个不同的集合 ⇒ 612 例语料 **110 例两端发散**

    | 字符 | `str.strip()`（Python） | `.trim()`（JS） |
    |---|---|---|
    | `\\x1c`–`\\x1f` | 去 | 不去 |
    | `\\ufeff` | 不去 | **去** |
    | `\\x85`（NEL） | 去 | 不去 |

    所以 `'\\ufeff'` 这一格 Python 报 1 句 / 门槛适用 / 低覆盖，TS 报 0 句 / 不适用；
    `'\\x1c'` 反向；`'\\t\\n\\x1c    ## 资料外补充（不来自笔记）\\n'` 更是
    `out_of_source_present` 两端一个 True 一个 False —— **是判定不是显示**。

    修法：两端都用 `CITATION_EDGE_STRIP_CHARS`（= ECMAScript 的
    `WhiteSpace + LineTerminator`，含 `\\ufeff`、不含 `\\x1c-\\x1f`）。
    """

    H = prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING

    def test_the_charset_is_explicit_and_documented(self):
        """★ 集合本身：`\\ufeff` 在、`\\x1c-\\x1f` 与 `\\x85` 不在（与 `.trim()` 同集）"""
        from app.services.citation_contract import CITATION_EDGE_STRIP_CHARS as CHARS

        for ch in (" ", "\t", "\n", "\v", "\f", "\r", "\u00a0", "\u1680", "\u2028", "\u2029", "\u3000", "\ufeff"):
            assert ch in CHARS, f"{ch!r} 必须被去掉（.trim() 会去）"
        for ch in ("\x1c", "\x1d", "\x1e", "\x1f", "\x85", "\u200b", "\x00"):
            assert ch not in CHARS, f"{ch!r} 不该被去掉（.trim() 不去）"
        # Zs 全集（`.trim()` 会去的那些）——少列一个就会制造新的发散
        for code in list(range(0x2000, 0x200B)) + [0x202F, 0x205F]:
            assert chr(code) in CHARS, f"Zs U+{code:04X} 缺了"

    def test_feff_family_is_whitespace(self):
        """★ `\\ufeff` 一族：两端都必须把它当空白（旧 Python 不去 ⇒ 多出一句）"""
        assert split_sentences("\ufeff") == []
        assert split_sentences("\ufeff甲[1]。") == ["甲[1]"]
        assert split_sentences("甲[1]。\ufeff乙。") == ["甲[1]", "乙"]
        audit = audit_citation(f"\ufeff{self.H}\n外部内容[1]。", 3)
        assert audit.out_of_source_present is True, "★ 归一后标题仍然认得到（TS 一直是 True）"
        assert audit.answer_grounded is False

    def test_fs_family_is_content(self):
        """★ `\\x1c-\\x1f` 一族：两端都必须把它当**内容**（旧 Python 当空白 ⇒ 少一句）"""
        assert split_sentences("\x1c") == ["\x1c"]
        assert split_sentences("甲[1]。\x1c") == ["甲[1]", "\x1c"]
        # 但"内容"不等于"能把标题藏起来"：标题判据有自己的噪声容忍
        # （`_strip_heading_noise`，见 `test_invisible_prefix_cannot_hide_the_section`）
        assert audit_citation("\x1c甲[1]。乙。", 3).sentence_count == 2
        # 反向：`\x1e` 也不许被当作行首空白剥掉（三种换行都同结论）
        assert audit_citation("甲。\n\x1e甲[1]。", 3).sentence_count == 2

    def test_nel_is_content_too(self):
        """`\\x85`（NEL）：Python 的 `strip()` 会去、`.trim()` 不去 —— 现在两边都当内容"""
        assert split_sentences("甲[1]。\x85") == ["甲[1]", "\x85"]

    def test_invisible_prefix_cannot_hide_the_section(self):
        """★ 零宽/控制字符垫在标题前 ⇒ 这一节仍然存在（否则又是洗白通道）

        标题判据原来是 `_strip_edges(line).startswith(heading)`，而显式空白集**刻意
        不含** `\\x1c-\\x1f` / `\\x85` / `\\u200b`（与 `.trim()` 对齐）⇒
        `"\\x1c## 资料外补充（不来自笔记）\\n外部内容[1]。"` 会让这一节"不存在"，
        于是正文**一句都没标**也判 `answer_grounded=True`（`sentence=2 / coverage=0.50`）。
        修法：标题判据先去掉行首的 `Cc`/`Cf`（`_strip_heading_noise`），两端同改。
        """
        H = prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING
        for noise in ("\x1c", "\x1d", "\x1e", "\x1f", "\x85", "\u200b", "\u2060", "\x06", "\x7f", "\ufeff"):
            answer = f"{noise}{H}\n外部内容[1]。"
            audit = audit_citation(answer, 3)
            assert audit.out_of_source_present is True, f"不可见前缀 {noise!r} 把这一节藏起来了"
            assert audit.out_of_source_stripped is True
            assert audit.answer_grounded is False, f"{noise!r} 前缀 ⇒ 正文一句没标却判了 true"

    def test_body_mention_is_not_the_section(self):
        """反向：正文里提到「资料外补充（不来自笔记）」这四个字 ≠ 这一节（不许模糊匹配）"""
        assert audit_citation("甲说资料外补充（不来自笔记）这件事很重要[1]。", 3).out_of_source_present is False
        assert (
            audit_citation(
                "陈述：甲[1]。\n资料外补充（不来自笔记）是模型的自由段。\n依据：「乙」[1]", 3
            ).out_of_source_present
            is False
        )
        # 三级标题仍然不认（提示词指定的就是 `##` 两级）
        assert (
            audit_citation(
                f"###{prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING[2:]}\n外部内容[1]。", 3
            ).out_of_source_present
            is False
        )

    def test_heading_noise_rule_matches_frontend(self):
        """★ 差分：标题噪声的允许集两端同款（`Cc`/`Cf`，同一条正则）"""
        ts_source = (Path(__file__).resolve().parents[2] / "frontend/src/utils/citationContract.ts").read_text(
            encoding="utf-8"
        )
        assert "/^[\\p{Cc}\\p{Cf}]+/u" in ts_source, "TS 侧的标题噪声正则被改名/删掉了（两端必须同一集合）"
        # 后端这一侧：`Cc` 的边界钉死（Unicode 的 Cc 只有这两段）
        from app.services.citation_contract import _strip_heading_noise

        assert _strip_heading_noise("\x00\x1f\x7f\x9f## 标题") == "## 标题"
        assert _strip_heading_noise("\x0b## 标题") == "## 标题", "`\\v` 属于空白集，也该被去掉"
        assert _strip_heading_noise("\u00a0## 标题") == "## 标题"
        assert _strip_heading_noise("甲## 标题") == "甲## 标题", "可见字符一个都不许去"

    def test_edge_strip_chars_match_frontend_contract(self):
        """★ 差分用例：TS 的 `edgeStripChars` 与后端常量**逐码点**相等

        TS 侧 `CITATION_CONTRACT.edgeStripChars` 是转义源码形式（`' \\t\\n…'`），
        这里反解成码点集比对。少一个字符就会让某一族输入重新发散
        （`\\u2003` 这类 Zs 就是靠这条钉住的）。
        """
        from app.services.citation_contract import CITATION_EDGE_STRIP_CHARS as CHARS

        ts_source = (Path(__file__).resolve().parents[2] / "frontend/src/utils/citationContract.ts").read_text(
            encoding="utf-8"
        )
        match = re.search(r"edgeStripChars:\s*\n?\s*'((?:[^'\\]|\\.)*)'", ts_source)
        assert match, "TS 契约里找不到 `edgeStripChars` —— 显式空白集被改名/删掉了"
        decoded = _decode_ts_string(match.group(1))
        assert set(decoded) == set(CHARS), (
            f"两端空白集不一致：仅 Python 有 {sorted(map(hex, map(ord, set(CHARS) - set(decoded))))}，"
            f"仅 TS 有 {sorted(map(hex, map(ord, set(decoded) - set(CHARS))))}"
        )
        assert len(decoded) == len(set(decoded)), "TS 的集合里有重复字符（拆行时复制粘贴错了？）"


def _decode_ts_string(src: str) -> str:
    """把 TS 单引号字符串的**源码形态**解回真实字符（只支持本项目用到的转义）"""
    escapes = {"t": "\t", "n": "\n", "v": "\v", "f": "\f", "r": "\r", "0": "\0", "\\": "\\", "'": "'"}
    out: list[str] = []
    index = 0
    while index < len(src):
        char = src[index]
        if char != "\\":
            out.append(char)
            index += 1
            continue
        nxt = src[index + 1]
        if nxt == "u":
            out.append(chr(int(src[index + 2 : index + 6], 16)))
            index += 6
            continue
        assert nxt in escapes, f"测试不认识的转义：\\{nxt}"
        out.append(escapes[nxt])
        index += 2
    return "".join(out)


# ---------------------------------------------------------------------------
# 4a-6. 缝隙三（2026-11-26）：标记的**写法**必须被正确识别（判据本身不放宽）
# ---------------------------------------------------------------------------


class TestCitationMarkNormalization:
    """★ 引用标记只认半角 `[n]` ⇒ 换了写法就判"没标"，而且**归因写错**

    实测（`_agenttmp/x3/cite_probe.py` §A2）：

    | 写法 | 修前 marks | 修前 grounded | 修前 coverage |
    |---|---|---|---|
    | `[1]` | `[1,1,1]` | True | 1.00 |
    | `[1,2]` | `[]` | **False** | **0.00**（读作"标得太稀"） |
    | `［1］` | `[]` | **False** | **0.00** |
    | `【1】` | `[]` | **False** | **0.00** |
    | `[1][2]` | `[1,2,…]` | True | 1.00 |

    修法：识别器 `CITATION_MARK_RE` 一次认四种写法（文本一个字符都不改写）。
    **"正文必须有标记"这条判据本身没有放宽** —— 见 `test_unmarked_body_stays_false`。
    """

    def test_grouped_and_fullwidth_marks_are_recognised(self):
        """★ `[1,2]` / `［1］` / `【1】` 都算"标了"，且 `low_coverage` 不被误置"""
        for answer, cited, format_only in (
            ("甲[1,2]。", 2, True),  # 合并写法：认出来了，但不是规范写法
            ("甲[1, 2]。", 2, True),
            ("甲［1］。", 1, True),  # 全角括号
            ("甲【1】。", 1, True),  # 中文方括号
            ("甲[1][2]。", 2, False),  # 两条**规范**标记 ⇒ 不是格式问题
        ):
            audit = audit_citation(answer, 3)
            assert audit.answer_grounded is True, f"{answer!r} 应该算'标了'"
            assert audit.coverage == pytest.approx(1.0), f"{answer!r} 的覆盖率被算成 0 了"
            assert audit.low_coverage is False, f"{answer!r} 被误记成'标得太稀'"
            assert audit.cited_count == cited
            assert audit.format_only is format_only, f"{answer!r} 的 format_only 读数不对"

    def test_canonical_marks_are_not_format_only(self):
        """反向：规范写法 ⇒ `format_only=False`（不许把所有答案都记成"格式问题"）"""
        assert audit_citation("甲[1]。", 3).format_only is False
        assert audit_citation("甲[1][2]。", 3).format_only is False
        # 没标 ≠ 写法不规范：两种读数不能混
        unmarked = audit_citation("甲。", 3)
        assert unmarked.format_only is False
        assert unmarked.low_coverage is True

    def test_format_only_is_a_reading_not_a_criterion(self):
        """★ 归因读数：写法不规范**不**改变三半判定（示例：写法不规范 + 覆盖率不足）"""
        audit = audit_citation("甲[1,2]。乙。丙。", 3)
        assert audit.format_only is True
        assert audit.low_coverage is True
        assert audit.answer_grounded is False, "覆盖率 1/3 仍然判 false（归因是两个读数并存）"

    def test_grouped_mark_expands_and_is_order_preserving(self):
        from app.services.citation_contract import citation_marks

        assert citation_marks("甲[1,2]。乙[3]。") == [1, 2, 3]
        assert citation_marks("甲[2，1]。") == [2, 1], "全角逗号也要认，且按出现顺序"
        assert citation_marks("甲[1][2]。") == [1, 2]
        assert citation_marks("甲[12]。") == [12], "没有分隔符 ⇒ 是一个编号，不是 1 和 2"
        assert citation_marks("甲[١]。") == [], "`\\d` 会认阿拉伯-印度数字，`[0-9]` 不会（两端同款）"

    def test_invalid_mark_in_fullwidth_cannot_be_laundered(self):
        """★ 换写法不许把**越界**编号洗掉：`［9］` 也是越界 9"""
        answer = f"甲[1]。\n\n{prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING}\n外部内容［9］。"
        audit = audit_citation(answer, 3)
        assert audit.out_of_source_stripped is True
        assert audit.out_of_source_invalid_refs == [9]
        assert audit.invalid_refs == [9]
        assert audit.answer_grounded is False

    def test_unmarked_body_stays_false(self):
        """★ 反向护栏（用例要求 5）：正文真的一句都没标 ⇒ 无论怎么归一都是 False

        归一放宽的是"标记的写法"，不是"要不要标"：收纳段里的标记（哪怕是 `【1】`）
        剥离之后不算正文引用；正文两句都没标 ⇒ `coverage=0` ⇒ 判 false。
        """
        H = prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING
        for answer in (
            "甲。乙。",
            f"甲。乙。\n\n{H}\n外部内容【1】。",  # 段内换写法 → 仍然剥离、仍然不算正文标记
            f"甲。\n\n{H}\n外部内容【1】。",  # 正文只有一句且没标
        ):
            audit = audit_citation(answer, 3)
            assert audit.answer_grounded is False, f"{answer!r} 不该被判'有依据'"
            assert audit.cited_count == 0
            assert audit.coverage == pytest.approx(0.0)

    def test_format_only_is_persisted(self):
        payload = audit_citation("甲[1,2]。", 3).as_dict()
        assert payload["format_only"] is True
        assert json.loads(json.dumps(payload)) == payload


# ---------------------------------------------------------------------------
# 4b. A–E 的判据**真的可执行**（A-04 整改的验收器：喂违规必须被抓到）
# ---------------------------------------------------------------------------


class TestE2QuarantineSection:
    """E②：`## 资料外补充（不来自笔记）` 段内出现任何 `[n]` ⇒ **整段剥离** + 落审计

    改造前：提示词对模型承诺"系统会识别这一节并整段剥离/标注"，而
    `RAG_OUT_OF_SOURCE_SECTION_HEADING` 只出现在定义、提示词正文与 `__all__` 里
    —— 没有任何代码做这件事（审计 A-04）。现在是 `audit_citation` 的判据之一。
    """

    HEADING = prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING

    @staticmethod
    def _answer(*, body_marks: bool, section_mark: bool) -> str:
        body = "陈述：浮充是恒压。\n依据：「浮充是恒压」[1]" if body_marks else "浮充是一种运行方式。"
        extra = "锂电池还可用于储能[2]。" if section_mark else "这一段是模型自己的补充。"
        return f"{body}\n\n{prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING}\n{extra}"

    def test_section_with_mark_is_stripped_and_accounted(self):
        """★ 段内出现任何 `[n]` ⇒ 整段剥离，并留下 `out_of_source_stripped` + `stripped_chars`"""
        answer = self._answer(body_marks=True, section_mark=True)
        audit = audit_citation(answer, 2)

        assert audit.out_of_source_present is True
        assert audit.out_of_source_stripped is True, "段内出现 [n] 必须判为该剥离"
        assert audit.stripped_chars == len(answer) - len(strip_out_of_source_section(answer))
        assert audit.stripped_chars > 0
        assert audit.cited_count == 1, "段内的 [2] 不能算进正文引用集合"
        assert audit.answer_grounded is True, "正文自己标注了 [1]"
        assert self.HEADING in answer, "剥离不能改动答案本身（只作用于被测文本）"

    def test_stripping_does_not_launder_an_unmarked_body(self):
        """剥离不是为了把违规洗成合规：正文自己没标注 ⇒ 仍然 `answer_grounded=False`"""
        answer = self._answer(body_marks=False, section_mark=True)
        audit = audit_citation(answer, 2)
        assert audit.out_of_source_stripped is True
        assert audit.cited_count == 0
        assert audit.answer_grounded is False

    def test_section_without_mark_is_kept(self):
        """合规的收纳段（段内没有 `[n]`）**不该**被删 —— 那是提示词授权的容器"""
        answer = self._answer(body_marks=True, section_mark=False)
        audit = audit_citation(answer, 2)
        assert audit.out_of_source_present is True
        assert audit.out_of_source_stripped is False
        assert audit.stripped_chars == 0
        assert strip_out_of_source_section(answer) == answer

    def test_plain_answer_reports_absent(self):
        audit = audit_citation("甲[1]。", 2)
        assert audit.out_of_source_present is False
        assert audit.out_of_source_stripped is False
        assert audit.stripped_chars == 0

    def test_section_ends_at_the_next_level2_heading(self):
        """段尾只截到下一个 1–2 级标题：不能一路删到结尾"""
        answer = f"{self.HEADING}\n违约[1]。\n\n## 结论\n浮充是恒压[2]。"
        stripped = strip_out_of_source_section(answer)
        assert "违约[1]" not in stripped
        assert "## 结论" in stripped and "浮充是恒压[2]" in stripped

    # ── C-06（2026-11-23 修）：段后没有 1–2 级标题时不许吞掉正文 ────────────

    def test_section_stops_where_the_three_part_structure_resumes(self):
        """★ C-06：段后用 `###`（或不写标题）续写正文时，段尾截在**正文恢复**那一行

        改造前段尾只认"下一个 1–2 级标题" ⇒ 段后没有这种标题时 `end = len(text)`
        ⇒ **段后全部正文与引用被剔出被测文本**（探针 `_c_probe1.out` §Q12：剥后只剩
        8/46 字），覆盖率/引用集合/`answer_grounded` 全在一条被截断的答案上算。
        """
        answer = f"{self.HEADING}\n违约内容[9]。\n### 小结\n陈述：均充是短时升压。\n依据：「均充是短时升压」[1]"
        metrics = find_out_of_source_section(answer)
        assert metrics.stripped is True
        stripped = strip_out_of_source_section(answer)
        # ① 该剥的剥掉了
        assert "违约内容[9]" not in stripped
        # ② 段后正文一个字都没丢（`###` 是段内小标题 ⇒ 跟着被剥，正文从「陈述：」起）
        assert "陈述：均充是短时升压。" in stripped
        assert "依据：「均充是短时升压」[1]" in stripped

        audit = audit_citation(answer, 3)
        # ③ 覆盖率在**完整**正文上算：正文 2 句，其中 1 句带标记 ⇒ 0.5
        assert audit.sentence_count == 2
        assert audit.coverage == pytest.approx(0.5)
        # ④ 越界编号仍是硬信号（段内 [9] + 3 条来源 ⇒ 越界），不许被剥离洗白
        assert audit.invalid_refs == [9]
        assert audit.out_of_source_invalid_refs == [9]
        assert audit.answer_grounded is False

    def test_section_still_runs_to_the_end_when_no_body_resumes(self):
        """反方向：段后确实没有正文（也没标题）⇒ 段尾仍是文末（不凭空截断这一节）"""
        answer = f"{self.HEADING}\n违约内容[9]。\n还有一句模型自己的补充。"
        audit = audit_citation(answer, 3)
        assert audit.out_of_source_stripped is True
        assert audit.stripped_chars == len(answer)
        assert audit.sentence_count == 0, "整段答案都在这一节里（排除后没有正文）"
        assert audit.coverage_applicable is False

    def test_level3_subheadings_stay_inside_the_section(self):
        """段内的 `###` 小标题**不**截断这一节（提示词只把这一节定义成 `##`）"""
        answer = f"{self.HEADING}\n### 备注\n外部内容[9]。"
        report = find_out_of_source_section(answer)
        assert report.stripped is True
        assert report.stripped_chars == len(answer), "整节（含 `###` 备注）都该被剥"
        assert strip_out_of_source_section(answer) == ""

    def test_audit_fields_are_persisted_shape(self):
        payload = audit_citation(self._answer(body_marks=True, section_mark=True), 2).as_dict()
        assert payload["out_of_source_stripped"] is True
        assert isinstance(payload["stripped_chars"], int) and payload["stripped_chars"] > 0
        assert json.loads(json.dumps(payload)) == payload

    # ── C-03（2026-11-22 复审）：剥离不许把越界引用洗白 ──────────────────

    def test_out_of_bounds_mark_in_stripped_section_does_not_launder_grounded(self):
        """★ C-03：3 条来源、正文 `[1]`、违约段里 `[9]` ⇒ `answer_grounded` **仍为 false**

        这是 E② 修复引入的回归：剥离后 `[9]` 消失 ⇒ `invalid_refs=[]`、
        `answer_grounded` false→true，而审计字段只留下"剥了 N 字"。
        现在硬信号按**剥离前**算，且被剥段落里的越界编号单独记账。
        """
        answer = (
            f"陈述：浮充是恒压。\n依据：「浮充是恒压」[1]\n\n{prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING}\n外部内容[9]。"
        )
        audit = audit_citation(answer, 3)

        assert audit.out_of_source_present is True
        assert audit.out_of_source_stripped is True, "段内有 [n] ⇒ 该整段剥离（E② 不变）"
        # ① 硬信号不被剥离改变
        assert audit.invalid_refs == [9], "越界编号被剥离洗掉了（C-03 的原始形态）"
        assert audit.answer_grounded is False, "★ 越界引用藏在违约段里也仍然不算有依据"
        # ② 这件事必须**可读**，不能只体现为一个字数
        assert audit.out_of_source_invalid_refs == [9]
        assert audit.out_of_source_had_invalid_refs is True
        payload = audit.as_dict()
        assert payload["out_of_source_invalid_refs"] == [9]
        assert payload["out_of_source_had_invalid_refs"] is True
        assert payload["answer_grounded"] is False
        # ③ 软信号仍按剥离后算（E② 的本意：收纳段里的引用不算正文引用）
        assert audit.cited_count == 1, "段内的 [9] 本来就不该算进正文引用集合"
        assert self.HEADING in answer, "剥离不改变答案本身"

    def test_valid_mark_in_stripped_section_keeps_pre_strip_grounded(self):
        """★ C-03 反向：违约段里只有**合法** `[2]` ⇒ 硬信号的口径钉死在这里

        本仓选定的语义（`answer_grounded` 是两半的**合取**，两边各防一个方向）：

        - 左半 `正文（剥离后）至少一条 [n]`：收纳段不许给"有没有依据"充数
          （R6 的 `test_stripping_does_not_launder_an_unmarked_body` 就挡这一手）；
        - 右半 `整段答案（剥离前）没有越界编号`：越界编号不许被剥离洗掉（C-03 本体）。

        于是"剥离前 false ⇒ 剥离后一定 false"（不可洗白）与"正文没标注 ⇒ 一定 false"
        （不可借收纳段充数）**同时**成立 —— 任何一半单独都会漏一个方向。
        """
        answer = f"陈述：浮充是恒压。\n依据：「浮充是恒压」[1]\n\n{prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING}\n锂电池可储能[2]。"
        audit = audit_citation(answer, 3)
        assert audit.out_of_source_stripped is True
        assert audit.invalid_refs == [], "段内是合法编号 ⇒ 没有越界"
        assert audit.answer_grounded is True, "正文自己有 [1]，段内的 [2] 不影响结论"
        assert audit.out_of_source_invalid_refs == [] and audit.out_of_source_had_invalid_refs is False
        assert audit.cited_count == 1, "段内的 [2] 不能算进正文引用集合（与 cited_source_indexes 同口径）"
        assert cited_source_indexes(answer, 3) == {1}

        # 边界（同一语义的另一半，钉死免得下次当 bug 改）：正文一个标记都没有、
        # 只有段内的合法 [2] ⇒ grounded 必须是 **false** —— 收纳段不能给"有依据"充数。
        only_section = f"浮充是一种运行方式。\n\n{prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING}\n锂电池可储能[2]。"
        audit2 = audit_citation(only_section, 3)
        assert audit2.out_of_source_stripped is True
        assert audit2.invalid_refs == []
        assert audit2.answer_grounded is False, "★ 只有收纳段里有引用 ⇒ 正文没依据"
        assert audit2.cited_count == 0
        # 而"段内是合法编号"这件事仍然记在软信号里（可见，不是洗白）
        assert audit2.out_of_source_invalid_refs == []

    def test_compliant_answer_is_unaffected_by_the_c03_rule(self):
        """反向护栏：合规答案（无收纳段）的每一项都不该被 C-03 的改动影响"""
        audit = audit_citation("陈述：浮充是恒压。\n依据：「浮充是恒压」[1]\n依据编号：[1]", 3)
        assert audit.invalid_refs == []
        assert audit.answer_grounded is True
        assert audit.out_of_source_present is False
        assert audit.out_of_source_stripped is False
        assert audit.out_of_source_invalid_refs == []
        assert audit.out_of_source_had_invalid_refs is False
        assert audit.cited_count == 1
        # 收纳段存在但段内没有 [n] ⇒ 不剥离，新字段也必须保持空
        kept = audit_citation(self._answer(body_marks=True, section_mark=False), 2)
        assert kept.out_of_source_stripped is False
        assert kept.out_of_source_invalid_refs == []
        # ⚠️ 2026-11-23 之后这里是 **true**：合规收纳段（段内无 [n]）**不再**进覆盖率的分母
        # （批准项 ①，见模块说明「分母排除 vs 剥离」+ `TestCoverageDenominator`）。
        # 原来这一格断言的是 false —— 那是被修掉的那个 bug（合规答案被判未标注）。
        assert kept.coverage_applicable is True
        assert kept.low_coverage is False
        assert kept.invalid_refs == []
        assert kept.answer_grounded is True


class TestB2QuoteVerification:
    """B②：逐字引文 ≤40 字 **且** 是 `原文[char_start:char_end]` 的连续子串

    审计 A-04 的关键更正：原判据的前提「引文 ≤40 字 ⇒ 必落在 `relevant_text` 的
    200 字摘要内」是**错的**（真库 795/897 个 chunk 超过 200 字，均值 461）。
    正确基准是 `char_start/char_end` 切出的原文区间。
    """

    #: 一段比 `RELEVANT_TEXT_LIMIT` 长得多的 chunk，答案要引的那句在**末尾**
    LONG_CHUNK = "甲" * 260 + "水导轴承共 8 块瓦"
    QUOTE = "水导轴承共 8 块瓦"

    def _original(self) -> tuple[str, dict]:
        prefix = "无关前言。" * 3
        start = len(prefix)
        original = prefix + self.LONG_CHUNK + "后续内容"
        source = {
            "note_id": "n1",
            "char_start": start,
            "char_end": start + len(self.LONG_CHUNK),
            # 真库常态：摘要只有前 200 字，这里**故意**把要引的那句排除在外
            "relevant_text": self.LONG_CHUNK[:RELEVANT_TEXT_LIMIT],
        }
        return original, source

    def test_quote_from_chunk_tail_passes_even_though_summary_is_truncated(self):
        """★ 这条就是 A-04 的反例：旧判据 `quote ⊆ relevant_text` 会把它判红"""
        original, source = self._original()
        assert self.QUOTE not in source["relevant_text"], "前提：引文不在 200 字摘要里"
        check = check_quote(self.QUOTE, source, original)
        assert check.status == "ok"
        assert check.ok is True
        assert check.degraded is False, "区间可用时**不许**走降级路径"

    def test_quote_not_in_chunk_is_caught(self):
        original, source = self._original()
        check = check_quote("水导轴承共 12 块瓦", source, original)
        assert check.ok is False
        assert check.status == "not_in_source"
        assert check.degraded is False

    def test_quote_spanning_two_chunks_is_caught(self):
        """跨区间：引文横跨两个 chunk 的边界 ⇒ 对任一段都不是「连续子串」"""
        original = "甲" * 20 + "乙" * 20
        first = {"char_start": 0, "char_end": 20, "relevant_text": original[:20]}
        second = {"char_start": 20, "char_end": 40, "relevant_text": original[20:]}
        crossing = "甲" * 5 + "乙" * 5  # 占用 15..25，正好跨过 20 这条边界
        assert crossing in original, "前提：整篇原文里确实有这段文字"
        assert check_quote(crossing, first, original).ok is False
        assert check_quote(crossing, second, original).ok is False

    def test_missing_range_degrades_and_is_flagged(self):
        """没有区间 ⇒ 退回 `relevant_text`，但**必须**标 `degraded`（不静默通过）"""
        source = {"relevant_text": "水导轴承共 8 块瓦"}
        check = check_quote(self.QUOTE, source, None)
        assert check.ok is True
        assert check.degraded is True
        assert check.status == "degraded_ok"
        assert check.degraded_reason == "no_range"

    def test_range_out_of_bounds_degrades_instead_of_blaming_the_model(self):
        """原文与索引不同步（清洗重跑/版本回滚）时不许把合规引文判成编造"""
        source = {"char_start": 0, "char_end": 9999, "relevant_text": "水导轴承共 8 块瓦"}
        check = check_quote(self.QUOTE, source, "短原文")
        assert check.degraded is True
        assert check.degraded_reason == "range_out_of_bounds"
        assert check.ok is True

    def test_whitespace_only_difference_is_accepted_but_marked(self):
        """Markdown 换行不算改写：折叠空白后命中，但要标 `normalized`"""
        original = "水导轴承共\n8 块瓦"
        source = {"char_start": 0, "char_end": len(original), "relevant_text": original}
        check = check_quote("水导轴承共 8 块瓦", source, original)
        assert check.ok is True
        assert check.degraded is False
        assert check.normalized is True

    def test_quote_audit_aggregates_and_counts_degraded(self):
        """`audit_quotes`：一条命中 + 一条编造 + 一条降级，三个计数各就各位"""
        original, source = self._original()
        degraded_source = {"note_id": "n2", "relevant_text": "浮充是恒压。"}
        answer = (
            "陈述：水导轴承共 8 块瓦。\n"
            f"依据：「{self.QUOTE}」[1]\n"
            "陈述：共 12 块瓦。\n"
            "依据：「水导轴承共 12 块瓦」[1]\n"
            "陈述：浮充是恒压。\n"
            "依据：「浮充是恒压」[2]"
        )
        audit = audit_quotes(answer, [source, degraded_source], {"n1": original})
        assert audit.total == 3
        assert audit.passed == 2  # 命中 1 条 + 降级命中 1 条
        assert audit.failed == 1
        assert audit.degraded == 1, "降级必须单独计数"
        assert audit.failures[0]["quote"] == "水导轴承共 12 块瓦"
        assert json.loads(json.dumps(audit.as_dict())) == audit.as_dict()

    def test_extract_quotes_only_accepts_the_three_part_shape(self):
        assert extract_quotes("依据：「甲」[1]") == [(1, "甲")]
        assert extract_quotes("依据：「甲」") == [], "没有 [n] 的引文不算（B① 会报形状不对）"
        assert extract_quotes("依据：甲[1]") == [], "没有「」的引文不算（无法界定引文边界）"
        assert extract_quotes("") == []

    def test_over_long_quote_is_parsed_and_flagged(self):
        """超长引文**必须**被解析出来 —— 否则 `too_long` 那半个判据永远命中不了"""
        long_quote = "甲" * (QUOTE_MAX_CHARS + 1)
        answer = f"陈述：水导轴承共 8 块瓦。\n依据：「{long_quote}」[1]\n依据编号：[1]"
        audit = audit_quotes(answer, [{"relevant_text": long_quote}])
        assert audit.total == 1, "超长引文被静默跳过了（正则限长导致的漏判）"
        assert audit.too_long == 1
        assert audit.failed == 1

    def test_out_of_range_ref_is_not_counted_as_degraded(self):
        """引用了不存在的来源 ⇒ 记失败，但**不算降级**（降级专指"基准缺失"）"""
        audit = audit_quotes("依据：「甲」[9]", [{"relevant_text": "甲"}])
        assert audit.failed == 1
        assert audit.degraded == 0
        assert audit.failures[0]["status"] == "ref_out_of_range"

    # ── C-08（2026-11-23 修）：逐字引文有**下限** ─────────────────────────

    def test_one_char_quote_fails_on_every_path(self):
        """★ C-08：1 字引文在**四条路径**下都不许通过

        改造前：主判据（有区间）判 `not_in_source`（失败），而三条降级原因
        （`no_range` / `no_original_text` / `range_out_of_bounds`）全部 `degraded_ok`
        （通过）—— 降级路径比主判据**更宽**。"电"出现在任何 200 字摘要里的概率接近 1
        ⇒ 判据等于恒真。
        """
        quote = "电"
        region_source = {"char_start": 0, "char_end": 4, "relevant_text": "电力系统"}
        # ① 主判据：引文就在区间里，也不许通过（长度这一关先判）
        primary = check_quote(quote, region_source, "电力系统")
        assert primary.ok is False
        assert primary.status == "too_short"
        # ② 三条降级原因
        for source, original in (
            ({"relevant_text": "电力系统"}, None),  # no_range（没有 char_start/end）
            (region_source, None),  # no_original_text
            ({"char_start": 0, "char_end": 999, "relevant_text": "电力系统"}, "短"),  # range_out_of_bounds
        ):
            check = check_quote(quote, source, original)
            assert check.ok is False, "★ 降级路径不许再放行超短引文"
            assert check.status == "too_short"

    def test_quote_audit_counts_too_short_as_failed(self):
        """`too_short` 与 `too_long` 对称：计入 `failed` 与独立计数，绝不进 `passed`"""
        audit = audit_quotes(
            "陈述：浮充是恒压。\n依据：「电」[1]\n依据编号：[1]",
            [{"relevant_text": "电力系统里的浮充是恒压"}],
        )
        assert audit.total == 1
        assert audit.passed == 0, "★ 超短引文不许算通过"
        assert audit.failed == 1
        assert audit.too_short == 1
        assert audit.too_long == 0
        assert audit.degraded == 0, "长度是主判据，不是'基准缺失' ⇒ 不污染 degraded"
        assert audit.failures[0]["status"] == "too_short"
        assert json.loads(json.dumps(audit.as_dict())) == audit.as_dict()

    def test_min_quote_length_boundary(self):
        """边界：`MIN_QUOTE_CHARS` 个非空白字符**通过**，少一个就 `too_short`"""
        at_min = "水导轴承"[:MIN_QUOTE_CHARS]
        assert len(at_min) == MIN_QUOTE_CHARS
        chunk = f"{at_min}共 8 块瓦"
        source = {"char_start": 0, "char_end": len(chunk), "relevant_text": chunk}
        assert check_quote(at_min, source, chunk).ok is True
        shorter = at_min[:-1]
        assert check_quote(shorter, source, chunk).status == "too_short"
        # 空白凑数不算：去空白后仍不足下限
        padded = ("电" + " " * MIN_QUOTE_CHARS).strip()
        assert check_quote(padded, {"relevant_text": "电力系统"}, None).status == "too_short"


#: 合规的三段式答案（用于"改坏就红"的另一半：违规被抓 + 合规不被误伤）
_COMPLIANT_ANSWER = "陈述：水导轴承共 8 块瓦。\n依据：「水导轴承共 8 块瓦」[1]\n依据编号：[1]"

#: 每条格式判据一组**违规**答案（B①/C①/D①/D②/E①/E③）
_FORMAT_VIOLATIONS = {
    "b1_statement_quote_parity": (
        "陈述：水导轴承共 8 块瓦。\n陈述：它是立式机组。\n依据：「水导轴承共 8 块瓦」[1]\n依据编号：[1]"
    ),
    "c1_refusal_three_lines": "结论：无法回答\n缺少：资料里没有瓦数信息",
    "d1_contradiction_needs_two_sources": (
        "陈述：水导轴承共 8 块瓦。\n"
        "依据：「水导轴承共 8 块瓦」[1]\n"
        "矛盾：资料[1] 说 8 块，资料[1] 说 10 块。\n"
        "依据编号：[1]"
    ),
    "d2_premise_line_is_greppable": (
        "陈述：水导轴承共 8 块瓦。\n"
        "依据：「水导轴承共 8 块瓦」[1]\n"
        "资料说 X 不会导致 Y，所以前提不成立。\n"
        "依据编号：[1]"
    ),
    "e1_inference_not_in_statement": (
        "陈述：所以应该是 12 块（推断）。\n依据：「水导轴承共 8 块瓦」[1]\n依据编号：[1]"
    ),
    "e3_basis_line_matches_body": ("陈述：水导轴承共 8 块瓦。\n依据：「水导轴承共 8 块瓦」[1]\n依据编号：[2]"),
}


class TestFormatCriteria:
    """B①/C①/D①/D②/E①/E③ 的验收器：**喂违规必须被抓到**，合规不许误伤

    这六条判据原来只存在于提示词注释里（审计 A-04）。现在由
    `audit_answer_format` 实现，结论进 `citation_audit["format"]`（advisory）。
    """

    @pytest.mark.parametrize("rule", sorted(_FORMAT_VIOLATIONS))
    def test_violating_answer_is_caught(self, rule):
        audit = audit_answer_format(_FORMAT_VIOLATIONS[rule], 3)
        assert rule in audit.violations, f"{rule} 没有抓到违规答案，实现可能被改坏了"
        assert audit.ok is False

    def test_compliant_answer_has_no_violations(self):
        audit = audit_answer_format(_COMPLIANT_ANSWER, 3)
        assert audit.violations == {}, audit.violations
        assert audit.ok is True

    def test_compliant_refusal_is_not_flagged(self):
        """三行拒答**不是**三段式：B①/E③ 在它上面不适用（防假红）"""
        refusal = "结论：无法回答\n缺少：资料里没有瓦数信息\n资料实际包含：轴承型号"
        audit = audit_answer_format(refusal, 2)
        assert audit.violations == {}, audit.violations

    def test_quarantine_section_is_out_of_scope_for_shape_rules(self):
        """违约收纳段内部不参与格式判定（它是容器，不是正文）"""
        answer = f"{_COMPLIANT_ANSWER}\n\n{prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING}\n陈述：胡说\n矛盾：只有[1]"
        assert audit_answer_format(answer, 3).violations == {}

    def test_compliant_section_at_the_end_is_out_of_scope_too(self):
        """★ 合规的收纳段（段内没有 `[n]`）同样不参与格式判定

        改造前这里用的是**有条件的**剥离（段内有 `[n]` 才摘）⇒ 一段完全合规的答案
        （三段式 + 末尾合规收纳段）会被 E③ 判成"末行不是「依据编号：…」"——
        对**合规**答案的假红，还会把审计统计污染成"模型一直不守格式"。
        现在形状判定用 `exclude_out_of_source_sections`（无条件摘）。
        """
        answer = f"{_COMPLIANT_ANSWER}\n\n{prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING}\n这一段是模型自己的补充。"
        assert audit_answer_format(answer, 3).violations == {}, audit_answer_format(answer, 3).violations
        # 反向护栏：**正文**里的违规不能因为"末尾有收纳段"而被放过
        # （注意：写在收纳段**之后**的行属于那一节，本来就不该判 —— 见上一条用例）
        violating = (
            "陈述：水导轴承共 8 块瓦。\n"
            "依据：「水导轴承共 8 块瓦」[1]\n"
            "矛盾：资料[1] 说 8 块，资料[1] 说 10 块。\n"
            "依据编号：[1]\n\n"
            f"{prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING}\n补充。"
        )
        assert "d1_contradiction_needs_two_sources" in audit_answer_format(violating, 3).violations

    def test_format_audit_is_json_ready(self):
        payload = audit_answer_format(_FORMAT_VIOLATIONS["e3_basis_line_matches_body"], 3).as_dict()
        assert payload["ok"] is False
        assert "e3_basis_line_matches_body" in payload["violations"]
        assert json.loads(json.dumps(payload)) == payload

    def test_no_sources_means_the_shape_rules_do_not_apply(self):
        """无据 / 通用知识分支是另一套提示词：不判三段式，也不许污染统计"""
        audit = audit_answer_format("这段回答来自模型通用知识，没有引用。", 0)
        assert audit.violations == {}
        assert audit.applied == []


class TestHistoryCitationIsolation:
    def test_history_assistant_marks_are_stripped(self):
        """★ A2 第 6 条：历史 assistant 消息进上下文前剥掉 `[n]`

        机制存在（P1-13）而提示词禁令只能"说出来"；剥掉之后结构上不存在可复用的编号，
        用户点引用就不可能跳到上一轮的第 n 段。
        """
        messages = assemble_messages(
            system_prompt="SYS",
            current_user_content="本轮资料：\n[1] 浮充是恒压。\n\n问题：那它的寿命呢？",
            history=[("浮充是什么？", "浮充是长期恒压运行方式[2]。均充是短时升压[5]。")],
        )
        assistant = next(m for m in messages if m["role"] == "assistant")
        assert "[2]" not in assistant["content"] and "[5]" not in assistant["content"]
        assert assistant["content"] == "浮充是长期恒压运行方式。均充是短时升压。"

    def test_current_question_marks_are_untouched(self):
        """本轮 user 消息里的编号是**有效**的，一个都不能剥"""
        current = "本轮资料：\n[1] 浮充是恒压。\n\n问题：那它的寿命呢？"
        messages = assemble_messages(system_prompt="SYS", current_user_content=current)
        assert messages[-1]["content"] == current


# ---------------------------------------------------------------------------
# 5. 提示词版本登记
# ---------------------------------------------------------------------------


class TestPromptVersionRegistration:
    @pytest.mark.parametrize("name", ["rag_answer_stream", "note_ask_stream", "qa_suggestions"])
    def test_new_scenes_are_registered(self, name):
        """A1 第 5 条：三处原来"没登记"的投递点现在都在表里"""
        assert prompts.PROMPT_VERSIONS[name] == "1"

    def test_rag_answer_bumped_because_text_changed(self):
        """正文换成共享常量 ⇒ 必须升版（`test_prompt_golden` 成对记录版本与摘要）"""
        assert prompts.PROMPT_VERSIONS["rag_answer"] == "3"

    def test_suggestions_prompt_lives_in_prompts_module(self):
        """`qa_suggestions` 的提示词不再内联在 API 层（唯一无限流端点的提示词也要可治理）"""
        messages = prompts.qa_suggestions_messages(["甲", "乙", "丙", "丁", "戊"])
        assert [m["role"] for m in messages] == ["system", "user"]
        # 最多 4 个标题（与端点原来的 `titles[:4]` 一致）：第 5 个必须被丢掉
        assert messages[1]["content"].count("\n- ") == 4
        assert "戊" not in messages[1]["content"]


# ---------------------------------------------------------------------------
# 6. `citation_audit` 真的能落库（模型 + 迁移两处都得对）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestCitationAuditPersisted:
    async def test_record_turn_writes_citation_audit(self, test_db):
        import uuid

        from app.models.user import User
        from app.services import qa_history_service as svc

        uid = str(uuid.uuid4())
        async with test_db() as db:
            db.add(User(id=uid, email=f"{uid[:8]}@e.com", username=f"u{uid[:8]}", hashed_password="x", is_active=True))
            await db.commit()

        audit = audit_citation("甲[1]。乙。丙[9]。", 3).as_dict()
        async with test_db() as db:
            session = await svc.get_or_create_session(db, user_id=uid, surface="global", first_question="浮充是什么？")
            await db.commit()
            turn = await svc.record_turn(
                db,
                user_id=uid,
                session=session,
                question="浮充是什么？",
                answer="甲[1]。乙。丙[9]。",
                status="ok",
                prompt_version=prompts.prompt_version("rag_answer_stream"),
                citation_audit=audit,
            )
            await db.commit()
            assert turn is not None

        async with test_db() as db:
            row = (await db.execute(select(svc.QATurn))).scalars().one()
        assert row.prompt_version == "1"
        assert json.loads(row.citation_audit) == audit
        assert json.loads(row.citation_audit)["answer_grounded"] is False

    async def test_missing_audit_stays_null(self, test_db):
        """调用方不传时写 NULL（"本列引入之前无法判定"），不是编一个 0"""
        import uuid

        from app.models.user import User
        from app.services import qa_history_service as svc

        uid = str(uuid.uuid4())
        async with test_db() as db:
            db.add(User(id=uid, email=f"{uid[:8]}@e.com", username=f"u{uid[:8]}", hashed_password="x", is_active=True))
            await db.commit()

        async with test_db() as db:
            session = await svc.get_or_create_session(db, user_id=uid, surface="global", first_question="q")
            await db.commit()
            await svc.record_turn(db, user_id=uid, session=session, question="q", answer="a")
            await db.commit()
        async with test_db() as db:
            row = (await db.execute(select(svc.QATurn))).scalars().one()
        assert row.citation_audit is None


@pytest.mark.asyncio
class TestMigrationAddsCitationAudit:
    """真库升级路径：`_migrate_sqlite` 必须能给**既有表**补上这一列

    ⚠️ 用全新临时库测不出迁移（`create_all` 直接带列建表）。这里刻意先造一个
    没有该列的旧库，再跑真实的迁移函数 —— 与 `test_prompt_version.py` 的
    `TestMigration` 同一手法。
    """

    async def test_old_db_gets_the_column(self, tmp_path):
        path = tmp_path / "old_qa.db"
        con = sqlite3.connect(path)
        con.executescript(
            """
            CREATE TABLE qa_turns (
                id VARCHAR NOT NULL PRIMARY KEY,
                session_id VARCHAR NOT NULL,
                user_id VARCHAR NOT NULL,
                question TEXT NOT NULL,
                answer TEXT,
                status VARCHAR(16) NOT NULL
            );
            INSERT INTO qa_turns (id, session_id, user_id, question, status)
                VALUES ('t-old', 's1', 'u1', '历史问题？', 'ok');
            """
        )
        con.commit()
        con.close()

        from sqlalchemy.ext.asyncio import create_async_engine

        from app.database import _migrate_sqlite

        engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        try:
            async with engine.begin() as conn:
                await _migrate_sqlite(conn)
            async with engine.connect() as conn:
                cols = {row[1] for row in (await conn.execute(text("PRAGMA table_info(qa_turns)"))).all()}
                assert "citation_audit" in cols, "qa_turns 没有被 ALTER 补上 citation_audit —— 真库会缺这一列"
                value = (await conn.execute(text("SELECT citation_audit FROM qa_turns WHERE id='t-old'"))).scalar()
        finally:
            await engine.dispose()
        assert value is None, "历史行必须保持 NULL（不是编一个'未标注'）"


def test_frontend_contract_file_points_back_to_this_module():
    """D3：后端契约模块必须**指名**前端镜像文件（否则"单一来源"只是口号）"""
    from app.services import citation_contract as mod

    doc = mod.__doc__ or ""
    assert re.search(r"frontend/src/utils/citationContract\.ts", doc)


def test_audit_citation_matches_the_shared_fixture():
    """★ 两端**共读一份** fixture 的差分用例（`answer_grounded` 门槛 + E② 全字段）

    `frontend/src/utils/citationContract.fixtures.json` 同时被本文件与
    `frontend/src/utils/citationContract.test.ts` 读取，两边各算一次、逐字段比对。
    `review/C-repair-logic.md` §6.5 记的"TS↔Python 只做了人工逐行比对"由此补上：

    - 后端改判据（少一个字段、`low_coverage` 口径变了、0/0 处理变了）⇒ 本用例红；
    - 前端改判据 ⇒ TS 侧那条用例红；
    - 只改 fixture 不改代码（或反之）⇒ 至少一侧红。

    fixture 由 `_agenttmp/z2/gen_fixtures.py` 生成（2026-11-26 三处归一后重写：
    换行归一 / 显式空白集 / 标记识别器放宽 + `formatOnly`；前身是
    `_agenttmp/ai-audit/_i1_gen_fixtures.py`，它的期望已过期）：
    **改判据时必须重新生成，而且必须两端各跑一遍**（只让一侧绿等于没对齐）。
    """
    fixture = json.loads(
        (Path(__file__).resolve().parents[2] / "frontend/src/utils/citationContract.fixtures.json").read_text(
            encoding="utf-8"
        )
    )
    cases = fixture["cases"]
    assert len(cases) >= 40, "fixture 覆盖面被砍了（至少留 40 个用例：4 个边界 + 换行三态 + 空白两族 + 标记四写法）"
    for case in cases:
        audit = audit_citation(case["answer"], case["total"])
        expect = case["expect"]
        actual = {
            "coverage": round(audit.coverage, 6),
            "sentenceCount": audit.sentence_count,
            "citedSentenceCount": audit.cited_sentence_count,
            "uncitedSentenceCount": audit.uncited_sentence_count,
            "coverageApplicable": audit.coverage_applicable,
            "lowCoverage": audit.low_coverage,
            "formatOnly": audit.format_only,
            "answerGrounded": audit.answer_grounded,
            "invalid": list(audit.invalid_refs),
            "citedCount": audit.cited_count,
            "outOfSourcePresent": audit.out_of_source_present,
            "outOfSourceStripped": audit.out_of_source_stripped,
            "strippedChars": audit.stripped_chars,
            "outOfSourceInvalidRefs": list(audit.out_of_source_invalid_refs),
            "outOfSourceHadInvalidRefs": audit.out_of_source_had_invalid_refs,
        }
        # 分母自洽：`sentence_count == cited + uncited`（分母排除后也必须是这个恒等式）
        assert actual["citedSentenceCount"] + actual["uncitedSentenceCount"] == actual["sentenceCount"], (
            f"fixture `{case['name']}` 的分子/分母不自洽：{actual}"
        )
        assert actual == expect, f"fixture `{case['name']}` 与后端实现不一致：{actual} != {expect}"


def test_quote_length_bounds_match_frontend_contract():
    """★ 引文长度上下限的**差分用例**：后端常量 == 前端 `CITATION_CONTRACT` 的登记值

    B② 只在后端算（前端没有原文可比），所以 TS 侧那两个数字是**登记**而非判据；
    但登记值漂移会让人以为两端还在同一套判据上，所以从后端常量反推。
    """
    assert MIN_QUOTE_CHARS >= 1 and MIN_QUOTE_CHARS < QUOTE_MAX_CHARS
    ts_source = (Path(__file__).resolve().parents[2] / "frontend/src/utils/citationContract.ts").read_text(
        encoding="utf-8"
    )
    match = re.search(r"minQuoteChars:\s*(\d+)", ts_source)
    assert match, "TS 契约里找不到 `minQuoteChars` —— 下限被改名/删掉了"
    assert int(match.group(1)) == MIN_QUOTE_CHARS, f"两端引文下限不一致：{MIN_QUOTE_CHARS} vs {match.group(1)}"
    match = re.search(r"quoteMaxChars:\s*(\d+)", ts_source)
    assert match and int(match.group(1)) == QUOTE_MAX_CHARS, "两端引文上限漂移了"


def test_coverage_threshold_matches_frontend_contract():
    """★ 覆盖率门槛的**差分用例**（2026-11-23 批准的那条跨端承诺）

    `answer_grounded` 现在多了一半「覆盖率 ≥ `MIN_CITED_COVERAGE`」。这个数字是
    **跨端契约**：后端判 false、前端说"不算低覆盖"是同一个 bug 的两面。所以：

    1. 从后端常量反推 TS 文件里的数字，两边**必须相等**；
    2. 数值钉死在 **0.5**（主人 2026-11-23 批准的值 —— 改它是产品语义变更，
       不是顺手调参，必须同时改两处 + 这条用例）；
    3. 两侧文档都必须写明"改它要同时改两处 + 一条差分用例"，
       否则"注释承诺了代码没做的事"会再犯一次（本仓已反复出现）。

    反改法（证明这条不是空转）：

    - 只改后端常量 ⇒ 第 1 条红；
    - 只改 TS 的 `minCitedCoverage` ⇒ 第 1 条红；
    - 删掉任何一侧文档里的"差分用例"承诺 ⇒ 第 3 条红；
    - 把 `answer_grounded` 里的 `not low_coverage` 删掉 ⇒ `TestCoverageGate` 三条红。
    """
    from app.services import citation_contract as mod

    assert MIN_CITED_COVERAGE == 0.5, "0.5 是 2026-11-23 批准的阈值（产品语义）"

    ts_path = Path(__file__).resolve().parents[2] / "frontend/src/utils/citationContract.ts"
    assert ts_path.exists(), f"前端镜像文件不在了：{ts_path}"
    ts_source = ts_path.read_text(encoding="utf-8")
    match = re.search(r"minCitedCoverage:\s*([0-9.]+)", ts_source)
    assert match, "TS 契约里找不到 `minCitedCoverage` —— 前端门槛被改名/删掉了"
    assert float(match.group(1)) == MIN_CITED_COVERAGE, (
        f"两端阈值不一致：backend {MIN_CITED_COVERAGE} vs frontend {match.group(1)}"
    )

    # 两侧文档的承诺（缺一边就等于"改了一处"没人知道）
    for label, doc in (("backend", mod.__doc__ or ""), ("frontend", ts_source)):
        assert "同时改两处" in doc, f"{label} 文档没说清'改两处'"
        assert "差分用例" in doc, f"{label} 文档没提这条差分用例"
        assert "0.5" in doc, f"{label} 文档没写阈值 0.5"


# ---------------------------------------------------------------------------
# 7. 接线：SSE 事件与落库真的带上了新字段（服务层测试证明不了接线）
# ---------------------------------------------------------------------------


def _stream_client():
    from fastapi.testclient import TestClient

    from app.main import app

    # 独立 IP：避免与其它用例共享限流桶（本端点在限流表里）
    return TestClient(app, client=("198.51.100.61", 9531))


def _auth(user_id: str) -> dict:
    from app.services.auth_service import create_access_token

    return {"Authorization": f"Bearer {create_access_token(user_id)}"}


def _patch_stream(monkeypatch, *, chunks, context="[1] 浮充是长期恒压运行方式。"):
    """把检索与 LLM 换成桩（不联网、不花额度）"""
    from app.api import qa_stream as qs

    class _RAG:
        async def retrieve_context(self, *, question, user_id, **_kw):
            return {
                "context": context,
                "sources": [{"note_id": "n1", "note_title": "电池", "chunk_id": "c1", "relevant_text": "浮充"}],
                "provider": "stub",
                "retrieval_status": "full_vector",
            }

    class _LLM:
        async def chat_stream(self, messages, scene="rag_answer_stream"):
            for chunk in chunks:
                yield chunk

    monkeypatch.setattr(qs, "RAGService", _RAG)
    monkeypatch.setattr(qs, "LLMService", _LLM)


def _sse_events(client, user_id: str, question: str = "浮充是什么？"):
    events = []
    with client.stream(
        "POST", "/api/understanding/ask/stream", json={"question": question}, headers=_auth(user_id)
    ) as resp:
        assert resp.status_code == 200, resp.read()
        current = None
        for line in resp.iter_lines():
            if line.startswith("event: "):
                current = line[len("event: ") :]
            elif line.startswith("data: ") and current:
                events.append((current, json.loads(line[len("data: ") :])))
                current = None
    return events


@pytest.mark.asyncio
class TestStreamWiring:
    async def test_meta_splits_grounded_and_sources_carries_verdict(self, test_db, monkeypatch):
        """★ `meta` 只放**发起前已知**的东西；`answer_grounded` 只能出现在流末尾

        答案带 `[1]`：`retrieved_any` 与 `answer_grounded` 都是 true。
        """
        import uuid

        from app.models.user import User

        uid = str(uuid.uuid4())
        async with test_db() as db:
            db.add(User(id=uid, email=f"{uid[:8]}@e.com", username=f"u{uid[:8]}", hashed_password="x", is_active=True))
            await db.commit()
        _patch_stream(monkeypatch, chunks=("浮充是长期恒压运行方式", "[1]。"))

        events = _sse_events(_stream_client(), uid)

        meta = next(payload for name, payload in events if name == "meta")
        assert meta["retrieved_any"] is True
        assert meta["grounded"] is True, "旧字段保留为同值别名（deprecated）"
        assert "answer_grounded" not in meta, "答案还没生成，首事件不可能知道结论 —— 前面放它等于预言"

        sources = next(payload for name, payload in events if name == "sources")
        assert sources["answer_grounded"] is True
        assert sources["citation_audit"]["cited_count"] == 1

        done = next(payload for name, payload in events if name == "done")
        assert done["answer_grounded"] is True
        assert [name for name, _ in events][-1] == "done", "done 必须是最后一个事件"

    async def test_zero_citation_answer_is_reported_and_persisted(self, test_db, monkeypatch):
        """★ 真库 4/10 轮的那种形态：检到了片段、答案一条 `[n]` 都没有

        这条同时钉住两件事：① `answer_grounded` 由**规则**算出（不看模型自述）；
        ② `citation_audit` 真的落库了（不是只发了一条 SSE 就没了）。
        """
        import uuid

        from app.models.user import User
        from app.services import qa_history_service as svc

        uid = str(uuid.uuid4())
        async with test_db() as db:
            db.add(User(id=uid, email=f"{uid[:8]}@e.com", username=f"u{uid[:8]}", hashed_password="x", is_active=True))
            await db.commit()
        _patch_stream(monkeypatch, chunks=("浮充是一种运行方式，", "通常用于长期保持满电。"))

        events = _sse_events(_stream_client(), uid)

        sources = next(payload for name, payload in events if name == "sources")
        assert sources["answer_grounded"] is False
        assert sources["citation_audit"]["cited_count"] == 0
        assert sources["citation_audit"]["invalid_refs"] == []

        async with test_db() as db:
            row = (await db.execute(select(svc.QATurn))).scalars().one()
        assert row.prompt_version == "1", "A1：本轮提示词版本必须落库（此前 12/12 NULL）"
        audit = json.loads(row.citation_audit)
        assert audit["answer_grounded"] is False
        assert audit["source_count"] == 1

    async def test_e2_stripped_section_reaches_sse_and_db(self, test_db, monkeypatch):
        """★ E② 的判定真的走到了 SSE 与落库，且**不洗白越界引用**（C-03 端到端）

        答案 = 合规正文（带 `[1]`）+ 违约收纳段（段内带越界的 `[2]`，本轮只有 1 条来源）⇒
        `out_of_source_stripped=True`，但**落库的正文一个字都没改**（仍是模型原话）。

        ⚠️ 这条用例 2026-11-22 复审时改过一次判据：改造前它断言 `invalid_refs == []`
        （"段里的 [2] 被剥掉了 ⇒ 这里为空"）—— 那句断言**就是** C-03：
        越界引用被剥离洗白。现在断言的是反面：越界编号留在 `invalid_refs` 里，
        `answer_grounded` 因此为 false，而被剥段落里的那个编号单独记在
        `out_of_source_invalid_refs` 里。
        """
        import uuid

        from app.models.user import User
        from app.services import qa_history_service as svc

        uid = str(uuid.uuid4())
        async with test_db() as db:
            db.add(User(id=uid, email=f"{uid[:8]}@e.com", username=f"u{uid[:8]}", hashed_password="x", is_active=True))
            await db.commit()

        section = f"\n\n{prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING}\n锂电池还可用于储能[2]。"
        _patch_stream(monkeypatch, chunks=("浮充是长期恒压运行方式[1]。", section))

        events = _sse_events(_stream_client(), uid)
        sources = next(payload for name, payload in events if name == "sources")
        audit = sources["citation_audit"]
        assert audit["out_of_source_present"] is True
        assert audit["out_of_source_stripped"] is True
        assert audit["stripped_chars"] > 0
        assert audit["invalid_refs"] == [2], "★ 越界编号不许被剥离洗掉（C-03）"
        assert audit["out_of_source_invalid_refs"] == [2], "被剥段落里的越界编号必须单独记账"
        assert audit["out_of_source_had_invalid_refs"] is True
        assert sources["answer_grounded"] is False, "正文有 [1] 但整段答案里有越界编号 ⇒ 不算有依据"

        async with test_db() as db:
            row = (await db.execute(select(svc.QATurn))).scalars().one()
        persisted = json.loads(row.citation_audit)
        assert persisted["out_of_source_stripped"] is True
        assert persisted["invalid_refs"] == [2], "落库的那份审计也不许洗白"
        assert persisted["out_of_source_invalid_refs"] == [2]
        assert persisted["answer_grounded"] is False
        assert prompts.RAG_OUT_OF_SOURCE_SECTION_HEADING in row.answer, "剥离不许改落库正文"

    async def test_quote_check_runs_at_stream_end(self, test_db, monkeypatch):
        """★ B② 的校验函数真的在流末尾被调用（不是"测试里绿、生产里没人用"）

        测试库没有对应笔记 ⇒ 读不到原文 ⇒ 引文走**降级**路径。
        这里要看到的正是"降级被标出来、且计入 `degraded`"，而不是静默算通过。
        """
        import uuid

        from app.models.user import User
        from app.services import qa_history_service as svc

        uid = str(uuid.uuid4())
        async with test_db() as db:
            db.add(User(id=uid, email=f"{uid[:8]}@e.com", username=f"u{uid[:8]}", hashed_password="x", is_active=True))
            await db.commit()
        _patch_stream(
            monkeypatch,
            chunks=(
                "陈述：浮充是长期恒压运行方式。\n",
                "依据：「浮充是长期恒压运行方式」[1]\n",
                "依据编号：[1]",
            ),
        )

        events = _sse_events(_stream_client(), uid)
        audit = next(payload for name, payload in events if name == "sources")["citation_audit"]

        quotes = audit["quotes"]
        assert quotes["total"] == 1, "「依据：「…」[1]」必须被解析出来"
        assert quotes["degraded"] == 1, "读不到原文时必须标降级（测试库里没有这篇笔记）"
        assert quotes["too_long"] == 0
        assert audit["format"]["ok"] is True, "这条答案本身是合规的三段式"

        async with test_db() as db:
            row = (await db.execute(select(svc.QATurn))).scalars().one()
        assert json.loads(row.citation_audit)["quotes"]["total"] == 1

    async def test_degraded_notice_is_injected_into_user_message(self, test_db, monkeypatch):
        """A1 第 3 条：`bm25_only` 时成因**由代码**写进 user 消息（不让模型组织）"""
        import uuid

        from app.api import qa_stream as qs
        from app.models.user import User

        uid = str(uuid.uuid4())
        async with test_db() as db:
            db.add(User(id=uid, email=f"{uid[:8]}@e.com", username=f"u{uid[:8]}", hashed_password="x", is_active=True))
            await db.commit()

        seen = []

        class _RAG:
            async def retrieve_context(self, *, question, user_id, **_kw):
                return {
                    "context": "[1] 浮充是长期恒压运行方式。",
                    "sources": [{"note_id": "n1", "note_title": "电池", "relevant_text": "浮充"}],
                    "provider": "stub",
                    "retrieval_status": "bm25_only",
                }

        class _LLM:
            async def chat_stream(self, messages, scene="rag_answer_stream"):
                seen.append(messages)
                yield "浮充是长期恒压运行方式[1]。"

        monkeypatch.setattr(qs, "RAGService", _RAG)
        monkeypatch.setattr(qs, "LLMService", _LLM)

        _sse_events(_stream_client(), uid)

        user_content = next(m["content"] for m in seen[0] if m["role"] == "user")
        assert prompts.RETRIEVAL_DEGRADED_BLOCK_HEADER in user_content
        assert "向量检索当前不可用（问题编码失败）" in user_content
        # 有据分支必须用共享常量的正文（不是那段"可以结合你自己的知识"）
        system = next(m["content"] for m in seen[0] if m["role"] == "system")
        assert prompts.RAG_ANSWER_HARD_RULES in system
        assert "可以结合你自己的知识" not in system
