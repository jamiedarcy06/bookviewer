<#
Run the Bookviewer server unattended (e.g. a week of racing capture).

    .\scripts\racing.ps1 start     # start it in the background (keeps Windows awake)
    .\scripts\racing.ps1 restart   # pick up new code: the server restarts in ~5s
    .\scripts\racing.ps1 status    # is it up? last heartbeat, recent warnings, DB size
    .\scripts\racing.ps1 stop      # stop it for good

How it works: `start` launches a hidden supervisor that runs `python web.py
--keep-awake` and relaunches it whenever it exits (a crash, or a restart).
`restart` asks the server to flush its recording and exit (POST
/api/admin/shutdown: the +EV history's buffered traced ticks are written and
the run is marked stopped in the tape), killing it (by the PID web.py writes
to logs\web.pid) only if it doesn't answer or exit within 6 minutes; the
supervisor brings it straight back on whatever code is on disk. `stop` tells
the supervisor not to relaunch, then ends the server the same way.

Logs: logs\web.log (the app, rotated), logs\supervisor.log (starts/exits),
logs\web.console.log (the last run's raw console -- import errors land here).
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet("start", "restart", "stop", "status", "supervise")]
    [string]$Action = "status"
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Logs = Join-Path $Root "logs"
$WebPid = Join-Path $Logs "web.pid"
$SupPid = Join-Path $Logs "supervisor.pid"
$DogPid = Join-Path $Logs "ev_watchdog.pid"
$StopFlag = Join-Path $Logs "supervisor.stop"
$SupLog = Join-Path $Logs "supervisor.log"
$Console = Join-Path $Logs "web.console.log"
$ConsoleErr = Join-Path $Logs "web.console.err.log"
New-Item -ItemType Directory -Force $Logs | Out-Null

function Log($msg) {
    $line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    Add-Content -Path $SupLog -Value $line -Encoding utf8
}

# The live process behind a PID file, or $null -- only if it's still the
# expected program (a stale file can point at a reused PID).
function Get-Live($pidFile, $name) {
    if (-not (Test-Path $pidFile)) { return $null }
    $id = (Get-Content $pidFile -Raw).Trim()
    if (-not $id) { return $null }
    try { $p = Get-Process -Id ([int]$id) -ErrorAction Stop } catch { return $null }
    if ($p.ProcessName -notlike "$name*") { return $null }
    return $p
}

