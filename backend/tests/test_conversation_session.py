"""
ConversationSession 多轮对话模式单元测试

测试内容：
1. ConversationSession 消息累积
2. ConversationSession 上下文裁剪
3. ConversationSession 对话轮次计数
4. _parse_understanding_response JSON 解析容错
5. _parse_questions_response JSON 解析容错
6. 知识提取会话的 system prompt 验证
7. 题目生成会话的 system prompt 验证
8. UnderstandingSession 子类:不累积历史原文、标题列表去重、容错与上限
"""

import json
import pytest
from unittest.mock import AsyncMock, MagicMock


def _detailed(content: str, truncated: bool = False, finish_reason: str = "stop") -> dict:
    """构造 chat_detailed() 的返回结构

    会话层（UnderstandingSession / ConversationSession）已从 chat() 迁移到
    chat_detailed()（后者额外返回 finish_reason/truncated，用于感知 JSON 截断，
    见 docs/decisions.md#F-33）。测试原先 mock 的是 chat() 并返回纯字符串，
    与会话层实际调用的方法不匹配 —— 而 mock 是 MagicMock，调用未配置的
    chat_detailed() 会拿到一个 MagicMock 而非 awaitable，于是报
    "object MagicMock can't be used in 'await' expression"。
    本 helper 让 mock 与会话层的真实契约一致。
    """
    return {
        "content": content,
        "truncated": truncated,
        "finish_reason": finish_reason,
        "usage": {},
    }


def _mock_llm(responses):
    """构造一个同时支持 chat() 与 chat_detailed() 的 LLM mock

    两个方法的调用者不同，必须都配置：
    - `ConversationSession.ask()` 走 `chat()`，返回纯字符串
    - `UnderstandingSession.ask()` 走 `chat_detailed()`，返回 dict
      （它需要 finish_reason 来感知 JSON 截断，见 docs/decisions.md#F-33）

    只配置其中一个会让另一个返回裸 MagicMock，报
    "object MagicMock can't be used in 'await' expression"。

    调用记录统一挂在 `llm.chat.call_args_list` 上（两个方法的调用都会写入），
    因此断言"第 N 次调用收到了哪些消息"时不必关心会话子类走的是哪个方法 ——
    这正是本文件此前反复出错的地方。

    Args:
        responses: 传入列表表示"按顺序返回每个值"（用尽后抛 StopIteration，
                   与原用例语义一致）；传入单个值表示"每次都返回它"。
    """
    llm = MagicMock()
    calls = []
    state = {"n": 0}
    seq = list(responses) if isinstance(responses, list) else None

    def _next():
        if seq is None:
            return responses
        idx = state["n"]
        if idx >= len(seq):
            raise StopIteration("no more mocked responses")
        state["n"] = idx + 1
        return seq[idx]

    async def _chat(messages, **kwargs):
        calls.append(((messages,), kwargs))
        return _next()

    async def _chat_detailed(messages, **kwargs):
        calls.append(((messages,), kwargs))
        return _detailed(_next())

    llm.chat = AsyncMock(side_effect=_chat)
    llm.chat_detailed = AsyncMock(side_effect=_chat_detailed)
    # 让两个方法共享**同一个真实调用日志**。
    # 直接给 chat.call_args_list 赋一个新 list 是不行的：AsyncMock 每次调用
    # 仍会往它自己的内部列表追加，两边不同步（表现为 len(calls) 翻倍）。
    # 这里把 chat_detailed 的日志指向 chat 的内部列表，从而统一读数。
    llm.chat_detailed.call_args_list = llm.chat.call_args_list
    return llm


# ---- ConversationSession 测试 ----


def test_conversation_session_init():
    """测试 ConversationSession 初始化"""
    from app.services.llm_service import ConversationSession

    mock_llm = MagicMock()
    session = ConversationSession(
        mock_llm,
        system_prompt="你是助手",
        temperature=0.5,
        max_tokens=2048,
        max_context_pairs=10,
    )

    assert len(session._messages) == 1
    assert session._messages[0]["role"] == "system"
    assert session._messages[0]["content"] == "你是助手"
    assert session._temperature == 0.5
    assert session._max_tokens == 2048
    assert session.message_count == 1
    assert session.turn_count == 0


