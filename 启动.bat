@echo off
chcp 65001 >nul
cd /d "%~dp0"

rem 1) Prefer bundled portable Python (portable package layout)
set "PY=%~dp0python\python.exe"

rem 2) Fall back to a local venv created per README
if not exist "%PY%" if exist "%~dp0venv\Scripts\python.exe" set "PY=%~dp0venv\Scripts\python.exe"

rem 3) Fall back to system Python on PATH
if not exist "%PY%" (
  python -c "import sys" >nul 2>nul
  if errorlevel 1 (
    echo [ERROR] Python not found.
    echo   Portable package : put Python at "%CD%\python\python.exe"
    echo   Source checkout  : create venv per README, then run  python app.py
    pause
    exit /b 1
  )
  set "PY=python"
)

echo PigHoush Chat Studio starting...
"%PY%" app.py

pause