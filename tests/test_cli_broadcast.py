"""控制台广播闭包测试——事件渲染与 JSON Lines 输出。"""

from __future__ import annotations

import asyncio
import json
import sys
from argparse import Namespace

import pytest

import backend.cli as cli
from backend.cli import (
    _list_sessions_json,
    _make_console_broadcast,
    _make_json_broadcast,
    _make_print_broadcast,
)
from backend.cli_display import set_color_enabled
from backend.config import AppConfig
from backend.session import SessionStore
from backend.types import Phase, Session


@pytest.fixture(autouse=True)
def _no_color():
    """禁用彩色输出，避免 TTY 计时线程干扰断言。"""
    set_color_enabled(False)
    yield
    set_color_enabled(False)


def _emit(broadcast, event_type: str, payload: dict) -> None:
    asyncio.run(broadcast(event_type, payload))


class TestConsoleBroadcast:
    """_make_console_broadcast 的事件渲染行为。"""

    def test_agent_status_is_silent_compat_event(self, capsys):
        """单 Agent 链路不再输出 v0.4 阶段横幅。"""
        b = _make_console_broadcast()
        _emit(b, "agent.status", {"phase": "thinking", "detail": "Processing..."})
        _emit(b, "agent.status", {"phase": "error", "detail": "boom"})
        assert capsys.readouterr().out == ""

    def test_colored_tool_timer_stops_on_completed(self):
        """彩色模式下工具计时线程在 completed 后必须收干净。"""
        set_color_enabled(True)
        b = _make_console_broadcast()
        _emit(b, "tool.call", {
            "name": "run_console", "stage": "running", "args": {}})
        try:
            assert b._tool_timer is not None
            _emit(b, "tool.call", {
                "name": "run_console", "stage": "completed",
                "success": True, "args": {}})
            assert b._tool_timer is None
        finally:
            b._stop_tool_timer()
            set_color_enabled(False)

    def test_agent_started_and_completed(self, capsys):
        b = _make_console_broadcast()
        _emit(b, "agent.started", {"agent_name": "main", "role": "assistant"})
        _emit(b, "agent.completed", {
            "agent_name": "main",
            "role": "assistant",
            "summary": "完成啦",
            "usage": {"input_tokens": 12, "output_tokens": 34},
        })
        out = capsys.readouterr().out
        assert "main" in out
        assert "完成啦" in out
        assert "12" in out and "34" in out

    def test_agent_text_final_and_thinking(self, capsys):
        b = _make_console_broadcast()
        _emit(b, "agent.thinking", {"text": "让我想想"})
        _emit(b, "agent.text", {"text": "你好", "is_final": False})
        _emit(b, "agent.text", {"text": "世界", "is_final": True})
        out = capsys.readouterr().out
        assert "让我想想" in out
        assert "你好" in out
        assert "世界" in out

    def test_tool_call_lifecycle(self, capsys):
        b = _make_console_broadcast()
        _emit(b, "tool.call", {
            "name": "run_console", "stage": "running",
            "args": {"command": "ls", "result": "should be filtered"},
        })
        _emit(b, "tool.call", {
            "name": "run_console", "stage": "completed",
            "success": True, "args": {"result": "file1.txt"},
        })
        out = capsys.readouterr().out
        assert "run_console" in out
        assert "should be filtered" not in out

    def test_files_changed(self, capsys):
        b = _make_console_broadcast()
        _emit(b, "files.changed", {
            "files": [{"path": "a.py", "action": "modify"}],
            "combined_diff": "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n",
        })
        out = capsys.readouterr().out
        assert "a.py" in out
        assert "+new" in out

    def test_error_and_unknown_event(self, capsys):
        b = _make_console_broadcast()
        _emit(b, "error", {"message": "出错了"})
        _emit(b, "some.unknown.event", {"x": 1})
        out = capsys.readouterr().out
        assert "ERROR" in out
        assert "出错了" in out


