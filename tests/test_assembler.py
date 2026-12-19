"""
test_assembler.py — Tests for prompt assembly, token budgets,
cache block split, and truncation logic.
"""

from __future__ import annotations

import pytest

from aimandshoot.prompts.assembler import (
    BUDGET_HARD_MAX,
    BUDGET_TOTAL,
    AssemblerConfig,
    AssembledPrompt,
    assemble_prompt,
    assemble_opus_replan_prompt,
    get_default_constraints,
    _estimate_tokens,
    _truncate,
    _wrap,
    _extract_goal,
    _extract_lookahead,
)
from aimandshoot.state.plan_store import PlanStore


# ======================================================================
# Token Estimation Heuristic
# ======================================================================


class TestEstimateTokens:
    def test_empty_string_returns_one(self):
        assert _estimate_tokens("") == 1

    def test_one_char_per_four(self):
        assert _estimate_tokens("x" * 400) == 100

    def test_realistic_text(self):
        text = "Hello world, this is a test prompt for the assembler."
        tokens = _estimate_tokens(text)
        # ~52 chars → ~13 tokens
        assert 10 <= tokens <= 20


# ======================================================================
# Truncation
# ======================================================================


class TestTruncate:
    def test_no_truncation_for_short_text(self):
        text = "short text"
        result, was_cut = _truncate(text, 100)
        assert result == text
        assert not was_cut

    def test_truncation_adds_marker(self):
        text = "x" * 1000
        result, was_cut = _truncate(text, 50)
        assert was_cut
        assert "[... truncated to fit token budget ...]" in result
        assert len(result) < len(text)

    def test_tail_truncation(self):
        text = "x" * 1000
        result, was_cut = _truncate(text, 50, tail=True)
        assert was_cut
        assert result.startswith("[... truncated")

    def test_empty_string_not_truncated(self):
        result, was_cut = _truncate("", 100)
        assert result == ""
        assert not was_cut


# ======================================================================
# XML Wrapping
# ======================================================================


class TestWrap:
    def test_wrap_with_content(self):
        result = _wrap("current_task", "do the thing")
        assert result == "<current_task>\ndo the thing\n</current_task>"

    def test_wrap_empty_content(self):
        result = _wrap("current_task", "")
        assert result == "<current_task></current_task>"


# ======================================================================
# Goal Extraction
# ======================================================================


class TestExtractGoal:
    def test_extracts_first_content_line(self):
        # _extract_goal strips '#' markers and returns first non-empty content
        plan = "# Master Plan\n\nBuild a FastAPI app.\n\nMore details..."
        goal = _extract_goal(plan)
        assert goal == "Master Plan"  # heading text after stripping #

    def test_plain_text_plan(self):
        plan = "Build a FastAPI app with SQLite."
        assert _extract_goal(plan) == "Build a FastAPI app with SQLite."

    def test_empty_plan(self):
        assert _extract_goal("") == "unknown goal"

    def test_only_headings(self):
        assert _extract_goal("# Title\n## Subtitle") == "Title"


# ======================================================================
# Lookahead Extraction
# ======================================================================


class TestExtractLookahead:
    def test_extracts_pending_tasks(self):
        subplan = "- [x] done\n- [>] current\n- [ ] next 1\n- [ ] next 2\n- [ ] next 3\n- [ ] next 4"
        current_task = "# current\ndo something"
        result = _extract_lookahead(subplan, current_task)
        assert "next 1" in result
        assert "next 2" in result
        assert "next 3" in result
        assert "next 4" not in result  # only 3 lookahead tasks

    def test_no_pending_tasks(self):
        subplan = "- [x] done\n- [x] also done"
        result = _extract_lookahead(subplan, "")
        assert result == ""

    def test_empty_subplan(self):
        assert _extract_lookahead("", "") == ""


# ======================================================================
# Stack-Aware Constraints
# ======================================================================


