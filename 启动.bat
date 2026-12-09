@echo off
chcp 65001 >nul
cd /d "%~dp0"

set "PY=%~dp0python\python.exe"
if not exist "%PY%" (
  echo [ERROR] Python not found: %PY%
  pause
  exit /b 1
)

echo PigHoush Chat Studio starting...
"%PY%" app.py

pause