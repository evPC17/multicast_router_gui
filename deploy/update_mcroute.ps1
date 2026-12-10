# Update the Python copy of mcroute on a shared PC (e.g. 10.40.2.15) from
# mcroute_app.zip -- without ever stopping a route halfway.
#
#   1. Locks the app: no new run, unroute, source remove or port change may start
#      (people get "the app is being updated", and the page says so).
#   2. Waits for the run in progress, and any one-off write, to finish.
#   3. Stops the app (only the process on the port that is mcroute), keeps the
#      old files in .\prev, unzips the new ones over this folder, starts the app
#      again and checks it answers.
# Ctrl+C while waiting, or a wait longer than -MaxWaitMin (default 30), abandons
# the update and unlocks the app.
#
# Run from the app folder: double-click update_mcroute.cmd, or
#   powershell -ExecutionPolicy Bypass -File .\update_mcroute.ps1 [-Zip <path>] [-Port 5050] [-MaxWaitMin 30]
param([string] $Zip = "", [int] $Port = 5050, [double] $MaxWaitMin = 30)
$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
$base = "http://127.0.0.1:$Port"

function Say($m) { Write-Host ("{0}  {1}" -f (Get-Date -Format "HH:mm:ss"), $m) }
function Status { try { Invoke-RestMethod -TimeoutSec 5 "$base/api/run?since=1000000000" } catch { $null } }
function Drain([bool] $on) {
    Invoke-RestMethod -Method Post -TimeoutSec 5 -ContentType "application/json" `
        -Body (@{ on = $on } | ConvertTo-Json) "$base/api/drain"
}
function Listener {
    $c = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $c) { return $null }
    Get-CimInstance Win32_Process -Filter "ProcessId=$($c.OwningProcess)"
}

# ---- which zip ------------------------------------------------------------- #
if (-not $Zip) {
    $Zip = @("$here\mcroute_app.zip", "$env:USERPROFILE\Desktop\mcroute_app.zip",
             "$env:USERPROFILE\Downloads\mcroute_app.zip") |
        Where-Object { Test-Path $_ } |
        Sort-Object { (Get-Item $_).LastWriteTime } -Descending | Select-Object -First 1
}
if (-not $Zip -or -not (Test-Path $Zip)) {
    throw "mcroute_app.zip not found: put it in $here (or on the Desktop / in Downloads), or pass -Zip <path>"
}
Say "update from $Zip ($((Get-Item $Zip).LastWriteTime))"

$drained = $false
$updated = $false
try {
    # ---- lock, then wait for the run in progress -------------------------- #
    $proc = Listener
    if ($proc -and $proc.CommandLine -notmatch "mcroute") {
        throw "port $Port is held by something that is not mcroute (pid $($proc.ProcessId): $($proc.CommandLine)) -- not touching it"
    }
    if ($proc) {
        try { Drain $true | Out-Null; $drained = $true; Say "app locked: no new runs can start" }
        catch { Say "this copy has no update lock (older version): waiting for it to be idle only" }

        $shown = 0
        $t0wait = Get-Date
        while ($true) {
            $st = Status
            if (-not $st) { Say "the app stopped answering -- carrying on"; break }
            $busyWrites = [int]($st.writes)
            if (-not $st.running -and $busyWrites -eq 0) { break }
            if (((Get-Date) - $t0wait).TotalMinutes -gt $MaxWaitMin) {
                throw "gave up after waiting $MaxWaitMin min for the run to finish -- nothing was changed; run the update again later"
            }
            if ((Get-Date).Ticks - $shown -gt 15e7) {        # every 15 s
                if ($st.running) {
                    $t0 = if ($st.started) { ([DateTimeOffset]::FromUnixTimeSeconds([long]$st.started)).LocalDateTime.ToString("HH:mm") } else { "?" }
                    Say "waiting: a run by $($st.owner) since $t0 is in progress -- $($st.last)"
                } else { Say "waiting: $busyWrites one-off write(s) finishing" }
                $shown = (Get-Date).Ticks
            }
            Start-Sleep 3
        }
        if (-not $drained) {
            # no lock on the old copy: re-check right before stopping it
            $st = Status
            if ($st -and $st.running) { throw "a run started just now -- run the update again once it finishes" }
        }

        # ---- stop the app --------------------------------------------------- #
        $proc = Listener
        if ($proc) {
            if ($proc.CommandLine -notmatch "mcroute") { throw "port $Port is now held by pid $($proc.ProcessId), not mcroute" }
            Say "stopping the app (pid $($proc.ProcessId))"
            Stop-Process -Id $proc.ProcessId -Force
            for ($i = 0; $i -lt 20 -and (Listener); $i++) { Start-Sleep -Milliseconds 500 }
            if (Listener) { throw "port $Port still in use after stopping the app" }
        }
    } else { Say "the app is not running" }

    # ---- keep the old files, unzip the new ones --------------------------- #
    $prev = Join-Path $here "prev"
    if (Test-Path $prev) { Remove-Item -Recurse -Force $prev }
    New-Item -ItemType Directory $prev | Out-Null
    Get-ChildItem $here -File | Where-Object { $_.Extension -in ".py", ".csv", ".cmd", ".ps1" } |
        Copy-Item -Destination $prev
    if (Test-Path "$here\templates") { Copy-Item -Recurse "$here\templates" $prev }

    $tmp = Join-Path $env:TEMP ("mcroute_update_" + [guid]::NewGuid().ToString("N").Substring(0, 8))
    Expand-Archive -Path $Zip -DestinationPath $tmp
    # update_mcroute.cmd is the file running this: cmd reads it line by line, so
    # it is never overwritten from here (it only ever calls this script).
    Get-ChildItem $tmp | Where-Object { $_.Name -ne "update_mcroute.cmd" -and $_.Name -ne "mcroute_app.zip" } |
        Copy-Item -Destination $here -Recurse -Force
    if ((Test-Path "$tmp\update_mcroute.cmd") -and (Test-Path "$here\update_mcroute.cmd") -and
        (Get-FileHash "$tmp\update_mcroute.cmd").Hash -ne (Get-FileHash "$here\update_mcroute.cmd").Hash) {
        Copy-Item "$tmp\update_mcroute.cmd" "$here\update_mcroute.cmd.new" -Force
        Say "note: a newer update_mcroute.cmd is saved as update_mcroute.cmd.new -- rename it over the old one by hand"
    }
    Remove-Item -Recurse -Force $tmp
    $updated = $true
    Say "files replaced (old ones in $prev)"

    # ---- start it again --------------------------------------------------- #
    Start-Process -FilePath "$here\start_mcroute.cmd" -WorkingDirectory $here
    for ($i = 0; $i -lt 30 -and -not (Status); $i++) { Start-Sleep 1 }
    if (Status) { Say "UPDATED -- the app is running again on port $Port" }
    else {
        Say "!! the app is NOT answering on port $Port. Look at its window for the error."
        Say "   To go back: copy everything in $prev over this folder and run start_mcroute.cmd"
    }
} finally {
    if ($drained -and -not $updated) {
        try { Drain $false | Out-Null; Say "update abandoned -- the app is unlocked, routing works again" }
        catch { Say "update abandoned (could not unlock the app; restarting it also unlocks it)" }
    }
}
