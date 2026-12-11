@echo off
chcp 65001 > nul
cd /d "%~dp0"

start "MAX -> Telegram Bridge" "%~dp0run_max.bat"
timeout /t 2 /nobreak > nul
start "WhatsApp -> Telegram Bridge" "%~dp0run_wa.bat"
timeout /t 2 /nobreak > nul
start "VK -> Telegram Bridge" "%~dp0run_vk.bat"