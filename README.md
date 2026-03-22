# aimandshoot

Structured episodic agent — Opus plans, Sonnet executes.

Per-turn prompt distillation keeps every prompt under 6K tokens regardless of project size.

## Install

```bash
pip install aimandshoot
# or with Vertex AI support:
pip install "aimandshoot[vertex]"
```

## Usage

```bash
# Initialise a new project
aimandshoot init --goal "Build a FastAPI todo app"

# Run the agent (full-screen TUI)
aimandshoot start

# Other commands
aimandshoot status
aimandshoot rollback [--to N]
aimandshoot cost
aimandshoot audit
```

## Configuration

Copy `.env.example` to `.env` and set your provider:

```env
PROVIDER=anthropic
ANTHROPIC_API_KEY=sk-ant-...
```

Or for Vertex AI:

```env
PROVIDER=vertex
VERTEX_PROJECT_ID=your-gcp-project-id
```
