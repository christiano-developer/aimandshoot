# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- MIT license, contribution guide, CI workflow, and full package metadata (open-source readiness pass).

### Changed
- pipx (or `uv tool`) documented as the recommended install path for end users; plain `pip` relegated
  to development setups.

## [0.1.0] — 2026-05

Initial development version.

### Added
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
