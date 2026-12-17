param(
    [string]$ProjectDir = (Split-Path -Parent $PSScriptRoot),
    [string]$OdooDb = 'Abellio_Odoo'
)

. (Join-Path $PSScriptRoot 'common.ps1')

$BackupDir = Join-Path $ProjectDir 'backup'
$StageDir = Join-Path $BackupDir 'restore'
$Target = Join-Path $BackupDir 'Abellio_backup.tar'
$Partial = "$Target.partial"
$LogFile = Join-Path $BackupDir 'backup.log'
$FilestoreVolume = 'filestore'
$FilestoreMount = '/var/lib/odoo/'
$ProjectItems = @(
    'docker-compose.yml', 'Dockerfile', '.env', '.gitignore', '.gitattributes', 'README.md',
    'config', 'nginx', 'custom_addons', 'externals', 'db_migrations', 'init_db',
    'backup/common.ps1', 'backup/backup.ps1', 'backup/restore.ps1', 'backup/RESTORE.md'
)

function Write-Log([string]$Message)
{
    $line = '{0:yyyy-MM-dd HH:mm:ss} {1}' -f (Get-Date), $Message
    Add-Content -Path $LogFile -Value $line -Encoding UTF8
}

function Save-Dump([string]$Service, [string]$User, [string]$Database, [string]$FileName)
{
    $remote = "/tmp/$FileName"
    $local = Join-Path $StageDir $FileName
    Invoke-Native "$Service dump" { docker compose exec -T $Service pg_dump -U $User -Fc -f $remote $Database } | Out-Null
    Invoke-Native "$Service dump check" { docker compose exec -T $Service pg_restore -l $remote } | Out-Null
    Invoke-Native "$Service dump copy" { docker compose cp "${Service}:$remote" $local } | Out-Null
    Invoke-Native "$Service dump cleanup" { docker compose exec -T $Service rm -f $remote } | Out-Null
    Write-Log ('{0}: {1:N0} MB' -f $FileName, ((Get-Item $local).Length / 1MB))
}

function Get-FilestorePath
{
    $probe = "from odoo.tools import config; config.parse_config([]); print(config.filestore('$OdooDb'))"
    $output = Invoke-Native 'Filestore lookup' { docker compose exec -T odoo python3 -c $probe }
    $containerPath = ([string]($output | Select-Object -Last 1)).Trim()
    if (-not $containerPath.StartsWith($FilestoreMount))
    {
        throw "Filestore $containerPath is outside the $FilestoreVolume volume"
    }
    $relative = "$FilestoreVolume/" + $containerPath.Substring($FilestoreMount.Length)
    if (-not (Test-Path (Join-Path $ProjectDir $relative)))
    {
        throw "Filestore not found: $relative"
    }
    return $relative
}

function Write-Info([hashtable]$Settings, [string]$Filestore)
{
    $modules = Invoke-Native 'Odoo module versions' {
        docker compose exec -T odoo_db psql -U $Settings['DB_USER'] -d $OdooDb -Atc "SELECT name || ' ' || coalesce(latest_version, '') FROM ir_module_module WHERE state = 'installed' AND (name LIKE 'mes%' OR name LIKE 'queue%') ORDER BY name"
    }
    $timescale = Invoke-Native 'TimescaleDB version' {
        docker compose exec -T timescale_db psql -U $Settings['TELEMETRY_USER'] -d $Settings['TELEMETRY_DB'] -Atc "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'"
    }
    $images = Invoke-Native 'Image list' { docker compose images }
    $created = 'created: {0:yyyy-MM-dd HH:mm:ss}' -f (Get-Date)
    $lines = @($created, "odoo database: $OdooDb", "filestore: $Filestore", "timescaledb extension: $timescale", '', 'modules:')
    $lines += $modules
    $lines += @('', 'images:')
    $lines += $images
    Set-Content -Path (Join-Path $StageDir 'info.txt') -Value $lines -Encoding UTF8
}

Set-Location $ProjectDir
$exitCode = 0
try
{
    Write-Log 'Backup started'
    $settings = Read-DotEnv (Join-Path $ProjectDir '.env')
    $filestorePath = Get-FilestorePath
    Write-Log "Filestore: $filestorePath"
    if (Test-Path $StageDir)
    {
        Remove-Item $StageDir -Recurse -Force
    }
    New-Item -ItemType Directory -Path $StageDir | Out-Null
    if (Test-Path $Partial)
    {
        Remove-Item $Partial -Force
    }

    Save-Dump 'odoo_db' $settings['DB_USER'] $OdooDb 'odoo.dump'
    Save-Dump 'timescale_db' $settings['TELEMETRY_USER'] $settings['TELEMETRY_DB'] 'telemetry.dump'
    Write-Info $settings $filestorePath

    $items = @($ProjectItems | Where-Object { Test-Path (Join-Path $ProjectDir $_) })
    $items += @($filestorePath, 'backup/restore')
    Invoke-Native 'Archive' { tar -cf $Partial -C $ProjectDir @items } | Out-Null
    Invoke-Native 'Archive check' { tar -tf $Partial } | Out-Null
    Move-Item -Path $Partial -Destination $Target -Force
    Write-Log ('Backup done: {0} ({1:N0} MB)' -f $Target, ((Get-Item $Target).Length / 1MB))
}
catch
{
    Write-Log "Backup FAILED, previous backup kept: $($_.Exception.Message)"
    $exitCode = 1
}
finally
{
    if (Test-Path $Partial)
    {
        Remove-Item $Partial -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path $StageDir)
    {
        Remove-Item $StageDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
exit $exitCode
