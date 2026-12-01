param(
    [string]$LibDaisy = (Join-Path $PSScriptRoot 'libDaisy')
)

$ErrorActionPreference = 'Stop'
if (-not (Test-Path -LiteralPath (Join-Path $LibDaisy 'src/daisy_seed.h'))) {
    throw 'Set -LibDaisy to a libDaisy v9.0.0+ checkout with its submodules initialized. See README.md.'
}
$header = Get-Content -LiteralPath (Join-Path $LibDaisy 'src/daisy_seed.h') -Raw
if ($header -notmatch 'DAISY_SEED_3') {
    throw 'This libDaisy checkout predates Seed3. Use v9.0.0 or newer.'
}

& make -C $LibDaisy -j6
if ($LASTEXITCODE -ne 0) { throw 'libDaisy build failed.' }

$sdk = (Resolve-Path -LiteralPath $LibDaisy).Path.Replace('\', '/')
Push-Location $PSScriptRoot
try {
    & make -j6 "LIBDAISY_DIR=$sdk"
    if ($LASTEXITCODE -ne 0) { throw 'Loud test firmware build failed.' }
    Write-Host 'Built build/Seed3ToneTestLoud.bin. This script does not program the board.'
}
finally {
    Pop-Location
}
