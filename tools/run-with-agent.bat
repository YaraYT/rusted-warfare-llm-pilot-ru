
@echo off
chcp 65001 >nul
set "PYTHONUTF8=1"
setlocal

set "ROOT=%~dp0.."
for %%I in ("%ROOT%") do set "ROOT=%%~fI"

if not defined GAME_DIR (
  where py >nul 2>nul
  if not errorlevel 1 (
    for /f "usebackq delims=" %%G in (`py -3 "%ROOT%\bridge\pilot.py" --print-game-dir`) do set "GAME_DIR=%%G"
  ) else (
    where python >nul 2>nul
    if not errorlevel 1 (
      for /f "usebackq delims=" %%G in (`python "%ROOT%\bridge\pilot.py" --print-game-dir`) do set "GAME_DIR=%%G"
    )
  )
)
if not defined GAME_DIR (
  echo [ОШИБКА] Не удалось определить папку Rusted Warfare.
  echo Укажите GAME_DIR или [game].directory в config.toml.
  exit /b 1
)
set "AGENT_DIR=%ROOT%\agent"
set "AGENT_JAR_NAME="
if exist "%AGENT_DIR%\dist\active-agent.txt" set /p "AGENT_JAR_NAME="<"%AGENT_DIR%\dist\active-agent.txt"
set "AGENT_JAR="
if defined AGENT_JAR_NAME if exist "%AGENT_DIR%\dist\%AGENT_JAR_NAME%" set "AGENT_JAR=%AGENT_DIR%\dist\%AGENT_JAR_NAME%"
set "AGENT_LOG=%AGENT_DIR%\logs\rw-rebuild-agent.log"

set "AGENT_OPTIONS=log=%AGENT_LOG%,port=41234"
if /I "%~1"=="allow-multiplayer" set "AGENT_OPTIONS=%AGENT_OPTIONS%,allowMultiplayer=true"

if not exist "%GAME_DIR%\game-lib.jar" (
  echo [ОШИБКА] game-lib.jar не найден: "%GAME_DIR%"
  exit /b 1
)

if not exist "%AGENT_JAR%" (
  echo [INFO] Agent JAR is missing. Building with Python...

  where py >nul 2>nul
  if not errorlevel 1 (
    py -3 "%AGENT_DIR%\build.py"
  ) else (
    where python >nul 2>nul
    if errorlevel 1 (
      echo [ОШИБКА] Python не найден.
      exit /b 1
    )
    python "%AGENT_DIR%\build.py"
  )

  if errorlevel 1 (
    echo [ОШИБКА] Сборка Java-агента завершилась с ошибкой.
    exit /b 1
  )

  set "AGENT_JAR_NAME="
  if exist "%AGENT_DIR%\dist\active-agent.txt" set /p "AGENT_JAR_NAME="<"%AGENT_DIR%\dist\active-agent.txt"
  if defined AGENT_JAR_NAME if exist "%AGENT_DIR%\dist\%AGENT_JAR_NAME%" set "AGENT_JAR=%AGENT_DIR%\dist\%AGENT_JAR_NAME%"
)

if not exist "%AGENT_JAR%" (
  echo [ОШИБКА] Сборка не создала ожидаемый JAR: "%AGENT_JAR%".
  exit /b 1
)

if not exist "%AGENT_DIR%\logs" mkdir "%AGENT_DIR%\logs"

netstat -ano | findstr ":41234" | findstr "LISTENING" >nul 2>nul
if not errorlevel 1 (
  echo [ОШИБКА] Порт 41234 уже занят.
  exit /b 1
)

powershell -NoProfile -Command "$running = Get-CimInstance Win32_Process -Filter \"Name='java.exe'\" | Where-Object { $_.CommandLine -and $_.CommandLine.Contains('com.corrodinggames.rts.java.Main') }; if ($running) { exit 1 }"
if errorlevel 1 (
  echo [ОШИБКА] Процесс Rusted Warfare уже запущен.
  exit /b 1
)

if not exist "%GAME_DIR%\jvm64\bin\java.exe" (
  echo [ОШИБКА] Java из комплекта игры не найдена в "%GAME_DIR%".
  exit /b 1
)

echo [INFO] Starting Rusted Warfare with the rebuild agent...

start "Rusted Warfare + rebuild agent" /D "%GAME_DIR%" "%GAME_DIR%\jvm64\bin\java.exe" "-javaagent:%AGENT_JAR%=%AGENT_OPTIONS%" -Xmx1000M -Dfile.encoding=UTF-8 -Djava.library.path=. -cp "game-lib.jar;libs/*" com.corrodinggames.rts.java.Main

endlocal
