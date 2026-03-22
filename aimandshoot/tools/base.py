"""
tools/base.py — Shared types and enforcement logic used by all five tools.

Every tool call goes through whitelist_check() before touching disk.
Every write call goes through size_check() before writing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


# ---------------------------------------------------------------------------
# Default limits
# ---------------------------------------------------------------------------

MAX_FILE_BYTES = 1_000_000          # 1 MB — writes above this require confirmation
DEFAULT_WHITELIST: list[str] = []   # empty = all paths allowed (set per project)
DEFAULT_BLACKLIST = [
    "plans/",
    ".aimandshoot/",
]


# ---------------------------------------------------------------------------
# Result type returned by every tool
# ---------------------------------------------------------------------------

@dataclass
class ToolResult:
    """
    The result of one tool call.

    ok:       True if the tool succeeded.
    output:   The text output of the tool (file content, command stdout, etc.)
    error:    Error message if ok is False, else None.
    blocked:  True if the call was blocked by whitelist or size enforcement.
    metadata: Extra data the orchestrator may need (e.g. snapshot path, exit code).
    """
    ok: bool
    output: str = ""
    error: Optional[str] = None
    blocked: bool = False
    metadata: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# ToolConfig — passed into every tool call
# ---------------------------------------------------------------------------

@dataclass
class ToolConfig:
    """
    Configuration that controls tool behaviour for a session.

    root:          Project root directory. All relative paths resolve here.
    whitelist:     Directories Sonnet is allowed to write to.
                   Empty list means no restriction (useful for tests).
    blacklist:     Directories Sonnet can never write to, regardless of whitelist.
    max_file_bytes: Maximum file size for writes without confirmation.
    sandbox:       If True, no filesystem changes are made — dry run only.
    snapshot_fn:   Callable(turn, path) -> None, called before every write.
                   Injected by the orchestrator. No-op if None.
    turn:          Current turn number, used for snapshot naming.
    """
    root: Path
    whitelist: list[str] = field(default_factory=list)
    blacklist: list[str] = field(default_factory=lambda: list(DEFAULT_BLACKLIST))
    max_file_bytes: int = MAX_FILE_BYTES
    sandbox: bool = False
    snapshot_fn: Optional[object] = None   # callable(turn: int, path: Path) -> None
    turn: int = 0


# ---------------------------------------------------------------------------
# Enforcement
# ---------------------------------------------------------------------------

def resolve(config: ToolConfig, path_str: str) -> Path:
    """
    Resolve a path string relative to the project root.
    Always returns an absolute path. Never escapes the project root.
    """
    p = Path(path_str)
    if not p.is_absolute():
        p = config.root / p
    p = p.resolve()
    return p


def whitelist_check(config: ToolConfig, path: Path) -> Optional[str]:
    """
    Check whether path is allowed for writing.

    Returns None if the path is allowed.
    Returns an error string if the path is blocked.

    Blacklist is checked first (always enforced).
    Whitelist is checked second (empty whitelist = allow all).
    """
    # Resolve to relative string for matching
    try:
        rel = str(path.relative_to(config.root.resolve()))
    except ValueError:
        return f"Path '{path}' is outside the project root — write blocked."

    # Blacklist check — always enforced
    for blocked in config.blacklist:
        if rel.startswith(blocked.rstrip("/")):
            return (
                f"Path '{rel}' is in the blacklist ('{blocked}') — "
                "plan store and metadata are read-only for tools."
            )

    # Whitelist check — only if whitelist is non-empty
    if config.whitelist:
        allowed = any(rel.startswith(w.rstrip("/")) for w in config.whitelist)
        if not allowed:
            return (
                f"Path '{rel}' is not in the whitelist {config.whitelist} — "
                "write blocked."
            )

    return None


def size_check(config: ToolConfig, content: str) -> Optional[str]:
    """
    Check whether the content size exceeds the configured maximum.
    Returns None if within limit, error string if over.
    """
    size = len(content.encode("utf-8"))
    if size > config.max_file_bytes:
        return (
            f"Content is {size:,} bytes, which exceeds the "
            f"{config.max_file_bytes:,}-byte limit. "
            "Confirm explicitly to proceed."
        )
    return None


def take_snapshot(config: ToolConfig, path: Path) -> None:
    """
    Call the injected snapshot function if one is configured.
    Silent no-op if snapshot_fn is None or the file doesn't exist.
    """
    if config.snapshot_fn is not None and path.exists():
        config.snapshot_fn(config.turn, path)