function Stop-Web($reason = "restart") {
    $web = Get-Live $WebPid "python"
    if ($web) {
        # Ask first: /api/admin/shutdown flushes the +EV history's buffered
        # traced ticks (up to 5 min of them, lost on a hard kill) and marks
        # the run stopped in the tape. Stop-Process can't be caught, so it's
        # only the fallback -- for a server that doesn't answer or doesn't
        # exit within 6 minutes: the flush goes to the HDD, and shutdown can
        # wait 120s for a cycle in flight, then up to 120s more behind a WAL
        # TRUNCATE (3 min was too short: killed mid-flush 2026-11-07 13:04).
        $asked = $false
        try {
            Invoke-WebRequest -Method Post -UseBasicParsing -TimeoutSec 10 `
                -Uri "http://127.0.0.1:4000/api/admin/shutdown?reason=$reason" | Out-Null
            $asked = $true
        } catch { Log "graceful shutdown request failed: $($_.Exception.Message)" }
        if ($asked -and $web.WaitForExit(360000)) {
            Log "web.py shut down cleanly ($reason)"
            return $true
        }
        if (-not $web.HasExited) {
            Log "web.py didn't exit cleanly; killing it"
            Stop-Process -Id $web.Id -Force
            $web.WaitForExit(15000) | Out-Null
        }
        return $true
    }
    return $false
}

switch ($Action) {
    "supervise" {
        Set-Content -Path $SupPid -Value $PID -Encoding ascii
        $python = (Get-Command python).Source
        Log "supervisor up (pid $PID), python = $python"
        # The +EV recording watchdog (scripts/ev_watchdog.py: ntfy push when
        # the server/recorder/depth feed stops). Its own process, outliving
        # web.py restarts -- it's what notices a server that doesn't come back.
        if (-not (Get-Live $DogPid "python")) {
            $dog = Start-Process -FilePath $python -ArgumentList "scripts\ev_watchdog.py" `
                -WorkingDirectory $Root -WindowStyle Hidden -PassThru
            Set-Content -Path $DogPid -Value $dog.Id -Encoding ascii
            Log "ev watchdog started (pid $($dog.Id))"
        }
        while ($true) {
            if (Test-Path $StopFlag) { Remove-Item $StopFlag -Force; break }
            Log "starting web.py"
            $p = Start-Process -FilePath $python -ArgumentList "web.py", "--keep-awake" `
                -WorkingDirectory $Root -NoNewWindow -PassThru `
                -RedirectStandardOutput $Console -RedirectStandardError $ConsoleErr
            $null = $p.Handle   # cache the handle now, or ExitCode reads empty later
            $p.WaitForExit()
            Log "web.py exited (code $($p.ExitCode))"
            if (Test-Path $StopFlag) { Remove-Item $StopFlag -Force; break }
            Start-Sleep -Seconds 5   # a crash loop can't spin hot
        }
        $dog = Get-Live $DogPid "python"
        if ($dog) { Stop-Process -Id $dog.Id -Force; Log "ev watchdog stopped" }
        Remove-Item $DogPid -Force -ErrorAction SilentlyContinue
        Log "supervisor stopped"
        Remove-Item $SupPid -Force -ErrorAction SilentlyContinue
    }

    "start" {
        if (Get-Live $SupPid "powershell") { Write-Host "Already running. Use 'restart' to pick up new code."; break }
        $other = Get-NetTCPConnection -LocalPort 4000 -State Listen -ErrorAction SilentlyContinue
        if ($other) {
            Write-Host "Something is already listening on port 4000 (pid $($other[0].OwningProcess)). Stop it first."
            break
        }
        Remove-Item $StopFlag -Force -ErrorAction SilentlyContinue
        Start-Process -FilePath "powershell.exe" -WindowStyle Hidden -ArgumentList `
            "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$PSCommandPath`"", "supervise"
        Write-Host "Started. Open http://127.0.0.1:4000  (status: .\scripts\racing.ps1 status)"
    }

    "restart" {
        if (-not (Get-Live $SupPid "powershell")) {
            Write-Host "Not running -- starting instead."
            & $PSCommandPath start
            break
        }
        if (Stop-Web "restart") { Write-Host "Restarting on the current code (recording flushed first)." }
        else { Write-Host "Server wasn't up; the supervisor will (re)start it in a few seconds." }
    }

    "stop" {
        $sup = Get-Live $SupPid "powershell"
        if ($sup) { New-Item -ItemType File -Force $StopFlag | Out-Null }
        $wasUp = Stop-Web "stop"
        # web.py can take a while to die (pending HDD writes): wait for the
        # supervisor to see the flag and exit, and never pull the flag out
        # from under a supervisor still waiting -- it would relaunch web.py
        # (caught 2026-11-06: removed after a fixed 20s, web.py died later,
        # the supervisor restarted it). It removes the flag itself.
        if ($sup) { $sup.WaitForExit(120000) | Out-Null }
        if (-not $sup -or $sup.HasExited) { Remove-Item $StopFlag -Force -ErrorAction SilentlyContinue }
        else { Write-Host "Supervisor still waiting on web.py; it will stop when web.py exits." }
        Write-Host ($(if ($sup -or $wasUp) { "Stopped." } else { "Wasn't running." }))
    }

    "status" {
        $sup = Get-Live $SupPid "powershell"
        $web = Get-Live $WebPid "python"
        Write-Host ("Supervisor : " + $(if ($sup) { "running (pid $($sup.Id))" } else { "NOT running" }))
        $dog = Get-Live $DogPid "python"
        Write-Host ("Watchdog   : " + $(if ($dog) { "running (pid $($dog.Id)), logs\ev_watchdog.log" } else { "NOT running (ntfy recording alerts off)" }))
        if ($web) {
            $up = (Get-Date) - $web.StartTime
            Write-Host ("Server     : running (pid {0}), up {1:%d}d {1:hh}h {1:mm}m" -f $web.Id, $up)
        } else { Write-Host "Server     : NOT running" }
        try {
            # The +EV board, not racing: reading /api/racing/* would START the
            # racing engine, which is opt-in now (web.py --racing).
            $o = Invoke-RestMethod -Uri "http://127.0.0.1:4000/api/ev?min_ev=1" -TimeoutSec 20
            foreach ($sp in $o.status.PSObject.Properties) {
                $bad = @($sp.Value.books.PSObject.Properties | Where-Object { $_.Value.error } | ForEach-Object { $_.Name })
                Write-Host ("Board      : {0} {1} matched; books failing now: {2}" -f $sp.Name.ToUpper(), $sp.Value.matches, $(if ($bad) { $bad -join ", " } else { "none" }))
            }
            Write-Host ("+EV        : {0} prices at >= 1%" -f @($o.rows).Count)
        } catch { Write-Host "Board      : no answer on http://127.0.0.1:4000" }
        $webLog = Join-Path $Logs "web.log"
        if (Test-Path $webLog) {
            $beat = Select-String -Path $webLog -Pattern "racing heartbeat" | Select-Object -Last 1
            if ($beat) { Write-Host "Heartbeat  : $($beat.Line)" }
            Write-Host "Recent warnings:"
            Select-String -Path $webLog -Pattern " WARNING | ERROR " | Select-Object -Last 5 |
                ForEach-Object { Write-Host ("  " + $_.Line.Substring(0, [Math]::Min(200, $_.Line.Length))) }
        }
        if (Test-Path $SupLog) { Write-Host "Supervisor log (last 3):"; Get-Content $SupLog -Tail 3 | ForEach-Object { Write-Host "  $_" } }
    }
}
