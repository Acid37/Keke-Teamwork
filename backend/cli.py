"""CLI 入口——常规任务单 agent 直答，复杂任务由 main 内部委派。

用法::

    # 常规任务：main agent 直答，复杂任务内部委派给专业 agent
    python -m backend.cli "统计目录下的图片数量" --work-dir /path/to/project
    python -m backend.cli "修复 bug" --work-dir . --yolo

    # 列出会话
    python -m backend.cli --list-sessions

    # 交互模式：任意目录输入 keke 唤起，连续任务
    keke

会话状态会在每次交互后自动持久化。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from importlib.metadata import PackageNotFoundError, version as package_version
import shutil
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import ClassVar

from backend.agent_store import AgentStore
from backend.cli_display import (
    StreamingMarkdownRenderer,
    Timer,
    Spinner,
    bold,
    colorize,
    dim,
    display_width,
    format_diff,
    format_agent_header,
    format_elapsed,
    format_file_change,
    format_tool_call_result,
    format_tool_call_start,
    format_token_usage,
    format_verdict,
    panel,
    phase_color,
    progress_bar,
    render_markdown,
    role_color,
    set_color_enabled,
    should_use_color,
    severity_color,
    severity_icon,
    summarize_tool_result,
    truncate_ansi,
)
from backend.config import AppConfig
from backend.llm.client import LLMClient, LLMClientFactory
from backend.orchestrator import AgentOrchestrator
from backend.safety.permission import PermissionManager
from backend.session import SessionStore
from backend.types import Phase, Session

logger = logging.getLogger(__name__)


# Cache initialized components so interactive mode reuses them across tasks.
_INIT_CACHE: tuple | None = None


# ─── 广播闭包 ───


def _stdin_is_tty() -> bool:
    """判断标准输入是否为交互终端（用于决定是否可弹审批提示）。"""
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


class _ConsoleBroadcast:
    """把执行事件渲染到终端，管理 spinner、工具计时线程与流式渲染器。

    单 Agent 直答链路下不再有 v0.4 的阶段横幅；``agent.status``
    仅作为兼容事件保留，不产生额外输出。
    """

    _HANDLERS: ClassVar[dict[str, str]] = {
        "agent.status": "_on_agent_status",
        "agent.started": "_on_agent_started",
        "agent.completed": "_on_agent_completed",
        "agent.text": "_on_agent_text",
        "agent.thinking": "_on_agent_thinking",
        "error": "_on_error",
        "approval.request": "_on_approval_request",
        "tool.call": "_on_tool_call",
        "files.changed": "_on_files_changed",
    }

    def __init__(
        self,
        approval_resolver: Callable[[str, bool], bool] | None = None,
    ) -> None:
        self._approval_resolver = approval_resolver
        self._agent_active = False
        self._tool_call_count = 0
        self._timer = Timer()
        self._spinner: Spinner | None = None
        self._renderer = StreamingMarkdownRenderer()
        self._text_rendered = False
        self._last_line_is_tool = False
        self._tool_started_at = 0.0
        self._tool_timer: dict | None = None
        self._at_line_start = True

    async def __call__(self, event_type: str, payload: dict) -> None:
        handler = self._HANDLERS.get(event_type)
        if handler:
            await getattr(self, handler)(payload)

    # ─── 输出原语 ───

    def _stop_tool_timer(self) -> None:
        """停止工具行耗时刷新线程并等待其退出。"""
        timer = self._tool_timer
        if timer is None:
            return
        timer["stop"]()
        thread = timer.get("thread")
        if thread:
            thread.join(timeout=0.2)
        self._tool_timer = None

    def _stop_spinner(self) -> None:
        self._stop_tool_timer()
        if self._spinner:
            self._spinner.stop()
            self._spinner = None

    def _stream_print(self, text: str) -> None:
        """流式输出（不换行），并重置工具行覆盖标记。"""
        if not text:
            return
        self._last_line_is_tool = False
        sys.stdout.write(text)
        sys.stdout.flush()
        self._at_line_start = text.endswith("\n")

    def _block_print(self, text: str = "") -> None:
        self._last_line_is_tool = False
        print(text, flush=True)
        self._at_line_start = True

    def _finish_tool_line(self, text: str) -> None:
        """输出工具调用完成行；若工具行仍是最后一行则原位覆盖。"""
        self._stop_tool_timer()
        if self._last_line_is_tool and should_use_color():
            sys.stdout.write("\r\033[2K")
        self._last_line_is_tool = False
        print(text, flush=True)
        self._at_line_start = True

    # ─── 事件处理 ───

    async def _on_agent_status(self, payload: dict) -> None:
        """兼容事件：单 Agent 链路无需阶段横幅。"""

    async def _on_agent_started(self, payload: dict) -> None:
        name = payload.get("agent_name", "")
        role = payload.get("role", "")
        self._agent_active = True
        self._tool_call_count = 0
        self._renderer = StreamingMarkdownRenderer()
        self._text_rendered = False
        self._timer = Timer()
        self._timer.start()
        self._block_print("")
        self._block_print(format_agent_header(role, name))
        self._spinner = Spinner(f"{name} 思考中...")
        self._spinner.start()

    async def _on_agent_completed(self, payload: dict) -> None:
        name = payload.get("agent_name", "")
        role = payload.get("role", "")
        summary = payload.get("summary", "")
        usage = payload.get("usage", {})
        in_tok = usage.get("input_tokens", 0)
        out_tok = usage.get("output_tokens", 0)
        self._stop_spinner()
        self._stream_print(self._renderer.flush())
        self._agent_active = False
        self._timer.stop()

        elapsed = self._timer.elapsed_str()
        tokens = format_token_usage(in_tok, out_tok)
        tool_count = self._tool_call_count
        parts = [
            colorize("✓", role_color(role)),
            bold(name),
            dim(elapsed),
            dim(tokens),
        ]
        tool_info = dim(f"🔧 {tool_count} 次") if tool_count > 0 else ""
        if tool_info:
            parts.append(tool_info)
        self._block_print("  " + " · ".join(parts))
        if summary and not self._text_rendered:
            self._block_print(dim("  摘要:"))
            self._block_print(render_markdown(summary).rstrip("\n"))

    async def _on_agent_text(self, payload: dict) -> None:
        text = payload.get("text", "")
        is_final = payload.get("is_final", False)
        self._stop_spinner()
        if text:
            self._text_rendered = True
            if is_final:
                self._stream_print(self._renderer.feed(text) + self._renderer.flush())
            else:
                self._stream_print(self._renderer.feed(text))

    async def _on_agent_thinking(self, payload: dict) -> None:
        text = payload.get("text", "")
        if text:
            self._stop_spinner()
            self._stream_print(dim(text))

    async def _on_error(self, payload: dict) -> None:
        msg = payload.get("message", "")
        self._stop_spinner()
        self._block_print(f"\n  {colorize('✗ ERROR', phase_color('error'))} {msg}")

    async def _on_approval_request(self, payload: dict) -> None:
        request_id = payload.get("request_id", "")
        command = payload.get("command", "")
        risk_level = payload.get("risk_level", "normal")
        resolver = self._approval_resolver
        approved = False
        self._stop_spinner()
        if resolver is None or not _stdin_is_tty():
            self._block_print(
                f"  {colorize('✗ 审批拒绝', phase_color('error'))} "
                f"{dim(f'[{risk_level}]')} {command}"
                f"  {dim('(非交互环境，自动拒绝)')}")
        else:
            self._block_print(
                f"  {colorize('? 命令审批', phase_color('reviewing'))} "
                f"{dim(f'[{risk_level}]')} {command}")
            try:
                answer = await asyncio.to_thread(input, "  允许执行? [y/N] ")
                approved = answer.strip().lower() in ("y", "yes")
            except (EOFError, KeyboardInterrupt):
                approved = False
        if resolver and request_id:
            resolver(request_id, approved)

    def _start_tool_timer(self, line: str, width: int) -> None:
        """启动工具行耗时刷新线程（仅彩色 TTY 下）。"""
        started_at = self._tool_started_at
        stop = {"stop": False}

        def _tick() -> None:
            try:
                while not stop["stop"]:
                    elapsed = format_elapsed(time.time() - started_at)
                    tick_line = truncate_ansi(
                        line + dim(f" {elapsed}"), max(20, width - 1))
                    sys.stdout.write("\r\033[2K" + tick_line)
                    sys.stdout.flush()
                    time.sleep(0.1)
            except Exception:
                pass

        thread = threading.Thread(target=_tick, daemon=True)
        thread.start()
        self._tool_timer = {
            "stop": lambda: stop.__setitem__("stop", True),
            "thread": thread,
        }

    async def _on_tool_call(self, payload: dict) -> None:
        name = payload.get("name", "")
        stage = payload.get("stage", "")
        if stage == "running":
            self._stop_spinner()
            self._tool_call_count += 1
            args = payload.get("args", {})
            if isinstance(args, dict):
                args = {k: v for k, v in args.items() if k != "result"}
            args_dict = args if isinstance(args, dict) else None
            num = self._tool_call_count
            width = shutil.get_terminal_size((80, 24)).columns
            line = truncate_ansi(
                format_tool_call_start(name, args_dict, num),
                max(20, width - 12))
            if should_use_color():
                # 不换行打印，便于执行期间在同一行原地刷新耗时
                if not self._at_line_start:
                    sys.stdout.write("\n")
                sys.stdout.write(line)
                sys.stdout.flush()
                self._at_line_start = False
            else:
                print(line, flush=True)
            self._last_line_is_tool = True
            self._tool_started_at = time.time()
            if should_use_color():
                self._start_tool_timer(line, width)
        elif stage == "completed":
            success = payload.get("success", False)
            elapsed = ""
            if self._tool_started_at:
                elapsed = format_elapsed(time.time() - self._tool_started_at)
                self._tool_started_at = 0.0
            args = payload.get("args", {})
            result = args.get("result", "") if isinstance(args, dict) else ""
            summary = summarize_tool_result(result) if isinstance(result, str) else ""
            width = shutil.get_terminal_size((80, 24)).columns
            result_line = truncate_ansi(
                format_tool_call_result(
                    name, bool(success), elapsed=elapsed, summary=summary),
                max(20, width - 1))
            self._finish_tool_line(result_line)

    async def _on_files_changed(self, payload: dict) -> None:
        self._stop_spinner()
        files = payload.get("files", [])
        combined_diff = payload.get("combined_diff", "")
        if files:
            self._block_print("")
            self._block_print(
                f"  {bold('文件变更')} {dim(f'· {len(files)} 个文件')}")
            for f in files:
                path = f.get("path", "")
                action = f.get("action", "modify")
                self._block_print(format_file_change(str(path), action))
            self._block_print("")
        if combined_diff:
            self._block_print(format_diff(combined_diff))
            self._block_print("")


def _make_console_broadcast(
    approval_resolver: Callable[[str, bool], bool] | None = None,
):
    """创建终端广播实例；approval_resolver 用于回传命令审批结果。"""
    return _ConsoleBroadcast(approval_resolver)


def _make_json_broadcast(
    approval_resolver: Callable[[str, bool], bool] | None = None,
):
    """创建一个把执行事件按 JSON Lines 输出到 stdout 的广播闭包。

    供 --json 模式使用：每行一个合法 JSON 对象 ``{"type": ..., "payload": ...}``，
    方便定时任务、脚本或机器人解析。所有日志/提示信息一律走 stderr，
    保证 stdout 是纯净的事件流。

    非交互环境下收到审批请求会立即拒绝（而不是干等 120 秒超时），
    并补发一条 ``approval.resolved`` 事件便于外部消费方追踪。
    """

    async def broadcast(event_type: str, payload: dict) -> None:
        # 过滤模型流式输出中纯空白的中间 delta（如 "\n\n"），避免刷屏；
        # is_final=True 的结束事件一律保留。
        if event_type == "agent.text" and not payload.get("is_final", False):
            text = payload.get("text", "")
            if isinstance(text, str) and not text.strip():
                return
        print(
            json.dumps({"type": event_type, "payload": payload}, ensure_ascii=False),
            flush=True,
        )
        if event_type == "approval.request" and approval_resolver is not None:
            request_id = payload.get("request_id", "")
            if not _stdin_is_tty():
                approval_resolver(request_id, False)
                await broadcast("approval.resolved", {
                    "request_id": request_id,
                    "approved": False,
                    "reason": "non_interactive",
                })

    return broadcast


# ─── 工作流交互 ───


def _list_sessions(config: AppConfig) -> int:
    """列出所有会话（面板，按最近活跃排序）。"""
    session_store = SessionStore(config.data_dir)
    sessions = session_store.list_sessions()

    if not sessions:
        print(f"  {dim('还没有会话。')}")
        return 0

    # 按最近活跃时间降序排列
    sessions.sort(key=lambda s: s.get("last_active_at", 0), reverse=True)

    lines: list[str] = []

    for i, s in enumerate(sessions, 1):
        sid = s["session_id"]
        title = s.get("title", "(未命名)")
        phase = s.get("phase", "unknown")
        ts = s.get("last_active_at", 0)
        ts_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else "未知"

        lines.append(
            f"{colorize(f'{i:>2}.', phase_color('planning'))} {bold(title)}")
        lines.append(
            f"      {dim('会话')} {colorize(sid, phase_color('planning'))}"
            f" · {dim('阶段')} {colorize(phase, phase_color(phase))}"
            f" · {dim(ts_str)}")
        lines.append("")

    lines.append(dim(f"共 {len(sessions)} 个会话"))
    print("\n" + panel("会话列表", lines))
    print()

    return 0


def _list_sessions_json(config: AppConfig) -> int:
    """以 JSON 数组形式输出会话列表（供脚本消费）。"""
    sessions = SessionStore(config.data_dir).list_sessions()
    sessions.sort(key=lambda s: s.get("last_active_at", 0), reverse=True)
    print(json.dumps(sessions, ensure_ascii=False, indent=2), flush=True)
    return 0


# ─── 核心组件初始化 ───


def _init_components(config: AppConfig, *, quiet: bool = False):
    """初始化单 agent 运行所需的核心组件，返回 (orchestrator, session_store, permission_managers)。"""
    global _INIT_CACHE
    if _INIT_CACHE is not None:
        return _INIT_CACHE

    def _step(msg: str) -> None:
        print(f"  {dim(msg)}", file=sys.stderr if quiet else sys.stdout, flush=True)

    _step("正在初始化会话与角色配置...")
    llm_factory = LLMClientFactory(config)
    session_store = SessionStore(config.data_dir)
    agent_store = AgentStore(config.data_dir)
    permission_managers: dict[str, PermissionManager] = {}

    _step("正在连接模型服务（首次需要几秒）...")
    llm = _create_llm(config)

    orchestrator = AgentOrchestrator(
        config=config,
        llm=llm,
        agent_store=agent_store,
        permission_managers=permission_managers,
        session_store=session_store,
        llm_factory=llm_factory,
    )

    _INIT_CACHE = (orchestrator, session_store, permission_managers)
    return _INIT_CACHE


def _create_llm(config: AppConfig) -> LLMClient:
    """根据配置创建 LLM 客户端。"""
    model_info = config.get_main_model()
    if model_info is None:
        return LLMClient(
            provider=config.provider,
            api_key=config.api_key,
            base_url=config.base_url,
            model=config.main_model,
        )
    provider = config.get_provider(model_info.provider_name)
    if provider is None:
        return LLMClient(
            provider=config.provider,
            api_key=config.api_key,
            base_url=config.base_url,
            model=config.main_model,
        )
    return LLMClient(
        provider=provider.client_type,
        api_key=provider.api_key,
        base_url=provider.base_url,
        model=model_info.model_id,
    )


# ─── 主逻辑 ───


async def _run_cli(args: argparse.Namespace) -> int:
    """CLI 主逻辑。"""
    config = AppConfig.load()

    if args.json:
        set_color_enabled(False)

    if args.json and not args.task and not args.list_sessions:
        print("  --json 需要配合任务描述或 --list-sessions 使用", file=sys.stderr)
        return 2

    # ── --list-sessions 模式（不需要 API key）──
    if args.list_sessions:
        return _list_sessions_json(config) if args.json else _list_sessions(config)

    if not config.api_key:
        print(
            f"  {colorize('✗ ERROR', phase_color('error'))} API key 未配置。"
            f"请设置 CT_API_KEY 环境变量或在 ~/.keke-teamwork/config.json 中配置。",
            file=sys.stderr,
        )
        return 1

    # ── 交互模式 ──
    if not args.task:
        return await _run_interactive_cli(config)

    return await _run_single_agent_once(args, config)


async def _run_single_agent_message(
    config: AppConfig,
    task_text: str,
    work_dir: Path,
    yolo: bool,
    session: Session | None,
    *,
    broadcast_factory=_make_console_broadcast,
    quiet: bool = False,
) -> Session:
    """用 main agent 直接处理一条消息（常规任务默认路径）。

    main agent 遇到复杂任务时通过 delegate_agent 在内部委派给
    researcher（只读调研）/ coder（实现）等专业 agent，而不是强制
    走 规划→编码→审查 流水线。
    """
    first_time = session is None
    if first_time:
        print(
            f"  {dim('正在准备运行环境...')}",
            file=sys.stderr if quiet else sys.stdout,
            flush=True,
        )
    orchestrator, session_store, permission_managers = _init_components(
        config, quiet=quiet)

    def _resolve_approval(request_id: str, approved: bool) -> bool:
        """把终端审批结果交回当前会话的 PermissionManager。"""
        for mgr in permission_managers.values():
            if mgr.resolve(request_id, approved):
                return True
        return False

    if session is None:
        session = Session(
            id=f"cli-{int(time.time() * 1000)}",
            work_dir=work_dir,
            phase=Phase.INIT,
            yolo_mode=yolo,
            auto_review=True,
            solo_mode=True,
            title="",
        )

    broadcast = broadcast_factory(approval_resolver=_resolve_approval)
    try:
        await orchestrator.run_user_message(
            session=session, text=task_text, agent_id="main", broadcast=broadcast)
    finally:
        try:
            session_store.save(session)
        except Exception:
            logger.debug("Failed to persist session %s", session.id, exc_info=True)
    return session


async def _run_single_agent_once(
    args: argparse.Namespace, config: AppConfig,
) -> int:
    """单 agent 一次性任务（CLI 默认路径）。"""
    work_dir = Path(args.work_dir).resolve()
    if not work_dir.exists():
        print(
            f"  {colorize('✗', phase_color('error'))} 工作目录不存在: {work_dir}",
            file=sys.stderr,
        )
        return 1

    session = await _run_single_agent_message(
        config, args.task, work_dir, args.yolo, None,
        broadcast_factory=_make_json_broadcast if args.json else _make_console_broadcast,
        quiet=args.json,
    )
    return 0 if session.phase in (Phase.READY, Phase.COMPLETED) else 1


# ─── 交互模式 ───

INTERACTIVE_HELP = """\
命令:
  <任务描述>         常规任务：main agent 直答，复杂任务自动内部委派
  /workdir <路径>    切换工作目录（默认当前目录，支持 ~）
  /yolo              切换 YOLO 模式（跳过命令审批）
  /list              列出会话
  /help              显示本帮助
  exit / quit / q   退出交互模式
