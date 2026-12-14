@echo off
cd /d "%~dp0"
title Novel Polisher
if "%POLISHER_PORT%"=="" set POLISHER_PORT=5050
set "PY=python"
if exist "%~dp0listen_env\Scripts\python.exe" set "PY=%~dp0listen_env\Scripts\python.exe"
rem Checks GitHub for a newer version, then starts Novel Polisher (like run.bat). Settings: update_settings.json
rem The next line must stay the LAST line and on ONE line: the updater may replace this file while it runs.
"%PY%" "%~dp0updater.py" %* & pause & exit /b
