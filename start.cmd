@echo off
setlocal
chcp 65001 >nul
set "DIR=%~dp0"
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
"%DIR%.venv\Scripts\python.exe" "%DIR%colab_gpu_grabber.py" %*
exit /b %ERRORLEVEL%
