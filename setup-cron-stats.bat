@echo off
setlocal EnableExtensions EnableDelayedExpansion

cd /d "%~dp0"
set "REPO_DIR=%CD%"
set "TASK_NAME=Tiadiff-GitHub-Public-Stats"
set "SCHEDULE_TIME=12:00"
set "INSTALL_ONLY=0"
set "UNINSTALL=0"
set "NO_PAUSE=0"
set "EXIT_CODE=0"

for %%A in (%*) do (
    if /I "%%~A"=="--install-only" set "INSTALL_ONLY=1"
    if /I "%%~A"=="--uninstall" set "UNINSTALL=1"
    if /I "%%~A"=="--no-pause" set "NO_PAUSE=1"
)

if "%UNINSTALL%"=="1" (
    echo Removing Windows Scheduled Task "%TASK_NAME%"...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "if (Get-ScheduledTask -TaskName $env:TASK_NAME -ErrorAction SilentlyContinue) { Unregister-ScheduledTask -TaskName $env:TASK_NAME -Confirm:$false; Write-Host 'Scheduled task removed.' } else { Write-Host 'Scheduled task was not installed.' }"
    set "EXIT_CODE=%ERRORLEVEL%"
    goto :done
)

echo ============================================================
echo   GitHub Public Repo Stats - 1-Click Daily Cron Job Setup
echo ============================================================
echo.

:: 1. Resolve real python.exe and pythonw.exe (skip WindowsApps stub)
set "PYTHON_EXE="
set "PYTHONW_EXE="
for /f "delims=" %%I in ('where python 2^>nul') do (
    if not defined PYTHON_EXE (
        echo %%~I| findstr /I /C:"WindowsApps" >nul || set "PYTHON_EXE=%%~I"
    )
)
for /f "delims=" %%I in ('where pythonw 2^>nul') do (
    if not defined PYTHONW_EXE (
        echo %%~I| findstr /I /C:"WindowsApps" >nul || set "PYTHONW_EXE=%%~I"
    )
)

if not defined PYTHON_EXE (
    echo [ERROR] Python was not found on PATH. Install Python 3 and retry.
    set "EXIT_CODE=1"
    goto :done
)
if not defined PYTHONW_EXE set "PYTHONW_EXE=%PYTHON_EXE%"

:: 2. Resolve gh.exe
set "GH_EXE="
if exist "C:\Program Files\GitHub CLI\gh.exe" set "GH_EXE=C:\Program Files\GitHub CLI\gh.exe"
if not defined GH_EXE (
    for /f "delims=" %%I in ('where gh 2^>nul') do (
        if not defined GH_EXE set "GH_EXE=%%~I"
    )
)
if not defined GH_EXE (
    echo [ERROR] GitHub CLI ^(gh^) was not found. Install it from https://cli.github.com/
    set "EXIT_CODE=1"
    goto :done
)

echo [1/3] Checking GitHub CLI authentication...
"%GH_EXE%" auth status >nul 2>&1
if errorlevel 1 (
    echo GitHub CLI is not logged in. Launching interactive login...
    "%GH_EXE%" auth login
    if errorlevel 1 (
        echo [ERROR] GitHub authentication failed.
        set "EXIT_CODE=1"
        goto :done
    )
)
echo       OK - Authenticated via GitHub CLI keyring.
echo.

echo [2/3] Installing silent daily Windows Scheduled Task "%TASK_NAME%"...
echo       Runner   : %PYTHONW_EXE%
echo       Script   : %REPO_DIR%\scripts\cron_runner.py
echo       Schedule : Daily at %SCHEDULE_TIME% ^(auto-catches up if PC was off^)

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference = 'Stop'; " ^
  "$scriptPath = Join-Path $env:REPO_DIR 'scripts\cron_runner.py'; " ^
  "$arg = [char]34 + $scriptPath + [char]34; " ^
  "$action = New-ScheduledTaskAction -Execute $env:PYTHONW_EXE -Argument $arg -WorkingDirectory $env:REPO_DIR; " ^
  "$trigger = New-ScheduledTaskTrigger -Daily -At $env:SCHEDULE_TIME; " ^
  "$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 15) -MultipleInstances IgnoreNew; " ^
  "$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited; " ^
  "Register-ScheduledTask -TaskName $env:TASK_NAME -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description 'Daily silent update of tiadiff public repository traffic and stats in README.md' -Force | Out-Null; " ^
  "$info = Get-ScheduledTaskInfo -TaskName $env:TASK_NAME; " ^
  "Write-Host ('      OK - Scheduled task active. Next run: ' + $info.NextRunTime)"

if errorlevel 1 (
    echo [ERROR] Failed to register Windows Scheduled Task.
    set "EXIT_CODE=1"
    goto :done
)
echo.

if "%INSTALL_ONLY%"=="1" (
    echo [3/3] Install-only mode selected; skipping immediate sync/push.
    set "EXIT_CODE=0"
    goto :done
)

echo [3/3] Running immediate stats update and pushing to GitHub...
"%PYTHON_EXE%" "%REPO_DIR%\scripts\cron_runner.py" --verbose
set "EXIT_CODE=%ERRORLEVEL%"

echo.
if "%EXIT_CODE%"=="0" (
    echo ============================================================
    echo   ALL DONE! Your profile stats are live and scheduled daily.
    echo   Log file: %REPO_DIR%\logs\stats-cron.log
    echo   To uninstall later: setup-cron-stats.bat --uninstall
    echo ============================================================
) else (
    echo [ERROR] Immediate sync failed ^(exit code %EXIT_CODE%^). Check %REPO_DIR%\logs\stats-cron.log
)

:done
if not "%NO_PAUSE%"=="1" (
    echo.
    pause
)
exit /b %EXIT_CODE%
