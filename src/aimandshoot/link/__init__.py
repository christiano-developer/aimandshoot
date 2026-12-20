"""
link — talk to a running aimandshoot session from another process.

Every interactive session (`aimandshoot start`, the wizard, `start --headless`)
opens a private Unix domain socket and announces itself in a registry
directory. Any client running as the same user — the macOS app, or
`aimandshoot attach` in another terminal — can list those sessions, attach to
one it did not start, watch its turn stream, answer its approvals and steer
it. Several clients may attach to one session at once; one client may attach
to many sessions.

Nothing here opens a network port. See `macos/DESIGN.md` for the protocol and
the security model.
"""

from .protocol import PROTOCOL_VERSION

__all__ = ["PROTOCOL_VERSION"]
