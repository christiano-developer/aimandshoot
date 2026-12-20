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
import re
import sys
import threading
from pathlib import Path

import questionary
import yaml
from dotenv import load_dotenv

from . import __version__
from .state.audit import (
    format_audit_events,
    format_cost_report,
    get_session_cost,
    query_audit,
)
from .ui.dashboard import parse_plan_for_dashboard
from .log import get_logger, setup_logging
from .engine.orchestrator import Orchestrator, OrchestratorConfig
from .providers.router import (
    GEMINI_3_1_PRO,
    GEMINI_3_5_FLASH,
    OPUS,
    PROVIDER_MODELS,
    SONNET,
)
from .state.plan_store import PlanStore
from .state.snapshots import RollbackError, rollback_last, rollback_to

log = get_logger(__name__)


def _load_credentials(root: Path | None = None):
    """
    Load provider credentials. Precedence (first hit wins, real env highest):
      1. real environment variables
      2. <root>/.env.aas            — project-local, written by configure/wizard
      3. <root>/.env                — legacy project-local
      4. ~/.config/aimandshoot/.env — legacy global (read-only fallback)
    """
    base = root or Path.cwd()
    load_dotenv(base / ".env.aas", override=False)
    load_dotenv(base / ".env", override=False)
    legacy_global = Path.home() / ".config" / "aimandshoot" / ".env"
    if legacy_global.exists():
        load_dotenv(legacy_global, override=False)


# NOTE: _load_credentials() is intentionally NOT called at module import time.
# It is called once inside main() so that importing cli for tests does not
# pollute the test environment with credentials.


# ---------------------------------------------------------------------------
# Config loader
# ---------------------------------------------------------------------------


def load_config(root: Path, overrides: dict) -> OrchestratorConfig:
    config_path = root / "config.yaml"
    raw: dict = {}
    if config_path.exists():
        with config_path.open() as f:
            raw = yaml.safe_load(f) or {}
    else:
        # Fall back to bundled default config when no project-level config exists
        try:
            import importlib.resources

            pkg_cfg = importlib.resources.files("aimandshoot") / "config.yaml"
            with importlib.resources.as_file(pkg_cfg) as p:
                if p.exists():
                    with p.open() as f:
                        raw = yaml.safe_load(f) or {}
        except Exception:
            pass
    raw.update({k: v for k, v in overrides.items() if v is not None})

    # Model selection — architect plans, builder executes. Explicit config
    # values win; defaults are provider-aware because a session routes ALL
    # calls through one provider (Gemini can't serve Claude model IDs).
    provider_env = (os.environ.get("PROVIDER") or "").lower()
    gemini_provider = provider_env in ("google", "vertex-gemini") or (
        not provider_env
        and not os.environ.get("ANTHROPIC_API_KEY")
        and bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
    )
    architect_model = raw.get("architect_model") or OPUS
    builder_model = raw.get("builder_model") or SONNET
    if gemini_provider:
        # Coerce the Claude defaults (incl. from the bundled config.yaml) to
        # the Gemini pair; anything else was set deliberately — leave it.
        if architect_model == OPUS:
            architect_model = GEMINI_3_1_PRO
        if builder_model == SONNET:
            builder_model = GEMINI_3_5_FLASH

    return OrchestratorConfig(
        root=root,
        api_key=raw.get("api_key") or os.environ.get("ANTHROPIC_API_KEY"),
        approval_mode=raw.get("approval_mode", "manual"),
        sandbox=raw.get("sandbox", False),
        budget_limit=float(raw.get("budget_limit", 10.0)),
        alert_threshold=float(raw.get("alert_threshold", 7.0)),
        test_command=raw.get("test_command", ""),
        test_timeout=int(raw.get("test_timeout", 120)),
        test_required=bool(raw.get("test_required", False)),
        whitelist=raw.get("whitelist", []),
        max_file_bytes=int(raw.get("max_file_bytes", 1_000_000)),
        max_retries=int(raw.get("max_retries", 3)),
        # None → the effort preset decides the output cap.
        max_output_tokens=(
            int(raw["max_output_tokens"])
            if raw.get("max_output_tokens") is not None
            else None
        ),
        dashboard_enabled=raw.get("dashboard_enabled", True),
        architect_model=architect_model,
        builder_model=builder_model,
        effort=str(raw.get("effort", "medium")),
        context_depth=int(raw.get("context_depth", 1)),
        # Absent key → None → the built-in allowlist. An explicit `[]` in
        # config.yaml is honoured as "no shell".
        bash_allow=raw.get("bash_allow"),
        bash_sandbox=str(raw.get("bash_sandbox", "auto")),
        bash_network=bool(raw.get("bash_network", False)),
    )


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------


