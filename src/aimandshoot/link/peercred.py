"""
peercred.py — which user is on the other end of a Unix socket.

The socket file is already 0600 inside a 0700 directory, so another user
cannot reach it through the filesystem. Asking the kernel for the peer's uid
on every accepted connection is the second, independent check — it holds even
if a permission was loosened by mistake.
"""

from __future__ import annotations

import socket
import struct
import sys
from typing import Optional

# macOS <sys/un.h>: SOL_LOCAL = 0, LOCAL_PEERCRED = 0x001; returns struct xucred
#   u_int cr_version; uid_t cr_uid; short cr_ngroups; gid_t cr_groups[16];
_SOL_LOCAL = 0
_LOCAL_PEERCRED = 0x001
_XUCRED_SIZE = 4 + 4 + 2 + 2 + 16 * 4  # padded to 76 on darwin


def peer_uid(sock: socket.socket) -> Optional[int]:
    """Return the peer's effective uid, or None if the platform can't say."""
    try:
        if sys.platform.startswith("linux"):
            data = sock.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
            )
            _pid, uid, _gid = struct.unpack("3i", data)
            return uid
        if sys.platform == "darwin":
            data = sock.getsockopt(_SOL_LOCAL, _LOCAL_PEERCRED, _XUCRED_SIZE)
            _version, uid = struct.unpack_from("II", data, 0)
            return uid
    except OSError:
        return None
    return None
