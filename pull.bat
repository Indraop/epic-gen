@echo off
setlocal
title Deadly Promo Puller
cd /d "%~dp0"

where python >nul 2>&1
if errorlevel 1 (
  echo ERROR: python not found on PATH. Run setup.bat first.
  pause
  exit /b 1
)

python puller.py

echo.
echo Puller stopped.
pause
endlocal
