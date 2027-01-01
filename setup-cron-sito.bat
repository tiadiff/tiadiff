@echo off
setlocal EnableExtensions EnableDelayedExpansion
rem Tiene aggiornato https://tiadiff.github.io con le nuove repo e le nuove release, ogni tot ore.
rem Doppio clic per il menu. Da riga di comando:
rem   --hours N       attiva il controllo ogni N ore (anche con --no-notify e --install-only)
rem   --run           aggiorna il sito una volta, adesso
rem   --preview       mostra che cosa cambierebbe, senza pubblicare
rem   --uninstall     disattiva il controllo
rem   --no-pause      alla fine non aspetta un tasto

cd /d "%~dp0"
set "REPO_DIR=%CD%"
set "TASK_NAME=Tiadiff-Site-Sync"
set "SCRIPT=%REPO_DIR%\scripts\site_cron.py"
set "LOG=%REPO_DIR%\logs\site-cron.log"
set "HOURS=6"
set "NOTIFY=1"
set "MODE=menu"
set "RUN_NOW=1"
set "NO_PAUSE=0"
set "EXIT_CODE=0"
set "WRONG=0"

:parse_args
if "%~1"=="" goto :args_done
if /I "%~1"=="--hours" (
    set "HOURS=%~2"
    set "MODE=install"
    shift
    shift
    goto :parse_args
)
if /I "%~1"=="--install-only" set "RUN_NOW=0"
if /I "%~1"=="--no-notify" set "NOTIFY=0"
if /I "%~1"=="--run" set "MODE=run"
if /I "%~1"=="--preview" set "MODE=preview"
if /I "%~1"=="--uninstall" set "MODE=uninstall"
if /I "%~1"=="--no-pause" set "NO_PAUSE=1"
shift
goto :parse_args
:args_done

echo ============================================================
echo   Sito tiadiff.github.io - aggiornamento automatico
echo ============================================================
echo   Aggiunge le nuove repo, aggiorna le nuove release e cura la SEO.
echo.
call :show_status
echo.
if "%MODE%"=="uninstall" goto :uninstall
if not "%MODE%"=="menu" goto :prerequisites

:menu
echo   [1] Attiva, oppure cambia ogni quante ore
echo   [2] Aggiorna il sito adesso
echo   [3] Anteprima: che cosa cambierebbe, senza pubblicare
echo   [4] Disattiva
echo   [5] Esci
echo.
set "CHOICE="
set /p "CHOICE=Scegli [1-5] (Invio = esci): "
if not defined CHOICE goto :done
if "%CHOICE%"=="1" goto :configure
if "%CHOICE%"=="2" set "MODE=run"& goto :prerequisites
if "%CHOICE%"=="3" set "MODE=preview"& goto :prerequisites
if "%CHOICE%"=="4" goto :uninstall
if "%CHOICE%"=="5" goto :done
echo Scrivi un numero da 1 a 5.
echo.
set /a "WRONG+=1"
if !WRONG! GEQ 5 goto :done
goto :menu

:configure
set "MODE=install"
echo.
set "ANSWER="
set /p "ANSWER=Ogni quante ore? (1, 3, 6, 12, 24...) [Invio = 6]: "
if defined ANSWER (set "HOURS=!ANSWER!") else set "HOURS=6"
call :check_hours
if errorlevel 1 goto :configure
set "ANSWER="
set /p "ANSWER=Notifica di Windows quando c'e una novita o un errore? (S/N) [Invio = S]: "
if /I "!ANSWER!"=="N" (set "NOTIFY=0") else set "NOTIFY=1"
set "ANSWER="
set /p "ANSWER=Aggiorno il sito anche adesso? (S/N) [Invio = S]: "
if /I "!ANSWER!"=="N" (set "RUN_NOW=0") else set "RUN_NOW=1"
echo.

:prerequisites
if "%MODE%"=="install" (
    call :check_hours
    if errorlevel 1 (
        set "EXIT_CODE=1"
        goto :done
    )
)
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
    echo [ERRORE] Python non trovato. Installa Python 3 da https://www.python.org/ e riprova.
    set "EXIT_CODE=1"
    goto :done
)
if not defined PYTHONW_EXE set "PYTHONW_EXE=%PYTHON_EXE%"

set "GH_EXE="
if exist "C:\Program Files\GitHub CLI\gh.exe" set "GH_EXE=C:\Program Files\GitHub CLI\gh.exe"
if not defined GH_EXE for /f "delims=" %%I in ('where gh 2^>nul') do if not defined GH_EXE set "GH_EXE=%%~I"
if not defined GH_EXE (
    echo [ERRORE] GitHub CLI non trovato. Installalo da https://cli.github.com/
    set "EXIT_CODE=1"
    goto :done
)
"%GH_EXE%" auth status >nul 2>&1
if errorlevel 1 (
    echo Accedi a GitHub con l'account tiadiff:
    "%GH_EXE%" auth login
    if errorlevel 1 (
        echo [ERRORE] Accesso a GitHub non riuscito.
        set "EXIT_CODE=1"
        goto :done
    )
)
"%PYTHON_EXE%" -c "import PIL" >nul 2>&1
if errorlevel 1 (
    echo Installo Pillow, che serve per le immagini delle pagine...
    "%PYTHON_EXE%" -m pip install --user --quiet pillow
    if errorlevel 1 (
        echo [ERRORE] Installazione di Pillow non riuscita.
        set "EXIT_CODE=1"
        goto :done
    )
)

