[CmdletBinding()]
param(
  [switch]$Recreate,
  [switch]$Build,
  [switch]$NoBuild,
  [switch]$Scan,
  [int]$Timeout = 10,
  [string]$DataDir = '',
  [string]$EnvFile = '',
  [switch]$Help
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '_common.ps1')

if ($Help) {
  Write-Output @"
Usage: .\scripts\restart.ps1 [options]

Restart all services in the Docker Compose deployment ($ComposeProjectName).

Options:
  -Recreate           Recreate Compose containers to apply .env or config changes
  -Build              Rebuild images and recreate Compose containers
  -NoBuild            Skip rebuilding images if containers must be created first
  -Scan               Trigger an immediate POST /ingest/scan after restart
  -Timeout <sec>      Seconds to wait when stopping containers during restart (default: 10)
  -DataDir <path>     Override host PROJECT_REPOSITORY_PATH (used when recreating/starting)
  -EnvFile <path>     Path to .env file (default: .env at repository root)
  -Help               Show this help message
"@
  exit 0
}

Assert-DockerAvailable
$timing = Start-ScriptTiming -Label 'restart.ps1'
try {
$cfg = Get-StackConfig -EnvFile $EnvFile
if (-not [string]::IsNullOrWhiteSpace($DataDir)) { $cfg.ProjectRepositoryPath = $DataDir }
Set-StackEnvironment -Config $cfg | Out-Null

if ($Build -or $Recreate -or (-not (Test-ComposeStackExists))) {
  $startScript = Join-Path $ScriptDir 'start.ps1'
  $startParams = @{}
  if ($Build -or $Recreate) {
    $startParams.Recreate = $true
    if ($Build) {
      $startParams.Build = $true
    } else {
      $startParams.NoBuild = $true
    }
  } elseif ($NoBuild) {
    $startParams.NoBuild = $true
  }
  if ($Scan) { $startParams.Scan = $true }
  if (-not [string]::IsNullOrWhiteSpace($DataDir)) { $startParams.DataDir = $DataDir }
  if (-not [string]::IsNullOrWhiteSpace($EnvFile)) { $startParams.EnvFile = $EnvFile }
  & $startScript @startParams
  exit $LASTEXITCODE
}

Write-Output "Restarting Compose stack '$ComposeProjectName'..."
& docker compose -f $ComposeFile -p $ComposeProjectName restart -t "$Timeout"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

if ($Scan) {
  Invoke-IngestScan -IngestorPort $cfg.IngestorPort
}

Write-StackSummary -Config $cfg
} finally {
  Stop-ScriptTiming -Context $timing
}
