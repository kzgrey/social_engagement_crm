[CmdletBinding()]
param(
  [Alias('Rmi')]
  [switch]$RemoveImage,
  [string]$Name = '',
  [string]$Image = '',
  [string]$EnvFile = '',
  [switch]$Help
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '_common.ps1')

if ($Help) {
  Write-Output @"
Usage: remove.ps1 [options]

Stop and remove the DOM capture server Docker container.
Host data in PROJECT_REPOSITORY_PATH is never deleted.

Options:
  -RemoveImage, -Rmi  Also remove the Docker image
  -Name <name>        Container name (default: kass-dom-capture-server)
  -Image <image:tag>  Docker image name (default: kass-dom-capture-server:latest)
  -EnvFile <path>     Path to .env file (default: services\collector\receiver\.env)
  -Help               Show this help message
"@
  exit 0
}

Assert-DockerAvailable
$config = Get-ServerDockerConfig -EnvFile $EnvFile
$containerName = if (-not [string]::IsNullOrWhiteSpace($Name)) { $Name } else { $config.ContainerName }
$imageName = if (-not [string]::IsNullOrWhiteSpace($Image)) { $Image } else { $config.ImageName }

if (Test-DockerContainerExists -Name $containerName) {
  Write-Output "Removing container '$containerName'..."
  & docker rm -f $containerName | Out-Null
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
  Write-Output "Removed container '$containerName'."
} else {
  Write-Output "Container '$containerName' does not exist."
}

if ($RemoveImage) {
  if (Test-DockerImageExists -ImageName $imageName) {
    Write-Output "Removing image '$imageName'..."
    & docker rmi $imageName | Out-Null
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    Write-Output "Removed image '$imageName'."
  } else {
    Write-Output "Image '$imageName' does not exist."
  }
}
