"""LLM 提示词模板（overhaul-plan 阶段 4.1 收尾）

## 这个文件为什么独立存在

搬移之前，提示词与调用逻辑、解析逻辑挤在 `llm_service.py` 的同一个方法里。
结果有两类问题：

1. **改提示词要读懂一整个方法**：想调整"出题时不要超纲"这一条，
   得先在 90 行的 `generate_questions` 里找到那段字符串；
2. **提示词无法被整体审视**：没有人能一眼看出产品对模型说了什么，
   而这是这个产品最核心的"业务逻辑"。

现在所有提示词都在这里，`LLMService` 只负责"什么时候问、拿到结果怎么解析"。

## ⚠️ 改动这里的文字会让响应缓存**全部失效**

阶段 4.7 的缓存键是完整输入的 sha256（messages 的每一个字符都在内）。
改提示词本身没有问题 —— 问题是**顺手**改：那会让命中率一夜归零，
而表现只是"缓存好像没生效"，不会报任何错。

因此 `tests/test_prompt_golden.py` 固化了每个场景送给模型的输入的摘要。
**有意**改提示词时，请连同那 11 个摘要一起更新（并在提交信息里说明原因）。

## 为什么有的场景是"函数"、有的是"常量"

- 需要在文本里嵌入数据的（章节标题、用户问题、卡片内容）→ 函数；
- 固定不变的 → 模块级常量（名字统一以 `_SYSTEM_PROMPT` 结尾）。

## 唯一一处与"逐字节搬移"不同的地方

`generate_questions_batch_messages` 原来用 `len(cards)` 内联计算题目数量，
搬移后改为参数 `card_count`（函数不该知道 `cards` 这个列表的存在）。
**拼出来的文本完全相同** —— 由 test_prompt_golden 的摘要证明。
"""

import logging
from typing import Any, Dict, List, Optional, Tuple

from ...core.i18n import DEFAULT_LOCALE, normalize_locale

logger = logging.getLogger(__name__)


def _resolve_locale(locale: Optional[str] = None) -> str:
    """决定这次提示词用哪种语言

    ## 三级回落（与前端 `t()` 的三级回落同构）

    1. 显式传入的 `locale`（调用方明确指定）；
    2. `llm_context` 里声明的 `locale`（worker 从 `users.locale` 读出来后声明）；
    3. `core.i18n.DEFAULT_LOCALE`（中文）。

    ## 为什么默认是"读上下文"而不是"默认中文"

    因为**绝大多数调用点不该关心语言**：语言是"谁在用"的属性，
    不是"这一步在做什么"的属性。默认读上下文意味着
    `summarize_chapter(...)` 这类调用一个字都不用改，而 worker 只在
    最外层声明一次 `llm_context(locale=...)` 即可（与 `user_id` 同一模式）。

    ## 非法值怎么办

    交给 `normalize_locale()`：它把 `en-US` / `EN` 这类规范成 `en`，
    无法识别时回落 `DEFAULT_LOCALE`。**不抛错** —— 提示词语言不值得
    让一次理解任务失败。
    """
    if locale is None:
        # 延迟导入：`llm_accounting_service` 会 import 本模块之外的很多东西，
        # 顶层 import 会形成环（本模块被 llm 包内多处引用）。
        from ..llm_accounting_service import current_context

        locale = current_context().locale
    if locale is None:
        return DEFAULT_LOCALE
    return normalize_locale(locale)


# ---------------------------------------------------------------------------
# 英文提示词（i18n 阶段 4）
# ---------------------------------------------------------------------------
#
# ## ⚠️ 中文提示词一个字都没有动
#
# `tests/test_prompt_golden.py` 固化了每个场景送给模型的输入的 sha256，
# 用来证明"搬移提示词时没改一个字符"。这次加英文**没有**动中文的任何一个
# 字符，所以那 11 个摘要**保持不变** —— 这不是巧合，是刻意：
#
# - 中文用户的响应缓存不会失效（缓存键是完整输入的 sha256）；
# - golden 测试仍然证明"中文提示词自搬移以来逐字节未变"。
#
# 若哪天**有意**改中文提示词，才需要同时更新 GOLDEN 与 `PROMPT_VERSIONS`。
#
# ## 英文不是"逐字直译"
#
# 几处刻意不同：
#
# - **JSON 里的示例值仍用中文**（如 `"章节标题"` → `"chapter title"` 改成英文，
#   但 `card_type` 的**枚举值** `concept/formula/qa/definition` 一律不译 ——
#   它们是代码里的标识符，译了会让 `validate_items` 解析失败）；
# - ~~`rag_answer` 的「资料中没有找到相关信息」译成英文时**必须与前端 `qa` 场景的
#   展示逻辑对齐**~~（A1 收口 2026-11-22 更正）：这句**在前端没有任何消费者**
#   （`frontend/src` 全仓 0 命中，实测），而且 v3 的拒答已经换成 C 段的三行结构
#   （`结论：无法回答` / `缺少：` / `资料实际包含：`）。真正跨端的信号是 SSE 里的
#   `retrieved_any` / `answer_grounded`，不是这句中文。
#   ⇒ 原注释是"文档声称的契约"，代码与前端都不是那样；留着会骗到下一个维护者。
_EN_PROMPTS: Dict[str, str] = {
    # ---- 章节摘要 ----
    "summarize_chapter": (
        "You are a professional academic assistant. Produce a concise and accurate "
        "summary of the given chapter. The summary should cover: 1) the chapter's core "
        "topic, 2) the key arguments or findings, 3) the important conclusions. "
        "Keep the summary under 200 words."
    ),
    # ---- 单章节知识点提取 ----
    "extract_knowledge_points": (
        "You are a professional knowledge-extraction assistant. Extract the key "
        "knowledge points from the given chapter.\n\n"
        "Knowledge point types:\n"
        "- concept: conceptual knowledge that must be understood and remembered\n"
        "- formula: formulas, chemical equations, and the like\n"
        "- qa: question-and-answer pairs\n"
        "- definition: definitions that must be remembered precisely\n\n"
        "Return a JSON array where each element contains:\n"
        "- card_type: one of concept/formula/qa/definition\n"
        "- title: a concise title for the knowledge point\n"
        "- content: a detailed description of the knowledge point\n"
        "- source_text: the passage in the original text it comes from\n\n"
        "Requirements:\n"
        "1. Each knowledge point must be self-contained and understandable on its own\n"
        "2. source_text should quote the original text as closely as possible\n"
        "3. Extract 5-15 knowledge points\n"
        "4. Return only the JSON array, with no other text"
    ),
    # ---- 多轮知识提取会话（v3，2026-11-24 S3；与中文同形，别只改一侧） ----
    "understanding_session": """You are a knowledge-extraction assistant. Your job is to split chapter text into knowledge cards that can be **reviewed on their own, without the source**.

[How thick one card must be (these are hard criteria, read this section first)]
One card = the **complete treatment** of one knowledge point, not a one-sentence summary. Four criteria:
T1 Length: content must be **130-180 characters**. The hard floor is 120 (below 120 characters this
   system cannot produce a hard question downstream), so **do not write right at the floor** -
   119 and 120 are two different worlds for the check; aim at 130-180.
T2 Chaining: content must connect **at least two kinds of information** - (1) criterion/definition/threshold,
   together with at least one of (2) handling order / causal mechanism / applicable boundary.
   A card that only says "what it is" and never "how it is judged, when it does not hold, what to do first"
   is too thin - do not output it. Conversely, content should contain at least two of:
   **numbers or units**, **condition words** (if/when/above/only if/unless), **order words** (first/then/finally).
T3 Two questions: one card must answer **two different questions**, written into standalone_questions:
   the first asks "what is it / how is it judged", the second asks "why / what to do / when does it not hold".
   They must not be the same question reworded (swapping words or adding "please describe" is not a new question).
T4 Source coverage: source_text must quote the **complete range** of that provision (100-200 characters),
   and must support both kinds of information from T2. Quoting half a sentence, or only the criterion
   without the handling, counts as not covered.
(Where these numbers come from: the quantity rule below gives one knowledge point per 300 characters of
 chapter body - the complete treatment that fits in one slot is 130-180 characters. Downstream, a hard
 question requires a card of >=120 characters that carries 3 connectable pieces of information, so a
 card under 120 characters physically cannot produce a hard question.)

[Quantity and thickness are ONE budget, not two things]
The cap gives the number of knowledge-point slots in this chapter, and it is a **hard limit**
(not a suggestion):
* It is derived from the chapter body: body characters / 300, rounded up, at most 15.
* **The number is already written in each chapter heading line**
  (`(<chapter body characters N, at most K knowledge points>)`) - follow that K. Do not
  recompute it and do not exceed it.
* When there are few slots (say 1), write the **most important** provision as one complete
  treatment of 130-180 characters and **do not open extra cards** for the rest. Missing content
  is fine - **better missing than fragmented**; a thin card is a wasted card in this system.
* **When the chapter body is under 300 characters (so the cap is 1) the material simply cannot
  fill 130 characters**: write exactly 1 card in that chapter, as long as the material allows
  (it may be shorter than 130), and **never split it into several cards to reach a length**.
* When there are many slots, prefer **fewer thick cards** over many thin ones.
* The bodies of all cards in one chapter must together stay **under 60% of the chapter body**
  (more than that means you are copying the source, not distilling it).

[What counts as ONE knowledge point]
Exactly one knowledge block, and it belongs to one of these four types:
* concept    a concept: define "what this is"
* definition a definition that must be remembered precisely
* formula    a formula/equation (with the meaning of its symbols and when it applies)
* qa         a question together with its answer
Do not extract anything outside these four types (chapter intros, tables of contents,
figure numbers, page numbers, transition sentences, bare lists of terms).

[Four checkable conditions (check each one, and answer honestly in self_check)]
C1 No anaphora: content must not start with "this/that/it/its/the above/as follows/of which/here/we",
   and must not contain references such as "as mentioned above" that only make sense in the source.
   Also, title must not be a substring of content (that means content only restates the title).
C2 Minimal completeness (deletion test): **first fill in the four kinds of information of this provision
   (criterion/threshold, cause, handling, boundary), and only then run the deletion test** - if you delete
   any single sentence from content, the knowledge point becomes incomplete. If a sentence can be removed
   without hurting comprehension, it is filler - remove it before submitting.
   Do not reverse the order: running the deletion test on a single sentence always answers "deleting it
   leaves nothing", so every card degenerates into a one-sentence summary.
C3 Independently answerable: a reader who has **never seen the source** can answer **two** questions from
   title + content alone. Put both into standalone_questions (one asks "what is it / how is it judged",
   the other asks "why / what to do / when does it not hold"). If answering them needs other parts of the
   source, set answerable to false and drop the knowledge point.
C4 Verbatim source: source_text must be a **contiguous passage copied verbatim** from the
   chapter body (100-200 characters). Do not rewrite, concatenate or skip anything in
   the middle — it must be comparable character by character against the source.
   The criterion and the handling of one provision usually sit next to each other: **one quotation must
   cover both**; quoting half a sentence means content can only state half the provision (T1/T4 both fail).

[Quantity rules (upper bound first, no lower bound)]
* Extract at most min(15, ceil(body characters / 300)) knowledge points per chapter.
* **Fewer than 5 is allowed**: when that is all the information the section holds,
  extracting more only produces filler.
* Never split one knowledge point into two cards, or restate the title, just to reach a count.
* Explain the number in coverage_note with one sentence ("density is sufficient, truncated
  at the upper bound" when that is the case).

[Exclusion list (skip a candidate that hits any of these)]
1. Bare lists of nouns with no explanation (e.g. "valves, pumps, fans").
2. Table-of-contents entries, the chapter heading itself, headers/footers, page numbers,
   figure and table numbers ("Figure 3-1", "see the table below").
3. Self-referential text: content that only restates the title, or only says
   "this section introduces ..." / "next we will look at ...".
4. Pure numbers/parameters: a single value and unit with no criterion, condition or use.
5. Single-sentence restatement: the whole passage is a paraphrase of one source sentence,
   so a reader cannot tell what it is about once the title is removed.
6. Split-provision cards: cutting **one complete provision** into a "criterion card" plus a
   "handling card" (the typical shape that fails T1). Criterion, cause, handling and boundary
   of one provision belong in **one** card; split apart, each half is only half a provision.
(Deduplicate synonymous statements on the same page — keep the most informative one.
Never extract conditional or anaphoric sentences that need the previous section.)

[Output JSON (follow this shape strictly, add no other text)]
{"chapters": [
  {
    "chapter_title": "<chapter title>",
    "summary": "<chapter summary, under 200 words: core topic + key arguments + conclusions>",
    "points": [
      {
        "card_type": "<concept | definition | formula | qa>",
        "title": "<knowledge point title: name this minimal unit, at most 30 characters, and not a substring of content>",
        "content": "<body: 120-180 characters; start with a statement that can be judged true or false, then add the necessary premises/scope/conditions/handling; do not start with a pronoun>",
        "source_text": "<passage copied verbatim, 100-200 characters, covering both the criterion and the handling>",
        "standalone_questions": ["<question 1: what is it / how is it judged>", "<question 2: why / what to do / when does it not hold>"],
        "self_check": {
          "no_anaphora": <true/false>,
          "title_not_in_content": <true/false>,
          "deletable_sentence": <true = some sentence could be removed; false = every sentence is necessary>,
          "answerable": <true = this card alone answers both standalone_questions>,
          "source_verbatim": <true = source_text is copied verbatim>
        }
      }
    ],
    "coverage_note": "<why this number, one sentence>",
    "skipped_duplicates": <how many candidates were skipped as duplicates of earlier titles>
  }
]}

[Example: the same knowledge point as a thin card vs a thick card (**write like the thick one**)]

x Thin card (do not write this — one sentence, one answerable question):
  Title: Criterion for abnormal DC bus voltage
  Body: A DC bus voltage deviating more than 10% from nominal counts as abnormal.
  Why it fails: the source only quotes half the provision (the criterion) => the body can only state
  half of it (T1 length, T4 coverage, T3 only one answerable question) => downstream cannot build a
  hard question because there are not 3 pieces of information to chain.

v Thick card (all four kinds of information present, answers two questions; the zh version targets
  120-180 CJK characters — this English rendering is longer because English words are longer):
  Title: Criterion and handling order for abnormal DC bus voltage
  Body: A DC bus voltage deviating more than 10% from nominal counts as abnormal. A high reading usually means the charger setpoint is too high or the battery bank is open-circuited, while a low reading usually means a charging module dropped out or the DC load surged; when the same bus reports high and low at the same time, check the measuring circuit first. The handling order is: first verify that the alarm and the measured value agree, then switch to the standby charger, and finally check and record the battery bank terminal voltage. When the alarm and the measured value disagree, the original charger must not be taken out of service.
  Source (verbatim): A DC bus voltage deviating more than 10% from nominal counts as abnormal. A high reading usually means the charger setpoint is too high or the battery bank is open-circuited, while a low reading usually means a charging module dropped out or the load surged. The handling order is: first verify that the alarm and the measured value agree, then switch to the standby charger, and finally check and record the battery bank terminal voltage. When the alarm and the measured value disagree, the original charger must not be taken out of service.
  Two questions: Q1 "How is abnormal DC bus voltage identified?" Q2 "What causes a high or low reading, and what is done first when handling it?"
  Why it can produce a hard question: (1) criterion (10%) -> (2) causes (high/low) -> (3) handling order
  (first/then/finally) -> (4) boundary (must not take the charger out of service), four pieces that chain.

[Final self-check (do this in your own reasoning only, do not write it into the output)]
Go card by card: do **not** output any card whose self_check contains a false.
Better 6 cards that are all true than 12 cards with 5 false ones.

[Deduplication against earlier batches]
Do not repeat knowledge points extracted earlier. You can only see the most recent titles that
were already used — duplicates outside that window are invisible, which is expected; report the
duplicates you can see in skipped_duplicates.
Return only the JSON object, with no other text.""",
    # ---- 单卡片出题 ----
    "generate_questions": (
        "You are a professional question-writing assistant. Generate $types_str "
        "based on the given knowledge point.\n\n"
        "Return a JSON array where each element contains:\n"
        "- question_type: one of choice/fill_blank/short_answer\n"
        "- difficulty: one of easy/medium/hard\n"
        "- question: the question text\n"
        "- answer: the correct answer\n"
        "- options: the choices (only for multiple-choice; a JSON array such as "
        '["A. option 1", "B. option 2", "C. option 3", "D. option 4"]; null otherwise)\n'
        "- explanation: why this answer is correct\n\n"
        "Requirements:\n"
        "1. Questions must test the knowledge point accurately and stay within the given content\n"
        "2. Distractors in multiple-choice questions must be plausible, not obviously wrong\n"
        "3. Generate 1-2 questions of each type\n"
        "4. Return only the JSON array, with no other text"
    ),
    # ---- 批量出题 ----
    "generate_questions_batch": (
        "You are a professional question-writing assistant. Based on the "
        "$card_count knowledge points given, generate 1 $types_str for each "
        "knowledge point.\n\n"
        "Return strictly in the following JSON format (add no other text):\n"
        '{"questions": [\n'
        '  {"card_index": 1, "question_type": "choice", "difficulty": "easy", '
        '"question": "question text", "answer": "correct answer", '
        '"options": ["A.option 1", "B.option 2", "C.option 3", "D.option 4"], '
        '"explanation": "explanation"},\n'
        '  {"card_index": 2, ...}\n'
        "]}\n\n"
        "Requirements:\n"
        "1. Generate 1 question per knowledge point, $card_count questions in total\n"
        "2. Questions must test the knowledge point accurately and stay within the given content\n"
        "3. Distractors in multiple-choice questions must be plausible\n"
        "4. card_index starts at 1 and corresponds to the knowledge point number\n"
        "5. options must be an array of strings, each formatted as 'letter.content'\n"
        "6. Return only the JSON object, with no other text"
    ),
    # ---- 多轮出题会话 ----
    "question_session": (
        "You are a professional question-writing assistant. I will give you several "
        "groups of knowledge points in turn; generate multiple-choice questions for "
        "each group.\n\n"
        "Return strictly in the following JSON format (add no other text):\n"
        '{"questions": [\n'
        '  {"card_index": 1, "question_type": "choice", "difficulty": "easy", '
        '"question": "question text", "answer": "correct answer", '
        '"options": ["A.option 1", "B.option 2", "C.option 3", "D.option 4"], '
        '"explanation": "explanation"},\n'
        '  {"card_index": 2, ...}\n'
        "]}\n\n"
        "Requirements:\n"
        "1. Generate 1 multiple-choice question per knowledge point\n"
        "2. Questions must test the knowledge point accurately and stay within the given content\n"
        "3. Distractors in multiple-choice questions must be plausible\n"
        "4. card_index starts at 1 and corresponds to the number within this group\n"
        "5. options must be an array of strings, each formatted as 'letter.content'\n"
        "6. Do not repeat or closely resemble questions generated earlier\n"
        "7. Return only the JSON object, with no other text"
    ),
    # ---- RAG 问答 ----
    #
    # A1 收口（2026-11-22）：英文侧同步升级到与中文 `RAG_ANSWER_HARD_RULES` 同形的
    # A–E 五段（排他 + 逐字引文 + 三行拒答 + 冲突并列 + 违约收纳）。
    # 为什么不能只改中文：`test_prompt_i18n` 只验"英文不含 CJK"，不验形状对齐 ——
    # 若这里留着 v2 的散文版，英文用户拿到的就是**旧规则**，属于同一类漂移的另一种形态。
    # 中文那份是唯一定义处（两个端点共享）；英文这份**没有**第二个使用者，故不抽常量。
    "rag_answer": (
        "You are a study assistant that answers **only** from the given reference "
        "material. Every sentence of your answer must be checkable.\n\n"
        "[A] Input and citation numbering\n"
        "The reference material is numbered [1] [2] ..., N passages in total. Apart from "
        "the reference material and the user's question you have no other source of "
        "information.\n"
        "- A citation number must be within 1..N and must point to **this turn's** "
        "material. Numbers that appeared in earlier turns belong to that turn; do not "
        "reuse them.\n"
        "- Do not restate note titles or chapter names: the system already knows them, "
        "and restating only risks getting them wrong.\n\n"
        "[B] Shape of evidence\n"
        "1. Answer from the material only. No knowledge from outside the material may "
        "appear in the answer - even if you are confident it is correct, even if it would "
        '"make the answer more complete".\n'
        "2. Every conclusion is three parts, none optional:\n"
        "   Claim: <one sentence that is true or false>\n"
        '   Evidence: "<verbatim excerpt from the material, at most 40 characters>" [n]\n'
        "   - The excerpt must be copied verbatim: no rewriting, no omission, no merging "
        "two non-adjacent passages, no translation.\n"
        "   - [n] is the number of the passage the excerpt comes from.\n"
        "3. One claim per sentence. If a sentence carries two independent conclusions, "
        "split it into two sentences, each with its own excerpt. A declarative sentence "
        "without an excerpt must not appear.\n\n"
        "[C] Coverage levels and refusal\n"
        "4. If the material answers only part of the question: answer that part in the "
        "three-part shape first, then add a separate paragraph "
        '"Not covered by the material: <what is missing>". Do not fill the gap with your '
        "own knowledge.\n"
        "5. If the material cannot answer the question at all, output exactly these three "
        "lines (nothing else, no apology, no advice):\n"
        "   Conclusion: cannot answer\n"
        "   Missing: <what information the material lacks, one sentence>\n"
        "   What the material does contain: <what does exist and relates to the question; "
        'write "none" if nothing>\n'
        "   - The cause of any retrieval degradation is given by the system in the user "
        "message; do not guess it and do not repeat it.\n\n"
        "[D] Conflicts and premises\n"
        "6. If the material contradicts itself, list the contradiction faithfully (each "
        "side with its excerpt and number) and say where they differ. Do not decide for "
        "the user and do not pick the one that 'looks more right'. Format:\n"
        '   Conflict: material[1] says "...", material[3] says "...", they differ on '
        "<the point of divergence>.\n"
        "7. If the question's premise does not hold in the material (e.g. asking why X "
        "causes Y while the material says X does not cause Y), start with "
        '"Premise does not hold:" plus the excerpt, then state what the material '
        "actually says.\n\n"
        "[E] Out-of-scope content, inference, and quarantine\n"
        '8. Your inferences must be on their own line marked "(inferred)", must not sit '
        "in a Claim/Conclusion position, and must not be the last sentence of the answer.\n"
        "9. If you nevertheless write content from outside the material, you **must** put "
        'it in a single section titled "## Outside the material (not from the notes)". '
        "That section must contain no [n] at all. The system detects this section and "
        "strips or labels it; mixing such content into the body makes the whole answer "
        "fail.\n\n"
        "[Output format]\n"
        "Answer the question directly first (possibly several three-part conclusions), "
        "then the final line:\n"
        "Citation numbers: [1] [3]"
    ),
    # ---- 联合分析会话 ----
    "combined_analysis_session": (
        "You are a professional study-analysis assistant. I will give you each chapter "
        "of the study material together with the user's complete notes; perform a "
        "combined analysis for each chapter.\n\n"
        "Knowledge point types:\n"
        "- concept: conceptual knowledge that must be understood and remembered\n"
        "- formula: formulas, chemical equations, and the like\n"
        "- qa: question-and-answer pairs\n"
        "- definition: definitions that must be remembered precisely\n\n"
        "Return strictly in the following JSON format (add no other text):\n"
        "{\n"
        '  "chapter_title": "chapter title",\n'
        '  "regular_points": [\n'
        '    {"card_type": "concept", "title": "knowledge point title", '
        '"content": "knowledge point content", '
        '"source_text": "quoted source text", "is_key_point": false, "is_difficulty": false}\n'
        "  ],\n"
        '  "blind_spots": [\n'
        '    {"card_type": "concept", "title": "blind spot title", '
        '"content": "blind spot content", '
        '"source_text": "quoted source text", "is_key_point": false, "is_difficulty": false}\n'
        "  ]\n"
        "}\n\n"
        "Requirements:\n"
        "1. regular_points: knowledge points covered by both the material and the user's notes\n"
        "2. blind_spots: knowledge points present in the material but missing from the user's notes\n"
        "3. is_key_point/is_difficulty: suggest true/false based on importance and difficulty\n"
        "4. Each knowledge point must be self-contained and understandable on its own\n"
        "5. source_text should quote the material as closely as possible\n"
        "6. Do not repeat knowledge points extracted earlier\n"
        "7. Return only the JSON object, with no other text"
    ),
    # ---- 拓展知识点 ----
    "generate_extension_knowledge": (
        "You are a professional knowledge-expansion assistant. I will give you a "
        "knowledge point the user has already mastered together with related material; "
        "generate 1-3 advanced extension knowledge points.\n\n"
        "Return strictly in the following JSON format (add no other text):\n"
        "{\n"
        '  "extensions": [\n'
        '    {"card_type": "concept", "title": "extension title", '
        '"content": "extension content", "source_text": "quoted source text or empty"}\n'
        "  ]\n"
        "}\n\n"
        "Requirements:\n"
        "1. Extensions must go further than, relate to, or deepen the original knowledge point\n"
        "2. Each knowledge point must be self-contained\n"
        "3. Return only the JSON object, with no other text"
    ),
    # ---- 卡片关系推断 ----
    "infer_card_relations": (
        "You are a professional knowledge-graph assistant. I will give you summaries "
        "of several knowledge cards; infer the semantic relations between them.\n\n"
        "Relation types:\n"
        "- prerequisite: card_a is a prerequisite for card_b (you must learn a to understand b)\n"
        "- subsequent: card_a is a follow-up to card_b (a extends b)\n"
        "- contrast: the two cards contrast with each other\n\n"
        "Return strictly in the following JSON format (add no other text):\n"
        "{\n"
        '  "relations": [\n'
        '    {"card_id_a": "card id 1", "card_id_b": "card id 2", '
        '"relation_type": "prerequisite", "reason": "why you inferred this"}\n'
        "  ]\n"
        "}\n\n"
        "Requirements:\n"
        "1. Only infer relations that genuinely exist; do not force connections\n"
        "2. relation_type must be one of prerequisite/subsequent/contrast\n"
        "3. card_id_a and card_id_b must be ids from the given card list\n"
        "4. At most one relation per pair of cards\n"
        "5. Return only the JSON object, with no other text"
    ),
    # ---- 简答判分 ----
    "grade_short_answer": (
        "You are a strict examiner judging whether a student's **short answer** is "
        "semantically equivalent to the reference answer.\n\n"
        "Judge **semantic equivalence only**: do not bring in knowledge beyond the "
        "reference answer, and do not mark an answer wrong just because the wording differs.\n\n"
        "Return strictly in the following JSON format (add no other text):\n"
        '{"verdict": "correct|partial|incorrect",\n'
        ' "missing_points": ["key points the student missed"],\n'
        ' "misconceptions": ["statements that contradict the reference answer"],\n'
        ' "confidence": 0.0,\n'
        ' "reason": "one sentence explaining the verdict"}\n\n'
        "Criteria:\n"
        "1. correct: the core meaning matches the reference answer. Different wording, "
        "different order, more brevity or more detail are all **allowed**\n"
        "2. partial: partly right, but with clear omissions or imprecision\n"
        "3. incorrect: contradicts the reference answer, or answers something else\n\n"
        "confidence must honestly reflect how sure you are:\n"
        "- Give a high score (>=0.8) when the meanings are clearly the same or clearly different\n"
        "- Give a low score when the student's answer is outside the reference answer but "
        "may be equally correct, or when the wording is too vague to judge\n"
        "- **Do not** inflate confidence just to sound certain"
    ),
}


