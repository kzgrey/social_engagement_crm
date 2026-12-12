[CmdletBinding()]
param(
  [string]$VenvPath = '',
  [switch]$SkipPipUpgrade,
  [switch]$Help
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# Delegate to the unified repository virtual environment setup script.
$setupVenv = Join-Path $PSScriptRoot 'setup-venv.ps1'
$params = @{}
if ($VenvPath) { $params.VenvPath = $VenvPath }
if ($SkipPipUpgrade) { $params.SkipPipUpgrade = $true }
if ($Help) { $params.Help = $true }

& $setupVenv @params
exit $LASTEXITCODE
