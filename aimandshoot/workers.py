"""
workers.py — Parallel Sonnet worker coordination.

When Opus marks tasks in a subplan as parallelisable, the orchestrator
spawns one Sonnet worker per task. Each worker runs independently,
assembles its own prompt, calls the router, and returns a WorkerResult.

Three guarantees:
  1. Workers only run if their tasks have no shared file dependencies.
     Conflict detection compares declared file lists before spawning.
  2. Workers write to a staging area, not directly to disk.
     The orchestrator merges and applies changes after all workers complete
     and the human approves the combined diff.
  3. If any worker fails, all results are returned — the orchestrator
     decides whether to retry failed workers or fall back to sequential.

Usage:
    tasks = [
        ParallelTask(name="task_a", prompt="...", expected_files=["src/a.py"]),
        ParallelTask(name="task_b", prompt="...", expected_files=["src/b.py"]),
    ]
    conflict = check_conflicts(tasks)
    if conflict:
        # fall back to sequential
    else:
        results = run_parallel(tasks, call_fn=router.call_model)
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Callable, Optional


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class ParallelTask:
    """
    One task to be executed by a parallel Sonnet worker.

    name:           Task identifier (must be unique within the batch).
    prompt:         The assembled prompt string for this task.
    expected_files: Files this task is expected to write/modify.
                    Used for conflict detection before spawning.
    model:          Model to use (defaults to Sonnet).
    metadata:       Arbitrary extra data passed through to WorkerResult.
    """
    name: str
    prompt: str
    expected_files: list[str] = field(default_factory=list)
    model: str = "claude-sonnet-4-6"
    metadata: dict = field(default_factory=dict)


@dataclass
class WorkerResult:
    """
    The result from one parallel worker.

    task_name:    Name of the task this result is for.
    ok:           True if the worker completed without error.
    response:     Raw model response string (empty if ok=False).
    error:        Error message if ok=False.
    input_tokens: Actual input tokens used.
    output_tokens: Actual output tokens used.
    cost:         Cost in USD for this worker's call.
    """
    task_name: str
    ok: bool
    response: str = ""
    error: Optional[str] = None
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0


@dataclass
class ConflictReport:
    """Result of a pre-spawn conflict check."""
    has_conflict: bool
    conflicting_tasks: list[tuple[str, str]] = field(default_factory=list)
    conflicting_files: list[str] = field(default_factory=list)

    def describe(self) -> str:
        if not self.has_conflict:
            return "No conflicts detected."
        lines = ["File conflicts detected — cannot parallelise:"]
        for file in self.conflicting_files:
            tasks = [t for t, f in self.conflicting_tasks if f == file]
            lines.append(f"  '{file}' claimed by: {', '.join(tasks)}")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Conflict detection
# ---------------------------------------------------------------------------

def check_conflicts(tasks: list[ParallelTask]) -> ConflictReport:
    """
    Check whether any two tasks declare overlapping file dependencies.

    Two tasks conflict if they both list the same file in expected_files.
    Tasks with empty expected_files lists are assumed safe (no files declared).

    Args:
        tasks: List of ParallelTask to check.

    Returns:
        ConflictReport with has_conflict=True if any overlap found.
    """
    seen: dict[str, str] = {}       # file -> first task name that claims it
    conflicts: list[tuple[str, str]] = []  # (task_name, file)
    conflict_files: set[str] = set()

    for task in tasks:
        for f in task.expected_files:
            if f in seen:
                # Conflict: this file was already claimed by another task
                if f not in conflict_files:
                    conflicts.append((seen[f], f))
                    conflict_files.add(f)
                conflicts.append((task.name, f))
            else:
                seen[f] = task.name

    return ConflictReport(
        has_conflict=bool(conflicts),
        conflicting_tasks=conflicts,
        conflicting_files=list(conflict_files),
    )


# ---------------------------------------------------------------------------
# Parallel runner
# ---------------------------------------------------------------------------

def run_parallel(
    tasks: list[ParallelTask],
    call_fn: Callable[[str, str], object],
    timeout: float = 120.0,
) -> list[WorkerResult]:
    """
    Spawn one thread per task and run all workers concurrently.

    Each worker calls call_fn(prompt, model) and stores the result.
    All threads are joined before returning — this function blocks until
    all workers complete or timeout.

    Args:
        tasks:    List of ParallelTask to run concurrently.
        call_fn:  Callable(prompt: str, model: str) -> RouterResponse.
                  Must be thread-safe. Typically router.call_model.
        timeout:  Per-worker timeout in seconds.

    Returns:
        List of WorkerResult, one per task, in the same order as tasks.
        Failed workers have ok=False — the caller handles retries.
    """
    if not tasks:
        return []

    results: list[Optional[WorkerResult]] = [None] * len(tasks)
    threads: list[threading.Thread] = []

    for i, task in enumerate(tasks):
        t = threading.Thread(
            target=_worker_thread,
            args=(i, task, call_fn, results),
            name=f"worker-{task.name}",
            daemon=True,
        )
        threads.append(t)

    # Start all workers
    for t in threads:
        t.start()

    # Join all workers
    for t in threads:
        t.join(timeout=timeout)

    # Any thread still alive after timeout = timed out
    final: list[WorkerResult] = []
    for i, (task, t) in enumerate(zip(tasks, threads)):
        if t.is_alive():
            final.append(WorkerResult(
                task_name=task.name,
                ok=False,
                error=f"Worker '{task.name}' timed out after {timeout}s.",
            ))
        elif results[i] is None:
            final.append(WorkerResult(
                task_name=task.name,
                ok=False,
                error=f"Worker '{task.name}' produced no result.",
            ))
        else:
            final.append(results[i])

    return final


def _worker_thread(
    index: int,
    task: ParallelTask,
    call_fn: Callable,
    results: list,
) -> None:
    """Thread target — calls the model and stores the result."""
    try:
        response = call_fn(task.prompt, task.model)
        # RouterResponse has .text, .input_tokens, .output_tokens, .cost
        results[index] = WorkerResult(
            task_name=task.name,
            ok=True,
            response=getattr(response, "text", str(response)),
            input_tokens=getattr(response, "input_tokens", 0),
            output_tokens=getattr(response, "output_tokens", 0),
            cost=getattr(response, "cost", 0.0),
        )
    except Exception as e:
        results[index] = WorkerResult(
            task_name=task.name,
            ok=False,
            error=str(e),
        )


# ---------------------------------------------------------------------------
# Result helpers used by the orchestrator
# ---------------------------------------------------------------------------

def all_succeeded(results: list[WorkerResult]) -> bool:
    """Return True if every worker result has ok=True."""
    return all(r.ok for r in results)


def failed_workers(results: list[WorkerResult]) -> list[WorkerResult]:
    """Return only the failed WorkerResults."""
    return [r for r in results if not r.ok]


def total_cost(results: list[WorkerResult]) -> float:
    """Sum the cost across all worker results."""
    return sum(r.cost for r in results)


def format_parallel_summary(results: list[WorkerResult]) -> str:
    """
    Format a human-readable summary of parallel worker results.
    Used by the approval gate to display the combined diff header.
    """
    lines = [f"Parallel run: {len(results)} worker(s)"]
    for r in results:
        status = "✓" if r.ok else "✗"
        cost_str = f"  ${r.cost:.4f}" if r.ok else ""
        err_str = f"  ERROR: {r.error}" if not r.ok else ""
        lines.append(
            f"  [{status}] {r.task_name:<30} "
            f"in={r.input_tokens:>6,}  out={r.output_tokens:>6,}"
            f"{cost_str}{err_str}"
        )
    total = total_cost(results)
    lines.append(f"  Total cost: ${total:.4f}")
    return "\n".join(lines)