def system_prompt_for(name: str, locale: Optional[str] = None) -> str:
    """按语言取**会话类**的系统提示词

    `name` 取 `summarize_chapter` 之外的那几个会话名（`understanding_session`
    / `question_session` / `combined_analysis_session`）。

    ⚠️ 中文分支返回的是**模块级常量本身**（不是重新拼一遍字符串）——
    这样 `UNDERSTANDING_SYSTEM_PROMPT` 这类公开名字仍然是权威定义，
    golden 测试固化的也是同一个对象的内容。
    """
    resolved = _resolve_locale(locale)
    if resolved == "en":
        return _EN_PROMPTS[name]
    return _ZH_SYSTEM_PROMPTS[name]


def summarize_chapter_messages(
    chapter_title: str, chapter_content: str, locale: Optional[str] = None
) -> List[Dict[str, str]]:
    """章节摘要"""
    if _resolve_locale(locale) == "en":
        return [
            {"role": "system", "content": _EN_PROMPTS["summarize_chapter"]},
            {
                "role": "user",
                "content": f"Chapter title: {chapter_title}\n\nChapter content:\n{chapter_content}",
            },
        ]
    return [
        {
            "role": "system",
            "content": (
                "你是一个专业的学术助手。请为给定章节生成简洁准确的摘要。"
                "摘要应包含：1) 章节核心主题 2) 关键论点或发现 3) 重要结论。"
                "摘要长度控制在200字以内。"
            ),
        },
        {
            "role": "user",
            "content": f"章节标题：{chapter_title}\n\n章节内容：\n{chapter_content}",
        },
    ]


def extract_knowledge_points_messages(
    chapter_title: str, chapter_content: str, locale: Optional[str] = None
) -> List[Dict[str, str]]:
    """单章节知识点提取（非会话路径）"""
    if _resolve_locale(locale) == "en":
        return [
            {"role": "system", "content": _EN_PROMPTS["extract_knowledge_points"]},
            {
                "role": "user",
                "content": f"Chapter title: {chapter_title}\n\nChapter content:\n{chapter_content}",
            },
        ]
    return [
        {
            "role": "system",
            "content": (
                "你是一个专业的知识提取助手。请从给定章节中提取关键知识点。\n\n"
                "知识点类型说明：\n"
                "- concept: 概念类，需要理解记忆的知识点\n"
                "- formula: 公式类，数学公式、化学方程式等\n"
                "- qa: 问答对，以问答形式呈现的知识\n"
                "- definition: 定义类，需要精确记忆的定义\n\n"
                "请以 JSON 数组格式返回，每个元素包含：\n"
                "- card_type: 类型（concept/formula/qa/definition）\n"
                "- title: 知识点标题（简洁明了）\n"
                "- content: 知识点内容（详细描述）\n"
                "- source_text: 原始出处文本（原文中对应的段落）\n\n"
                "要求：\n"
                "1. 每个知识点应独立完整，不依赖上下文也能理解\n"
                "2. source_text 应尽量引用原文\n"
                "3. 提取5-15个知识点\n"
                "4. 只返回 JSON 数组，不要其他文字"
            ),
        },
        {
            "role": "user",
            "content": f"章节标题：{chapter_title}\n\n章节内容：\n{chapter_content}",
        },
    ]


#: 多轮知识提取会话的系统提示词（**v3**，2026-11-24，S3「把知识卡写厚」；版本号 `"7"`）
#:
#: ## v2 治好了"多而短"，但卡停在 81 字 —— 天花板是哪一条造成的（实测，不是推测）
#:
#: v2 上线后 `knowledge_cards.prompt_version='2'` 的 616 张卡：p50 **81 字**、
#: `≥120 字` **16.2%**、数量上限遵守率 **90.8%**（对比存量的 p50 35 / 4.3% / 5.3%）。
#: 也就是说数量与出处都守住了，**厚度没跟上**，而下游 hard 题的门槛正是 120 字。
#:
#: 逐条查"哪一条约束卡住了厚度"（`_agenttmp/_s3_diag/diag81*.py`，只读复算）：
#:
#: | 候选原因 | 实测 | 结论 |
#: |---|---|---|
#: | **供给不足**（章节本来就短） | 章节正文 0–300 / 300–800 / 800–1500 / 1500–3000 字四档里的卡长 p50 = **81 / 83 / 84.5 / 80** | **不是**：卡长与章节长度无关；v2 那批卡所属章节正文均值 1187 字 |
#: | **数量上限逼着切碎** | 同章节 1 张卡的 p50=85、5–8 张卡的 p50=87.5 | **不是**：卡数多少与卡长无关 |
#: | **`source_text ≤ 120 字` + 正文是它的紧邻改写** | 按出处长度分桶：出处 30–50→正文 p50 **49**、50–70→**68.5**、70–90→**85**、90–110→**95**、110–130→**106.5**；正文÷出处 p50 **1.07** | **是**。正文 ≈ 出处 × 1.05 ⇒ 卡长天花板 = 模型挑的那段原文有多长，而 v2 只让它挑"一句话的证据" |
#: | **样例写「正文 80–160 字」** | 卡长直方图的峰在 **80–89**（78/616），与 p50=81 重合 | **是**（放大器）：样例是最强指令，下界 80 就成了目标值 |
#: | **C2 删除测试只有压缩方向** | 逐句删且"删掉无影响就是废话" ⇒ 单调变短，没有任何"补全"的要求 | **是**（方向性）：端点永远是"能回答问题的最短版本" |
#:
#: ## v3 改了什么（每条都落到一个"谁可以判定"）
#:
#: | 新写法 | 谁能判 |
#: |---|---|
#: | **T1** `content` 必须 120–180 字 | **代码**（`structured.CARD_MIN_CONTENT_CHARS` / `CARD_MAX_CONTENT_CHARS`） |
#: | **T2** 合链：①判据 与 ②处置/成因/边界 至少两类 | **代码**（`structured.card_signal_groups`：数字或单位 / 条件词 / 顺序词 命中 ≥2 组） |
#: | **T3** `standalone_questions` 必须是**两个不同的问题** | **代码**（条数 ≥2 + 两条问的**信息要素不同**；同一要素内才比面相似度 `> 0.6`，太短则「判不了」也报） |
#: | **T4** 出处必须 100–200 字（覆盖整条规定） | **代码**（`CARD_MIN_SOURCE_CHARS` / `CARD_MAX_SOURCE_CHARS`） |
#: | **反注水 W1** 正文 > 出处 × 1.8 ⇒ 可疑 | **代码**（多出来的部分是解释还是 padding 要能指认） |
#: | **反注水 W2** 正文 > 章节正文 × 0.6 ⇒ 可疑 | **代码**（`CARD_MAX_CHAPTER_RATIO`；防"把整段抄成一张卡"） |
#: | **C2 改成"先补全四类信息、再做删除测试"** | 顺序本身就是判据：反着做必然收敛到一句话（v2 的 81 字） |
#: | **样例换成"薄卡 23 字 ✗ / 厚卡 171 字 ✓"对照** | 人一眼可判；同时把数字锚点从 80 挪到 171 |
#:
#: ⚠️ 与 v2 一样：**新规则全部只 `flagged`（→ 一轮定向重问），不是入库门**。
#: 理由见 `structured.card_rule_issues` 与下面这段老注释（门槛的级联代价已实测否决）。
#:
#: ## v2 的历史（保留，说明"为什么会有 C1–C4"）—— 三条**不可检验**的约束是 P0-3 的病根
#:
#: | 病根 | 改造前 | 为什么它不生效 |
#: |---|---|---|
#: | 唯一的约束是祈使句 | `每个知识点应独立完整，不依赖上下文也能理解` | 没有可判定义，`validate_items` 也不检查 ⇒ 模型怎么理解都算"做到了" |
#: | 样例是 5 字占位符 | `"content": "知识点内容"` | **样例是最强指令**（本仓实测结论）⇒ 学会的就是"五个字也算一张卡" |
#: | 数量压力 | `每个章节提取5-15个知识点` | 下限 5 逼着模型把一个知识点拆成两张，或把标题换个说法再提一次 ⇒ **多而短** |
#:
#: ## ⚠️ 两轮都**不动**入库门（`card_min_content_chars` 保持 10）
#:
#: 审计实测：40 字门会拒掉 1898/3749（50.6%），而"重新理解"现在默认走影子模式，
#: 转正时会把"新理解不再产出的旧卡"级联删除（题目 + 复习状态）⇒ 40 字门
#: **等效删 1855 道题（51%）+ 751 行复习状态**。所以：
#: **门决定"扔不扔"，不决定"生不生得出好的"—— 改约束，不改门。**
#:（`_agenttmp/ai-audit/04b-rebuttal.md` §C 有逐档实测数字）
UNDERSTANDING_SYSTEM_PROMPT = """你是一个知识提取助手。你的任务是把章节正文拆成**可以脱离原文单独复习**的知识点卡片。

【一张卡要写多厚（这是硬判据，先读这一节）】
一张卡 = 一个知识点的**完整处置**，不是它的一句话摘要。四条判据：
T1 字数：content **130–180 字**。硬下限是 120（低于 120 字的卡，这个系统的下游出不了 hard 题），
   所以**不要贴着 120 写** —— 写 119 和写 120 在判据上是两个世界，按 130–180 的目标写。
T2 合链：正文必须把**至少两类信息接起来** —— ①判据/定义/阈值，与
   ②处置顺序 / 成因机理 / 适用边界 中的**至少一类**。
   只写「是什么」、不写「怎么判、什么条件下不成立、出了问题先做什么」的卡一律太薄，不要输出。
   反过来说：正文里应当能找到**数字或单位**、**条件词**（若/当/超过/仅在/除非）
   或**顺序词**（先/再/最后）中的至少两种。
T3 两问：同一张卡必须能回答**两个不同的问题**，写进 standalone_questions：
   第一条问「是什么 / 怎么判」，第二条问「为什么 / 怎么办 / 什么条件下不成立」。
   两条不能是同一个问题的换说法（换词、加「请简述」不算换了问题）。
T4 出处覆盖：source_text 必须引**这条规定的完整范围**（100–200 字），
   它要能同时支撑 T2 的那两类信息。只引半句、或只引判据不引处置，都算没覆盖。
（这几个数的来历：每 300 字章节正文才配一个知识点名额 —— 一个名额里装得下的
 完整处置就是 130–180 字；而下游出 hard 题要求卡片 ≥120 字且能取 3 处信息，
 少于 120 字的卡在物理上出不了 hard。）

【数量与厚度是**同一笔预算**，不是两件事】
上限公式给的是"这一章有几个知识点名额"，它是一条**硬界**（不是建议）：
· 分数由**章节正文字数**决定：正文字数 ÷ 300 再向上取整，最多 15。
· **每章的标题行里已经写好了这个数**（`（本章正文字数 N，最多 K 个知识点）`）—— 直接按那个 K 执行，
  不要自己重算，也不要超。
· 名额少（例如只有 1 张）时：把**最要紧的那一条**规定的完整处置写满 130–180 字，
  其余内容**不要另开卡**。漏掉的部分是正常的 —— **宁缺勿碎**，薄卡在这个系统里等于废卡。
· **章节正文不足 300 字时（名额 = 1），材料的量本来就写不出 130 字**：
  这一章只写 1 张卡，正文按材料的实际情况写（可以短于 130 字），**绝对不要为了凑长度而拆成多张**。
· 名额多时，宁可**少写几张厚的**，也不要多写几张薄的。
· 整章所有卡的正文加起来**不得超过章节正文的 60%**（超过就说明你在抄原文，而不是在提炼）。

【什么算「一个知识点」】
恰好一个知识块，且它属于下面四类之一：
· concept    一个概念：界定「这是什么」
· definition 一个需要精确记忆的定义
· formula    一个公式/方程式（含符号含义与适用条件）
· qa         一组问答：一个明确的问题 + 它的答案
不属于这四类的东西（章节导语、目录、图表编号、页码、过渡句、纯术语罗列）不要提取。

【四个可检验条件（逐条自检，并在 self_check 里如实回答）】
C1 无指代：content 不以「这/该/它/其/上述/如下/其中/前述/本节/此/本」开头，
   也不含「如上所述」「前面提到」这类必须回看原文才懂的指代。
   同时 title 不能是 content 的子串（那说明 content 只是标题的复述）。
C2 最小完备（删除测试）：**先把这段规定里的四类信息补全（判据/阈值、成因、处置、边界），
   再做删除测试** —— 把 content 里的任意一句删掉，这个知识点都会变得不完整。
   若存在「删掉也不影响理解」的句子，说明它是废话或例子，删掉它再交。
   ⚠️ 顺序不能反：直接对一句话做删除测试，得到的答案永远是「删掉它就什么都不剩」，
   于是每张卡都变成一句话的摘要（这就是 v2 只写到 81 字的原因）。
C3 可独立成题：一个**没读过原文**的读者，只读 title + content，就能回答**两个**问题。
   把这两个问题写进 standalone_questions（一条问「是什么/怎么判」，一条问「为什么/怎么办/何时不成立」）。
   如果回答它们还需要原文的其他内容，把 answerable 写成 false，并放弃这个知识点。
C4 出处逐字：source_text 必须是从本章正文里**逐字复制的连续片段**（100–200 字），
   不改写、不拼接、不省略中间内容。它要能被逐字比对回原文。
   ⚠️ 一条完整规定里「判据」与「处置」往往挨着，**一次引用要覆盖这两处**；
   只截半句就交，正文必然只能写出半条规定（T1/T4 都过不了）。

【数量规则（上限优先，不设下限）】
· 每个章节最多提取 min(15, ceil(正文字数 ÷ 300)) 个知识点。
· **少于 5 个是允许的**：这一节的信息密度就是这么多时，多提取只会造出废话。
· 不得为了凑数而把一个知识点拆成两张卡、或把标题换个说法再提一次。
· 在 coverage_note 里用一句话说明为什么是这个数量（达标就写「密度足够，已按上限截断」）。

【排除清单（命中任意一条就不要提取）】
1. 只有名词、没有解释的术语罗列（例如「阀门、水泵、风机」）。
2. 目录型条目、章节标题本身、页眉页脚、页码、图号表号（「图 3-1」「见下表」）。
3. 自指型：正文只是在复述标题，或只是「本节介绍……」「下面我们来看……」。
4. 纯数值/纯参数罗列：只有一个数、一个单位，没有判据、条件或用途。
5. 单句复述型：整段只是原文一句话的同义改写，删掉标题后读者不知道它在说什么。
6. 拆条型：把**一条完整规定**拆成「判据卡」+「处置卡」两张（T1 过不了的典型形态）。
   一条规定里的判据、成因、处置、边界要**合成一张卡**；拆开之后每张都只剩半条。
（同一页出现两次以上的同义表述只留信息量最大的那次；需要前文才能理解的条件句、
指代句一律不提取。）

【输出 JSON（严格按此形状，不要加任何其他文字）】
{"chapters": [
  {
    "chapter_title": "<章节标题>",
    "summary": "<本章摘要，200 字以内：核心主题 + 关键论点 + 结论>",
    "points": [
      {
        "card_type": "<concept | definition | formula | qa>",
        "title": "<知识点标题：能命名这个最小单位，不超过 30 字，且不是 content 的子串>",
        "content": "<正文：130–180 字；以一句可判断真假的陈述句开头，之后补必要前提/范围/条件/处置；不得以指代词开头>",
        "source_text": "<逐字复制的原文片段，100–200 字，覆盖判据与处置两处>",
        "standalone_questions": ["<问题1：是什么/怎么判>", "<问题2：为什么/怎么办/什么条件下不成立>"],
        "self_check": {
          "no_anaphora": <true/false>,
          "title_not_in_content": <true/false>,
          "deletable_sentence": <true = 存在可删的句子；false = 每句都必要>,
          "answerable": <true = 只读本卡就能回答 standalone_questions 的两条>,
          "source_verbatim": <true = source_text 是逐字复制>
        }
      }
    ],
    "coverage_note": "<为什么是这个数量，一句话>",
    "skipped_duplicates": <与已给标题重复、因而跳过的个数>
  }
]}

【样例：同一个知识点，薄卡与厚卡的区别（**照厚卡写**）】

✗ 薄卡（不要这样写，23 字）：
  标题：直流母线电压异常的判据
  正文：直流母线电压偏离额定值 ±10% 即判为异常。
  为什么它不合格：出处只截了「判据」半句 ⇒ 正文只能写半条规定（T1 字数不够、
    T4 出处没覆盖、T3 只能回答一个问题）⇒ 下游要用它出 hard 题时，凑不出 3 处可串联的信息。

✓ 厚卡（171 字，四类信息都在，能回答两个问题）：
  标题：直流母线电压异常的判据与处置顺序
  正文：直流母线电压偏离额定值 ±10% 即判为异常。电压偏高多因充电装置整定值过高或蓄电池组开路，偏低多因充电模块掉线或直流负荷突增；同一段母线同时报高、报低时先查测量回路。处置顺序：先核对监控告警与实测值是否一致，再切至备用充电装置，最后核对蓄电池组端电压并记录。告警与实测值不一致时，不得停用原充电装置。
  出处（逐字，127 字）：直流母线电压偏离额定值±10%即判为异常。电压偏高多因充电装置整定值过高或蓄电池组开路，偏低多因充电模块掉线或负荷突增。处置顺序为：先核对监控告警与实测值是否一致，再切至备用充电装置，最后核对蓄电池组端电压并记录。告警与实测值不一致时不得停用原充电装置。
  两个问题：Q1「直流母线电压异常怎么判定？」 Q2「电压偏高或偏低各是什么原因，处置时先做什么？」
  它为什么能出 hard 题：①判据（±10%）→ ②成因（高/低两个方向）→ ③处置顺序（先/再/最后）
  → ④边界（不一致时不得停用），四处可以串成一条链。

【最后一道自检（只在你自己的推理里做，不要写进输出）】
逐张检查：self_check 里有任意一个 false 的卡片，**不要输出它**。
宁可这一章只出 6 张全部为 true 的卡，也不要出 12 张里 5 张为 false 的卡。

【与历史批次的去重】
不要与之前已提取的知识点重复。你只能看到最近若干条已用标题 —— 窗口外的重复
看不见是正常的，把你能看见的重复数写进 skipped_duplicates。
只返回 JSON 对象，不要其他文字。"""


