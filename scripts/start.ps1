[CmdletBinding()]
param(
  [switch]$Build,
  [Alias('Force')]
  [switch]$Recreate,
  [Alias('Host')]
  [string]$BindHost = '',
  [string]$Port = '',
  [string]$DataDir = '',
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
Usage: start.ps1 [options]

Create and start the Docker container running the DOM capture server,
bind-mounting host PROJECT_REPOSITORY_PATH to $ContainerDataPath inside the container.

Options:
  -Build              Build the Docker image before starting
  -Recreate, -Force   Remove any existing container and create a fresh one
  -BindHost <host>    Host IP to bind port on (default from .env or 127.0.0.1)
  -Port <port>        Host and container port (default from .env or 8787)
  -DataDir <path>     Host directory to mount (default: PROJECT_REPOSITORY_PATH)
  -Name <name>        Container name (default: kass-dom-capture-server)
  -Image <image:tag>  Docker image to run (default: kass-dom-capture-server:latest)
  -EnvFile <path>     Path to .env file (default: services\collector\receiver\.env)
  -Help               Show this help message
"@
  exit 0
}

Assert-DockerAvailable
$config = Get-ServerDockerConfig -EnvFile $EnvFile

$resolvedHost = if (-not [string]::IsNullOrWhiteSpace($BindHost)) { $BindHost } else { $config.BindHost }
$resolvedPort = if (-not [string]::IsNullOrWhiteSpace($Port)) { $Port } else { $config.Port }
$resolvedRepoPath = if (-not [string]::IsNullOrWhiteSpace($DataDir)) { $DataDir } else { $config.ProjectRepositoryPath }
$containerName = if (-not [string]::IsNullOrWhiteSpace($Name)) { $Name } else { $config.ContainerName }
$imageName = if (-not [string]::IsNullOrWhiteSpace($Image)) { $Image } else { $config.ImageName }

$hostDataPath = Resolve-HostPath -Path $resolvedRepoPath

if ($Build -or -not (Test-DockerImageExists -ImageName $imageName)) {
  $buildScript = Join-Path $ScriptDir 'build.ps1'
  $buildParams = @{ Tag = $imageName }
  if (-not [string]::IsNullOrWhiteSpace($EnvFile)) {
    $buildParams.EnvFile = $EnvFile
  }
  & $buildScript @buildParams
  if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
  }
}

if (Test-DockerContainerExists -Name $containerName) {
  if (Test-DockerContainerRunning -Name $containerName) {
    if ($Recreate) {
      Write-Output "Recreating running container '$containerName'..."
      & docker rm -f $containerName | Out-Null
      if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    } else {
      Write-Output "Container '$containerName' is already running."
      Write-Output 'Use -Recreate to replace it with updated configuration, or run scripts\status.ps1.'
      exit 0
    }
  } else {
    Write-Output "Removing stopped container '$containerName' to apply current configuration..."
    & docker rm $containerName | Out-Null
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
  }
}

$runArgs = @(
  'run',
  '-d',
  '--init',
  '--name', $containerName,
  '--restart', 'unless-stopped',
  '-p', "${resolvedHost}:${resolvedPort}:${resolvedPort}",
  '-v', "${hostDataPath}:${ContainerDataPath}",
  '-e', 'HOST=0.0.0.0',
  '-e', "PORT=${resolvedPort}",
  '-e', "PROJECT_REPOSITORY_PATH=${ContainerDataPath}"
)

if (-not [string]::IsNullOrWhiteSpace($config.CaptureApiKey)) {
  $runArgs += @('-e', "CAPTURE_API_KEY=$($config.CaptureApiKey)")
}

$runArgs += $imageName

Write-Output "Starting container '$containerName'..."
$containerId = (& docker @runArgs).Trim()
if ($LASTEXITCODE -ne 0) {
  exit $LASTEXITCODE
}

$shortId = if ($containerId.Length -ge 12) { $containerId.Substring(0, 12) } else { $containerId }
Write-Output "Container started: $containerName ($shortId)"
Write-Output "  Server URL : http://${resolvedHost}:${resolvedPort}"
Write-Output "  Health URL : http://${resolvedHost}:${resolvedPort}/health"
Write-Output "  Host Mount : $hostDataPath -> $ContainerDataPath"
