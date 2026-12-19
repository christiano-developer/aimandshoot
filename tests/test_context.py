"""
test_context.py — Context management: a lean builder turn, and saved notes.

engine/context.py (TurnContext) decides what a builder turn's conversation
no longer needs; engine/context_store.py (ContextStore) keeps the notes the
builder saves with save_context and fetches with fetch_context. The
orchestrator tests at the bottom play the model through the real
ModelConversation (tests/context_scenario.py) or a scripted double.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import aimandshoot.engine.orchestrator as orch_mod
from aimandshoot.engine.context import (
    ELIDE_BATCH_CHARS,
    LIST_FILES_CAP,
    MIN_ELIDE_CHARS,
    TurnContext,
)
from aimandshoot.engine.context_store import (
    CONTEXT_FILE,
    MAX_CONTENT_CHARS,
    ContextStore,
    ContextStoreError,
)
from aimandshoot.engine.orchestrator import Orchestrator, OrchestratorConfig
from aimandshoot.prompts.assembler import AssemblerConfig, assemble_prompt
from aimandshoot.providers.router import RouterResponse, ToolCall
from aimandshoot.state.plan_store import PlanStore
from aimandshoot.ui.approvals import ApprovalResult

from tests.context_scenario import run_scenario

BIG = "x = 1\n" * 400  # 2400 chars — above MIN_ELIDE_CHARS


class _Compactor:
    """A conversation that supports compact_tool_results."""

    def __init__(self):
        self.calls: list[dict] = []

    def compact_tool_results(self, replacements):
        self.calls.append(dict(replacements))
        return len(replacements)


class _Plain:
    """A conversation without the hook (today's providers/router.py)."""


# ======================================================================
# TurnContext — repeat reads
# ======================================================================


class TestRepeatReads:
    def test_unchanged_reread_gets_pointer(self):
        c = TurnContext()
        assert c.read_result("a", "/p/a.py", BIG, display="a.py") == BIG
        out = c.read_result("b", "/p/a.py", BIG, display="a.py")
        assert out.startswith("[a.py is unchanged")
        assert c.usage.deduped_reads == 1
        assert c.usage.dedupe_chars_saved == len(BIG) - len(out)

    def test_changed_file_is_returned_in_full(self):
        c = TurnContext()
        c.read_result("a", "/p/a.py", BIG)
        assert c.read_result("b", "/p/a.py", BIG + "y = 2\n") == BIG + "y = 2\n"
        assert c.usage.deduped_reads == 0

    def test_read_after_own_write_file_is_deduped(self):
        c = TurnContext()
        c.write_result("w", "write_file", "/p/a.py", "OK", content_after=BIG)
        assert c.read_result("r", "/p/a.py", BIG).startswith("[")

    def test_read_after_str_replace_is_full(self):
        """str_replace leaves the model holding a fragment, not the file."""
        c = TurnContext()
        c.read_result("a", "/p/a.py", BIG)
        c.write_result("s", "str_replace", "/p/a.py", "OK", content_after=BIG)
        assert c.read_result("b", "/p/a.py", BIG) == BIG

    def test_avoided_chars_accumulate_per_call(self):
        c = TurnContext()
        c.on_prompt(100)
        c.read_result("a", "/p/a.py", BIG)
        c.on_results_sent()
        c.read_result("b", "/p/a.py", BIG)
        c.on_results_sent()
        c.on_results_sent()
        # The deduped copy stays out of the two calls after it.
        assert c.usage.resent_chars_avoided == 2 * c.usage.dedupe_chars_saved

    def test_list_files_cap(self):
        long = "f\n" * LIST_FILES_CAP
        out = TurnContext.cap_listing(long)
        assert len(out) < len(long)
        assert "subdirectory" in out
        assert TurnContext.cap_listing("short") == "short"


# ======================================================================
# TurnContext — elision
# ======================================================================


class TestElision:
    def test_superseded_read_marked_and_batched(self):
        c = TurnContext()
        c.read_result("a", "/p/a.py", BIG)
        c.read_result("b", "/p/a.py", BIG + "#")  # fresh read supersedes "a"
        assert list(c.marked()) == ["a"]
        conv = _Compactor()
        # Below the batch threshold and under budget: nothing rewritten yet.
        assert c.apply(conv) == 0
        assert conv.calls == []
        # Enough superseded content to make a batch.
        huge = "z" * (ELIDE_BATCH_CHARS + 100)
        c.read_result("c", "/p/b.py", huge)
        c.read_result("d", "/p/b.py", huge + "#")
        assert c.apply(conv) == 2
        assert set(conv.calls[0]) == {"a", "c"}
        assert "read_file('/p/a.py') again" in conv.calls[0]["a"]
        assert c.usage.elided_results == 2
        assert c.marked() == {}

    def test_without_hook_nothing_is_elided(self):
        c = TurnContext(budget_tokens=10)
        c.read_result("a", "/p/a.py", BIG)
        c.on_results_sent()
        c.on_results_sent()
        c.on_results_sent()
        assert c.apply(_Plain()) == 0
        assert c.usage.compaction_supported is False
        assert c.marked() == {}
        # The model still holds a.py in full, so a re-read is still deduped.
        assert c.read_result("b", "/p/a.py", BIG).startswith("[")

    def test_write_file_supersedes_reads_str_replace_does_not(self):
        c = TurnContext()
        c.read_result("a", "/p/a.py", BIG)
        c.write_result("s", "str_replace", "/p/a.py", "OK", content_after=None)
        assert c.marked() == {}
        c.write_result("w", "write_file", "/p/a.py", "OK", content_after="new")
        assert list(c.marked()) == ["a"]

    def test_rerun_command_supersedes_old_output(self):
        c = TurnContext()
        c.bash_result("t1", "pytest -q", BIG)
        c.bash_result("t2", "pytest -q", BIG)
        c.bash_result("t3", "ls", BIG)
        assert list(c.marked()) == ["t1"]
        assert "newer output" in c.marked()["t1"]

    def test_small_results_never_marked(self):
        c = TurnContext()
        small = "y" * (MIN_ELIDE_CHARS - 1)
        c.bash_result("t1", "pytest", small)
        c.bash_result("t2", "pytest", small)
        assert c.marked() == {}

    def test_budget_elides_oldest_outside_recent_steps(self):
        c = TurnContext(budget_tokens=1000)  # 4000 chars
        c.on_prompt(100)
        c.read_result("old1", "/p/1.py", BIG)
        c.on_results_sent()
        c.read_result("old2", "/p/2.py", BIG)
        c.on_results_sent()
        c.read_result("recent", "/p/3.py", BIG)
        conv = _Compactor()
        assert c.apply(conv) >= 1
        elided = set(conv.calls[0])
        assert "old1" in elided
        assert "recent" not in elided  # inside KEEP_RECENT_STEPS
        # An elided read is forgotten: reading it again returns it in full.
        assert c.read_result("again", "/p/1.py", BIG) == BIG

    def test_result_without_call_id_is_never_elided(self):
        """Gemini calls can arrive without ids — the conversation could not
        address such a result, so it is never chosen."""
        c = TurnContext(budget_tokens=10)
        c.read_result("", "/p/1.py", BIG)
        c.on_results_sent()
        c.on_results_sent()
        c.on_results_sent()
        conv = _Compactor()
        c.apply(conv)
        assert conv.calls == []

    def test_usage_dict_has_token_estimates(self):
        d = TurnContext().usage.as_dict()
        assert "est_tokens_resent" in d and "est_tokens_avoided" in d


# ======================================================================
# ContextStore
# ======================================================================


@pytest.fixture
def store(tmp_path: Path) -> ContextStore:
    return ContextStore(tmp_path)


class TestContextStore:
    def test_save_fetch_roundtrip(self, store, tmp_path):
        assert "Saved 'api/errors'" in store.save("api/errors", "KeyError → 404", turn=3,
                                                  tags=["api"])
        out = store.fetch(key="api/errors", turn=4)
        assert "KeyError → 404" in out and "tags: api" in out
        data = json.loads((tmp_path / CONTEXT_FILE).read_text())
        assert data["entries"]["api/errors"]["fetches"] == 1
        assert data["entries"]["api/errors"]["last_used_turn"] == 4

    def test_replace_and_delete(self, store):
        store.save("k", "one", turn=1)
        assert store.save("k", "two", turn=2).startswith("Replaced")
        assert "two" in store.fetch(key="k")
        store.delete("k")
        with pytest.raises(ContextStoreError):
            store.fetch(key="k")

    @pytest.mark.parametrize("key", ["", " ", "-lead", "a b", "x" * 65, "../up"])
    def test_invalid_keys(self, store, key):
        with pytest.raises(ContextStoreError):
            store.save(key, "c")

    def test_content_limits(self, store):
        with pytest.raises(ContextStoreError, match="limit"):
            store.save("k", "a" * (MAX_CONTENT_CHARS + 1))
        with pytest.raises(ContextStoreError, match="delete=true"):
            store.save("k", "   ")

    @pytest.mark.parametrize("secret", [
        "key is sk-ant-api03-abcdefghijklmnop",
        "AKIAABCDEFGHIJKLMNOP",
        "-----BEGIN RSA PRIVATE KEY-----",
        "ghp_" + "a" * 36,
    ])
    def test_secret_content_refused(self, store, secret):
        with pytest.raises(ContextStoreError, match="credential"):
            store.save("k", secret)

    def test_entry_cap_names_lru(self, store, monkeypatch):
        import aimandshoot.engine.context_store as cs
        monkeypatch.setattr(cs, "MAX_ENTRIES", 3)
        store.save("a", "1", turn=1)
        store.save("b", "2", turn=2)
        store.save("c", "3", turn=3)
        store.fetch(key="a", turn=9)  # a is now recently used
        with pytest.raises(ContextStoreError) as e:
            store.save("d", "4", turn=10)
        assert "b, c" in str(e.value)
        # Overwriting an existing key is still allowed when full.
        store.save("b", "two", turn=11)

    def test_total_cap(self, store, monkeypatch):
        import aimandshoot.engine.context_store as cs
        monkeypatch.setattr(cs, "MAX_TOTAL_CHARS", 10)
        store.save("a", "12345678")
        with pytest.raises(ContextStoreError, match="store limit"):
            store.save("b", "123")

    def test_file_link_goes_stale(self, store, tmp_path):
        f = tmp_path / "src" / "m.py"
        f.parent.mkdir()
        f.write_text("v1")
        assert "linked to src/m.py" in store.save("m", "the model", path="src/m.py")
        assert "STALE" not in store.fetch(key="m")
        f.write_text("v2")
        assert "STALE" in store.fetch(key="m")
        assert "(stale: file changed)" in store.index_text()

    def test_file_link_refusals(self, tmp_path):
        guard = lambda p: "secret" if p.name == ".env" else None
        s = ContextStore(tmp_path, path_guard=guard)
        (tmp_path / ".env").write_text("A=1")
        with pytest.raises(ContextStoreError, match="secret"):
            s.save("k", "c", path=".env")
        with pytest.raises(ContextStoreError, match="outside"):
            s.save("k", "c", path="../elsewhere.txt")
        with pytest.raises(ContextStoreError, match="not a file"):
            s.save("k", "c", path="missing.py")

    def test_query_ranks_key_and_tag_matches_first(self, store):
        store.save("db/schema", "tables users and orders", tags=["database"])
        store.save("ui/notes", "the users page lists orders")
        out = store.fetch(query="database orders")
        assert out.index("db/schema") < out.index("ui/notes")
        assert "No saved context matches" in store.fetch(query="kubernetes")

    def test_index_without_args(self, store):
        assert store.fetch() == "No context saved yet."
        store.save("a", "first line\nsecond")
        assert store.fetch().startswith("- a — first line")

    def test_missing_key_suggests_similar(self, store):
        store.save("api/errors", "x")
        with pytest.raises(ContextStoreError, match="api/errors"):
            store.fetch(key="errors")

    def test_rollback_turn_restores_previous_state(self, store):
        store.save("keep", "old", turn=1)
        store.save("gone", "x", turn=1)
        store.begin_turn()
        store.save("keep", "new", turn=2)
        store.save("added", "y", turn=2)
        store.delete("gone")
        assert sorted(store.rollback_turn()) == ["added", "gone", "keep"]
        entries = store.entries()
        assert entries["keep"]["content"] == "old"
        assert "gone" in entries and "added" not in entries

    def test_commit_turn_keeps_changes(self, store):
        store.begin_turn()
        store.save("k", "v", turn=1)
        store.commit_turn()
        assert store.rollback_turn() == []
        assert "k" in store.entries()

    def test_corrupt_file_is_treated_as_empty(self, store, tmp_path):
        (tmp_path / CONTEXT_FILE).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / CONTEXT_FILE).write_text("{not json")
        assert store.entries() == {}
        store.save("k", "v")
        assert "k" in store.entries()


