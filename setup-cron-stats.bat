@echo off
setlocal EnableExtensions EnableDelayedExpansion

cd /d "%~dp0"
set "REPO_DIR=%CD%"
set "TASK_NAME=Tiadiff-GitHub-Public-Stats"
set "INTERVAL_HOURS=6"
set "ENABLE_NOTIFY=1"
set "INSTALL_ONLY=0"
set "UNINSTALL=0"
set "NO_PAUSE=0"
set "INTERACTIVE=1"
set "RUN_NOW=1"
set "EXIT_CODE=0"

:: Parse command-line arguments
:parse_args
if "%~1"=="" goto :args_done
if /I "%~1"=="--install-only" (
    set "INSTALL_ONLY=1"
    set "INTERACTIVE=0"
    set "RUN_NOW=0"
    shift
    goto :parse_args
)
if /I "%~1"=="--uninstall" (
    set "UNINSTALL=1"
    set "INTERACTIVE=0"
    shift
    goto :parse_args
)
if /I "%~1"=="--no-pause" (
    set "NO_PAUSE=1"
    shift
    goto :parse_args
)
if /I "%~1"=="--no-notify" (
    set "ENABLE_NOTIFY=0"
    shift
    goto :parse_args
)
if /I "%~1"=="--hours" (
    if not "%~2"=="" (
        set "INTERVAL_HOURS=%~2"
        set "INTERACTIVE=0"
        shift
    )
    shift
    goto :parse_args
)
shift
goto :parse_args
:args_done

if "%UNINSTALL%"=="1" goto :do_uninstall

echo ============================================================
echo   GitHub Public Repo Stats - Interactive CLI ^& Cron Setup
echo ============================================================
echo.

:: Show current scheduled task status
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$t = Get-ScheduledTask -TaskName $env:TASK_NAME -ErrorAction SilentlyContinue; " ^
  "if ($t) { " ^
  "  $info = Get-ScheduledTaskInfo -TaskName $env:TASK_NAME; " ^
  "  $rep = $t.Triggers[0].Repetition.Interval; " ^
  "  if (-not $rep) { $rep = 'Daily' }; " ^
  "  Write-Host ('  Current Cron Status : ACTIVE (' + $t.State + ')'); " ^
  "  Write-Host ('  Current Interval    : ' + $rep); " ^
  "  Write-Host ('  Next Scheduled Run  : ' + $info.NextRunTime) " ^
  "} else { " ^
  "  Write-Host '  Current Cron Status : NOT INSTALLED' " ^
  "}"
echo.

if "%INTERACTIVE%"=="0" goto :check_prereqs

:menu
echo Choose an action:
echo   [1] Enable / Configure automatic hidden cron job (choose hours + Windows notification)
echo   [2] Run stats update once now (without changing cron job)
echo   [3] Disable / Remove automatic cron job
echo   [4] Exit
echo.
set "MENU_CHOICE="
set /p "MENU_CHOICE=Select an option [1-4] (default 1): "
if not defined MENU_CHOICE set "MENU_CHOICE=1"

if "%MENU_CHOICE%"=="1" goto :configure_cron
if "%MENU_CHOICE%"=="2" (
    set "RUN_ONLY=1"
    goto :check_prereqs
)
if "%MENU_CHOICE%"=="3" goto :do_uninstall
if "%MENU_CHOICE%"=="4" (
    set "EXIT_CODE=0"
    goto :done
)
echo Invalid choice. Please enter 1, 2, 3, or 4.
echo.
goto :menu

:configure_cron
echo.
:ask_hours
set "USER_HOURS="
set /p "USER_HOURS=Run automatically every how many hours? (e.g. 1, 3, 6, 12, 24) [default 6]: "
if not defined USER_HOURS set "USER_HOURS=6"

:: Validate positive integer
set "VALID_HOURS=0"
for /f "delims=0123456789" %%A in ("%USER_HOURS%") do set "VALID_HOURS=1"
if "%VALID_HOURS%"=="1" (
    echo [ERROR] Please enter a valid positive whole number of hours.
    goto :ask_hours
)
if %USER_HOURS% LEQ 0 (
    echo [ERROR] Interval must be at least 1 hour.
    goto :ask_hours
)
set "INTERVAL_HOURS=%USER_HOURS%"

set "USER_NOTIFY="
set /p "USER_NOTIFY=Show Windows toast notification on completion/error? (Y/N) [default Y]: "
if not defined USER_NOTIFY set "USER_NOTIFY=Y"
if /I "%USER_NOTIFY%"=="N" (
    set "ENABLE_NOTIFY=0"
) else (
    set "ENABLE_NOTIFY=1"
)

