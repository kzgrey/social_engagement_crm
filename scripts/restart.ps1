[CmdletBinding()]
param(
  [switch]$Recreate,
  [switch]$Build,
  [string]$Name = '',
  [string]$EnvFile = '',
  [switch]$Help
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '_common.ps1')

if ($Help) {
  Write-Output @"
Usage: restart.ps1 [options]

Restart the DOM capture server Docker container.

Options:
  -Recreate           Recreate the container to apply .env or image changes
  -Build              Rebuild the image and recreate the container
  -Name <name>        Container name (default: kass-dom-capture-server)
  -EnvFile <path>     Path to .env file (default: services\collector\receiver\.env)
  -Help               Show this help message
"@
  exit 0
}

Assert-DockerAvailable
$config = Get-ServerDockerConfig -EnvFile $EnvFile
$containerName = if (-not [string]::IsNullOrWhiteSpace($Name)) { $Name } else { $config.ContainerName }

if ($Build -or $Recreate -or -not (Test-DockerContainerExists -Name $containerName)) {
  $startScript = Join-Path $ScriptDir 'start.ps1'
  $startParams = @{
    Recreate = $true
    Name     = $containerName
  }
  if ($Build) {
    $startParams.Build = $true
  }
  if (-not [string]::IsNullOrWhiteSpace($EnvFile)) {
    $startParams.EnvFile = $EnvFile
  }
  & $startScript @startParams
  exit $LASTEXITCODE
}

Write-Output "Restarting container '$containerName'..."
& docker restart $containerName | Out-Null
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
Write-Output "Restarted '$containerName'."
