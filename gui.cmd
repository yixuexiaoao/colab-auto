@echo off
setlocal
chcp 65001 >nul
set "DIR=%~dp0"
if not exist "%DIR%.venv\Scripts\pythonw.exe" goto :sync
if not exist "%DIR%.venv\Scripts\python.exe" goto :sync
if not exist "%DIR%.venv\Scripts\colab.exe" goto :sync
goto :run
:sync
echo [colab-auto] Initializing local .venv and google-colab-cli...
uv sync --directory "%DIR%"
if errorlevel 1 (
    echo [colab-auto] Setup failed. Ensure uv is installed and network is reachable.
    exit /b %ERRORLEVEL%
)
:run
if /I "%~1"=="--console" goto :console
start "" "%DIR%.venv\Scripts\pythonw.exe" "%DIR%colab_auto_gui.py" %*
exit /b 0
:console
shift
set "ARGS="
:collect_args
if "%~1"=="" goto :run_console
set "ARGS=%ARGS% %1"
shift
goto :collect_args
:run_console
"%DIR%.venv\Scripts\python.exe" "%DIR%colab_auto_gui.py"%ARGS%
exit /b %ERRORLEVEL%
