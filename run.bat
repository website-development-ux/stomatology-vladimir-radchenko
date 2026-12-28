@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    py -3 -m venv .venv
    if errorlevel 1 goto python_error
)

".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto install_error

if not exist ".env" (
    ".venv\Scripts\python.exe" setup_env.py
    if errorlevel 1 goto env_error
)

".venv\Scripts\python.exe" -m uvicorn main:app --host 0.0.0.0 --port 8000
pause
exit /b 0

:python_error
echo Could not create Python virtual environment.
echo Check that Python 3 is installed and the py launcher works.
pause
exit /b 1

:install_error
echo Package installation failed. Check your internet connection and Python version.
pause
exit /b 1

:env_error
echo Could not create the local environment file.
pause
exit /b 1
