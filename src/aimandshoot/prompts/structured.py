"""
structured.py — The structured plan contract (roadmap Phase 2).

Models used to report plan changes as free-text XML that the engine read back
with regexes (`parser.py`). A model that misspelled a tag, wrapped a checklist
in prose, or put the phase number in the wrong place was silently half-read.
This module replaces that with a defined schema per call site, delivered as a
*submission tool* the model calls to finish:

    submit_turn    builder, end of every turn — progress + outcome
    submit_plan    architect, project init    — the whole plan
    submit_replan  architect, escalation      — the parts of the plan it changes

Using a tool rather than a provider "JSON mode" keeps the router unchanged:
native tool use already works on Anthropic (tool_use) and Gemini
(function_call), and the mock speaks it too. The tool is offered, not forced
(`tool_choice` is incompatible with Anthropic extended thinking), so the
engine handles three outcomes:

  1. A valid submission                 → used as-is.
  2. An invalid submission              → the validation errors go back to the
                                          model as a tool error so it can fix
                                          them in the same conversation.
  3. No submission, plain text instead  → the legacy XML parser in parser.py
                                          is the fallback, and the engine logs
                                          and audits that it was used.

The schemas use only the JSON-schema subset both providers accept (type,
properties, required, items, enum, description) — Gemini rejects keywords
such as `additionalProperties`, so bounds are enforced here in `validate()`
instead of in the schema.

Everything returned from here is built into the same dataclasses the XML
parser produces (`ParsedResponse`, `PlanDiff`, …), so downstream code does not
care which path a response took.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .parser import (
    OutcomeSummary,
    ParsedResponse,
    ParseError,
    PlanDiff,
    TaskResult,
    extract_tag,
    parse_response,
)

SUBMIT_TURN = "submit_turn"
SUBMIT_PLAN = "submit_plan"
SUBMIT_REPLAN = "submit_replan"

SUBMISSION_TOOLS = frozenset({SUBMIT_TURN, SUBMIT_PLAN, SUBMIT_REPLAN})


class StructuredOutputError(ParseError):
    """A submission was made but does not match its schema.

    `problems` lists every mismatch (not just the first), phrased so the
    model can fix all of them in one correction.
    """

    def __init__(self, tool: str, problems: list[str]) -> None:
        self.tool = tool
        self.problems = problems
        super().__init__(
            f"{tool} input does not match its schema: " + "; ".join(problems)
        )


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

_TASK_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "description": {
            "type": "string",
            "description": "One line naming the task. This text is the task's identity "
            "— later turns report progress by quoting it exactly.",
        },
        "details": {
            "type": "string",
            "description": "Optional extra lines (acceptance criteria, files, notes).",
        },
        "done": {
            "type": "boolean",
            "description": "true only if the existing code already satisfies this task.",
        },
    },
    "required": ["description", "done"],
}

_PHASE_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "number": {"type": "integer", "description": "Phase number, starting at 1."},
        "title": {"type": "string", "description": "Short phase title."},
        "notes": {
            "type": "string",
            "description": "Optional prose shown above the task list (goal, scope).",
        },
        "tasks": {"type": "array", "items": _TASK_SCHEMA},
    },
    "required": ["number", "title", "tasks"],
}

SUBMIT_TURN_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": "Explanation of the work done this turn.",
        },
        "completed_tasks": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Every task you completed or verified as already done this "
            "turn, each copied verbatim from the phase checklist WITHOUT the "
            '"- [ ]" checkbox. Empty if nothing was finished.',
        },
        "phase": {
            "type": "integer",
            "description": "Phase number those tasks belong to. Omit for the active phase.",
        },
        "next_task": {
            "type": "string",
            "description": "Name and description of the next task to execute. "
            "Omit ONLY when every task in every phase is checked.",
        },
        "what_was_done": {
            "type": "string",
            "description": "One-sentence summary of this turn.",
        },
        "files_changed": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Paths of the files you created or edited.",
        },
        "decisions_locked": {
            "type": "string",
            "description": "Design decisions future turns must respect (optional).",
        },
        "flag": {
            "type": "string",
            "description": "A blocking ambiguity, only if you are blocked (optional).",
        },
    },
    "required": ["summary", "completed_tasks", "what_was_done"],
}

SUBMIT_PLAN_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "stack": {
            "type": "string",
            "description": "Detected stack, e.g. Python/FastAPI/pytest.",
        },
        "test_command": {
            "type": "string",
            "description": 'Command that runs the tests, e.g. "python -m pytest tests/ -x -q". '
            "Empty string if the project has no tests yet.",
        },
        "master_plan": {
            "type": "string",
            "description": "Full master_plan.md content (markdown): goal, phases, constraints.",
        },
        "phases": {"type": "array", "items": _PHASE_SCHEMA},
        "next_task": {
            "type": "string",
            "description": "Name and description of the first task to execute.",
        },
    },
    "required": ["stack", "test_command", "master_plan", "phases"],
}

SUBMIT_REPLAN_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "summary": {"type": "string", "description": "What you changed and why."},
        "master_plan": {
            "type": "string",
            "description": "Replacement master_plan.md content. Omit to keep the current one.",
        },
        "phases": {
            "type": "array",
            "items": _PHASE_SCHEMA,
            "description": "Phases you rewrote, each in full. Phases you omit are kept as they are.",
        },
        "next_task": {
            "type": "string",
            "description": "Name and description of the next task to execute.",
        },
    },
    "required": ["summary"],
}


def _tool(name: str, description: str, schema: dict) -> dict:
    """A tool declaration in the router's (Anthropic) shape."""
    return {"name": name, "description": description, "input_schema": schema}