# ======================================================================
# Assembler — the saved_context index
# ======================================================================


@pytest.fixture
def plan(tmp_path: Path) -> PlanStore:
    s = PlanStore(tmp_path)
    s.initialise()
    s.write_master_plan("# Goal")
    s.write_subplan(1, "# Phase 1\n\n- [ ] a\n")
    s.write_current_task("a")
    return s


class TestAssemblerIndex:
    def test_no_section_when_tools_not_offered(self, plan):
        p = assemble_prompt(plan, config=AssemblerConfig())
        assert "<saved_context>" not in p.text

    def test_empty_store_invites_saving(self, plan):
        p = assemble_prompt(plan, config=AssemblerConfig(saved_context_index=[]))
        assert "<saved_context>" in p.dynamic_text
        assert "No notes saved yet" in p.dynamic_text

    def test_index_in_dynamic_block_not_cache(self, plan):
        p = assemble_prompt(
            plan, config=AssemblerConfig(saved_context_index=["- api/errors — 404s"])
        )
        assert "- api/errors — 404s" in p.dynamic_text
        assert all("api/errors" not in b for b in p.cached_blocks)
        assert "saved_context" in p.sections

    def test_index_is_budgeted(self, plan):
        lines = [f"- key{i} — " + "w" * 70 for i in range(100)]
        p = assemble_prompt(plan, config=AssemblerConfig(saved_context_index=lines))
        assert "saved_context" in p.truncated_sections


