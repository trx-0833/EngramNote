"""
RAG 问答与空态建议 API 模块（C3 拆分自 understanding.py）

本模块承载同步问答、SSE 流式问答（含 QA 历史落库）与空态建议问题。
URL 前缀不变：router.py 仍以 /understanding 前缀挂载本模块，
拆分前后的对外路径逐字节一致。

主要职责：
- 空态建议问题（POST /api/understanding/suggestions）
- RAG 问答（POST /api/understanding/ask）
- RAG 流式问答（POST /api/understanding/ask/stream）

设计决策：
- 所有接口需要用户认证；RAG 问答跨用户所有笔记检索（scope_note_ids 收敛白名单）
- 问答历史按 surface=global 落库，成功 / 失败 / 中止三种收尾都落

## SSE 事件契约（阶段 5.1：`POST /ask/stream` 为什么**不写** `response_model`）

与 `app/api/notes/ask.py` 的 `/{note_id}/ask/stream` 是同一回事，也是同一个结论：

- `response_model=` 描述的是"一个 JSON 文档"，而本端点返回的是
  **`text/event-stream` 的帧序列**。处理函数返回 `StreamingResponse`，
  套上 `response_model` 会导致校验失败或**被包装成一次性 `JSONResponse`**
  —— 后者直接破坏流式行为，属于禁止项。
- OpenAPI 3.1 能声明 `text/event-stream` 这个 media type，
  但**没有**表达"事件名 → data 结构"的能力。硬塞 JSON schema 只会得到
  "看着有类型、实际对不上"的契约。

因此做法是：用 `EventStreamResponse` 如实声明 media type
（此前 schema 里它被标成 `application/json` + 空 schema，是**错的**），
并把事件契约写在下面。

事件契约（`\n\n` 分隔帧，`data` 均为 JSON）：

| event     | data                                                         | 出现时机 |
|-----------|--------------------------------------------------------------|----------|
| `meta`    | `{"retrieval_status", "provider", "session_id", "history_used", "retrieved_any", "grounded"}` | 首个事件（检索阶段结束、LLM 开始之前） |
| `token`   | `{"content": "<片段>"}`                                        | 每个流式片段一个 |
| `sources` | `{"sources": [<AnswerSource 数组>], "provider", "answer_grounded", "citation_audit"}` | 所有 token 之后、`done` 之前 |
| `done`    | `{"turn_id"?, "answer_grounded", "citation_audit"}`            | 正常结束 |
| `error`   | `{"message": "<原因>"}`，部分分支另有 `error_code`             | 校验失败或流中断，**之后流即结束** |

## A2（2026-11-22）：`grounded` 拆成两个字段

改造前只有一个 `grounded`，判据是 `bool(context.strip())` —— 它表达的是
「**检索到了东西**」，却被前端当成「答案**有依据**」来展示。真库 10 条 `ok` 轮次
`grounded` **10/10 为 true**，而其中 **4 轮答案里一个 `[n]` 都没有**
⇒ 这个字段在"该亮灯的场合"从不亮灯（`docs/ai-audit-2026-11.md` P1-7 / P1-12）。

现在拆成两个，语义各自独立：

| 字段 | 含义 | 判据 | 何时可知 |
|---|---|---|---|
| `retrieved_any` | 检索到了片段 | `bool(context.strip())`（= 旧 `grounded`） | 首事件之前 |
| `answer_grounded` | 答案**真的有依据** | ① 至少一条 `[n]` ∈ `1..N` **且** ② 无越界编号 **且** ③ 覆盖率 ≥ 0.5（`citation_contract.audit_citation`） | 所有 token 之后 |

⚠️ `grounded` **保留一段时间**（= `retrieved_any` 的同值别名）以免破坏老前端，
但它标为 **deprecated**：新代码只该读 `retrieved_any` / `answer_grounded`。

⚠️ **时序约束**（决定了每个字段只能出现在哪个事件里）：流是 token 先、`sources` 后
（`:663` vs `:692`），所以「0 引用」这类**结论只能在流末尾**下发，
不能在开头那股 `meta` 里预言。开头只放「发起前就已知的前提」
（检索降级、拒答分因、是否显式通用知识）。

## A-04（2026-11-22）：`citation_audit` 从"只数越界"扩成四块判据

提示词 A–E 五段声明了 13 条"机器可判判据"，审计核实有 8 条没有任何代码；
其中 E② 甚至向模型承诺"系统会整段剥离"。现在 `citation_audit` 一次带齐：

| 键 | 内容 | 什么时候能判 |
|---|---|---|
| （顶层） | `coverage` / `invalid_refs` / `cited_count` / `sentence_count` / `cited_sentence_count` / `uncited_sentence_count` / `answer_grounded` / `coverage_applicable` / `low_coverage` | 答案全到之后 |
| `out_of_source_present` / `out_of_source_stripped` / `stripped_chars` | E②：违约收纳段是否出现、是否被判为"该整段剥离"、剥了多少字 | 同上（且**只**影响判定输入，不改已下发 token） |
| `out_of_source_invalid_refs` / `out_of_source_had_invalid_refs` | E②：**被剥掉的段落里**出现过哪些越界编号（C-03：不让"剥掉一个越界引用"只体现为一个字数） | 同上 |
| `quotes` | B②：每条「依据：「…」[n]」是否 ≤40 字且是**原文区间**的连续子串；`degraded` 单独计数 | 同上（需要读原文，见 `_load_original_texts`） |
| `format` | A–E 的格式判据（B①/C①/D①/D②/E①/E③），**advisory**：只报告、不拦答案 | 同上 |

⚠️ C-03（2026-11-22 复审）：`invalid_refs` 按**剥离前**的原文算；`answer_grounded` 是
"正文（剥离后）有标注 ∧ 整段答案（剥离前）无越界编号 ∧ 正文覆盖率 ≥ 0.5"的合取。
剥离只影响 `cited_count`（与 `out_of_source_*`）；覆盖率的分母/分子在 2026-11-23 之后
由**排除**（`exclude_out_of_source_sections`，无条件）承担，两者对 `[n]` 的处理恒等。
理由见 `services/citation_contract.py` 模块文档的「E② 剥离改什么、不改什么」与
「分母排除 vs 剥离」。

⚠️ 2026-11-23 的第三半（覆盖率门槛，`MIN_CITED_COVERAGE = 0.5`）让下面这一格也能
单独读出来：`citation_audit.low_coverage` 为 true ⇒ 这一轮的 false 是**因为标得太稀**，
不是"没标"（`cited_count == 0`）也不是"标错了"（`invalid_refs`）。分母为 0 时
`coverage_applicable=false` 且 `low_coverage=false` —— 0/0 不计成"覆盖率 0 < 0.5"。

⚠️ 同日的批准项 ①：「资料外补充」整节**不进覆盖率的分子/分母**（`exclude_out_of_source_sections`，
**无条件**，与 E② 的"段内有 `[n]` 才剥离"是两件事）。因此 `sentence_count` 只数正文，
`cited_sentence_count + uncited_sentence_count == sentence_count` 恒成立。
界面侧：`low_coverage` 为 true 时 `QA.tsx` 的横幅**明说"这一轮不计为有依据"**
（i18n `qa.citationLowCoverage`），且只在 `answer_grounded === false` 时渲染 ——
文案与判定说同一件事。

为什么全都在流末尾：答案全貌（末尾有没有违约收纳段、每条引文来自哪一段）
在流到一半时并不存在；在流中剥离等于把流式退化成一次性响应。详见
`services/citation_contract.py` 模块文档的「E② 为什么只能在流结束后判」。

⚠️ `sources` 事件里的单个 source 结构**就是** `schemas.knowledge.AnswerSource`
（`note_id` / `note_title` / `chapter_title` / `relevant_text` / 定位字段），
它是本端点唯一能被 OpenAPI 复用的部分 —— 但它藏在 SSE 帧里，schema 仍然看不到。
`error` 事件同样有两种形态：空问题时带 `error_code=EMPTY_QUESTION`，
未预期异常时**只有** `message`。
"""

