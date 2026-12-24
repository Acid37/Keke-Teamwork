"""控制台广播闭包测试——事件渲染与 JSON Lines 输出。"""

from __future__ import annotations

import asyncio
import builtins
import json

import pytest

import backend.cli as cli
from backend.cli import (
    _list_sessions_json,
    _make_console_broadcast,
    _make_json_broadcast,
)
from backend.cli_display import set_color_enabled
from backend.config import AppConfig
from backend.safety.permission import PermissionManager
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


class TestApprovalFlow:
    """approval.request 与 PermissionManager.resolve 的闭环。"""

    @staticmethod
    def _request():
        return {
            "request_id": "req-1",
            "command": "rm -rf /tmp/demo",
            "risk_level": "dangerous",
            "timeout_seconds": 2,
        }

    def test_tty_approve(self, monkeypatch, capsys):
        monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
        monkeypatch.setattr(builtins, "input", lambda *_: "y")
        resolved = []
        b = _make_console_broadcast(
            approval_resolver=lambda rid, ok: resolved.append((rid, ok)) or True)
        asyncio.run(asyncio.wait_for(
            b("approval.request", self._request()), timeout=3))
        assert resolved == [("req-1", True)]
        out = capsys.readouterr().out
        assert "rm -rf /tmp/demo" in out
        assert "dangerous" in out

    def test_tty_reject(self, monkeypatch):
        monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
        monkeypatch.setattr(builtins, "input", lambda *_: "n")
        resolved = []
        b = _make_console_broadcast(
            approval_resolver=lambda rid, ok: resolved.append((rid, ok)) or True)
        asyncio.run(asyncio.wait_for(
            b("approval.request", self._request()), timeout=3))
        assert resolved == [("req-1", False)]

    def test_tty_eof_rejects(self, monkeypatch):
        def _eof(*_):
            raise EOFError
        monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
        monkeypatch.setattr(builtins, "input", _eof)
        resolved = []
        b = _make_console_broadcast(
            approval_resolver=lambda rid, ok: resolved.append((rid, ok)) or True)
        asyncio.run(asyncio.wait_for(
            b("approval.request", self._request()), timeout=3))
        assert resolved == [("req-1", False)]

    def test_non_tty_rejects_immediately(self, monkeypatch, capsys):
        monkeypatch.setattr(cli, "_stdin_is_tty", lambda: False)

        def _should_not_be_called(*_):
            raise AssertionError("non-TTY 不应读取 stdin")
        monkeypatch.setattr(builtins, "input", _should_not_be_called)
        resolved = []
        b = _make_console_broadcast(
            approval_resolver=lambda rid, ok: resolved.append((rid, ok)) or True)
        # 超时设为 0.5s，确保没有干等 120s
        asyncio.run(asyncio.wait_for(
            b("approval.request", self._request()), timeout=0.5))
        assert resolved == [("req-1", False)]
        assert "非交互环境" in capsys.readouterr().out

    def test_no_resolver_does_not_raise(self, monkeypatch):
        monkeypatch.setattr(cli, "_stdin_is_tty", lambda: False)
        b = _make_console_broadcast()
        asyncio.run(asyncio.wait_for(
            b("approval.request", self._request()), timeout=0.5))

    def test_json_mode_non_tty_resolves_and_emits_event(self, monkeypatch, capsys):
        monkeypatch.setattr(cli, "_stdin_is_tty", lambda: False)
        resolved = []
        b = _make_json_broadcast(
            approval_resolver=lambda rid, ok: resolved.append((rid, ok)) or True)
        asyncio.run(asyncio.wait_for(
            b("approval.request", self._request()), timeout=0.5))
        events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert [e["type"] for e in events] == ["approval.request", "approval.resolved"]
        assert events[1]["payload"]["reason"] == "non_interactive"
        assert resolved == [("req-1", False)]

    def test_permission_manager_end_to_end(self, monkeypatch):
        """真实 PermissionManager + 真实广播闭包，验证审批闭环。"""
        monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
        monkeypatch.setattr(builtins, "input", lambda *_: "y")
        pm_holder = {}

        def _resolver(request_id: str, approved: bool) -> bool:
            return pm_holder["pm"].resolve(request_id, approved)

        b = _make_console_broadcast(approval_resolver=_resolver)
        pm = PermissionManager(broadcast=b, timeout_seconds=2)
        pm_holder["pm"] = pm
        result = asyncio.run(asyncio.wait_for(
            pm.request_approval("rm -rf /tmp/demo"), timeout=3))
        assert result is True
