@echo off
cd /d "%~dp0"
if "%POLISHER_PORT%"=="" set POLISHER_PORT=5050
rem 1.3.5: start without a console window. Novel Polisher runs in the background with an icon by the clock
rem (right-click it to open or quit). Falls back to python.exe if pythonw.exe is missing.
set "PY=pythonw"
if exist "%~dp0listen_env\Scripts\pythonw.exe" set "PY=%~dp0listen_env\Scripts\pythonw.exe"
set "POLISHER_BACKGROUND=1"
start "" "%PY%" "%~dp0app.py"
exit /b
