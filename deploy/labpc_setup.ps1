# One-time setup of the lab PC (no internet needed).  Run in an ADMINISTRATOR
# PowerShell on the lab PC, from the folder holding this script, repo.bundle and
# wheels\  (see deploy\README.md):
#
#   powershell -ExecutionPolicy Bypass -File .\labpc_setup.ps1 -PushUser "EVERTZ\pranjalc"
#
# Creates
#   C:\mcroute\repo.git   bare repo, shared as \\<this PC>\mcroute -- the dev PC pushes here
#   C:\mcroute\app        the running copy (runs\ history lives in here, never touched by updates)
#   task "mcroute app"    starts the GUI at boot, restarts it if it dies
#   task "mcroute update" every 2 min: new commit pushed? -> wait for idle -> pull -> restart
#   firewall rule         TCP 5050 inbound, local subnet only
param(
    [Parameter(Mandatory = $true)] [string] $PushUser,   # account the dev PC pushes as
    [string] $Root = "C:\mcroute",
    [int]    $Port = 5050,
    [string] $AllowFrom = "LocalSubnet"                  # or e.g. "172.16.121.10,172.16.121.11"
)
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

$py = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $py -or $py -like "*WindowsApps*") { throw "Python not found. Install it 'for all users' with 'Add to PATH' ticked, then open a new PowerShell." }
Write-Host "python: $py ($(& $py -V))"
if (-not (Get-Command git -ErrorAction SilentlyContinue)) { throw "Git not found. Install Git for Windows first." }

# 1. packages, offline
& $py -m pip install --no-index --find-links "$here\wheels" -r "$here\requirements.txt"
if ($LASTEXITCODE) { throw "pip install failed" }

# 2. bare repo (push target) + running copy, both from the bundle
New-Item -ItemType Directory -Force $Root | Out-Null
if (-not (Test-Path "$Root\repo.git")) { git clone --bare "$here\repo.bundle" "$Root\repo.git"; if ($LASTEXITCODE) { throw "bare clone failed" } }
git -C "$Root\repo.git" config receive.denyNonFastForwards true
if (-not (Test-Path "$Root\app\.git")) { git clone "$Root\repo.git" "$Root\app"; if ($LASTEXITCODE) { throw "clone failed" } }
git config --system --add safe.directory "*"            # SYSTEM (the tasks) works on repos made by an admin

# 3. share the bare repo so the dev PC can push to \\<this PC>\mcroute
if (-not (Get-SmbShare -Name mcroute -ErrorAction SilentlyContinue)) {
    New-SmbShare -Name mcroute -Path "$Root\repo.git" -ChangeAccess $PushUser | Out-Null
}
$acl = Get-Acl "$Root\repo.git"
$acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($PushUser, "Modify", "ContainerInherit,ObjectInherit", "None", "Allow")))
Set-Acl "$Root\repo.git" $acl

# 4. scheduled tasks, as SYSTEM so they run with nobody logged in
$set = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable
$sys = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$app = New-ScheduledTaskAction -Execute $py -Argument ".\mcroute_gui.py --host 0.0.0.0 --port $Port" -WorkingDirectory "$Root\app"
Register-ScheduledTask -TaskName "mcroute app" -Action $app -Trigger (New-ScheduledTaskTrigger -AtStartup) -Settings $set -Principal $sys -Force | Out-Null
Copy-Item "$here\labpc_update.ps1" "$Root\labpc_update.ps1" -Force
$upd = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$Root\labpc_update.ps1`" -Root `"$Root`" -Port $Port"
$every = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 2)
Register-ScheduledTask -TaskName "mcroute update" -Action $upd -Trigger $every -Settings (New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew) -Principal $sys -Force | Out-Null

# 5. firewall
if (-not (Get-NetFirewallRule -DisplayName "mcroute $Port" -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -DisplayName "mcroute $Port" -Direction Inbound -Protocol TCP -LocalPort $Port -RemoteAddress ($AllowFrom -split ",") -Action Allow | Out-Null
}

Start-ScheduledTask -TaskName "mcroute app"
Start-Sleep 5
try { Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$Port/api/run" | Out-Null; Write-Host "OK: http://$env:COMPUTERNAME`:$Port" }
catch { Write-Warning "app did not answer yet -- check Task Scheduler > 'mcroute app'" }
Write-Host "Push target for the dev PC: \\$env:COMPUTERNAME\mcroute"