SUBMIT_TURN_TOOL = _tool(
    SUBMIT_TURN,
    "Finish this turn. Call exactly once, after your last file tool call, to report "
    "which plan tasks are now done, what to do next, and what happened. The turn "
    "ends when this call is accepted.",
    SUBMIT_TURN_SCHEMA,
)

SUBMIT_PLAN_TOOL = _tool(
    SUBMIT_PLAN,
    "Submit the project plan. Call exactly once with the stack, test command, master "
    "plan and every phase with its tasks.",
    SUBMIT_PLAN_SCHEMA,
)

SUBMIT_REPLAN_TOOL = _tool(
    SUBMIT_REPLAN,
    "Submit your revised plan. Call exactly once. Include only what changes: a new "
    "master plan, the phases you rewrote, and the next task.",
    SUBMIT_REPLAN_SCHEMA,
)

TOOLS_BY_NAME = {
    SUBMIT_TURN: SUBMIT_TURN_TOOL,
    SUBMIT_PLAN: SUBMIT_PLAN_TOOL,
    SUBMIT_REPLAN: SUBMIT_REPLAN_TOOL,
}


# ---------------------------------------------------------------------------
# Validation — the JSON-schema subset the schemas above use
# ---------------------------------------------------------------------------

_JSON_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "integer": int,
}


def validate(value: Any, schema: dict, path: str = "") -> list[str]:
    """Return every way `value` fails `schema` (empty list = valid).

    Supports type, properties, required, items and enum — the subset the
    submission schemas use. Unknown keys in an object are ignored rather than
    rejected: a model adding a harmless extra field is not worth a retry.
    """
    where = path or "input"
    expected = schema.get("type")
    if expected:
        py_type = _JSON_TYPES[expected]
        # bool is a subclass of int in Python; JSON keeps them apart.
        ok = isinstance(value, py_type) and not (
            expected == "integer" and isinstance(value, bool)
        )
        if not ok:
            return [f"{where} must be {expected}, got {_json_type_name(value)}"]

    problems: list[str] = []
    if "enum" in schema and value not in schema["enum"]:
        problems.append(f"{where} must be one of {schema['enum']}, got {value!r}")

    if expected == "object":
        for key in schema.get("required", []):
            if key not in value or value[key] is None:
                problems.append(f"{_join(path, key)} is required")
        for key, sub in schema.get("properties", {}).items():
            if key in value and value[key] is not None:
                problems.extend(validate(value[key], sub, _join(path, key)))
    elif expected == "array" and "items" in schema:
        for i, item in enumerate(value):
            problems.extend(validate(item, schema["items"], f"{where}[{i}]"))
    return problems


