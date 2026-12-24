"""
dashboard.py — Adapter layer between the orchestrator and the Textual TUI.

The Dashboard class keeps the same API the orchestrator uses.
start() and stop() are no-ops — the Textual app runs continuously.
All update_* methods push rendered markup to the TUI panels.
"""

from __future__ import annotations

import copy
import re
import sys
import threading
from dataclasses import dataclass, field
from typing import Optional

from ..state.audit import format_cost

# Severity tags a caller may lead with; anything else renders dim.
_SEVERITY_RE = re.compile(r"\[(?:bold\s+)?(?:red|yellow|green)\]")


@dataclass
class DashboardState:
    turn: int = 0
    model: str = "—"
    operation: str = "idle"
    input_tokens: int = 0
    output_tokens: int = 0
    turn_cost: float = 0.0
    session_cost: float = 0.0
    cost_estimated: bool = False  # plan usage: shown as ≈$, never charged
    budget_limit: float = 10.0
    opus_call_count: int = 0
    retry_count: int = 0
    phases: list = field(default_factory=list)
    active_phase: Optional[int] = None
    active_task: Optional[str] = None
    status: str = "idle"


class Dashboard:
    def __init__(self, budget_limit: float = 10.0, enabled: bool = True) -> None:
        self.enabled = enabled
        self.state = DashboardState(budget_limit=budget_limit)
        self._lock = threading.Lock()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    def update_status(
        self,
        turn=None,
        model=None,
        operation=None,
        input_tokens=None,
        output_tokens=None,
        turn_cost=None,
        session_cost=None,
        opus_call_count=None,
        retry_count=None,
        status=None,
        cost_estimated=None,
    ):
        with self._lock:
            if turn is not None:
                self.state.turn = turn
            if model is not None:
                self.state.model = model
            if operation is not None:
                self.state.operation = operation
            if input_tokens is not None:
                self.state.input_tokens = input_tokens
            if output_tokens is not None:
                self.state.output_tokens = output_tokens
            if turn_cost is not None:
                self.state.turn_cost = turn_cost
            if session_cost is not None:
                self.state.session_cost = session_cost
            if opus_call_count is not None:
                self.state.opus_call_count = opus_call_count
            if retry_count is not None:
                self.state.retry_count = retry_count
            if status is not None:
                self.state.status = status
            if cost_estimated is not None:
                self.state.cost_estimated = cost_estimated
        self._push_status()

    def update_plan(self, phases=None, active_phase=None, active_task=None):
        with self._lock:
            if phases is not None:
                self.state.phases = phases
            if active_phase is not None:
                self.state.active_phase = active_phase
            if active_task is not None:
                self.state.active_task = active_task
        self._push_plan()

    def update_cost(self, session_cost: float, turn_cost: float = 0.0):
        self.update_status(session_cost=session_cost, turn_cost=turn_cost)

    def print(self, message: str):
        plain = re.sub(r"\[/?[^\]]+\]", "", message).strip()
        # Keep the caller's severity colour instead of dimming everything —
        # an error that reads like routine chatter gets scrolled past.
        m = _SEVERITY_RE.search(message)
        style = m.group(0).strip("[]") if m else "dim"
        from .tui import get_app

        app = get_app()
        if app and plain:
            app.transcript(f"  [{style}]{plain}[/{style}]")
        self.update_status(operation=plain[:60] if plain else "…")

    def session_ended(self, message: str):
        """Render the terminal state of the run and hand control to the user.

        The TUI stays up afterwards so the reason is readable — the app used
        to exit the instant the loop returned, taking the explanation with it.
        """
        from .tui import get_app

        app = get_app()
        if app:
            app.session_ended(message)

    def print_rule(self, title: str = ""):
        pass

    def _push_status(self):
        from .tui import get_app

        app = get_app()
        if not app:
            return
        # Take a snapshot of state under the lock so markup generation
        # sees a consistent view even if another thread updates state.
        with self._lock:
            s = copy.copy(self.state)
        remaining = max(0.0, s.budget_limit - s.session_cost)
        budget_pct = (
            (s.session_cost / s.budget_limit * 100) if s.budget_limit > 0 else 0
        )
        sc_map = {
            "idle": "dim",
            "running": "bold green",
            "paused": "bold yellow",
            "complete": "bold cyan",
            "error": "bold red",
        }
        sc = sc_map.get(s.status, "white")
        rem_color = (
            "green" if budget_pct < 70 else "yellow" if budget_pct < 90 else "red"
        )
        # 10-slot budget bar — filled portion = share of budget spent.
        filled = min(10, int(budget_pct / 10))
        bar = (
            f"[{rem_color}]{'█' * filled}[/{rem_color}]"
            f"[dim]{'░' * (10 - filled)}[/dim]"
        )
        # Two lines, read left to right: what the run is doing, then what it
        # has spent. Stacked in a narrow column each of these needed its own
        # row and the operation wrapped mid-sentence; across the full width
        # they fit, and the eye scans a row faster than a column.
        markup = (
            f"  [dim]status[/dim] [{sc}]{s.status}[/{sc}]"
            f"   [dim]turn[/dim] {s.turn}"
            f"   [dim]model[/dim] {s.model}"
            f"   [dim]architect[/dim] {s.opus_call_count}"
            f"   [dim]retries[/dim] {s.retry_count}\n"
            f"  [dim]tokens[/dim] {s.input_tokens:,} in · {s.output_tokens:,} out"
            f"   [dim]turn[/dim] {format_cost(s.turn_cost, s.cost_estimated)}"
            f"   [dim]session[/dim] "
            f"[bold]{format_cost(s.session_cost, s.cost_estimated)}[/bold]"
            f"   [dim]budget[/dim] {bar} ${s.budget_limit:.2f}"
            f"   [dim]left[/dim] [{rem_color}]${remaining:.4f}[/{rem_color}]"
        )
        app.set_status(markup)
        # Keep the menu bar's busy indicator in sync with the operation.
        app.set_busy(s.operation)

    def _push_plan(self):
        from .tui import get_app

        app = get_app()
        if not app:
            return
        # Snapshot state under lock before using it outside the lock
        with self._lock:
            s = copy.copy(self.state)
        if not s.phases:
            app.set_plan("  [dim]No plan loaded yet.[/dim]")
            return
        total = sum(len(p.get("tasks", [])) for p in s.phases)
        done = sum(
            1
            for p in s.phases
            for t in p.get("tasks", [])
            if t.get("status") == "complete"
        )
        pct = int(done / total * 100) if total else 0
        lines = [f"  [bold]Overall: {done}/{total} ({pct}%)[/bold]\n"]
        for phase in s.phases:
            num = phase.get("number", "?")
            title = phase.get("title", "")
            # An untitled phase is just "Phase 3" — not "Phase 3: " with a
            # colon left hanging.
            heading = f"Phase {num}: {title}" if title else f"Phase {num}"
            tasks = phase.get("tasks", [])
            pdone = sum(1 for t in tasks if t.get("status") == "complete")
            ptot = len(tasks)
            ppct = int(pdone / ptot * 100) if ptot else 0
            # Collapse fully completed, non-active phases to one line so the
            # active phase stays visible without scrolling.
            if ptot and pdone == ptot and num != s.active_phase:
                lines.append(
                    f"  [dim]{heading}  [green]✓[/green] ({pdone}/{ptot})[/dim]"
                )
                lines.append("")
                continue
            ph_style = "bold cyan" if num == s.active_phase else "bold white"
            lines.append(
                f"  [{ph_style}]{heading}  ({pdone}/{ptot}  {ppct}%)[/{ph_style}]"
            )
            for task in tasks:
                name = task.get("name", "?")
                tstatus = task.get("status", "pending")
                is_active = name == s.active_task
                if tstatus == "complete":
                    icon, st = "✓", "green"
                elif is_active:
                    icon, st = "●", "bold yellow"
                else:
                    icon, st = "○", "dim"
                suffix = "  [dim]← active[/dim]" if is_active else ""
                lines.append(f"  [{st}]    {icon} {name}[/{st}]{suffix}")
            lines.append("")
        app.set_plan("\n".join(lines))


