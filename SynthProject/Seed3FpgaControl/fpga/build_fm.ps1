param([string]$Quartus = 'C:/altera_lite/25.1std/quartus/bin64/quartus_sh.exe')
$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    & $Quartus --flow compile Seed3FpgaFM
    if ($LASTEXITCODE -ne 0) { throw "FM Quartus compile failed ($LASTEXITCODE)." }
    if (-not (Test-Path -LiteralPath output_files/fm/Seed3FpgaFM.sof)) {
        throw 'Quartus did not create the FM SRAM configuration image.'
    }
    $fmTiming = Get-Content -Raw -LiteralPath output_files/fm/Seed3FpgaFM.sta.summary
    $fmSlacks = [regex]::Matches($fmTiming, 'Slack\s*:\s*(-?\d+(?:\.\d+)?)')
    if ($fmSlacks.Count -eq 0) { throw 'TimeQuest did not report FM timing slack.' }
    foreach ($fmSlack in $fmSlacks) {
        if ([double]::Parse($fmSlack.Groups[1].Value, [cultureinfo]::InvariantCulture) -lt 0) {
            throw 'TimeQuest reported an FM timing violation.'
        }
    }
    $fmTimingTool = Join-Path (Split-Path -Parent $Quartus) 'quartus_sta.exe'
    & $fmTimingTool -t audio_timing.tcl Seed3FpgaFM output_files/fm
    if ($LASTEXITCODE -ne 0) { throw 'FM external audio timing report failed.' }
} finally { Pop-Location }
