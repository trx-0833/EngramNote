"""提示词"逐字节不变"护栏（阶段 4.1 收尾：把提示词搬进 `services/llm/prompts.py`）

## 为什么需要这个文件

搬移提示词这件事的风险**不在功能**，而在**缓存键**：阶段 4.7 的响应缓存以
完整输入（含 messages 的每一个字符）做 sha256。搬移时少一个空格、多一个换行，
所有既有缓存条目就全部失效 —— 而失效的表现是"缓存命中率变成 0"，
不是任何显式报错（附录 AF.10 记过同一类"写得进读不出"的坑）。

因此这里在搬移**之前**算好每个场景真正送给模型的那串 messages 的摘要，
搬移**之后**必须一字不差。它同时也是"以后改提示词要 consciously 更新摘要"
的提醒：改提示词不是不能改，而是不该**顺手**改。

## 摘要怎么算

`sha256(json.dumps(messages, ensure_ascii=False, sort_keys=True))`，
与 `llm_cache_service.cache_key` 的口径一致（同一份输入 → 同一个键）。
"""

import hashlib
import json
from typing import Any, Dict, List, Tuple

import pytest

MESSAGES = [{"role": "user", "content": "什么是浮充？"}]

#: 每个场景"送给模型的完整输入"的摘要 + 当时的**提示词版本**；搬移/改动提示词时
#: 两者一起动。
#:
#: ## 为什么摘要与版本必须成对记录（阶段 4.6 之后）
#:
#: - 只改文本 → 本文件的用例失败（摘要对不上）；
#: - 改了文本、更新了摘要，却忘了升版本 → `test_prompt_version.py` 失败；
#: - 改文本 + 更新摘要 + 升版本 → 全绿，而这正是"有意识地换了一版"。
#:
#: 于是"版本忘了改"不再可能发生 —— 这是手工维护版本号能被接受的前提。
#:
#: ## 这些摘要的来历
#:
#: 在**搬移之前**（2026-09-11，提示词还在 `llm_service.py` 里）由本文件自己算出，
#: 因此它们证明的是"搬移没改一个字符"，而不是"搬移之后看起来一样"。
GOLDEN: Dict[str, Tuple[str, str]] = {
    "summarize_chapter": ("1", "1676683d964a95b30d7d0464fac271d3"),
    "extract_knowledge_points": ("1", "8a4ce09e0ed4c678526818d985386ba5"),
    "generate_questions": ("1", "37d12ca3f8c4325495230a5c339c41c0"),
    "generate_questions_batch": ("1", "1a1fff6eeee63720de192767e9d2e8f3"),
    # A1 收口（2026-11-22）：v2 → v3。正文换成 `prompts.RAG_ANSWER_HARD_RULES`
    # + 非流式格式段，与流式端点**共享同一段硬性规则**（此前两段取向相反：
    # 流式那句"可以结合你自己的知识来回答"就是被判定为"指示模型编造"的原话）。
    # 摘要变化是**有意**的；旧值 6d061482276d7456301fa503ef994bfd（v2）。
    "rag_answer": ("3", "4f96a72e910dcb214f973d1f7e1307d7"),
    # B4（2026-11-22）：`understanding_session` v1 → v2。
    # 正文换成"可检验判据版"：C1 无指代 / C2 删除测试 / C3 standalone_question +
    # answerable / C4 source_text 逐字 / 数量上限公式 min(15, ceil(字数÷300)) 且
    # **取消下限** / 5 条排除清单 / 80–160 字真实样例 / 5 个自检布尔。
    # 摘要变化是**有意**的；旧值 9577b01fc4cfff48f742b8c7ee3af999（v1）。
    #
    # S3（2026-11-24）：`understanding_session` 文本 v2 → 第 3 版，**版本号 "7"**
    # （"3" 被 `rag_answer` 占用，版本号全局唯一 ⇒ 顺延）。
    # 正文加 T1–T4 四条厚度判据 / C2 改成"先补全四类信息再做删除测试" /
    # C3 两条问题（`standalone_questions`）/ C4 出处放宽到 100–200 字 /
    # 样例换成"薄卡 23 字 ✗ vs 厚卡 171 字 ✓"对照 / 排除清单加第 6 条（拆条型）。
    # 摘要变化是**有意**的；v2 的旧值 66bfbb8d7d3bf26d5ae383683e8f0557。
    # 为什么必须改：v2 的卡 p50 只有 81 字，而 hard 门槛是 120 字
    # （实测因果与反注水判据见 `prompts.UNDERSTANDING_SYSTEM_PROMPT` 上方注释表）。
    "understanding_session": ("7", "d0c3b318d86fe7ba188d774deb584567"),
    # B3（2026-11-22）：默认版从 v1 切到 v4（版本号 "6"）⇒ 默认文本变了，
    # 摘要随之更新。v1 的旧摘要 `52bd5b795273d92c2ecbb1c4b7ae5934` 仍可通过
    # `GOLDEN_QUESTION[("1", ...)]` 取到（v1/v2/v3 全部保留可复现）。
    #
    # Z3（2026-11-26）：默认版 v4（"6"）→ v5（"8"）。
    # 改了什么：只换【填不满时怎么办】那段 —— v4 的「少出的部分写进 shortfall 并说明
    #   原因」既没有白名单也没有空数组出口，而 per-call 文本明确禁止复述四类代码事实
    #   （每卡上限 / 卡位用尽 / 本组负责哪几张卡 / 还差几道 hard/medium）。
    #   系统提示词举的例子恰好是 per-call 禁止的那一类 ⇒ 真库 943 条 shortfall 里
    #   381 条（40.4%）在复述代码约束。v5 把那段改成与 per-call 逐字同义。
    # 摘要变化是**有意**的；v4 的旧值 `611537992a451054a4fea52d8f33c8b4`。
    # 为什么必须改：不切默认 = 新文本永远不跑 = 读完库还是老样子（首轮宽、追问窄那条缝
    #   留在**系统提示词**这一侧，追问侧上一轮已对齐）。
    # 旧值仍可复算：`GOLDEN_QUESTION[("6", "zh")]` + `test_default_switch_keeps_the_old_digest_recomputable`。
    "question_session": ("8", "824e7d205c5e9194db72a18dd6aca616"),
    # ⚠️ D4（2026-11-22）：`combined_analysis_session` **已从本表移除**。
    # 它已从 `PROMPT_VERSIONS` 摘除（从未执行过，三重证据见
    # `prompts.COMBINED_ANALYSIS_SYSTEM_PROMPT`），而本表的键必须都在登记表里
    # （`test_prompt_version.py::test_version_is_linked_to_prompt_digest` 直接下标取）。
    # **护栏没有丢**：它的摘要搬到了下面的 `GOLDEN_INTERNAL`，仍然逐字节钉住。
    "generate_extension_knowledge": ("1", "8738f8fa2e79dfa82427505b18855efa"),
    "infer_card_relations": ("1", "5df70018d23f66731140117942b4c4b9"),
    "grade_short_answer": ("1", "cd253a67acaa8b11618001edcabc51b0"),
}


