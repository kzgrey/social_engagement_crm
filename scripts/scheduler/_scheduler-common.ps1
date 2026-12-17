# Shared helpers for managing the LinkedIn sync Windows Scheduled Task and partitioned logs.

$SchedulerDir = $PSScriptRoot
$ScriptsDir = (Resolve-Path (Join-Path $SchedulerDir '..')).Path
. (Join-Path $ScriptsDir '_common.ps1')

$DefaultSyncTaskName = 'KassCRM-LinkedIn-HourlySync'
$DefaultSyncTaskPath = '\'
$DefaultRunnerScriptPath = Join-Path $SchedulerDir 'run-linkedin-sync-job.ps1'
$DefaultMessageArgs = '--max-conversations 25 --seen-streak-limit 15 --skip-known-threads --navigate-if-needed'
$DefaultNotificationArgs = '--force-navigate --filter Mentions --max-notifications 20 --seen-streak-limit 5'
$DefaultSyncLogRelative = [System.IO.Path]::Combine('logs', 'linkedin-sync')
$SyncJobMutexName = 'Local\KassCRM_LinkedInSyncJob'

function Resolve-SyncLogRoot {
  param(
    [string]$LogRoot = ''
  )

  $candidate = $LogRoot
  if ([string]::IsNullOrWhiteSpace($candidate)) {
    if (-not [string]::IsNullOrWhiteSpace($env:KASS_SYNC_LOG_DIR)) {
      $candidate = $env:KASS_SYNC_LOG_DIR
    } else {
      $envVars = Import-EnvFile -Path $DefaultEnvFile
      if ($envVars.ContainsKey('KASS_SYNC_LOG_DIR') -and -not [string]::IsNullOrWhiteSpace($envVars['KASS_SYNC_LOG_DIR'])) {
        $candidate = $envVars['KASS_SYNC_LOG_DIR']
      } else {
        $candidate = $DefaultSyncLogRelative
      }
    }
  }

  return (Resolve-HostPath -Path $candidate -BaseDir $RepoRoot)
}

function Split-CliArgString {
  param(
    [string]$ArgLine = ''
  )

  $result = New-Object System.Collections.Generic.List[string]
  if ([string]::IsNullOrWhiteSpace($ArgLine)) {
    return ,$result.ToArray()
  }

  $current = New-Object System.Text.StringBuilder
  $inSingle = $false
  $inDouble = $false
  $hasToken = $false

  for ($i = 0; $i -lt $ArgLine.Length; $i++) {
    $ch = $ArgLine[$i]
    if ($ch -eq "'" -and -not $inDouble) {
      $inSingle = -not $inSingle
      $hasToken = $true
      continue
    }
    if ($ch -eq '"' -and -not $inSingle) {
      $inDouble = -not $inDouble
      $hasToken = $true
      continue
    }
    if ([char]::IsWhiteSpace($ch) -and -not $inSingle -and -not $inDouble) {
      if ($hasToken) {
        [void]$result.Add($current.ToString())
        [void]$current.Clear()
        $hasToken = $false
      }
      continue
    }
    [void]$current.Append($ch)
    $hasToken = $true
  }

  if ($inSingle -or $inDouble) {
    throw "Unclosed quote in CLI argument string: $ArgLine"
  }
  if ($hasToken) {
    [void]$result.Add($current.ToString())
  }
  return ,$result.ToArray()
}

function Format-PsSingleQuoted {
  param(
    [Parameter(Mandatory = $true)]
    [AllowEmptyString()]
    [string]$Value
  )

  return "'" + ($Value -replace "'", "''") + "'"
}

function Get-PsExePath {
  $pwsh = Get-Command 'powershell.exe' -ErrorAction SilentlyContinue
  if ($pwsh) {
    return $pwsh.Source
  }
  $pwshCore = Get-Command 'pwsh.exe' -ErrorAction SilentlyContinue
  if ($pwshCore) {
    return $pwshCore.Source
  }
  return 'powershell.exe'
}

