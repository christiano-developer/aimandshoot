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

**Linux.** `bubblewrap` is the right backend and is not implemented, because it
could not be run or verified from the machine this was written on. A
confinement path that silently confines nothing is worse than an honest
`none`: it earns trust it does not deserve. `bash_sandbox: require` fails
closed instead.
"""

from __future__ import annotations

import platform
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

SEATBELT = "seatbelt"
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
        return Confinement(
            NONE,
            "no Linux backend is implemented — bubblewrap support is unwritten "
            "because it could not be verified (see tools/confinement.py)",
        )
    return Confinement(NONE, f"no confinement backend for {system or 'this platform'}")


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
    """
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


def _literals(paths: list[str]) -> str:
    return " ".join(f'(literal "{p}")' for p in paths)


def _subpaths(paths: list[str]) -> str:
    return " ".join(f'(subpath "{p}")' for p in paths)
