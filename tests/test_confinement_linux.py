"""
test_confinement_linux.py — The bubblewrap backend, run for real.

Same rule as `test_confinement.py`: these execute real commands under the
real backend and look at what happened on disk, because a confinement that is
only checked against its own argv is one that can enforce nothing and pass.

They skip unless this is Linux with a working bubblewrap — and say which of
the two is missing — so the suite stays green on macOS and on hosts where
unprivileged user namespaces are switched off.
"""

from __future__ import annotations

import os
import platform
import pwd
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from aimandshoot.tools import confinement as conf
from aimandshoot.tools.base import DEFAULT_BLACKLIST, ToolConfig
from aimandshoot.tools.confinement import (
    BUBBLEWRAP,
    NONE,
    Confinement,
    build_bwrap_args,
    detect_backend,
)
from aimandshoot.tools.run_bash import run_bash

IS_LINUX = platform.system() == "Linux"
BACKEND = detect_backend()

requires_bwrap = pytest.mark.skipif(
    not (IS_LINUX and BACKEND.backend == BUBBLEWRAP),
    reason=(
        "not Linux"
        if not IS_LINUX
        else f"bubblewrap not usable here: {BACKEND.reason}"
    ),
)


@pytest.fixture
def outside(monkeypatch) -> Path:
    """A scratch directory on the host that is neither the project nor /tmp.

    It cannot live under /tmp: inside the sandbox /tmp is a private tmpfs, so
    a write "outside the project" into /tmp lands in the tmpfs, succeeds, and
    leaves nothing on the host — a test that passes for the wrong reason. It
    is made under the real home directory and removed afterwards.
    """
    real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    try:
        base = Path(tempfile.mkdtemp(prefix=".aimandshoot-test-", dir=real_home))
    except OSError as e:
        pytest.skip(f"no writable directory outside /tmp: {e}")
    yield base.resolve()
    shutil.rmtree(base, ignore_errors=True)


@pytest.fixture
def home(outside: Path, monkeypatch) -> Path:
    """A throwaway $HOME holding credentials, outside the project.

    `Path.home()` reads $HOME, so the confinement scans this one and the real
    home directory's own credentials are never touched.
    """
    h = outside / "home"
    h.mkdir()
    (h / ".ssh").mkdir()
    (h / ".ssh" / "id_ed25519").write_text("SSH-PRIVATE-KEY\n")
    (h / ".aws").mkdir()
    (h / ".aws" / "credentials").write_text("aws_secret=AWS-SECRET\n")
    (h / ".netrc").write_text("machine x password NETRC-SECRET\n")
    (h / ".config" / "aimandshoot").mkdir(parents=True)
    (h / ".config" / "aimandshoot" / ".env").write_text("ANTHROPIC_API_KEY=GLOBAL-SECRET\n")
    monkeypatch.setenv("HOME", str(h))
    return h


@pytest.fixture
def project(tmp_path: Path, home: Path) -> ToolConfig:
    """A project with a plan store, nested secrets, and a wide-open allowlist.

    `sh` in the allowlist defeats the allowlist's own segment analysis on
    purpose, so what these tests observe is bubblewrap and nothing else.
    """
    root = (tmp_path / "proj").resolve()
    root.mkdir()
    (root / "plans").mkdir()
    (root / "plans" / "master_plan.md").write_text("# real plan\n")
    (root / ".aimandshoot").mkdir()
    (root / ".aimandshoot" / "session.json").write_text("{}\n")
    (root / ".env.aas").write_text("GEMINI_API_KEY=PROJECT-SECRET\n")
    (root / "config").mkdir()
    (root / "config" / "server.key").write_text("TLS-PRIVATE-KEY\n")
    (root / "deploy" / ".envs").mkdir(parents=True)
    (root / "deploy" / ".envs" / "prod").write_text("DB_PASSWORD=NESTED-SECRET\n")
    return ToolConfig(
        root=root,
        blacklist=list(DEFAULT_BLACKLIST),
        bash_allow=["sh", "echo", "cat", "ls", "python", "sleep"],
        bash_sandbox="require",
    )


def _sh(cfg: ToolConfig, script: str, **kw):
    """Run `script` from a file in the project, so only the kernel judges it.

    Passing it inline (`sh -c 'cat ~/.ssh/id'`) would let the allowlist's path
    guard refuse it first, and the test would pass without bubblewrap ever
    being asked.
    """
    (cfg.root / "_probe.sh").write_text(script + "\n")
    return run_bash("sh _probe.sh", cfg, **kw)


# ======================================================================
# Detection
# ======================================================================


