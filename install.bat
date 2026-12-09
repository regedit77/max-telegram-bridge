@echo off
chcp 65001 > nul
title Установка MAX & WhatsApp -> Telegram Bridge
cd /d "%~dp0"

echo [1/3] Создание виртуального окружения Python...
python -m venv venv
if errorlevel 1 (
    echo ОШИБКА: Python не найден. Установите Python 3.10+ с галочкой "Add Python to PATH".
    pause
    exit /b 1
)

echo [2/3] Установка библиотек...
"%~dp0venv\Scripts\python.exe" -m pip install --upgrade pip
"%~dp0venv\Scripts\pip.exe" install -r requirements.txt

echo [3/3] Подготовка файла настроек .env...
if not exist ".env" (
    copy ".env.example" ".env" > nul
    echo Создан файл .env — откройте его в Блокноте и впишите токены и ID групп.
) else (
    echo Файл .env уже существует, пропускаю.
)

echo.
echo Готово! Заполните .env и запускайте start_all.bat.
pause