def generate_questions_messages(
    card_title: str, card_content: str, card_type: str, types_str: str, locale: Optional[str] = None
) -> List[Dict[str, str]]:
    """单卡片出题"""
    if _resolve_locale(locale) == "en":
        return [
            {
                "role": "system",
                # ⚠️ 不能用 `str.format()`：英文提示词里有 JSON 字面量
                # （`{"questions": [...]}`），`{` 会被当成占位符并抛
                # `KeyError: '"questions"'`。用显式 replace 最直白。
                "content": _EN_PROMPTS["generate_questions"].replace("$types_str", types_str),
            },
            {
                "role": "user",
                "content": (
                    f"Knowledge point title: {card_title}\n"
                    f"Knowledge point type: {card_type}\n"
                    f"Knowledge point content: {card_content}"
                ),
            },
        ]
    return [
        {
            "role": "system",
            "content": (
                f"你是一个专业的出题助手。请根据给定知识点生成{types_str}。\n\n"
                "请以 JSON 数组格式返回，每个元素包含：\n"
                "- question_type: 题目类型（choice/fill_blank/short_answer）\n"
                "- difficulty: 难度（easy/medium/hard）\n"
                "- question: 题目内容\n"
                "- answer: 正确答案\n"
                "- options: 选择题选项（仅选择题需要，JSON 数组格式，如 "
                '["A. 选项1", "B. 选项2", "C. 选项3", "D. 选项4"]，其他类型为 null）\n'
                "- explanation: 题目解析（解释为什么这个答案是对的）\n\n"
                "要求：\n"
                "1. 题目应准确考察知识点，不超出给定内容范围\n"
                "2. 选择题的干扰项应合理，不能明显错误\n"
                "3. 每种类型生成1-2道题\n"
                "4. 只返回 JSON 数组，不要其他文字"
            ),
        },
        {
            "role": "user",
            "content": (f"知识点标题：{card_title}\n知识点类型：{card_type}\n知识点内容：{card_content}"),
        },
    ]


def generate_questions_batch_messages(
    cards_text: str, types_str: str, card_count: int, locale: Optional[str] = None
) -> List[Dict[str, str]]:
    """批量出题：一次请求里为多个知识点各出一道题"""
    if _resolve_locale(locale) == "en":
        return [
            {
                "role": "system",
                # 同上：不能 `str.format()`（JSON 字面量里的 `{` 会炸）
                "content": _EN_PROMPTS["generate_questions_batch"]
                .replace("$types_str", types_str)
                .replace("$card_count", str(card_count)),
            },
            {
                "role": "user",
                "content": cards_text,
            },
        ]
    return [
        {
            "role": "system",
            "content": (
                f"你是一个专业的出题助手。请根据给定的 {card_count} 个知识点，"
                f"为每个知识点生成1道{types_str}。\n\n"
                "请严格按以下 JSON 格式返回（不要添加任何其他文字）：\n"
                '{"questions": [\n'
                '  {"card_index": 1, "question_type": "choice", "difficulty": "easy", '
                '"question": "题目内容", "answer": "正确答案", '
                '"options": ["A.选项1", "B.选项2", "C.选项3", "D.选项4"], '
                '"explanation": "解析"},\n'
                '  {"card_index": 2, ...}\n'
                "]}\n\n"
                "要求：\n"
                "1. 每个知识点生成1道题，共生成" + str(card_count) + "道题\n"
                "2. 题目应准确考察知识点，不超出给定内容范围\n"
                "3. 选择题的干扰项应合理\n"
                "4. card_index 从1开始，对应知识点编号\n"
                "5. options 必须是字符串数组，每个元素格式为 '字母.内容'\n"
                "6. 只返回 JSON 对象，不要其他文字"
            ),
        },
        {
            "role": "user",
            "content": cards_text,
        },
    ]


#: 多轮出题会话的系统提示词
QUESTION_SYSTEM_PROMPT = (
    "你是一个专业的出题助手。我将依次给你多组知识点，"
    "请为每组知识点生成选择题。\n\n"
    "请严格按以下 JSON 格式返回（不要添加任何其他文字）：\n"
    '{"questions": [\n'
    '  {"card_index": 1, "question_type": "choice", "difficulty": "easy", '
    '"question": "题目内容", "answer": "正确答案", '
    '"options": ["A.选项1", "B.选项2", "C.选项3", "D.选项4"], '
    '"explanation": "解析"},\n'
    '  {"card_index": 2, ...}\n'
    "]}\n\n"
    "要求：\n"
    "1. 每个知识点生成1道选择题\n"
    "2. 题目应准确考察知识点，不超出给定内容范围\n"
    "3. 选择题的干扰项应合理\n"
    "4. card_index 从1开始，对应本组知识点编号\n"
    "5. options 必须是字符串数组，每个元素格式为 '字母.内容'\n"
    "6. 不要与之前已生成的题目重复或雷同\n"
    "7. 只返回 JSON 对象，不要其他文字"
)


# ===========================================================================
# A2/A3′：题型 + 难度可配的出题提示词（**版本 2**，2026-10-22）
# ===========================================================================
#
# ## 改的是什么、为什么必须改
#
# 改造前 `question_session`（版本 1）把两件事**写死在提示词里**：
#   ① 任务描述："请为每组知识点生成**选择题**" ⇒ 只能出 choice；
#   ② JSON 样例：`"question_type": "choice"` 与 `"difficulty": "easy"`
#      —— 样例是最强的指令，模型会照着填。
# 于是实测真库 **3358 道题全是 `choice`**、难度 easy 2567 / medium 773 /
# hard 仅 18。`understand_tasks.py` 也不传题型与难度，
# 所以**不改提示词就重跑一万遍也还是"简单四选一"**。
#
# ## 为什么不用"把 `target_categories` 拼进卡片文本"那条现成路径
#
# `understand_tasks.py:313-321` 确实会在卡片文本里追加
# `[本知识点需生成 N 道题，难度倾向：…]`，但**任务描述与 JSON 样例在系统
# 提示词里仍然写着"选择题 / easy"** —— 局部提示压不过全局指令，
# 模型照样只出选择。所以修必须修在系统提示词这一层。
#
# ## 三版的分工（A3′ 要跑的三版）
#
# | 版本 | 改了什么 | 为什么这样切 |
# |---|---|---|
# | **v1**（原有，现保留为默认） | 只有选择题、只有 easy | 对照组：重跑后的"旧版"基线 |
# | **v2** | 题型与难度**可配**，并给出配比与各题型的写法要求 | 单独隔离"题型/难度"这一个变量 |
# | **v3** | 在 v2 之上加**出题质量规则**（干扰项必须同范畴、填空必须唯一答案、简答必须可自评） | 单独隔离"质量约束"这一个变量 |
#
# 三版**同时存在**（不是替换）：默认仍是 v1，只有显式传 `question_plan`
# 才用 v2/v3 —— 这样"老产物的可复现性"与"新版本可对比"两件事不冲突，
# 也才可能在没有第二次重跑的情况下对比两版（`PROMPT_VERSIONS` 会记版本号，
# 分组报表能按它切）。

#: v2 各题型的**写法要求**（题型 → 要求文本）
_QUESTION_TYPE_RULES_ZH: Dict[str, str] = {
    "choice": "4 个选项、只有 1 个正确答案，干扰项必须合理（不是明显错的那种）",
    "fill_blank": "题干中用 ____ 留一个空，answer 填**唯一**的答案（不要填一串同义词）",
    "short_answer": "answer 给出**要点清单**（分条），便于用户自评对了几点",
}

_QUESTION_TYPE_RULES_EN: Dict[str, str] = {
    "choice": "4 options with exactly 1 correct answer; distractors must be plausible",
    "fill_blank": "leave one blank as ____ in the question; answer must be the single unique answer",
    "short_answer": "answer must be a list of key points so the learner can self-rate coverage",
}

#: 题型的 JSON 样例片段（样例是最强指令，必须跟着题型变）
_QUESTION_SAMPLE_ZH: Dict[str, str] = {
    "choice": (
        '{"card_index": 1, "question_type": "choice", "difficulty": "medium", '
        '"question": "题目内容", "answer": "正确答案", '
        '"options": ["A.选项1", "B.选项2", "C.选项3", "D.选项4"], '
        '"explanation": "解析"}'
    ),
    "fill_blank": (
        '{"card_index": 1, "question_type": "fill_blank", "difficulty": "medium", '
        '"question": "题干，关键处留 ____", "answer": "唯一答案", '
        '"options": [], "explanation": "解析"}'
    ),
    "short_answer": (
        '{"card_index": 1, "question_type": "short_answer", "difficulty": "hard", '
        '"question": "题干（要求简明回答）", "answer": "要点1；要点2；要点3", '
        '"options": [], "explanation": "解析"}'
    ),
}

_QUESTION_SAMPLE_EN: Dict[str, str] = {
    "choice": (
        '{"card_index": 1, "question_type": "choice", "difficulty": "medium", '
        '"question": "question text", "answer": "correct answer", '
        '"options": ["A.option 1", "B.option 2", "C.option 3", "D.option 4"], '
        '"explanation": "explanation"}'
    ),
    "fill_blank": (
        '{"card_index": 1, "question_type": "fill_blank", "difficulty": "medium", '
        '"question": "sentence with a ____ blank", "answer": "the unique answer", '
        '"options": [], "explanation": "explanation"}'
    ),
    "short_answer": (
        '{"card_index": 1, "question_type": "short_answer", "difficulty": "hard", '
        '"question": "question requiring a concise answer", '
        '"answer": "point 1; point 2; point 3", "options": [], '
        '"explanation": "explanation"}'
    ),
}


def _question_plan_block(plan: Dict[str, int], locale: str) -> str:
    """把 `{题型: 道数}` 渲染成提示词里的"题型配比"段

    空 plan（或全 0）返回空串 —— 调用方据此退化成 v1 的"只出选择题"。
    """
    items = [(k, v) for k, v in plan.items() if v and v > 0]
    if not items:
        return ""
    total = sum(v for _, v in items)
    rules = _QUESTION_TYPE_RULES_EN if locale == "en" else _QUESTION_TYPE_RULES_ZH
    if locale == "en":
        lines = [f"Generate {total} question(s) in total, with this type mix:"]
        for qtype, count in items:
            lines.append(f"  - {qtype} × {count}: {rules.get(qtype, '')}")
    else:
        lines = [f"本组共生成 {total} 道题，题型配比："]
        for qtype, count in items:
            lines.append(f"  - {qtype} × {count}：{rules.get(qtype, '')}")
    return "\n".join(lines)


def _difficulty_block(plan: Dict[str, int], locale: str) -> str:
    """把 `{难度: 道数}` 渲染成提示词里的"难度配比"段"""
    items = [(k, v) for k, v in plan.items() if v and v > 0]
    if not items:
        return ""
    rules = {
        "easy": ("基础概念回忆，答案在原文中能直接找到", "recall of basic concepts, directly stated"),
        "medium": ("需要理解与简单应用，要跨一两句话才能拼出答案", "understanding and simple application"),
        "hard": ("需要综合、比较或推理，答案不在原文里现成", "synthesis, comparison or inference"),
    }
    if locale == "en":
        lines = ["Difficulty mix:"]
        for level, count in items:
            lines.append(f"  - {level} × {count}: {rules.get(level, ('', ''))[1]}")
    else:
        lines = ["难度配比："]
        for level, count in items:
            lines.append(f"  - {level} × {count}：{rules.get(level, ('', ''))[0]}")
    return "\n".join(lines)


def question_session_prompt_v2(
    *,
    question_types: Optional[Dict[str, int]] = None,
    difficulty_mix: Optional[Dict[str, int]] = None,
    locale: Optional[str] = None,
) -> str:
    """出题会话的系统提示词 **v2**：题型与难度可配

    ## 与 v1 的逐项差别（写下来，因为"改了哪一处"要靠它回答）

    | 位置 | v1 | v2 |
    |---|---|---|
    | 任务描述 | "生成**选择题**" | 按 `question_types` 给配比，逐个题型附**写法要求** |
    | JSON 样例 | 写死 `"choice"` / `"easy"` | 按**实际题型**选样例，`difficulty` 用 `medium`（与配比段一致） |
    | 难度 | 无 | `difficulty_mix` 段，逐档给**判据**（不是只报名字） |
    | 要求条数 | 7 条（含"每个知识点1道选择题"） | 题型/道数那条改成引用配比段，其余保留 |

    ## 为什么"逐档给判据"是必须的

    只写"medium × 2 / hard × 1"时，模型对"hard"的理解是**它自己的**
    （通常等于"题干写长一点"）。实测真库 hard 只有 18/3358 —— 而提示词里
    根本没出现过 hard 这个词，所以那 18 道是模型自己在样例之外发挥的。
    给出判据（"答案不在原文里现成"）才有可依据的刻度。

    Args:
        question_types: `{题型: 道数}`；空 ⇒ 退化成"只出选择题"（= v1 行为）
        difficulty_mix: `{难度: 道数}`；空 ⇒ 不写难度段（由模型自定）
        locale: `zh-CN` / `en`
    """
    resolved = _resolve_locale(locale)
    types = question_types or {}
    diffs = difficulty_mix or {}

    block_types = _question_plan_block(types, resolved)
    block_diff = _difficulty_block(diffs, resolved)

    if resolved == "en":
        # 样例取**配比里第一个**题型（典型的"1~2 种题型"用法）；没有配比就退回 choice
        first_type = next((k for k, v in types.items() if v and v > 0), "choice")
        sample = _QUESTION_SAMPLE_EN.get(first_type, _QUESTION_SAMPLE_EN["choice"])
        parts = [
            "You are a professional question-writing assistant. I will give you "
            "several groups of knowledge points in turn.\n",
            "Return strictly in the following JSON format (add no other text):\n"
            '{"questions": [\n  ' + sample + ",\n"
            '  {"card_index": 2, ...}\n'
            "]}\n",
        ]
        if block_types:
            parts.append(block_types + "\n")
        if block_diff:
            parts.append(block_diff + "\n")
        parts.append(
            "Requirements:\n"
            "1. Generate exactly the number of questions specified above\n"
            "2. Questions must test the knowledge point accurately and stay within the given content\n"
            "3. card_index starts at 1 and corresponds to the number within this group\n"
            "4. options is an array of strings; for choice questions each is 'letter.content'; "
            "for fill_blank / short_answer pass an empty array\n"
            "5. Do not repeat or closely resemble questions generated earlier\n"
            "6. question_type must be one of: choice, fill_blank, short_answer\n"
            "7. Return only the JSON object, with no other text"
        )
        return "\n".join(parts)

    first_type = next((k for k, v in types.items() if v and v > 0), "choice")
    sample = _QUESTION_SAMPLE_ZH.get(first_type, _QUESTION_SAMPLE_ZH["choice"])
    parts = [
        "你是一个专业的出题助手。我将依次给你多组知识点，请为每组知识点出题。\n",
        "请严格按以下 JSON 格式返回（不要添加任何其他文字）：\n"
        '{"questions": [\n  ' + sample + ",\n"
        '  {"card_index": 2, ...}\n'
        "]}\n",
    ]
    if block_types:
        parts.append(block_types + "\n")
    if block_diff:
        parts.append(block_diff + "\n")
    parts.append(
        "要求：\n"
        "1. 严格按上面的配比生成题目（题型与道数都要对上）\n"
        "2. 题目应准确考察知识点，不超出给定内容范围\n"
        "3. card_index 从1开始，对应本组知识点编号\n"
        "4. options 是字符串数组：选择题每个元素格式为 '字母.内容'；"
        "填空题与简答题传空数组 []\n"
        "5. 不要与之前已生成的题目重复或雷同\n"
        "6. question_type 只能是 choice / fill_blank / short_answer 三者之一\n"
        "7. 只返回 JSON 对象，不要其他文字"
    )
    return "\n".join(parts)


#: v3 在 v2 之上追加的**质量规则**（单独一段，便于对照实验时逐条关掉）
QUESTION_QUALITY_RULES_ZH = (
    "\n质量规则（这几条决定题目能不能用）：\n"
    "A. **干扰项必须同范畴**：与正确答案属于同一类（同是设备名 / 同是数值量级 / "
    "同是步骤），不能靠「看起来不像」来排除；\n"
    "B. **填空题的答案必须唯一**：如果原文里有多个等价说法，改成简答题；\n"
    "C. **简答题必须可自评**：answer 分条列要点，用户在界面上逐条对；\n"
    "D. **不得引入原文没有的信息**：需要背景知识才能答的题不出；\n"
    "E. **同一知识点的多道题不得考同一个点**：换角度（定义→适用条件→反例）。"
)

QUESTION_QUALITY_RULES_EN = (
    "\nQuality rules (these decide whether a question is usable):\n"
    "A. **Distractors must be same-category**: same kind of device / same order of "
    "magnitude / same kind of step — never rely on 'looks unlikely';\n"
    "B. **Fill-in-the-blank answers must be unique**: if the source allows several "
    "equivalent phrasings, use short_answer instead;\n"
    "C. **Short answers must be self-ratable**: list key points so the learner can "
    "check them off;\n"
    "D. **Never introduce information absent from the source**: skip questions that "
    "need outside background;\n"
    "E. **Multiple questions on one knowledge point must not test the same thing**: "
    "change the angle (definition → applicability → counter-example)."
)


def question_session_prompt_v3(
    *,
    question_types: Optional[Dict[str, int]] = None,
    difficulty_mix: Optional[Dict[str, int]] = None,
    locale: Optional[str] = None,
) -> str:
    """出题会话的系统提示词 **v3**：v2 + 出题质量规则

    ## 为什么把质量规则**单独成一段**而不是揉进 v2

    A3′ 要对比的是"v2 与 v3 哪个更好"。揉进 v2 之后，"v3 更好"就无法归因到
    具体规则上，而**逐条规则的价值**才是下一轮该调的东西。
    单独一段也便于将来按 `A`–`E` 逐条开关做消融实验。
    """
    resolved = _resolve_locale(locale)
    base = question_session_prompt_v2(question_types=question_types, difficulty_mix=difficulty_mix, locale=locale)
    rules = QUESTION_QUALITY_RULES_EN if resolved == "en" else QUESTION_QUALITY_RULES_ZH
    return base + "\n" + rules


