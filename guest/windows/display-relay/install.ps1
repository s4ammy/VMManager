[CmdletBinding(SupportsShouldProcess)]
param([switch]$NoStart, [switch]$SkipVhf)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest
$Identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$Principal = [Security.Principal.WindowsPrincipal]::new($Identity)
if (-not $Principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run install.ps1 from an elevated PowerShell window"
}

$InstallRoot = "$env:ProgramFiles\VMManager Smooth Console"
$DataRoot = "$env:ProgramData\VMManagerIddCx"
$Rollback = "$DataRoot\rollback\$(Get-Date -Format yyyyMMdd-HHmmss)"
if (Test-Path $InstallRoot) {
    New-Item -ItemType Directory -Force -Path $Rollback | Out-Null
    Copy-Item "$InstallRoot\*" $Rollback -Recurse -Force
}
foreach ($Task in "VMManager Smooth Console Input", "VMManager Smooth Console Display") {
    Stop-ScheduledTask -TaskName $Task -ErrorAction SilentlyContinue
}
Get-Process VMManagerInputHelper, IddSampleApp -ErrorAction SilentlyContinue |
    Stop-Process -Force
Start-Sleep -Milliseconds 300
New-Item -ItemType Directory -Force -Path $InstallRoot, $DataRoot | Out-Null
Copy-Item "$PSScriptRoot\*" $InstallRoot -Recurse -Force

function Invoke-Checked([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program failed with exit code $LASTEXITCODE" }
}

$IddInf = Get-ChildItem "$InstallRoot\drivers\IddCx" -Filter *.inf -File |
    Select-Object -First 1
if (-not $IddInf) { throw "The IddCx driver INF is missing from the package" }
Invoke-Checked pnputil.exe @("/add-driver", $IddInf.FullName, "/install")

if (-not $SkipVhf) {
    $VhfInf = "$InstallRoot\drivers\VHF\VMManagerVhf.inf"
    Invoke-Checked "$InstallRoot\bin\VMManagerDeviceInstaller.exe" @("install", $VhfInf)
}

$UserId = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$Settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
$PrincipalSettings = New-ScheduledTaskPrincipal -UserId $UserId -LogonType Interactive -RunLevel Highest
foreach ($Task in @(
    @{ Name = "VMManager Smooth Console Display"; Exe = "IddSampleApp.exe" },
    @{ Name = "VMManager Smooth Console Input"; Exe = "VMManagerInputHelper.exe" }
)) {
    $Action = New-ScheduledTaskAction -Execute "$InstallRoot\bin\$($Task.Exe)" -WorkingDirectory "$InstallRoot\bin"
    $Trigger = New-ScheduledTaskTrigger -AtLogOn -User $UserId
    Register-ScheduledTask -TaskName $Task.Name -Action $Action -Trigger $Trigger `
        -Settings $Settings -Principal $PrincipalSettings -Force | Out-Null
    if (-not $NoStart) { Start-ScheduledTask -TaskName $Task.Name }
}

Copy-Item "$InstallRoot\manifest.json" "$DataRoot\installed.json" -Force
& "$InstallRoot\health.ps1"
Write-Host "VMManager Smooth Console installed. Keep VNC/SPICE enabled for recovery."