#: 英文提示词**逐字节**摘要（G2：改造前完全裸奔）
#:
#: ## 为什么需要它（实测证据，不是预防性设计）
#:
#: 审计探针 P1 把 `_EN_PROMPTS["rag_answer"]` 整段替换成
#: `"TOTALLY DIFFERENT ENGLISH PROMPT v999"`，`rag_answer` 的摘要
#: **前后一字不变、仍然 PASS** —— 因为 `CASES` 里 11 个调用**都不传 locale**，
#: `_resolve_locale` 回落 `DEFAULT_LOCALE`（中文）⇒ 进摘要的恒为中文文本。
#: 也就是说英文用户的提示词此时**没有任何护栏**。
#:
#: 口径与 `GOLDEN` 完全一致（同一份 `_digest`），只是跑在
#: `llm_context(locale="en")` 里。
GOLDEN_EN: Dict[str, str] = {
    "extract_knowledge_points": "c078cbb876e9384632ef1d1962385b43",
    "generate_extension_knowledge": "e14449a4c4bcca7a9fa59d76c8b4872e",
    "generate_questions": "1d8b3f19a0ec5cab8a531d57ab5862e6",
    "generate_questions_batch": "24a8adcc6dee0d4470a973dd35d1e326",
    "grade_short_answer": "342fdce8a9392d2f03d1c4ed08375052",
    "infer_card_relations": "c696141d4427bb06e46a77f098a83ce3",
    # B3（2026-11-22）：默认版切到 v4（"6"）⇒ 英文默认文本同步变（英文侧也有 v4）。
    # 旧摘要 `20247008b66b0bfe74755b026cd60af1` 属 v1 英文文本。
    # Z3（2026-11-26）：默认版 v4（"6"）→ v5（"8"），英文孪生同步改
    # （`_QUESTION_V5_TAIL_EN` 与中文四类禁止逐条对应）。
    # 摘要变化是**有意**的；v4 的英文旧值 `d1ca6e9d3ea04b4656e746d4a497b7fa`。
    "question_session": "31c850a16c4ef1704eb8137dabeae09d",
    "rag_answer": "e7989cfbe04a210d7aed6049fdec7a8b",
    "summarize_chapter": "553712bf3e9a51f6978cac7d90c6c265",
    # B4：英文侧与中文同形升级（v1 → v2）。旧值 6cf443fb0ecd46088c760dc8ce8f1187。
    # S3：英文侧与中文同形再升（T1–T4 + 薄/厚对照样例）。旧值 d7a24bb80da4df83f9ac44fb4319a3ad。
    "understanding_session": "cbbc1d05ef929f5a02fac6f7f14fe759",
}

