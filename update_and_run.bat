@echo off
cd /d "%~dp0"
if "%POLISHER_PORT%"=="" set POLISHER_PORT=5050
set "PY=pythonw"
if exist "%~dp0listen_env\Scripts\pythonw.exe" set "PY=%~dp0listen_env\Scripts\pythonw.exe"
rem Checks GitHub for a newer version, then starts Novel Polisher (like run.bat). Settings: update_settings.json
rem 1.3.5: runs without a console window (the setup page is in the browser; --console still opens a console).
rem The next line must stay the LAST line and on ONE line: the updater may replace this file while it runs.
start "" "%PY%" "%~dp0updater.py" %* & exit /b
