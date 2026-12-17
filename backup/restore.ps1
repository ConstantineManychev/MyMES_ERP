param(
    [string]$ProjectDir = (Split-Path -Parent $PSScriptRoot),
    [string]$OdooDb = 'Abellio_Odoo',
    [switch]$Yes
)

. (Join-Path $PSScriptRoot 'common.ps1')

$RestoreDir = Join-Path $ProjectDir 'backup\restore'

Set-Location $ProjectDir
$settings = Read-DotEnv (Join-Path $ProjectDir '.env')
$odooUser = $settings['DB_USER']
$telemetryUser = $settings['TELEMETRY_USER']
$telemetryDb = $settings['TELEMETRY_DB']

foreach ($name in 'odoo.dump', 'telemetry.dump')
{
    if (-not (Test-Path (Join-Path $RestoreDir $name)))
    {
        throw "Missing $name in $RestoreDir. Extract Abellio_backup.tar into $ProjectDir first."
    }
}
$infoFile = Join-Path $RestoreDir 'info.txt'
if (-not (Test-Path $infoFile))
{
    throw "Missing info.txt in $RestoreDir"
}
Get-Content $infoFile | Select-Object -First 3 | Write-Host
$timescaleVersion = ((Get-Content $infoFile | Where-Object { $_ -like 'timescaledb extension:*' }) -replace '^timescaledb extension:\s*', '').Trim()
if (-not $timescaleVersion)
{
    throw "TimescaleDB version is missing in $infoFile"
}
if (-not $Yes)
{
    Write-Host "Databases $OdooDb and $telemetryDb will be DROPPED and restored from $RestoreDir."
    if ((Read-Host 'Type RESTORE to continue') -ne 'RESTORE')
    {
        throw 'Cancelled'
    }
}

docker compose stop odoo nginx | Out-Null
Invoke-Native 'Start databases' { docker compose up -d odoo_db timescale_db } | Out-Null
Wait-Postgres 'odoo_db' $odooUser
Wait-Postgres 'timescale_db' $telemetryUser

$available = Invoke-Native 'Check TimescaleDB version' {
    docker compose exec -T timescale_db psql -U $telemetryUser -d postgres -Atc "SELECT count(*) FROM pg_available_extension_versions WHERE name = 'timescaledb' AND version = '$timescaleVersion'"
}
if ("$available".Trim() -ne '1')
{
    throw "The TimescaleDB image has no extension version $timescaleVersion. Set image: timescale/timescaledb:${timescaleVersion}-pg15 in docker-compose.yml, run docker compose pull timescale_db and docker compose up -d timescale_db, then run this script again."
}

Write-Host 'Restoring Odoo database...'
Invoke-Native 'Copy Odoo dump' { docker compose cp (Join-Path $RestoreDir 'odoo.dump') odoo_db:/tmp/odoo.dump } | Out-Null
Invoke-Native 'Drop Odoo database' { docker compose exec -T odoo_db dropdb -U $odooUser --force --if-exists $OdooDb }
Invoke-Native 'Create Odoo database' { docker compose exec -T odoo_db createdb -U $odooUser $OdooDb }
Invoke-Native 'Restore Odoo database' { docker compose exec -T odoo_db pg_restore -U $odooUser -d $OdooDb --no-owner -j 4 /tmp/odoo.dump }
Invoke-Native 'Remove Odoo dump' { docker compose exec -T odoo_db rm -f /tmp/odoo.dump }

Write-Host 'Restoring telemetry database...'
Invoke-Native 'Copy telemetry dump' { docker compose cp (Join-Path $RestoreDir 'telemetry.dump') timescale_db:/tmp/telemetry.dump } | Out-Null
Invoke-Native 'Drop telemetry database' { docker compose exec -T timescale_db dropdb -U $telemetryUser --force --if-exists $telemetryDb }
Invoke-Native 'Create telemetry database' { docker compose exec -T timescale_db createdb -U $telemetryUser $telemetryDb }
Invoke-Native 'Create TimescaleDB extension' { docker compose exec -T timescale_db psql -U $telemetryUser -d $telemetryDb -v ON_ERROR_STOP=1 -c "CREATE EXTENSION IF NOT EXISTS timescaledb VERSION '$timescaleVersion'" }
Invoke-Native 'Prepare TimescaleDB restore' { docker compose exec -T timescale_db psql -U $telemetryUser -d $telemetryDb -v ON_ERROR_STOP=1 -c 'SELECT timescaledb_pre_restore()' }
docker compose exec -T timescale_db pg_restore -U $telemetryUser -d $telemetryDb --no-owner /tmp/telemetry.dump
$telemetryCode = $LASTEXITCODE
Invoke-Native 'Finish TimescaleDB restore' { docker compose exec -T timescale_db psql -U $telemetryUser -d $telemetryDb -v ON_ERROR_STOP=1 -c 'SELECT timescaledb_post_restore()' }
Invoke-Native 'Remove telemetry dump' { docker compose exec -T timescale_db rm -f /tmp/telemetry.dump }

Invoke-Native 'Start all services' { docker compose up -d } | Out-Null
if ($telemetryCode -ne 0)
{
    Write-Warning "pg_restore of the telemetry database exited with code $telemetryCode. Read the messages above before using the system."
}
Write-Host 'Restore finished. Check: docker compose ps; docker compose logs --tail 100 odoo'
