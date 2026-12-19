# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **Prompt caching on Claude via Vertex AI.** `PROVIDER=vertex` now sends the same
  `cache_control` breakpoints as the Anthropic API (it used to drop them). Builder tool loops
  on both also set top-level automatic caching, so each tool-call request reads the history
  the previous one wrote. Breakpoints are placed on the cumulative prefix against each
  model's minimum (512 tokens on Sonnet 5.5, 1024 on Sonnet 4.6, 4096 on Opus 4.6). The
  obsolete `prompt-caching-2024-07-31` beta header is gone.
- **Gemini explicit context caching for Gemini 3.x builder turns.** The system instruction,
  tool declarations and stable blocks go into one short-lived cache (600s TTL) that every
  tool-loop request reads; an expired or rejected cache falls back to the inline prefix.
  Gemini 4 supports only implicit caching, which keeps working off the stable-first prefix.

### Changed
- **Default models.** Builder on Anthropic/Vertex: `claude-sonnet-5-5` (was
  `claude-sonnet-4-6`). Gemini pair: `gemini-4-carbon` architect / `gemini-4-hydrogen`
  builder (was `gemini-3.1-pro-preview` / `gemini-3.5-flash`; Google now serves 3.5 Flash
  requests with 3.6 Flash). The previous IDs stay valid. Under a Gemini provider, any Claude
  ID in a config is swapped for the Gemini pair.
- **Thinking on the new models.** Sonnet 5.5 rejects `budget_tokens`; the effort preset is
  sent as `output_config.effort` (`high` with the "high" preset, else `low`). Gemini 4 gets
  `thinking_level` and no sampling parameters. Opus/Sonnet 4.6 use adaptive thinking.
- Gemini function responses now carry the call's `id`.

### Fixed
- Opus 4.6 was priced at $15/$75 per million tokens; its list price is $5/$25.

### Security
- **Builder shell commands are now confined on Linux too, with bubblewrap.** The same policy as
  macOS: no network (own network namespace, and `/run` hidden so socket paths like
  `/run/docker.sock` are unreachable), no writes outside the project root, `plans/` and
  `.aimandshoot/` read-only, private tmpfs `/tmp`, and credential directories in `$HOME` plus
  `.env*`/`*.pem`/`*.key`/`id_rsa*`/`.netrc` files made unreadable. `--cap-drop ALL` keeps a
  command started by root from reading through those mounts, and `--die-with-parent` takes the
  whole process tree down on a timeout. The backend is detected by running one real confined
  command, so a bwrap blocked by Ubuntu 24.04's AppArmor user-namespace restriction reports
  itself unavailable, with the fix, instead of failing every command; `bash_sandbox: require`
  fails closed on it.

  **Differences from macOS, stated plainly.** Mounts name paths and cannot match a pattern, so
  secret files are found by scanning the project (dependency and VCS directories pruned), the top
  level of `$HOME` and `~/.config`, when each command starts; a secret elsewhere on the machine is
  readable, though not sendable while network is denied. A protected path that does not exist
  yet is not protected, because mounting over it would create it on the host.

## [0.1.0] — not yet released

First release. Not yet tagged or published to PyPI.

### Highlights
- Architect/builder agent: an architect model writes a phased checkbox plan, a builder model
  carries out one task per turn through native tool calls (`list_files`, `read_file`,
  `write_file`, `str_replace`, `run_bash`), and every turn waits for human approval unless
  `--auto` is set and its tests pass.
- Providers: Anthropic, Claude on Vertex AI, Gemini (API and Vertex), and a scripted mock.
- Full-screen Textual UI with diffs, test output, a settings screen, steering notes, standing
  constraints and `/do` tasks.
- Filesystem state that survives restarts, per-turn snapshots and rollback, budget limits, and an
  audit log of every model call, file write and shell command.
- Safety: secret files never read or written, plan store off-limits to the model, deny-by-default
  shell allowlist, and seatbelt confinement for shell commands on macOS.

### Release preparation
- **README rewritten to match the code**: install from GitHub (PyPI marked as coming), quick
  start, a no-key demo, providers, commands, UI keys and slash commands, configuration, safety,
  development, project layout and known limitations. It previously said the project had no tests
  and described a UI layout and safety model that have since changed.
