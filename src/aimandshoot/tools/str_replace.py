"""
tools/str_replace.py — Surgical single-occurrence string replacement in a file.

This is the primary edit tool. It:
  - Reads the file
  - Verifies old_str appears exactly once (fails if 0 or 2+ occurrences)
  - Snapshots the file before editing
  - Replaces old_str with new_str
  - Writes the result back

The exact-once constraint is intentional: ambiguous replacements are a
common source of bugs in automated edits. If old_str appears multiple
times, the model must use a more specific old_str that is unique.
"""

from __future__ import annotations

from .base import (
    ToolConfig,
    ToolResult,
    resolve,
    whitelist_check,
    take_snapshot,
)


def str_replace(
    path_str: str,
    old_str: str,
    new_str: str,
    config: ToolConfig,
) -> ToolResult:
    """
    Replace the first (and only) occurrence of old_str with new_str in a file.

    Args:
        path_str: Path to the file, relative to project root or absolute.
        old_str:  The exact string to find. Must appear exactly once.
        new_str:  The string to replace it with. May be empty (deletion).
        config:   Tool configuration.

    Returns:
        ToolResult with ok=True on success.
        ToolResult with ok=False if file not found, old_str not found,
        or old_str appears more than once.
    """
    path = resolve(config, path_str)

    # Path enforcement
    block_reason = whitelist_check(config, path)
    if block_reason:
        return ToolResult(ok=False, error=block_reason, blocked=True)

    # File must exist for str_replace
    if not path.exists():
        return ToolResult(
            ok=False,
            error=f"File not found: '{path_str}'. Use write_file to create new files.",
        )

    if path.is_dir():
        return ToolResult(ok=False, error=f"'{path_str}' is a directory.")

    # Read and normalize
    try:
        original = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        old_str = old_str.replace("\r\n", "\n")
        new_str = new_str.replace("\r\n", "\n")
    except OSError as e:
        return ToolResult(ok=False, error=f"Could not read '{path_str}': {e}")

    # Validate old_str is present
    if old_str not in original:
        return ToolResult(
            ok=False,
            error=(
                f"old_str not found in '{path_str}'.\n"
                "Tip: check for trailing whitespace, different line endings, "
                "or copy the exact text from a read_file call first."
            ),
        )

    # Validate old_str is unique
    count = original.count(old_str)
    if count > 1:
        return ToolResult(
            ok=False,
            error=(
                f"old_str appears {count} times in '{path_str}' — ambiguous replacement.\n"
                "Use a more specific old_str that includes surrounding context to make it unique."
            ),
        )

    # Sandbox — report, don't write
    if config.sandbox:
        return ToolResult(
            ok=True,
            output=f"[SANDBOX] Would replace 1 occurrence in '{path_str}'",
            metadata={"sandbox": True, "path": str(path)},
        )

    # Snapshot before edit
    take_snapshot(config, path)

    # Replace
    updated = original.replace(old_str, new_str, 1)

    try:
        path.write_text(updated, encoding="utf-8")
        return ToolResult(
            ok=True,
            output=f"Replaced 1 occurrence in '{path_str}'",
            metadata={"path": str(path), "chars_removed": len(old_str), "chars_added": len(new_str)},
        )
    except OSError as e:
        return ToolResult(ok=False, error=f"Could not write '{path_str}': {e}")