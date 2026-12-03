# Run every 2 min by the "mcroute update" task on the lab PC.  If the bare repo
# has a newer main than the running copy: wait until no route run is in progress,
# fast-forward, restart the app.  Never restarts mid-run (that would stop a live
# route between writes).  Log: C:\mcroute\update.log
param([string] $Root = "C:\mcroute", [int] $Port = 5050)
$log = "$Root\update.log"
function Log($m) { Add-Content $log ("{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $m) }

$app = "$Root\app"
git -C $app fetch -q origin 2>&1 | Out-Null
$have = (git -C $app rev-parse HEAD).Trim()
$want = (git -C $app rev-parse origin/main).Trim()
if ($have -eq $want) { exit 0 }

try { $run = Invoke-RestMethod -TimeoutSec 5 "http://127.0.0.1:$Port/api/run" } catch { $run = $null }
if ($run -and $run.running) { Log "new $($want.Substring(0,7)) waiting: a run is in progress"; exit 0 }

$out = git -C $app merge --ff-only origin/main 2>&1
if ($LASTEXITCODE) { Log "update to $($want.Substring(0,7)) FAILED: $out"; exit 1 }

if ((git -C $app diff --name-only $have $want) -contains "requirements.txt") {
    Log "requirements.txt changed -- copy new wheels and run pip by hand (no internet here)"
}
Stop-ScheduledTask -TaskName "mcroute app"
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like "*mcroute_gui.py*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-ScheduledTask -TaskName "mcroute app"
Log "updated $($have.Substring(0,7)) -> $($want.Substring(0,7)), app restarted"
