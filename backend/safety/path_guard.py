"""路径解析与自保护，用于文件和搜索工具。

work_dir 只是相对路径基准与上下文起点，不再限制 Agent 访问范围：
绝对路径和相对 work_dir 向上的路径均允许解析。

唯一的硬保护是「自家配电箱」：禁止访问 ~/.keke-teamwork/ 下的
配置、密钥与会话库，避免 Agent 改坏或泄露自身运行所需的状态。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any  # noqa: F401 — AgentPermissions 惰性引用

PROTECTED_DIR = Path.home() / ".keke-teamwork"


class ProtectedPathError(Exception):
    """路径命中自保护目录时抛出。"""

    def __init__(self, path: Path):
        self.path = path
        super().__init__(
            f"路径 '{path}' 属于 Keke 自身配置/状态目录 '{PROTECTED_DIR}'，已拒绝访问。"
        )


class AgentPathDeniedError(Exception):
    """Agent 权限禁止访问该路径时抛出。"""

    def __init__(self, path: Path, reason: str = ""):
        self.path = path
        self.reason = reason
        msg = f"Agent 权限禁止访问路径 '{path}'"
        if reason:
            msg += f"：{reason}"
        super().__init__(msg)


def resolve_path(path_str: str, work_dir: Path) -> Path:
    """解析路径字符串为绝对路径。

    - 相对路径与 work_dir 拼接。
    - 绝对路径直接使用。
    - 不限制 work_dir 边界，但会拦截 PROTECTED_DIR 自保护目录。

    参数：
        path_str: 工具参数中的路径字符串。
        work_dir: 相对路径的基准目录。

    返回：
        解析后的绝对路径。

    抛出：
        ProtectedPathError: 路径落在自保护目录内。
    """
    raw = Path(path_str)
    resolved = (work_dir / raw).resolve() if not raw.is_absolute() else raw.resolve()

    try:
        resolved.relative_to(PROTECTED_DIR.resolve())
    except ValueError:
        return resolved
    raise ProtectedPathError(resolved) from None


def is_within_work_dir(path: Path, work_dir: Path) -> bool:
    """检查路径是否在 work_dir 内，不抛出异常。"""
    try:
        path.resolve().relative_to(work_dir.resolve())
        return True
    except (ValueError, OSError):
        return False


def check_agent_path_permissions(
    resolved_path: Path,
    work_dir: Path,
    agent_permissions: Any,  # AgentPermissions | None
) -> None:
    """检查 Agent 的路径权限（per-agent 约束，可选）。

    校验顺序：denied_paths → allowed_paths。
    - denied_paths 优先：一旦匹配，直接拒绝。
    - allowed_paths：若配置了白名单，路径必须匹配至少一条。
    - permissions 为 None 时一律放行（向后兼容）。
    - work_dir 内用相对路径匹配，work_dir 外用绝对路径匹配。

    抛出：
        AgentPathDeniedError: 权限拒绝。
    """
    if agent_permissions is None:
        return

    try:
        candidate = resolved_path.relative_to(work_dir.resolve()).as_posix()
    except ValueError:
        candidate = resolved_path.as_posix()

    denied = getattr(agent_permissions, "denied_paths", None) or []
    for pattern in denied:
        if _glob_match(candidate, pattern):
            raise AgentPathDeniedError(resolved_path, f"匹配拒绝规则 '{pattern}'")

    allowed = getattr(agent_permissions, "allowed_paths", None)
    if allowed:
        for pattern in allowed:
            if _glob_match(candidate, pattern):
                return
        raise AgentPathDeniedError(
            resolved_path,
            f"不在允许路径范围内（allowed_paths={allowed}）",
        )


def _glob_match(path_str: str, pattern: str) -> bool:
    """用 Path.match 做路径 glob 匹配，正确区分目录分隔符。"""
    return Path(path_str).match(pattern)
