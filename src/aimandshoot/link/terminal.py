"""
terminal.py — `aimandshoot sessions` and `aimandshoot attach`.

The terminal counterpart of the Mac app: list the sessions running as this
user and drive one from any terminal, including one started elsewhere.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from typing import Optional

from .client import LinkClient, LinkError
from .registry import find_session, list_sessions

ATTACH_HELP = """\
  a [note]        approve (optional note steers the next turn)
  r <note>        reject, with the reason
  o <reason>      replan, with the reason
  p               pause (now, or at the next decision)
  n <text>        steering note for the next turn
  do <text>       queue a task (/do)
  c <text>        add a standing constraint
  s               show status
  ?               this help
  q               detach (the session keeps running)"""


def _ago(ts: float) -> str:
    s = int(time.time() - ts)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def cmd_sessions(args, root=None) -> None:
    sessions = list_sessions()
    if getattr(args, "json", False):
        print(json.dumps([e.public() for e in sessions], indent=2))
        return
    if not sessions:
        print("No aimandshoot sessions are running.")
        return
    print(f"{'ID':<10} {'PROJECT':<24} {'STATE':<17} {'PID':>7}  {'UP':>6}  ROOT")
    for e in sessions:
        print(
            f"{e.session_id[:8]:<10} {e.project_name[:24]:<24} {e.state:<17} "
            f"{e.pid:>7}  {_ago(e.started_at):>6}  {e.project_root}"
        )


def _render(ev: dict, state: dict) -> Optional[str]:
    name, d = ev.get("event"), ev.get("data") or {}
    if name == "log":
        return f"  {d.get('text', '')}"
    if name == "approval.requested":
        state["approval"] = d.get("approval_id")
        lines = [
            f"── {'plan update' if d.get('kind') == 'plan_update' else 'turn ' + str(d.get('turn'))}"
            " waiting for approval ──",
            f"  done : {d.get('what_was_done') or '(none)'}",
        ]
        for f in d.get("files") or []:
            mark = {"added": "+", "deleted": "-"}.get(f.get("change"), "~")
            lines.append(f"  {mark} {f.get('path')}")
        if d.get("tests_passed") is not None:
            lines.append(f"  tests: {'passed' if d['tests_passed'] else 'FAILED'}")
        if d.get("next_task"):
            lines.append(f"  next : {d['next_task']}")
        if d.get("auto"):
            return "\n".join(lines[:2]) + "  (auto-approved)"
        lines.append("  a approve · r <note> reject · o <reason> replan · p pause")
        return "\n".join(lines)
    if name == "approval.resolved":
        if state.get("approval") == d.get("approval_id"):
            state["approval"] = None
        return f"  ✓ {d.get('decision')} by {d.get('by')}" + (f" — {d['note']}" if d.get("note") else "")
    if name == "session.ended":
        return f"── session ended: {d.get('message')} ──"
    if name == "steer":
        return f"  ⇄ {d.get('by')} {d.get('kind')}: {d.get('text')}"
    if name in ("client.attached", "client.detached"):
        return f"  ({d.get('client')} {name.split('.')[1]}; {d.get('clients')} attached)"
    if name == "pause.requested":
        return f"  ⏸ pause requested by {d.get('by')} — applies at the next decision"
    return None


def cmd_attach(args, root=None) -> None:
    entry = find_session(args.session) if args.session else None
    if entry is None and not args.session:
        sessions = list_sessions()
        entry = sessions[0] if len(sessions) == 1 else None
    if entry is None:
        print("No single matching session. Run `aimandshoot sessions` and pass an id prefix.")
        sys.exit(1)

    state: dict = {"approval": None}
    out_lock = threading.Lock()
    ready = threading.Event()

    def on_event(ev: dict) -> None:
        if not ready.is_set() and ev.get("event") == "client.attached":
            return  # our own arrival, before the header is printed
        text = _render(ev, state)
        if text:
            with out_lock:
                print(text, flush=True)

    client = LinkClient(entry, client_name="terminal (attach)", on_event=on_event)
    try:
        hello = client.connect()
    except (OSError, LinkError) as e:
        print(f"Could not attach: {e}")
        sys.exit(1)
    snap = hello.get("snapshot", {})
    print(f"Attached to {entry.project_name} ({entry.session_id[:8]}), state {snap.get('state')}.")
    ready.set()
    for ev in (snap.get("recent_logs") or [])[-10:]:
        on_event(ev)
    pending = snap.get("pending_approval")
    if pending:
        on_event({"event": "approval.requested", "data": pending})
    if getattr(args, "watch", False):
        try:
            client.closed.wait()
        except KeyboardInterrupt:
            pass
        client.close()
        return
    print("Type ? for commands.")

    def run(method: str, params: Optional[dict] = None) -> None:
        try:
            res = client.call(method, params)
            if method == "run.pause" and res.get("applied") == "next_decision":
                print("  pause queued for the next decision")
        except LinkError as e:
            print(f"  ✖ {e.message or e.code}")

    try:
        while not client.closed.is_set():
            try:
                line = input()
            except EOFError:
                break
            cmd, _, rest = line.strip().partition(" ")
            rest = rest.strip()
            if not cmd:
                continue
            if cmd in ("q", "quit", "exit"):
                break
            if cmd == "?":
                print(ATTACH_HELP)
            elif cmd in ("a", "r", "o"):
                aid = state.get("approval")
                if not aid:
                    print("  nothing is waiting for approval")
                    continue
                decision = {"a": "approve", "r": "reject", "o": "replan"}[cmd]
                run("approval.respond", {"approval_id": aid, "decision": decision, "note": rest})
            elif cmd == "p":
                run("run.pause")
            elif cmd in ("n", "do", "c"):
                kind = {"n": "note", "do": "task", "c": "constraint"}[cmd]
                run(f"steer.{kind}", {"text": rest})
            elif cmd == "s":
                try:
                    snap = client.call("session.snapshot")
                    st = snap.get("status") or {}
                    print(
                        f"  state {snap.get('state')} · turn {st.get('turn')} · "
                        f"{st.get('operation')} · ${st.get('session_cost', 0):.4f} · "
                        f"{snap.get('clients')} attached"
                    )
                except LinkError as e:
                    print(f"  ✖ {e.message}")
            else:
                print("  unknown command — ? for help")
    except KeyboardInterrupt:
        pass
    finally:
        client.close()
    print("Detached. The session keeps running.")
