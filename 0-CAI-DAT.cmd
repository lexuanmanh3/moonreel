@echo off
setlocal
cd /d "%~dp0"
echo === Cai dat MoonReel (chay 1 lan) ===
where python >nul 2>nul || (echo Thieu Python 3 & goto loi)
where node >nul 2>nul || (echo Thieu Node.js 20.9 tro len & goto loi)
where ffmpeg >nul 2>nul || (echo Thieu ffmpeg & goto loi)
python -m venv muse2api\.venv || goto loi
muse2api\.venv\Scripts\python.exe -m pip install -r muse2api\requirements.txt || goto loi
python -m venv analyzer-venv || goto loi
analyzer-venv\Scripts\python.exe -m pip install -r app\moonreel-studio\services\video-analyzer\requirements.txt || goto loi
call npm install --prefix pg-goi @embedded-postgres/windows-x64 || goto loi
cd app\moonreel-studio
call npx -y pnpm@9.15.3 install --frozen-lockfile || goto loi
echo.
echo Xong. Chay 1-MO-MOONREEL.cmd, sau do 2-KET-NOI-MUSE.cmd de dang nhap Muse.
pause
exit /b 0
:loi
echo CAI DAT LOI. Chup man hinh nay de kiem tra.
pause
exit /b 1
