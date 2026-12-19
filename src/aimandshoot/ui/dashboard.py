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

from rich.markup import escape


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
            f"   [dim]turn[/dim] ${s.turn_cost:.4f}"
            f"   [dim]session[/dim] [bold]${s.session_cost:.4f}[/bold]"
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
        app.set_plan(render_task_queue(s.phases, s.active_phase, s.active_task))


# ---------------------------------------------------------------------------
# Task queue (roadmap step 8)
# ---------------------------------------------------------------------------

# Tasks shown either side of the current one. The plan band has seven rows
# inside its border: one summary line, one phase heading, and this window.
QUEUE_SPAN = 2


def _current_index(tasks: list, active_task) -> Optional[int]:
    """Which task is in flight: the one the engine named, else one the plan
    marks `[>]`, else the first that is not finished."""
    if active_task:
        for i, task in enumerate(tasks):
            if task.get("name") == active_task:
                return i
    for i, task in enumerate(tasks):
        if task.get("status") == "active":
            return i
    for i, task in enumerate(tasks):
        if task.get("status") != "complete":
            return i
    return None


def _queue_window(count: int, current: int, span: int = QUEUE_SPAN) -> range:
    """The current task plus `span` either side, shifted to stay 2*span+1
    wide when the current task sits near either end of the list."""
    width = 2 * span + 1
    if count <= width:
        return range(count)
    start = min(max(0, current - span), count - width)
    return range(start, start + width)


def render_task_queue(phases: list, active_phase=None, active_task=None) -> str:
    """Render the plan band as a task queue that keeps the current task in view.

    The band used to list the whole active phase, nine rows tall, and never
    scrolled to the task in flight — on a long phase the one line that
    mattered was below the fold. Now it shows the current task with the two
    before it (dim, done) and the two after it (plain, next), and folds the
    rest of the plan into counts.
    """
    if not phases:
        return "  [dim]No plan loaded yet.[/dim]"

    def counts(phase) -> tuple:
        tasks = phase.get("tasks", [])
        done = sum(1 for t in tasks if t.get("status") == "complete")
        return done, len(tasks)

    total = sum(len(p.get("tasks", [])) for p in phases)
    done = sum(counts(p)[0] for p in phases)
    pct = int(done / total * 100) if total else 0

    # The phase on screen: the engine's active phase if it has open work,
    # else the first phase that still has any.
    focus = None
    for phase in phases:
        if phase.get("number") == active_phase:
            focus = phase
            break
    if focus is None or (counts(focus)[1] and counts(focus)[0] == counts(focus)[1]):
        focus = next(
            (p for p in phases if counts(p)[0] < counts(p)[1]), focus
        )

    finished = [
        p for p in phases if p is not focus and counts(p)[1] and counts(p)[0] == counts(p)[1]
    ]
    later = [p for p in phases if p is not focus and p not in finished]

    summary = f"  [bold]Overall: {done}/{total} ({pct}%)[/bold]"
    if finished:
        nums = ", ".join(str(p.get("number", "?")) for p in finished)
        summary += f"  [dim]·  [green]✓[/green] phase {nums}[/dim]"
    if later:
        nums = ", ".join(str(p.get("number", "?")) for p in later)
        summary += f"  [dim]·  later: phase {nums}[/dim]"
    lines = [summary]

    if focus is None:
        return "\n".join(lines)

    num = focus.get("number", "?")
    title = escape(str(focus.get("title", "")))
    heading = f"Phase {num}: {title}" if title else f"Phase {num}"
    pdone, ptot = counts(focus)
    if ptot and pdone == ptot:
        lines.append(f"  [dim]{heading}  [green]✓[/green] ({pdone}/{ptot})[/dim]")
        return "\n".join(lines)

    tasks = focus.get("tasks", [])
    current = _current_index(tasks, active_task)
    window = _queue_window(len(tasks), current if current is not None else 0)
    elided = []
    if window.start:
        elided.append(f"{window.start} earlier")
    if len(tasks) - window.stop:
        elided.append(f"{len(tasks) - window.stop} later")
    extra = f"  [dim]·  {', '.join(elided)}[/dim]" if elided else ""
    ppct = int(pdone / ptot * 100) if ptot else 0
    lines.append(f"  [bold cyan]{heading}  ({pdone}/{ptot}  {ppct}%)[/bold cyan]{extra}")

    for i in window:
        task = tasks[i]
        name = escape(str(task.get("name", "?")))
        if i == current:
            lines.append(f"  [bold yellow]  ● {name}[/bold yellow]  [dim]← now[/dim]")
        elif task.get("status") == "complete":
            lines.append(f"  [dim]  ✓ {name}[/dim]")
        else:
            lines.append(f"    ○ {name}")
    return "\n".join(lines)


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
        f"  Cost: ${state.session_cost:.4f} / ${state.budget_limit:.2f} "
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