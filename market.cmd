@echo off
setlocal
cd /d "%~dp0"
if not exist "runs\market\index.html" (
  python -X utf8 -m ms.quotes render
  if errorlevel 1 (
    pause
    exit /b 1
  )
)
start "" "%~dp0runs\market\index.html"
