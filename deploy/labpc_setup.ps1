# One-time setup of the lab PC.  No Python, no git, no internet needed.  Run in
# an ADMINISTRATOR PowerShell on the lab PC, from the kit folder (mcroute.exe +
# this script + labpc_update.ps1):
#
#   powershell -ExecutionPolicy Bypass -File .\labpc_setup.ps1 -PushUser "EVERTZ\pranjalc" -AllowFrom "10.40.4.12"
#
# Creates
#   C:\mcroute\app\mcroute.exe   the running app (its runs\ history lives next to it)
#   C:\mcroute\incoming          shared as \\<this PC>\mcroute -- the dev PC drops new builds here
#   task "mcroute app"           starts the GUI at boot, restarts it if it dies
#   task "mcroute update"        every 2 min: new exe dropped? -> wait for idle -> swap -> restart
#   firewall rule                TCP 5050 inbound, only from -AllowFrom
param(
    [Parameter(Mandatory = $true)] [string] $PushUser,   # account the dev PC copies as
    [string] $Root = "C:\mcroute",
    [int]    $Port = 5050,
    [string] $AllowFrom = "LocalSubnet"                  # or e.g. "10.40.4.12,10.40.4.13"
)
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not (Test-Path "$here\mcroute.exe")) { throw "mcroute.exe not found next to this script" }

# 1. app + drop folder
New-Item -ItemType Directory -Force "$Root\app", "$Root\incoming" | Out-Null
Copy-Item "$here\mcroute.exe" "$Root\app\mcroute.exe" -Force
Unblock-File "$Root\app\mcroute.exe"
if (Test-Path "$here\version.txt") { Copy-Item "$here\version.txt" "$Root\app\version.txt" -Force }
Copy-Item "$here\labpc_update.ps1" "$Root\labpc_update.ps1" -Force

# 2. share the drop folder so the dev PC can copy to \\<this PC>\mcroute
if (-not (Get-SmbShare -Name mcroute -ErrorAction SilentlyContinue)) {
    New-SmbShare -Name mcroute -Path "$Root\incoming" -ChangeAccess $PushUser | Out-Null
}
$acl = Get-Acl "$Root\incoming"
$acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($PushUser, "Modify", "ContainerInherit,ObjectInherit", "None", "Allow")))
Set-Acl "$Root\incoming" $acl

# 3. scheduled tasks, as SYSTEM so they run with nobody logged in
$set = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable
$sys = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$app = New-ScheduledTaskAction -Execute "$Root\app\mcroute.exe" -Argument "--host 0.0.0.0 --port $Port" -WorkingDirectory "$Root\app"
Register-ScheduledTask -TaskName "mcroute app" -Action $app -Trigger (New-ScheduledTaskTrigger -AtStartup) -Settings $set -Principal $sys -Force | Out-Null
$upd = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$Root\labpc_update.ps1`" -Root `"$Root`" -Port $Port"
$every = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 2)
Register-ScheduledTask -TaskName "mcroute update" -Action $upd -Trigger $every -Settings (New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew) -Principal $sys -Force | Out-Null

# 4. firewall
if (-not (Get-NetFirewallRule -DisplayName "mcroute $Port" -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -DisplayName "mcroute $Port" -Direction Inbound -Protocol TCP -LocalPort $Port -RemoteAddress ($AllowFrom -split ",") -Action Allow | Out-Null
}

Start-ScheduledTask -TaskName "mcroute app"
Start-Sleep 8
try { Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$Port/api/run" | Out-Null; Write-Host "OK: http://$env:COMPUTERNAME`:$Port" }
catch { Write-Warning "app did not answer yet -- check Task Scheduler > 'mcroute app'" }
Write-Host "Drop folder for the dev PC: \\$env:COMPUTERNAME\mcroute"
