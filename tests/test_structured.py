"""
test_structured.py — The structured plan contract (roadmap Phase 2).

Schemas, validation, and conversion of submit_turn / submit_plan /
submit_replan inputs into the engine's plan dataclasses. The payloads below
stand in for a model's tool-call input — no provider is involved.
"""

from __future__ import annotations

import pytest

from aimandshoot.prompts.parser import ParseError
from aimandshoot.prompts.structured import (
    SUBMIT_PLAN_SCHEMA,
    SUBMIT_PLAN_TOOL,
    SUBMIT_REPLAN_TOOL,
    SUBMIT_TURN_SCHEMA,
    SUBMIT_TURN_TOOL,
    StructuredOutputError,
    parse_plan_submission,
    parse_replan_submission,
    parse_turn_submission,
    plan_from_legacy_init_xml,
    plan_from_legacy_replan_xml,
    render_phase,
    validate,
)


def _turn(**overrides) -> dict:
    payload = {
        "summary": "Created the model.",
        "completed_tasks": ["create Todo model"],
        "next_task": "implement storage",
        "what_was_done": "Created src/models.py.",
        "files_changed": ["src/models.py"],
    }
    payload.update(overrides)
    return payload


def _plan(**overrides) -> dict:
    payload = {
        "stack": "Python/pytest",
        "test_command": "python -m pytest tests/ -x -q",
        "master_plan": "# Goal\n\nA todo app.",
        "phases": [
            {
                "number": 1,
                "title": "Core",
                "tasks": [
                    {"description": "create Todo model", "done": False},
                    {"description": "implement storage", "done": False},
                ],
            }
        ],
        "next_task": "create Todo model",
    }
    payload.update(overrides)
    return payload


# ======================================================================
# Tool declarations
# ======================================================================


class TestToolDeclarations:
    @pytest.mark.parametrize("tool", [SUBMIT_TURN_TOOL, SUBMIT_PLAN_TOOL, SUBMIT_REPLAN_TOOL])
    def test_router_shape(self, tool):
        """The router takes {name, description, input_schema} and converts it
        for Gemini — the same shape as the file tools."""
        assert set(tool) == {"name", "description", "input_schema"}
        assert tool["input_schema"]["type"] == "object"

    @pytest.mark.parametrize("tool", [SUBMIT_TURN_TOOL, SUBMIT_PLAN_TOOL, SUBMIT_REPLAN_TOOL])
    def test_only_keywords_both_providers_accept(self, tool):
        """Gemini's function declarations reject keywords such as
        additionalProperties; bounds are enforced in validate() instead."""
        allowed = {"type", "properties", "required", "items", "description", "enum"}

        def walk(schema):
            assert set(schema) <= allowed, set(schema) - allowed
            for sub in schema.get("properties", {}).values():
                walk(sub)
            if "items" in schema:
                walk(schema["items"])

        walk(tool["input_schema"])


# ======================================================================
# validate()
# ======================================================================


class TestValidate:
    def test_valid_payload_has_no_problems(self):
        assert validate(_turn(), SUBMIT_TURN_SCHEMA) == []

    def test_reports_every_problem_not_just_the_first(self):
        problems = validate({"summary": 3, "completed_tasks": "a"}, SUBMIT_TURN_SCHEMA)
        assert "what_was_done is required" in problems
        assert "summary must be string, got integer" in problems
        assert "completed_tasks must be array, got string" in problems

    def test_bool_is_not_an_integer(self):
        assert validate(_turn(phase=True), SUBMIT_TURN_SCHEMA) == [
            "phase must be integer, got boolean"
        ]

    def test_nested_paths_are_named(self):
        bad = _plan(phases=[{"number": "1", "title": "Core", "tasks": [{"done": False}]}])
        problems = validate(bad, SUBMIT_PLAN_SCHEMA)
        assert "phases[0].number must be integer, got string" in problems
        assert "phases[0].tasks[0].description is required" in problems

    def test_null_counts_as_missing(self):
        assert "summary is required" in validate(_turn(summary=None), SUBMIT_TURN_SCHEMA)

    def test_extra_fields_are_tolerated(self):
        assert validate(_turn(confidence="high"), SUBMIT_TURN_SCHEMA) == []

    def test_enum(self):
        schema = {"type": "string", "enum": ["a", "b"]}
        assert validate("a", schema) == []
        assert validate("c", schema) == ["input must be one of ['a', 'b'], got 'c'"]

    def test_non_object_payload(self):
        assert validate("hello", SUBMIT_TURN_SCHEMA) == ["input must be object, got string"]


# ======================================================================
# submit_turn
# ======================================================================


