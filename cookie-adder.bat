@echo off
rem Drag a cookies file (Netscape .txt or Cookie-Editor .json) onto this file to send it to the bot on your server.
rem Set these two once:
set VM=user@your.server.ip
set BOTDIR=fetchling
if "%~1"=="" (echo Drag a cookies .txt or .json file onto this .bat & pause & exit /b 1)
rem The file goes straight into the bot's importer over SSH: no copy is left in /tmp,
rem and its name is never put into a command.
ssh %VM% "cd %BOTDIR% && ./cookie-adder.sh -" < "%~1"
if errorlevel 1 (echo Not saved. See the message above.) else (echo Done.)
pause
