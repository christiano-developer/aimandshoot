"""
tools/confinement.py — Kernel-enforced confinement for builder shell commands.

**Why this exists.** `run_bash`'s allowlist bounds *which commands* run. It
cannot bound *what a command does*: `npm test` runs whatever `package.json`
says, `make` whatever the Makefile says, `pytest` whatever `conftest.py`
imports. Every allowlisted entry point is a door to arbitrary code, so string
matching stops casual out-of-scope actions and nothing more. Confinement stops
reasoning about command strings and lets the kernel enforce the boundary.

**Confinement, not "sandbox".** `ToolConfig.sandbox` already means *dry run* —
report what would happen, touch nothing. Reusing the word for a second, weaker
guarantee is how someone eventually reads `sandbox=False` as "unconfined" (or
worse, the reverse) in a safety path. These are separate concepts with separate
names throughout.

**What is actually enforced** (macOS/seatbelt, measured — see the module tests):

  · no network, at all
  · no writes outside the project root
  · no writes into `plans/` or `.aimandshoot/` even from inside the root
  · no reads of `~/.ssh`, `~/.aws`, `~/.gnupg`, Keychains, or any
    `.env*` / `*.pem` / `*.key` / `id_rsa*` anywhere on the machine

These hold against a command that escapes the allowlist's own analysis:
`sh -c 'cat .env.aas'` hides its work from segment matching entirely and is
still refused, by the kernel, at the syscall.

**The one write exception: the OS temp directories.** `/tmp` and
`/private/var/folders` stay writable, because pytest tmpdirs, npm caches and
compiler scratch files land there and denying them breaks ordinary test runs.
So "no writes outside the project" means "outside the project and temp". Temp
is low-harm and self-cleaning, but it is an exception, and an exception nobody
wrote down is a hole.

**What is deliberately NOT enforced: general read confinement.** The first
profile denied all of `$HOME` — and the project root normally lives *under*
`$HOME`, so `python` could not resolve its own `.venv`. Toolchains live there
too (`~/.nvm`, `~/.cargo`, homebrew). Broad reads must stay allowed, so
confinement rests on writes and network with named secrets denied. That trade
is deliberate and worth stating plainly: a secret that can be read but cannot
be sent anywhere and cannot be written anywhere outside the project is a far
smaller problem than one that can be exfiltrated. **Network denial is what
makes the read gap tolerable** — remove it and this guarantee weakens sharply.

**Rule order is load-bearing.** SBPL is last-match-wins, so the secret denials
must come after the project-root allow. Reversed — as in the first draft — the
root allow silently re-permits reading `.env`.

**Linux (bubblewrap).** The same policy, built from mounts instead of rules.
The command sees a read-only view of the whole filesystem with the project
root bound read-write over it; everything below is stacked on top in order,
so — exactly like SBPL — *the last mount wins*, and the hiding mounts must
come after the project-root bind or the bind would uncover what they hide.

  · network: `--unshare-all` puts the command in its own network namespace
    with only loopback; `bash_network: true` adds `--share-net` back
  · unix sockets: with network denied, `/run` is replaced by an empty tmpfs,
    because a socket path (`/run/docker.sock`, the D-Bus session bus) needs
    no network namespace to reach a process that is not confined. Seatbelt's
    `network*` denial covers unix sockets; a bare `--unshare-net` does not
  · writes: `--ro-bind / /`, then `--bind ROOT ROOT`; `plans/` and
    `.aimandshoot/` are re-bound read-only on top
  · temp: `/tmp` and `/var/tmp` are private tmpfs mounts. Writable, as on
    macOS, but discarded when the command exits and not shared with the host
  · secrets: credential directories in `$HOME` get an empty mode-0000 tmpfs
    over them; secret *files* get a mode-0000 empty file bound over them, so
    a read fails with "Permission denied" rather than returning nothing
  · `--cap-drop ALL`, so a command started by root cannot override the
    mode-0000 mounts with CAP_DAC_OVERRIDE
  · `--die-with-parent` so a timeout kill takes the whole tree with it, and
    `--new-session` so the command cannot inject keystrokes into the
    controlling terminal (TIOCSTI)

Two differences from seatbelt, stated plainly:

  1. **Secret files are found by scanning, not by a kernel regex.** Mounts
     name paths; they cannot match a pattern. So the secret patterns are
     applied to the files that exist when the command starts, in the project
     root (dependency and VCS directories pruned — see `_SCAN_PRUNE`), the
     top level of `$HOME`, and `~/.config` two levels deep (which covers the
     legacy `~/.config/aimandshoot/.env`). A secret elsewhere on the machine
     is readable — and, as on macOS for every other file, cannot be sent
     anywhere while network is denied.
  2. **A protected directory that does not exist yet is not protected.**
     Hiding a path means mounting over it, and mounting over a missing path
     creates it on the host. `.aimandshoot/` and `plans/` are how
     `PlanStore.is_initialised()` recognises a project, so creating them as a
     side effect is not harmless. Both always exist during a run — the store
     creates them before the first builder turn — so in practice this only
     matters for user `protected` entries that name missing paths.

**Detection runs bubblewrap once.** `which bwrap` is not enough: Ubuntu 24.04
ships `kernel.apparmor_restrict_unprivileged_userns=1`, under which bwrap is
installed, on PATH, and fails every command with "setting up uid map:
Permission denied". The probe runs a real confined `true` and caches the
verdict for the process; a failure is reported with the reason and the fix,
and `require` fails closed on it exactly as it does with no binary.
"""

