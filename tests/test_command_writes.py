"""shell 命令写文件进入产出账本的行为测试。"""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.safety.command_writes import extract_write_targets
from backend.safety.file_staging import FileStagingArea
from backend.safety.permission import PermissionManager
from backend.tools.console import ConsoleTool
from backend.types import Session, ToolContext


class ExtractWriteTargetsTests(unittest.TestCase):
    def test_redirect_forms(self) -> None:
        cases = {
            "echo hi > out.txt": ["out.txt"],
            "echo hi >/tmp/a.txt": ["/tmp/a.txt"],
            "echo hi >> /tmp/a.txt": ["/tmp/a.txt"],
            "cmd 2> /tmp/err.log": ["/tmp/err.log"],
            "cmd &> /tmp/all.log": ["/tmp/all.log"],
            "cmd > a.txt > b.txt": ["a.txt", "b.txt"],
        }
        for cmd, expected in cases.items():
            self.assertEqual(extract_write_targets(cmd), expected, cmd)

    def test_tee_and_curl_output(self) -> None:
        self.assertEqual(extract_write_targets("cat x | tee /tmp/y"), ["/tmp/y"])
        self.assertEqual(extract_write_targets("cat x | tee -a /tmp/y"), ["/tmp/y"])
        self.assertEqual(extract_write_targets("curl -s -o /tmp/page https://x"), ["/tmp/page"])
        self.assertEqual(extract_write_targets("curl --output=/tmp/page https://x"), ["/tmp/page"])

    def test_skips_devices_and_dynamic_paths(self) -> None:
        self.assertEqual(extract_write_targets("curl -s -o /dev/null https://x"), [])
        self.assertEqual(extract_write_targets("echo hi > $HOME/x"), [])
        self.assertEqual(extract_write_targets("echo hi > $(date).log"), [])
        self.assertEqual(extract_write_targets("echo hi > *.txt"), [])

    def test_malformed_command_is_safe(self) -> None:
        self.assertEqual(extract_write_targets("echo 'unclosed"), [])


class ConsoleLedgerTests(unittest.TestCase):
    @staticmethod
    def _run(work_dir: Path, command: str, staging: FileStagingArea) -> tuple[bool, str]:
        ctx = ToolContext(
            session=Session(id="t", work_dir=work_dir),
            work_dir=work_dir,
            staging=staging,
            permission_mgr=PermissionManager(),
        )
        return asyncio.run(ConsoleTool(ctx).execute(command=command))

    def test_redirect_write_appears_in_commit(self) -> None:
        with TemporaryDirectory() as tmp:
            work_dir = Path(tmp)
            staging = FileStagingArea(work_dir)
            ok, _ = self._run(work_dir, "echo hello > out.txt", staging)
            self.assertTrue(ok)
            commit = staging.commit()
            self.assertEqual(commit.files_changed, 1)
            self.assertEqual(commit.diffs[0].action, "create")
            self.assertEqual(commit.diffs[0].path, work_dir / "out.txt")

    def test_append_to_existing_is_modify_and_rollback_restores(self) -> None:
        with TemporaryDirectory() as tmp:
            work_dir = Path(tmp)
            (work_dir / "existing.txt").write_text("before\n", encoding="utf-8")
            staging = FileStagingArea(work_dir)
            ok, _ = self._run(work_dir, "echo after >> existing.txt", staging)
            self.assertTrue(ok)
            commit = staging.commit()
            self.assertEqual(commit.files_changed, 1)
            self.assertEqual(commit.diffs[0].action, "modify")
            staging.rollback()
            self.assertEqual((work_dir / "existing.txt").read_text(encoding="utf-8"), "before\n")

    def test_device_output_is_not_tracked(self) -> None:
        with TemporaryDirectory() as tmp:
            work_dir = Path(tmp)
            staging = FileStagingArea(work_dir)
            self._run(work_dir, "echo hello > /dev/null", staging)
            self.assertEqual(staging.commit().files_changed, 0)


if __name__ == "__main__":
    unittest.main()
