[CmdletBinding(SupportsShouldProcess)]
param([switch]$KeepDrivers, [string]$RestoreFrom = "")

$ErrorActionPreference = "Stop"
$InstallRoot = "$env:ProgramFiles\VMManager Smooth Console"
foreach ($Task in "VMManager Smooth Console Input", "VMManager Smooth Console Display") {
    Stop-ScheduledTask -TaskName $Task -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $Task -Confirm:$false -ErrorAction SilentlyContinue
}
Get-Process VMManagerInputHelper, IddSampleApp -ErrorAction SilentlyContinue |
    Stop-Process -Force

if (-not $KeepDrivers -and (Test-Path "$InstallRoot\bin\VMManagerDeviceInstaller.exe")) {
    & "$InstallRoot\bin\VMManagerDeviceInstaller.exe" remove
    # Driver-store package deletion is intentionally left to pnputil with the
    # published OEM name shown by /enum-drivers; guessing an OEM name risks
    # removing another package. The now-unused package is harmless.
}

if ($RestoreFrom) {
    if (-not (Test-Path "$RestoreFrom\manifest.json")) { throw "Rollback package is invalid" }
    Copy-Item "$RestoreFrom\*" $InstallRoot -Recurse -Force
    & "$InstallRoot\install.ps1"
    exit
}
Write-Host "Startup tasks and VHF device removed. Reboot to return fully to the recovery display."
