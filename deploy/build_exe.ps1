# Run on the DEV PC.  Builds mcroute.exe from a COMMIT (default HEAD) -- never
# from uncommitted edits: the commit is exported to a temp folder and built
# there.  The exe holds the GUI, its page, boxes.csv and links.csv, so the lab
# PC needs no Python and no git.
#
#   powershell -ExecutionPolicy Bypass -File .\deploy\build_exe.ps1 [-Rev <sha>]
#
# Needs PyInstaller here (py -m pip install pyinstaller).
# Output: deploy\dist\mcroute.exe + version.txt (the short sha)
param([string] $Rev = "HEAD")
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$out = "$repo\deploy\dist"
$work = "$env:TEMP\mcroute_build"
$src = "$work\src"
$sha = (git -C $repo rev-parse --short $Rev).Trim()
if ($LASTEXITCODE) { throw "unknown commit $Rev" }

if (Test-Path $src) { Remove-Item -Recurse -Force $src }
New-Item -ItemType Directory -Force $src | Out-Null
git -C $repo archive --format=tar -o "$work\src.tar" $sha
if ($LASTEXITCODE) { throw "git archive failed" }
& "$env:SystemRoot\System32\tar.exe" -xf "$work\src.tar" -C $src
if ($LASTEXITCODE) { throw "tar failed" }

# PyInstaller logs to stderr; run it through cmd so PowerShell 5.1 does not
# turn every INFO line into an error record.
$cmd = "cd /d `"$src`" && py -m PyInstaller --noconfirm --onefile --name mcroute --distpath `"$out`" --workpath `"$work\pyi`" --specpath `"$work`" " +
       "--add-data `"$src\templates;templates`" --add-data `"$src\boxes.csv;.`" --add-data `"$src\links.csv;.`" mcroute_gui.py 2>&1"
cmd /c $cmd | Select-String -Pattern "ERROR|Building EXE.*completed"
if ($LASTEXITCODE) { throw "PyInstaller failed" }
Set-Content "$out\version.txt" $sha -Encoding ascii
Write-Host "Built $out\mcroute.exe ($sha)"
