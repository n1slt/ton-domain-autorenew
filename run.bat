@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "VENV_PY=%~dp0.venv\Scripts\python.exe"

where python >nul 2>nul
if errorlevel 1 (
    if not exist "%VENV_PY%" (
        echo Python не найден в PATH. Установите Python 3.11+ и запустите run.bat снова.
        pause
        exit /b 1
    )
)

if not exist "%VENV_PY%" (
    echo Создаю .venv...
    python -m venv .venv
    if errorlevel 1 (
        echo Ошибка при создании .venv.
        pause
        exit /b 1
    )
    echo Устанавливаю зависимости...
    "%VENV_PY%" -m pip install --upgrade pip
    "%VENV_PY%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo Ошибка при установке зависимостей.
        pause
        exit /b 1
    )
)

"%VENV_PY%" "%~dp0main.py"
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" (
    echo.
    echo Завершено с кодом %EXIT_CODE%.
    pause
)

endlocal
exit /b %EXIT_CODE%