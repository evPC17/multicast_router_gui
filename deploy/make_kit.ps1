# Run on the DEV PC (the one with internet).  Builds the folder you carry to the
# lab PC: the repo as a single bundle file, the Python packages as wheels, and
# the setup scripts.
#
#   powershell -ExecutionPolicy Bypass -File .\deploy\make_kit.ps1
#
# The lab PC must run the SAME Python minor version as this PC (wheels are
# built per version).
param([string] $Out = "$env:USERPROFILE\Desktop\mcroute_kit")
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
New-Item -ItemType Directory -Force "$Out\wheels" | Out-Null

git -C $repo bundle create "$Out\repo.bundle" main
if ($LASTEXITCODE) { throw "git bundle failed" }
py -m pip download -r "$repo\requirements.txt" -d "$Out\wheels"
if ($LASTEXITCODE) { throw "pip download failed" }
Copy-Item "$repo\requirements.txt", "$repo\deploy\labpc_setup.ps1", "$repo\deploy\labpc_update.ps1" $Out -Force

Write-Host "Kit ready: $Out   (python here: $(py -V))"
Write-Host "Also copy the Python installer for that exact version and Git for Windows."