- **Dependency floors checked against the test suite.** `textual>=0.60` was too low: the UI uses
  `textual.selection`, which older releases lack, and the copy test fails before 7.0. The floor
  is now `textual>=7.0`, capped below 9; the other dependencies keep their floors (verified with
  a lowest-versions install) and gain a cap at their next major.
- **Package metadata for PyPI**: provider-neutral description, extra keywords and classifier,
  and a `MANIFEST.in` so the sdist carries the changelog, docs, tests and dev tooling.
- **`dev/simulated_api.py`**: runs the real CLI and UI against a simulated model API that plays
  both the architect and the builder, so a whole session can be watched with no key and no
  spend. `tests/test_simulated_session.py` runs the same scenario headless.
- **CI builds the sdist and wheel**, runs `twine check --strict`, installs the wheel into a clean
  environment and runs the simulated session against it.

### Changes during 0.1.0 development

#### Security
- **Builder shell commands now run under kernel confinement (macOS seatbelt).** The allowlist
  added below bounds *which* commands run; it cannot bound what they *do*, because `npm test`
  runs whatever `package.json` says and `sh -c '…'` hides its work from analysis entirely.
  Every allowlisted command is an entry point to arbitrary code, so string matching stops
  casual out-of-scope actions and nothing more. Commands are now wrapped in `sandbox-exec`
  with **no network, no writes outside the project root, no writes into `plans/` or
  `.aimandshoot/`, and no reads of `~/.ssh`, `~/.aws`, `~/.gnupg`, Keychains or any
  `.env*`/`*.pem`/`*.key`/`id_rsa*`** — enforced at the syscall, not by a regex.
  `bash_sandbox: auto | require | off` (`require` fails closed with no backend);
  `bash_network: false` by default.

  The allowlist is kept alongside it, not replaced: the kernel judges capability, the allowlist
  judges intent, and `rm -rf src/` uses no forbidden capability while still destroying the
  project.

  **Known limits, stated plainly.** General read confinement is not attempted — the project root
  and the toolchains both live under `$HOME`, and denying it stopped `python` resolving its own
  `.venv`. Confinement rests on writes and network with named secrets denied, so network denial
  is what makes broad read access tolerable; setting `bash_network: true` weakens the guarantee
  materially. The OS temp directories stay writable because pytest and npm need them. There is
  no Linux backend yet: `bubblewrap` is the right answer but could not be verified from the
  machine this was written on, and a confinement path that silently confines nothing is worse
  than an honest "unconfined" — so Linux reports no backend and `require` refuses to run.
  *(Superseded by the bubblewrap entry above.)*
- **`run_bash` is now deny-by-default.** A live run executed
  `open -a "Google Chrome" index.html` with `approval_mode: manual` set, because approval
  gates the *turn*, not the tool calls inside it — by the time the human sees Approve/Reject
  every command has already run. The only check was a 14-entry denylist aimed at disk wipes
  and fork bombs, which had no opinion about launching a browser, `npm install`,
  `git push --force`, `curl`, or `sudo rm -rf ~/Documents`. Commands now run only if they
  match `bash_allow` (new `config.yaml` key; sensible built-in default of test/build runners
  and read-only inspection). A refusal names the allowed commands and goes back to the model,
  which corrects itself within the turn.
- **`run_bash` no longer bypasses the file guards.** Every other safety invariant lived in the
  Python tool wrapper, and a shell went straight through all of them: `cat .env.aas` printed a
  real API key, `echo x > plans/master_plan.md` overwrote the plan store, and
  `cat ../outside.txt` read outside the project — all three blocked for `read_file`/`write_file`.
  Path arguments now go through the same root/secret/blacklist/protected checks.
- **Command chaining can no longer smuggle a command past the allowlist.** Under `shell=True`,
  `npm test && cat .env.aas` starts with an allowed prefix, so commands are split on
  `; && || |` and each segment checked on its own; `$(…)`, backticks and trailing `&` are
  refused outright. Backgrounding mattered on its own — a `&`-detached process outlives the
  timeout, which is how the browser survived its turn.