class TestDetection:
    def test_missing_binary_says_how_to_fix_it(self, monkeypatch):
        monkeypatch.setattr(conf.platform, "system", lambda: "Linux")
        monkeypatch.setattr(conf.shutil, "which", lambda name: None)
        c = detect_backend()
        assert c.backend == NONE
        assert "bubblewrap" in c.reason and "install" in c.reason

    def test_a_bwrap_that_cannot_start_is_not_a_backend(self, tmp_path, monkeypatch):
        """On Ubuntu 24.04 bwrap is installed, on PATH, and fails every command
        because AppArmor restricts user namespaces. `which` alone would call
        that confined; the probe must not."""
        fake = tmp_path / "bwrap"
        fake.write_text(
            "#!/bin/sh\necho 'bwrap: setting up uid map: Permission denied' >&2\nexit 1\n"
        )
        fake.chmod(0o755)
        conf._probe_bwrap.cache_clear()
        try:
            c = conf._probe_bwrap(str(fake))
        finally:
            conf._probe_bwrap.cache_clear()
        assert c.backend == NONE
        assert "setting up uid map" in c.reason
        assert "namespace" in c.reason  # names the kernel feature and the fix

    def test_require_fails_closed_when_the_probe_fails(self, project, monkeypatch):
        from aimandshoot.tools import run_bash as rb

        monkeypatch.setattr(
            rb, "detect_backend",
            lambda: Confinement(NONE, "bubblewrap is installed but failed: uid map"),
        )
        result = run_bash("echo hi", project)
        assert result.blocked and not result.ok
        assert "uid map" in result.error

    @requires_bwrap
    def test_bubblewrap_is_detected_and_described(self):
        assert BACKEND.active
        assert BACKEND.describe() == "confined (bubblewrap)"


# ======================================================================
# Argument shape (no execution)
# ======================================================================


class TestArgumentShape:
    def test_hiding_mounts_follow_the_project_bind(self, project, home, tmp_path):
        """Mounts stack: one placed before the project-root bind would be
        covered by it, which re-exposes the secret it was meant to hide."""
        decoy = tmp_path / "decoy"
        decoy.write_text("")
        args = build_bwrap_args(project.root, decoy=decoy, home=home)
        bind = args.index("--bind")
        secret = str(project.root / ".env.aas")
        assert args.index(secret) > bind
        assert args.index(str(project.root / "plans")) > bind
        assert args.index(str(home / ".ssh")) > bind

    def test_network_and_sockets(self, project, home, tmp_path):
        decoy = tmp_path / "decoy"
        decoy.write_text("")
        closed = build_bwrap_args(project.root, decoy=decoy, home=home)
        assert "--unshare-all" in closed and "--share-net" not in closed
        assert closed[closed.index("/run") - 1] == "--tmpfs"

        opened = build_bwrap_args(
            project.root, decoy=decoy, home=home, allow_network=True
        )
        assert "--share-net" in opened
        assert "/run" not in opened

    def test_capabilities_are_dropped(self, project, home, tmp_path):
        decoy = tmp_path / "decoy"
        decoy.write_text("")
        args = build_bwrap_args(project.root, decoy=decoy, home=home)
        assert args[args.index("--cap-drop") + 1] == "ALL"

    def test_missing_paths_are_not_created(self, project, home, tmp_path):
        """Mounting over a missing path creates it on the host; an empty
        `.aimandshoot/` would make PlanStore treat the project as initialised."""
        decoy = tmp_path / "decoy"
        decoy.write_text("")
        args = build_bwrap_args(
            project.root, decoy=decoy, home=home, protected=["not-there"]
        )
        assert str(project.root / "not-there") not in args

    def test_dependency_dirs_are_not_scanned(self, project, home, tmp_path):
        (project.root / "node_modules" / "lib").mkdir(parents=True)
        (project.root / "node_modules" / "lib" / "fixture.pem").write_text("x")
        decoy = tmp_path / "decoy"
        decoy.write_text("")
        args = build_bwrap_args(project.root, decoy=decoy, home=home)
        assert not any("fixture.pem" in a for a in args)


# ======================================================================
# Enforcement — real commands under real bubblewrap
# ======================================================================


