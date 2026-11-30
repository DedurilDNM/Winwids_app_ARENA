#!/bin/bash
# Build the Windows app (AIDD.exe) on this server. AIDD then offers it in
# Settings → Apps → Download (and at /download/AIDD-Windows.zip).
#
#   bash deploy/build-desktop.sh
#
# Needs Node.js 18+ with npm and zip. Downloads Electron for Windows (~110 MB) once.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
command -v npm >/dev/null || { echo "npm is needed (Node.js 18+)"; exit 1; }
command -v zip >/dev/null || { echo "zip is needed: sudo apt-get install -y zip"; exit 1; }
cd "$ROOT/desktop"
npm ci --no-audit --no-fund || npm install --no-audit --no-fund
npm run build:win
OUT="${DOWNLOADS_ROOT:-$ROOT/server/data/downloads}"
mkdir -p "$OUT"
rm -f "$OUT/AIDD-Windows.tmp.zip"
(cd dist && zip -qr -9 "$OUT/AIDD-Windows.tmp.zip" AIDD-win32-x64)
mv -f "$OUT/AIDD-Windows.tmp.zip" "$OUT/AIDD-Windows.zip"
echo "Ready: $OUT/AIDD-Windows.zip — in AIDD: Settings → Apps → Download"
