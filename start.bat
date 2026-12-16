@echo off
rem Windows: double-click to start. The dashboard opens in your browser.
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (py -3 poe2_alert.py) else (python poe2_alert.py)
pause
