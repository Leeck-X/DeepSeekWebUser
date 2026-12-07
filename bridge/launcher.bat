@echo off
chcp 65001 >nul 2>&1
setlocal enabledelayedexpansion
cd /d "%~dp0"

title DeepSeek WebAgent Launcher
set "DS_WEB_URL=http://127.0.0.1:8788/v1"
set "DS_WEB_KEY=sk-webds"
set "PORT=8788"

where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] python not found. Install Python 3.8+ and add it to PATH.
    pause
    exit /b 1
)

:MENU
cls
echo ==========================================
echo    DeepSeek WebAgent Launcher
echo ==========================================
echo    1. Start gateway server.py in new window
echo    2. Start Agent interactive mode
echo    3. Run one-shot task
echo    4. One-click: start server, wait, then Agent
echo    5. Show tail of server.log
echo    6. Open Tk console (status + logs)
echo    7. Environment check (doctor.py)
echo    0. Exit
echo ==========================================
set "CH="
set /p "CH=Select: "
if "%CH%"=="" goto END
if "%CH%"=="1" goto START_SERVER
if "%CH%"=="2" goto START_AGENT
if "%CH%"=="3" goto RUN_TASK
if "%CH%"=="4" goto START_ALL
if "%CH%"=="5" goto VIEW_LOG
if "%CH%"=="6" goto OPEN_PANEL
if "%CH%"=="7" goto DOCTOR
if "%CH%"=="0" goto END
goto MENU

:START_SERVER
start "DeepSeek Gateway" cmd /k python server.py
echo Gateway started in new window on port %PORT%.
pause
goto MENU

:START_ALL
start "DeepSeek Gateway" cmd /k python server.py
echo Waiting for gateway...
set /a TRY=0
:WAITLOOP
set /a TRY+=1
call :WAIT_READY
if not errorlevel 1 goto READY
if !TRY! GEQ 30 (
    echo [WARN] Port not reachable after 30 tries.
    echo        Check gateway window and userscript panel status.
    pause
    goto MENU
)
goto WAITLOOP
:READY
echo Gateway is ready, starting Agent...
python agent.py --base "%DS_WEB_URL%" --key "%DS_WEB_KEY%"
pause
goto MENU

:START_AGENT
python agent.py --base "%DS_WEB_URL%" --key "%DS_WEB_KEY%"
pause
goto MENU

:RUN_TASK
set "TASK="
set /p "TASK=Enter task: "
if not defined TASK goto MENU
python agent.py --base "%DS_WEB_URL%" --key "%DS_WEB_KEY%" "%TASK%"
pause
goto MENU

:VIEW_LOG
if exist server.log (
    python -c "import io;print(''.join(io.open('server.log',encoding='utf-8',errors='replace').readlines()[-40:]))"
) else (
    echo No server.log yet.
)
pause
goto MENU

:OPEN_PANEL
start "DeepSeek Console" cmd /c panel.bat
goto MENU

:DOCTOR
python doctor.py
pause
goto MENU

:END
endlocal
exit /b 0

:WAIT_READY
timeout /t 2 >nul
python -c "import socket,sys; s=socket.socket(); s.settimeout(1); sys.exit(0 if s.connect_ex(('127.0.0.1',%PORT%))==0 else 1)"
exit /b %errorlevel%