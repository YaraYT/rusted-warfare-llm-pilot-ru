@echo off
chcp 65001 >nul
set "PYTHONUTF8=1"
rem Запускает контроллер; по умолчанию автоматически поднимает Rusted Warfare с Java-агентом.
rem Автономная проверка: run-bridge.bat --offline-demo
set "ROOT=%~dp0.."
for %%I in ("%ROOT%") do set "ROOT=%%~fI"
where py >nul 2>nul
if not errorlevel 1 (
  py -3 -u "%ROOT%\bridge\pilot.py" %*
) else (
  python -u "%ROOT%\bridge\pilot.py" %*
)
pause