#: 出题提示词**逐版**摘要（G2：改造前 v2/v3 也完全裸奔）
#:
#: ## 为什么需要它
#:
#: 审计探针 P2：改 `QUESTION_QUALITY_RULES_ZH` 与 `_QUESTION_TYPE_RULES_ZH`
#: （v2/v3 的正文真的变了）⇒ **零告警**。`GOLDEN` 里与出题有关的只有
#: `question_session` 一项，而它走 `create_question_session()`（无参 ⇒ v1）。
#:
#: 键 = `(版本号, locale)`；`locale=None` 表示中文（与 `GOLDEN` 同一口径）。
#: **带配比**跑，这样"题型规则表"与"质量规则表"改一个字都会红 ——
#: 不带配比时 `_question_type_rules_block` 返回空串，那两张表改了也测不出来。
GOLDEN_QUESTION: Dict[Tuple[str, str], str] = {
    # v1：与 `GOLDEN["question_session"]` / `GOLDEN_EN["question_session"]` 同值
    # （无配比时 v1 忽略配比，两条用例互为交叉验证）
    ("1", "zh"): "52bd5b795273d92c2ecbb1c4b7ae5934",
    ("1", "en"): "20247008b66b0bfe74755b026cd60af1",
    ("4", "zh"): "fbea85190e984e34cecabb35b4a8513b",
    ("4", "en"): "dbe7050eccbe122eefe0d4d57fe0dac4",
    ("5", "zh"): "4bb3dee8425bc9a13aed4d2b2590db97",
    ("5", "en"): "8519450c3cb4c9b092c98e5338cdd671",
    # B2（2026-11-22）：v4 已进代码（草案 2 正稿）。带配比的摘要固化在这里，
    # 于是"题型规则段 / 难度配额段"改一个字都会红 ——
    # v4 的价值全在这几段里（它们把难度从形容词变成阈值），所以更该被钉住。
    # ⚠️ 固化时**不带 `per_card`**：`create_question_session()` 的默认是 None，
    # 而 golden 跑的就是默认路径（带 `per_card` 的文本由 v4 自己的用例断言）。
    ("6", "zh"): "e4db493af7cb61adb629d919e119ab04",
    ("6", "en"): "d0dcacd96b7a5caba90f58f752da4149",
    # Z3（2026-11-26）：v5 文本（版本号 "8"）= v4 正文 + 收窄后的【填不满时怎么办】。
    # 固化它的意义与 v4 相同：那一段是这次修改的**全部内容**，改坏一个词就该红。
    # ⚠️ 与 ("6", …) 成对存在是刻意的：两条摘要的差**只应来自那段尾部** ——
    # 哪天有人"顺手"动了 v4 的正文，("6", …) 会先红，从而把这次切版的可比性保住。
    ("8", "zh"): "4962a68eebb242b43fda833425d19a3e",
    ("8", "en"): "eed58878d4b6cce5e3bbd5683c270ba0",
}

