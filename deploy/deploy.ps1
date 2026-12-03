# Run on the DEV PC after committing: push main to GitHub and to the lab PC.
# The lab PC picks it up within ~2 min and restarts the app once no run is going.
#
#   powershell -ExecutionPolicy Bypass -File .\deploy\deploy.ps1
param([switch] $LabOnly)
$repo = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
if ((git -C $repo status --porcelain --untracked-files=no)) { Write-Warning "uncommitted changes are NOT deployed (commit first)" }
if (-not $LabOnly) { git -C $repo push origin main; if ($LASTEXITCODE) { throw "push to GitHub failed" } }
git -C $repo push lab main
if ($LASTEXITCODE) { throw "push to the lab PC failed (is the 'lab' remote set? see deploy\README.md)" }
Write-Host "Pushed $(git -C $repo rev-parse --short HEAD). Lab PC updates within ~2 min (when idle)."
