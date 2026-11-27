@echo off
setlocal
cd /d "%~dp0"

if not "%~1"=="" (
  py -3 "%~dp0toggle_proxy.py" %*
  exit /b %ERRORLEVEL%
)

where pyw >nul 2>&1
if %ERRORLEVEL%==0 (
  start "" pyw -3 "%~dp0toggle_proxy.py"
  exit /b 0
)

where pythonw >nul 2>&1
if %ERRORLEVEL%==0 (
  start "" pythonw "%~dp0toggle_proxy.py"
  exit /b 0
)

py -3 "%~dp0toggle_proxy.py"
exit /b %ERRORLEVEL%