from __future__ import annotations

import functools
import os
import platform
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

SEATBELT = "seatbelt"
BUBBLEWRAP = "bubblewrap"
NONE = "none"

# Written outside the project by well-behaved toolchains (pytest tmpdirs, npm
# caches, compiler scratch). Denying these breaks ordinary test runs.
_TEMP_SUBPATHS = ["/private/tmp", "/private/var/folders", "/tmp"]

# Character devices a normal process expects to be able to write to.
_DEV_WRITABLE = [
    "/dev/null",
    "/dev/stdout",
    "/dev/stderr",
    "/dev/tty",
    "/dev/dtracehelper",
    "/dev/urandom",
    "/dev/random",
]

# Read-denied wherever they appear. `.env` is matched on the path segment so
# `.env`, `.env.aas` and `.env.local` are all covered.
#
# These are SBPL regex source, written exactly as they must appear in the
# profile. Escaping them for Python as well (`\\.env`) produces a pattern
# matching a literal backslash, which silently never matches — a confinement
# rule that looks right in the file and enforces nothing. There is a test that
# reads a real secret through the finished profile precisely because a typo
# here fails open.
_SECRET_REGEXES = [
    r"/\.env",
    r"\.pem$",
    r"\.key$",
    r"\.p12$",
    r"id_rsa",
    r"id_ed25519",
    r"\.netrc$",
]

# System trust stores. Read-allowed after the secret denials, because those
# denials are written for a project's own keys and would otherwise take the
# machine's CA bundle with them. Scoped to system paths only.
_TRUST_STORES = [
    "/private/etc/ssl",
    "/etc/ssl",
    "/System/Library/Keychains",
    "/Library/Keychains",
    "/usr/local/etc/openssl",
    "/opt/homebrew/etc/openssl@3",
]

# Credential stores, relative to the user's home directory.
_SECRET_HOME_DIRS = [
    ".ssh",
    ".aws",
    ".gnupg",
    ".docker",
    ".kube",
    ".config/gcloud",
    "Library/Keychains",
]


@dataclass
class Confinement:
    """Which backend confines builder commands, and why if none does."""

    backend: str = NONE
    reason: str = ""

    @property
    def active(self) -> bool:
        return self.backend != NONE

    def describe(self) -> str:
        if self.active:
            return f"confined ({self.backend})"
        return f"UNCONFINED — {self.reason}" if self.reason else "UNCONFINED"


def detect_backend() -> Confinement:
    """Find a usable confinement backend for this machine.

    Deliberately conservative: an unrecognised platform reports `none` rather
    than guessing, so `require` mode fails closed instead of running commands
    under a confinement that does not exist.
    """
    system = platform.system()
    if system == "Darwin":
        if shutil.which("sandbox-exec"):
            return Confinement(SEATBELT)
        return Confinement(NONE, "sandbox-exec not found on this macOS system")
    if system == "Linux":
        bwrap = shutil.which("bwrap")
        if not bwrap:
            return Confinement(
                NONE,
                "bubblewrap is not installed (install the `bubblewrap` package "
                "to confine shell commands)",
            )
        return _probe_bwrap(bwrap)
    return Confinement(NONE, f"no confinement backend for {system or 'this platform'}")


