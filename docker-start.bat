@echo off
cd /d "%~dp0"
rem Starts the quiz in Docker: the site and a separate PostgreSQL database

if exist venv\Scripts\python.exe (
    venv\Scripts\python.exe scripts\init_docker_env.py %* || goto :error
) else (
    python scripts\init_docker_env.py %* || goto :error
)
docker compose --env-file .env.docker up -d --build || goto :error
docker compose --env-file .env.docker ps
exit /b 0

:error
pause
exit /b 1
