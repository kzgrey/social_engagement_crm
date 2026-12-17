<#
.SYNOPSIS
Modifies an existing LinkedIn sync Windows Scheduled Task without losing unspecified settings.

.DESCRIPTION
Updates schedule cadence, start time, walker arguments, log root, execution limit, or enabled/disabled state
for an existing task created by register-linkedin-sync-task.ps1.
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
  [string]$TaskName = 'KassCRM-LinkedIn-HourlySync',
  [string]$TaskPath = '\',
  [ValidateRange(1, 1440)]
  [int]$IntervalMinutes,
  [datetime]$StartAt,
  [ValidateRange(5, 1440)]
  [int]$ExecutionTimeLimitMinutes,
  [string]$MessageArgs,
  [string]$NotificationArgs,
  [string]$LogRoot,
  [bool]$StopOnMessageFailure,
  [switch]$Enable,
  [switch]$Disable,
  [switch]$RunNow
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '_scheduler-common.ps1')

if ($Enable -and $Disable) {
  throw 'Specify at most one of -Enable or -Disable.'
}

$task = Get-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath -ErrorAction SilentlyContinue
if (-not $task) {
  throw "Scheduled task '$TaskPath$TaskName' was not found. Run register-linkedin-sync-task.ps1 first."
}

$currentAction = if ($task.Actions -and $task.Actions.Count -gt 0) { $task.Actions[0] } else { $null }
$currentArgs = if ($currentAction -and $currentAction.Arguments) {
  Parse-RunnerArgumentString -Arguments $currentAction.Arguments
} else {
  Parse-RunnerArgumentString -Arguments ''
}

$newMsgArgs = if ($PSBoundParameters.ContainsKey('MessageArgs')) { $MessageArgs } else { $currentArgs.MessageArgs }
$newNotifArgs = if ($PSBoundParameters.ContainsKey('NotificationArgs')) { $NotificationArgs } else { $currentArgs.NotificationArgs }
$newLogRoot = if ($PSBoundParameters.ContainsKey('LogRoot')) {
  if ([string]::IsNullOrWhiteSpace($LogRoot)) { '' } else { Resolve-SyncLogRoot -LogRoot $LogRoot }
} else {
  $currentArgs.LogRoot
}
$newStopOnMsgFail = if ($PSBoundParameters.ContainsKey('StopOnMessageFailure')) {
  $StopOnMessageFailure
} else {
  $currentArgs.StopOnMessageFailure
}

$updateAction = (
  $PSBoundParameters.ContainsKey('MessageArgs') -or
  $PSBoundParameters.ContainsKey('NotificationArgs') -or
  $PSBoundParameters.ContainsKey('LogRoot') -or
  $PSBoundParameters.ContainsKey('StopOnMessageFailure')
)
$newActions = $task.Actions
if ($updateAction) {
  $psExe = Get-PsExePath
  $argStr = Build-RunnerArgumentString `
    -RunnerScriptPath $DefaultRunnerScriptPath `
    -MessageArgs $newMsgArgs `
    -NotificationArgs $newNotifArgs `
    -LogRoot $newLogRoot `
    -StopOnMessageFailure ([bool]$newStopOnMsgFail)
  $newActions = @(New-ScheduledTaskAction -Execute $psExe -Argument $argStr -WorkingDirectory $RepoRoot)
}

$newTriggers = $task.Triggers
if ($PSBoundParameters.ContainsKey('IntervalMinutes') -or $PSBoundParameters.ContainsKey('StartAt')) {
  $existingSummary = Get-LinkedInSyncTaskSummary -Task $task
  $resolvedInterval = if ($PSBoundParameters.ContainsKey('IntervalMinutes')) {
    $IntervalMinutes
  } elseif ($existingSummary.IntervalMinutes -is [int] -and $existingSummary.IntervalMinutes -ge 1) {
    $existingSummary.IntervalMinutes
  } else {
    60
  }

  $resolvedStart = if ($PSBoundParameters.ContainsKey('StartAt')) {
    $StartAt
  } elseif ($task.Triggers -and $task.Triggers.Count -gt 0 -and $task.Triggers[0].StartBoundary) {
    [datetime]::Parse($task.Triggers[0].StartBoundary)
  } else {
    $now = Get-Date
    [datetime]::new($now.Year, $now.Month, $now.Day, $now.Hour, 0, 0).AddHours(1)
  }

  $newTriggers = @(
    New-ScheduledTaskTrigger `
      -Once `
      -At $resolvedStart `
      -RepetitionInterval (New-TimeSpan -Minutes $resolvedInterval)
  )
}

$newSettings = $task.Settings
if ($PSBoundParameters.ContainsKey('ExecutionTimeLimitMinutes')) {
  $newSettings.ExecutionTimeLimit = [System.Xml.XmlConvert]::ToString((New-TimeSpan -Minutes $ExecutionTimeLimitMinutes))
}

if ($PSCmdlet.ShouldProcess("$TaskPath$TaskName", 'Update scheduled task')) {
  Set-ScheduledTask `
    -TaskName $TaskName `
    -TaskPath $TaskPath `
    -Action $newActions `
    -Trigger $newTriggers `
    -Principal $task.Principal `
    -Settings $newSettings | Out-Null

  if ($Enable) {
    Enable-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath | Out-Null
  } elseif ($Disable) {
    Disable-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath | Out-Null
  }

  if ($RunNow) {
    Start-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath
  }

  $updated = Get-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath
  $summary = Get-LinkedInSyncTaskSummary -Task $updated
  Write-Host "Updated scheduled task '$($summary.TaskPath)$($summary.TaskName)'."
  $summary | Format-List
}