class TestTurnSubmission:
    def test_fields_map_onto_parsed_response(self):
        p = parse_turn_submission(_turn(decisions_locked="JSON storage", flag=None))
        assert p.structured is True
        assert p.task_result.raw == "Created the model."
        assert p.plan_diff.next_task == "implement storage"
        assert p.plan_diff.completed_tasks == ["create Todo model"]
        assert p.outcome_summary.what_was_done == "Created src/models.py."
        assert p.outcome_summary.files_changed == ["src/models.py"]
        assert p.outcome_summary.decisions_locked == "JSON storage"
        assert p.has_flag is False
        assert p.master_plan_changed is False

    def test_subplan_update_is_canonical(self):
        p = parse_turn_submission(_turn(completed_tasks=["a", "b"]))
        assert p.plan_diff.subplan_update == "## Active phase\n- [x] a\n- [x] b"

    def test_heading_never_carries_a_stray_phase_number(self):
        """The engine reads a phase number from the first line. Without a
        heading, this task text would route the update to phase 2."""
        p = parse_turn_submission(_turn(completed_tasks=["wire up phase 2 routing"]))
        first_line = p.plan_diff.subplan_update.splitlines()[0]
        assert "2" not in first_line

    def test_explicit_phase_goes_in_the_heading(self):
        p = parse_turn_submission(_turn(phase=3))
        assert p.plan_diff.subplan_update.splitlines()[0] == "## Phase 3"
        assert p.plan_diff.phase == 3

    def test_pasted_checkboxes_and_spacing_are_normalised(self):
        p = parse_turn_submission(
            _turn(completed_tasks=["- [x] create   Todo model", "- [ ] build API", "build API"])
        )
        assert p.plan_diff.completed_tasks == ["create Todo model", "build API"]

    def test_nothing_completed_means_no_subplan_update(self):
        p = parse_turn_submission(_turn(completed_tasks=[]))
        assert p.plan_diff.subplan_update is None
        assert "(none)" in p.plan_diff.raw

    def test_flag_sets_has_flag(self):
        p = parse_turn_submission(_turn(flag="Which error style?"))
        assert p.has_flag
        assert p.outcome_summary.flag == "Which error style?"

    def test_blank_next_task_is_none(self):
        p = parse_turn_submission(_turn(next_task="   "))
        assert p.plan_diff.next_task is None

    def test_readable_plan_diff_for_the_approval_screen(self):
        p = parse_turn_submission(_turn(phase=1))
        assert p.plan_diff.raw == (
            "Completed (phase 1):\n- [x] create Todo model\nNext: implement storage"
        )

    @pytest.mark.parametrize(
        "overrides, problem",
        [
            ({"completed_tasks": ["ok", "  "]}, "completed_tasks[1] must not be empty strings"),
            ({"phase": 0}, "phase must be 1 or greater"),
            ({"what_was_done": None}, "what_was_done is required"),
        ],
    )
    def test_rejections(self, overrides, problem):
        with pytest.raises(StructuredOutputError) as exc:
            parse_turn_submission(_turn(**overrides))
        assert problem in exc.value.problems
        assert exc.value.tool == "submit_turn"

    def test_rejection_is_a_parse_error(self):
        """Callers that already catch ParseError keep working."""
        with pytest.raises(ParseError):
            parse_turn_submission({})


# ======================================================================
# submit_plan
# ======================================================================


class TestPlanSubmission:
    def test_valid_plan(self):
        plan = parse_plan_submission(_plan())
        assert plan.structured
        assert plan.stack == "Python/pytest"
        assert plan.test_command == "python -m pytest tests/ -x -q"
        assert plan.master_plan.startswith("# Goal")
        assert [p.number for p in plan.phases] == [1]
        assert plan.next_task == "create Todo model"

    def test_tasks_are_rendered_as_checkboxes(self):
        """The checkbox format is what progress is counted from — rendering
        it in the engine makes a malformed task list impossible."""
        md = parse_plan_submission(_plan()).phases[0].markdown
        assert md.startswith("# Phase 1: Core\n")
        assert "- [ ] create Todo model\n" in md
        assert "- [ ] implement storage\n" in md

    def test_comment_test_command_treated_as_empty(self):
        plan = parse_plan_submission(_plan(test_command="# No automated tests."))
        assert plan.test_command == ""

    def test_phases_sorted_by_number(self):
        phases = [
            {"number": 2, "title": "B", "tasks": [{"description": "y", "done": False}]},
            {"number": 1, "title": "A", "tasks": [{"description": "x", "done": False}]},
        ]
        plan = parse_plan_submission(_plan(phases=phases))
        assert [p.number for p in plan.phases] == [1, 2]

    @pytest.mark.parametrize(
        "phases, problem",
        [
            ([], "phases must contain at least one phase"),
            (
                [{"number": 1, "title": "A", "tasks": []}],
                "phases[0].tasks must contain at least one task",
            ),
            (
                [
                    {"number": 1, "title": "A", "tasks": [{"description": "x", "done": False}]},
                    {"number": 1, "title": "B", "tasks": [{"description": "y", "done": False}]},
                ],
                "phases[1].number 1 is duplicated",
            ),
            (
                [
                    {
                        "number": 1,
                        "title": "A",
                        "tasks": [
                            {"description": "same task", "done": False},
                            {"description": "same  task", "done": True},
                        ],
                    }
                ],
                "phases[0].tasks[1].description duplicates another task in the same phase",
            ),
            (
                [{"number": 0, "title": "A", "tasks": [{"description": "x", "done": False}]}],
                "phases[0].number must be 1 or greater",
            ),
        ],
    )
    def test_rejections(self, phases, problem):
        with pytest.raises(StructuredOutputError) as exc:
            parse_plan_submission(_plan(phases=phases))
        assert problem in exc.value.problems

    def test_empty_master_plan_rejected(self):
        with pytest.raises(StructuredOutputError) as exc:
            parse_plan_submission(_plan(master_plan="  "))
        assert "master_plan must not be empty" in exc.value.problems


