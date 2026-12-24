"""文件产出账本（惰性 write-ahead staging）。

只记录工具真正触及过的文件：首次写入/编辑前读取原内容存为 baseline，
立即落盘（这样 console 命令能看到真实磁盘状态），任务结束产出跨目录
的绝对路径清单，失败时按 baseline 回滚。

不再启动时全量扫描 work_dir——Agent 可访问任意路径，预先扫描既慢又
无从界定范围。
"""

from __future__ import annotations

import difflib
import logging
from pathlib import Path

from backend.types import CommitResult, FileDiff

logger = logging.getLogger(__name__)


class FileStagingArea:
    """Lazy baseline, immediate materialization, absolute-path output ledger."""

    def __init__(self, work_dir: Path):
        self._work_dir = work_dir.resolve()
        # path → original content (None means file didn't exist = new file)
        self._baseline: dict[Path, str | None] = {}
        self._tracked_paths: set[Path] = set()

    def _resolve(self, path: Path) -> Path:
        return (self._work_dir / path).resolve() if not path.is_absolute() else path.resolve()

    def _record_baseline(self, resolved: Path) -> None:
        """首次触及某文件时惰性记录其原始内容。"""
        if resolved in self._baseline:
            return
        if resolved.exists():
            try:
                self._baseline[resolved] = resolved.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                self._baseline[resolved] = None
        else:
            self._baseline[resolved] = None
        self._tracked_paths.add(resolved)

    # ─── Staging operations ───

    def stage_write(self, path: Path, content: str) -> None:
        """Stage a file write. Records baseline on first touch, then writes."""
        resolved = self._resolve(path)
        self._record_baseline(resolved)

        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(content, encoding="utf-8")

    def stage_edit(self, path: Path, old_text: str, new_text: str) -> None:
        """Stage a search-and-replace edit."""
        resolved = self._resolve(path)

        try:
            current = resolved.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError) as e:
            raise ValueError(f"Cannot read file for editing: {e}") from e

        new_content = current.replace(old_text, new_text, 1)
        if new_content == current:
            raise ValueError("old_text not found in file (no replacement made)")

        self.stage_write(path, new_content)

    def observe_path(self, path: Path) -> None:
        """Add a path to tracking. Used before console commands that may modify files."""
        self._record_baseline(self._resolve(path))

    # ─── Commit / Rollback ───

    def commit(self) -> CommitResult:
        """Commit all staged changes. Compare baseline vs current disk state."""
        diffs: list[FileDiff] = []
        all_paths = set(self._baseline.keys()) | self._tracked_paths

        for resolved in sorted(all_paths):
            original = self._baseline.get(resolved)

            if resolved.exists():
                try:
                    current = resolved.read_text(encoding="utf-8")
                except (UnicodeDecodeError, OSError):
                    continue
            else:
                current = None

            if original == current:
                continue  # no change

            # 产出清单统一使用绝对路径，便于跨目录查看与回滚
            abs_path = resolved
            if original is None and current is not None:
                action = "create"
                diff_text = self._make_diff(abs_path, "", current)
            elif original is not None and current is None:
                action = "delete"
                diff_text = self._make_diff(abs_path, original or "", "")
            else:
                action = "modify"
                diff_text = self._make_diff(abs_path, original or "", current or "")

            diffs.append(FileDiff(
                path=abs_path,
                action=action,
                diff_text=diff_text,
                new_content=current,
            ))

        combined = "\n".join(d.diff_text for d in diffs)
        summary = f"{len(diffs)} file(s) changed"
        if diffs:
            details = ", ".join(f"{d.action} {d.path}" for d in diffs[:5])
            if len(diffs) > 5:
                details += f", ... and {len(diffs) - 5} more"
            summary += f": {details}"

        return CommitResult(
            files_changed=len(diffs),
            diffs=diffs,
            combined_diff=combined,
            summary=summary,
        )

    def rollback(self) -> None:
        """Rollback all touched files to baseline state."""
        for resolved, original in self._baseline.items():
            try:
                if original is None:
                    resolved.unlink(missing_ok=True)
                else:
                    resolved.write_text(original, encoding="utf-8")
            except OSError as e:
                logger.warning("Failed to rollback %s: %s", resolved, e)

        # 仅清理 work_dir 内新建文件留下的空目录，避免触碰外部目录
        for path in self._tracked_paths:
            if path.exists() or not self._is_within_work_dir(path):
                continue
            parent = path.parent
            while parent != self._work_dir and self._is_within_work_dir(parent):
                try:
                    parent.rmdir()  # only removes if empty
                except OSError:
                    break
                parent = parent.parent

    def _is_within_work_dir(self, path: Path) -> bool:
        try:
            path.relative_to(self._work_dir)
            return True
        except ValueError:
            return False

    # ─── Helpers ───

    @staticmethod
    def _make_diff(path: Path, old: str, new: str) -> str:
        """Generate unified diff text."""
        old_lines = old.splitlines(keepends=True)
        new_lines = new.splitlines(keepends=True)
        diff = difflib.unified_diff(
            old_lines, new_lines,
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
        return "".join(diff)
