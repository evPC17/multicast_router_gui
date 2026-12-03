# Runs for ever on the lab PC (task "mcroute update", started at boot).  Every
# 5 s: has the dev PC dropped a new build (C:\mcroute\incoming\version.txt
# differs from the running one)?  Then wait until no route run is in progress,
# swap the exe, restart the app.  Never restarts mid-run (that would stop a live
# route between writes).  Keeps the previous exe as mcroute.prev.exe.
# Log: C:\mcroute\update.log
param([string] $Root = "C:\mcroute", [int] $Port = 5050, [int] $Every = 5)
$log = "$Root\update.log"
function Log($m) { Add-Content $log ("{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $m) }
function Ver($p) { if (Test-Path $p) { ((Get-Content $p -ErrorAction SilentlyContinue) -join "").Trim() } else { "" } }

$in = "$Root\incoming"
$app = "$Root\app"
$waiting = $null
Log "watcher started (running $(Ver "$app\version.txt"))"
while ($true) {
    Start-Sleep $Every
    try {
        $want = Ver "$in\version.txt"
        if (-not $want -or $want -eq (Ver "$app\version.txt") -or -not (Test-Path "$in\mcroute.exe")) { continue }

        try { $run = Invoke-RestMethod -TimeoutSec 5 "http://127.0.0.1:$Port/api/run" } catch { $run = $null }
        if ($run -and $run.running) {
            if ($waiting -ne $want) { Log "new $want waiting: a run is in progress"; $waiting = $want }
            continue
        }
        $waiting = $null

        Stop-ScheduledTask -TaskName "mcroute app"
        Get-Process mcroute -ErrorAction SilentlyContinue | Stop-Process -Force
        Start-Sleep 2
        if (Test-Path "$app\mcroute.exe") { Copy-Item "$app\mcroute.exe" "$app\mcroute.prev.exe" -Force }
        Copy-Item "$in\mcroute.exe" "$app\mcroute.exe" -Force
        Unblock-File "$app\mcroute.exe"
        Set-Content "$app\version.txt" $want -Encoding ascii
        Start-ScheduledTask -TaskName "mcroute app"
        Start-Sleep 8
        try { Invoke-RestMethod -TimeoutSec 5 "http://127.0.0.1:$Port/api/run" | Out-Null; Log "updated to $want, app restarted" }
        catch { Log "updated to $want but the app is NOT answering -- roll back: see deploy\README.md" }
    } catch { Log "error: $_" }
}
