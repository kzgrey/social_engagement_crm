[CmdletBinding()]
param(
  [Alias('Rmi')]
  [switch]$RemoveImage,
  [switch]$Volumes,
  [string]$EnvFile = '',
  [switch]$Help
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '_common.ps1')

if ($Help) {
  Write-Output @"
Usage: .\scripts\remove.ps1 [options]

Stop and remove all containers and networks for the Docker Compose deployment
($ComposeProjectName).
Host captures in PROJECT_REPOSITORY_PATH and the postgres_data volume are
preserved by default (pass -Volumes to also delete postgres_data).

Options:
  -RemoveImage, -Rmi  Also remove locally built Compose images ('--rmi local')
  -Volumes            Also remove named Docker volumes (DELETES postgres_data!)
  -EnvFile <path>     Path to .env file (default: .env at repository root)
  -Help               Show this help message
"@
  exit 0
}

Assert-DockerAvailable
$timing = Start-ScriptTiming -Label 'remove.ps1'
try {
$cfg = Get-StackConfig -EnvFile $EnvFile
Set-StackEnvironment -Config $cfg | Out-Null

Remove-LegacyStandaloneContainer -ContainerName $cfg.ServerConfig.ContainerName

$downArgs = @('-f', $ComposeFile, '-p', $ComposeProjectName, 'down')
if ($RemoveImage) {
  $downArgs += @('--rmi', 'local')
}
if ($Volumes) {
  $downArgs += '--volumes'
}

Write-Output "Removing Compose stack '$ComposeProjectName'..."
& docker compose @downArgs
if ($LASTEXITCODE -ne 0) {
  exit $LASTEXITCODE
}
Write-Output "Compose stack '$ComposeProjectName' removed."
} finally {
  Stop-ScriptTiming -Context $timing
}
