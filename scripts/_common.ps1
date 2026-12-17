# Shared configuration loader and helpers for managing the server Docker container.

$ScriptDir = $PSScriptRoot
$RepoRoot = (Resolve-Path (Join-Path $ScriptDir '..')).Path
$ServerDir = [System.IO.Path]::Combine($RepoRoot, 'services', 'collector', 'receiver')
$DefaultEnvFile = Join-Path $RepoRoot '.env'
$ContainerDataPath = '/data'

function Import-EnvFile {
  param(
    [Parameter(Mandatory = $true)]
    [string]$Path
  )

  $values = @{}
  if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
    return $values
  }

  foreach ($rawLine in [System.IO.File]::ReadAllLines($Path)) {
    $line = $rawLine.Trim()
    if ([string]::IsNullOrWhiteSpace($line) -or $line.StartsWith('#')) {
      continue
    }

    if ($line -match '^export\s+(.*)$') {
      $line = $Matches[1].Trim()
    }

    $eqIndex = $line.IndexOf('=')
    if ($eqIndex -lt 1) {
      continue
    }

    $key = $line.Substring(0, $eqIndex).Trim()
    $val = $line.Substring($eqIndex + 1).Trim()

    if ($key -notmatch '^[A-Za-z_][A-Za-z0-9_]*$') {
      continue
    }

    if ($val.Length -ge 2) {
      $first = $val[0]
      $last = $val[$val.Length - 1]
      if (($first -eq '"' -and $last -eq '"') -or ($first -eq "'" -and $last -eq "'")) {
        $val = $val.Substring(1, $val.Length - 2)
      }
    }

    $values[$key] = $val
  }

  return $values
}

function Get-ServerDockerConfig {
  param(
    [string]$EnvFile = ''
  )

  $explicitEnv = -not [string]::IsNullOrWhiteSpace($EnvFile) -or -not [string]::IsNullOrWhiteSpace($env:ENV_FILE)
  $resolvedEnvFile = if (-not [string]::IsNullOrWhiteSpace($EnvFile)) {
    $EnvFile
  } elseif (-not [string]::IsNullOrWhiteSpace($env:ENV_FILE)) {
    $env:ENV_FILE
  } else {
    $DefaultEnvFile
  }

  $fileVars = @{}
  if (-not $explicitEnv) {
    $legacyReceiverEnv = Import-EnvFile -Path (Join-Path $ServerDir '.env')
    foreach ($k in $legacyReceiverEnv.Keys) { $fileVars[$k] = $legacyReceiverEnv[$k] }
  }
  $primaryVars = Import-EnvFile -Path $resolvedEnvFile
  foreach ($k in $primaryVars.Keys) { $fileVars[$k] = $primaryVars[$k] }

  $bindHost = if (-not [string]::IsNullOrWhiteSpace($env:HOST)) {
    $env:HOST
  } elseif ($fileVars.ContainsKey('HOST') -and -not [string]::IsNullOrWhiteSpace($fileVars['HOST'])) {
    $fileVars['HOST']
  } else {
    '127.0.0.1'
  }

  $port = if (-not [string]::IsNullOrWhiteSpace($env:PORT)) {
    $env:PORT
  } elseif ($fileVars.ContainsKey('PORT') -and -not [string]::IsNullOrWhiteSpace($fileVars['PORT'])) {
    $fileVars['PORT']
  } else {
    '8787'
  }

  $repoPath = if (-not [string]::IsNullOrWhiteSpace($env:PROJECT_REPOSITORY_PATH)) {
    $env:PROJECT_REPOSITORY_PATH
  } elseif ($fileVars.ContainsKey('PROJECT_REPOSITORY_PATH') -and -not [string]::IsNullOrWhiteSpace($fileVars['PROJECT_REPOSITORY_PATH'])) {
    $fileVars['PROJECT_REPOSITORY_PATH']
  } else {
    [System.IO.Path]::Combine([System.IO.Path]::GetTempPath(), 'kass-dom-captures')
  }

  $apiKey = if (-not [string]::IsNullOrWhiteSpace($env:CAPTURE_API_KEY)) {
    $env:CAPTURE_API_KEY
  } elseif ($fileVars.ContainsKey('CAPTURE_API_KEY')) {
    $fileVars['CAPTURE_API_KEY']
  } else {
    ''
  }

  $imageName = if (-not [string]::IsNullOrWhiteSpace($env:DOCKER_IMAGE_NAME)) {
    $env:DOCKER_IMAGE_NAME
  } elseif ($fileVars.ContainsKey('DOCKER_IMAGE_NAME') -and -not [string]::IsNullOrWhiteSpace($fileVars['DOCKER_IMAGE_NAME'])) {
    $fileVars['DOCKER_IMAGE_NAME']
  } else {
    'kass-dom-capture-server:latest'
  }

  $containerName = if (-not [string]::IsNullOrWhiteSpace($env:DOCKER_CONTAINER_NAME)) {
    $env:DOCKER_CONTAINER_NAME
  } elseif ($fileVars.ContainsKey('DOCKER_CONTAINER_NAME') -and -not [string]::IsNullOrWhiteSpace($fileVars['DOCKER_CONTAINER_NAME'])) {
    $fileVars['DOCKER_CONTAINER_NAME']
  } else {
    'kass-dom-capture-server'
  }

  return [PSCustomObject]@{
    EnvFile               = $resolvedEnvFile
    BindHost              = $bindHost
    Port                  = $port
    ProjectRepositoryPath = $repoPath
    CaptureApiKey         = $apiKey
    ImageName             = $imageName
    ContainerName         = $containerName
  }
}

