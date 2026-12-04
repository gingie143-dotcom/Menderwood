@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

where python >nul 2>&1
if errorlevel 1 (
    echo [Error] Python not found in PATH. Install Python 3.11+ and try again.
    pause
    exit /b 1
)

if not "%~1"=="" (
    python manage.py %*
    exit /b %ERRORLEVEL%
)

python manage.py admin
if errorlevel 1 (
    echo.
    echo Admin panel exited with an error.
    pause
)
exit /b %ERRORLEVEL%
