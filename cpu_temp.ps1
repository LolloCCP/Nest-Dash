# CPU temperature for the dashboard: its sensor answers only to admins. Needs Fan Control, whose sensor library and driver it uses.
# Install, once:  powershell -ExecutionPolicy Bypass -File cpu_temp.ps1 -Install
# That puts a copy where only admins can change it, and Windows runs the copy at every start. temps.py reads the number from the registry.
param([switch]$Install)
$name = 'HubCpuTemp'
$dir = "$env:ProgramFiles\$name"

if ($Install) {
  if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole('Administrators')) {
    $p = Start-Process powershell -Verb RunAs -Wait -PassThru -WindowStyle Hidden -ArgumentList "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Install"
    exit $p.ExitCode
  }
  $ErrorActionPreference = 'Stop'
  Stop-ScheduledTask $name -ErrorAction SilentlyContinue
  New-Item $dir -ItemType Directory -Force | Out-Null
  Copy-Item "${env:ProgramFiles(x86)}\FanControl\*.dll" $dir -Force
  Copy-Item $PSCommandPath "$dir\cpu_temp.ps1" -Force
  $run = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$dir\cpu_temp.ps1`""
  $set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit 0 -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
  Register-ScheduledTask $name -Action $run -Settings $set -Trigger (New-ScheduledTaskTrigger -AtStartup) -User 'SYSTEM' -RunLevel Highest -Force | Out-Null
  Start-ScheduledTask $name
  exit
}

$ErrorActionPreference = 'Stop'
try {
  Add-Type -Path "$dir\LibreHardwareMonitorLib.dll"
  $pc = New-Object LibreHardwareMonitor.Hardware.Computer
  $pc.IsCpuEnabled = $true
  $pc.Open()
  $cpu = $pc.Hardware | Select-Object -First 1
  # volatile: kept in memory, so it does not wear the SSD, and gone after a restart
  $key = [Microsoft.Win32.Registry]::LocalMachine.CreateSubKey("SOFTWARE\$name", $true, [Microsoft.Win32.RegistryOptions]::Volatile)
  while ($true) {
    $cpu.Update()
    $all = @($cpu.Sensors | Where-Object { $_.SensorType -eq 'Temperature' -and $_.Value -gt 0 })
    $main = @($all | Where-Object { $_.Name -match 'Tctl|Package' }) + $all | Select-Object -First 1
    if ($main) {
      $key.SetValue('Celsius', [int]$main.Value, 'DWord')
      $key.SetValue('Time', [DateTimeOffset]::UtcNow.ToUnixTimeSeconds(), 'QWord')
    }
    Start-Sleep 2
  }
} catch {
  "$(Get-Date) $_" | Out-File "$dir\error.log"
  exit 1
}
