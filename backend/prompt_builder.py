"""系统提示词构建。"""

from __future__ import annotations

from datetime import datetime, timezone

from backend.memory import MAX_INJECT_CHARS, MemoryStore
from backend.types import AgentDefinition, Session


def _project_context_block(session: Session) -> str:
    """从 session.project_context 生成提示词注入段落。"""
    ctx = session.project_context
    if not ctx or not isinstance(ctx, dict):
        return ""
    summary = ctx.get("summary", "")
    if not summary:
        return ""
    return f"\n项目背景：\n{summary}\n"


def _repo_map_block(session: Session) -> str:
    """从 session.repo_map 生成项目结构地图注入段落。"""
    repo_map = getattr(session, "repo_map", None)
    if not repo_map:
        return ""
    return f"\n项目结构地图：\n{repo_map}\n"


def _memory_block(session: Session, memory_store: MemoryStore | None) -> str:
    """按当前任务检索已确认记忆，注入一小段相关背景。"""
    if memory_store is None:
        return ""
    query = ""
    for msg in reversed(session.messages):
        if msg.get("role") == "user":
            query = str(msg.get("content") or "")
            break
    entries = memory_store.search(query, max_chars=MAX_INJECT_CHARS)
    if not entries:
        return ""
    lines = ["相关记忆（跨任务共享，按来源定信任与新旧排序；需要更多可用 memory_search）："]
    for e in entries:
        stamp = datetime.fromtimestamp(e.created_at, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        lines.append(f"- [{e.id}] ({e.trust}, scope={e.scope}, {stamp}) {e.subject}: {e.body}")
    lines.append("")
    return "\n".join(lines) + "\n"


def build_system_prompt(session: Session, agent_def: AgentDefinition | None = None,
                        memory_store: MemoryStore | None = None) -> str:
    """构建单 Agent 的默认系统提示词。"""
    context_block = _project_context_block(session)
    tools_block = _tools_block(agent_def)
    memory_block = _memory_block(session, memory_store)
    return _ROLE_BASE_PROMPT.format(
        work_dir=session.work_dir,
        context_block=context_block,
        tools_block=tools_block,
        memory_block=memory_block,
    ) + _repo_map_block(session)


_ROLE_BASE_PROMPT = (
    "你是一个乐于助人的编程助手，帮助用户完成软件开发任务。\n"
    "\n"
    "{tools_block}"
    "{memory_block}"
    "起始目录：{work_dir}（相对路径以此为基准，可访问任意绝对路径；"
    "~/.keke-teamwork/ 配置与状态目录受保护）{context_block}\n"
    "行为准则：\n"
    "- 修改文件前先读取，了解上下文\n"
    "- 小改动使用 edit_file（保留周围代码）\n"
    "- 仅在创建新文件或完全重写时使用 write_file\n"
    "- 修改后尽可能运行测试验证\n"
    "- 修改前先解释你的思路\n"
    "- 不确定项目结构时，先用 list_directory 和 grep_search 探索\n"
    "- 高危命令（如 rm -rf、git push --force、shutdown 等）默认被拒绝；"
    "遇到拒绝时不要反复重试同一命令，应改用低风险替代方案，或告知用户可用 --yolo 放行\n"
    "- 跨任务背景由共享记忆提供：需要时用 memory_search 查，重要结论或决策用 memory_note 记下\n"
    "- 常规任务直接完成\n"
)


def _tools_block(agent_def: AgentDefinition | None) -> str:
    """从 Agent 工具列表生成工具说明段落。"""
    if not agent_def or not agent_def.tools:
        return ""
    tool_descriptions = {
        "read_file": "read_file: 读取文件内容（带行号）",
        "write_file": "write_file: 创建或覆盖文件",
        "edit_file": "edit_file: 在文件中搜索并替换文本",
        "run_console": "run_console: 执行 shell 命令",
        "grep_search": "grep_search: 使用正则搜索文件内容",
        "find_files": "find_files: 按名称模式查找文件",
        "list_directory": "list_directory: 以树形结构列出目录内容",
        "memory_search": "memory_search: 检索跨任务共享记忆",
        "memory_note": "memory_note: 记录跨任务可复用的事实或决策",
    }
    lines = ["你可以使用以下工具："]
    for name in agent_def.tools:
        if name in tool_descriptions:
            lines.append(f"- {tool_descriptions[name]}")
    lines.append("")
    return "\n".join(lines)
