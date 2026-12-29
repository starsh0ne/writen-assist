@echo off
setlocal EnableExtensions
REM Authenticode code signing helper (D-04). Pure ASCII + CRLF.
REM Usage: sign_client.bat "<path-to-exe>"
REM
REM Required environment variables (set only in the current build session):
REM   SIGNTOOL_PATH   full path to signtool.exe from the Windows SDK
REM   PFX_PATH        full path to the Authenticode .pfx certificate
REM   PFX_PASSWORD    PFX password (never echoed, never hardcoded here)
REM   TIMESTAMP_URL   RFC 3161 timestamp server URL
REM Do not print or persist PFX_PASSWORD in logs or build artifacts.

if "%~1"=="" goto USAGE

set "TARGET=%~1"
if not exist "%TARGET%" goto NO_TARGET

if not defined SIGNTOOL_PATH goto NO_SIGNTOOL
if not defined PFX_PATH goto NO_PFX
if not defined PFX_PASSWORD goto NO_PASSWORD
if not defined TIMESTAMP_URL goto NO_TIMESTAMP

if not exist "%SIGNTOOL_PATH%" goto NO_SIGNTOOL
if not exist "%PFX_PATH%" goto NO_PFX

echo [STEP] Authenticode signing target: "%TARGET%"
"%SIGNTOOL_PATH%" sign /f "%PFX_PATH%" /p "%PFX_PASSWORD%" /tr "%TIMESTAMP_URL%" /td sha256 /fd sha256 /v "%TARGET%"
if errorlevel 1 goto SIGN_FAILED
echo [OK] SIGN_SUCCESS
endlocal
exit /b 0

:USAGE
echo [ERROR] Missing target file argument.
echo [FIX] sign_client.bat "C:\path\to\AIWrittenTestAssist.exe"
endlocal
exit /b 1

:NO_TARGET
echo [ERROR] Target file not found: "%TARGET%"
endlocal
exit /b 1

:NO_SIGNTOOL
echo [ERROR] SIGNTOOL_PATH is missing or signtool.exe does not exist.
echo [FIX] Set SIGNTOOL_PATH to the Windows SDK signtool.exe path.
endlocal
exit /b 1

:NO_PFX
echo [ERROR] PFX_PATH is missing or the certificate file does not exist.
echo [FIX] Set PFX_PATH to the Authenticode .pfx file path.
endlocal
exit /b 1

:NO_PASSWORD
echo [ERROR] PFX_PASSWORD is not set.
echo [FIX] Set PFX_PASSWORD in the current build session only.
endlocal
exit /b 1

:NO_TIMESTAMP
echo [ERROR] TIMESTAMP_URL is not set.
echo [FIX] Set TIMESTAMP_URL to an RFC 3161 timestamp service URL.
endlocal
exit /b 1

:SIGN_FAILED
echo [ERROR] SIGN_FAILED: signtool returned a non-zero exit code.
endlocal
exit /b 1