if "%MODE%"=="install" goto :install
goto :execute

:install
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference = 'Stop'; " ^
  "$quote = [string][char]34; " ^
  "$argument = $quote + $env:SCRIPT + $quote; " ^
  "if ($env:NOTIFY -eq '1') { $argument += ' --notify' }; " ^
  "$hours = [int]$env:HOURS; " ^
  "$first = if ($env:RUN_NOW -eq '1') { (Get-Date).AddHours($hours) } else { (Get-Date).AddMinutes(2) }; " ^
  "$action = New-ScheduledTaskAction -Execute $env:PYTHONW_EXE -Argument $argument -WorkingDirectory $env:REPO_DIR; " ^
  "$trigger = New-ScheduledTaskTrigger -Once -At $first -RepetitionInterval (New-TimeSpan -Hours $hours); " ^
  "$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 45) -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 15) -MultipleInstances IgnoreNew -Priority 5; " ^
  "$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited; " ^
  "Register-ScheduledTask -TaskName $env:TASK_NAME -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description ('Nuove repo e release su tiadiff.github.io, ogni ' + $hours + ' ore') -Force | Out-Null; " ^
  "Write-Host ('Attivo: controllo ogni ' + $hours + ' ore, senza finestre. Prossimo: ' + (Get-ScheduledTaskInfo -TaskName $env:TASK_NAME).NextRunTime.ToString('dd/MM/yyyy HH:mm'))"
if errorlevel 1 (
    echo [ERRORE] Windows non ha accettato l'attivita pianificata.
    set "EXIT_CODE=1"
    goto :done
)
echo Se il PC e spento a quell'ora, il controllo parte appena lo riaccendi.
echo.
if "%RUN_NOW%"=="0" goto :done

:execute
set "PYTHONUTF8=1"
set "GH_PROMPT_DISABLED=1"
set "GIT_TERMINAL_PROMPT=0"
set "EXTRA="
if "%MODE%"=="preview" set "EXTRA=--dry-run"
"%PYTHON_EXE%" -B "%SCRIPT%" --verbose %EXTRA%
set "EXIT_CODE=%ERRORLEVEL%"
echo.
if "%EXIT_CODE%"=="0" echo Fatto. Sito: https://tiadiff.github.io/
if "%EXIT_CODE%"=="2" echo Un altro aggiornamento e gia in corso. Riprova tra qualche minuto.
if not "%EXIT_CODE%"=="0" if not "%EXIT_CODE%"=="2" echo Qualcosa non ha funzionato. Dettagli: %LOG%
goto :done

:uninstall
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "if (Get-ScheduledTask -TaskName $env:TASK_NAME -ErrorAction SilentlyContinue) { Unregister-ScheduledTask -TaskName $env:TASK_NAME -Confirm:$false; Write-Host 'Disattivato. Il sito resta online come adesso.' } else { Write-Host 'Era gia disattivato.' }"
set "EXIT_CODE=%ERRORLEVEL%"
goto :done

:show_status
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$task = Get-ScheduledTask -TaskName $env:TASK_NAME -ErrorAction SilentlyContinue; " ^
  "if (-not $task) { Write-Host '  Stato      : NON ATTIVO'; exit }; " ^
  "$info = $task | Get-ScheduledTaskInfo; " ^
  "$hours = [System.Xml.XmlConvert]::ToTimeSpan($task.Triggers[0].Repetition.Interval).TotalHours; " ^
  "Write-Host '  Stato      : ATTIVO'; " ^
  "Write-Host ('  Ogni       : ' + $hours + ' ore'); " ^
  "if ($info.LastRunTime.Year -gt 2000) { Write-Host ('  Ultimo giro: ' + $info.LastRunTime.ToString('dd/MM/yyyy HH:mm') + $(if ($info.LastTaskResult -eq 0) { ', riuscito' } elseif ($info.LastTaskResult -eq 267009) { ', in corso' } else { ', da controllare nel log' })) }; " ^
  "if ($info.NextRunTime) { Write-Host ('  Prossimo   : ' + $info.NextRunTime.ToString('dd/MM/yyyy HH:mm')) }"
exit /b 0

:check_hours
set "BAD="
if not defined HOURS set "BAD=1"
for /f "delims=0123456789" %%A in ("%HOURS%") do set "BAD=1"
if not defined BAD if %HOURS% LSS 1 set "BAD=1"
if not defined BAD if %HOURS% GTR 168 set "BAD=1"
if defined BAD (
    echo Scrivi un numero intero di ore, da 1 a 168.
    exit /b 1
)
exit /b 0

:done
if not "%NO_PAUSE%"=="1" (
    echo.
    pause
)
exit /b %EXIT_CODE%
