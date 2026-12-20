#!/bin/bash
# Build aimandshoot.app from the Swift package.
#
#   scripts/make-app.sh                 # ad-hoc signed, runs on this Mac
#   DEVELOPER_ID="Developer ID Application: Name (TEAMID)" scripts/make-app.sh
#                                       # signed for distribution, then notarize (see README)
#   UNIVERSAL=1 scripts/make-app.sh     # arm64 + x86_64
set -euo pipefail

cd "$(dirname "$0")/.."
CONFIG=release
OUT="build/aimandshoot.app"

if [[ "${UNIVERSAL:-0}" == "1" ]]; then
    swift build -c "$CONFIG" --arch arm64 --arch x86_64
    BIN_DIR="$(swift build -c "$CONFIG" --arch arm64 --arch x86_64 --show-bin-path)"
else
    swift build -c "$CONFIG"
    BIN_DIR="$(swift build -c "$CONFIG" --show-bin-path)"
fi

rm -rf "$OUT"
mkdir -p "$OUT/Contents/MacOS" "$OUT/Contents/Resources"
cp "$BIN_DIR/aimandshoot-mac" "$OUT/Contents/MacOS/aimandshoot-mac"
cp Resources/Info.plist "$OUT/Contents/Info.plist"
cp Resources/PrivacyInfo.xcprivacy "$OUT/Contents/Resources/PrivacyInfo.xcprivacy"
plutil -lint "$OUT/Contents/Info.plist" "$OUT/Contents/Resources/PrivacyInfo.xcprivacy"

IDENTITY="${DEVELOPER_ID:--}"   # "-" = ad-hoc
codesign --force --options runtime --timestamp=none \
    --entitlements Resources/aimandshoot.entitlements \
    --sign "$IDENTITY" "$OUT"
codesign --verify --strict --verbose=2 "$OUT"

echo "Built $OUT"
if [[ "$IDENTITY" == "-" ]]; then
    echo "Ad-hoc signed: fine on this Mac. For other Macs, sign with DEVELOPER_ID and notarize."
fi
