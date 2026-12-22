@echo off
rem Double-click this file to start.
cd /d "%~dp0"
set python=python
where /q py && set python=py
%python% download_queue.py %*
if errorlevel 9009 echo Python is missing. Install it from https://www.python.org/downloads/
echo.
pause
