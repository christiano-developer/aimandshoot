"""
tools/write_file.py — Write content to a file (full overwrite).

Enforces:
  - Whitelist / blacklist path check
  - File size limit
  - Snapshot before overwriting an existing file
  - Sandbox mode (dry run, no disk write)

This tool is for creating NEW files. For editing existing files,
str_replace should be used instead — it is more surgical and safer.
"""

from __future__ import annotations

from pathlib import Path

from .base import (
    ToolConfig,
    ToolResult,
    resolve,
    whitelist_check,
    size_check,
    take_snapshot,
)


def write_file(path_str: str, content: str, config: ToolConfig) -> ToolResult:
    """
    Write content to a file, creating it and any parent directories if needed.

    Args:
        path_str: Destination path, relative to project root or absolute.
        content:  Full file content to write (UTF-8 string).
        config:   Tool configuration (whitelist, sandbox, snapshot_fn, etc.)

    Returns:
        ToolResult with ok=True on success.
        ToolResult with ok=False and error/blocked fields on failure.
    """
    path = resolve(config, path_str)

    # Whitelist / blacklist enforcement
    block_reason = whitelist_check(config, path)
    if block_reason:
        return ToolResult(ok=False, error=block_reason, blocked=True)

    # Size enforcement
    size_reason = size_check(config, content)
    if size_reason:
        return ToolResult(ok=False, error=size_reason, blocked=True)

    # Sandbox mode — report what would happen, touch nothing
    if config.sandbox:
        action = "overwrite" if path.exists() else "create"
        return ToolResult(
            ok=True,
            output=f"[SANDBOX] Would {action} '{path_str}' ({len(content.encode())} bytes)",
            metadata={"sandbox": True, "path": str(path)},
        )

    # Snapshot existing file before overwrite
    file_existed = path.exists()
    if file_existed:
        take_snapshot(config, path)

    # Write
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        action = "overwrote" if file_existed else "created"
        return ToolResult(
            ok=True,
            output=f"'{path_str}' {action} ({len(content.encode())} bytes)",
            metadata={"path": str(path), "action": action},
        )
    except OSError as e:
        return ToolResult(ok=False, error=f"Could not write '{path_str}': {e}")