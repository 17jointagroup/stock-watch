@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Stock Watch
set PYTHONUTF8=1
py -3 -c "import sys" >nul 2>nul && (py -3 app.py & goto end)
python -c "import sys" >nul 2>nul && (python app.py & goto end)
echo Python 3 was not found. Install it with this command, then run start.bat again:
echo.
echo     winget install Python.Python.3.13
echo.
:end
pause
