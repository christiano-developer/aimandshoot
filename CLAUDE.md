# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

> **What it is:** A structured episodic AI coding agent. Claude Opus (architect) decomposes goals into
> phased plans; Claude Sonnet (builder) executes one task per turn. All state is filesystem-based —
> the agent can be paused, resumed, and rolled back across process restarts.

---

## Development Workflow — Logging Discipline (read first, follow every session)

This project is developed **episodically**: sessions are short-lived and stateless, so the *only*
memory that survives between sessions is what gets written to disk. Every session MUST both **consume**
the prior log state and **produce** new log entries. This is not optional bookkeeping — it is how a
future session recovers the freshest state of the codebase, the core intent, and the deferred backlog.

### Two logs, two jobs

| File | Granularity | What goes in it | Who reads it |
|---|---|---|---|
| `AGENTS.md` | **Milestone** — one line per feat | Major development feats only: a shipped feature, a subsystem added, a class of bugs fixed. Newest at top. | A session orienting on "what does this project already do?" |
| `AI_LOG.md` | **Task** — one block per task | The full record for each planned change: **Plan → Verification → Outcome**, including tests run, how the result **differed from the plan**, why the work **branched into a modification**, and any **deferred / follow-up** tasks it spawned. Newest at top. | A session picking up mid-stream or auditing why a thing was done. |

`docs/roadmap.md` is the **main plan / roadmap** — the intended direction. `AI_LOG.md` entries
record how reality diverged from it.

> **Note:** `AGENTS.md` and `AI_LOG.md` are **gitignored** — they are local session memory for this
> workflow, not part of the published repo. On a fresh clone they won't exist; create them on first
> use (seed `AI_LOG.md` with the template below).

### The loop every session runs

