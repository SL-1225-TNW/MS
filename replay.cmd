@echo off
setlocal
cd /d "%~dp0"
python -X utf8 -m ms replay
if errorlevel 1 (
  echo Replay failed. See data\failures.
  pause
  exit /b 1
)
start "" "%~dp0runs\vol20-v1\report.html"
