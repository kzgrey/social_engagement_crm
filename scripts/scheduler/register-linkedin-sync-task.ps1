<#
.SYNOPSIS
Creates the Windows Scheduled Task that runs LinkedIn Messages and Notifications walks back-to-back every hour.

.DESCRIPTION
Registers a Scheduled Task running under the current logged-in Windows user with Interactive logon
(required so Windows UI Automation and Win32 SendInput can see and drive Google Chrome).
Outputs are recorded to partitioned directories under <LogRoot>\YYYY\MM\DD\HHMMSS_<run-id>\.
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
  [string]$TaskName = 'KassCRM-LinkedIn-HourlySync',
  [string]$TaskPath = '\',
  [ValidateRange(1, 1440)]
  [int]$IntervalMinutes = 60,
  [datetime]$StartAt,
  [ValidateRange(5, 1440)]
  [int]$ExecutionTimeLimitMinutes = 50,
  [string]$MessageArgs = '',
  [string]$NotificationArgs = '',
  [string]$LogRoot = '',
  [switch]$StopOnMessageFailure,
  [switch]$WakeToRun,
  [switch]$Disabled,
  [switch]$RunNow,
  [switch]$Force
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '_scheduler-common.ps1')

if (-not $PSBoundParameters.ContainsKey('MessageArgs')) {
  $MessageArgs = $DefaultMessageArgs
}
if (-not $PSBoundParameters.ContainsKey('NotificationArgs')) {
  $NotificationArgs = $DefaultNotificationArgs
}
if (-not $PSBoundParameters.ContainsKey('StartAt')) {
  $now = Get-Date
  $StartAt = [datetime]::new($now.Year, $now.Month, $now.Day, $now.Hour, 0, 0).AddHours(1)
}

$resolvedLogRoot = Resolve-SyncLogRoot -LogRoot $LogRoot
$existing = Get-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath -ErrorAction SilentlyContinue
if ($existing -and -not $Force) {
  throw "Scheduled task '$TaskPath$TaskName' already exists. Use -Force to replace it, or use update-linkedin-sync-task.ps1 to modify it."
}

$psExe = Get-PsExePath
$actionArgs = Build-RunnerArgumentString `
  -RunnerScriptPath $DefaultRunnerScriptPath `
  -MessageArgs $MessageArgs `
  -NotificationArgs $NotificationArgs `
  -LogRoot $resolvedLogRoot `
  -StopOnMessageFailure ([bool]$StopOnMessageFailure)

$action = New-ScheduledTaskAction -Execute $psExe -Argument $actionArgs -WorkingDirectory $RepoRoot
# Omit -RepetitionDuration so Windows Task Scheduler repeats indefinitely.
$trigger = New-ScheduledTaskTrigger `
  -Once `
  -At $StartAt `
  -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes)

$userId = Get-CurrentInteractiveUserId
$principal = New-ScheduledTaskPrincipal -UserId $userId -LogonType Interactive -RunLevel Limited

$settingsParams = @{
  MultipleInstances          = 'IgnoreNew'
  ExecutionTimeLimit         = (New-TimeSpan -Minutes $ExecutionTimeLimitMinutes)
  StartWhenAvailable         = $true
  AllowStartIfOnBatteries    = $true
  DontStopIfGoingOnBatteries = $true
}
if ($WakeToRun) {
  $settingsParams['WakeToRun'] = $true
}
$settings = New-ScheduledTaskSettingsSet @settingsParams

$description = (
  'Hourly back-to-back LinkedIn Message walk and Notification walk with partitioned post-mortem logs. ' +
  "Logs: $resolvedLogRoot"
)

if ($PSCmdlet.ShouldProcess("$TaskPath$TaskName", 'Register scheduled task')) {
  $registered = Register-ScheduledTask `
    -TaskName $TaskName `
    -TaskPath $TaskPath `
    -Action $action `
    -Trigger $trigger `
    -Principal $principal `
    -Settings $settings `
    -Description $description `
    -Force

  if ($Disabled) {
    Disable-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath | Out-Null
    $registered = Get-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath
  }

  if ($RunNow -and -not $Disabled) {
    Start-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath
  }

  $summary = Get-LinkedInSyncTaskSummary -Task $registered
  Write-Host "Registered scheduled task '$($summary.TaskPath)$($summary.TaskName)'."
  $summary | Format-List
}
