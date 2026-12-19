# Aimandshoot Modification Plan: Unify Init Flows

## The Problem
Currently, the system has two fragmented initialization paths:
1. `aimandshoot` (Interactive Wizard) calls `Orchestrator.scan_existing_project()` and then `init_existing_project()`. This works perfectly, passing filesystem context to Opus.
2. `aimandshoot init --goal "..."` directly calls `Orchestrator.init_project()`. This prompt assumes a blank slate and has zero visibility into existing files, making it completely blind and prone to overwriting existing code.

## The Goal
Make initialization robust and completely dynamic. The user should not have to specify if the project is new or existing. The Orchestrator should detect this automatically and pass context if files exist.

## Execution Plan

### Step 1: Deprecate Dual Orchestrator Methods
- Inside `aimandshoot/orchestrator.py`: Remove `init_existing_project` entirely. 
- Modify `init_project` to accept an optional `context` argument. 
- If `context` is provided, inject it into the Opus prompt using the "Add/Modify" prompt logic.
- If `context` is empty, fall back to the "Blank Slate" prompt logic.

### Step 2: Dynamically Scan in CLI
- Inside `aimandshoot/cli.py`: Update the `cmd_init` function.
- Add logic to check if `root` is an empty directory (ignoring hidden files like `.git`).
- If it contains files, automatically call `Orchestrator.scan_existing_project(root)` to generate the `context` string.
- Pass this `context` into the unified `Orchestrator.init_project()`.

### Step 3: Align the Wizard
- Update `cmd_wizard` in `cli.py` to use the same logic. It already scans the directory, so it just needs to call the newly unified `Orchestrator.init_project` instead of the old, deprecated method.
- Run tests (`pytest`) to ensure no regressions occur in the router or CLI mocks.


## New Modification: Multi-Provider & Model Strategy Support

### Step 4: Multi-Provider Router Expansion
- **Task:** Add support for **Gemini 3.1 Pro** in `router.py`.
- **Details:** 
  - Implement a new `GeminiClient` (using Google Generative AI or Vertex SDK).
  - Add `GEMINI_3_1_PRO` to the `VALID_MODELS` list.
  - Ensure the `call_model` function can route to Google’s endpoint when `PROVIDER=google` or `PROVIDER=vertex-gemini` is set.

### Step 5: Implement Model Strategies
- **Task:** Allow users to choose between "Dual-Model" and "Single-Model" workflows.
- **Details:**
  - Update `config.yaml` to include a `model_strategy` setting:
    - `dual`: (Anthropic default) Opus 4.6 for planning, Sonnet 4.6 for execution.
    - `single`: One model handles everything (The only option for Gemini 3.1 Pro).
  - Update `orchestrator.py` to check this strategy before every model call. If `single` is chosen, `init_project` and `_execute_turn` will both call the same configured model.

### Step 6: CLI Wizard Upgrade
- **Task:** Update the setup wizard to handle these new choices.
- **Details:**
  - Update `cmd_wizard` to ask: "Provider? [Anthropic, Google, Mock]".
  - If Anthropic: "Strategy? [Dual (Opus+Sonnet), Single (Sonnet)]".
  - If Google: Default to "Single (Gemini 3.1 Pro)".
  - Add prompts for `GOOGLE_API_KEY` and save to `.env`.


## New Modification: UI/UX Refinement

### Step 7: Streamline Visual Hierarchy
- **Task:** Reduce "boxiness" in the TUI by changing borders to clean horizontal separators.
- **Details:** 
  - In `aimandshoot/tui.py`, update the `CSS` string.
  - Remove `border: round <color>;` from `#plan-panel`, `#status-panel`, and `#summary-panel`.
  - Replace them with `border-top: solid <color>;` where appropriate to create horizontal sections rather than enclosed boxes.

### Step 8: Add Task Context Panel
- **Task:** Introduce a panel showing the current task along with the +/- 2 tasks in the queue.
- **Details:**
  - Update `tui.py` layout to include a `#task-queue-panel`.
  - Update `orchestrator.py` or `dashboard.py` to extract the surrounding tasks from the current `phase.md` subplan.
  - Format the display so completed tasks are dimmed (`[dim][x] task[/dim]`), the active task is highlighted (`[bold green]-> task[/bold green]`), and upcoming tasks are plain text (`[ ] task`).

