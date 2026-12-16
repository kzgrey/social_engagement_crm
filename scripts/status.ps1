[CmdletBinding()]
param(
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
Usage: .\scripts\status.ps1 [options] [service...]

Show container status, mounts, and health endpoints for the Docker Compose
deployment ($ComposeProjectName).

Options:
  -Service <name[]>   Limit container listing to specific Compose service(s)
  -EnvFile <path>     Path to .env file (default: .env at repository root)
  -Help               Show this help message
"@
  exit 0
}

Assert-DockerAvailable
$timing = Start-ScriptTiming -Label 'status.ps1'
try {
$cfg = Get-StackConfig -EnvFile $EnvFile
Set-StackEnvironment -Config $cfg | Out-Null

if (-not (Test-ComposeStackExists)) {
  Write-Output "Compose stack '$ComposeProjectName': not created (run .\scripts\start.ps1)"
  exit 1
}

Write-Output "Compose Stack : $ComposeProjectName ($ComposeFile)"
Write-Output "Captures Host : $($cfg.ProjectRepositoryPath)"
Write-Output ''

$targetServices = @()
if ($Service) { $targetServices += $Service }
if ($Services) { $targetServices += $Services }

$psArgs = @('-f', $ComposeFile, '-p', $ComposeProjectName, 'ps', '-a')
if ($targetServices.Count -gt 0) {
  $psArgs += $targetServices
}
& docker compose @psArgs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Output ''
Write-Output 'Endpoint Checks:'
$endpoints = @(
  @{ Label = 'Capture Receiver'; Url = "http://$($cfg.BindHost):$($cfg.Port)/health" },
  @{ Label = 'Ingestor Health '; Url = "http://127.0.0.1:$($cfg.IngestorPort)/health" },
  @{ Label = 'Ingestor Stats  '; Url = "http://127.0.0.1:$($cfg.IngestorPort)/stats" },
  @{ Label = 'Enricher Health '; Url = "http://127.0.0.1:$($cfg.EnricherPort)/health" },
  @{ Label = 'Enricher Stats  '; Url = "http://127.0.0.1:$($cfg.EnricherPort)/stats" },
  @{ Label = 'Viewer Health   '; Url = "http://127.0.0.1:$($cfg.ViewerPort)/health" }
)
foreach ($ep in $endpoints) {
  try {
    $resp = Invoke-WebRequest -Uri $ep.Url -UseBasicParsing -TimeoutSec 5
    Write-Output "  $($ep.Label) ($($ep.Url)): $($resp.Content)"
  } catch {
    Write-Output "  $($ep.Label) ($($ep.Url)): (unreachable)"
  }
}
} finally {
  Stop-ScriptTiming -Context $timing
}
