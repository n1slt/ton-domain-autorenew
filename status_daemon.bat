@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "VENV_PY=%~dp0.venv\Scripts\python.exe"
if exist "%VENV_PY%" (
    "%VENV_PY%" "%~dp0main.py" --daemon-status
) else (
    python "%~dp0main.py" --daemon-status
)

pause
endlocal