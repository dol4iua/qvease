# Викладає свіжий код із GitHub на сайт у Docker. Запускає CI на цьому компʼютері,
# можна й вручну з теки проєкту: powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1
param([string]$Dir = $(if ($env:KVIZI_DIR) { $env:KVIZI_DIR } else { 'E:\Kvizi' }))
$ErrorActionPreference = 'Stop'

function Invoke-Step($Description, [scriptblock]$Command) {
    Write-Host $Description
    & $Command
    if ($LASTEXITCODE -ne 0) { throw "Не вдалося: $Description" }
}

Set-Location $Dir
# Лише перемотування вперед: якщо в теці сайту є власні зміни, викладка зупиняється й нічого не затирає
Invoke-Step 'Забираю код із GitHub...' { git fetch origin main }
Invoke-Step 'Оновлюю теку сайту...' { git merge --ff-only origin/main }
Invoke-Step 'Перезбираю й перезапускаю контейнери...' { docker compose --env-file .env.docker up -d --build }

# Сайт вважається викладеним, лише коли контейнер пройшов власну перевірку здоровʼя
$container = docker compose --env-file .env.docker ps -q web
for ($i = 0; $i -lt 36; $i++) {
    $health = docker inspect -f '{{.State.Health.Status}}' $container
    if ($health -eq 'healthy') { Write-Host 'Сайт оновлено й працює.'; exit 0 }
    Start-Sleep 5
}
docker compose --env-file .env.docker logs --tail 50 web
throw 'Сайт не став здоровим за 3 хвилини'
