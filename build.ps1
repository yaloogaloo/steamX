param(
    [string] $Python = "python",
    [string] $OutputDirectory = (Join-Path $PSScriptRoot "dist\v0.7.2")
)

$ErrorActionPreference = "Stop"
$buildDirectory = Join-Path $PSScriptRoot "build"
$releaseDirectory = [IO.Path]::GetFullPath($OutputDirectory)
$previousConfigDirectory = $env:PYINSTALLER_CONFIG_DIR
$env:PYINSTALLER_CONFIG_DIR = Join-Path $buildDirectory "cache"

Push-Location -LiteralPath $PSScriptRoot
try {
    & (Join-Path $PSScriptRoot "scripts/get-ludusavi.ps1")
    & $Python (Join-Path $PSScriptRoot "scripts/collect-drive-licenses.py") (Join-Path $buildDirectory "drive-licenses")
    if ($LASTEXITCODE -ne 0) {
        throw "Google OAuth dependency license collection failed."
    }
    & $Python -m PyInstaller --noconfirm --distpath $releaseDirectory `
        --workpath (Join-Path $buildDirectory "pyinstaller-public-v072") `
        (Join-Path $PSScriptRoot "scripts/steamX.spec")
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed (exit code $LASTEXITCODE)."
    }
}
finally {
    Pop-Location
    $env:PYINSTALLER_CONFIG_DIR = $previousConfigDirectory
}
