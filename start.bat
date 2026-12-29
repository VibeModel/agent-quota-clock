@echo off
setlocal
cd /d "%~dp0"
echo Agent Quota Clock
if exist ".venv\Scripts\python.exe" goto :deps
where py >nul 2>nul
if errorlevel 1 goto :fallback
py -3 -I -m venv .venv
if errorlevel 1 goto :fail
goto :deps
:fallback
python -I -m venv .venv
if errorlevel 1 goto :fail
:deps
".venv\Scripts\python.exe" -I -c "import sys,platform;sys.exit(not ((3,11) <= sys.version_info[:2] <= (3,14) and platform.machine().upper()=='AMD64' and sys.maxsize>2**32))"
if errorlevel 1 goto :fail
".venv\Scripts\python.exe" -I -m pip --isolated install --disable-pip-version-check --only-binary=:all: --require-hashes -r requirements.txt
if errorlevel 1 goto :fail
".venv\Scripts\python.exe" -I -m pip check
if errorlevel 1 goto :fail
".venv\Scripts\python.exe" -E -s -m backend.main %*
if errorlevel 1 goto :fail
exit /b 0
:fail
echo Startup failed. Check Windows x64 Python 3.11-3.14, pip and the error above.
pause
exit /b 1