#: 出题摘要用的配比（三种题型 + 三档难度都要出现，才能覆盖规则表）
GOLDEN_QUESTION_TYPES = {"choice": 2, "fill_blank": 1, "short_answer": 1}
GOLDEN_QUESTION_DIFFS = {"easy": 1, "medium": 2, "hard": 1}


#: **未登记的内部工具**的逐字节摘要（D4 · 2026-11-22）
#:
#: ## 为什么单独一张表，而不是留在 `GOLDEN` 里
#:
#: `GOLDEN` 的键必须都能在 `PROMPT_VERSIONS` 里查到（
#: `test_prompt_version.py::test_version_is_linked_to_prompt_digest` 会下标取），
#: 而联合分析已被摘出登记表（从未执行过 + 无前端入口，见
#: `prompts.COMBINED_ANALYSIS_SYSTEM_PROMPT`）。
#:
#: 但"从登记表摘除"**不等于**"可以随手改它的文本"：它仍是可被脚本/内部调用的工具，
#: 文本一变，历史里那些（若存在的）联合分析卡就再也无法复现。所以护栏搬到这里，
#: 只是**不再与版本号绑定** —— 这是 D4 唯一正确的处理方式：
#:
#: - 留在 `GOLDEN` ⇒ 测试要给它一个版本号 ⇒ 报表多一条永远 0 产出的假警报；
#: - 直接删掉 ⇒ 从此没人知道这段文本被改过。
#:
#: 键 = `(提示词名, locale)`，与 `GOLDEN_QUESTION` 同一口径。
GOLDEN_INTERNAL: Dict[Tuple[str, str], str] = {
    ("combined_analysis_session", "zh"): "ec2a3bc20310061950c771c4fc1d0a3d",
    ("combined_analysis_session", "en"): "328adebad6e40eb79e8195635f019689",
}


class _RecordingGateway:
    """记录每次调用收到的 messages，并按场景返回可解析的假响应"""

    def __init__(self):
        self.calls: List[List[Dict[str, str]]] = []

    api_key = "fake-key"
    model = "fake-model"
    base_url = "https://fake.invalid"
    provider = "fake"
    max_retries = 1
    retry_delay = 0.0

    #: 场景 → 假响应（JSON 场景给可解析的最小结构）
    #:
    #: ⚠️ 键是 **scene 名**（不是提示词名）。A4 修掉了三处 scene 撞名，
    #: 这里跟着改：单卡出题 `generate_questions_single`、批量
    #: `generate_questions_batch`、单章节知识点 `extract_knowledge_points`。
    #: 漏一条不会报错，只会让 JSON 解析失败并打一条 WARNING——
    #: 摘要仍然能算出来（摘要只看 messages），所以这类漂移**不会自己暴露**。
    RESPONSES = {
        "summarize_chapter": "本章讲的是浮充。",
        "extract_knowledge": "[]",
        "extract_knowledge_points": "[]",
        "generate_questions": "[]",
        "generate_questions_single": "[]",
        "generate_questions_batch": "[]",
        "rag_answer": "资料中没有找到相关信息。",
        "generate_extension": '{"extensions": []}',
        "infer_relations": '{"relations": []}',
        "grade_short_answer": '{"verdict": "correct", "confidence": 0.9, "reason": "一致"}',
    }

    def _record(self, messages, scene):
        self.calls.append([dict(m) for m in messages])
        return self.RESPONSES.get(scene or "", "OK")

    async def chat(self, messages, temperature=0.7, max_tokens=4096, response_format=None, scene=None) -> str:
        return self._record(messages, scene)

    async def chat_detailed(
        self, messages, temperature=0.7, max_tokens=4096, response_format=None, scene=None
    ) -> Dict[str, Any]:
        return {
            "content": self._record(messages, scene),
            "finish_reason": "stop",
            "truncated": False,
            "usage": {},
        }

    async def chat_stream(self, messages, scene="rag_answer_stream"):
        self._record(messages, scene)
        yield "OK"


