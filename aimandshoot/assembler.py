"""
assembler.py — Builds structured XML prompts from the plan store.

Every prompt sent to Opus or Sonnet is assembled fresh from the plan store
files. No conversation history is accumulated. The assembler enforces the
3K–6K token target by truncating sections that exceed their budgets.

Output format (five XML sections):

    <master_plan>   ... overall goal, phases, constraints        </master_plan>
    <current_subplan> ... active phase task list, criteria       </current_subplan>
    <last_outcome>  ... previous turn summary, empty on turn 1   </last_outcome>
    <current_task>  ... precise task definition from Opus        </current_task>
    <constraints>   ... stack rules, hard limits, coding standards </constraints>

Token counting uses a simple word-based heuristic (1 token ≈ 4 chars).
This avoids a tiktoken dependency while staying accurate enough for budget
enforcement. The real token count from the API response is always used for
cost tracking — the heuristic is only used for assembly-time truncation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .plan_store import PlanStore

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
BUDGET_CONSTRAINTS = 400

# Minimum section sizes — sections below this are kept whole, never truncated
MIN_SECTION_TOKENS = 50


# ---------------------------------------------------------------------------
# Stack-aware constraints
# ---------------------------------------------------------------------------


def get_default_constraints(stack: str = "") -> str:
    """Return coding constraints tailored to the detected stack."""
    base = """\
- Use str_replace for all edits to existing files. Never overwrite whole files.
- Write only to paths explicitly listed in the current task or approved by the orchestrator.
- Do not modify any file under plans/ or .aimandshoot/ directly.
- If you encounter genuine ambiguity that blocks task completion, set <flag> in your outcome_summary.
- Your response must contain exactly three XML sections: <task_result>, <plan_diff>, <outcome_summary>.
- Do not include prose outside those three XML sections."""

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
    extra_constraints: str = ""  # appended to DEFAULT_CONSTRAINTS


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

    # Read raw content from plan store
    master_plan_raw = store.read_master_plan()
    subplan_raw = store.read_active_subplan(session)
    last_outcome_raw = store.read_last_outcome()
    current_task_raw = store.read_current_task()

    constraints_raw = get_default_constraints(stack)
    if config.extra_constraints:
        constraints_raw = constraints_raw + "\n" + config.extra_constraints.strip()

    # Apply per-section token budgets
    truncated = []

    master_plan, mp_cut = _truncate(master_plan_raw, config.budget_master_plan)
    if mp_cut:
        truncated.append("master_plan")

    subplan, sp_cut = _truncate(subplan_raw, config.budget_subplan)
    if sp_cut:
        truncated.append("current_subplan")

    last_outcome, lo_cut = _truncate(last_outcome_raw, config.budget_last_outcome)
    if lo_cut:
        truncated.append("last_outcome")

    current_task, ct_cut = _truncate(current_task_raw, config.budget_current_task)
    if ct_cut:
        truncated.append("current_task")

    constraints, con_cut = _truncate(constraints_raw, config.budget_constraints)
    if con_cut:
        truncated.append("constraints")

    # Build the prompt
    role_header = _role_header(role, turn)
    sections = {
        "master_plan": master_plan,
        "current_subplan": subplan,
        "last_outcome": last_outcome,
        "current_task": current_task,
        "constraints": constraints,
    }
    prompt_text = _render_prompt(role_header, sections)

    # Check hard maximum — if still over, trim current_task last (it's most important)
    total_est = _estimate_tokens(prompt_text)
    if total_est > config.budget_hard_max:
        overflow = total_est - config.budget_hard_max
        new_ct_budget = max(MIN_SECTION_TOKENS, config.budget_current_task - overflow)
        current_task, _ = _truncate(current_task_raw, new_ct_budget)
        if "current_task" not in truncated:
            truncated.append("current_task")
        sections["current_task"] = current_task
        prompt_text = _render_prompt(role_header, sections)

    # Final token estimates per section
    section_tokens = {
        name: _estimate_tokens(_wrap(name, content))
        for name, content in sections.items()
    }

    return AssembledPrompt(
        text=prompt_text,
        estimated_tokens=_estimate_tokens(prompt_text),
        sections=section_tokens,
        truncated_sections=truncated,
        turn=turn,
        role=role,
    )


def assemble_opus_replan_prompt(
    store: PlanStore,
    trigger: str,
    failure_history: Optional[list[str]] = None,
    config: Optional[AssemblerConfig] = None,
) -> AssembledPrompt:
    """
    Build a specialised prompt for Opus when it is called mid-project to replan.

    Includes the full master plan, all subplan statuses, the last N outcomes,
    and the specific trigger (flag content, phase completion, or failure history).

    Args:
        store:           An initialised PlanStore.
        trigger:         Why Opus is being called ('flag', 'phase_complete',
                         'retry_exhausted', 'human_replan').
        failure_history: For retry_exhausted triggers, the list of previous
                         Sonnet attempt summaries for the failed task.
        config:          Optional budget overrides.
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
    if failure_history:
        trigger_section += "\n**Previous attempt summaries:**\n"
        for i, attempt in enumerate(failure_history, 1):
            trigger_section += f"\nAttempt {i}:\n{attempt}\n"

    # Build as custom opus prompt
    role_header = _role_header("opus", turn) + f"\n\n**Replan trigger:** {trigger}"

    sections = {
        "master_plan": _truncate(master_plan_raw, config.budget_master_plan * 2)[0],
        "current_subplan": _truncate(subplans_combined, config.budget_subplan * 2)[0],
        "last_outcome": _truncate(last_outcome_raw, config.budget_last_outcome)[0],
        "current_task": trigger_section,
        "constraints": get_default_constraints(stack),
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


def _truncate(text: str, token_budget: int) -> tuple[str, bool]:
    """
    Truncate text to fit within token_budget (estimated tokens).
    Returns (truncated_text, was_truncated).
    Truncation appends a note so the model knows content was cut.
    """
    if not text:
        return text, False
    char_budget = token_budget * 4
    if len(text) <= char_budget:
        return text, False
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
            f"You are the Architect. Turn {turn}. "
            "Decompose goals into precise plans. "
            "Produce only the three required XML sections in your response."
        )
    return (
        f"You are the Builder. Turn {turn}. "
        "Execute the current task precisely and completely. "
        "Produce only the three required XML sections in your response."
    )


def _render_prompt(role_header: str, sections: dict[str, str]) -> str:
    """
    Render the five XML sections into a complete prompt string.
    Section order is fixed per the plan spec.
    """
    order = [
        "master_plan",
        "current_subplan",
        "last_outcome",
        "current_task",
        "constraints",
    ]
    parts = [role_header, ""]
    for name in order:
        content = sections.get(name, "")
        parts.append(_wrap(name, content))
        parts.append("")
    return "\n".join(parts).rstrip()
