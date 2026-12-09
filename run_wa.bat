@echo off
chcp 65001 > nul
title WhatsApp -> Telegram Bridge
cd /d "%~dp0"

set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

:loop
echo [%date% %time%] Запуск wa_bridge.py...
"%~dp0venv\Scripts\python.exe" -u wa_bridge.py
echo [%date% %time%] wa_bridge.py завершился (код %errorlevel%). Перезапуск через 5 секунд...
timeout /t 5 /nobreak > nul
goto loop