# ======================================================================
# Orchestrator — the measured scenario (real ModelConversation)
# ======================================================================


class TestScenario:
    def test_hook_cuts_what_the_turn_resends(self, tmp_path, monkeypatch):
        (tmp_path / "a").mkdir()
        (tmp_path / "b").mkdir()
        plain = run_scenario(tmp_path / "a", monkeypatch, context_notes=False)
        hooked = run_scenario(
            tmp_path / "b", monkeypatch, with_compaction_hook=True, context_notes=False
        )
        assert plain["model_calls"] == hooked["model_calls"] == 12
        assert hooked["total_input_chars"] < plain["total_input_chars"] * 0.9
        assert hooked["last_request_chars"] < plain["last_request_chars"]

    def test_repeat_read_pointer_and_usage_event(self, tmp_path, monkeypatch):
        r = run_scenario(tmp_path, monkeypatch, context_notes=False)
        events = [
            json.loads(line)
            for line in (tmp_path / ".aimandshoot" / "audit.jsonl").read_text().splitlines()
        ]
        usage = [e for e in events if e["event"] == "context_usage"]
        assert len(usage) == 1
        assert usage[0]["deduped_reads"] == 1
        assert usage[0]["compaction_supported"] is False
        assert usage[0]["model_calls"] == r["model_calls"]
        # The turn still completed normally.
        assert "- [x] build API" in (tmp_path / "plans/subplans/phase1.md").read_text()

    def test_notes_saved_in_turn_persist(self, tmp_path, monkeypatch):
        run_scenario(tmp_path, monkeypatch)
        entries = ContextStore(tmp_path).entries()
        assert entries["api/errors"]["path"] == "src/api.py"