set "USER_RUN_NOW="
set /p "USER_RUN_NOW=Run an immediate stats update now? (Y/N) [default Y]: "
if not defined USER_RUN_NOW set "USER_RUN_NOW=Y"
if /I "%USER_RUN_NOW%"=="N" (
    set "RUN_NOW=0"
) else (
    set "RUN_NOW=1"
)
echo.

:check_prereqs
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

if "%RUN_ONLY%"=="1" goto :run_immediate

echo [2/3] Installing hidden Windows Scheduled Task "%TASK_NAME%"...
echo       Runner       : %PYTHONW_EXE% ^(hidden window, no console popup^)
echo       Script       : %REPO_DIR%\scripts\cron_runner.py
echo       Interval     : Every %INTERVAL_HOURS% hour^(s^) ^(auto-catches up if PC was off^)
if "%ENABLE_NOTIFY%"=="1" (
    echo       Notification : Enabled ^(Windows toast notification^)
) else (
    echo       Notification : Disabled
)

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference = 'Stop'; " ^
  "$scriptPath = Join-Path $env:REPO_DIR 'scripts\cron_runner.py'; " ^
  "$arg = [char]34 + $scriptPath + [char]34; " ^
  "if ($env:ENABLE_NOTIFY -eq '1') { $arg = $arg + ' --notify' }; " ^
  "$hours = [int]$env:INTERVAL_HOURS; " ^
  "$firstRun = if ($env:RUN_NOW -eq '1') { (Get-Date).AddHours($hours) } else { (Get-Date).AddMinutes(1) }; " ^
  "$action = New-ScheduledTaskAction -Execute $env:PYTHONW_EXE -Argument $arg -WorkingDirectory $env:REPO_DIR; " ^
  "$trigger = New-ScheduledTaskTrigger -Once -At $firstRun -RepetitionInterval (New-TimeSpan -Hours $hours); " ^
  "$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 15) -MultipleInstances IgnoreNew; " ^
  "$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited; " ^
  "Register-ScheduledTask -TaskName $env:TASK_NAME -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description ('Silent update of tiadiff public repository traffic and stats every ' + $hours + ' hour(s)') -Force | Out-Null; " ^
  "$info = Get-ScheduledTaskInfo -TaskName $env:TASK_NAME; " ^
  "Write-Host ('      OK - Scheduled task active. Next run: ' + $info.NextRunTime)"

if errorlevel 1 (
    echo [ERROR] Failed to register Windows Scheduled Task.
    set "EXIT_CODE=1"
    goto :done
)
echo.

if "%RUN_NOW%"=="0" (
    echo [3/3] Skipping immediate sync/push as requested.
    echo ============================================================
    echo   Cron job configured! Runs hidden every %INTERVAL_HOURS% hour^(s^).
    echo   Log file: %REPO_DIR%\logs\stats-cron.log
    echo ============================================================
    set "EXIT_CODE=0"
    goto :done
)

:run_immediate
echo [3/3] Running immediate stats update and pushing to GitHub...
set "PYTHONUTF8=1"
set "GH_PROMPT_DISABLED=1"
set "GIT_TERMINAL_PROMPT=0"
set "NOTIFY_FLAG="
if "%ENABLE_NOTIFY%"=="1" set "NOTIFY_FLAG=--notify"
"%PYTHON_EXE%" "%REPO_DIR%\scripts\cron_runner.py" --verbose %NOTIFY_FLAG%
set "EXIT_CODE=%ERRORLEVEL%"

echo.
if "%EXIT_CODE%"=="0" (
    echo ============================================================
    if "%RUN_ONLY%"=="1" (
        echo   ALL DONE! Stats updated once.
    ) else (
        echo   ALL DONE! Stats are live and scheduled every %INTERVAL_HOURS% hour^(s^).
    )
    echo   Log file: %REPO_DIR%\logs\stats-cron.log
    echo   To uninstall later: setup-cron-stats.bat --uninstall
    echo ============================================================
) else if "%EXIT_CODE%"=="2" (
    echo [INFO] Another stats update is currently running; skipped. Try again in a few seconds.
) else (
    echo [ERROR] Immediate sync failed ^(exit code %EXIT_CODE%^). Check %REPO_DIR%\logs\stats-cron.log
)
goto :done

:do_uninstall
echo Removing Windows Scheduled Task "%TASK_NAME%"...
powershell -NoProfile -ExecutionPolicy Bypass -Command "if (Get-ScheduledTask -TaskName $env:TASK_NAME -ErrorAction SilentlyContinue) { Unregister-ScheduledTask -TaskName $env:TASK_NAME -Confirm:$false; Write-Host 'Scheduled task removed.' } else { Write-Host 'Scheduled task was not installed.' }"
set "EXIT_CODE=%ERRORLEVEL%"
goto :done

:done
if not "%NO_PAUSE%"=="1" (
    echo.
    pause
)
exit /b %EXIT_CODE%
