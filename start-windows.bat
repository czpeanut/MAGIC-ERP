@echo off
setlocal
cd /d "%~dp0"

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY (
  echo [ERROR] Python not found. Install Python 3.10+ from https://www.python.org/downloads/
  echo         and check "Add python.exe to PATH" during setup.
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo First run: creating virtual environment and installing packages...
  %PY% -m venv .venv
  if errorlevel 1 goto fail
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  if errorlevel 1 goto fail
)

chcp 65001 >nul
set PYTHONIOENCODING=utf-8
".venv\Scripts\python.exe" serve.py %*
pause
exit /b 0

:fail
echo [ERROR] Setup failed. Check the network connection, delete the .venv folder and try again.
pause
exit /b 1
