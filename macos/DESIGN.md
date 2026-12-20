# aimandshoot for Mac — design

A native SwiftUI app that finds every aimandshoot CLI session running as you,
attaches to any of them (whether or not it started them), shows the turn
stream, and lets you approve, reject, replan, pause and steer. Any number of
app windows, terminals and sessions can be connected at once.

```
 Terminal: aimandshoot start ──┐                    ┌── aimandshoot for Mac (N windows)
 Terminal: aimandshoot start ──┼── sessions/*.sock ─┼── aimandshoot attach (other terminal)
 App: New Session (headless) ──┘   sessions/*.json  └── …
```

## Discovery: the session registry

Every interactive session (`start`, `resume`, the wizard, `start --headless`)
writes two files into an owner-only folder:

| File | Mode | Holds |
|---|---|---|
| `<runtime>/sessions/<id>.json` | 0600 | id, pid, socket path, project, state, protocol, a random 256-bit token |
| `<runtime>/sessions/<id>.sock` | 0600 | the session's Unix domain socket |

`<runtime>` is `$AIMANDSHOOT_RUNTIME_DIR`, else
`~/Library/Application Support/aimandshoot/link` on macOS, else
`$XDG_RUNTIME_DIR/aimandshoot` or `~/.local/state/aimandshoot/link`. The
folder is 0700 and must be ours and not a symlink. If a socket path would pass
macOS's 104-byte `sun_path` limit it moves to a private `/tmp/aimandshoot-<uid>/`.

The `state` field is rewritten on every change (running, waiting_approval,
ended), so the sidebar updates from a directory watch without connecting.
Clean exit removes both files; a crashed session's files are removed by the
next `list_sessions()` (pid gone and socket refusing). The app only reads.

## Who may connect

Same user only, checked three independent ways:

1. **Filesystem:** 0700 folder, 0600 socket (created under `umask 0177`, so
   there is no window where it's open to others).
2. **Kernel peer credentials:** the server asks for the peer uid on every
   accepted connection (`SO_PEERCRED` on Linux, `LOCAL_PEERCRED` on macOS) and
   drops anything else; unknown counts as a mismatch. The Swift client does the
   same in reverse with `getpeereid`, so it never sends approvals to a socket
   someone else planted.
3. **Token:** the first request must be `hello` with the token from the 0600
   registry file, compared in constant time.

No TCP port is opened. Nothing leaves the Mac.

## Protocol v1

Newline-delimited JSON over the stream socket; one object per line, at most
4 MiB (the server) / 8 MiB (the app) per line. Defined in
`src/aimandshoot/link/protocol.py`, mirrored in `Sources/AimandshootLink`.

```
→ {"id":1,"type":"request","method":"hello","params":{"protocol":1,"client":"aimandshoot for Mac","token":"…"}}
← {"id":1,"type":"response","ok":true,"result":{"protocol":1,"snapshot":{…}}}
← {"type":"event","seq":43,"event":"approval.requested","ts":…,"data":{…}}
→ {"id":2,"type":"request","method":"approval.respond","params":{"approval_id":"…","decision":"approve","note":"…"}}
← {"id":2,"type":"response","ok":false,"error":{"code":"already_resolved","message":"…"}}
```

**Methods:** `hello`, `ping`, `session.info`, `session.snapshot`,
`events.subscribe {since}`, `events.replay {since}`, `approval.respond
{approval_id, decision: approve|reject|replan|pause, note}`, `run.pause`,
`steer.note`, `steer.task` (/do), `steer.constraint`, `detach`.

**Events:** `status`, `plan`, `log`, `state`, `approval.requested` (summary,
per-file unified diffs, test output), `approval.resolved {decision, note, by}`,
`pause.requested`, `steer`, `client.attached`, `client.detached`, `session.ended`.

**Versioning:** unknown fields and events are ignored; unknown methods get
`unknown_method`. Adding things doesn't bump the version; changing meaning
does, and `hello` refuses a version outside the server's range.

**Error codes:** `bad_request`, `unknown_method`, `unauthorized`,
`unsupported_version`, `no_pending_approval`, `already_resolved`,
`invalid_decision`, `internal_error`.

## Many clients, many sessions

- **Fan-out:** every client receives every event, in `seq` order. A ring
  buffer keeps the last 1000 events; `hello` returns a snapshot (status, plan,
  pending approval, recent log) and subscribes from its `seq`, so nothing falls
  between snapshot and stream. A reconnecting client can replay.
- **Back-pressure:** each client has its own bounded outbound queue and writer
  thread. A client that falls 2000 frames behind is dropped (it can reconnect);
  the agent is never slowed by a stuck window.
- **Approvals race safely:** one pending approval at a time, with an id. The
  first valid answer wins — a key in the terminal TUI or any client. A remote
  answer is delivered to the TUI on its own thread and only if the TUI is still
  waiting, so a late remote answer can't leak into the next turn. Losers get
  `already_resolved`; everyone sees `approval.resolved {by}`.
- **Same rules as the TUI:** reject and replan need a reason; a note lasts one
  turn; `/do` is queued for the loop to promote; constraints persist. Remote
  actions are written to `audit.jsonl` with `"source": "link"`.
- **Pause during a turn** is queued and applies at the next decision point —
  the engine has no mid-turn pause yet (same limit as the TUI's `/pause`).
- **In the app,** windows showing the same session share one connection and
  one model; other apps and terminals are separate clients.

## Apple platform choices

- **Distribution: Developer ID + hardened runtime + notarization, not the Mac
  App Store.** App Sandbox redirects the app's `~/Library` into its container,
  blocks connecting to a socket owned by another process outside it, and stops
  it launching the user's `aimandshoot` from PATH. An app group doesn't help:
  the CLI is a plain Python process and can't join one. Terminals, git clients
  and similar developer tools ship outside the App Store for the same reason.
  The trade-off is no App Store listing; trust comes from notarization.
- **Privacy:** `PrivacyInfo.xcprivacy` declares no tracking and no collected
  data. No analytics, no crash reporters, no network. API keys stay with the
  CLI (`.env.aas`); the app never reads them, so it needs no Keychain item
  today — if it ever stores a secret, it goes in the Keychain.
- **Notifications** are off by default; permission is asked only when you turn
  them on in Settings.
- **Liquid Glass (macOS 26+):** built from Apple's own APIs, per Apple's
  guidance. The sidebar, toolbar and inspector get glass from the system, with
  no custom backgrounds behind them. Glass is used only for the controls layer
  floating over the content: the decision buttons, the note and steering
  fields, and notices. The bar is pinned with `safeAreaBar`, so the
  transcript scrolls under it with the system's scroll-edge effect. Nearby
  glass shares one `GlassEffectContainer`; Approve is the only tinted control
  (`.glassProminent`, others `.glass`). The transcript, diffs and test output
  stay plain, as content. Everything is behind `#if compiler(>=6.2)` and
  `if #available(macOS 26.0, *)`, so macOS 14/15 keep the earlier look and
  older toolchains still build.
- **HIG:** `NavigationSplitView` with a source-list sidebar, toolbar actions,
  an inspector for plan and status, a Settings scene, SF Symbols, system colors
  and materials (light/dark, increased contrast), keyboard shortcuts
  (⌘↩ approve, ⌥⌘P pause, ⇧⌘N new session, ⇧⌘O open in new window), VoiceOver
  labels, selectable text in the transcript and diffs.

## Not done yet

- Developer ID signing, notarization and an app icon (need devC's Apple account).
- Rollback and replan-from-scratch from the app (the CLI exposes them as
  separate commands; they can become methods later).
- Mid-turn pause (engine work, aas-engine).
