[CmdletBinding()]
param(
  [switch]$Build,
  [switch]$NoBuild,
  [Alias('Force')]
  [switch]$Recreate,
  [switch]$Scan,
  [Alias('Host')]
  [string]$BindHost = '',
  [string]$Port = '',
  [string]$DataDir = '',
  [string]$EnvFile = '',
  [switch]$Help
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '_common.ps1')

if ($Help) {
  Write-Output @"
Usage: .\scripts\start.ps1 [options]

Build (unless -NoBuild) and start the full Docker Compose deployment
(PostgreSQL, Collector Capture Receiver, and PostgreSQL Ingestor),
bind-mounting host PROJECT_REPOSITORY_PATH to $ContainerDataPath.

Options:
  -Build              Rebuild Docker images before starting (default)
  -NoBuild            Skip rebuilding Docker images before starting
  -Recreate, -Force   Force-recreate all Compose containers
  -Scan               Trigger an immediate POST /ingest/scan after services are healthy
  -BindHost <host>    Host IP to bind receiver port on (default from .env or 127.0.0.1)
  -Port <port>        Host and container receiver port (default from .env or 8787)
  -DataDir <path>     Override host PROJECT_REPOSITORY_PATH for this run
  -EnvFile <path>     Path to .env file (default: .env at repository root)
  -Help               Show this help message
"@
  exit 0
}

Assert-DockerAvailable
$timing = Start-ScriptTiming -Label 'start.ps1'
try {
$cfg = Get-StackConfig -EnvFile $EnvFile

if (-not [string]::IsNullOrWhiteSpace($BindHost)) { $cfg.BindHost = $BindHost }
if (-not [string]::IsNullOrWhiteSpace($Port)) { $cfg.Port = $Port }
if (-not [string]::IsNullOrWhiteSpace($DataDir)) { $cfg.ProjectRepositoryPath = $DataDir }

$hostDataDir = Set-StackEnvironment -Config $cfg -ResolveDataDir
Remove-LegacyStandaloneContainer -ContainerName $cfg.ServerConfig.ContainerName

$shouldBuild = $Build -or (-not $NoBuild)
$composeArgs = @('-f', $ComposeFile, '-p', $ComposeProjectName, 'up', '-d', '--wait')
if ($shouldBuild) {
  $composeArgs += '--build'
}
if ($Recreate) {
  $composeArgs += '--force-recreate'
}

Write-Output "Starting Compose stack '$ComposeProjectName' (data: $hostDataDir)..."
& docker compose @composeArgs
if ($LASTEXITCODE -ne 0) {
  exit $LASTEXITCODE
}

if ($Scan) {
  Invoke-IngestScan -IngestorPort $cfg.IngestorPort
}

Write-StackSummary -Config $cfg
} finally {
  Stop-ScriptTiming -Context $timing
}
