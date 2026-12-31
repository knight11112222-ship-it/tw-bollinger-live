@echo off
title Stop Capital Bridge
echo Stopping Capital API Quote Bridge and cloudflared tunnel...
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*capital_bridge.py*' -or $_.CommandLine -like '*cloudflared*8765*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
echo Done!
pause
