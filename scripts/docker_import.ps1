# Переносить дані сайту з db.sqlite3 і media\ у Docker: акаунти, квізи, кімнати й файли питань.
# Запуск із теки проєкту, коли контейнери вже працюють (docker-start.bat):
#   powershell -ExecutionPolicy Bypass -File scripts\docker_import.ps1
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)

function Invoke-Step($Description, [scriptblock]$Command) {
    Write-Host $Description
    & $Command
    if ($LASTEXITCODE -ne 0) { throw "Не вдалося: $Description" }
}

$compose = @('compose', '--env-file', '.env.docker')
$dump = Join-Path $env:TEMP 'kvizi-import.json'
# Вивантажується саме база з теки проєкту, а не з DATA_DIR іншого запуску
Remove-Item Env:DATA_DIR, Env:POSTGRES_HOST -ErrorAction SilentlyContinue
# Без режиму UTF-8 Python на Windows пише вивантаження в кодуванні системи й падає на українських літерах
$env:PYTHONUTF8 = '1'

try {
    Invoke-Step 'Вивантажую дані з db.sqlite3...' {
        & .\venv\Scripts\python.exe manage.py dumpdata --natural-foreign --natural-primary `
            -e contenttypes -e auth.permission -e admin.logentry -e sessions -o $dump
    }
    Invoke-Step 'Копіюю вивантаження в контейнер...' { docker @compose cp $dump web:/tmp/kvizi-import.json }
    if (Test-Path media) {
        Invoke-Step 'Копіюю файли питань...' { docker @compose cp media/. web:/data/media/ }
    }
    # Після копіювання файли належать root, а сайт має змогу дописувати нові
    Invoke-Step 'Віддаю файли сайту...' {
        docker @compose exec -u root web chown -R kvizi:kvizi /data/media /tmp/kvizi-import.json
    }
    Invoke-Step 'Записую дані в нову базу...' {
        docker @compose exec web python manage.py import_quiz_data /tmp/kvizi-import.json
    }
    Write-Host 'Готово. Сайт у Docker має ті самі акаунти й квізи.'
} finally {
    # У вивантаженні є хеші паролів, тому воно не лишається на диску
    Remove-Item $dump -ErrorAction SilentlyContinue
    try { docker @compose exec -u root web rm -f /tmp/kvizi-import.json | Out-Null } catch {}
}
