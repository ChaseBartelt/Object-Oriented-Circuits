"""Daisy project capture, interface validation and optional real HDL simulation."""
import hashlib
from importlib import resources
import json
import math
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from circuitlab.tooling import daisy_audio, fpga, max10_open as opened


ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples/advanced/FPGAOSC"
CORE = '''chip TinyAudioCore(CLK, RESET, SAMPLE_TICK, FM_ON, SAMPLE) {
    CLK, RESET, SAMPLE_TICK, FM_ON = input;
    SAMPLE[16] = output;
    SAMPLE = 32768;
}'''
EXPECTED_PINS = {"MAX10_CLK1_50": "P11", "KEY0_N": "B8", "FM_ON": "C10", "MUTE": "F15",
                 "UART_TX": "V10", "UART_RX": "W10", "AUDIO_BCLK": "W9", "AUDIO_FS": "V8",
                 "AUDIO_TX": "W8", "LINK_LED": "B11", "FRAME_LED": "A11"}


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class DaisyAudioTests(unittest.TestCase):
    def setUp(self):
        scratch = (ROOT / "work/daisy_audio_tests").resolve()
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="daisy audio ", dir=scratch)
        self.root = Path(self.temp.name).resolve()
        self.assertTrue(self.root.is_relative_to(scratch))
        self.addCleanup(self.temp.cleanup)

    def project(self, source=CORE, *, source_path=None):
        return opened.prepare_project(source, self.root / "builds", source_path=source_path, board_profile="daisy_audio")

    def example(self):
        directory = self.root / "editable example"
        directory.mkdir()
        for name in ("Daisy_FM.ckt", "SineWave.ckt", "Modulation.ckt", "FrequencyStep48k.ckt"):
            shutil.copyfile(EXAMPLES / name, directory / name)
        path = directory / "Daisy_FM.ckt"
        return path, path.read_text()

    def test_actual_example_compiles_with_exact_physical_ports_and_pins(self):
        path, source = self.example()
        project = self.project(source, source_path=path)
        self.assertEqual((project.top, project.board_profile), ("DaisyFmTop", "daisy_audio"))
        self.assertEqual(json.loads((project.directory / "pins.json").read_text()), EXPECTED_PINS)
        hdl = (project.directory / "build/DaisyFmTop.v").read_text()
        for module in ("DaisyFmCore", "DaisyFmTop", "DaisyFmPcm", "DaisyFmSerializer", "DaisyFmControl", "DaisyFmUart"):
            self.assertEqual(len(re.findall(rf"(?m)^module {module}\b", hdl)), 1)
        self.assertIn("module DaisyFmControl #(", hdl)
        self.assertIn("module DaisyFmUart #(", hdl)
        self.assertNotIn("module main (", hdl)
        self.assertIn(".SAMPLE_TICK(frame_tick)", hdl)
        self.assertIn("create_clock -name MAX10_CLK1_50 -period 20.000", (project.directory / "DaisyFmTop.sdc").read_text())
        record = json.loads((project.directory / "openmax10-project.json").read_text())
        self.assertTrue(record["requires_existing_Daisy_pcm_bridge"])
        self.assertFalse(record["programming_qualified"])
        self.assertFalse(record["timing_qualified"])
        self.assertFalse(record["hardware_verified"])
        guard = json.loads((project.directory / "source-guard.json").read_text())["files"]
        self.assertEqual(guard[str(daisy_audio.WRAPPER_PATH)], sha(daisy_audio.WRAPPER_PATH))
        for name in ("SineWave.ckt", "Modulation.ckt", "FrequencyStep48k.ckt"):
            self.assertEqual(guard[str(path.parent / name)], sha(path.parent / name))
        self.assertTrue(project.matches_source(source))

    def test_editor_buffer_is_compiled_and_stale_include_invalidates(self):
        path, disk_source = self.example()
        editor = disk_source.replace("CARRIER_HZ[16] = 440", "CARRIER_HZ[16] = 330")
        project = self.project(editor, source_path=path)
        hdl = (project.directory / "build/DaisyFmTop.v").read_text()
        self.assertIn("16'd330", hdl)
        self.assertEqual(path.read_text(), disk_source)
        self.assertEqual((project.directory / "source_snapshot.ckt").read_text(), editor)
        self.assertTrue(project.matches_source(editor))
        self.assertFalse(project.matches_source(disk_source))
        helper = path.parent / "FrequencyStep48k.ckt"
        helper.write_text(helper.read_text() + "\n// changed dependency\n")
        self.assertFalse(project.matches_source(editor))
        with self.assertRaises(opened.OpenMax10Error):
            opened.build_command(project, opened.OpenMax10Backend(self.root, Path(sys.executable)))

    def test_wrapper_and_generated_pins_are_guarded(self):
        wrapper = self.root / "bundled wrapper.v"
        wrapper.write_bytes(daisy_audio.WRAPPER_PATH.read_bytes())
        with patch.object(daisy_audio, "WRAPPER_PATH", wrapper):
            project = self.project()
        wrapper.write_text(wrapper.read_text() + "\n// changed wrapper\n")
        self.assertFalse(project.matches_source(CORE))
        project = self.project()
        pins = project.directory / "pins.json"
        data = json.loads(pins.read_text()); data["AUDIO_TX"] = "V10"
        pins.write_text(json.dumps(data))
        self.assertFalse(project.matches_source(CORE))

    def test_invalid_core_interface_and_clock_are_rejected(self):
        for source in (CORE.replace("CLK, RESET, SAMPLE_TICK, FM_ON", "CLK, RESET, SAMPLE_TICK, ENABLE"),
                       CORE.replace("SAMPLE[16]", "SAMPLE[15]").replace("32768", "0"),
                       CORE.replace("    CLK, RESET", "    CLK[2], RESET"),
                       CORE.replace("SAMPLE = 32768;", "state[16] = 0; clock(CLK, 25MHz) { state += 1; } SAMPLE = state;")):
            with self.subTest(source=source), self.assertRaises(fpga.FpgaError):
                self.project(source)
        with self.assertRaises(opened.OpenMax10Error):
            opened.prepare_project(CORE, self.root, board_profile="unknown")

    def test_default_board_io_and_generic_build_verification_remain_compatible(self):
        board = opened.prepare_project("chip HYBRID01(SW0, LEDR0) { SW0=input; LEDR0=output; LEDR0=SW0; }", self.root)
        self.assertEqual((board.top, board.board_profile), ("HYBRID01", "board_io"))
        project = self.project()
        command = opened.build_command(project, opened.OpenMax10Backend(self.root, Path(sys.executable)))
        self.assertEqual(command[command.index("--top") + 1], "DaisyFmTop")
        self.assertEqual(command[command.index("--clock-period") + 1], "MAX10_CLK1_50=20")
        self.assertIn(str(project.directory / "build/DaisyFmTop.v"), command)
        output = project.directory / "open_build"; output.mkdir()
        image = output / "fresh.svf"; image.write_text("research verification fixture\n")
        hdl = project.directory / "build/DaisyFmTop.v"
        report = {"status": "experimental_programming_file_generated", "device": fpga.DEVICE,
            "source": str(hdl), "source_sha256": sha(hdl), "input_format": "verilog", "top": project.top,
            "source_guard_sha256": project.guard_sha256, "quartus_invoked": False,
            "cached_design_used": False, "upload_ready": False, "programmable": False,
            "stages": {"assembly": {"programming_file": str(image), "programming_file_sha256": sha(image),
                "fresh_native_configuration_assembled": True, "compiled_image_overlay_used": False,
                "hardware_access_performed": False, "upload_ready": False,
                "programming_protocol": {"profile": opened.GUARDED_PROTOCOL,
                    "native_branch_static_control_flow_verified": True, "dsm_clear_instruction_present": False,
                    "icb_program_instruction_present": False, "flash_erase_or_program_instruction_present": False,
                    "requires_tdo_comparison_enforcement": True, "requires_abort_on_first_comparison_failure": True}}}}
        (output / "candidate_manifest.json").write_text(json.dumps(report))
        built = opened.verify_build(project)
        self.assertEqual(built.programming_file, image)
        self.assertFalse(built.upload_ready)
        self.assertFalse(built.hardware_verified)
        self.assertFalse(built.timing_verified)

    def test_bundled_wrapper_is_available_and_selected_by_package_data(self):
        asset = resources.files("circuitlab").joinpath("libraries/chips/audio/DaisyFmTop.v")
        self.assertIn("module DaisyFmTop(", asset.read_text())
        self.assertIn('"libraries/chips/audio/*.v"', (ROOT / "pyproject.toml").read_text())

    def test_generated_hdl_elaborates_and_frame_driven_sine_pcm_matches_math(self):
        compiler = os.environ.get("OOC_YOSYS") or shutil.which("yosys")
        if not compiler:
            self.skipTest("Set OOC_YOSYS to run the real generated-HDL simulation")
        tool_directory = Path(compiler).resolve().parent
        environment = os.environ.copy()
        environment["PATH"] = str(tool_directory) + os.pathsep + str(tool_directory.parent / "lib") + os.pathsep + environment.get("PATH", "")
        for name in ("TEMP", "TMP", "TMPDIR"):
            environment[name] = str(self.root)
        path, source = self.example()
        project = self.project(source, source_path=path)
        hdl = project.directory / "build/DaisyFmTop.v"

        def run(name, script):
            script_path = self.root / (name + ".ys")
            script_path.write_text(script)
            result = subprocess.run([compiler, "-Q", "-T", "-s", str(script_path)], cwd=self.root,
                                    capture_output=True, text=True, timeout=60, env=environment)
            self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-4000:])

        quoted_hdl = json.dumps(hdl.as_posix())
        run("physical_top", f"read_verilog {quoted_hdl}\nhierarchy -check -top DaisyFmTop\nproc\ncheck\n")
        values = []
        carrier_phase = modulator_phase = 0

        def sine(phase):
            bin_index = phase >> 24
            return 32768 + round(32767 * math.sin((bin_index + 0.5) * math.tau / 256))

        for frame in range(65):
            values.append(sine(carrier_phase))
            modulation = sine(modulator_phase)
            deviation = (abs(modulation - 32768) * (100 if frame >= 32 else 0)) >> 15
            hz = 440 + deviation if modulation >= 32768 else 440 - deviation
            carrier_phase = (carrier_phase + round(hz * 2**32 / 48000)) & 0xFFFFFFFF
            modulator_phase = (modulator_phase + round(110 * 2**32 / 48000)) & 0xFFFFFFFF
        cases = "\n".join(f"{frame}: expected=16'd{value};" for frame, value in enumerate(values))
        testbench = self.root / "frame_tick_tb.v"
        testbench.write_text('''module Test(input clk);
reg [15:0] cycle=0; reg [7:0] frame=0;
wire reset=cycle<8; wire tick=cycle[2:0]==0;
wire [15:0] sample; wire signed [23:0] pcm; reg [15:0] expected;
wire signed [17:0] error=$signed({1'b0,sample})-$signed({1'b0,expected});
wire signed [31:0] expected_pcm=($signed({1'b0,sample})-32'sd32768)*32'sd64;
DaisyFmCore core(.CLK(clk),.RESET(reset),.SAMPLE_TICK(tick),.FM_ON(frame>=32),.SAMPLE(sample));
DaisyFmPcm convert(.sample(sample),.pcm(pcm));
always @* case(frame)
''' + cases + '''
default: expected=0;
endcase
always @(posedge clk) begin
    cycle<=cycle+1'b1;
    if(reset) frame<=0; else if(tick) frame<=frame+1'b1;
    assert(error>=-1 && error<=1);
    assert($signed(pcm)==expected_pcm);
end
endmodule
''')
        quoted_tb = json.dumps(testbench.as_posix())
        run("core_frames", f"read_verilog -formal {quoted_hdl} {quoted_tb}\nhierarchy -check -top Test\nproc\nflatten\nopt\nmemory_map\nopt\nasync2sync\nchformal -lower\nsim -clock clk -n 512 -assert -q\n")


if __name__ == "__main__":
    unittest.main()
