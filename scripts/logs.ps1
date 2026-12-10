[CmdletBinding()]
param(
  [switch]$NoFollow,
  [string]$Tail = '100',
  [string[]]$Service = @(),
  [string]$EnvFile = '',
  [switch]$Help,
  [Parameter(ValueFromRemainingArguments = $true)]
  [string[]]$Services
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '_common.ps1')

if ($Help) {
  Write-Output @"
Usage: .\scripts\logs.ps1 [options] [service...]

View logs from the Docker Compose deployment ($ComposeProjectName).
Pass one or more service names (e.g. postgres, collector-receiver, ingestor)
to filter output, or omit to show logs across the full stack.

Options:
  -NoFollow           Print logs and exit instead of streaming
  -Tail <lines>       Number of trailing log lines per service (default: 100)
  -Service <name[]>   Filter logs to specific Compose service(s)
  -EnvFile <path>     Path to receiver .env file (default: services\collector\receiver\.env)
  -Help               Show this help message
"@
  exit 0
}

Assert-DockerAvailable
$cfg = Get-StackConfig -EnvFile $EnvFile
Set-StackEnvironment -Config $cfg | Out-Null

if (-not (Test-ComposeStackExists)) {
  Write-Error "Compose stack '$ComposeProjectName' has no containers. Start with .\scripts\start.ps1."
  exit 1
}

$targetServices = @()
if ($Service) { $targetServices += $Service }
if ($Services) { $targetServices += $Services }

$logArgs = @('-f', $ComposeFile, '-p', $ComposeProjectName, 'logs', '--tail', $Tail)
if (-not $NoFollow) {
  $logArgs += '-f'
}
if ($targetServices.Count -gt 0) {
  $logArgs += $targetServices
}

& docker compose @logArgs
exit $LASTEXITCODE
