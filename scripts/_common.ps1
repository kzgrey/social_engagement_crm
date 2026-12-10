# Shared configuration loader and helpers for managing the server Docker container.

$ScriptDir = $PSScriptRoot
$RepoRoot = (Resolve-Path (Join-Path $ScriptDir '..')).Path
$ServerDir = [System.IO.Path]::Combine($RepoRoot, 'services', 'collector', 'receiver')
$DefaultEnvFile = Join-Path $ServerDir '.env'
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

  $resolvedEnvFile = if (-not [string]::IsNullOrWhiteSpace($EnvFile)) {
    $EnvFile
  } elseif (-not [string]::IsNullOrWhiteSpace($env:ENV_FILE)) {
    $env:ENV_FILE
  } else {
    $DefaultEnvFile
  }

  $fileVars = Import-EnvFile -Path $resolvedEnvFile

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
    [string]$Path
  )

  $p = $Path
  if ($p -eq '~') {
    $p = $HOME
  } elseif ($p.StartsWith('~/') -or $p.StartsWith('~\')) {
    $p = Join-Path $HOME $p.Substring(2)
  }

  if (-not [System.IO.Path]::IsPathRooted($p)) {
    $p = Join-Path $ServerDir $p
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
  $infraEnvFile = [System.IO.Path]::Combine($RepoRoot, 'infra', '.env')
  $infraVars = Import-EnvFile -Path $infraEnvFile
  $receiverVars = Import-EnvFile -Path $base.EnvFile

  function Resolve-Val([string]$Key, [string]$DefaultVal) {
    $envItem = Get-Item -Path "Env:$Key" -ErrorAction SilentlyContinue
    if ($envItem -and -not [string]::IsNullOrWhiteSpace($envItem.Value)) {
      return $envItem.Value
    }
    if ($infraVars.ContainsKey($Key) -and -not [string]::IsNullOrWhiteSpace($infraVars[$Key])) {
      return $infraVars[$Key]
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
    BackupDir             = Resolve-Val 'DB_BACKUP_DIR' (Join-Path $RepoRoot 'backups')
  }
}
