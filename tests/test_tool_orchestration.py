"""工具编排细节测试（确定性，不依赖真实 API）。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from backend.config import AppConfig
from backend.orchestrator import AgentOrchestrator
from backend.tool_broadcast import make_tool_broadcasters
from backend.types import Session

from tests.conftest import FakeBroadcast, FakeStore, MainFlowFakeAgent, make_agent


class _Broadcast:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    async def __call__(self, event_type: str, payload: dict) -> None:
        self.events.append((event_type, payload))


class TestToolBroadcasters:
    def test_pairs_call_id_and_preserves_payload_fields(self):
        broadcaster = _Broadcast()
        on_start, on_done = make_tool_broadcasters("main", "assistant", broadcaster)

        asyncio.run(on_start("read_file", {"path": "a.py"}))
        asyncio.run(on_done("read_file", True, "file content"))

        (t1, p1), (t2, p2) = broadcaster.events
        assert (t1, t2) == ("tool.call", "tool.call")
        assert p1["stage"] == "running" and p1["args"] == {"path": "a.py"}
        assert p2["stage"] == "completed" and p2["args"] == {"result": "file content"}
        assert p1["call_id"] == p2["call_id"]
        assert p1["agent_id"] == p2["agent_id"] == "main"
        assert "parent_agent_id" not in p1
        assert p2["success"] is True


class TestTitleTaskLifecycle:
    def test_run_user_message_awaits_title_task_before_returning(self):
        with TemporaryDirectory() as tmp:
            main = make_agent("main", role="assistant")
            orchestrator = AgentOrchestrator(
                config=AppConfig(api_key="sk-test"),
                llm=object(),
                agent_store=FakeStore([main]),
                permission_managers={},
            )
            session = Session(id="s", work_dir=Path(tmp), solo_mode=True, title="")
            finished: list[bool] = []

            async def fake_update_title(*, session, user_text, broadcast):
                await asyncio.sleep(0)
                session.title = "语义标题"
                finished.append(True)

            with patch("backend.orchestrator.Agent", MainFlowFakeAgent), \
                 patch.object(orchestrator._title_service, "update_title_with_llm",
                              fake_update_title):
                asyncio.run(orchestrator.run_user_message(
                    session=session, text="看看项目", agent_id="main",
                    broadcast=FakeBroadcast(),
                ))

            assert finished == [True]
            assert session.title == "语义标题"
            assert not orchestrator._title_tasks
