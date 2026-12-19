"""
tools/run_bash.py — Execute a shell command in the project root, under policy.

**Deny by default.** A command runs only when every segment of it matches an
entry in `config.bash_allow`; anything else is refused and the refusal — which
names the allowed commands — goes back to the model, which corrects itself
mid-turn the same way a rejected `str_replace` does.

This exists because approval mode gates the *turn*, not the tool calls inside
it: by the time the human sees Approve/Reject, every command has already run.
A live run launched the user's browser (`open -a "Google Chrome"`) that way,
with manual approval set, and the old blocklist — 14 regexes aimed at disk
wipes and fork bombs — had no opinion about it.

Four layers, in order:
  1. Shell-construct rejection: `$(…)`, backticks, `&` backgrounding. Neither
     the allowlist nor the timeout can reason about them (a backgrounded
     process outlives the timeout — that is how the browser survived).
  2. The dangerous-pattern blocklist, kept as a backstop.
  3. The allowlist, applied per segment — `shell=True` means `npm test && cat
     .env` starts with an allowed prefix, so prefix-matching the whole string
     is decoration.
  4. The file guards: path-shaped tokens go through the same root/secret/
     blacklist checks the file tools use, so `cat .env.aas` and
     `echo > plans/master_plan.md` are refused even though `cat` and `echo`
     are allowlisted.

Also: commands run with cwd=project_root, a hard timeout kills runaway
processes, sandbox mode reports without executing, and stdout+stderr are
captured.

**And then the kernel.** The allowlist cannot bound what an allowed command
*does* — `npm test` runs whatever `package.json` says. So the command is also
executed under `tools/confinement.py` (seatbelt on macOS, bubblewrap on
Linux), which denies network and writes outside the project at the kernel
level. The two are complementary, not redundant: the
kernel judges capability, the allowlist judges intent. `rm -rf src/` uses no
forbidden capability and would still destroy the project; only the allowlist
stops that. Neither layer subsumes the other, so both stay.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

from .base import (
    ToolConfig,
    ToolResult,
    _matches_never_write,
    resolve,
)
from .confinement import NONE, detect_backend, wrap_command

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
    r"\bfind\b.*-(exec|execdir|ok|okdir)\b",       # find -exec runs anything
]

_COMPILED_DANGEROUS = [
    re.compile(p, re.IGNORECASE) for p in _DANGEROUS_PATTERNS
]

# ---------------------------------------------------------------------------
# Default allowlist — commands a build/test loop actually needs.
# Extend it per project with `bash_allow` in config.yaml.
# ---------------------------------------------------------------------------

DEFAULT_BASH_ALLOW: list[str] = [
    # test + build runners
    "npm test", "npm run", "pnpm test", "pnpm run", "yarn test", "yarn run",
    "pytest", "python -m pytest", "python -m unittest",
    "go test", "go build", "go vet",
    "cargo test", "cargo build", "cargo check",
    "make",
    "bundle exec rspec",
    # read-only inspection
    "git status", "git diff", "git log", "git rev-parse", "git branch",
    "ls", "cat", "head", "tail", "wc", "grep", "rg", "find", "tree",
    "pwd", "echo", "which", "stat", "file", "diff",
    "node --version", "npm --version", "python --version", "python3 --version",
]

# Constructs the allowlist cannot reason about, so they are refused outright.
_SHELL_CONSTRUCTS: list[tuple[str, str]] = [
    ("$(", "command substitution `$(…)`"),
    ("`", "command substitution with backticks"),
    ("${", "shell parameter expansion `${…}`"),
]

# Splits a command into the segments an allowlist has to check individually.
_SEGMENT_SPLIT = re.compile(r"\s*(?:\|\||&&|;|\||\n)\s*")

# A trailing `&` backgrounds the process, which then outlives the timeout —
# `open -a "Google Chrome" &` is precisely the failure this module exists for.
#
# A lone `&` only: not either half of `&&` (a chain the segment split already
# judges) and not the `&` of an fd duplication like `2>&1` or `<&0`. The first
# version matched the second `&` of every `&&` and the `&` of every `2>&1`, so
# `pytest 2>&1` and `npm run build && npm test` were refused as backgrounding.
# `&>` stays refused: under /bin/sh (dash) `cmd &> f` is `cmd &` then `> f`.
_BACKGROUNDING = re.compile(r"(?<![&<>])&(?!&)")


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


def _normalise(segment: str) -> str:
    """Collapse whitespace so `npm   test` matches the entry `npm test`."""
    return " ".join(segment.split())


def _segments(command: str) -> list[str]:
    """Split a command on the operators that chain separate commands.

    Every one of these starts a new command that the allowlist has to judge on
    its own merits: `npm test && cat .env.aas` passes any check that only
    looks at the start of the string.
    """
    return [s for s in (_normalise(p) for p in _SEGMENT_SPLIT.split(command)) if s]


def _allowed_by(segment: str, allow: list[str]) -> bool:
    """True when `segment` starts with an allowlist entry on a token boundary.

    The boundary matters: `npm test` must not admit `npm testament`, and `ls`
    must not admit `lsof`.
    """
    for entry in allow:
        entry = _normalise(entry)
        if not entry:
            continue
        if segment == entry or segment.startswith(entry + " "):
            return True
    return False


def _policy_check(command: str, config: ToolConfig) -> Optional[str]:
    """Judge a command against the session's shell policy.

    Returns None to allow, or the reason to refuse. The reason is written for
    the model: it says what was wrong and what it may use instead, so the turn
    can recover instead of failing.
    """
    allow = config.bash_allow
    if not allow:
        # An explicitly empty allowlist means "no shell at all", not
        # "anything goes" — the opposite convention to `whitelist`, and the
        # only safe reading of an empty deny-by-default policy.
        return (
            "Shell commands are disabled for this project "
            "(bash_allow is empty in config.yaml)."
        )

    for token, label in _SHELL_CONSTRUCTS:
        if token in command:
            return (
                f"Command refused — {label} is not permitted, because policy "
                f"cannot tell what it would run. Use a single plain command."
            )

    if _BACKGROUNDING.search(command):
        return (
            "Command refused — backgrounding with `&` is not permitted: the "
            "process would outlive the turn and its timeout."
        )

    for segment in _segments(command):
        if not _allowed_by(segment, allow):
            return (
                f"Command refused by policy — '{segment}' is not an allowed "
                f"command.\nAllowed: {', '.join(sorted(allow))}.\n"
                f"Add an entry to `bash_allow` in config.yaml to permit more."
            )
        guard = _path_guard(segment, config)
        if guard:
            return guard

    return None


def _path_guard(segment: str, config: ToolConfig) -> Optional[str]:
    """Apply the file tools' path rules to a command's arguments.

    `cat` and `echo` are ordinary build-loop commands and belong on the
    allowlist — but `cat .env.aas` printed a real API key, and
    `echo x > plans/master_plan.md` overwrote the plan store, both of which
    the file tools refuse. A guard that only covers four of the five tools is
    not a guard.
    """
    try:
        tokens = shlex.split(segment)
    except ValueError:
        # Unbalanced quotes — the shell would fail anyway, and an unparseable
        # command is one whose paths cannot be checked.
        return "Command refused — unbalanced quotes."

    for token in tokens:
        if token.startswith("-") or not _looks_like_path(token):
            continue
        target = resolve(config, token)
        if _matches_never_write(Path(token).name) or _matches_never_write(target.name):
            return (
                f"Command refused — '{token}' matches a secret file pattern. "
                "Secrets are never readable or writable by tools."
            )
        try:
            rel = str(target.relative_to(config.root.resolve()))
        except ValueError:
            return (
                f"Command refused — '{token}' resolves outside the project "
                "root. Commands may only touch files inside the project."
            )
        for blocked in config.blacklist:
            if rel.startswith(blocked.rstrip("/")):
                return (
                    f"Command refused — '{token}' is in the blacklist "
                    f"('{blocked}'): the plan store and agent logs are "
                    "read-only for tools."
                )
        for protected in config.protected:
            if rel.startswith(protected.rstrip("/")):
                return f"Command refused — '{token}' is a protected path."
    return None


def _looks_like_path(token: str) -> bool:
    """Whether a token is worth path-checking.

    Deliberately generous — a false positive costs one refused command with a
    clear reason, a false negative costs a leaked secret.
    """
    if token.startswith(("/", "./", "../", "~")):
        return True
    if "/" in token:
        return True
    return token.startswith(".") or "." in token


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
        ToolResult with ok=False if the command is refused by policy, is
        dangerous, times out, fails to launch, or exits with a non-zero code.
    """
    if not command or not command.strip():
        return ToolResult(ok=False, error="Empty command.")

    # Blocklist check — always applied, even in sandbox mode
    danger = _is_dangerous(command)
    if danger:
        return ToolResult(ok=False, error=danger, blocked=True)

    # Policy check — deny by default. Also applied in sandbox mode: a dry run
    # that reports "would run" for a command the policy forbids is a lie.
    refusal = _policy_check(command, config)
    if refusal:
        return ToolResult(ok=False, error=refusal, blocked=True)

    confinement = detect_backend()
    if config.bash_sandbox == "require" and not confinement.active:
        # Fail closed. "require" is the setting chosen by someone who does not
        # want commands running unconfined, so an unavailable backend must
        # stop the command, never quietly downgrade it.
        return ToolResult(
            ok=False,
            blocked=True,
            error=(
                "Command refused — `bash_sandbox: require` is set but no "
                f"confinement backend is available ({confinement.reason}). "
                "Set `bash_sandbox: auto` to run unconfined, at your risk."
            ),
        )

    # Dry run — report without executing. (`config.sandbox` is dry-run mode,
    # a different thing from confinement; see tools/confinement.py.)
    if config.sandbox:
        return ToolResult(
            ok=True,
            output=f"[SANDBOX] Would run: {command}",
            metadata={"sandbox": True, "command": command},
        )

    argv = None
    profile_path = None
    if config.bash_sandbox != "off":
        # Scratch file the backend needs (seatbelt profile / bwrap decoy),
        # deleted in the `finally` below.
        fd, name = tempfile.mkstemp(prefix="aimandshoot-")
        os.close(fd)
        profile_path = Path(name)
        argv = wrap_command(
            command,
            config.root,
            confinement,
            allow_network=config.bash_network,
            protected=config.protected,
            profile_path=profile_path,
        )

    # Recorded on every result so "was that command actually confined?" is
    # answerable from the audit log rather than assumed.
    confined = confinement.backend if argv else NONE

    try:
        proc = subprocess.run(
            argv if argv else command,
            shell=argv is None,
            cwd=str(config.root),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return ToolResult(
            ok=False,
            error=f"Command timed out after {timeout}s: {command}",
            metadata={"command": command, "timeout": timeout, "confined": confined},
        )
    except OSError as e:
        return ToolResult(ok=False, error=f"Failed to execute command: {e}")
    finally:
        if profile_path is not None:
            profile_path.unlink(missing_ok=True)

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
                "confined": confined,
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
            "confined": confined,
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