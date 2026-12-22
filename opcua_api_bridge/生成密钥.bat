@echo off
rem Generate SECRET_KEY and write it into .env (runs gen_secret_key.py).
rem Keep this file pure ASCII. File name may be Chinese; content must not.
cd /d "%~dp0"
set "PYEXE="
if exist "%~dp0venv\Scripts\python.exe" set "PYEXE=%~dp0venv\Scripts\python.exe"
if exist "%~dp0.venv\Scripts\python.exe" set "PYEXE=%~dp0.venv\Scripts\python.exe"
if not defined PYEXE (
  where python >nul 2>nul && set "PYEXE=python"
)
if not defined PYEXE (
  echo [ERROR] Python not found. Install Python 3.13 first ^(tick "Add Python to PATH"^), then run this again.
  echo.
  pause
  exit /b 1
)
"%PYEXE%" "%~dp0scripts\gen_secret_key.py" --write
echo.
pause
