@echo off
setlocal
chcp 65001 >nul
title USTORE LOCAL SERVER
cd /d "%~dp0"
where py >nul 2>nul
if not errorlevel 1 goto use_py
where python >nul 2>nul
if errorlevel 1 goto python_missing
python miniapp_host.py
goto finish
:use_py
py -3 miniapp_host.py
goto finish
:python_missing
echo Python не найден. Установите Python 3.10+ и включите Add Python to PATH.
pause
exit /b 1
:finish
if errorlevel 1 pause
endlocal
