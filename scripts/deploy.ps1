[CmdletBinding()]
param(
  [switch]$NoBuild,
  [switch]$Down,
  [switch]$Status,
  [switch]$Logs,
  [switch]$Scan,
  [string]$DataDir = '',
  [string]$EnvFile = '',
  [switch]$Help
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '_common.ps1')

if ($Help) {
  Write-Output @"
Usage: .\scripts\deploy.ps1 [options]

Push-button Docker Compose deployment for the PostgreSQL database, Collector Capture
Receiver, and PostgreSQL Ingestor services (with host PROJECT_REPOSITORY_PATH mount).

Options:
  -NoBuild         Skip rebuilding images before starting containers
  -Down            Stop and remove the Compose containers (preserves postgres_data & host captures)
  -Status          Show container status and health checks
  -Logs            Stream service logs (Ctrl+C to stop following)
  -Scan            Trigger an immediate POST /ingest/scan after deploy
  -DataDir <path>  Override host PROJECT_REPOSITORY_PATH for this run
  -EnvFile <path>  Optional receiver .env path (default: services\collector\receiver\.env)
  -Help            Show this help message
"@
  exit 0
}

Assert-DockerAvailable
$cfg = Get-StackConfig -EnvFile $EnvFile
$rawDataDir = if (-not [string]::IsNullOrWhiteSpace($DataDir)) { $DataDir } else { $cfg.ProjectRepositoryPath }
$hostDataDir = Resolve-HostPath -Path $rawDataDir

$env:HOST = $cfg.BindHost
$env:PORT = $cfg.Port
$env:PROJECT_REPOSITORY_PATH = $hostDataDir
$env:CAPTURE_API_KEY = $cfg.CaptureApiKey
$env:POSTGRES_USER = $cfg.PostgresUser
$env:POSTGRES_PASSWORD = $cfg.PostgresPassword
$env:POSTGRES_DB = $cfg.PostgresDb
$env:POSTGRES_PORT = $cfg.PostgresPort
$env:INGESTOR_PORT = $cfg.IngestorPort
$env:INGEST_POLL_INTERVAL_SECONDS = $cfg.IngestPollInterval

if ($Down) {
  Write-Output "Stopping Compose stack '$ComposeProjectName'..."
  & docker compose -f $ComposeFile -p $ComposeProjectName down
  exit $LASTEXITCODE
}

if ($Status) {
  & docker compose -f $ComposeFile -p $ComposeProjectName ps
  exit $LASTEXITCODE
}

if ($Logs) {
  & docker compose -f $ComposeFile -p $ComposeProjectName logs -f --tail 100
  exit $LASTEXITCODE
}

# Remove legacy standalone capture-server container if present so port 8787 does not conflict
$legacyName = $cfg.ServerConfig.ContainerName
if (Test-DockerContainerExists -Name $legacyName) {
  $composeLabel = & docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' $legacyName 2>$null
  if ($composeLabel -ne $ComposeProjectName) {
    Write-Output "Removing standalone container '$legacyName' before starting Compose stack..."
    & docker rm -f $legacyName | Out-Null
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
  }
}

$composeArgs = @('-f', $ComposeFile, '-p', $ComposeProjectName, 'up', '-d', '--wait')
if (-not $NoBuild) {
  $composeArgs += '--build'
}

Write-Output "Deploying '$ComposeProjectName' (data: $hostDataDir)..."
& docker compose @composeArgs
if ($LASTEXITCODE -ne 0) {
  exit $LASTEXITCODE
}

if ($Scan) {
  $scanUrl = "http://127.0.0.1:$($cfg.IngestorPort)/ingest/scan"
  Write-Output "Triggering immediate ingest scan at $scanUrl ..."
  $scanResult = Invoke-RestMethod -Uri $scanUrl -Method Post
  Write-Output ($scanResult | ConvertTo-Json -Depth 5)
}

Write-Output ''
Write-Output 'Stack is running:'
Write-Output "  Capture Receiver : http://$($cfg.BindHost):$($cfg.Port)/health"
Write-Output "  Ingestor Health  : http://127.0.0.1:$($cfg.IngestorPort)/health"
Write-Output "  Ingestor Stats   : http://127.0.0.1:$($cfg.IngestorPort)/stats"
Write-Output "  Postgres         : 127.0.0.1:$($cfg.PostgresPort) (db=$($cfg.PostgresDb), user=$($cfg.PostgresUser))"
Write-Output "  Captures Folder  : $hostDataDir"
Write-Output ''
Write-Output 'Helpful commands:'
Write-Output '  .\scripts\psql.ps1        Open interactive psql session'
Write-Output '  .\scripts\db-backup.ps1   Back up Postgres database to host'