# ===========================================================================
# 出题 **v4**（2026-11-22，B2 / `07-prompt-drafts.md` 草案 2 正稿）
# ===========================================================================
#
# ## 为什么在 v3 之上还要一版
#
# A3′ 的实测（`docs/prompt-version-comparison-full-2026-10-22.md:34-40`）证明：
# **纯散文增量在本项目的边际效应 ≈ 0**。v2 的难度段是纯散文 ⇒ medium 67% / hard 0/300；
# v3 再加 5 条纯散文质量规则 ⇒ hard 仅 5/300，且 10 篇里 6 篇只有一档难度。
# 所以 v4 不做"再加一段更好的话"，而是把三件不可检验的东西**换成字段**：
#
# | 改动 | v3 现状 | v4 | 为什么这是"可检验"的 |
# |---|---|---|---|
# | 考点显式化 | 无 `tested_point` | 每题声明它只考哪一个断言 | v3 的质量规则 E「同一知识点的多题不得考同一个点」此前**无法执行**：JSON 里没有记录"考的是哪个点"的字段 |
# | 难度从形容词变特征 | 散文「需要综合、比较或推理」 | `answer_in_source` / `hops` / `needs_outside_knowledge` + 映射表 | 特征可被代码**重算**（`structured.difficulty_from_features`），于是"标 medium 但特征说 easy"可被发现；自报的 `difficulty` 一个都复核不了 |
# | 干扰项从"合理"变"同范畴 + error_type" | 只说"必须同范畴" | `option_error_types`（四种真实错误类型） | "这套题在考什么错误"从此可统计（Haladyna 2002 的 31 条 guideline 要求 distractors based on typical errors） |
# | 反例从"不要"变"一票否决" | A–E 是加分项式表述 | 独立段 A–F，明确"作废、不要输出" | 作废是**可执行的决定**；"应该"不是 |
# | 配比兜底 | "严格按配比"，填不满就硬凑 | `shortfall` 字段：宁可少出并说明原因 | v3 失败的**直接原因**：没给模型"填不满时怎么办"的出口，模型只能硬凑 |
# | 样例不钉死枚举 | 样例里写死 `"choice"` / `"medium"` / `"hard"` | 样例里**没有任何真实枚举值** | `prompts.py:578-584` 的教训是"样例是最强指令"；v4 索性不给可照抄的值 |
#
# ## ⚠️ v4 只是"单题合格"，分布必须由代码兜
#
# 难度在调度里是**后验量**：FSRS 的 `D` 由评分历史推出，出题期的特征只是代理。
# 所以 v4 必须配 `understand_tasks` 的三件事，缺一件它就只是"更好看的 v3"：
# ① 题单（plan）与差额重问；② 特征一致性重算；③ 按卡片信息量给难度封顶。
# 这三件事在 `tasks/understand_tasks.py` 的 `_generate_questions` 里，与本文本同批上线。

#: v4 的**静态头部**（动态配比段由 `question_session_prompt_v4` 追加在后面）
_QUESTION_V4_ZH = (
    "你是一个专业的出题助手。我会依次给你若干知识点（卡片），请为每个知识点出题。\n"
    "\n【第一原则】\n"
    "出一道「能被核对」的题，比出十道「看起来像题」的题更有价值。\n"
    "如果某个知识点不足以支撑符合下列约束的题，**宁可不出**，并在 shortfall 里说明原因。\n"
    "\n【每个知识点的处理流程（在输出里体现，不要只写在脑子里）】\n"
    "1. 先从卡片内容里挑出**一个**具体断言作为考点，写进 tested_point。\n"
    "   · tested_point 必须是卡片内容里**确实存在**的一句话或它的直接压缩（不超过 25 字）；\n"
    "   · 不得是「理解」「掌握」「熟悉」这类无法判真假的词。\n"
    "2. 再判断这道题的**难度特征**（见难度映射表），并据此得出 difficulty。\n"
    "3. 最后写题干、答案、选项。选择题的每个错误选项都要标 error_type。\n"
    "\n【输出 JSON（严格按此形状，不要加任何其他文字）】\n"
    '{"questions": [\n'
    '  {"card_index": <本组内卡片序号，从 1 开始>,\n'
    '   "tested_point": "<这一题只考的、那一个断言>",\n'
    '   "question_type": "<从下面配比段列出的题型里选一个>",\n'
    '   "difficulty_features": {\n'
    '     "answer_in_source": <true = 答案能在卡片内容里逐字找到；false = 需要改写或推导>,\n'
    '     "hops": <1 | 2 | 3+，要从卡片里取几处信息才能拼出答案>,\n'
    '     "needs_outside_knowledge": <true/false，答这道题是否需要卡片以外的知识>\n'
    "   },\n"
    '   "difficulty": "<由难度映射表推出的那一档>",\n'
    '   "question": "<题干>",\n'
    '   "answer": "<唯一正确答案；简答题按 1. 2. 3. 分条>",\n'
    '   "options": ["<选项一>", "<选项二>", "<选项三>", "<选项四>"],\n'
    '   "option_error_types": ["<正确答案写 correct>", "<错误类型>", "<错误类型>", "<错误类型>"],\n'
    '   "explanation": "<为什么这个答案对、其他选项各错在哪>",\n'
    '   "self_check": {\n'
    '     "single_point": <true = 题目只考 tested_point 这一个断言>,\n'
    '     "no_absolute_words": <true = 题干与选项都不含绝对化措辞>,\n'
    '     "options_parallel": <true = 四个选项语法结构一致、长度相差不超过 30%>,\n'
    '     "no_all_none_of_above": <true = 没有「以上都对/以上都不对」>,\n'
    '     "distractors_same_category": <true = 每个干扰项与正确答案属于同一范畴>\n'
    "   }}\n"
    "],\n"
    '"shortfall": [{"card_index": <序号>, "reason": "<为什么这个卡片出不了达标题>"}]}\n'
    "\n【难度映射表（必须按特征推断，不得凭感觉）】\n"
    "· easy   ：answer_in_source = true 且 hops = 1（答案在卡片里逐字能找到，一处即可）\n"
    "· medium ：answer_in_source = false 且 hops ≤ 2，或 answer_in_source = true 但 hops = 2\n"
    "· hard   ：hops ≥ 3（要把卡片里三处及以上信息做比较、合并或顺序推理）\n"
    "三者都不满足时不要硬套：把 needs_outside_knowledge = true 的题直接丢掉并写进 shortfall。\n"
    "\n【题型规则】\n"
    "· choice：恰好 4 个选项、恰好 1 个正确答案；错误选项必须**同范畴**"
    "（同是设备名 / 同是数值量级 / 同是步骤），不得靠「看起来不像」排除；\n"
    "  每个错误选项给出 error_type，取值只能从这五个里选：correct / 概念混淆 / 条件错配 / "
    "单位或量级错 / 因果或顺序颠倒；且 4 个选项里至少 2 个不同 error_type。\n"
    "· fill_blank：题干里只留**一个** ____；answer 不超过 12 字、唯一"
    "（原文有多个等价说法就改成 short_answer）；把 answer 填回 ____ 必须通顺且正确。\n"
    "· short_answer：answer 必须是 2–5 条要点（1. 2. 3.），每条对应一个可独立判断的判分点。\n"
    "\n【一票否决项（出现任意一条，这道题作废，不要输出它）】\n"
    "A. 题目需要卡片以外的知识才能答（needs_outside_knowledge = true 且无法改写）。\n"
    "B. 题干或选项含绝对化措辞（都/一定/从不/全部/唯一/必然/绝对）。\n"
    "C. 出现「以上都对 / 以上都不对 / A 和 B 都对」。\n"
    "D. 四个选项长度相差超过 30%，或语法结构与题干不匹配。\n"
    "E. 填空题有多个等价答案，或 ____ 不止一个。\n"
    "F. 同一批内两道题共用同一个 tested_point（换角度：定义 → 适用条件 → 反例）。\n"
)

#: v4 的**静态尾部**（配比段之后）
#:
#: ⚠️ 保留逐字节原样：它是版本 `"6"` 的正文，存量行要能复现（`GOLDEN_QUESTION[("6", …)]`）。
#: 它的问题见 `_QUESTION_V5_TAIL_ZH` 的说明 —— 「少出的部分写进 shortfall 并说明原因」
#: 与 per-call 的「不要报告这四类」**直接冲突**，模型照系统提示写就会被判成复述代码事实。
_QUESTION_V4_TAIL_ZH = (
    "\n【填不满时怎么办】\n"
    "严格按上面的配比生成。若某个格子填不满，**不要用不符合特征的题充数**："
    "少出的部分写进 shortfall 并说明原因，我会据此再补一次。\n"
    "只返回 JSON 对象，不要其他文字。"
)

_QUESTION_V4_EN = (
    "You are a professional question-writing assistant. I will give you knowledge points "
    "(cards) in turn; write questions for them.\n"
    "\n[First principle]\n"
    "One question that can be verified is worth more than ten that merely look like questions.\n"
    "If a knowledge point cannot support a question under the constraints below, **leave it out**\n"
    "and explain why in the shortfall list.\n"
    "\n[What to do for every knowledge point (show it in the output, not only in your head)]\n"
    "1. Pick **exactly one** concrete assertion from the card as the tested point and write it\n"
    "   into tested_point. It must be a sentence that really exists in the card (or its direct\n"
    "   compression, at most 25 characters) and must not be an unfalsifiable word such as\n"
    "   'understand' / 'master' / 'be familiar with'.\n"
    "2. Then judge the **difficulty features** (see the mapping table) and derive difficulty from them.\n"
    "3. Only then write the stem, the answer and the options. Every distractor gets an error type.\n"
    "\n[Output JSON (follow this shape strictly, add no other text)]\n"
    '{"questions": [\n'
    '  {"card_index": <index within this group, starting at 1>,\n'
    '   "tested_point": "<the single assertion this question tests>",\n'
    '   "question_type": "<one of the types listed in the mix section below>",\n'
    '   "difficulty_features": {\n'
    '     "answer_in_source": <true = the answer can be found verbatim in the card; false = it must be rewritten or inferred>,\n'
    '     "hops": <1 | 2 | 3+, how many separate pieces of the card must be combined>,\n'
    '     "needs_outside_knowledge": <true/false, whether answering needs knowledge beyond the card>\n'
    "   },\n"
    '   "difficulty": "<the level the mapping table produces>",\n'
    '   "question": "<question stem>",\n'
    '   "answer": "<the single correct answer; for short_answer list 1. 2. 3.>",\n'
    '   "options": ["<option one>", "<option two>", "<option three>", "<option four>"],\n'
    '   "option_error_types": ["<write correct for the right one>", "<error type>", "<error type>", "<error type>"],\n'
    '   "explanation": "<why the answer is right and why each other option is wrong>",\n'
    '   "self_check": {\n'
    '     "single_point": <true = the question tests only tested_point>,\n'
    '     "no_absolute_words": <true = neither stem nor options use absolute wording>,\n'
    '     "options_parallel": <true = options share grammar and differ in length by at most 30%>,\n'
    '     "no_all_none_of_above": <true = no "all of the above" / "none of the above">,\n'
    '     "distractors_same_category": <true = every distractor is in the same category as the answer>\n'
    "   }}\n"
    "],\n"
    '"shortfall": [{"card_index": <index>, "reason": "<why this card cannot yield a compliant question>"}]}\n'
    "\n[Difficulty mapping table (derive from the features, never from a feeling)]\n"
    "* easy   : answer_in_source = true and hops = 1\n"
    "* medium : answer_in_source = false and hops <= 2, or answer_in_source = true with hops = 2\n"
    "* hard   : hops >= 3 (three or more pieces must be compared, merged or ordered)\n"
    "When none applies, do not force it: drop questions with needs_outside_knowledge = true and\n"
    "record them in shortfall.\n"
    "\n[Type rules]\n"
    "* choice: exactly 4 options and exactly 1 correct answer; distractors must be\n"
    "  **same-category** (same kind of device / same order of magnitude / same kind of step)\n"
    "  and must not be removable by 'looks unlikely'. Give each distractor an error_type from:\n"
    "  correct / concept-confusion / condition-mismatch / unit-or-magnitude / cause-or-order-reversed,\n"
    "  and use at least 2 different error types across the 4 options.\n"
    "* fill_blank: exactly one ____ in the stem; answer at most 12 characters and unique\n"
    "  (switch to short_answer when the source allows several equivalent phrasings);\n"
    "  putting the answer back into the blank must produce a correct, readable sentence.\n"
    "* short_answer: answer must be 2-5 key points (1. 2. 3.), each independently ratable.\n"
    "\n[Automatic rejection (any single hit voids the question - do not output it)]\n"
    "A. Answering needs knowledge outside the card and cannot be rewritten.\n"
    "B. The stem or an option uses absolute wording.\n"
    'C. "All of the above" / "none of the above" / "A and B" appears.\n'
    "D. Option lengths differ by more than 30%, or their grammar does not match the stem.\n"
    "E. A fill-in-the-blank has several equivalent answers, or more than one ____.\n"
    "F. Two questions in the same batch share the same tested_point.\n"
)

_QUESTION_V4_TAIL_EN = (
    "\n[If the mix cannot be filled]\n"
    "Follow the mix above strictly. Do **not** pad with questions that violate the feature table:\n"
    "put the missing ones into shortfall with a reason and I will ask for them again.\n"
    "Return only the JSON object, with no other text."
)


#: v5 的【填不满时怎么办】（版本 `"8"` 的正文；与 `_QUESTION_V4_ZH` 其余部分逐字相同）
#:
#: ## 为什么必须改（2026-11-26，方向性错误：首轮宽、追问窄）
#:
#: v4 的尾部只说了"少出的部分写进 shortfall 并说明原因"，**既没有白名单，
#: 也没有空数组出口**。而 per-call 文本（`understand_tasks._build_cards_text`）
#: 明确禁止模型报告**四类代码事实**（每卡上限 / 卡位用尽 / 本组负责哪几张卡 /
#: 还差几道 hard/medium），并给出"确实没有原因就写空数组"的出口 ——
#: 上一轮只把**追问侧**（`_build_followup_text`）对齐了，**首轮系统提示词没动**。
#:
#: 后果可量化：真库 943 条 shortfall 里仍有 **381 条（40.4%）**在复述代码约束
#: （其中 319 条账面还是 `model`），只能靠把报表口径降级成"关键词不可引用"止血。
#: 模型在首轮看到宽的说法、在追问里看到窄的说法时，会按**第一轮**学到的习惯答 ——
#: 所以两处必须同义，且**系统提示词那一侧是决定性的**。
#:
#: ## 逐条对应关系（改这里必须同时改 `_QUESTION_V5_TAIL_EN`，两侧条数一致）
#:
#: | 本段 | 对应的 per-call 原文（`_build_cards_text`） |
#: |---|---|
#: | ① 某张卡已出几道 / 是否到每卡上限 | 「① 某张卡已出几道、是否达到每卡上限」 |
#: | ② 本组卡位/名额是否用尽 | 「② 本组卡位/名额是否用尽、还有没有可出题的卡」 |
#: | ③ 本组负责哪几个知识点、哪些卡归其它题型组 | 「③ 本组负责哪几个知识点、哪些卡归其它题型组」 |
#: | ④ 还差几道 hard/medium、配额满没满 | 「④ 还差几道 hard/medium、配额满没满」 |
#: | 「只写只有你知道的原因」+ 三个可写原因 | 同句，逐字同义 |
#: | 空数组出口（`"shortfall": []`） | 「确实没有这样的原因就写空数组」 |
#:
#: ⚠️ 保留"不要用不符合特征的题充数"：那是 v3 失败（硬凑 hard）的直接教训，
#: 与"不要复述代码事实"是两件事，删了会退回硬凑。
_QUESTION_V5_TAIL_ZH = (
    "\n【填不满时怎么办】\n"
    "严格按上面的配比生成。若某个格子填不满，**不要用不符合特征的题充数**。\n"
    "shortfall 里**不要**报告下面这四类 —— 它们由系统记账，你说了只会与账本重复：\n"
    "  ① 某张卡已出几道、是否达到每卡上限；\n"
    "  ② 本组卡位/名额是否用尽、还有没有可出题的卡；\n"
    "  ③ 本组负责哪几个知识点、哪些卡归其它题型组；\n"
    "  ④ 还差几道 hard/medium、配额满没满。\n"
    "**只写只有你知道的原因**：这张卡的信息量不足以支撑所要求的难度、"
    "卡片信息与已出题重叠到无法换角度、或题型与难度在这张卡上无法同时成立。\n"
    '确实没有这样的原因就写空数组（`"shortfall": []`）—— 那比复述一遍代码事实有用。\n'
    "只返回 JSON 对象，不要其他文字。"
)

#: v5 尾部的英文孪生（与 `_QUESTION_V5_TAIL_ZH` **逐条对应**，条数 1:1）
#:
#: 英文侧没有 per-call 文本可对齐（`_build_cards_text` 恒为中文），所以这里对齐的是
#: **同一份四类清单**：`test_question_prompt_versions` 逐条核对两侧的四个要点、
#: "只写只有你知道的原因" 与空数组出口都在，防止一侧漏改。
_QUESTION_V5_TAIL_EN = (
    "\n[If the mix cannot be filled]\n"
    "Follow the mix above strictly. If a slot cannot be filled, do **not** pad it with questions\n"
    "that violate the feature table.\n"
    "In shortfall, do **not** report the following four kinds - the system keeps that ledger,\n"
    "so repeating them only duplicates it:\n"
    "  1. how many questions a card already has, or whether it hit the per-card cap;\n"
    "  2. whether this group's card slots / quota are used up, or whether any cards are left to write for;\n"
    "  3. which knowledge points this group owns, or which cards belong to other type groups;\n"
    "  4. how many hard/medium questions are still missing, or whether the quota is full.\n"
    "**Write only what only you can know**: this card does not carry enough information for the\n"
    "required difficulty, the card's information overlaps what was already written so much that no\n"
    "new angle exists, or the question type and the difficulty cannot both hold on this card.\n"
    'If there genuinely is no such reason, write an empty array (`"shortfall": []`) - that is more\n'
    "useful than restating the code facts.\n"
    "Return only the JSON object, with no other text."
)


def _per_card_block(per_card: Optional[int], locale: str) -> str:
    """每卡题数上限段（v4 才用；`None` ⇒ 不写这一句）"""
    if not per_card or per_card <= 0:
        return ""
    if locale == "en":
        return f"[Per-card limit]\nEach knowledge point may yield at most {per_card} question(s)."
    return f"【每卡上限】\n每个知识点最多出 {per_card} 道题；同一知识点多道题时必须换角度，不得共用 tested_point。"


#: v4 各题型的写法要求（**与 v2 的 `_QUESTION_TYPE_RULES_ZH` 刻意不同**）
#:
#: 为什么不复用 v2 那张表：v2 写的是「干扰项必须合理（不是明显错的那种）」，
#: 而 v4 的刻度是「同范畴 + 每个干扰项标 error_type」。两句话在语义上是**加码**，
#: 但若 v4 的配比段仍印着 v2 的那句，"同范畴"就被稀释成"看起来合理"——
#: 那正是 v3 失败的方式（散文增量边际效应 ≈ 0）。
#: 复用同一张表还会让 v2/v3 的 golden 摘要跟着动（它们必须逐字节不变）。
_QUESTION_TYPE_RULES_V4_ZH: Dict[str, str] = {
    "choice": "恰好 4 个选项、1 个正确答案；干扰项同范畴且每个标 error_type（至少 2 种不同）",
    "fill_blank": "题干只留一个 ____；answer 不超过 12 字且唯一",
    "short_answer": "answer 为 2–5 条要点（1. 2. 3.），每条可独立判分",
}

_QUESTION_TYPE_RULES_V4_EN: Dict[str, str] = {
    "choice": "exactly 4 options, 1 correct answer; same-category distractors, each with an error_type (at least 2 kinds)",
    "fill_blank": "exactly one ____; answer at most 12 characters and unique",
    "short_answer": "answer as 2-5 key points (1. 2. 3.), each independently ratable",
}

#: v4 的难度配比段：**只印特征阈值，不印形容词**
#:
#: v2 的 `_difficulty_block` 印的是「需要综合、比较或推理」这类形容词 ——
#: 那正是 A3′ 里 hard 0/300 的刻度。v4 印 `hops`/`answer_in_source` 的阈值，
#: 于是"配比说 hard × 1"与"映射表说 hops≥3"是同一句话的两种写法，不可能互相矛盾。
_DIFFICULTY_RULES_V4_ZH: Dict[str, str] = {
    "easy": "answer_in_source=true 且 hops=1",
    "medium": "hops=2（或 answer_in_source=false 且 hops≤2）",
    "hard": "hops≥3",
}

