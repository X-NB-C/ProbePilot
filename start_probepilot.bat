@echo off
setlocal
title ProbePilot - AI Hardware Debug Copilot
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src"
echo ============================================================
echo   ProbePilot Desktop Workbench is starting...
echo   URL: http://127.0.0.1:8765
echo ============================================================
where py >nul 2>nul
if %errorlevel%==0 (
    py -m probepilot app --port 8765
) else (
    python -m probepilot app --port 8765
)
if %errorlevel% neq 0 (
    echo.
    echo [ERROR] ProbePilot failed to start. Check Python installation.
    pause
)
endlocal