def cmd_init(args, root: Path) -> None:
    """Init runs without TUI — it's a one-shot command."""
    config = load_config(root, {"sandbox": getattr(args, "sandbox", False)})
    orch = Orchestrator(config)

    context = ""
    if root.exists() and any(p for p in root.iterdir() if not p.name.startswith(".")):
        context = Orchestrator.scan_existing_project(root)

    orch.init_project(args.goal, stack=getattr(args, "stack", ""), context=context)
    session = orch.store.read_session()
    if session.get("opus_call_count", 0) > 0:
        plan_preview = orch.store.read_master_plan()[:2000]
        print(f"\n{plan_preview}\n")
        confirmed = input("Apply this plan? [y/n] ").strip().lower()
        if confirmed != "y":
            print("Init cancelled.")
            return
        print("Project initialised. Run 'aimandshoot start' to begin.")


def cmd_start(args, root: Path) -> None:
    """Start runs the orchestrator in a thread, TUI in the main thread."""
    overrides = {
        "sandbox": args.sandbox,
        "approval_mode": "auto" if args.auto else None,
    }
    config = load_config(root, overrides)
    orch = Orchestrator(config)
    if getattr(args, "headless", False):
        # No TUI: the Mac app or `aimandshoot attach` drives this session.
        from .link.attach import run_headless

        sys.exit(run_headless(orch))
    _run_with_tui(orch, link=not getattr(args, "no_link", False))


def cmd_status(args, root: Path) -> None:
    store = PlanStore(root)
    if not store.is_initialised():
        print("Not an aimandshoot project. Run 'aimandshoot init' first.")
        sys.exit(1)
    session = store.read_session()
    sc = get_session_cost(store)
    print("\n── aimandshoot status ─────────────────────────────")
    print(f"  Status       : {session.get('status', 'unknown')}")
    print(f"  Turn         : {session.get('turn', 0)}")
    print(f"  Active phase : {session.get('active_phase', '—')}")
    print(f"  Architect calls: {session.get('opus_call_count', 0)}")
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


def _prompt_models(provider: str) -> tuple[str, str] | None:
    """
    Ask which models to run as architect/builder for this provider.
    Returns (architect, builder), or None if cancelled or the provider has
    nothing to pick (mock).
    """
    pair = PROVIDER_MODELS.get(provider)
    if pair is None:
        return None
    rec_a, rec_b = str(pair["architect"]), str(pair["builder"])
    all_models = [str(m) for m in pair["all"]]  # type: ignore[union-attr]

    choice = questionary.select(
        "  Models?",
        choices=[
            f"recommended — {rec_a} plans, {rec_b} builds",
            f"single — {rec_b} for everything (cheapest)",
            f"single — {rec_a} for everything (highest quality)",
            "custom",
        ],
    ).ask()
    if choice is None:
        return None
    if choice.startswith("recommended"):
        return rec_a, rec_b
    if choice.startswith("single"):
        model = rec_b if rec_b in choice else rec_a
        return model, model

    architect = questionary.select(
        "  Architect (plans)?", choices=all_models, default=rec_a
    ).ask()
    if architect is None:
        return None
    builder = questionary.select(
        "  Builder (executes)?", choices=all_models, default=rec_b
    ).ask()
    if builder is None:
        return None
    return architect, builder


