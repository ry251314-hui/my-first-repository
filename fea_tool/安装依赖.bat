@echo off
title Install FEA Tool Dependencies
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================================
echo   FEA Stress Analysis Tool - Dependency Installer
echo ============================================================
echo.

REM ---- 1. Locate a system Python (3.10 - 3.13) ----
set "PY="
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 -c "import sys; sys.exit(0 if sys.version_info>=(3,10) and sys.version_info<(3,14) else 1)" >nul 2>nul
    if %errorlevel%==0 set "PY=py -3"
)
if not defined PY (
    where python >nul 2>nul
    if %errorlevel%==0 (
        python -c "import sys; sys.exit(0 if sys.version_info>=(3,10) and sys.version_info<(3,14) else 1)" >nul 2>nul
        if %errorlevel%==0 set "PY=python"
    )
)
if not defined PY (
    echo [ERROR] No suitable Python found ^(need 3.10 - 3.13^).
    echo.
    echo Please install Python 3.12 from https://www.python.org/downloads/
    echo IMPORTANT: check "Add Python to PATH" during installation.
    echo Then run this installer again.
    echo.
    pause
    exit /b 1
)
echo [OK] Found Python: %PY%
echo.

REM ---- 2. Create private virtual environment ----
if not exist ".venv\Scripts\python.exe" (
    echo [1/3] Creating virtual environment .venv ...
    %PY% -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create venv. See messages above.
        pause
        exit /b 1
    )
) else (
    echo [1/3] Virtual environment already exists, skip.
)
echo.

REM ---- 3. Install dependencies ----
echo [2/3] Installing dependencies (this may take a few minutes) ...
".venv\Scripts\python.exe" -m pip install --upgrade pip >nul 2>nul
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
    echo.
    echo [ERROR] Dependency install failed.
    echo Common cause: no internet, or pip SSL issue.
    echo You may retry with a mirror, e.g.:
    echo   .venv\Scripts\python.exe -m pip install -r requirements.txt -i https://pypi.org/simple
    pause
    exit /b 1
)
echo.

REM ---- 4. Verify ----
echo [3/3] Verifying ...
".venv\Scripts\python.exe" -c "import PySide6, numpy, scipy, matplotlib, gmsh, meshio, PIL" >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Verification failed. Dependencies incomplete.
    pause
    exit /b 1
)
echo [OK] All dependencies ready.
echo.
echo ============================================================
echo   Installation complete! Now run "启动分析工具.bat".
echo ============================================================
echo.
pause
