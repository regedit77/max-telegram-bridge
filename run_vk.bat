@echo off
chcp 65001 > nul
title VK -> Telegram Bridge
cd /d "%~dp0"

set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

:loop
echo [%date% %time%] Запуск vk_bridge.py...
"%~dp0venv\Scripts\python.exe" -u vk_bridge.py
if %errorlevel% equ 2 (
    echo [%date% %time%] Ошибка авторизации VK! Обновите VK_TOKEN в .env и перезапустите батник.
    pause
    exit /b 2
)
echo [%date% %time%] vk_bridge.py завершился (код %errorlevel%). Перезапуск через 5 секунд...
timeout /t 5 /nobreak > nul
goto loop