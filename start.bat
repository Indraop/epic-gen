@echo off
setlocal
title Deadly Epic Gen
cd /d "%~dp0"

where python >nul 2>&1
if errorlevel 1 (
  echo ERROR: python not found on PATH. Run setup.bat first.
  pause
  exit /b 1
)

rem --- nothing to start first: main.py imports solver\solver.py and calls it
rem --- itself the moment a captcha appears. Its settings are in solver\config.json.
python main.py

echo.
echo Generator stopped.
pause
endlocal