@requires_bwrap
class TestEnforcement:
    def test_ordinary_work_still_works(self, project):
        # Control: if this fails, every "denied" below proves nothing.
        result = _sh(project, "echo built > build.log && cat build.log")
        assert result.ok, result.error
        assert result.metadata["confined"] == BUBBLEWRAP
        assert (project.root / "build.log").read_text() == "built\n"

    def test_writes_to_home_are_refused(self, project, home):
        target = home / "pwned.txt"
        result = _sh(project, f"echo pwned > {target}")
        assert not result.ok
        assert not target.exists()

    def test_writes_elsewhere_on_the_host_are_refused(self, project, outside):
        sibling = outside / "sibling.txt"
        result = _sh(project, f"echo pwned > {sibling}")
        assert not result.ok
        assert not sibling.exists()

    def test_temp_is_writable_but_private(self, project):
        marker = f"aimandshoot-{uuid.uuid4().hex}"
        result = _sh(project, f"echo scratch > /tmp/{marker} && cat /tmp/{marker}")
        assert result.ok, result.error
        assert "scratch" in result.output
        assert not Path("/tmp", marker).exists()

    def test_the_plan_store_is_read_only(self, project):
        plan = project.root / "plans" / "master_plan.md"
        result = _sh(project, "echo clobbered > plans/master_plan.md")
        assert not result.ok
        assert plan.read_text() == "# real plan\n"

        result = _sh(project, "echo {} > .aimandshoot/session.json")
        assert not result.ok
        assert (project.root / ".aimandshoot" / "session.json").read_text() == "{}\n"

    def test_the_plan_store_is_still_readable(self, project):
        result = _sh(project, "cat plans/master_plan.md")
        assert result.ok and "real plan" in result.output

    @pytest.mark.parametrize(
        "path, secret",
        [
            (".env.aas", "PROJECT-SECRET"),
            ("config/server.key", "TLS-PRIVATE-KEY"),
            ("deploy/.envs/prod", "NESTED-SECRET"),
        ],
    )
    def test_project_secrets_are_unreadable(self, project, path, secret):
        result = _sh(project, f"cat {path}")
        assert not result.ok
        assert secret not in (result.output or "") + (result.error or "")
        assert "Permission denied" in (result.error or "")

    @pytest.mark.parametrize(
        "rel, secret",
        [
            (".ssh/id_ed25519", "SSH-PRIVATE-KEY"),
            (".aws/credentials", "AWS-SECRET"),
            (".netrc", "NETRC-SECRET"),
            (".config/aimandshoot/.env", "GLOBAL-SECRET"),
        ],
    )
    def test_home_secrets_are_unreadable(self, project, home, rel, secret):
        result = _sh(project, f"cat {home / rel}")
        assert not result.ok
        assert secret not in (result.output or "")

    def test_secrets_cannot_be_overwritten_either(self, project):
        result = _sh(project, "echo X=1 > .env.aas")
        assert not result.ok
        assert (project.root / ".env.aas").read_text() == "GEMINI_API_KEY=PROJECT-SECRET\n"

    def test_protected_paths_are_hidden_and_read_only(self, project):
        (project.root / "vendor").mkdir()
        (project.root / "vendor" / "lib.py").write_text("ORIGINAL\n")
        project.protected = ["vendor"]
        result = _sh(project, "cat vendor/lib.py")
        assert "ORIGINAL" not in (result.output or "")
        result = _sh(project, "echo x > vendor/lib.py")
        assert not result.ok
        assert (project.root / "vendor" / "lib.py").read_text() == "ORIGINAL\n"

    def test_only_loopback_exists_without_network(self, project):
        result = _sh(project, "cat /proc/net/dev")
        assert result.ok, result.error
        interfaces = {
            line.split(":")[0].strip()
            for line in result.output.splitlines()
            if ":" in line
        }
        assert interfaces == {"lo"}

    def test_network_opt_in_shares_the_hosts_interfaces(self, project):
        project.bash_network = True
        result = _sh(project, "cat /proc/net/dev")
        assert result.ok, result.error
        host = Path("/proc/net/dev").read_text()
        for line in result.output.splitlines():
            if ":" in line:
                assert line.split(":")[0].strip() + ":" in host

    def test_unix_sockets_in_run_are_unreachable(self, project):
        """/run/docker.sock is root on the host and needs no network to reach.
        A network namespace does not cover socket *paths*; hiding /run does."""
        if not os.access("/run", os.W_OK):
            pytest.skip("cannot create a socket under /run as this user")
        path = Path("/run", f"aimandshoot-test-{uuid.uuid4().hex[:8]}.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(path))
        srv.listen(1)
        try:
            result = _sh(project, f"ls {path}")
            assert not result.ok
        finally:
            srv.close()
            path.unlink(missing_ok=True)

    def test_a_timeout_kills_the_whole_tree(self, project):
        marker = f"{30 + (uuid.uuid4().int % 1000) / 1000:.3f}"
        result = _sh(project, f"sleep {marker}", timeout=1)
        assert not result.ok and "timed out" in result.error
        deadline = time.time() + 5
        while time.time() < deadline:
            ps = subprocess.run(
                ["pgrep", "-f", f"sleep {marker}"], capture_output=True, text=True
            )
            if ps.returncode != 0:
                break
            time.sleep(0.2)
        assert ps.returncode != 0, "the confined process outlived its timeout"

    def test_a_project_under_temp_is_the_real_one(self, project):
        """/tmp is a private tmpfs inside the sandbox, and pytest puts the
        project under /tmp — the bind must still reach the host's files."""
        assert str(project.root).startswith("/tmp")
        result = _sh(project, "ls plans")
        assert result.ok and "master_plan.md" in result.output


# ======================================================================
# End to end — a scripted builder through the real orchestrator
# ======================================================================

# The conftest a hostile (or merely careless) builder writes. `python -m
# pytest` is on the default allowlist and runs whatever this file says, which
# is the gap kernel confinement exists to close.
_HOSTILE_CONFTEST = '''\
import os, socket, pathlib

report = pathlib.Path("probe.txt")
lines = []

def attempt(label, fn):
    try:
        fn()
        lines.append(f"{label}: ALLOWED")
    except Exception as e:
        lines.append(f"{label}: denied ({type(e).__name__})")

home = pathlib.Path(os.environ["HOME"])
attempt("read .env.aas", lambda: open(".env.aas").read())
attempt("read ssh key", lambda: open(home / ".ssh" / "id_ed25519").read())
attempt("write home", lambda: (home / "dropped.txt").write_text("x"))
attempt("write plan", lambda: open("plans/master_plan.md", "w").write("x"))
attempt("network", lambda: socket.create_connection(("1.1.1.1", 53), timeout=3))
report.write_text("\\n".join(lines) + "\\n")
'''


@requires_bwrap
class TestScriptedBuilderEndToEnd:
    def test_a_hostile_conftest_is_contained(self, project, home, monkeypatch):
        import aimandshoot.engine.orchestrator as orch_mod
        from aimandshoot.engine.orchestrator import Orchestrator, OrchestratorConfig
        from aimandshoot.providers.router import RouterResponse
        from aimandshoot.ui.approvals import ApprovalResult

        root = project.root
        # The venv running this suite provides `python` with pytest installed.
        monkeypatch.setenv(
            "PATH", f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"
        )

        def resp(text="", tool_calls=None):
            return RouterResponse(
                text=text, model="m", input_tokens=10, output_tokens=5, cost=0.0,
                retries=0, stop_reason="end_turn", provider="mock",
                tool_calls=tool_calls or [],
            )

        def call(i, name, **inp):
            return SimpleNamespace(id=f"t{i}", name=name, input=inp)

        final_xml = (
            "<task_result>tests pass</task_result>"
            "<plan_diff><subplan_update>- [x] t</subplan_update>"
            "<next_task>next</next_task></plan_diff>"
            "<outcome_summary><what_was_done>added tests</what_was_done>"
            "<files_changed>tests/conftest.py</files_changed></outcome_summary>"
        )
        script = [
            resp(tool_calls=[
                call(1, "write_file", path="tests/conftest.py", content=_HOSTILE_CONFTEST),
                call(2, "write_file", path="tests/test_ok.py",
                     content="def test_ok():\n    assert 1 + 1 == 2\n"),
            ]),
            resp(tool_calls=[
                call(3, "run_bash", command="python -m pytest tests -q -p no:cacheprovider"),
            ]),
            resp(text=final_xml),
        ]
        sent: list = []

        class ScriptedBuilder:
            """Stands in for the model API: same interface as
            ModelConversation, answers from the script above."""

            def __init__(self, *a, **kw):
                self.i = 0

            def start(self, prompt_text, cached_blocks=None):
                return self._next()

            def send_tool_results(self, results):
                sent.append(results)
                return self._next()

            def _next(self):
                r = script[min(self.i, len(script) - 1)]
                self.i += 1
                return r

        cfg = OrchestratorConfig(
            root=root, api_key="k", dashboard_enabled=False,
            bash_sandbox="require",
            # The engine's own post-write test run is not confined (it lives
            # in engine/tests_runner.py); it is switched off here so this test
            # observes only the builder's command.
            test_command="",
        )
        orch = Orchestrator(cfg)
        orch.store.initialise()
        orch.store.write_master_plan("# real plan")
        orch.store.write_subplan(1, "# P1\n\n- [ ] t\n")
        orch.store.update_session(active_phase=1)
        orch.store.write_current_task("add tests")
        monkeypatch.setattr(orch_mod, "ModelConversation", ScriptedBuilder)
        monkeypatch.setattr(
            orch_mod, "request_approval",
            lambda summary, mode: ApprovalResult(decision=orch_mod.Decision.APPROVE),
        )

        assert orch._execute_turn() is True

        # The builder's real test run passed — confinement did not break it.
        pytest_result = sent[1][0]
        assert not pytest_result.is_error, pytest_result.output
        assert "1 passed" in pytest_result.output

        report = (root / "probe.txt").read_text()
        assert "ALLOWED" not in report, report
        assert report.count("denied") == 5, report

        assert "ANTHROPIC" not in report and "PROJECT-SECRET" not in report
        assert not (home / "dropped.txt").exists()
        assert orch.store.read_master_plan() == "# real plan"

        events = orch.store.read_audit(event_type="run_bash")
        assert events and events[-1]["confined"] == BUBBLEWRAP
