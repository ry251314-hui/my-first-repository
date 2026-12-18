@echo off
title FEA Stress Analysis Tool
chcp 65001 >nul
cd /d "%~dp0"

echo Starting FEA tool...

set "FEA_PY=%~dp0.venv\Scripts\python.exe"
if not exist "%FEA_PY%" (
    echo.
    echo [ERROR] Environment not found. Please run "安装依赖.bat" FIRST.
    echo.
    pause
    exit /b 1
)

"%FEA_PY%" -c "import sys, PySide6, gmsh, numpy, scipy, matplotlib, meshio, PIL" >nul 2>nul
if errorlevel 1 (
    echo.
    echo [ERROR] Dependencies incomplete. Please run "安装依赖.bat" again.
    pause
    exit /b 1
)

start "" "%FEA_PY%" "%~dp0app_qt.py"
if errorlevel 1 goto :failed
exit /b 0

:failed
echo.
echo [ERROR] Failed to start. Run this to see the error:
echo   .venv\Scripts\python.exe app_qt.py
pause
exit /b 1
