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

    async def chat(self, **kwargs):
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
