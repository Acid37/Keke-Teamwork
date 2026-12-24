"""共享记忆工具：按需检索、显式记录与证据重验。"""

from __future__ import annotations

from datetime import datetime, timezone

from backend.memory import MemoryStore
from backend.tools.base import Tool, ToolCategory
from backend.types import ToolContext, ToolResult


def _scope_allowed(scope: str, allowed: list[str]) -> bool:
    for prefix in allowed:
        if scope == prefix:
            return True
        if prefix.endswith(("/", ":")):
            if scope.startswith(prefix):
                return True
        elif scope.startswith(prefix + "/") or scope.startswith(prefix + ":"):
            return True
    return False


def _check_memory_write(ctx: ToolContext, scope: str, *, need_observed: bool = False) -> tuple[bool, str]:
    """按角色权限校验共享记忆写入边界。"""
    perms = getattr(ctx, "agent_permissions", None)
    # permissions=None 表示主 Agent 无额外限制（沿用既有约定）；
    # 一旦角色显式声明权限，memory_write 默认收紧到 claimed，防猜测污染事实库。
    level = getattr(perms, "memory_write", "claimed") if perms else "observed"
    if level == "none":
        return (False, "当前角色无共享记忆写入权限（memory_write=none）")
    if need_observed and level != "observed":
        return (False, "当前角色仅可写声称级记忆，不能复核或改写已确认事实（memory_write=claimed）")
    allowed = getattr(perms, "memory_scopes", None) if perms else None
    if allowed and not _scope_allowed(scope, allowed):
        return (False, f"当前角色无权写入 scope={scope}（允许：{', '.join(allowed)}）")
    return (True, "")


def _task_source(ctx: ToolContext, extra: str = "") -> str:
    role = ctx.agent_id or "main"
    base = f"task:{ctx.session.id}:{role}"
    return base + (f":{extra}" if extra else "")


def _author(ctx: ToolContext) -> str:
    return f"agent:{ctx.agent_id or 'main'}@{ctx.session.id}"


def _stamp(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


class MemorySearchTool(Tool):
    name = "memory_search"
    description = "按关键词检索跨任务共享记忆（默认只返回未过期的已确认事实，可查待确认与待重验条目）"
    category = ToolCategory.search
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "检索关键词或短语；留空按时间倒序列出"},
            "scope": {"type": "string", "description": "可选作用范围（主机、路径、服务名）；留空查全部"},
            "include_provisional": {"type": "boolean", "description": "是否包含待复核的声称级记忆"},
            "include_stale": {"type": "boolean", "description": "是否包含已标 stale 或超期未复核的记忆"},
            "only_stale": {"type": "boolean", "description": "只列出待重验条目，便于主动复核"},
            "limit": {"type": "integer", "description": "最多返回条数，上限 20"},
        },
        "required": [],
    }

    async def execute(self, **kwargs) -> ToolResult:
        store = self._ctx.memory_store
        if store is None:
            return (False, "共享记忆库未启用")
        query = str(kwargs.get("query") or "").strip()
        scope = str(kwargs.get("scope") or "").strip() or None
        include_provisional = bool(kwargs.get("include_provisional", False))
        include_stale = bool(kwargs.get("include_stale", False))
        only_stale = bool(kwargs.get("only_stale", False))
        try:
            limit = max(1, min(int(kwargs.get("limit", 8)), 20))
        except (TypeError, ValueError):
            limit = 8
        if only_stale:
            entries = store.stale_entries(limit=limit)
            if scope:
                entries = [e for e in entries if e.scope == scope or e.scope == "global"]
        elif query or include_provisional or include_stale or scope:
            entries = store.search(
                query, scope=scope, include_provisional=include_provisional,
                include_stale=include_stale, limit=limit,
            )
        else:
            entries = store.search("", limit=limit)
        if not entries:
            return (True, "没有相关记忆" if not only_stale else "没有待重验的记忆")
        lines = []
        for e in entries:
            stale_tag = " [待重验]" if MemoryStore.is_stale(e) else ""
            lines.append(
                f"[{e.id}] ({e.trust}/{e.status}{stale_tag}, scope={e.scope}, "
                f"复核于 {_stamp(e.verified_at)}) {e.subject}: {e.body} ← {e.source}"
            )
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
        ok, err = _check_memory_write(self._ctx, scope)
        if not ok:
            return (False, err)
        extra_source = str(kwargs.get("source") or "").strip()
        # 来源前缀强制绑定当前任务与角色，防止同任务内自刷独立观测次数
        source = _task_source(self._ctx, extra_source)
        try:
            entry = store.put(
                subject=subject, body=body, scope=scope, kind=kind,
                trust="claimed", source=source, author=_author(self._ctx),
            )
        except ValueError as e:
            return (False, str(e))
        return (True, (
            f"已记录 [{entry.id}] status={entry.status} trust={entry.trust}；"
            "独立任务再次观测到相同内容会自动升为事实"
        ))


class MemoryReverifyTool(Tool):
    name = "memory_reverify"
    description = "用实际核查证据重验一条共享记忆：confirmed 刷新时效，stale 标为待复核，contradicted 作废"
    category = ToolCategory.memory
    parameters = {
        "type": "object",
        "properties": {
            "entry_id": {"type": "string", "description": "要重验的记忆 ID"},
            "outcome": {"type": "string", "enum": ["confirmed", "stale", "contradicted"],
                        "description": "核查结论：仍成立 / 暂不可确认 / 与现状不符"},
            "evidence": {"type": "string", "description": "实际核查依据（命令输出、文件状态或观测结果）"},
            "source": {"type": "string", "description": "可选观测来源说明"},
        },
        "required": ["entry_id", "outcome", "evidence"],
    }

    async def execute(self, **kwargs) -> ToolResult:
        store = self._ctx.memory_store
        if store is None:
            return (False, "共享记忆库未启用")
        entry_id = str(kwargs.get("entry_id") or "").strip()
        outcome = str(kwargs.get("outcome") or "").strip()
        evidence = str(kwargs.get("evidence") or "").strip()
        if not entry_id or not evidence:
            return (False, "entry_id 与 evidence 不能为空")
        entry = store.get(entry_id)
        if entry is None:
            return (False, f"找不到记忆条目 {entry_id}")
        ok, err = _check_memory_write(self._ctx, entry.scope, need_observed=True)
        if not ok:
            return (False, err)
        source = _task_source(self._ctx, str(kwargs.get("source") or "").strip())
        try:
            updated = store.reverify(
                entry_id, outcome=outcome, evidence=evidence,
                source=source, author=_author(self._ctx),
            )
        except ValueError as e:
            return (False, str(e))
        if updated is None:
            return (False, f"记忆条目 {entry_id} 已失效或待复核，请用 memory_note 写入新的观测结论")
        return (True, (
            f"已重验 [{updated.id}] outcome={outcome} status={updated.status} "
            f"trust={updated.trust} 复核于 {_stamp(updated.verified_at)}"
        ))
