@echo off
setlocal
chcp 65001 >nul
title LUMTRIX MARKET - CHANGE BOT TOKEN
cd /d "%~dp0"

if not exist ".private" mkdir ".private"
if exist ".private\bot_token.txt" del /q ".private\bot_token.txt"
set "LUMTRIX_BOT_TOKEN="
set "TELEGRAM_BOT_TOKEN="

echo The saved LUMTRIX bot token was cleared.
echo Enter the new token in the next window.
call START_LUMTRIX.bat
endlocal