class TestConstraints:
    def test_python_constraints(self):
        c = get_default_constraints("Python/FastAPI")
        assert "docstring" in c
        assert "type hint" in c

    def test_typescript_constraints(self):
        c = get_default_constraints("TypeScript/Next.js")
        assert "JSDoc" in c
        assert "any" in c.lower()

    def test_go_constraints(self):
        c = get_default_constraints("Go/Gin")
        assert "GoDoc" in c

    def test_rust_constraints(self):
        c = get_default_constraints("Rust/Actix")
        assert "doc comment" in c

    def test_empty_stack_defaults_to_python(self):
        c = get_default_constraints("")
        assert "docstring" in c

    def test_tool_use_rules_documented(self):
        """Builder prompts must teach the tool workflow — read before
        str_replace, verbatim old_str, and rejection handling."""
        c = get_default_constraints("")
        assert "read_file" in c
        assert "verbatim" in c
        assert "exactly once" in c
        assert "rejected" in c

    def test_architect_constraints_omit_tool_rules(self):
        """The architect has no file tools — its constraints must not claim
        it does, but must still carry its submission contract."""
        c = get_default_constraints("", role="architect")
        assert "read_file" not in c
        assert "submit_replan" in c
        for field_name in ("master_plan", "phases", "next_task"):
            assert field_name in c, field_name

    def test_response_template_documents_submission_fields(self):
        """Every submit_turn field must be named in the prompt — models omit
        fields (completed_tasks, next_task, what_was_done) never shown to
        them, whatever the tool schema says."""
        c = get_default_constraints("")
        assert "submit_turn" in c
        for field_name in (
            "completed_tasks",
            "next_task",
            "what_was_done",
            "files_changed",
            "decisions_locked",
            "flag",
        ):
            assert field_name in c, field_name

    def test_no_xml_contract_left_in_prompts(self):
        """The XML response contract is gone from what models are told —
        only the fallback parser still understands it."""
        for role in ("builder", "architect"):
            c = get_default_constraints("", role=role)
            assert "XML sections" not in c
            assert "<subplan_update>" not in c

    def test_constraints_fit_budget(self):
        """The full constraints block must fit its budget untruncated."""
        from aimandshoot.prompts.assembler import BUDGET_CONSTRAINTS, _estimate_tokens

        c = get_default_constraints("javascript")
        assert _estimate_tokens(c) < BUDGET_CONSTRAINTS

    def test_common_constraints_always_present(self):
        """All stacks must include the core agent rules."""
        for stack in ["Python", "TypeScript", "Go", "Rust", "Ruby", "Node"]:
            c = get_default_constraints(stack)
            assert "str_replace" in c
            assert "plans/" in c
            assert "submit_turn" in c


# ======================================================================
# Full Prompt Assembly
# ======================================================================


class TestAssemblePrompt:
    def test_basic_assembly(self, seeded_store: PlanStore):
        result = assemble_prompt(seeded_store, role="sonnet")
        assert isinstance(result, AssembledPrompt)
        assert result.turn == 3
        assert result.role == "sonnet"

    def test_prompt_under_hard_max(self, seeded_store: PlanStore):
        result = assemble_prompt(seeded_store, role="sonnet")
        assert result.estimated_tokens <= BUDGET_HARD_MAX

    def test_all_sections_present(self, seeded_store: PlanStore):
        result = assemble_prompt(seeded_store, role="sonnet")
        # Must contain all 8 XML sections
        for section in [
            "project_context", "master_plan", "current_subplan",
            "current_task", "constraints",
        ]:
            assert f"<{section}>" in result.text, f"Missing <{section}>"
            assert f"</{section}>" in result.text, f"Missing </{section}>"

    def test_sections_token_counts_populated(self, seeded_store: PlanStore):
        result = assemble_prompt(seeded_store, role="sonnet")
        # At minimum these must be positive
        assert result.sections.get("master_plan", 0) > 0
        assert result.sections.get("current_task", 0) > 0
        assert result.sections.get("constraints", 0) > 0

    def test_role_header_for_sonnet(self, seeded_store: PlanStore):
        result = assemble_prompt(seeded_store, role="sonnet")
        assert "Builder" in result.text

    def test_role_header_for_opus(self, seeded_store: PlanStore):
        result = assemble_prompt(seeded_store, role="opus")
        assert "Architect" in result.text

    def test_human_note_included(self, seeded_store: PlanStore):
        seeded_store.write_human_note("Use Redis instead of SQLite")
        result = assemble_prompt(seeded_store, role="sonnet")
        assert "Redis" in result.text

    def test_human_note_absent_when_empty(self, seeded_store: PlanStore):
        result = assemble_prompt(seeded_store, role="sonnet")
        # Empty sections are omitted entirely from the prompt
        assert "<human_note>" not in result.text


