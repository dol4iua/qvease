@echo off
cd /d "%~dp0"

if not exist venv\Scripts\python.exe (
    echo First run: installing dependencies...
    python -m venv venv || goto :error
    venv\Scripts\python.exe -m pip install -q -r requirements.txt || goto :error
)

venv\Scripts\python.exe scripts\init_env.py || goto :error
venv\Scripts\python.exe manage.py migrate --noinput -v 0 || goto :error
venv\Scripts\python.exe manage.py ensure_admin || goto :error

start "" http://localhost:3000/
venv\Scripts\python.exe manage.py serve

:error
pause
