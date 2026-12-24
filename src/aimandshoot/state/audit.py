"""
audit.py — Token tracking, budget enforcement, and audit log queries.

Three responsibilities:

1. COST TRACKER
   Records per-turn token usage and accumulates session/project totals.
   Reads/writes through PlanStore so all data lives in session.json.

2. BUDGET ENFORCER
   Checks running cost against configured limits before each turn.
   Fires an alert at the warning threshold.
   Raises BudgetExceededError at the hard limit — the orchestrator
   catches this and stops the loop cleanly.

3. AUDIT LOG QUERY
   Wraps PlanStore.read_audit() with formatted output for the CLI.
   The greyforge audit command uses this to display filtered events.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from .plan_store import PlanStore

# ---------------------------------------------------------------------------
# Default budget limits (USD)
# ---------------------------------------------------------------------------

DEFAULT_BUDGET_LIMIT = 10.00  # hard stop
DEFAULT_ALERT_THRESHOLD = 7.00  # warning printed at this level


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class BudgetExceededError(Exception):
    """
    Raised by check_budget() when the session cost would exceed the
    configured hard limit. The orchestrator catches this and halts.
    """


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class TurnCost:
    """Token usage and cost for a single model call."""

    turn: int
    model: str
    input_tokens: int
    output_tokens: int
    cost: float
    timestamp: str
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0


@dataclass
class SessionCost:
    """Accumulated cost for the current session."""

    total_input_tokens: int
    total_output_tokens: int
    total_cost: float
    turn_count: int
    by_model: dict[str, dict]  # model -> {input_tokens, output_tokens, cost}
    turns: list[TurnCost]
    total_cache_write_tokens: int = 0
    total_cache_read_tokens: int = 0
    estimated: bool = False  # some of the cost was never charged (plan usage)


@dataclass
class BudgetStatus:
    """Result of a budget check."""

    session_cost: float
    budget_limit: float
    alert_threshold: float
    over_budget: bool
    at_alert: bool
    remaining: float


# ---------------------------------------------------------------------------
# Cost tracker
# ---------------------------------------------------------------------------


def record_turn_cost(
    store: PlanStore,
    turn: int,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cost: float,
    cache_write_tokens: int = 0,
    cache_read_tokens: int = 0,
    estimated: bool = False,
) -> None:
    """
    Record token usage for one model call.

    Writes to session.json (running totals) and audit.jsonl (event log).
    Called by the orchestrator after every successful model call.
    `estimated` marks a cost that is a list-price equivalent, not a charge.
    """
    store.add_token_usage(
        model,
        input_tokens,
        output_tokens,
        cost,
        cache_write_tokens,
        cache_read_tokens,
    )
    store.append_audit(
        "token_usage",
        {
            "turn": turn,
            "model": model,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost": cost,
            "cache_write_tokens": cache_write_tokens,
            "cache_read_tokens": cache_read_tokens,
            **({"cost_estimated": True} if estimated else {}),
        },
    )


def get_session_cost(store: PlanStore) -> SessionCost:
    """
    Read accumulated token usage from session.json and audit.jsonl.

    Returns a SessionCost with totals and a per-turn breakdown.
    """
    session = store.read_session()
    usage = session.get("token_usage", {})

    # Per-turn breakdown from audit log
    turn_events = store.read_audit(event_type="token_usage")
    turns = [
        TurnCost(
            turn=e.get("turn", 0),
            model=e.get("model", "unknown"),
            input_tokens=e.get("input_tokens", 0),
            output_tokens=e.get("output_tokens", 0),
            cost=e.get("cost", 0.0),
            timestamp=e.get("ts", ""),
            cache_write_tokens=e.get("cache_write_tokens", 0),
            cache_read_tokens=e.get("cache_read_tokens", 0),
        )
        for e in turn_events
    ]

    total_cw = sum(t.cache_write_tokens for t in turns)
    total_cr = sum(t.cache_read_tokens for t in turns)

    return SessionCost(
        total_input_tokens=usage.get("total_input_tokens", 0),
        total_output_tokens=usage.get("total_output_tokens", 0),
        total_cost=usage.get("total_cost", 0.0),
        turn_count=session.get("turn", 0),
        by_model=usage.get("by_model", {}),
        turns=turns,
        total_cache_write_tokens=total_cw,
        total_cache_read_tokens=total_cr,
        estimated=any(e.get("cost_estimated") for e in turn_events),
    )


# ---------------------------------------------------------------------------
# Budget enforcement
# ---------------------------------------------------------------------------


def check_budget(
    store: PlanStore,
    budget_limit: float = DEFAULT_BUDGET_LIMIT,
    alert_threshold: float = DEFAULT_ALERT_THRESHOLD,
) -> BudgetStatus:
    """
    Check current session cost against configured limits.

    Returns a BudgetStatus. Does NOT raise — the caller decides what to do
    with the status. Use enforce_budget() to get automatic raising behaviour.
    """
    session = store.read_session()
    current_cost = session.get("token_usage", {}).get("total_cost", 0.0)

    return BudgetStatus(
        session_cost=current_cost,
        budget_limit=budget_limit,
        alert_threshold=alert_threshold,
        over_budget=current_cost >= budget_limit,
        at_alert=current_cost >= alert_threshold,
        remaining=max(0.0, budget_limit - current_cost),
    )


def enforce_budget(
    store: PlanStore,
    budget_limit: float = DEFAULT_BUDGET_LIMIT,
    alert_threshold: float = DEFAULT_ALERT_THRESHOLD,
) -> BudgetStatus:
    """
    Check budget and raise BudgetExceededError if the hard limit is hit.

    Call this before starting each new turn. If the budget is exceeded,
    the error propagates up to the orchestrator which halts the loop.

    Returns BudgetStatus (with at_alert=True) if within limit but past
    the warning threshold — the orchestrator can print a warning.
    """
    status = check_budget(store, budget_limit, alert_threshold)
    if status.over_budget:
        raise BudgetExceededError(
            f"Session cost ${status.session_cost:.4f} has reached the "
            f"${budget_limit:.2f} budget limit. Halting."
        )
    return status


# ---------------------------------------------------------------------------
# Audit log queries
# ---------------------------------------------------------------------------


def query_audit(
    store: PlanStore,
    *,
    turn: Optional[int] = None,
    event_type: Optional[str] = None,
    filename: Optional[str] = None,
    since: Optional[str] = None,
    limit: Optional[int] = None,
) -> list[dict]:
    """
    Query the audit log with optional filters.

    Args:
        store:      Initialised PlanStore.
        turn:       Only return events for this turn number.
        event_type: Only return events of this type.
        filename:   Only return events that reference this filename.
        since:      Only return events after this ISO timestamp string.
        limit:      Maximum number of events to return (most recent first
                    if specified, else chronological).

    Returns:
        List of event dicts, chronological order unless limit is set.
    """
    events = store.read_audit(
        turn=turn,
        event_type=event_type,
        filename=filename,
        since=since,
    )

    if limit is not None:
        # Return the N most recent events
        events = events[-limit:]

    return events


def format_audit_events(events: list[dict]) -> str:
    """
    Format a list of audit events as human-readable text for CLI output.
    Each event is one line: timestamp  event_type  key=value ...
    """
    if not events:
        return "(no events)"

    lines = []
    for event in events:
        ts = event.get("ts", "")[:19].replace("T", " ")  # trim microseconds
        etype = event.get("event", "?")
        extras = {k: v for k, v in event.items() if k not in ("ts", "event")}
        extra_str = "  ".join(f"{k}={v}" for k, v in extras.items())
        lines.append(f"{ts}  {etype:<20}  {extra_str}")

    return "\n".join(lines)


def format_cost(amount: float, estimated: bool = False, digits: int = 4) -> str:
    """A dollar amount, marked with ≈ when it is an estimate."""
    return f"{'≈' if estimated else ''}${amount:.{digits}f}"


def format_cost_report(sc: SessionCost) -> str:
    """
    Format a SessionCost as a human-readable cost report for the CLI.
    """
    lines = [
        "── Cost Report ─────────────────────────────",
        f"  Turns completed   : {sc.turn_count}",
        f"  Total input       : {sc.total_input_tokens:,} tokens",
        f"  Total output      : {sc.total_output_tokens:,} tokens",
        f"  Cache writes      : {sc.total_cache_write_tokens:,} tokens",
        f"  Cache reads       : {sc.total_cache_read_tokens:,} tokens",
        f"  Total cost        : {format_cost(sc.total_cost, sc.estimated)}",
        *(
            ["  ≈ is an estimate at API list prices — Claude plan calls are not billed."]
            if sc.estimated
            else []
        ),
        "",
        "  By model:",
    ]

    if sc.by_model:
        for model, usage in sc.by_model.items():
            lines.append(
                f"    {model:<30} "
                f"in={usage.get('input_tokens', 0):>8,}  "
                f"out={usage.get('output_tokens', 0):>8,}  "
                f"${usage.get('cost', 0.0):.4f}"
            )
    else:
        lines.append("    (no model calls recorded)")

    if sc.turns:
        lines += ["", "  Per turn:"]
        for tc in sc.turns:
            cache_str = ""
            if tc.cache_write_tokens or tc.cache_read_tokens:
                cache_str = (
                    f"  cw={tc.cache_write_tokens:>5,}  cr={tc.cache_read_tokens:>5,}"
                )
            lines.append(
                f"    Turn {tc.turn:<4}  {tc.model:<30}  "
                f"in={tc.input_tokens:>6,}  out={tc.output_tokens:>6,}"
                f"{cache_str}  ${tc.cost:.4f}"
            )

    lines.append("─────────────────────────────────────────────")
    return "\n".join(lines)
