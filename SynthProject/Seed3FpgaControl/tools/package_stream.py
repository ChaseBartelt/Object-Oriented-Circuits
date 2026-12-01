"""Package already-built, validated FPGA/Seed3 images. Never programs hardware."""
import hashlib
import json
from pathlib import Path
import re
import shutil
import struct
import zipfile

PROJECT = Path(__file__).resolve().parents[1]
FIRMWARE = PROJECT / 'firmware'
REPORTS = PROJECT / 'validation'


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    abi = json.loads((REPORTS / 'daisy_bridge.json').read_text())
    fpga = json.loads((REPORTS / 'fpga_audio.json').read_text())
    assert fpga['tests_passed'] == len(fpga['testbenches']) == 12
    for relative, expected in fpga['rtl_SHA256'].items():
        assert digest(PROJECT / 'fpga' / relative.replace('\\', '/')) == expected, relative
    assert abi['layouts']['application'] == abi['layouts']['library']
    assert abi['layouts']['application']['class daisy::DaisySeed'] == 172
    assert abi['layouts']['application']['struct daisy::Pin'] == 8
    assert abi['library_objects_checked'] == 198 and abi['application_enum_tag'] == 2
    sources = {
        'DaisySeed3_FpgaControl.bin': PROJECT / 'daisy/firmware/Seed3FpgaControl.bin',
        'DaisySeed3_FpgaControl.elf': PROJECT / 'daisy/firmware/Seed3FpgaControl.elf',
        'DE10Lite_Seed3Control.sof': PROJECT / 'fpga/output_files/Seed3FpgaControl.sof',
        'DE10Lite_Seed3Control.pof': PROJECT / 'fpga/output_files/Seed3FpgaControl.pof',
    }
    for name, source in sources.items():
        assert source.is_file(), source
        if name.startswith('Daisy'):
            assert digest(source) == abi['SHA256'][source.name], 'Stale Daisy validation'
        else:
            assert digest(source) == fpga['SHA256'][source.name], 'Stale FPGA validation'
    binary = sources['DaisySeed3_FpgaControl.bin'].read_bytes()
    stack, reset = struct.unpack_from('<II', binary)
    assert len(binary) <= 128 * 1024
    assert 0x20000000 <= stack <= 0x20020000
    assert reset & 1 and 0x08000000 <= (reset & ~1) < 0x08000000 + len(binary)

    qsf = (PROJECT / 'fpga/Seed3FpgaControl.qsf').read_text()
    outputs = PROJECT / 'fpga/output_files'
    fitted = (outputs / 'Seed3FpgaControl.pin').read_text()
    pins = {'MAX10_CLK1_50': 'P11', 'UART_TX': 'V10', 'UART_RX': 'W10',
            'MIDI_RX': 'V9', 'AUDIO_BCLK': 'W9', 'AUDIO_FS': 'V8',
            'AUDIO_TX': 'W8', 'AUDIO_RX': 'V7', 'AUDIO_MCLK': 'W7'}
    for signal, pad in pins.items():
        assert re.search(rf'set_location_assignment PIN_{pad} -to {signal}\b', qsf), signal
        assert re.search(rf'^{signal}\s*:\s*{pad}\s*:', fitted, re.M), signal
    fit = (outputs / 'Seed3FpgaControl.fit.summary').read_text()
    assembly = (outputs / 'Seed3FpgaControl.asm.rpt').read_text()
    timing = (outputs / 'Seed3FpgaControl.sta.summary').read_text()
    assert 'Fitter Status : Successful' in fit
    assert 'Assembler was successful. 0 errors' in assembly
    slacks = [float(v) for v in re.findall(r'Slack\s*:\s*([\d.+-]+)', timing)]
    assert slacks and min(slacks) >= 0, 'Unmet fitted timing'

    # No public binary is overwritten until every artifact and report agrees.
    for name, source in sources.items():
        shutil.copyfile(source, FIRMWARE / name)
    for name, contents in [('fpga_fit.summary', fit), ('fpga_timing.summary', timing)]:
        (REPORTS / name).write_text(contents)

    previous = json.loads((FIRMWARE / 'v2_uart_midi_oscillator/manifest.json').read_text())
    manifest = {key: value for key, value in previous.items()
                if key not in ('validation', 'files', 'audio_outputs')}
    manifest.update({
        'project': 'DE10-Lite FPGA oscillators / Daisy Seed3 PCM bridge',
        'build_date': '2026-11-30',
        'daisy_initial_stack': hex(stack), 'daisy_reset_vector': hex(reset),
        'audio_outputs': {'generator': 'FPGA DDS', 'left': 'commanded frequency',
                          'right': 'min(2 * commanded frequency, 20000 Hz)',
                          'daisy': 'SAI2 inputs 2/3 to onboard DAC outputs 0/1; safety fade only'},
        'audio_stream': {'sample_rate_hz': 48000, 'bits': 24, 'slot_bits': 32,
                         'slots': 2, 'format': 'signed MSB-justified, no I2S bit delay',
                         'fs_high': 'left', 'clock_master': 'Daisy SAI2 B',
                         'pins': pins, 'mclk_required': False,
                         'return': 'Daisy ADC to FPGA; FPGA input reserved, not processed'},
        'validation': {
            'hardware_previous_uart_switch_link': 'User confirmed 2026-11-29',
            'hardware_audio_stream': 'Not tested on physical boards; no flashing performed',
            'hardware_midi_and_dfu_chord': 'Not tested on physical boards',
            'daisy': abi, 'fpga': fpga,
        },
        'files': {},
    })
    manifest['bootloader_handoff']['fpga_trigger'] = (
        'KEY0 + KEY1 held 3 s; existing KEY1 held 3 s with SW9 mute also retained')
    for path in sorted(FIRMWARE.rglob('*')):
        if path.is_file():
            manifest['files'][path.relative_to(FIRMWARE).as_posix()] = {
                'bytes': path.stat().st_size, 'sha256': digest(path)}
    (PROJECT / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')

    excluded = {'build', 'db', 'incremental_db', 'output_files', '__pycache__',
                'libDaisy', '.git'}
    included = []
    for path in sorted(PROJECT.rglob('*')):
        if not path.is_file():
            continue
        rel = path.relative_to(PROJECT)
        if any(part in excluded for part in rel.parts[:-1]):
            continue
        if rel.parts[0] in ('fpga', 'daisy'):
            if 'firmware' in rel.parts or path.suffix.lower() not in (
                    '.vhd', '.v', '.sv', '.qpf', '.qsf', '.sdc', '.ps1', '.py',
                    '.cpp', '.hpp', '.h', '.md', '.json', '.tcl'):
                if path.name not in ('Makefile', '.gitignore'):
                    continue
        included.append(path)
    archive = PROJECT.with_suffix('.zip')
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as package:
        for path in included:
            package.write(path, PROJECT.name + '/' + path.relative_to(PROJECT).as_posix())
    with zipfile.ZipFile(archive) as package:
        assert package.testzip() is None
        for name, info in manifest['files'].items():
            data = package.read(PROJECT.name + '/firmware/' + name)
            assert hashlib.sha256(data).hexdigest() == info['sha256']
    print(f'Packaged {len(included)} files: {archive} ({archive.stat().st_size:,} bytes)')
    print('Verified firmware hashes, vectors, flash size, assigned pins, fitted timing, and ZIP.')


if __name__ == '__main__':
    main()
