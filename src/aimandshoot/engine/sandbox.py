"""
sandbox.py — Sandbox interception and Ctrl+C interrupt handling.
"""

from __future__ import annotations

import signal
import sys
import threading
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Callable, Optional

from ..ui.dashboard import read_single_key
from ..tools.base import ToolConfig, ToolResult


class InterruptChoice(Enum):
    CONTINUE = auto()
    ABORT_KEEP = auto()
    ABORT_ROLLBACK = auto()
    PAUSE = auto()


@dataclass
class InterruptResult:
    choice: InterruptChoice


@dataclass
class SandboxEvent:
    tool: str
    path: str
    action: str
    would_succeed: bool = True


@dataclass
class SandboxSession:
    events: list[SandboxEvent] = field(default_factory=list)

    def record(self, tool: str, path: str, action: str) -> None:
        self.events.append(SandboxEvent(tool=tool, path=path, action=action))

    def summary(self) -> str:
        if not self.events:
            return "No tool calls intercepted."
        lines = [f"Sandbox intercepted {len(self.events)} tool call(s):"]
        for i, e in enumerate(self.events, 1):
            status = "✓" if e.would_succeed else "✗"
            lines.append(f"  {i:>2}. [{status}] {e.tool:<14} {e.path}")
            lines.append(f"       → {e.action}")
        return "\n".join(lines)

    @property
    def write_count(self) -> int:
        return sum(1 for e in self.events if e.tool in ("write_file", "str_replace"))

    @property
    def bash_count(self) -> int:
        return sum(1 for e in self.events if e.tool == "run_bash")


def make_sandbox_config(
    root, turn: int = 0, session: Optional[SandboxSession] = None
) -> ToolConfig:
    snapshot_fn = None
    if session is not None:

        def _record_snapshot(t: int, p) -> None:
            session.record("snapshot", str(p), f"Would snapshot {p}")

        snapshot_fn = _record_snapshot
    return ToolConfig(root=root, sandbox=True, snapshot_fn=snapshot_fn, turn=turn)


# ---------------------------------------------------------------------------
# Interrupt handler
# ---------------------------------------------------------------------------

_interrupt_pending: bool = False
_original_sigint: Optional[object] = None


def install_interrupt_handler() -> None:
    global _interrupt_pending, _original_sigint
    _interrupt_pending = False
    # Signal handlers can only be installed from the main thread
    if threading.current_thread() is not threading.main_thread():
        return
    _original_sigint = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, _sigint_handler)


def remove_interrupt_handler() -> None:
    global _original_sigint
    # Signal handlers can only be removed from the main thread
    if threading.current_thread() is not threading.main_thread():
        return
    if _original_sigint is not None:
        signal.signal(signal.SIGINT, _original_sigint)
        _original_sigint = None


def is_interrupt_pending() -> bool:
    return _interrupt_pending


def clear_interrupt() -> None:
    global _interrupt_pending
    _interrupt_pending = False


def handle_interrupt(
    files_written_this_turn: Optional[list] = None,
    prompt_fn: Optional[Callable] = None,
) -> InterruptResult:
    clear_interrupt()
    _print_interrupt_header(files_written_this_turn or [])
    _input = prompt_fn if prompt_fn is not None else input
    return _collect_interrupt_choice(_input)


_INTERRUPT_MENU = "\n[c] Continue    [a] Abort+keep    [r] Abort+rollback    [p] Pause"

_KEY_MAP = {
    "c": InterruptChoice.CONTINUE,
    "a": InterruptChoice.ABORT_KEEP,
    "r": InterruptChoice.ABORT_ROLLBACK,
    "p": InterruptChoice.PAUSE,
}


def _sigint_handler(signum, frame) -> None:
    global _interrupt_pending
    _interrupt_pending = True
    print("\n\n⚡ Interrupt received — finishing current tool call...", file=sys.stderr)


def _print_interrupt_header(files_written: list) -> None:
    print("\n── Interrupt ───────────────────────────────────────────────")
    if files_written:
        print(f"  {len(files_written)} file(s) written so far this turn:")
        for f in files_written:
            print(f"    {f}")
    else:
        print("  No files written yet this turn.")
    print(_INTERRUPT_MENU)


def _collect_interrupt_choice(input_fn: Callable) -> InterruptResult:
    while True:
        try:
            raw = input_fn("\n> ") if input_fn is not None else read_single_key("\n> ")
        except (EOFError, KeyboardInterrupt):
            return InterruptResult(choice=InterruptChoice.PAUSE)
        if raw not in _KEY_MAP:
            print(f"Unknown option '{raw}'. Choose c/a/r/p.")
            continue
        return InterruptResult(choice=_KEY_MAP[raw])