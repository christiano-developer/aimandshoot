"""
cli.py — Command-line interface for aimandshoot.

Commands:
    aimandshoot init --goal "description"
    aimandshoot start [--sandbox] [--auto]
    aimandshoot status
    aimandshoot pause / resume / replan
    aimandshoot rollback [--to N]
    aimandshoot history / audit / cost
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
from pathlib import Path

import yaml
from dotenv import load_dotenv

from .audit import (
    format_audit_events,
    format_cost_report,
    get_session_cost,
    query_audit,
)
from .dashboard import parse_plan_for_dashboard
from .orchestrator import Orchestrator, OrchestratorConfig
from .plan_store import PlanStore
from .snapshots import RollbackError, rollback_last, rollback_to


def _load_credentials():
    global_env = Path.home() / ".config" / "aimandshoot" / ".env"
    if global_env.exists():
        load_dotenv(global_env)
    load_dotenv(override=False)  # local .env as optional override


_load_credentials()


# ---------------------------------------------------------------------------
# Config loader
# ---------------------------------------------------------------------------


def load_config(root: Path, overrides: dict) -> OrchestratorConfig:
    config_path = root / "config.yaml"
    raw: dict = {}
    if config_path.exists():
        with config_path.open() as f:
            raw = yaml.safe_load(f) or {}
    raw.update({k: v for k, v in overrides.items() if v is not None})
    return OrchestratorConfig(
        root=root,
        api_key=raw.get("api_key") or os.environ.get("ANTHROPIC_API_KEY"),
        approval_mode=raw.get("approval_mode", "manual"),
        sandbox=raw.get("sandbox", False),
        budget_limit=float(raw.get("budget_limit", 10.0)),
        alert_threshold=float(raw.get("alert_threshold", 7.0)),
        test_command=raw.get("test_command", "python -m pytest"),
        test_timeout=int(raw.get("test_timeout", 120)),
        test_required=bool(raw.get("test_required", True)),
        whitelist=raw.get("whitelist", []),
        max_file_bytes=int(raw.get("max_file_bytes", 1_000_000)),
        max_retries=int(raw.get("max_retries", 3)),
        max_output_tokens=int(raw.get("max_output_tokens", 4096)),
        dashboard_enabled=raw.get("dashboard_enabled", True),
    )


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------


def cmd_init(args, root: Path) -> None:
    """Init runs without TUI — it's a one-shot command."""
    config = load_config(root, {"sandbox": getattr(args, "sandbox", False)})
    orch = Orchestrator(config)
    orch.init_project(args.goal)


def cmd_start(args, root: Path) -> None:
    """Start runs the orchestrator in a thread, TUI in the main thread."""
    from .tui import AimandshootApp

    overrides = {
        "sandbox": args.sandbox,
        "approval_mode": "auto" if args.auto else None,
    }
    config = load_config(root, overrides)
    orch = Orchestrator(config)
    app = AimandshootApp()

    def run_orch():
        try:
            orch.run()
        except Exception as e:
            print(f"\nOrchestrator error: {e}", file=sys.stderr)
        finally:
            app.quit_app()

    t = threading.Thread(target=run_orch, daemon=True)
    t.start()
    app.run()  # blocks until TUI exits


def cmd_status(args, root: Path) -> None:
    store = PlanStore(root)
    if not store.is_initialised():
        print("Not an aimandshoot project. Run 'aimandshoot init' first.")
        sys.exit(1)
    session = store.read_session()
    sc = get_session_cost(store)
    print(f"\n── aimandshoot status ─────────────────────────────")
    print(f"  Status       : {session.get('status', 'unknown')}")
    print(f"  Turn         : {session.get('turn', 0)}")
    print(f"  Active phase : {session.get('active_phase', '—')}")
    print(f"  Opus calls   : {session.get('opus_call_count', 0)}")
    print(f"  Session cost : ${sc.total_cost:.4f}")
    print()
    subplan_texts = {p: store.read_subplan(p) for p in store.list_subplans()}
    phases = parse_plan_for_dashboard(
        store.read_master_plan(),
        subplan_texts,
        active_phase=session.get("active_phase"),
    )
    for phase in phases:
        tasks = phase["tasks"]
        done = sum(1 for t in tasks if t["status"] == "complete")
        total = len(tasks)
        pct = int(done / total * 100) if total else 0
        marker = "●" if phase["number"] == session.get("active_phase") else " "
        print(
            f"  {marker} Phase {phase['number']}: {phase['title']}  ({done}/{total}  {pct}%)"
        )
        for task in tasks:
            icon = (
                "✓"
                if task["status"] == "complete"
                else "●"
                if task["status"] == "active"
                else "○"
            )
            print(f"      {icon} {task['name']}")
    print()


