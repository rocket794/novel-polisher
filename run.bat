@echo off
cd /d "%~dp0"
title Novel Polisher
if "%POLISHER_PORT%"=="" set POLISHER_PORT=5050
set "PY=python"
if exist "%~dp0listen_env\Scripts\python.exe" set "PY=%~dp0listen_env\Scripts\python.exe"
echo Novel Polisher: open http://127.0.0.1:%POLISHER_PORT%
"%PY%" app.py
pause