function Resolve-HostPath {
  param(
    [Parameter(Mandatory = $true)]
    [string]$Path,
    [string]$BaseDir = $ServerDir
  )

  $p = $Path
  if ($p -eq '~') {
    $p = $HOME
  } elseif ($p.StartsWith('~/') -or $p.StartsWith('~\')) {
    $p = Join-Path $HOME $p.Substring(2)
  }

  if (-not [System.IO.Path]::IsPathRooted($p)) {
    $p = Join-Path $BaseDir $p
  }

  if (-not (Test-Path -LiteralPath $p)) {
    New-Item -ItemType Directory -Path $p -Force | Out-Null
  }

  return (Resolve-Path -LiteralPath $p).Path
}

function Assert-DockerAvailable {
  if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw "Error: 'docker' command not found. Please install Docker first."
  }
}

function Test-DockerContainerExists {
  param(
    [Parameter(Mandatory = $true)]
    [string]$Name
  )

  $names = & docker ps -a --format '{{.Names}}'
  if ($LASTEXITCODE -ne 0) {
    throw 'Failed to list Docker containers.'
  }
  return ($names -contains $Name)
}

function Test-DockerContainerRunning {
  param(
    [Parameter(Mandatory = $true)]
    [string]$Name
  )

  $names = & docker ps --format '{{.Names}}'
  if ($LASTEXITCODE -ne 0) {
    throw 'Failed to list running Docker containers.'
  }
  return ($names -contains $Name)
}

function Test-DockerImageExists {
  param(
    [Parameter(Mandatory = $true)]
    [string]$ImageName
  )

  $prevPref = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try {
    & docker image inspect $ImageName *> $null
    return ($LASTEXITCODE -eq 0)
  } finally {
    $ErrorActionPreference = $prevPref
  }
}

$ComposeFile = [System.IO.Path]::Combine($RepoRoot, 'infra', 'docker-compose.yml')
$ComposeProjectName = 'kass-crm'

