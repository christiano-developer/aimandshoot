# aimandshoot

**A structured, episodic AI coding agent: an architect model plans, a builder model executes, and you approve every turn.**

aimandshoot turns a goal ("Build a FastAPI todo app with SQLite") into a phased plan of checkbox
tasks, then works through it one turn at a time. Each turn the builder reads and edits files through
native tool calls, the project's tests run, and you see the diff and the test result before
anything is accepted. All state lives in plain files inside your project, so a session can be
paused, resumed after a crash, and rolled back turn by turn.

> **Status: alpha (0.1.0).** It runs on macOS and Linux with Python 3.10+. Shell-command
> confinement is macOS-only for now; see [Known limitations](#known-limitations).

## What it does

- **Two roles.** The architect (Claude Opus 4.6 or Gemini 4 Carbon by default) writes the plan and
  replans when asked or when the builder keeps failing. The builder (Claude Sonnet 5.5 or Gemini 4
  Hydrogen) does one task per turn. Set both to the same model to run with one.
- **Native tool use.** The builder calls `list_files`, `read_file`, `write_file`, `str_replace`
  and `run_bash`. Rejected calls come back to it as errors it can fix in the same turn.
- **You approve each turn.** A full-screen terminal UI shows the transcript, plan progress, cost
  and settings. Approve, reject with a reason, view diffs and test output, edit in `$EDITOR`,
  pause, or ask for a replan. `--auto` approves turns whose tests pass and stops for anything else.
- **Rollback.** Files are snapshotted before every edit; roll back one turn or to any turn.
- **Budget.** A per-session USD limit with an alert threshold and a hard stop.
- **Guard rails.** Secret files are never written or read, the plan store is off-limits to the
  model, writes stay inside the project, and shell commands are deny-by-default (see
  [Safety](#safety)).
- **Existing projects.** Run it in a codebase and the architect plans against the real source,
  ticking off tasks the code already satisfies.
- **Audit trail.** Every model call, file write, shell command and decision goes to
  `.aimandshoot/audit.jsonl`.

## Install

aimandshoot is not on PyPI yet; install it from GitHub. A CLI tool is best installed with
[pipx](https://pipx.pypa.io/) or [`uv tool`](https://docs.astral.sh/uv/guides/tools/), which give it
its own environment and put only the `aimandshoot` command on your PATH.

```bash
pipx install git+https://github.com/christiano-developer/aimandshoot.git
# or
uv tool install git+https://github.com/christiano-developer/aimandshoot.git

# With extras (Vertex AI, or Gemini):
pipx install "aimandshoot[vertex] @ git+https://github.com/christiano-developer/aimandshoot.git"
pipx install "aimandshoot[gemini] @ git+https://github.com/christiano-developer/aimandshoot.git"
```

Coming with the first PyPI release: `pipx install aimandshoot`.

To work on aimandshoot itself, see [Development](#development).

## Quick start

```bash
cd your-project
aimandshoot            # detects the directory's state and walks you through setup
```

The wizard asks for a provider and key (written to `./.env.aas`, which it adds to `.gitignore`),
which models to use, a budget and an approval mode, then your goal. It opens a session card if
the project already has a plan, scans the code first if it has code but no plan, and starts a new
plan in an empty directory.

The same steps as separate commands:

```bash
aimandshoot configure                                   # provider, key, models
aimandshoot init --goal "Build a FastAPI todo app with SQLite"
aimandshoot start                                       # full-screen UI; approve with `a`
```

## Try it without an API key

`dev/simulated_api.py` (in the source tree, not the installed package) runs the real CLI with a
simulated model API standing in for Anthropic. It answers the architect's planning call with a
two-phase plan and plays each builder turn as tool calls, so you can watch a whole session with
no key, no network and no spend. The scenario builds a small temperature-conversion module in
four turns, and its third turn gets the Kelvin offset wrong on purpose so you can see the tests
fail and reject it.

```bash
git clone https://github.com/christiano-developer/aimandshoot.git
cd aimandshoot
python3 -m venv .venv && source .venv/bin/activate
pip install -e .                       # or install a built wheel
SIM="$PWD/dev/simulated_api.py"

mkdir /tmp/aas-demo && cd /tmp/aas-demo
echo 'test_command: "python -m unittest discover -s tests -t ."' > config.yaml

python "$SIM" init --goal "Build a temperature conversion module"   # answer y
python "$SIM" start --auto  # turns 1-2 approve themselves; turn 3 fails its tests:
                            # press r, type a reason, Enter. The retry passes and
                            # turn 4 finishes the plan. q quits.
python "$SIM" status        # 4/4 tasks, phase by phase
python "$SIM" history       # one record per turn
python "$SIM" cost          # per-call token and cost breakdown
python -m unittest discover -s tests -t .   # the code it wrote passes 6 tests
```

Drop `--auto` to approve every turn yourself. Costs shown during the demo are computed from
made-up token counts at real prices; nothing is charged. The `config.yaml` line is there because
the bundled default test command is pytest, which a fresh environment may not have.

`PROVIDER=mock` also works without a key, but that scripted mock only covers builder turns: it
gives `init` no plan, so it is mainly useful inside the test suite.

## Providers

| `PROVIDER` | Auth | Notes |
|---|---|---|
| `anthropic` | `ANTHROPIC_API_KEY` | Defaults: `claude-opus-4-6` architect, `claude-sonnet-4-6` builder. Prompt caching on. |
| `vertex` | Google ADC (`gcloud auth application-default login`) | Claude on Vertex AI. Needs `VERTEX_PROJECT_ID`, `VERTEX_REGION` and the `[vertex]` extra. |
| `google` | `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) | Defaults: `gemini-3.1-pro-preview` architect, `gemini-3.5-flash` builder. Needs the `[gemini]` extra. |
| `vertex-gemini` | Google ADC | Gemini on Vertex AI. Needs the `[gemini]` extra. |
| `mock` | none | Scripted builder turns for tests (`MOCK_MODE=realistic` or `dumb`). |

Credentials are read from, in order: real environment variables, `<project>/.env.aas`,
`<project>/.env` (legacy), then `~/.config/aimandshoot/.env` (legacy). See
[`.env.aas.example`](https://github.com/christiano-developer/aimandshoot/blob/main/.env.aas.example).

## Commands

```bash
aimandshoot                          # interactive wizard
aimandshoot configure                # provider, key and models for this project
aimandshoot init --goal "..." [--stack "Python/FastAPI/pytest"] [--sandbox]
aimandshoot start [--auto] [--sandbox]
aimandshoot resume [--auto] [--sandbox]
aimandshoot pause
aimandshoot replan                   # ask the architect to replan
aimandshoot status                   # turn, cost, plan progress
aimandshoot history                  # completed turns
aimandshoot cost                     # cost by model and by call
aimandshoot audit [--turn N] [--event TYPE] [--file PATH] [--limit N]
aimandshoot rollback [--to N]        # undo the last turn, or back to turn N
```

`--project/-p DIR` runs any command against another directory. `--sandbox` is dry-run mode: file
writes and shell commands are reported, not performed.

## The terminal UI

The screen is three horizontal bands: status and settings at the top, the transcript, then the
plan. While a turn waits for you:

| Key | Action |
|---|---|
| `a` | Approve |
| `A` | Approve and attach a note that steers the next turn |
| `r` | Reject (a reason is required; it is sent to the builder) |
| `d` / `t` | View this turn's diffs / test output |
| `e` | Open the changed files in `$EDITOR` |
| `p` | Pause |
| `o` | Ask the architect to replan (a reason is required) |
| `c` | Settings screen: every value the session reads, applied from the next turn |
| `P` | Show or hide the plan band |
| `/` | Open the prompt box for a command or a one-turn steering note |
| `?` | Help |

Slash commands:

| Command | What it does |
|---|---|
| `/do <task>` | Queue a task for the next turn (also continues a finished run) |
| `/constraint <rule>` | Add a standing rule for every turn; bare `/constraint` lists them |
| `/plan <note>` | Send a planning note to the architect |
| `/skip` | Skip the current task |
| `/rollback` | Roll back the last turn |
| `/pause` | Pause |
| `/settings` | Open the settings screen |
| `/model architect\|builder <id>` | Switch a model |
| `/effort low\|medium\|high` | Output budget; `high` adds extended thinking |
| `/auto on\|off` | Auto-approve turns whose tests pass |
| `/context <0-5>` | How many recent turn records go with each prompt |
| `/help` | List commands |

Drag to select transcript text and press ctrl+c to copy it.

## Configuration

Settings come from `config.yaml` in the project (written by the wizard and the settings screen),
falling back to the [bundled defaults](https://github.com/christiano-developer/aimandshoot/blob/main/src/aimandshoot/config.yaml). Command-line flags override
both. The main keys:

```yaml
architect_model: claude-opus-4-6     # swapped for Gemini defaults when PROVIDER=google
builder_model: claude-sonnet-5-5
budget_limit: 10.00                  # USD, hard stop
alert_threshold: 7.00
approval_mode: manual                # manual | auto
effort: medium                       # low | medium | high
context_depth: 1
test_command: "python -m pytest tests/ -x -q"
test_required: false                 # true = a failing test retries the turn without asking
max_retries: 3                       # then the architect replans
whitelist: []                        # empty = writes allowed anywhere in the project
max_file_bytes: 1000000
# bash_allow: [...]                  # shell allowlist; [] = no shell at all
bash_sandbox: auto                   # auto | require | off  (kernel confinement)
bash_network: false
```

## Safety

- Writes go through a whitelist and size check. `.env*`, `*.pem`, `*.key`, `id_rsa` and similar
  are never written or read, and nothing outside the project root is touched.
- `plans/`, `.aimandshoot/` and the agent's own logs are read-only to the model.
- `run_bash` is deny-by-default: every segment of a command (split on `;`, `&&`, `||`, `|`) must
  match `bash_allow`, and command substitution and backgrounding are refused. Path arguments get
  the same checks as the file tools.
- On macOS every allowed command also runs under seatbelt: no network, no writes outside the
  project or into the plan store, no reads of `~/.ssh`, `~/.aws`, `~/.gnupg`, keychains or secret
  files. Linux has no confinement backend yet; `bash_sandbox: require` refuses to run there.
- Approval gates the turn, not each tool call inside it. The allowlist and confinement are what
  bound a turn while it runs.

## Development

```bash
git clone https://github.com/christiano-developer/aimandshoot.git
cd aimandshoot
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"            # the src/ layout needs an install to import

python -m pytest tests/ -q         # ~490 tests, no network or keys needed
python -m pytest tests/test_simulated_session.py -q   # the demo session, headless
```

Tests that call the real Anthropic API are skipped unless `ANTHROPIC_API_KEY` is set, and the
confinement tests are skipped where there is no backend (Linux).

Build and check the distributions the way CI does:

```bash
pip install build twine
python -m build                    # dist/aimandshoot-0.1.0.tar.gz and .whl
twine check --strict dist/*
```

Runtime logs go to `~/.config/aimandshoot/logs/aimandshoot.log`. See
[CONTRIBUTING.md](https://github.com/christiano-developer/aimandshoot/blob/main/CONTRIBUTING.md) and [CLAUDE.md](https://github.com/christiano-developer/aimandshoot/blob/main/CLAUDE.md) for the architecture and the
invariants that must not regress.

## Project layout

```
src/aimandshoot/
├── cli.py              # commands and the setup wizard
├── config.yaml         # bundled defaults
├── engine/             # orchestrator (the turn loop), test runner, dry-run
├── providers/          # router (Anthropic, Vertex, Gemini, mock), scripted mock
├── prompts/            # prompt assembly and response parsing
├── state/              # plan store, snapshots and rollback, audit and cost
├── tools/              # file tools, shell policy, macOS confinement
└── ui/                 # Textual UI, dashboard adapter, approval gate
tests/                  # the test suite
dev/simulated_api.py    # simulated model API for demos
docs/roadmap.md
```

Inside the project it works on, aimandshoot keeps its state in `plans/` (master plan, current task,
phase task lists, constraints), `outcomes/` (one record per turn and the rollback snapshots) and
`.aimandshoot/` (`session.json` and `audit.jsonl`), and writes `AGENTS.md` and `AI_LOG.md` as
human-readable logs.

## Known limitations

- No Windows support (the plain-terminal key reader uses `termios`).
- Shell confinement exists only on macOS. On Linux, commands are bounded by the allowlist alone.
- Prompt caching is Anthropic-only; Gemini relies on its implicit cache.
- `.gitignore` matching uses `fnmatch`, so negation and nested `.gitignore` files are not
  understood.
- `engine/workers.py` (parallel builders) exists but is not wired in.

## License

[MIT](https://github.com/christiano-developer/aimandshoot/blob/main/LICENSE)
