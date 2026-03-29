"""
tools/run_bash.py — Execute a shell command in the project root.

Safety constraints:
  - Commands run with cwd=project_root, never outside it
  - Hard timeout (default 30s) kills runaway processes
  - Sandbox mode prints what would run without executing
  - Dangerous destructive commands are unconditionally blocked
  - stdout + stderr are both captured and returned
  - Non-zero exit codes set ok=False

The DANGEROUS_PATTERNS blocklist prevents the most common classes of
catastrophic commands (disk wipe, fork bombs, piped arbitrary execution).
This is a defence-in-depth measure — the human approval gate remains the
primary safety mechanism, especially in manual approval mode.
"""

from __future__ import annotations

import re
import subprocess

from .base import ToolConfig, ToolResult

DEFAULT_TIMEOUT = 30  # seconds

# ---------------------------------------------------------------------------
# Dangerous command blocklist — unconditionally rejected before execution.
# Patterns are matched against the full command string (case-insensitive).
# ---------------------------------------------------------------------------

_DANGEROUS_PATTERNS: list[str] = [
    r"rm\s+(-[^\s]*f[^\s]*|-[^\s]*r[^\s]*)\s+/",  # rm -rf /, rm -fr /, etc.
    r"rm\s+--no-preserve-root",                     # rm --no-preserve-root /
    r":\s*\(\)\s*\{",                               # fork bomb :(){:|:&};:
    r"\|\s*&\s*:",                                  # fork bomb pipe variant
    r"dd\s+if=",                                    # dd overwriting raw device
    r"mkfs\.",                                      # format filesystem
    r">\s*/dev/[sh]d",                              # wipe raw disk via redirect
    r"chmod\s+(-R\s+)?[0-7]*7\s+/",               # chmod 777 /
    r"curl\s+.*\|\s*(ba)?sh",                      # curl | bash
    r"wget\s+.*\|\s*(ba)?sh",                      # wget | bash
    r"python\d*\s+-c\s+.*exec\s*\(",              # python -c "exec(...)"
    r"eval\s+\$\(",                                # eval $(...)
    r"shred\s+",                                   # shred — irreversible wipe
    r">\s*/etc/",                                  # redirect into /etc/
]

_COMPILED_DANGEROUS = [
    re.compile(p, re.IGNORECASE) for p in _DANGEROUS_PATTERNS
]


def _is_dangerous(command: str) -> str | None:
    """
    Return a description string if the command matches a dangerous pattern,
    or None if the command looks safe to run.
    """
    for pattern in _COMPILED_DANGEROUS:
        if pattern.search(command):
            return (
                f"Command blocked — matches dangerous pattern '{pattern.pattern}'. "
                "If this command is intentional, run it manually."
            )
    return None


def run_bash(
    command: str,
    config: ToolConfig,
    timeout: int = DEFAULT_TIMEOUT,
) -> ToolResult:
    """
    Run a shell command in the project root directory.

    Args:
        command: The shell command string to execute.
        config:  Tool configuration. sandbox=True skips execution.
        timeout: Maximum seconds to wait before killing the process.

    Returns:
        ToolResult with ok=True and output=stdout+stderr on success (exit 0).
        ToolResult with ok=False if the command is dangerous, times out,
        fails to launch, or exits with a non-zero code.
    """
    if not command or not command.strip():
        return ToolResult(ok=False, error="Empty command.")

    # Blocklist check — always applied, even in sandbox mode
    danger = _is_dangerous(command)
    if danger:
        return ToolResult(ok=False, error=danger, blocked=True)

    # Sandbox — report without executing
    if config.sandbox:
        return ToolResult(
            ok=True,
            output=f"[SANDBOX] Would run: {command}",
            metadata={"sandbox": True, "command": command},
        )

    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=str(config.root),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return ToolResult(
            ok=False,
            error=f"Command timed out after {timeout}s: {command}",
            metadata={"command": command, "timeout": timeout},
        )
    except OSError as e:
        return ToolResult(ok=False, error=f"Failed to execute command: {e}")

    combined_output = _combine(proc.stdout, proc.stderr)

    if proc.returncode != 0:
        return ToolResult(
            ok=False,
            output=proc.stdout,
            error=proc.stderr or f"Command exited with code {proc.returncode}",
            metadata={
                "command": command,
                "exit_code": proc.returncode,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
            },
        )

    return ToolResult(
        ok=True,
        output=combined_output,
        metadata={
            "command": command,
            "exit_code": 0,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        },
    )


def _combine(stdout: str, stderr: str) -> str:
    """Combine stdout and stderr into a single output string."""
    parts = []
    if stdout and stdout.strip():
        parts.append(stdout)
    if stderr and stderr.strip():
        parts.append(stderr)
    return "\n".join(parts)