function Get-StackConfig {
  param(
    [string]$EnvFile = ''
  )

  $base = Get-ServerDockerConfig -EnvFile $EnvFile
  $primaryVars = Import-EnvFile -Path $base.EnvFile
  $infraVars = Import-EnvFile -Path ([System.IO.Path]::Combine($RepoRoot, 'infra', '.env'))
  $enricherVars = Import-EnvFile -Path ([System.IO.Path]::Combine($RepoRoot, 'services', 'enricher', '.env'))
  $receiverVars = Import-EnvFile -Path ([System.IO.Path]::Combine($ServerDir, '.env'))

  function Resolve-Val([string]$Key, [string]$DefaultVal) {
    $envItem = Get-Item -Path "Env:$Key" -ErrorAction SilentlyContinue
    if ($envItem -and -not [string]::IsNullOrWhiteSpace($envItem.Value)) {
      return $envItem.Value
    }
    if ($primaryVars.ContainsKey($Key) -and -not [string]::IsNullOrWhiteSpace($primaryVars[$Key])) {
      return $primaryVars[$Key]
    }
    if ($infraVars.ContainsKey($Key) -and -not [string]::IsNullOrWhiteSpace($infraVars[$Key])) {
      return $infraVars[$Key]
    }
    if ($enricherVars.ContainsKey($Key) -and -not [string]::IsNullOrWhiteSpace($enricherVars[$Key])) {
      return $enricherVars[$Key]
    }
    if ($receiverVars.ContainsKey($Key) -and -not [string]::IsNullOrWhiteSpace($receiverVars[$Key])) {
      return $receiverVars[$Key]
    }
    return $DefaultVal
  }

  return [PSCustomObject]@{
    ServerConfig          = $base
    BindHost              = $base.BindHost
    Port                  = $base.Port
    ProjectRepositoryPath = $base.ProjectRepositoryPath
    CaptureApiKey         = $base.CaptureApiKey
    PostgresUser          = Resolve-Val 'POSTGRES_USER' 'kass'
    PostgresPassword      = Resolve-Val 'POSTGRES_PASSWORD' 'kass'
    PostgresDb            = Resolve-Val 'POSTGRES_DB' 'kass_crm'
    PostgresPort          = Resolve-Val 'POSTGRES_PORT' '5432'
    IngestorPort          = Resolve-Val 'INGESTOR_PORT' '8791'
    IngestPollInterval    = Resolve-Val 'INGEST_POLL_INTERVAL_SECONDS' '5.0'
    EnricherPort          = Resolve-Val 'ENRICHER_PORT' '8792'
    ViewerPort            = Resolve-Val 'VIEWER_PORT' '8794'
    EnrichPollInterval    = Resolve-Val 'ENRICH_POLL_INTERVAL_SECONDS' '10.0'
    EnrichBatchSize       = Resolve-Val 'ENRICH_BATCH_SIZE' '25'
    OpenAiApiKey          = Resolve-Val 'OPENAI_API_KEY' ''
    OpenAiModel           = Resolve-Val 'OPENAI_MODEL' 'gpt-4o-mini'
    OpenAiBaseUrl         = Resolve-Val 'OPENAI_BASE_URL' 'https://api.openai.com/v1'
    EnrichReplyToneGuide       = Resolve-Val 'ENRICH_REPLY_TONE_GUIDE' ''
    BackupDir                  = Resolve-Val 'DB_BACKUP_DIR' (Join-Path $RepoRoot 'backups')
    PublisherPort              = Resolve-Val 'PUBLISHER_PORT' '8793'
    MondayApiToken             = Resolve-Val 'MONDAY_API_TOKEN' ''
    MondayApiVersion           = Resolve-Val 'MONDAY_API_VERSION' '2024-10'
    MondayPublishProjectId     = Resolve-Val 'MONDAY_PUBLISH_PROJECT_ID' ''
    MondayDestinationConnId    = Resolve-Val 'MONDAY_DESTINATION_CONNECTION_ID' 'monday-content-workspace'
    MondayWorkspaceId          = Resolve-Val 'MONDAY_WORKSPACE_ID' ''
    MondayConversationsBoardId = Resolve-Val 'MONDAY_CONVERSATIONS_BOARD_ID' ''
  }
}

function Set-StackEnvironment {
  param(
    [Parameter(Mandatory = $true)]
    [pscustomobject]$Config,
    [switch]$ResolveDataDir
  )

  $repoPath = $Config.ProjectRepositoryPath
  if ($ResolveDataDir) {
    $repoPath = Resolve-HostPath -Path $repoPath
    $Config.ProjectRepositoryPath = $repoPath
  }

  $env:HOST = $Config.BindHost
  $env:PORT = $Config.Port
  $env:PROJECT_REPOSITORY_PATH = $repoPath
  $env:CAPTURE_API_KEY = $Config.CaptureApiKey
  $env:POSTGRES_USER = $Config.PostgresUser
  $env:POSTGRES_PASSWORD = $Config.PostgresPassword
  $env:POSTGRES_DB = $Config.PostgresDb
  $env:POSTGRES_PORT = $Config.PostgresPort
  $env:INGESTOR_PORT = $Config.IngestorPort
  $env:INGEST_POLL_INTERVAL_SECONDS = $Config.IngestPollInterval
  $env:ENRICHER_PORT = $Config.EnricherPort
  $env:VIEWER_PORT = $Config.ViewerPort
  $env:ENRICH_POLL_INTERVAL_SECONDS = $Config.EnrichPollInterval
  $env:ENRICH_BATCH_SIZE = $Config.EnrichBatchSize
  $env:OPENAI_API_KEY = $Config.OpenAiApiKey
  $env:OPENAI_MODEL = $Config.OpenAiModel
  $env:OPENAI_BASE_URL = $Config.OpenAiBaseUrl
  $env:ENRICH_REPLY_TONE_GUIDE = $Config.EnrichReplyToneGuide
  $env:PUBLISHER_PORT = $Config.PublisherPort
  $env:MONDAY_API_TOKEN = $Config.MondayApiToken
  $env:MONDAY_API_VERSION = $Config.MondayApiVersion
  $env:MONDAY_PUBLISH_PROJECT_ID = $Config.MondayPublishProjectId
  $env:MONDAY_DESTINATION_CONNECTION_ID = $Config.MondayDestinationConnId
  $env:MONDAY_WORKSPACE_ID = $Config.MondayWorkspaceId
  $env:MONDAY_CONVERSATIONS_BOARD_ID = $Config.MondayConversationsBoardId
  return $repoPath
}

