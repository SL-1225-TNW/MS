@echo off
setlocal
cd /d "%~dp0"
python -X utf8 -m ms.quotes refresh
if errorlevel 1 (
  echo Refresh failed. The last verified snapshot is retained. See data\quotes\failures.
  pause
  exit /b 1
)
start "" "%~dp0runs\market\index.html"
