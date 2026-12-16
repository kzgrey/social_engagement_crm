[CmdletBinding()]
param(
  [string]$VenvPath = '',
  [string]$PythonExe = '',
  [switch]$SkipPipUpgrade,
  [switch]$Help
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '_common.ps1')

if (-not $VenvPath) {
  $VenvPath = if (-not [string]::IsNullOrWhiteSpace($env:VENV_PATH)) { $env:VENV_PATH } else { Join-Path $RepoRoot '.venv' }
}

if ($Help) {
  Write-Host @"
Usage: .\scripts\setup-venv.ps1 [-VenvPath <path>] [-PythonExe <exe>] [-SkipPipUpgrade] [-Help]

Creates (if missing), activates, and installs all repository Python >=3.10
workspace packages and services in editable mode into .venv:
  - packages\contracts
  - packages\canonical-model
  - services\collector\automation (includes uiautomation on Windows)
  - services\ingestor
  - services\enricher (includes httpx, psycopg, fastapi)
  - services\publisher

Tip: All scripts in .\scripts\ automatically detect .venv.
"@
  return
}

$timing = Start-ScriptTiming -Label 'setup-venv.ps1'
try {
  $pyExe = $null
  $pyBaseArgs = @()

  if (-not [string]::IsNullOrWhiteSpace($PythonExe)) {
    & $PythonExe -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" 2>$null
    if ($LASTEXITCODE -ne 0) {
      throw "Error: '$PythonExe' is not Python 3.10+."
    }
    $pyExe = $PythonExe
  } else {
    foreach ($candidate in @('python', 'python3')) {
      $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
      if ($cmd) {
        & $cmd.Source -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" 2>$null
        if ($LASTEXITCODE -eq 0) {
          $pyExe = $cmd.Source
          break
        }
      }
    }
    if (-not $pyExe) {
      $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
      if ($pyLauncher) {
        foreach ($verFlag in @('-3', '-3.13', '-3.12', '-3.11', '-3.10')) {
          & $pyLauncher.Source $verFlag -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" 2>$null
          if ($LASTEXITCODE -eq 0) {
            $pyExe = $pyLauncher.Source
            $pyBaseArgs = @($verFlag)
            break
          }
        }
      }
    }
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
    if (-not $pyExe) {
      throw "Error: Python 3.10+ was not found on PATH (checked python, python3, and py launcher)."
    }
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
    Write-Host 'Upgrading pip ...'
    & $VenvPython -m pip install --upgrade pip
    if ($LASTEXITCODE -ne 0) { throw 'pip upgrade failed.' }
  }

  Write-Host "Installing all workspace packages and services into $VenvPath ..."
  & $VenvPython -m pip install `
    -e (Join-Path $RepoRoot 'packages\contracts') `
    -e (Join-Path $RepoRoot 'packages\canonical-model') `
    -e (Join-Path $RepoRoot 'services\collector\automation') `
    -e (Join-Path $RepoRoot 'services\ingestor') `
    -e (Join-Path $RepoRoot 'services\enricher') `
    -e (Join-Path $RepoRoot 'services\publisher') `
    -e (Join-Path $RepoRoot 'services\viewer')
  if ($LASTEXITCODE -ne 0) { throw 'pip install failed.' }

  & $VenvPython -c "import kass_contracts, kass_canonical, kass_collector_automation, kass_ingestor, kass_enricher, kass_publisher, kass_viewer, httpx, psycopg; print('All workspace packages verified cleanly.')"
  if ($LASTEXITCODE -ne 0) { throw 'Import verification failed.' }

  Write-Host ''
  Write-Host "Setup complete. All scripts in .\scripts\ automatically use $VenvPath."
} finally {
  Stop-ScriptTiming -Context $timing
}
