"""pytest 共享配置与单 Agent 主链路测试辅助。"""

import pytest_asyncio

from backend.types import AgentDefinition, AgentResult, TokenUsage, ToolContext

pytest_plugins = ["pytest_asyncio"]

LAST_MAIN_AGENT_CALL: dict = {}


class FakeBroadcast:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    async def __call__(self, event_type: str, payload: dict) -> None:
        self.events.append((event_type, payload))


class FakeStore:
    def __init__(self, agents: list[AgentDefinition]) -> None:
        self._agents = {agent.agent_id: agent for agent in agents}

    def list_agents(self) -> list[AgentDefinition]:
        return list(self._agents.values())

    def get_agent(self, agent_id: str) -> AgentDefinition | None:
        return self._agents.get(agent_id)


def make_agent(agent_id: str, role: str = "assistant") -> AgentDefinition:
    return AgentDefinition(
        agent_id=agent_id,
        name=agent_id.title(),
        role=role,
        tools=["read_file", "grep_search", "find_files", "list_directory"],
    )


class MainFlowFakeAgent:
    def __init__(
        self,
        llm,
        *,
        model: str,
        temperature: float,
        max_tool_rounds: int,
        agent_id: str,
        role: str,
        agent_name: str,
    ) -> None:
        self.tools = []
        self.system_prompt = ""
        self.agent_id = agent_id
        self.role = role
        self.agent_name = agent_name

    async def run(
        self,
        *,
        user_message: str,
        tool_context: ToolContext,
        existing_messages,
        max_tool_rounds: int,
        context_limit: int = 100_000,
        on_text,
        on_thinking,
        on_tool_call,
        on_tool_result,
    ) -> AgentResult:
        LAST_MAIN_AGENT_CALL.clear()
        LAST_MAIN_AGENT_CALL.update({
            "user_message": user_message,
            "existing_messages": existing_messages,
        })
        await on_text("main response")
        return AgentResult(
            text="main response",
            thinking="",
            tool_calls_history=[],
            usage=TokenUsage(input_tokens=1, output_tokens=2),
            messages=[
                {"role": "user", "content": user_message},
                {"role": "assistant", "content": "main response"},
            ],
        )
