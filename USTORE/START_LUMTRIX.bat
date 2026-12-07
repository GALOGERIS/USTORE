@echo off
setlocal
chcp 65001 >nul
title USTORE v014
cd /d "%~dp0"
echo ================================================
echo        USTORE v014 - LOCAL START
echo ================================================
echo Запуск локального Mini App без туннеля...
start "USTORE SERVER" cmd /k call "%~dp0START_MINIAPP.bat"
timeout /t 4 /nobreak >nul
echo Запуск Telegram-бота...
call "%~dp0START_BOT.bat"
endlocal
