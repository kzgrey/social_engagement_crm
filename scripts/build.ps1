[CmdletBinding()]
param(
  [switch]$NoCache,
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
Usage: .\scripts\build.ps1 [options] [service...]

Build the Docker Compose images for $ComposeProjectName
(default: all buildable active services: collector-receiver, ingestor).

Options:
  -NoCache            Build images without using Docker layer cache
  -Service <name[]>   Limit build to specific Compose service(s)
  -EnvFile <path>     Path to .env file (default: .env at repository root)
  -Help               Show this help message
"@
  exit 0
}

Assert-DockerAvailable
$timing = Start-ScriptTiming -Label 'build.ps1'
try {
$cfg = Get-StackConfig -EnvFile $EnvFile
Set-StackEnvironment -Config $cfg | Out-Null

$targetServices = @()
if ($Service) { $targetServices += $Service }
if ($Services) { $targetServices += $Services }

$composeArgs = @('-f', $ComposeFile, '-p', $ComposeProjectName, 'build')
if ($NoCache) {
  $composeArgs += '--no-cache'
}
if ($targetServices.Count -gt 0) {
  $composeArgs += $targetServices
}

Write-Output "Building Docker Compose images for '$ComposeProjectName'..."
& docker compose @composeArgs
if ($LASTEXITCODE -ne 0) {
  exit $LASTEXITCODE
}
Write-Output "Successfully built Compose images for '$ComposeProjectName'."
} finally {
  Stop-ScriptTiming -Context $timing
}
