@echo off
setlocal
set "PY=D:\workbuddy-proj\writen-test-assist\.venv\Scripts\python.exe"
set "CTL=D:\workbuddy-proj\writen-test-assist\deploy\server_ctl.py"
if not exist "%PY%" exit /b 1
if not exist "%CTL%" exit /b 1
if "%~1"=="" goto USAGE
"%PY%" "%CTL%" %*
exit /b %ERRORLEVEL%
:USAGE
echo Usage: server_ctl.cmd ^<start^|stop^|restart^|status^>
exit /b 1
