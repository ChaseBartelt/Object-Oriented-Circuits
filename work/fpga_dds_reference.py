"""Independent, cycle-by-cycle reference for the Seed3 VHDL audio DDS.

This models audio_dds.vhd and audio_waveforms.vhd directly. It imports no OOC
compiler or simulator code. The sine words are read from the checked-in VHDL
ROM, rather than recomputed from floating-point sine values.

Public signed-register attributes are Python signed integers. ``state_words``
and the three-output dictionary returned by ``step`` expose unsigned bit words
for direct comparison with the OOC logic simulator.
"""

from pathlib import Path
import re
from typing import Sequence


DEFAULT_WAVEFORMS = (
    Path(__file__).resolve().parents[1]
    / "SynthProject/Seed3FpgaControl/fpga/rtl/audio_waveforms.vhd"
)
PHASE_SCALE = 0x15D867C3F
MASK24 = (1 << 24) - 1
MASK32 = (1 << 32) - 1


def _signed(value: int, width: int) -> int:
    """Interpret the low ``width`` bits as two's-complement signed."""
    word = int(value) & ((1 << width) - 1)
    return word - (1 << width) if word & (1 << (width - 1)) else word


def _resize_signed(value: int, source_width: int, width: int) -> int:
    """Match numeric_std.resize(signed): narrowing preserves the sign bit."""
    value = _signed(value, source_width)
    if width >= source_width:
        return value
    word = (value & ((1 << (width - 1)) - 1))
    if value < 0:
        word |= 1 << (width - 1)
    return _signed(word, width)