class TestRenderPhase:
    def test_done_tasks_details_and_notes(self):
        md = render_phase(
            {
                "number": 2,
                "title": "  Ship   it ",
                "notes": "Deploy last.",
                "tasks": [
                    {"description": "write README", "done": True, "details": "usage\n\nexamples"},
                    {"description": "tag release", "done": False},
                ],
            }
        )
        assert md == (
            "# Phase 2: Ship it\n\nDeploy last.\n\n"
            "- [x] write README\n  usage\n\n  examples\n"
            "- [ ] tag release\n"
        )


# ======================================================================
# submit_replan
# ======================================================================


class TestReplanSubmission:
    def test_partial_replan_leaves_the_rest_unchanged(self):
        plan = parse_replan_submission({"summary": "s", "next_task": "do x"})
        assert plan.master_plan is None
        assert plan.phases == []
        assert plan.next_task == "do x"

    def test_rewritten_phase_is_rendered(self):
        plan = parse_replan_submission(
            {
                "summary": "split the API task",
                "phases": [
                    {
                        "number": 1,
                        "title": "Core",
                        "tasks": [
                            {"description": "create Todo model", "done": True},
                            {"description": "GET endpoints", "done": False},
                        ],
                    }
                ],
            }
        )
        assert "- [x] create Todo model" in plan.phases[0].markdown
        assert "- [ ] GET endpoints" in plan.phases[0].markdown

    def test_replan_that_changes_nothing_is_rejected(self):
        with pytest.raises(StructuredOutputError) as exc:
            parse_replan_submission({"summary": "looks fine"})
        assert any("must change something" in p for p in exc.value.problems)

    def test_summary_required(self):
        with pytest.raises(StructuredOutputError):
            parse_replan_submission({"next_task": "x"})


# ======================================================================
# Legacy XML fallbacks
# ======================================================================


class TestLegacyFallbacks:
    def test_init_xml(self):
        text = (
            "<task_result><stack>html</stack><test_command># none</test_command>"
            "<master_plan># Plan</master_plan>"
            '<subplans><phase number="1"># P1\n- [ ] t</phase></subplans></task_result>'
            "<plan_diff><next_task>t</next_task></plan_diff>"
        )
        plan = plan_from_legacy_init_xml(text)
        assert plan.structured is False
        assert plan.master_plan == "# Plan"
        assert plan.phases[0].number == 1 and "- [ ] t" in plan.phases[0].markdown
        assert plan.test_command == ""
        assert plan.next_task == "t"

    def test_init_xml_never_raises(self):
        plan = plan_from_legacy_init_xml("no structure at all")
        assert plan.master_plan is None and plan.phases == []

    def test_replan_xml_targets_active_phase(self):
        text = (
            "<task_result>r</task_result>"
            "<plan_diff><subplan_update># P2\n- [ ] new</subplan_update>"
            "<master_plan_changed>true</master_plan_changed>"
            "<master_plan_update># New plan</master_plan_update>"
            "<next_task>new</next_task></plan_diff>"
            "<outcome_summary><what_was_done>replanned</what_was_done></outcome_summary>"
        )
        plan = plan_from_legacy_replan_xml(text, active_phase=2)
        assert plan.phases[0].number == 2
        assert plan.master_plan == "# New plan"
        assert plan.next_task == "new"

    def test_replan_xml_unparseable_raises(self):
        with pytest.raises(ParseError):
            plan_from_legacy_replan_xml("I could not decide.", active_phase=1)
