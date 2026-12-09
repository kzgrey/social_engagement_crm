[CmdletBinding()]
param(
  [string]$Name = '',
  [string]$EnvFile = '',
  [switch]$Help
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '_common.ps1')

if ($Help) {
  Write-Output @"
Usage: status.ps1 [options]

Show status, port bindings, mount configuration, and health of the server container.

Options:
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
  Write-Output "Container '${containerName}': not created"
  exit 1
}

$state = (& docker inspect -f '{{.State.Status}}' $containerName).Trim()
$health = (& docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}n/a{{end}}' $containerName).Trim()
$image = (& docker inspect -f '{{.Config.Image}}' $containerName).Trim()
$mounts = & docker inspect -f '{{range .Mounts}}{{.Source}} -> {{.Destination}} ({{.Type}}){{"\n"}}{{end}}' $containerName

$prevPref = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
try {
  $ports = & docker port $containerName 2>$null
} finally {
  $ErrorActionPreference = $prevPref
}

Write-Output "Container : $containerName"
Write-Output "Image     : $image"
Write-Output "State     : $state (health: $health)"

if ($ports) {
  Write-Output 'Ports     :'
  foreach ($line in $ports) {
    if (-not [string]::IsNullOrWhiteSpace($line)) {
      Write-Output "  $line"
    }
  }
}

if ($mounts) {
  Write-Output 'Mounts    :'
  foreach ($line in $mounts) {
    if (-not [string]::IsNullOrWhiteSpace($line)) {
      Write-Output "  $line"
    }
  }
}

if ($state -eq 'running') {
  $healthUrl = "http://$($config.BindHost):$($config.Port)/health"
  Write-Output 'Health    :'
  try {
    $response = Invoke-WebRequest -Uri $healthUrl -UseBasicParsing -TimeoutSec 5
    Write-Output "  $($response.Content)"
  } catch {
    Write-Output "  (unreachable on $healthUrl)"
  }
}
