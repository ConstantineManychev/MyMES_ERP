$ErrorActionPreference = 'Stop'

function Invoke-Native([string]$Step, [scriptblock]$Command)
{
    $output = & $Command
    if ($LASTEXITCODE -ne 0)
    {
        throw "$Step failed with exit code $LASTEXITCODE"
    }
    return $output
}

function Read-DotEnv([string]$Path)
{
    if (-not (Test-Path $Path))
    {
        throw "File not found: $Path"
    }
    $values = @{}
    foreach ($line in Get-Content -Path $Path)
    {
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith('#') -or -not $trimmed.Contains('='))
        {
            continue
        }
        $key, $value = $trimmed.Split('=', 2)
        $values[$key.Trim()] = $value.Trim().Trim('"').Trim("'")
    }
    foreach ($required in 'DB_USER', 'TELEMETRY_USER', 'TELEMETRY_DB')
    {
        if (-not $values[$required])
        {
            throw "$required is missing in $Path"
        }
    }
    return $values
}

function Wait-Postgres([string]$Service, [string]$User)
{
    for ($attempt = 1; $attempt -le 90; $attempt++)
    {
        docker compose exec -T $Service pg_isready -h 127.0.0.1 -U $User | Out-Null
        if ($LASTEXITCODE -eq 0)
        {
            return
        }
        Start-Sleep -Seconds 2
    }
    throw "$Service did not become ready"
}
