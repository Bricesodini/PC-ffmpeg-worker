param(
    [string]$RepoDir = $PSScriptRoot,
    [string]$TaskName = "OpenReviewWorker",
    [string]$WatchdogTaskName = "OpenReviewWorkerWatchdog",
    [int]$Port = 8098,
    [int]$HealthTimeoutSec = 60,
    [switch]$TestRestartRecovery,
    [string]$TestFilePath = "\\bricesodini\Video_editing\Review\Safari\2026_07\BAB Guépards.mp4"
)

$ErrorActionPreference = "Stop"

function Get-WorkerPid {
    $c = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($c) { return [int]$c.OwningProcess }
    return $null
}

function Stop-OpenReviewProcesses {
    $patterns = @(
        "watchdog-worker.ps1",
        "start.bat",
        "uvicorn main:app",
        "python.exe -m uvicorn main:app",
        "pythonw.exe -m uvicorn main:app"
    )

    $procs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue
    foreach ($p in $procs) {
        $cmd = $p.CommandLine
        if (-not $cmd) { continue }
        $match = $false
        foreach ($pattern in $patterns) {
            if ($cmd.IndexOf($pattern, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
                $match = $true
                break
            }
        }
        if ($match) {
            try { taskkill /F /PID $p.ProcessId | Out-Null } catch {}
        }
    }
}

function Stop-WorkerNow {
    try { Stop-ScheduledTask -TaskName $WatchdogTaskName -ErrorAction SilentlyContinue | Out-Null } catch {}
    try { Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue | Out-Null } catch {}
    Start-Sleep -Seconds 1

    Stop-OpenReviewProcesses

    $workerPid = Get-WorkerPid
    if ($workerPid) {
        try { taskkill /F /PID $workerPid | Out-Null } catch {}
    }

    $deadline = (Get-Date).AddSeconds(20)
    while ((Get-Date) -lt $deadline) {
        if (-not (Get-WorkerPid)) { return }
        Start-Sleep -Milliseconds 500
    }
}

function Wait-Health([int]$TimeoutSec) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        try {
            $h = Invoke-RestMethod "http://127.0.0.1:$Port/health" -TimeoutSec 3
            if ($h.ok -eq $true) { return $h }
        }
        catch {
        }
        Start-Sleep -Seconds 2
    }
    throw "Worker non joignable sur /health après $TimeoutSec secondes"
}

Push-Location $RepoDir
try {
    Write-Host "== Stop worker actuel =="
    Stop-WorkerNow

    Write-Host "== Git pull =="
    git pull --ff-only

    Write-Host "== Reinstall worker =="
    .\install-worker.ps1

    Write-Host "== Start watchdog =="
    try { Start-ScheduledTask -TaskName $WatchdogTaskName -ErrorAction SilentlyContinue | Out-Null } catch {}

    Write-Host "== Wait health =="
    $health = Wait-Health -TimeoutSec $HealthTimeoutSec
    $health | ConvertTo-Json -Compress

    $principal = Get-ScheduledTask -TaskName $WatchdogTaskName | Select-Object -ExpandProperty Principal
    Write-Host ("Principal={0} LogonType={1} RunLevel={2}" -f $principal.UserId, $principal.LogonType, $principal.RunLevel)

    if ($TestRestartRecovery) {
        Write-Host "== Restart recovery test =="
        $beforePid = Get-WorkerPid
        if (-not $beforePid) { throw "PID introuvable pour le test de reprise" }
        taskkill /F /PID $beforePid | Out-Null
        Start-Sleep -Seconds 2
        $health2 = Wait-Health -TimeoutSec ([Math]::Max($HealthTimeoutSec, 90))
        $afterPid = Get-WorkerPid
        Write-Host ("Recovered health ok, pid_before={0} pid_after={1}" -f $beforePid, $afterPid)
    }

    if ($TestFilePath) {
        Write-Host "== Smoke test path endpoints =="
        .\test_worker_path.ps1 -FilePath $TestFilePath
    }
}
finally {
    Pop-Location
}
