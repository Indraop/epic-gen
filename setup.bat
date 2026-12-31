@echo off
setlocal
title Deadly Epic Gen - Setup
cd /d "%~dp0"

where python >nul 2>&1
if errorlevel 1 (
  echo ERROR: python not found on PATH. Install Python 3.10+ first.
  pause
  exit /b 1
)

echo Installing Python libraries...
python -m pip install --upgrade pip
python -m pip install --upgrade curl_cffi httpcloak colorama pystyle websockets
if errorlevel 1 (
  echo.
  echo ERROR: pip install failed. See the output above.
  pause
  exit /b 1
)

echo.
echo ===================================================================
echo   Python libraries installed.
echo ===================================================================
echo.

rem --- Node.js: the xal generator in xal\ runs on it ---------------------------
node -v >nul 2>&1 && (echo Node.js   : OK) || (echo Node.js   : NOT FOUND - install it from https://nodejs.org)

rem --- a browser for the captcha solver: Edge, Brave, or Chrome ---------------
python -c "import sys;sys.path.insert(0,'.');from solver.solver import find_browsers;b=find_browsers();print('Browser   : ' + (', '.join(b) if b else 'NOT FOUND - install Edge, Brave, or Chrome'))" 2>nul
if errorlevel 1 echo Browser   : could not check ^(solver\solver.py did not import^)

rem --- the STACK key the solver solves with ------------------------------------
python -c "import json,io;k=(json.load(io.open('solver/config.json',encoding='utf-8')).get('STACK_KEY') or '').strip();print('STACK key : ' + ('set' if k else 'EMPTY - put your stk_ key in solver\config.json'))" 2>nul

echo.
echo   Settings: config.json ^(features^), mails.json ^(mailboxes^),
echo             solver\config.json ^(the captcha solver^).
echo   Then run start.bat.
echo.
pause
endlocal
