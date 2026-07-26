"""
tools/read_file.py — Read the contents of a file.

Safety guards (added for production):
  - Path must be inside the project root (blocks ../../ traversal)
  - Secret files (.env, .pem, .key, etc.) are never readable by the model
  - Non-UTF-8 binary files return a clear error rather than crashing

Returns the file content as a string, or a blocked/error ToolResult.
"""

from __future__ import annotations

from pathlib import Path

from .base import ToolConfig, ToolResult, resolve, root_check


def read_file(path_str: str, config: ToolConfig) -> ToolResult:
    """
    Read and return the contents of a file.

    Args:
        path_str: Path to the file, relative to project root or absolute.
        config:   Tool configuration.

    Returns:
        ToolResult with ok=True and output=file_content on success.
        ToolResult with ok=False and blocked=True if the path is outside
        the project root or matches a secret file pattern.
        ToolResult with ok=False and error message if file not found or unreadable.
    """
    path = resolve(config, path_str)

    # Security: block path traversal and secret file reads
    block_reason = root_check(config, path)
    if block_reason:
        return ToolResult(ok=False, error=block_reason, blocked=True)

    if not path.exists():
        return ToolResult(
            ok=False,
            error=f"File not found: '{path_str}'",
        )

    if path.is_dir():
        return ToolResult(
            ok=False,
            error=f"'{path_str}' is a directory, not a file.",
        )

    try:
        content = path.read_text(encoding="utf-8")
        return ToolResult(
            ok=True,
            output=content,
            metadata={"path": str(path), "size_bytes": len(content.encode("utf-8"))},
        )
    except OSError as e:
        return ToolResult(ok=False, error=f"Could not read '{path_str}': {e}")
    except UnicodeDecodeError:
        return ToolResult(
            ok=False,
            error=f"'{path_str}' contains non-UTF-8 content and cannot be read as text.",
        )