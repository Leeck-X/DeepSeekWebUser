@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul 2>&1
python server.py
if errorlevel 1 (
    echo.
    echo [ERROR] Python not found or server exited with an error.
    echo Install Python 3.8+ and make sure "python" is available in PATH.
)
pause
