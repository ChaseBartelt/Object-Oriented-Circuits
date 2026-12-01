param([string]$Quartus = "C:/altera_lite/25.1std/quartus/bin64/quartus_sh.exe")
$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    & $Quartus --flow compile Seed3FpgaControl
    if ($LASTEXITCODE -ne 0) { throw "Quartus compile failed ($LASTEXITCODE)." }
    if (-not (Test-Path -LiteralPath output_files/Seed3FpgaControl.sof)) {
        throw 'Quartus did not create the SRAM configuration image.'
    }
    $timing = Get-Content -Raw -LiteralPath output_files/Seed3FpgaControl.sta.summary
    $slacks = [regex]::Matches($timing, 'Slack\s*:\s*(-?\d+(?:\.\d+)?)')
    if ($slacks.Count -eq 0) { throw 'TimeQuest did not report timing slack.' }
    foreach ($slack in $slacks) {
        if ([double]::Parse($slack.Groups[1].Value, [cultureinfo]::InvariantCulture) -lt 0) {
            throw 'TimeQuest reported a timing violation.'
        }
    }
    $timingTool = Join-Path (Split-Path -Parent $Quartus) 'quartus_sta.exe'
    & $timingTool -t audio_timing.tcl
    if ($LASTEXITCODE -ne 0) { throw 'Explicit external audio pad timing report failed.' }
} finally { Pop-Location }
