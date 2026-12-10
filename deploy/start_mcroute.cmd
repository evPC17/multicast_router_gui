@echo off
rem Starts the mcroute GUI for everyone on port 5050. Keep this window open.
cd /d "%~dp0"
"%LOCALAPPDATA%\Programs\Python\Python39\python.exe" mcroute_gui.py --host 0.0.0.0 --port 5050
pause
