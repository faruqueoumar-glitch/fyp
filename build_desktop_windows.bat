@echo off
setlocal
cd /d "%~dp0"

set "DJANGO_SETTINGS_MODULE=src.settings.dev"
set "PYTHONPATH=%CD%;%CD%\src"

call .venv\Scripts\python.exe manage.py collectstatic --noinput
if errorlevel 1 exit /b %errorlevel%

call .venv\Scripts\pyinstaller.exe --clean --noconfirm PharmaAuditOS.spec
if errorlevel 1 exit /b %errorlevel%

where iscc.exe >nul 2>&1
if errorlevel 1 (
  echo Inno Setup is not available. Install Inno Setup and ensure iscc.exe is on PATH.
  exit /b 2
)

iscc.exe PharmaAuditOS.iss
if errorlevel 1 exit /b %errorlevel%

echo Created dist\PharmaAuditOS_Setup.exe