def _digest(all_calls: List[Any]) -> str:
    payload = json.dumps(all_calls, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


# ---------------------------------------------------------------------------
# 各场景的调用方式（参数固定，才能得到稳定的摘要）
# ---------------------------------------------------------------------------

BATCH_CARDS = [
    {"title": "浮充", "content": "浮充是蓄电池的一种运行方式。", "card_type": "concept"},
    {"title": "均充", "content": "均充是均衡充电。", "card_type": "concept"},
]

RELATION_CARDS = [
    {"id": "c1", "title": "浮充", "card_type": "concept", "content": "浮充内容"},
    {"id": "c2", "title": "均充", "card_type": "concept", "content": "均充内容"},
]


async def _summarize_chapter(service):
    await service.summarize_chapter("第一章 绪论", "章节正文内容")


async def _extract_knowledge_points(service):
    await service.extract_knowledge_points("第一章 绪论", "章节正文内容")


async def _generate_questions(service):
    await service.generate_questions("浮充", "浮充内容", "concept")


async def _generate_questions_batch(service):
    await service.generate_questions_batch(BATCH_CARDS)


async def _rag_answer(service):
    await service.rag_answer("什么是浮充？", "[1] 浮充是蓄电池的一种运行方式。")


async def _generate_extension_knowledge(service):
    await service.generate_extension_knowledge("浮充", "浮充内容", "关联资料")


async def _infer_card_relations(service):
    await service.infer_card_relations(RELATION_CARDS)


async def _grade_short_answer(service):
    await service.grade_short_answer("什么是浮充？", "一种运行方式", "浮充是一种运行方式")


async def _understanding_session(service):
    return service.create_understanding_session()


async def _question_session(service):
    return service.create_question_session()


async def _combined_analysis_session(service):
    return service.create_combined_analysis_session()


CASES = {
    "summarize_chapter": _summarize_chapter,
    "extract_knowledge_points": _extract_knowledge_points,
    "generate_questions": _generate_questions,
    "generate_questions_batch": _generate_questions_batch,
    "rag_answer": _rag_answer,
    "generate_extension_knowledge": _generate_extension_knowledge,
    "infer_card_relations": _infer_card_relations,
    "grade_short_answer": _grade_short_answer,
    "understanding_session": _understanding_session,
    "question_session": _question_session,
    "combined_analysis_session": _combined_analysis_session,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(GOLDEN))
async def test_prompt_sent_to_model_is_byte_identical(name):
    """★ 每个场景送给模型的输入必须与搬移前**逐字节**相同

    失败时的正确反应不是"更新 GOLDEN 让它变绿"，而是先确认这次改动
    **是否有意**修改了提示词 —— 有意改就同时接受"缓存全部失效"这个代价。

    ⚠️ D4（2026-11-22）：参数化的来源从 `CASES` 改成 `GOLDEN`。
    `CASES` 里还有未登记的内部工具（`combined_analysis_session`），
    它没有版本号、不在 `GOLDEN` 里，由 `test_internal_prompt_is_byte_identical` 单独守。
    """
    from app.services.llm_service import LLMService

    fake = _RecordingGateway()
    service = LLMService(gateway=fake)
    result = await CASES[name](service)

    if result is not None and hasattr(result, "_messages"):
        # 会话类场景：system prompt 就是它携带的第一条消息
        calls = [result._messages]
    else:
        calls = fake.calls

    actual = _digest(calls)
    expected_version, expected = GOLDEN[name]
    if not expected:  # 首次生成（或新增场景）时把实际值打印出来
        pytest.fail(f"{name} 的摘要未记录，请填入 GOLDEN：('1', {actual!r})")
    assert actual == expected, (
        f"{name} 送给模型的输入变了 —— 缓存键会全部失效，"
        f"并且这属于**换了一版提示词**（当前版本 {expected_version}）。"
        f"\n  期望 {expected}\n  实际 {actual}"
        f"\n  有意改动请同时：更新本表摘要 + 升 prompts.PROMPT_VERSIONS 里的版本号"
    )


# ---------------------------------------------------------------------------
# G2 补齐：英文摘要 + 出题逐版摘要（2026-11-22 / A5）
# ---------------------------------------------------------------------------
#
# 原有 11 条只保护**中文**、且出题只保护 v1。审计实测（`01-prompt-registry.md`
# §1.3）：换掉 `_EN_PROMPTS["rag_answer"]` 整段 → PASS；改 v2/v3 的规则表 →
# 零告警。下面两组用例把那两片裸奔区域盖住。
#
# ⚠️ 只增不改：既有 11 条断言一个都没动。


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(GOLDEN_EN))
async def test_english_prompt_is_byte_identical(name):
    """★ 英文提示词送给模型的输入必须逐字节不变（G2）

    失败时的正确反应与中文那条一样：先确认这次改动**是否有意**，
    有意就同时接受"英文缓存全部失效"并升版本号。
    """
    from app.services.llm_accounting_service import llm_context
    from app.services.llm_service import LLMService

    fake = _RecordingGateway()
    service = LLMService(gateway=fake)
    with llm_context(locale="en"):
        result = await CASES[name](service)

    if result is not None and hasattr(result, "_messages"):
        calls = [result._messages]
    else:
        calls = fake.calls

    actual = _digest(calls)
    assert actual == GOLDEN_EN[name], (
        f"{name} 的**英文**输入变了 —— 英文用户拿到的提示词与固化值不一致。"
        f"\n  期望 {GOLDEN_EN[name]}\n  实际 {actual}"
        f"\n  审计实测过这个洞：改造前把 `_EN_PROMPTS['{name}']` 整段替换成别的文本，"
        f"中文摘要一字不变、测试仍然 PASS（因为 11 个用例都不传 locale）。"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["1", "4", "5", "6", "8"])