### Step 9: Remove Sandbox Key/Menu Item
- **Task:** Completely strip the misleading `[s]` command from the TUI.
- **Details:**
  - In `tui.py`, remove `[dim][s][/dim] Sandbox` from the `#menu-bar` static text.
  - In `tui.py` `on_key()`, remove the `"s"` from `if event.key in ("a", "p", "s"):`.
  - In `approvals.py`, remove `Decision.SANDBOX` and its key mapping.


## New Modification: Gemini API Support — Completion & Correction (planned 2026-07-18)

> Grounded in the Gemini API docs as of July 2026 (ai.google.dev/gemini-api/docs — models, pricing,
> caching, quickstart pages). Current state: `providers/router.py` already calls Gemini via the
> `google-genai` SDK (`client.models.generate_content`) for `PROVIDER=google|vertex-gemini`, but the
> integration has drifted from the live API surface.

### Audit findings (docs vs. code)

| # | Finding | Docs say | Code says |
|---|---|---|---|
| 1 | Undeclared dependency | `google-genai` SDK required | not in pyproject at all — ImportError with a pip hint |
| 2 | Model catalog stale | **Gemini 3.5 Flash** is the recommended coding/agentic model; 3.1 Pro is *Preview*; Gemini 3 Pro Preview being shut down | only `gemini-3.1-pro` registered |
| 3 | Pricing wrong | 3.1 Pro Preview: **$2.00 / $12.00** (≤200k); 3.5 Flash: $1.50 / $9.00; 3.1 Flash-Lite: $0.25 / $1.50 | `gemini-3.1-pro` priced $1.50 / $6.00 |
| 4 | Auth env var | docs standardize **`GEMINI_API_KEY`** | only `GOOGLE_API_KEY` read |
| 5 | Caching ignored | implicit caching on by default for 2.5+ models (min 4,096 tok for 3.5 Flash / 3.1 Pro Preview); cached reads 50–80% cheaper; hits reported in `usage_metadata` | cached blocks flattened into the prompt; cached-token counts never read → costs overstated |
| 6 | API surface | **Interactions API now GA** and recommended (`client.interactions.create`, `previous_interaction_id`); explicit caching NOT supported there; `generateContent` remains supported | uses `generateContent` (fine — see Step 14) |

### Step 10: Dependency & auth hygiene
- Add `[project.optional-dependencies] gemini = ["google-genai>=1.0"]`; mention in README install
  (`pipx install "aimandshoot[gemini] @ …"`) and in the wizard's error hint.
- Read `GEMINI_API_KEY` first, fall back to `GOOGLE_API_KEY` (keep back-compat) in `_resolve_provider`
  / `_build_client`; update `.env.example`, README provider table, CLAUDE.md provider table.

### Step 11: Model catalog & pricing refresh
- `providers/router.py`: add `GEMINI_3_5_FLASH = "gemini-3.5-flash"` (new default Gemini model — docs:
  "most intelligent model for sustained frontier performance on agentic and coding tasks").
- Verify the 3.1 Pro ID against a live `client.models.list()` (likely `gemini-3.1-pro-preview`); fix
  `MODEL_COSTS`: 3.5 Flash $1.50/$9.00 · 3.1 Pro Preview $2.00/$12.00 · (optional) 3.1 Flash-Lite
  $0.25/$1.50 as a budget builder.
- Keep `VALID_MODELS` and the wizard's model choices in sync.

### Step 12: Implicit-caching cost accounting
- Read `usage_metadata.cached_content_token_count` from responses; extend `RouterResponse` +
  `state/audit.py` cost math with a cached-read rate so session costs stop overstating.
- Preserve the stable-prefix ordering (`"".join(cached_blocks) + prompt_text`) — that IS the implicit
  caching strategy (large stable content first, ≥4,096 tokens to qualify); document this in
  `prompts/assembler.py` so nobody "optimizes" the ordering away.
- Log cache-hit ratio to the audit trail (parallels the Anthropic cache metrics).

