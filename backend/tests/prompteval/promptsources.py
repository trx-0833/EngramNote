"""把用例的入参变成**生产代码真正会发出去的** messages

## 为什么不让用例自己写 system prompt

如果 eval 里的提示词是抄来的副本，那么"改了提示词"这件事就**测不到** ——
测试会一直用旧副本跑出绿，比没有测试更糟（审计 §3.4 G1 的原话批评的正是"自我指涉的闭环"）。
所以这里的原则是：**system 一律从生产模块取，user 侧脚手架按生产代码的形状拼**。

三类 scaffolding 都是"在别处拼好再交给 session"的文本，`prompts.py` 里没有：
- 抽卡：`--- 章节 {批次}.{序号}: {标题} ---`（`understanding_service.py:465-468`）
- 出题：`--- 知识点 N ---` / `标题：` / `类型：` / `内容：`（`understand_tasks.py:453-466`）
- 流式问答：system 是 `qa_stream.py` 的 endpoint 内联字面量（**不在** `prompts.py`）

`PRODUCTION_SCAFFOLDS` 把"我复制的形状"登记成"生产源码里必须还有的锚点"，
`assert_production_scaffolds()` 在测试里跑：生产那边改了形状 → 这里立刻红，
而不是安静地继续用旧副本测。
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

BACKEND_ROOT = Path(__file__).resolve().parents[2]

#: 我复制的脚手架锚点：`(源文件相对路径, 源码里必须出现的字面片段, 说明)`
#:
#: 锚点必须是**源码里的完整子串**（含 f-string 的表达式部分），这样"生产把标签改了"
#: 或者"把拼接换成了别的函数"都会命中 —— 只写 `--- 知识点` 这种半截是不行的。
PRODUCTION_SCAFFOLDS = (
    (
        "app/services/understanding_service.py",
        "--- 章节 {batch_start // batch_size + 1}.{batch.index(chapter) + 1}: {chapter_title}",
        "抽卡批次里每个章节的标题行（`--- 章节 1.1: 标题（本章正文字数 N，最多 K 个知识点）---`）",
    ),
    (
        "app/services/understanding_service.py",
        "（本章正文字数 {len(chapter_content)}，最多 {_chapter_point_cap(len(chapter_content))} 个知识点）",
        "S3 起标题行里带上了**算好的名额**（模型不再自己做算术）",
    ),
    (
        "app/tasks/understand_tasks.py",
        "--- 知识点 {i + 1} ---",
        "出题批次里每个知识点的标题行（`--- 知识点 N ---`）",
    ),
    (
        "app/tasks/understand_tasks.py",
        "标题：{card['title']}",
        "出题 user 文本里的标题标签",
    ),
    (
        "app/tasks/understand_tasks.py",
        "内容：{card['content'][:500]}",
        "出题 user 文本里的正文标签（卡片正文按 500 字截断）",
    ),
)


def assert_production_scaffolds() -> None:
    """生产源码里必须还能找到被复制的脚手架锚点

    找不到 ⇒ 生产改了 user 文本形状，本模块的拼法**已经过期** ——
    必须停下来对齐，而不是继续用一份"看着像"的旧形状去 eval。
    """
    missing: List[str] = []
    for rel_path, anchor, why in PRODUCTION_SCAFFOLDS:
        path = BACKEND_ROOT / rel_path
        if not path.is_file() or anchor not in path.read_text(encoding="utf-8"):
            missing.append(f"{rel_path} 里找不到 {anchor}（{why}）")
    if missing:
        raise AssertionError(
            "生产侧的 user 文本脚手架变了，eval harness 的拼法与生产不一致：\n  "
            + "\n  ".join(missing)
            + "\n→ 对齐 `tests/prompteval/promptsources.py` 与生产代码后再跑"
        )


@dataclass
class PromptBundle:
    """一次用例的 messages + 断言要用到的事实"""

    messages: List[Dict[str, str]]
    facts: Dict[str, Any] = field(default_factory=dict)
    #: 无法构造时的说明（例如流式场景只有落盘文本）。有值 ⇒ 调用方不得当成功用。
    unavailable: str = ""

    def digest(self) -> str:
        import hashlib
        import json

        payload = json.dumps(self.messages, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


# ---------------------------------------------------------------------------
# 抽卡（understanding_session）：user 侧按 understanding_service 的批次格式拼
# ---------------------------------------------------------------------------


def understanding_user_content(chapters: List[Dict[str, str]]) -> str:
    """按 `understanding_service.py` 的批次格式拼章节（单批次内的序号）

    S3（2026-11-24）起标题行还带**名额**：`（本章正文字数 N，最多 K 个知识点）`。
    名额由 `understanding_service._chapter_point_cap` 算 —— 这里**直接调用生产函数**
    而不是抄一份公式，否则"eval 里的名额"与"生产给模型的名额"会各算各的。
    """
    from app.services.understanding_service import _chapter_point_cap

    combined = ""
    for index, chapter in enumerate(chapters, start=1):
        chars = len(chapter["text"])
        combined += (
            f"--- 章节 1.{index}: {chapter['short_title']}"
            f"（本章正文字数 {chars}，最多 {_chapter_point_cap(chars)} 个知识点）---\n"
            f"{chapter['text']}\n\n"
        )
    return combined


# ---------------------------------------------------------------------------
# 出题（question_session）：user 侧按 understand_tasks 的卡片块拼
# ---------------------------------------------------------------------------


def question_user_content(cards: List[Dict[str, Any]], *, target_categories: bool = False) -> str:
    """按 `understand_tasks.py:453-466` 的格式拼知识点块（非定向模式）"""
    text = ""
    for index, card in enumerate(cards, start=1):
        text += f"\n--- 知识点 {index} ---\n"
        text += f"标题：{card['title']}\n"
        text += f"类型：{card['card_type']}\n"
        if target_categories:
            # 定向模式在真库里没跑过（`target_categories` 全空），这里保留结构但默认不用
            text += f"类别：{card.get('card_category', '')}\n"
        text += f"内容：{(card['content'] or '')[:500]}\n"
    return text


# ---------------------------------------------------------------------------
# 流式问答：system 从 `qa_stream.py` 的 endpoint 内联字面量里取（AST，不复制文本）
# ---------------------------------------------------------------------------

#: 三个分支的锚点（**旧形态**：`qa_stream.py` 内联字面量里的正文片段）。
#: A1 收口（2026-11-22）之后这三段搬进了 `prompts.py` 的常量，见 `STREAM_PROMPT_CONSTANTS`。
STREAM_ANCHORS: Dict[str, str] = {
    "grounded": "请根据提供的参考资料回答用户问题",
    "ungrounded": "没有检索到任何相关片段",
    "general": "明确允许你用通用知识回答",
}

#: 分支 → `prompts.py` 里的常量名（A1 收口后的生产入口；优先用它）
STREAM_PROMPT_CONSTANTS: Dict[str, str] = {
    "grounded": "RAG_ANSWER_STREAM_SYSTEM_PROMPT",
    "ungrounded": "RAG_ANSWER_STREAM_NO_CONTEXT_SYSTEM_PROMPT",
    "general": "RAG_ANSWER_STREAM_GENERAL_SYSTEM_PROMPT",
}


def extract_stream_system_prompt(branch: str) -> str:
    """取流式问答某一分支的 system prompt（**优先用生产常量**）

    两条路，按"生产侧现在的形态"决定走哪条：

    1. **常量**（A1 收口 2026-11-22 之后的形态）：`prompts.RAG_ANSWER_STREAM_*`；
    2. **endpoint 内联字面量**（旧形态）：从 `qa_stream.py` 的 AST 里按锚点取 ——
       用 AST 而不是正则，是因为 prompt 是多个相邻字符串字面量的隐式拼接，
       Python 在解析阶段就合成**一个** `ast.Constant`。

    两条都失败 ⇒ 抛 `LookupError`：**不猜、不手写副本**，让调用方看到明确的失败。
    """
    if branch not in (STREAM_PROMPT_CONSTANTS if branch in STREAM_PROMPT_CONSTANTS else STREAM_ANCHORS):
        raise LookupError(f"未知流式分支 {branch!r}；可选 {sorted(STREAM_PROMPT_CONSTANTS)}")

    from app.services.llm import prompts as prompts_mod

    constant_name = STREAM_PROMPT_CONSTANTS.get(branch, "")
    value = getattr(prompts_mod, constant_name, None) if constant_name else None
    if isinstance(value, str) and value.strip():
        return value

    anchor = STREAM_ANCHORS.get(branch, "")
    path = BACKEND_ROOT / "app/api/qa_stream.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    candidates: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and anchor and anchor in node.value:
            candidates.append(node.value)
    if not candidates:
        raise LookupError(
            f"取不到流式分支 {branch!r} 的 system prompt："
            f"`prompts.{constant_name}` 不存在，且 `qa_stream.py` 里没有含 {anchor!r} 的字面量。\n"
            "→ 生产侧的该分支被改写了；请更新 `STREAM_PROMPT_CONSTANTS` / `STREAM_ANCHORS`，"
            "**不要**在 eval 里手写一份副本（那样测的就不是生产提示词了）"
        )
    # 同一 anchor 可能命中多段（例如注释里的说明文字）；取最长的那段 = 提示词正文
    return max(candidates, key=len)


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------


def build_prompt(case, samples) -> PromptBundle:
    """按场景构造 messages（**不触网、不写库**，纯字符串拼装）"""
    inputs = case.inputs
    if case.scene == "understanding_session":
        from app.services.llm.prompts import system_prompt_for

        chapters = samples.chapters(inputs["note"], inputs["chapters"])
        system = system_prompt_for("understanding_session")
        return PromptBundle(
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": understanding_user_content(chapters)},
            ],
            facts={"chapters": chapters},
        )

    if case.scene == "question_session":
        from app.services.llm.prompts import question_session_prompt

        cards = samples.cards_for(inputs)
        system = question_session_prompt(
            question_types=inputs.get("question_types"),
            difficulty_mix=inputs.get("difficulty_mix"),
            version=inputs.get("version"),
        )
        return PromptBundle(
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": question_user_content(cards)},
            ],
            facts={"cards": cards},
        )

    if case.scene == "rag_answer":
        from app.services.llm.prompts import rag_answer_messages

        context = _numbered_context(samples, inputs["context_snippets"])
        messages = rag_answer_messages(inputs["question"], context)
        return PromptBundle(
            messages=messages,
            facts={"source_count": len(inputs["context_snippets"]), "context": context},
        )

    if case.scene == "rag_answer_stream":
        # 流式：生产把 system 写在 endpoint 内联（`qa_stream.py:606/618/627`）。
        # 抽取失败时**不猜**，只标记 unavailable —— replay 只依赖落盘全文。
        try:
            system = extract_stream_system_prompt(inputs.get("branch", "grounded"))
        except LookupError as exc:
            return PromptBundle(messages=[], unavailable=str(exc))
        context = _numbered_context(samples, inputs.get("context_snippets") or [])
        user = _stream_user_content(inputs["question"], context)
        return PromptBundle(
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            facts={"source_count": len(inputs.get("context_snippets") or [])},
        )

    raise AssertionError(f"未实现的场景 {case.scene!r}（schema.SCENES 与 runner 必须同步）")


def _numbered_context(samples, snippets: List[Dict[str, Any]]) -> str:
    """把 `context_snippets` 变成 `[n] 正文` 形式的检索上下文（`[n]` 编号是契约的一部分）"""
    parts: List[str] = []
    for index, spec in enumerate(snippets, start=1):
        text = samples.chapter_text(spec.get("note", ""), spec["chapter"])
        limit = int(spec.get("chars") or 400)
        parts.append(f"[{index}] {text[:limit]}")
    return "\n\n".join(parts)


def _stream_user_content(question: str, context: str) -> str:
    """流式问答的 user 文本：优先用生产函数，退化时用旧格式并留注释

    A1 收口（2026-11-22）之后生产入口是 `prompts.rag_answer_stream_user_content()`；
    它不存在（回滚到旧形态）时退回 endpoint 原来的拼法。
    """
    from app.services.llm import prompts as prompts_mod

    builder = getattr(prompts_mod, "rag_answer_stream_user_content", None)
    if callable(builder):
        return builder(question, context)
    return f"参考资料：\n{context}\n\n问题：{question}" if context else question


def prompt_digest_for(case, samples) -> Optional[str]:
    """用例当前应该发出的 messages 摘要；无法构造（如流式抽取失败）时返回 None"""
    bundle = build_prompt(case, samples)
    if bundle.unavailable:
        return None
    return bundle.digest()
