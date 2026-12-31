# ==============================================================================
# 群益 API 橋接：一鍵設定「開機背景無黑框自動啟動」＋ 立即切換背景執行
# ==============================================================================
$ErrorActionPreference = "Stop"
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$vbs = Join-Path $dir "start_silent.vbs"
$taskName = "CapitalQuoteBridge"

Write-Host "========================================================" -ForegroundColor Cyan
Write-Host "  Capital API Silent Auto-Start Installer" -ForegroundColor Cyan
Write-Host "========================================================" -ForegroundColor Cyan

# 1. Stop any existing black-window bridge or old cloudflared tunnel on port 8765
Write-Host "[1/3] Stopping any running black-window bridge / cloudflared..."
Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
  Where-Object { $_.CommandLine -like "*capital_bridge.py*" -or $_.CommandLine -like "*cloudflared*8765*" } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 1

# 2. Register logon auto-start in Windows Startup folder (works without UAC admin hassle AND runs in user desktop session for COM!)
Write-Host "[2/3] Installing Windows Startup shortcut (zero black window on logon)..."
$startupDir = [Environment]::GetFolderPath("Startup")
$lnkPath = Join-Path $startupDir "$taskName.lnk"
$wsh = New-Object -ComObject WScript.Shell
$sc = $wsh.CreateShortcut($lnkPath)
$sc.TargetPath = "wscript.exe"
$sc.Arguments = "`"$vbs`""
$sc.WorkingDirectory = $dir
$sc.Description = "Capital API Real-Time Quote Bridge (Silent Background)"
$sc.Save()

# Also remove any stale scheduled task with same name to avoid duplicates
Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue | Out-Null

# 3. Launch silently right now and wait up to 15s to verify Tunnel URL auto-registration
Write-Host "[3/3] Starting silent background service now..."
Start-Process -FilePath "wscript.exe" -ArgumentList "`"$vbs`"" -WorkingDirectory $dir

$logFile = Join-Path $dir "bridge.log"
Write-Host "      Waiting for bridge + Cloudflare Tunnel to come online..." -ForegroundColor Yellow
$foundUrl = $null
for ($i = 0; $i -lt 20; $i++) {
  Start-Sleep -Seconds 1
  if (Test-Path $logFile) {
    $tail = Get-Content $logFile -Tail 40 -ErrorAction SilentlyContinue
    $m = $tail | Select-String -Pattern "https://[a-z0-9-]+\.trycloudflare\.com" | Select-Object -Last 1
    if ($m) {
      $foundUrl = $m.Matches[0].Value
      break
    }
  }
}

Write-Host ""
if ($foundUrl) {
  Write-Host "[OK] Silent background service is LIVE! (Zero black windows!)" -ForegroundColor Green
  Write-Host "     Current Tunnel URL : $foundUrl" -ForegroundColor Green
  Write-Host "     Startup Shortcut   : $lnkPath" -ForegroundColor Gray
  Write-Host "     Log File           : $logFile" -ForegroundColor Gray
} else {
  Write-Host "[!] Service started in background. Check log for details: $logFile" -ForegroundColor Yellow
}
if (Test-Path $logFile) {
  Write-Host ""
  Write-Host "--- Recent bridge.log ---" -ForegroundColor DarkGray
  Get-Content $logFile -Tail 12
}
