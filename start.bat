@echo off
setlocal EnableExtensions

set "WORKER_DIR=C:\openreview-worker"
set "VENV_PYTHON=C:\openreview-worker\.venv\Scripts\python.exe"
set "PORT=8098"
set "FFMPEG_DIR=C:\ffmpeg\bin"
set "LOG_DIR=%WORKER_DIR%\logs"

if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"

if exist "%VENV_PYTHON%" (
    set "PYTHON_EXE=%VENV_PYTHON%"
) else (
    set "PYTHON_EXE=python"
)

set "FFMPEG_DIR=%FFMPEG_DIR%"
set "PATH=%FFMPEG_DIR%;%PATH%"

cd /d "%WORKER_DIR%"
echo [%date% %time%] start worker_dir=%WORKER_DIR% port=%PORT% allowed_roots=%ALLOWED_ROOTS% allow_all_paths=%ALLOW_ALL_PATHS% >> "%LOG_DIR%\service.log"
"%PYTHON_EXE%" -m uvicorn main:app --host 0.0.0.0 --port %PORT% 1>> "%LOG_DIR%\service.log" 2>> "%LOG_DIR%\service.err.log"
exit /b %errorlevel%
