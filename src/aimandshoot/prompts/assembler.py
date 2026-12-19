"""
assembler.py — Builds structured XML prompts from the plan store.

Every prompt sent to Opus or Sonnet is assembled fresh from the plan store
files. No conversation history is accumulated. The assembler enforces the
3K–6K token target by truncating sections that exceed their budgets.

Output format (seven XML sections):

    <project_context> ... stack, goal summary, phase info        </project_context>
    <master_plan>   ... overall goal, phases, constraints        </master_plan>
    <current_subplan> ... active phase task list with statuses   </current_subplan>
    <last_outcome>  ... previous turn summary, empty on turn 1   </last_outcome>
    <current_task>  ... precise task definition from Opus        </current_task>
    <lookahead>     ... next 2-3 pending tasks for orientation   </lookahead>
    <constraints>   ... stack rules, hard limits, coding standards </constraints>
    <saved_context> ... index of notes saved with save_context     </saved_context>
    <human_note>    ... optional human steering note             </human_note>

Prompt caching split:
    Cached block 1 (stable):      role_header + project_context + master_plan + constraints
    Cached block 2 (per-phase):   current_subplan
    Dynamic (per-turn):           last_outcome + current_task + lookahead + saved_context + human_note

Token counting uses a simple word-based heuristic (1 token ≈ 4 chars).
This avoids a tiktoken dependency while staying accurate enough for budget
enforcement. The real token count from the API response is always used for
cost tracking — the heuristic is only used for assembly-time truncation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from ..state.plan_store import PlanStore

# ---------------------------------------------------------------------------
# Token budget constants (in estimated tokens)
# ---------------------------------------------------------------------------

# Target range: 3K–6K tokens total per prompt
BUDGET_TOTAL = 5000  # soft total target
BUDGET_HARD_MAX = 6500  # hard ceiling — assembler will truncate to fit

# Per-section soft budgets (sum = ~5000)
BUDGET_MASTER_PLAN = 800
BUDGET_SUBPLAN = 1200
BUDGET_LAST_OUTCOME = 600
BUDGET_CURRENT_TASK = 1800
BUDGET_CONSTRAINTS = 650
BUDGET_HUMAN_NOTE = 300
BUDGET_PROJECT_CONTEXT = 200
BUDGET_LOOKAHEAD = 150
# Older completed-turn records (context depth > 1) — on top of the soft total.
BUDGET_RECENT_HISTORY = 500
# Index of saved-context notes (engine/context_store.py) — on top of the soft
# total, and only present when the save/fetch tools are offered.
BUDGET_SAVED_CONTEXT = 300

_SAVED_CONTEXT_HELP = (
    "Notes saved by earlier turns and runs. fetch_context(key) returns one in "
    "full; save_context records what later turns should not have to "
    "rediscover (what a file is for, decisions, gotchas). A stale note's file "
    "changed after it was saved."
)
_SAVED_CONTEXT_EMPTY = (
    "No notes saved yet. Use save_context to record what later turns should "
    "not have to rediscover (what a file is for, decisions, gotchas) — every "
    "turn starts without this turn's tool results."
)

# Minimum section sizes — sections below this are kept whole, never truncated
MIN_SECTION_TOKENS = 50


# ---------------------------------------------------------------------------
# Stack-aware constraints
# ---------------------------------------------------------------------------


# The response contract is a tool call, not free text (roadmap Phase 2): the
# builder finishes by calling `submit_turn`, whose input the engine validates
# against a schema (prompts/structured.py). The field list is repeated here
# because models omit fields they were never told exist — tool descriptions
# alone were not enough for the XML contract either.
_RESPONSE_CONTRACT = """\
  summary          explanation of the work done this turn
  completed_tasks  every task you finished or verified this turn, each copied verbatim from the phase checklist without its "- [ ]" checkbox (text must match the plan exactly; [] if none)
  phase            the phase those tasks belong to (omit for the active phase)
  next_task        name and description of the next task (omit ONLY when every task in every phase is checked)
  what_was_done    one-sentence summary of this turn
  files_changed    paths of the files you created or edited
  decisions_locked design decisions future turns must respect (optional)
  flag             blocking ambiguity, only if you are blocked (optional)"""

_REPLAN_CONTRACT = """\
  summary      what you changed and why
  master_plan  replacement master_plan.md content (omit to keep the current one)
  phases       each phase you rewrote, in full: number, title, optional notes, and tasks (description, optional details, done)
  next_task    name and description of the next task to execute"""


def get_default_constraints(stack: str = "", role: str = "builder") -> str:
    """Return coding constraints tailored to the detected stack.

    role="builder" includes the tool-use rules (the builder works on files
    via native tools); role="architect" omits them — the architect only
    plans, and its one tool is its submission."""
    if role == "builder":
        base = f"""\
