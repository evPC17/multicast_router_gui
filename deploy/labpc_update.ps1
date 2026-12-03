# Run every 2 min by the "mcroute update" task on the lab PC.  If a new
# mcroute.exe was dropped in C:\mcroute\incoming: wait until no route run is in
# progress, swap it in, restart the app.  Never restarts mid-run (that would stop
# a live route between writes).  Keeps the previous exe as mcroute.prev.exe.
# Log: C:\mcroute\update.log
param([string] $Root = "C:\mcroute", [int] $Port = 5050)
$log = "$Root\update.log"
function Log($m) { Add-Content $log ("{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $m) }

$new = "$Root\incoming\mcroute.exe"
$cur = "$Root\app\mcroute.exe"
if (-not (Test-Path $new)) { exit 0 }
if ((Get-Item $new).LastWriteTime -gt (Get-Date).AddSeconds(-15)) { exit 0 }     # still being copied
if ((Test-Path $cur) -and (Get-FileHash $new).Hash -eq (Get-FileHash $cur).Hash) { exit 0 }
$ver = (Get-Content "$Root\incoming\version.txt" -ErrorAction SilentlyContinue) -join ""

try { $run = Invoke-RestMethod -TimeoutSec 5 "http://127.0.0.1:$Port/api/run" } catch { $run = $null }
if ($run -and $run.running) { Log "new $ver waiting: a run is in progress"; exit 0 }

Stop-ScheduledTask -TaskName "mcroute app"
Get-Process mcroute -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep 2
if (Test-Path $cur) { Copy-Item $cur "$Root\app\mcroute.prev.exe" -Force }
Copy-Item $new $cur -Force
Unblock-File $cur
Copy-Item "$Root\incoming\version.txt" "$Root\app\version.txt" -Force -ErrorAction SilentlyContinue
Start-ScheduledTask -TaskName "mcroute app"
Log "updated to $ver, app restarted"