def _persist_config(root: Path, **values) -> None:
    """
    Write settings into <root>/config.yaml, replacing keys line-by-line so an
    existing hand-edited config keeps its comments and ordering.
    """
    config_path = root / "config.yaml"
    lines = config_path.read_text().splitlines() if config_path.exists() else []
    if not lines:
        lines = [
            "# aimandshoot project config — created by the setup wizard.",
            "# All other settings fall back to the bundled defaults (see README).",
        ]
    for key, value in values.items():
        for i, line in enumerate(lines):
            if line.strip().startswith(f"{key}:"):
                lines[i] = f"{key}: {value}"
                break
        else:
            lines.append(f"{key}: {value}")
    config_path.write_text("\n".join(lines) + "\n")


def _persist_models(root: Path, architect: str, builder: str) -> None:
    _persist_config(root, architect_model=architect, builder_model=builder)


def detect_project_state(root: Path) -> str:
    """
    Classify a directory so the wizard doesn't ask the user to.

      "session" — an aimandshoot project with a plan already in it
      "code"    — someone else's project; no plan store yet
      "empty"   — nothing to work with

    The old wizard opened with a New/Existing/Resume menu, which asked the
    human to describe a directory the filesystem already describes — and got
    it wrong destructively when they picked "Existing" on a live session.
    """
    store = PlanStore(root)
    if store.is_initialised() and store.read_master_plan().strip():
        return "session"
    if not root.exists():
        return "empty"
    for item in root.iterdir():
        # Dotfiles and our own scaffolding don't make a project.
        if item.name.startswith(".") or item.name in ("plans", "outcomes"):
            continue
        return "code"
    return "empty"


def _describe_session(root: Path) -> str:
    """The session card: what is here, how far it got, what it cost."""
    from .state.audit import get_session_cost

    store = PlanStore(root)
    session = store.read_session()
    goal = "unknown goal"
    for line in store.read_master_plan().splitlines():
        cleaned = line.lstrip("#").strip()
        if cleaned:
            goal = cleaned.removeprefix("Master Plan:").strip() or cleaned
            break

    phases = store.list_subplans()
    done = total = 0
    for phase in phases:
        boxes = re.findall(
            r"^\s*-\s+\[([x> ])\]", store.read_subplan(phase), re.MULTILINE
        )
        total += len(boxes)
        done += sum(1 for b in boxes if b == "x")

    cost = get_session_cost(store).total_cost
    lines = [
        f'  Found an aimandshoot session here: "{goal}"',
        f"  turn {session.get('turn', 0)}  ·  ${cost:.2f} spent  ·  "
        f"status {session.get('status', 'unknown')}",
    ]
    if total:
        lines.append(
            f"  phase {session.get('active_phase') or 1} of {len(phases)}  ·  "
            f"{done}/{total} tasks done"
        )
    return "\n".join(lines)


def _print_plan_overview(root: Path) -> None:
    store = PlanStore(root)
    print("\n  " + "─" * 42)
    print(store.read_master_plan().strip() or "  (no master plan)")
    for phase in store.list_subplans():
        print()
        print(store.read_subplan(phase).strip())
    print("  " + "─" * 42 + "\n")


def _validate_goal(text: str):
    """A goal goes straight to the architect — one stray keystroke shouldn't."""
    if len(text.strip()) < 5:
        return "Describe the goal in a few words (at least 5 characters)."
    return True


def _ensure_gitignored(root: Path) -> None:
    """Keep the project-local credential file out of version control."""
    gitignore = root / ".gitignore"
    if gitignore.exists():
        entries = [line.strip() for line in gitignore.read_text().splitlines()]
        if ".env.aas" in entries:
            return
        with gitignore.open("a") as f:
            f.write("\n.env.aas\n")
    else:
        gitignore.write_text(".env.aas\n")
    print("  ✔ Added .env.aas to .gitignore")


