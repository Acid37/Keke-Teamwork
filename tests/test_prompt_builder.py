"""主 Agent 系统提示词与项目结构地图注入测试（不依赖真实 API）。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from backend.config import AppConfig
from backend.orchestrator import AgentOrchestrator
from backend.prompt_builder import build_system_prompt
from backend.types import Session

from tests.test_orchestrator_parallel import (
    FakeBroadcast,
    FakeStore,
    MainFlowFakeAgent,
    make_agent,
)


class TestRepoMapInjection:
    def test_build_system_prompt_includes_repo_map(self):
        session = Session(id="s", work_dir=Path("/tmp"))
        session.repo_map = "backend/\n  cli.py: main()"
        prompt = build_system_prompt(session, make_agent("main", role="assistant"))
        assert "项目结构地图：" in prompt
        assert "cli.py: main()" in prompt

    def test_build_system_prompt_without_repo_map(self):
        session = Session(id="s", work_dir=Path("/tmp"))
        prompt = build_system_prompt(session, make_agent("main", role="assistant"))
        assert "项目结构地图：" not in prompt

    def test_run_user_message_builds_repo_map_for_prompt(self):
        with TemporaryDirectory() as tmp:
            (Path(tmp) / "sample.py").write_text(
                "def hello():\n    return 1\n", encoding="utf-8"
            )
            main = make_agent("main", role="assistant")
            orchestrator = AgentOrchestrator(
                config=AppConfig(api_key="sk-test"),
                llm=object(),
                agent_store=FakeStore([main]),
                permission_managers={},
            )
            session = Session(id="s", work_dir=Path(tmp), solo_mode=True, title="已有标题")

            with patch("backend.orchestrator.Agent", MainFlowFakeAgent):
                asyncio.run(orchestrator.run_user_message(
                    session=session, text="看看项目", agent_id="main",
                    broadcast=FakeBroadcast(),
                ))

            assert session.repo_map and "sample.py" in session.repo_map
            assert "项目结构地图：" in build_system_prompt(session, main)