- Work on files with the provided tools: read_file, list_files, write_file, str_replace, run_bash.
- ALWAYS read_file before editing with str_replace — old_str must be copied verbatim from the current file content and must appear exactly once.
- Use str_replace for edits to existing files; write_file only for new files or full rewrites.
- If a tool call is rejected, read the error, adjust, and retry — never claim success for a rejected operation.
- If the existing code already satisfies the task, do NOT rewrite it: verify by reading the files, then list that task in completed_tasks. Checking boxes is how progress is recorded — you may check off several at once when you have verified several.
- Never write to plans/ or .aimandshoot/ — the orchestrator's state is read-only for you.
- If you encounter genuine ambiguity that blocks task completion, set flag in submit_turn.
- When the task's work is complete, stop calling file tools and call the submit_turn tool exactly once with:
{_RESPONSE_CONTRACT}
- If submit_turn is rejected, read the errors, fix them and call it again."""
    else:
        base = f"""\
- Finish by calling the submit_replan tool exactly once with:
{_REPLAN_CONTRACT}
- Every task in a phase you rewrite is a separate entry; mark done=true only for work that is already finished.
- If submit_replan is rejected, read the errors, fix them and call it again."""

    s = stack.lower()
    if "python" in s or not s:
        base += "\n- Every function must have a docstring. Every public method must have a type hint."
    elif "typescript" in s or "ts" in s:
        base += "\n- Every function must have JSDoc comments. Use explicit TypeScript types, avoid `any`."
    elif "go" in s:
        base += "\n- Every exported function must have a GoDoc comment. Follow standard Go project layout."
    elif "rust" in s:
        base += "\n- Every public function must have a doc comment. Use Result<> for error handling."
    elif "node" in s or "javascript" in s or "js" in s:
        base += "\n- Every function must have JSDoc comments."
    elif "ruby" in s:
        base += "\n- Every method must have YARD documentation."

    return base


# Keep for backwards compatibility
DEFAULT_CONSTRAINTS = get_default_constraints()


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class AssembledPrompt:
    """The result of one assembly pass."""

    text: str  # the full prompt string to send to the model
    estimated_tokens: int  # heuristic token count of the full prompt
    sections: dict[str, int]  # per-section estimated token counts
    truncated_sections: list[str]  # names of sections that were truncated
    turn: int  # turn number this prompt was assembled for
    role: str  # 'sonnet' or 'opus'
    # Prompt caching split — passed directly to router.call_model
    # cached_blocks[0] = stable (project_context + master_plan + constraints)
    # cached_blocks[1] = per-phase (current_subplan)
    # dynamic_text     = per-turn (last_outcome + current_task + lookahead + human_note)
    cached_blocks: list = None  # list of stable text strings
    dynamic_text: str = ""  # the uncached portion


@dataclass
class AssemblerConfig:
    """Optional overrides for section budgets and constraints."""

    budget_total: int = BUDGET_TOTAL
    budget_hard_max: int = BUDGET_HARD_MAX
    budget_master_plan: int = BUDGET_MASTER_PLAN
    budget_subplan: int = BUDGET_SUBPLAN
    budget_last_outcome: int = BUDGET_LAST_OUTCOME
    budget_current_task: int = BUDGET_CURRENT_TASK
    budget_constraints: int = BUDGET_CONSTRAINTS
    budget_human_note: int = BUDGET_HUMAN_NOTE
    budget_project_context: int = BUDGET_PROJECT_CONTEXT
    budget_lookahead: int = BUDGET_LOOKAHEAD
    budget_recent_history: int = BUDGET_RECENT_HISTORY
    budget_saved_context: int = BUDGET_SAVED_CONTEXT
    extra_constraints: str = ""  # appended to DEFAULT_CONSTRAINTS
    # Context depth: how many recent completed-turn records ride with the
    # prompt. 1 = just last_outcome (the default); N > 1 adds the N-1 records
    # before it as a recent_history section in the dynamic (uncached) block.
    recent_turns: int = 1
    # Saved-context index: None = the save/fetch tools are not offered (no
    # section at all); a list of index lines (possibly empty) = they are.
    saved_context_index: Optional[list] = None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def assemble_prompt(
    store: PlanStore,
    role: str = "sonnet",
    config: Optional[AssemblerConfig] = None,
) -> AssembledPrompt:
    """
    Build a complete structured prompt for the given role ('sonnet' or 'opus').

    Reads the current state of the plan store and assembles the five XML
    sections. Truncates sections that exceed their budgets, prioritising
    current_task over older context.

    Args:
        store:  An initialised PlanStore pointing at the project root.
        role:   'sonnet' (executor) or 'opus' (architect). Affects the
                role-specific header injected into the prompt.
        config: Optional budget and constraint overrides.

    Returns:
        An AssembledPrompt with the full prompt text and metadata.
    """
    if config is None:
        config = AssemblerConfig()

    session = store.read_session()
    turn = session.get("turn", 0)
    stack = session.get("stack", "")
    active_phase = session.get("active_phase", 1)
    goal_line = _extract_goal(store.read_master_plan())

    # Read raw content from plan store
    master_plan_raw = store.read_master_plan()
    subplan_raw = store.read_active_subplan(session)
    last_outcome_raw = store.read_last_outcome()
    current_task_raw = store.read_current_task()
    human_note_raw = store.read_human_note()

    constraints_raw = get_default_constraints(
        stack, role="architect" if role == "opus" else "builder"
    )
    if config.extra_constraints:
        constraints_raw = constraints_raw + "\n" + config.extra_constraints.strip()
    # Standing rules from the human go in the *cached* constraints block, so
    # they apply to every turn. Routed through the one-turn human_note they
    # were forgotten immediately — a run installed the dependencies it had
    # just been told not to use, one turn later.
    user_constraints = store.read_constraints()
    if user_constraints:
        constraints_raw = (
            constraints_raw
            + "\n\nHARD CONSTRAINTS set by the human — these override the plan. "
            "If a task conflicts with one, do not do the task: say so in your "
            "submit_turn flag field.\n"
            + user_constraints
        )

    # Build project_context (stable — never changes within a session)
    total_phases = len(store.list_subplans()) or 1
    project_context_raw = (
        f"Stack: {stack or 'unknown'}\n"
        f"Goal: {goal_line}\n"
        f"Phase: {active_phase} of {total_phases}"
    )

    # Build lookahead (next 2-3 pending tasks from active subplan)
    lookahead_raw = _extract_lookahead(subplan_raw, current_task_raw)

    # Build recent_history (context depth > 1): the N-1 completed-turn
    # records BEFORE the newest one — last_outcome already carries the newest.
    recent_history_raw = ""
    if config.recent_turns > 1:
        completed = store.read_completed().strip()
        blocks = [b.strip() for b in completed.split("\n---\n") if b.strip()]
        older = blocks[:-1][-(config.recent_turns - 1):]
        recent_history_raw = "\n---\n".join(older)

    # Apply per-section token budgets
    truncated = []

    project_context, pc_cut = _truncate(
        project_context_raw, config.budget_project_context
    )
    if pc_cut:
        truncated.append("project_context")

    master_plan, mp_cut = _truncate(master_plan_raw, config.budget_master_plan)
    if mp_cut:
        truncated.append("master_plan")

    subplan, sp_cut = _truncate(subplan_raw, config.budget_subplan)
    if sp_cut:
        truncated.append("current_subplan")

    last_outcome, lo_cut = _truncate(
        last_outcome_raw, config.budget_last_outcome, tail=True
    )
    if lo_cut:
        truncated.append("last_outcome")

    recent_history, rh_cut = _truncate(
        recent_history_raw, config.budget_recent_history, tail=True
    )
    if rh_cut:
        truncated.append("recent_history")

    current_task, ct_cut = _truncate(current_task_raw, config.budget_current_task)
    if ct_cut:
        truncated.append("current_task")

    lookahead, la_cut = _truncate(lookahead_raw, config.budget_lookahead)
    if la_cut:
        truncated.append("lookahead")

    constraints, con_cut = _truncate(constraints_raw, config.budget_constraints)
    if con_cut:
        truncated.append("constraints")

    human_note, hn_cut = _truncate(human_note_raw, config.budget_human_note)
    if hn_cut:
        truncated.append("human_note")

    saved_context = ""
    if config.saved_context_index is not None:
        lines = list(config.saved_context_index)
        raw = (
            _SAVED_CONTEXT_HELP + "\n" + "\n".join(lines)
            if lines
            else _SAVED_CONTEXT_EMPTY
        )
        saved_context, sc_cut = _truncate(raw, config.budget_saved_context)
        if sc_cut:
            truncated.append("saved_context")

    # ── Build cache split ──────────────────────────────────────────────
    # ⚠ Ordering is load-bearing for BOTH providers' caching:
    #   Anthropic — each block below gets an explicit cache_control breakpoint.
    #   Gemini    — implicit caching only hits on a byte-identical PROMPT
    #               PREFIX (≥4,096 tokens), so stable blocks must stay first
    #               and dynamic text last. Reordering silently kills cache
    #               hits and multiplies input cost.
    role_header = _role_header(role, turn)

    # Block 1 — stable across turns (cached)
    stable_text = _render_sections(
        role_header,
        {
            "project_context": project_context,
            "master_plan": master_plan,
            "constraints": constraints,
        },
        order=["project_context", "master_plan", "constraints"],
    )

    # Block 2 — stable within a phase (cached)
    subplan_text = _wrap("current_subplan", subplan)

    # Dynamic — changes every turn (not cached). recent_history (older turns)
    # precedes last_outcome so context reads oldest → newest.
    dynamic_order = [
        "recent_history",
        "last_outcome",
        "current_task",
        "lookahead",
        "saved_context",
        "human_note",
    ]
    dynamic_sections = {
        "recent_history": recent_history,
        "last_outcome": last_outcome,
        "current_task": current_task,
        "lookahead": lookahead,
        "saved_context": saved_context,
        "human_note": human_note,
    }
    dynamic_text = _render_sections("", dynamic_sections, order=dynamic_order)

    # Full prompt text (for backwards compat and token counting)
    prompt_text = stable_text + "\n\n" + subplan_text + "\n\n" + dynamic_text

    # Check hard maximum — trim current_task if over
    total_est = _estimate_tokens(prompt_text)
    if total_est > config.budget_hard_max:
        overflow = total_est - config.budget_hard_max
        new_ct_budget = max(MIN_SECTION_TOKENS, config.budget_current_task - overflow)
        current_task, _ = _truncate(current_task_raw, new_ct_budget)
        if "current_task" not in truncated:
            truncated.append("current_task")
        dynamic_sections["current_task"] = current_task
        dynamic_text = _render_sections("", dynamic_sections, order=dynamic_order)
        prompt_text = stable_text + "\n\n" + subplan_text + "\n\n" + dynamic_text

    all_sections = {
        "project_context": project_context,
        "master_plan": master_plan,
        "current_subplan": subplan,
        "recent_history": recent_history,
        "last_outcome": last_outcome,
        "current_task": current_task,
        "lookahead": lookahead,
        "saved_context": saved_context,
        "constraints": constraints,
        "human_note": human_note,
    }
    section_tokens = {
        name: _estimate_tokens(_wrap(name, c)) for name, c in all_sections.items()
    }

    return AssembledPrompt(
        text=prompt_text,
        estimated_tokens=_estimate_tokens(prompt_text),
        sections=section_tokens,
        truncated_sections=truncated,
        turn=turn,
        role=role,
        cached_blocks=[stable_text, subplan_text],
        dynamic_text=dynamic_text,
    )


def assemble_opus_replan_prompt(
    store: PlanStore,
    trigger: str,
    failure_history: Optional[list[str]] = None,
    config: Optional[AssemblerConfig] = None,
    reason: str = "",
) -> AssembledPrompt:
    """
    Build a specialised prompt for Opus when it is called mid-project to replan.

    Includes the full master plan, all subplan statuses, the last N outcomes,
    the human's standing constraints and steering note, and the specific
    trigger (flag content, phase completion, or failure history).

    Args:
        store:           An initialised PlanStore.
        trigger:         Why Opus is being called ('flag', 'phase_complete',
                         'retry_exhausted', 'human_replan').
        failure_history: For retry_exhausted triggers, the list of previous
                         Sonnet attempt summaries for the failed task.
        config:          Optional budget overrides.
        reason:          For 'human_replan', what the human asked for. Without
                         it a human replan is indistinguishable from a builder
                         that failed three times, and the architect rebuilds
                         the plan it already had.
    """
    if config is None:
        config = AssemblerConfig()

    session = store.read_session()
    turn = session.get("turn", 0)
    stack = session.get("stack", "")

    # For replan, include all subplans in summary form
    all_subplans = []
    for phase in store.list_subplans():
        content = store.read_subplan(phase)
        all_subplans.append(f"## Phase {phase}\n\n{content}")
    subplans_combined = (
        "\n\n---\n\n".join(all_subplans) if all_subplans else "(no subplans yet)"
    )

    master_plan_raw = store.read_master_plan()
    last_outcome_raw = store.read_last_outcome()

    trigger_section = f"**Trigger:** {trigger}\n"
    if reason.strip():
        # The human's own words lead — this is the whole point of the call.
        trigger_section += (
            f"\n**The human asked for this replan. Their instruction:**\n"
            f"{reason.strip()}\n"
            f"\nRewrite the plan so it satisfies that instruction, even if that "
            f"means discarding phases or changing the stack. Do not preserve "
            f"decisions it contradicts.\n"
        )
    if failure_history:
        trigger_section += "\n**Previous attempt summaries:**\n"
        for i, attempt in enumerate(failure_history, 1):
            trigger_section += f"\nAttempt {i}:\n{attempt}\n"
    trigger_section += (
        "\nIf you update a subplan, its tasks MUST be markdown checkboxes "
        '("- [ ] task description") — progress is tracked by counting these '
        "checkboxes, and any other list format shows as zero tasks.\n"
    )

    # Build as custom opus prompt
    role_header = _role_header("opus", turn) + f"\n\n**Replan trigger:** {trigger}"

    constraints_raw = get_default_constraints(stack, role="architect")
    user_constraints = store.read_constraints()
    if user_constraints:
        constraints_raw += (
            "\n\nHARD CONSTRAINTS set by the human — the plan you write MUST "
            "satisfy every one of these:\n" + user_constraints
        )

    sections = {
        "master_plan": _truncate(master_plan_raw, config.budget_master_plan * 2)[0],
        "current_subplan": _truncate(subplans_combined, config.budget_subplan * 2)[0],
        "last_outcome": _truncate(last_outcome_raw, config.budget_last_outcome)[0],
        "current_task": trigger_section,
        "constraints": constraints_raw,
        # A note written while the run was going is the human's most recent
        # word on it; the replan prompt used not to read it at all.
        "human_note": _truncate(store.read_human_note(), config.budget_human_note)[0],
    }

    prompt_text = _render_prompt(role_header, sections)
    section_tokens = {
        name: _estimate_tokens(_wrap(name, content))
        for name, content in sections.items()
    }

    return AssembledPrompt(
        text=prompt_text,
        estimated_tokens=_estimate_tokens(prompt_text),
        sections=section_tokens,
        truncated_sections=[],
        turn=turn,
        role="opus",
    )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _estimate_tokens(text: str) -> int:
    """
    Heuristic token count: 1 token ≈ 4 characters.
    Accurate to within ~10% for English prose and code.
    Never used for billing — only for assembly-time budget enforcement.
    """
    return max(1, len(text) // 4)


def _truncate(text: str, token_budget: int, tail: bool = False) -> tuple[str, bool]:
    """
    Truncate text to fit within token_budget (estimated tokens).
    Returns (truncated_text, was_truncated).
    Truncation appends a note so the model knows content was cut.
    If tail=True, keeps the end of the text instead of the beginning.
    """
    if not text:
        return text, False
    char_budget = token_budget * 4
    if len(text) <= char_budget:
        return text, False

    if tail:
        cut_text = text[-char_budget:]
        # Try to cut at a newline boundary to avoid mid-sentence truncation
        first_newline = cut_text.find("\n")
        if first_newline != -1 and first_newline < char_budget // 2:
            cut_text = cut_text[first_newline:]
        return "[... truncated to fit token budget ...]\n\n" + cut_text, True
    else:
        cut_text = text[:char_budget]
        # Try to cut at a newline boundary to avoid mid-sentence truncation
        last_newline = cut_text.rfind("\n", 0, char_budget)
        if last_newline > char_budget // 2:
            cut_text = cut_text[:last_newline]
        return cut_text + "\n\n[... truncated to fit token budget ...]", True


def _wrap(tag: str, content: str) -> str:
    """Wrap content in an XML tag."""
    if content:
        return f"<{tag}>\n{content}\n</{tag}>"
    return f"<{tag}></{tag}>"


def _role_header(role: str, turn: int) -> str:
    """Return the role-specific header line injected at the top of every prompt."""
    if role == "opus":
        return (
            "You are the Architect. "
            "Decompose goals into precise plans. "
            "Finish by calling the submit tool you are given."
        )
    return (
        "You are the Builder. "
        "Execute the current task precisely and completely. "
        "Use the provided tools to inspect and modify the project, then "
        "finish by calling submit_turn."
    )


def _render_prompt(role_header: str, sections: dict[str, str]) -> str:
    """
    Render XML sections into a complete prompt string.
    Kept for backwards compatibility (used by replan prompt).
    """
    order = [
        "master_plan",
        "current_subplan",
        "last_outcome",
        "current_task",
        "constraints",
        "human_note",
    ]
    parts = [role_header, ""] if role_header else []
    for name in order:
        section_content = sections.get(name, "")
        parts.append(_wrap(name, section_content))
        parts.append("")
    return "\n".join(parts).rstrip()


def _render_sections(header: str, sections: dict[str, str], order: list[str]) -> str:
    """Render a subset of sections in the given order, with optional header."""
    parts = [header, ""] if header else []
    for name in order:
        section_content = sections.get(name, "")
        if section_content:
            parts.append(_wrap(name, section_content))
            parts.append("")
    return "\n".join(parts).rstrip()


def _extract_goal(master_plan: str) -> str:
    """Extract first non-empty, non-heading line from master plan as goal summary."""
    for line in master_plan.splitlines():
        stripped = line.strip().lstrip("#").strip()
        if stripped:
            return stripped[:120]
    return "unknown goal"


def _extract_lookahead(subplan: str, current_task: str) -> str:
    """
    Extract the next 2-3 pending tasks from the active subplan.
    Skips completed ([x]) and current ([>]) tasks.
    Returns empty string if no pending tasks found.
    """
    if not subplan:
        return ""
    pending = []
    current_name = (
        current_task.strip().splitlines()[0].lstrip("#").strip().lower()[:40]
        if current_task
        else ""
    )
    for line in subplan.splitlines():
        stripped = line.strip()
        # Pending task: - [ ] ...
        if stripped.startswith("- [ ]"):
            task_text = stripped[5:].strip()
            # Skip the current task itself
            if current_name and current_name in task_text.lower():
                continue
            pending.append(f"- {task_text}")
            if len(pending) >= 3:
                break
    if not pending:
        return ""
    return "Next up:\n" + "\n".join(pending)
