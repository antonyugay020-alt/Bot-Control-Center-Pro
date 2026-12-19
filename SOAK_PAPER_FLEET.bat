@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul 2>nul
cd /d "%~dp0"
rem PAPER only. Starts many PAPER bots on live public Bybit prices in a NEW
rem folder next to this package, watches prices and candles, stops them all
rem and writes BCC_FLEET_SOAK_*.zip. Existing MY_BOTS are not touched.
rem Usage: SOAK_PAPER_FLEET.bat [minutes 5-240, default 40] [small|normal|large]
set "MINUTES=%~1"
if "%MINUTES%"=="" set "MINUTES=40"
set "SCALE=%~2"
if "%SCALE%"=="" set "SCALE=normal"
set "PY=%~dp0.venv\Scripts\python.exe"
if exist "%PY%" goto check
echo [BCC] Preparing the private Python runtime on first start...
set "BCC_INSTALL_NO_PAUSE=1"
call "%~dp0INSTALL.bat"
if errorlevel 1 goto failed
:check
"%PY%" -c "import PySide6, requests, psutil, websocket" >nul 2>&1
if errorlevel 1 goto failed
set "PYTHONIOENCODING=utf-8"
"%PY%" -m tools.paper_fleet_soak --output-root "%~dp0..\BCC_FLEET_SOAK" --minutes %MINUTES% --scale %SCALE%
if errorlevel 1 goto failed
echo.
echo [BCC] Done. Send the newest BCC_FLEET_SOAK_*.zip from the BCC_FLEET_SOAK folder.
pause
exit /b 0
:failed
echo.
echo [BCC ERROR] The soak run did not finish cleanly. If a BCC_FLEET_SOAK_*.zip
echo [BCC ERROR] was written, send it anyway; otherwise copy the text above.
pause
exit /b 1
