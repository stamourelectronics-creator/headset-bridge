@echo off
title Headset Bridge
cd /d "%~dp0"
echo.
echo  Headset Bridge - first run installs everything (takes a minute).
echo.
where py >nul 2>nul
if errorlevel 1 (
  where python >nul 2>nul
  if errorlevel 1 (
    echo  Python is not installed. Get Python 3.11 or newer from https://www.python.org/downloads/
    echo  IMPORTANT: tick "Add python.exe to PATH" in the installer, then run this file again.
    pause
    exit /b 1
  )
  set PY=python
) else (
  set PY=py -3
)
if not exist ".venv\Scripts\python.exe" (
  echo  Creating private Python environment...
  %PY% -m venv .venv
)
call ".venv\Scripts\activate.bat"
python -m pip install --disable-pip-version-check -q --upgrade pip
python -m pip install --disable-pip-version-check -q -r requirements.txt
if errorlevel 1 (
  echo  Installing packages failed - check your internet connection and run again.
  pause
  exit /b 1
)
python bridge.py
pause
