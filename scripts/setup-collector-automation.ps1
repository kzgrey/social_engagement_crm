[CmdletBinding()]
param(
  [string]$VenvPath = '',
  [switch]$SkipPipUpgrade,
  [switch]$Help
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
if (-not $VenvPath) {
  $VenvPath = Join-Path $RepoRoot '.venv'
}

if ($Help) {
  Write-Host @"
Usage: .\scripts\setup-collector-automation.ps1 [-VenvPath <path>] [-SkipPipUpgrade] [-Help]

Creates (if missing), activates, and installs Python >=3.11 editable packages
for the Windows Collector automation walker (kass-contracts, kass-canonical-model,
and kass-collector-automation, including uiautomation on Windows).

Tip: Dot-source to keep the virtualenv active in your current shell:
  . .\scripts\setup-collector-automation.ps1
Otherwise, .\scripts\walk-linkedin-conversations.ps1 will automatically detect .venv.
"@
  return
}

$pyExe = $null
$pyBaseArgs = @()

foreach ($candidate in @('python', 'python3')) {
  $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
  if ($cmd) {
    & $cmd.Source -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
    if ($LASTEXITCODE -eq 0) {
      $pyExe = $cmd.Source
      break
    }
  }
}

if (-not $pyExe) {
  $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
  if ($pyLauncher) {
    foreach ($verFlag in @('-3', '-3.12', '-3.11')) {
      & $pyLauncher.Source $verFlag -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
      if ($LASTEXITCODE -eq 0) {
        $pyExe = $pyLauncher.Source
        $pyBaseArgs = @($verFlag)
        break
      }
    }
  }
}

if (-not $pyExe) {
  throw "Error: Python 3.11+ was not found on PATH (checked python, python3, and py launcher)."
}

$VenvPython = Join-Path $VenvPath 'Scripts\python.exe'
$ActivateScript = Join-Path $VenvPath 'Scripts\Activate.ps1'

if (-not (Test-Path $VenvPython)) {
  $PosixVenvPython = Join-Path $VenvPath 'bin/python'
  if (Test-Path $PosixVenvPython) {
    $VenvPython = $PosixVenvPython
    $ActivateScript = Join-Path $VenvPath 'bin/Activate.ps1'
  }
}

if (-not (Test-Path $VenvPython)) {
  Write-Host "Creating virtual environment at $VenvPath ..."
  & $pyExe @pyBaseArgs -m venv $VenvPath
  if ($LASTEXITCODE -ne 0) {
    throw "Failed to create virtual environment at $VenvPath"
  }
  if (-not (Test-Path $VenvPython)) {
    $VenvPython = Join-Path $VenvPath 'bin/python'
    $ActivateScript = Join-Path $VenvPath 'bin/Activate.ps1'
  }
}

if (Test-Path $ActivateScript) {
  Write-Host "Activating $VenvPath ..."
  Set-StrictMode -Off
  . $ActivateScript
  Set-StrictMode -Version Latest
}

if (-not $SkipPipUpgrade) {
  Write-Host "Upgrading pip ..."
  & $VenvPython -m pip install --upgrade pip
  if ($LASTEXITCODE -ne 0) {
    throw "pip upgrade failed."
  }
}

$ContractsDir = Join-Path $RepoRoot 'packages\contracts'
$CanonicalDir = Join-Path $RepoRoot 'packages\canonical-model'
$AutomationDir = Join-Path $RepoRoot 'services\collector\automation'

Write-Host "Installing workspace packages into $VenvPath ..."
& $VenvPython -m pip install `
  -e $ContractsDir `
  -e $CanonicalDir `
  -e $AutomationDir

if ($LASTEXITCODE -ne 0) {
  throw "pip install failed."
}

& $VenvPython -c "import kass_collector_automation; print('kass_collector_automation installed cleanly')"
if ($LASTEXITCODE -ne 0) {
  throw "Import verification failed."
}

Write-Host ""
Write-Host "Setup complete. Next, verify Chrome UIA detection (no clicking):"
Write-Host "  .\scripts\walk-linkedin-conversations.ps1 --dry-run"
