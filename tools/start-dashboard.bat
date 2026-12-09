@echo off
chcp 65001 >nul
set "PYTHONUTF8=1"
setlocal
set "ROOT=%~dp0.."
for %%I in ("%ROOT%") do set "ROOT=%%~fI"
where py >nul 2>nul
if not errorlevel 1 (
  start "Rusted Warfare LLM Pilot RU Dashboard" /D "%ROOT%" py -3 bridge\webui.py
) else (
  where python >nul 2>nul
  if errorlevel 1 (
    echo [ОШИБКА] Python 3.11+ не найден.
    exit /b 1
  )
  start "Rusted Warfare LLM Pilot RU Dashboard" /D "%ROOT%" python bridge\webui.py
)
timeout /t 2 /nobreak >nul
start "" http://127.0.0.1:8765
endlocal
