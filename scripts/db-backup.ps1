[CmdletBinding()]
param(
  [ValidateSet('plain', 'custom')]
  [string]$Format = 'plain',
  [string]$OutputDir = '',
  [int]$KeepLast = 0,
  [string]$EnvFile = '',
  [switch]$Help
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '_common.ps1')

if ($Help) {
  Write-Output @"
Usage: .\scripts\db-backup.ps1 [-Format plain|custom] [-OutputDir <path>] [-KeepLast <n>] [-Help]

Creates a timestamped PostgreSQL backup from the running Compose 'postgres'
container onto the host filesystem using pg_dump + docker cp (preserving UTF-8/binary).

Options:
  -Format <plain|custom>  'plain' writes .sql (default); 'custom' writes compressed .dump for pg_restore
  -OutputDir <path>       Host backup directory (default: `$env:DB_BACKUP_DIR from .env/shell, or <repo>\backups)
  -KeepLast <n>           Optional retention count to prune older backups (0 = keep all)
  -EnvFile <path>         Path to .env file (default: .env at repository root)
  -Help                   Show this help message
"@
  exit 0
}

Assert-DockerAvailable
$timing = Start-ScriptTiming -Label 'db-backup.ps1'
try {
$cfg = Get-StackConfig -EnvFile $EnvFile

$targetDir = if (-not [string]::IsNullOrWhiteSpace($OutputDir)) { $OutputDir } else { $cfg.BackupDir }
$resolvedDir = Resolve-HostPath -Path $targetDir -BaseDir $RepoRoot

$pgContainerId = (& docker compose -f $ComposeFile -p $ComposeProjectName ps -q postgres).Trim()
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($pgContainerId)) {
  throw "Postgres container in Compose project '$ComposeProjectName' is not running. Start with .\scripts\start.ps1."
}

$stamp = Get-Date -Format 'yyyy-MM-dd_HHmmss'
$ext = if ($Format -eq 'custom') { 'dump' } else { 'sql' }
$filename = "$($cfg.PostgresDb)_${stamp}.$ext"
$hostFile = Join-Path $resolvedDir $filename
$containerTmp = "/tmp/$filename"

$dumpArgs = @(
  'exec', $pgContainerId,
  'pg_dump', '-U', $cfg.PostgresUser, '-d', $cfg.PostgresDb,
  '--no-owner', '--no-privileges', '-f', $containerTmp
)
if ($Format -eq 'custom') {
  $dumpArgs += @('-Fc')
} else {
  $dumpArgs += @('--format=plain', '--clean', '--if-exists')
}

Write-Output "Backing up database '$($cfg.PostgresDb)' ($Format) -> $hostFile ..."
try {
  & docker @dumpArgs
  if ($LASTEXITCODE -ne 0) {
    throw "pg_dump failed inside container."
  }
  & docker cp "${pgContainerId}:${containerTmp}" $hostFile
  if ($LASTEXITCODE -ne 0) {
    throw "Failed to copy backup out of container to $hostFile."
  }
} finally {
  & docker exec $pgContainerId rm -f $containerTmp *> $null
}

$sizeBytes = (Get-Item -LiteralPath $hostFile).Length
Write-Output "Backup complete ($sizeBytes bytes): $hostFile"

if ($KeepLast -gt 0) {
  $existing = Get-ChildItem -LiteralPath $resolvedDir -File |
    Where-Object { $_.Name -like "$($cfg.PostgresDb)_*.$ext" } |
    Sort-Object LastWriteTime -Descending
  if ($existing.Count -gt $KeepLast) {
    $toDelete = $existing | Select-Object -Skip $KeepLast
    foreach ($old in $toDelete) {
      Remove-Item -LiteralPath $old.FullName -Force
      Write-Output "Pruned old backup: $($old.Name)"
    }
  }
}
} finally {
  Stop-ScriptTiming -Context $timing
}
