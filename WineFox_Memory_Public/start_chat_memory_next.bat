@echo off
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
  py winefox_local_next.py chat
) else (
  python winefox_local_next.py chat
)
echo.
pause