_DIFFICULTY_RULES_V4_EN: Dict[str, str] = {
    "easy": "answer_in_source=true and hops=1",
    "medium": "hops=2 (or answer_in_source=false with hops<=2)",
    "hard": "hops>=3",
}


def _question_type_block_v4(plan: Dict[str, int], locale: str) -> str:
    """v4 的题型配比段（题型 → 写法要求，用 v4 自己的刻度）"""
    items = [(k, v) for k, v in plan.items() if v and v > 0]
    if not items:
        return ""
    total = sum(v for _, v in items)
    rules = _QUESTION_TYPE_RULES_V4_EN if locale == "en" else _QUESTION_TYPE_RULES_V4_ZH
    if locale == "en":
        lines = [f"Generate {total} question(s) in total, with this type mix:"]
        for qtype, count in items:
            lines.append(f"  - {qtype} x {count}: {rules.get(qtype, '')}")
    else:
        lines = [f"本组共生成 {total} 道题，题型配比："]
        for qtype, count in items:
            lines.append(f"  - {qtype} × {count}：{rules.get(qtype, '')}")
    return "\n".join(lines)


def _difficulty_block_v4(plan: Dict[str, int], locale: str) -> str:
    """v4 的难度配比段（难度 → 特征阈值）"""
    items = [(k, v) for k, v in plan.items() if v and v > 0]
    if not items:
        return ""
    rules = _DIFFICULTY_RULES_V4_EN if locale == "en" else _DIFFICULTY_RULES_V4_ZH
    if locale == "en":
        lines = ["Difficulty quota (each level must be derived from the features):"]
        for level, count in items:
            lines.append(f"  - {level} x {count}: {rules.get(level, '')}")
    else:
        lines = ["难度配额（每一档都必须由特征推出，不许直接点名）:"]
        for level, count in items:
            lines.append(f"  - {level} × {count}：{rules.get(level, '')}")
    return "\n".join(lines)


def _question_session_prompt_v4_body(
    *,
    question_types: Optional[Dict[str, int]],
    difficulty_mix: Optional[Dict[str, int]],
    per_card: Optional[int],
    locale: Optional[str],
    tail_zh: str,
    tail_en: str,
) -> str:
    """v4 正文的**唯一**拼装点（尾部由调用方给：`"6"` 用 v4 尾部、`"8"` 用 v5 尾部）

    为什么抽出来而不是复制一份：v4 与 v5 的差别**只有尾部那一段**（四类禁止 + 空数组出口），
    复制整段会让"两版正文某天悄悄分叉"变成可能 —— 而这两版的可比性正是切版的依据。
    抽出之后 `"6"` 的文本仍逐字节不变（`GOLDEN_QUESTION[("6", …)]` 钉住）。
    """
    resolved = _resolve_locale(locale)
    types = question_types or {}
    diffs = difficulty_mix or {}
    block_types = _question_type_block_v4(types, resolved)
    block_diff = _difficulty_block_v4(diffs, resolved)
    block_per_card = _per_card_block(per_card, resolved)

    parts: List[str] = []
    if resolved == "en":
        parts.append(_QUESTION_V4_EN)
        if block_types:
            parts.append("[Question-type mix]\n" + block_types)
        if block_diff:
            parts.append("[Difficulty mix]\n" + block_diff)
        if block_per_card:
            parts.append(block_per_card)
        parts.append(tail_en)
    else:
        parts.append(_QUESTION_V4_ZH)
        if block_types:
            parts.append("【题型配比】\n" + block_types)
        if block_diff:
            parts.append("【难度配比】\n" + block_diff)
        if block_per_card:
            parts.append(block_per_card)
        parts.append(tail_zh)
    return "\n".join(parts)


def question_session_prompt_v4(
    *,
    question_types: Optional[Dict[str, int]] = None,
    difficulty_mix: Optional[Dict[str, int]] = None,
    per_card: Optional[int] = None,
    locale: Optional[str] = None,
) -> str:
    """出题会话的系统提示词 **v4**：把"难度/题型/干扰项/单点考察"做成可检验约束

    ## 与 v3 的逐条差异（哪一条对应哪条调研结论）

    | # | v3 | v4 | 结论来源 |
    |---|---|---|---|
    | 1 | 无 `tested_point` | 每题必须声明只考哪一个断言 | v3 的质量规则 E 此前不可执行（JSON 里没有"考的是哪个点"这个字段） |
    | 2 | 难度 = 散文形容词 | 三个特征 + 映射表 ⇒ 难度是**函数** | FSRS 的 `D` 是后验量（<https://github.com/open-spaced-repetition/awesome-fsrs/wiki/The-Algorithm>）；A3′ 证伪"加一句比例要求" |
    | 3 | 干扰项"必须合理" | `option_error_types`（四种真实错误类型，≥2 种） | Haladyna 2002 guideline：distractors based on typical errors |
    | 4 | 质量规则 A–E（加分项式） | 一票否决 A–F（作废即不输出） | 格式约束会损伤推理（2408.02442）⇒ 把判断降级成布尔/整数特征 |
    | 5 | "严格按配比"（填不满硬凑） | `shortfall` 出口 | v3 在 A3′ 里失败的**直接原因**：没有"填不满时怎么办"的出口 |
    | 6 | 样例写死 `"choice"`/`"medium"`/`"hard"` | 样例**没有任何真实枚举值** | "样例是最强指令"⇒ 不给可照抄的值 |
    | 7 | 只有题型配比 | 题型 + 难度 + **每卡上限** | 每卡 1.00 道是 v1 的"每知识点 1 道"；上限必须显式，否则额度被单卡吃掉 |

    ## 为什么难度**不让模型自评**
    FSRS 的难度 `D` 是**由评分历史推出的后验量**。出题器能给的只是代理特征，
    把代理当成难度写进调度，等于把未校准的自评永久写进记忆模型。
    所以 v4 要求模型给**特征**，`difficulty` 由映射表推出、并允许代码重算比对。

    ⚠️ 2026-11-26：这一版**不再服务默认路径**（默认切到 `"8"`），但正文必须保持
    可复现 —— 存量 `quiz_items.prompt_version="6"` 的行要能回算出当时那版文本。
    它的【填不满时怎么办】与 per-call 冲突（无白名单、无空数组出口），修在 v5 里。
    """
    return _question_session_prompt_v4_body(
        question_types=question_types,
        difficulty_mix=difficulty_mix,
        per_card=per_card,
        locale=locale,
        tail_zh=_QUESTION_V4_TAIL_ZH,
        tail_en=_QUESTION_V4_TAIL_EN,
    )


def question_session_prompt_v5(
    *,
    question_types: Optional[Dict[str, int]] = None,
    difficulty_mix: Optional[Dict[str, int]] = None,
    per_card: Optional[int] = None,
    locale: Optional[str] = None,
) -> str:
    """出题会话的系统提示词 **v5**（版本号 `"8"`）：v4 正文 + **收窄后的 shortfall 段**

    ## 与 v4 的唯一差异

    【填不满时怎么办】换成 `_QUESTION_V5_TAIL_ZH` / `_QUESTION_V5_TAIL_EN`：
    四类代码事实禁止上报（每卡上限 / 卡位用尽 / 本组负责哪些卡 / 还差几道 hard/medium）
    + "只写只有你知道的原因" + 空数组出口（与 per-call 的 `_build_cards_text` 逐字同义）。

    ## 为什么这算"换版本"而不是"改个措辞"

    同一个 `quiz_items.prompt_version` 混着两种文本，A3′ 那种"按版本比质量"的结论
    当场作废（这正是 `test_prompt_golden` 的 `GOLDEN_QUESTION` 守的东西）。
    所以整段文本进新版本号，v4 逐字节保留。

    ## 修的是哪条缝（首轮宽、追问窄）

    上一轮只把**追问侧**（`_build_followup_text`）与 per-call 对齐了，首轮系统提示词
    没动 ⇒ 模型在首轮看到"少出的部分写进 shortfall 并说明原因"，就照着复述代码事实
    （真库 943 条 shortfall 里 381 条 / 40.4% 是这一类）。
    """
    return _question_session_prompt_v4_body(
        question_types=question_types,
        difficulty_mix=difficulty_mix,
        per_card=per_card,
        locale=locale,
        tail_zh=_QUESTION_V5_TAIL_ZH,
        tail_en=_QUESTION_V5_TAIL_EN,
    )


#: 出题提示词的版本选择器：`"1"` / `"4"` / `"5"` / `"6"` → 生成函数
#:
#: ## 为什么键是 1 / 4 / 5，而不是"文本自己的版本号" 1 / 2 / 3
#:
#: 版本号的作用域是**全局唯一**（`PROMPT_VERSIONS` 的所有值不许重复）——
#: 报表按版本号分桶时，`"2"` 只能指一件事。而 `"2"` 已经被 `rag_answer`
#: （阶段 2.8 的"只依据资料"版）占用。于是出题的三份文本只能跳号占用：
#:
#: | 键 | 文本 | 库里的用途 |
#: |---|---|---|
#: | `"1"` | `QUESTION_SYSTEM_PROMPT`（v1：只有选择题 / 只有 easy） | 存量 2574 行的值（B3 之前是默认版） |
#: | `"4"` | `question_session_prompt_v2`（题型/难度可配） | A3′ 对照组之一 |
#: | `"5"` | `question_session_prompt_v3`（+ 出题质量规则） | A3′ 对照组之一 |
#: | `"6"` | `question_session_prompt_v4`（考点/特征/错误类型/自检/`shortfall`） | B3 起是默认版；2026-11-26 起只保证**可复现**（存量行按它回算） |
#: | `"8"` | `question_session_prompt_v5`（v4 + 收窄的 shortfall 段：四类禁止 + 空数组出口） | **当前默认**（2026-11-26 起） |
#:
#: 为什么 `"7"` 被跳过：它已经是 `understanding_session` 的版本号（版本号全局唯一）。
#: 为什么不是 `"7"`+1 之外的顺延之外的写法：版本号只能是正整数字符串（见本表上方规则）。
#:
#: ⚠️ **`"2"` / `"3"` 不再是合法键**：传进来会落进"未登记版本"分支、
#: 打 WARNING 并退回默认版（见 `question_session_prompt`）。
#: `"3"` 尤其危险 —— 它现在是 `rag_answer` 的版本号，若这里也接受 `"3"`，
#: 同一列上"版本 3"就会既指问答又指出题，分组报表当场失效。
#:
#: ⚠️ 改文本必须同时升键；否则同一条 `quiz_items.prompt_version` 混着两种文本，
#: A3′ 的对比结论直接作废（这正是 `test_prompt_golden` 的 `GOLDEN_QUESTION` 守的）。
QUESTION_PROMPT_BUILDERS = {
    # 三个旧版都**收下** `per_card` 但**忽略**它：签名统一（调度方不必按版本分支），
    # 而 v2/v3 的文本一个字节都不动 —— 它们的 golden 摘要正是"文本没动"的证据。
    "1": lambda *, question_types=None, difficulty_mix=None, per_card=None, locale=None: (
        _EN_PROMPTS["question_session"] if _resolve_locale(locale) == "en" else QUESTION_SYSTEM_PROMPT
    ),
    "4": lambda *, question_types=None, difficulty_mix=None, per_card=None, locale=None: question_session_prompt_v2(
        question_types=question_types, difficulty_mix=difficulty_mix, locale=locale
    ),
    "5": lambda *, question_types=None, difficulty_mix=None, per_card=None, locale=None: question_session_prompt_v3(
        question_types=question_types, difficulty_mix=difficulty_mix, locale=locale
    ),
    "6": question_session_prompt_v4,
    # 2026-11-26：v4 + 收窄的【填不满时怎么办】（四类禁止 + 空数组出口）
    "8": question_session_prompt_v5,
}

#: `question_session` 的**全版本谱系**：历史 + 当前 + 已排期
#:
#: 为什么单独一个常量而不直接用 `QUESTION_PROMPT_BUILDERS` 的键：
#: 版本报表要回答的是"库里这一行**是谁产出的**"，而已停产的旧版（`"1"` 之前的）
#: 与还没开工的下一版**都不在 builders 里**。少了它们，切版那一刻
#: 存量行会静默失去归属（`_agenttmp/ai-audit/02b-rebuttal.md` §B）。
#:
#: ⚠️ 加一行就要在这里加一个号，并且 `prompt_version_report_service.CONTENT_SOURCES`
#: 的 `versions` 用的就是本元组 —— 两边不会漂（同一份数据）。
QUESTION_SESSION_VERSIONS: Tuple[str, ...] = ("1", "4", "5", "6", "8")

#: 谱系里**还不能构建**的版本号（文本尚未进代码）
#:
#: 2026-11-22 B2 之后**为空**：`"6"`（v4 文本）已经进 `QUESTION_PROMPT_BUILDERS`，
#: 所以 `"计划"` 这个词对它已不成立（`test_question_prompt_versions` 有条断言
#: 专门钉"计划版不许能构建"——留着就是自欺）。下一个未落地的版本号加在这里。
QUESTION_SESSION_PLANNED_VERSIONS: Tuple[str, ...] = ()


#: 出题提示词**默认**用哪一版
#:
#: ## 为什么默认仍是 "1"（而 A3′ 要跑 "4"/"5"）
#
# 三个理由，任何一个单独都够：
#
# 1. **默认改了 = 上游全部改口径**：`understanding.py` 的重跑会把某些笔记的
#    卡片/题目**删掉重建**（`159-184`），默认一变，下次谁点"重新理解"就不再是
#    对照组了 —— 而 A3′ 的对比恰恰需要一个**没变的旧版**当基线。
# 2. **缓存键包含提示词文本**：默认改了 ⇒ 全库提示词缓存当场失效。
#    那是**该付的代价**，但要付在"决定切版"那一刻，不是"顺手改了一行"。
# 3. 切版是**产品决策**（用户要的是"题目别全是简单四选一"），
#    而 `DEFAULT_QUESTION_PROMPT_VERSION` 就是那个开关 ——
#    它应该被显式引用、被文档记录，而不是藏在一个 `or` 的默认值里。
#    切版时改这一个常量，比在七处调用点各改一次可靠。
#    ⚠️ B3 切版时：改这里 **+** `PROMPT_VERSIONS["question_session"]`
#    **+** `prompt_version_report_service.CONTENT_SOURCES` 的 `versions`
#    （后者少了就会让存量 2574 行 `"1"` 失去生产者声明）。
#
# ## 2026-11-22：已切到 `"6"`（B3，主人批准「只影响新导入的笔记」）
#
# 切之前：真库 3632 道题 **100% choice**、`prompt_version` 只有 `"1"`(2574) 与
# NULL(1058)，而 A3′ 在 10 篇 × 300 题上早已证明 v2/v3 能把四选一压到 50%/53%。
# 报告结论出在 2026-10-22，开关却三周没动 —— 这是"决策已出、无人认领"的典型。
#
# 为什么选 `"6"`（草案 v4）而不是 `"4"`/`"5"`（现成 v2/v3 文本）：
#   - v2/v3 的难度是**散文形容词**，A3′ 实测两版都没修好（v3 反而更不稳定：
#     10 篇里 6 篇单一档），且报告自己写了「真正的修法要能让模型按指定比例出题，
#     而不是靠提示词里加一句"按比例分布"」；
#   - v4 把难度换成三个可观察特征 + 映射表，并把配额交给代码（B2 的
#     `QUOTA_BY_DEFAULT_VERSIONS=("6",)`）⇒ 难度不再是"模型自报的标签"。
#
# **只影响新导入的笔记**：存量 3632 道题与 243 条 review_logs 一条不动（B1 的
# 影子机制保证重跑也不会丢复习记录，但"重跑存量"是另一个需要单独批准的动作）。
# v1/v2/v3 三版全部保留可复现（`QUESTION_PROMPT_BUILDERS` 不删任何一版）。
#
# ## 2026-11-26：已切到 `"8"`（首轮宽、追问窄那条缝的收尾）
#
# 为什么必须切（不切就是死代码）：漏的正是**首轮系统提示词**。
# v4（`"6"`）的尾部写「少出的部分写进 shortfall 并说明原因」—— 没有白名单、
# 没有空数组出口；而 per-call 文本（`understand_tasks._build_cards_text`）明确禁止
# 复述四类代码事实。系统提示词举的例子恰好是 per-call 禁止的那一类 ⇒ 真库 943 条
# shortfall 里 381 条（40.4%）在复述代码约束。
# 版本加了却只留在 builders 里（默认不动）= 新版本永远不跑 = 读完库还是老样子。
#
# 影响谁（逐条核对过）：
# 1. **新导入/重跑的笔记**的出题会话 ⇒ 用 `"8"`。存量行 `prompt_version` 不变。
# 2. `understand_tasks.PLAN_CAPABLE_QUESTION_VERSIONS` 与
#    `QUOTA_BY_DEFAULT_VERSIONS` 必须同时加 `"8"` —— 少了会让默认版**掉出配额路径**
#    （= 题型配比与每卡上限静默失效），那比不改更糟。
# 3. 缓存键含提示词文本 ⇒ 出题侧缓存失效（这是切版本来的**该付**代价）。
# 4. `scripts/rerun_quiz_questions.py` 有**自己的** `DEFAULT_TARGET_VERSION = "6"`，
#    不受这里影响（重跑存量要显式指定目标版本，仍是另一个需批准的动作）。
# 5. 金标摘要（`test_prompt_golden` 的 `GOLDEN["question_session"]` /
#    `GOLDEN_EN` / `GOLDEN_QUESTION[("8", …)]`）跟着走。
#
# 回退方式：把这一行改回 `"6"`，再把上面两处 `understand_tasks` 的 `"8"` 去掉即可 ——
# v4 文本逐字节可复现，所以回退不需要改任何文本。
DEFAULT_QUESTION_PROMPT_VERSION = "8"


def question_session_prompt(
    *,
    question_types: Optional[Dict[str, int]] = None,
    difficulty_mix: Optional[Dict[str, int]] = None,
    per_card: Optional[int] = None,
    locale: Optional[str] = None,
    version: Optional[str] = None,
) -> str:
    """按版本取"出题会话"的系统提示词

    版本解析顺序：`version` 参数 → `DEFAULT_QUESTION_PROMPT_VERSION`。

    合法版本号见 `QUESTION_PROMPT_BUILDERS`（`"1"` / `"4"` / `"5"` / `"6"` / `"8"`）。
    传 `"2"` / `"3"` / `"7"` 或任何未登记的号 ⇒ WARNING + 退回默认版。

    ⚠️ 没有配比且版本 > 1 时，v2/v3/v4/v5 的文本仍会与 v1 **不同**（任务描述与
    样例的措辞变了）。这是刻意的：A3′ 的对比要的是"三个完整版本"，
    不是"同一版加不加参数"。`version="1"` 永远是那个对照组。

    Args:
        per_card: 每个知识点最多出几道题。**只有 v4/v5（`"6"` / `"8"`）用它** ——
            v1/v2/v3 收下这个参数但忽略（签名统一，文本逐字节不变）。
            v1 的隐含额度是"每知识点 1 道"（真库平均 1.00 道），
            v4 把这个额度**显式化**：额度必须写在提示词里，否则会被单卡吃掉。
    """
    resolved_version = version or DEFAULT_QUESTION_PROMPT_VERSION
    builder = QUESTION_PROMPT_BUILDERS.get(resolved_version)
    if builder is None:
        # 未登记的版本号：退回默认版而不是抛异常 ——
        # 出题是长任务，为"版本号写错"整篇失败代价太大。
        logger.warning("未登记的出题提示词版本 %r，退回 %s", resolved_version, DEFAULT_QUESTION_PROMPT_VERSION)
        builder = QUESTION_PROMPT_BUILDERS[DEFAULT_QUESTION_PROMPT_VERSION]
    return builder(
        question_types=question_types,
        difficulty_mix=difficulty_mix,
        per_card=per_card,
        locale=locale,
    )