"""


async def _run_interactive_cli(config: AppConfig) -> int:
    """交互式 REPL——`keke` 不带参数时进入，支持连续任务。

    在任意目录运行 `keke` 即可唤起，直接输入任务描述由 main agent
    处理（常规任务直答，复杂任务内部委派）。
    """
    work_dir = Path.cwd()
    yolo = False
    session: Session | None = None

    lines = [
        f"在任意目录输入 {colorize('keke', phase_color('planning'))} 唤起；"
        f"直接输入任务描述即可。",
        f"输入 {colorize('/help', phase_color('planning'))} 查看命令，"
        f"{colorize('exit', phase_color('planning'))} 退出。",
        "",
        f"{bold('工作目录')}  {work_dir}",
    ]
    print("\n" + panel("Keke Teamwork 交互模式", lines))
    print()

    while True:
        try:
            line = input(f"\n{colorize('❯', phase_color('planning'))} ").strip()
        except (EOFError, KeyboardInterrupt):
            print(f"\n  {dim('再见！')}")
            return 0
        if not line:
            continue

        cmd, _, rest = line.partition(" ")

        if cmd in ("exit", "quit", "q"):
            print(f"  {dim('再见！')}")
            return 0
        elif cmd in ("/help", "help", "h", "?"):
            print(INTERACTIVE_HELP)
        elif cmd == "/workdir":
            new_dir = rest.strip().strip('"').strip("'")
            if not new_dir:
                print(f"  当前工作目录: {work_dir}")
                continue
            target = Path(new_dir).expanduser().resolve()
            if target.is_dir():
                work_dir = target
                session = None  # 切换目录后从新会话开始
                print(f"  {dim('工作目录:')} {bold(str(work_dir))}")
            else:
                print(f"  {colorize('✗', phase_color('error'))} 目录不存在: {target}")
        elif cmd == "/yolo":
            yolo = not yolo
            if session is not None:
                session.yolo_mode = yolo
            print(f"  YOLO 模式: {colorize('开', phase_color('reviewing')) if yolo else '关'}")
        elif cmd == "/list":
            _list_sessions(config)
        else:
            try:
                session = await _run_single_agent_message(
                    config, line, work_dir, yolo, session)
            except KeyboardInterrupt:
                print(f"\n  {colorize('✗', phase_color('error'))} 已中断任务")

    return 0


def main() -> None:
    """CLI 入口。"""
    parser = argparse.ArgumentParser(
        description="Keke Teamwork CLI——常规任务单 agent 直答 + 内部委派",
        epilog=(
            "示例:\n"
            "  # 常规任务（单 agent 直答，复杂任务内部委派）\n"
            "  python -m backend.cli \"实现用户登录功能\" --work-dir /path/to/project\n"
            "  python -m backend.cli \"修复 bug\" --work-dir . --yolo\n"
            "  python -m backend.cli \"重构模块\" --work-dir .\n\n"
            "  # 列出会话\n"
            "  python -m backend.cli --list-sessions\n\n"
            "  # 交互模式（任意目录输入 keke 唤起）\n"
            "  keke\n\n"
            "  # 调试模式\n"
            "  python -m backend.cli \"任务\" -v\n\n"
            "  # JSON Lines 事件流（供脚本/定时任务消费）\n"
            "  python -m backend.cli \"任务\" --json\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "task",
        nargs="?",
        default=None,
        help="任务描述，如 '实现用户登录功能'",
    )
    parser.add_argument(
        "--work-dir", "-w",
        default=".",
        help="工作目录（默认当前目录）",
    )
    parser.add_argument(
        "--yolo",
        action="store_true",
        help="YOLO 模式——跳过命令审批",
    )
    parser.add_argument(
        "--list-sessions",
        action="store_true",
        help="列出所有会话",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="禁用彩色输出（非 TTY 时自动禁用）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="输出 JSON Lines 事件流到 stdout（提示与日志走 stderr）",
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="启用 DEBUG 级别日志（显示运行内部状态）",
    )
    try:
        pkg_ver = package_version("keke-teamwork")
    except PackageNotFoundError:
        pkg_ver = "0.4.0"
    parser.add_argument(
        "--version",
        action="version",
        version=f"Keke Teamwork CLI v{pkg_ver}",
    )

    args = parser.parse_args()

    # 禁用彩色输出
    if args.no_color:
        set_color_enabled(False)

    # 日志配置
    log_level = logging.DEBUG if args.verbose else logging.WARNING
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    try:
        exit_code = asyncio.run(_run_cli(args))
    except KeyboardInterrupt:
        print(f"\n\n  {colorize('✗', phase_color('error'))} {bold('用户中断（Ctrl+C）')}")
        print(f"  {dim('会话状态已自动保存。')}")
        print()
        exit_code = 130  # 标准 Ctrl+C 退出码

    sys.exit(exit_code)


if __name__ == "__main__":
    main()