def cmd_configure(args, root: Path) -> None:
    """Provider-aware configure — writes project-local .env.aas + config.yaml."""
    env_path = root / ".env.aas"

    print("\n  aimandshoot configure")
    print("  " + "─" * 42 + "\n")

    if env_path.exists():
        print(f"  Existing config found at {env_path}")
        overwrite = questionary.confirm("  Overwrite?", default=False).ask()
        if not overwrite:
            print("  Cancelled.")
            return
        print()

    provider = questionary.select(
        "  Provider?",
        choices=["anthropic", "vertex", "google", "mock"],
        default="anthropic",
    ).ask()
    if provider is None:
        return

    env_lines = [f"PROVIDER={provider}"]

    if provider == "anthropic":
        key = questionary.password("  Anthropic API key (sk-ant-...):").ask()
        if not key:
            print("  No key entered. Cancelled.")
            return
        env_lines.append(f"ANTHROPIC_API_KEY={key}")

    elif provider == "google":
        print(
            "  Gemini via google-genai — requires: pipx inject aimandshoot google-genai"
        )
        print('  (or, in a venv: pip install "aimandshoot[gemini]")')
        print("  Get a key at: https://aistudio.google.com/apikey\n")
        key = questionary.password("  Gemini API key:").ask()
        if not key:
            print("  No key entered. Cancelled.")
            return
        env_lines.append(f"GEMINI_API_KEY={key}")

    elif provider == "vertex":
        import subprocess

        try:
            result = subprocess.run(
                ["gcloud", "auth", "application-default", "print-access-token"],
                capture_output=True,
            )
            if result.returncode != 0:
                print("\n  ✖ Google ADC not set up.")
                print("  Run this first, then re-run aimandshoot configure:\n")
                print("  gcloud auth application-default login\n")
                return
        except FileNotFoundError:
            print("\n  ✖ gcloud CLI not found.")
            print("  Install it from: https://cloud.google.com/sdk\n")
            return

        print("  ✔ Google ADC found.\n")
        project_id = questionary.text("  Google Cloud project ID?").ask()
        if not project_id:
            print("  No project ID entered. Cancelled.")
            return
        region = questionary.text("  Vertex region?", default="us-east5").ask()
        if region is None:
            return
        env_lines += [
            f"VERTEX_PROJECT_ID={project_id}",
            f"VERTEX_REGION={region}",
        ]

    elif provider == "mock":
        mock_mode = questionary.select(
            "  Mock mode?",
            choices=["realistic", "dumb"],
            default="realistic",
        ).ask()
        if mock_mode is None:
            return
        env_lines += [f"MOCK_MODE={mock_mode}", "MOCK_PROJECT_ROOT=."]

    models = _prompt_models(provider)

    env_path.write_text("\n".join(env_lines) + "\n")
    os.chmod(env_path, 0o600)
    _ensure_gitignored(root)
    print(f"\n  ✔ Credentials saved to {env_path}")
    if models:
        _persist_models(root, *models)
        print(
            f"  ✔ Models saved to {root / 'config.yaml'} "
            f"({models[0]} plans / {models[1]} builds)"
        )
    print()


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aimandshoot",
        description="Structured episodic agent — an architect model plans, a builder model executes.",
    )
    parser.add_argument("--project", "-p", default=".", help="Project root directory")
    sub = parser.add_subparsers(dest="command", required=False)

    p_init = sub.add_parser("init", help="Initialise a new project")
    p_init.add_argument("--goal", required=True)
    p_init.add_argument("--sandbox", action="store_true")
    p_init.add_argument(
        "--stack",
        default="",
        help="Optional tech stack hint e.g. 'Node/Express', 'Go', 'Python/FastAPI'. "
        "If omitted, the architect infers from the goal.",
    )

    p_start = sub.add_parser("start", help="Start or resume the agent loop")
    p_start.add_argument("--sandbox", action="store_true")
    p_start.add_argument("--auto", action="store_true")
    p_start.add_argument(
        "--headless",
        action="store_true",
        help="Run without the TUI; approve and steer from the Mac app or `aimandshoot attach`",
    )
    p_start.add_argument(
        "--no-link",
        action="store_true",
        help="Don't let other apps or terminals attach to this session",
    )

    sub.add_parser("status")
    sub.add_parser("pause")

    p_resume = sub.add_parser("resume")
    p_resume.add_argument("--sandbox", action="store_true")
    p_resume.add_argument("--auto", action="store_true")
    p_resume.add_argument("--headless", action="store_true")
    p_resume.add_argument("--no-link", action="store_true")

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

    p_sessions = sub.add_parser("sessions", help="List running sessions you can attach to")
    p_sessions.add_argument("--json", action="store_true")
    p_attach = sub.add_parser("attach", help="Drive a running session from this terminal")
    p_attach.add_argument("session", nargs="?", default="", help="Session id prefix or project name")
    p_attach.add_argument("--watch", action="store_true", help="Only watch, don't take commands")
    return parser