def cmd_pause(args, root: Path) -> None:
    PlanStore(root).update_session(status="paused")
    print("Session paused.")


def cmd_resume(args, root: Path) -> None:
    cmd_start(args, root)


def cmd_replan(args, root: Path) -> None:
    config = load_config(root, {})
    orch = Orchestrator(config)
    orch._escalate_to_opus("replan_requested", failure_history=[])


def cmd_rollback(args, root: Path) -> None:
    store = PlanStore(root)
    if not store.is_initialised():
        print("Not an aimandshoot project.")
        sys.exit(1)
    try:
        if args.to is not None:
            result = rollback_to(store, args.to)
            print(f"Rolled back to turn {args.to}.")
        else:
            result = rollback_last(store)
            print("Rolled back last turn.")
        print(f"  Turns undone  : {result.turns_undone}")
        print(f"  Files restored: {len(result.files_restored)}")
        print(f"  Session turn  : {result.target_turn}")
    except RollbackError as e:
        print(f"Rollback failed: {e}")
        sys.exit(1)


def cmd_history(args, root: Path) -> None:
    store = PlanStore(root)
    text = store.read_completed()
    if not text.strip():
        print("No completed turns yet.")
        return
    print("\n── Completed turns ─────────────────────────────────")
    print(text)


def cmd_audit(args, root: Path) -> None:
    store = PlanStore(root)
    events = query_audit(
        store,
        turn=args.turn,
        event_type=args.event,
        filename=args.file,
        limit=args.limit,
    )
    print(format_audit_events(events))


def cmd_cost(args, root: Path) -> None:
    store = PlanStore(root)
    sc = get_session_cost(store)
    print(format_cost_report(sc))


def cmd_configure(args, root: Path) -> None:
    config_dir = Path.home() / ".config" / "aimandshoot"
    config_dir.mkdir(parents=True, exist_ok=True)
    env_path = config_dir / ".env"

    print("aimandshoot configure")
    print("─────────────────────────────────────────")
    if env_path.exists():
        print(f"  Existing config found at {env_path}")
        overwrite = input("  Overwrite? [y/N] ").strip().lower()
        if overwrite != "y":
            print("  Cancelled.")
            return

    key = input("  Anthropic API key (sk-ant-...): ").strip()
    if not key:
        print("  No key entered. Cancelled.")
        return

    provider = (
        input("  Provider [anthropic/vertex] (default: anthropic): ").strip()
        or "anthropic"
    )

    env_path.write_text(f"ANTHROPIC_API_KEY={key}\nPROVIDER={provider}\n")
    os.chmod(env_path, 0o600)  # owner read/write only
    print(f"\n  Saved to {env_path}")
    print("  Run `aimandshoot init --goal '...'` to start a project.")


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aimandshoot",
        description="Structured episodic agent — Opus plans, Sonnet executes.",
    )
    parser.add_argument("--project", "-p", default=".", help="Project root directory")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialise a new project")
    p_init.add_argument("--goal", required=True)
    p_init.add_argument("--sandbox", action="store_true")

    p_start = sub.add_parser("start", help="Start or resume the agent loop")
    p_start.add_argument("--sandbox", action="store_true")
    p_start.add_argument("--auto", action="store_true")

    sub.add_parser("status")
    sub.add_parser("pause")

    p_resume = sub.add_parser("resume")
    p_resume.add_argument("--sandbox", action="store_true")
    p_resume.add_argument("--auto", action="store_true")

    sub.add_parser("replan")

    p_rollback = sub.add_parser("rollback")
    p_rollback.add_argument("--to", type=int, default=None)

    sub.add_parser("history")

    p_audit = sub.add_parser("audit")
    p_audit.add_argument("--turn", type=int, default=None)
    p_audit.add_argument("--event", type=str, default=None)
    p_audit.add_argument("--file", type=str, default=None)
    p_audit.add_argument("--limit", type=int, default=None)

    sub.add_parser("cost")
    sub.add_parser("configure", help="Set API key and provider")
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    root = Path(args.project).resolve()
    dispatch = {
        "init": cmd_init,
        "start": cmd_start,
        "status": cmd_status,
        "pause": cmd_pause,
        "resume": cmd_resume,
        "replan": cmd_replan,
        "rollback": cmd_rollback,
        "history": cmd_history,
        "audit": cmd_audit,
        "cost": cmd_cost,
        "configure": cmd_configure,
    }
    handler = dispatch.get(args.command)
    if handler:
        handler(args, root)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
