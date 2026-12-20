@echo off
rem Runner for Windows Task Scheduler (JobAgentDailySearch)
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
if not exist logs mkdir logs
set "PY=%~dp0venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" "%~dp0run_scheduled.py" >> "%~dp0logs\scheduled.log" 2>&1
