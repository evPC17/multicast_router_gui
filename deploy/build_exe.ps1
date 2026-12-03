# Run on the DEV PC.  Builds mcroute.exe: the GUI, its page, boxes.csv and
# links.csv in one file -- the lab PC needs no Python and no git.
#
#   powershell -ExecutionPolicy Bypass -File .\deploy\build_exe.ps1
#
# Needs PyInstaller here (py -m pip install pyinstaller).  Output: deploy\dist\mcroute.exe
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$out = "$repo\deploy\dist"
$work = "$env:TEMP\mcroute_build"
Push-Location $repo
try {
    # PyInstaller logs to stderr; run it through cmd so PowerShell 5.1 does not
    # turn every INFO line into an error record.
    $cmd = "py -m PyInstaller --noconfirm --onefile --name mcroute --distpath `"$out`" --workpath `"$work`" --specpath `"$work`" " +
           "--add-data `"$repo\templates;templates`" --add-data `"$repo\boxes.csv;.`" --add-data `"$repo\links.csv;.`" mcroute_gui.py 2>&1"
    cmd /c $cmd | Select-String -Pattern "ERROR|completed successfully"
    if ($LASTEXITCODE) { throw "PyInstaller failed" }
} finally { Pop-Location }
$v = git -C $repo rev-parse --short HEAD
if (git -C $repo status --porcelain --untracked-files=no) { $v += "+uncommitted" }
Set-Content "$out\version.txt" $v
Write-Host "Built $out\mcroute.exe ($v)"
