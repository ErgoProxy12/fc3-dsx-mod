@echo off
REM Build FC3-DSX-Mod.exe (tray app) on Windows. Needs Python 3.10+ installed.
REM Output: dist\FC3-DSX-Mod.exe  -- one self-contained file (config.json is bundled inside).
REM Messages are in English on purpose (cmd garbles Cyrillic in .bat files).
setlocal

set "PY="
where py        >nul 2>nul && set "PY=py"
if not defined PY ( where python  >nul 2>nul && set "PY=python" )
if not defined PY ( where python3 >nul 2>nul && set "PY=python3" )

if not defined PY (
    echo.
    echo [ERROR] Python not found.
    echo Install Python 3.10+ from: https://www.python.org/downloads/
    echo IMPORTANT: tick "Add Python to PATH" during install, then run this again.
    echo.
    pause
    exit /b 1
)

echo Using Python launcher: %PY%
echo.

%PY% -m pip install --upgrade pip
%PY% -m pip install pymem pystray pillow pyinstaller
if errorlevel 1 (
    echo.
    echo [ERROR] pip install failed. Check internet / Python install.
    pause
    exit /b 1
)

%PY% -m PyInstaller --onefile --noconsole --name FC3-DSX-Mod --add-data "config.json;." fc3_dsx_mod.py

if not exist "dist\FC3-DSX-Mod.exe" goto :buildfail
echo.
echo [OK] Done. Single file: dist\FC3-DSX-Mod.exe
echo Double-click it - it runs in the system tray near the clock.
goto :end

:buildfail
echo.
echo [ERROR] Build failed - see PyInstaller messages above.

:end
echo.
pause
