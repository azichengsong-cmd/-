@echo off
setlocal
chcp 65001 >nul
pushd "%~dp0" || exit /b 1

if not exist ".venv\Scripts\python.exe" (
    echo [SETUP] Creating Python virtual env .venv ...
    where py >nul 2>nul
    if not errorlevel 1 ( py -3 -m venv .venv ) else ( python -m venv .venv )
    if not exist ".venv\Scripts\python.exe" (
        echo [ERROR] Failed to create .venv.
        echo Please install Python 3.10+ first: https://www.python.org/downloads/
        echo Remember to check "Add python.exe to PATH" during installation.
        pause
        popd
        exit /b 1
    )
    echo [SETUP] Installing Python dependencies ...
    ".venv\Scripts\python.exe" -m pip install -r backend\requirements.txt
    if errorlevel 1 (
        echo [SETUP] Retry with Tsinghua mirror ...
        ".venv\Scripts\python.exe" -m pip install -r backend\requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
        if errorlevel 1 (
            echo [ERROR] pip install failed. Check network and retry.
            pause
            popd
            exit /b 1
        )
    )
    if not exist "backend\config.json" copy /y "backend\config.example.json" "backend\config.json" >nul
    echo [SETUP] Done.
)

set "PATH=%CD%\.venv\Scripts;%PATH%"
".venv\Scripts\python.exe" start.py %*
set "result=%errorlevel%"
if not "%result%"=="0" pause
popd
exit /b %result%
