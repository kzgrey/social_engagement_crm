[CmdletBinding()]
param(
  [Parameter(ValueFromRemainingArguments = $true)]
  [string[]]$CliArgs
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '_common.ps1')
$cfg = Get-StackConfig
Set-StackEnvironment -Config $cfg | Out-Null

if ([string]::IsNullOrWhiteSpace($env:DATABASE_URL)) {
  $env:DATABASE_URL = "postgresql://$($cfg.PostgresUser):$($cfg.PostgresPassword)@127.0.0.1:$($cfg.PostgresPort)/$($cfg.PostgresDb)"
}

$PythonPaths = @(
  (Join-Path $RepoRoot 'packages\contracts\src'),
  (Join-Path $RepoRoot 'packages\canonical-model\src'),
  (Join-Path $RepoRoot 'services\enricher\src')
)
$Joined = ($PythonPaths -join [System.IO.Path]::PathSeparator)
if ($env:PYTHONPATH) {
  $env:PYTHONPATH = "$Joined$([System.IO.Path]::PathSeparator)$($env:PYTHONPATH)"
} else {
  $env:PYTHONPATH = $Joined
}

$VenvWinPython = Join-Path $RepoRoot '.venv\Scripts\python.exe'
$pySource = $null
if (Test-Path $VenvWinPython) {
  $pySource = $VenvWinPython
} else {
  $pyCmd = Get-Command python -ErrorAction SilentlyContinue
  if (-not $pyCmd) { $pyCmd = Get-Command python3 -ErrorAction SilentlyContinue }
  if ($pyCmd) { $pySource = $pyCmd.Source }
}
if (-not $pySource) {
  throw "Error: 'python' (or 'python3') not found on PATH."
}

& $pySource -m kass_enricher.one_liners_cli @CliArgs
exit $LASTEXITCODE
