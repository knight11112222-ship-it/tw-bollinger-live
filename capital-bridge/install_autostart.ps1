# ==============================================================================
# Capital API Bridge: Silent Windowless Auto-Start Installer (v9.7.2)
# ==============================================================================
$ErrorActionPreference = "Stop"
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$vbs = Join-Path $dir "start_silent.vbs"
$taskName = "CapitalQuoteBridge"

# Refresh PATH from Windows registry so newly installed python/cloudflared are visible immediately
$machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
$env:Path = "$machinePath;$userPath"

Write-Host "========================================================" -ForegroundColor Cyan
Write-Host "  Capital API Silent Auto-Start Installer (v9.7.2)" -ForegroundColor Cyan
Write-Host "========================================================" -ForegroundColor Cyan

# 1. Stop any existing black-window bridge or old cloudflared tunnel on port 8765
Write-Host "[1/3] Stopping any running black-window bridge / cloudflared..."
Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
  Where-Object { $_.CommandLine -like "*capital_bridge.py*" -or $_.CommandLine -like "*cloudflared*8765*" } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 1

# 2. Register logon auto-start in Windows Startup folder (zero black window on logon)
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

Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue | Out-Null

# 3. Launch silently right now and wait up to 20s to verify Tunnel URL + SKCOM 3003
$logFile = Join-Path $dir "bridge.log"
if (Test-Path $logFile) { Remove-Item $logFile -Force -ErrorAction SilentlyContinue }

Write-Host "[3/3] Starting silent background service now..."
Start-Process -FilePath "wscript.exe" -ArgumentList "`"$vbs`"" -WorkingDirectory $dir

Write-Host "      Waiting for bridge + Cloudflare Tunnel to come online..." -ForegroundColor Yellow
$foundUrl = $null
for ($i = 0; $i -lt 25; $i++) {
  Start-Sleep -Seconds 1
  if (Test-Path $logFile) {
    $tail = Get-Content $logFile -Tail 50 -ErrorAction SilentlyContinue
    $m = $tail | Select-String -Pattern "https://[a-z0-9-]+\.trycloudflare\.com" | Select-Object -Last 1
    if ($m) {
      $foundUrl = $m.Matches[0].Value
      # Wait 2 extra seconds for KV registration & 3003 warm-up log line
      Start-Sleep -Seconds 2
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
  Write-Host "[!] Still starting or check bridge.log: $logFile" -ForegroundColor Yellow
}
if (Test-Path $logFile) {
  Write-Host ""
  Write-Host "--- Recent bridge.log ---" -ForegroundColor DarkGray
  Get-Content $logFile -Tail 15
}
