"""
claude_cli.py — the local `claude` CLI (`claude -p`) as a model API.

PROVIDER=claude-cli runs every model call through the Claude Code CLI on the
user's Claude plan sign-in, so aimandshoot can be exercised without API
credits. The CLI is used strictly as a *model*: its own tools, hooks, MCP
servers and CLAUDE.md discovery are all switched off, and it runs in an empty
directory. aimandshoot executes every tool itself, behind its own guards.

What keeps this on the plan rather than on paid API usage:
  - every ANTHROPIC_* variable and the CLAUDE_CODE_USE_* cloud switches are
    removed from the child's environment;
  - `claude auth status` must report a plan sign-in before the first call.
The login itself is never read, logged or stored — only the CLI touches it.

Flag choices, verified against CLI 2.1.358:
  --safe-mode   drops hooks, plugins, MCP and CLAUDE.md but keeps the sign-in.
                `--bare` looks like the better fit and is not: it never reads
                the plan login and fails with "Not logged in".
  --verbose     with --output-format json, returns every event instead of just
                the result.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from ..log import get_logger
from .router import (
    AuthError,
    ProviderUnavailableError,
    RouterConfig,
    RouterError,
    RouterResponse,
    calculate_cost,
)

log = get_logger(__name__)

PROVIDER = "claude-cli"

#: `authMethod` values that bill the plan. Anything else (api_key,
#: api_key_helper, a cloud provider…) is refused: an allowlist fails closed.
_PLAN_AUTH_METHODS = {"claude.ai", "oauth_token"}

_SIGN_IN_HINT = "Run `claude auth login` and sign in with your Claude plan."

_DEFAULT_SYSTEM_PROMPT = (
    "You are the language model behind an API call made by a coding agent. "
    "Do exactly what the user message asks and output only the response format "
    "it specifies, with no preamble. You cannot run tools or see any files "
    "beyond what the message contains."
)


@dataclass
class CLIResult:
    """The parts of one `claude -p` run the router needs."""

    text: str
    input_tokens: int
    output_tokens: int
    cache_write_tokens: int
    cache_read_tokens: int
    cost: float  # list-price estimate; nothing is billed on a plan
    stop_reason: str


# ---------------------------------------------------------------------------
# Child process environment
# ---------------------------------------------------------------------------


def child_env() -> dict[str, str]:
    """The environment for the CLI, minus everything that leaves the plan.

    ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN would silently switch the CLI to
    paid API usage, and `_load_credentials` may well have put one in our own
    environment. The remaining ANTHROPIC_* variables redirect the endpoint or
    the model, and CLAUDE_CODE_USE_* routes to a cloud account.
    """
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_"))
    }


def neutral_cwd() -> Path:
    """An empty directory of our own, so no project context reaches the CLI.

    One stable path rather than a temp dir per call: the CLI may keep
    per-directory state, and /tmp is writable by others on shared machines.
    """
    path = Path.home() / ".config" / "aimandshoot" / "claude-cli"
    path.mkdir(parents=True, exist_ok=True)
    return path


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class ClaudeCLIClient:
    """Runs `claude -p` once per model call."""

    # Sign-in checks that passed, by binary path — once per process is enough.
    _signed_in: ClassVar[set[str]] = set()

    def __init__(self) -> None:
        binary = shutil.which("claude")
        if not binary:
            raise ProviderUnavailableError(
                "PROVIDER=claude-cli needs the `claude` command, which is not on "
                "your PATH. Install Claude Code (https://claude.com/claude-code), "
                "then run `claude auth login`."
            )
        self.binary = binary

    # -- public ---------------------------------------------------------

    def call(
        self, prompt: str, model: str, config: RouterConfig
    ) -> RouterResponse:
        """Single-shot text completion (the router's call_model path)."""
        result = self._run(prompt, model, config)
        return to_response(result, model)

    # -- sign-in --------------------------------------------------------

    def ensure_signed_in(self) -> None:
        """Refuse to start unless the CLI is signed in to a Claude plan."""
        if self.binary in self._signed_in:
            return
        try:
            proc = subprocess.run(
                [self.binary, "auth", "status"],
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                env=child_env(),
                cwd=neutral_cwd(),
                timeout=30,
            )
            status = json.loads(proc.stdout)
        except (OSError, subprocess.TimeoutExpired, ValueError) as e:
            raise ProviderUnavailableError(
                "Could not read `claude auth status`. Update Claude Code "
                f"(`claude update`) and try again. ({type(e).__name__})"
            ) from e

        # Never log `status`: it carries the account's email and organisation.
        if not isinstance(status, dict) or not status.get("loggedIn"):
            raise AuthError(f"The claude CLI is not signed in. {_SIGN_IN_HINT}")
        method = status.get("authMethod")
        if (
            status.get("apiProvider") != "firstParty"
            or method not in _PLAN_AUTH_METHODS
        ):
            raise AuthError(
                f"The claude CLI is signed in with '{method}', which is billed "
                "as API usage. PROVIDER=claude-cli only runs on a Claude plan. "
                f"{_SIGN_IN_HINT}"
            )
        self._signed_in.add(self.binary)

    # -- one process ----------------------------------------------------

    def _run(self, prompt: str, model: str, config: RouterConfig) -> CLIResult:
        self.ensure_signed_in()
        argv = [
            self.binary,
            "-p",
            "--safe-mode",
            "--strict-mcp-config",
            "--output-format", "json",
            "--verbose",
            "--tools", "",
            "--no-session-persistence",
            "--model", model,
            "--effort", config.effort or "high",
            "--system-prompt", config.system_prompt or _DEFAULT_SYSTEM_PROMPT,
        ]  # fmt: skip
        try:
            proc = subprocess.run(
                argv,
                check=False,
                input=prompt,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=child_env(),
                cwd=neutral_cwd(),
                timeout=config.cli_timeout,
            )
        except subprocess.TimeoutExpired as e:
            raise RouterError(
                f"`claude -p` gave no answer within {config.cli_timeout:.0f}s."
            ) from e
        return self._parse(proc.stdout, proc.stderr, proc.returncode, model)

    def _parse(
        self, stdout: str, stderr: str, returncode: int, model: str
    ) -> CLIResult:
        event = _result_event(stdout)
        if event is None:
            detail = (stderr.strip() or stdout.strip() or "no output")[-400:]
            raise RouterError(
                f"`claude -p` exited with code {returncode} and no result: {detail}"
            )
        if event.get("is_error"):
            raise self._error(event)

        usage = event.get("usage") or {}
        tokens = (
            _int(usage.get("input_tokens")),
            _int(usage.get("output_tokens")),
            _int(usage.get("cache_creation_input_tokens")),
            _int(usage.get("cache_read_input_tokens")),
        )
        cost = event.get("total_cost_usd")
        return CLIResult(
            text=str(event.get("result") or ""),
            input_tokens=tokens[0],
            output_tokens=tokens[1],
            cache_write_tokens=tokens[2],
            cache_read_tokens=tokens[3],
            # The CLI prices its own calls at list rates; ours is the fallback.
            cost=float(cost) if cost is not None else calculate_cost(model, *tokens),
            stop_reason=str(event.get("stop_reason") or "unknown"),
        )

    def _error(self, event: dict) -> RouterError:
        """Turn an is_error result into the exception the engine acts on."""
        message = str(event.get("result") or event.get("subtype") or "unknown error")
        status = event.get("api_error_status")
        if event.get("api_error") == "no_credential" or status in (401, 403):
            self._signed_in.discard(self.binary)
            return AuthError(f"claude CLI: {message}  {_SIGN_IN_HINT}")
        return RouterError(f"claude CLI error ({status or 'no status'}): {message}")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def to_response(result: CLIResult, model: str, retries: int = 0) -> RouterResponse:
    return RouterResponse(
        text=result.text,
        model=model,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        cost=result.cost,
        retries=retries,
        stop_reason=result.stop_reason,
        provider=PROVIDER,
        cache_write_tokens=result.cache_write_tokens,
        cache_read_tokens=result.cache_read_tokens,
        cost_is_estimate=True,
    )


def _result_event(stdout: str) -> dict | None:
    """The `result` event from the CLI's JSON, or None if there isn't one."""
    try:
        data = json.loads(stdout)
    except ValueError:
        return None
    events = data if isinstance(data, list) else [data]
    for event in reversed(events):
        if isinstance(event, dict) and event.get("type") == "result":
            return event
    return None


def _int(value) -> int:
    return value if isinstance(value, int) else 0