class TestJsonBroadcast:
    """_make_json_broadcast 的 JSON Lines 输出。"""

    def test_emits_valid_json_lines(self, capsys):
        b = _make_json_broadcast()
        _emit(b, "agent.started", {"agent_name": "main", "role": "assistant"})
        _emit(b, "agent.text", {"text": "中文内容", "is_final": True})
        _emit(b, "error", {"message": "失败"})
        lines = capsys.readouterr().out.strip().splitlines()
        assert len(lines) == 3
        events = [json.loads(line) for line in lines]
        assert events[0] == {
            "type": "agent.started",
            "payload": {"agent_name": "main", "role": "assistant"},
        }
        assert events[1]["payload"]["text"] == "中文内容"
        assert events[2]["type"] == "error"
        assert "\033[" not in capsys.readouterr().out

    def test_filters_blank_intermediate_deltas(self, capsys):
        b = _make_json_broadcast()
        _emit(b, "agent.text", {"text": "\n\n", "is_final": False})
        _emit(b, "agent.text", {"text": "  ", "is_final": False})
        _emit(b, "agent.text", {"text": "正文", "is_final": False})
        _emit(b, "agent.text", {"text": "", "is_final": True})
        events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert [e["payload"]["text"] for e in events] == ["正文", ""]

    def test_list_sessions_json(self, capsys, tmp_path):
        config = AppConfig(data_dir=tmp_path)
        store = SessionStore(config.data_dir)
        store.save(Session(
            id="s-1",
            work_dir=tmp_path,
            phase=Phase.READY,
            yolo_mode=False,
            auto_review=True,
            solo_mode=True,
            title="测试会话",
        ))
        code = _list_sessions_json(config)
        assert code == 0
        data = json.loads(capsys.readouterr().out)
        assert isinstance(data, list)
        assert len(data) == 1
        assert data[0]["session_id"] == "s-1"
        assert data[0]["title"] == "测试会话"


