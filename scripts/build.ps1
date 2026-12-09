[CmdletBinding()]
param(
  [string]$Tag = '',
  [switch]$NoCache,
  [string]$EnvFile = '',
  [switch]$Help
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '_common.ps1')

if ($Help) {
  Write-Output @"
Usage: build.ps1 [options]

Build the Docker image for the DOM capture server.

Options:
  -Tag <image:tag>    Override the Docker image name/tag (default: kass-dom-capture-server:latest)
  -NoCache            Build the image without using Docker layer cache
  -EnvFile <path>     Path to .env file (default: services\collector\receiver\.env)
  -Help               Show this help message
"@
  exit 0
}

Assert-DockerAvailable
$config = Get-ServerDockerConfig -EnvFile $EnvFile

$imageName = if (-not [string]::IsNullOrWhiteSpace($Tag)) { $Tag } else { $config.ImageName }
$dockerfilePath = Join-Path $ServerDir 'Dockerfile'

$buildArgs = @('build', '-f', $dockerfilePath, '-t', $imageName)
if ($NoCache) {
  $buildArgs += '--no-cache'
}
$buildArgs += $ServerDir

Write-Output "Building Docker image '$imageName' from $ServerDir..."
& docker @buildArgs
if ($LASTEXITCODE -ne 0) {
  exit $LASTEXITCODE
}
Write-Output "Successfully built '$imageName'."