1. **Gain context (before touching code).**
   - Read this `CLAUDE.md` (architecture + invariants).
   - Read `AGENTS.md` (what's already been built).
   - Read the **top of `AI_LOG.md`** (the last few task blocks — recent state, open deviations, deferred work).
   - Skim `docs/roadmap.md` (the roadmap you're executing against).
2. **Plan (before implementing).** Append a new task block to the **top** of `AI_LOG.md` using the
   template below, filling in **Plan** and **Verification strategy**. Do this *before* writing code so
   the intent is captured even if the session is interrupted.
3. **Implement.** Make the change. Keep it scoped to the task block you wrote.
4. **Verify.** Run the verification you planned (see Commands). Record the actual command(s) and result.
5. **Record outcome (before ending the session).** Complete the task block: **Outcome**, **Verification
   results**, **Deviations from plan**, **Deferred / follow-up**. Be honest — a task that half-worked or
   branched into something else is exactly what the next session needs to know.
6. **Promote milestones.** If the task shipped a major feat, add one dated line to the top of `AGENTS.md`.

> Rule of thumb: `AI_LOG.md` gets an entry for **every** planned change. `AGENTS.md` gets a line only when
> something **notable** shipped. When in doubt, log to `AI_LOG.md`.

### `AI_LOG.md` entry template

```markdown
## YYYY-MM-DD — <task title>
**Status:** planned | in-progress | done | branched | deferred
**Roadmap ref:** <docs/roadmap.md step, or "ad-hoc">

**Plan:** <what you set out to do, and the intended approach>
**Files:** <files expected to change>
**Verification strategy:** <tests / commands / manual run you'll use to prove it works>

**Outcome:** <what actually happened>
**Verification results:** <exact command(s) + pass/fail, e.g. `pytest tests/ -q` → 181 passed, 8 skipped>
**Deviations from plan:** <how the result differed from the plan / why it branched — "none" is a valid answer>
**Deferred / follow-up:** <new tasks this spawned; carry them forward so they aren't lost>
```

---

## Commands

Work in a `.venv` at the repo root (gitignored; the maintainer's is Python 3.14). On a fresh clone:
`python3 -m venv .venv && source .venv/bin/activate && pip install -e ".[dev]"`.
The package uses a **`src/` layout** — code lives in `src/aimandshoot/` and is *not* importable from
the repo root. Tests and the CLI both require an editable install (`pip install -e ".[dev]"`, already
already done in a set-up `.venv`); this is deliberate — every test run exercises the installed package.

```bash
# Install (editable) — Anthropic-only
pip install -e .
# Install with Vertex AI extras, or dev tooling
pip install -e ".[vertex]"
pip install -e ".[dev]"

# Run the full test suite (project's own tests)
python -m pytest tests/ -q

# Run one test file / one test
python -m pytest tests/test_plan_store.py -q
python -m pytest tests/test_router.py::test_call_model_retries -q
python -m pytest tests/ -k "assembler" -q      # by keyword

# A whole session with no API key: dev/simulated_api.py plays both the architect and the
# builder (the PROVIDER=mock script covers builder turns only, so `init` gets no plan from it)
mkdir /tmp/aas-demo && cd /tmp/aas-demo
echo 'test_command: "python -m unittest discover -s tests -t ."' > config.yaml
python /path/to/aimandshoot/dev/simulated_api.py init --goal "Build a temperature conversion module"
python /path/to/aimandshoot/dev/simulated_api.py start      # any aimandshoot args pass through

# Build and check the release artifacts (CI's `package` job does the same, then runs the
# simulated session against the installed wheel)
pip install build twine && python -m build && twine check --strict dist/*

# Tail the runtime log
tail -f ~/.config/aimandshoot/logs/aimandshoot.log
```

`ruff` is listed in the `dev` extra with a minimal `[tool.ruff]` config, but nothing enforces it and CI does
not run it. Match the existing style; don't add a tooling stack unless a task asks for it. `test_command` in `config.yaml` (`python -m pytest tests/ -x -q`)
is what the *agent* runs against a **target** project — it is not this repo's own CI command.

> ⚠️ Two distinct test contexts. **This repo's tests** live in `tests/` and verify aimandshoot itself
> (run them with the commands above). The `test_command` config value is aimandshoot's setting for the
> *end-user's* project. Don't conflate them.

---

## Architecture Overview

```
User ─── CLI/Wizard ─── Orchestrator ─┬── Router ──── Anthropic / Vertex / Gemini / Mock
                                       ├── Assembler ── PlanStore (filesystem)
                                       ├── Parser ───── XML response extraction
                                       ├── Tools ────── write_file, str_replace, read_file, run_bash, list_files
                                       ├── Approvals ── TUI / plain terminal gate
                                       ├── Audit ────── cost tracking, budget enforcement
                                       ├── Snapshots ── per-turn file rollback
                                       ├── TestRunner ─ auto-test after file writes
                                       └── Dashboard ── Textual TUI status push
```

## Module Map

Package root: `src/aimandshoot/`. Subpackages by domain: `engine/` (agent loop), `state/` (filesystem
state), `providers/` (model clients), `prompts/` (prompt build/parse), `ui/` (human interface),
`tools/` (file/shell operations). `cli.py` and `log.py` sit at the package top level.

| Module | Purpose | Key Entry Points |
|---|---|---|
| `cli.py` | CLI + interactive wizard (argparse + questionary) | `main()`, `cmd_wizard()`, `cmd_init()`, `cmd_start()` |
| `engine/orchestrator.py` | Main loop, turn execution, Opus escalation, file ops | `Orchestrator.run()`, `_execute_turn()`, `_escalate_to_opus()` |
| `engine/sandbox.py` | Dry-run mode + Ctrl+C interrupt handling | `handle_interrupt()` |
| `engine/tests_runner.py` | Auto-test runner + retry budget manager | `run_tests()`, `record_failure()` |
| `engine/workers.py` | Parallel Sonnet worker coordination (infra, not wired in) | `run_parallel()`, `check_conflicts()` |
| `engine/context.py` | Keeps one builder turn's conversation lean: repeat-read pointers, superseded/over-budget elision, usage accounting | `TurnContext`, `read_result()`, `apply()` |
| `engine/context_store.py` | Notes the builder saves/fetches across turns and runs (`save_context` / `fetch_context`) | `ContextStore`, `CONTEXT_TOOL_SCHEMAS` |
| `state/plan_store.py` | All filesystem I/O for plan state (sole source of truth) | `PlanStore.*` — read/write master_plan, subplans, session, audit |
| `state/snapshots.py` | Rollback logic (undo turns) | `rollback_last()`, `rollback_to()` |
| `state/audit.py` | Cost tracking, budget enforcement, report formatting | `record_turn_cost()`, `enforce_budget()` |
| `providers/router.py` | Sends prompts to Anthropic/Vertex/Gemini/Mock, handles retries; tool-use conversations | `call_model()`, `ModelConversation` |
| `providers/mock_runner.py` | Scripted todo-app scenario for offline testing | `SmartMockClient`, `DumbMockClient` |
| `prompts/assembler.py` | Builds structured XML prompts with token budgets | `assemble_prompt()`, `assemble_opus_replan_prompt()` |
| `prompts/structured.py` | Plan contract: `submit_turn` / `submit_plan` / `submit_replan` schemas, validation, legacy-XML fallbacks | `parse_turn_submission()`, `parse_plan_submission()`, `parse_replan_submission()` |
| `prompts/parser.py` | Fallback only: extracts `<task_result>`, `<plan_diff>`, `<outcome_summary>` from a text reply; shared dataclasses | `parse_response()` |
| `ui/tui.py` | Full-screen Textual TUI (horizontal bands, settings screen, pagers) | `AimandshootApp`, `SettingsScreen`, `PagerScreen`, `Transcript` |
| `ui/dashboard.py` | Adapter bridging orchestrator → TUI panels | `Dashboard.*` |
| `ui/approvals.py` | Human-in-the-loop approval gate | `request_approval()` |
| `tools/base.py` | Shared types: ToolConfig, ToolResult, whitelist/blacklist | `whitelist_check()`, `size_check()`, `root_check()` |
| `tools/write_file.py` | Full file creation with safety guards | `write_file()` |
| `tools/str_replace.py` | Surgical single-occurrence string replacement | `str_replace()` |
| `tools/read_file.py` | Read file contents (root-checked) | `read_file()` |
| `tools/run_bash.py` | Execute shell commands with timeout + dangerous-command filter | `run_bash()` |
| `tools/confinement.py` | Kernel confinement for shell commands (seatbelt / bubblewrap) | `detect_backend()`, `wrap_command()` |
| `tools/list_files.py` | Directory tree listing | `list_files()` |
| `log.py` | Rotating-file logging setup | `get_logger()`, `setup_logging()` |

## Filesystem Layout — the *target* project's runtime state

This is state aimandshoot writes **into the project it is building** (not this repo). Distinguish it from
the **development logs** (`AGENTS.md`, `AI_LOG.md`, `docs/roadmap.md`) which describe *this* codebase.

```
project-root/
├── plans/
│   ├── master_plan.md       # Top-level goal, phases, constraints (Opus writes)
│   ├── current_task.md      # Active task definition (Opus writes)
│   ├── completed.md         # Append-only log of completed turns
│   ├── human_note.md        # Human steering note — one turn, then cleared
│   ├── human_task.md        # Task queued with /do — promoted by the loop, then cleared
│   ├── constraints.md       # Standing human rules — every turn, survives archiving
│   ├── subplans/phaseN.md   # Per-phase task lists with checkbox states
│   └── archive/<stamp>/     # Plans retired by a new goal (archive_plans())
├── outcomes/
│   ├── turn_NNNN.md         # Per-turn outcome records
│   └── snapshots/turn_NNNN/ # Pre-edit file backups for rollback
├── .aimandshoot/
│   ├── session.json         # Session state: turn, cost, retry counts
│   ├── audit.jsonl          # Append-only event log (every model call, file write)
│   └── context.json         # Builder's saved notes (save_context) — survives runs and new goals
├── AGENTS.md                # Agent-maintained milestone log (one line per completed phase)
├── AI_LOG.md                # Agent-maintained per-turn log (outcome/files/verification, newest first)
├── .env.aas                 # Provider credentials (written by configure/wizard, gitignored)
└── config.yaml              # User-configurable settings
```

> The target-project `AGENTS.md`/`AI_LOG.md` mirror this repo's own dev-log discipline — the
> orchestrator writes them on turn approval (`_write_dev_logs`); they are **not** yet fed back into
> prompts (deferred design discussion) and are blacklisted from model writes.

## Data Flow (One Turn)

1. `_execute_turn()` increments turn, checks retry budget
2. `assemble_prompt()` reads plan store → builds XML prompt with cache split + token budgets
3. `ModelConversation` opens a native tool-use conversation with the builder (Anthropic
   `tool_use` / Gemini `function_call`), retries + backoff per call
4. Tool loop: each model-requested call (`read_file`, `list_files`, `write_file`,
   `str_replace`, `run_bash`) is executed by `_run_builder_tool()` under the safety guards;
   results — including rejection reasons — go back to the model, which self-corrects
   mid-turn. `TurnContext` (engine/context.py) shapes those results: an unchanged re-read
   gets a pointer, and out-of-date / over-budget results are elided through the
   conversation's `compact_tool_results` hook when it has one. `save_context` /
   `fetch_context` are dispatched by `_run_context_tool()`. Iteration cap (`_MAX_TOOL_ITERATIONS`) + in-loop budget enforcement; a failed
   turn rolls back its unapproved writes.
5. The builder finishes by calling `submit_turn`; `parse_turn_submission()` validates it against
   its schema and builds the `ParsedResponse`. An invalid submission goes back as a tool error
   (every problem listed) and the model corrects it within the turn's tool budget. A plain-text
   reply instead falls back to `parse_response()` (legacy XML, audited as `legacy_xml`); inline
   `<write_file>`/`<str_replace>` blocks are applied only on that fallback path
6. `run_tests()` runs the target project's test suite if files were written
7. `request_approval()` blocks on TUI decision (approve / reject / edit / pause / replan; `d`/`t` open diff and test-output pagers)
8. `_finalise_turn()` writes plan updates, outcome (Files: from actually-applied ops, never
   model claims), resets retries, and appends the target-project dev logs (`AI_LOG.md` block
   per approved turn; `AGENTS.md` milestone when a phase completes)

The architect (init / replan / escalation) has no file tools: it gets a `ModelConversation` whose
only tool is its submission (`submit_plan` / `submit_replan`), with one correction round for an
invalid submission (`_architect_submission`).

## Key Design Decisions

- **Stateless between turns**: all state in the filesystem; the process can crash and resume.
- **Per-turn prompt distillation**: every prompt assembled fresh from the plan store, kept under ~6K tokens.
- **Within-turn context is managed, across-turn context is saved.** The tool-use conversation
  is resent on every tool step, so it is the part that grows. The engine decides what the
  model no longer needs (`engine/context.py`) but never edits provider history itself: it
  hands replacements to `convo.compact_tool_results()`, feature-detected. Elisions are
  batched, because each history rewrite invalidates a provider prompt cache from that point;
  a read followed only by `str_replace` is kept, because eliding it forces a re-read before
  the next edit. Every elision leaves a pointer saying what was there and how to get it back.
  Across turns, findings go in the builder's notes (`engine/context_store.py`), not in a
  longer prompt.
- **Prompt caching**: 3-block split (stable / per-phase / per-turn). Claude (`anthropic` and `vertex`):
  `cache_control` breakpoints on the stable blocks, plus automatic caching inside the builder tool loop.
  Gemini: stable-first prefix for implicit caching; Gemini 3.x builder turns also use an explicit
  context cache (Gemini 4 has implicit caching only).
- **Native tool-use editing**: the builder reads and edits files via provider-native tool calls
  (`tools/schemas.py` declarations, `ModelConversation` loop) — it fetches exactly the context it
  needs, and rejected operations feed back as errors it can fix in the same turn. Never reintroduce
  blind edits: a model cannot `str_replace` content it hasn't read.
- **Structured plan contract** (`prompts/structured.py`): plan reports are submission tools with
  schemas, offered (never forced — forced `tool_choice` breaks Anthropic extended thinking) and
  validated by the engine. Schemas use only keywords both providers accept (no
  `additionalProperties`); bounds live in `validate()`. Builder progress is task texts + an
  optional phase number; the engine synthesises the canonical subplan update, and the existing
  merge still refuses any task not on disk. The XML parser is a fallback, audited as
  `structured_output` so its removal can be judged from `audit.jsonl`.
- **str_replace exact-once**: the target string must appear exactly once, preventing ambiguous edits.
- **Retry → Opus escalation**: after `max_retries` failures, auto-escalate to Opus for replanning.
- **Model roles** (`config.yaml: architect_model` / `builder_model`): the architect plans, the builder
  executes. Defaults are provider-aware (Anthropic/Vertex → Opus 4.6/Sonnet 5.5; Gemini → 4 Carbon/4 Hydrogen);
  set both to the same model for single-model operation.

## Configuration Hierarchy (later overrides earlier)

1. Package-bundled `config.yaml` (fallback default)
2. Project-level `config.yaml` (wizard/configure write `architect_model`/`builder_model` here)
3. Provider credentials: real env > `<root>/.env.aas` (canonical, written by configure/wizard,
   auto-gitignored) > `<root>/.env` (legacy) > `~/.config/aimandshoot/.env` (legacy global, read-only)
4. CLI arguments (override at invocation time)
5. Opus-detected values (test_command, stack — from init)

## Provider Support

| Provider | Auth | Config |
|---|---|---|
| `anthropic` | `ANTHROPIC_API_KEY` | Direct Anthropic API |
| `vertex` | Google ADC (`gcloud auth application-default login`) | `VERTEX_PROJECT_ID`, `VERTEX_REGION` |
| `google` / `vertex-gemini` | `GEMINI_API_KEY` (preferred) or `GOOGLE_API_KEY`; ADC for vertex-gemini | Gemini via `[gemini]` extra; defaults: Gemini 4 Carbon architect / Gemini 4 Hydrogen builder |
| `mock` | None | `MOCK_MODE=realistic\|dumb`, `MOCK_PROJECT_ROOT` |

## Safety Invariants (do not regress these)

- **Writes** (`write_file`, `str_replace`) always pass `whitelist_check()` + `size_check()` before touching
  disk. `NEVER_WRITE_PATTERNS` unconditionally blocks secrets (`.env`, `.pem`, `.key`, `id_rsa`, …).
- **Reads** (`read_file`) pass `root_check()` — no path traversal outside the project root, no secret files.
- **Plan files** (`plans/`, `.aimandshoot/`) and the agent-maintained dev logs (root `AGENTS.md`,
  `AI_LOG.md`) are blacklisted from model writes — the agent cannot edit its own state store.
- **run_bash is deny-by-default, and is not exempt from the file guards.** A command runs only if
  every segment matches `config.bash_allow` (`DEFAULT_BASH_ALLOW` when unset; an explicit `[]`
  means *no shell* — the inverse of `whitelist`'s convention). Segments matter because
  `shell=True` makes whole-string prefix matching decoration: `npm test && cat .env` starts with
  an allowed command, so the string is split on `; && || |` and each part judged alone, with
  `$(…)`, backticks and trailing `&` refused outright (a backgrounded process outlives the
  timeout — that is how a browser survived the turn that launched it). Path-shaped arguments then
  go through the same root/secret/blacklist/protected checks the file tools use, so `cat .env.aas`
  and `echo > plans/master_plan.md` are refused even though `cat` and `echo` are allowlisted.
  `_DANGEROUS_PATTERNS` stays as a backstop. **Approval mode does not gate tool calls** — it gates
  the turn, and by the time the human sees Approve/Reject every command has already run; the
  allowlist is the only thing standing between the builder and the user's machine. Every command
  is written to `audit.jsonl` as a `run_bash` event with its verdict, refusals included.
- **The allowlist bounds which commands run; the kernel bounds what they do.** Both layers are
  kept because neither subsumes the other. The allowlist cannot judge behaviour — `npm test` runs
  whatever `package.json` says, and `sh -c '…'` hides its work from segment analysis entirely. The
  kernel cannot judge intent — `rm -rf src/` uses no forbidden capability and would still destroy
  the project. So `tools/confinement.py` wraps every command in macOS seatbelt or Linux bubblewrap: **no network, no
  writes outside the project root, no writes into `plans/`/`.aimandshoot/`, no reads of `~/.ssh`,
  `~/.aws`, `~/.gnupg`, Keychains or any `.env*`/`*.pem`/`*.key`/`id_rsa*`**. `bash_sandbox` is
  `auto` (confine when possible) / `require` (fail closed without a backend) / `off`. Do not
  confuse it with `ToolConfig.sandbox`, which is **dry-run mode** — the names are kept distinct
  deliberately, because one word for two guarantees is how a guard gets disabled by accident.
  Three things about it are load-bearing and easy to break:
  - **SBPL is last-match-wins**, so every secret denial must follow the broad allows. Reversed,
    the project-root allow silently re-permits reading `.env`.
  - **The secret regexes are SBPL source, not Python-escaped.** Writing `\\.env` yields a pattern
    matching a literal backslash — a rule that reads correctly and enforces nothing. It shipped in
    the first draft; there is a test that reads a real secret through the finished profile because
    a typo here fails *open*.
  - **General read confinement is not attempted, on purpose.** The project root lives under
    `$HOME`, as do the toolchains, so denying home broke `python` resolving its own `.venv`.
    Confinement rests on writes and network with named secrets denied, and **network denial is
    what makes the read gap tolerable** — a secret that cannot be sent anywhere is a far smaller
    problem. Loosening `bash_network` weakens this materially. The one write exception is the OS
    temp dirs, which pytest and npm need.
  - **Linux uses bubblewrap for the same policy** (`--ro-bind / /`, the root bound read-write
    over it, `plans/`/`.aimandshoot/` re-bound read-only, `--unshare-all`, private tmpfs
    `/tmp`). Mounts stack, so — like SBPL — **the hiding mounts must follow the root bind**.
    Three more things are load-bearing there: `--cap-drop ALL` (a command started by root
    otherwise reads straight through the mode-0000 mounts), hiding `/run` when network is denied
    (a network namespace does not cover socket *paths* such as `/run/docker.sock`), and probing
    with a real confined `true` rather than `which bwrap` (Ubuntu 24.04's AppArmor userns
    restriction leaves bwrap installed and failing). Secret *files* are found by scanning the
    project, top-level `$HOME` and `~/.config` — mounts cannot match a regex — and a missing
    protected path is not mounted over, because that would create it on the host. Tests that
    probe the kernel must run their command from a script file in the project: an inline
    `sh -c 'cat ~/.ssh/id'` is refused by the allowlist's path guard first and proves nothing.
- **Snapshots** are taken before every overwrite; rollback restores pre-edit files.
- **session.json / audit.jsonl**: session RMW is under `threading.RLock`; appends use `fcntl.LOCK_EX`;
  `_write_json()` is atomic (`tmp → os.replace`). Don't introduce unlocked or non-atomic writes here.
- **The plan belongs to the engine, not the builder.** A builder's `<subplan_update>` is *merged*
  onto the task list on disk — `_merge_subplan_states()` copies checkbox states onto the matching
  lines and nothing else, so task text, ordering, detail lines and surrounding prose are always
  the architect's. A task text that isn't already on disk rejects the whole update (invented or
  stale list), and states only move forward: a builder may report a task finished, never
  un-finish one. Partial updates naming just the changed tasks are valid — the merge exists
  because whole-file replacement rejected them, and a model verifying "these three are already
  done" had no way to say so (a live run stalled at 3/26 tasks over 16 turns). `active_phase` is
  likewise re-derived from checkbox ground truth every turn (`_sync_active_phase`), never taken
  from what the model reports. Both guards exist because a live run overwrote phase 1's task list
  with phase 3's and reported a phase complete that wasn't.
- **Plans are reconciled against the code that exists.** `scan_existing_project()` sends the
  architect real source contents (bounded by `char_budget`, plus a symbol inventory for truncated
  files), and the existing-project prompt requires it to emit `- [x]` for tasks the code already
  satisfies. `_start_at_first_open_task()` then derives the pointer and first task from those
  checkboxes rather than `<next_task>`. Planning from a directory tree alone cannot distinguish an
  empty file from a finished one, so the run pays a model turn per already-done task to
  rediscover it. Correspondingly, **a turn that changes no files is not automatically a failure** —
  it is verification when it ticks an open box (`_claims_verified_progress`).
- **A steering note lasts one turn; a constraint lasts the project.** Plain text in the prompt box
  writes `plans/human_note.md`, which `_finalise_turn` clears once consumed. `/constraint <rule>`
  appends to `plans/constraints.md`, which joins the *cached* constraints block of every builder
  prompt and every replan prompt, and survives `archive_plans()` — it describes the project, not
  the plan. Routing a standing rule through the one-turn channel is why a live run installed the
  dependencies it had been told not to use, one turn later.
- **Only the loop writes `current_task.md`.** `/do` writes `plans/human_task.md`; the loop promotes
  it (`_promote_human_task`) at the top of an iteration, *before* the "no current task → complete"
  check, and clears it. The human types from the UI thread while a turn is in flight and
  `_finalise_turn` rewrites the current task unconditionally, so sharing one file meant a `/do`
  typed mid-turn was destroyed and the run announced itself complete — it only "worked" when
  retyped after the run had ended. Promotion also sets `current_task_source="human"`, which stops
  `_finalise_turn` ticking the plan's first open box: a task the human typed is not a task the plan
  described. A builder's `<subplan_update>` still merges, because that one is verified against the
  plan on disk.
- **A decision point offers options, not a text field.** The prompt box is off screen unless a
  mode wants a line of text: `A` (approve + note), `r`, `o`, or `/`. Every capture mode declares
  `required` in `_CAPTURE_MODES`, and `r`/`o`/`A` all set it — an empty Enter is refused rather
  than sent blank, because a rejection with no reason spends a retry and tells the builder
  nothing, and a replan with no reason is precisely what made `human_replan` indistinguishable
  from `retry_exhausted`. Escape closes the box and leaves the decision pending. An always-on box
  also made every keystroke ambiguous — the same letter was text or a decision depending on
  whether the box happened to be empty.
- **The UI queries the workspace screen by name, not `App.query_one`.** `App.query_one` searches
  the *current* screen, which is `SettingsScreen` or `PagerScreen` whenever one is up — so
  anything that touches the workspace while a modal is open (an orchestrator-thread transcript
  write, the 1s menu heartbeat, a settings change refreshing the config band) goes through
  `_base()`. `transcript()` swallows its own exceptions, so getting this wrong loses events
  silently rather than raising.
- **Every `SETTINGS` row must name a real `OrchestratorConfig` field.** The settings screen
  writes with `setattr`, which happily creates a junk attribute on a typo: the row renders, the
  change looks applied, and the engine goes on reading the field that actually exists. A test
  asserts the whole list against a live config object. The screen can expose the *whole* config
  because the engine re-reads `self.config` at the top of each turn — including
  `_make_tool_config()` — so every field takes effect next turn with no plumbing. Dry run
  (`sandbox`) is the one setting deliberately not persisted: it is something you switch on to
  look at a turn, and writing it to `config.yaml` would silently disarm the next session.
- **Transcript text must stay copyable.** Textual selects by asking the widget under the mouse
  for the text under the selection, and `RichLog` does not implement `get_selection` — so a
  plain `RichLog` makes the one widget holding every error message the one widget you cannot
  copy from. `Transcript` implements it from the rendered strips; there is a test that fails if
  the subclass is ever swapped back for the base class.
- **An approve-note is written after `_finalise_turn`, never before.** `A` approves and attaches a
  note for the next turn; `_finalise_turn` calls `clear_human_note()` to drop the note the
  finished turn consumed, so a note written earlier is erased on its way out.
- **A replan says who asked and why.** `Decision.REPLAN` passes `trigger="human_replan"` and the
  human's reason through `_escalate_to_opus(..., trigger=, reason=)` into
  `assemble_opus_replan_prompt`, which also reads the note and the standing constraints. It used to
  hardcode `trigger="retry_exhausted"` with no reason and never read the note, so "I want a
  different stack" arrived as "the builder failed this task three times" and the architect rebuilt
  the plan it already had.
- **The turn counter is monotonic for the life of a project.** `outcomes/turn_NNNN.md` and
  `snapshots/turn_NNNN/` are keyed by it, so resetting it (e.g. when a new goal retires the
  old plan) would overwrite existing records and leave rollback restoring files from two
  different plans. `archive_plans()` retires the *plan*; the ledger stays append-only.
- **Auth failures are terminal, not retryable.** 401/403 raise `AuthError`; the run stops with a
  provider-specific hint instead of spending retries and an architect escalation on a credential
  the model cannot fix. The TUI never tears itself down on exit — an unexplained disappearance
  is the worst failure mode it has.

## Common Development Patterns

- **Adding a tool**: create `tools/new_tool.py` using `ToolConfig`/`ToolResult`; call `whitelist_check()`
  for writes, `root_check()` for reads, `resolve()` for paths; declare it in
  `tools/schemas.py` (`BUILDER_TOOL_SCHEMAS`) and dispatch it in
  `engine/orchestrator._run_builder_tool()`. Report its result to the turn's `TurnContext`
  (`other_result()` at least) so the usage accounting and budget see it.
- **Adding a CLI command**: add a handler in `cli.py`, register it in `build_parser()` subparsers and the
  `dispatch` dict in `main()`.
- **Changing prompt structure**: edit `prompts/assembler.py` section budgets + `_render_sections()` order;
  change `prompts/structured.py` (schema + `_RESPONSE_CONTRACT` in the assembler) if you add a
  field to what models report.
- **Adding a provider/model**: extend `providers/router.py` (`VALID_MODELS`, client builder, `call_model`
  routing) and the wizard in `cli.py`.

## Deferred / Known Limitations

Historical milestones and the full fixed-issue ledger live in **`AGENTS.md`**; the live backlog of deferred
tasks lives at the bottom of **`AI_LOG.md`**. Current standing limitations:

- `engine/workers.py` is infrastructure only — never imported by the orchestrator.
- `_is_gitignored()` uses `fnmatch`, not `pathspec` — no negation / directory-only / nested-gitignore support.
- Windows unsupported (`termios` in the plain-terminal key reader).
- Gemini explicit-cache storage (Gemini 3.x only) is billed hourly by Google and not counted in session cost.