@pytest.mark.asyncio
async def test_conversation_session_ask_accumulates_messages():
    """测试 ask() 方法累积消息"""
    from app.services.llm_service import ConversationSession

    mock_llm = _mock_llm('{"points": []}')

    session = ConversationSession(mock_llm, system_prompt="你是助手")

    # 第一次 ask
    result1 = await session.ask("第一个问题")
    assert result1 == '{"points": []}'
    assert session.message_count == 3  # system + user + assistant
    assert session.turn_count == 1

    # 第二次 ask
    result2 = await session.ask("第二个问题")
    assert session.message_count == 5  # system + 2*(user + assistant)
    assert session.turn_count == 2

    # 验证 chat 被调用时传入了累积的 messages
    # ConversationSession.ask() 走 chat()（返回纯字符串）；
    # UnderstandingSession 才走 chat_detailed()。断言要对准实际调用的方法。
    calls = mock_llm.chat.call_args_list
    assert len(calls) == 2

    # 注意：chat 接收的是 _messages 的引用，mock 记录的是最终状态
    # 所以两次调用记录的都是同一个列表（最终5条消息）
    # 验证核心行为：第二次调用时 messages 包含第一轮的对话历史
    second_messages = calls[1][0][0]
    assert len(second_messages) == 5  # system + 2轮对话
    # 验证历史消息存在
    user_contents = [m["content"] for m in second_messages if m["role"] == "user"]
    assert "第一个问题" in user_contents
    assert "第二个问题" in user_contents


@pytest.mark.asyncio
async def test_conversation_session_trim():
    """测试上下文裁剪：超过 max_context_pairs 时裁剪中间对话"""
    from app.services.llm_service import ConversationSession

    mock_llm = _mock_llm("回复")

    session = ConversationSession(mock_llm, system_prompt="你是助手", max_context_pairs=3)

    # 进行4轮对话（超过 max_context_pairs=3）
    for i in range(4):
        await session.ask(f"问题{i}")

    # 裁剪后应保留 system + 最近3轮对话
    assert session.message_count == 1 + 3 * 2  # system + 3轮
    assert session.turn_count == 3  # 注意：turn_count 基于当前消息数计算

    # 验证 system 消息保留
    assert session._messages[0]["role"] == "system"

    # 验证最近3轮对话保留
    recent_user_contents = [m["content"] for m in session._messages if m["role"] == "user"]
    assert "问题1" in recent_user_contents
    assert "问题2" in recent_user_contents
    assert "问题3" in recent_user_contents
    # 问题0 应该被裁剪掉了
    assert "问题0" not in recent_user_contents


@pytest.mark.asyncio
async def test_conversation_session_no_trim_when_under_limit():
    """测试未超过限制时不裁剪"""
    from app.services.llm_service import ConversationSession

    mock_llm = _mock_llm("回复")

    session = ConversationSession(mock_llm, system_prompt="你是助手", max_context_pairs=10)

    # 进行3轮对话（未超过 max_context_pairs=10）
    for i in range(3):
        await session.ask(f"问题{i}")

    # 不应裁剪
    assert session.message_count == 1 + 3 * 2  # system + 3轮
    assert session.turn_count == 3


def test_conversation_session_message_and_turn_count():
    """测试 message_count 和 turn_count 属性"""
    from app.services.llm_service import ConversationSession

    mock_llm = MagicMock()
    session = ConversationSession(mock_llm, system_prompt="你是助手")

    # 初始状态
    assert session.message_count == 1  # system
    assert session.turn_count == 0

    # 模拟添加消息
    session._messages.append({"role": "user", "content": "问题"})
    session._messages.append({"role": "assistant", "content": "回答"})
    assert session.message_count == 3
    assert session.turn_count == 1


# ---- _parse_understanding_response 测试 ----


def test_parse_understanding_response_normal():
    """测试正常 JSON 解析"""
    from app.services.understanding_service import _parse_understanding_response

    response = json.dumps(
        {
            "summary": "这是摘要",
            "points": [
                {"card_type": "concept", "title": "概念1", "content": "内容1"},
                {"card_type": "definition", "title": "定义1", "content": "内容2"},
            ],
        }
    )
    result = _parse_understanding_response(response)
    assert result["summary"] == "这是摘要"
    assert len(result["points"]) == 2


