"""
多轮问答的上下文组装（docs/qa-history-plan.md §4）

本模块是**纯函数层**：不碰数据库、不调 LLM、不读配置（参数由调用方传入）。
这样它能在毫秒级单测里穷举预算与截断边界 —— 而这些边界恰恰是"多轮"最容易坏的地方。

## 三件必须做对的事

1. **只带成功的轮次**（`status='ok'`）：失败轮次没有答案；中止轮次只有半截答案。
   把半截答案当事实继承，比不给上下文更糟（计划 §4.4）。
2. **预算三条同时生效**：轮数上限、单条答案截断、总字符上限；超出从**最旧**开始丢。
3. **system 里必须写入优先级**："历史只用于理解指代，事实以本轮片段为准" ——
   多轮最大的风险是"上一轮说错了，这一轮继续错"。

## 为什么答案要截断到"开头几句"就够

指代消解需要的是"上一轮在说哪个对象"，而答案的前几句几乎总在定义那个对象；
把整篇答案（尤其带表格的）搬进上下文，会把预算吃光，反而挤掉本轮真正的检索片段。
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Tuple

from .citation_contract import strip_citation_marks

#: 组装时最多带几轮（调用方通常传 `settings.qa_context_max_turns`）
DEFAULT_MAX_TURNS = 6
#: 单条历史答案截断长度
DEFAULT_ANSWER_CHARS = 400
#: 历史消息总字符上限
DEFAULT_MAX_CHARS = 4000

#: 追加到 system 提示词末尾的硬指令（**不要删**：它是抑制"沿着错误继续推"的唯一手段）
MULTITURN_SYSTEM_RULE = (
    "\n\n关于历史对话：下面的 assistant 消息来自本次会话的前几轮。"
    "它们**只用于理解用户当前在指代什么**；任何事实性结论必须以本轮提供的参考资料为准，"
    "两者冲突时以参考资料为准。若历史与资料矛盾，请明确指出并采用资料的说法。"
)

#: 检索查询词里，历史问题最多取多少字（避免把整段旧问题拼进查询把向量检索带偏）
RETRIEVAL_PREV_MAX_CHARS = 120

#: A8：上文锚点（上一轮引用到的笔记标题）最多拼多少字。
#: 标题通常 10–30 字；给 60 是留余量，同时避免把自己拼成长文本把查询向量带糊。
ANCHOR_MAX_CHARS = 60


#: A6 通用知识横幅（**唯一定义处**）。
#:
#: 为什么集中在这里：这个字符串曾被写过三份（`understanding.py`、`rag_service.py`、
#: 各处的 prompt），结果"只改一处"的事故重复发生。现在两侧都 import 这一份。
GENERAL_BANNER = "【以下内容来自模型通用知识，不来自你的资料】"


def strip_general_banner(text: str) -> str:
    """剥掉文本**开头**的通用知识横幅（只剥一次）。

    为什么必须剥：提示词只是"请不要写"，模型不保证遵守（回归审计实测仍有模型自己写，
    且分块吐出时更明显）。只剥开头 —— 正文里正常提到这句话时不该被删。
    """
    s = text.lstrip()
    if s.startswith(GENERAL_BANNER):
        return s[len(GENERAL_BANNER) :].lstrip("\n")
    return text


def _clip(text: str, limit: int) -> str:
    """按字符截断并标记省略（中文没有空格，按词切开会切在词中间）"""
    text = (text or "").strip()
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…（略）"


def build_retrieval_query(
    prev_question: Optional[str],
    current_question: str,
    anchor_titles: Optional[Sequence[str]] = None,
) -> str:
    """追问时的检索查询词 = 上一问 + 当前问（计划 §4.3）

    ## 为什么不是"只用当前问"

    "那它的寿命呢？"直接拿去检索几乎必然检索不到 —— 主语在上文里。
    拼接是**零额外 LLM 调用**的近似消解：确定性、可测试、且落库后能归因。

    ## 为什么不无限拼接整段历史

    拼得越长，查询向量的语义越糊（等于把两个话题平均）。所以只取**上一问**，
    且截到 `RETRIEVAL_PREV_MAX_CHARS` 字。
    """
    current = (current_question or "").strip()
    prev = _clip(prev_question or "", RETRIEVAL_PREV_MAX_CHARS)
    # A8：把"上文锚点"（上一轮引用到的笔记标题）放到最前面。
    # "那它呢"这类追问本身没有信息量，主题词靠前更接近用户真实意图。
    anchors = " ".join(dict.fromkeys(t for t in (anchor_titles or []) if t))[:ANCHOR_MAX_CHARS]
    parts = [p for p in (anchors, prev, current) if p]
    if not parts:
        return current
    if prev and prev in current:
        # 与旧行为一致：上一问已经包含在当前问里就不重复拼
        parts = [p for p in (anchors, current) if p]
    return " ".join(parts)


def usable_history(turns: Sequence[Tuple[str, str, str]]) -> List[Tuple[str, str]]:
    """从轮次三元组 `(question, answer, status)` 里挑出**可进上下文**的问答对

    只保留 `status == 'ok'` 且答案非空者。返回按时间升序的 `(question, answer)`。
    """
    pairs: List[Tuple[str, str]] = []
    for question, answer, status in turns:
        if status != "ok":
            continue
        if not (answer or "").strip():
            continue
        pairs.append((question or "", answer or ""))
    return pairs


def assemble_messages(
    *,
    system_prompt: str,
    current_user_content: str,
    history: Sequence[Tuple[str, str]] = (),
    max_turns: int = DEFAULT_MAX_TURNS,
    answer_chars: int = DEFAULT_ANSWER_CHARS,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> List[Dict[str, str]]:
    """拼出送给模型的 `messages`

    形状（计划 §4.2）：

    ```
    [system]   system_prompt (+ MULTITURN_SYSTEM_RULE，仅当带了历史)
    [user]     Q_{k-n}  … assistant A_{k-n}
    …
    [user]     Q_{k-1}  … assistant A_{k-1}
    [user]     current_user_content（= 检索片段 + 当前问题）
    ```

    ## 裁剪顺序（三条预算）

    1. 只取最后 `max_turns` 轮（`0` = 不带任何历史）；
    2. 每条答案 `_clip` 到 `answer_chars`（`0` = 不截断）；
    3. 若累计字符超过 `max_chars`，从**最旧**开始丢，直到放得下（或丢光）；
       `max_chars <= 0` 表示**不限总量**（2026-11-13 第二轮审计 MINOR-2：
       原来 0 会被当成"预算 0"从而把历史全丢光，与"不限"正好相反）。

    "从最旧丢"而不是"从最新丢"：越近的上下文越可能与当前问题相关。

    ## `[n]` 命名空间隔离（A2 / P1-13，2026-11-22）

    历史 assistant 消息里的 `[n]` 属于**上一轮**的编号体系，而本轮的 `[n]` 只在本轮
    user 消息里成立。原样拼进上下文时，模型可能沿用上一轮的编号 ⇒ 用户点击引用
    跳到**错误的段落**，而这种错跳比"没有引用"更难被发现。

    修法在**代码**里（`citation_contract.strip_citation_marks`），不在提示词里：
    提示词只能说"不要复用"，而剥掉之后结构上就不存在可复用的编号 ——
    与「A6 横幅由代码补而不靠模型自觉」同一条原则。

    只剥 assistant 消息：user 消息是用户自己打的字，系统不该改写它。
    """
    limit_turns = max(0, int(max_turns))
    kept = list(history)[-limit_turns:] if limit_turns else []

    # 先按单条答案截断，再算总预算（截断会改变总量，顺序反了会多丢几轮）
    # A2：截断前先剥掉历史答案里的 `[n]`（跨轮编号隔离，见 docstring）。
    # 顺序放在截断**之前**：括号也算字符，先剥再截断不会把预算算多。
    clipped: List[Tuple[str, str]] = [(q, _clip(strip_citation_marks(a), int(answer_chars))) for q, a in kept]

    budget = int(max_chars)
    if budget > 0:
        while clipped and sum(len(q) + len(a) for q, a in clipped) > budget:
            clipped.pop(0)

    messages: List[Dict[str, str]] = []
    system = system_prompt or ""
    if clipped:
        system = f"{system}{MULTITURN_SYSTEM_RULE}"
    messages.append({"role": "system", "content": system})
    for question, answer in clipped:
        messages.append({"role": "user", "content": question})
        messages.append({"role": "assistant", "content": answer})
    messages.append({"role": "user", "content": current_user_content})
    return messages


def context_turns_used(
    *,
    history: Sequence[Tuple[str, str]],
    max_turns: int = DEFAULT_MAX_TURNS,
    answer_chars: int = DEFAULT_ANSWER_CHARS,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> int:
    """本轮**实际**带上了几轮（落库到 `qa_turns.context_turns`）

    为什么单独算一遍而不用 `len(history)`：预算裁剪之后真正进模型的是更少的轮次，
    而排障时要知道的是**实际值**（"配置说带 6 轮、库里记着 2 轮"才是可诊断的信号）。

    ## 实现方式：复用 `assemble_messages` 再数（审计 NIT-5）

    原来这里把"截断 + 从最旧丢"的循环**又写了一遍**。两处只要有一处改口径，
    `meta.history_used` 与真正送进模型的轮数就会不一致 —— 而那个数字正是排障依据。
    现在只调一次组装、数一下 assistant 消息条数，**结构上不可能漂移**。
    """
    messages = assemble_messages(
        system_prompt="",
        current_user_content="",
        history=history,
        max_turns=max_turns,
        answer_chars=answer_chars,
        max_chars=max_chars,
    )
    return sum(1 for m in messages if m["role"] == "assistant")
