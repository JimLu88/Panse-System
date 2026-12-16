# Install in a versioned customer runtime, independent of the 23:30 / 08:30 capture.
[CmdletBinding()]
param([Parameter(Mandatory=$true)][string]$Runtime)
$ErrorActionPreference = 'Stop'
if ((Get-TimeZone).Id -ne 'China Standard Time') { throw 'Expected Shanghai local time' }
$entry = (Resolve-Path -LiteralPath (Join-Path $Runtime 'scripts/customer_morning.py')).Path
$gate = (Resolve-Path -LiteralPath (Join-Path $Runtime 'scripts/customer_morning_erp.py')).Path
$python = (Get-Command pythonw.exe -CommandType Application).Source
$account = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$name = 'Panse-Customer-Reminder-Daily'
$description = 'Panse ERP verified customer report only, 10:00 Shanghai; once per day'
$current = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
if ($current -and ($current.Description -ne $description -or $current.State -ne 'Ready')) {
    throw 'Reminder timer is disabled, occupied, or running'
}
$action = New-ScheduledTaskAction -Execute $python -Argument ('-B -X utf8 "' + $entry + '" --scheduled') -WorkingDirectory $Runtime
$trigger = New-ScheduledTaskTrigger -Daily -At '10:00'
$span = New-ScheduledTaskTrigger -Once -At '10:00' -RepetitionInterval (New-TimeSpan -Minutes 10) -RepetitionDuration (New-TimeSpan -Hours 11)
$trigger.Repetition = $span.Repetition
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 4) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId $account -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description $description -Force | Select-Object TaskName,State
