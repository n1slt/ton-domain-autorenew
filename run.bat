@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "VENV_PY=%~dp0.venv\Scripts\python.exe"
set "PIP_DISABLE_PIP_VERSION_CHECK=1"
set "IS_FIRST_RUN=0"

where python >nul 2>nul
if errorlevel 1 (
    if not exist "%VENV_PY%" (
        echo Python не найден в PATH. Установите Python 3.11+ и запустите run.bat снова.
        pause
        exit /b 1
    )
)

if not exist "%VENV_PY%" (
    set "IS_FIRST_RUN=1"
    echo Создаю .venv...
    python -m venv .venv
    if errorlevel 1 (
        echo Ошибка при создании .venv.
        pause
        exit /b 1
    )
)

echo Проверяю зависимости...
if "%IS_FIRST_RUN%"=="1" (
    "%VENV_PY%" -m pip install -r requirements.txt --disable-pip-version-check --timeout 5 --retries 0
) else (
    "%VENV_PY%" -m pip install -r requirements.txt --quiet --disable-pip-version-check --timeout 5 --retries 0 >nul 2>&1
)

if errorlevel 1 (
    echo.
    echo [ОШИБКА] Не удалось установить необходимые библиотеки.
    echo Проверьте подключение к интернету и запустите run.bat снова.
    pause
    exit /b 1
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