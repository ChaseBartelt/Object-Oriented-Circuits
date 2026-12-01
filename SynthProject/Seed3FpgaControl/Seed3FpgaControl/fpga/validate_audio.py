"""Record a completed audio FPGA build; fail on stale/unsafe timing or tests."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUTPUT = HERE / "output_files"
PROJECT = HERE.parent
BENCHES = [
    "tb_seed3_controller", "tb_uart_and_inputs", "tb_seed3_startup",
    "tb_midi_input", "tb_midi_controller", "tb_midi_top",
    "tb_bootloader_controller", "tb_bootloader_top", "tb_bootloader_chord",
    "tb_audio_serializer", "tb_audio_dds", "tb_audio_path",
]


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def numbers(pattern: str, text: str) -> list[float]:
    return [float(value) for value in re.findall(pattern, text)]


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    log = read(HERE / "build/simulation.log")
    if log.count("PASS:") != len(BENCHES) or "assertion failure" in log or "ghdl:error" in log:
        raise SystemExit("A complete clean 12-bench simulation pass is required.")
    flow = read(HERE / "build/quartus.log")
    if "Full Compilation was successful. 0 errors" not in flow:
        raise SystemExit("A successful full Quartus compile is required.")
    sta = read(OUTPUT / "Seed3FpgaControl.sta.summary")
    slacks = numbers(r"Slack\s*:\s*(-?[\d.]+)", sta)
    if not slacks or min(slacks) < 0:
        raise SystemExit("Internal setup/hold/recovery/removal/pulse-width timing failed.")
    ingress = read(OUTPUT / "audio_input_paths.rpt")
    egress = read(OUTPUT / "audio_tx_path.rpt")
    hold = read(OUTPUT / "audio_tx_hold.rpt")
    for report in (ingress, egress, hold):
        if "(0 violated)" not in report:
            raise SystemExit("An explicit audio input/output timing path is missing or violated.")
    ingress_delays = numbers(r"; Data Delay\s*;\s*([\d.]+)\s*;", ingress)
    egress_arrival = numbers(r"; Data Arrival Time\s*;\s*([\d.]+)\s*;", egress)
    if len(ingress_delays) != 4 or not egress_arrival:
        raise SystemExit("Incomplete audio pad timing reports.")
    if max(ingress_delays) > 8 or max(egress_arrival) > 20:
        raise SystemExit("Physical audio ingress/egress exceeds its external timing budget.")
    for port in ("AUDIO_BCLK", "AUDIO_FS", "AUDIO_RX", "AUDIO_MCLK"):
        if f"; {port}" not in ingress and not re.search(rf";\s*{port}\s*;", ingress):
            raise SystemExit(f"Missing {port} physical timing path.")
    fit = read(OUTPUT / "Seed3FpgaControl.fit.summary")
    pins = read(OUTPUT / "Seed3FpgaControl.pin")
    expected_pins = {"AUDIO_BCLK": "W9", "AUDIO_FS": "V8", "AUDIO_TX": "W8", "AUDIO_RX": "V7", "AUDIO_MCLK": "W7"}
    for name, pin in expected_pins.items():
        if not re.search(rf"^{name}\s*:\s*{pin}\s*:", pins, re.M):
            raise SystemExit(f"Fitted pin {name} does not match {pin}.")
    files = {name: OUTPUT / name for name in ("Seed3FpgaControl.sof", "Seed3FpgaControl.pof")}
    if any(not path.is_file() or path.stat().st_size < 100000 for path in files.values()):
        raise SystemExit("Both actual SOF and POF programming images are required.")
    rtl_files = sorted((HERE / "rtl").glob("*.vhd"))
    if min(path.stat().st_mtime for path in files.values()) < max(path.stat().st_mtime for path in rtl_files):
        raise SystemExit("Programming images predate current RTL.")
    setup = numbers(r"Model Setup 'clock_50'\s+Slack\s*:\s*(-?[\d.]+)", sta)
    hold_slack = numbers(r"Model Hold 'clock_50'\s+Slack\s*:\s*(-?[\d.]+)", sta)
    def resource(label: str) -> int:
        found = re.search(re.escape(label) + r"\s*:\s*([\d,]+)", fit)
        if found is None:
            raise SystemExit(f"Missing fitted resource: {label}")
        return int(found.group(1).replace(",", ""))
    result = {
        "verified_utc": datetime.now(timezone.utc).isoformat(),
        "hardware_tested": False,
        "device": "10M50DAF484C7G",
        "clock_hz": 50000000,
        "SHA256": {name: sha(path) for name, path in files.items()},
        "bytes": {name: path.stat().st_size for name, path in files.items()},
        "rtl_SHA256": {str(path.relative_to(HERE)): sha(path) for path in rtl_files},
        "testbenches": BENCHES,
        "tests_passed": len(BENCHES),
        "framing_cases": 120,
        "features": ["FPGA_DDS", "24bit_MSB_justified_stereo", "MIDI", "UART_ACK_CRC", "KEY0_KEY1_hold_DFU", "KEY1_muted_hold_DFU", "debounced_chord_release"],
        "timing_ns": {
            "worst_setup_slack": min(setup), "worst_hold_slack": min(hold_slack),
            "actual_max_input_pad_data_delay": max(ingress_delays),
            "actual_tx_clock_and_data_arrival": max(egress_arrival),
            "input_pad_reserve": 8, "synchronizer_event_max": 80,
            "output_pad_reserve": 20, "board_wire_skew_reserve": 20, "receiver_setup_reserve": 20,
            "nominal_half_cycle": 1e9 / (3072000 * 2),
            "max_3200kHz_half_cycle": 156.25,
            "conservative_margin_3200kHz": 156.25 - 8 - 80 - 20 - 20 - 20,
            "fs_lag_bound": 30,
            "scope": "Measured pad paths plus bounded event-latency/wiring budget; not a synchronous BCLK-to-50MHz STA relationship or hardware measurement.",
        },
        "assigned_pins": expected_pins,
        "resources": {"logic_elements": resource("Total logic elements"), "registers": resource("Total registers"), "multiplier_9bit_elements": resource("Embedded Multiplier 9-bit elements")},
        "quartus_warnings": re.findall(r"^.*Warning \(\d+\):.*$", flow, re.M),
        "daisy_validation": "validation/daisy_bridge.json",
    }
    destination = PROJECT / "validation/fpga_audio.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"Validated {len(BENCHES)} benches, fitted pad timing and SOF/POF: {destination}")


if __name__ == "__main__":
    main()
