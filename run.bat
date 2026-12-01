@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Prepare the local development environment using README.md before starting Workbench.
    exit /b 1
)
".venv\Scripts\python.exe" -c "import app.main, uvicorn" || exit /b 1
start "" http://127.0.0.1:8000
".venv\Scripts\python.exe" -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-proxy-headers --ws none --no-access-log
pause
