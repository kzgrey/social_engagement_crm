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

$VenvWinPython = Join-Path $RepoRoot '.venv\Scripts\python.exe'
$VenvPosixPython = Join-Path $RepoRoot '.venv\bin\python'

$pySource = $null
if (Test-Path $VenvWinPython) {
  $pySource = $VenvWinPython
} elseif (Test-Path $VenvPosixPython) {
  $pySource = $VenvPosixPython
} else {
  $pyCmd = Get-Command python -ErrorAction SilentlyContinue
  if (-not $pyCmd) {
    $pyCmd = Get-Command python3 -ErrorAction SilentlyContinue
  }
  if ($pyCmd) {
    $pySource = $pyCmd.Source
  }
}

if (-not $pySource) {
  throw "Error: Python not found. Run .\scripts\setup-collector-automation.ps1 or ensure 'python' is on PATH."
}

& $pySource -m kass_collector_automation.cli @CliArgs
exit $LASTEXITCODE
