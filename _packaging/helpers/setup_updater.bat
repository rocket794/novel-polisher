@echo off
cd /d "%~dp0"
title Novel Polisher - set up automatic updates
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup_updater.ps1" %*
