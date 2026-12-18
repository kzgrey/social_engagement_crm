<#
.SYNOPSIS
Runs the LinkedIn Message walk and LinkedIn Notification walk back-to-back with partitioned post-mortem logging.

.DESCRIPTION
Designed to be invoked hourly by the Windows Scheduled Task registered via register-linkedin-sync-task.ps1,
or executed manually for validation/dry-runs. Every invocation creates an isolated directory:
  <LogRoot>\YYYY\MM\DD\HHMMSS_<run-id>\
containing run.log, 01-messages.log, 02-notifications.log, and summary.json.
#>
[CmdletBinding()]
param(
  [string]$MessageArgs = '',
  [string]$NotificationArgs = '',
  [string]$LogRoot = '',
  [switch]$StopOnMessageFailure,
  [switch]$SkipMessages,
  [switch]$SkipNotifications,
  [switch]$DryRun,
  [switch]$SkipPreflight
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

$resolvedLogRoot = Resolve-SyncLogRoot -LogRoot $LogRoot
$startedLocal = Get-Date
$startedUtc = $startedLocal.ToUniversalTime()
$runId = [guid]::NewGuid().ToString('N').Substring(0, 8)

$datePartition = Join-Path (Join-Path $resolvedLogRoot $startedLocal.ToString('yyyy')) (Join-Path $startedLocal.ToString('MM') $startedLocal.ToString('dd'))
$runDir = Join-Path $datePartition "$($startedLocal.ToString('HHmmss'))_$runId"
New-Item -ItemType Directory -Path $runDir -Force | Out-Null

$runLogPath = Join-Path $runDir 'run.log'
$messagesLogPath = Join-Path $runDir '01-messages.log'
$notificationsLogPath = Join-Path $runDir '02-notifications.log'
$summaryPath = Join-Path $runDir 'summary.json'
$latestPointerPath = Join-Path $resolvedLogRoot 'latest-run.json'

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$runLogWriter = New-Object System.IO.StreamWriter($runLogPath, $false, $utf8NoBom)
$runLogWriter.AutoFlush = $true

function Write-RunLog {
  param(
    [Parameter(Mandatory = $true)]
    [string]$Message,
    [string]$Level = 'INFO'
  )

  $ts = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss zzz')
  $line = "[$ts] [$Level] $Message"
  $runLogWriter.WriteLine($line)
  Write-Host $line
}

function Invoke-LoggedWalkStep {
  param(
    [Parameter(Mandatory = $true)]
    [string]$StepName,
    [Parameter(Mandatory = $true)]
    [string]$ScriptPath,
    [Parameter(Mandatory = $true)]
    [string]$RawArgString,
    [Parameter(Mandatory = $true)]
    [string]$StepLogPath,
    [bool]$AppendDryRun = $false
  )

  $stepStartUtc = (Get-Date).ToUniversalTime()
  $argList = New-Object System.Collections.Generic.List[string]
  foreach ($tok in (Split-CliArgString -ArgLine $RawArgString)) {
    [void]$argList.Add($tok)
  }
  if ($AppendDryRun -and -not ($argList -contains '--dry-run')) {
    [void]$argList.Add('--dry-run')
  }

  $psExe = Get-PsExePath
  $argsArray = $argList.ToArray()
  Write-RunLog "Starting step '$StepName': $ScriptPath $($argsArray -join ' ')"

  $stepWriter = New-Object System.IO.StreamWriter($StepLogPath, $false, $utf8NoBom)
  $stepWriter.AutoFlush = $true
  $stepWriter.WriteLine("# Step      : $StepName")
  $stepWriter.WriteLine("# Script    : $ScriptPath")
  $stepWriter.WriteLine("# Arguments : $($argsArray -join ' ')")
  $stepWriter.WriteLine("# Started   : $($stepStartUtc.ToString('o'))")
  $stepWriter.WriteLine('')

  $prevPythonUnbuffered = $env:PYTHONUNBUFFERED
  $prevPythonUtf8 = $env:PYTHONUTF8
  $prevPythonIoEncoding = $env:PYTHONIOENCODING
  $prevConsoleOutEnc = [Console]::OutputEncoding
  $prevEap = $ErrorActionPreference
  $exitCode = 1
  try {
    $env:PYTHONUNBUFFERED = '1'
    $env:PYTHONUTF8 = '1'
    $env:PYTHONIOENCODING = 'utf-8:replace'
    [Console]::OutputEncoding = $utf8NoBom
    # Native Python stderr logging (INFO/WARNING/tracebacks) must not abort via NativeCommandError when merged with 2>&1.
    $ErrorActionPreference = 'Continue'
    & $psExe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $ScriptPath @argsArray 2>&1 | ForEach-Object {
      $text = if ($_ -is [System.Management.Automation.ErrorRecord]) {
        $_.ToString()
      } else {
        "$_"
      }
      $stepWriter.WriteLine($text)
      $runLogWriter.WriteLine("  [$StepName] $text")
      Write-Host "  [$StepName] $text"
    }
    $exitCode = if ($null -ne $LASTEXITCODE) { [int]$LASTEXITCODE } else { 0 }
  } finally {
    $ErrorActionPreference = $prevEap
    [Console]::OutputEncoding = $prevConsoleOutEnc
    if ($null -eq $prevPythonUnbuffered) {
      Remove-Item Env:PYTHONUNBUFFERED -ErrorAction SilentlyContinue
    } else {
      $env:PYTHONUNBUFFERED = $prevPythonUnbuffered
    }
    if ($null -eq $prevPythonUtf8) {
      Remove-Item Env:PYTHONUTF8 -ErrorAction SilentlyContinue
    } else {
      $env:PYTHONUTF8 = $prevPythonUtf8
    }
    if ($null -eq $prevPythonIoEncoding) {
      Remove-Item Env:PYTHONIOENCODING -ErrorAction SilentlyContinue
    } else {
      $env:PYTHONIOENCODING = $prevPythonIoEncoding
    }
    $stepEndUtc = (Get-Date).ToUniversalTime()
    $durationS = [Math]::Round(($stepEndUtc - $stepStartUtc).TotalSeconds, 3)
    $stepWriter.WriteLine('')
    $stepWriter.WriteLine("# Completed : $($stepEndUtc.ToString('o'))")
    $stepWriter.WriteLine("# ExitCode  : $exitCode (elapsed=${durationS}s)")
    $stepWriter.Dispose()
  }

  $stepStatus = if ($exitCode -eq 0) {
    'succeeded'
  } elseif ($exitCode -in 2, 3) {
    'safety_aborted'
  } else {
    'failed'
  }
  Write-RunLog "Completed step '$StepName' with exit=$exitCode status=$stepStatus (${durationS}s)"

  return [ordered]@{
    status          = $stepStatus
    exitCode        = $exitCode
    script          = $ScriptPath
    args            = $argsArray
    logFile         = $StepLogPath
    startedAtUtc    = $stepStartUtc.ToString('o')
    completedAtUtc  = $stepEndUtc.ToString('o')
    durationSeconds = $durationS
  }
}

$mutex = $null
$hasMutex = $false
$overallStatus = 'failed'
$overallExitCode = 1
$errorMessage = $null
$preflight = [ordered]@{
  skipped     = [bool]$SkipPreflight
  chromeFound = $null
  receiverUrl = $null
  receiverOk  = $null
}
$steps = [ordered]@{
  messages      = [ordered]@{ status = 'not_run'; exitCode = $null; logFile = $messagesLogPath }
  notifications = [ordered]@{ status = 'not_run'; exitCode = $null; logFile = $notificationsLogPath }
}

try {
  Write-RunLog "Run $runId initialized -> $runDir"
  if ($DryRun) {
    Write-RunLog 'DryRun mode enabled: forwarding --dry-run to active walk steps.'
  }

  $mutex = New-Object System.Threading.Mutex($false, $SyncJobMutexName)
  try {
    $hasMutex = $mutex.WaitOne(0)
  } catch [System.Threading.AbandonedMutexException] {
    Write-RunLog "Recovered abandoned mutex $SyncJobMutexName from a terminated prior run." 'WARN'
    $hasMutex = $true
  }

  if (-not $hasMutex) {
    $overallStatus = 'skipped_already_running'
    $overallExitCode = 0
    Write-RunLog "Another instance holds $SyncJobMutexName; skipping this scheduled tick." 'WARN'
  } else {
    $cfg = Get-StackConfig
    $envFileVars = Import-EnvFile -Path $DefaultEnvFile
    $receiverHost = if ($cfg.BindHost -eq '0.0.0.0') { '127.0.0.1' } else { $cfg.BindHost }
    $receiverUrl = if (-not [string]::IsNullOrWhiteSpace($env:CAPTURE_RECEIVER_URL)) {
      $env:CAPTURE_RECEIVER_URL.TrimEnd('/')
    } elseif ($envFileVars.ContainsKey('CAPTURE_RECEIVER_URL') -and -not [string]::IsNullOrWhiteSpace($envFileVars['CAPTURE_RECEIVER_URL'])) {
      $envFileVars['CAPTURE_RECEIVER_URL'].TrimEnd('/')
    } else {
      "http://${receiverHost}:$($cfg.Port)"
    }
    $preflight.receiverUrl = $receiverUrl

    $preflightFailed = $false
    if (-not $SkipPreflight) {
      $chromeProcs = @(Get-Process -Name 'chrome' -ErrorAction SilentlyContinue)
      $preflight.chromeFound = ($chromeProcs.Count -gt 0)
      if (-not $preflight.chromeFound) {
        $preflightFailed = $true
        $overallStatus = 'preflight_failed_no_chrome'
        $overallExitCode = 1
        $errorMessage = 'Google Chrome (chrome.exe) is not running in this Windows session.'
        Write-RunLog $errorMessage 'ERROR'
      } else {
        Write-RunLog "Pre-flight Chrome check passed ($($chromeProcs.Count) chrome process(es) active)."
      }

      if (-not $preflightFailed) {
        try {
          $healthResp = Invoke-WebRequest -UseBasicParsing -Uri "$receiverUrl/health" -TimeoutSec 5
          $preflight.receiverOk = ($healthResp.StatusCode -ge 200 -and $healthResp.StatusCode -lt 300)
          Write-RunLog "Pre-flight Receiver check passed ($receiverUrl/health -> HTTP $($healthResp.StatusCode))."
        } catch {
          $preflight.receiverOk = $false
          $preflightFailed = $true
          $overallStatus = 'preflight_failed_receiver_down'
          $overallExitCode = 1
          $errorMessage = "Capture Receiver is unreachable at $receiverUrl/health: $($_.Exception.Message)"
          Write-RunLog $errorMessage 'ERROR'
        }
      }
    }

    if (-not $preflightFailed) {
      $haltAfterMessages = $false

      if (-not $SkipMessages) {
        $msgScript = Join-Path $ScriptsDir 'sync-linkedin-conversations.ps1'
        $msgResult = Invoke-LoggedWalkStep `
          -StepName 'messages' `
          -ScriptPath $msgScript `
          -RawArgString $MessageArgs `
          -StepLogPath $messagesLogPath `
          -AppendDryRun ([bool]$DryRun)
        $steps.messages = $msgResult

        if ($msgResult.exitCode -in 2, 3) {
          $haltAfterMessages = $true
          $overallStatus = 'safety_aborted'
          $overallExitCode = $msgResult.exitCode
          $errorMessage = "Messages walk stopped on safety condition (exit=$($msgResult.exitCode)); skipping Notifications walk."
          Write-RunLog $errorMessage 'WARN'
        } elseif ($msgResult.exitCode -ne 0 -and $StopOnMessageFailure) {
          $haltAfterMessages = $true
          $overallStatus = 'failed'
          $overallExitCode = $msgResult.exitCode
          $errorMessage = "Messages walk failed (exit=$($msgResult.exitCode)) and -StopOnMessageFailure is set; skipping Notifications walk."
          Write-RunLog $errorMessage 'ERROR'
        }
      } else {
        $steps.messages = [ordered]@{ status = 'skipped_by_flag'; exitCode = $null; logFile = $messagesLogPath }
        Write-RunLog 'Messages walk skipped by -SkipMessages.'
      }

      if (-not $haltAfterMessages) {
        if (-not $SkipNotifications) {
          $notifScript = Join-Path $ScriptsDir 'walk-linkedin-notifications.ps1'
          $notifResult = Invoke-LoggedWalkStep `
            -StepName 'notifications' `
            -ScriptPath $notifScript `
            -RawArgString $NotificationArgs `
            -StepLogPath $notificationsLogPath `
            -AppendDryRun ([bool]$DryRun)
          $steps.notifications = $notifResult
        } else {
          $steps.notifications = [ordered]@{ status = 'skipped_by_flag'; exitCode = $null; logFile = $notificationsLogPath }
          Write-RunLog 'Notifications walk skipped by -SkipNotifications.'
        }

        $msgCode = if ($SkipMessages) { 0 } else { [int]$steps.messages.exitCode }
        $notifCode = if ($SkipNotifications) { 0 } else { [int]$steps.notifications.exitCode }

        if ($msgCode -eq 0 -and $notifCode -eq 0) {
          $overallStatus = 'succeeded'
          $overallExitCode = 0
        } elseif ($notifCode -in 2, 3) {
          $overallStatus = 'safety_aborted'
          $overallExitCode = $notifCode
        } elseif ($msgCode -eq 0 -or $notifCode -eq 0) {
          $overallStatus = 'partial_failure'
          $overallExitCode = if ($notifCode -ne 0) { $notifCode } else { $msgCode }
        } else {
          $overallStatus = 'failed'
          $overallExitCode = $notifCode
        }
      }
    }
  }
} catch {
  $overallStatus = 'exception'
  $overallExitCode = 1
  $errorMessage = $_.Exception.Message
  Write-RunLog "Unhandled exception: $errorMessage" 'ERROR'
} finally {
  $completedLocal = Get-Date
  $completedUtc = $completedLocal.ToUniversalTime()
  $totalDurationS = [Math]::Round(($completedUtc - $startedUtc).TotalSeconds, 3)

  $summary = [ordered]@{
    runId           = $runId
    status          = $overallStatus
    overallExitCode = $overallExitCode
    dryRun          = [bool]$DryRun
    host            = [System.Environment]::MachineName
    user            = (Get-CurrentInteractiveUserId)
    startedAtLocal  = $startedLocal.ToString('o')
    completedAtLocal = $completedLocal.ToString('o')
    startedAtUtc    = $startedUtc.ToString('o')
    completedAtUtc  = $completedUtc.ToString('o')
    durationSeconds = $totalDurationS
    runDirectory    = $runDir
    runLog          = $runLogPath
    preflight       = $preflight
    steps           = $steps
    error           = $errorMessage
  }

  $jsonText = $summary | ConvertTo-Json -Depth 6
  [System.IO.File]::WriteAllText($summaryPath, $jsonText, $utf8NoBom)
  [System.IO.File]::WriteAllText($latestPointerPath, $jsonText, $utf8NoBom)

  Write-RunLog "Finished run $runId status=$overallStatus exit=$overallExitCode (${totalDurationS}s). Summary: $summaryPath"
  $runLogWriter.Dispose()

  if ($hasMutex -and $null -ne $mutex) {
    try { $mutex.ReleaseMutex() } catch { }
  }
  if ($null -ne $mutex) {
    $mutex.Dispose()
  }
}

exit $overallExitCode
