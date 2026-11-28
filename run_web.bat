@echo off
REM The only Clipper entry point: start both brand dashboards, or: run_web.bat stop
cd /d "%~dp0"

set "PYW="
for /f "delims=" %%P in ('py -3.13 -c "import sys, pathlib; print(pathlib.Path(sys.executable).with_name('pythonw.exe'))" 2^>nul') do set "PYW=%%P"
if not defined PYW (
  for /f "delims=" %%P in ('py -3 -c "import sys, pathlib; print(pathlib.Path(sys.executable).with_name('pythonw.exe'))" 2^>nul') do set "PYW=%%P"
)
if not defined PYW (
  echo Python 3.13 was not found. >&2
  exit /b 1
)

start "" "%PYW%" "%~dp0run_web.pyw" %*
exit /b 0