@pytest.mark.parametrize("locale", ["zh", "en"])
async def test_question_prompt_each_version_is_byte_identical(version, locale):
    """★ 出题提示词**每一版**（1 / 4 / 5）× 每种语言都必须逐字节不变（G2）

    ## 为什么必须逐版固化

    审计探针 P2 实测：改 `QUESTION_QUALITY_RULES_ZH` 与 `_QUESTION_TYPE_RULES_ZH`
    （v2/v3 的正文真的变了）⇒ **零告警**。因为 `GOLDEN` 里出题只有
    `question_session` 一项，而它走 `create_question_session()`（无参 ⇒ v1）。
    A3′ 的对照实验正是要在这三版之间比，谁改坏了都不会有人发现。

    ## 为什么带配比

    不带配比时"题型/难度规则段"整个不出现（`_question_type_rules_block`
    返回空串）⇒ 那两张规则表改了也测不出来。
    """
    from app.services.llm_accounting_service import llm_context
    from app.services.llm_service import LLMService

    fake = _RecordingGateway()
    service = LLMService(gateway=fake)
    with llm_context(locale=None if locale == "zh" else locale):
        session = service.create_question_session(
            question_types=GOLDEN_QUESTION_TYPES,
            difficulty_mix=GOLDEN_QUESTION_DIFFS,
            prompt_version=version,
        )

    actual = _digest([session._messages])
    expected = GOLDEN_QUESTION[(version, locale)]
    assert actual == expected, (
        f"出题提示词 version={version!r} locale={locale!r} 的输入变了。"
        f"\n  期望 {expected}\n  实际 {actual}"
        f"\n  有意改动请同时：更新 GOLDEN_QUESTION + 升对应版本的键"
        f'（v2 → "4"、v3 → "5"，见 prompts.QUESTION_PROMPT_BUILDERS 的说明）'
    )