import asyncio
import json
import logging
import time
from typing import Optional, List

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.app_error import (
    EMPTY_QUESTION,
    classify_exception,
    QA_RETRY_NOT_LATEST,
    QA_RETRY_NOT_OK,
    QA_RETRY_SUPERSEDED,
    QA_RETRY_TARGET_INVALID,
    QA_SESSION_NOT_FOUND,
    QA_SESSION_SURFACE_MISMATCH,
    AppError,
)
from ..database import get_db
from ..models.user import User
from ..api.auth import get_current_user_dependency
from ..models.qa_history import (
    SURFACE_GLOBAL,
    TURN_STATUS_ABORTED,
    TURN_STATUS_FAILED,
    TURN_STATUS_OK,
    TURN_STATUS_SUPERSEDED,
)
from ..services.qa_context import GENERAL_BANNER, strip_general_banner
from ..services import qa_history_service as qa_service
from ..services.qa_context import assemble_messages, build_retrieval_query, context_turns_used, usable_history
from ..services.citation_contract import (
    audit_answer_format,
    audit_citation,
    audit_quotes,
    extract_quotes,
)
from ..services.llm.prompts import (
    RAG_ANSWER_STREAM_GENERAL_SYSTEM_PROMPT,
    RAG_ANSWER_STREAM_NO_CONTEXT_SYSTEM_PROMPT,
    RAG_ANSWER_STREAM_SYSTEM_PROMPT,
    RETRIEVAL_DEGRADED_BLOCK_HEADER,
    prompt_version,
    qa_suggestions_messages,
    rag_answer_stream_user_content,
    retrieval_degraded_notice,
)
from ..schemas.common import EventStreamResponse
from ..schemas.knowledge import (
    QASuggestionsRequest,
    QASuggestionsResponse,
    QuestionRequest,
    StreamQuestionRequest,
    QuestionAnswerResponse,
    AnswerSource,
)
from ..services.rag_service import RAGService
from ..services.llm_service import LLMService
from ..config import get_settings

settings = get_settings()
logger = logging.getLogger(__name__)

#: A6：通用知识回答的固定标注。由**代码**补在最前面，不依赖模型自觉，
#: 这样「未标注的模型知识」恒为 0。
# 常量来自 `services/qa_context.py`（唯一定义处）
_GENERAL_PREFIX = GENERAL_BANNER

#: A8 开关。**默认关闭**：实测 Δ=+0.0 点未达标（见 docs 与 research 的 A/B 报告）。
#: 打开前请先跑 `scripts/eval_followups.py --run`，确认 ≥ +5 点。
_A8_ANCHOR_ENABLED = False


#: 剥离逻辑与常量都来自 `services/qa_context.py`（唯一定义处，见那里的说明）。
_strip_general_banner = strip_general_banner
router = APIRouter()


@router.post("/suggestions", response_model=QASuggestionsResponse)
async def suggest_questions(
    req: QASuggestionsRequest,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
) -> QASuggestionsResponse:
    """空态建议问题（A7，`research/topics/qa-gap-triage.md`）

    报告方案：用"当前笔记标题 + 最近 3 篇笔记标题"生成 3 条问题；失败回退静态文案。

    **失败一律返回空数组**（不是 5xx）：这是锦上添花的接口，空态页不能因为它挂掉，
    前端拿到空数组就用 i18n 里的静态三条。无笔记时同样返回空（没什么可出题的）。
    """
    from sqlalchemy import select as _select

    from ..models.note import Note as _Note
    from ..services.llm_service import LLMService

    titles: list[str] = []
    try:
        stmt = (
            _select(_Note.title)
            .where(
                _Note.user_id == current_user.id,
                _Note.trashed_at.is_(None),
                _Note.title.is_not(None),
            )
            .order_by(_Note.updated_at.desc())
            .limit(4)
        )
        titles = [t for t in (await db.execute(stmt)).scalars().all() if t]
        if req.note_id:
            own = (
                (
                    await db.execute(
                        _select(_Note.title).where(_Note.id == req.note_id, _Note.user_id == current_user.id)
                    )
                )
                .scalars()
                .first()
            )
            if own and own not in titles:
                titles.insert(0, own)
    except Exception as exc:  # noqa: BLE001 - 取标题失败不该让空态页报错
        logger.warning("建议问题：取笔记标题失败 | %s: %s", type(exc).__name__, exc)
        return QASuggestionsResponse(suggestions=[])

    if not titles:
        return QASuggestionsResponse(suggestions=[])

    # A1 第 5 条（2026-11-22）：提示词搬进 `prompts.qa_suggestions_messages`。
    #
    # 它原来内联在这里 —— 于是成了全仓唯一一个**无版本、无 golden、无 i18n**
    # 的问答相关提示词，而它同时是**唯一没有限流规则**的 LLM 端点（P2-1）。
    # 本轮只搬提示词（限流不在 A1 范围，已登记到 IMPL-FINDINGS）。
    messages = qa_suggestions_messages(list(titles))

    try:
        raw = await LLMService().chat(messages, temperature=0.8, max_tokens=200, scene="qa_suggestions")
    except Exception as exc:  # noqa: BLE001 - LLM 挂了就回退静态文案
        logger.warning("建议问题：LLM 调用失败 | %s: %s", type(exc).__name__, exc)
        return QASuggestionsResponse(suggestions=[])

    suggestions: list[str] = []
    for line in (raw or "").splitlines():
        s = line.strip().strip('"').strip("'")
        # 去掉 "1. " / "- " / "1) " 这类前缀
        for prefix in ("- ", "* "):
            if s.startswith(prefix):
                s = s[len(prefix) :].strip()
        s = s.lstrip("0123456789").lstrip(".、) ").strip()
        if not s or len(s) > 60:
            continue
        if s not in suggestions:
            suggestions.append(s)
        if len(suggestions) == 3:
            break

    return QASuggestionsResponse(suggestions=suggestions)