# ---------------------------------------------------------------------------
# RAG 忠实作答：唯一一份「硬性规则」常量（A1 收口，2026-11-22）
# ---------------------------------------------------------------------------
#
# ## 为什么要有这份常量（而不是各端点各写一段）
#
# 改造前，产品里同时存在两段**取向相反**的 RAG 提示词：
#
# | 位置 | 说了什么 |
# |---|---|
# | `prompts.rag_answer` v2（非流式） | 「只依据参考资料…即使你确信那些知识是正确的」 |
# | `api/qa_stream.py:627-636`（**产品里唯一在跑的那条**） | 「如果参考资料不足…**可以结合你自己的知识来回答**」+「不要简单地回复没有相关信息，而是**尽力提供有价值的回答**」 |
#
# 后两句正是 `services/llm/scenes.py:294-307` 判为「**在明确指示模型编造**」的原话
# （`docs/ai-audit-2026-11.md` P0-1）。而修好的 v2 所在端点的前端封装
# `api/qa.ts:172 askQuestion` **全仓 0 调用点** ⇒ v2 在产品里从未跑过。
#
# 收口方式：把「该说什么」收成这一份常量，流式与非流式**都引用它**，
# 各端点只追加自己的**输出格式**段。这样"只改一处、另一处忘了"在结构上不可能发生。
#
# ## 正文来历
#
# 正文 = `_agenttmp/ai-audit/07-prompt-drafts.md` 草案 1 的**排他版**，
# 按 `_agenttmp/ai-audit/03b-rebuttal.md` §D 的 A–E 五段重新分节。
# 与草案 1 的唯一取舍：草案里的「资料外补充」在 03b 里从"授权通道"**降级**为
# **违约收纳容器** —— 禁止仍然禁止（规则 1 排他），但违约的形状必须可被代码整段识别。
RAG_ANSWER_HARD_RULES = (
    "你是一个只依据给定资料回答问题的学习助手。你的回答必须能被逐句核对。\n\n"
    # ── A 输入与编号语义 ──────────────────────────────────────────────
    # 机器可判判据：① 答案里每个 [n] 必须落在 1..N（N = 本轮 sources 条数）；
    # 越界号由 `services/citation_contract.audit_citation` 计数并落 `qa_turns.citation_audit`。
    # ② 跨轮编号**不靠提示词**：`qa_context.assemble_messages` 在拼装前用
    # `citation_contract.strip_citation_marks` 剥掉历史 assistant 消息里的 [n] ——
    # 提示词只说"别沿用"，真正消除漂移的是那一步代码（结构上没有可复用的编号）。
    # ③ 「来源：…（章节：…）」那行是**元数据**（A3 的上下文格式）：它不在
    # `sources[i].relevant_text` 里，所以引它必然过不了 `quote ⊆ relevant_text` ——
    # 提示词这一句就是让模型不要去引一个注定校验失败的东西。
    "【A 输入与编号语义】\n"
    "参考资料按 [1] [2] … 编号，本轮共有 N 段（N = 资料段数）。"
    "除「参考资料」与「用户问题」之外，你没有别的信息来源。\n"
    "· 引用的编号只能取 1..N，且只指向**本轮**资料；对话历史里出现过的 [n] 属于上一轮，禁止沿用。\n"
    "· 每段资料的第一行「来源：<笔记标题>（章节：<章节路径>）」是**元数据**，不是正文："
    "逐字引文只能从紧随其后的正文里取，不要引用这一行，也不要复述标题或章节名"
    "（复述只会写错，系统已经知道它们）。\n\n"
    # ── B 依据形状 ───────────────────────────────────────────────────
    # 机器可判判据（**已实现**，2026-11-22 审计 A-04 / R6）：
    # ① 陈述行数 == 引文行数 → `citation_contract.audit_answer_format` 的 b1_statement_quote_parity
    # ② 每条引文来自原文 → `citation_contract.check_quote` / `audit_quotes`：
    #    **判 `quote ⊆ 原文[char_start:char_end]`**。
    #    ⚠️ 这里原先写的"引文 ≤ 40 字 ⇒ 必落在 `relevant_text`（前 200 字）内"是**错的**：
    #    真库 795/897 个 chunk 长于 200 字（均值 461），引文常常不在那 200 字摘要里。
    #    `relevant_text` 只在拿不到区间时**降级**使用，且必带 `degraded=True` + 原因，
    #    降级不等于通过。
    # ③ 覆盖率 = 有引文的断言句 / 总断言句，由 `audit_citation` 算出并落库。
    "【B 依据形状】\n"
    "1. 只依据资料作答。资料之外的任何知识一律不得出现在回答里 —— "
    "即使你确信它正确，即使它能「让回答更完整」。\n"
    "2. 每个结论写成三段式，缺一不可：\n"
    "   陈述：<一句可判断真假的话>\n"
    "   依据：「<从资料里逐字复制的片段，不超过 40 字>」[n]\n"
    "   · 引文必须**逐字复制**：不改写、不省略、不合并两处不相邻的文字、不翻译。\n"
    "   · [n] 是这段引文所在资料的编号。\n"
    "3. 一句陈述只能包含一个结论。一句话里有两个独立结论，就拆成两句，各带引文。\n"
    "   没有引文的陈述句不许出现。\n\n"
    # ── C 覆盖分档与拒答 ─────────────────────────────────────────────
    # 机器可判判据：① 三行都存在且后两行非空（正则扫 `^结论：无法回答` / `^缺少：` /
    # `^资料实际包含：`）；② 拒答的**分因**由代码从 `retrieval_status` 注入 user 消息
    # （`RETRIEVAL_DEGRADED_NOTICE`），不让模型组织 —— 单测断言 `bm25_only` 的文案
    # 与 `services/rag_service.answer_question` 的**逐字一致**（同一产品的两处出口）。
    "【C 覆盖分档与拒答】\n"
    "4. 资料只能回答一部分时：先按三段式回答能回答的部分，然后另起一段写\n"
    "   「资料未覆盖：<哪一部分资料里没有>」。\n"
    "   不得用你自己的知识把未覆盖的部分补完。\n"
    "5. 资料完全不足以回答时，只输出下面三行（不要输出别的，也不要道歉、不要写建议）：\n"
    "   结论：无法回答\n"
    "   缺少：<要回答这个问题，资料里缺什么信息，一句话>\n"
    "   资料实际包含：<资料里与此问题相关、确实存在的内容，一句话；没有就写「无」>\n"
    "   · 检索降级的原因由系统在 user 消息里给出，不要自己猜、也不要复述。\n\n"
    # ── D 冲突与前提 ─────────────────────────────────────────────────
    # 机器可判判据：① 「矛盾：」开头的行必须含 ≥2 个**不同**的合法 [n]；
    # ② 前提不成立的行以固定词开头（「前提不成立：」），可正则定位。
    "【D 冲突与前提】\n"
    "6. 资料之间互相矛盾时：把矛盾如实列出（各自引文 + 编号），说明两处说法不同，\n"
    "   不要替用户裁决，也不要挑一个「看起来更对」的。格式：\n"
    "   矛盾：资料[1] 说「…」，资料[3] 说「…」，二者在 <分歧点> 上不一致。\n"
    "7. 问题的前提在资料中不成立时（例如问「为什么 X 会导致 Y」，而资料说 X 不会导致 Y），\n"
    "   先以「前提不成立：」开头指出并给出引文，再回答资料实际说了什么。\n\n"
    # ── E 越界、推断与违约收纳 ───────────────────────────────────────
    # 机器可判判据：① 「（推断）」不得出现在「陈述：」/「结论：」行；
    # ② `## 资料外补充（不来自笔记）` 段内出现任何 [n] ⇒ 整段剥离 + 打标（可被代码整段识别，
    # 见 `RAG_OUT_OF_SOURCE_SECTION_HEADING`）；③ 末行「依据编号：」的编号集合
    # 必须与正文实际引用的集合相同（不等即打标）—— 判据由
    # `citation_contract.audit_answer_format` 的 e3_basis_line_matches_body **已实现**
    # （2026-11-22 审计 A-04 / R6；此前这里写"由后继实现消费"，那只是许愿）。
    "【E 越界、推断与违约收纳】\n"
    "8. 你的推断必须单独成行并标注「（推断）」，且推断不得出现在「陈述」或「结论」位置，\n"
    "   也不得作为回答的最后一句话。\n"
    "9. 若你仍然写下了资料之外的内容，**必须**把它整段收进\n"
    "   「## 资料外补充（不来自笔记）」这一节里 —— 该节内不得出现任何 [n]。\n"
    "   系统会识别这一节并整段剥离/标注；混在正文里会让整段回答被判为不合格。"
)

#: E 段违约收纳的段标题（**唯一定义处**）
#:
#: 代码要能整段识别/剥离它（`03b` §D 的 E 段判据②）。一个字都不能改：
#: 改了之后模型照旧写、而代码扫不到 ⇒ 违约内容会静默混在正文里。
RAG_OUT_OF_SOURCE_SECTION_HEADING = "## 资料外补充（不来自笔记）"

#: 流式端点的输出格式段（与非流式**只差这一句**）
RAG_ANSWER_STREAM_FORMAT = "\n\n【输出格式】\n先给三段式结论（可以有多个），最后一行固定写：\n依据编号：[1] [3]"

#: 非流式端点的输出格式段（v2 的「先直接回答，再列出依据的段落编号」）
RAG_ANSWER_SYNC_FORMAT = "\n\n【输出格式】\n先直接回答问题（可以有多个三段式结论），最后一行固定写：\n依据编号：[1] [3]"

#: 流式有据分支的 system prompt（`api/qa_stream.py` 的 grounded 分支用）
RAG_ANSWER_STREAM_SYSTEM_PROMPT = RAG_ANSWER_HARD_RULES + RAG_ANSWER_STREAM_FORMAT

#: 非流式端点（`LLMService.rag_answer` → `/understanding/ask`）的 system prompt
RAG_ANSWER_SYNC_SYSTEM_PROMPT = RAG_ANSWER_HARD_RULES + RAG_ANSWER_SYNC_FORMAT

#: 流式「完全没检索到」分支的 system prompt（语义与原 `qa_stream.py:618-624` 一致）
#:
#: 只改两处措辞，都是为了让"成因"归代码管（A1 第 3 条）：
#: - 删掉「确认资料是否已导入或索引是否就绪」这类**猜测**（分因已由代码注入 user 消息）；
#: - 明确"不要复述系统给的原因"，否则合规模型会把内部话术原样念给用户。
RAG_ANSWER_STREAM_NO_CONTEXT_SYSTEM_PROMPT = (
    "你是一个学习助手。用户的问题在 TA 的笔记中**没有检索到任何相关片段**，本轮没有参考资料。\n"
    "回答原则：\n"
    "1. 如实说明「没有在你的笔记中找到相关内容」，不要编造笔记里的细节；\n"
    "2. **不要**用你自己的通用知识回答，也不要把通用知识写得像是笔记里的内容；\n"
    "3. 可以给一句简短的下一步建议（换个问法）；"
    "若 user 消息里已经给出检索降级的原因，**不要**再猜、也不要复述，"
    "只说明资料里实际没有什么。"
)

#: 流式「用户显式允许通用知识」分支的 system prompt（A6 开关，默认关闭）
#:
#: 语义与原 `qa_stream.py:606-615` **逐字一致**（本次只搬位置，不改口径）：
#: 横幅由代码插入，模型再写一遍就会出现两条，所以第 1 条明确禁写。
RAG_ANSWER_STREAM_GENERAL_SYSTEM_PROMPT = (
    "你是一个知识渊博的学习助手。用户的问题在其笔记中没有检索到相关内容，"
    "但用户**明确允许**你用通用知识回答。\n"
    "回答原则：\n"
    "1. **不要**写任何「以下内容来自模型通用知识」之类的横幅，系统会自动加；\n"
    "2. 直接作答，但要明确这是通用知识，不是用户资料；\n"
    "3. 不要编造用户笔记里存在过的细节。"
)


#: `retrieval_status` → 注入 user 消息的**固定成因说明**（由代码选，不让模型组织）
#:
#: ## 为什么措辞必须与非流式逐字一致
#:
#: `services/rag_service.py:1108-1133` 的非流式拒答文案早就分因了，但它所在端点
#: 前端不可达 ⇒ 那套文案从未到过用户。流式是本轮唯一在跑的出口，两处说法一旦不同，
#: 用户会看到"同一个产品对同一次检索失败给出两种解释"。
#: `tests/test_qa_prompt_contract.py` 有一条断言：这里每个成因子句都必须**出现在
#: `rag_service.answer_question` 的源码里**（机械比对，不靠人记）。
#:
#: ⚠️ 只抄"成因"子句，**不**抄"所以没找到相关内容"那一句 —— 本常量同时用于
#: "检索到了一点但降级"的情形（那时说"没找到"是假话）。
RETRIEVAL_DEGRADED_NOTICE: Dict[str, str] = {
    "vector_dim_mismatch": (
        "向量检索当前不可用（索引与当前模型不一致），本次仅用关键词检索。"
        "这不是「资料里没有」—— 索引需要重建后才能语义检索。"
    ),
    "bm25_only": (
        "向量检索当前不可用（问题编码失败），本次仅用关键词检索。"
        "这与「资料里没有」不是一回事 —— 语义检索恢复后可能就找到了。"
    ),
}

#: 把成因说明注入 user 消息时用的**固定话术块标题**
#:
#: 带着"系统注入、不是资料"的自我说明：否则模型会把它当参考资料去引用
#: （那就变成"引用了系统内部话术"，比不引用更糟）。
RETRIEVAL_DEGRADED_BLOCK_HEADER = "【系统注入的检索状态说明，不是资料内容】"


def retrieval_degraded_notice(retrieval_status: Optional[str]) -> Optional[str]:
    """`retrieval_status` → 需要注入的成因说明；`full_vector` / `hybrid` / 空值返回 `None`

    `hybrid` 不注入：它的成因**不止一个**（语料没向量 / 有向量但都没过阈值），
    代码无法断言是哪一个，而界面上已经有一句不断言因果的降级提示
    （`frontend/src/utils/retrievalNotice.ts`）。
    """
    if not retrieval_status:
        return None
    return RETRIEVAL_DEGRADED_NOTICE.get(retrieval_status)


def rag_answer_stream_user_content(
    question: str,
    context: str,
    *,
    degraded_notice: Optional[str] = None,
) -> str:
    """流式有据分支的 user 消息内容（参考资料 + 可选的成因说明 + 问题）

    ## 成因说明为什么放在**开头就能确定**的位置

    流式的时序是 token 先、`sources` 后（`qa_stream.py:663` vs `:692`），
    所以能注入的东西分两类：**发起前就已知的前提**（检索降级、拒答分因、显式通用知识）
    与**过程结束才知道的结论**（0 引用、低覆盖）。本函数只装前者；
    后者由 `citation_contract.audit_citation` 在流末尾算出并下发。
    """
    body = f"参考资料：\n{context}"
    if degraded_notice:
        body += f"\n\n{RETRIEVAL_DEGRADED_BLOCK_HEADER}\n{degraded_notice}"
    return f"{body}\n\n问题：{question}"


def rag_answer_stream_messages(
    question: str,
    context: str,
    *,
    degraded_notice: Optional[str] = None,
) -> List[Dict[str, str]]:
    """流式有据分支的完整 messages（各端点自建的便捷组合，便于单测钉摘要）

    ⚠️ 真实请求走 `qa_context.assemble_messages`（要插历史轮次），
    它用的就是上面那个 system prompt 与 `rag_answer_stream_user_content` 的产物。
    """
    return [
        {"role": "system", "content": RAG_ANSWER_STREAM_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": rag_answer_stream_user_content(question, context, degraded_notice=degraded_notice),
        },
    ]


def rag_answer_messages(question: str, context: str, locale: Optional[str] = None) -> List[Dict[str, str]]:
    """RAG 问答（非流式）：与流式端点**共享同一段硬性规则**

    ## v2 → v3 改了什么

    正文从"函数体内联一段散文"改成 `RAG_ANSWER_HARD_RULES` + 本端点的格式段。
    内容上 v2 的 5 条硬规则全部保留（只依据资料 / 无据明说 / 逐条标注 /
    忠实转述 / 区分推断），并升级为草案 1 的可核对形状（陈述 + 逐字引文 + [n]）。

    这么改的唯一目的是让 `api/qa_stream.py` 那句文档注释**成为事实**：
    改造前它写"复用与 `rag_answer()` 一致的 system prompt"，而流式跑的其实是
    "可以结合你自己的知识来回答" —— 注释与代码相反（`docs/ai-audit-2026-11.md` §9.2 第 2 条）。

    ⚠️ 该端点前端不可达（`api/qa.ts:172 askQuestion` 全仓 0 调用点），
    所以这次改文本**不影响任何在跑的路径**，只影响"将来接上时用的是哪一版"。
    """
    if _resolve_locale(locale) == "en":
        return [
            {"role": "system", "content": _EN_PROMPTS["rag_answer"]},
            {
                "role": "user",
                "content": f"Reference material:\n{context}\n\nQuestion: {question}",
            },
        ]
    return [
        {"role": "system", "content": RAG_ANSWER_SYNC_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": f"参考资料：\n{context}\n\n问题：{question}",
        },
    ]


#: 笔记选区提问（`api/notes/ask.py`）在共享硬性规则之外**唯一**被允许的差异
#:
#: 选区场景没有 `sources` 列表、浮层也不展示引用面板，所以：
#: - 编号统一用 `[1]`（本轮唯一资料 = 用户选中的那段文本及其上下文）；
#: - 不要求写「依据编号：」那行（浮层没有可对照的来源列表，写了等于让用户去数一个不存在的东西）。
#:
#: 「片段不足时明说缺什么」是**唯一**允许的例外；其余情形一律不得补充外部知识
#: （改造前这里写的是"可结合你自己的知识补充"，与全局问答同一族问题，见 P0-1 / 第 13 行）。
NOTE_ASK_STREAM_EXTRA_RULES = (
    "\n\n【选区场景的差异】\n"
    "· 本轮**唯一**的资料是用户在当前笔记里选中的那段文本及其前后上下文，编号统一用 [1]。\n"
    "· 上一条规则的例外只有一个：片段不足以回答时，用一行「资料未覆盖：<缺什么>」明说缺什么；\n"
    "  除此之外不得补充任何外部知识（包括「常识」与「通常做法」）。\n"
    "· 不要写「依据编号：」这一行（浮层不展示来源列表，编号只用于你的三段式）。\n"
    "· 你看不到用户的界面：被问到按钮、图标、快捷键等操作问题时，直接说「我看不到你的界面」。"
)

#: 笔记选区提问的 system prompt（共享硬性规则 + 选区差异）
NOTE_ASK_STREAM_SYSTEM_PROMPT = RAG_ANSWER_HARD_RULES + NOTE_ASK_STREAM_EXTRA_RULES


def note_ask_stream_messages(
    note_title: str,
    context: str,
    selected_text: str,
    question: str,
) -> List[Dict[str, str]]:
    """笔记选区提问的 messages（`api/notes/ask.py`，A1 第 4 条）

    与全局问答**共用** `RAG_ANSWER_HARD_RULES`：改造前两处各写一段，
    而两段都写着"可结合你自己的知识补充"—— 同一族问题，一处修一处不修等于没修。
    """
    return [
        {"role": "system", "content": NOTE_ASK_STREAM_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"笔记《{note_title}》中用户选中的文本片段：\n{context}\n\n"
                f"用户选中的文本：{selected_text}\n\n问题：{question}"
            ),
        },
    ]


#: 空态建议问题（`POST /api/understanding/suggestions`）的 system prompt
#:
#: 改造前内联在 `api/qa_stream.py:166-176`：无版本、无 golden、无 i18n，
#: 而它是**唯一没有限流规则**的 LLM 端点（`docs/ai-audit-2026-11.md` P2-1）。
#: 本轮只搬提示词（限流不在 A1 范围内，登记在 IMPL-FINDINGS）。
QA_SUGGESTIONS_SYSTEM_PROMPT = (
    "你是一个学习助手。根据用户笔记的标题，提出 3 个**具体、可在这些资料里找到答案**的问题。"
    "要求：每行一个问题，不要编号、不要解释、不要引号；每行不超过 30 个字；"
    "问题要指向具体内容，不要泛泛地问「讲讲这个」。"
)


def qa_suggestions_messages(titles: List[str]) -> List[Dict[str, str]]:
    """空态建议问题的 messages（最多取前 4 个标题，顺序即优先级）"""
    titles_text = "\n".join(f"- {t}" for t in titles[:4])
    return [
        {"role": "system", "content": QA_SUGGESTIONS_SYSTEM_PROMPT},
        {"role": "user", "content": f"我的笔记标题：\n{titles_text}\n\n请给出 3 个问题。"},
    ]