# ---------------------------------------------------------------------------
# Compat helpers
# ---------------------------------------------------------------------------


def read_single_key(prompt: str = "> ") -> str:
    if not sys.stdin.isatty():
        return input(prompt).strip().lower()
    import termios
    import tty

    sys.stdout.write(prompt)
    sys.stdout.flush()
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = sys.stdin.read(1)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
    sys.stdout.write(ch + "\n")
    sys.stdout.flush()
    return ch.lower()


def render_status_plain(state: DashboardState) -> str:
    remaining = max(0.0, state.budget_limit - state.session_cost)
    return (
        f"[Turn {state.turn}] {state.model} | {state.operation}\n"
        f"  Tokens: {state.input_tokens:,} in / {state.output_tokens:,} out\n"
        f"  Cost: {format_cost(state.session_cost, state.cost_estimated)} / "
        f"${state.budget_limit:.2f} "
        f"(${remaining:.4f} remaining)"
    )


def parse_plan_for_dashboard(
    master_plan_text, subplan_texts, active_phase=None, active_task=None
):
    import re as _re

    phases = []
    for phase_num, text in sorted(subplan_texts.items()):
        m = _re.search(r"^#{1,3}\s+(.+)$", text, _re.MULTILINE)
        title = m.group(1).strip() if m else f"Phase {phase_num}"
        # Headings usually already start with "Phase N:" — strip it, the
        # renderer adds its own prefix. The separator is optional: a bare
        # "# Phase 1" heading kept its whole text and rendered "Phase 1: Phase 1".
        title = _re.sub(r"^Phase\s+\d+\s*[:\-—]?\s*", "", title).strip()
        tasks = []
        for match in _re.finditer(r"^\s*-\s+\[([x>\ ])\]\s+(.+)$", text, _re.MULTILINE):
            marker, name = match.group(1), match.group(2).strip()
            if marker == "x":
                tstatus = "complete"
            elif marker == ">" or name == active_task:
                tstatus = "active"
            else:
                tstatus = "pending"
            tasks.append({"name": name, "status": tstatus})
        if active_task and phase_num == active_phase:
            for task in tasks:
                if task["name"] == active_task and task["status"] == "pending":
                    task["status"] = "active"
        phases.append({"number": phase_num, "title": title, "tasks": tasks})
    return phases