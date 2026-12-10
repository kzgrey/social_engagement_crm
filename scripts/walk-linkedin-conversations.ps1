[CmdletBinding()]
param(
  [Parameter(ValueFromRemainingArguments = $true)]
  [string[]]$CliArgs
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$PythonPaths = @(
  (Join-Path $RepoRoot 'packages\contracts\src'),
  (Join-Path $RepoRoot 'packages\canonical-model\src'),
  (Join-Path $RepoRoot 'services\collector\automation\src')
)
$Joined = ($PythonPaths -join [System.IO.Path]::PathSeparator)
if ($env:PYTHONPATH) {
  $env:PYTHONPATH = "$Joined$([System.IO.Path]::PathSeparator)$($env:PYTHONPATH)"
} else {
  $env:PYTHONPATH = $Joined
}

$pyCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pyCmd) {
  $pyCmd = Get-Command python3 -ErrorAction SilentlyContinue
}
if (-not $pyCmd) {
  throw "Error: 'python' (or 'python3') not found on PATH."
}

& $pyCmd.Source -m kass_collector_automation.cli @CliArgs
exit $LASTEXITCODE
