@echo off
title Capital API Quote Bridge
cd /d "%~dp0"

echo ========================================================
echo   Capital API (SKCOM) Real-Time Quote Bridge
echo ========================================================
echo.

if not exist ".env" (
    echo [!] .env not found. Copying .env.example to .env ...
    copy /Y ".env.example" ".env" >nul
    echo     Please fill in CAPITAL_ID, CAPITAL_PASSWORD, and BRIDGE_TOKEN in Notepad, save, then run start_bridge.bat again.
    notepad ".env"
    pause
    exit /b 1
)

python --version >nul 2>&1
if errorlevel 1 (
    echo [X] Python 64-bit not found. Please install Python 3.10-3.12 64-bit with Add to PATH checked.
    pause
    exit /b 1
)

echo [1/3] Checking Python packages comtypes and pywin32 ...
python -c "import comtypes, pythoncom" >nul 2>&1
if errorlevel 1 (
    echo       Installing requirements.txt ...
    pip install -r requirements.txt
)

echo [2/3] Checking Cloudflare Tunnel cloudflared ...
where cloudflared >nul 2>&1
if not errorlevel 1 (
    echo       Starting cloudflared tunnel in a new window. Copy the https://xxxx.trycloudflare.com URL!
    start "Cloudflare Tunnel - Copy HTTPS URL" cmd /k "cloudflared tunnel --url http://127.0.0.1:8765"
) else (
    echo       [Tip] cloudflared not in PATH yet. Try reopening terminal or run:
    echo             winget install Cloudflare.cloudflared
)

echo [3/3] Starting Capital API Quote Bridge ...
echo.
python -X utf8 capital_bridge.py
pause
