"""Pure OOC core preparation for the DE10-Lite to Daisy PCM bridge.

The editor supplies a frame-driven, unsigned16 audio core. The bundled HDL
provides startup/input synchronization, signed PCM conversion, SAI framing and
acknowledged UART control. No compiler, programmer or firmware is launched here.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

from circuitlab.exporters.clocked import frequency
from circuitlab.exporters.verilog import _signal_list
from circuitlab.tooling.fpga import DEVICE, FpgaError


TOP = "DaisyFmTop"
CORE = "DaisyFmCore"
CORE_PORTS = {"CLK": ("input", 1), "RESET": ("input", 1), "SAMPLE_TICK": ("input", 1),
              "FM_ON": ("input", 1), "SAMPLE": ("output", 16)}
PINS = {"MAX10_CLK1_50": "P11", "KEY0_N": "B8", "FM_ON": "C10", "MUTE": "F15",
        "UART_TX": "V10", "UART_RX": "W10", "AUDIO_BCLK": "W9", "AUDIO_FS": "V8",
        "AUDIO_TX": "W8", "LINK_LED": "B11", "FRAME_LED": "A11"}
PORTS = {name: "output" if name in {"UART_TX", "AUDIO_TX", "LINK_LED", "FRAME_LED"} else "input"
         for name in PINS}
WRAPPER_PATH = Path(__file__).resolve().parents[1] / "libraries/chips/audio/DaisyFmTop.v"


@dataclass(frozen=True)
class DaisyAudioInputs:
    hdl: str
    qsf: str
    sdc: str
    pins: dict[str, str]


def prepare_daisy_audio(modules, *, read_source=None):
    """Validate one flattened core and append the captured bridge wrapper."""
    if len(modules) != 1:
        raise FpgaError("Daisy audio requires one flattened core; use main { ... } for reusable chips.")
    name, ports, body, hdl = modules[0]
    if dict(ports) != {port: direction for port, (direction, _) in CORE_PORTS.items()}:
        raise FpgaError("Daisy audio needs CLK, RESET, SAMPLE_TICK and FM_ON inputs, plus SAMPLE[16] output.")
    widths = {}
    for statement in body:
        if match := re.fullmatch(r"(.+?)\s*=\s*(input|output)", statement, re.I):
            widths.update({pin: width or 1 for pin, width in _signal_list(match[1], 1).items()})
        if re.match(r"clock\b", statement):
            clock = re.fullmatch(r"clock\s*\(\s*CLK\s*,\s*([^()]+)\)\s*\{", statement)
            if not clock or frequency(clock[1], 1) != 50_000_000:
                raise FpgaError("Daisy audio clock blocks must use CLK at 50MHz; update phase only on SAMPLE_TICK.")
    if widths != {port: width for port, (_, width) in CORE_PORTS.items()}:
        raise FpgaError("Daisy audio control inputs must be one bit and SAMPLE must be exactly16 bits.")
    core, count = re.subn(rf"(?m)^module\s+{re.escape(name)}\s*\(", f"module {CORE} (", hdl)
    if count != 1 or len(re.findall(r"(?m)^module\s", hdl)) != 1:
        raise FpgaError("Daisy audio requires exactly one compiled core module.")
    wrapper = (read_source(WRAPPER_PATH) if read_source else WRAPPER_PATH.read_text(encoding="utf-8-sig"))
    if not re.search(rf"(?m)^module\s+{TOP}\s*\(", wrapper):
        raise FpgaError("The bundled Daisy audio wrapper is missing its physical top module.")
    qsf = [f'set_global_assignment -name FAMILY "MAX 10"',
           f"set_global_assignment -name DEVICE {DEVICE}", f"set_global_assignment -name TOP_LEVEL_ENTITY {TOP}",
           f"set_global_assignment -name VERILOG_FILE build/{TOP}.v",
           f"set_global_assignment -name SDC_FILE {TOP}.sdc",
           'set_global_assignment -name RESERVE_ALL_UNUSED_PINS "AS INPUT TRI-STATED"']
    for pin, package_pin in PINS.items():
        qsf.extend([f"set_location_assignment PIN_{package_pin} -to {pin}",
                    f'set_instance_assignment -name IO_STANDARD "3.3-V LVTTL" -to {pin}'])
        if PORTS[pin] == "output":
            qsf.append(f'set_instance_assignment -name CURRENT_STRENGTH_NEW "8MA" -to {pin}')
    sdc = ("create_clock -name MAX10_CLK1_50 -period 20.000 [get_ports {MAX10_CLK1_50}]\n"
           "derive_clock_uncertainty\n"
           "# Daisy SAI/UART external timing remains unqualified.\n")
    return DaisyAudioInputs(core + "\n\n" + wrapper, "\n".join(qsf) + "\n", sdc, dict(PINS))