function Build-RunnerArgumentString {
  param(
    [string]$RunnerScriptPath = $DefaultRunnerScriptPath,
    [string]$MessageArgs = $DefaultMessageArgs,
    [string]$NotificationArgs = $DefaultNotificationArgs,
    [string]$LogRoot = '',
    [bool]$StopOnMessageFailure = $false
  )

  $parts = New-Object System.Collections.Generic.List[string]
  [void]$parts.Add('-NoProfile')
  [void]$parts.Add('-NonInteractive')
  [void]$parts.Add('-WindowStyle')
  [void]$parts.Add('Minimized')
  [void]$parts.Add('-ExecutionPolicy')
  [void]$parts.Add('Bypass')
  [void]$parts.Add('-File')
  [void]$parts.Add((Format-PsSingleQuoted $RunnerScriptPath))
  [void]$parts.Add('-MessageArgs')
  [void]$parts.Add((Format-PsSingleQuoted $MessageArgs))
  [void]$parts.Add('-NotificationArgs')
  [void]$parts.Add((Format-PsSingleQuoted $NotificationArgs))

  if (-not [string]::IsNullOrWhiteSpace($LogRoot)) {
    [void]$parts.Add('-LogRoot')
    [void]$parts.Add((Format-PsSingleQuoted $LogRoot))
  }
  if ($StopOnMessageFailure) {
    [void]$parts.Add('-StopOnMessageFailure')
  }

  return ($parts -join ' ')
}

function Parse-RunnerArgumentString {
  param(
    [string]$Arguments = ''
  )

  function Read-QuotedSwitchValue([string]$Source, [string]$SwitchName, [string]$Fallback) {
    $pattern = "(?:^|\s)-$([regex]::Escape($SwitchName))\s+(?:'((?:[^']|'')*)'|""([^""]*)"")"
    $m = [regex]::Match($Source, $pattern)
    if ($m.Success) {
      if ($m.Groups[1].Success) {
        return ($m.Groups[1].Value -replace "''", "'")
      }
      if ($m.Groups[2].Success) {
        return $m.Groups[2].Value
      }
    }
    return $Fallback
  }

  $msgArgs = Read-QuotedSwitchValue $Arguments 'MessageArgs' $DefaultMessageArgs
  $notifArgs = Read-QuotedSwitchValue $Arguments 'NotificationArgs' $DefaultNotificationArgs
  $logRoot = Read-QuotedSwitchValue $Arguments 'LogRoot' ''
  $stopOnMsgFail = [regex]::IsMatch($Arguments, '(?:^|\s)-StopOnMessageFailure(?:\s|$)')

  return [PSCustomObject]@{
    MessageArgs          = $msgArgs
    NotificationArgs     = $notifArgs
    LogRoot              = $logRoot
    StopOnMessageFailure = $stopOnMsgFail
  }
}

function Get-CurrentInteractiveUserId {
  if (-not [string]::IsNullOrWhiteSpace($env:USERDOMAIN) -and -not [string]::IsNullOrWhiteSpace($env:USERNAME)) {
    return "$($env:USERDOMAIN)\$($env:USERNAME)"
  }
  return [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
}

function Get-LinkedInSyncTaskSummary {
  param(
    [Parameter(Mandatory = $true)]
    $Task
  )

  $info = Get-ScheduledTaskInfo -InputObject $Task -ErrorAction SilentlyContinue
  $action = if ($Task.Actions -and $Task.Actions.Count -gt 0) { $Task.Actions[0] } else { $null }
  $trigger = if ($Task.Triggers -and $Task.Triggers.Count -gt 0) { $Task.Triggers[0] } else { $null }
  $parsedArgs = if ($action -and $action.Arguments) {
    Parse-RunnerArgumentString -Arguments $action.Arguments
  } else {
    Parse-RunnerArgumentString -Arguments ''
  }

  $intervalMinutes = $null
  if ($trigger -and $trigger.Repetition -and $trigger.Repetition.Interval) {
    try {
      $ts = [System.Xml.XmlConvert]::ToTimeSpan($trigger.Repetition.Interval)
      $intervalMinutes = [int][Math]::Round($ts.TotalMinutes)
    } catch {
      $intervalMinutes = $trigger.Repetition.Interval
    }
  }

  return [PSCustomObject]@{
    TaskName             = $Task.TaskName
    TaskPath             = $Task.TaskPath
    State                = "$($Task.State)"
    Enabled              = if ($Task.Settings) { [bool]$Task.Settings.Enabled } else { $null }
    IntervalMinutes      = $intervalMinutes
    NextRunTime          = if ($info) { $info.NextRunTime } else { $null }
    LastRunTime          = if ($info) { $info.LastRunTime } else { $null }
    LastTaskResult       = if ($info) { $info.LastTaskResult } else { $null }
    MessageArgs          = $parsedArgs.MessageArgs
    NotificationArgs     = $parsedArgs.NotificationArgs
    LogRoot              = $parsedArgs.LogRoot
    StopOnMessageFailure = $parsedArgs.StopOnMessageFailure
    Arguments            = if ($action) { $action.Arguments } else { '' }
  }
}