def test_golden_covers_every_question_builder_version():
    """★ 新增一版出题文本却忘了固化摘要 ⇒ 红

    这条盯的是"G2 的洞重新长出来"：`QUESTION_PROMPT_BUILDERS` 多一个键，
    而 `GOLDEN_QUESTION` 没有对应的条目时，那一版就是裸奔的。
    """
    from app.services.llm.prompts import QUESTION_PROMPT_BUILDERS

    recorded = {version for version, _locale in GOLDEN_QUESTION}
    assert set(QUESTION_PROMPT_BUILDERS) <= recorded, (
        f"这些出题版本没有摘要固化: {sorted(set(QUESTION_PROMPT_BUILDERS) - recorded)}"
        " —— 它们的文本改坏了不会有任何告警"
    )


def test_golden_en_covers_every_prompt_case():
    """★ 英文摘要必须覆盖全部场景（少一个就是那片区域裸奔）

    D4 起"场景集合"比的是 `GOLDEN`（已登记的那批）。`GOLDEN_INTERNAL`
    （未登记的内部工具）由 `test_internal_prompt_is_byte_identical` 单独守，
    两边**不混** —— 混在一起会让"未登记"这件事又悄悄变成"已登记"。
    """
    assert set(GOLDEN_EN) == set(GOLDEN), (
        f"英文摘要与中文摘要的场景集合不一致："
        f"缺 {sorted(set(GOLDEN) - set(GOLDEN_EN))}，"
        f"多 {sorted(set(GOLDEN_EN) - set(GOLDEN))}"
    )


# ---------------------------------------------------------------------------
# D4（2026-11-22）：未登记内部工具的逐字节护栏
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("name,locale", sorted(GOLDEN_INTERNAL))
async def test_internal_prompt_is_byte_identical(name, locale):
    """★ 未登记的内部工具（联合分析）文本也不许随手改

    ## 为什么要单独一条（而不是干脆不测）

    `combined_analysis_session` 已从 `PROMPT_VERSIONS` 摘除（从未执行过，
    见 `prompts.COMBINED_ANALYSIS_SYSTEM_PROMPT`），但它的**代码还在**：
    端点保留、服务保留、`system_prompt_for()` 仍能取到。摘掉登记不等于
    可以把文本改成任意形状 —— 那样"复活"时就再也对不上历史。

    ## 同时守两件事

    1. 文本逐字节不变（与 `GOLDEN` 同口径）；
    2. 它**确实不在** `PROMPT_VERSIONS` 里。第 2 条是防回退：哪天有人
       "顺手把它补登记回去"，报表就会重新出现那条永远 0 产出的假警报。
    """
    from app.services.llm.prompts import PROMPT_VERSIONS
    from app.services.llm_accounting_service import llm_context
    from app.services.llm_service import LLMService

    assert name not in PROMPT_VERSIONS, (
        f"{name} 又回到了 PROMPT_VERSIONS —— 它是未登记的内部工具，"
        f"重新登记会让报表多一条「已登记但永远 0 产出」的假警报（D4）"
    )

    fake = _RecordingGateway()
    service = LLMService(gateway=fake)
    with llm_context(locale=None if locale == "zh" else locale):
        session = await CASES[name](service)

    actual = _digest([session._messages])
    expected = GOLDEN_INTERNAL[(name, locale)]
    assert actual == expected, (
        f"{name}（未登记内部工具）的输入变了。\n  期望 {expected}\n  实际 {actual}"
        f"\n  它不在登记表里 ⇒ 没有版本号可升，改文本前请先想清楚"
        f"复活后如何与历史对照（见 prompts.COMBINED_ANALYSIS_SYSTEM_PROMPT）。"
    )


