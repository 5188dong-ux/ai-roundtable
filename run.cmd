@echo off
setlocal
cd /d "%~dp0"

if not exist providers.json if exist providers.example.json (
  copy /y providers.example.json providers.json >nul
  echo [setup] created providers.json - edit it and put your models in.
)
if not exist voices.json if exist voices.example.json copy /y voices.example.json voices.json >nul

set PORT=%1
if "%PORT%"=="" set PORT=8788

where python >nul 2>nul
if errorlevel 1 (
  echo [error] Python 3 not found. Install it from https://www.python.org/downloads/
  pause
  exit /b 1
)

echo [run] http://127.0.0.1:%PORT%   (close this window to stop)
start "" http://127.0.0.1:%PORT%
python server.py %PORT%
pause
