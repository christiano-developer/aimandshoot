# aimandshoot — Codebase Context & Architecture

> **What it is:** A structured episodic AI coding agent. Claude Opus (architect) decomposes goals into
> phased plans; Claude Sonnet (builder) executes one task per turn. All state is filesystem-based —
> the agent can be paused, resumed, and rolled back across process restarts.

## Architecture Overview

```
User ─── CLI/Wizard ─── Orchestrator ─┬── Router ──── Anthropic / Vertex / Mock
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

| Module | Purpose | Key Entry Points |
|---|---|---|
| `cli.py` | CLI + interactive wizard (argparse + questionary) | `main()`, `cmd_wizard()`, `cmd_init()`, `cmd_start()` |
| `orchestrator.py` | Main loop, turn execution, Opus escalation, file ops | `Orchestrator.run()`, `_execute_turn()`, `_escalate_to_opus()` |
| `plan_store.py` | All filesystem I/O for plan state (sole source of truth) | `PlanStore.*` — read/write master_plan, subplans, session, audit |
| `assembler.py` | Builds structured XML prompts with token budgets | `assemble_prompt()`, `assemble_opus_replan_prompt()` |
| `router.py` | Sends prompts to Anthropic/Vertex/Mock, handles retries | `call_model()` |
| `parser.py` | Extracts `<task_result>`, `<plan_diff>`, `<outcome_summary>` | `parse_response()` |
| `tools/base.py` | Shared types: ToolConfig, ToolResult, whitelist/blacklist | `whitelist_check()`, `size_check()` |
| `tools/write_file.py` | Full file creation with safety guards | `write_file()` |
| `tools/str_replace.py` | Surgical single-occurrence string replacement | `str_replace()` |
| `tools/read_file.py` | Read file contents (read-only, no whitelist) | `read_file()` |
| `tools/run_bash.py` | Execute shell commands with timeout | `run_bash()` |
| `tools/list_files.py` | Directory tree listing | `list_files()` |
| `approvals.py` | Human-in-the-loop approval gate | `request_approval()` |
| `audit.py` | Cost tracking, budget enforcement, report formatting | `record_turn_cost()`, `enforce_budget()` |
| `snapshots.py` | Rollback logic (undo turns) | `rollback_last()`, `rollback_to()` |
| `sandbox.py` | Dry-run mode + Ctrl+C interrupt handling | `handle_interrupt()` |
| `dashboard.py` | Adapter bridging orchestrator → TUI panels | `Dashboard.*` |
| `tui.py` | Full-screen Textual TUI (plan, status, summary, menu) | `AimandshootApp` |
| `workers.py` | Parallel Sonnet worker coordination | `run_parallel()`, `check_conflicts()` |
| `mock_runner.py` | Scripted 10-turn todo-app scenario for testing | `SmartMockClient`, `DumbMockClient` |
| `tests_runner.py` | Auto-test runner + retry budget manager | `run_tests()`, `record_failure()` |

## Filesystem Layout (Runtime State)

```
project-root/
├── plans/
│   ├── master_plan.md       # Top-level goal, phases, constraints (Opus writes)
│   ├── current_task.md      # Active task definition (Opus writes)
│   ├── completed.md         # Append-only log of completed turns
│   ├── human_note.md        # Human steering note (injected into next prompt)
│   └── subplans/
│       ├── phase1.md        # Per-phase task lists with checkbox states
│       └── phaseN.md
├── outcomes/
│   ├── turn_0001.md         # Per-turn outcome records
│   └── snapshots/
│       └── turn_0001/       # Pre-edit file backups for rollback
├── .aimandshoot/
│   ├── session.json         # Session state: turn, cost, retry counts, etc.
│   └── audit.jsonl          # Append-only event log (every model call, file write)
└── config.yaml              # User-configurable settings
```

## Data Flow (One Turn)

1. `_execute_turn()` increments turn, checks retry budget
2. `assemble_prompt()` reads plan store → builds XML prompt with cache split + token budgets
3. `call_model()` sends to Sonnet via Anthropic/Vertex API (with retries + backoff)
4. `parse_response()` extracts `<task_result>`, `<plan_diff>`, `<outcome_summary>`
5. `_apply_file_changes()` regex-extracts `<write_file>` and `<str_replace>` from task_result, applies via tools
6. `run_tests()` runs test suite if files were written
7. `request_approval()` blocks on TUI decision (approve / reject / pause / replan / sandbox)
8. `_finalise_turn()` writes plan updates, outcome, resets retries

## Key Design Decisions

- **Stateless between turns**: All state in filesystem, process can crash and resume
- **Per-turn prompt distillation**: Every prompt assembled fresh from plan store, kept under ~6K tokens
- **Prompt caching**: 3-block split (stable / per-phase / per-turn) for Anthropic cache API
- **Secret file protection**: NEVER_WRITE_PATTERNS blocks .env, .pem, .key, etc. unconditionally
- **XML response contract**: Model must produce exactly 3 XML sections — parser enforces this
- **str_replace exact-once**: Replacement string must appear exactly once, preventing ambiguous edits
- **Retry → Opus escalation**: After N failures, auto-escalate to Opus for replanning

## Configuration Hierarchy

1. `config.yaml` (project-level defaults)
2. `.env` / `~/.config/aimandshoot/.env` (provider credentials)
3. CLI arguments (override at invocation time)
4. Opus-detected values (test_command, stack from init)

## Provider Support

| Provider | Auth | Config |
|---|---|---|
| `anthropic` | `ANTHROPIC_API_KEY` | Direct Anthropic API |
| `vertex` | Google ADC (`gcloud auth application-default login`) | `VERTEX_PROJECT_ID`, `VERTEX_REGION` |
| `mock` | None | `MOCK_MODE=realistic|dumb`, `MOCK_PROJECT_ROOT` |

---

## Production Readiness Assessment

> **Status as of 2026-03-29** — All critical and most significant issues fixed.

### 🟢 Fixed — Critical

1. **Race conditions on session.json** — ✅ Fixed. `threading.RLock` added to `PlanStore.__init__`. All
   `read_session`/`write_session`/`add_token_usage`/`increment_turn`/`update_session` calls are now
   held under the lock as atomic read-modify-write units.

2. **No file locking on plan store files** — ✅ Fixed. `append_audit()` and `append_completed()`
   now use `fcntl.LOCK_EX` before writing. `_write_json()` now does an atomic `tmp → os.replace()`
   write — readers never see a partial file.

3. **read_file path traversal** — ✅ Fixed. `root_check()` helper added to `tools/base.py`.
   `read_file` now blocks: (a) paths outside the project root, (b) secret file names (`.env`,
   `.pem`, `.key`, etc.).

4. **run_bash dangerous command filter** — ✅ Fixed. `_DANGEROUS_PATTERNS` blocklist added to
   `run_bash.py`. Patterns like `rm -rf /`, fork bombs, `curl | bash`, `dd if=`, `mkfs.*` etc.
   are rejected before execution — in all modes including auto-approval.

5. **init_existing_project missing cache tokens** — ✅ Fixed. `record_turn_cost()` now
   passes `cache_write_tokens` and `cache_read_tokens` correctly.

### 🟢 Fixed — Significant

6. **No logging** — ✅ Fixed. New `log.py` module with `get_logger()` / `setup_logging()`.
   Rotating file handler writes to `~/.config/aimandshoot/logs/aimandshoot.log`. Called
   once from `main()` — no import-time side effect.

7. **Dashboard thread safety** — ✅ Fixed. `_push_status()` and `_push_plan()` now use
   `copy.copy(self.state)` under the lock, capturing a value snapshot rather than a reference.

8. **No timeout on model calls** — ✅ Fixed. `_build_client()` now accepts `timeout=` and
   passes it to `anthropic.Anthropic(timeout=...)`. `RouterConfig.timeout=120.0` is now
   actually enforced.

9. **Test runner false failure on empty command** — ✅ Fixed. Empty `test_command` now returns
   `passed=True` with a clear skip message instead of `passed=False`.

10. **`_load_credentials()` called at module import** — ✅ Fixed. The bare module-level call
    removed. `_load_credentials()` is now called once at the start of `main()` only.

### 🟢 Fixed — Minor

11. **Duplicate config.yaml** — ✅ Fixed. `load_config()` now falls back to the
    package-bundled `config.yaml` when no project-level config exists.

12. **Version hardcoded in 3 places** — ✅ Fixed. `__init__.py` and `cli.py` now both read
    from `importlib.metadata.version("aimandshoot")` with a literal fallback for dev installs.
    `pyproject.toml` remains the single ground truth.

13. **`google-auth` hard dependency** — ✅ Fixed. Moved to `[project.optional-dependencies.vertex]`.
    `pip install aimandshoot` no longer pulls in GCP SDK for Anthropic-only users.

14. **Leftover files** — ✅ Removed. `src/models.py` (mock output) and `migrate_to_package.py`
    (one-shot migration artifact) deleted.

### 🟡 Remaining — Out of Scope for Now

15. **No graceful shutdown message on orchestrator crash** — TUI closes without showing the error.
    Workaround: check `~/.config/aimandshoot/logs/aimandshoot.log` for crash details.

16. **Workers module is dead code** — `workers.py` is never imported. Left in place as
    infrastructure for future parallel task execution.

17. **Edit decision (`e`) not implemented in TUI** — Falls through to `Decision.PAUSE`. The
    `EDITOR` env integration only works in the plain terminal fallback.

18. **Gitignore pattern matching is naive** — `_is_gitignored()` uses `fnmatch`, not `pathspec`.
    Negation (`!`), directory-only patterns, and nested gitignores are not supported.

19. **No unit tests** — Zero test files for the aimandshoot codebase itself. `dev` extras
    include `pytest` and `pytest-mock` but no tests have been written yet.

20. **Windows incompatible** — `termios` used in `dashboard.read_single_key`. Not fixable
    without `readchar` or platform detection.

21. **Vertex prompt caching not enabled** — `_build_content()` skips cache blocks for
    non-Anthropic providers. Vertex AI now supports caching — can be revisited.

---

## File I/O Analysis

### Write Safety ✅
- `write_file` and `str_replace` both go through `whitelist_check()` and `size_check()` before writing
- NEVER_WRITE_PATTERNS blocks secrets unconditionally (`.env`, `.pem`, `.key`, etc.)
- Snapshots are taken before every overwrite for rollback capability
- Sandbox mode prevents all disk writes
- `_write_json()` uses atomic tmp→replace writes

### Read Safety ✅ (was ⚠️)
- `read_file` now calls `root_check()` — blocks path traversal and secret file reads
- `list_files` already excluded secret files via `_matches_never_write()`
- `read_file` can only access files inside the project root

### Session State Safety ✅ (was ⚠️)
- All session.json read-modify-write operations are held under `threading.RLock`
- `audit.jsonl` appends use `fcntl.LOCK_EX` — safe for concurrent TUI + orchestrator writes
- `_write_json()` is atomic — no partial write corruption
- `completed.md` appends use `fcntl.LOCK_EX`

### Plan File Safety ✅
- Plan files (master_plan, subplans, current_task) are protected by blacklist in `whitelist_check()`
- Model cannot write to `plans/` or `.aimandshoot/` directories
- Rollback correctly restores pre-edit snapshots

---

## Common Development Patterns

- **Adding a new tool**: Create `tools/new_tool.py`, use `ToolConfig`/`ToolResult` types, call
  `whitelist_check()` for writes, `root_check()` for reads, `resolve()` for paths. Add regex
  extraction in `orchestrator._apply_file_changes()`.

- **Adding a CLI command**: Add handler in `cli.py`, add to `build_parser()` subparsers, add to
  `dispatch` dict in `main()`.

- **Modifying prompt structure**: Edit `assembler.py` section budgets and `_render_sections()` order.
  Update `parser.py` if adding new XML tags.

- **Running in mock mode**: Set `PROVIDER=mock`, `MOCK_MODE=realistic` in `.env`. The mock runner
  plays through a 10-turn scripted scenario with real file writes.

- **Checking logs**: `tail -f ~/.config/aimandshoot/logs/aimandshoot.log`
