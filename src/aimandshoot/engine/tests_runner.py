"""
tests_runner.py — Auto-test runner and retry budget manager.

Two responsibilities:

1. TEST RUNNER
   Executes the configured test command after every file write.
   Captures stdout/stderr. Returns a TestResult with pass/fail and output.
   Fires automatically — the orchestrator calls run_tests() after
   any turn that produced file changes.

2. RETRY BUDGET
   Each task has a maximum retry count (default 3).
   Each test failure, tool error, or human rejection increments the counter.
   On retry 1 and 2: Sonnet gets the failure details and tries again.
   On retry 3: Sonnet gets all previous attempt details + "last attempt" flag.
   After retry 3 fails: auto-escalate to Opus.

   Retry counts live in session.json under "retry_counts" keyed by task name.
   They are reset to 0 when a task completes successfully.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from ..state.plan_store import PlanStore


# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

DEFAULT_TEST_COMMAND = "python -m pytest"
DEFAULT_TIMEOUT      = 120    # seconds
MAX_RETRIES          = 3      # escalate to Opus after this many failures


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class TestResult:
    """
    The result of one test suite run.

    passed:       True if the test command exited with code 0.
    output:       Combined stdout + stderr from the test run.
    exit_code:    The process exit code.
    timed_out:    True if the process was killed by the timeout.
    command:      The exact command that was run.
    """
    passed: bool
    output: str
    exit_code: int
    timed_out: bool = False
    command: str = ""


@dataclass
class RetryStatus:
    """
    Current retry state for a task.

    task_name:       The task being retried.
    attempt:         The current attempt number (1 = first try).
    max_retries:     The configured maximum.
    exhausted:       True if attempt > max_retries — escalate to Opus.
    is_last_attempt: True on the final allowed attempt.
    history:         List of failure summaries from previous attempts.
    """
    task_name: str
    attempt: int
    max_retries: int
    exhausted: bool
    is_last_attempt: bool
    history: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Test runner
# ---------------------------------------------------------------------------

def run_tests(
    root: Path,
    command: str = DEFAULT_TEST_COMMAND,
    timeout: int = DEFAULT_TIMEOUT,
    sandbox: bool = False,
) -> TestResult:
    """
    Run the test suite in the project root directory.

    Args:
        root:     Project root — tests run with cwd=root.
        command:  Shell command to execute (e.g. 'python -m pytest tests/').
        timeout:  Maximum seconds before killing the process.
        sandbox:  If True, skip execution and return a synthetic pass result.

    Returns:
        TestResult with pass/fail, output, and exit code.
    """
    if sandbox:
        return TestResult(
            passed=True,
            output="[SANDBOX] Test runner skipped.",
            exit_code=0,
            command=command,
        )

    if not command or not command.strip():
        return TestResult(
            passed=True,
            output="[INFO] No test command configured — skipping tests.",
            exit_code=0,
            command=command,
        )

    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return TestResult(
            passed=False,
            output=f"Test suite timed out after {timeout}s.",
            exit_code=-1,
            timed_out=True,
            command=command,
        )
    except OSError as e:
        return TestResult(
            passed=False,
            output=f"Failed to launch test command: {e}",
            exit_code=-1,
            command=command,
        )

    output = _combine(proc.stdout, proc.stderr)
    return TestResult(
        passed=(proc.returncode == 0),
        output=output,
        exit_code=proc.returncode,
        command=command,
    )


# ---------------------------------------------------------------------------
# Retry budget
# ---------------------------------------------------------------------------

def get_retry_status(
    store: PlanStore,
    task_name: str,
    max_retries: int = MAX_RETRIES,
) -> RetryStatus:
    """
    Read the current retry state for a task from session.json.

    Attempt 1 means the task has never failed (first try).
    Attempt 2 means it failed once and is being retried.
    Attempt max_retries+1 means exhausted — escalate to Opus.

    Args:
        store:       Initialised PlanStore.
        task_name:   The task identifier (e.g. 'implement_assembler').
        max_retries: Maximum retries before escalation.

    Returns:
        RetryStatus with current attempt count and history.
    """
    session = store.read_session()
    retry_counts = session.get("retry_counts", {})
    failures = retry_counts.get(task_name, {})

    if isinstance(failures, int):
        # Legacy format — convert
        count = failures
        history = []
    else:
        count = failures.get("count", 0)
        history = failures.get("history", [])

    attempt = count + 1   # attempt 1 = no prior failures

    return RetryStatus(
        task_name=task_name,
        attempt=attempt,
        max_retries=max_retries,
        exhausted=(attempt > max_retries),
        is_last_attempt=(attempt == max_retries),
        history=history,
    )


def record_failure(
    store: PlanStore,
    task_name: str,
    failure_summary: str,
    max_retries: int = MAX_RETRIES,
) -> RetryStatus:
    """
    Record a task failure and increment the retry counter.

    Args:
        store:           Initialised PlanStore.
        task_name:       The task that failed.
        failure_summary: A brief description of what went wrong this attempt.
                         This is fed back to Sonnet on the next retry and to
                         Opus if escalation is triggered.
        max_retries:     Maximum retries before escalation.

    Returns:
        Updated RetryStatus after recording the failure.
    """
    session = store.read_session()
    retry_counts = session.setdefault("retry_counts", {})

    existing = retry_counts.get(task_name, {"count": 0, "history": []})
    if isinstance(existing, int):
        existing = {"count": existing, "history": []}

    existing["count"] += 1
    existing["history"].append(failure_summary)
    retry_counts[task_name] = existing
    store.write_session(session)

    store.append_audit("task_failure", {
        "task": task_name,
        "attempt": existing["count"],
        "summary": failure_summary,
    })

    return get_retry_status(store, task_name, max_retries)


def reset_retry(store: PlanStore, task_name: str) -> None:
    """
    Reset the retry counter for a task to zero (called on success).

    Args:
        store:     Initialised PlanStore.
        task_name: The task that completed successfully.
    """
    session = store.read_session()
    retry_counts = session.get("retry_counts", {})
    if task_name in retry_counts:
        del retry_counts[task_name]
        store.write_session(session)


def build_retry_context(status: RetryStatus) -> str:
    """
    Build the retry context string injected into Sonnet's next prompt.

    On attempt 2: includes the single previous failure summary.
    On attempt 3: includes all previous failures and a "last attempt" flag.
    On attempt 1: returns empty string (no prior failures).

    Args:
        status: The current RetryStatus for the task.

    Returns:
        A string to append to the <last_outcome> section of the prompt.
    """
    if status.attempt <= 1 or not status.history:
        return ""

    lines = [f"\n⚠ RETRY {status.attempt - 1} of {status.max_retries} for task '{status.task_name}'"]

    if status.is_last_attempt:
        lines.append("⚠ THIS IS YOUR LAST ATTEMPT before architect escalation.")
        lines.append("  Review ALL previous failures carefully before proceeding.\n")
    
    lines.append("Previous failure(s):")
    for i, summary in enumerate(status.history, 1):
        lines.append(f"  Attempt {i}: {summary}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _combine(stdout: str, stderr: str) -> str:
    parts = []
    if stdout and stdout.strip():
        parts.append(stdout)
    if stderr and stderr.strip():
        parts.append(stderr)
    return "\n".join(parts)