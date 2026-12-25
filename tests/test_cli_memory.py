"""keke memory 只读出口测试。"""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from backend.cli import _list_memory, _run_cli
from backend.config import AppConfig
from backend.memory import MemoryStore


class ListMemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = Path(self._tmp.name)
        self.store = MemoryStore(self.data_dir)
        self.store.put(subject="网关", body="443 正常", scope="host:hk",
                       trust="observed", source="task-a", author="main")
        self.store.put(subject="证书", body="到期 2027", scope="host:hk",
                       trust="claimed", source="task-b", author="main")
        self.store.put(subject="本机", body="临时目录", scope="local",
                       trust="claimed", source="task-c", author="main")
        self.config = AppConfig(data_dir=self.data_dir, api_key="")

    @staticmethod
    def _capture(fn) -> str:
        buf = io.StringIO()
        with redirect_stdout(buf):
            fn()
        return buf.getvalue()

    def test_text_output_lists_entries(self) -> None:
        out = self._capture(lambda: _list_memory(self.config))
        self.assertIn("共享事实库（3 条）", out)
        self.assertIn("网关", out)
        self.assertIn("confirmed/observed", out)
        self.assertIn("author=main", out)

    def test_json_output_is_machine_readable(self) -> None:
        out = self._capture(lambda: _list_memory(self.config, as_json=True))
        rows = json.loads(out)
        self.assertEqual(len(rows), 3)
        self.assertEqual({r["status"] for r in rows}, {"confirmed", "provisional"})
        self.assertTrue(all("verified_at" in r and "stale" in r for r in rows))

    def test_scope_filter(self) -> None:
        out = self._capture(lambda: _list_memory(self.config, scope="host:", as_json=True))
        self.assertEqual(len(json.loads(out)), 2)

    def test_stale_filter(self) -> None:
        entry = self.store.search("网关", include_provisional=True)[0]
        self.store.reverify(entry.id, outcome="stale", evidence="本次无法独立验证")
        out = self._capture(lambda: _list_memory(self.config, stale=True, as_json=True))
        rows = json.loads(out)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["subject"], "网关")
        self.assertTrue(rows[0]["stale"])

    def test_dispatch_does_not_require_api_key(self) -> None:
        import argparse
        args = argparse.Namespace(
            task="memory", json=True, print_mode=False, session=None,
            agent=None, work_dir=None, yolo=False,
            memory_stale=False, memory_scope=None, memory_limit=50,
        )
        with patch("backend.cli.AppConfig.load", return_value=self.config):
            buf = io.StringIO()
            with redirect_stdout(buf):
                import asyncio
                code = asyncio.run(_run_cli(args))
            self.assertEqual(code, 0)
            self.assertEqual(len(json.loads(buf.getvalue())), 3)


if __name__ == "__main__":
    unittest.main()
