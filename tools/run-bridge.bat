@echo off
rem Запускает контроллер; по умолчанию автоматически поднимает Rusted Warfare с Java-агентом.
rem Автономная проверка: run-bridge.bat --offline-demo
cd /d "%~dp0..\bridge"
python -u pilot.py %*
pause