def test_parse_understanding_response_with_extra_text():
    """测试带多余文字的 JSON 解析"""
    from app.services.understanding_service import _parse_understanding_response

    response = '好的，以下是结果：\n{"summary": "摘要", "points": [{"card_type": "concept", "title": "t", "content": "c"}]}\n希望对你有帮助！'
    result = _parse_understanding_response(response)
    assert result["summary"] == "摘要"
    assert len(result["points"]) == 1


def test_parse_understanding_response_invalid_json():
    """测试无效 JSON 返回空结果"""
    from app.services.understanding_service import _parse_understanding_response

    result = _parse_understanding_response("这不是JSON")
    assert result["summary"] == ""
    assert result["points"] == []


def test_parse_understanding_response_alternative_keys():
    """测试替代键名（knowledge_points, items, data）"""
    from app.services.understanding_service import _parse_understanding_response

    # knowledge_points 键
    response1 = json.dumps(
        {"summary": "摘要", "knowledge_points": [{"card_type": "concept", "title": "t", "content": "c"}]}
    )
    result1 = _parse_understanding_response(response1)
    assert len(result1["points"]) == 1

    # items 键
    response2 = json.dumps({"summary": "摘要", "items": [{"card_type": "concept", "title": "t", "content": "c"}]})
    result2 = _parse_understanding_response(response2)
    assert len(result2["points"]) == 1


def test_parse_understanding_response_no_summary():
    """测试缺少 summary 字段"""
    from app.services.understanding_service import _parse_understanding_response

    response = json.dumps({"points": [{"card_type": "concept", "title": "t", "content": "c"}]})
    result = _parse_understanding_response(response)
    assert result["summary"] == ""
    assert len(result["points"]) == 1


# ---- _parse_questions_response 测试 ----


def test_parse_questions_response_normal():
    """测试正常 JSON 解析"""
    from app.tasks.understand_tasks import _parse_questions_response

    response = json.dumps(
        {
            "questions": [
                {"card_index": 1, "question_type": "choice", "question": "题目1", "answer": "A"},
                {"card_index": 2, "question_type": "choice", "question": "题目2", "answer": "B"},
            ]
        }
    )
    result = _parse_questions_response(response)
    assert len(result) == 2
    assert result[0]["card_index"] == 1


def test_parse_questions_response_with_extra_text():
    """测试带多余文字的 JSON 解析"""
    from app.tasks.understand_tasks import _parse_questions_response

    response = '以下是生成的题目：\n{"questions": [{"card_index": 1, "question": "题目", "answer": "A"}]}'
    result = _parse_questions_response(response)
    assert len(result) == 1


def test_parse_questions_response_invalid_json():
    """测试无效 JSON 返回空列表"""
    from app.tasks.understand_tasks import _parse_questions_response

    result = _parse_questions_response("这不是JSON")
    assert result == []


def test_parse_questions_response_alternative_keys():
    """测试替代键名"""
    from app.tasks.understand_tasks import _parse_questions_response

    # items 键
    response = json.dumps({"items": [{"card_index": 1, "question": "题目", "answer": "A"}]})
    result = _parse_questions_response(response)
    assert len(result) == 1


def test_parse_questions_response_list_response():
    """测试直接返回列表格式"""
    from app.tasks.understand_tasks import _parse_questions_response

    response = json.dumps([{"card_index": 1, "question": "题目", "answer": "A"}])
    result = _parse_questions_response(response)
    assert len(result) == 1


# ---- LLMService 会话工厂方法测试 ----


