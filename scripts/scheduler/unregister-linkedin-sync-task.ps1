<#
.SYNOPSIS
Deletes the LinkedIn sync Windows Scheduled Task.

.DESCRIPTION
Unregisters the scheduled task created by register-linkedin-sync-task.ps1.
By default, partitioned run logs under <LogRoot> are preserved for post-mortem inspection;
pass -PurgeLogs to also delete the log directory.
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
  [string]$TaskName = 'KassCRM-LinkedIn-HourlySync',
  [string]$TaskPath = '\',
  [string]$LogRoot = '',
  [switch]$StopIfRunning,
  [switch]$PurgeLogs,
  [switch]$ErrorIfMissing
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '_scheduler-common.ps1')

$parsedLogRoot = $LogRoot
$task = Get-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath -ErrorAction SilentlyContinue
if (-not $task) {
  $msg = "Scheduled task '$TaskPath$TaskName' does not exist."
  if ($ErrorIfMissing) {
    throw $msg
  }
  Write-Host $msg
} else {
  if ([string]::IsNullOrWhiteSpace($parsedLogRoot) -and $task.Actions -and $task.Actions.Count -gt 0) {
    $parsedArgs = Parse-RunnerArgumentString -Arguments $task.Actions[0].Arguments
    $parsedLogRoot = $parsedArgs.LogRoot
  }

  if ("$($task.State)" -eq 'Running') {
    if ($StopIfRunning) {
      if ($PSCmdlet.ShouldProcess("$TaskPath$TaskName", 'Stop running scheduled task')) {
        Stop-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath
      }
    } else {
      Write-Warning "Scheduled task '$TaskPath$TaskName' is currently running (pass -StopIfRunning to stop it first)."
    }
  }

  if ($PSCmdlet.ShouldProcess("$TaskPath$TaskName", 'Unregister scheduled task')) {
    Unregister-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath -Confirm:$false
    Write-Host "Deleted scheduled task '$TaskPath$TaskName'."
  }
}

if ($PurgeLogs) {
  $resolved = Resolve-SyncLogRoot -LogRoot $parsedLogRoot
  if (Test-Path -LiteralPath $resolved) {
    if ($PSCmdlet.ShouldProcess($resolved, 'Delete partitioned LinkedIn sync logs')) {
      Remove-Item -LiteralPath $resolved -Recurse -Force
      Write-Host "Deleted log directory: $resolved"
    }
  }
}
