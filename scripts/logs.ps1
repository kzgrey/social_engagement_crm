[CmdletBinding()]
param(
  [switch]$NoFollow,
  [string]$Tail = '100',
  [string]$Name = '',
  [string]$EnvFile = '',
  [switch]$Help
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '_common.ps1')

if ($Help) {
  Write-Output @"
Usage: logs.ps1 [options]

View logs from the DOM capture server Docker container.

Options:
  -NoFollow           Print logs and exit instead of streaming
  -Tail <lines>       Number of trailing log lines to show (default: 100)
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
  Write-Error "Container '$containerName' does not exist."
  exit 1
}

$logArgs = @('logs', '--tail', $Tail)
if (-not $NoFollow) {
  $logArgs += '-f'
}
$logArgs += $containerName

& docker @logArgs
exit $LASTEXITCODE
