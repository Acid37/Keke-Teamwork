"""共享记忆工具：按需检索与显式记录。"""

from __future__ import annotations

from backend.tools.base import Tool, ToolCategory
from backend.types import ToolResult


class MemorySearchTool(Tool):
    name = "memory_search"
    description = "按关键词检索跨任务共享记忆（默认只返回已确认事实，可查待确认条目）"
    category = ToolCategory.search
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "检索关键词或短语"},
            "scope": {"type": "string", "description": "可选作用范围（主机、路径、服务名）；留空查全部"},
            "include_provisional": {"type": "boolean", "description": "是否包含待复核的声称级记忆"},
            "limit": {"type": "integer", "description": "最多返回条数，上限 20"},
        },
        "required": ["query"],
    }

    async def execute(self, **kwargs) -> ToolResult:
        store = self._ctx.memory_store
        if store is None:
            return (False, "共享记忆库未启用")
        query = str(kwargs.get("query") or "").strip()
        if not query:
            return (False, "query 不能为空")
        scope = str(kwargs.get("scope") or "").strip() or None
        include_provisional = bool(kwargs.get("include_provisional", False))
        try:
            limit = max(1, min(int(kwargs.get("limit", 8)), 20))
        except (TypeError, ValueError):
            limit = 8
        entries = store.search(
            query, scope=scope, include_provisional=include_provisional, limit=limit,
        )
        if not entries:
            return (True, "没有相关记忆")
        lines = [
            f"[{e.id}] ({e.trust}/{e.status}, scope={e.scope}) {e.subject}: {e.body} ← {e.source}"
            for e in entries
        ]
        return (True, "\n".join(lines))


class MemoryNoteTool(Tool):
    name = "memory_note"
    description = "记录一条跨任务可复用的事实、决策或操作惯例（声称级，独立任务再次观测到会升为事实）"
    category = ToolCategory.memory
    parameters = {
        "type": "object",
        "properties": {
            "subject": {"type": "string", "description": "一句话标题，如「443 网关放通」"},
            "body": {"type": "string", "description": "结论正文，不超过 200 字"},
            "scope": {"type": "string", "description": "作用范围（主机、路径、服务名）；默认 global"},
            "kind": {"type": "string", "enum": ["fact", "decision", "procedure"]},
            "source": {"type": "string", "description": "依据（命令、文件或观测来源）"},
        },
        "required": ["subject", "body"],
    }

    async def execute(self, **kwargs) -> ToolResult:
        store = self._ctx.memory_store
        if store is None:
            return (False, "共享记忆库未启用")
        subject = str(kwargs.get("subject") or "").strip()
        body = str(kwargs.get("body") or "").strip()
        if not subject or not body:
            return (False, "subject 与 body 不能为空")
        kind = str(kwargs.get("kind") or "fact")
        if kind not in ("fact", "decision", "procedure"):
            return (False, f"未知 kind: {kind}")
        scope = str(kwargs.get("scope") or "global").strip() or "global"
        extra_source = str(kwargs.get("source") or "").strip()
        # 来源前缀强制绑定当前任务，防止同任务内自刷独立观测次数
        source = f"task:{self._ctx.session.id}" + (f":{extra_source}" if extra_source else "")
        try:
            entry = store.put(
                subject=subject, body=body, scope=scope, kind=kind,
                trust="claimed", source=source, author=f"agent:{self._ctx.session.id}",
            )
        except ValueError as e:
            return (False, str(e))
        return (True, (
            f"已记录 [{entry.id}] status={entry.status} trust={entry.trust}；"
            "独立任务再次观测到相同内容会自动升为事实"
        ))
