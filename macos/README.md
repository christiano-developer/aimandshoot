# aimandshoot for Mac

A native Mac app for the aimandshoot CLI. It lists every session running on
this Mac, attaches to any of them, and lets you review each turn's diff,
approve, reject, replan, pause and steer. Several windows, terminals and
sessions can be connected at the same time. Design: [DESIGN.md](DESIGN.md).

Requires macOS 14 or later, Xcode 15.3+ (Swift 5.10), and the aimandshoot CLI
from this repo (Python 3.10+).

## Try it

```bash
# 1. The CLI, from the repo root
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# 2. A session to attach to (keyless mock provider)
python macos/scripts/seed_mock_project.py /tmp/demo
cd /tmp/demo && PROVIDER=mock MOCK_MODE=realistic MOCK_PROJECT_ROOT=/tmp/demo aimandshoot start
#    (or `aimandshoot start --headless` to drive it only from the app)

# 3. The app, in another terminal
cd macos
swift run aimandshoot-mac            # quickest
# or: open Package.swift in Xcode and press Run
# or: scripts/make-app.sh && open build/aimandshoot.app
```

From another terminal, `aimandshoot sessions` lists the same sessions and
`aimandshoot attach <id>` drives one without the app.

## Distribute

`scripts/make-app.sh` makes an ad-hoc signed `build/aimandshoot.app` that
runs on the Mac that built it. For other Macs:

```bash
DEVELOPER_ID="Developer ID Application: Your Name (TEAMID)" scripts/make-app.sh
ditto -c -k --keepParent build/aimandshoot.app build/aimandshoot.zip
xcrun notarytool submit build/aimandshoot.zip --keychain-profile <profile> --wait
xcrun stapler staple build/aimandshoot.app
```

The bundle id is `in.thegreylabs.aimandshoot` (change it in `Resources/Info.plist`).
