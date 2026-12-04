param([string]$Ghdl = 'ghdl')
$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    New-Item -ItemType Directory -Path build/sim -Force | Out-Null
    $sources = @('rtl/control_protocol.vhd', 'rtl/uart_8n1.vhd', 'rtl/packet_receiver.vhd',
        'rtl/seed3_controller.vhd', 'rtl/debounce.vhd', 'rtl/midi_note_input.vhd',
        'rtl/audio_waveforms.vhd', 'rtl/audio_dds.vhd', 'rtl/audio_serializer.vhd',
        'rtl/seed3_fpga_control.vhd',
        'sim/tb_seed3_controller.vhd', 'sim/tb_uart_and_inputs.vhd', 'sim/tb_seed3_startup.vhd',
        'sim/tb_midi.vhd', 'sim/tb_bootloader.vhd', 'sim/tb_bootloader_chord.vhd',
        'sim/tb_audio_serializer.vhd', 'sim/tb_audio_dds.vhd', 'sim/tb_audio_path.vhd',
        'sim/tb_audio_fm.vhd')
    & $Ghdl -a --std=08 --workdir=build/sim @sources
    if ($LASTEXITCODE -ne 0) { throw 'VHDL analysis failed.' }
    foreach ($test in @('tb_seed3_controller', 'tb_uart_and_inputs', 'tb_seed3_startup',
                        'tb_midi_input', 'tb_midi_controller', 'tb_midi_top',
                        'tb_bootloader_controller', 'tb_bootloader_top', 'tb_bootloader_chord',
                        'tb_audio_serializer', 'tb_audio_dds', 'tb_audio_path', 'tb_audio_fm')) {
        & $Ghdl -r --std=08 --workdir=build/sim $test --assert-level=error
        if ($LASTEXITCODE -ne 0) { throw "$test failed." }
    }
    & $Ghdl -r --std=08 --workdir=build/sim tb_audio_path -gENABLE_FM=true --assert-level=error
    if ($LASTEXITCODE -ne 0) { throw 'FM DDS-to-wire audio integration failed.' }
} finally { Pop-Location }
