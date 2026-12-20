"""
registry.py — how running sessions announce themselves.

Each session writes `<runtime>/sessions/<session_id>.json` (mode 0600) beside
its socket. A client lists the directory to find sessions it did not start.
The entry holds a random token the client must present in `hello`: being able
to read a 0600 file is proof of being this user, in addition to the kernel
peer-uid check the server makes on every connection.

Entries outlive crashed processes, so `list_sessions()` checks each one — pid
alive and socket accepting — and deletes the ones that are not (stale
cleanup). The state field is rewritten when the session's state changes, so a
client can show running / waiting / ended without connecting.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

from .. import __version__
from .paths import sessions_dir, socket_path_for
from .protocol import PROTOCOL_VERSION


@dataclass
class SessionEntry:
    session_id: str
    pid: int
    socket: str
    project_root: str
    project_name: str
    token: str
    started_at: float
    protocol: int = PROTOCOL_VERSION
    version: str = __version__
    state: str = "starting"  # starting | running | waiting_approval | ended | idle
    headless: bool = False
    updated_at: float = field(default_factory=time.time)

    def public(self) -> dict:
        """The entry without its token — safe to send to an attached client."""
        d = asdict(self)
        d.pop("token", None)
        return d


def new_entry(project_root: Path, headless: bool = False,
              runtime: Optional[Path] = None) -> SessionEntry:
    sid = uuid.uuid4().hex
    return SessionEntry(
        session_id=sid,
        pid=os.getpid(),
        socket=str(socket_path_for(sid, runtime)),
        project_root=str(project_root.resolve()),
        project_name=project_root.resolve().name,
        token=secrets.token_hex(32),
        started_at=time.time(),
        headless=headless,
    )


def _entry_path(session_id: str, runtime: Optional[Path]) -> Path:
    return sessions_dir(runtime) / f"{session_id}.json"


def write_entry(entry: SessionEntry, runtime: Optional[Path] = None) -> Path:
    """Atomically (re)write an entry, owner-read/write only."""
    entry.updated_at = time.time()
    path = _entry_path(entry.session_id, runtime)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(asdict(entry), f)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, path)
    return path


def remove_entry(entry: SessionEntry, runtime: Optional[Path] = None) -> None:
    _entry_path(entry.session_id, runtime).unlink(missing_ok=True)
    Path(entry.socket).unlink(missing_ok=True)


def read_entry(path: Path) -> Optional[SessionEntry]:
    try:
        st = os.lstat(path)
        if st.st_uid != os.getuid() or (st.st_mode & 0o077):
            return None  # not ours, or readable by others: don't trust it
        raw = json.loads(path.read_text())
        known = SessionEntry.__dataclass_fields__.keys()
        return SessionEntry(**{k: v for k, v in raw.items() if k in known})
    except (OSError, ValueError, TypeError):
        return None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else — not ours, but alive
    return True


def _socket_accepts(path: str, timeout: float = 0.5) -> bool:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path)
        return True
    except OSError:
        return False
    finally:
        s.close()


def is_alive(entry: SessionEntry) -> bool:
    return _pid_alive(entry.pid) and _socket_accepts(entry.socket)


def list_sessions(runtime: Optional[Path] = None, cleanup: bool = True) -> list[SessionEntry]:
    """Live sessions, newest first. Dead entries are removed when cleanup=True."""
    out: list[SessionEntry] = []
    sdir = sessions_dir(runtime)
    if cleanup:
        # Half-written entries from a process killed mid-write.
        for tmp in sdir.glob(".*.tmp"):
            try:
                if time.time() - tmp.stat().st_mtime > 60:
                    tmp.unlink()
            except OSError:
                pass
    for path in sorted(sdir.glob("*.json")):
        entry = read_entry(path)
        if entry is None:
            continue
        if is_alive(entry):
            out.append(entry)
        elif cleanup:
            remove_entry(entry, runtime)
    out.sort(key=lambda e: e.started_at, reverse=True)
    return out


def find_session(prefix: str, runtime: Optional[Path] = None) -> Optional[SessionEntry]:
    """Resolve a session by id prefix or project name (unique match only)."""
    sessions = list_sessions(runtime)
    by_id = [e for e in sessions if e.session_id.startswith(prefix)]
    if len(by_id) == 1:
        return by_id[0]
    by_name = [e for e in sessions if e.project_name == prefix]
    if len(by_name) == 1:
        return by_name[0]
    return None
