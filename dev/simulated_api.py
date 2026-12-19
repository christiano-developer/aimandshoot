"""
simulated_api.py — run the real aimandshoot CLI against a simulated model API.

No API key, no network, no spend. This script stands in for the Anthropic
Messages API: it answers the architect's planning call with a real plan, and
answers each builder turn with native tool calls (list/read/write/str_replace/
run_bash) followed by the three-section XML the parser expects. Everything
else is the shipped package: the CLI, the orchestrator, the safety guards, the
test runner, the approval gate, the TUI, snapshots and the audit log.

The scenario builds a small temperature-conversion module in four turns over
two phases, and deliberately gets one turn wrong first (a wrong Kelvin offset
the tests catch) so the retry path is exercised too.

Usage — any aimandshoot arguments are accepted and passed through:

    mkdir /tmp/aas-demo && cd /tmp/aas-demo
    python /path/to/aimandshoot/dev/simulated_api.py init --goal "Build a temperature conversion module"
    python /path/to/aimandshoot/dev/simulated_api.py start          # full TUI; approve with `a`
    python /path/to/aimandshoot/dev/simulated_api.py start --auto   # approves turns whose tests pass
    python /path/to/aimandshoot/dev/simulated_api.py status
    python /path/to/aimandshoot/dev/simulated_api.py history

Dollar amounts shown during a simulated run are computed from made-up token
counts at the real models' prices. Nothing is sent anywhere and nothing is
charged.

This is a development aid, not part of the installed package. The repo's own
scripted mock (PROVIDER=mock, providers/mock_runner.py) covers builder turns
only; it does not answer the architect's planning call, so `init` with it
writes no plan. See tests/test_simulated_session.py for the same scenario run
headless in the test suite.
"""

from __future__ import annotations

import os
import re
import sys
import types

# ---------------------------------------------------------------------------
# The scenario
# ---------------------------------------------------------------------------

TASK_CREATE = "Create tempconv.py with Celsius/Fahrenheit conversions and unit tests"
TASK_VALIDATE = "Reject temperatures below absolute zero"
TASK_KELVIN = "Add Kelvin conversions"
TASK_README = "Document the module in README.md"

TASKS = [TASK_CREATE, TASK_VALIDATE, TASK_KELVIN, TASK_README]

TEST_COMMAND = "python -m unittest discover -s tests -t ."

MASTER_PLAN = f"""# Master plan: temperature conversion module

## Goal
A small, dependency-free Python module that converts between Celsius,
Fahrenheit and Kelvin, with unit tests.

## Stack
Python 3 standard library only; tests with unittest.

## Phases
1. Core conversions — Celsius/Fahrenheit, validation, tests
2. Kelvin and docs — Kelvin conversions, README

## Constraints
- No third-party dependencies.
- Every change keeps `{TEST_COMMAND}` green.
"""

PHASE_1 = f"""# Phase 1: Core conversions

- [ ] {TASK_CREATE}
- [ ] {TASK_VALIDATE}
"""

PHASE_2 = f"""# Phase 2: Kelvin and docs

- [ ] {TASK_KELVIN}
- [ ] {TASK_README}
"""

TEMPCONV_V1 = '''\
"""tempconv — convert temperatures between scales."""


def c_to_f(celsius: float) -> float:
    """Celsius to Fahrenheit."""
    return celsius * 9 / 5 + 32


def f_to_c(fahrenheit: float) -> float:
    """Fahrenheit to Celsius."""
    return (fahrenheit - 32) * 5 / 9
'''

TESTS_V1 = '''\
import unittest

import tempconv


class TestCelsiusFahrenheit(unittest.TestCase):
    def test_freezing(self):
        self.assertAlmostEqual(tempconv.c_to_f(0), 32)

    def test_boiling(self):
        self.assertAlmostEqual(tempconv.f_to_c(212), 100)

    def test_round_trip(self):
        self.assertAlmostEqual(tempconv.f_to_c(tempconv.c_to_f(37.5)), 37.5)


if __name__ == "__main__":
    unittest.main()
'''

VALIDATE_OLD = '''def c_to_f(celsius: float) -> float:
    """Celsius to Fahrenheit."""
    return celsius * 9 / 5 + 32'''

VALIDATE_NEW = '''ABSOLUTE_ZERO_C = -273.15


def _check(celsius: float) -> float:
    if celsius < ABSOLUTE_ZERO_C:
        raise ValueError(f"{celsius} °C is below absolute zero")
    return celsius


def c_to_f(celsius: float) -> float:
    """Celsius to Fahrenheit."""
    return _check(celsius) * 9 / 5 + 32'''

TESTS_VALIDATE_OLD = '''    def test_round_trip(self):
        self.assertAlmostEqual(tempconv.f_to_c(tempconv.c_to_f(37.5)), 37.5)
'''

TESTS_VALIDATE_NEW = TESTS_VALIDATE_OLD + '''
    def test_below_absolute_zero(self):
        with self.assertRaises(ValueError):
            tempconv.c_to_f(-300)
'''