def load_sine_rom(path: str | Path = DEFAULT_WAVEFORMS) -> tuple[int, ...]:
    """Read all 1,024 exact signed 24-bit words from the original VHDL."""
    text = Path(path).read_text(encoding="utf-8")
    match = re.search(
        r"constant\s+SINE_ROM\s*:\s*sine_rom_t\s*:=\s*\((.*?)\);",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if match is None:
        raise ValueError("Could not locate the VHDL SINE_ROM initializer.")
    words = re.findall(r'x"([0-9A-Fa-f]{6})"', match.group(1))
    if len(words) != 1024:
        raise ValueError(f"Expected 1,024 sine ROM words, found {len(words)}.")
    return tuple(_signed(int(word, 16), 24) for word in words)


def phase_step(hz: int) -> int:
    """VHDL unsigned-16 input, 20..20,000 Hz clamp, and rounded Q32 step."""
    bounded = min(20000, max(20, int(hz) & 0xFFFF))
    product = bounded * PHASE_SCALE + 32768
    return (product >> 16) & MASK32


def waveform_sample(
    phase: int, shape: int, rom: Sequence[int] | None = None
) -> int:
    """Return the signed 24-bit sample produced by the original VHDL function."""
    phase = int(phase) & MASK32
    shape = int(shape) & 3
    if shape == 0:
        if rom is None:
            rom = load_sine_rom()
        return _signed(rom[phase >> 22], 24)
    if shape == 1:
        ramp = (phase >> 7) & ((1 << 23) - 1)
        quadrant = phase >> 30
        if quadrant == 0:
            value = ramp
        elif quadrant == 1:
            value = 8388607 - ramp
        elif quadrant == 2:
            value = -ramp
        else:
            value = ramp - 8388608
        return _resize_signed(value, 25, 24)
    if shape == 2:
        return _signed(phase >> 8, 24)
    return 8388607 if not phase & (1 << 31) else -8388608


def slew_step(current: int, target: int) -> int:
    """Signed 34-bit difference; arithmetic shift rounds toward negative infinity."""
    current &= MASK32
    target &= MASK32
    difference = target - current
    if abs(difference) < 1024:
        return target
    return (current + (difference >> 10)) & MASK32


class DDSReference:
    """One ``step`` is one rising master-clock edge, not one audio frame.

    ``frame_tick`` controls audio phase/envelope updates. The next three edges
    perform waveform lookup, multiplication, and output respectively. As in the
    VHDL, samples_valid stays high after the first completed sample until reset.
    """

    REGISTER_WIDTHS = {
        "phase_left": 32,
        "phase_right": 32,
        "step_left": 32,
        "step_right": 32,
        "target_left": 32,
        "target_right": 32,
        "frequency_seen": 16,
        "gain": 32,
        "raw_left": 24,
        "raw_right": 24,
        "gain_latched": 25,
        "product_left": 49,
        "product_right": 49,
        "shape_latched": 2,
        "stage": 2,
        "left_sample": 24,
        "right_sample": 24,
        "samples_valid": 1,
    }

    def __init__(self, rom_path: str | Path = DEFAULT_WAVEFORMS):
        self.rom = load_sine_rom(rom_path)
        for name in self.REGISTER_WIDTHS:
            setattr(self, name, 0)
        self.target_left = phase_step(110)
        self.target_right = phase_step(220)
        self.frequency_seen = 0xFFFF

    def state_words(self) -> dict[str, int]:
        """All VHDL registers encoded as unsigned fixed-width bit words."""
        return {
            name: int(getattr(self, name)) & ((1 << width) - 1)
            for name, width in self.REGISTER_WIDTHS.items()
        }

    def step(
        self,
        reset: int = 0,
        frame_tick: int = 0,
        enabled: int = 1,
        gate: int = 1,
        frequency: int = 440,
        shape: int = 0,
        level: int = 500,
    ) -> dict[str, int]:
        """Apply one VHDL clock edge and return the encoded output ports."""
        reset, frame_tick = int(reset) & 1, int(frame_tick) & 1
        enabled, gate = int(enabled) & 1, int(gate) & 1
        frequency, shape, level = (
            int(frequency) & 0xFFFF,
            int(shape) & 3,
            int(level) & 0x3FF,
        )
        old = {name: getattr(self, name) for name in self.REGISTER_WIDTHS}
        new = old.copy()

        # These signal assignments precede the reset conditional in the VHDL.
        if frequency != old["frequency_seen"]:
            new["target_left"] = phase_step(frequency)
            right_hz = min(20000, frequency << 1)
            new["target_right"] = phase_step(right_hz)
            new["frequency_seen"] = frequency

        if reset:
            new["phase_left"] = new["phase_right"] = 0
            new["step_left"] = old["target_left"]
            new["step_right"] = old["target_right"]
            new["gain"] = 0
            new["stage"] = new["samples_valid"] = 0
            new["left_sample"] = new["right_sample"] = 0
            # raw/product/latches/targets otherwise retain their prior values.
        else:
            if not enabled:
                new["gain"] = 0
                new["left_sample"] = new["right_sample"] = 0

            if frame_tick:
                new["phase_left"] = (old["phase_left"] + old["step_left"]) & MASK32
                new["phase_right"] = (old["phase_right"] + old["step_right"]) & MASK32
                new["step_left"] = slew_step(old["step_left"], old["target_left"])
                new["step_right"] = slew_step(old["step_right"], old["target_right"])
                bounded_level = min(500, level)
                target_gain = 0
                if gate and enabled:
                    if bounded_level == 250:
                        target_gain = 4194304
                    elif bounded_level == 500:
                        target_gain = 8388608
                    else:
                        target_gain = bounded_level * 16777
                difference = _signed(target_gain - old["gain"], 32)
                change = difference if abs(difference) < 4096 else (
                    (difference >> 12) - (difference >> 15)
                )
                if enabled:
                    new["gain"] = _signed(old["gain"] + change, 32)
                # Signal assignments read pre-edge gain, not the updated gain.
                new["gain_latched"] = _resize_signed(old["gain"], 32, 25)
                new["shape_latched"] = shape
                new["stage"] = 1
            elif old["stage"] == 1:
                new["raw_left"] = waveform_sample(
                    old["phase_left"], old["shape_latched"], self.rom
                )
                new["raw_right"] = waveform_sample(
                    old["phase_right"], old["shape_latched"], self.rom
                )
                new["stage"] = 2
            elif old["stage"] == 2:
                new["product_left"] = _signed(old["raw_left"] * old["gain_latched"], 49)
                new["product_right"] = _signed(old["raw_right"] * old["gain_latched"], 49)
                new["stage"] = 3
            elif old["stage"] == 3:
                if enabled:
                    new["left_sample"] = _signed(old["product_left"] >> 24, 24)
                    new["right_sample"] = _signed(old["product_right"] >> 24, 24)
                new["samples_valid"] = 1
                new["stage"] = 0

        for name, value in new.items():
            setattr(self, name, value)
        return {
            "left_sample": self.left_sample & MASK24,
            "right_sample": self.right_sample & MASK24,
            "samples_valid": self.samples_valid,
        }