# ---------------------------------------------------------------------------
# Z3（2026-11-26）：切默认版时"旧哈希 ≠ 新哈希，且旧哈希可复算"
# ---------------------------------------------------------------------------
#
# 需求原话：「golden 两侧都更新，并断言"旧哈希 ≠ 新哈希、且旧哈希可从旧修订复算"」。
#
# 为什么这两条必须**同时**成立：
# - 只有"≠" ⇒ 谁都能把期望值改成实际值交差，看不出是否真的换了一版；
# - 只有"可复算" ⇒ 说明不了默认版到底切没切（也可能是"改了文本却没切默认"）。
# 两条一起，才既证明"默认确实换了文本"，又证明"旧版没被顺手改坏"。

#: 默认版切换前（v4 / `"6"`）固化的摘要 —— 从 `GOLDEN`/`GOLDEN_EN` 的历史值搬来，
#: 硬编码在这里是刻意的：**它就是"旧值"本身**，不能被任何"顺手更新"带走。
QUESTION_SESSION_V4_DIGEST = {
    "zh": "611537992a451054a4fea52d8f33c8b4",
    "en": "d1ca6e9d3ea04b4656e746d4a497b7fa",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("locale", ["zh", "en"])
async def test_default_switch_changed_the_digest_and_the_old_one_still_recomputes(locale):
    """★ 默认版 `"6"` → `"8"`：新摘要 ≠ 旧摘要，**且**旧摘要仍能从 v4 复算出来

    这条同时钉住三件事：
    1. 默认路径的输入确实变了（否则这次改造是死代码 —— 首轮提示词没动）；
    2. 旧摘要不是被"顺手改成新值"的：它可以从 `question_session_prompt(version="6")`
       逐字节复算（v4 文本没被改坏，存量 `prompt_version="6"` 的行仍可回算）；
    3. 差异只来自尾部那一段 ⇒ 两版正文可比（切版的依据）。
    """
    from app.services.llm.prompts import DEFAULT_QUESTION_PROMPT_VERSION
    from app.services.llm_accounting_service import llm_context
    from app.services.llm_service import LLMService

    fake = _RecordingGateway()
    service = LLMService(gateway=fake)
    with llm_context(locale=None if locale == "zh" else locale):
        default_session = service.create_question_session()
        v4_session = service.create_question_session(prompt_version="6")

    default_digest = _digest([default_session._messages])
    v4_digest = _digest([v4_session._messages])

    assert DEFAULT_QUESTION_PROMPT_VERSION == "8", (
        f"默认版是 {DEFAULT_QUESTION_PROMPT_VERSION} —— 这次改造的全部内容在默认路径上，"
        "默认不回 8 就等于没修（首轮系统提示词仍是「少出的部分写进 shortfall 并说明原因」）"
    )
    assert default_digest != QUESTION_SESSION_V4_DIGEST[locale], (
        "默认路径的输入与切版前**一字不差** —— 那说明默认没切（新文本只是躺在 builders 里）"
    )
    assert v4_digest == QUESTION_SESSION_V4_DIGEST[locale], (
        f'v4（版本 "6"）的输入变了：期望 {QUESTION_SESSION_V4_DIGEST[locale]}，实际 {v4_digest}\n'
        "  存量 `quiz_items.prompt_version='6'` 的行要靠它回算当时那版文本 —— "
        "改 v4 正文会同时废掉「切版前后可比」这件事"
    )
    # 与另一张表交叉验证：默认路径就是 `"8"` 那条摘要（两张表不许各说一套）
    expected_new = GOLDEN["question_session"][1] if locale == "zh" else GOLDEN_EN["question_session"]
    assert default_digest == expected_new, f"默认路径的摘要与固化表不一致：期望 {expected_new}，实际 {default_digest}"