def main() -> None:
    # Parse args first so the project root is known, then load credentials
    # from it. Doing this here (not at module import time) prevents test
    # pollution.
    parser = build_parser()
    args = parser.parse_args()
    root = Path(args.project).resolve()

    _load_credentials(root)
    setup_logging()

    log.info(
        "aimandshoot %s starting — command: %s  root: %s",
        __version__,
        getattr(args, "command", "wizard"),
        root,
    )

    if not args.command:
        cmd_wizard(root)
        return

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
        "sessions": _cmd_sessions,
        "attach": _cmd_attach,
    }
    handler = dispatch.get(args.command)
    if handler:
        handler(args, root)
    else:
        parser.print_help()


def cmd_wizard(root: Path) -> None:
    """
    Interactive wizard — the primary UX. Launched when aimandshoot is run
    with no arguments. Mirrors the create-next-app flow.
    """
    from .engine.orchestrator import Orchestrator

    # ── Header ──────────────────────────────────────────────────────────
    print(f"\n  aimandshoot v{__version__}")
    print("  " + "─" * 42 + "\n")

    # ── Inline configure if no credentials found ────────────────────────
    _load_credentials(root)
    _needs_configure = (
        not os.environ.get("ANTHROPIC_API_KEY")
        and not os.environ.get("VERTEX_PROJECT_ID")
        and not os.environ.get("GEMINI_API_KEY")
        and not os.environ.get("GOOGLE_API_KEY")
    )
    if _needs_configure:
        print("  No credentials found.\n")
        provider = questionary.select(
            "  Provider?",
            choices=["anthropic", "vertex", "google", "mock"],
            default="anthropic",
        ).ask()
        if provider is None:
            return

        env_path = root / ".env.aas"
        env_lines = [f"PROVIDER={provider}"]

        if provider == "anthropic":
            key = questionary.password("  Anthropic API key (sk-ant-...):").ask()
            if not key:
                print("  No key entered. Exiting.")
                return
            env_lines.append(f"ANTHROPIC_API_KEY={key}")
            os.environ["ANTHROPIC_API_KEY"] = key

        elif provider == "google":
            print(
                "  Gemini via google-genai — requires: "
                "pipx inject aimandshoot google-genai"
            )
            print('  (or, in a venv: pip install "aimandshoot[gemini]")')
            print("  Get a key at: https://aistudio.google.com/apikey\n")
            key = questionary.password("  Gemini API key:").ask()
            if not key:
                print("  No key entered. Exiting.")
                return
            env_lines.append(f"GEMINI_API_KEY={key}")
            os.environ["GEMINI_API_KEY"] = key

        elif provider == "vertex":
            import subprocess

            try:
                result = subprocess.run(
                    ["gcloud", "auth", "application-default", "print-access-token"],
                    capture_output=True,
                )
                if result.returncode != 0:
                    print("\n  ✖ Google ADC not set up.")
                    print("  Run this first, then re-run aimandshoot:\n")
                    print("  gcloud auth application-default login\n")
                    return
            except FileNotFoundError:
                print("\n  ✖ gcloud CLI not found.")
                print("  Install it from: https://cloud.google.com/sdk\n")
                return

            project_id = questionary.text("  Google Cloud project ID?").ask()
            if not project_id:
                print("  No project ID entered. Exiting.")
                return
            region = questionary.text("  Vertex region?", default="us-east5").ask()
            if region is None:
                return
            env_lines += [
                f"VERTEX_PROJECT_ID={project_id}",
                f"VERTEX_REGION={region}",
            ]
            os.environ["VERTEX_PROJECT_ID"] = project_id
            os.environ["VERTEX_REGION"] = region

        elif provider == "mock":
            mock_mode = questionary.select(
                "  Mock mode?",
                choices=["realistic", "dumb"],
                default="realistic",
            ).ask()
            if mock_mode is None:
                return
            env_lines += [f"MOCK_MODE={mock_mode}", "MOCK_PROJECT_ROOT=."]
            os.environ["MOCK_MODE"] = mock_mode

        models = _prompt_models(provider)

        os.environ["PROVIDER"] = provider
        env_path.write_text("\n".join(env_lines) + "\n")
        os.chmod(env_path, 0o600)
        _ensure_gitignored(root)
        print(f"\n  ✔ Credentials saved to {env_path}")
        if models:
            _persist_models(root, *models)
            print(
                f"  ✔ Models saved to {root / 'config.yaml'} "
                f"({models[0]} plans / {models[1]} builds)"
            )
        print()
        print("  " + "─" * 42 + "\n")

    # ── Where are we? ───────────────────────────────────────────────────
    state = detect_project_state(root)

    if state == "session":
        action = _prompt_session_action(root)
        while action == "plan":
            _print_plan_overview(root)
            action = _prompt_session_action(root)
        if action is None:
            return
        if action == "resume":
            _wizard_resume(root)
            return
        # New goal: retire the old plan rather than writing over it. Leaving
        # it in place orphaned subplans from the abandoned plan, which the
        # engine later walked into as if they were real work.
        dest = PlanStore(root).archive_plans()
        if dest:
            print(f"\n  ✔ Previous plan archived to {dest.relative_to(root)}")
        state = "code"

    _wizard_new_goal(root, has_code=state == "code")


