@echo off
cd /d "%~dp0"
echo Pushing Novel Polisher 1.3.0 (reader pause fix and TV theme) to GitHub...
git push -u origin main && git push origin v1.3.0 && echo PUSH OK
pause
