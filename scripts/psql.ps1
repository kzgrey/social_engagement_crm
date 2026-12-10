[CmdletBinding()]
param(
  [Alias('c')]
  [string]$Command = '',
  [Alias('f')]
  [string]$File = '',
  [string]$EnvFile = '',
  [switch]$Help,
  [Parameter(ValueFromRemainingArguments = $true)]
  [string[]]$PsqlArgs
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '_common.ps1')

if ($Help) {
  Write-Output @"
Usage: .\scripts\psql.ps1 [-Command <sql>] [-File <path.sql>] [psql args...]

Opens an interactive psql shell inside the running PostgreSQL container, or runs
a single SQL command / local .sql file cleanly.

Examples:
  .\scripts\psql.ps1
  .\scripts\psql.ps1 -Command "SELECT COUNT(*) FROM canonical.conversations;"
  .\scripts\psql.ps1 -File .\backups\kass_crm_2026-12-10.sql
"@
  exit 0
}

Assert-DockerAvailable
$cfg = Get-StackConfig -EnvFile $EnvFile

$pgContainerId = (& docker compose -f $ComposeFile -p $ComposeProjectName ps -q postgres).Trim()
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($pgContainerId)) {
  throw "Postgres container in Compose project '$ComposeProjectName' is not running. Start with .\scripts\deploy.ps1."
}

if (-not [string]::IsNullOrWhiteSpace($File)) {
  if (-not (Test-Path -LiteralPath $File -PathType Leaf)) {
    throw "SQL file not found: $File"
  }
  $resolvedSql = (Resolve-Path -LiteralPath $File).Path
  $sqlContent = [System.IO.File]::ReadAllText($resolvedSql, [System.Text.Encoding]::UTF8)
  $sqlContent | & docker exec -i $pgContainerId psql -U $cfg.PostgresUser -d $cfg.PostgresDb @PsqlArgs
  exit $LASTEXITCODE
}

if (-not [string]::IsNullOrWhiteSpace($Command)) {
  & docker exec -i $pgContainerId psql -U $cfg.PostgresUser -d $cfg.PostgresDb -c $Command @PsqlArgs
  exit $LASTEXITCODE
}

& docker compose -f $ComposeFile -p $ComposeProjectName exec postgres psql -U $cfg.PostgresUser -d $cfg.PostgresDb @PsqlArgs
exit $LASTEXITCODE