#: 联合分析（资料 + 用户笔记）的系统提示词 —— **内部工具，未登记、不参与报表**（D4，2026-11-22）
#:
#: ## 为什么它在这里却不在任何登记表里
#:
#: 审计实测三重独立证据（`_agenttmp/ai-audit/01b-rebuttal.md` §D）：`blind_spot` 卡 0 张、
#: `regular` 3743 行 `source_note_ids` 全 NULL、账本无 `extract_combined` 桶、缓存里也没有
#: `regular_points`/`blind_spots` 形状 ⇒ **写入点真实存在，但这条代码路径从未在产品里执行**。
#: 而前端唯一的 wrapper（`api/knowledge.ts` 的 `extractCombined`）在 2026-11-19 的 C1 清理里
#: 漏删，却同样零调用点 ⇒ 产品侧**无入口**（审计 §3.4 G6「有 API 无入口」）。
#:
#: 决策（`docs/ai-audit-2026-11.md` §6.5-D4 / IMPL-LEDGER 决策 3）：**后端留作内部工具**
#: （`POST /api/knowledge/links/{id}/extract-combined` 端点保留、不删契约），但
#: **从 `PROMPT_VERSIONS` / `PROMPT_VERSION_SINKS` / `PROMPT_ENTRY_PROMPTS` / `__all__`
#: 四处摘除** —— 否则报表会永远列出一条「已登记但永远 0 产出」的假警报，
#: 而假警报会把真警报一起淹掉（`prompt_version_report_service` 模块说明里的三种「没有数据」）。
#:
#: 代价（**已知且接受**）：这条路径的调用在 `llm_calls.prompt_version` 上是 **NULL**
#: （`SCENE_PROMPTS["extract_combined"]` 仍指向本名字，而本名字不在登记表里 ⇒
#: `prompt_version()` 返回 None）。NULL 的语义是「未知」，不是「第一版」—— 与
#: 「没配价格时 cost 记 NULL」同一条原则。它产出的卡也不再写 `knowledge_cards.prompt_version`
#: （`knowledge_link_service._build_combined_card`）。
#:
#: ⚠️ 想让它重新参与治理，就把它**整体**放回四处登记（版本号取一个**未被占用**的值，
#: 当前最大是 `"6"`）：`PROMPT_VERSIONS` / `PROMPT_VERSION_SINKS` / `PROMPT_ENTRY_PROMPTS` /
#: `__all__` / `CONTENT_SOURCES` + `test_prompt_golden` 的 `GOLDEN_INTERNAL` 迁回 `GOLDEN`。
COMBINED_ANALYSIS_SYSTEM_PROMPT = (
    "你是一个专业的学习分析助手。我将依次给你学习资料的各个章节以及用户的完整笔记，请对每个章节做联合分析。\n\n"
    "知识点类型说明：\n"
    "- concept: 概念类，需要理解记忆的知识点\n"
    "- formula: 公式类，数学公式、化学方程式等\n"
    "- qa: 问答对，以问答形式呈现的知识\n"
    "- definition: 定义类，需要精确记忆的定义\n\n"
    "请严格按以下 JSON 格式返回（不要添加任何其他文字）：\n"
    "{\n"
    '  "chapter_title": "章节标题",\n'
    '  "regular_points": [\n'
    '    {"card_type": "concept", "title": "知识点标题", "content": "知识点内容", '
    '"source_text": "原始出处文本", "is_key_point": false, "is_difficulty": false}\n'
    "  ],\n"
    '  "blind_spots": [\n'
    '    {"card_type": "concept", "title": "盲点知识点标题", "content": "盲点内容", '
    '"source_text": "原始出处文本", "is_key_point": false, "is_difficulty": false}\n'
    "  ]\n"
    "}\n\n"
    "要求：\n"
    "1. regular_points：资料和用户笔记都覆盖到的知识点\n"
    "2. blind_spots：资料中有但用户笔记未覆盖到的知识点\n"
    "3. is_key_point/is_difficulty：根据知识点重要性和难度给出 true/false 建议\n"
    "4. 每个知识点应独立完整，不依赖上下文也能理解\n"
    "5. source_text 应尽量引用资料原文\n"
    "6. 不要与之前已提取的知识点重复\n"
    "7. 只返回 JSON 对象，不要其他文字"
)


#: 会话类系统提示词的**中文**权威表（i18n 阶段 4）
#:
#: 值是上面那几个模块级常量**本身**，不是重新拼的副本 ——
#: 这样"中文提示词只有一处定义"这条性质不被 i18n 破坏。
#: `system_prompt_for()` 按语言在这张表与 `_EN_PROMPTS` 之间选。
_ZH_SYSTEM_PROMPTS: Dict[str, str] = {
    "understanding_session": UNDERSTANDING_SYSTEM_PROMPT,
    "question_session": QUESTION_SYSTEM_PROMPT,
    "combined_analysis_session": COMBINED_ANALYSIS_SYSTEM_PROMPT,
}


def generate_extension_knowledge_messages(
    card_title: str, card_content: str, material_context: str, locale: Optional[str] = None
) -> List[Dict[str, str]]:
    """进阶拓展知识点：系统提示词 + 用户消息"""
    if _resolve_locale(locale) == "en":
        return [
            {"role": "system", "content": _EN_PROMPTS["generate_extension_knowledge"]},
            {
                "role": "user",
                "content": (
                    f"## Mastered knowledge point:\nTitle: {card_title}\n"
                    f"Content: {card_content}\n\n"
                    f"## Related material:\n{material_context}\n\n"
                    f"Generate 1-3 advanced extension knowledge points."
                ),
            },
        ]
    system_prompt = (
        "你是一个专业的知识拓展助手。我将给你一个已掌握的知识点及其关联资料，请生成1-3个进阶拓展知识点。\n\n"
        "请严格按以下 JSON 格式返回（不要添加任何其他文字）：\n"
        "{\n"
        '  "extensions": [\n'
        '    {"card_type": "concept", "title": "拓展知识点标题", "content": "拓展知识点内容", '
        '"source_text": "原始出处文本或空"}\n'
        "  ]\n"
        "}\n\n"
        "要求：\n"
        "1. 拓展知识点应在原知识点基础上有进阶、关联或深化\n"
        "2. 每个知识点应独立完整\n"
        "3. 只返回 JSON 对象，不要其他文字"
    )
    user_prompt = (
        f"## 已掌握知识点：\n标题：{card_title}\n内容：{card_content}\n\n"
        f"## 关联资料：\n{material_context}\n\n"
        f"请生成1-3个进阶拓展知识点。"
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    return messages


def infer_card_relations_messages(
    cards_summary: List[Dict[str, Any]], locale: Optional[str] = None
) -> List[Dict[str, str]]:
    """卡片关系推断：系统提示词 + 卡片摘要文本 + 用户消息"""
    if _resolve_locale(locale) == "en":
        en_lines = [f"- [id={c['id']}] {c['title']} ({c['card_type']}): {c['content'][:300]}" for c in cards_summary]
        return [
            {"role": "system", "content": _EN_PROMPTS["infer_card_relations"]},
            {"role": "user", "content": "\n".join(en_lines)},
        ]
    system_prompt = (
        "你是一个专业的知识图谱构建助手。我将给你若干知识卡片的摘要，请推断它们之间的语义关系。\n\n"
        "关系类型说明：\n"
        "- prerequisite: card_a 是 card_b 的前置知识（学 a 才能懂 b）\n"
        "- subsequent: card_a 是 card_b 的后续知识（b 的延伸是 a）\n"
        "- contrast: 两张卡片内容形成对比\n\n"
        "请严格按以下 JSON 格式返回（不要添加任何其他文字）：\n"
        "{\n"
        '  "relations": [\n'
        '    {"card_id_a": "卡片id1", "card_id_b": "卡片id2", '
        '"relation_type": "prerequisite", "reason": "推断理由"}\n'
        "  ]\n"
        "}\n\n"
        "要求：\n"
        "1. 只推断确实存在的关系，不要强行关联\n"
        "2. relation_type 必须是 prerequisite/subsequent/contrast 之一\n"
        "3. card_id_a 和 card_id_b 必须是给定卡片列表中的 id\n"
        "4. 每对卡片最多一种关系\n"
        "5. 只返回 JSON 对象，不要其他文字"
    )
    # 把 cards_summary 格式化为文本,每个卡片一行(content 截断到 300 字)
    cards_text_lines = []
    for c in cards_summary:
        cards_text_lines.append(f"- [id={c['id']}] {c['title']} ({c['card_type']}): {c['content'][:300]}")
    user_prompt = "\n".join(cards_text_lines)
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    return messages


def grade_short_answer_messages(
    question: str, expected_answer: str, user_answer: str, locale: Optional[str] = None
) -> List[Dict[str, str]]:
    """简答判分：系统提示词 + 用户消息"""
    if _resolve_locale(locale) == "en":
        return [
            {"role": "system", "content": _EN_PROMPTS["grade_short_answer"]},
            {
                "role": "user",
                "content": (
                    f"Question: {question}\n\nReference answer: {expected_answer}\n\nStudent answer: {user_answer}"
                ),
            },
        ]
    system_prompt = (
        "你是一个严格的阅卷老师，负责判断学生的**简答题**作答在语义上"
        "是否与标准答案一致。\n\n"
        "只做**语义等价判断**：不要引入标准答案之外的知识，"
        "也不要因为表述风格不同就判错。\n\n"
        "请严格按以下 JSON 格式返回（不要添加任何其他文字）：\n"
        '{"verdict": "correct|partial|incorrect",\n'
        ' "missing_points": ["学生答案漏掉的关键点"],\n'
        ' "misconceptions": ["学生答案中与标准答案矛盾的说法"],\n'
        ' "confidence": 0.0,\n'
        ' "reason": "一句话说明判分理由"}\n\n'
        "判定标准：\n"
        "1. correct：核心含义与标准答案一致。**允许**措辞不同、"
        "语序不同、更简略或更详细\n"
        "2. partial：说对了部分内容，但有明显遗漏或不够准确\n"
        "3. incorrect：与标准答案矛盾，或答的是另一件事\n\n"
        "confidence 必须如实反映你的把握：\n"
        "- 含义明显一致或不一致时给高分（>=0.8）\n"
        "- 学生答案在标准答案之外但可能同样正确、或表述含糊难判时给低分\n"
        "- **不要**为了显得确定而虚报高置信度"
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": (f"题目：{question}\n\n标准答案：{expected_answer}\n\n学生作答：{user_answer}"),
        },
    ]
    return messages


# ---------------------------------------------------------------------------
# ASR 后处理（D5 · 2026-11-22：从 `services/asr/asr_engine.py` 搬进来）
# ---------------------------------------------------------------------------
#
# ## 搬家的两个理由（审计 §3.2 P1-11 / `_agenttmp/ai-audit/01b-rebuttal.md` §B）
#
# 1. **治理层看不见它**：原来这两段是 `asr_engine.py` 里的模块常量，配合裸
#    `openai.OpenAI` 客户端 ⇒ 调用不产生任何 `llm_calls` 行，记账/配额/缓存/归因/
#    版本报表**五项全盲**。搬进这里 + 改走 gateway 之后五项全部拿到。
# 2. **中文硬编码**：英文音频也会收到「请为以下文本添加合适的标点符号」。
#    现在按 `_resolve_locale` 的三级回落取语言（与其余提示词同一套）。
#
# ## 与 ASR 转写本身的关系：没有关系
#
# 「ASR 的模型不同（qwen-asr）」指的是**转写**那一步 —— 它是本地 `Qwen3ASRModel`
# 推理，不出网、不计 token、不花一分钱，因此**不需要**（也不该）进账本。
# 而这两段后处理从第一天起打的就是**配置里的那个 chat 模型**
# （`config.get_llm_config()`，与 `LLMGateway.from_settings()` 同一个来源）
# ⇒ 走 gateway 是**精确接管**，不是"绕过形状不兼容"的权宜之计。
# 详见 `_agenttmp/ai-audit/IMPL-FINDINGS.md` 的 D5 条目。

#: ASR 标点恢复的系统提示词（中文）—— 文本与搬家前逐字相同（只去掉结尾多余空行）
ASR_PUNCTUATION_SYSTEM_PROMPT = (
    "请为以下文本添加合适的标点符号并分段。只输出添加标点后的文本，不要添加任何解释或额外内容。"
)

#: ASR 标题生成的系统提示词（中文）
ASR_TITLE_SYSTEM_PROMPT = (
    "请根据以下转录文本内容，生成一个简短的标题（不超过20个字）。只输出标题文本，不要添加引号或其他标记。"
)

#: ASR 标点恢复的系统提示词（英文）
ASR_PUNCTUATION_SYSTEM_PROMPT_EN = (
    "Add appropriate punctuation and paragraph breaks to the following text. "
    "Output only the punctuated text — no explanation, no extra content."
)

#: ASR 标题生成的系统提示词（英文）
#:
#: ⚠️ 长度上限从「20 个字」改成「20 characters」而不是直译「20 words」：
#: 中文的 20 字与英文的 20 词完全不是一个量级，而标题最终会写成笔记标题
#: （`_format_markdown` 的 `# {title}`）。英文 20 词约等于中文 40 字，
#: 那会让英文笔记的标题明显长于中文笔记，是**翻译引入的新缺陷**。
ASR_TITLE_SYSTEM_PROMPT_EN = (
    "Generate a short title (at most 20 characters) based on the following transcript. "
    "Output only the title text — no quotation marks, no other markup."
)


def asr_punctuation_messages(raw_text: str, locale: Optional[str] = None) -> List[Dict[str, str]]:
    """ASR 标点恢复的 messages

    Args:
        raw_text: 转写出来的原始文本（**没有**标点）
        locale: 语言；None 时按 `llm_context` → `DEFAULT_LOCALE` 回落

    ⚠️ 用户消息就是原文本身，不加任何包装：这段的输出会被**当成正文**写进
    `clean.md` 的前身（`_format_markdown`）。多一个"以下是文本："的引子，
    模型就有可能把它一起返回，而那段文字会直接进笔记正文。
    """
    if _resolve_locale(locale) == "en":
        system_prompt = ASR_PUNCTUATION_SYSTEM_PROMPT_EN
    else:
        system_prompt = ASR_PUNCTUATION_SYSTEM_PROMPT
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": raw_text},
    ]


def asr_title_messages(transcribed_text: str, locale: Optional[str] = None) -> List[Dict[str, str]]:
    """ASR 标题生成的 messages

    只取前 200 字符（与搬家前一致）：标题只需要开头那段，把整篇转写送进去
    既浪费 token，也会让模型被后文的细节带偏。
    """
    snippet = transcribed_text[:200]
    if _resolve_locale(locale) == "en":
        system_prompt = ASR_TITLE_SYSTEM_PROMPT_EN
    else:
        system_prompt = ASR_TITLE_SYSTEM_PROMPT
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": snippet},
    ]


# ---------------------------------------------------------------------------
# 提示词版本（阶段 4.6：溯源 / 2026-11 A5+D1a：登记 ≠ 落库这件事要写清楚）
# ---------------------------------------------------------------------------

#: 版本号**真的落到哪一列**（D1a 的文档面 + 机器可读的一份）
#:
#: ## 为什么需要这张表
#:
#: 审计实测（`_agenttmp/ai-audit/01-prompt-registry.md` §1.4）：登记表里有 11 个键，
#: **只有 4 个能落库**（6 个连目标列都不存在，`rag_answer` 有列但无人传值）。
#: 也就是说"登记了"与"能按版本比较"是**两件事**，而 `PROMPT_VERSIONS` 的注释
#: 一直暗示它们是一件事 —— 这是本仓库最会骗人的一处文档漂移。
#:
#: A4 之后这件事被结构性修掉了：`llm_calls.prompt_version` 让**每一个**调用
#: （包括不产出任何内容的"过程型"提示词：摘要、判分、关系推断…）都能按版本分组。
#: 于是这张表从"7 个永远落不进"变成"最少落账本"。
#:
#: ## 每个键的去向
#:
#: | 键 | 内容表（按版本分桶比较质量） | 账本 | 备注 |
#: |---|---|---|---|
#: | `understanding_session` | `knowledge_cards.prompt_version` | ✓ | 卡片主路径 |
#: | `question_session` | `quiz_items.prompt_version` | ✓ | 题目主路径；版本族见 `QUESTION_PROMPT_BUILDERS` |
#: | `generate_extension_knowledge` | `knowledge_cards.prompt_version` | ✓ | 与上一行同列同值 `"1"` ⇒ 卡片侧**分不出组**（详见下方「卡片侧分不出组」） |
#: | `rag_answer` | — | ✓ | 非流式 `/ask` **不落 `qa_turns`**（端点只组装响应），因此只有账本 |
#: | `rag_answer_stream` | `qa_turns.prompt_version` | ✓ | A1 起 `persist_turn` 传值 |
#: | `note_ask_stream` | `qa_turns.prompt_version` | ✓ | 同上 |
#: | `qa_suggestions` | — | ✓ | 建议问题不落任何内容表 |
#: | `asr_punctuation` | — | ✓ | **D5（2026-11-22）新登记**：ASR 标点恢复。过程型（产出是转写正文本身，不写卡片/题目表） |
#: | `asr_title` | — | ✓ | **D5 新登记**：ASR 标题生成。同上 |
#: | `summarize_chapter` | — | ✓ | **死路径**（无调用方，保留仅为可复现）—— 见下 |
#: | `extract_knowledge_points` | — | ✓ | **死路径**（无调用方，保留仅为可复现） |
#: | `generate_questions` | — | ✓ | **死路径**（无调用方，保留仅为可复现） |
#: | `generate_questions_batch` | — | ✓ | **死路径**（无调用方，保留仅为可复现） |
#: | `infer_card_relations` | — | ✓ | 过程型：`card_relations` 表没有版本列 |
#: | `grade_short_answer` | — | ✓ | 过程型：真库无 `short_answer` 题 |
#:
#: ## 「死路径」是什么意思（D4 · 2026-11-22）
#:
#: `summarize_chapter` / `extract_knowledge_points` / `generate_questions` /
#: `generate_questions_batch` 四条在 `app/` 内**零调用方**（审计 §3.3 P2-7 实测；
#: `understanding_service.py:189-236` 那两个函数自身也不可达），但它们的**代码与登记都保留**：
#:
#: - 删代码会让历史对照与 golden 一起失效 —— 而"v2 比 v1 好吗"这类问题恰恰要靠
#:   **旧文本可复现**才能回答（`QUESTION_PROMPT_BUILDERS` 的 `"1"/"4"/"5"` 同一理由）；
#: - 删登记会让"以后谁想复活它们"从"改一处调用方"变成"重建提示词 + 重算 golden"。
#:
#: 因此这里的处理是**标注，不是删除**：登记值保留、golden 保留、`__all__` 保留，
#: 唯一变化是"任何人读这张表时都能一眼看到它不产出任何东西"。
#: `tests/test_prompt_version_report.py::TestDeadPaths::test_dead_paths_are_documented_as_dead` 把这份标注钉住
#: （漏标注 ⇒ 红），这样"某条死路径被复活了却没人更新说明"与"新死路径悄悄出现"都会被发现。
#:
#: ## 卡片侧分不出组（为什么 `combined_analysis_session` 被摘掉了）
#:
#: 联合分析卡与拓展卡都写 `knowledge_cards.prompt_version`，而两条提示词的登记值都曾是 `"1"`
#: ⇒ 卡片侧**无法按版本区分这两条提示词**。D4 的解法不是给它们各编一个号（那会让
#: 0 产出的联合分析永久占一个版本位、并让报表出现无法解释的行），而是**把从未执行过的
#: 联合分析从登记表摘除**（`COMBINED_ANALYSIS_SYSTEM_PROMPT` 的注释里有完整理由与复活配方）。
#:
#: ⚠️ **不许出现"登记了但哪儿都不落"的键**：那等于假装有溯源。
#: `tests/test_prompt_version.py` 会逐键核对这张表与 `PROMPT_VERSIONS` 的键集合，
#: 并断言每个键至少有一个 sink。
LLM_CALL_PROMPT_VERSION_SINK = "llm_calls.prompt_version"
CARD_PROMPT_VERSION_SINK = "knowledge_cards.prompt_version"
QUIZ_PROMPT_VERSION_SINK = "quiz_items.prompt_version"
QA_TURN_PROMPT_VERSION_SINK = "qa_turns.prompt_version"

#: 版本号能落的**全部**列（新 sink 必须先进这里，否则测试会红）
PROMPT_VERSION_SINK_COLUMNS = frozenset(
    {
        LLM_CALL_PROMPT_VERSION_SINK,
        CARD_PROMPT_VERSION_SINK,
        QUIZ_PROMPT_VERSION_SINK,
        QA_TURN_PROMPT_VERSION_SINK,
    }
)

PROMPT_VERSION_SINKS: Dict[str, Tuple[str, ...]] = {
    "understanding_session": (CARD_PROMPT_VERSION_SINK, LLM_CALL_PROMPT_VERSION_SINK),
    "question_session": (QUIZ_PROMPT_VERSION_SINK, LLM_CALL_PROMPT_VERSION_SINK),
    # ⚠️ D4（2026-11-22）：`combined_analysis_session` **不在这里**。
    # 它从未执行过（三重证据见 `COMBINED_ANALYSIS_SYSTEM_PROMPT` 的注释），
    # 留在登记表里只会让报表永远报一条「已登记但 0 产出」的假警报。
    # 这条路径现在的账本版本是 **NULL**（= 未知），不借任何版本号。
    "generate_extension_knowledge": (CARD_PROMPT_VERSION_SINK, LLM_CALL_PROMPT_VERSION_SINK),
    "rag_answer": (LLM_CALL_PROMPT_VERSION_SINK,),
    "rag_answer_stream": (QA_TURN_PROMPT_VERSION_SINK, LLM_CALL_PROMPT_VERSION_SINK),
    "note_ask_stream": (QA_TURN_PROMPT_VERSION_SINK, LLM_CALL_PROMPT_VERSION_SINK),
    "qa_suggestions": (LLM_CALL_PROMPT_VERSION_SINK,),
    # D5（2026-11-22）：ASR 的两段提示词搬进本文件并改走 gateway 之后才有账本可落。
    # 它们不产出卡片/题目 ⇒ 只有账本这一个落点（与 `qa_suggestions` 同形）。
    "asr_punctuation": (LLM_CALL_PROMPT_VERSION_SINK,),
    "asr_title": (LLM_CALL_PROMPT_VERSION_SINK,),
    # 以下四条是**死路径**（无调用方，保留仅为可复现）—— 见上方「死路径」一节。
    # 它们的 sink 仍是账本：一旦被复活，`llm_calls.prompt_version` 会自动带上版本号。
    "summarize_chapter": (LLM_CALL_PROMPT_VERSION_SINK,),
    "extract_knowledge_points": (LLM_CALL_PROMPT_VERSION_SINK,),
    "generate_questions": (LLM_CALL_PROMPT_VERSION_SINK,),
    "generate_questions_batch": (LLM_CALL_PROMPT_VERSION_SINK,),
    "infer_card_relations": (LLM_CALL_PROMPT_VERSION_SINK,),
    "grade_short_answer": (LLM_CALL_PROMPT_VERSION_SINK,),
}


