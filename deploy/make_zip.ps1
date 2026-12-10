# Run on the DEV PC: builds mcroute_app.zip (Python copy of the app) for a shared
# PC that already has Python + Flask, e.g. 10.40.2.15.  On that PC put the zip in
# the app folder and double-click update_mcroute.cmd (first time: just unzip it).
#
#   powershell -ExecutionPolicy Bypass -File .\deploy\make_zip.ps1
param([string] $Out = "$env:USERPROFILE\Desktop\mcroute_app.zip")
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$app = Split-Path -Parent $here
$tmp = Join-Path $env:TEMP ("mcroute_zip_" + [guid]::NewGuid().ToString("N").Substring(0, 8))
New-Item -ItemType Directory $tmp | Out-Null
Copy-Item "$app\mcroute_gui.py", "$app\mcroute.py", "$app\mcast_lib.py", "$app\topology.py",
          "$app\boxes.csv", "$app\links.csv" $tmp
Copy-Item -Recurse "$app\templates" $tmp
Copy-Item "$here\start_mcroute.cmd", "$here\update_mcroute.cmd", "$here\update_mcroute.ps1" $tmp
Compress-Archive -Path "$tmp\*" -DestinationPath $Out -Force
Remove-Item -Recurse -Force $tmp
Write-Host "Zip ready: $Out"
