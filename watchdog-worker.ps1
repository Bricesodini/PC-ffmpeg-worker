param(
    [string]$WorkerDir = $PSScriptRoot,
    [string]$TaskName = "OpenReviewWorker",
    [int]$Port = 8098,
    [int]$PollIntervalSec = 8,
    [int]$StartupGraceSec = 30,
    [string]$LogFile = (Join-Path $PSScriptRoot "logs\watchdog.log")
)

$ErrorActionPreference = "Stop"

$WorkerBat = Join-Path $WorkerDir "start.bat"
$HealthUrl = "http://127.0.0.1:$Port/health"

$logDir = Split-Path -Parent $LogFile
if (-not (Test-Path $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}

function Write-Log {
    param([string]$Message)
    $line = "{0} {1}" -f (Get-Date).ToString("s"), $Message
    Add-Content -Path $LogFile -Value $line
}

function Test-WorkerHealthy {
    try {
        $h = Invoke-RestMethod $HealthUrl -TimeoutSec 3
        return ($h.ok -eq $true)
    }
    catch {
        return $false
    }
}

function Get-WorkerPid {
    $c = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($c) { return [int]$c.OwningProcess }
    return $null
}

function Start-Worker {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($task) {
        try {
            Start-ScheduledTask -TaskName $TaskName -ErrorAction Stop | Out-Null
            return "task"
        }
        catch {
            return "task-busy"
        }
    }

    Start-Process -FilePath $WorkerBat -WorkingDirectory $WorkerDir -WindowStyle Hidden
    return "direct"
}

Write-Log "watchdog start worker_dir=$WorkerDir port=$Port task=$TaskName"
$unhealthyCount = 0
$graceUntil = (Get-Date).AddSeconds($StartupGraceSec)

while ($true) {
    $healthy = Test-WorkerHealthy
    if ($healthy) {
        $unhealthyCount = 0
        Start-Sleep -Seconds $PollIntervalSec
        continue
    }

    $unhealthyCount++
    $pid = Get-WorkerPid

    if ($pid -and $unhealthyCount -ge 3) {
        Write-Log "worker unhealthy pid=$pid -> kill"
        try { taskkill /F /PID $pid | Out-Null } catch {}
        Start-Sleep -Seconds 1
    }

    if ((Get-Date) -lt $graceUntil -and $unhealthyCount -lt 2) {
        Write-Log "worker not ready yet (grace) count=$unhealthyCount"
        Start-Sleep -Seconds $PollIntervalSec
        continue
    }

    $mode = Start-Worker
    Write-Log "worker start requested mode=$mode count=$unhealthyCount"

    $deadline = (Get-Date).AddSeconds(20)
    while ((Get-Date) -lt $deadline) {
        if (Test-WorkerHealthy) {
            Write-Log "worker healthy"
            $unhealthyCount = 0
            break
        }
        Start-Sleep -Seconds 2
    }

    Start-Sleep -Seconds $PollIntervalSec
}
