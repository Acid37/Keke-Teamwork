"""工具调用事件广播器（主链路与委派/handoff 共用）。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import uuid4

from backend.events import ToolCallEvent

Broadcast = Callable[[str, dict], Awaitable[None]]


def make_tool_broadcasters(
    agent_id: str,
    agent_role: str,
    broadcast: Broadcast,
    *,
    parent_agent_id: str | None = None,
) -> tuple[Callable[[str, dict], Awaitable[None]], Callable[[str, bool, str], Awaitable[None]]]:
    """创建 (running, completed) 两个 tool.call 广播闭包。

    ``Agent.run`` 串行执行同一轮 tool_calls，因此按工具名 FIFO 配对 call_id 即可。
    completed 事件沿用 ``args={"result": ...}`` 以兼容既有事件消费方。
    """
    tool_call_ids: dict[str, list[str]] = {}

    async def broadcast_tool_call(name: str, args: dict):
        call_id = uuid4().hex[:8]
        tool_call_ids.setdefault(name, []).append(call_id)
        await ToolCallEvent(
            name=name, args=args, stage="running", source=agent_role,
            call_id=call_id, agent_id=agent_id, parent_agent_id=parent_agent_id,
        ).emit(broadcast)

    async def broadcast_tool_result(name: str, success: bool, result: str):
        queued = tool_call_ids.get(name)
        call_id = queued.pop(0) if queued else uuid4().hex[:8]
        await ToolCallEvent(
            name=name, args={"result": result}, stage="completed", source=agent_role,
            call_id=call_id, success=success, agent_id=agent_id,
            parent_agent_id=parent_agent_id,
        ).emit(broadcast)

    return broadcast_tool_call, broadcast_tool_result