# ======================================================================
# Cache Block Split
# ======================================================================


class TestCacheBlockSplit:
    def test_cached_blocks_exist(self, seeded_store: PlanStore):
        result = assemble_prompt(seeded_store, role="sonnet")
        assert result.cached_blocks is not None
        assert len(result.cached_blocks) == 2  # stable + per-phase

    def test_cached_block_1_contains_stable_sections(self, seeded_store: PlanStore):
        result = assemble_prompt(seeded_store, role="sonnet")
        stable = result.cached_blocks[0]
        assert "<project_context>" in stable
        assert "<master_plan>" in stable
        assert "<constraints>" in stable

    def test_cached_block_2_contains_subplan(self, seeded_store: PlanStore):
        result = assemble_prompt(seeded_store, role="sonnet")
        subplan = result.cached_blocks[1]
        assert "<current_subplan>" in subplan

    def test_dynamic_text_contains_per_turn_sections(self, seeded_store: PlanStore):
        result = assemble_prompt(seeded_store, role="sonnet")
        dynamic = result.dynamic_text
        assert "<current_task>" in dynamic

    def test_stable_block_unchanged_across_turns(self, seeded_store: PlanStore):
        """The stable block should NOT change between turns.
        This is the key invariant that makes caching effective."""
        r1 = assemble_prompt(seeded_store, role="sonnet")
        # Simulate turn advance
        seeded_store.increment_turn()
        seeded_store.write_current_task("A completely different task now")
        r2 = assemble_prompt(seeded_store, role="sonnet")

        # Stable block must be identical
        assert r1.cached_blocks[0] == r2.cached_blocks[0], \
            "Stable cache block changed between turns — cache will miss!"

    def test_per_phase_block_changes_on_phase_change(self, seeded_store: PlanStore):
        r1 = assemble_prompt(seeded_store, role="sonnet")
        # Simulate phase change
        seeded_store.write_subplan(2, "- [ ] new phase task")
        seeded_store.update_session(active_phase=2)
        r2 = assemble_prompt(seeded_store, role="sonnet")

        # Per-phase block should differ
        assert r1.cached_blocks[1] != r2.cached_blocks[1]


# ======================================================================
# Opus Replan Prompt
# ======================================================================


class TestOpusReplanPrompt:
    def test_replan_prompt_includes_trigger(self, seeded_store: PlanStore):
        result = assemble_opus_replan_prompt(
            seeded_store, trigger="retry_exhausted"
        )
        assert "retry_exhausted" in result.text

    def test_replan_with_failure_history(self, seeded_store: PlanStore):
        result = assemble_opus_replan_prompt(
            seeded_store,
            trigger="retry_exhausted",
            failure_history=["Attempt 1 failed: import error", "Attempt 2 failed: syntax"]
        )
        assert "Attempt 1" in result.text
        assert "import error" in result.text

    def test_replan_prompt_requires_checkbox_tasks(self, seeded_store: PlanStore):
        """Subplan updates must demand '- [ ]' checkboxes — progress tracking
        counts them, and non-checkbox lists show as zero tasks."""
        result = assemble_opus_replan_prompt(seeded_store, trigger="retry_exhausted")
        assert "- [ ]" in result.text
        assert "checkbox" in result.text.lower()

    def test_replan_role_is_opus(self, seeded_store: PlanStore):
        result = assemble_opus_replan_prompt(seeded_store, trigger="human_replan")
        assert result.role == "opus"
        assert "Architect" in result.text


# ---------------------------------------------------------------------------
# recent_history — context depth > 1 pulls older completed-turn records
# ---------------------------------------------------------------------------


