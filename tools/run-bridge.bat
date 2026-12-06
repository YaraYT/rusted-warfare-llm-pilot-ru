@echo off
rem Настоящий вход: запускает перестроенный контроллер, пять мест и быстрый слой; саму игру не запускает.
rem Автономная проверка: run-bridge.bat --offline-demo
cd /d "%~dp0..\bridge"
python -u pilot.py %*
pause
