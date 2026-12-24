"""LLM 流式收尾与 usage 统计测试（确定性，不依赖真实 API）。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from backend.agent import Agent
from backend.llm.providers import OpenAICompatProvider
from backend.types import StreamEvent, TokenUsage


async def _collect(agen):
    return [event async for event in agen]


def _chunk(*, text=None, finish_reason=None, usage=None):
    """构造一个 OpenAI 兼容的流式 chunk。"""
    return SimpleNamespace(
        choices=[] if usage is not None else [
            SimpleNamespace(
                delta=SimpleNamespace(
                    content=text,
                    reasoning_content=None,
                    tool_calls=None,
                ),
                finish_reason=finish_reason,
            )
        ],
        usage=usage,
    )


class TestOpenAICompatProvider:
    def test_consumes_full_stream_and_reports_usage(self):
        state = {"exhausted": False}

        async def _stream():
            yield _chunk(text="hello")
            yield _chunk(text="", finish_reason="stop")
            # usage-only chunk 位于末尾且无 choices
            yield _chunk(usage=SimpleNamespace(prompt_tokens=12, completion_tokens=7))
            state["exhausted"] = True

        provider = OpenAICompatProvider("dummy", "https://example.com/v2")

        async def create(**kwargs):
            return _stream()

        provider._client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )

        events = asyncio.run(
            _collect(provider.chat(messages=[{"role": "user", "content": "hi"}]))
        )

        # 关键：读完整个流，不提前 return，避免底层异步生成器 aclose() 报错
        assert state["exhausted"] is True
        assert sum(1 for e in events if e.finish) == 1
        assert [e.text_delta for e in events if e.text_delta] == ["hello"]
        assert [e.usage for e in events if e.usage] == [TokenUsage(12, 7)]

    def test_no_usage_chunk_yields_no_usage_event(self):
        async def _stream():
            yield _chunk(text="hi")
            yield _chunk(text="", finish_reason="stop")

        provider = OpenAICompatProvider("dummy", "https://example.com/v2")

        async def create(**kwargs):
            return _stream()

        provider._client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )
        events = asyncio.run(
            _collect(provider.chat(messages=[{"role": "user", "content": "hi"}]))
        )
        assert [e.usage for e in events if e.usage] == []


class _FakeLLM:
    _model = "fake"

    def __init__(self, events: list[StreamEvent]):
        self._events = events
        self.exhausted = False
        self.calls: list[dict] = []

    async def chat(self, **kwargs):
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        for event in self._events:
            yield event
        self.exhausted = True


class TestAgentUsage:
    def test_accumulates_usage_and_drains_generator(self):
        llm = _FakeLLM([
            StreamEvent(text_delta="hi"),
            StreamEvent(finish=True),
            StreamEvent(text_delta="IGNORED_AFTER_FINISH"),
            StreamEvent(usage=TokenUsage(11, 4)),
        ])
        agent = Agent(llm)
        result = asyncio.run(agent.run("hello", max_tool_rounds=3))
        assert llm.exhausted is True
        assert result.text == "hi"
        assert result.usage == TokenUsage(11, 4)


class TestAgentSystemPrompt:
    def test_injects_system_prompt_when_continuing_existing_messages(self):
        """主链路传历史消息时，system_prompt 仍必须位于消息开头。"""
        llm = _FakeLLM([StreamEvent(text_delta="ok"), StreamEvent(finish=True)])
        agent = Agent(llm)
        agent.system_prompt = "你是编程助手"
        history = [
            {"role": "user", "content": "上一轮"},
            {"role": "assistant", "content": "收到"},
            {"role": "user", "content": "这一轮"},
        ]

        asyncio.run(agent.run("这一轮", existing_messages=history, max_tool_rounds=3))

        messages = llm.calls[0]["messages"]
        assert messages[0] == {"role": "system", "content": "你是编程助手"}
        assert messages[1:] == history
        assert sum(1 for m in messages if m["role"] == "system") == 1

    def test_does_not_duplicate_existing_system_message(self):
        llm = _FakeLLM([StreamEvent(text_delta="ok"), StreamEvent(finish=True)])
        agent = Agent(llm)
        agent.system_prompt = "新提示词"
        history = [
            {"role": "system", "content": "已有提示词"},
            {"role": "user", "content": "继续"},
        ]

        asyncio.run(agent.run("继续", existing_messages=history, max_tool_rounds=3))

        messages = llm.calls[0]["messages"]
        assert messages[0] == {"role": "system", "content": "已有提示词"}
        assert sum(1 for m in messages if m["role"] == "system") == 1

    def test_injects_system_prompt_on_fresh_run(self):
        llm = _FakeLLM([StreamEvent(text_delta="ok"), StreamEvent(finish=True)])
        agent = Agent(llm)
        agent.system_prompt = "你是编程助手"

        asyncio.run(agent.run("hello", max_tool_rounds=3))

        messages = llm.calls[0]["messages"]
        assert messages[0] == {"role": "system", "content": "你是编程助手"}
        assert messages[1] == {"role": "user", "content": "hello"}

    def test_final_reply_is_recorded_in_result_messages(self):
        """多轮续聊必须把最终助手回复写回消息历史。"""
        llm = _FakeLLM([StreamEvent(text_delta="已记住"), StreamEvent(finish=True)])
        agent = Agent(llm)
        agent.system_prompt = "你是编程助手"
        history = [{"role": "user", "content": "记住暗号979"}]

        result = asyncio.run(agent.run("记住暗号979", existing_messages=history, max_tool_rounds=3))

        assert result.messages[-1] == {"role": "assistant", "content": "已记住"}
        assert result.text == "已记住"

    def test_second_turn_receives_full_history(self):
        """第二轮调用时，上一轮问答与本轮用户消息都要送达模型。"""
        llm1 = _FakeLLM([StreamEvent(text_delta="已记住", finish=True)])
        agent1 = Agent(llm1)
        agent1.system_prompt = "你是编程助手"
        first = asyncio.run(agent1.run("记住979", max_tool_rounds=3))

        llm2 = _FakeLLM([StreamEvent(text_delta="979", finish=True)])
        agent2 = Agent(llm2)
        agent2.system_prompt = "你是编程助手"
        second = asyncio.run(agent2.run(
            "暗号是什么",
            existing_messages=first.messages + [{"role": "user", "content": "暗号是什么"}],
            max_tool_rounds=3))

        sent = llm2.calls[0]["messages"]
        assert [(m["role"], m["content"]) for m in sent] == [
            ("system", "你是编程助手"),
            ("user", "记住979"),
            ("assistant", "已记住"),
            ("user", "暗号是什么"),
        ]
        assert second.text == "979"
