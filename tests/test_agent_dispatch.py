"""按角色派单与只读审查角色边界测试。"""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import backend.cli as cli
from backend.agent_store import AgentStore
from backend.memory import MemoryStore
from backend.prompt_builder import build_system_prompt
from backend.safety.permission import PermissionManager
from backend.tools import has_write_tool
from backend.types import AgentDefinition, AgentPermissions, Phase, Session


class _FakeOrchestrator:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def run_user_message(self, **kwargs) -> None:
        self.calls.append(kwargs)


class AgentDispatchTests(unittest.TestCase):
    def test_cli_parses_agent_flag(self) -> None:
        captured: dict = {}

        async def _fake_run_cli(args):
            captured["agent"] = args.agent
            return 0

        old = cli._run_cli
        cli._run_cli = _fake_run_cli
        try:
            sys.argv = ["keke", "-p", "核对", "--agent", "auditor"]
            with self.assertRaises(SystemExit) as ctx:
                cli.main()
            self.assertEqual(ctx.exception.code, 0)
            self.assertEqual(captured["agent"], "auditor")
        finally:
            cli._run_cli = old

    def test_single_message_passes_agent_id_through(self) -> None:
        fake = _FakeOrchestrator()
        store = SimpleNamespace(save=lambda s: None)
        old = cli._init_components
        cli._init_components = lambda config, quiet=False: (fake, store, {})
        try:
            session = Session(id="s1", work_dir=Path("/tmp"), phase=Phase.INIT, solo_mode=True)
            asyncio.run(cli._run_single_agent_message(
                SimpleNamespace(), "核对", Path("/tmp"), False, session,
                agent_id="auditor", broadcast_factory=lambda: (lambda *a, **k: asyncio.sleep(0)),
                quiet=True,
            ))
            self.assertEqual(len(fake.calls), 1)
            self.assertEqual(fake.calls[0]["agent_id"], "auditor")
        finally:
            cli._init_components = old

    def test_custom_role_prompt_keeps_memory_injection(self) -> None:
        with TemporaryDirectory() as d:
            store = MemoryStore(Path(d))
            store.put(subject="443 网关", body="监听 443", trust="observed", source="t1")
            session = Session(id="s1", work_dir=Path("/tmp"), phase=Phase.READY,
                              messages=[{"role": "user", "content": "443 网关"}])
            auditor = AgentDefinition(
                agent_id="auditor", name="只读审查", role="reviewer",
                system_prompt="你是只读审查角色，不写入任何记忆。",
                tools=["read_file", "memory_search"],
                permissions=AgentPermissions(memory_write="none", max_command_risk="read_only"),
            )
            prompt = build_system_prompt(session, auditor, store)
            self.assertIn("只读审查角色", prompt)
            self.assertIn("相关记忆", prompt)
            self.assertIn("监听 443", prompt)
            self.assertNotIn("memory_reverify", prompt)

    def test_auditor_role_is_read_only_and_blocked_from_memory_write(self) -> None:
        with TemporaryDirectory() as d:
            data_dir = Path(d)
            (data_dir / "agents.json").write_text(json.dumps([
                {"agent_id": "main", "name": "通用助手", "role": "assistant", "tools": ["read_file"]},
                {
                    "agent_id": "auditor", "name": "只读审查", "role": "reviewer",
                    "system_prompt": "你是只读审查角色，不写入任何记忆。",
                    "tools": ["read_file", "grep_search", "find_files", "list_directory",
                              "memory_search", "run_console"],
                    "permissions": {"memory_write": "none", "max_command_risk": "read_only"},
                },
            ], ensure_ascii=False), encoding="utf-8")
            store = AgentStore(data_dir)
            main = store.get_agent("main")
            auditor = store.get_agent("auditor")
            self.assertIsNotNone(auditor)
            assert auditor is not None
            # 审查角色可用只读 shell 做独立核验，但无文件/记忆写工具
            self.assertIn("run_console", auditor.tools)
            self.assertNotIn("write_file", auditor.tools)
            self.assertNotIn("edit_file", auditor.tools)
            self.assertNotIn("memory_note", auditor.tools)
            self.assertNotIn("memory_reverify", auditor.tools)
            self.assertFalse(has_write_tool([t for t in auditor.tools if t != "run_console"]))
            self.assertEqual(auditor.permissions.memory_write, "none")
            self.assertEqual(auditor.permissions.max_command_risk, "read_only")
            self.assertIsNone(main.permissions)

    def test_read_only_shell_budget_blocks_writing_commands(self) -> None:
        pm = PermissionManager()
        budget = "read_only"
        for cmd in ("curl -s -o /tmp/pwn https://example.com", "touch /tmp/pwn",
                    "curl -X POST https://example.com", "openssl req -new -out a.csr",
                    "ss -lntp && touch /tmp/pwn", "echo hi > /tmp/pwn"):
            self.assertEqual(pm.check(cmd, max_command_risk=budget), "deny", cmd)
        for cmd in ("ss -lntp", "curl -sI https://keke.cuteacid.com/",
                    'curl -s -o /dev/null -w "%{http_code}" https://keke.cuteacid.com/',
                    "openssl x509 -noout -enddate -in /etc/ssl/cert.pem"):
            self.assertEqual(pm.check(cmd, max_command_risk=budget), "allow", cmd)


if __name__ == "__main__":
    unittest.main()
