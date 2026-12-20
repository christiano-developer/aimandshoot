# aimandshoot for Mac

A native Mac app for the aimandshoot CLI. It lists every session running on
this Mac, attaches to any of them, and lets you review each turn's diff,
approve, reject, replan, pause and steer. Several windows, terminals and
sessions can be connected at the same time. Design: [DESIGN.md](DESIGN.md).

Requires macOS 14 or later (Liquid Glass on macOS 26 and later, when built
with Swift 6.2+; earlier systems get the previous look), Swift 5.10 or later — either Xcode or just the
Command Line Tools (`xcode-select --install`) — and the aimandshoot CLI from
this repo (Python 3.10+).

## No build tools? Use the prebuilt app

Every push that touches the app builds it on GitHub's macOS machines.

1. Open the repo's **Actions** tab, then the latest **macOS app** run
   (for PR #8: the "macOS app" check on the PR's Checks tab). You need to be
   signed in to GitHub.
2. Under **Artifacts** at the bottom of the run, download
   **aimandshoot-app-unsigned-macos-26** (built with the Liquid Glass UI;
   the `-macos-15` one has the earlier look). Unzip it, then double-click the
   `aimandshoot-app.zip` inside to get `aimandshoot.app`.
3. The app is ad-hoc signed, not notarized, so macOS blocks the first open.
   Open it once, then go to **System Settings ▸ Privacy & Security** and click
   **Open Anyway** next to the message about aimandshoot. Or, in Terminal:
   `xattr -dr com.apple.quarantine aimandshoot.app`
   It's built for Apple silicon (arm64).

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

If a build stops with *plugin for module 'SwiftUIMacros' not found*, the
source is older than this fix: pull the latest branch. The app avoids
SwiftUI's `@State` and `@Bindable` attributes because on recent SDKs they are
macros whose plugin ships only with full Xcode; CI fails if they come back.
`swift --version` and `xcode-select -p` show which toolchain you're using.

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