# ======================================================================
# Orchestrator — save/fetch tools with a scripted conversation
# ======================================================================


def _resp(tool_calls=None, text=""):
    return RouterResponse(
        text=text, model="m", input_tokens=1, output_tokens=1, cost=0.0, retries=0,
        stop_reason="tool_use" if tool_calls else "end_turn", provider="mock",
        tool_calls=tool_calls or [],
    )


class _Convo:
    script: list = []
    instances: list = []

    def __init__(self, model, config=None, api_key=None, **kwargs):
        self.config = config
        self.sent: list = []
        self._i = 0
        type(self).instances.append(self)

    def start(self, prompt_text, cached_blocks=None):
        self.prompt = prompt_text
        return self._next()

    def send_tool_results(self, results):
        self.sent.append(results)
        return self._next()

    def _next(self):
        r = self.script[min(self._i, len(self.script) - 1)]
        self._i += 1
        return r


SUBMIT = ToolCall("s", "submit_turn", {
    "summary": "Did it.", "completed_tasks": ["create model"], "next_task": "build API",
    "what_was_done": "Did it.", "files_changed": [],
})


@pytest.fixture
def orch(tmp_path, monkeypatch):
    _Convo.script, _Convo.instances = [], []
    monkeypatch.setattr(orch_mod, "ModelConversation", _Convo)
    cfg = OrchestratorConfig(root=tmp_path, api_key="k", dashboard_enabled=False)
    o = Orchestrator(cfg)
    o.store.initialise()
    o.store.write_master_plan("# Goal")
    o.store.write_subplan(1, "# Phase 1\n\n- [ ] create model\n- [ ] build API\n")
    o.store.update_session(active_phase=1, status="idle")
    o.store.write_current_task("create model")
    o._decision = orch_mod.Decision.APPROVE
    monkeypatch.setattr(
        orch_mod, "request_approval",
        lambda summary, mode: ApprovalResult(decision=o._decision),
    )
    return o


