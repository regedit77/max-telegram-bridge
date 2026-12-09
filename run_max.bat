@echo off
chcp 65001 > nul
title MAX -> Telegram Bridge
cd /d "%~dp0"

set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

:loop
echo [%date% %time%] Запуск main.py...
"%~dp0venv\Scripts\python.exe" -u main.py
echo [%date% %time%] main.py завершился (код %errorlevel%). Перезапуск через 5 секунд...
timeout /t 5 /nobreak > nul
goto loop