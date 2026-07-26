"""
tools/schemas.py — Provider-neutral tool declarations for the builder.

These describe the five builder tools in the JSON-schema shape the Anthropic
API accepts natively ({name, description, input_schema}). The router converts
them to Gemini FunctionDeclarations at call time. The orchestrator dispatches
the resulting tool calls to the implementations in this package.

Keep descriptions short and imperative — they are sent with every builder
call and count against the input-token budget.
"""

from __future__ import annotations

BUILDER_TOOL_SCHEMAS: list[dict] = [
    {
        "name": "read_file",
        "description": (
            "Read a file's current contents. ALWAYS read a file before "
            "editing it with str_replace."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "File path relative to the project root.",
                },
            },
            "required": ["path"],
        },
    },
    {
        "name": "list_files",
        "description": "List the project's files and directories as a tree.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": (
                        "Directory to list, relative to the project root. "
                        "Omit for the whole project."
                    ),
                },
            },
            "required": [],
        },
    },
    {
        "name": "write_file",
        "description": (
            "Create a new file, or fully overwrite an existing one, with the "
            "given content."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "File path relative to the project root.",
                },
                "content": {
                    "type": "string",
                    "description": "The complete file content.",
                },
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "str_replace",
        "description": (
            "Replace text in an existing file. old_str must be copied "
            "verbatim from the current file content and must appear exactly "
            "once — read the file first."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "File path relative to the project root.",
                },
                "old_str": {
                    "type": "string",
                    "description": (
                        "Exact text to replace — must occur exactly once in "
                        "the file."
                    ),
                },
                "new_str": {
                    "type": "string",
                    "description": "The replacement text.",
                },
            },
            "required": ["path", "old_str", "new_str"],
        },
    },
    {
        "name": "run_bash",
        "description": (
            "Run a shell command in the project root (tests, build steps). "
            "DENY BY DEFAULT: only commands on the project's allowlist run — "
            "everything else is refused, and the refusal names what is "
            "allowed. Command chaining (&&, ;, |), $(...), backticks and "
            "trailing & are refused outright, so send one plain command per "
            "call. Commands may not touch secrets, the plans/ directory, or "
            "anything outside the project root."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "The shell command to execute.",
                },
            },
            "required": ["command"],
        },
    },
]


def builder_tool_schemas(bash_allow: list[str] | None = None) -> list[dict]:
    """Return the tool declarations with the session's shell policy inlined.

    The allowlist belongs in the description, not only in the refusal: a model
    that discovers the policy by being refused has already spent a tool call
    and, in the worst case, a retry. Telling it up front costs a few dozen
    tokens per turn.
    """
    from .run_bash import DEFAULT_BASH_ALLOW

    allow = DEFAULT_BASH_ALLOW if bash_allow is None else bash_allow
    schemas = [dict(s) for s in BUILDER_TOOL_SCHEMAS]
    for schema in schemas:
        if schema["name"] != "run_bash":
            continue
        if allow:
            schema["description"] += " Allowed: " + ", ".join(sorted(allow)) + "."
        else:
            schema["description"] = (
                "UNAVAILABLE — shell commands are disabled for this project. "
                "Do not call this tool."
            )
    return schemas
