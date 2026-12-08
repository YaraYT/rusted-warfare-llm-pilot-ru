
@echo off
setlocal

set "ROOT=%~dp0.."
for %%I in ("%ROOT%") do set "ROOT=%%~fI"

set "GAME_DIR=E:\Games\Rusted Warfare"
set "AGENT_DIR=%ROOT%\agent"
set "AGENT_JAR_NAME="
if exist "%AGENT_DIR%\dist\active-agent.txt" set /p "AGENT_JAR_NAME="<"%AGENT_DIR%\dist\active-agent.txt"
set "AGENT_JAR="
if defined AGENT_JAR_NAME if exist "%AGENT_DIR%\dist\%AGENT_JAR_NAME%" set "AGENT_JAR=%AGENT_DIR%\dist\%AGENT_JAR_NAME%"
if not defined AGENT_JAR set "AGENT_JAR=%AGENT_DIR%\dist\rw-rebuild-agent.jar"
set "AGENT_LOG=%AGENT_DIR%\logs\rw-rebuild-agent.log"

set "AGENT_OPTIONS=log=%AGENT_LOG%,port=41234"
if /I not "%~1"=="public" set "AGENT_OPTIONS=%AGENT_OPTIONS%,allowMultiplayer=true"

if not exist "%GAME_DIR%\game-lib.jar" (
  echo [ERROR] game-lib.jar not found: "%GAME_DIR%"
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
      echo [ERROR] Python was not found.
      exit /b 1
    )
    python "%AGENT_DIR%\build.py"
  )

  if errorlevel 1 (
    echo [ERROR] Agent build failed.
    exit /b 1
  )

  set "AGENT_JAR_NAME="
  if exist "%AGENT_DIR%\dist\active-agent.txt" set /p "AGENT_JAR_NAME="<"%AGENT_DIR%\dist\active-agent.txt"
  if defined AGENT_JAR_NAME if exist "%AGENT_DIR%\dist\%AGENT_JAR_NAME%" set "AGENT_JAR=%AGENT_DIR%\dist\%AGENT_JAR_NAME%"
)

if not exist "%AGENT_JAR%" (
  echo [ERROR] Build did not produce "%AGENT_JAR%".
  exit /b 1
)

if not exist "%AGENT_DIR%\logs" mkdir "%AGENT_DIR%\logs"

netstat -ano | findstr ":41234" | findstr "LISTENING" >nul 2>nul
if not errorlevel 1 (
  echo [ERROR] Port 41234 is already listening.
  exit /b 1
)

powershell -NoProfile -Command "$running = Get-CimInstance Win32_Process -Filter \"Name='java.exe'\" | Where-Object { $_.CommandLine -and $_.CommandLine.Contains('com.corrodinggames.rts.java.Main') }; if ($running) { exit 1 }"
if errorlevel 1 (
  echo [ERROR] A Rusted Warfare JVM is already running.
  exit /b 1
)

if not exist "%GAME_DIR%\jvm64\bin\java.exe" (
  echo [ERROR] Game JVM not found under "%GAME_DIR%".
  exit /b 1
)

echo [INFO] Starting Rusted Warfare with the rebuild agent...

start "Rusted Warfare + rebuild agent" /D "%GAME_DIR%" "%GAME_DIR%\jvm64\bin\java.exe" "-javaagent:%AGENT_JAR%=%AGENT_OPTIONS%" -Xmx1000M -Dfile.encoding=UTF-8 -Djava.library.path=. -cp "game-lib.jar;libs/*" com.corrodinggames.rts.java.Main

endlocal
