[CmdletBinding()]
param(
  [Parameter(ValueFromRemainingArguments = $true)]
  [string[]]$CliArgs
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '_common.ps1')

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

$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8:replace'

$pySource = Resolve-RepoPython
& $pySource -m kass_collector_automation.cli --sync-uncaptured @CliArgs
exit $LASTEXITCODE
