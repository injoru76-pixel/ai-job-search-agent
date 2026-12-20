@echo off
chcp 65001 >nul
title AI Job Search Agent
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1

echo ======================================================
echo            AI JOB SEARCH AGENT  v2.0
echo ======================================================

if not exist venv\Scripts\python.exe (
    echo [!] venv not found - creating...
    python -m venv venv
)

echo [*] Checking libraries (pip install)...
venv\Scripts\python.exe -m pip install -r requirements.txt --quiet --disable-pip-version-check

if not exist "%LOCALAPPDATA%\ms-playwright" (
    echo [*] Installing Playwright browser for HH applications...
    venv\Scripts\python.exe -m playwright install chromium
)

echo.
echo [OK] Starting web interface. Browser will open automatically.
echo [!] Do not close this window while the agent is running.
echo.
venv\Scripts\python.exe -m streamlit run app.py

if %ERRORLEVEL% NEQ 0 (
    echo.
    echo [X] Startup error, see messages above.
)
pause
