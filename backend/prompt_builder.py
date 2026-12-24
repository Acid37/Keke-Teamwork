"""系统提示词构建。"""

from __future__ import annotations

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


def build_system_prompt(session: Session, agent_def: AgentDefinition | None = None) -> str:
    """构建单 Agent 的默认系统提示词。"""
    context_block = _project_context_block(session)
    tools_block = _tools_block(agent_def)
    return _ROLE_BASE_PROMPT.format(
        work_dir=session.work_dir,
        context_block=context_block,
        tools_block=tools_block,
    ) + _repo_map_block(session)


_ROLE_BASE_PROMPT = (
    "你是一个乐于助人的编程助手，帮助用户完成软件开发任务。\n"
    "\n"
    "{tools_block}"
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
    }
    lines = ["你可以使用以下工具："]
    for name in agent_def.tools:
        if name in tool_descriptions:
            lines.append(f"- {tool_descriptions[name]}")
    lines.append("")
    return "\n".join(lines)
