@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul 2>&1
title DeepSeek Web 网关 · 状态与日志台

where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] 未找到 python。请安装 Python 3.8+ 并加入 PATH。
    pause
    exit /b 1
)

python panel.py
if errorlevel 1 (
    echo.
    echo [ERROR] 控制台启动失败。若提示缺少 tkinter，请安装带 Tcl/Tk 的 Python。
    pause
)
endlocal
