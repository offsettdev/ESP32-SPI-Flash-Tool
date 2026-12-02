#!/usr/bin/env bash
# ============================================================
#  ESP32 SPI Flash Tool - Linux/Mac build script
#  Produces a native FlashTool binary in this same folder.
#  (Note: a binary built here only runs on the same OS you
#  build it on - it will NOT be a Windows .exe. To get a
#  Windows .exe, run build.bat on a Windows PC instead.)
# ============================================================
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE"

echo "[1/3] Installing/updating dependencies..."
python3 -m pip install -r requirements-build.txt

echo "[2/3] Building FlashTool with PyInstaller..."
python3 -m PyInstaller --noconfirm --onefile --windowed \
    --name FlashTool \
    --icon "$HERE/favicon.ico" \
    --add-data "$HERE/favicon.ico:." \
    --distpath "$HERE" \
    --workpath "$HERE/build" \
    --specpath "$HERE/build" \
    "$HERE/FlashTool.py"

echo "[3/3] Cleaning up temporary build files..."
rm -rf build

echo
echo "Done! ./FlashTool has been created in this folder."