KELVIN_ANCHOR = '''def f_to_c(fahrenheit: float) -> float:
    """Fahrenheit to Celsius."""
    return (fahrenheit - 32) * 5 / 9'''


def _kelvin_new(offset: str) -> str:
    return KELVIN_ANCHOR + f'''


def c_to_k(celsius: float) -> float:
    """Celsius to Kelvin."""
    return _check(celsius) + {offset}


def k_to_c(kelvin: float) -> float:
    """Kelvin to Celsius."""
    return _check(kelvin - {offset})'''


TESTS_KELVIN_OLD = TESTS_VALIDATE_NEW
TESTS_KELVIN_NEW = TESTS_VALIDATE_NEW + '''

class TestKelvin(unittest.TestCase):
    def test_absolute_zero(self):
        self.assertAlmostEqual(tempconv.c_to_k(-273.15), 0)

    def test_round_trip(self):
        self.assertAlmostEqual(tempconv.k_to_c(tempconv.c_to_k(21.0)), 21.0)
'''

README = f"""# tempconv

Convert temperatures between Celsius, Fahrenheit and Kelvin.

```python
import tempconv
tempconv.c_to_f(100)   # 212.0
tempconv.c_to_k(0)     # 273.15
```

Values below absolute zero raise `ValueError`.

Run the tests with `{TEST_COMMAND}`.
"""


def _builder_script(task: str, attempt: int) -> list[list[tuple[str, dict]]]:
    """Tool-call legs for one builder turn. Each leg is one model response."""
    if task == TASK_CREATE:
        return [
            [("list_files", {"path": "."})],
            [
                ("write_file", {"path": "tempconv.py", "content": TEMPCONV_V1}),
                ("write_file", {"path": "tests/__init__.py", "content": ""}),
                ("write_file", {"path": "tests/test_tempconv.py", "content": TESTS_V1}),
            ],
        ]
    if task == TASK_VALIDATE:
        return [
            [
                ("read_file", {"path": "tempconv.py"}),
                ("read_file", {"path": "tests/test_tempconv.py"}),
            ],
            [
                ("str_replace", {"path": "tempconv.py", "old_str": VALIDATE_OLD,
                                 "new_str": VALIDATE_NEW}),
                ("str_replace", {"path": "tests/test_tempconv.py",
                                 "old_str": TESTS_VALIDATE_OLD,
                                 "new_str": TESTS_VALIDATE_NEW}),
            ],
        ]
    if task == TASK_KELVIN:
        # First attempt uses 273 instead of 273.15; the tests catch it and
        # the orchestrator retries the task.
        offset = "273" if attempt == 1 else "273.15"
        return [
            [
                ("read_file", {"path": "tempconv.py"}),
                ("read_file", {"path": "tests/test_tempconv.py"}),
            ],
            [
                ("str_replace", {"path": "tempconv.py", "old_str": KELVIN_ANCHOR,
                                 "new_str": _kelvin_new(offset)}),
                ("str_replace", {"path": "tests/test_tempconv.py",
                                 "old_str": TESTS_KELVIN_OLD,
                                 "new_str": TESTS_KELVIN_NEW}),
            ],
        ]
    if task == TASK_README:
        return [
            [("read_file", {"path": "tempconv.py"})],
            [("write_file", {"path": "README.md", "content": README})],
            [("run_bash", {"command": TEST_COMMAND})],
        ]
    return []


_SUMMARIES = {
    TASK_CREATE: "Created tempconv.py with c_to_f/f_to_c and three unit tests.",
    TASK_VALIDATE: "c_to_f now rejects values below -273.15 °C; added a test for it.",
    TASK_KELVIN: "Added c_to_k and k_to_c with tests.",
    TASK_README: "Wrote README.md with usage and the test command; tests pass.",
}

# Attempts per task for the life of this process (a fresh client is built for
# every call, so the count cannot live on the client).
_attempts: dict[str, int] = {}


# ---------------------------------------------------------------------------
# Anthropic-shaped responses
# ---------------------------------------------------------------------------


