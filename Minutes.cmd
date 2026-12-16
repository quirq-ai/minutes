@echo off
setlocal
title Minutes
cd /d "%~dp0"
set "PYTHON=.venv\Scripts\python.exe"
if exist "%PYTHON%" goto packages

rem The speech packages lag behind the newest Python, so versions they support come first.
set "FOUND="
for %%P in ("py -3.13" "py -3.12" "py -3.14" "py -3.11" "py -3" "python") do (
  if not defined FOUND (
    %%~P -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul && set "FOUND=%%~P"
  )
)
if not defined FOUND (
  echo Minutes needs Python 3.11 to 3.14.
  echo Install it from https://www.python.org/downloads/ and open Minutes again.
  goto stopped
)
echo Setting up Minutes. This happens once and takes about a minute.
%FOUND% -m venv .venv || goto stopped

:packages
"%PYTHON%" -c "import av, numpy, starlette, uvicorn" >nul 2>nul && goto transcripts
"%PYTHON%" -m pip install --quiet --disable-pip-version-check --timeout 60 -r requirements.txt || goto stopped

:transcripts
"%PYTHON%" -c "import sys, importlib.util as u; sys.exit(u.find_spec('faster_whisper') is None)" >nul 2>nul && goto run
echo Adding transcripts. This happens once and can take a few minutes.
"%PYTHON%" -m pip install --quiet --disable-pip-version-check --timeout 60 -r requirements-transcripts.txt || echo Transcripts could not be added, so Minutes will try again next time. Recording works without them.

:run
"%PYTHON%" -m minutes %*
if not errorlevel 1 exit /b 0

:stopped
echo.
echo Minutes has stopped. If that was unexpected, the message above says why.
pause
exit /b 1
