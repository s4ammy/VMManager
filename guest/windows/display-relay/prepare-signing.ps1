[CmdletBinding()]
param(
    [string]$PackageRoot = "",
    [string]$OutputCab = "",
    [string]$EvCertificateThumbprint = "",
    [string]$TimestampUrl = "http://timestamp.digicert.com"
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest
$PackageRoot = if ($PackageRoot) { $PackageRoot } elseif (
    Test-Path "$PSScriptRoot\drivers"
) { $PSScriptRoot } else { "$PSScriptRoot\out\VMManagerSmoothConsole" }
$OutputCab = if ($OutputCab) { $OutputCab } else {
    "$(Split-Path $PackageRoot -Parent)\VMManagerSmoothConsole-submission.cab"
}
if (-not (Test-Path "$PackageRoot\drivers\IddCx\IddSampleDriver.inf")) {
    throw "Build the package before preparing a signing submission"
}

$Work = Join-Path $env:TEMP "VMManagerSmoothConsole-signing"
if (Test-Path $Work) { Remove-Item $Work -Recurse -Force }
New-Item -ItemType Directory -Force -Path "$Work\IddCx", "$Work\VHF" | Out-Null
Copy-Item "$PackageRoot\drivers\IddCx\*" "$Work\IddCx" -Force
Copy-Item "$PackageRoot\drivers\VHF\*" "$Work\VHF" -Force

$Ddf = "$Work\submission.ddf"
$CabName = Split-Path $OutputCab -Leaf
$CabDirectory = Split-Path $OutputCab -Parent
$Lines = @(
    ".OPTION EXPLICIT",
    ".Set CabinetNameTemplate=$CabName",
    ".Set DiskDirectoryTemplate=$CabDirectory",
    ".Set CompressionType=MSZIP",
    ".Set Cabinet=on",
    ".Set Compress=on"
)
foreach ($Folder in "IddCx", "VHF") {
    Get-ChildItem "$Work\$Folder" -File | ForEach-Object {
        $Lines += "`"$($_.FullName)`" `"$Folder\$($_.Name)`""
    }
}
$Lines | Set-Content $Ddf -Encoding ASCII
New-Item -ItemType Directory -Force -Path $CabDirectory | Out-Null
& makecab.exe /F $Ddf
if ($LASTEXITCODE -ne 0) { throw "makecab failed with exit code $LASTEXITCODE" }

if ($EvCertificateThumbprint) {
    & signtool.exe sign /sha1 $EvCertificateThumbprint /fd sha256 `
        /tr $TimestampUrl /td sha256 /v $OutputCab
    if ($LASTEXITCODE -ne 0) { throw "EV signing failed" }
} else {
    Write-Warning "CAB created but not EV-signed; pass -EvCertificateThumbprint before submission"
}
Write-Host "Partner Center submission: $OutputCab"
