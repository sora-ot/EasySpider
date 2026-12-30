@echo off
setlocal
set "SCRIPT_DIR=%~dp0"

cd /d "%SCRIPT_DIR%..\Extension\manifest_v3"
node package.js
if errorlevel 1 exit /b %errorlevel%

cd /d "%SCRIPT_DIR%"
call "%SCRIPT_DIR%ai_studio\build_server_win64.cmd"
if errorlevel 1 exit /b %errorlevel%

if exist out rmdir /s /Q out
node "%SCRIPT_DIR%..\scripts\package_electron.js" --platform=win32 --arch=x64 --out="%SCRIPT_DIR%out"
if errorlevel 1 exit /b %errorlevel%

set "PACKAGED_APP=%SCRIPT_DIR%out\EasySpider-win32-x64"
if not exist "%PACKAGED_APP%\resources\app" (
    echo Electron Packager did not produce %PACKAGED_APP%.
    exit /b 1
)
if exist "%PACKAGED_APP%\resources\ai_studio_server" rmdir /s /q "%PACKAGED_APP%\resources\ai_studio_server"
xcopy "%SCRIPT_DIR%ai_studio_server\ai_studio_server" "%PACKAGED_APP%\resources\ai_studio_server" /E /I /Y
if errorlevel 1 exit /b %errorlevel%
echo EasySpider Windows x64 package with AI Studio server is ready.
