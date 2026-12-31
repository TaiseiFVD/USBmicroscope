#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
DESKTOP_FILE="${APP_DIR}/usb-microscope-tool.desktop"

mkdir -p "${APP_DIR}"

cat > "${DESKTOP_FILE}" <<EOF
[Desktop Entry]
Version=1.0
Type=Application
Name=USB顕微鏡ツール
Name[en]=USB Microscope Tool
GenericName=USB Digital Microscope
Comment=USBデジタル顕微鏡の低遅延プレビュー・撮影・録画ツール
Exec=${ROOT_DIR}/scripts/run.sh
Path=${ROOT_DIR}
Icon=camera-photo
Terminal=false
Categories=AudioVideo;Video;Graphics;Utility;
Keywords=microscope;usb;camera;顕微鏡;カメラ;
EOF

chmod 644 "${DESKTOP_FILE}"

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "${APP_DIR}" || true
fi

echo "メニューへ登録しました: ${DESKTOP_FILE}"