- **Every shell command is audited.** `audit.jsonl` gains a `run_bash` event with the command,
  verdict and exit code. Refusals are recorded too. Previously the only trace was a transcript
  line that scrolled away.
- **The tool description no longer overstates the guarantee.** It claimed "Destructive commands
  are blocked", inviting the model to assume a sandbox; it now states the policy and lists the
  allowed commands, so the model doesn't spend a call discovering them.

  These bound blast radius; they are not a sandbox. `npm test` still runs whatever
  `package.json` says.

#### Added
- **The builder can save notes and fetch them back in later turns and runs.** Every turn
  starts cold, so a finding ("missing ids map to 404 in api.py") used to be rediscovered by
  re-reading files each turn. Two builder tools now keep such findings: `save_context`
  (key, content, optional tags and a linked file; `delete: true` removes it) and
  `fetch_context` (one note by key, a word search, or the index). Notes live in
  `.aimandshoot/context.json`, which the model cannot write to directly, so the limits hold:
  100 notes, 4,000 characters each, 120,000 in total. A save past a limit is refused and
  names the least-recently-used keys, nothing is evicted silently, and content that looks
  like a credential is refused. A note linked to a file is marked stale once that file
  changes. Notes saved in a turn that is rejected or rolled back are undone with its files.
  Each builder prompt carries a short `<saved_context>` index (budgeted, in the uncached
  block). `context_notes: false` (an `OrchestratorConfig` field) turns the tools off.

#### Changed
- **A builder turn resends less.** The tool-use conversation is resent in full on every tool
  step, so each file read and test run was paid for again on every later call. The engine
  now answers a re-read of a file the model already holds unchanged (from an earlier read,
  or its own `write_file`) with a one-line pointer, and caps `list_files` output at 8,000
  characters. It also works out which earlier results are out of date (a file read again
  or rewritten, a command run again) or over the turn's budget (`context_budget_tokens`,
  default 16,000), and elides them in batches, through a `compact_tool_results` method the
  conversation offers. `ModelConversation` does not offer it yet, so until the provider
  layer adds it, only the repeat-read pointer and the listing cap take effect. Every turn
  writes a `context_usage` event to `audit.jsonl` (calls, characters sent, characters avoided,
  re-reads served, results elided) and a one-line summary to the transcript.

#### Changed
- **Plan updates are structured output, not scraped XML (roadmap Phase 2).** The builder now
  ends each turn by calling a `submit_turn` tool, and the architect plans with `submit_plan` /
  `submit_replan`. The engine validates each submission against a schema and sends every
  problem back to the model as a tool error so it can correct itself, instead of silently
  half-reading a misspelled tag. Builder progress is a list of task texts plus an optional phase
  number (a task mentioning "phase 2" can no longer redirect the update), and the architect's
  tasks are objects the engine renders as checkboxes, so a non-checkbox task list can no longer
  reach the plan. The old XML parser stays as a fallback for a model that replies in text, and
  every report is audited (`structured_output`: `structured`, `rejected` or `legacy_xml`). The
  mock provider now speaks the new contract, so `PROVIDER=mock` init produces a real plan.

#### Changed
- **The workspace is horizontal bands, not a two-pane split.** The session's numbers are
  short and many: stacked in a narrow right-hand column each needed its own row, `Operation`
  wrapped mid-sentence, and the plan sat below the fold. They now read left to right across
  a status band at the top — status · turn · model · architect · retries, then tokens ·
  costs · budget — with the transcript and the plan as full-width bands under it. `P` hides
  the plan band when the transcript matters more. Status and config share that top band,
  split left/right: two full-width bands spent seven rows of border and padding on ten short
  numbers and six short settings, and side by side they cost four, with the settings next to
  the numbers they explain rather than at the bottom of the screen.
