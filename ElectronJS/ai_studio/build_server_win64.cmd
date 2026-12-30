@echo off
setlocal

set "SCRIPT_DIR=%~dp0"
set "PYTHON_BIN=%PYTHON_BIN%"
if "%PYTHON_BIN%"=="" set "PYTHON_BIN=python"

cd /d "%SCRIPT_DIR%"
if exist "%SCRIPT_DIR%..\ai_studio_server" rmdir /s /q "%SCRIPT_DIR%..\ai_studio_server"
if exist "%SCRIPT_DIR%build_ai_studio_server" rmdir /s /q "%SCRIPT_DIR%build_ai_studio_server"

"%PYTHON_BIN%" -c "import sys; assert sys.version_info[:2] == (3, 11), sys.version"
if errorlevel 1 (
    echo AI Studio packaging requires Python 3.11.
    exit /b 1
)

"%PYTHON_BIN%" -m PyInstaller --noconfirm --clean --distpath "%SCRIPT_DIR%..\ai_studio_server" --workpath "%SCRIPT_DIR%build_ai_studio_server" ai_studio_server.spec
if errorlevel 1 exit /b %errorlevel%
if not exist "%SCRIPT_DIR%..\ai_studio_server\ai_studio_server\ai_studio_server.exe" (
    echo AI Studio server executable was not produced.
    exit /b 1
)
echo AI Studio Windows x64 server packaged successfully.
