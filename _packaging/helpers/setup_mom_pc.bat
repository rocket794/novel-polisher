@echo off
setlocal
cd /d "%~dp0"
title Novel Polisher - one-time setup
set "MODEL=hf.co/mradermacher/Huihui-Mistral-Small-3.2-24B-Instruct-2506-abliterated-llamacppfixed-i1-GGUF:i1-Q4_K_S"
set "MODELNAME=Huihui-Mistral-Small-3.2-24B-Instruct-2506-abliterated-llamacppfixed-i1-GGUF:i1-Q4_K_S"

echo ============================================================
echo   Novel Polisher - one-time setup
echo ============================================================
echo.

where ollama >nul 2>nul
if errorlevel 1 (
  echo Ollama is NOT installed on this PC yet.
  echo.
  echo 1. Download and install Ollama for Windows from:
  echo      https://ollama.com/download/windows
  echo 2. When it is installed, run this setup_mom_pc.bat again.
  echo.
  choice /c YN /m "Open the Ollama download page now"
  if not errorlevel 2 start "" https://ollama.com/download/windows
  echo.
  pause
  exit /b 1
)

echo Ollama found. Checking for the language model...
ollama list 2>nul | findstr /C:"%MODELNAME%" >nul
if errorlevel 1 (
  echo.
  echo The model is not downloaded yet. Downloading now ^(about 14 GB, this can take a while^)...
  echo Do not close this window.
  echo.
  ollama pull %MODEL%
  if errorlevel 1 (
    echo.
    echo The download failed. Check the internet connection and that Ollama is running, then run this setup again.
    pause
    exit /b 1
  )
) else (
  echo The model is already installed.
)

echo.
echo Creating the "Novel Polisher" shortcut on the Desktop...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Desktop')+'\Novel Polisher.lnk'); $s.TargetPath='%~dp0NovelPolisher.exe'; $s.WorkingDirectory='%~dp0'; $s.Save()"
if errorlevel 1 (echo Could not create the shortcut. You can start NovelPolisher.exe directly.) else (echo Shortcut created.)

echo.
echo ============================================================
echo   All done! Double-click "Novel Polisher" on the Desktop.
echo ============================================================
pause
