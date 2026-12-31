@echo off
chcp 65001 >nul
title 群益 API 毫秒級即時行情橋接
cd /d "%~dp0"

echo ========================================================
echo   ⚡ 群益 API (SKCOM) 即時行情橋接一鍵啟動器
echo ========================================================
echo.

if not exist ".env" (
    echo [!] 尚未建立 .env 設定檔，已自動複製 .env.example 為 .env
    copy /Y ".env.example" ".env" >nul
    echo     請先用記事本打開 .env 填入 CAPITAL_ID、CAPITAL_PASSWORD 與 BRIDGE_TOKEN，存檔後再重跑本檔！
    notepad ".env"
    pause
    exit /b 1
)

python --version >nul 2>&1
if errorlevel 1 (
    echo [X] 找不到 64 位元 Python，請先安裝 Python 3.10~3.12 (64-bit) 並勾選 Add to PATH
    pause
    exit /b 1
)

echo [1/3] 檢查 Python 套件 (comtypes, pywin32)...
python -c "import comtypes, pythoncom" >nul 2>&1
if errorlevel 1 (
    echo       自動安裝套件中...
    pip install -r requirements.txt
)

echo [2/3] 檢查 Cloudflare Tunnel (cloudflared)...
where cloudflared >nul 2>&1
if not errorlevel 1 (
    echo       偵測到 cloudflared！另開視窗啟動免費 HTTPS 通道（請複製視窗裡的 https://xxxx.trycloudflare.com）
    start "Cloudflare Tunnel (複製 https 網址貼到手機網頁)" cmd /k "cloudflared tunnel --url http://127.0.0.1:8765"
) else (
    echo       [提示] 尚未安裝 cloudflared；若要讓手機在外面連回家裡電腦，請執行：
    echo              winget install Cloudflare.cloudflared
    echo              然後開另一個視窗跑：cloudflared tunnel --url http://127.0.0.1:8765
)

echo [3/3] 啟動群益即時報價橋接...
echo.
python capital_bridge.py
pause