class TestCliArgs:
    """收敛后的 CLI 参数与 /list 子命令。"""

    @staticmethod
    def _args(**overrides):
        base = dict(task=None, work_dir=".", yolo=False, json=False, print_mode=False, session=None)
        base.update(overrides)
        return Namespace(**base)

    @staticmethod
    def _load_config(monkeypatch, tmp_path):
        config = AppConfig(data_dir=tmp_path)
        monkeypatch.setattr(cli.AppConfig, "load", classmethod(lambda cls: config))
        return config

    @pytest.mark.asyncio
    async def test_list_subcommand_json(self, monkeypatch, capsys, tmp_path):
        config = self._load_config(monkeypatch, tmp_path)
        store = SessionStore(config.data_dir)
        store.save(Session(
            id="s-1", work_dir=tmp_path, phase=Phase.READY,
            yolo_mode=False, auto_review=True, solo_mode=True, title="测试会话",
        ))
        code = await cli._run_cli(self._args(task="list", json=True))
        assert code == 0
        assert json.loads(capsys.readouterr().out)[0]["session_id"] == "s-1"

    @pytest.mark.asyncio
    async def test_list_subcommand_plain(self, monkeypatch, capsys, tmp_path):
        self._load_config(monkeypatch, tmp_path)
        code = await cli._run_cli(self._args(task="list"))
        assert code == 0
        assert capsys.readouterr().out.strip() != ""

    @pytest.mark.asyncio
    async def test_json_without_task_returns_2(self, monkeypatch, capsys, tmp_path):
        self._load_config(monkeypatch, tmp_path)
        code = await cli._run_cli(self._args(json=True))
        assert code == 2
        assert "list" in capsys.readouterr().err

    @pytest.mark.parametrize("flag", ["--list-sessions", "--no-color", "-v"])
    def test_removed_flags_rejected(self, monkeypatch, flag):
        monkeypatch.setattr(sys, "argv", ["keke", "任务", flag])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2

    def test_resolve_work_dir_priority(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        default_dir = tmp_path / "default"
        explicit_dir = tmp_path / "explicit"
        default_dir.mkdir()
        explicit_dir.mkdir()
        cfg = AppConfig(default_work_dir=str(default_dir))
        assert cli._resolve_work_dir(None, cfg) == default_dir.resolve()
        assert cli._resolve_work_dir(str(explicit_dir), cfg) == explicit_dir.resolve()
        assert cli._resolve_work_dir(None, AppConfig()) == tmp_path.resolve()


class TestPrintBroadcast:
    """headless `-p` 模式：stdout 仅最终答案，过程与产出清单走 stderr。"""

    def test_accumulates_text_without_stdout(self, capsys):
        chunks: list[str] = []
        b = _make_print_broadcast(chunks)
        _emit(b, "agent.started", {"agent_name": "main"})
        _emit(b, "agent.text", {"text": "第一部分", "is_final": False})
        _emit(b, "agent.text", {"text": "第二部分", "is_final": True})
        assert "".join(chunks) == "第一部分第二部分"
        assert capsys.readouterr().out == ""

    def test_files_and_errors_go_to_stderr(self, capsys):
        chunks: list[str] = []
        b = _make_print_broadcast(chunks)
        _emit(b, "files.changed", {"files": [
            {"action": "create", "path": "/tmp/out.txt"},
        ]})
        _emit(b, "error", {"message": "出错了"})
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "create /tmp/out.txt" in captured.err
        assert "出错了" in captured.err

    @pytest.mark.asyncio
    async def test_print_mode_conflicts_with_json(self, monkeypatch, capsys, tmp_path):
        self_args = TestCliArgs()
        self_args._load_config(monkeypatch, tmp_path)
        code = await cli._run_cli(
            self_args._args(task="任务", print_mode=True, json=True))
        assert code == 2
        assert "-p" in capsys.readouterr().err

    @pytest.mark.asyncio
    async def test_print_mode_without_task_returns_2(self, monkeypatch, capsys, tmp_path):
        self_args = TestCliArgs()
        self_args._load_config(monkeypatch, tmp_path)
        code = await cli._run_cli(self_args._args(print_mode=True))
        assert code == 2
        assert "-p" in capsys.readouterr().err

    @pytest.mark.asyncio
    async def test_run_single_once_stdout_only_final_answer(
        self, monkeypatch, capsys, tmp_path
    ):
        async def _fake_message(config, task_text, work_dir, yolo, session,
                                *, broadcast_factory, quiet=False):
            b = broadcast_factory()
            await b("agent.started", {"agent_name": "main"})
            await b("agent.text", {"text": "最终答案", "is_final": True})
            await b("files.changed", {"files": [
                {"action": "create", "path": str(tmp_path / "out.txt")},
            ]})
            return Session(id="s-print", work_dir=work_dir, phase=Phase.READY)

        monkeypatch.setattr(cli, "_run_single_agent_message", _fake_message)
        args = TestCliArgs._args(task="任务", print_mode=True, work_dir=str(tmp_path))
        config = AppConfig(data_dir=tmp_path)
        code = await cli._run_single_agent_once(args, config)
        captured = capsys.readouterr()
        assert code == 0
        assert captured.out == "最终答案"
        assert "起始目录" in captured.err
        assert "create " in captured.err


class TestSessionReuse:
    """--session 让单次模式跨进程保持对话上下文。"""

    @pytest.mark.asyncio
    async def test_invalid_session_id_rejected(self, monkeypatch, capsys, tmp_path):
        TestCliArgs()._load_config(monkeypatch, tmp_path)
        code = await cli._run_cli(
            TestCliArgs._args(task="任务", session="../escape"))
        assert code == 2
        assert "--session" in capsys.readouterr().err

    @pytest.mark.asyncio
    async def test_creates_and_reuses_session(self, monkeypatch, tmp_path):
        config = AppConfig(data_dir=tmp_path)
        seen: list[Session] = []

        async def _fake_message(config_arg, task_text, work_dir, yolo, session,
                                *, broadcast_factory, quiet=False):
            if session is not None:
                session.messages.append({"role": "user", "content": task_text})
                session.messages.append({"role": "assistant", "content": "回复:" + task_text})
                session.phase = Phase.READY
                SessionStore(config_arg.data_dir).save(session)
                seen.append(session)
            return session or Session(id="tmp", work_dir=work_dir, phase=Phase.READY)

        monkeypatch.setattr(cli, "_run_single_agent_message", _fake_message)
        args = TestCliArgs._args(task="第一句", print_mode=True, work_dir=None, session="th-abc1")
        assert await cli._run_single_agent_once(args, config) == 0
        assert seen[0].id == "th-abc1"
        assert len(seen[0].messages) == 2

        args2 = TestCliArgs._args(task="第二句", print_mode=True, work_dir=None, session="th-abc1")
        assert await cli._run_single_agent_once(args2, config) == 0
        assert seen[1].id == "th-abc1"
        assert [m["content"] for m in seen[1].messages if m["role"] == "user"] == ["第一句", "第二句"]

    @pytest.mark.asyncio
    async def test_reused_session_never_inherits_yolo(self, monkeypatch, tmp_path):
        config = AppConfig(data_dir=tmp_path)
        store = SessionStore(config.data_dir)
        store.save(Session(
            id="th-yolo", work_dir=tmp_path, phase=Phase.READY,
            yolo_mode=True, solo_mode=True, title="",
        ))
        captured: dict = {}

        async def _fake_message(config_arg, task_text, work_dir, yolo, session,
                                *, broadcast_factory, quiet=False):
            captured["yolo"] = session.yolo_mode
            captured["work_dir"] = session.work_dir
            return session

        monkeypatch.setattr(cli, "_run_single_agent_message", _fake_message)
        args = TestCliArgs._args(task="干活", print_mode=True, work_dir=None, session="th-yolo")
        assert await cli._run_single_agent_once(args, config) == 0
        assert captured["yolo"] is False
        assert captured["work_dir"] == tmp_path.resolve()

