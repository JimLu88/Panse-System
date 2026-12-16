# Install the local runner in a versioned directory. Run with pwsh under the logged-in ERP user.
[CmdletBinding()]
param([Parameter(Mandatory=$true)][string]$Runtime)
$ErrorActionPreference = "Stop"
if ((Get-TimeZone).Id -ne "China Standard Time") { throw "Expected Shanghai local time" }
$entry = (Resolve-Path -LiteralPath (Join-Path $Runtime 'scripts/customer_daily.py')).Path
$python = (Get-Command pythonw.exe -CommandType Application).Source
$account = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$name = "Panse-Customer-History-Daily"
$description = 'Panse ERP customer history only, 23:30 Shanghai shift close'
$current = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
if ($current -and ($current.State -eq 'Running' -or $current.Description -notin @($description, 'Panse ERP customer history only, yesterday in Shanghai'))) {
    throw "Task occupied"
}
$action = New-ScheduledTaskAction -Execute $python -Argument ('-B -X utf8 "' + $entry + '" --scheduled') -WorkingDirectory $Runtime
$trigger = @(
    New-ScheduledTaskTrigger -Daily -At '23:30'
    New-ScheduledTaskTrigger -Daily -At '08:30'
)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 5) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId $account -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description $description -Force | Select-Object TaskName, State
