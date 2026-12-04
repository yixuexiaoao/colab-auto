@echo off
setlocal
chcp 65001 >nul
set "DIR=%~dp0"
if exist "%DIR%.venv\Scripts\colab.exe" goto :run
echo [colab-auto] Initializing google-colab-cli...
uv sync --directory "%DIR%"
if errorlevel 1 (
    echo [colab-auto] Setup failed. Ensure uv is installed and network is reachable.
    exit /b %ERRORLEVEL%
)
:run
"%DIR%.venv\Scripts\colab.exe" %*
exit /b %ERRORLEVEL%
