﻿# Локальний запуск квізу в режимі розробки: http://127.0.0.1:3000/
# DEBUG=True діє лише для цього запуску (має пріоритет над .env), автоперезавантаження після змін коду.
# Сервер слухає лише цей компʼютер. Для гри з іншими пристроями — start.bat. Зупинка: Ctrl+C.
$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
Set-Location $project
$env:PYTHONIOENCODING = 'utf-8'
$python = "$project\venv\Scripts\python.exe"

if (-not (Test-Path $python)) {
    Write-Host "Перший запуск: встановлюю залежності..." -ForegroundColor Yellow
    python -m venv venv
    & $python -m pip install -q -r requirements.txt
    if ($LASTEXITCODE -ne 0) { throw "Не вдалося встановити залежності" }
}

# Змінна середовища живе до закриття вікна PowerShell — після зупинки прибираємо її
$prevDebug = $env:DEBUG
$env:DEBUG = 'True'
try {
    & $python manage.py migrate --noinput -v 0
    if ($LASTEXITCODE -ne 0) { throw "Не вдалося оновити базу" }
    & $python manage.py ensure_admin
    if ($LASTEXITCODE -ne 0) { throw "Не вдалося створити обліковий запис власника" }
    Write-Host "Режим розробки: відкривайте http://127.0.0.1:3000/ (саме http, не https)" -ForegroundColor Green
    & $python manage.py runserver 127.0.0.1:3000
} finally {
    if ($null -eq $prevDebug) { Remove-Item Env:DEBUG -ErrorAction SilentlyContinue } else { $env:DEBUG = $prevDebug }
}
