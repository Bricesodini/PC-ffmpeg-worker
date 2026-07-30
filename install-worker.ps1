$ErrorActionPreference = "Stop"

$WorkerDir = $PSScriptRoot
$WorkerTaskName = "OpenReviewWorker"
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

if (-not $IsAdmin) {
    throw "Administrator rights are required to install the boot-start watchdog. Rerun install-worker.ps1 from an elevated PowerShell session."
}

if (-not (Test-Path $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir | Out-Null
}

$Python = $null
$PythonArgs = @()
foreach ($candidate in @(
    @{ Command = "py"; Args = @("-3.12") },
    @{ Command = "python"; Args = @() },
    @{ Command = "py"; Args = @() }
)) {
    $cmd = Get-Command $candidate.Command -ErrorAction SilentlyContinue
    if ($cmd) {
        $Python = $cmd.Source
        $PythonArgs = $candidate.Args
        break
    }
}

if (-not $Python) {
    throw "Python introuvable sur ce PC"
}

$TargetPythonVersion = "3.12"
if (Test-Path $VenvPython) {
    try {
        $CurrentVersion = (& $VenvPython -c "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')").Trim()
    }
    catch {
        $CurrentVersion = $null
    }
    if ($CurrentVersion -ne $TargetPythonVersion) {
        Remove-Item -Recurse -Force (Join-Path $WorkerDir ".venv")
    }
}

if (-not (Test-Path $VenvPython)) {
    & $Python @PythonArgs -m venv (Join-Path $WorkerDir ".venv")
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

$WatchdogScript = Join-Path $WorkerDir "watchdog-worker.ps1"
$WatchdogAction = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$WatchdogScript`""
$StartupTrigger = New-ScheduledTaskTrigger -AtStartup
$WatchdogSettings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable
$Principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$FirewallRuleName = "OpenReview ffmpeg worker 8098"

try {
    Get-NetFirewallRule -DisplayName $FirewallRuleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule -ErrorAction SilentlyContinue
    New-NetFirewallRule -DisplayName $FirewallRuleName -Direction Inbound -Action Allow -Protocol TCP -LocalPort 8098 -Profile Any | Out-Null
}
catch {
    Write-Warning "Impossible de configurer le firewall automatiquement: $($_.Exception.Message)"
}

try {
    if (Get-ScheduledTask -TaskName $WorkerTaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $WorkerTaskName -Confirm:$false -ErrorAction Stop
    }
    if (Get-ScheduledTask -TaskName $WatchdogTaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $WatchdogTaskName -Confirm:$false -ErrorAction Stop
    }

    Register-ScheduledTask -TaskName $WatchdogTaskName -Action $WatchdogAction -Trigger $StartupTrigger -Settings $WatchdogSettings -Principal $Principal -ErrorAction Stop | Out-Null
}
catch {
    throw "Impossible d'installer la tâche de démarrage SYSTEM: $($_.Exception.Message)"
}

if (-not (Test-WorkerHealthy)) {
    try { Start-ScheduledTask -TaskName $WatchdogTaskName -ErrorAction Stop | Out-Null } catch {}
    Start-Sleep -Seconds 15
}

Invoke-RestMethod "http://127.0.0.1:8098/health" | ConvertTo-Json -Compress
