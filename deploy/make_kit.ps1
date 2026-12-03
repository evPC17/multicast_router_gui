# Run on the DEV PC.  Builds the folder you carry to the lab PC once:
# mcroute.exe + the two lab-PC scripts.  Nothing else is needed there.
#
#   powershell -ExecutionPolicy Bypass -File .\deploy\make_kit.ps1
param([string] $Out = "$env:USERPROFILE\Desktop\mcroute_kit")
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
& "$here\build_exe.ps1"
New-Item -ItemType Directory -Force $Out | Out-Null
Copy-Item "$here\dist\mcroute.exe", "$here\dist\version.txt", "$here\labpc_setup.ps1", "$here\labpc_update.ps1" $Out -Force
Write-Host "Kit ready: $Out"