@functools.lru_cache(maxsize=4)
def _probe_bwrap(bwrap: str) -> Confinement:
    """Run one real confined command to prove bubblewrap works here.

    Cached per binary path: `detect_backend()` is called for every command,
    and the answer cannot change without a sysctl or a reinstall. Tests that
    need a fresh verdict call `_probe_bwrap.cache_clear()`.
    """
    argv = [
        bwrap,
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
        "--unshare-all",
        "--cap-drop", "ALL",
        "--die-with-parent",
        "--new-session",
        "--", "/bin/true",
    ]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        return Confinement(NONE, f"bubblewrap could not be run ({e})")
    if proc.returncode == 0:
        return Confinement(BUBBLEWRAP)
    detail = (proc.stderr or "").strip().splitlines()
    detail_text = detail[-1] if detail else f"exit code {proc.returncode}"
    return Confinement(NONE, f"bubblewrap is installed but failed: {detail_text}. {_userns_hint()}")


def _userns_hint() -> str:
    """Name the kernel setting that most likely stopped bubblewrap, and the fix."""
    def _read(path: str) -> Optional[str]:
        try:
            return Path(path).read_text().strip()
        except OSError:
            return None

    if _read("/proc/sys/kernel/apparmor_restrict_unprivileged_userns") == "1":
        return (
            "Unprivileged user namespaces are restricted by AppArmor (the Ubuntu "
            "24.04+ default). Allow bwrap with an AppArmor profile, or set "
            "`sysctl kernel.apparmor_restrict_unprivileged_userns=0`."
        )
    if _read("/proc/sys/kernel/unprivileged_userns_clone") == "0":
        return (
            "Unprivileged user namespaces are disabled "
            "(`sysctl kernel.unprivileged_userns_clone=1` enables them)."
        )
    if _read("/proc/sys/user/max_user_namespaces") == "0":
        return (
            "User namespaces are disabled "
            "(`sysctl user.max_user_namespaces` is 0)."
        )
    return (
        "Bubblewrap needs unprivileged user namespaces; inside a container the "
        "runtime's seccomp profile may also block them."
    )


def build_profile(
    root: Path,
    *,
    allow_network: bool = False,
    protected: Optional[list[str]] = None,
) -> str:
    """Build the seatbelt profile confining one command.

    Paths are passed as `-D` parameters rather than interpolated, so a project
    path containing quotes or parentheses cannot terminate a rule early and
    open the profile up.
    """
    protected = protected or []
    lines = [
        "(version 1)",
        "(deny default)",
        # Running tests means spawning compilers, interpreters and workers.
        "(allow process-exec* process-fork signal)",
        "(allow sysctl-read mach-lookup ipc-posix-shm)",
        "(allow file-read*)",
        f"(allow file-write-data {_literals(_DEV_WRITABLE)})",
        "(allow file-write* (subpath (param \"ROOT\")))",
        f"(allow file-write* {_subpaths(_TEMP_SUBPATHS)})",
    ]

    lines.append("(allow network*)" if allow_network else "(deny network*)")

    # Everything below is last-match-wins and must stay last: an allow rule
    # placed after these would silently re-permit reading secrets.
    lines.append("; --- denials below must remain last (SBPL: last match wins)")
    for i in range(len(_SECRET_HOME_DIRS)):
        lines.append(f'(deny file-read* (subpath (param "SECRET{i}")))')
    lines.append(
        "(deny file-read* "
        + " ".join(f'(regex #"{r}")' for r in _SECRET_REGEXES)
        + ")"
    )
    # The plan store is the agent's own state; a command must not rewrite the
    # plan it is being judged against.
    lines.append('(deny file-write* (subpath (param "PLANS")))')
    lines.append('(deny file-write* (subpath (param "META")))')
    for i in range(len(protected)):
        lines.append(f'(deny file-write* (subpath (param "PROT{i}")))')
        lines.append(f'(deny file-read* (subpath (param "PROT{i}")))')

    # The system trust stores, re-allowed last. `\.pem$` above is meant for a
    # project's own keys, but it also matches /etc/ssl/cert.pem — so with
    # `bash_network: true` every TLS connection failed to verify (curl exit
    # 77) while looking, from the outside, like an ordinary network error.
    # These are subpath-scoped to system locations, so a .pem inside the
    # project stays denied.
    lines.append(f"(allow file-read* {_subpaths(_TRUST_STORES)})")

    return "\n".join(lines) + "\n"


