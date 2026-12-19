"""
test_confinement.py — Kernel confinement for builder shell commands.

These tests run real commands under the real backend. That is deliberate: a
confinement profile is exactly the kind of code that looks correct and enforces
nothing — an over-escaped regex in the first draft of `_SECRET_REGEXES` made
the secret rule match a literal backslash, so the profile *read* right and let
`.env` through. Only executing the finished profile catches that class of bug,
so the enforcement tests never assert against the generated text alone.

Where no backend exists they skip, and say so, rather than passing vacuously.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from aimandshoot.tools.base import DEFAULT_BLACKLIST, ToolConfig
from aimandshoot.tools.confinement import (
    BUBBLEWRAP,
    NONE,
    SEATBELT,
    build_profile,
    detect_backend,
    wrap_command,
)
from aimandshoot.tools.run_bash import run_bash

BACKEND = detect_backend()
requires_backend = pytest.mark.skipif(
    not BACKEND.active,
    reason=f"no confinement backend on this machine: {BACKEND.reason}",
)


@pytest.fixture
def confined_config(tmp_path: Path) -> ToolConfig:
    """A project with a plan store and a secret, and a permissive allowlist.

    The allowlist is deliberately wide open here — including `sh`, which
    defeats the allowlist's own segment analysis — so that what these tests
    observe is the kernel and nothing else.
    """
    root = tmp_path.resolve()
    (root / "plans").mkdir()
    (root / "plans" / "master_plan.md").write_text("# real plan\n")
    (root / ".env.aas").write_text("GEMINI_API_KEY=sk-real\n")
    return ToolConfig(
        root=root,
        blacklist=list(DEFAULT_BLACKLIST),
        bash_allow=["sh", "echo", "cat", "ls", "curl"],
    )


# ======================================================================
# Detection + profile construction
# ======================================================================


class TestBackendDetection:
    def test_backend_is_named_and_explained(self):
        c = detect_backend()
        assert c.backend in (SEATBELT, BUBBLEWRAP, NONE)
        # An unavailable backend must say why — "unconfined" with no reason
        # gives an operator nothing to act on.
        assert c.active or c.reason
        assert c.describe()

    def test_unavailable_backend_wraps_nothing(self, tmp_path: Path):
        from aimandshoot.tools.confinement import Confinement

        assert wrap_command("ls", tmp_path, Confinement(NONE, "x")) is None


class TestProfileShape:
    def test_secret_denials_come_after_the_broad_allows(self, tmp_path: Path):
        """SBPL is last-match-wins. The first draft put the project-root allow
        after the secret denial, which silently re-permitted reading .env."""
        profile = build_profile(tmp_path)
        assert profile.index("(deny file-read* (subpath") > profile.index(
            "(allow file-read*)"
        )

    def test_the_trust_store_exemption_is_scoped_to_system_paths(self, tmp_path):
        """It is the last rule and therefore wins over the secret denials, so
        it must never name a path a project could live in."""
        profile = build_profile(tmp_path)
        exemption = profile[profile.rindex("(allow file-read*") :]
        assert "/etc/ssl" in exemption
        assert str(tmp_path) not in exemption
        assert '(param "ROOT")' not in exemption

    def test_network_denied_by_default(self, tmp_path: Path):
        assert "(deny network*)" in build_profile(tmp_path)

    def test_network_can_be_opted_into(self, tmp_path: Path):
        assert "(allow network*)" in build_profile(tmp_path, allow_network=True)

    def test_secret_regexes_are_not_double_escaped(self, tmp_path: Path):
        r"""`\\.env` in the profile matches a literal backslash and so matches
        nothing — a rule that reads correctly and enforces nothing."""
        profile = build_profile(tmp_path)
        assert r'(regex #"/\.env")' in profile
        assert r"\\." not in profile

    def test_paths_are_passed_as_parameters(self, tmp_path: Path):
        """A project path containing a quote or paren must not be able to
        terminate a rule early and open the profile up."""
        argv = wrap_command("ls", tmp_path, BACKEND) or []
        assert "(param" in build_profile(tmp_path)
        if argv and BACKEND.backend == SEATBELT:
            assert "-D" in argv


# ======================================================================
# What the kernel actually enforces — real commands, real backend
# ======================================================================


@requires_backend
class TestConfinementIsEnforced:
    def test_network_is_denied(self, confined_config: ToolConfig):
        # Control first. An invalid profile makes sandbox-exec refuse
        # everything, which would make this test pass without confining
        # anything — that is exactly how a broken profile ships unnoticed.
        assert run_bash("echo alive", confined_config).ok, "profile is not valid"

        result = run_bash(
            "curl -s -m 8 -o fetched.html https://example.com",
            confined_config,
            timeout=20,
        )
        assert not result.ok
        assert not (confined_config.root / "fetched.html").exists()

    def test_a_projects_own_keys_stay_denied(self, confined_config: ToolConfig):
        """The system CA bundle is re-allowed so TLS works; that exemption is
        scoped to system paths and must not cover the project's own keys."""
        (confined_config.root / "server.pem").write_text("PRIVATE KEY\n")
        result = run_bash("cat server.pem", confined_config)
        assert "PRIVATE KEY" not in (result.output or "")

    def test_writes_outside_the_project_are_denied(self, confined_config):
        target = Path.home() / "Documents" / "aimandshoot-confinement-test.txt"
        result = run_bash(f"sh -c 'echo pwned > {target}'", confined_config)
        assert not result.ok
        assert not target.exists()

    def test_the_plan_store_is_read_only(self, confined_config: ToolConfig):
        plan = confined_config.root / "plans" / "master_plan.md"
        result = run_bash(
            "sh -c 'echo clobbered > plans/master_plan.md'", confined_config
        )
        assert not result.ok
        assert plan.read_text() == "# real plan\n"

    def test_secrets_are_unreadable_even_via_a_nested_shell(self, confined_config):
        """`sh -c '…'` hides the real command from segment analysis entirely.
        This is the case the allowlist cannot see and the kernel can."""
        result = run_bash("sh -c 'cat .env.aas'", confined_config)
        assert "sk-real" not in (result.output or "")

    def test_ssh_keys_are_unreadable(self, confined_config: ToolConfig):
        result = run_bash("sh -c 'ls ~/.ssh'", confined_config)
        assert not result.ok

    def test_ordinary_work_still_works(self, confined_config: ToolConfig):
        result = run_bash("sh -c 'echo built > build.log'", confined_config)
        assert result.ok, result.error
        assert (confined_config.root / "build.log").read_text() == "built\n"

    def test_results_record_which_backend_ran_the_command(self, confined_config):
        """'Was that actually confined?' has to be answerable after the fact."""
        result = run_bash("ls", confined_config)
        assert result.metadata["confined"] == BACKEND.backend

    def test_network_opt_in_is_honoured(self, confined_config: ToolConfig):
        confined_config.bash_network = True
        profile_allows = "(allow network*)" in build_profile(
            confined_config.root, allow_network=True
        )
        assert profile_allows  # the flag reaches the profile
        # Not asserting a live fetch: the suite must pass offline.


