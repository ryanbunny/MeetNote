#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PKG_DIR="$ROOT_DIR/native/MeetRecorder"
DIST_DIR="$ROOT_DIR/native/dist"
APP_DIR="$DIST_DIR/MeetNote.app"
ICON_SCRIPT="$ROOT_DIR/native/generate_icons.swift"
ICON_ICNS="$PKG_DIR/Resources/AppIcon.icns"
mkdir -p "$PKG_DIR/Resources"

echo "[1/4] Generating AppIcon.icns..."
if [[ -f "$ROOT_DIR/backend/static/favicon.svg" && -f "$ROOT_DIR/backend/static/favicon.ico" ]]; then
  swift "$ICON_SCRIPT" --root "$ROOT_DIR" --icns "$ICON_ICNS" --skip-favicons
else
  swift "$ICON_SCRIPT" --root "$ROOT_DIR" --icns "$ICON_ICNS"
fi
if [[ ! -f "$ICON_ICNS" ]]; then
  echo "❌ Failed to generate $ICON_ICNS" >&2
  exit 1
fi

echo "[2/4] Compiling Swift native capture engine & menu bar app (release)..."
cd "$PKG_DIR"
swift build -c release

BIN_DIR="$(swift build -c release --show-bin-path)"
echo "Built binary in: $BIN_DIR"

echo "[3/4] Packaging MeetNote.app bundle..."
rm -rf "$APP_DIR"
mkdir -p "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Resources"

cp "$BIN_DIR/MeetNoteBar" "$APP_DIR/Contents/MacOS/MeetNoteBar"
cp "$ICON_ICNS" "$APP_DIR/Contents/Resources/AppIcon.icns"

cat > "$APP_DIR/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleDevelopmentRegion</key>
    <string>zh_CN</string>
    <key>CFBundleExecutable</key>
    <string>MeetNoteBar</string>
    <key>CFBundleIconFile</key>
    <string>AppIcon</string>
    <key>CFBundleIdentifier</key>
    <string>com.meetnote.menubar</string>
    <key>CFBundleInfoDictionaryVersion</key>
    <string>6.0</string>
    <key>CFBundleName</key>
    <string>MeetNote</string>
    <key>CFBundleDisplayName</key>
    <string>MeetNote</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>2.3.0</string>
    <key>CFBundleVersion</key>
    <string>23</string>
    <key>LSMinimumSystemVersion</key>
    <string>15.0</string>
    <key>LSUIElement</key>
    <true/>
    <key>NSMicrophoneUsageDescription</key>
    <string>MeetNote 需要访问麦克风以独立录制您的发言音轨，用于准确区分您与其他参会人的发言。</string>
    <key>NSScreenCaptureUsageDescription</key>
    <string>MeetNote 需要录屏与系统录音权限，以捕获腾讯会议窗口画面及参会人音频。</string>
    <key>NSAudioCaptureUsageDescription</key>
    <string>MeetNote 需要系统音频捕获权限，以清晰录制腾讯会议中其他参会人的发言音轨。</string>
    <key>NSAppTransportSecurity</key>
    <dict>
        <key>NSAllowsLocalNetworking</key>
        <true/>
    </dict>
</dict>
</plist>
EOF

plutil -lint "$APP_DIR/Contents/Info.plist" >/dev/null

echo "[4/4] Signing local MeetNote.app..."
codesign --force --sign "${MEETNOTE_SIGN_IDENTITY:--}" "$APP_DIR"
codesign --verify --deep --strict "$APP_DIR"
echo "Built $APP_DIR"
