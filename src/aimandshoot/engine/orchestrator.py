"""
orchestrator.py — The main loop for aimandshoot.

Wires together every module built in phases 1–11:
  plan_store   → session state and plan files
  assembler    → builds prompts from plan store
  router       → calls Opus or Sonnet
  parser       → extracts structured XML from responses
  tools        → read_file, write_file, str_replace, run_bash, list_files
  approvals    → human-in-the-loop gate
  snapshots    → rollback
  audit        → token tracking and budget enforcement
  tests_runner → auto-test after file writes
  sandbox      → dry-run mode and Ctrl+C handler
  dashboard    → live terminal display
  workers      → parallel Sonnet execution

The orchestrator is stateless between turns — all state lives in the
plan store (filesystem). A session can be paused and resumed in a new
process with no loss of context.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

from ..ui.approvals import (
    Decision,
    TurnSummary,
    make_file_diff,
    request_approval,
)
from ..prompts.assembler import AssemblerConfig, assemble_opus_replan_prompt, assemble_prompt
from ..state.audit import (
    BudgetExceededError,
    enforce_budget,
    record_turn_cost,
)
from ..ui.dashboard import Dashboard
from ..log import get_logger
from ..prompts.parser import ParseError, parse_response
from ..prompts.structured import (
    SUBMIT_PLAN,
    SUBMIT_PLAN_TOOL,
    SUBMIT_REPLAN,
    SUBMIT_REPLAN_TOOL,
    SUBMIT_TURN,
    SUBMIT_TURN_TOOL,
    StructuredOutputError,
    parse_plan_submission,
    parse_replan_submission,
    parse_turn_submission,
    plan_from_legacy_init_xml,
    plan_from_legacy_replan_xml,
)
from ..state.plan_store import PlanStore
from ..providers.router import (
    OPUS,
    SONNET,
    AuthError,
    ModelConversation,
    RouterConfig,
    RouterError,
    ToolResultMessage,
    effort_params,
)
from .sandbox import (
    InterruptChoice,
    handle_interrupt,
    install_interrupt_handler,
    is_interrupt_pending,
    remove_interrupt_handler,
)
from ..state.snapshots import RollbackError, rollback_last
from .tests_runner import (
    build_retry_context,
    get_retry_status,
    record_failure,
    reset_retry,
    run_tests,
)
from ..tools.base import ToolConfig, resolve as resolve_tool_path, root_check
from .context import DEFAULT_BUDGET_TOKENS, TurnContext
from .context_store import (
    CONTEXT_TOOL_NAMES,
    CONTEXT_TOOL_SCHEMAS,
    ContextStore,
    ContextStoreError,
)
from ..tools.list_files import list_files
from ..tools.read_file import read_file
from ..tools.run_bash import run_bash
from ..tools.schemas import builder_tool_schemas
from ..tools.str_replace import str_replace
from ..tools.write_file import write_file

log = get_logger(__name__)

_TASK_LINE_RE = re.compile(r"^[ \t]*-\s+\[([x> ])\]\s*(.*)$", re.MULTILINE)

# How the architect returns a plan at init. The plan is a structured
# submission (prompts/structured.py), not XML the engine scrapes back out.
_SUBMIT_PLAN_INSTRUCTIONS = (
    "Finish by calling the submit_plan tool exactly once with:\n"
    "  stack         detected stack, e.g. Python/FastAPI/pytest\n"
    "  test_command  e.g. python -m pytest tests/ -x -q (empty string if none)\n"
    "  master_plan   full master_plan.md content (markdown)\n"
    "  phases        every phase: number, title, optional notes, and tasks —\n"
    "                each task is {description, optional details, done}\n"
    "  next_task     name and description of the first task to execute\n"
    "If submit_plan is rejected, read the errors, fix them and call it again."
)


def _rejection_message(err: StructuredOutputError) -> str:
    """What a model is told when its submission fails validation — every
    problem at once, so one correction can fix them all."""
    lines = [f"{err.tool} rejected — fix these and call {err.tool} again:"]
    lines += [f"- {p}" for p in err.problems]
    return "\n".join(lines)


def _response_chars(response) -> int:
    """Chars a model response leaves in the conversation history: its text
    plus every tool call's input (a write_file's content stays there too)."""
    total = len(getattr(response, "text", "") or "")
    for tc in getattr(response, "tool_calls", None) or []:
        try:
            total += len(json.dumps(tc.input or {}))
        except (TypeError, ValueError):
            total += len(str(tc.input))
    return total


def _checkbox_tasks(text: str) -> list:
    """The task texts of a subplan, with checkbox state and spacing removed —
    the identity of a task list, used to tell a progress report from a
    rewrite."""
    return [" ".join(m.group(2).split()) for m in _TASK_LINE_RE.finditer(text)]


def _merge_subplan_states(current: str, update: str) -> Optional[tuple]:
    """Apply the checkbox *states* of `update` onto the task list in `current`.

    A builder reports progress, so an update may move boxes but never define
    what the boxes are — the task list itself belongs to the architect. This
    merges rather than replaces, which keeps that invariant while accepting
    the shape live models actually send: a *partial* list naming only the
    tasks whose state changed. (Whole-file replacement rejected those, so a
    model verifying "these three are already done" was told to get lost and
    the run stalled.) Every task text in the update must already exist on
    disk — one that does not is an invented or stale list, and the whole
    update is refused.

    Regressions are ignored: a builder may report a task finished, never
    un-finish one. Returns (merged_text, newly_ticked_count), or None when the
    update is not a valid progress report.
    """
    states = {}
    for m in _TASK_LINE_RE.finditer(update):
        states[" ".join(m.group(2).split())] = m.group(1)
    if not states:
        return None

    on_disk = set(_checkbox_tasks(current))
    unknown = [t for t in states if t not in on_disk]
    if unknown:
        log.warning("subplan update names %d task(s) not on disk: %r", len(unknown), unknown[:3])
        return None

    _RANK = {" ": 0, ">": 1, "x": 2}
    ticked = 0
    lines = current.splitlines(keepends=True)
    for i, line in enumerate(lines):
        m = _TASK_LINE_RE.match(line.rstrip("\n"))
        if not m:
            continue
        new_state = states.get(" ".join(m.group(2).split()))
        old_state = m.group(1)
        if new_state is None or _RANK[new_state] <= _RANK[old_state]:
            continue
        # Rewrite only the state character — the task's text, indentation and
        # position on disk are preserved exactly as the architect wrote them.
        head, _, tail = line.partition(f"[{old_state}]")
        lines[i] = f"{head}[{new_state}]{tail}"
        if new_state == "x":
            ticked += 1
    return "".join(lines), ticked

# ---------------------------------------------------------------------------
# OrchestratorConfig
# ---------------------------------------------------------------------------


class OrchestratorConfig:
    """All runtime configuration for one session."""

    def __init__(
        self,
        root: Path,
        api_key: Optional[str] = None,
        approval_mode: str = "manual",
        sandbox: bool = False,
        budget_limit: float = 10.0,
        alert_threshold: float = 7.0,
        test_command: str = "",
        test_timeout: int = 120,
        test_required: bool = False,
        whitelist: Optional[list] = None,
        max_file_bytes: int = 1_000_000,
        max_retries: int = 3,
        max_output_tokens: Optional[int] = None,
        dashboard_enabled: bool = True,
        architect_model: str = OPUS,
        builder_model: str = SONNET,
        effort: str = "medium",
        context_depth: int = 1,
        bash_allow: Optional[list] = None,
        bash_sandbox: str = "auto",
        bash_network: bool = False,
        context_budget_tokens: int = DEFAULT_BUDGET_TOKENS,
        context_notes: bool = True,
    ):
        self.root = Path(root)
        self.api_key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        self.approval_mode = approval_mode
        self.sandbox = sandbox
        self.budget_limit = budget_limit
        self.alert_threshold = alert_threshold
        self.test_command = test_command
        self.test_timeout = test_timeout
        self.test_required = test_required
        self.whitelist = whitelist or []
        self.max_file_bytes = max_file_bytes
        self.max_retries = max_retries
        # None → the effort preset decides the output cap; an explicit value
        # (config.yaml max_output_tokens) overrides the preset.
        self.max_output_tokens = max_output_tokens
        self.dashboard_enabled = dashboard_enabled
        # Which model plans (architect) and which executes (builder).
        # Set both to the same model for single-model operation (e.g. Gemini).
        self.architect_model = architect_model
        self.builder_model = builder_model
        # Live-tunable session knobs (the TUI config panel mutates these; the
        # engine reads them fresh each turn, so changes apply next turn).
        self.effort = effort
        self.context_depth = context_depth
        # Shell policy. None = unspecified (take the built-in allowlist); an
        # explicit [] disables the shell. Deny by default either way.
        self.bash_allow = bash_allow
        # Kernel confinement for builder commands. Distinct from `sandbox`
        # above, which is dry-run mode — see tools/confinement.py.
        self.bash_sandbox = bash_sandbox
        self.bash_network = bash_network
        # Context management (engine/context.py, engine/context_store.py).
        # context_budget_tokens: estimated tokens a builder turn may resend
        # before its oldest large tool results are elided. context_notes:
        # offer the builder save_context / fetch_context.
        self.context_budget_tokens = context_budget_tokens
        self.context_notes = context_notes


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


class Orchestrator:
    """The central controller. Runs the main loop for one session."""

    def __init__(self, config: OrchestratorConfig) -> None:
        self.config = config
        self.store = PlanStore(config.root)
        self.dashboard = Dashboard(
            budget_limit=config.budget_limit,
            enabled=config.dashboard_enabled,
        )
        self._files_written_this_turn: list[str] = []
        # Notes the builder saves and fetches across turns and runs. A note
        # may only link to a file the read tool could read.
        self.context_store = ContextStore(
            config.root,
            path_guard=lambda p: root_check(
                SimpleNamespace(root=Path(config.root)), p
            ),
        )
        # Bookkeeping for the current builder turn's conversation.
        self._turn_ctx = TurnContext(config.context_budget_tokens)
        # Doublings applied to the output cap after truncated responses;
        # reset to 0 on the next successfully parsed response.
        self._output_token_boost: int = 0

    #: Hard ceiling for the truncation-boosted output cap.
    _OUTPUT_CAP_CEILING = 32768
    #: Max model calls answering tool requests within one builder turn.
    _MAX_TOOL_ITERATIONS = 12
    #: Longest read_file content returned to the model (chars).
    _TOOL_READ_CAP = 30_000
    #: Longest run_bash output tail returned to the model (chars).
    _TOOL_OUTPUT_TAIL = 4_000

    def _router_config(self) -> RouterConfig:
        """Build a per-call RouterConfig from the live session config.

        The effort preset sets the output cap and thinking budget; an explicit
        max_output_tokens in config.yaml overrides the preset's cap. A pending
        truncation boost doubles the cap (up to _OUTPUT_CAP_CEILING) so the
        retry of a MAX_TOKENS-truncated response has room to finish."""
        params = effort_params(self.config.effort)
        max_tokens = self.config.max_output_tokens or params["max_tokens"]
        max_tokens = min(
            max_tokens * (2**self._output_token_boost), self._OUTPUT_CAP_CEILING
        )
        return RouterConfig(
            max_tokens=max_tokens,
            thinking_budget=params["thinking_budget"],
        )

    @staticmethod
    def _is_truncated(response) -> bool:
        """True when the model stopped because it hit the output-token cap."""
        if response is None:
            return False
        return (response.stop_reason or "").upper() in ("MAX_TOKENS", "LENGTH")

    #: Correction rounds an architect gets after a rejected submission.
    _MAX_SUBMIT_REPAIRS = 1

    def _architect_submission(self, prompt: str, tool: dict, parse, turn: int):
        """One architect call that should end in a call to `tool`.

        The architect gets a conversation with exactly one tool — its
        submission tool — and the input it submits is validated by `parse`
        (prompts/structured.py). An invalid submission is answered with the
        validation errors so the architect can correct it, up to
        `_MAX_SUBMIT_REPAIRS` times; a truncated one is not, because the same
        cap would cut the correction off too.

        Returns a namespace with `plan` (None when the architect answered in
        text instead — the caller falls back to the legacy XML parser),
        `response` (the last model response) and `cost` (all calls summed).
        Raises RouterError/AuthError from the router, and StructuredOutputError
        (with `.response` attached) when no valid submission arrives.
        """
        router_cfg = self._router_config()
        router_cfg.tools = [tool]
        convo = ModelConversation(
            self.config.architect_model,
            config=router_cfg,
            api_key=self.config.api_key,
        )
        response = convo.start(prompt)
        cost = self._record_architect_call(turn, response)

        repairs = 0
        while True:
            call = next((tc for tc in response.tool_calls if tc.name == tool["name"]), None)
            if call is None:
                return SimpleNamespace(plan=None, response=response, cost=cost)
            try:
                plan = parse(call.input)
            except StructuredOutputError as e:
                self._audit_structured(tool["name"], "rejected", e.problems)
                if repairs >= self._MAX_SUBMIT_REPAIRS or self._is_truncated(response):
                    e.response = response
                    raise
                repairs += 1
                self.dashboard.print(
                    f"[yellow]Architect's {tool['name']} was rejected "
                    f"({len(e.problems)} problem(s)) — asking for a correction.[/yellow]"
                )
                response = convo.send_tool_results(
                    [
                        ToolResultMessage(
                            tc.id,
                            tc.name,
                            _rejection_message(e)
                            if tc is call
                            else f"Unknown tool {tc.name!r} — only {tool['name']} is available.",
                            is_error=True,
                        )
                        for tc in response.tool_calls
                    ]
                )
                cost += self._record_architect_call(turn, response)
                continue
            self._audit_structured(tool["name"], "structured")
            return SimpleNamespace(plan=plan, response=response, cost=cost)

    def _record_architect_call(self, turn: int, response) -> float:
        record_turn_cost(
            self.store,
            turn,
            self.config.architect_model,
            response.input_tokens,
            response.output_tokens,
            response.cost,
            response.cache_write_tokens,
            response.cache_read_tokens,
        )
        return response.cost

    def _audit_structured(
        self, tool: str, outcome: str, problems: Optional[list] = None
    ) -> None:
        """Record which path a model's plan report took: "structured" (a
        valid submission), "rejected" (invalid, with the problems) or
        "legacy_xml" (no submission; the XML fallback parsed text). Watching
        this in audit.jsonl is how to tell when the fallback can be deleted."""
        payload: dict = {"tool": tool, "outcome": outcome}
        if problems:
            payload["problems"] = problems[:20]
        try:
            self.store.append_audit("structured_output", payload)
        except Exception:
            log.exception("failed to audit structured output")
        if outcome == "legacy_xml":
            log.warning("%s was not called — fell back to the legacy XML parser", tool)

    # ------------------------------------------------------------------
    # Public entry points
    # ------------------------------------------------------------------

    def init_project(
        self,
        goal: str,
        stack: str = "",
        protected: Optional[list[str]] = None,
        context: str = "",
    ) -> None:
        """Call Opus to decompose the goal into a master plan and subplans."""
        self._pending_protected = protected or []
        self.store.initialise()
        self.dashboard.start()
        self.dashboard.update_status(
            operation="calling architect to plan...",
            model=self.config.architect_model,
            status="running",
        )

        if context:
            stack_hint = f"\nDetected stack: {stack}" if stack else ""
            protected_note = (
                f"\nProtected paths (never read or write): {', '.join(protected)}"
                if protected
                else ""
            )
            prompt = (
                f"You are the Architect for aimandshoot.\n\n"
                f"The user wants to ADD TO or MODIFY an existing project.\n\n"
                f"GOAL: {goal}{stack_hint}{protected_note}\n\n"
                f"Here is the current state of the project:\n\n"
                f"{context}\n\n"
                f"Decompose the goal into a master plan and phase subplans that build on "
                f"the existing codebase. Preserve existing structure where possible.\n\n"
                f"RECONCILE THE PLAN WITH WHAT ALREADY EXISTS. The source above is "
                f"the project's real current state, so decide for every task you "
                f"write whether that code already satisfies it:\n"
                f"  already satisfied -> done: true\n"
                f"  still to be done  -> done: false\n"
                f"Each open task costs a full model turn, so leaving finished "
                f"work open makes the run spend turns rediscovering it. If the "
                f"existing code already meets the whole goal, say so in the master "
                f"plan and mark every task done.\n\n"
                f"Identify the test command for this project if not already obvious.\n\n"
                f"Common test commands:\n"
                f"  Python/pytest:     python -m pytest tests/ -x -q\n"
                f"  Node/Jest:         npm test\n"
                f"  Node/Vitest:       npx vitest run\n"
                f"  Go:                go test ./...\n"
                f"  Ruby/RSpec:        bundle exec rspec\n"
                f"  Rust:              cargo test\n\n"
                f"Give every task of a phase as its own entry in that "
                f"phase's tasks list — progress is tracked per task, so a "
                f"task that is really several steps should be several "
                f"entries.\n\n"
                f"{_SUBMIT_PLAN_INSTRUCTIONS}"
            )
        else:
            stack_hint = f"\nTech stack preference: {stack}" if stack else ""
            protected_note = (
                f"\nProtected paths (never read or write): {', '.join(protected)}"
                if protected
                else ""
            )
            prompt = (
                f"You are the Architect for aimandshoot.\n\n"
                f"Decompose this goal into a master plan and phase subplans.\n\n"
                f"GOAL: {goal}{stack_hint}{protected_note}\n\n"
                f"First, identify the best tech stack for this goal (language, framework, "
                f"key libraries). Then choose the appropriate test command for that stack.\n\n"
                f"Common test commands:\n"
                f"  Python/pytest:     python -m pytest tests/ -x -q\n"
                f"  Node/Jest:         npm test\n"
                f"  Node/Vitest:       npx vitest run\n"
                f"  Go:                go test ./...\n"
                f"  Ruby/RSpec:        bundle exec rspec\n"
                f"  Rust:              cargo test\n"
                f"  No tests yet:      (leave empty)\n\n"
                f"Give every task of a phase as its own entry in that "
                f"phase's tasks list — progress is tracked per task, so a "
                f"task that is really several steps should be several "
                f"entries.\n\n"
                f"{_SUBMIT_PLAN_INSTRUCTIONS}"
            )

        try:
            result = self._architect_submission(
                prompt, SUBMIT_PLAN_TOOL, parse_plan_submission, turn=0
            )
        except RouterError as e:
            self.dashboard.stop()
            raise RuntimeError(f"Failed to call architect for init: {e}") from e
        except StructuredOutputError as e:
            self.dashboard.stop()
            raise RuntimeError(
                f"The architect's plan did not match the plan schema: {e}"
            ) from e

        self.dashboard.print(
            f"[bold]Architect plan received.[/bold] Cost: ${result.cost:.4f}"
        )
        self.dashboard.stop()
        plan = result.plan
        if plan is None:
            # No submit_plan call — fall back to the pre-Phase-2 XML contract.
            plan = plan_from_legacy_init_xml(result.response.text)
            self._audit_structured(SUBMIT_PLAN, "legacy_xml")
        self._apply_init_plan(plan)
        self.store.update_session(status="idle", opus_call_count=1)

    def run(self) -> None:
        """Run the main loop. Resumes from current plan state."""
        if not self.store.is_initialised():
            raise RuntimeError("Project not initialised. Run 'aimandshoot init' first.")

        install_interrupt_handler()
        self.dashboard.start()
        self._seed_dashboard_from_session()
        self._report_confinement()

        try:
            self._main_loop()
        except BudgetExceededError as e:
            self.dashboard.update_status(status="error")
            self.dashboard.print(f"[bold red]Budget exceeded: {e}[/bold red]")
        except KeyboardInterrupt:
            self.dashboard.update_status(status="paused")
            self.dashboard.print("[yellow]Paused.[/yellow]")
        finally:
            remove_interrupt_handler()
            self.dashboard.stop()

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    def _report_confinement(self) -> None:
        """Say once, at the top of the run, whether commands are confined.

        Silence here would let a run that cannot confine anything look
        identical to one that can — and the difference is whether the builder
        can reach the network and the rest of the disk.
        """
        from ..tools.confinement import detect_backend

        if self.config.bash_sandbox == "off":
            self.dashboard.print(
                "[yellow]⚠ Shell confinement is off — commands run with your "
                "own privileges (allowlist only).[/yellow]"
            )
            return
        confinement = detect_backend()
        if confinement.active:
            net = "network allowed" if self.config.bash_network else "no network"
            self.dashboard.print(
                f"[dim]Shell commands confined ({confinement.backend}, {net}).[/dim]"
            )
        else:
            self.dashboard.print(
                f"[yellow]⚠ Shell commands are NOT confined — "
                f"{confinement.reason}. The allowlist is the only guard.[/yellow]"
            )

    def _seed_dashboard_from_session(self) -> None:
        """Show what the session has already spent, not what this process has.

        The dashboard's counters start at zero and are only ever set by the
        code paths that increment them, so a resumed session displayed
        "Architect 0 calls" and no cost however many turns it had behind it.
        """
        session = self.store.read_session()
        usage = session.get("token_usage") or {}
        self.dashboard.update_status(
            turn=session.get("turn", 0),
            opus_call_count=session.get("opus_call_count", 0),
            session_cost=usage.get("total_cost", 0.0),
        )

    def _sync_dashboard_plan(self) -> None:
        from ..ui.dashboard import parse_plan_for_dashboard

        session = self.store.read_session()
        active_phase = session.get("active_phase")
        active_task = self._get_task_name()

        subplan_texts = {
            p: self.store.read_subplan(p) for p in self.store.list_subplans()
        }
        phases = parse_plan_for_dashboard(
            self.store.read_master_plan(),
            subplan_texts,
            active_phase=active_phase,
            active_task=active_task,
        )
        # The state panel renders status + plan progress together; the old
        # separate task-queue window is covered by the plan's active phase.
        self.dashboard.update_plan(
            phases=phases,
            active_phase=active_phase,
            active_task=active_task,
        )

    def _main_loop(self) -> None:
        # Inject store into TUI so human notes can be written directly
        from ..ui.tui import get_app

        app = get_app()
        if app is not None:
            app.set_store(self.store)

        while True:
            self._sync_dashboard_plan()

            # Budget check
            status = enforce_budget(
                self.store,
                self.config.budget_limit,
                self.config.alert_threshold,
            )
            if status.at_alert:
                self.dashboard.print(
                    f"[yellow]⚠ Budget alert: ${status.session_cost:.4f} of "
                    f"${status.budget_limit:.2f} used.[/yellow]"
                )

            # Interrupt check
            if is_interrupt_pending():
                result = handle_interrupt(self._files_written_this_turn)
                if result.choice == InterruptChoice.PAUSE:
                    self.store.update_session(status="paused")
                    break
                elif result.choice == InterruptChoice.ABORT_ROLLBACK:
                    self._rollback_current_turn()
                    break
                elif result.choice == InterruptChoice.ABORT_KEEP:
                    break
                # CONTINUE — fall through

            # A task queued with /do is promoted here, before the completion
            # check — so a task typed while the last turn was finishing starts
            # a turn instead of arriving to a loop that has already exited.
            self._promote_human_task()

            # Check for work
            current_task = self.store.read_current_task()
            if not current_task.strip():
                self.dashboard.print(
                    "[green]No current task — session complete.[/green]"
                )
                self.store.update_session(status="complete")
                break

            should_continue = self._execute_turn()
            if not should_continue:
                break

    def _promote_human_task(self) -> None:
        """Make a task queued with `/do` the current task.

        The human writes to `plans/human_task.md` from the UI thread; only the
        loop moves it into `current_task.md`, and only between turns. That
        separation is the whole fix: `_finalise_turn` rewrites the current task
        unconditionally, so when both writers shared the file a `/do` typed
        during a turn was overwritten and the run reported itself complete
        with the human's task already gone.
        """
        pending = self.store.read_human_task()
        if not pending:
            return
        self.store.write_current_task(pending)
        self.store.clear_human_task()
        self.store.update_session(current_task_source="human")
        first_line = next(
            (ln.strip() for ln in pending.splitlines() if ln.strip()), pending
        )
        self.dashboard.print(f"[blue]▶ human task:[/blue] {first_line[:80]}")

    # ------------------------------------------------------------------
    # Turn execution
    # ------------------------------------------------------------------

    def _execute_turn(self) -> bool:
        """Execute one Sonnet turn. Returns True to continue, False to stop."""
        turn = self.store.increment_turn()
        self._files_written_this_turn = []
        self.context_store.begin_turn()
        self._turn_ctx = ctx = TurnContext(self.config.context_budget_tokens)

        task_name = self._get_task_name()
        retry_status = get_retry_status(self.store, task_name, self.config.max_retries)

        # Retries exhausted → escalate to Opus
        if retry_status.exhausted:
            return self._escalate_to_opus(task_name, retry_status.history)

        session = self.store.read_session()
        self.dashboard.update_status(
            turn=turn,
            model=self.config.builder_model,
            operation="assembling prompt...",
            status="running",
            retry_count=sum(
                v.get("count", 0) if isinstance(v, dict) else v
                for v in session.get("retry_counts", {}).values()
            ),
        )

        # Build prompt
        retry_ctx = build_retry_context(retry_status)
        assembler_cfg = AssemblerConfig(
            extra_constraints=retry_ctx or "",
            recent_turns=self.config.context_depth,
            saved_context_index=(
                self.context_store.index_lines() if self.config.context_notes else None
            ),
        )
        assembled = assemble_prompt(self.store, role="sonnet", config=assembler_cfg)

        self.dashboard.update_status(operation="calling builder...")

        # Call model — a builder turn is a native tool-use conversation: the
        # model reads and edits files via tools, sees every result (including
        # rejection reasons, so it can correct itself mid-turn), and finishes
        # by calling submit_turn with its structured plan report.
        tool_cfg = self._make_tool_config(turn)
        file_diffs: list = []
        parsed = None
        submit_problems: list = []
        try:
            router_cfg = self._router_config()
            router_cfg.tools = (
                builder_tool_schemas(self.config.bash_allow)
                + (list(CONTEXT_TOOL_SCHEMAS) if self.config.context_notes else [])
                + [SUBMIT_TURN_TOOL]
            )
            convo = ModelConversation(
                self.config.builder_model,
                config=router_cfg,
                api_key=self.config.api_key,
            )
            opening = assembled.dynamic_text or assembled.text
            response = convo.start(opening, cached_blocks=assembled.cached_blocks)
            ctx.on_prompt(
                len(opening) + sum(len(b) for b in (assembled.cached_blocks or []))
            )
            ctx.on_model_output(_response_chars(response))
            self._record_builder_call(turn, response)

            iterations = 0
            while response.tool_calls and iterations < self._MAX_TOOL_ITERATIONS:
                # File tools run first, in order; a submission in the same
                # response is judged after them, so it reports on the
                # finished work.
                work = [tc for tc in response.tool_calls if tc.name != SUBMIT_TURN]
                submits = [tc for tc in response.tool_calls if tc.name == SUBMIT_TURN]
                results = {
                    id(tc): self._run_builder_tool(tc, tool_cfg, turn, file_diffs)
                    for tc in work
                }
                if submits:
                    try:
                        parsed = parse_turn_submission(submits[-1].input)
                    except StructuredOutputError as e:
                        submit_problems = e.problems
                        self._audit_structured(SUBMIT_TURN, "rejected", e.problems)
                        if self._is_truncated(response):
                            break  # cut off mid-submission — handled below
                        for tc in submits:
                            results[id(tc)] = ToolResultMessage(
                                tc.id, tc.name, _rejection_message(e), is_error=True
                            )
                            ctx.other_result(tc.id, tc.name, results[id(tc)].output)
                    else:
                        self._audit_structured(SUBMIT_TURN, "structured")
                        break
                iterations += 1
                ordered = [results[id(tc)] for tc in response.tool_calls]
                if iterations >= self._MAX_TOOL_ITERATIONS:
                    ordered[-1].output += (
                        "\n\n[Tool budget for this turn is exhausted — call "
                        "submit_turn now, no more file tool calls.]"
                    )
                # Elide superseded / over-budget results already in the
                # conversation (only where the conversation supports it).
                ctx.apply(convo)
                response = convo.send_tool_results(ordered)
                ctx.on_results_sent()
                ctx.on_model_output(_response_chars(response))
                self._record_builder_call(turn, response)
                # A runaway tool loop must not burn the session budget
                # silently between the per-turn checks in the main loop.
                enforce_budget(
                    self.store,
                    self.config.budget_limit,
                    self.config.alert_threshold,
                )
            else:
                # Loop ended without breaking: the final response may carry a
                # submission the cap stopped us answering — accept it if valid,
                # but only on its own: file tools beside it never ran, so a
                # report on their work would be a report on nothing.
                last_submits = [tc for tc in response.tool_calls if tc.name == SUBMIT_TURN]
                if last_submits and len(last_submits) == len(response.tool_calls):
                    try:
                        parsed = parse_turn_submission(last_submits[-1].input)
                        self._audit_structured(SUBMIT_TURN, "structured")
                    except StructuredOutputError as e:
                        submit_problems = e.problems
                        self._audit_structured(SUBMIT_TURN, "rejected", e.problems)
        except AuthError as e:
            # Retrying or replanning cannot fix a rejected credential — stop
            # the run and say why, without spending the task's retry budget.
            log.error("authentication failed on turn %d: %s", turn, e)
            self._discard_unapproved_writes()
            self._abort(f"Authentication failed — {e}")
            return False
        except RouterError as e:
            log.error("router error on turn %d: %s", turn, e)
            record_failure(self.store, task_name, f"Router error: {e}")
            self.dashboard.print(f"[red]Router error: {e}[/red]")
            self._discard_unapproved_writes()
            return True

        usage = ctx.usage.as_dict()
        self.store.append_audit("context_usage", {"turn": turn, **usage})
        if usage["model_calls"] > 1:
            avoided = (
                f", ~{usage['est_tokens_avoided']:,} avoided"
                if usage["est_tokens_avoided"] else ""
            )
            self.dashboard.print(
                f"[dim]context: {usage['model_calls']} builder calls, "
                f"~{usage['est_tokens_resent']:,} tokens sent{avoided}[/dim]"
            )

        if parsed is None and response.tool_calls:
            if submit_problems and self._is_truncated(response):
                reason = (
                    "Response truncated at the output-token cap mid-submit_turn "
                    f"({response.output_tokens} output tokens). The cap has been "
                    "raised for the retry — keep the response focused."
                )
                self._output_token_boost = min(self._output_token_boost + 1, 2)
            elif submit_problems:
                reason = (
                    f"submit_turn was still invalid after {self._MAX_TOOL_ITERATIONS} "
                    "tool iterations: " + "; ".join(submit_problems)
                )
            else:
                reason = (
                    f"Used all {self._MAX_TOOL_ITERATIONS} tool iterations without "
                    "calling submit_turn."
                )
            record_failure(self.store, task_name, reason)
            self.dashboard.print(
                "[red]Builder ended the turn without a valid submit_turn — "
                "retrying the task.[/red]"
            )
            self._discard_unapproved_writes()
            return True

        # Parse — a valid submission is already parsed; plain text means the
        # model skipped submit_turn, and the legacy XML parser is the fallback.
        if parsed is not None:
            self._output_token_boost = 0
        else:
            self.dashboard.update_status(operation="parsing response...")
            try:
                parsed = parse_response(response.text)
                self._output_token_boost = 0
                self._audit_structured(SUBMIT_TURN, "legacy_xml")
            except ParseError as e:
                if self._is_truncated(response):
                    self._output_token_boost = min(self._output_token_boost + 1, 2)
                    record_failure(
                        self.store,
                        task_name,
                        "Response truncated at the output-token cap "
                        f"({response.output_tokens} output tokens, "
                        f"stop_reason={response.stop_reason}). The cap has been "
                        "raised for the retry — keep the response focused.",
                    )
                    self.dashboard.print(
                        f"[yellow]Response truncated at the output-token cap "
                        f"(stop_reason={response.stop_reason}) — raising the cap "
                        f"and retrying.[/yellow]"
                    )
                else:
                    record_failure(
                        self.store,
                        task_name,
                        f"No submit_turn call, and the text reply was not "
                        f"parseable either: {e}. Finish every turn by calling "
                        "submit_turn.",
                    )
                    self.dashboard.print(
                        f"[red]No submit_turn and unparseable reply: {e}[/red]"
                    )
                self._discard_unapproved_writes()
                return True

        # Legacy fallback: the tool loop is the primary path for file work,
        # but a model that still emits inline <write_file>/<str_replace>
        # blocks in a text reply gets them applied too. Never for a
        # structured submission — its summary is prose, and code quoted in
        # it must not turn into a write.
        if not getattr(parsed, "structured", False):
            file_diffs += self._apply_file_changes(turn, parsed)
        if not file_diffs:
            log.info(
                "Turn %d made no file changes — task_result head: %s",
                turn,
                parsed.task_result.raw[:200],
            )
            # Writing nothing is the *correct* answer when the code already
            # satisfies the task — a plan built against a codebase it could
            # not read is full of such tasks. Ticking an open box is what
            # separates that from a turn that simply achieved nothing.
            verified = self._claims_verified_progress(parsed)
            if verified:
                self.dashboard.print(
                    f"[dim]No file changes — {verified} task(s) verified as "
                    f"already satisfied by the existing code.[/dim]"
                )
            elif self.config.approval_mode == "auto":
                # Nobody is watching in auto mode, and with no test command
                # `tests_passed` is None — so a turn that wrote nothing while
                # claiming the phase was finished used to sail through the
                # gate and tick a checkbox. Treat it as a failed attempt.
                record_failure(
                    self.store,
                    task_name,
                    "Reported completion but changed no files.",
                )
                self.dashboard.print(
                    f"[yellow]No file changes this turn — not advancing the "
                    f"plan (retry {retry_status.attempt}/"
                    f"{self.config.max_retries}).[/yellow]"
                )
                return True
            else:
                self.dashboard.print(
                    "[yellow]This turn changed no files — approving it will "
                    "still advance the plan.[/yellow]"
                )

        # Run tests
        test_result = None
        tests_passed = None
        if self._files_written_this_turn:
            self.dashboard.update_status(operation="running tests...")
            test_result = run_tests(
                self.config.root,
                command=self.config.test_command,
                timeout=self.config.test_timeout,
                sandbox=self.config.sandbox,
            )
            tests_passed = test_result.passed
            if not tests_passed and self.config.test_required:
                snippet = (test_result.output or "")[-500:]
                record_failure(self.store, task_name, f"Tests failed:\n{snippet}")
                self.dashboard.print(
                    f"[red]Tests failed — retry "
                    f"{retry_status.attempt}/{self.config.max_retries}[/red]"
                )
                return True

        # Approval gate
        summary = TurnSummary(
            turn=turn,
            what_was_done=parsed.outcome_summary.what_was_done or "",
            next_task=parsed.plan_diff.next_task,
            file_diffs=file_diffs,
            test_result=test_result.output[:1000] if test_result else None,
            tests_passed=tests_passed,
            plan_diff_text=parsed.plan_diff.raw,
            is_opus_update=False,
            retry_count=retry_status.attempt - 1,
        )

        self.dashboard.update_status(operation="waiting for approval...")
        self.dashboard.stop()
        approval = request_approval(summary, self.config.approval_mode)
        self.dashboard.start()

        if approval.decision == Decision.APPROVE:
            self._finalise_turn(
                turn, task_name, parsed,
                tests_passed=tests_passed, decision="approve",
            )
            if approval.approve_note:
                # After finalising, never before: `_finalise_turn` clears the
                # note the turn just consumed, so a note written earlier would
                # be erased on its way out.
                self.store.write_human_note(approval.approve_note)
                self.dashboard.print(
                    f"[green]✎ note for the next turn:[/green] "
                    f"{approval.approve_note[:80]}"
                )
            return True

        elif approval.decision == Decision.REJECT:
            note = approval.reject_note or "rejected by human"
            record_failure(self.store, task_name, f"Human rejected: {note}")
            self._rollback_current_turn()
            return True

        # Custom decision from TUI command palette
        elif getattr(approval, "raw_decision", None) == "rollback_confirmed":
            self._rollback_current_turn()
            return True

        elif approval.decision == Decision.EDIT:
            if approval.edited_files:
                for path_str, content in approval.edited_files.items():
                    self._write_file_direct(turn, path_str, content)
            self._finalise_turn(
                turn, task_name, parsed,
                tests_passed=tests_passed, decision="edit (human-modified files)",
            )
            return True

        elif approval.decision == Decision.PAUSE:
            self.store.update_session(status="paused")
            return False

        elif approval.decision == Decision.REPLAN:
            return self._escalate_to_opus(
                task_name,
                retry_status.history,
                trigger="human_replan",
                reason=approval.replan_reason or "",
            )

        return True

    # ------------------------------------------------------------------
    # Opus escalation
    # ------------------------------------------------------------------

    def _escalate_to_opus(
        self,
        task_name: str,
        failure_history: list,
        trigger: str = "retry_exhausted",
        reason: str = "",
    ) -> bool:
        session = self.store.read_session()
        opus_count = session.get("opus_call_count", 0) + 1
        self.store.update_session(opus_call_count=opus_count)

        self.dashboard.update_status(
            model=self.config.architect_model,
            operation="replanning...",
            opus_call_count=opus_count,
        )
        if reason:
            self.dashboard.print(f"[blue]Replanning — {reason[:120]}[/blue]")

        # The trigger tells the architect what kind of call this is. A human
        # asking for a different direction used to arrive labelled
        # "retry_exhausted" — indistinguishable from a builder that failed
        # three times, so the architect rebuilt the plan it already had.
        assembled = assemble_opus_replan_prompt(
            self.store,
            trigger=trigger,
            failure_history=failure_history,
            reason=reason,
        )

        turn = self.store.read_session().get("turn", 0)
        try:
            result = self._architect_submission(
                assembled.text, SUBMIT_REPLAN_TOOL, parse_replan_submission, turn=turn
            )
        except AuthError as e:
            log.error("authentication failed during escalation: %s", e)
            self._abort(f"Authentication failed — {e}")
            return False
        except RouterError as e:
            log.error("architect call failed: %s", e)
            self._abort(f"Architect call failed — {e}")
            return False
        except StructuredOutputError as e:
            if self._is_truncated(getattr(e, "response", None)):
                # Cut off mid-submission: a bigger cap fixes it, a correction
                # round at the same cap would not.
                self._output_token_boost = min(self._output_token_boost + 1, 2)
                self.dashboard.print(
                    "[yellow]Architect replan truncated at the output-token "
                    "cap — raising the cap and retrying the escalation.[/yellow]"
                )
                return True  # retries stay exhausted → escalates again
            # A submission that is still wrong after its correction round is
            # never written — a half-valid plan poisons every later prompt.
            self.dashboard.print(
                f"[red]Architect replan did not match the replan schema "
                f"({e}) — keeping the current plan and stopping. Review and "
                "resume.[/red]"
            )
            return False
        response = result.response

        # Show replan summary in TUI status panel
        snippet = (
            result.plan.summary if result.plan is not None else response.text
        )[:500].replace("\n", " ")
        self.dashboard.update_status(operation=f"Architect replan ready: {snippet[:80]}")

        # The approval decision already came through the TUI (key 'o' + y/n confirm)
        # so we auto-apply here — user already confirmed in the TUI before this ran
        # (decision 'o' only reaches here after TUI replan confirmation)

        active_phase = self.store.read_session().get("active_phase", 1)
        plan = result.plan
        if plan is None:
            try:
                # No submit_replan call — the pre-Phase-2 XML contract.
                plan = plan_from_legacy_replan_xml(response.text, active_phase)
                self._audit_structured(SUBMIT_REPLAN, "legacy_xml")
            except ParseError as e:
                # Never write an unparseable response into the plan store — a raw
                # dump as current_task.md poisons every later prompt.
                log.warning(
                    "Architect replan unparseable (stop_reason=%s): %s",
                    response.stop_reason,
                    response.text[:500],
                )
                if self._is_truncated(response):
                    self._output_token_boost = min(self._output_token_boost + 1, 2)
                    self.dashboard.print(
                        "[yellow]Architect replan truncated at the output-token "
                        "cap — raising the cap and retrying the escalation.[/yellow]"
                    )
                    return True  # retries stay exhausted → escalates again
                self.dashboard.print(
                    f"[red]Architect replan unparseable ({e}) — keeping the "
                    "current task and stopping. Review and resume.[/red]"
                )
                return False

        self._output_token_boost = 0
        if plan.master_plan:
            self.store.write_master_plan(plan.master_plan)
        for phase in plan.phases:
            self.store.write_subplan(phase.number, phase.markdown)
        if plan.next_task:
            self.store.write_current_task(plan.next_task)

        reset_retry(self.store, task_name)
        return True

    # ------------------------------------------------------------------
    # File operations
    # ------------------------------------------------------------------

    def _make_tool_config(self, turn: int) -> ToolConfig:
        session = self.store.read_session()
        return ToolConfig(
            root=self.config.root,
            whitelist=self.config.whitelist,
            protected=session.get("protected", []),
            sandbox=self.config.sandbox,
            max_file_bytes=self.config.max_file_bytes,
            bash_allow=self.config.bash_allow,
            bash_sandbox=self.config.bash_sandbox,
            bash_network=self.config.bash_network,
            snapshot_fn=lambda t, p: self.store.snapshot_file(t, p),
            turn=turn,
        )

    def _record_builder_call(self, turn: int, response) -> None:
        """Record cost + dashboard stats for one model call of the tool loop."""
        record_turn_cost(
            self.store,
            turn,
            self.config.builder_model,
            response.input_tokens,
            response.output_tokens,
            response.cost,
            response.cache_write_tokens,
            response.cache_read_tokens,
        )
        sc = self.store.read_session()["token_usage"]["total_cost"]
        self.dashboard.update_cost(session_cost=sc, turn_cost=response.cost)
        self.dashboard.update_status(
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
        )

    def _run_builder_tool(
        self, tc, tool_cfg: ToolConfig, turn: int, file_diffs: list
    ) -> ToolResultMessage:
        """Execute one model-requested tool call and package the result.

        Failures come back as is_error results — the model sees the reason
        and can correct itself within the same turn."""
        name = tc.name
        args = tc.input or {}
        path_str = str(args.get("path", "") or "")
        self.dashboard.update_status(
            operation=f"builder tool: {name} {path_str}".strip()
        )

        ctx = self._turn_ctx

        if name in CONTEXT_TOOL_NAMES:
            return self._run_context_tool(tc, turn)

        if name == "read_file":
            res = read_file(path_str, tool_cfg)
            output = res.output if res.ok else (res.error or "read failed")
            if res.ok and len(output) > self._TOOL_READ_CAP:
                output = output[: self._TOOL_READ_CAP] + "\n[... truncated ...]"
            if res.ok:
                output = ctx.read_result(
                    tc.id,
                    str(res.metadata.get("path") or path_str),
                    output,
                    display=path_str,
                )
            else:
                ctx.other_result(tc.id, name, output, path_str)
            return ToolResultMessage(tc.id, name, output, is_error=not res.ok)

        if name == "list_files":
            res = list_files(path_str, tool_cfg)
            output = (
                ctx.cap_listing(res.output) if res.ok else (res.error or "list failed")
            )
            ctx.other_result(tc.id, name, output, path_str)
            return ToolResultMessage(tc.id, name, output, is_error=not res.ok)

        if name == "run_bash":
            command = str(args.get("command", "") or "")
            res = run_bash(command, tool_cfg)
            # Every command goes into the append-only trail, allowed or not.
            # A transcript line scrolls away; "what did it actually run" has
            # to be answerable after the fact — that is how the browser launch
            # was caught, and only because someone was watching at the time.
            self.store.append_audit(
                "run_bash",
                {
                    "turn": turn,
                    "command": command,
                    "verdict": "refused" if res.blocked else ("ok" if res.ok else "failed"),
                    "exit_code": res.metadata.get("exit_code"),
                    # Which backend confined it, or "none". "Was that command
                    # actually confined?" must be answerable from the log
                    # rather than assumed from the config file.
                    "confined": res.metadata.get("confined", "none"),
                },
            )
            if res.blocked:
                log.warning("run_bash refused: %s — %s", command, res.error)
                self.dashboard.print(
                    f"[red]run_bash refused:[/red] {command[:70]}"
                )
            else:
                self.dashboard.print(f"[dim]run_bash: {command[:80]}[/dim]")
            tail = (res.output or "")[-self._TOOL_OUTPUT_TAIL:]
            if res.ok:
                out = tail or "(no output)"
                ctx.bash_result(tc.id, command, out)
                return ToolResultMessage(tc.id, name, out)
            out = ((res.error or "command failed") + "\n" + tail).strip()
            ctx.bash_result(tc.id, command, out)
            return ToolResultMessage(tc.id, name, out, is_error=True)

        if name in ("write_file", "str_replace"):
            before = ""
            target = self.config.root / path_str if path_str else None
            if target is not None and target.exists():
                try:
                    before = target.read_text(encoding="utf-8")
                except OSError:
                    pass
            if name == "write_file":
                content = str(args.get("content", "") or "")
                res = write_file(path_str, content, tool_cfg)
                after = content
            else:
                old_str = str(args.get("old_str", "") or "")
                new_str = str(args.get("new_str", "") or "")
                res = str_replace(path_str, old_str, new_str, tool_cfg)
                after = before.replace(old_str, new_str, 1)
            if res.ok and self.config.sandbox:
                out = f"OK (sandbox — {path_str} not written)."
                ctx.other_result(tc.id, name, out, path_str)
                return ToolResultMessage(tc.id, name, out)
            if res.ok:
                self._files_written_this_turn.append(path_str)
                file_diffs.append(make_file_diff(path_str, before, after))
                self.store.append_audit(
                    "file_write",
                    {"turn": turn, "files": [path_str], "action": name},
                )
                self.dashboard.print(f"[dim]{name}: {path_str} ✓[/dim]")
                out = f"OK — {name} applied to {path_str}."
                ctx.write_result(
                    tc.id,
                    name,
                    str(resolve_tool_path(tool_cfg, path_str)),
                    out,
                    content_after=after,
                )
                return ToolResultMessage(tc.id, name, out)
            error = res.error or f"{name} failed"
            log.warning("%s %s rejected: %s", name, path_str, error)
            self.dashboard.print(f"[red]{name} {path_str} rejected: {error}[/red]")
            ctx.other_result(tc.id, name, error, path_str)
            return ToolResultMessage(tc.id, name, error, is_error=True)

        out = f"Unknown tool '{name}'."
        ctx.other_result(tc.id, name, out)
        return ToolResultMessage(tc.id, name, out, is_error=True)

    def _run_context_tool(self, tc, turn: int) -> ToolResultMessage:
        """save_context / fetch_context — the builder's notes across turns.

        Refusals (bad key, over a limit, secret-looking content) come back as
        is_error results naming the fix, like every other tool."""
        name = tc.name
        args = tc.input or {}
        key = str(args.get("key", "") or "")
        ctx = self._turn_ctx
        if not self.config.context_notes:
            out = f"{name} is disabled for this project."
            ctx.other_result(tc.id, name, out)
            return ToolResultMessage(tc.id, name, out, is_error=True)
        try:
            if name == "save_context":
                if args.get("delete"):
                    out = self.context_store.delete(key)
                    action = "delete"
                else:
                    tags = args.get("tags")
                    out = self.context_store.save(
                        key,
                        str(args.get("content", "") or ""),
                        turn=turn,
                        tags=tags if isinstance(tags, list) else None,
                        path=str(args.get("path") or "") or None,
                    )
                    action = "save"
                    ctx.usage.notes_saved += 1
            else:
                out = self.context_store.fetch(
                    key=key or None,
                    query=str(args.get("query", "") or "") or None,
                    turn=turn,
                )
                action = "fetch"
                ctx.usage.notes_fetched += 1
        except ContextStoreError as e:
            self.store.append_audit(
                "context", {"turn": turn, "action": name, "key": key, "verdict": "refused"}
            )
            ctx.other_result(tc.id, name, str(e))
            return ToolResultMessage(tc.id, name, str(e), is_error=True)
        self.store.append_audit(
            "context",
            {"turn": turn, "action": action, "key": key, "verdict": "ok",
             "chars": len(out)},
        )
        self.dashboard.print(f"[dim]{name}: {key or args.get('query') or 'index'}[/dim]")
        ctx.other_result(tc.id, name, out, key)
        return ToolResultMessage(tc.id, name, out)

    def _discard_unapproved_writes(self) -> None:
        """Roll back files written during a failed turn — changes may only
        stay on disk once the human has approved them. Notes saved during the
        turn are undone with them: they may describe exactly those writes."""
        self.context_store.rollback_turn()
        if self._files_written_this_turn:
            self.dashboard.print(
                "[dim]Rolled back this turn's unapproved file changes.[/dim]"
            )
            self._rollback_current_turn()
            self._files_written_this_turn = []

    # ------------------------------------------------------------------
    # Existing-project scanning
    # ------------------------------------------------------------------

    @staticmethod
    def scan_existing_project(
        root: Path,
        respect_gitignore: bool = True,
        protected: Optional[list[str]] = None,
        include_sources: bool = True,
        char_budget: int = 24000,
    ) -> str:
        """
        Scan an existing project and return a context string for the architect.
        Collects: directory tree, dependency file, README, and — unless
        `include_sources` is off — the contents of the project's source files.

        The source contents are the point. Planning from a *tree* means the
        architect can see that `app.js` exists but not that it already
        contains the function the goal asks for, so it writes a from-scratch
        plan over finished code and the run spends a turn per task
        rediscovering that (16 turns for 3 of 26 tasks in one live run). Cost
        is bounded by `char_budget` and this runs once, at init.

        Never reads secrets. Skips gitignored and protected paths.
        """
        protected = protected or []
        gitignore_patterns = _load_gitignore_patterns(root) if respect_gitignore else []

        sections: list[str] = []

        # 1. Directory tree
        tree_lines = _build_tree(root, gitignore_patterns, respect_gitignore, protected)
        tree_text = "## Project Structure\n" + root.name + "/\n" + "\n".join(tree_lines)
        sections.append(tree_text)
        char_budget -= len(tree_text)

        # 2. Dependency file
        if char_budget > 500:
            for dep_name in _DEPENDENCY_FILES:
                dep_path = root / dep_name
                if dep_path.exists():
                    lines = dep_path.read_text(
                        encoding="utf-8", errors="ignore"
                    ).splitlines()[:100]
                    dep_text = f"\n## Dependencies ({dep_name})\n" + "\n".join(lines)
                    sections.append(dep_text)
                    char_budget -= len(dep_text)
                    break

        # 3. README
        if char_budget > 500:
            readme = root / "README.md"
            if readme.exists():
                lines = readme.read_text(
                    encoding="utf-8", errors="ignore"
                ).splitlines()[:80]
                readme_text = "\n## README (first 80 lines)\n" + "\n".join(lines)
                sections.append(readme_text)
                char_budget -= len(readme_text)

        # 4. Source contents — what is actually implemented
        if include_sources and char_budget > 1000:
            source_text = _read_source_files(
                root, gitignore_patterns, respect_gitignore, protected, char_budget
            )
            if source_text:
                sections.append(source_text)

        return "\n".join(sections)

    def _apply_file_changes(self, turn: int, parsed) -> list:
        """Parse write_file and str_replace blocks from task_result."""
        tool_cfg = self._make_tool_config(turn)
        file_diffs = []
        text = parsed.task_result.raw

        # write_file blocks
        for match in re.finditer(
            r'<write_file\s+path="([^"]+)">(.*?)</write_file>',
            text,
            re.DOTALL,
        ):
            path_str, content = match.group(1), match.group(2)
            before = ""
            target = self.config.root / path_str
            if target.exists():
                try:
                    before = target.read_text(encoding="utf-8")
                except OSError:
                    pass
            result = write_file(path_str, content, tool_cfg)
            if result.ok and not self.config.sandbox:
                self._files_written_this_turn.append(path_str)
                file_diffs.append(make_file_diff(path_str, before, content))
                self.store.append_audit(
                    "file_write",
                    {
                        "turn": turn,
                        "files": [path_str],
                        "action": "write",
                    },
                )
            elif not result.ok:
                log.warning("write_file %s rejected: %s", path_str, result.error)
                self.dashboard.print(
                    f"[red]write_file {path_str} rejected: {result.error}[/red]"
                )

        # str_replace blocks
        for match in re.finditer(
            r'<str_replace\s+path="([^"]+)">\s*<old>(.*?)</old>\s*<new>(.*?)</new>\s*</str_replace>',
            text,
            re.DOTALL,
        ):
            path_str, old_str, new_str = (
                match.group(1),
                match.group(2),
                match.group(3),
            )
            before = ""
            target = self.config.root / path_str
            if target.exists():
                try:
                    before = target.read_text(encoding="utf-8")
                except OSError:
                    pass
            result = str_replace(path_str, old_str, new_str, tool_cfg)
            if result.ok and not self.config.sandbox:
                self._files_written_this_turn.append(path_str)
                after = before.replace(old_str, new_str, 1)
                file_diffs.append(make_file_diff(path_str, before, after))
                self.store.append_audit(
                    "file_write",
                    {
                        "turn": turn,
                        "files": [path_str],
                        "action": "str_replace",
                    },
                )
            elif not result.ok:
                log.warning("str_replace %s rejected: %s", path_str, result.error)
                self.dashboard.print(
                    f"[red]str_replace {path_str} rejected: {result.error}[/red]"
                )

        return file_diffs

    def _write_file_direct(self, turn: int, path_str: str, content: str) -> None:
        tool_cfg = self._make_tool_config(turn)
        write_file(path_str, content, tool_cfg)
        if path_str not in self._files_written_this_turn:
            self._files_written_this_turn.append(path_str)

    # ------------------------------------------------------------------
    # Turn finalisation
    # ------------------------------------------------------------------

    def _finalise_turn(
        self,
        turn: int,
        task_name: str,
        parsed,
        tests_passed: Optional[bool] = None,
        decision: str = "approve",
    ) -> None:
        # The turn is approved: its saved notes stay.
        self.context_store.commit_turn()
        session = self.store.read_session()
        active_phase = session.get("active_phase", 1)
        phase_was_complete = self._phase_tasks_complete(active_phase)
        # A task the human typed with /do is not a task from the plan, so
        # finishing it must not tick the plan's first open box — that would
        # credit the plan for work it never described.
        human_task = session.get("current_task_source") == "human"

        if parsed.plan_diff.subplan_update:
            if not self._apply_subplan_update(
                active_phase, parsed.plan_diff.subplan_update
            ) and not human_task:
                self._mark_first_open_task_done(active_phase)
        elif not human_task:
            # No subplan update from the model — tasks run in order and the
            # human just approved this turn, so the first open box of the
            # active phase is the task that was executed. Mark it done, or
            # progress (and phase completion) would silently stall.
            self._mark_first_open_task_done(active_phase)

        if parsed.plan_diff.master_plan_changed and parsed.plan_diff.master_plan_update:
            self.store.write_master_plan(parsed.plan_diff.master_plan_update)

        if parsed.plan_diff.next_task:
            self.store.write_current_task(parsed.plan_diff.next_task)
            # The model drives the task text, but never the phase pointer —
            # advancing it is the engine's job (see _sync_active_phase).
            self._sync_active_phase(active_phase)
        else:
            # The model naming no next task does NOT mean the project is
            # done — the subplan checkboxes are the source of truth.
            nxt = self._next_open_task()
            if nxt:
                phase_n, task_block = nxt
                if phase_n != active_phase:
                    self.store.update_session(active_phase=phase_n)
                self.store.write_current_task(
                    f"Phase {phase_n} — next task from the subplan:\n\n"
                    f"{task_block}\n\nComplete this task."
                )
                self.dashboard.print(
                    "[dim]Model gave no next_task — derived the next open "
                    "subplan task.[/dim]"
                )
            else:
                self.store.clear_current_task()

        # Files come from what was actually applied this turn — never from
        # the model's files_changed claim (live runs logged files that were
        # never written).
        actual_files = ", ".join(dict.fromkeys(self._files_written_this_turn))
        outcome_text = (
            f"Turn {turn}: {parsed.outcome_summary.what_was_done or 'completed'}\n\n"
            f"Files: {actual_files or 'none'}\n"
            f"Decisions: {parsed.outcome_summary.decisions_locked or 'none'}"
        )
        self.store.append_completed(outcome_text)
        self.store.write_outcome(turn, outcome_text)
        self.store.clear_human_note()
        if human_task:
            # The human's task is done; whatever runs next comes from the plan
            # again (or from the next /do, which sets this back itself).
            self.store.update_session(current_task_source="plan")
        reset_retry(self.store, task_name)

        # Target-project development logs (human-readable, newest first).
        self._write_dev_logs(
            turn, task_name, parsed, tests_passed, decision,
            active_phase, phase_was_complete,
        )

        self.store.append_audit(
            "turn_complete",
            {
                "turn": turn,
                "task": task_name,
                "files": self._files_written_this_turn,
            },
        )

        if parsed.has_flag:
            self.dashboard.print(
                f"[yellow]Flag: {parsed.outcome_summary.flag}[/yellow]"
            )

    def _write_dev_logs(
        self,
        turn: int,
        task_name: str,
        parsed,
        tests_passed: Optional[bool],
        decision: str,
        active_phase: int,
        phase_was_complete: bool,
    ) -> None:
        """Maintain AGENTS.md / AI_LOG.md in the target project: one AI_LOG
        block per approved turn, one AGENTS milestone when a phase completes.
        Best-effort — a log failure must never fail the turn."""
        try:
            today = time.strftime("%Y-%m-%d")
            tests_desc = {True: "tests passed", False: "tests FAILED"}.get(
                tests_passed, "no tests run"
            )
            files = ", ".join(dict.fromkeys(self._files_written_this_turn)) or "none"
            block = "\n".join(
                [
                    f"## {today} — Turn {turn:04d}: {task_name}",
                    f"**Outcome:** {parsed.outcome_summary.what_was_done or 'completed'}",
                    f"**Files:** {files}",
                    f"**Verification:** {tests_desc}",
                    f"**Decisions locked:** {parsed.outcome_summary.decisions_locked or 'none'}",
                    f"**Human decision:** {decision}",
                ]
            )
            self.store.append_ai_log(block)

            if not phase_was_complete and self._phase_tasks_complete(active_phase):
                subplan = self.store.read_subplan(active_phase)
                m = re.search(r"^#{1,3}\s+(.+)$", subplan, re.MULTILINE)
                title = m.group(1).strip() if m else f"Phase {active_phase}"
                self.store.append_agents_milestone(
                    f"- **{today} — {title} complete.** All phase tasks shipped"
                    f" (through turn {turn})."
                )
        except Exception:
            log.exception("failed to write target-project dev logs")

    def _subplan_update_target(self, active_phase: int, text: str) -> Optional[int]:
        """Which subplan file a model-supplied `<subplan_update>` belongs to.

        A subplan update is a whole-file replacement, so writing it to the
        wrong phase destroys that phase's task list. When the update's heading
        names a phase, that name wins over `active_phase` — a model working on
        Phase 3 while the pointer lags at Phase 1 must not clobber phase1.md.
        Returns None when the named phase has no subplan file (drop it).
        """
        heading = ""
        for line in text.splitlines():
            if line.strip():
                heading = line
                break
        m = re.search(r"phase\s*(\d+)", heading, re.IGNORECASE)
        if not m:
            return active_phase  # unlabelled — assume it's the active phase
        named = int(m.group(1))
        if named == active_phase:
            return named
        if named in self.store.list_subplans():
            log.info(
                "subplan_update names phase %d while active_phase is %d — "
                "writing it to phase %d",
                named, active_phase, named,
            )
            return named
        log.warning(
            "subplan_update names unknown phase %d (active_phase %d) — dropped",
            named, active_phase,
        )
        return None

    def _apply_subplan_update(self, active_phase: int, text: str) -> bool:
        """Apply a model-supplied `<subplan_update>`, if it is safe to.

        A builder reports *progress*, so an update may only move checkbox
        states — defining the task list itself is replanning, which belongs to
        the architect. Enforcing that makes a whole class of corruption
        impossible: run 5 replaced Phase 1's tasks with a Phase 3 list, and a
        stale list re-sent under a different phase pointer does the same
        damage more quietly. Returns False when the caller should fall back to
        ticking the first open box.
        """
        target = self._subplan_update_target(active_phase, text)
        if target is None:
            self.dashboard.print(
                "[yellow]Ignored a subplan update naming an unknown phase — "
                "marked the active task done instead.[/yellow]"
            )
            return False

        merged = _merge_subplan_states(self.store.read_subplan(target), text)
        if merged is None:
            log.warning(
                "subplan_update for phase %d is not a progress report on the "
                "task list on disk — rejected",
                target,
            )
            self.dashboard.print(
                f"[yellow]Subplan update for phase {target} named tasks that "
                f"aren't in the plan — ignored.[/yellow]"
            )
            return False

        new_text, ticked = merged
        if not ticked:
            # Nothing moved — let the caller tick the executed task instead,
            # or an approved turn would make no progress at all.
            return False

        self.store.write_subplan(target, new_text)
        if ticked > 1:
            self.dashboard.print(
                f"[dim]Checked off {ticked} tasks in phase {target}.[/dim]"
            )
        return True

    def _claims_verified_progress(self, parsed) -> int:
        """How many open tasks this turn's `<subplan_update>` would tick.

        A turn that writes no files is not automatically a failed turn: when
        the code already satisfies the task, the correct answer *is* to change
        nothing and check the box. This asks that question without writing —
        the actual update is applied later, only if the turn is approved.
        """
        text = getattr(parsed.plan_diff, "subplan_update", None)
        if not text:
            return 0
        active_phase = self.store.read_session().get("active_phase") or 1
        target = self._subplan_update_target(active_phase, text)
        if target is None:
            return 0
        merged = _merge_subplan_states(self.store.read_subplan(target), text)
        return merged[1] if merged else 0

    def _sync_active_phase(self, active_phase: int) -> int:
        """Point `active_phase` at the phase holding the next open task.

        Checkboxes are the source of truth for progress, so the pointer is
        derived from them rather than from anything the model reports. Without
        this the pointer only ever moved when the model omitted `<next_task>`
        — supply it every turn (as live models do) and the phase never
        advanced at all.
        """
        nxt = self._next_open_task()
        if nxt and nxt[0] != active_phase:
            self.store.update_session(active_phase=nxt[0])
            self.dashboard.print(f"[dim]Advanced to phase {nxt[0]}.[/dim]")
            return nxt[0]
        return active_phase

    def _phase_tasks_complete(self, phase: int) -> bool:
        """True when the phase subplan has tasks and every checkbox is [x]."""
        text = self.store.read_subplan(phase)
        boxes = re.findall(r"^\s*-\s+\[([x> ])\]", text, re.MULTILINE)
        return bool(boxes) and all(b == "x" for b in boxes)

    def _mark_first_open_task_done(self, phase: int) -> None:
        """Mark the first open ([ ] or [>]) checkbox of the phase as [x]."""
        text = self.store.read_subplan(phase)
        new_text, n = re.subn(
            r"^([ \t]*-\s+)\[[ >]\]", r"\1[x]", text, count=1, flags=re.MULTILINE
        )
        if n:
            self.store.write_subplan(phase, new_text)

    def _next_open_task(self) -> Optional[tuple]:
        """Return (phase, task_block) for the first open checkbox task at or
        after the active phase — the task line plus its indented detail lines
        up to the next checkbox or heading. None when every box is checked."""
        active = self.store.read_session().get("active_phase") or 1
        for phase in sorted(self.store.list_subplans()):
            if phase < active:
                continue
            text = self.store.read_subplan(phase)
            m = re.search(r"^[ \t]*-\s+\[[ >]\]\s+.+$", text, re.MULTILINE)
            if not m:
                continue
            lines = text[m.start():].splitlines()
            block = [lines[0]]
            for line in lines[1:]:
                if re.match(r"^[ \t]*-\s+\[[x> ]\]", line) or line.lstrip().startswith(
                    "#"
                ):
                    break
                block.append(line)
            return phase, "\n".join(block).rstrip()
        return None

    def _abort(self, message: str) -> None:
        """Stop the run for a reason the human must act on.

        Marks the session errored and surfaces the reason prominently — the
        transcript scrolls, and an unexplained exit is the worst failure mode
        the TUI has (a live 401 quit the app with the cause off-screen).
        """
        self.store.update_session(status="error")
        self.dashboard.update_status(status="error")
        self.dashboard.print(f"[bold red]Run stopped: {message}[/bold red]")
        self.dashboard.session_ended(f"Run stopped — {message}")

    def _rollback_current_turn(self) -> None:
        self.context_store.rollback_turn()
        try:
            rollback_last(self.store)
        except RollbackError:
            pass

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _get_task_name(self) -> str:
        task = self.store.read_current_task()
        for line in task.splitlines():
            line = line.strip().lstrip("#").strip()
            if line:
                return line[:60]
        return "unnamed_task"

    def _apply_init_plan(self, plan) -> None:
        """Write a fresh plan to the store and point the run at its first
        open task. `plan` is an ArchitectPlan; a raw response string is still
        accepted and read with the legacy XML fallback."""
        if isinstance(plan, str):
            plan = plan_from_legacy_init_xml(plan)

        if plan.master_plan:
            self.store.write_master_plan(plan.master_plan)
        for phase in plan.phases:
            self.store.write_subplan(phase.number, phase.markdown)

        next_task = plan.next_task or ""
        stack = plan.stack
        test_command = plan.test_command

        # Only override config test_command if Opus detected one and
        # the user hasn't explicitly set one in config.yaml
        if test_command and not self.config.test_command:
            self.config.test_command = test_command

        self.store.update_session(
            active_phase=1,
            status="idle",
            stack=stack,
            test_command=test_command,
            protected=getattr(self, "_pending_protected", []),
        )
        self._start_at_first_open_task(next_task)

        if stack:
            print(f"  Stack detected: {stack}")
        if test_command:
            print(f"  Test command:   {test_command}")

    def _start_at_first_open_task(self, next_task: str) -> None:
        """Point a fresh plan at its first *open* task.

        An architect planning against an existing codebase is asked to check
        off what the code already satisfies, so a new plan can arrive part-way
        done. The pointer and the first task must come from those checkboxes,
        not from `<next_task>` — otherwise turn 1 re-executes work the
        architect just declared finished.
        """
        pre_checked = 0
        total = 0
        for phase in self.store.list_subplans():
            states = _TASK_LINE_RE.findall(self.store.read_subplan(phase))
            total += len(states)
            pre_checked += sum(1 for state, _ in states if state == "x")

        nxt = self._next_open_task()
        if nxt is None:
            # Every box checked at init: the codebase already meets the goal.
            self.store.clear_current_task()
            if total:
                self.dashboard.print(
                    "[green]The existing code already satisfies every task in "
                    "the plan — nothing to run.[/green]"
                )
            return

        phase_n, task_block = nxt
        if phase_n != 1:
            self.store.update_session(active_phase=phase_n)

        if pre_checked:
            self.dashboard.print(
                f"[dim]Reconciled with the existing code: {pre_checked} of "
                f"{total} tasks already satisfied.[/dim]"
            )
            # The architect's next_task may name work it just checked off, so
            # take the task from the checkboxes instead.
            self.store.write_current_task(
                f"Phase {phase_n} — next task from the subplan:\n\n"
                f"{task_block}\n\nComplete this task."
            )
        elif next_task:
            self.store.write_current_task(next_task)
        else:
            self.store.write_current_task(
                f"Phase {phase_n} — next task from the subplan:\n\n"
                f"{task_block}\n\nComplete this task."
            )


# ---------------------------------------------------------------------------
# Existing-project scanner (module-level helper)
# ---------------------------------------------------------------------------

_ALWAYS_EXCLUDE_DIRS = {
    ".git",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    "dist",
    "build",
    ".aimandshoot",
    "plans",
    "outcomes",
}
_ALWAYS_EXCLUDE_SUFFIXES = {".egg-info"}

_DEPENDENCY_FILES = [
    "pyproject.toml",
    "package.json",
    "go.mod",
    "Cargo.toml",
    "Gemfile",
    "requirements.txt",
]

_NEVER_READ = {
    ".env",
    ".env.local",
    ".env.production",
    ".env.development",
    ".env.test",
    ".netrc",
    ".npmrc",
    "id_rsa",
    "id_ed25519",
}
_NEVER_READ_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".secret", ".keystore"}


def _is_secret_file(name: str) -> bool:
    if name.startswith(".env"):
        return True
    if name in _NEVER_READ:
        return True
    if any(name.endswith(s) for s in _NEVER_READ_SUFFIXES):
        return True
    return False


def _load_gitignore_patterns(root: Path) -> list[str]:
    gitignore = root / ".gitignore"
    if not gitignore.exists():
        return []
    patterns = []
    for line in gitignore.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            patterns.append(line.rstrip("/"))
    return patterns


def _is_gitignored(rel: Path, patterns: list[str]) -> bool:
    import fnmatch

    rel_str = str(rel)
    for pat in patterns:
        if fnmatch.fnmatch(rel_str, pat):
            return True
        if fnmatch.fnmatch(rel.name, pat):
            return True
    return False


_SOURCE_SUFFIXES = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".go", ".rs", ".rb", ".java", ".kt", ".swift", ".php",
    ".c", ".h", ".cc", ".cpp", ".hpp", ".cs",
    ".html", ".css", ".scss", ".vue", ".svelte", ".sql", ".sh",
}
_MAX_SOURCE_FILES = 30
_MAX_SOURCE_LINES = 400

# Top-level definitions, across the languages in _SOURCE_SUFFIXES.
_SYMBOL_RE = re.compile(
    r"^[ \t]*(?:export\s+|async\s+|public\s+|private\s+|static\s+)*"
    r"(?:function|class|def|struct|interface|type|fn|func)\s+([A-Za-z_]\w*)"
    r"|^[ \t]*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_]\w*)\s*=\s*"
    r"(?:async\s*)?(?:function\b|\([^)]*\)\s*=>)",
    re.MULTILINE,
)


def _symbol_names(text: str) -> list:
    """Top-level definitions declared in a source file.

    A truncated file still has to answer "is this implemented?", and a list of
    the functions it defines answers that in a few hundred characters when the
    bodies would take thousands.
    """
    names = []
    for m in _SYMBOL_RE.finditer(text):
        name = m.group(1) or m.group(2)
        if name and name not in names:
            names.append(name)
    return names


def _collect_source_files(
    root: Path,
    gitignore_patterns: list[str],
    respect_gitignore: bool,
    protected: list[str],
    max_depth: int = 4,
) -> list[Path]:
    """Every readable source file under `root`, using the same exclusions as
    the tree walk (secrets, gitignore, protected paths, build dirs)."""
    found: list[Path] = []

    def _walk(path: Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            entries = sorted(path.iterdir())
        except (PermissionError, OSError):
            return
        for entry in entries:
            rel = entry.relative_to(root)
            if any(str(rel).startswith(p.rstrip("/")) for p in protected):
                continue
            if respect_gitignore and _is_gitignored(rel, gitignore_patterns):
                continue
            if entry.is_dir():
                if entry.name in _ALWAYS_EXCLUDE_DIRS or any(
                    entry.name.endswith(s) for s in _ALWAYS_EXCLUDE_SUFFIXES
                ):
                    continue
                _walk(entry, depth + 1)
            elif entry.suffix.lower() in _SOURCE_SUFFIXES and not _is_secret_file(
                entry.name
            ):
                found.append(entry)

    _walk(root, 1)
    return found


def _read_source_files(
    root: Path,
    gitignore_patterns: list[str],
    respect_gitignore: bool,
    protected: list[str],
    char_budget: int,
) -> str:
    """Render source-file contents for the architect, within `char_budget`.

    Shallow files come first — an entry point says more about what a project
    does than a deeply nested helper — and each file is truncated rather than
    dropped, so a large file still shows the architect that it is implemented.
    """
    files = _collect_source_files(
        root, gitignore_patterns, respect_gitignore, protected
    )
    if not files:
        return ""
    files.sort(key=lambda p: (len(p.relative_to(root).parts), str(p)))

    # Share the budget across files rather than first-come-first-served: one
    # 25KB file would otherwise consume the lot and hide every other file,
    # and knowing *which* files are implemented matters more than reading any
    # single one to the end.
    candidates = files[:_MAX_SOURCE_FILES]
    per_file_cap = max(1500, char_budget // len(candidates))

    blocks = ["\n## Source files (current implementation)"]
    shown = 0
    for path in candidates:
        if char_budget < 400:
            break
        rel = path.relative_to(root)
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        clipped = lines[:_MAX_SOURCE_LINES]
        body = "\n".join(clipped)
        allowance = min(char_budget, per_file_cap)
        truncated = len(body) > allowance or len(clipped) < len(lines)
        if len(body) > allowance:
            body = body[:allowance] + "\n… (truncated)"
        elif len(clipped) < len(lines):
            body += f"\n… ({len(lines) - len(clipped)} more lines)"
        block = f"\n### {rel}\n```\n{body}\n```"
        if truncated:
            # Whether the rest of the file is implemented is the question the
            # architect has to answer; its symbols answer it cheaply.
            names = _symbol_names("\n".join(lines))
            if names:
                block += "\nDefines: " + ", ".join(names[:60])
        blocks.append(block)
        char_budget -= len(block)
        shown += 1

    omitted = len(files) - shown
    if omitted > 0:
        blocks.append(f"\n({omitted} further source file(s) not shown.)")
    return "\n".join(blocks)


def _build_tree(
    root: Path,
    gitignore_patterns: list[str],
    respect_gitignore: bool,
    protected: Optional[list[str]] = None,
    max_depth: int = 3,
) -> list[str]:
    protected = protected or []
    lines = []

    def _walk(path: Path, depth: int, prefix: str) -> None:
        if depth > max_depth:
            return
        try:
            entries = sorted(path.iterdir(), key=lambda p: (p.is_file(), p.name))
        except PermissionError:
            return
        for entry in entries:
            rel = entry.relative_to(root)
            rel_str = str(rel)

            # Always-exclude dirs
            if entry.is_dir() and (
                entry.name in _ALWAYS_EXCLUDE_DIRS
                or any(entry.name.endswith(s) for s in _ALWAYS_EXCLUDE_SUFFIXES)
            ):
                continue

            # Secret files
            if entry.is_file() and _is_secret_file(entry.name):
                continue

            # Gitignore
            if respect_gitignore and _is_gitignored(rel, gitignore_patterns):
                continue

            # Protected paths
            if any(rel_str.startswith(p.rstrip("/")) for p in protected):
                continue

            connector = "├── " if entry != entries[-1] else "└── "
            lines.append(
                f"{prefix}{connector}{entry.name}{'/' if entry.is_dir() else ''}"
            )
            if entry.is_dir():
                extension = "│   " if entry != entries[-1] else "    "
                _walk(entry, depth + 1, prefix + extension)

    _walk(root, 1, "")
    return lines
