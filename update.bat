@echo off
rem Updates yt-dlp, the PO token plugin and Kurigram in the project's .venv.
rem Run this every week or two. YouTube changes often and yt-dlp fixes ship constantly.
rem Restart run.bat afterwards to load the new versions.

setlocal
title Fetchling update
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] .venv not found. Run setup.ps1 first.
    pause
    exit /b 1
)

".venv\Scripts\python.exe" -m pip install -U "yt-dlp[default,curl-cffi]" bgutil-ytdlp-pot-provider gallery-dl kurigram
if errorlevel 1 (
    echo.
    echo [ERROR] Update failed. See the messages above.
    pause
    exit /b 1
)

echo.
echo Update finished. Restart run.bat to use the new versions.
pause
