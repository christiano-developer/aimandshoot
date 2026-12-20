"""
paths.py — where session sockets and registry entries live.

Lookup order:
    $AIMANDSHOOT_RUNTIME_DIR
    macOS : ~/Library/Application Support/aimandshoot/link
    Linux : $XDG_RUNTIME_DIR/aimandshoot, else ~/.local/state/aimandshoot/link

The directory is created 0700 and must be owned by us and not be a symlink;
anything else is refused rather than "fixed", because a directory someone else
controls could hold a socket that impersonates a session.

The macOS app is deliberately *not* sandboxed (see macos/DESIGN.md): a
sandboxed app sees ~/Library redirected into its container and could not find
these files.
"""

from __future__ import annotations

import os
import stat
import sys
import tempfile
from pathlib import Path

# sockaddr_un.sun_path is 104 bytes on macOS (108 on Linux), terminator included.
SUN_PATH_MAX = 104 if sys.platform == "darwin" else 108


class UnsafeRuntimeDir(Exception):
    pass


def default_runtime_dir() -> Path:
    override = os.environ.get("AIMANDSHOOT_RUNTIME_DIR")
    if override:
        return Path(override).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "aimandshoot" / "link"
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg and Path(xdg).is_dir():
        return Path(xdg) / "aimandshoot"
    return Path.home() / ".local" / "state" / "aimandshoot" / "link"


def ensure_private_dir(path: Path) -> Path:
    """Create `path` (and parents) and check it is ours and owner-only."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise UnsafeRuntimeDir(f"{path} is not a plain directory")
    if st.st_uid != os.getuid():
        raise UnsafeRuntimeDir(f"{path} is owned by uid {st.st_uid}, not us")
    if stat.S_IMODE(st.st_mode) & 0o077:
        # We created it (or it is ours): tighten rather than refuse.
        os.chmod(path, 0o700)
    return path


def sessions_dir(runtime: Path | None = None) -> Path:
    base = ensure_private_dir(runtime or default_runtime_dir())
    return ensure_private_dir(base / "sessions")


def socket_path_for(session_id: str, runtime: Path | None = None) -> Path:
    """Socket path for a session, falling back to a short private /tmp dir
    when the normal location would exceed the kernel's sun_path limit."""
    candidate = sessions_dir(runtime) / f"{session_id}.sock"
    if len(os.fsencode(str(candidate))) < SUN_PATH_MAX:
        return candidate
    short = ensure_private_dir(
        Path(tempfile.gettempdir()) / f"aimandshoot-{os.getuid()}"
    )
    return short / f"{session_id[:12]}.sock"