def test_create_understanding_session():
    """测试 create_understanding_session() 返回正确配置的会话"""
    from app.services.llm_service import LLMService, ConversationSession, UnderstandingSession

    llm_service = LLMService()
    session = llm_service.create_understanding_session()

    assert isinstance(session, ConversationSession)
    assert isinstance(session, UnderstandingSession)  # 应返回子类
    assert session._temperature == 0.3
    # 上限取自 config.llm_json_max_tokens（可用环境变量调整），不硬编码数值 ——
    # 该值因 JSON 截断修复被调大过（4096 → 16384），硬编码会让配置演进变成"测试失败"。
    from app.config import get_settings as _get_settings

    assert session._max_tokens == _get_settings().llm_json_max_tokens
    assert session._response_format == {"type": "json_object"}
    assert session._max_context_pairs == 30
    # system prompt 包含关键指令
    system_content = session._messages[0]["content"]
    assert "知识提取" in system_content
    assert "不要与之前已提取的知识点重复" in system_content
    assert "summary" in system_content
    assert "points" in system_content


def test_create_question_session():
    """测试 create_question_session() 返回正确配置的会话"""
    from app.services.llm_service import LLMService, ConversationSession

    llm_service = LLMService()
    session = llm_service.create_question_session()

    assert isinstance(session, ConversationSession)
    assert session._temperature == 0.5
    # 同上：取自 config，不硬编码
    from app.config import get_settings as _get_settings

    assert session._max_tokens == _get_settings().llm_json_max_tokens
    assert session._response_format == {"type": "json_object"}
    assert session._max_context_pairs == 30
    # system prompt 包含关键指令
    system_content = session._messages[0]["content"]
    assert "出题助手" in system_content
    # ⚠️ B3（2026-11-22）后默认版是 v4（"6"），v1 那句「不要与之前已生成的题目
    # 重复或雷同」被 v4 的更强约束替代 —— 这里改钉 v4 的两个标志性要求，
    # 而不是钉某一句具体措辞（措辞会随版本变，要求不该变）：
    #   - `shortfall`：填不满时的唯一合法出口（v3 在 A3′ 失败的直接原因就是没有它）
    #   - `tested_point`：让「同一知识点多题不得考同一个点」可执行
    assert "shortfall" in system_content
    assert "tested_point" in system_content
    assert "questions" in system_content


@pytest.mark.asyncio
async def test_understanding_session_full_flow():
    """测试知识提取会话的完整流程（模拟3个章节）"""
    from app.services.llm_service import ConversationSession

    responses = [
        json.dumps(
            {"summary": "章节1摘要", "points": [{"card_type": "concept", "title": "概念1", "content": "内容1"}]}
        ),
        json.dumps(
            {"summary": "章节2摘要", "points": [{"card_type": "definition", "title": "定义1", "content": "内容2"}]}
        ),
        json.dumps({"summary": "章节3摘要", "points": [{"card_type": "qa", "title": "问答1", "content": "内容3"}]}),
    ]
    mock_llm = _mock_llm(responses)

    session = ConversationSession(
        mock_llm,
        system_prompt="你是知识提取助手",
        temperature=0.3,
        response_format={"type": "json_object"},
    )

    # 模拟3个章节的处理
    for i in range(3):
        result = await session.ask(f"章节{i + 1}内容")
        parsed = json.loads(result)
        assert "summary" in parsed
        assert "points" in parsed

    # 验证对话轮次
    assert session.turn_count == 3

    # 验证第3次调用时 LLM 能看到前2轮的对话
    third_call_messages = mock_llm.chat.call_args_list[2][0][0]
    # 注意：chat 接收的是 _messages 的引用，mock 记录的是最终状态
    # 最终状态：system + 3轮对话 = 7条消息
    assert len(third_call_messages) == 7  # system + 3*(user + assistant)
    # 验证历史消息存在
    user_messages = [m for m in third_call_messages if m["role"] == "user"]
    assert len(user_messages) == 3  # 3个 user 消息