def _prompt_session_action(root: Path):
    """Show what is already here, then ask only what can't be detected."""
    print(_describe_session(root))
    print()
    choice = questionary.select(
        "  What now?",
        choices=[
            "Resume where it left off",
            "New goal in this project  (keeps your code, archives the current plan)",
            "Show me the plan first",
        ],
        use_indicator=True,
    ).ask()
    if choice is None:
        return None
    if choice.startswith("Resume"):
        return "resume"
    if choice.startswith("New goal"):
        return "new_goal"
    return "plan"


def _wizard_resume(root: Path) -> None:
    print("\n  Resuming...\n")
    # Settings come from config.yaml, where the wizard persisted them — they
    # used to be collected per-run and dropped, so every resume silently
    # reverted to manual approval and the default budget.
    _run_with_tui(Orchestrator(load_config(root, {})))


def _wizard_new_goal(root: Path, has_code: bool) -> None:
    """Collect a goal for a fresh plan, then hand off to the architect."""
    context = ""
    protected: list = []
    stack = ""

    if has_code:
        respect_gi = questionary.confirm(
            "  Respect .gitignore during scan?", default=True
        ).ask()
        if respect_gi is None:
            return

        protected_str = questionary.text(
            "  Files or directories the agent should NEVER read or write? "
            "(comma-separated, blank to skip)",
            default="",
        ).ask()
        if protected_str is None:
            return
        protected = [p.strip() for p in protected_str.split(",") if p.strip()]

        print("\n  Scanning...")
        context = Orchestrator.scan_existing_project(root, respect_gi, protected)
        file_count = sum(
            1
            for line in context.splitlines()
            if line.strip() and not line.startswith("#")
        )
        stack = _detect_stack(context)
        print(f"  ✔ Scanned ~{file_count} entries")
        if stack:
            print(f"  ✔ Detected {stack}")
        if protected:
            print(f"  ✔ Protected: {', '.join(protected)}")
        print("  ✔ .env and secret files always excluded\n")

    # The goal is asked AFTER the scan so the detected stack is on screen
    # while the user decides what to ask for.
    goal = questionary.text(
        "  What should it build or change?", validate=_validate_goal
    ).ask()
    if not goal:
        return

    if not has_code:
        stack = questionary.text(
            "  Tech stack? (blank — architect decides)", default=""
        ).ask()
        if stack is None:
            return

    budget_str = questionary.text("  Budget limit USD?", default="10.00").ask()
    if budget_str is None:
        return
    try:
        budget = float(budget_str)
    except ValueError:
        budget = 10.0

    approval = questionary.select(
        "  Approval mode?",
        choices=["Manual (review every turn)", "Auto (approve if tests pass)"],
        use_indicator=True,
    ).ask()
    if approval is None:
        return
    approval_mode = "manual" if approval.startswith("Manual") else "auto"

    print("\n  " + "─" * 42)
    print(f"  Goal:      {goal}")
    print(f"  Stack:     {stack or 'architect will decide'}")
    if has_code and protected:
        print(f"  Protected: {', '.join(protected)}")
    print(f"  Budget:    ${budget:.2f}")
    print(f"  Approval:  {approval_mode}")
    print("  " + "─" * 42 + "\n")

    if not questionary.confirm("  Confirm and start?", default=True).ask():
        return

    # Persist so a later resume runs the same session, not the defaults.
    _persist_config(root, budget_limit=budget, approval_mode=approval_mode)

    print("\n  Calling the architect...\n")
    config = load_config(
        root, {"budget_limit": budget, "approval_mode": approval_mode}
    )
    orch = Orchestrator(config)
    orch.init_project(
        goal=goal, stack=stack, context=context, protected=protected
    )
    _run_with_tui(orch)