async def _resolve_scope_note_ids(
    db: "AsyncSession", user_id: str, scope_note_ids: Optional[List[str]]
) -> Optional[set]:
    """把客户端请求的 `scope_note_ids` 收敛成**实际允许检索**的笔记 id 集合。

    ## 语义（唯一一处定义，R5）

    - `None`  ⇒ 返回 `None`，表示**不限范围**（检索该用户全部笔记）
    - `[]`    ⇒ 返回 `set()`，表示**范围为空**（必须检索到 0 条）
    - 有 id   ⇒ 返回 **与本人未删除笔记的交集**：越权的 id 被丢掉，
                 别人传进来的 id 不会扩大范围

    ## 为什么要抽出来

    `/ask` 与 `/ask/stream` 原本各写一份**逐字相同**的查询。这个语义改过多次
    （空集合曾因 `or None` 变成"不限"，fallback 分支曾漏传导致范围逃逸），
    每次"只改一处"都会漏掉另一处。现在只有这一份。

    ⚠️ 判据必须是 `is not None`，不能用真值判断 —— `[]` 是有效输入。
    """
    if scope_note_ids is None:
        return None

    from sqlalchemy import select as _sel

    from ..models.note import Note as _Note

    rows = (
        (
            await db.execute(
                _sel(_Note.id).where(
                    _Note.user_id == user_id,
                    _Note.trashed_at.is_(None),
                    _Note.id.in_(scope_note_ids),
                )
            )
        )
        .scalars()
        .all()
    )
    return set(rows)


