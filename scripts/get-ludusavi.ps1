param([string] $Archive)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$engine = Join-Path $root 'vendor/ludusavi/ludusavi.exe'
$expectedExe = '5192fd1ef31b5718cdb787d3f41abdcca8682ba4cbad31812d44ca6630ec2c0c'
$expectedZip = 'f47a8ad8c708f01d2eb124704973beffab205e292f5287a10fc4a101f8d68706'
if (Test-Path -LiteralPath $engine) {
    if ((Get-FileHash -LiteralPath $engine).Hash -ne $expectedExe) {
        throw 'Existing Ludusavi binary has an unexpected SHA-256.'
    }
    return
}
$scratch = Join-Path $root ('build/ludusavi-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $scratch | Out-Null
if (-not $Archive) {
    $Archive = Join-Path $scratch 'ludusavi.zip'
    Invoke-WebRequest -Uri 'https://github.com/mtkennerly/ludusavi/releases/download/v0.31.0/ludusavi-v0.31.0-win64.zip' -OutFile $Archive
}
if ((Get-FileHash -LiteralPath $Archive).Hash -ne $expectedZip) {
    throw 'Ludusavi archive has an unexpected SHA-256.'
}
$unpacked = Join-Path $scratch 'unpacked'
Expand-Archive -LiteralPath $Archive -DestinationPath $unpacked
$candidate = @(Get-ChildItem -LiteralPath $unpacked -Recurse -File -Filter 'ludusavi.exe')
if ($candidate.Count -ne 1 -or (Get-FileHash -LiteralPath $candidate[0].FullName).Hash -ne $expectedExe) {
    throw 'The archive does not contain the expected Ludusavi executable.'
}
Copy-Item -LiteralPath $candidate[0].FullName -Destination $engine
Write-Host 'Verified Ludusavi v0.31.0 installed.'
