@echo off
REM ============================================================
REM  ESP32 SPI Flash Tool - Windows build script
REM  Produces FlashTool.exe in this same folder.
REM  Run this once on a Windows PC with Python installed.
REM ============================================================

setlocal
cd /d "%~dp0"

echo.
echo [1/3] Installing/updating dependencies (pyserial, pyinstaller)...
python -m pip install -r requirements-build.txt
if errorlevel 1 goto :error

echo.
echo [2/3] Building FlashTool.exe with PyInstaller...
python -m PyInstaller --noconfirm --onefile --windowed ^
    --name FlashTool ^
    --icon "%~dp0favicon.ico" ^
    --add-data "%~dp0favicon.ico;." ^
    --distpath "%~dp0." ^
    --workpath "%~dp0build" ^
    --specpath "%~dp0build" ^
    "%~dp0FlashTool.py"
if errorlevel 1 goto :error

echo.
echo [3/3] Cleaning up temporary build files...
rmdir /s /q build 2>nul

echo.
echo ============================================================
echo  Done! FlashTool.exe has been created in this folder.
echo ============================================================
pause
exit /b 0

:error
echo.
echo Build failed - see the messages above.
pause
exit /b 1
