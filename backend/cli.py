"""CLI 入口——单 Agent 命令行编码助手。

用法::

    keke "统计目录下的图片数量"            # 默认当前目录
    keke "修复 bug" -w /path/to/project     # 指定工作目录
    keke "任务" --yolo                      # 放行高危命令
    keke "任务" --json                      # JSON Lines 事件流
    keke list                               # 列出会话
    keke                                    # 交互模式（连续任务）

会话状态会在每次交互后自动持久化。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
from importlib.metadata import PackageNotFoundError, version as package_version
import shutil
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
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
        "tool.call": "_on_tool_call",
        "files.changed": "_on_files_changed",
    }

    def __init__(self) -> None:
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


def _make_console_broadcast():
    """创建终端广播实例。"""
    return _ConsoleBroadcast()


def _make_print_broadcast(chunks: list[str]):
    """headless `-p` 模式的广播闭包：累积最终文本，过程与产出清单走 stderr。

    stdout 保持纯净，只包含模型的最终答复；`chunks` 由调用方在任务结束后
    一次性写到 stdout，便于 ``result=$(keke -p "任务")`` 这类脚本直接消费。
    """

    async def broadcast(event_type: str, payload: dict) -> None:
        if event_type == "agent.text":
            text = payload.get("text", "")
            if isinstance(text, str) and text:
                chunks.append(text)
        elif event_type == "files.changed":
            files = payload.get("files", [])
            if files:
                print(f"  产出清单: {len(files)} 个文件", file=sys.stderr, flush=True)
                for f in files:
                    print(f"    {f.get('action', '?')} {f.get('path', '')}",
                          file=sys.stderr, flush=True)
        elif event_type == "error":
            print(f"  ERROR: {payload.get('message', '')}", file=sys.stderr, flush=True)

    return broadcast


def _make_json_broadcast():
    """创建一个把执行事件按 JSON Lines 输出到 stdout 的广播闭包。

    供 --json 模式使用：每行一个合法 JSON 对象 ``{"type": ..., "payload": ...}``，
    方便定时任务、脚本或机器人解析。所有日志/提示信息一律走 stderr，
    保证 stdout 是纯净的事件流。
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


def _list_memory(config: AppConfig, *, stale: bool = False, scope: str | None = None,
                 limit: int = 50, as_json: bool = False) -> int:
    """只读列出共享事实库（供人查看与脚本消费，不需要 API Key）。"""
    from backend.memory import MemoryStore  # 延迟导入，避免 list 路径的额外开销

    store = MemoryStore(config.data_dir)
    entries = store.stale_entries(limit=limit) if stale else store.list_entries()
    if scope:
        entries = [e for e in entries if e.scope == scope or e.scope.startswith(scope)]
    entries = entries[:max(limit, 0)]

    def stamp(ts: float) -> str:
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if ts else "-"

    now = time.time()
    rows = [{
        "id": e.id, "subject": e.subject, "body": e.body,
        "trust": e.trust, "status": e.status, "scope": e.scope,
        "author": e.author, "source": e.source,
        "created_at": stamp(e.created_at), "verified_at": stamp(e.verified_at),
        "stale": store.is_stale(e, now),
    } for e in entries]

    if as_json:
        print(json.dumps(rows, ensure_ascii=False), flush=True)
        return 0
    if not rows:
        print("  （无记忆条目）")
        return 0
    print(f"共享事实库（{len(rows)} 条）:")
    for r in rows:
        flag = " [待重验]" if r["stale"] else ""
        print(f"  [{r['id']}] {r['status']}/{r['trust']} scope={r['scope']}{flag} {r['created_at']}")
        print(f"      {r['subject']}: {r['body']}")
        print(f"      author={r['author']} · 复核={r['verified_at']}")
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


def _resolve_work_dir(explicit: str | None, config: AppConfig) -> Path:
    """解析工作目录：显式 -w > 配置 default_work_dir > 当前目录。"""
    raw = explicit or getattr(config, "default_work_dir", "") or "."
    return Path(raw).expanduser().resolve()


