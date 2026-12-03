# Run on the DEV PC after committing: build mcroute.exe and drop it on the lab PC.
# The lab PC swaps it in within ~2 min, once no route run is going.
#
#   powershell -ExecutionPolicy Bypass -File .\deploy\deploy.ps1            # build + drop
#   powershell -ExecutionPolicy Bypass -File .\deploy\deploy.ps1 -Push      # also git push to GitHub
param([string] $LabPC = "1212RD13", [switch] $Push)
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$repo = Split-Path -Parent $here
if (git -C $repo status --porcelain --untracked-files=no) { Write-Warning "uncommitted changes ARE in this build (commit them)" }
& "$here\build_exe.ps1"
$drop = "\\$LabPC\mcroute"
# copy under a temp name, then rename: the lab PC never sees a half-written exe
Copy-Item "$here\dist\mcroute.exe" "$drop\mcroute.exe.part" -Force
Copy-Item "$here\dist\version.txt" "$drop\version.txt" -Force
Move-Item "$drop\mcroute.exe.part" "$drop\mcroute.exe" -Force
Write-Host "Dropped $(Get-Content $here\dist\version.txt) on $drop. Lab PC updates within ~2 min (when idle)."
if ($Push) { git -C $repo push origin main; if ($LASTEXITCODE) { throw "push to GitHub failed" } }
