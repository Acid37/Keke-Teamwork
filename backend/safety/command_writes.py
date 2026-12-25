"""从 shell 命令中提取可静态确定的文件写入目标。

供 FileStagingArea 在命令执行前观测 baseline：只识别路径明确的写法
（重定向、tee、curl -o 等），保守跳过变量/命令替换/通配符与特殊设备，
宁可漏记也不误记。产出账本因此能覆盖 run_console 造成的文件变更。
"""

from __future__ import annotations

import shlex

_REDIRECT_TOKENS = frozenset({">", ">>", "1>", "2>", "&>", "1>>", "2>>", "&>>"})
_REDIRECT_PREFIXES = (">", "1>", "2>", "&>")
_SKIP_PATHS = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr", "-"})
_UNSAFE_CHARS = ("$", "`", "*", "?", "\n")


def extract_write_targets(command: str) -> list[str]:
    """返回命令中明确写出的文件路径（相对路径按 work_dir 解析）。"""
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return []

    targets: list[str] = []
    for i, tok in enumerate(tokens):
        if tok in _REDIRECT_TOKENS:
            if i + 1 < len(tokens):
                _add(targets, tokens[i + 1])
            continue

        # 粘连写法：>file、>>file、1>file
        matched = False
        for prefix in _REDIRECT_PREFIXES:
            if tok.startswith(prefix) and len(tok) > len(prefix):
                _add(targets, tok[len(prefix):])
                matched = True
                break
        if matched:
            continue

        # tee / tee -a <file>
        if tok == "tee":
            for nxt in tokens[i + 1:]:
                if nxt.startswith("-"):
                    continue
                _add(targets, nxt)
                break

        # curl -o <file> / --output <file> / --output=<file>
        if tok in ("-o", "--output") and i + 1 < len(tokens):
            _add(targets, tokens[i + 1])
        elif tok.startswith("--output="):
            _add(targets, tok.split("=", 1)[1])

    return list(dict.fromkeys(targets))


def _add(targets: list[str], raw: str) -> None:
    path = raw.strip().strip("'\"")
    if not path or path in _SKIP_PATHS or path.startswith("-"):
        return
    if any(ch in path for ch in _UNSAFE_CHARS):
        return
    targets.append(path)
