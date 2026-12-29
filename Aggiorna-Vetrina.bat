@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem Aggiorna le statistiche pubbliche del profilo GitHub. Nessun cambio di pin o visibilita.
rem Doppio clic: aggiorna e pubblica. --anteprima: sola lettura. --auto: senza pausa.
set "MODE="
set "WAIT_USER=1"
set "ROOT=%~dp0"
if not exist "%ROOT%scripts\cron_runner.py" set "ROOT=%USERPROFILE%\source\repos\tiadiff\"
if defined TIADIFF_REPO set "ROOT=%TIADIFF_REPO%\"
if /i "%~1"=="--anteprima" set "MODE=--dry-run"
if /i "%~1"=="--auto" set "WAIT_USER="
if /i "%~2"=="--auto" set "WAIT_USER="
if not "%~1"=="" if /i not "%~1"=="--anteprima" if /i not "%~1"=="--auto" goto :help
if not "%~2"=="" if /i not "%~2"=="--auto" goto :help
if not "%~3"=="" goto :help
if not exist "%ROOT%scripts\cron_runner.py" goto :no_repo
pushd "%ROOT%" || goto :no_repo
set "GITHUB_USERNAME=tiadiff"
set "PYTHONUTF8=1"
set "GH_PROMPT_DISABLED=1"
set "GIT_TERMINAL_PROMPT=0"
set "RUN_PY=py -3"
where py >nul 2>&1 || set "RUN_PY=python"
echo Profilo tiadiff - aggiornamento statistiche pubbliche
if defined MODE echo ANTEPRIMA - nessuna modifica al profilo.
%RUN_PY% -B "scripts\cron_runner.py" --verbose --username tiadiff %MODE%
set "RC=%ERRORLEVEL%"
popd
if "%RC%"=="2" echo Un altro aggiornamento e realmente in corso. Riprova tra qualche secondo.
if not "%RC%"=="0" if not "%RC%"=="2" echo Aggiornamento non completato. Controlla i messaggi sopra.
if "%RC%"=="0" echo Profilo: https://github.com/tiadiff
goto :finish

:no_repo
echo Copia locale del profilo non trovata. Imposta TIADIFF_REPO sulla cartella del progetto.
set "RC=1"
goto :finish

:help
echo Uso: Aggiorna-Vetrina.bat [--anteprima] [--auto]
set "RC=2"

:finish
if defined WAIT_USER pause
exit /b %RC%