def _usage(prompt: str, out: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        input_tokens=max(1, len(prompt) // 4),
        output_tokens=max(1, len(out) // 4),
        cache_creation_input_tokens=0,
        cache_read_input_tokens=0,
    )


def _text_response(prompt: str, text: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        content=[types.SimpleNamespace(type="text", text=text)],
        usage=_usage(prompt, text),
        stop_reason="end_turn",
    )


def _tool_response(prompt: str, calls: list[tuple[str, dict]], leg: int):
    blocks = [
        types.SimpleNamespace(type="tool_use", id=f"sim_{leg}_{i}", name=name, input=args)
        for i, (name, args) in enumerate(calls)
    ]
    return types.SimpleNamespace(
        content=blocks,
        usage=_usage(prompt, repr(calls)),
        stop_reason="tool_use",
    )


def _flatten(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            b.get("text", "") if isinstance(b, dict) else str(getattr(b, "text", ""))
            for b in content
        )
    return ""


def _init_plan_xml() -> str:
    return (
        "<task_result>\n"
        "<stack>Python 3 (standard library, unittest)</stack>\n"
        f"<test_command>{TEST_COMMAND}</test_command>\n"
        f"<master_plan>{MASTER_PLAN}</master_plan>\n"
        "<subplans>\n"
        f'<phase number="1">{PHASE_1}</phase>\n'
        f'<phase number="2">{PHASE_2}</phase>\n'
        "</subplans>\n"
        "</task_result>\n"
        "<plan_diff><master_plan_changed>true</master_plan_changed>"
        f"<next_task>{TASK_CREATE}</next_task></plan_diff>\n"
        "<outcome_summary><what_was_done>Initial plan created.</what_was_done>"
        "<files_changed></files_changed></outcome_summary>"
    )


def _replan_xml(prompt: str) -> str:
    # Keep the plan and point at the first task the prompt still shows open.
    nxt = next((t for t in TASKS if f"- [ ] {t}" in prompt), "")
    return (
        "<task_result>Reviewed the plan; it still fits. Continuing.</task_result>\n"
        "<plan_diff><master_plan_changed>false</master_plan_changed>"
        f"<next_task>{nxt}</next_task></plan_diff>\n"
        "<outcome_summary><what_was_done>Replan reviewed; no change.</what_was_done>"
        "<files_changed></files_changed></outcome_summary>"
    )


def _final_xml(task: str, files: list[str]) -> str:
    idx = TASKS.index(task)
    nxt = TASKS[idx + 1] if idx + 1 < len(TASKS) else ""
    summary = _SUMMARIES[task]
    files_xml = "\n".join(f"- {f}" for f in files)
    return (
        f"<task_result>{summary}</task_result>\n"
        "<plan_diff>"
        f"<subplan_update>- [x] {task}</subplan_update>"
        "<master_plan_changed>false</master_plan_changed>"
        f"<next_task>{nxt}</next_task>"
        "</plan_diff>\n"
        "<outcome_summary>"
        f"<what_was_done>{summary}</what_was_done>"
        f"<files_changed>\n{files_xml}\n</files_changed>"
        "</outcome_summary>"
    )


def _current_task(prompt: str) -> str:
    m = re.search(r"<current_task>(.*?)</current_task>", prompt, re.DOTALL)
    section = m.group(1) if m else prompt
    for task in TASKS:
        if task in section:
            return task
    return ""


class _Messages:
    def create(self, **kwargs):
        messages = kwargs.get("messages") or []
        prompt = _flatten(messages[0].get("content")) if messages else ""

        tool_names = {
            t.get("name") if isinstance(t, dict) else getattr(t, "name", None)
            for t in (kwargs.get("tools") or [])
        }
        if "tools" not in kwargs or tool_names & {"submit_plan", "submit_replan"}:
            # Architect: single-shot planning or replanning. Since plan updates
            # became structured output the architect is offered submit_plan /
            # submit_replan; answering in text exercises the engine's legacy
            # XML fallback, which still applies the plan.
            if "Replan trigger" in prompt:
                return _text_response(prompt, _replan_xml(prompt))
            if "Decompose" in prompt:
                return _text_response(prompt, _init_plan_xml())
            return _text_response(prompt, "<task_result>No-op.</task_result>")

        task = _current_task(prompt)
        if not task:
            return _text_response(
                prompt,
                "<task_result>No task I recognise.</task_result>"
                "<plan_diff><master_plan_changed>false</master_plan_changed>"
                "<next_task></next_task></plan_diff>"
                "<outcome_summary><what_was_done>Nothing.</what_was_done>"
                "<files_changed></files_changed></outcome_summary>",
            )

        # Which leg of the turn this is = how many tool-result messages so far.
        leg = sum(
            1
            for m in messages
            if isinstance(m, dict)
            and isinstance(m.get("content"), list)
            and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in m["content"])
        )
        if leg == 0:
            _attempts[task] = _attempts.get(task, 0) + 1
        script = _builder_script(task, _attempts.get(task, 1))
        if leg < len(script):
            return _tool_response(prompt, script[leg], leg)

        written = [
            args["path"]
            for calls in script
            for name, args in calls
            if name in ("write_file", "str_replace")
        ]
        return _text_response(prompt, _final_xml(task, list(dict.fromkeys(written))))


class SimulatedClient:
    """Duck-types `anthropic.Anthropic` for the calls aimandshoot makes."""

    def __init__(self) -> None:
        self.messages = _Messages()


def install() -> None:
    """Route every model call in this process to the simulated client."""
    from aimandshoot.providers import router

    os.environ["PROVIDER"] = "mock"
    for key in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "VERTEX_PROJECT_ID"):
        os.environ.pop(key, None)

    def _build_client(provider, *args, **kwargs):
        return SimulatedClient()

    router._build_client = _build_client


def main() -> None:
    install()
    from aimandshoot.cli import main as cli_main

    sys.argv[0] = "aimandshoot"
    cli_main()


if __name__ == "__main__":
    main()
