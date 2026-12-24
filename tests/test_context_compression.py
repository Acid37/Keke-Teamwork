"""上下文压缩行为测试（确定性，不依赖真实 API）。"""

from __future__ import annotations

import asyncio

from backend.agent import Agent
from backend.types import StreamEvent


class _FakeLLM:
    _model = "fake"

    def __init__(self, events: list[StreamEvent] | None = None, *, fail: bool = False):
        self._events = events or []
        self._fail = fail
        self.exhausted = False
        self.calls: list[dict] = []

    async def chat(self, **kwargs):
        self.calls.append(kwargs)
        if self._fail:
            raise RuntimeError("summary LLM failed")
        for event in self._events:
            yield event
        self.exhausted = True


def _conversation() -> list[dict]:
    msgs = [{"role": "system", "content": "你是编程助手"}]
    for i in range(1, 6):
        msgs.append({"role": "user", "content": f"任务 {i}"})
        msgs.append({"role": "assistant", "content": f"回复 {i}"})
    return msgs


class TestContextCompression:
    def test_drains_summary_stream_and_ignores_post_finish_delta(self):
        llm = _FakeLLM([
            StreamEvent(text_delta="旧摘要"),
            StreamEvent(finish=True),
            StreamEvent(text_delta="IGNORED_AFTER_FINISH"),
        ])
        agent = Agent(llm)

        compressed = asyncio.run(agent._compress_context(_conversation(), 100_000))

        assert llm.exhausted is True
        assert "旧摘要" in compressed[1]["content"]
        assert "IGNORED_AFTER_FINISH" not in compressed[1]["content"]

    def test_summary_uses_user_role_and_preserves_system_message(self):
        llm = _FakeLLM([StreamEvent(text_delta="旧摘要"), StreamEvent(finish=True)])
        agent = Agent(llm)
        original = _conversation()

        compressed = asyncio.run(agent._compress_context(original, 100_000))

        assert compressed[0] == {"role": "system", "content": "你是编程助手"}
        assert compressed[1]["role"] == "user"
        assert "[之前的对话摘要]" in compressed[1]["content"]
        assert sum(1 for m in compressed if m["role"] == "system") == 1
        assert compressed[2:] == original[-6:]

    def test_failure_keeps_original_messages(self):
        llm = _FakeLLM(fail=True)
        agent = Agent(llm)
        original = _conversation()

        compressed = asyncio.run(agent._compress_context(original, 100_000))

        assert compressed == original
