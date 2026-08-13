[CmdletBinding()]
param(
    [string]$Configuration = "Release",
    [string]$Architecture = "x64",
    [string]$SourceRoot = "",
    [string]$OutputRoot = "",
    [string]$CertificateThumbprint = ""
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest
$SourceRoot = if ($SourceRoot) { $SourceRoot } else {
    "$PSScriptRoot\build\windows-driver-samples"
}
$OutputRoot = if ($OutputRoot) { $OutputRoot } else { "$PSScriptRoot\out" }
$Upstream = "https://github.com/microsoft/Windows-driver-samples.git"
$Commit = "717778a20ba4dd2440fe609f69153a1f8a64f597"

function Invoke-Checked([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Program failed with exit code $LASTEXITCODE"
    }
}

function Find-VsTool([string]$Name) {
    $Found = Get-Command $Name -ErrorAction SilentlyContinue
    if ($Found) { return $Found.Source }
    $VsWhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
    if (-not (Test-Path $VsWhere)) { throw "Visual Studio vswhere.exe was not found" }
    $Install = & $VsWhere -latest -products * -requires Microsoft.Component.MSBuild -property installationPath
    $Candidate = Get-ChildItem -Path $Install -Filter $Name -Recurse -File |
        Sort-Object FullName -Descending | Select-Object -First 1
    if (-not $Candidate) { throw "$Name was not found under $Install" }
    return $Candidate.FullName
}

function Copy-DriverPackage([string]$InfName, [string]$Destination) {
    $Inf = Get-ChildItem -Path $SourceRoot -Filter $InfName -Recurse -File |
        Where-Object { $_.FullName -match "\\$Architecture\\$Configuration\\|\\$Configuration\\$Architecture\\" } |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $Inf) { throw "Built $InfName was not found" }
    New-Item -ItemType Directory -Force -Path $Destination | Out-Null
    Copy-Item "$($Inf.Directory.FullName)\*" $Destination -Recurse -Force
}

$Git = (Get-Command git -ErrorAction Stop).Source
$MsBuild = Find-VsTool "MSBuild.exe"
$Cl = Find-VsTool "cl.exe"

if (-not (Test-Path "$SourceRoot\.git")) {
    New-Item -ItemType Directory -Force -Path (Split-Path $SourceRoot) | Out-Null
    Invoke-Checked $Git @("clone", $Upstream, $SourceRoot)
}
Invoke-Checked $Git @("-C", $SourceRoot, "checkout", "--detach", $Commit)
$SavedPreference = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& $Git -C $SourceRoot apply --reverse --check "$PSScriptRoot\IddSampleDriver.patch" 2>$null
$AlreadyCurrent = $LASTEXITCODE -eq 0
$ErrorActionPreference = $SavedPreference
if (-not $AlreadyCurrent) {
    $DriverSource = "$SourceRoot\video\IndirectDisplay\IddSampleDriver\Driver.cpp"
    $ErrorActionPreference = "Continue"
    & $Git -C $SourceRoot apply --check "$PSScriptRoot\IddSampleDriver.patch" 2>$null
    $CleanBase = $LASTEXITCODE -eq 0
    $ErrorActionPreference = $SavedPreference
    if (-not $CleanBase) {
        if (-not (Select-String -Path $DriverSource -Pattern "VMManagerFrameMagic" -Quiet)) {
            throw "Driver.cpp has unrelated changes; refusing to overwrite them"
        }
        # Upgrade an older VMManager patch in a dedicated driver checkout.
        Invoke-Checked $Git @("-C", $SourceRoot, "checkout", $Commit, "--", "video/IndirectDisplay/IddSampleDriver/Driver.cpp")
    }
    Invoke-Checked $Git @("-C", $SourceRoot, "apply", "--check", "$PSScriptRoot\IddSampleDriver.patch")
    Invoke-Checked $Git @("-C", $SourceRoot, "apply", "$PSScriptRoot\IddSampleDriver.patch")
}

$Solution = "$SourceRoot\video\IndirectDisplay\IddSampleDriver.sln"
Invoke-Checked $MsBuild @(
    $Solution, "/m", "/restore", "/t:Build",
    "/p:Configuration=$Configuration", "/p:Platform=$Architecture"
)
Invoke-Checked $MsBuild @(
    "$PSScriptRoot\vhf\VMManagerVhf.vcxproj", "/m", "/restore", "/t:Build",
    "/p:Configuration=$Configuration", "/p:Platform=$Architecture"
)