@pytest.mark.asyncio
async def test_question_session_full_flow():
    """测试题目生成会话的完整流程（模拟3个批次）"""
    from app.services.llm_service import ConversationSession

    responses = [
        json.dumps({"questions": [{"card_index": 1, "question": "题目1", "answer": "A", "options": ["A.1", "B.2"]}]}),
        json.dumps({"questions": [{"card_index": 1, "question": "题目2", "answer": "B", "options": ["A.1", "B.2"]}]}),
        json.dumps(
            {"questions": [{"card_index": 1, "question": "题目3", "answer": "C", "options": ["A.1", "B.2", "C.3"]}]}
        ),
    ]
    mock_llm = _mock_llm(responses)

    session = ConversationSession(
        mock_llm,
        system_prompt="你是出题助手",
        temperature=0.5,
        response_format={"type": "json_object"},
    )

    # 模拟3个批次的处理
    for i in range(3):
        result = await session.ask(f"批次{i + 1}知识点")
        parsed = json.loads(result)
        assert "questions" in parsed

    # 验证对话轮次
    assert session.turn_count == 3

    # 验证第3次调用时 LLM 能看到前2轮的对话
    third_call_messages = mock_llm.chat.call_args_list[2][0][0]
    # 注意：chat 接收的是 _messages 的引用，mock 记录的是最终状态
    # 最终状态：system + 3轮对话 = 7条消息
    assert len(third_call_messages) == 7  # system + 3*(user + assistant)


# ---- UnderstandingSession 子类测试 ----


@pytest.mark.asyncio
async def test_understanding_session_no_history_accumulation():
    """测试 UnderstandingSession 不累积历史原文,只追加标题列表"""
    from app.services.llm_service import UnderstandingSession

    mock_llm = MagicMock()
    responses = [
        json.dumps(
            {"chapters": [{"chapter_title": "ch1", "summary": "s1", "points": [{"title": "概念1", "content": "c1"}]}]}
        ),
        json.dumps(
            {"chapters": [{"chapter_title": "ch2", "summary": "s2", "points": [{"title": "定义1", "content": "c2"}]}]}
        ),
        json.dumps(
            {"chapters": [{"chapter_title": "ch3", "summary": "s3", "points": [{"title": "问答1", "content": "c3"}]}]}
        ),
    ]
    mock_llm.chat_detailed = AsyncMock(side_effect=[_detailed(r) for r in responses])

    session = UnderstandingSession(
        mock_llm,
        system_prompt="你是知识提取助手",
        temperature=0.3,
        response_format={"type": "json_object"},
    )

    # 第1次 ask:无历史标题
    await session.ask("章节1内容")
    first_call_messages = mock_llm.chat_detailed.call_args_list[0][0][0]
    assert len(first_call_messages) == 2  # system + user
    assert "已提取知识点标题" not in first_call_messages[1]["content"]

    # 第2次 ask:应包含第1次提取的标题,不包含历史原文
    await session.ask("章节2内容")
    second_call_messages = mock_llm.chat_detailed.call_args_list[1][0][0]
    assert len(second_call_messages) == 2  # 仍只有 system + user
    assert "概念1" in second_call_messages[1]["content"]
    assert "已提取知识点标题" in second_call_messages[1]["content"]
    assert "章节1内容" not in second_call_messages[1]["content"]

    # 第3次 ask:应包含前2次提取的所有标题,不包含历史原文
    await session.ask("章节3内容")
    third_call_messages = mock_llm.chat_detailed.call_args_list[2][0][0]
    assert len(third_call_messages) == 2  # 仍只有 system + user
    assert "概念1" in third_call_messages[1]["content"]
    assert "定义1" in third_call_messages[1]["content"]
    assert "章节1内容" not in third_call_messages[1]["content"]
    assert "章节2内容" not in third_call_messages[1]["content"]

    # 验证标题计数
    assert session.extracted_titles_count == 3
    assert session.turn_count == 3


@pytest.mark.asyncio
async def test_understanding_session_titles_extraction_fallback():
    """测试 UnderstandingSession 标题提取容错:非 JSON 响应不阻塞主流程"""
    from app.services.llm_service import UnderstandingSession

    mock_llm = MagicMock()
    # 第1次返回非 JSON,第2次返回正常 JSON
    responses = [
        "这不是JSON",
        json.dumps({"points": [{"title": "概念1", "content": "c1"}]}),
    ]
    mock_llm.chat_detailed = AsyncMock(side_effect=[_detailed(r) for r in responses])

    session = UnderstandingSession(
        mock_llm,
        system_prompt="你是知识提取助手",
        response_format={"type": "json_object"},
    )

    # 第1次 ask:非 JSON 响应,不应抛异常
    result1 = await session.ask("章节1内容")
    assert result1 == "这不是JSON"
    assert session.extracted_titles_count == 0  # 标题未增长

    # 第2次 ask:正常 JSON 响应,标题增长
    result2 = await session.ask("章节2内容")
    assert session.extracted_titles_count == 1

    # 第2次 user 消息不应包含标题提示(因为第1次没提取到标题)
    second_call_messages = mock_llm.chat_detailed.call_args_list[1][0][0]
    assert "已提取知识点标题" not in second_call_messages[1]["content"]


