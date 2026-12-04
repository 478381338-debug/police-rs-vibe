@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0.."
if not exist logs mkdir logs
set "LOG=logs\yantai_nrt_gscloud.log"
call :rotate "%LOG%"
echo [%DATE% %TIME%] START mode=gscloud-inbox >> "%LOG%"
set OPENBLAS_NUM_THREADS=1
set OMP_NUM_THREADS=1
".venv\Scripts\python.exe" "scripts\yantai_nrt_daemon.py" --mode gscloud-inbox --once >> "%LOG%" 2>&1
set "RC=%ERRORLEVEL%"
echo [%DATE% %TIME%] EXIT=%RC% >> "%LOG%"
exit /b %RC%

:rotate
if not exist "%~1" goto :eof
for %%F in ("%~1") do if %%~zF LEQ 10485760 goto :eof
if exist "%~1.5" del /q "%~1.5"
for /L %%i in (4,-1,1) do (
  set /a "next=%%i+1"
  if exist "%~1.%%i" move /y "%~1.%%i" "%~1.!next!" >nul
)
move /y "%~1" "%~1.1" >nul
goto :eof