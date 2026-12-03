# Build mcroute.exe from a commit and drop it on the lab PC, which swaps it in
# within seconds once no route run is going.
#
# Runs by itself on every `git push` of main (deploy\hooks\pre-push).  By hand:
#   powershell -ExecutionPolicy Bypass -File .\deploy\deploy.ps1 [-Rev <sha>]
param([string] $Rev = "HEAD", [string] $LabPC = "1212RD13")
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
& "$here\build_exe.ps1" -Rev $Rev
$drop = "\\$LabPC\mcroute"
if (-not (Test-Path $drop)) { throw "$drop not reachable" }
# exe first (temp name + rename, so it is never seen half-written), version.txt
# LAST -- the lab PC watches version.txt, so it only fires on a complete exe.
Copy-Item "$here\dist\mcroute.exe" "$drop\mcroute.exe.part" -Force
Move-Item "$drop\mcroute.exe.part" "$drop\mcroute.exe" -Force
Copy-Item "$here\dist\version.txt" "$drop\version.txt" -Force
Write-Host "mcroute $(Get-Content $here\dist\version.txt) dropped on $drop -- lab PC restarts it within seconds (once idle)."