- **The config panel became a settings screen.** It used to render five values that could
  only be changed by remembering four slash commands. `c` (or a click on the config band)
  now opens every field the session reads — models, autonomy, effort, context depth, budget,
  alert threshold, retries, output cap, test command/timeout/required, dry run, shell
  confinement, shell network, shell allowlist, write whitelist, max file size — navigable
  with the arrow keys or the mouse, cycling on Enter, editing in place for free text, with
  bad input refused at the point of typing rather than surfacing as a crash in the
  orchestrator thread a turn later. Changes apply from the next turn (the engine re-reads
  its config each turn) and persist to the project's `config.yaml`, except dry run. Changing
  one of the five settings that bound what the builder may do is written to `audit.jsonl`.
- **Transcript text is selectable and copyable.** Textual has drag-selection and ctrl+c copy,
  but only for widgets that implement `get_selection` — and `RichLog`, the one widget holding
  every error message the run produced, is not one of them. The transcript now is.
- **The prompt box appears only when text is actually wanted.** A decision point now offers
  options, not a blinking text field. Single keys act directly; the box opens for
  `A` (approve + note), `r`, `o` or `/`, and closes again as soon as it is done. Escape
  closes it and leaves a pending decision pending. An always-on box also made every
  keystroke ambiguous — the same letter was text or a decision depending on whether the
  box happened to be empty.
- **Approve comes in two forms.** `a` approves. `A` approves *and* attaches a note that
  becomes the next turn's steering note — written at the one moment the human has just
  read the diff and knows what to say.
- **Reject and replan now require a reason.** An empty Enter is refused instead of sending
  a blank one: a rejection with no reason spends a retry and tells the builder nothing, and
  a replan with no reason is exactly what made a human's "I want a different stack" reach
  the architect as "the builder failed three times".
- **Scrollbars are one cell wide**, dim, and unobtrusive — Textual's default of two read as
  a widget toolkit's furniture rather than a terminal tool.

#### Fixed
- `run_bash` refused `&&` chains and `2>&1` redirects as if they were `&` backgrounding — the
  pattern matched the second `&` of every `&&` and the `&` of every fd duplication, so
  `pytest 2>&1` and `npm run build && npm test` never ran. Only a lone `&` is refused now
  (`&>` still is: under `/bin/sh` it backgrounds).
- **The settings screen no longer corrupts `config.yaml`.** Text and list values were wrapped
  in bare double quotes, so a test command such as `pytest -k "not slow"` or a Windows-style
  path wrote a file `load_config` could not parse and the next launch crashed. Values are now
  written as JSON scalars, which YAML reads back exactly. Replacing a key that held a block
  list no longer orphans its `- item` lines. A save that fails is shown on the screen instead
  of swallowed, `/effort`, `/auto` and `/context` now persist like the screen does, a zero
  budget is refused, and an alert at or above the budget is flagged.
- **`/pause` and `/rollback` typed during a running turn are no longer lost.** Both went through
  the pending-decision path, which is overwritten the moment the turn reaches its gate. They
  are now queued and answer that gate themselves, in manual and auto mode alike: `/pause` stops
  the run with the turn unapproved, `/rollback` (after a y/n) discards the turn in progress.
  Once the run has stopped, `/rollback` undoes the last *approved* turn, the same operation as
  `aimandshoot rollback`. The menu bar shows what is queued.
- **The plan band is a task queue (roadmap step 8).** It shows the current task with the two
  before it (dim) and the two after it (plain), folds the rest of the phase and the other phases
  into counts, and so keeps the task in flight in view on a long phase. A task marked `[>]` in
  a subplan is now drawn as current.
- Model text in turn summaries and task names in the plan band is escaped, so `list[int]` no
  longer vanishes and a stray closing tag cannot raise a markup error. Architect updates are
  labelled "ARCHITECT PLAN UPDATE", not "OPUS", since the architect may be a Gemini model.
- `PROVIDER=mock` counts as a complete setup, so a mock project (including the README's
  `PROVIDER=mock MOCK_MODE=realistic aimandshoot`) no longer asks for provider setup on every
  launch.
- **A task typed with `/do` while a turn is running is no longer destroyed.** `/do` wrote
  `plans/current_task.md` from the UI thread; the turn that was finishing then rewrote the
  same file — with the model's next task, the next open subplan task, or nothing at all when
  every box was ticked. The human's task was gone before the loop read it, so the run
  announced "No current task — session complete" and the task only took effect when retyped
  after the run had ended. A queued task now has its own file (`plans/human_task.md`) and only
  the loop moves it into place, at the top of an iteration and before the completion check.
  The acknowledgement says *queued — starts after this turn*, which is now what happens.
