"""
test_audit.py — Tests for cost tracking, budget enforcement, and audit queries.
"""
from __future__ import annotations
import pytest
from aimandshoot.state.audit import (
    BudgetExceededError, BudgetStatus, SessionCost,
    check_budget, enforce_budget, get_session_cost, record_turn_cost,
)
from aimandshoot.state.plan_store import PlanStore


class TestRecordTurnCost:
    def test_records_to_session(self, plan_store: PlanStore):
        record_turn_cost(plan_store, 1, "claude-sonnet-4-6", 4000, 2000, 0.042)
        session = plan_store.read_session()
        usage = session["token_usage"]
        assert usage["total_input_tokens"] == 4000
        assert usage["total_output_tokens"] == 2000
        assert abs(usage["total_cost"] - 0.042) < 1e-6

    def test_records_to_audit_log(self, plan_store: PlanStore):
        record_turn_cost(plan_store, 1, "claude-sonnet-4-6", 4000, 2000, 0.042)
        events = plan_store.read_audit(event_type="token_usage")
        assert len(events) == 1
        assert events[0]["model"] == "claude-sonnet-4-6"
        assert events[0]["turn"] == 1

    def test_cache_tokens_recorded(self, plan_store: PlanStore):
        record_turn_cost(plan_store, 1, "claude-sonnet-4-6", 1000, 500, 0.01,
                         cache_write_tokens=3000, cache_read_tokens=2000)
        events = plan_store.read_audit(event_type="token_usage")
        assert events[0]["cache_write_tokens"] == 3000
        assert events[0]["cache_read_tokens"] == 2000

    def test_multiple_turns_accumulate(self, plan_store: PlanStore):
        for i in range(5):
            record_turn_cost(plan_store, i, "claude-sonnet-4-6", 1000, 500, 0.01)
        session = plan_store.read_session()
        assert session["token_usage"]["total_input_tokens"] == 5000
        assert abs(session["token_usage"]["total_cost"] - 0.05) < 1e-6


class TestGetSessionCost:
    def test_empty_session(self, plan_store: PlanStore):
        cost = get_session_cost(plan_store)
        assert isinstance(cost, SessionCost)
        assert cost.total_cost == 0.0
        assert cost.turns == []

    def test_populated_session(self, plan_store: PlanStore):
        record_turn_cost(plan_store, 1, "claude-sonnet-4-6", 4000, 2000, 0.042)
        record_turn_cost(plan_store, 2, "claude-opus-4-6", 3000, 1000, 0.12)
        cost = get_session_cost(plan_store)
        assert len(cost.turns) == 2
        assert abs(cost.total_cost - 0.162) < 1e-6
        assert "claude-sonnet-4-6" in cost.by_model
        assert "claude-opus-4-6" in cost.by_model


class TestBudgetEnforcement:
    def test_under_budget(self, plan_store: PlanStore):
        record_turn_cost(plan_store, 1, "claude-sonnet-4-6", 4000, 2000, 1.0)
        status = check_budget(plan_store, budget_limit=10.0, alert_threshold=7.0)
        assert not status.over_budget
        assert not status.at_alert
        assert status.remaining == 9.0

    def test_at_alert_threshold(self, plan_store: PlanStore):
        record_turn_cost(plan_store, 1, "claude-sonnet-4-6", 4000, 2000, 7.5)
        status = check_budget(plan_store, budget_limit=10.0, alert_threshold=7.0)
        assert status.at_alert
        assert not status.over_budget

    def test_over_budget(self, plan_store: PlanStore):
        record_turn_cost(plan_store, 1, "claude-sonnet-4-6", 4000, 2000, 11.0)
        status = check_budget(plan_store, budget_limit=10.0)
        assert status.over_budget

    def test_enforce_budget_raises(self, plan_store: PlanStore):
        record_turn_cost(plan_store, 1, "claude-sonnet-4-6", 4000, 2000, 11.0)
        with pytest.raises(BudgetExceededError):
            enforce_budget(plan_store, budget_limit=10.0)

    def test_enforce_budget_ok(self, plan_store: PlanStore):
        record_turn_cost(plan_store, 1, "claude-sonnet-4-6", 4000, 2000, 1.0)
        # Should not raise
        enforce_budget(plan_store, budget_limit=10.0)
