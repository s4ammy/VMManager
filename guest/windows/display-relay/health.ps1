$InstallRoot = "$env:ProgramFiles\VMManager Smooth Console"
$DataRoot = "$env:ProgramData\VMManagerIddCx"
$Result = [ordered]@{
    checkedUtc = (Get-Date).ToUniversalTime().ToString("o")
    installed = Test-Path "$InstallRoot\manifest.json"
    testSigning = (bcdedit /enum "{current}" | Select-String "testsigning\s+Yes") -ne $null
    inputTask = (Get-ScheduledTask -TaskName "VMManager Smooth Console Input" -ErrorAction SilentlyContinue).State
    displayTask = (Get-ScheduledTask -TaskName "VMManager Smooth Console Display" -ErrorAction SilentlyContinue).State
    inputProcess = [bool](Get-Process VMManagerInputHelper -ErrorAction SilentlyContinue)
    displayProcess = [bool](Get-Process IddSampleApp -ErrorAction SilentlyContinue)
    inputStatus = if (Test-Path "$DataRoot\input-status.txt") { Get-Content "$DataRoot\input-status.txt" -Raw } else { "missing" }
    transportStatus = if (Test-Path "$DataRoot\transport-status.txt") { Get-Content "$DataRoot\transport-status.txt" -Raw } else { "missing" }
    devicesWithProblems = @(pnputil /enum-devices /problem)
}
$Result | ConvertTo-Json -Depth 4 | Set-Content "$DataRoot\health.json" -Encoding UTF8
$Result
