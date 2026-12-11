[CmdletBinding()]
param(
  [Alias('Rm', 'Down')]
  [switch]$Remove,
  [int]$Timeout = 10,
  [string]$EnvFile = '',
  [switch]$Help
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '_common.ps1')

if ($Help) {
  Write-Output @"
Usage: .\scripts\stop.ps1 [options]

Stop all running services in the Docker Compose deployment ($ComposeProjectName).
Named volumes (postgres_data) and host captures are always preserved.

Options:
  -Remove, -Rm, -Down  Stop and remove Compose containers and network ('docker compose down')
  -Timeout <sec>       Seconds to wait before killing containers on stop (default: 10)
  -EnvFile <path>      Path to .env file (default: .env at repository root)
  -Help                Show this help message
"@
  exit 0
}

Assert-DockerAvailable
$timing = Start-ScriptTiming -Label 'stop.ps1'
try {
$cfg = Get-StackConfig -EnvFile $EnvFile
Set-StackEnvironment -Config $cfg | Out-Null

if (-not (Test-ComposeStackExists)) {
  Write-Output "Compose stack '$ComposeProjectName' has no containers."
  exit 0
}

if ($Remove) {
  Write-Output "Stopping and removing Compose stack '$ComposeProjectName' containers (preserving volumes and host data)..."
  & docker compose -f $ComposeFile -p $ComposeProjectName down
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
  Write-Output "Stopped and removed '$ComposeProjectName' containers."
} else {
  Write-Output "Stopping Compose stack '$ComposeProjectName'..."
  & docker compose -f $ComposeFile -p $ComposeProjectName stop -t "$Timeout"
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
  Write-Output "Stopped '$ComposeProjectName'."
}
} finally {
  Stop-ScriptTiming -Context $timing
}
