"""Reference encoder/decoder for the version-1 FPGA/Seed3 UART link."""
import json
from pathlib import Path


def crc8(data):
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ (0x07 if crc & 0x80 else 0)) & 0xFF
    return crc


def encode(sequence, opcode, value, version=1):
    if not all(0 <= x <= 255 for x in (sequence, opcode, version)):
        raise ValueError('Header fields must be bytes')
    if not 0 <= value <= 0xFFFFFFFF:
        raise ValueError('Value must be an unsigned 32-bit integer')
    body = bytes((version, sequence, opcode)) + value.to_bytes(4, 'little')
    return b'\xA5\x5A' + body + bytes((crc8(body),))


def decode(packet):
    if len(packet) != 10 or packet[:2] != b'\xA5\x5A':
        raise ValueError('Invalid frame length or sync')
    if crc8(packet[2:9]) != packet[9]:
        raise ValueError('CRC mismatch')
    return {
        'version': packet[2], 'sequence': packet[3], 'opcode': packet[4],
        'value': int.from_bytes(packet[5:9], 'little'),
    }


def vectors():
    cases = [('frequency_110', 0, 1, 110), ('waveform_sine', 1, 2, 0),
             ('amplitude_25_percent', 2, 3, 250), ('gate_on', 3, 4, 1),
             ('gate_off_sequence_wrap', 255, 4, 0),
             ('frequency_20000', 254, 1, 20000),
             ('amplitude_50_percent', 128, 3, 500),
             ('enter_bootloader_BOOT', 0, 5, int.from_bytes(b'BOOT', 'little'))]
    return [{'name': name, 'sequence': sequence, 'opcode': opcode, 'value': value,
             'command_hex': encode(sequence, opcode, value).hex(' '),
             'ack_hex': encode(sequence, opcode | 0x80, value).hex(' ')}
            for name, sequence, opcode, value in cases]


if __name__ == '__main__':
    # CRC-8/ATM check value published for the standard ASCII test string.
    assert crc8(b'123456789') == 0xF4
    for vector in vectors():
        packet = bytes.fromhex(vector['command_hex'])
        fields = decode(packet)
        assert fields['sequence'] == vector['sequence']
        assert fields['opcode'] == vector['opcode']
        assert fields['value'] == vector['value']
        for bit in range(80):
            corrupted = bytearray(packet)
            corrupted[bit // 8] ^= 1 << (bit % 8)
            try:
                decode(corrupted)
            except ValueError:
                pass
            else:
                raise AssertionError('Single-bit corruption was not rejected')
    output = Path(__file__).parents[1] / 'tests/protocol_vectors.json'
    output.parent.mkdir(exist_ok=True)
    output.write_text(json.dumps(vectors(), indent=2) + '\n')
    print(f'CRC reference and all single-bit corruption checks passed; wrote {output}')
