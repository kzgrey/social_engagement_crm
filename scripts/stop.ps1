[CmdletBinding()]
param(
  [Alias('Rm')]
  [switch]$Remove,
  [int]$Timeout = 10,
  [string]$Name = '',
  [string]$EnvFile = '',
  [switch]$Help
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '_common.ps1')

if ($Help) {
  Write-Output @"
Usage: stop.ps1 [options]

Stop the running DOM capture server Docker container.

Options:
  -Remove, -Rm        Remove the container after stopping it
  -Timeout <sec>      Seconds to wait before killing (default: 10)
  -Name <name>        Container name (default: kass-dom-capture-server)
  -EnvFile <path>     Path to .env file (default: services\collector\receiver\.env)
  -Help               Show this help message
"@
  exit 0
}

Assert-DockerAvailable
$config = Get-ServerDockerConfig -EnvFile $EnvFile
$containerName = if (-not [string]::IsNullOrWhiteSpace($Name)) { $Name } else { $config.ContainerName }

if (-not (Test-DockerContainerExists -Name $containerName)) {
  Write-Output "Container '$containerName' does not exist."
  exit 0
}

if (Test-DockerContainerRunning -Name $containerName) {
  Write-Output "Stopping container '$containerName'..."
  & docker stop -t "$Timeout" $containerName | Out-Null
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
  Write-Output "Stopped '$containerName'."
} else {
  Write-Output "Container '$containerName' is already stopped."
}

if ($Remove) {
  & docker rm $containerName | Out-Null
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
  Write-Output "Removed '$containerName'."
}