class TestRecentHistory:
    def _seed_turns(self, store, n):
        for i in range(1, n + 1):
            store.append_completed(f"Turn {i}: did thing {i}")

    def test_default_depth_has_no_recent_history(self, seeded_store):
        self._seed_turns(seeded_store, 4)
        result = assemble_prompt(seeded_store, role="sonnet")
        assert "<recent_history>" not in result.text
        # newest record still rides along as last_outcome
        assert "Turn 4" in result.text

    def test_depth_three_includes_two_older_records(self, seeded_store):
        self._seed_turns(seeded_store, 4)
        cfg = AssemblerConfig(recent_turns=3)
        result = assemble_prompt(seeded_store, role="sonnet", config=cfg)
        assert "<recent_history>" in result.text
        # depth 3 = last_outcome (turn 4) + two records before it
        assert "Turn 2" in result.text and "Turn 3" in result.text
        assert "Turn 1" not in result.text
        # the newest record must not be duplicated into recent_history
        history = result.text.split("<recent_history>")[1].split(
            "</recent_history>"
        )[0]
        assert "Turn 4" not in history

    def test_depth_larger_than_available_takes_all_older(self, seeded_store):
        self._seed_turns(seeded_store, 2)
        cfg = AssemblerConfig(recent_turns=5)
        result = assemble_prompt(seeded_store, role="sonnet", config=cfg)
        assert "Turn 1" in result.text

    def test_zero_depth_behaves_like_default(self, seeded_store):
        self._seed_turns(seeded_store, 3)
        cfg = AssemblerConfig(recent_turns=0)
        result = assemble_prompt(seeded_store, role="sonnet", config=cfg)
        assert "<recent_history>" not in result.text

    def test_recent_history_stays_out_of_cached_blocks(self, seeded_store):
        self._seed_turns(seeded_store, 4)
        cfg = AssemblerConfig(recent_turns=3)
        result = assemble_prompt(seeded_store, role="sonnet", config=cfg)
        for block in result.cached_blocks:
            assert "<recent_history>" not in block
        assert "<recent_history>" in result.dynamic_text

    def test_recent_history_respects_budget(self, seeded_store):
        for i in range(1, 4):
            seeded_store.append_completed(f"Turn {i}: " + ("x" * 4000))
        cfg = AssemblerConfig(recent_turns=3, budget_recent_history=100)
        result = assemble_prompt(seeded_store, role="sonnet", config=cfg)
        assert "recent_history" in result.truncated_sections


class TestSteeringReachesTheArchitect:
    """A live run was told "no external deps" and installed Tailwind one turn
    later; the replan that followed kept the same stack. The note never
    reached the architect and the replan never said why it was called."""

    def test_replan_prompt_carries_the_humans_reason(self, seeded_store: PlanStore):
        result = assemble_opus_replan_prompt(
            seeded_store,
            trigger="human_replan",
            reason="plain HTML/CSS/JS, no build step",
        )
        assert "plain HTML/CSS/JS, no build step" in result.text
        assert "human asked for this replan" in result.text.lower()

    def test_replan_prompt_reads_the_human_note(self, seeded_store: PlanStore):
        seeded_store.write_human_note("stop adding dependencies")
        result = assemble_opus_replan_prompt(seeded_store, trigger="human_replan")
        assert "stop adding dependencies" in result.text

    def test_replan_prompt_carries_standing_constraints(
        self, seeded_store: PlanStore
    ):
        seeded_store.add_constraint("no external dependencies")
        result = assemble_opus_replan_prompt(seeded_store, trigger="phase_complete")
        assert "no external dependencies" in result.text
        assert "HARD CONSTRAINTS" in result.text

    def test_no_reason_leaves_the_prompt_unchanged(self, seeded_store: PlanStore):
        result = assemble_opus_replan_prompt(seeded_store, trigger="retry_exhausted")
        assert "human asked for this replan" not in result.text.lower()


class TestConstraintsReachEveryTurn:
    def test_constraints_are_in_the_builder_prompt(self, seeded_store: PlanStore):
        seeded_store.add_constraint("no external dependencies")
        result = assemble_prompt(seeded_store)
        assert "no external dependencies" in result.text
        assert "HARD CONSTRAINTS" in result.text

    def test_constraints_are_cached_not_per_turn(self, seeded_store: PlanStore):
        """They belong in the stable block: a rule that holds every turn
        should not re-bill as fresh input tokens on every call."""
        seeded_store.add_constraint("no external dependencies")
        result = assemble_prompt(seeded_store)
        assert any("no external dependencies" in b for b in result.cached_blocks)

    def test_no_constraints_adds_nothing(self, seeded_store: PlanStore):
        result = assemble_prompt(seeded_store)
        assert "HARD CONSTRAINTS" not in result.text