function Remove-LegacyStandaloneContainer {
  param(
    [Parameter(Mandatory = $true)]
    [string]$ContainerName
  )

  if (Test-DockerContainerExists -Name $ContainerName) {
    $composeLabel = & docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' $ContainerName 2>$null
    if ($composeLabel -ne $ComposeProjectName) {
      Write-Output "Removing standalone container '$ContainerName' before starting Compose stack..."
      & docker rm -f $ContainerName | Out-Null
      if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
  }
}

function Test-ComposeStackExists {
  $existingIds = (& docker compose -f $ComposeFile -p $ComposeProjectName ps -a -q)
  return ($LASTEXITCODE -eq 0) -and (-not [string]::IsNullOrWhiteSpace(($existingIds -join '').Trim()))
}

function Invoke-IngestScan {
  param(
    [Parameter(Mandatory = $true)]
    [string]$IngestorPort
  )

  $healthUrl = "http://127.0.0.1:${IngestorPort}/health"
  $scanUrl = "http://127.0.0.1:${IngestorPort}/ingest/scan"
  for ($i = 0; $i -lt 15; $i++) {
    try {
      Invoke-RestMethod -Uri $healthUrl -Method Get -TimeoutSec 2 | Out-Null
      break
    } catch {
      Start-Sleep -Seconds 1
    }
  }

  Write-Output "Triggering immediate ingest scan at $scanUrl ..."
  $scanResult = Invoke-RestMethod -Uri $scanUrl -Method Post
  Write-Output ($scanResult | ConvertTo-Json -Depth 5)
}

function Write-StackSummary {
  param(
    [Parameter(Mandatory = $true)]
    [pscustomobject]$Config
  )

  Write-Output ''
  Write-Output "Stack '$ComposeProjectName' is running:"
  Write-Output "  Capture Receiver : http://$($Config.BindHost):$($Config.Port)/health"
  Write-Output "  Ingestor Health  : http://127.0.0.1:$($Config.IngestorPort)/health"
  Write-Output "  Ingestor Stats   : http://127.0.0.1:$($Config.IngestorPort)/stats"
  Write-Output "  Enricher Health  : http://127.0.0.1:$($Config.EnricherPort)/health"
  Write-Output "  Enricher Stats   : http://127.0.0.1:$($Config.EnricherPort)/stats"
  Write-Output "  CRM Viewer       : http://127.0.0.1:$($Config.ViewerPort)/"
  Write-Output "  Postgres         : 127.0.0.1:$($Config.PostgresPort) (db=$($Config.PostgresDb), user=$($Config.PostgresUser))"
  Write-Output "  Captures Folder  : $($Config.ProjectRepositoryPath)"
  Write-Output ''
  Write-Output 'Helpful commands:'
  Write-Output '  .\scripts\psql.ps1        Open interactive psql session'
  Write-Output '  .\scripts\db-backup.ps1   Back up Postgres database to host'
  Write-Output '  .\scripts\restart.ps1     Restart all Compose services'
  Write-Output '  .\scripts\stop.ps1        Stop all Compose services'
}

function Start-ScriptTiming {
  param(
    [string]$Label = (Split-Path -Leaf $PSCommandPath)
  )

  $start = Get-Date
  Write-Host "[$Label] Started at $($start.ToString('yyyy-MM-dd HH:mm:ss zzz'))"
  return [PSCustomObject]@{
    Label = $Label
    Start = $start
  }
}

function Stop-ScriptTiming {
  param(
    [Parameter(Mandatory = $true)]
    [pscustomobject]$Context
  )

  $end = Get-Date
  $elapsed = [int][Math]::Round(($end - $Context.Start).TotalSeconds)
  Write-Host "[$($Context.Label)] Finished at $($end.ToString('yyyy-MM-dd HH:mm:ss zzz')) (elapsed=${elapsed}s)"
}

function Resolve-RepoPython {
  $venvCandidates = @()
  if (-not [string]::IsNullOrWhiteSpace($env:VENV_PATH)) {
    $venvCandidates += (Join-Path $env:VENV_PATH 'Scripts\python.exe')
    $venvCandidates += (Join-Path $env:VENV_PATH 'bin\python')
  }
  $venvCandidates += (Join-Path $RepoRoot '.venv\Scripts\python.exe')
  $venvCandidates += (Join-Path $RepoRoot '.venv\bin\python')

  foreach ($candidate in $venvCandidates) {
    if (Test-Path -LiteralPath $candidate) {
      return $candidate
    }
  }
  foreach ($cmdName in @('python', 'python3')) {
    $cmd = Get-Command $cmdName -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
  }
  throw "Error: Python not found. Run .\scripts\setup-venv.ps1 first or ensure 'python' is on PATH."
}
