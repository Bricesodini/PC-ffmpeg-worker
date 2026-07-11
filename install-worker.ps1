$ErrorActionPreference = "Stop"

$WorkerDir = $PSScriptRoot
$TaskName = "OpenReviewWorker"
$WatchdogTaskName = "OpenReviewWorkerWatchdog"
$LogDir = Join-Path $WorkerDir "logs"
$VenvPython = Join-Path $WorkerDir ".venv\Scripts\python.exe"
$Requirements = Join-Path $WorkerDir "requirements.txt"
$IsAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator
)

if (-not (Test-Path $WorkerDir)) {
    throw "Worker directory introuvable: $WorkerDir"
}

if (-not (Test-Path $Requirements)) {
    throw "requirements.txt introuvable: $Requirements"
}

if (-not (Test-Path $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir | Out-Null
}

$Python = $null
foreach ($candidate in @("python", "py")) {
    $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
    if ($cmd) {
        $Python = $cmd.Source
        break
    }
}

if (-not $Python) {
    throw "Python introuvable sur ce PC"
}

if (-not (Test-Path $VenvPython)) {
    & $Python -m venv (Join-Path $WorkerDir ".venv")
}

& $VenvPython -m pip install -r $Requirements

function Test-WorkerHealthy {
    try {
        $Health = Invoke-RestMethod "http://127.0.0.1:8098/health" -TimeoutSec 3
        return ($Health.ok -eq $true -and $Health.worker -eq "openreview-ffmpeg-worker")
    }
    catch {
        return $false
    }
}

$CurrentUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$WorkerAction = New-ScheduledTaskAction -Execute (Join-Path $WorkerDir "start.bat")
$WatchdogScript = Join-Path $WorkerDir "watchdog-worker.ps1"
$WatchdogAction = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$WatchdogScript`""
$StartupDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup"
$RunKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
$FirewallRuleName = "OpenReview ffmpeg worker 8098"

if ($IsAdmin) {
    try {
        Get-NetFirewallRule -DisplayName $FirewallRuleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule -ErrorAction SilentlyContinue
        New-NetFirewallRule -DisplayName $FirewallRuleName -Direction Inbound -Action Allow -Protocol TCP -LocalPort 8098 -Profile Any | Out-Null
    }
    catch {
        Write-Warning "Impossible de configurer le firewall automatiquement: $($_.Exception.Message)"
    }

    $Trigger = New-ScheduledTaskTrigger -AtLogOn
    $WorkerSettings = New-ScheduledTaskSettingsSet -RestartCount 5 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable
    $WatchdogSettings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable
    $Principal = New-ScheduledTaskPrincipal -UserId $CurrentUser -LogonType Interactive -RunLevel Highest

    try {
        if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop
        }
        if (Get-ScheduledTask -TaskName $WatchdogTaskName -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $WatchdogTaskName -Confirm:$false -ErrorAction Stop
        }

        Register-ScheduledTask -TaskName $TaskName -Action $WorkerAction -Trigger $Trigger -Settings $WorkerSettings -Principal $Principal -ErrorAction Stop | Out-Null
        Register-ScheduledTask -TaskName $WatchdogTaskName -Action $WatchdogAction -Trigger $Trigger -Settings $WatchdogSettings -Principal $Principal -ErrorAction Stop | Out-Null
    }
    catch {
        $IsAdmin = $false
    }
}

if (-not $IsAdmin) {
    if (-not (Test-Path $StartupDir)) {
        New-Item -ItemType Directory -Path $StartupDir -Force | Out-Null
    }

    $StartupScript = Join-Path $StartupDir "OpenReviewWorkerWatchdog.bat"
    $StartupContent = @"
@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$WatchdogScript"
"@
    Set-Content -Path $StartupScript -Value $StartupContent -Encoding ASCII

    New-Item -Path $RunKey -Force | Out-Null
    Set-ItemProperty -Path $RunKey -Name "OpenReviewWorkerWatchdog" -Value "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$WatchdogScript`"" | Out-Null
}

if (-not (Test-WorkerHealthy)) {
    $watchdogTask = Get-ScheduledTask -TaskName $WatchdogTaskName -ErrorAction SilentlyContinue
    if ($watchdogTask) {
        try { Start-ScheduledTask -TaskName $WatchdogTaskName -ErrorAction Stop | Out-Null } catch {}
    }
    else {
        Start-Process -FilePath "powershell.exe" -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $WatchdogScript) -WorkingDirectory $WorkerDir -WindowStyle Hidden
    }

    Start-Sleep -Seconds 15
}

Invoke-RestMethod "http://127.0.0.1:8098/health" | ConvertTo-Json -Compress
