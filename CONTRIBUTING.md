# Contributing to aimandshoot

Thanks for your interest in contributing!

## Development setup

```bash
git clone https://github.com/christiano-developer/aimandshoot.git
cd aimandshoot
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

## Running tests

```bash
# Full suite
python -m pytest tests/ -q

# One file / one test / by keyword
python -m pytest tests/test_plan_store.py -q
python -m pytest tests/test_router.py::test_call_model_retries -q
python -m pytest tests/ -k "assembler" -q
```

You can exercise the agent end-to-end without an API key using the mock provider:

```bash
PROVIDER=mock MOCK_MODE=realistic aimandshoot
```

## Style

- Match the existing code style (snake_case modules, docstrings on public entry points).
- `ruff` is available via the `dev` extra (`ruff check aimandshoot tests`), but formatting is not yet
  enforced in CI — don't reformat code unrelated to your change.
- Keep changes scoped; avoid drive-by refactors in the same PR.

## Pull requests

- Branch from `dev` and target `dev` (not `main`).
- Make sure `python -m pytest tests/ -q` passes locally.
- Describe *what* changed and *why*; link the issue if one exists.
- New tools must go through the safety guards in `aimandshoot/tools/base.py`
  (`whitelist_check()` for writes, `root_check()` for reads) — see the
  "Safety Invariants" section of `CLAUDE.md`. PRs that regress a safety
  invariant will not be merged.

## Reporting bugs

Open an issue at <https://github.com/christiano-developer/aimandshoot/issues> with:
the command you ran, expected vs. actual behaviour, and the tail of
`~/.config/aimandshoot/logs/aimandshoot.log` if the agent crashed.
