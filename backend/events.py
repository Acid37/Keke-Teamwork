"""类型化执行事件定义（供 CLI 广播消费）。

用 dataclass 替代散落的 ``broadcast("xxx.yyy", {...})`` 调用，
使事件协议有单一事实来源。

使用方式::

    from backend.events import AgentTextEvent

    await AgentTextEvent(
        text="hello", source="assistant", is_final=False,
        agent_id="main", agent_name="通用助手", role="assistant",
    ).emit(broadcast)

迁移策略：``broadcast("agent.text", {...})`` 可逐步替换为
``AgentTextEvent(...).emit(broadcast)``，两者产生完全相同的广播事件。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

# ─── 事件基类 ───

BroadcastFn = Any  # Callable[[str, dict], Awaitable[None]]，用 Any 避免循环导入


@dataclass
class WSEvent:
    """所有执行事件的基类。

    子类需声明 ``_event_type`` 类属性，并通过 dataclass 字段定义 payload。
    ``emit()`` 方法将自身序列化为 ``{type, payload}`` 并调用 broadcast。
    """

    _event_type: str = field(default="", repr=False, compare=False)

    @property
    def event_type(self) -> str:
        return self._event_type

    def to_payload(self) -> dict:
        """序列化为 payload 字典（排除内部字段）。"""
        d = asdict(self)
        d.pop("_event_type", None)
        # 移除 None 值的 Optional 字段，精简事件负载
        return {k: v for k, v in d.items() if v is not None}

    async def emit(self, broadcast: BroadcastFn) -> None:
        """通过 broadcast 函数发送此事件。"""
        await broadcast(self.event_type, self.to_payload())


# ─── Agent 执行 ───


@dataclass
class AgentStartedEvent(WSEvent):
    _event_type: str = field(default="agent.started", repr=False, compare=False)

    agent_id: str = ""
    agent_name: str = ""
    role: str = ""
    color: str = ""


@dataclass
class AgentTextEvent(WSEvent):
    _event_type: str = field(default="agent.text", repr=False, compare=False)

    text: str = ""
    source: str = ""
    is_final: bool = False
    agent_id: str | None = None
    agent_name: str | None = None
    role: str | None = None
    color: str | None = None


@dataclass
class AgentThinkingEvent(WSEvent):
    _event_type: str = field(default="agent.thinking", repr=False, compare=False)

    text: str = ""
    source: str = ""
    agent_id: str | None = None
    agent_name: str | None = None


@dataclass
class AgentCompletedEvent(WSEvent):
    _event_type: str = field(default="agent.completed", repr=False, compare=False)

    agent_id: str = ""
    agent_name: str = ""
    role: str = ""
    summary: str = ""
    usage: dict | None = None


# ─── 工具调用 ───


@dataclass
class ToolCallEvent(WSEvent):
    _event_type: str = field(default="tool.call", repr=False, compare=False)

    name: str = ""
    args: dict = field(default_factory=dict)
    stage: str = "running"  # "running" | "completed"
    source: str = ""
    call_id: str = ""
    agent_id: str | None = None
    success: bool | None = None  # stage=completed 时携带
