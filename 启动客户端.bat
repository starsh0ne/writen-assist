@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title AI Written Test Assist - Client

echo ==========================================
echo   AI Written Test Assist - Client
echo ==========================================
echo.

set "PY=.venv\Scripts\python.exe"

if not exist "%PY%" goto NO_VENV

echo [STEP] Checking client dependencies...
"%PY%" -c "import PySide6.QtWebEngineWidgets, httpx, mss" >nul 2>&1
if errorlevel 1 goto NO_DEPS

if /i "%~1"=="--check" goto CHECK_ONLY

echo [INFO] This script does NOT probe the server; settings page opens even if server is down.
echo [INFO] For service mode, enter service URL and license key on the Settings page.
echo.

echo [STEP] Excluding localhost from proxy...
set "NO_PROXY=127.0.0.1,localhost"
set "no_proxy=127.0.0.1,localhost"

echo [STEP] Starting client: python -m app.main
"%PY%" -m app.main
if errorlevel 1 goto APP_ERROR

echo [INFO] Client exited normally.
endlocal
exit /b 0

:CHECK_ONLY
echo [OK] Check mode: environment and dependencies OK. Client not started.
endlocal
exit /b 0

:NO_VENV
echo [ERROR] Virtual environment not found: .venv\Scripts\python.exe
echo [FIX] Run in project directory:
echo   python -m venv .venv
echo   .venv\Scripts\pip install -r requirements.txt
pause
endlocal
exit /b 1

:NO_DEPS
echo [ERROR] Client dependencies incomplete.
echo [FIX] Run manually: pip install -r requirements.txt
pause
endlocal
exit /b 1

:APP_ERROR
echo [ERROR] Client exited with error code: %ERRORLEVEL%
pause
endlocal
exit /b 1
