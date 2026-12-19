"""
parser.py — Extracts structured XML sections from model responses.

Since roadmap Phase 2 this is the *fallback* path. Models now finish by
calling a submission tool whose input is validated against a schema
(`structured.py`); this regex parser only runs when a model answers in plain
text instead. The dataclasses below are shared by both paths.

Every model response must contain exactly three XML sections:

    <task_result>       the work product of this turn           </task_result>
    <plan_diff>         subplan and master plan updates         </plan_diff>
    <outcome_summary>   what happened, decisions locked, files  </outcome_summary>

The parser extracts each section independently. It is tolerant of:
- Prose before or after the XML blocks (stripped and ignored)
- Extra whitespace and blank lines inside sections
- Missing optional sub-tags (returns None for those fields)
- Malformed XML that would crash a real XML parser

It does NOT tolerate:
- Entirely missing required sections (raises ParseError)
- A response with no XML structure at all (raises ParseError)

The parser uses regex over a real XML parser intentionally:
- Model responses are not always valid XML (unescaped chars, etc.)
- Regex degrades gracefully; lxml or ElementTree raises on malformed input
- The three top-level tags are the contract, not a full XML document
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class ParseError(Exception):
    """Raised when a required section is missing or the response is empty."""


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class TaskResult:
    """
    The work product of the turn.
    For Sonnet: code written, analysis done, test output.
    For Opus: updated plan content, task definitions.
    """
    raw: str                    # full text inside <task_result>


@dataclass
class SubplanUpdate:
    """Status changes to the active subplan extracted from <plan_diff>."""
    raw: str                    # full text inside <subplan_update>


@dataclass
class PlanDiff:
    """
    Structured content extracted from <plan_diff>.

    subplan_update:       text of <subplan_update> if present
    master_plan_changed:  True if <master_plan_changed> is 'true'
    master_plan_update:   text of <master_plan_update> if present
    next_task:            text of <next_task> if present
    completed_tasks:      (structured path) task texts reported done
    phase:                (structured path) phase those tasks belong to
    raw:                  full text inside <plan_diff>, or a readable
                          rendering of a structured submission
    """
    raw: str
    subplan_update: Optional[str] = None
    master_plan_changed: bool = False
    master_plan_update: Optional[str] = None
    next_task: Optional[str] = None
    completed_tasks: list[str] = field(default_factory=list)
    phase: Optional[int] = None


@dataclass
class OutcomeSummary:
    """
    Structured content extracted from <outcome_summary>.

    what_was_done:     text of <what_was_done>
    decisions_locked:  text of <decisions_locked> if present
    files_changed:     list of filenames extracted from <files_changed>
    flag:              text of <flag> if present (triggers Opus escalation)
    raw:               full text inside <outcome_summary>
    """
    raw: str
    what_was_done: Optional[str] = None
    decisions_locked: Optional[str] = None
    files_changed: list[str] = field(default_factory=list)
    flag: Optional[str] = None


@dataclass
class ParsedResponse:
    """
    The fully parsed result of one model turn.

    All three required sections are always present (or ParseError was raised).
    Metadata about parse quality is included for the orchestrator to act on.
    """
    task_result: TaskResult
    plan_diff: PlanDiff
    outcome_summary: OutcomeSummary
    has_flag: bool               # True if outcome_summary.flag is set
    master_plan_changed: bool    # True if plan_diff.master_plan_changed is True
    prose_stripped: bool         # True if prose outside XML tags was found and stripped
    raw_response: str            # the original model response, unmodified
    structured: bool = False     # True if built from a validated tool submission


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def parse_response(response: str) -> ParsedResponse:
    """
    Parse a model response string into a ParsedResponse.

    Args:
        response: The raw string returned by the model API.

    Returns:
        A ParsedResponse with all three sections populated.

    Raises:
        ParseError: If any of the three required top-level sections is missing,
                    or if the response is empty or whitespace-only.
    """
    if not response or not response.strip():
        raise ParseError("Model returned an empty response.")

    # Check for prose outside the three required tags
    prose_stripped = _has_prose_outside_tags(response)

    # Extract the three required sections
    task_result_raw = _extract_tag(response, "task_result")
    plan_diff_raw = _extract_tag(response, "plan_diff")
    outcome_summary_raw = _extract_tag(response, "outcome_summary")

    if task_result_raw is None:
        raise ParseError("Response missing required <task_result> section.")
    if plan_diff_raw is None:
        raise ParseError("Response missing required <plan_diff> section.")
    if outcome_summary_raw is None:
        raise ParseError("Response missing required <outcome_summary> section.")

    task_result = TaskResult(raw=task_result_raw.strip())
    plan_diff = _parse_plan_diff(plan_diff_raw)
    outcome_summary = _parse_outcome_summary(outcome_summary_raw)

    return ParsedResponse(
        task_result=task_result,
        plan_diff=plan_diff,
        outcome_summary=outcome_summary,
        has_flag=outcome_summary.flag is not None,
        master_plan_changed=plan_diff.master_plan_changed,
        prose_stripped=prose_stripped,
        raw_response=response,
    )


def extract_tag(text: str, tag: str) -> Optional[str]:
    """
    Public wrapper around _extract_tag for use by other modules.
    Returns the content inside the first matching XML tag, or None.
    """
    return _extract_tag(text, tag)


# ---------------------------------------------------------------------------
# Internal parsers
# ---------------------------------------------------------------------------

def _parse_plan_diff(raw: str) -> PlanDiff:
    """Parse the content inside <plan_diff>."""
    subplan_update = _extract_tag(raw, "subplan_update")
    master_plan_update = _extract_tag(raw, "master_plan_update")
    next_task = _extract_tag(raw, "next_task")

    # master_plan_changed: look for <master_plan_changed>true</master_plan_changed>
    changed_raw = _extract_tag(raw, "master_plan_changed")
    master_plan_changed = (
        changed_raw is not None and changed_raw.strip().lower() == "true"
    )

    return PlanDiff(
        raw=raw.strip(),
        subplan_update=subplan_update.strip() if subplan_update else None,
        master_plan_changed=master_plan_changed,
        master_plan_update=master_plan_update.strip() if master_plan_update else None,
        next_task=next_task.strip() if next_task else None,
    )


def _parse_outcome_summary(raw: str) -> OutcomeSummary:
    """Parse the content inside <outcome_summary>."""
    what_was_done = _extract_tag(raw, "what_was_done")
    decisions_locked = _extract_tag(raw, "decisions_locked")
    files_changed_raw = _extract_tag(raw, "files_changed")
    flag = _extract_tag(raw, "flag")

    files_changed = _parse_files_changed(files_changed_raw) if files_changed_raw else []

    return OutcomeSummary(
        raw=raw.strip(),
        what_was_done=what_was_done.strip() if what_was_done else None,
        decisions_locked=decisions_locked.strip() if decisions_locked else None,
        files_changed=files_changed,
        flag=flag.strip() if flag else None,
    )


def _parse_files_changed(raw: str) -> list[str]:
    """
    Extract a list of filenames from <files_changed> content.
    Handles three formats:
      - Markdown list:  - path/to/file.py
      - Bare lines:     path/to/file.py
      - Comma separated: path/to/a.py, path/to/b.py
    """
    files = []
    # Try markdown list items first
    md_items = re.findall(r"^\s*[-*]\s+(.+)$", raw, re.MULTILINE)
    if md_items:
        return [f.strip() for f in md_items if f.strip()]

    # Try comma-separated on a single line
    if "\n" not in raw.strip() and "," in raw:
        return [f.strip() for f in raw.split(",") if f.strip()]

    # Fall back to one path per line
    for line in raw.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            files.append(line)
    return files


# ---------------------------------------------------------------------------
# Regex helpers
# ---------------------------------------------------------------------------

_TAG_PATTERN_CACHE: dict[str, re.Pattern] = {}


def _get_tag_pattern(tag: str) -> re.Pattern:
    """Return a compiled regex pattern for extracting the given XML tag."""
    if tag not in _TAG_PATTERN_CACHE:
        _TAG_PATTERN_CACHE[tag] = re.compile(
            rf"<{re.escape(tag)}>(.*?)</{re.escape(tag)}>",
            re.DOTALL | re.IGNORECASE,
        )
    return _TAG_PATTERN_CACHE[tag]


def _extract_tag(text: str, tag: str) -> Optional[str]:
    """
    Extract the content of the first matching XML tag from text.
    Returns None if the tag is not found.
    """
    pattern = _get_tag_pattern(tag)
    match = pattern.search(text)
    return match.group(1) if match else None


def _has_prose_outside_tags(response: str) -> bool:
    """
    Return True if there is non-whitespace text outside the three required
    XML top-level tags. This indicates the model produced unwanted prose.
    """
    # Remove all content inside the three top-level tags
    stripped = response
    for tag in ("task_result", "plan_diff", "outcome_summary"):
        pattern = _get_tag_pattern(tag)
        stripped = pattern.sub("", stripped)
    return bool(stripped.strip())