class TestContextTools:
    def test_tools_offered_and_index_in_prompt(self, orch):
        orch.context_store.save("arch", "Flask app, JSON storage", turn=0)
        _Convo.script = [_resp([SUBMIT])]
        orch._execute_turn()
        c = _Convo.instances[0]
        names = [t["name"] for t in c.config.tools]
        assert "save_context" in names and "fetch_context" in names
        assert names[-1] == "submit_turn"
        assert "<saved_context>" in c.prompt and "- arch — Flask app" in c.prompt

    def test_tools_not_offered_when_disabled(self, orch):
        orch.config.context_notes = False
        _Convo.script = [_resp([SUBMIT])]
        orch._execute_turn()
        c = _Convo.instances[0]
        assert "save_context" not in [t["name"] for t in c.config.tools]
        assert "<saved_context>" not in c.prompt

    def test_save_then_fetch_through_tools(self, orch):
        _Convo.script = [
            _resp([ToolCall("t1", "save_context", {"key": "k", "content": "found it"})]),
            _resp([ToolCall("t2", "fetch_context", {"key": "k"})]),
            _resp([ToolCall("t3", "fetch_context", {"key": "nope"})]),
            _resp([SUBMIT]),
        ]
        orch._execute_turn()
        sent = _Convo.instances[0].sent
        assert "Saved 'k'" in sent[0][0].output and not sent[0][0].is_error
        assert "found it" in sent[1][0].output
        assert sent[2][0].is_error
        events = [
            json.loads(line)
            for line in (orch.config.root / ".aimandshoot/audit.jsonl").read_text().splitlines()
        ]
        ctx_events = [e for e in events if e["event"] == "context"]
        assert [e["verdict"] for e in ctx_events] == ["ok", "ok", "refused"]
        assert "k" in orch.context_store.entries()

    def test_rejected_turn_undoes_its_notes(self, orch):
        orch.context_store.save("keep", "before", turn=0)
        orch._decision = orch_mod.Decision.REJECT
        _Convo.script = [
            _resp([ToolCall("t1", "save_context", {"key": "keep", "content": "after"})]),
            _resp([ToolCall("t2", "save_context", {"key": "new", "content": "x"})]),
            _resp([SUBMIT]),
        ]
        orch._execute_turn()
        entries = orch.context_store.entries()
        assert entries["keep"]["content"] == "before"
        assert "new" not in entries

    def test_approved_turn_keeps_notes_after_later_failure(self, orch):
        _Convo.script = [
            _resp([ToolCall("t1", "save_context", {"key": "k", "content": "v"})]),
            _resp([SUBMIT]),
        ]
        orch._execute_turn()
        # Next turn fails without a submission: only its own changes go.
        _Convo.instances.clear()
        _Convo.script = [_resp(text="")]
        orch._execute_turn()
        assert "k" in orch.context_store.entries()

    def test_secret_in_note_refused_through_tool(self, orch):
        _Convo.script = [
            _resp([ToolCall("t1", "save_context",
                            {"key": "k", "content": "sk-ant-api03-zzzzzzzzzzzzzzzz"})]),
            _resp([SUBMIT]),
        ]
        orch._execute_turn()
        res = _Convo.instances[0].sent[0][0]
        assert res.is_error and "credential" in res.output
        assert orch.context_store.entries() == {}

    def test_note_cannot_link_secret_file(self, orch):
        (orch.config.root / ".env").write_text("A=1")
        _Convo.script = [
            _resp([ToolCall("t1", "save_context",
                            {"key": "k", "content": "env", "path": ".env"})]),
            _resp([SUBMIT]),
        ]
        orch._execute_turn()
        assert _Convo.instances[0].sent[0][0].is_error

    def test_read_dedupe_through_tool_loop(self, orch):
        (orch.config.root / "m.py").write_text(BIG)
        _Convo.script = [
            _resp([ToolCall("r1", "read_file", {"path": "m.py"})]),
            _resp([ToolCall("r2", "read_file", {"path": "./m.py"})]),
            _resp([SUBMIT]),
        ]
        orch._execute_turn()
        sent = _Convo.instances[0].sent
        assert sent[0][0].output == BIG
        assert sent[1][0].output.startswith("[./m.py is unchanged")
