@echo off
rem Updates this folder from mcroute_app.zip; waits for any route in progress first.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0update_mcroute.ps1" %*
pause