- **Finishing a `/do` task no longer ticks a box in the plan.** A task the human typed is not
  a task the plan described, so crediting the plan's first open task for it was wrong. A
  builder's `<subplan_update>` still merges, because that one is verified against the plan on
  disk.
- **`Architect N calls` counts the session, not the process.** The dashboard's counters started
  at zero and were only ever written by the code paths that increment them, so every resumed
  session displayed 0 calls and $0.00 however much it had already spent.
- **Palette Enter runs a command that needs no argument.** Completing `/skip`, `/rollback`,
  `/pause` or `/help` and demanding a second Enter meant one keystroke too many submitted an
  argument-less command — the source of `✖ /do requires a task description`. A command that
  *does* need an argument now keeps what was typed and shows its usage, so only the argument
  is missing.
- **Untitled phases render as `Phase 1`, not `Phase 1: Phase 1`.** The "Phase N:" stripper
  required a separator, so a bare `# Phase 1` heading kept its whole text as the title and the
  renderer added its own prefix on top.

#### Added
- **`/constraint <rule>` — a standing rule that applies to every turn.** Plain text in the
  prompt box is a *steering note*: it reaches one builder turn and is then cleared. That
  is the wrong lifetime for "no external dependencies", and a live run proved it by
  installing Tailwind one turn after being told not to. Constraints live in
  `plans/constraints.md`, join the cached constraints block of every builder prompt and
  every replan prompt, and survive `archive_plans()` — they describe the project, not the
  plan. Bare `/constraint` lists them; the model cannot write the file.
- **`/do` on a finished run continues it.** When the plan was complete the loop had already
  exited, so `/do` wrote `current_task.md` and nothing was left reading it — continuing
  meant quitting and re-entering the wizard. It now wakes the runner loop.

#### Changed
- **A replan tells the architect who asked and why.** `Decision.REPLAN` hardcoded
  `trigger="retry_exhausted"` and carried no reason, so a human asking for a different
  stack was indistinguishable from a builder that had failed the same task three times —
  and the architect rebuilt the plan it already had. `o` now opens a prompt for the reason
  (typing it *is* the confirmation, replacing the y/n gate), the trigger is `human_replan`,
  and `assemble_opus_replan_prompt()` reads the reason, the steering note and the standing
  constraints. It previously read none of the three.
