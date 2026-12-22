@echo off
cd /d "%~dp0"
set "KB_BACKGROUND=1"

set "PYW="
if exist "%~dp0.venv\Scripts\pythonw.exe" set "PYW=%~dp0.venv\Scripts\pythonw.exe"
if not defined PYW (
  where pythonw >nul 2>nul
  if not errorlevel 1 set "PYW=pythonw"
)
if not defined PYW (
  echo pythonw.exe not found. Please install Python 3.9+ with Tcl/Tk and add it to PATH, or create .venv in this folder.
  pause
  exit /b 1
)

start "" "%PYW%" "%~dp0run.py"
