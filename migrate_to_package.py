#!/usr/bin/env python3
"""
migrate_to_package.py

Run this ONCE from the original aimandshoot project root (where all .py files
currently live at the top level). It restructures the codebase into a proper
installable package without losing any code.

Usage:
    python migrate_to_package.py

What it does:
    1. Creates aimandshoot/ package directory
    2. Moves all module .py files into it
    3. Rewrites all internal imports to relative form
    4. Moves tools/ into aimandshoot/tools/
    5. Copies config.yaml into the package as package data
"""

import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).parent
PKG = ROOT / "aimandshoot"

INTERNAL_MODULES = {
    "assembler", "approvals", "audit", "cli", "dashboard",
    "mock_runner", "orchestrator", "parser", "plan_store", "router",
    "sandbox", "snapshots", "tests_runner", "tui", "workers",
}

ROOT_MODULES = [
    "assembler.py", "approvals.py", "audit.py", "cli.py", "dashboard.py",
    "mock_runner.py", "orchestrator.py", "parser.py", "plan_store.py",
    "router.py", "sandbox.py", "snapshots.py", "tests_runner.py",
    "tui.py", "workers.py",
]

TOOLS_MODULES = [
    "base.py", "read_file.py", "write_file.py",
    "str_replace.py", "run_bash.py", "list_files.py",
]


def fix_imports(text: str, in_tools: bool = False) -> str:
    """Rewrite bare internal imports to relative form."""
    lines = []
    for line in text.splitlines():
        # Top-level: "from X import ..." → "from .X import ..."
        m = re.match(r'^from (\w+) import', line)
        if m and m.group(1) in INTERNAL_MODULES:
            line = "from ." + line[5:]

        # tools package references in root modules
        if not in_tools:
            line = re.sub(r'^from tools\.(\w+) import', r'from .tools.\1 import', line)

        # Inside tools/: "from tools.base import" → "from .base import"
        if in_tools:
            line = re.sub(r'^from tools\.(\w+) import', r'from .\1 import', line)
            line = re.sub(r'^from \.tools\.(\w+) import', r'from .\1 import', line)

        # Inline (inside-function) imports
        line = re.sub(
            r'(\s+)from (' + '|'.join(INTERNAL_MODULES) + r') import',
            lambda mo: mo.group(1) + 'from .' + mo.group(2) + ' import',
            line,
        )
        if not in_tools:
            line = re.sub(r'(\s+)from tools\.(\w+) import', r'\1from .tools.\2 import', line)

        lines.append(line)
    return "\n".join(lines)


def main():
    if PKG.exists():
        ans = input(f"{PKG} already exists. Overwrite? [y/N] ").strip().lower()
        if ans != "y":
            print("Aborted.")
            sys.exit(0)
        shutil.rmtree(PKG)

    PKG.mkdir()
    (PKG / "tools").mkdir()

    # __init__.py
    (PKG / "__init__.py").write_text(
        '"""aimandshoot — Structured episodic agent. Opus plans. Sonnet executes."""\n'
        '__version__ = "0.1.0"\n'
    )
    (PKG / "tools" / "__init__.py").touch()

    # Move root modules
    for fname in ROOT_MODULES:
        src = ROOT / fname
        if not src.exists():
            print(f"  SKIP {fname} (not found)")
            continue
        text = fix_imports(src.read_text())
        (PKG / fname).write_text(text)
        print(f"  -> aimandshoot/{fname}")

    # Move tools
    tools_src = ROOT / "tools"
    for fname in TOOLS_MODULES:
        src = tools_src / fname
        if not src.exists():
            print(f"  SKIP tools/{fname} (not found)")
            continue
        text = fix_imports(src.read_text(), in_tools=True)
        (PKG / "tools" / fname).write_text(text)
        print(f"  -> aimandshoot/tools/{fname}")

    # Copy config.yaml as package data
    cfg = ROOT / "config.yaml"
    if cfg.exists():
        shutil.copy(cfg, PKG / "config.yaml")
        print("  -> aimandshoot/config.yaml")

    print("\nDone. Now update pyproject.toml and run: pip install -e .")


if __name__ == "__main__":
    main()