def _join(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


def _json_type_name(value: Any) -> str:
    if value is None:
        return "null"
    for name, py_type in _JSON_TYPES.items():
        if isinstance(value, py_type) and not (name == "integer" and isinstance(value, bool)):
            return name
    if isinstance(value, float):
        return "number"
    return type(value).__name__


def _clean(text: Optional[str]) -> Optional[str]:
    if text is None:
        return None
    text = str(text).strip()
    return text or None


def _task_identity(text: str) -> str:
    """Normalise a quoted task to the identity the subplan merge compares:
    checkbox prefix removed, whitespace collapsed. Models often paste the
    checkbox along with the text even when told not to; that is not worth a
    rejection."""
    t = " ".join(str(text).split())
    for prefix in ("- [x] ", "- [X] ", "- [ ] ", "- [>] ", "[x] ", "[ ] ", "- "):
        if t.startswith(prefix):
            t = t[len(prefix):]
            break
    return t.strip()


# ---------------------------------------------------------------------------
# submit_turn (builder)
# ---------------------------------------------------------------------------


def parse_turn_submission(payload: Any) -> ParsedResponse:
    """Validate a `submit_turn` input and build a ParsedResponse from it.

    The subplan update is synthesised in the engine's own canonical form
    (an optional "## Phase N" heading and one "- [x] task" line per completed
    task), so the existing merge — which refuses any task not already on disk
    — keeps guarding the plan exactly as before.
    """
    problems = validate(payload, SUBMIT_TURN_SCHEMA)
    if not problems and payload.get("phase") is not None and payload["phase"] < 1:
        problems.append("phase must be 1 or greater")
    if not problems:
        empty = [i for i, t in enumerate(payload["completed_tasks"]) if not _task_identity(t)]
        if empty:
            problems.append(f"completed_tasks{empty} must not be empty strings")
    if problems:
        raise StructuredOutputError(SUBMIT_TURN, problems)

    completed = list(dict.fromkeys(_task_identity(t) for t in payload["completed_tasks"]))
    phase = payload.get("phase")
    subplan_update = None
    if completed:
        # The heading always comes first and never carries a stray digit: the
        # engine reads a phase number from the first line, and with no
        # heading a task such as "wire up phase 2 routing" would be taken as
        # naming phase 2.
        heading = f"## Phase {phase}" if phase is not None else "## Active phase"
        subplan_update = "\n".join([heading] + [f"- [x] {t}" for t in completed])

    next_task = _clean(payload.get("next_task"))
    plan_diff = PlanDiff(
        raw=_render_turn_plan_diff(completed, phase, next_task),
        subplan_update=subplan_update,
        next_task=next_task,
        completed_tasks=completed,
        phase=phase,
    )
    files = [f.strip() for f in payload.get("files_changed") or [] if str(f).strip()]
    flag = _clean(payload.get("flag"))
    outcome = OutcomeSummary(
        raw=_clean(payload["what_was_done"]) or "",
        what_was_done=_clean(payload["what_was_done"]),
        decisions_locked=_clean(payload.get("decisions_locked")),
        files_changed=files,
        flag=flag,
    )
    return ParsedResponse(
        task_result=TaskResult(raw=_clean(payload["summary"]) or ""),
        plan_diff=plan_diff,
        outcome_summary=outcome,
        has_flag=flag is not None,
        master_plan_changed=False,
        prose_stripped=False,
        raw_response="",
        structured=True,
    )


def _render_turn_plan_diff(
    completed: list[str], phase: Optional[int], next_task: Optional[str]
) -> str:
    """Human-readable plan change for the approval screen."""
    where = f" (phase {phase})" if phase is not None else ""
    lines = [f"Completed{where}:"]
    lines += [f"- [x] {t}" for t in completed] or ["(none)"]
    if next_task:
        lines.append(f"Next: {next_task}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# submit_plan / submit_replan (architect)
# ---------------------------------------------------------------------------


@dataclass
class PlanPhase:
    number: int
    markdown: str  # rendered subplan file content


@dataclass
class ArchitectPlan:
    """A plan (or a partial plan, for a replan) ready for the plan store.

    Fields left as None mean "unchanged". `structured` records which path
    produced it, so the engine can audit fallbacks.
    """

    master_plan: Optional[str] = None
    phases: list[PlanPhase] = field(default_factory=list)
    next_task: Optional[str] = None
    stack: str = ""
    test_command: str = ""
    summary: str = ""
    structured: bool = False


def render_phase(phase: dict) -> str:
    """Render one structured phase as a subplan file.

    Every task becomes a markdown checkbox. That format is load-bearing
    (progress is counted from the boxes), and the prompts used to plead for
    it; rendering it here makes a malformed task list impossible.
    """
    title = " ".join(str(phase.get("title", "")).split())
    heading = f"# Phase {phase['number']}" + (f": {title}" if title else "")
    parts = [heading, ""]
    notes = _clean(phase.get("notes"))
    if notes:
        parts += [notes, ""]
    for task in phase["tasks"]:
        box = "x" if task.get("done") else " "
        parts.append(f"- [{box}] {' '.join(str(task['description']).split())}")
        details = _clean(task.get("details"))
        if details:
            parts += [f"  {line}" if line.strip() else "" for line in details.splitlines()]
    return "\n".join(parts).rstrip() + "\n"


def _phase_problems(phases: list, require_some: bool) -> list[str]:
    problems: list[str] = []
    if require_some and not phases:
        problems.append("phases must contain at least one phase")
    seen: set = set()
    for i, ph in enumerate(phases):
        n = ph["number"]
        if n < 1:
            problems.append(f"phases[{i}].number must be 1 or greater")
        if n in seen:
            problems.append(f"phases[{i}].number {n} is duplicated")
        seen.add(n)
        if not ph["tasks"]:
            problems.append(f"phases[{i}].tasks must contain at least one task")
        names: set = set()
        for j, task in enumerate(ph["tasks"]):
            ident = _task_identity(task["description"])
            if not ident:
                problems.append(f"phases[{i}].tasks[{j}].description must not be empty")
            elif ident in names:
                # Progress is matched by task text, so two identical tasks in
                # one phase could never be ticked independently.
                problems.append(
                    f"phases[{i}].tasks[{j}].description duplicates another task "
                    "in the same phase"
                )
            names.add(ident)
    return problems


def parse_plan_submission(payload: Any) -> ArchitectPlan:
    """Validate a `submit_plan` input (project init)."""
    problems = validate(payload, SUBMIT_PLAN_SCHEMA)
    if not problems:
        if not _clean(payload["master_plan"]):
            problems.append("master_plan must not be empty")
        problems += _phase_problems(payload["phases"], require_some=True)
    if problems:
        raise StructuredOutputError(SUBMIT_PLAN, problems)

    return ArchitectPlan(
        master_plan=payload["master_plan"].strip(),
        phases=_rendered_phases(payload["phases"]),
        next_task=_clean(payload.get("next_task")),
        stack=_clean(payload.get("stack")) or "",
        test_command=sanitise_test_command(payload.get("test_command") or ""),
        summary="Initial plan created.",
        structured=True,
    )


def parse_replan_submission(payload: Any) -> ArchitectPlan:
    """Validate a `submit_replan` input (architect escalation)."""
    problems = validate(payload, SUBMIT_REPLAN_SCHEMA)
    if not problems:
        if "master_plan" in payload and payload["master_plan"] is not None and not _clean(
            payload["master_plan"]
        ):
            problems.append("master_plan must not be empty when given (omit it to keep the current plan)")
        problems += _phase_problems(payload.get("phases") or [], require_some=False)
        if not (payload.get("phases") or _clean(payload.get("master_plan")) or _clean(payload.get("next_task"))):
            problems.append("a replan must change something: give master_plan, phases or next_task")
    if problems:
        raise StructuredOutputError(SUBMIT_REPLAN, problems)

    return ArchitectPlan(
        master_plan=_clean(payload.get("master_plan")),
        phases=_rendered_phases(payload.get("phases") or []),
        next_task=_clean(payload.get("next_task")),
        summary=_clean(payload.get("summary")) or "",
        structured=True,
    )


def _rendered_phases(phases: list) -> list[PlanPhase]:
    return [
        PlanPhase(number=ph["number"], markdown=render_phase(ph))
        for ph in sorted(phases, key=lambda p: p["number"])
    ]


def sanitise_test_command(command: str) -> str:
    """Models sometimes answer "no tests" as a shell comment ("# No automated
    tests…") — that would run as a silent no-op and report tests as passed.
    Treat it as no test command."""
    command = (command or "").strip()
    return "" if command.startswith("#") else command


# ---------------------------------------------------------------------------
# Legacy XML fallbacks — used only when a model answers in text instead of
# calling its submission tool. Kept so an older prompt habit, or a provider
# that ignores the tool, degrades to the old behaviour instead of failing.
# ---------------------------------------------------------------------------


def plan_from_legacy_init_xml(text: str) -> ArchitectPlan:
    """The pre-Phase-2 init contract: <master_plan>, <phase number="N">,
    <stack>, <test_command>, <next_task>. Never raises — a field that is
    missing is left empty, as before."""
    import re

    phases = [
        PlanPhase(number=int(m.group(1)), markdown=m.group(2).strip())
        for m in re.finditer(r'<phase\s+number="(\d+)">(.*?)</phase>', text, re.DOTALL)
    ]
    return ArchitectPlan(
        master_plan=_clean(extract_tag(text, "master_plan")),
        phases=phases,
        next_task=_clean(extract_tag(text, "next_task")),
        stack=_clean(extract_tag(text, "stack")) or "",
        test_command=sanitise_test_command(extract_tag(text, "test_command") or ""),
        structured=False,
    )


def plan_from_legacy_replan_xml(text: str, active_phase: int) -> ArchitectPlan:
    """The pre-Phase-2 replan contract (the three-section XML). A
    <subplan_update> replaced the active phase's subplan wholesale.

    Raises ParseError when the three sections are missing, exactly as the old
    path did — an unparseable replan must never reach the plan store."""
    parsed = parse_response(text)
    diff = parsed.plan_diff
    phases = (
        [PlanPhase(number=active_phase, markdown=diff.subplan_update)]
        if diff.subplan_update
        else []
    )
    return ArchitectPlan(
        master_plan=diff.master_plan_update if diff.master_plan_changed else None,
        phases=phases,
        next_task=diff.next_task,
        summary=parsed.outcome_summary.what_was_done or "",
        structured=False,
    )