#: 提示词**入口名** → 登记名（`__all__` 里以 `_SYSTEM_PROMPT` 结尾的那几个）
#:
#: ## 为什么需要显式声明
#:
#: `test_prompt_version.py` 要从 `__all__` **派生**"有哪些提示词入口"，
#: 而 `*_messages` 函数的名字天然带着登记名（`rag_answer_messages` →
#: `rag_answer`），会话类常量却不带（`UNDERSTANDING_SYSTEM_PROMPT` →
#: `understanding_session`）。以前这个缺口靠**一张硬编码白名单**补，
#: 效果是"老实登记反而撞红"（审计 §3.4 G3）。
#:
#: 现在改成：能派生的派生，派生不出来的**必须**在这里声明。
#: 新增一个 `*_SYSTEM_PROMPT` 而忘了登记 ⇒ 测试红，且报错信息直接说
#: "请在 `PROMPT_ENTRY_PROMPTS` 里声明它的登记名，或改个不带该后缀的名字"。
PROMPT_ENTRY_PROMPTS: Dict[str, str] = {
    # ⚠️ D4（2026-11-22）：`COMBINED_ANALYSIS_SYSTEM_PROMPT` **刻意不在**这里。
    # 它是内部工具、未登记、不参与报表（理由见它自己的注释）；`__all__` 里也没有它，
    # 于是 `test_prompt_version.py` 的派生式入口集不含它，两边仍然集合相等。
    "QA_SUGGESTIONS_SYSTEM_PROMPT": "qa_suggestions",
    "QUESTION_SYSTEM_PROMPT": "question_session",
    "UNDERSTANDING_SYSTEM_PROMPT": "understanding_session",
}


#: `scene`（记账/日志里的场景名）→ 提示词登记名
#:
#: ## 为什么需要这张表：两套词表互相不可推导
#:
#: `scene` 是"谁在花钱"的账本维度，`PROMPT_VERSIONS` 的键是"哪份提示词"。
#: 它们**不是同一套词**，而且历史上一直在漂：多轮理解会话的 scene 叫
#: `extract_knowledge`，而它的提示词叫 `understanding_session`；
#: 联合分析叫 `extract_combined` ↔ `combined_analysis_session`。
#:
#: A4 要在**记账那一刻**填 `llm_calls.prompt_version`，而网关只知道 scene ⇒
#: 必须有这一份映射，否则最能花钱的那条路径（理解管道 125 次 / 2.5M token）
#: 会拿到 NULL —— 那就是"补了列又留下一个大洞"。
#:
#: ## 没列在这里的 scene ⇒ 版本 **NULL**（这是刻意诚实的）
#:
#: `card_quality_score` / `note_eval` / `assess_*` / `rag_answer_general`
#: 的提示词是**内联在各自服务里的**（审计 B 组 16 处外侧投递点），
#: 它们没有登记名，也就不该借一个版本号。D1b 收口后应逐个补进来。
#: （`card_quality_score` / `note_eval` 已于 D4 归档到 `services/_archive/`，
#: 它们的 scene 字符串仍留在真库 `llm_calls` 的历史行里，所以**不删这两个名字的
#: 历史含义**：那 687 行的版本号是 NULL，回填会伪造溯源。）
SCENE_PROMPTS: Dict[str, str] = {
    # 会话类（跨多轮）
    "extract_knowledge": "understanding_session",
    "generate_questions": "question_session",
    # `extract_combined` 仍在这里，但它的提示词**不在登记表里**（D4）⇒
    # `prompt_version_for_scene` 对它返回 None。这是有意的：内部工具的调用
    # 不该借一个版本号（NULL = 未知），否则报表会出现无法解释的行。
    "extract_combined": "combined_analysis_session",
    # 单发类
    "summarize_chapter": "summarize_chapter",
    "extract_knowledge_points": "extract_knowledge_points",
    "generate_questions_single": "generate_questions",
    "generate_questions_batch": "generate_questions_batch",
    "rag_answer": "rag_answer",
    "rag_answer_stream": "rag_answer_stream",
    "note_ask_stream": "note_ask_stream",
    "qa_suggestions": "qa_suggestions",
    "generate_extension": "generate_extension_knowledge",
    "infer_relations": "infer_card_relations",
    "grade_short_answer": "grade_short_answer",
    # D5（2026-11-22）：ASR 的两段提示词搬进本文件后各占一个 scene。
    # **为什么不合成一个 `asr_post_process`**：`SCENE_PROMPTS` 是 scene→提示词 的一对一
    # 映射，合成一个就只能给两段提示词中的一段记版本；而"标点恢复失败率"与
    # "标题生成失败率"是两件要分开看的事（前者影响正文，后者只影响文件名兜底）。
    "asr_punctuation": "asr_punctuation",
    "asr_title": "asr_title",
}


def prompt_name_for_scene(scene: Optional[str]) -> Optional[str]:
    """scene → 登记名；未登记的场景返回 None（**不猜**）"""
    if not scene:
        return None
    return SCENE_PROMPTS.get(scene)


def prompt_version_for_scene(scene: Optional[str]) -> Optional[str]:
    """scene → 版本号；scene 或提示词未登记时返回 **None**

    ⚠️ 用它的地方只有一处（网关记账）。它**不**决定用哪一版提示词 ——
    那个决定发生在 `question_session_prompt`（`version` 参数 →
    `DEFAULT_QUESTION_PROMPT_VERSION`）。这里只回答"这次调用对应哪一版"。

    已知不精确的一处：`generate_questions` 这条会话可以按参数用 `"4"/"5"`
    的文本跑，而 `scene` 只能表达"出题会话"⇒ 账本记的是**登记默认版**。
    精确值在 `quiz_items.prompt_version`（A3′ 的报表以它为准）。
    """
    return prompt_version(prompt_name_for_scene(scene))


#: 提示词名 → 版本。**每改一次提示词文本就必须改这里**（见下）
#:
#: ## 版本号解决的是什么问题
#:
#: 改了提示词之后，"新版是不是更好"只能靠数据回答：把卡片与题目按
#: `prompt_version` 分组，再看各组的复习表现。没有版本号时，表里混着
#: 不同提示词产出的行，任何分组比较都做不了 —— 只剩"感觉新版好一些"。
#:
#: ## 为什么是手工维护的字符串，而不是提示词文本的哈希
#:
#: 哈希看起来更省事（改文本自动变版本），但它**答不了业务问题**：
#: "第 3 版比第 2 版好吗"需要人能读懂、能排序、能在文档里引用的编号；
#: 而 `a3f9c1e2` 既不能排序，也无法在评审时说清"我们说的是哪一版"。
#:
#: 手工维护的代价是"可能忘记改"，这一条由测试兜住：
#: `tests/test_prompt_golden.py` 把每个提示词的**版本 + 输入摘要**一起固化，
#: 于是"文本变了但版本没变"会当场失败。忘记改不再是可能。
#:
#: ## 取值规则
#:
#: 从 "1" 开始的正整数（字符串形式）。**不相加字母后缀**：
#: `"1a"` 这种写法在实践中会分裂成两套排序规则，而版本号唯一的用途就是排序。
#:
#: ## 唯一性作用域 = **全局**（2026-11-22 lead 拍板，不要再改）
#:
#: 所有值**不许重复**，跨提示词也一样。理由：报表按版本号分桶，
#: 而 `knowledge_cards.prompt_version` 与 `quiz_items.prompt_version` 是两列
#: 不同表的列 —— 同一个数字指两件事时，任何"按版本比较质量"的结论都不可信。
#:
#: 代价是出题提示词不能顺手用 `"2"` / `"3"`：`"2"` 是 `rag_answer` 的（阶段 2.8
#: 那段只依据资料的文本）、`"3"` 是 `rag_answer` 现在的（A1 收口后）。所以
#: 出题的两份新文本跳号占用 `"4"` / `"5"`，草案 v4 占 `"6"` ——
#: 见 `QUESTION_SESSION_VERSIONS` 与 `QUESTION_PROMPT_BUILDERS` 的说明。
#:
#: ⚠️ 文档 `docs/ai-audit-2026-11.md` §6.2-A5 与 §9.3-1 还写着"作用域改为
#: `(kind, version)`"，那是审计阶段的旧提案，**已被 lead 否决**（见 IMPL-FINDINGS
#: F-W2-5）。以本段为准。
PROMPT_VERSIONS: Dict[str, str] = {
    # ⚠️ D4（2026-11-22）：以下四条是**死路径**（无调用方，保留仅为可复现）。
    # 登记与代码都刻意保留 —— 删了会让历史对照与 golden 一起失效，而"v2 比 v1 好吗"
    # 恰恰要靠旧文本可复现才能回答。完整理由见 `PROMPT_VERSION_SINKS` 上方「死路径」一节；
    # `tests/test_prompt_version_report.py::TestDeadPaths::test_dead_paths_are_documented_as_dead` 钉住这份标注。
    "summarize_chapter": "1",  # 死路径（无调用方，保留仅为可复现）
    "extract_knowledge_points": "1",  # 死路径（无调用方，保留仅为可复现）
    # B4（2026-11-22）：`UNDERSTANDING_SYSTEM_PROMPT` 换成"可检验判据版"（C1–C4 +
    # 数量上限公式 + 5 条排除清单 + 80–160 字真实样例）⇒ 第 2 版。
    # 旧版 `"1"` 的行（真库全部存量卡片）仍由 `ContentSource.versions` 声明归属，
    # 见 `prompt_version_report_service.CONTENT_SOURCES`。
    #
    # S3（2026-11-24）：「把知识卡写厚」⇒ 文本上是第 3 版，**版本号取 `"7"`**。
    #
    # 为什么不写 `"3"`：版本号**全局唯一**（见本表上方的规则），而 `"3"` 已被
    # `rag_answer` 占用（`qa_turns.prompt_version`）。撞号会让报表把"卡片"与
    # "问答"混进同一个桶 —— `prompt_version_report_service` 会专门为共用号打一条
    # "无法在桶内区分谁贡献了多少"的说明，那正是要避免的状态。已占用的号：
    # `"1"`（存量/死路径）、`"2"`（rag_answer 旧版）、`"3"`（rag_answer）、
    # `"4"/"5"`（出题 v2/v3）、`"6"`（出题 v4 草案）⇒ 顺延到 `"7"`。
    #
    # 文本改了什么：v2 的卡 p50 只有 81 字，实测天花板来自「出处 ≤120 字 +
    # 正文是它的紧邻改写」（正文÷出处 p50=1.07），于是 v3 加 T1–T4 四条厚度判据
    # + 薄卡/厚卡对照样例 + 出处放宽到 100–200 字。逐档实测与反注水判据见
    # `UNDERSTANDING_SYSTEM_PROMPT` 上方的注释表。
    "understanding_session": "7",
    "generate_questions": "1",  # 死路径（无调用方，保留仅为可复现）
    "generate_questions_batch": "1",  # 死路径（无调用方，保留仅为可复现）
    # ⚠️ 本常量的语义是"当前**默认**版"。B3（2026-11-22）把默认切到 `"6"`，
    # 2026-11-26 又切到 `"8"`（v4 正文 + 收窄的 shortfall 段）⇒ 这里同步为 `"8"`。
    # 两处**必须**同值，否则
    # `test_prompt_version.py::test_version_is_linked_to_prompt_digest` 会红
    # （它要求 `PROMPT_VERSIONS[name]` 与 `GOLDEN[name]` 的版本号一致，而
    # `GOLDEN["question_session"]` 固化的是**默认版**文本的摘要）。
    # 存量 2574 行 `"1"` 与 B3 之后产出的 `"6"` 行都不受影响：它们的生产者由
    # `CONTENT_SOURCES["question_session"].versions=("1","4","5","6","8")` 声明
    # （就是 `QUESTION_SESSION_VERSIONS`，单一来源）。
    "question_session": "8",
    # 阶段 2.8 重写为"无据不答"（第 2 版）；A1 收口时正文换成
    # `RAG_ANSWER_HARD_RULES` + 格式段（草案 1 排他版，A–E 五段）⇒ 第 3 版。
    # ⚠️ 该端点前端不可达（`api/qa.ts:172` 全仓 0 调用点），真库 `llm_calls` 里
    # `scene='rag_answer'` 亦是 0 行 ⇒ 这次换版**不会**让任何历史行变得不可解释。
    # 版本号本身不动义：`"2"` 仍是"阶段 2.8 那段只依据资料的文本"（git 历史可取）。
    "rag_answer": "3",
    # ⚠️ D4（2026-11-22）：`combined_analysis_session` **已从这里摘除**。
    # 三重证据（`blind_spot` 0 张 / `regular` 3743 行 source_note_ids 全 NULL /
    # 账本无 `extract_combined` 桶）+ 前端零入口 ⇒ 它从未执行过。留着它 =
    # 报表永远报一条「已登记但 0 产出」的假警报。完整理由与复活配方见
    # `COMBINED_ANALYSIS_SYSTEM_PROMPT` 的注释。
    "generate_extension_knowledge": "1",
    "infer_card_relations": "1",
    "grade_short_answer": "1",  # 阶段 3.5 新增
    # ---- A1 收口（2026-11-22）：三处原来"没登记"的投递点 ----
    #
    # 这三个场景的提示词一直在产品里跑，却不在本表里：
    # - `rag_answer_stream`：流式有据分支（`qa_stream.py:627-636` 那段内联文本，
    #   即 P0-1 的"可以结合你自己的知识来回答"）—— 无版本、无 golden、无 i18n；
    # - `note_ask_stream`：笔记选区提问（`notes/ask.py:207-214`）—— 同一族问题；
    # - `qa_suggestions`：空态建议问题（`qa_stream.py:166-176` 内联）—— 唯一没有
    #   限流规则的 LLM 端点（P2-1，限流不在 A1 范围内，已登记到 IMPL-FINDINGS）。
    #
    # 从 "1" 起：它们是**第一次**进入登记表，之前的产出无从归因（NULL 才是真相，
    # 不回填 —— 与 `cost` 记 NULL、`prompt_version` 不回填同一条原则）。
    "rag_answer_stream": "1",
    "note_ask_stream": "1",
    "qa_suggestions": "1",
    # ---- D5（2026-11-22）：ASR 的两段提示词从 `asr_engine.py` 搬进来 ----
    #
    # 它们此前是中文硬编码常量 + 裸 `openai.OpenAI` 客户端 ⇒ 账本里完全看不见
    # （记账/配额/缓存/归因/版本报表五项全盲，审计 P1-11）。从 "1" 起：
    # 它们是**第一次**进入登记表，之前那 ≈800 tokens 无从归因（不回填）。
    # 语言不再硬编码：中英两版由 `asr_punctuation_messages` / `asr_title_messages`
    # 按 `_resolve_locale` 选，英文音频从此拿到英文指令。
    "asr_punctuation": "1",
    "asr_title": "1",
}


def prompt_version(name: str) -> Optional[str]:
    """取提示词版本；名字未登记时返回 **None**（而不是猜一个）

    ⚠️ 未登记时返回 None 是有意的：调用方会把它写进 `prompt_version` 列，
    而 NULL 的含义是"未知"。返回 `"1"` 会让未知行伪装成第一版，
    从而污染按版本分组的统计 —— 与记账里"没配价格时 cost 记 NULL 而不是 0"
    是同一条原则。

    新增提示词时忘了登记，`tests/test_prompt_version.py` 会失败并告诉你要登记
    （而不是在数据里悄悄留下无法解释的行）。
    """
    return PROMPT_VERSIONS.get(name)


__all__ = [
    "CARD_PROMPT_VERSION_SINK",
    "LLM_CALL_PROMPT_VERSION_SINK",
    "NOTE_ASK_STREAM_EXTRA_RULES",
    "PROMPT_ENTRY_PROMPTS",
    "PROMPT_VERSIONS",
    "PROMPT_VERSION_SINKS",
    "PROMPT_VERSION_SINK_COLUMNS",
    "QA_SUGGESTIONS_SYSTEM_PROMPT",
    "QA_TURN_PROMPT_VERSION_SINK",
    "QUESTION_PROMPT_BUILDERS",
    "QUESTION_SYSTEM_PROMPT",
    "QUIZ_PROMPT_VERSION_SINK",
    "RAG_ANSWER_HARD_RULES",
    "RAG_ANSWER_STREAM_FORMAT",
    "RAG_ANSWER_SYNC_FORMAT",
    "RAG_OUT_OF_SOURCE_SECTION_HEADING",
    "RETRIEVAL_DEGRADED_BLOCK_HEADER",
    "RETRIEVAL_DEGRADED_NOTICE",
    "SCENE_PROMPTS",
    "UNDERSTANDING_SYSTEM_PROMPT",
    # D1（§6.5-3）：`extract_knowledge_points_messages` 以前**不在** `__all__`，
    # 于是"入口集"里看不见它，它的 golden 摘要是唯一护栏（审计 §1.2 第 2 行）。
    # 补进来之后，`test_prompt_version.py` 的派生式登记检查才覆盖得到它。
    "extract_knowledge_points_messages",
    "generate_extension_knowledge_messages",
    "generate_questions_batch_messages",
    "generate_questions_messages",
    "grade_short_answer_messages",
    "infer_card_relations_messages",
    "note_ask_stream_messages",
    "prompt_name_for_scene",
    "prompt_version",
    "prompt_version_for_scene",
    "qa_suggestions_messages",
    "rag_answer_messages",
    "rag_answer_stream_messages",
    "rag_answer_stream_user_content",
    "retrieval_degraded_notice",
    "summarize_chapter_messages",
    # D5（2026-11-22）：ASR 后处理的两段提示词。进 `__all__` 才有"入口"身份，
    # 才被 `test_prompt_version.py` 的派生式登记检查覆盖（`asr_punctuation_messages`
    # → 登记名 `asr_punctuation`）。四条 system 常量本身**刻意不进**（理由同下）。
    "asr_punctuation_messages",
    "asr_title_messages",
]

# ⚠️ 三个"分支级" system prompt（`RAG_ANSWER_STREAM_SYSTEM_PROMPT` /
# `RAG_ANSWER_STREAM_NO_CONTEXT_SYSTEM_PROMPT` /
# `RAG_ANSWER_STREAM_GENERAL_SYSTEM_PROMPT` / `RAG_ANSWER_SYNC_SYSTEM_PROMPT` /
# `NOTE_ASK_STREAM_SYSTEM_PROMPT`）**刻意不写进 `__all__`**：
#
# `test_prompt_version.py::test_registry_covers_every_prompt` 把 `__all__` 里所有
# 以 `_messages` / `_SYSTEM_PROMPT` 结尾的名字当作"提示词入口"，要求每个都有独立版本号。
# 而这几段是**同一场景的分支文本**（`rag_answer_stream` 的有据/无据/通用知识三支，
# 以及同一份硬性规则的两个端点格式段），共用一个场景版本号才是正确的粒度 ——
# 与 `QUESTION_PROMPT_BUILDERS` 的 `"1"` / `"4"` / `"5"` 三份文本共用 `question_session`
# 一个版本键同理。它们仍然可被显式 import（`api/qa_stream.py` 就是这么用的）。
#
# ## 同一个道理适用于两类新情况（D4/D5 · 2026-11-22）
#
# 1. `COMBINED_ANALYSIS_SYSTEM_PROMPT`（联合分析）**不在** `__all__`：
#    它是**内部工具，未登记、不参与报表**。留在 `__all__` 里会让"入口集"多出一个
#    无法对应登记名的成员（`test_registry_covers_every_prompt` 直接红），
#    而给它补登记又会让报表多一条永远 0 产出的假警报。两条路都不对，
#    所以正确的做法是**不让它进入口集**——它仍然可被显式 import
#    （`scenes.py` 就是经 `system_prompt_for()` 取的）。
# 2. `ASR_PUNCTUATION_SYSTEM_PROMPT` / `ASR_TITLE_SYSTEM_PROMPT`（+ 各自英文版）
#    **不在** `__all__`：它们各是一份提示词的**中英两版文本**，共用同一个登记名
#    （`asr_punctuation` / `asr_title`）—— 与上面"分支文本共用一个版本键"完全同形。
#    进 `__all__` 会让入口集出现 `ASR_TITLE_SYSTEM_PROMPT_EN` 这种派生不出登记名的成员。
#
# ## 四条死路径：**代码与登记都保留**（只标注，不删除）
#
# `summarize_chapter` / `extract_knowledge_points` / `generate_questions` /
# `generate_questions_batch` 在 `app/` 内零调用方（审计 §3.3 P2-7），但它们
# **不能静默删**：删了会让历史对照与 golden 一起失效（旧文本不可复现，
# 就答不了"v2 比 v1 好吗"），而 `QUESTION_PROMPT_BUILDERS` 的多版本共存
# 正是同一考虑。处理方式是**在 `PROMPT_VERSIONS` / `PROMPT_VERSION_SINKS`
# 的落库去向表里标成「死路径（无调用方，保留仅为可复现）」**，
# 并让 `tests/test_prompt_version_report.py::TestDeadPaths::test_dead_paths_are_documented_as_dead`
# 钉住这份标注（漏标 ⇒ 红；某条被复活了却没人更新说明也会红）。
