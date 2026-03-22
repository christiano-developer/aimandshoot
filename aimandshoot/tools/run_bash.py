"""
tools/run_bash.py — Execute a shell command in the project root.

Safety constraints:
  - Commands run with cwd=project_root, never outside it
  - Hard timeout (default 30s) kills runaway processes
  - Sandbox mode prints what would run without executing
  - stdout + stderr are both captured and returned
  - Non-zero exit codes set ok=False with the stderr as error

This tool is intentionally simple — it does not attempt to sandbox
arbitrary shell commands beyond the cwd and timeout constraints.
The human approval gate is the primary safety mechanism for bash calls.
"""

from __future__ import annotations

import subprocess

from .base import ToolConfig, ToolResult

DEFAULT_TIMEOUT = 30  # seconds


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
        ToolResult with ok=False and error=stderr if exit code != 0.
        ToolResult with ok=False if the command times out.
    """
    if not command or not command.strip():
        return ToolResult(ok=False, error="Empty command.")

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