async def _run_cli(args: argparse.Namespace) -> int:
    """CLI 主逻辑。"""
    config = AppConfig.load()

    if args.json:
        set_color_enabled(False)

    if args.json and not args.task:
        print("  --json 需要配合任务描述或 list 使用", file=sys.stderr)
        return 2

    if args.print_mode and args.json:
        print("  -p 与 --json 不能同时使用", file=sys.stderr)
        return 2
    if args.print_mode and not args.task:
        print("  -p 需要配合任务描述使用", file=sys.stderr)
        return 2
    if args.session is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.session):
        print("  --session 仅允许字母、数字、下划线和连字符（1-64 字符）", file=sys.stderr)
        return 2

    # ── 只读子命令（不需要 API key；交互模式内仍用 /list）──
    if args.task in ("list", "/list"):
        return _list_sessions_json(config) if args.json else _list_sessions(config)
    if args.task in ("memory", "/memory"):
        return _list_memory(config, stale=args.memory_stale, scope=args.memory_scope,
                            limit=args.memory_limit, as_json=args.json)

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
    agent_id: str = "main",
    broadcast_factory=_make_console_broadcast,
    quiet: bool = False,
) -> Session:
    """用指定 agent 直接处理一条消息（默认 main）。"""
    first_time = session is None
    if first_time:
        print(
            f"  {dim('正在准备运行环境...')}",
            file=sys.stderr if quiet else sys.stdout,
            flush=True,
        )
    orchestrator, session_store, permission_managers = _init_components(
        config, quiet=quiet)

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

    broadcast = broadcast_factory()
    try:
        await orchestrator.run_user_message(
            session=session, text=task_text, agent_id=agent_id, broadcast=broadcast)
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
    work_dir = _resolve_work_dir(args.work_dir, config)
    if not work_dir.is_dir():
        print(
            f"  {colorize('✗', phase_color('error'))} 工作目录不存在: {work_dir}",
            file=sys.stderr,
        )
        return 1

    session = None
    if args.session:
        store = SessionStore(config.data_dir)
        session = store.load(args.session)
        if session is None:
            session = Session(
                id=args.session,
                work_dir=work_dir,
                phase=Phase.INIT,
                yolo_mode=args.yolo,
                auto_review=True,
                solo_mode=True,
                title="",
            )
        elif args.work_dir:
            session.work_dir = work_dir
        else:
            work_dir = session.work_dir
        session.interrupt_requested = False
        session.yolo_mode = args.yolo

    if args.json:
        print(f"  工作目录: {work_dir}", file=sys.stderr, flush=True)
    if args.print_mode:
        print(f"  起始目录: {work_dir}", file=sys.stderr, flush=True)

    print_chunks: list[str] = []

    def _broadcast_factory():
        if args.print_mode:
            return _make_print_broadcast(print_chunks)
        if args.json:
            return _make_json_broadcast()
        return _make_console_broadcast()

    extra_kwargs = {
        "broadcast_factory": _broadcast_factory,
        "quiet": args.json or args.print_mode,
    }
    agent = getattr(args, "agent", None)
    if agent:
        extra_kwargs["agent_id"] = agent
    session = await _run_single_agent_message(
        config, args.task, work_dir, args.yolo, session, **extra_kwargs
    )
    if args.print_mode:
        sys.stdout.write("".join(print_chunks))
        sys.stdout.flush()
    return 0 if session.phase in (Phase.READY, Phase.COMPLETED) else 1


# ─── 交互模式 ───

INTERACTIVE_HELP = """\
命令:
  <任务描述>         执行任务（单 Agent 直答）
  /workdir <路径>    切换工作目录（默认当前目录，支持 ~）
  /yolo              切换高危命令放行（默认拒绝）
  /list              列出会话
  /help              显示本帮助
  exit / quit / q   退出交互模式
"""


async def _run_interactive_cli(config: AppConfig) -> int:
    """交互式 REPL——`keke` 不带参数时进入，支持连续任务。

    在任意目录运行 `keke` 即可唤起，直接输入任务描述由单 Agent 处理。
    """
    work_dir = _resolve_work_dir(None, config)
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
        description="Keke Teamwork CLI——单 Agent 命令行编码助手",
        epilog=(
            "示例:\n"
            "  keke \"实现用户登录功能\"                      # 默认当前目录\n"
            "  keke \"修复 bug\" -w /path/to/project --yolo   # 指定目录 + 放行高危\n"
            "  keke \"任务\" --json                           # JSON Lines 事件流\n"
            "  keke -p \"任务\"                               # 仅回最终答案，产出清单走 stderr\n"
            "  keke -p \"继续\" --session th-123               # 复用指定会话，保持上下文\n"
            "  keke -p \"核对\" --agent auditor                # 用指定角色执行（如只读审查）\n"
            "  keke list                                     # 列出会话\n"
            "  keke memory [--stale] [--scope X] [--json]     # 只读查看共享事实库\n"
            "  keke                                          # 交互模式\n\n"
            "环境变量: KEKE_NO_COLOR=1 禁用彩色；KEKE_VERBOSE=1 开启 DEBUG 日志\n"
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
        default=None,
        help="工作目录（默认取配置 default_work_dir，否则当前目录）",
    )
    parser.add_argument(
        "--yolo",
        action="store_true",
        help="YOLO 模式——放行高危命令（默认拒绝，普通命令始终自动放行）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="输出 JSON Lines 事件流到 stdout（提示与日志走 stderr）",
    )
    parser.add_argument(
        "-p", "--print",
        dest="print_mode",
        action="store_true",
        help="headless 模式：stdout 仅输出最终答案，过程与产出清单走 stderr",
    )
    parser.add_argument(
        "--session",
        default=None,
        metavar="ID",
        help="单次模式复用或新建指定 ID 的会话（保持多轮上下文）",
    )
    parser.add_argument(
        "--agent",
        default=None,
        metavar="ID",
        help="指定执行角色（agents.json 中的 agent_id，默认 main）",
    )
    parser.add_argument(
        "--stale", dest="memory_stale", action="store_true",
        help="仅 keke memory：只列出待重验条目",
    )
    parser.add_argument(
        "--scope", dest="memory_scope", default=None, metavar="X",
        help="仅 keke memory：按 scope 前缀过滤",
    )
    parser.add_argument(
        "--limit", dest="memory_limit", type=int, default=50, metavar="N",
        help="仅 keke memory：最多列出 N 条（默认 50）",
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

    # 禁用彩色输出（KEKE_NO_COLOR=1；非 TTY 时亦自动禁用）
    if os.environ.get("KEKE_NO_COLOR"):
        set_color_enabled(False)

    # 日志配置（KEKE_VERBOSE=1 开启 DEBUG）
    log_level = logging.DEBUG if os.environ.get("KEKE_VERBOSE") else logging.WARNING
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