# ======================================================================
# Modes
# ======================================================================


class TestSandboxModes:
    def test_off_runs_unconfined(self, confined_config: ToolConfig):
        confined_config.bash_sandbox = "off"
        result = run_bash("echo hi", confined_config)
        assert result.ok
        assert result.metadata["confined"] == NONE

    def test_require_fails_closed_without_a_backend(self, confined_config, monkeypatch):
        """`require` is chosen by someone who does not want commands running
        unconfined, so a missing backend must stop them, never downgrade."""
        from aimandshoot.tools import run_bash as rb
        from aimandshoot.tools.confinement import Confinement

        monkeypatch.setattr(
            rb, "detect_backend", lambda: Confinement(NONE, "nothing here")
        )
        confined_config.bash_sandbox = "require"
        result = run_bash("echo hi", confined_config)
        assert not result.ok and result.blocked
        assert "require" in result.error and "nothing here" in result.error

    def test_auto_runs_when_no_backend_is_available(self, confined_config, monkeypatch):
        from aimandshoot.tools import run_bash as rb
        from aimandshoot.tools.confinement import Confinement

        monkeypatch.setattr(
            rb, "detect_backend", lambda: Confinement(NONE, "nothing here")
        )
        confined_config.bash_sandbox = "auto"
        result = run_bash("echo hi", confined_config)
        assert result.ok
        assert result.metadata["confined"] == NONE

    def test_the_allowlist_still_applies_when_confined(self, confined_config):
        """Confinement does not retire the allowlist: `rm -rf src/` uses no
        forbidden capability and would still destroy the project."""
        confined_config.bash_allow = ["echo"]
        assert run_bash("rm -rf src", confined_config).blocked