### Step 13: Wizard flow & dual-model strategy for Gemini
- `cli.py` wizard: Google branch should prompt for `GEMINI_API_KEY` (not ADC) when provider=google,
  and offer a model pick (3.5 Flash default / 3.1 Pro Preview / Flash-Lite).
- Lift the "Gemini = single-model only" restriction: allow `dual` with 3.1 Pro Preview as architect
  and 3.5 Flash as builder — mirrors the Opus/Sonnet split at Google prices.

### Step 14 (deferred): Interactions API evaluation
- The GA Interactions API (`client.interactions.create` + `previous_interaction_id`) could replace some
  per-turn prompt reassembly with server-side state — but it does NOT support explicit caching, and
  aimandshoot's stateless-per-turn design is a feature (crash/resume). Evaluate only after Steps 10–13
  land; do not block on it.

### Verification plan
- Unit: extend `tests/test_router.py` — fake genai client asserting model IDs, pricing math (incl.
  cached tokens), `GEMINI_API_KEY`/`GOOGLE_API_KEY` resolution order.
- Live smoke (needs a key, free tier suffices): one `generate_content` call per registered model ID to
  confirm IDs are accepted; one repeated ≥4,096-token prompt to observe `cached_content_token_count > 0`.
- End-to-end: `PROVIDER=google aimandshoot init/start` against a scratch project.

---

## New Modification: Native Tool-Use Editing (Option B — replaces inline file-op XML)

**Why:** live runs proved the single-shot design cannot edit files — the builder never sees
file contents, so every `str_replace` is hallucinated ("old_str not found" on 100% of live
attempts) and cross-file references drift (JS targeting DOM IDs the HTML doesn't have).
A wasted turn costs ~50× more than sending the file would have. Fix the mechanism, not the caps.

### Phase 1: Builder turn = native function-calling conversation ✅ (2026-07-19)
- Builder tools (`read_file`, `list_files`, `write_file`, `str_replace`, `run_bash`) declared
  natively to Anthropic (tool_use) and Gemini (function_call) via `ModelConversation` in the router.
- The orchestrator executes each requested call under the existing safety guards and returns the
  result — including rejection reasons, so the model self-corrects mid-turn. Iteration cap +
  in-loop budget enforcement; failed turns roll back their unapproved writes.
- Final response remained the three-section XML contract (replaced in Phase 2); one approval gate per turn, unchanged.
- Dev-log/outcome "Files:" lines ground-truthed from applied operations, not model claims.

### Phase 2: Structured output for the plan contract ✅ (2026-12-19, mock-verified)
- Plan reports are **submission tools** with schemas (`prompts/structured.py`): the builder ends
  every turn with `submit_turn`, the architect with `submit_plan` (init) or `submit_replan`
  (escalation). The engine validates the input and builds the same `ParsedResponse`/plan objects
  the rest of the loop already used.
- Tools rather than `response_schema` / forced `tool_choice`: tool use already works on both
  providers through `ModelConversation`, so the router is unchanged, and forcing a tool is
  incompatible with Anthropic extended thinking. The tool is offered, not forced.
- Invalid submissions go back to the model as a tool error listing every problem (builder: within
  the turn's tool budget; architect: one correction round). Truncated submissions raise the
  output cap instead of asking for a correction.
- Builder progress is a list of task texts plus an optional phase number, not a markdown block —
  the phase heading can no longer be misread from task text. Architect phases are task objects
  the engine renders as checkboxes, so a non-checkbox task list is impossible.
- `prompts/parser.py` is **kept as the fallback** for a model that answers in text instead of
  calling its tool; every report is audited as `structured_output` with outcome `structured`,
  `rejected` or `legacy_xml`. Delete the regexes once live runs show `legacy_xml` never fires.
- Not yet verified against a live provider (no API spend for this change); Gemini acceptance of
  the nested schemas is the main thing a first live run should confirm.

### Phase 3: Engine-side verification drives auto mode
- A task is "done" only on engine evidence: applied file ops, tests when present, and a cheap
  cross-file reference lint (IDs/classes used in JS/CSS exist in HTML). Model claims never
  advance the plan on their own.