@pytest.mark.asyncio
async def test_understanding_session_max_titles_limit():
    """测试 UnderstandingSession 标题列表上限:超过 MAX_TITLES 时只保留最近200条"""
    from app.services.llm_service import UnderstandingSession

    mock_llm = MagicMock()
    # 生成 251 个响应,每个含1个标题 "标题N"
    responses = [json.dumps({"points": [{"title": f"标题{i + 1}", "content": "c"}]}) for i in range(251)]
    mock_llm.chat_detailed = AsyncMock(side_effect=[_detailed(r) for r in responses])

    session = UnderstandingSession(
        mock_llm,
        system_prompt="你是知识提取助手",
        response_format={"type": "json_object"},
    )

    # 执行 251 次 ask
    for i in range(251):
        await session.ask(f"章节{i + 1}内容")

    # 验证累计标题数 = 251(内部列表不裁剪)
    assert session.extracted_titles_count == 251

    # 验证第251次 user 消息只包含最近 200 条标题
    # 注意:第251次 ask 时,标题251还没被提取,所以 user 消息含前250条中最后200条 = 标题51..标题250
    last_call_messages = mock_llm.chat_detailed.call_args_list[250][0][0]
    user_content = last_call_messages[1]["content"]
    # 改用按行精确匹配,避免 "标题1" 子串误匹配 "标题100"/"标题199" 等
    lines = user_content.split("\n")
    assert "- 标题51" in lines  # 第200条倒数的开始
    assert "- 标题250" in lines  # 最后已提取的标题
    # 第50条及之前应被裁剪
    assert "- 标题50" not in lines
    assert "- 标题1" not in lines
    # 标题251 在 ask 返回后才提取,不应出现在 user 消息中
    assert "- 标题251" not in lines

    # 回归验证:turn_count 应等于 ask() 次数(251),而非标题数(也是 251,本测试无法区分)
    # 真正的区分测试见 test_understanding_session_turn_count_matches_ask_count
    assert session.turn_count == 251


@pytest.mark.asyncio
async def test_understanding_session_turn_count_matches_ask_count():
    """回归测试:当一次 ask 提取多个标题时,turn_count 仍等于 ask() 次数而非标题数

    此测试防止 turn_count 语义被偷换为 len(_extracted_titles) 的 bug 再次出现。
    场景:2 次 ask,每次响应含 5 个标题 → turn_count 应为 2,extracted_titles_count 应为 10。
    """
    from app.services.llm_service import UnderstandingSession

    mock_llm = MagicMock()
    # 每次 ask 返回 5 个标题
    multi_points_response = json.dumps(
        {
            "chapters": [
                {
                    "chapter_title": "ch",
                    "summary": "s",
                    "points": [{"title": f"标题{i}", "content": "c"} for i in range(5)],
                }
            ]
        }
    )
    mock_llm.chat_detailed = AsyncMock(
        side_effect=[_detailed(r) for r in [multi_points_response, multi_points_response]]
    )

    session = UnderstandingSession(
        mock_llm,
        system_prompt="你是知识提取助手",
        response_format={"type": "json_object"},
    )

    # 2 次 ask,每次提取 5 个标题
    await session.ask("章节1内容")
    await session.ask("章节2内容")

    # 关键断言:turn_count 等于 ask 次数(2),而非标题数(10)
    assert session.turn_count == 2
    # extracted_titles_count 等于标题总数(10)
    assert session.extracted_titles_count == 10

    # 验证第2次 ask 的 user 消息包含前5个标题(去重提示)
    second_call_messages = mock_llm.chat_detailed.call_args_list[1][0][0]
    user_content = second_call_messages[1]["content"]
    lines = user_content.split("\n")
    assert "- 标题0" in lines
    assert "- 标题4" in lines


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
