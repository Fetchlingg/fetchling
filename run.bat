@echo off
rem Fetchling launcher: starts the PO token server (if installed and not running),
rem then runs the bot and restarts it automatically after any exit.
rem Close this window to stop the bot. Ctrl+C asks "Terminate batch job?" - answer Y.

setlocal EnableExtensions
title Fetchling
cd /d "%~dp0"

set "PY=%~dp0.venv\Scripts\python.exe"
set "POT=%~dp0bin\bgutil-pot.exe"

if not exist "%PY%" (
    echo [ERROR] .venv not found. Run setup.ps1 first.
    pause
    exit /b 1
)

if not exist "%~dp0.env" (
    echo [ERROR] .env not found. Run setup.ps1 to create it, then fill in BOT_TOKEN, API_ID, API_HASH, OWNER_ID.
    pause
    exit /b 1
)

if exist "%POT%" (
    tasklist /FI "IMAGENAME eq bgutil-pot.exe" 2>nul | find /I "bgutil-pot.exe" >nul
    if errorlevel 1 (
        echo [%date% %time%] Starting PO token server on 127.0.0.1:4416 ...
        start "" /min "%POT%" server --host 127.0.0.1 --port 4416
    ) else (
        echo [%date% %time%] PO token server already running.
    )
)

:loop
echo [%date% %time%] Starting bot...
"%PY%" -m bot
echo [%date% %time%] Bot exited with code %errorlevel%. Restarting in 5 seconds (close this window to stop)...
timeout /t 5 /nobreak >nul
goto loop
