@echo off
setlocal
chcp 65001 >nul
title LUMTRIX BOT
cd /d "%~dp0"

where py >nul 2>nul
if errorlevel 1 goto try_python
py -3 bot.py
goto finish

:try_python
where python >nul 2>nul
if errorlevel 1 goto python_missing
python bot.py
goto finish

:python_missing
echo Python не найден. Установите Python и включите Add Python to PATH.
pause
exit /b 1

:finish
if errorlevel 1 pause
endlocal