def wrap_command(
    command: str,
    root: Path,
    confinement: Confinement,
    *,
    allow_network: bool = False,
    protected: Optional[list[str]] = None,
    profile_path: Optional[Path] = None,
) -> Optional[list[str]]:
    """Return the argv that runs `command` confined, or None if unconfined.

    The caller keeps its own `shell=True` path for the unconfined case; this
    returns a list so the confined case never re-enters a shell it did not
    build itself.

    `profile_path` is a scratch file the caller deletes afterwards: the
    seatbelt profile on macOS, the empty mode-0000 decoy bound over secret
    files on Linux.
    """
    if confinement.backend == BUBBLEWRAP:
        return _wrap_bwrap(
            command,
            root,
            allow_network=allow_network,
            protected=protected or [],
            decoy_path=profile_path,
        )
    if confinement.backend != SEATBELT:
        return None

    root = root.resolve()
    protected = protected or []
    profile = build_profile(root, allow_network=allow_network, protected=protected)

    if profile_path is None:
        import tempfile

        fd, name = tempfile.mkstemp(suffix=".sb", prefix="aimandshoot-")
        profile_path = Path(name)
        import os

        os.close(fd)
    profile_path.write_text(profile)

    argv = ["/usr/bin/sandbox-exec", "-D", f"ROOT={root}"]
    home = Path.home()
    for i, rel in enumerate(_SECRET_HOME_DIRS):
        argv += ["-D", f"SECRET{i}={home / rel}"]
    argv += ["-D", f"PLANS={root / 'plans'}"]
    argv += ["-D", f"META={root / '.aimandshoot'}"]
    for i, rel in enumerate(protected):
        argv += ["-D", f"PROT{i}={(root / rel).resolve()}"]
    argv += ["-f", str(profile_path), "/bin/sh", "-c", command]
    return argv


# ---------------------------------------------------------------------------
# Linux — bubblewrap
# ---------------------------------------------------------------------------

# The same patterns as `_SECRET_REGEXES`, applied to a single path component
# (a file or directory name) because bubblewrap mounts paths and cannot match.
# `/\.env` in SBPL matches any component starting `.env`, so `.envs/` is
# hidden too, as there.
_SECRET_NAME = re.compile(
    r"^\.env|\.pem$|\.key$|\.p12$|id_rsa|id_ed25519|\.netrc$"
)

# Directories not descended into when scanning the project for secrets:
# version-control internals (object blobs, no named files) and installed
# third-party code, where a `.pem` is a library's test fixture and walking
# a `node_modules` tree would cost more than the command it guards.
_SCAN_PRUNE = {".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__"}

# A bound on the project walk. Past it the scan stops and confinement still
# applies; only files the walk did not reach are left unhidden.
_SCAN_LIMIT = 50_000

# Private, discarded temp — writable as on macOS, never shared with the host.
_BWRAP_TMPFS = ["/tmp", "/var/tmp"]


def _wrap_bwrap(
    command: str,
    root: Path,
    *,
    allow_network: bool,
    protected: list[str],
    decoy_path: Optional[Path],
) -> list[str]:
    root = root.resolve()
    if decoy_path is None:
        import tempfile

        fd, name = tempfile.mkstemp(prefix="aimandshoot-decoy-")
        os.close(fd)
        decoy_path = Path(name)
    decoy_path.write_text("")
    decoy_path.chmod(0)

    argv = build_bwrap_args(
        root,
        allow_network=allow_network,
        protected=protected,
        decoy=decoy_path,
        bwrap=shutil.which("bwrap") or "bwrap",
    )
    return argv + ["--", "/bin/sh", "-c", command]


