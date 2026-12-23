@echo off
rem Site Publisher 1.10 - starts the app: finds Python, then runs app\server.py
setlocal
title Site Publisher
cd /d "%~dp0"

set "PY="
py -3 -c "import sys" >nul 2>nul && set "PY=py -3"
if not defined PY (
  python -c "import sys" >nul 2>nul && set "PY=python"
)
if not defined PY goto nopython

%PY% "app\server.py" %*
if errorlevel 1 (
  echo.
  echo Site Publisher stopped with an error. The message is above.
  pause
)
goto :eof

:nopython
echo.
echo   Site Publisher needs Python, which is not on this computer yet.
echo.
where winget >nul 2>nul
if errorlevel 1 goto manual
choice /c YN /m "  Install Python now (free, about a minute)"
if errorlevel 2 goto :eof
winget install --id Python.Python.3.13 -e --accept-source-agreements --accept-package-agreements
echo.
echo   Done. Close this window, then open Site Publisher again.
pause
goto :eof

:manual
echo   Get it from https://www.python.org/downloads/ and tick "Add python.exe to PATH"
echo   while installing. Then open Site Publisher again.
pause