@router.post("/ask", response_model=QuestionAnswerResponse)
async def ask_question(
    req: QuestionRequest,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """
    RAG 问答

    基于用户所有笔记的内容回答问题。
    """
    # 拒绝空/纯空白问题，避免无意义地消耗一次 LLM 调用（见 docs/decisions.md#F-31）
    if not req.question or not req.question.strip():
        raise AppError(EMPTY_QUESTION, "问题不能为空", 422)

    rag_service = RAGService()
    # A4/A6（round8 遗留）：/ask 原来**静默忽略**这两个字段 —— 与 retry_of 当年的坑同形。
    # 现在与流式端点同一套语义：先求交集（越权 0），再把 allow_general 透传。
    allow_ids = await _resolve_scope_note_ids(db, current_user.id, req.scope_note_ids)

    result = await rag_service.answer_question(
        question=req.question,
        user_id=current_user.id,
        allow_note_ids=allow_ids,
        allow_general=bool(req.allow_general_knowledge),
    )

    return QuestionAnswerResponse(
        question=req.question,
        answer=result["answer"],
        sources=[
            AnswerSource(
                note_id=s["note_id"],
                note_title=s["note_title"],
                chapter_title=s.get("chapter_title"),
                relevant_text=s["relevant_text"],
                # 定位字段（阶段 2.7）：漏传任何一个，前端就只能"显示来源"
                # 而不能"跳到原文"，且不会有报错 —— 属于静默降级
                chunk_id=s.get("chunk_id"),
                chunk_index=s.get("chunk_index"),
                char_start=s.get("char_start"),
                char_end=s.get("char_end"),
                heading_path=s.get("heading_path"),
                line_start=s.get("line_start"),
                line_end=s.get("line_end"),
            )
            for s in result.get("sources", [])
        ],
        provider=result.get("provider", ""),
        retrieval_status=result.get("retrieval_status", ""),
        no_context=bool(result.get("no_context", False)),
    )


def _load_sources(raw: Optional[str]) -> list:
    """把 `qa_turns.sources_json` 解成列表；坏数据返回空列表（不影响问答本身）。"""
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("sources_json 解析失败，A8 锚点将为空")
        return []
    return data if isinstance(data, list) else []


async def _load_original_texts(db: "AsyncSession", user_id: str, note_ids: List[str]) -> dict:
    """B② 的比对基准：按 `note_id` 读出笔记的 `clean.md` 原文

    ## 为什么必须拿原文，而不是 `relevant_text`

    `sources[i].relevant_text` 只是 chunk 的**前 200 字**（`rag_service.py:326`），
    真库 **795/897** 个 chunk 比 200 字长（均值 461）⇒ 拿它校验"逐字引文"会把
    合规引文判红（审计 `A-content.md` §2 A-04）。正确基准是
    `原文[char_start:char_end]`（`chunks` 的不变量，见 `schemas/knowledge.py:270`）。

    ## 读不到就是**降级**，不是抛错

    返回 `{}` 或缺少某个 note 时，`audit_quotes` 会给对应引文
    `degraded=True` 并单独计数 —— 降级不会被当成"校验通过"。
    """
    ids = [n for n in dict.fromkeys(note_ids or []) if n]
    if not ids:
        return {}

    from ..models.note import Note as _Note
    from ..services.note_service import get_clean_markdown_content

    # ⚠️ 授权交集**只有一处**：`_resolve_scope_note_ids`。这里原本内联写了一遍
    # `_Note.user_id == user_id, _Note.trashed_at.is_(None)`，被
    # `tests/test_scope_and_empty_body.py`（"单一来源"守卫）当场抓住 ——
    # 那个守卫存在的理由正是：这段语义改过多次（空集合曾因 `or None` 变成"不限"、
    # fallback 分支曾漏传导致范围逃逸），每多一份副本就多一次"只改一处"的机会。
    #
    # 收紧成"逐 id 取行"，而不是再写一次 `id IN (...)`：守卫
    # （`test_inline_intersection_removed`）钉的就是那个形状，且它用朴素子串计数、
    # **连注释也算** —— 所以这段说明刻意不提那个字面量。
    # 这里 N 只是"本轮被引用的笔记数"（通常 1–5，上限 = sources 条数 ≈ 8），
    # 逐次 `db.get` 在流结束后的这一次收尾里完全可接受。
    try:
        allowed = await _resolve_scope_note_ids(db, user_id, ids)
    except Exception as exc:  # noqa: BLE001 - 读原文失败只该降级，不该影响答案
        logger.warning("引用校验：解析笔记范围失败，整批降级 | %s: %s", type(exc).__name__, exc)
        return {}
    if not allowed:
        return {}

    rows = []
    try:
        for note_id in sorted(allowed):
            note = await db.get(_Note, note_id)
            if note is not None:
                rows.append(note)
    except Exception as exc:  # noqa: BLE001 - 读原文失败只该降级，不该影响答案
        logger.warning("引用校验：读取笔记失败，整批降级 | %s: %s", type(exc).__name__, exc)
        return {}

    texts: dict = {}
    for note in rows:
        try:
            text = await get_clean_markdown_content(note)
        except Exception as exc:  # noqa: BLE001 - 单篇失败只降级这一篇
            logger.warning("引用校验：读取原文失败 note=%s | %s: %s", note.id, type(exc).__name__, exc)
            text = None
        if text:
            texts[note.id] = text
    return texts


@router.post("/ask/stream", response_class=EventStreamResponse)
async def ask_question_stream(
    req: StreamQuestionRequest,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """
    RAG 问答流式接口（SSE）

    通过 Server-Sent Events 逐 token 返回 LLM 生成的回答，
    适合前端实时展示生成过程。

    流程：
    1. **解析/创建会话，读出最近 N 轮成功问答**（多轮，2026-11-13）
    2. 调用 rag_service.retrieve_context() 完成检索阶段（不调用 LLM）；
       追问时的检索词是"上一问 + 当前问"拼接的（否则"那它呢"检索不到）
    3. 首事件下发 retrieval_status / provider / session_id / history_used / retrieved_any
    4. **有据分支**与非流式 `rag_answer()` **共享同一段硬性规则常量**
       （`prompts.RAG_ANSWER_HARD_RULES`，A1 收口 2026-11-22），各端点只追加自己的输出格式段；
       有历史时在末尾追加"事实以本轮资料为准"的硬指令
    5. 调用 llm_service.chat_stream() 流式生成回答
    6. 流式结束后发送 sources（带 `answer_grounded` + `citation_audit`）与 done 事件，
       **并把这一轮落库**（成功/失败/中止三种都落，含 `prompt_version` 与引用审计）

    SSE 事件格式：
    - event: meta    data: {"retrieval_status": "...", "provider": "...", "session_id": "...", "history_used": 2}
    - event: token   data: {"content": "..."}                每个 token 片段
    - event: sources data: {"sources": [...], "provider": "..."}  流式结束后返回引用来源
    - event: done    data: {}                                结束标记
    - event: error   data: {"message": "..."}                异常情况
    """
    settings = get_settings()
    history_enabled = bool(getattr(settings, "qa_history_enabled", True))
    multiturn_enabled = history_enabled and bool(getattr(settings, "qa_multiturn_enabled", True))

    # 三轮预算的读取**不能用 `x or 默认值`**（2026-11-13 第二轮审计 MINOR-2）：
    # `or` 会把显式配置的 `0` 当成"没配"，于是 `QA_CONTEXT_MAX_TURNS=0`
    # （最自然的"不要带历史"写法）反而带上 6 轮，配置与行为相反且没有任何日志。
    # 现在 0 是有意义的取值，语义写在这里：
    #   - `max_turns=0`     → 不带任何历史（`assemble_messages` 天然支持）
    #   - `answer_chars=0`  → 单条答案不截断（`_clip` 对 `limit<=0` 原样返回）
    #   - `max_chars=0`     → 历史总量不限（`assemble_messages` 里对预算做 `>0` 判断）
    def _int_setting(name: str, default: int) -> int:
        value = getattr(settings, name, default)
        return default if value is None else int(value)

    max_turns = _int_setting("qa_context_max_turns", 6)
    answer_chars = _int_setting("qa_context_answer_chars", 400)
    max_chars = _int_setting("qa_context_max_chars", 4000)

    # 拒绝空/纯空白问题 —— 必须在**建会话之前**（2026-11-13 审计 m3）：
    # 原来这条校验在生成器里，于是一次 `{"question": ""}` 已经在库里留下一条
    # `turn_count=0` 的"未命名对话"，而用户没有办法只删一条空会话。
    if not req.question or not req.question.strip():
        raise AppError(EMPTY_QUESTION, "问题不能为空", 422)

    # ── 会话解析放在**流开始之前** ──
    #
    # 这样"会话已被删除"能以真正的 HTTP 404 返回（前端 `askQuestionStream` 抛 ApiError，
    # 据 error_code 清掉 ?s= 并提示）。放进生成器里就只能发一个 error 帧，
    # 而那时候响应的状态码已经发出去了，客户端得自己再解析一遍。
    #
    # `surface=SURFACE_GLOBAL` 是**校验**而不只是过滤（审计 M1）：拿一个笔记浮层会话的
    # id 来全库问答，会被判成"取不到"→ 404，而不是把 global 轮次写进 note 会话。
    session = None
    history: List[tuple] = []
    #: 要**替换**的那一轮（`retry_of` 指向它）；None 表示普通提问（2026-11-15）
    # retry_of 只存在于 StreamQuestionRequest 上（A5）。这里直接取属性而不是
    # getattr(..., None)（n5，round3）：后者会把"传错请求类型"这类错误静默吞掉。
    retry_of = req.retry_of or None
    #: A8：追问时拼进检索词的上文锚点（上一轮引用到的笔记标题）
    anchor_titles: list[str] = []
    retry_target = None
    if history_enabled:
        if req.session_id:
            session = await qa_service.get_or_create_session(
                db, user_id=current_user.id, session_id=req.session_id, surface=SURFACE_GLOBAL
            )
            if session is None:
                # 区分"真的没了"与"入口不对"（第二轮审计 MINOR-4）：两者都是 404
                # （不泄露存在性），但码不同 —— 否则把一个仍在笔记浮层里的会话
                # 说成"已被删除"，用户会去找备份。见 `get_session_by_id` 的说明。
                still_there = await qa_service.get_session_by_id(db, user_id=current_user.id, session_id=req.session_id)
                if still_there is not None:
                    raise AppError(QA_SESSION_SURFACE_MISMATCH, "这个对话属于另一个入口", 404)
                raise AppError(QA_SESSION_NOT_FOUND, "对话不存在或已被删除", 404)
        else:
            session = await qa_service.get_or_create_session(
                db, user_id=current_user.id, surface=SURFACE_GLOBAL, first_question=req.question
            )

        # ── 「重新生成」的目标校验（2026-11-15）──
        #
        # `req.retry_of` 指向**要被替换**的那一轮。四种拒绝各有独立错误码：
        # 取不到/跨会话 404、已替换 409、非成功轮 422、非最新轮 422。
        # 拒绝要明确 —— 静默当成普通提问会让用户以为按钮没生效。
        if retry_of:
            if session is None:
                raise AppError(QA_RETRY_TARGET_INVALID, "要重新生成的回答不在这个对话里", 404)
            retry_target = await qa_service.get_turn(db, user_id=current_user.id, turn_id=retry_of)
            if retry_target is None or retry_target.session_id != session.id:
                raise AppError(QA_RETRY_TARGET_INVALID, "要重新生成的回答不在这个对话里", 404)
            if retry_target.status == TURN_STATUS_SUPERSEDED:
                raise AppError(QA_RETRY_SUPERSEDED, "这条回答已经被重新生成过，请对最新那条操作", 409)
            if retry_target.status != TURN_STATUS_OK:
                raise AppError(QA_RETRY_NOT_OK, "失败的问答请用「重试」，不要用「重新生成」", 422)
            if not await qa_service.is_latest_turn(db, session_id=session.id, turn_id=retry_target.id):
                raise AppError(QA_RETRY_NOT_LATEST, "只能对最新一条回答重新生成", 422)

        if session is not None and multiturn_enabled:
            # 重新生成时，上下文只取**该轮之前**的轮次（2026-11-15）：
            # 否则模型会看着自己上一次的回答再答一遍 —— 那不是"换个说法"，
            # 而是被上一版牵着走，越改越像。
            #
            # ⚠️ 「之前」这个判据**必须交给 SQL 的 `(created_at, rowid)` 游标**
            # （2026-11-23，M1 P1）：改造前这里是 Python 侧的
            # `[t for t in turns if t.created_at < retry_target.created_at]`，
            # 而本机 Windows 时钟粒度约 15.6ms，同一刻度内两轮 `created_at`
            # **逐字节相同** ⇒ 目标轮之前、但落在同一刻度的那些轮次被一起判成
            # "不早于目标"而丢掉，且**不报错**：表现只是"重新生成时前面几轮
            # 上下文凭空消失"，越快的机器越容易命中。
            # 服务层的 `before_turn_id` 用插入序 `rowid` 做 tiebreak（见
            # `qa_history_service.insert_seq()`），与时钟分辨率无关。
            turns = await qa_service.recent_ok_turns(
                db,
                session_id=session.id,
                user_id=current_user.id,
                limit=max_turns,
                before_turn_id=(retry_of or None),
            )
            history = usable_history([(t.question, t.answer, t.status) for t in turns])
            # A8：追问的上文锚点 = 上一轮回答引用到的**第一篇**笔记标题。
            # `recent_ok_turns` 按时间升序返回，所以上一轮是 turns[-1]。
            #
            # ⚠️ round7：这里原来读 `turns[-1].sources` —— 模型上没有这个属性
            # （`models/qa_history.py:139` 是 `sources_json`），而 `getattr` 给了默认值
            # `None`，于是**不报错、也永远拿不到锚点**：整条 A8 在真实会话里是死的。
            # 9 条用例全绿也发现不了，因为它们只测函数不测接线。
            # A8 **默认关闭**（2026-11-17 实测）：基线已拼上一问，而锚点只是笔记标题，
            # 与上一问高度重合 ⇒ 没有新增信息量。A/B 实测 Δ = +0.0 点（20.0% vs 20.0%），
            # 未达报告要求的 +5 点，按"否则回退"处理。
            #
            # 保留 `build_retrieval_query` 的第 3 参与 9 条用例：将来若有更好的锚点来源
            # （章节名 / 实体名），先跑 A/B 达标再打开这里。
            # 需要打开时把下面的条件改成 `if turns and _A8_ANCHOR_ENABLED:` 即可。
            if turns and _A8_ANCHOR_ENABLED:
                prev_sources = _load_sources(turns[-1].sources_json)
                for src in prev_sources[:1]:
                    if isinstance(src, dict) and src.get("note_title"):
                        anchor_titles.append(str(src["note_title"]))

        # 把连接还回去（审计 m7）：`database.py` 写明流式端点会在**整个流期间**持有
        # 请求作用域的 session，而这里读完之后只剩生成器里的落库（用的是独立 session）。
        # 只读事务的提交没有副作用，但能让一条连接在几十秒的生成期间不被占住。
        await db.commit()

    #: 追问时的检索词 = 上一问 + 当前问（计划 §4.3）
    prev_question = history[-1][0] if history else None
    retrieval_query = build_retrieval_query(prev_question, req.question, anchor_titles)
    #: 本轮**实际**带上的轮数。审计 m1：`len(history)` 是"想带几轮"，超预算时会被裁掉，
    #: 落库与 `meta` 都必须用真实值，否则这个排障信号会撒谎。
    context_turns = context_turns_used(
        history=history, max_turns=max_turns, answer_chars=answer_chars, max_chars=max_chars
    )
    session_id = session.id if session is not None else None

    #: 本轮是否已经落库（A1：`done` 之前要拿 id，所以提前落一次；finally 兜底不重复）
    persisted = False
    #: 内层写库任务（第三轮审计：持有它才能在 finally 里判断"是否仍在飞"）
    persist_task: "asyncio.Task | None" = None
    #: 本轮**本应**落库吗（历史关闭 / 无会话 id 时不写是正常的，不该在 finally 反复重试）
    should_persist = history_enabled and session_id is not None

    async def _persist_completed_turn(
        *,
        status: str,
        answer_text: str,
        error_code: Optional[str] = None,
        provider: Optional[str] = None,
        sources: Optional[list] = None,
        retrieval_status: Optional[str] = None,
        latency_ms: Optional[int] = None,
        scope_note_ids: Optional[list] = None,
        prompt_version: Optional[str] = None,
        citation_audit: Optional[dict] = None,
    ) -> Optional[str]:
        """落库一轮，返回新轮 id（`done` 事件要用它回填前端）。

        n1（round3）：注解原来写 `-> None`，而函数体在末尾 `return created.id` ——
        ruff 管不到，mypy/IDE 就会把这个类型错误当成不存在。
        """
        """用一个**独立的 DB 会话**落库

        ⚠️ 不复用请求作用域的 `db`：流式响应的生成器可能比依赖的生命周期活得更久
        （客户端慢速读取、或断开后仍在收尾），而 `Depends(get_db)` 会在响应结束时关闭会话。
        独立会话让"写历史"与"请求生命周期"解耦，这也是能安全处理 `CancelledError` 的前提。
        """
        if not history_enabled or session_id is None:
            return
        # 落库逻辑在服务层（第二轮审计 NIT-1）：`surface` 必填，两个端点各写一份
        # 时已经分叉过一次（默认值把 note 会话过滤掉 → 静默不落库）。
        created = await qa_service.persist_turn(
            user_id=current_user.id,
            session_id=session_id,
            surface=SURFACE_GLOBAL,
            question=req.question,
            answer=answer_text,
            status=status,
            error_code=error_code,
            provider=provider,
            retrieval_status=retrieval_status,
            retrieval_query=retrieval_query,
            sources=sources,
            # B4：把**生效后**的范围带下去（allow_ids 是求过交集的，越权 id 已被丢弃）
            scope_note_ids=scope_note_ids,
            context_turns=context_turns,
            latency_ms=latency_ms,
            # A1：这一轮是哪一版提示词答的（列存在但从来没人写，U6 的 12/12 NULL 就是它）
            prompt_version=prompt_version,
            # A2：引用审计（coverage / invalid_refs / cited_count / source_count）
            citation_audit=citation_audit,
        )

        # 「重新生成」的**替换**动作（2026-11-15）：先写新轮，成功了再把旧轮标掉。
        #
        # 三个必须：① 只有 `status == ok` 才标 —— 新轮失败还标旧轮，两轮内容一起没；
        # ② 旧轮 id 取 `req.retry_of`，不依赖新轮返回什么；
        # ③ 失败要吞掉异常：替换是**收尾动作**，它挂了不该让"回答其实已经落库"变红。
        if retry_of and status == TURN_STATUS_OK:
            # ⚠️ `db` 是**位置参数**（`qa_history_service.py` 的签名），漏了它必抛
            # TypeError；而下面的 `except Exception` 会把它吞成一行 warning ——
            # 于是「重新生成」看起来正常，实际旧轮永不 superseded、`turn_count` 不减、
            # 刷新后新旧两条并存（2026-11-15 第二轮审计 blocker，实测复现）。
            # 失败仍然只警告（替换是收尾动作），但错误类型要打全，便于下次定位。
            try:
                await qa_service.supersede_turn(db, session_id=session_id, turn_id=retry_of)
            except Exception as exc:  # noqa: BLE001
                logger.warning("替换旧轮失败（新轮已落库）: %s: %s", type(exc).__name__, exc)

        #: 新轮 id（A1）：`done` 事件用它回传，前端回填 `history[0].id`
        return getattr(created, "id", None)

    async def _build_citation_payload(answer_text: str, source_list: list, *, allow_storage_read: bool) -> tuple:
        """算一份可落库的 `citation_audit`：A2（引用结构）+ E② + B② + A–E 格式判据

        ## 为什么全都在**流结束后**算（A2 的时序约束）

        SSE 是 token 先、`sources` 后。「末尾有没有违约收纳段」「每条引文来自哪一段」
        这些输入流到一半时并不存在 ⇒ 只能在答案全貌到手后判，既不能在 `meta` 里预言，
        也不能在流中剥离（见 `citation_contract` 模块文档的 E② 一节）。

        E② 的剥离只作用于**这次判定的输入**：已下发的 token 不改，落库的
        `qa_turns.answer` 也仍是模型原话；违约事实由 `out_of_source_stripped` /
        `stripped_chars` / `out_of_source_invalid_refs` 三个审计字段承担。
        ⚠️ C-03：剥离**不**影响 `invalid_refs`（按剥离前算），也不许让
        `answer_grounded` 从 false 变 true（它要求正文有标注 ∧ 整段答案无越界编号
        ∧ 正文覆盖率 ≥ `MIN_CITED_COVERAGE`），否则"把越界引用写进违约收纳段"
        就等于把它从证据里删掉。
        ⚠️ 2026-11-23 批准项 ①：覆盖率的**分母与分子**不用剥离文本，而用
        `exclude_out_of_source_sections`（「资料外补充」整节**无条件**排除）——
        合规收纳段不该稀释引用密度。两者对 `[n]` 的处理恒等，所以这里只有
        `sentence_count` / `cited_sentence_count` 会变（见 `citation_contract` 模块说明）。

        Args:
            answer_text: 完整答案（已拼接的全部 token）
            source_list: 本轮 sources
            allow_storage_read: 是否读原文（B② 的基准）。收尾兜底路径传 `False`：
                流被取消/生成器被收尾时不该再发一次存储 IO，此时引文全部标成
                降级（`degraded=True` 单独计数，不会被当成通过）

        Returns:
            `(payload, citation)` —— `citation.answer_grounded` 仍要单独下发/回填
        """
        citation = audit_citation(answer_text, len(source_list))
        payload = citation.as_dict()
        # A–E 的格式判据（B①/C①/D①/D②/E①/E③，advisory：只进审计，不改 grounded）
        payload["format"] = audit_answer_format(answer_text, len(source_list)).as_dict()

        originals = None
        if allow_storage_read:
            refs = {ref for ref, _ in extract_quotes(answer_text)}
            note_ids = [
                source_list[ref - 1].get("note_id")
                for ref in sorted(refs)
                if 1 <= ref <= len(source_list) and isinstance(source_list[ref - 1], dict)
            ]
            originals = await _load_original_texts(db, current_user.id, note_ids)
        # B② 逐字引文（`originals=None` ⇒ 全部走降级路径并单独计数）
        payload["quotes"] = audit_quotes(answer_text, source_list, originals).as_dict()
        return payload, citation

    async def event_stream():
        # fallback 分支会改写检索词（审计 m2），所以先声明（`nonlocal` 必须在**任何读之前**）
        nonlocal retrieval_query, persisted, persist_task
        answer_parts: list[str] = []
        started_at = time.monotonic()
        # `finally` 的状态机（第三轮审计 M2）：默认 ok，只在正常走到 `done` 之后成立；
        # 中途被关闭（GeneratorExit / aclose）时状态仍是 ok ⇒ finally 会按 aborted 记。
        status = TURN_STATUS_OK
        error_code: Optional[str] = None
        provider = ""
        sources: list = []
        retrieval_status = ""
        completed = False
        #: 本轮引用审计（A2 + A-04）。正常路径在发送 `sources` 前算好并复用；
        #: 异常/取消时它是 `None`，由 finally 补算（此时不读原文，引文全部标降级）
        citation_audit: Optional[dict] = None
        try:
            # 1. 检索阶段（不调用 LLM）。追问时用拼接后的检索词。
            rag_service = RAGService()
            # A4 范围过滤：先与"本人未回收站的笔记"**求交集** —— 越权在这里被丢掉，
            # 而不是靠检索层再判一次（那需要多一次查询，且容易漏）。
            allow_ids = None
            # 空列表与 None 语义不同：前者是「范围为空」（必须 0 条），后者是「不限」。
            # 用真值判断会把空列表当成没传。
            allow_ids = await _resolve_scope_note_ids(db, current_user.id, req.scope_note_ids)
            if allow_ids is not None and not allow_ids:
                # 传的都是别人的 / 已删除的：范围为空 ⇒ 检索返回 0 条，
                # 走"没找到"分支 —— 不报 400（客户端可能只是文件夹里混了别人的笔记）。
                logger.info("scope 交集为空，本次检索范围为空")

            retrieval = await rag_service.retrieve_context(
                question=retrieval_query,
                user_id=current_user.id,
                allow_note_ids=allow_ids,
            )
            context = retrieval["context"]
            sources = retrieval["sources"]
            provider = retrieval["provider"]
            retrieval_status = retrieval.get("retrieval_status", "")

            # 1b. 追问时若拼接检索为空，退回只用当前问再检一次（计划 §4.3）。
            #     两次都空就如实回答"没有找到相关片段"，不编造。
            # 语料为空时不要再检索一次（第二轮审计 MINOR-8）：新用户 / 还没补向量时
            # "拼接词没命中"是必然的，第二遍同样必然为空 —— 白跑一次 embedding + 向量检索。
            if not sources and prev_question and not retrieval.get("corpus_empty"):
                # round8 blocker：这条 fallback 原来**没带白名单** —— 追问我用拼接词在
                # scope 内没命中、再用当前问重检时，范围就放开了（越权/范围逃逸）。
                retry = await rag_service.retrieve_context(
                    question=req.question,
                    user_id=current_user.id,
                    allow_note_ids=allow_ids,
                )
                if retry.get("sources"):
                    retrieval = retry
                    context = retry["context"]
                    sources = retry["sources"]
                    provider = retry["provider"]
                    retrieval_status = retry.get("retrieval_status", "")
                    # 记下**真正**用过的查询词（审计 m2）：`retrieval_query` 这一列存在的
                    # 唯一理由就是归因"这轮为什么没检索到"，回退了却仍记拼接词等于自相矛盾。
                    retrieval_query = req.question

            # 2. 首事件下发检索降级状态 + 会话（前端据此写 ?s= 与提示"参考了 N 轮上文"）
            #
            # `retrieved_any`：**检索到了片段**（= 改造前那个 `grounded` 的真实语义）。
            # `grounded`：同值别名，**deprecated**，保留一段时间以免破坏老前端。
            # ⚠️ 这里**不能**下发 `answer_grounded`：答案还没生成，judge 不出来。
            # 见模块文档的「时序约束」。
            retrieved_any = bool(context.strip())
            yield f"event: meta\ndata: {json.dumps({'retrieval_status': retrieval_status, 'provider': provider, 'session_id': session_id, 'history_used': context_turns, 'retrieved_any': retrieved_any, 'grounded': retrieved_any}, ensure_ascii=False)}\n\n"

            # 3. 构建 messages（有历史时把最近几轮插在 system 与当前问之间）
            llm_service = LLMService()
            # 无检索依据时**不许凭自有知识作答**（2026-11-15 审计 blocker #3）：
            # 原来这里让模型"用你自己的知识来回答"，于是用户看到一段像模像样的答案，
            # 却以为那是从自己笔记里查到的 —— 这比直接说"没找到"危险得多。
            # 同一问题的非流式端点（`/ask`）一直答"没找到"，两个端点必须一致。
            grounded = retrieved_any
            # A6：用户**显式**打开"允许通用知识"时才走这条路（默认关闭）。
            use_general = (not grounded) and bool(getattr(req, "allow_general_knowledge", False))
            # A1 第 3 条：拒答/降级的**成因**由代码选文案，不让模型组织。
            # 只在"有检索依据 / 完全没检索到"两支出注入：`use_general` 是用户显式
            # 要求走通用知识，成因与它无关（注入反而会让模型去解释一个没人问的问题）。
            degraded_notice = None if use_general else retrieval_degraded_notice(retrieval_status)
            if use_general:
                system_prompt = RAG_ANSWER_STREAM_GENERAL_SYSTEM_PROMPT
                user_content = req.question
            elif not grounded:
                system_prompt = RAG_ANSWER_STREAM_NO_CONTEXT_SYSTEM_PROMPT
                user_content = req.question
                if degraded_notice:
                    # 成因放在问题**之前**：它属于"发起前就已知的前提"，
                    # 而且必须让模型在写拒答之前就看到（否则它会编一个原因）。
                    user_content = f"{user_content}\n\n{RETRIEVAL_DEGRADED_BLOCK_HEADER}\n{degraded_notice}"
            else:
                # A1 第 1/2 条：有据分支改用 `RAG_ANSWER_HARD_RULES`（草案 1 排他版，
                # A–E 五段）。改造前这里写的是「可以结合你自己的知识来回答」+
                # 「尽力提供有价值的回答」—— 正是 P0-1 那两句"在明确指示模型编造"。
                system_prompt = RAG_ANSWER_STREAM_SYSTEM_PROMPT
                user_content = rag_answer_stream_user_content(req.question, context, degraded_notice=degraded_notice)

            messages = assemble_messages(
                system_prompt=system_prompt,
                current_user_content=user_content,
                history=history,
                max_turns=max_turns,
                answer_chars=answer_chars,
                max_chars=max_chars,
            )

            # 4. 流式输出 token（累积起来供落库：中止时也要保留已生成的部分）
            # A6（round8）：标注**由代码**先发出去，不依赖模型写。只写进 prompt 的话，
            # 模型不写就没有标注 —— 那样"未标注的模型知识 = 0"是假的。
            if use_general:
                yield_prefix = _GENERAL_PREFIX + "\n\n"
                answer_parts.append(yield_prefix)
                yield f"event: token\ndata: {json.dumps({'content': yield_prefix}, ensure_ascii=False)}\n\n"

            # A6 去重（2026-11-18 回归审计）：提示词只说了"不要写"，那不是保证。
            # 实测模型仍会自己写一遍 ⇒ 出现两次横幅。所以输出侧兜一层：
            # 只剥**开头**的一次（模型通常在开头重复），且必须在同一位置剥，
            # 否则模型正常行文里提到这句话就会被误删。
            _stripped_leading = False
            _pending = ""  # 用于跨 chunk 检测开头横幅

            async for chunk in llm_service.chat_stream(messages, scene="rag_answer_stream"):
                if use_general and not _stripped_leading:
                    _pending += chunk
                    # 判据是「当前缓冲**是否可能**是横幅的前缀」，不是「是否纯空白」——
                    # 后者会让半个横幅（如「以下内容来自」）立刻定型并当正文发出，
                    # 后半个照常到达 ⇒ 最终仍是 2 次（回归审计 R1 实测）。
                    head = _pending.lstrip()
                    if len(head) < len(_GENERAL_PREFIX) and _GENERAL_PREFIX.startswith(head):
                        continue  # 还可能是横幅开头，继续等
                    candidate = _strip_general_banner(_pending).lstrip(chr(10))
                    if not candidate:
                        # 横幅恰好在本块结束，紧随的换行落在下一块：保持“未定型”
                        # 让下一块的开头也被清掉（否则正文会带前导空行）。
                        _pending = ""
                        continue
                    chunk = candidate
                    _stripped_leading = True
                    _pending = ""
                answer_parts.append(chunk)
                yield f"event: token\ndata: {json.dumps({'content': chunk}, ensure_ascii=False)}\n\n"

            if use_general and not _stripped_leading and _pending:
                # 流很短，整段折在缓冲里（或整段就是一个横幅前缀）
                tail = _strip_general_banner(_pending)
                if tail.strip():
                    answer_parts.append(tail)
                    yield f"event: token\ndata: {json.dumps({'content': tail}, ensure_ascii=False)}\n\n"

            # 5. 算引用审计 + 发送 sources 事件
            #
            # A2：`answer_grounded` / `citation_audit` 只能在**这里**算 —— 答案已经
            # 全部到达、`sources` 也在手上，两个输入齐了。这也是唯一的合法时机：
            # 首事件时答案还不存在（见模块文档「时序约束」）。
            #
            # A-04 整改：这一份审计里还多了三件**流末尾才能判**的东西 ——
            # ① E② 违约收纳段是否该剥离（`out_of_source_stripped`）；
            # ② B② 每条逐字引文是否来自 `原文[char_start:char_end]`（`quotes`）；
            # ③ A–E 的格式判据（`format`，advisory）。
            citation_audit, citation = await _build_citation_payload(
                "".join(answer_parts), sources, allow_storage_read=True
            )
            yield (
                "event: sources\ndata: "
                f"{json.dumps({'sources': sources, 'provider': provider, 'answer_grounded': citation.answer_grounded, 'citation_audit': citation_audit}, ensure_ascii=False)}\n\n"
            )

            # 6. 先落库拿到本轮 id，再发 done（A1）
            #
            # 为什么把落库提前：`done` 发出时若还没落库，就拿不到 id，前端页内新轮
            # 永远补不上 `history[0].id` ⇒ 点「重新生成」传 undefined ⇒ 服务端当普通
            # 提问处理（多一条而不是替换一条，`QA.tsx` 注释警告过的形态）。
            # 「必须在 finally 落库」的保证不放松：下面 `persisted` 只是防重复，
            # 提前落库失败时 finally 仍会补写一次。
            turn_id = None
            # 用 **Task** 持有这次写库（2026-11-16 第三轮审计）：裸 `shield(coro)` 被取消时
            # 内层协程仍在跑并提交，而 `persisted` 仍是 False ⇒ finally 又写一次，
            # 实测得到 ok + aborted 两条、turn_count=2。持有 Task 才能"先看它在不在飞"。
            persist_task = asyncio.create_task(
                _persist_completed_turn(
                    status=TURN_STATUS_OK,
                    answer_text="".join(answer_parts),
                    provider=provider or None,
                    sources=sources,
                    retrieval_status=retrieval_status or None,
                    latency_ms=int((time.monotonic() - started_at) * 1000),
                    # B4：把**生效后**的范围带下去（round8 blocker：原来两个调用点都没传，
                    # 参数加了却没人给值，`scope_json` 恒 NULL —— 死代码）
                    scope_note_ids=(sorted(allow_ids) if allow_ids is not None else None),
                    # A1 第 5 条：`prompt_version` 列至今 12/12 NULL（U6），因为**没人传值**。
                    # 这里开始真的写，于是"这一轮是哪一版提示词答的"可回答。
                    prompt_version=prompt_version("rag_answer_stream"),
                    # A2：引用审计随轮次落库（`qa_turns.citation_audit`）—— 告警不再
                    # "刷新即失"，也让"换完提示词之后覆盖率分布变成什么样"可事后统计。
                    citation_audit=citation_audit,
                )
            )
            try:
                turn_id = await asyncio.shield(persist_task)
                # M2（round4）：`persisted` 必须表示"确实写进去了"，而不是"这段跑过了"。
                # `_persist_completed_turn` 在 `persist_turn` 失败时返回 None —— 那时
                # finally 必须补写，否则这一轮直接消失（审计探针 E2 实测 0 条）。
                persisted = turn_id is not None
            except Exception:  # noqa: BLE001 - 提前落库失败/被取消都不阻断回答
                logger.warning("提前落库未完成，交由 finally 处理", exc_info=True)

            # 7. 发送 done 事件（A1：带上本轮 turn_id，前端据此回填）
            done_payload: dict = {}
            if turn_id:
                done_payload["turn_id"] = turn_id
            # A2：结论也随 `done` 再下发一次。`sources` 与 `done` 之间理论上没有别的
            # 事件，但客户端可能只处理 `done`（例如重连后只关心终态）；两处同值不冲突。
            done_payload["answer_grounded"] = citation.answer_grounded
            done_payload["citation_audit"] = citation_audit
            yield f"event: done\ndata: {json.dumps(done_payload, ensure_ascii=False)}\n\n"

            completed = True
        except asyncio.CancelledError:
            # 客户端断开 / 用户点「停止生成」：这一轮最需要回看，标成 aborted 后交给 finally
            status = TURN_STATUS_ABORTED
            raise
        except Exception as e:
            logger.warning(f"SSE 流式问答失败: {e}", exc_info=True)
            status = TURN_STATUS_FAILED
            error_code = classify_exception(e)
            # 只发稳定错误码 + 固定中文文案（第二轮审计 MINOR-5）：原来把 `str(e)` 原样下发，
            # SQLAlchemy 的 OperationalError 文本里带 SQL 与绑定参数 —— DB 故障时等于把
            # 内部结构送到界面上。详细异常只进日志（上面那行 warning 已带 exc_info）。
            yield f"event: error\ndata: {json.dumps({'message': '生成回答时出错，请稍后重试', 'error_code': error_code}, ensure_ascii=False)}\n\n"
        finally:
            # ★ 落库必须在 `finally`（第三轮审计 M2；计划 §4.5 原话也是"必须放在 finally 里"）。
            # 原来只在两个 `except` 里写，而生成器被 `aclose()` 收尾时抛的是 `GeneratorExit`
            # —— `BaseException` 的子类，两个 except 都抓不到，于是这一轮的 question 与
            # 半截答案一起消失（探针实测 0 条）。本机 uvicorn 暂时走 task-group 取消路径
            # （抛 CancelledError）才有幸没丢；换 server 或升 ASGI spec 就变成静默丢数据。
            if not completed and status == TURN_STATUS_OK:
                # 既没正常结束、也没报错 ⇒ 是被中途关闭的，按"中止"记，不假装成功
                status = TURN_STATUS_ABORTED
            # 已在发送 `done` 之前落过（A1）就不再重复写。
            # 注意不能用 `return` 提前退出 —— `finally` 里的 return 会吞掉异常（ruff B012）。
            #
            # 关键（第三轮审计）：`persist_task` 可能**仍在飞**（取消落在 shield 窗口内）。
            # 此时它最终会提交，所以这里必须先等它，而不是直接补写 —— 否则写两条。
            if not persisted and persist_task is not None:
                try:
                    flight_result = await asyncio.shield(persist_task)
                    persisted = flight_result is not None
                except Exception:  # noqa: BLE001 - 在飞任务失败 ⇒ 下面补写
                    logger.warning("在飞落库任务失败，改由 finally 补写", exc_info=True)

            if not persisted and should_persist:
                try:
                    # 补写路径的审计从**已生成的那部分**现算（此前的 `citation_audit` 可能
                    # 压根没算过：异常/取消可能发生在 sources 事件之前）。
                    #
                    # A-04：口径与正常路径一致（同一批判据、同一个键），但
                    # `allow_storage_read=False` —— 收尾时不再发一次存储 IO，引文全部
                    # 走降级路径并在 `quotes.degraded` 里计数（降级不等于通过）。
                    if citation_audit is None:
                        citation_audit = (
                            await _build_citation_payload("".join(answer_parts), sources, allow_storage_read=False)
                        )[0]
                    await asyncio.shield(
                        _persist_completed_turn(
                            status=status,
                            answer_text="".join(answer_parts),
                            error_code=error_code,
                            provider=provider or None,
                            sources=sources,
                            retrieval_status=retrieval_status or None,
                            latency_ms=int((time.monotonic() - started_at) * 1000),
                            # B4：补写路径同样要带范围（round8 blocker：两处都没传）
                            scope_note_ids=(sorted(allow_ids) if allow_ids is not None else None),
                            # A1 / A2：两条路（`done` 之前 / 收尾补写）口径必须一致，
                            # 否则"中止的轮次没有版本号、成功的轮次有"会污染按版本分组。
                            prompt_version=prompt_version("rag_answer_stream"),
                            citation_audit=citation_audit,
                        )
                    )
                except Exception:  # noqa: BLE001 - 收尾写库失败不影响已发出的内容
                    logger.warning("流式问答收尾落库失败（忽略）", exc_info=True)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
