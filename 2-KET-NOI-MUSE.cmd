@echo off
chcp 65001 >nul
title Kết nối Muse
set PYTHONUTF8=1
cd /d "%~dp0"
"muse2api\.venv\Scripts\python.exe" moonreel_win.py connect %*
if errorlevel 1 pause
if not "%~1"=="--no-browser" timeout /t 8 >nul 2>nul