def build_bwrap_args(
    root: Path,
    *,
    allow_network: bool = False,
    protected: Optional[list[str]] = None,
    decoy: Path,
    bwrap: str = "bwrap",
    home: Optional[Path] = None,
) -> list[str]:
    """The bubblewrap argv (without the command) confining one command.

    Order is load-bearing: bubblewrap applies mounts in sequence and a later
    mount covers an earlier one, so every hiding mount must follow the
    project-root bind. Reversed, the bind uncovers what it should hide.
    """
    root = root.resolve()
    home = home or Path.home()
    protected = protected or []

    args = [
        bwrap,
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
    ]
    for t in _BWRAP_TMPFS:
        args += ["--perms", "1777", "--tmpfs", t]
    if not allow_network:
        # Unix sockets reach unconfined processes without any network
        # namespace: /run/docker.sock is root on the host.
        args += ["--tmpfs", "/run"]

    # The project root, read-write. Bound after the tmpfs mounts so a project
    # under /tmp is still the real one (bind sources resolve on the host).
    args += ["--bind", str(root), str(root)]

    # --- hiding mounts below must remain last (last mount wins) -------------
    for name in ("plans", ".aimandshoot"):
        p = root / name
        if p.exists():
            args += ["--ro-bind", str(p), str(p)]

    for rel in protected:
        p = (root / rel).resolve()
        args += _hide(p, decoy)

    for rel in _SECRET_HOME_DIRS:
        p = home / rel
        args += _hide(p, decoy)

    for p in _secret_files(root, home):
        args += _hide(p, decoy)

    args += [
        "--unshare-all",
        *(["--share-net"] if allow_network else []),
        # Without this, a command launched by root keeps every capability
        # inside its namespace, and CAP_DAC_OVERRIDE walks straight through
        # the mode-0000 mounts above. Agents run as root in containers often.
        "--cap-drop", "ALL",
        "--die-with-parent",
        "--new-session",
        "--chdir", str(root),
    ]
    return args


def _hide(path: Path, decoy: Path) -> list[str]:
    """Mounts that make `path` unreadable and unwritable, or [] if absent.

    A missing path is skipped: mounting over it would create it on the host.
    """
    if path.is_symlink():
        # Mount destinations follow symlinks; hide the target, which is what
        # a read through the link would reach.
        try:
            path = path.resolve(strict=True)
        except (OSError, RuntimeError):
            return []
    if path.is_dir():
        return ["--perms", "0000", "--tmpfs", str(path), "--remount-ro", str(path)]
    if path.exists():
        return ["--ro-bind", str(decoy), str(path)]
    return []


def _secret_files(root: Path, home: Path) -> list[Path]:
    """Paths whose name matches a secret pattern, in the places scanned."""
    found: list[Path] = []
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root):
        keep = []
        for d in dirnames:
            if _SECRET_NAME.search(d):
                found.append(Path(dirpath) / d)
            elif d not in _SCAN_PRUNE:
                keep.append(d)
        dirnames[:] = keep
        for f in filenames:
            if _SECRET_NAME.search(f):
                found.append(Path(dirpath) / f)
        seen += len(filenames) + len(dirnames)
        if seen > _SCAN_LIMIT:
            break

    found += _scan_shallow(home, depth=1)
    found += _scan_shallow(home / ".config", depth=2)
    # De-duplicate (the project may live in $HOME) and skip the project's own
    # entries already found by the full walk.
    unique: dict[str, Path] = {}
    for p in found:
        unique.setdefault(str(p), p)
    return list(unique.values())


def _scan_shallow(base: Path, depth: int) -> list[Path]:
    found: list[Path] = []
    if depth < 1 or not base.is_dir():
        return found
    try:
        entries = list(os.scandir(base))
    except OSError:
        return found
    for e in entries:
        if _SECRET_NAME.search(e.name):
            found.append(Path(e.path))
        elif depth > 1 and e.is_dir(follow_symlinks=False):
            found += _scan_shallow(Path(e.path), depth - 1)
    return found


def _literals(paths: list[str]) -> str:
    return " ".join(f'(literal "{p}")' for p in paths)


def _subpaths(paths: list[str]) -> str:
    return " ".join(f'(subpath "{p}")' for p in paths)