_STACK_MARKERS = {
    "pyproject.toml": "Python",
    "package.json": "Node",
    "go.mod": "Go",
    "Cargo.toml": "Rust",
    "Gemfile": "Ruby",
}


def _detect_stack(context: str) -> str:
    for marker, name in _STACK_MARKERS.items():
        if marker in context:
            return f"{name} ({marker})"
    return ""


def run_orchestrator_loop(orch: "Orchestrator", app) -> None:
    """Drive the orchestrator for the life of the TUI, restarts included.

    The TUI is NOT torn down when a run returns. Quitting on exit destroyed
    the transcript at the moment it mattered most: a run that stopped on an
    API error flashed the reason and vanished.

    "Ended" is also not final. A run that finished its plan can be handed more
    work with `/do`, which wakes this loop — otherwise the task lands in
    `current_task.md` and sits there, because the process that reads it has
    already stopped.
    """
    while True:
        try:
            orch.run()
            app.session_ended("Session ended")
        except Exception as e:
            log.exception("orchestrator failed")
            app.session_ended(f"Stopped: {e}")

        if not app.wait_for_restart():
            return
        orch.store.update_session(status="idle")


def _cmd_sessions(args, root: Path) -> None:
    from .link.terminal import cmd_sessions

    cmd_sessions(args, root)


def _cmd_attach(args, root: Path) -> None:
    from .link.terminal import cmd_attach

    cmd_attach(args, root)


def _link_enabled(link: bool) -> bool:
    return link and os.environ.get("AIMANDSHOOT_LINK", "1").lower() not in ("0", "false", "no", "off")


def _run_with_tui(orch: "Orchestrator", link: bool = True) -> None:
    """Launch the TUI with the orchestrator running in a background thread."""
    from .ui.tui import AimandshootApp

    app = AimandshootApp()
    app.set_session_config(orch.config)  # the settings screen edits this object
    app.set_dashboard(orch.dashboard)  # so a budget change reaches the status bar

    handle = None
    if _link_enabled(link):
        # Lets the Mac app or `aimandshoot attach` find and drive this session.
        from .link.attach import start_link

        handle = start_link(orch, app=app)

    t = threading.Thread(target=run_orchestrator_loop, args=(orch, app), daemon=True)
    t.start()
    try:
        app.run()
    finally:
        if handle is not None:
            handle.close()


if __name__ == "__main__":
    main()
