@echo off
chcp 65001 >nul
title ProbePilot（智测领航）— AI 硬件调试桌面副驾
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src"
echo ============================================================
echo   ProbePilot（智测领航）正在启动独立桌面工作台...
echo   如首次使用，可直接在界面内加载 .eprj3 工程或内置 3 个案例
echo ============================================================
py -m probepilot app --port 8765
if errorlevel 1 (
    python -m probepilot app --port 8765
)
pause
