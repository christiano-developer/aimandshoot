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