$Stage = "$OutputRoot\VMManagerSmoothConsole"
if (Test-Path $Stage) { Remove-Item $Stage -Recurse -Force }
New-Item -ItemType Directory -Force -Path "$Stage\bin", "$Stage\drivers" | Out-Null

Copy-DriverPackage "IddSampleDriver.inf" "$Stage\drivers\IddCx"
$IddPdb = Get-ChildItem $SourceRoot -Filter IddSampleDriver.pdb -Recurse -File |
    Where-Object { $_.FullName -match "\\$Architecture\\$Configuration\\" } |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
if ($IddPdb) { Copy-Item $IddPdb.FullName "$Stage\drivers\IddCx" -Force }
$VhfInf = Get-ChildItem "$PSScriptRoot\vhf" -Filter VMManagerVhf.inf -Recurse -File |
    Where-Object { $_.FullName -match "\\$Architecture\\$Configuration\\|\\$Configuration\\$Architecture\\" } |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
if (-not $VhfInf) { throw "Built VMManagerVhf.inf was not found" }
New-Item -ItemType Directory -Force -Path "$Stage\drivers\VHF" | Out-Null
Copy-Item "$($VhfInf.Directory.FullName)\*" "$Stage\drivers\VHF" -Recurse -Force
$VhfPdb = Get-ChildItem "$PSScriptRoot\vhf" -Filter VMManagerVhf.pdb -Recurse -File |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
if ($VhfPdb) { Copy-Item $VhfPdb.FullName "$Stage\drivers\VHF" -Force }

$App = Get-ChildItem $SourceRoot -Filter IddSampleApp.exe -Recurse -File |
    Where-Object { $_.FullName -match $Configuration } |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
if (-not $App) { throw "Built IddSampleApp.exe was not found" }
Copy-Item $App.FullName "$Stage\bin\IddSampleApp.exe" -Force

# cl.exe needs the VS developer environment. If build.ps1 was not launched
# from one, MSBuild's environment is not inherited; emit a precise remedy.
try {
    Invoke-Checked $Cl @(
        "/nologo", "/std:c++17", "/EHsc", "/W4", "/WX", "/DUNICODE", "/D_UNICODE",
        "/Fe:$Stage\bin\VMManagerInputHelper.exe",
        "$PSScriptRoot\VMManagerInputHelper.cpp", "setupapi.lib", "user32.lib",
        "/link", "/SUBSYSTEM:WINDOWS"
    )
    Invoke-Checked $Cl @(
        "/nologo", "/std:c++17", "/EHsc", "/W4", "/WX", "/DUNICODE", "/D_UNICODE",
        "/Fe:$Stage\bin\VMManagerDeviceInstaller.exe",
        "$PSScriptRoot\VMManagerDeviceInstaller.cpp", "setupapi.lib", "newdev.lib"
    )
} catch {
    throw "Helper build failed. Run this script from an x64 Native Tools for VS prompt. $($_.Exception.Message)"
}

Copy-Item @(
    "$PSScriptRoot\install.ps1",
    "$PSScriptRoot\uninstall.ps1",
    "$PSScriptRoot\health.ps1",
    "$PSScriptRoot\prepare-signing.ps1",
    "$PSScriptRoot\SECURITY.md"
) $Stage -Force
@{
    version = "0.1.0"
    builtUtc = (Get-Date).ToUniversalTime().ToString("o")
    upstream = $Upstream
    upstreamCommit = $Commit
    architecture = $Architecture
    configuration = $Configuration
} | ConvertTo-Json | Set-Content "$Stage\manifest.json" -Encoding UTF8

if ($CertificateThumbprint) {
    $SignTool = Find-VsTool "signtool.exe"
    Get-ChildItem $Stage -Recurse -Include *.sys,*.dll,*.exe,*.cat | ForEach-Object {
        Invoke-Checked $SignTool @("sign", "/sha1", $CertificateThumbprint, "/fd", "sha256", $_.FullName)
    }
}

Compress-Archive -Path "$Stage\*" -DestinationPath "$OutputRoot\VMManagerSmoothConsole.zip" -Force
Write-Host "Package: $OutputRoot\VMManagerSmoothConsole.zip"