- **The architect now plans against the code, not just the file names.**
  `scan_existing_project()` sent a directory tree, one dependency file and the README —
  never file contents — so the architect could see that `app.js` existed but not that it
  already contained the function the goal asked for. It wrote from-scratch plans over
  finished codebases, and the run then spent a model turn per task rediscovering that.
  The scan now includes source contents within a char budget (shared across files so one
  25KB file can't hide the rest, with a symbol inventory for anything truncated), and the
  existing-project prompt requires the architect to mark tasks the existing code already
  satisfies as `- [x]`. A plan for an existing project therefore starts reconciled, and
  `_start_at_first_open_task()` points the run at the first genuinely open task instead of
  trusting `<next_task>` — which may name work the architect just checked off.
- **A builder's `<subplan_update>` is merged onto the plan, not written over it.**
  Updates whose task list wasn't byte-identical to disk were rejected wholesale, including
  a *partial* list naming only the tasks whose state changed — which is exactly what a
  model sends when it verifies existing code. `_merge_subplan_states()` copies checkbox
  states onto the matching lines and nothing else, so task text, ordering, detail lines and
  surrounding prose stay the architect's. A task text absent from disk still rejects the
  whole update, and states only move forward: a builder may report a task finished, never
  un-finish one.
- **The wizard detects what's in the directory instead of asking.** The old
  New project / Existing project / Resume session menu asked the user to classify a
  directory the filesystem already describes — and picking "Existing project" on a live
  session re-ran the architect over it. aimandshoot now opens on the detected state:
  a project with a plan shows a session card (goal, turn, cost, tasks done) and defaults
  to resuming, with "new goal" and "show me the plan" as the other options; a codebase
  with no plan store is scanned *before* the goal is asked, so the detected stack is on
  screen while you decide; an empty directory keeps the new-project flow. The stack
  question is skipped entirely when a manifest identifies it.
- **A new goal in an existing project archives the old plan instead of overwriting it.**
  `PlanStore.archive_plans()` moves the master plan, current task, completed log and every
  subplan into `plans/archive/<UTC-stamp>/` and resets the phase pointer and retry counts.
  Re-initialising used to write only the phases the new plan happened to contain, leaving
  orphan subplans from the abandoned plan on disk — which the engine then walked into and
  handed to the builder as real work. The turn counter and cost are deliberately preserved:
  `outcomes/turn_NNNN.md` and `snapshots/turn_NNNN/` are keyed by turn, so restarting the
  count would overwrite the previous plan's records and leave rollback restoring a mix.

#### Fixed
- **A turn that changes no files is no longer treated as a failure when it verified
  something.** Writing nothing is the correct answer when the code already satisfies the
  task, but auto mode recorded it as a retry — so a correct answer burned the retry budget
  into an architect escalation. A no-op turn that checks at least one open box now counts as
  progress; one that checks none is still a failed attempt.
- The wizard's budget and approval-mode answers are now persisted to `config.yaml`. They
  were collected per-run and dropped, so resuming a session silently reverted to manual
  approval and the default $10 budget.
- A goal shorter than five characters is rejected instead of being sent to the architect.

#### Fixed
- **The phase pointer never advanced, and subplan updates overwrote the wrong phase.**
  `active_phase` only moved on turns where the model omitted `<next_task>` — live models
  supply it every turn, so the pointer stayed on phase 1 for whole sessions while each
  `<subplan_update>` was written to `plans/subplans/phase1.md`. A run reporting Phase 3
  progress therefore replaced Phase 1's task list with Phase 3's, destroying it and
  emitting a false "Phase 1 complete" milestone. Now: the pointer is re-derived from
  checkbox ground truth after every finalised turn; an update whose heading names a phase
  goes to *that* phase; and an update is only applied when it changes checkbox **states** —
  changing the task list itself is replanning, which belongs to the architect.
- **Authentication failures no longer burn the retry budget or vanish.** 401/403 raise a
  distinct `AuthError` that stops the run immediately with a provider-specific hint; a
  rejected credential previously consumed three task retries plus an architect escalation
  (each failing the same way) before quitting. Router failures are now logged at ERROR —
  a live 401 left no trace in the log file at all.
- **The TUI no longer exits the instant the run loop returns.** It stays up in an ended
  state showing why the session stopped, and quits on `q`. The old teardown destroyed the
  transcript at the moment it mattered most: a run that stopped on an API error flashed the
  reason and disappeared.
- **A turn that changes no files is no longer auto-approved.** Auto mode only checked
  `tests_passed is not False`, which is `None` when the project has no test command — so a
  turn that wrote nothing and declared the phase finished ticked a checkbox and moved on.
  It is now recorded as a failed attempt and retried; manual mode still defers to the human
  but calls the no-op out.

#### Changed
- TUI visual style is flat and terminal-native: no background fills anywhere (the
  terminal's own background and theme show through) and square borders instead of rounded
  ones. The modal pager is full-bleed rather than a dimmed floating card — it is the one
  surface that must occlude what is under it.
- Transcript lines keep their severity colour instead of rendering uniformly dim, so
  errors and warnings are distinguishable from routine progress.

#### Changed
- **Builder turns now edit files through a native tool-use loop.** The model calls
  `read_file` / `list_files` / `write_file` / `str_replace` / `run_bash` as provider-native
  tools (Anthropic `tool_use`, Gemini `function_call`); the orchestrator executes each call
  under the existing safety guards and returns the result — including rejection reasons, so
  the model corrects itself within the same turn. Previously the builder never saw any file
  contents (prompts carried only plans and outcomes), so every `str_replace` was hallucinated
  — 100% of live edit attempts failed "old_str not found" — and files written blind drifted
  apart (JS targeting DOM IDs the HTML didn't have). The final response keeps the
  three-section XML contract; inline `<write_file>`/`<str_replace>` blocks still apply as a
  legacy fallback. One approval gate per turn, unchanged; per-call cost recording, an
  iteration cap, and in-loop budget enforcement bound the loop; a failed turn rolls back its
  unapproved writes.
- The scripted mock now speaks the tool-use conversation shape (tool calls first, final XML
  after results), exercising the real pipeline offline; its script turn now derives from the
  session turn (a fresh client per call had silently pinned it to turn 1).

#### Fixed
- Dev-log and outcome "Files:" lines now record the files actually applied this turn, not
  the model's `files_changed` claim — live runs logged files that were never written.
- **A model omitting `<next_task>` no longer ends the project.** Plan advancement is now
  checkbox-driven: on an approved turn without a `<subplan_update>`, the first open task of the
  active phase is marked done (tasks run in order); without a `<next_task>`, the next open subplan
  task becomes the current task, advancing `active_phase` across fully-checked phases (previously
  `active_phase` was never advanced at all). The session completes only when every checkbox in
  every phase is checked.
- Prompts now document the full response template — the inner tags of all three sections
  (`<subplan_update>`, `<next_task>`, `<what_was_done>`, `<files_changed>`, `<decisions_locked>`,
  `<flag>`) were never shown, so live models omitted them, which stalled progress tracking and
  (via the empty `next_task`) marked a 16-task project complete after turn 1.
- A detected test command that is a shell comment (`# No automated tests…`) is treated as no test
  command instead of executing as a silent no-op that reported "tests passed".
- **Prompts never documented the file-operation syntax.** The orchestrator extracts
  `<write_file path="...">` / `<str_replace path="..."><old>…</old><new>…</new></str_replace>`
  blocks from `task_result`, but no prompt ever showed that shape — the scripted mock happens to
  emit it, so live models (which invent their own format) produced full responses with zero
  extractable file changes. The exact syntax is now spelled out in the constraints block of every
  builder/replan prompt.
- Blocked or failed file operations are no longer silently dropped — each rejection is printed to
  the session transcript and logged with its reason.
- A parsed response whose `task_result` yields no file operations now prints a warning and logs
  the response head, instead of reporting "No file changes" with no explanation.
- Effort output caps raised (medium 4096 → 8192, high 8192 → 16384; truncation-boost ceiling
  32768): a scaffolding turn that writes new files inline routinely needs more than 4K output
  tokens, which caused live MAX_TOKENS truncations even with thinking disabled.
- **Gemini responses were silently truncated by default thinking.** Gemini models think by
  default and thought tokens count toward `max_output_tokens` — at effort low/medium the
  visible answer could be starved down to a truncated fragment that failed XML parsing on
  every turn. The router now always sends an explicit `thinking_config`: budget 0 at
  low/medium (128 floor for pro-class models, which cannot fully disable thinking), the
  configured budget at high.
- Gemini `thoughts_token_count` is now counted into output tokens and cost — thinking
  usage was previously invisible to the audit log and budget enforcement.
- Truncated responses (`stop_reason` MAX_TOKENS) are now reported as truncation, and the
  output cap is doubled for the retry (ceiling 16384, reset on the next parsed response) —
  previously they were misreported as the model violating the XML format.
- An unparseable architect replan is no longer written raw into `plans/current_task.md`
  (which poisoned every later prompt) — the current task is kept; a truncated replan
  retries with a raised cap, any other failure stops the run with a clear message.
- Init and replan prompts now require subplan tasks as `- [ ]` markdown checkboxes —
  progress tracking counts checkboxes, so other list formats showed phases as 0/0 tasks.
- Phase titles no longer render as "Phase 1: Phase 1: …" when the subplan heading already
  contains the prefix.
- User-facing "Opus" naming replaced with role-based "architect" wording across the wizard,
  status panel, help text, and README — the labels were wrong for non-Anthropic sessions.

#### Added
- The agent now maintains human-readable development logs inside the project it builds:
  `AI_LOG.md` (one block per approved turn — outcome, files, verification, decision, newest
  first) and `AGENTS.md` (one dated milestone line when a phase completes). Both are
  blacklisted from model writes, like the plan store.
- Live session config from the TUI: `/model architect|builder <id>` (validated against the
  session provider, persisted to config.yaml), `/effort low|medium|high` (output cap +
  extended thinking on high — Anthropic `thinking`, Gemini `thinking_config`),
  `/auto on|off`, and `/context <0-5>` (how many recent completed-turn records ride with
  each prompt as an uncached `recent_history` section). Changes apply from the next turn.
- TUI redesigned as a two-pane workspace: left — scrollable session transcript
  (every event: turns, diffs stats, tests, decisions, notes) with an always-active
  prompt box (plain text = steering note, `/commands`, single-key decisions when
  empty); right — session state (status + plan progress) over a session config
  panel. Minimal-background visual style with clean bordered separation.
- Setup flows (wizard + `configure`) now ask which models to run — recommended pair, single-model
  (cheapest / highest quality), or custom — and persist the choice to the project `config.yaml`.
- Full Gemini API support (per ai.google.dev docs, 2026-07): `gemini-3.5-flash` +
  `gemini-3.1-pro-preview` with corrected pricing, `GEMINI_API_KEY` auth (GOOGLE_API_KEY still
  accepted), implicit-cache hit accounting (`cached_content_token_count` billed at the cached-read
  rate), a `[gemini]` install extra, wizard provider flow, and provider-aware `architect_model` /
  `builder_model` defaults — the previously dead config keys are now wired through the orchestrator,
  enabling dual-model Gemini (3.1 Pro Preview plans / 3.5 Flash builds).
- TUI diff viewer (`d`), test-output viewer (`t`), and help overlay (`?`) — scrollable modal pagers
  available while an approval decision is pending; help works any time.
- `e` (edit) decision now works in the TUI: suspends the interface and opens changed files in `$EDITOR`.
- Busy-state menu bar: dim "working — <operation> (Ns elapsed)" while the agent runs, bright key menu
  plus a terminal bell when a decision is pending.
- Headless TUI test suite (Textual pilot, no new test dependencies).
- MIT license, contribution guide, CI workflow, and full package metadata (open-source readiness pass).

#### Changed
- Credentials are now **project-local**: setup writes `<root>/.env.aas` (chmod 600, auto-added to the
  project `.gitignore`) instead of `~/.config/aimandshoot/.env`. Load precedence: real env >
  `.env.aas` > `.env` (legacy) > global file (legacy read-only fallback). `.env.example` renamed to
  `.env.aas.example`.
- Package ported to a `src/` layout and reorganized into domain subpackages: `engine/`, `state/`,
  `providers/`, `prompts/`, `ui/`, `tools/`. Imports change accordingly (e.g.
  `aimandshoot.router` → `aimandshoot.providers.router`); an editable install is now required to
  run the tests.
- Plan panel collapses fully completed phases to one line; budget shown as a progress bar.
- `Escape` on the steering-note field now cancels editing without clearing a previously saved note.

#### Fixed
- Hidden reject input no longer captures keystrokes at startup (`AUTO_FOCUS` disabled).
- Plain-terminal approval menu no longer advertises the removed `[s]` Sandbox option.

#### Changed
- pipx (or `uv tool`) documented as the recommended install path for end users; plain `pip` relegated
  to development setups.

#### Initial development version (2026-05)

##### Added
- Two-model architecture: Opus (architect) plans, Sonnet (builder) executes; automatic Opus escalation on repeated failure.
- Multi-provider router: Anthropic, Vertex AI, Google Gemini (single-model strategy), and a scripted mock provider.
- Full-screen Textual TUI with live status, plan viewer, turn summaries, and approval menu.
- Human-in-the-loop approval gate with auto-pilot mode (`--auto`).
- Per-turn file snapshots and rollback (`rollback`, `rollback --to N`).
- Budget enforcement with alert threshold and hard stop.
- Anthropic prompt caching (3-block stable / per-phase / per-turn split).
- Sandbox (dry-run) mode.
- File-safety guards: secret-file write blocks, plan-store blacklist, path-traversal checks, dangerous-command filter for bash.
- Test suite (187 tests) covering plan store, router, assembler, parser, tools, and audit.
