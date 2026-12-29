@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title AI Written Test Assistant V1.0

echo ==========================================
echo   AI Written Test Assistant V1.0
echo ==========================================
echo.

set "PY=.venv\Scripts\python.exe"

if not exist "%PY%" goto NO_VENV

"%PY%" -c "import PySide6.QtWebEngineWidgets, httpx, mss" >nul 2>&1
if errorlevel 1 goto NO_DEPS

echo [OK] Environment ready.

if /i "%~1"=="--check" goto CHECK_ONLY

echo [INFO] Launching GUI...
"%PY%" -m app.main
if errorlevel 1 goto APP_ERROR
endlocal
exit /b 0

:CHECK_ONLY
echo [OK] Check mode: GUI not launched.
endlocal
exit /b 0

:NO_VENV
echo [ERROR] Virtual environment not found: .venv
echo [HOWTO] Run in this folder:
echo   python -m venv .venv
echo   .venv\Scripts\pip install -r requirements.txt
pause
endlocal
exit /b 1

:NO_DEPS
echo [INFO] Dependencies incomplete. Installing...
"%PY%" -m pip install -r requirements.txt
if errorlevel 1 goto DEPS_FAIL
echo [OK] Dependencies installed.
if /i "%~1"=="--check" goto CHECK_ONLY
echo [INFO] Launching GUI...
"%PY%" -m app.main
if errorlevel 1 goto APP_ERROR
endlocal
exit /b 0

:DEPS_FAIL
echo [ERROR] Dependency install failed. Check network or proxy.
pause
endlocal
exit /b 1

:APP_ERROR
echo.
echo [ERROR] Application exited with error. See messages above.
pause
endlocal
exit /b 1
