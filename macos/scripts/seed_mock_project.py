"""Seed a throwaway aimandshoot project the mock provider can run (CI and demos).

    python macos/scripts/seed_mock_project.py /tmp/demo
    cd /tmp/demo && PROVIDER=mock MOCK_MODE=realistic MOCK_PROJECT_ROOT=/tmp/demo aimandshoot start --headless
"""

import sys
from pathlib import Path

from aimandshoot.state.plan_store import PlanStore

root = Path(sys.argv[1]).resolve()
root.mkdir(parents=True, exist_ok=True)
store = PlanStore(root)
store.initialise()
store.write_master_plan("# Todo app\n\nA tiny todo app, built by the scripted mock provider.\n")
store.write_subplan(1, "# Phase 1: Core\n\n- [ ] create Todo model\n- [ ] implement storage\n")
store.update_session(active_phase=1, status="idle")
store.write_current_task("create Todo model")
print(f"seeded {root}")
