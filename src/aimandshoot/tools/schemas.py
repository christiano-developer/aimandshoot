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
            "Destructive commands are blocked."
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
