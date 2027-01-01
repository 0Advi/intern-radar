#!/bin/zsh
# Build widget/InternRadar.app from InternRadar.swift: a universal (arm64 + x86_64) binary for macOS 13+.
#
# Signing: ad-hoc by default (SIGN_ID=-). An ad-hoc signature changes on every build, so macOS may ask
# again for Reminders / Notifications / Desktop access after a rebuild. Sign with a stable identity to
# keep those permissions, e.g.  SIGN_ID="Apple Development: Your Name (TEAMID)" widget/build.sh
# (list yours with: security find-identity -v -p codesigning).
set -euo pipefail
cd "$(dirname "$0")"
APP=InternRadar.app
MIN_MACOS=13.0
SIGN_ID="${SIGN_ID:--}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS"
for ARCH in arm64 x86_64; do
  swiftc -O -swift-version 5 -target "$ARCH-apple-macos$MIN_MACOS" -o "$WORK/InternRadar-$ARCH" InternRadar.swift \
    -framework Cocoa -framework WebKit -framework Network -framework UserNotifications -framework EventKit
done
lipo -create -output "$APP/Contents/MacOS/InternRadar" "$WORK/InternRadar-arm64" "$WORK/InternRadar-x86_64"
lipo -info "$APP/Contents/MacOS/InternRadar"

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleIdentifier</key><string>local.internradar.widget</string>
  <key>CFBundleName</key><string>Intern Radar</string>
  <key>CFBundleExecutable</key><string>InternRadar</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>LSMinimumSystemVersion</key><string>$MIN_MACOS</string>
  <key>LSUIElement</key><true/>
  <key>NSRemindersUsageDescription</key><string>Intern Radar adds a reminder when a strong internship match has been waiting two days without an application.</string>
  <key>NSRemindersFullAccessUsageDescription</key><string>Intern Radar adds a reminder when a strong internship match has been waiting two days without an application.</string>
  <key>NSDesktopFolderUsageDescription</key><string>Intern Radar reads its dashboard and runs the internship sweep in your Automation folder on the Desktop.</string>
</dict></plist>
PLIST
codesign --force --sign "$SIGN_ID" "$APP"
echo "built $PWD/$APP (signed with: $SIGN_ID)"
