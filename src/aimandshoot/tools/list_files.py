"""
tools/list_files.py — List files and directories under a path.

Returns a formatted directory tree as a string.
Read-only — no whitelist check needed.
"""

from __future__ import annotations

from pathlib import Path

from .base import ToolConfig, ToolResult, resolve, _matches_never_write

# Directories always excluded from listings
_ALWAYS_EXCLUDE = {".venv", "__pycache__", ".git", "node_modules", ".mypy_cache"}


def list_files(
    path_str: str,
    config: ToolConfig,
    max_depth: int = 3,
    show_hidden: bool = False,
) -> ToolResult:
    """
    List files and directories under path_str as a formatted tree.

    Args:
        path_str:    Directory to list, relative to project root or absolute.
                     Defaults to project root if empty or '.'.
        config:      Tool configuration.
        max_depth:   How many levels deep to recurse (default 3).
        show_hidden: Whether to include dotfiles/dotdirs (default False).

    Returns:
        ToolResult with ok=True and output=tree_string on success.
    """
    target = resolve(config, path_str) if path_str and path_str != "." else config.root

    if not target.exists():
        return ToolResult(ok=False, error=f"Path not found: '{path_str}'")

    if not target.is_dir():
        return ToolResult(ok=False, error=f"'{path_str}' is a file, not a directory.")

    lines: list[str] = [str(target.relative_to(config.root)) + "/"]
    _walk(target, config.root, lines, prefix="", depth=0, max_depth=max_depth, show_hidden=show_hidden)

    if len(lines) == 1:
        lines.append("  (empty)")

    return ToolResult(
        ok=True,
        output="\n".join(lines),
        metadata={"path": str(target), "entries": len(lines) - 1},
    )


def _walk(
    directory: Path,
    root: Path,
    lines: list[str],
    prefix: str,
    depth: int,
    max_depth: int,
    show_hidden: bool,
) -> None:
    if depth >= max_depth:
        return

    try:
        entries = sorted(directory.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
    except PermissionError:
        lines.append(prefix + "  [permission denied]")
        return

    # Filter hidden and always-excluded entries
    visible = [
        e for e in entries
        if (show_hidden or not e.name.startswith("."))
        and e.name not in _ALWAYS_EXCLUDE
    ]

    for i, entry in enumerate(visible):
        if entry.is_file() and _matches_never_write(entry.name):
            continue

        is_last = i == len(visible) - 1
        connector = "└── " if is_last else "├── "
        suffix = "/" if entry.is_dir() else ""
        lines.append(prefix + connector + entry.name + suffix)

        if entry.is_dir():
            extension = "    " if is_last else "│   "
            _walk(entry, root, lines, prefix + extension, depth + 1, max_depth, show_hidden)