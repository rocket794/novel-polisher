@echo off
cd /d "%~dp0"
echo Pushing Novel Polisher 1.2.0 (all-in-one launcher) to GitHub...
git push -u origin main && git push origin v1.2.0 && echo PUSH OK
pause
