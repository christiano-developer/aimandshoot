"""
tools/base.py — Shared types and enforcement logic used by all five tools.

Every tool call goes through whitelist_check() before touching disk.
Every write call goes through size_check() before writing.
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Default limits
# ---------------------------------------------------------------------------

MAX_FILE_BYTES = 1_000_000  # 1 MB — writes above this require confirmation
DEFAULT_WHITELIST: list[str] = []  # empty = all paths allowed (set per project)
DEFAULT_BLACKLIST = [
    "plans/",
    ".aimandshoot/",
    # Agent-maintained development logs — state, not model-writable output.
    "AGENTS.md",
    "AI_LOG.md",
    ".env",
    ".env.",  # matches .env.local, .env.production, etc.
]

# ---------------------------------------------------------------------------
# Secret file patterns — NEVER written by Sonnet, unconditional
# ---------------------------------------------------------------------------

NEVER_WRITE_PATTERNS: list[str] = [
    ".env",
    ".env.local",
    ".env.production",
    ".env.development",
    ".env.test",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa",
    "id_ed25519",
    "*.secret",
    ".netrc",
    ".npmrc",
    "*.keystore",
]


def _matches_never_write(filename: str) -> bool:
    """
    Return True if filename matches any NEVER_WRITE_PATTERNS entry.
    Also catches any file whose name starts with '.env' (belt-and-suspenders).
    """
    if filename.startswith(".env"):
        return True
    return any(fnmatch.fnmatch(filename, pat) for pat in NEVER_WRITE_PATTERNS)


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
    protected:     User-defined paths (set at init time) that are never written.
                   Stored in session.json and loaded at runtime.
    max_file_bytes: Maximum file size for writes without confirmation.
    sandbox:       If True, no filesystem changes are made — dry run only.
    snapshot_fn:   Callable(turn, path) -> None, called before every write.
                   Injected by the orchestrator. No-op if None.
    turn:          Current turn number, used for snapshot naming.
    bash_allow:    Shell commands the builder may run. Deny by default, so
                   unlike `whitelist` an explicitly empty list means "no
                   shell at all", not "anything goes". None (the default)
                   means "unspecified" and takes DEFAULT_BASH_ALLOW.
    bash_sandbox:  Kernel confinement for shell commands (tools/confinement.py):
                   "auto" confines when a backend exists, "require" fails
                   closed without one, "off" runs unconfined. NOTE this is a
                   different thing from `sandbox` above, which is dry-run mode.
    bash_network:  Whether confined commands may reach the network. False by
                   default — exfiltration is the failure that matters most,
                   and denying it is what makes broad read access tolerable.
    """

    root: Path
    whitelist: list[str] = field(default_factory=list)
    blacklist: list[str] = field(default_factory=lambda: list(DEFAULT_BLACKLIST))
    protected: list[str] = field(default_factory=list)
    max_file_bytes: int = MAX_FILE_BYTES
    sandbox: bool = False
    snapshot_fn: Optional[object] = None  # callable(turn: int, path: Path) -> None
    turn: int = 0
    bash_allow: Optional[list[str]] = None
    bash_sandbox: str = "auto"  # auto | require | off
    bash_network: bool = False

    def __post_init__(self) -> None:
        # A ToolConfig built without an explicit policy (tests, ad-hoc callers)
        # gets the default allowlist rather than a shell that can do anything.
        # `[]` is left alone — that is a deliberate "no shell".
        if self.bash_allow is None:
            from .run_bash import DEFAULT_BASH_ALLOW

            self.bash_allow = list(DEFAULT_BASH_ALLOW)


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

    Check order:
      1. NEVER_WRITE patterns  — unconditional, no user flag can override
      2. Protected paths       — user-defined at init time
      3. Blacklist             — built-in + .env variants
      4. Whitelist             — only enforced when non-empty
    """
    # Resolve to relative string for matching
    try:
        rel = str(path.relative_to(config.root.resolve()))
    except ValueError:
        return f"Path '{path}' is outside the project root — write blocked."

    # 1. NEVER_WRITE — unconditional secret file guard
    if _matches_never_write(path.name):
        return (
            f"Path '{rel}' matches a secret file pattern — write permanently blocked."
        )

    # 2. Protected paths — user-defined at init time
    for p in config.protected:
        if rel.startswith(p.rstrip("/")):
            return f"Path '{rel}' is protected — write blocked."

    # 3. Blacklist — always enforced
    for blocked in config.blacklist:
        if rel.startswith(blocked.rstrip("/")):
            return (
                f"Path '{rel}' is in the blacklist ('{blocked}') — "
                "plan store and metadata are read-only for tools."
            )

    # 4. Whitelist — only if non-empty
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


def root_check(config: ToolConfig, path: Path) -> Optional[str]:
    """
    Check that path is inside the project root and is not a secret file.

    Used by read-only tools (read_file) that don't need the full
    whitelist/blacklist write enforcement but must still prevent:
      1. Directory traversal (../../etc/passwd)
      2. Reading secret files (.env, .pem, .key, etc.)

    Returns None if the path is safe to read.
    Returns an error string if the read should be blocked.
    """
    # Containment check — path must be inside the project root
    try:
        path.relative_to(config.root.resolve())
    except ValueError:
        return (
            f"Path '{path}' is outside the project root — read blocked."
        )

    # Secret file guard — match on filename only
    if _matches_never_write(path.name):
        return (
            f"'{path.name}' matches a secret file pattern — read blocked."
        )

    return None


def take_snapshot(config: ToolConfig, path: Path) -> None:
    """
    Call the injected snapshot function if one is configured.
    Silent no-op if snapshot_fn is None or the file doesn't exist.
    """
    if config.snapshot_fn is not None and path.exists():
        config.snapshot_fn(config.turn, path)
