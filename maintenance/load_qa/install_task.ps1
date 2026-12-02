# Registers (or updates) the weekly Windows scheduled task that runs load-qa (test, diagnose, auto-fix on a branch).
#   powershell -ExecutionPolicy Bypass -File maintenance\load_qa\install_task.ps1               # Sundays 07:00
#   powershell -ExecutionPolicy Bypass -File maintenance\load_qa\install_task.ps1 -Day Monday -Time 09:30
#   powershell -ExecutionPolicy Bypass -File maintenance\load_qa\install_task.ps1 -Remove
# The task runs as the current user, only while logged on (needed to show the notification), with no console
# window (pythonw). If the PC was off at that time, it runs as soon as possible afterwards.
param(
    [string]$Time = "07:00",
    [string]$Day = "Sunday",
    [string]$Python = "",
    [switch]$Remove
)
$ErrorActionPreference = "Stop"
$TaskName = "Catalogger Load QA"
$OldTaskNames = @("PandaLogger Load QA")   # names used before the rename; removed on install

if ($Remove) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Output "Removed scheduled task '$TaskName'."
    return
}

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$root = (Resolve-Path (Join-Path $here "..\..")).Path
if (-not $Python) { $Python = (Get-Command python).Source }
$pythonw = Join-Path (Split-Path $Python) "pythonw.exe"
if (-not (Test-Path $pythonw)) { $pythonw = $Python }

$action = New-ScheduledTaskAction -Execute $pythonw `
    -Argument "`"$here\load_qa.py`" --notify --diagnose --fix" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $Day -At $Time
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 60) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

foreach ($old in $OldTaskNames) {
    if (Get-ScheduledTask -TaskName $old -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $old -Confirm:$false
        Write-Output "Removed old scheduled task '$old'."
    }
}

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description "Weekly regression test of the Catalogger log parsers (maintenance/load_qa). On failure: Claude diagnoses, a tested fix is committed on a branch, a notification tells you." `
    -Force | Out-Null
Write-Output "Scheduled '$TaskName' every $Day at $Time"
Write-Output "  runs: $pythonw `"$here\load_qa.py`" --notify --diagnose --fix"
Write-Output "  run it now: Start-ScheduledTask -TaskName '$TaskName'"
