"""Open backend preparation and research-file checks, without FPGA tools."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from circuitlab.tooling import fpga
from circuitlab.tooling import max10_open as opened


SOURCE = '''chip HYBRID01(MAX10_CLK1_50, SW0, SW1, LEDR0) {
    MAX10_CLK1_50, SW0, SW1 = input;
    LEDR0 = output;
    state;
    clock(MAX10_CLK1_50, 50MHz) { state = SW0 ^ SW1; }
    LEDR0 = state;
}'''
CLOCKLESS = 'chip HYBRID01(SW0, LEDR0) { SW0=input; LEDR0=output; LEDR0=SW0; }'


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class OpenMax10Test(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[2] / "work/open_max10_tests"
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="open max10 test ", dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.assertTrue(self.root.is_relative_to(scratch.resolve()))

    def project(self, source=SOURCE):
        path = self.root / "source file.ckt"
        path.write_text(source)
        return opened.prepare_project(source, self.root / "builds", source_path=path)

    def backend(self):
        root = self.root / "backend folder"
        names = (".venv/Scripts/python.exe", "max10_open/__main__.py", "max10_open/__init__.py",
            "artifacts/device_architecture_10m50/architecture_manifest.json",
            "artifacts/routing_graph_10m50.sqlite", "artifacts/routing_switches_10m50.sqlite",
            "artifacts/terminal_muxes_10m50.sqlite", "artifacts/native_features_10m50_bound.sqlite",
            "artifacts/svf_model_10m50_native_attributes/model.json")
        for name in names:
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        return opened.discover_backend(root)

    def built(self, project):
        output = project.directory / "open_build"
        output.mkdir()
        image = output / "FreshResearch.svf"
        image.write_text("generated research SVF fixture\n")
        hdl = project.directory / f"build/{project.top}.v"
        report = {"status": "experimental_programming_file_generated", "device": fpga.DEVICE,
            "source": str(hdl), "source_sha256": sha(hdl), "input_format": "verilog", "top": project.top,
            "source_guard_sha256": project.guard_sha256, "quartus_invoked": False,
            "cached_design_used": False, "upload_ready": False, "programmable": False,
            "stages": {"assembly": {"programming_file": str(image), "programming_file_sha256": sha(image),
                "fresh_native_configuration_assembled": True, "compiled_image_overlay_used": False,
                "hardware_access_performed": False, "upload_ready": False,
                "programming_protocol": {"profile": opened.GUARDED_PROTOCOL,
                    "native_branch_static_control_flow_verified": True,
                    "dsm_clear_instruction_present": False, "icb_program_instruction_present": False,
                    "flash_erase_or_program_instruction_present": False,
                    "requires_tdo_comparison_enforcement": True,
                    "requires_abort_on_first_comparison_failure": True}}}}
        (output / "candidate_manifest.json").write_text(json.dumps(report))
        return image, report

    def test_conditioned_hdl_board_constraints_and_pins_match_existing_compiler(self):
        project = self.project()
        hdl, qsf, sdc = fpga.compile_de10_lite(SOURCE)
        self.assertEqual((project.directory / "build/HYBRID01.v").read_text(), hdl)
        self.assertEqual((project.directory / "HYBRID01.qsf").read_text(), qsf)
        self.assertEqual((project.directory / "HYBRID01.sdc").read_text(), sdc)
        self.assertIn("ooc_sw0_meta", hdl)
        self.assertIn("ooc_sw1_sync", hdl)
        self.assertEqual(json.loads((project.directory / "pins.json").read_text()),
                         {"MAX10_CLK1_50": "P11", "SW0": "C10", "SW1": "C11", "LEDR0": "A8"})
        self.assertTrue(project.matches_source(SOURCE))
        self.assertFalse(project.matches_source(SOURCE + "# changed\n"))
        self.assertNotEqual(project.directory, self.project().directory)

    def test_clockless_logic_remains_clockless_and_four_ma_audio_rejects(self):
        project = self.project(CLOCKLESS)
        self.assertNotIn("always", (project.directory / "build/HYBRID01.v").read_text())
        self.assertNotIn("create_clock", (project.directory / "HYBRID01.sdc").read_text())
        audio = CLOCKLESS.replace("LEDR0", "AUDIO_OUT")
        with self.assertRaisesRegex(opened.OpenMax10Error, "4mA"):
            self.project(audio)

    def test_relative_include_is_snapshotted_and_changes_invalidate_current_project(self):
        child = self.root / "logic.ckt"
        child.write_text(CLOCKLESS)
        source = 'include("logic.ckt");\n'
        main = self.root / "main.ckt"
        main.write_text(source)
        project = opened.prepare_project(source, self.root / "builds", source_path=main)
        self.assertTrue(project.matches_source(source))
        guard = json.loads((project.directory / "source-guard.json").read_text())
        self.assertEqual(guard["files"][str(child)], sha(child))
        child.write_text(CLOCKLESS.replace("LEDR0=SW0", "LEDR0=!SW0"))
        self.assertFalse(project.matches_source(source))
        with self.assertRaisesRegex(opened.OpenMax10Error, "include"):
            opened.build_command(project, self.backend())

    def test_discovery_is_explicit_and_never_selects_quartus(self):
        backend = self.backend()
        with patch.dict(os.environ, {"OOC_MAX10_BACKEND": str(backend.directory)}):
            self.assertEqual(opened.discover_backend(), backend)
        with patch.dict(os.environ, {"OOC_MAX10_BACKEND": ""}), self.assertRaises(opened.OpenMax10Error):
            opened.discover_backend()
        with self.assertRaises(opened.OpenMax10Error):
            opened.discover_backend(self.root / "missing")

    def test_build_argv_uses_only_open_stages_and_preserves_project_cwd(self):
        project, backend = self.project(), self.backend()
        command = opened.build_command(project, backend)
        self.assertNotIn("quartus", " ".join(command).lower())
        for option in ("--emit-svf", "--input-format", "--top", "--source-guard", "--pins", "--include-io"):
            self.assertIn(option, command)
        self.assertEqual(command[command.index("--input-format") + 1], "verilog")
        self.assertEqual(command[command.index("--clock-period") + 1], "MAX10_CLK1_50=20")
        # A fake package proves the fixed bootstrap works from the project
        # directory with spaced paths. It never invokes real synthesis/hardware.
        received = project.directory / "received.json"
        (backend.directory / "max10_open/__main__.py").write_text(
            "import json\nfrom pathlib import Path\ndef main(args):\n"
            f"    Path({str(received)!r}).write_text(json.dumps(args))\n    return 0\n")
        runnable = opened.OpenMax10Backend(backend.directory, Path(sys.executable))
        result = subprocess.run(opened.build_command(project, runnable), cwd=project.directory,
                                capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(received.read_text()), command[4:])

    def test_verified_research_file_never_grants_programming_and_is_pinned(self):
        project = self.project()
        image, _ = self.built(project)
        result = opened.verify_build(project)
        self.assertEqual(result.programming_file, image)
        self.assertFalse(result.upload_ready)
        self.assertFalse(result.timing_verified)
        self.assertFalse(result.hardware_verified)
        self.assertEqual(opened.verify_build(project).programming_file, image)
        with patch("subprocess.run", side_effect=AssertionError("No programmer may run")), \
             self.assertRaisesRegex(opened.OpenMax10Error, "unavailable"):
            opened.program_command(project, source=SOURCE)
        image.write_text("changed image")
        with self.assertRaises(opened.OpenMax10Error):
            opened.verify_build(project)

    def test_stale_guard_includes_inputs_and_forged_readiness_are_rejected(self):
        project = self.project()
        _, report = self.built(project)
        for field, value in (("upload_ready", True), ("quartus_invoked", True), ("source_guard_sha256", "stale")):
            report_path = project.directory / "open_build/candidate_manifest.json"
            altered = {**report, field: value}
            report_path.write_text(json.dumps(altered))
            with self.subTest(field=field), self.assertRaises(opened.OpenMax10Error):
                opened.verify_build(project)
        (project.directory / "build/HYBRID01.v").write_text("stale replacement")
        self.assertFalse(project.matches_source(SOURCE))
        with self.assertRaises(opened.OpenMax10Error):
            opened.verify_build(project)

    def test_legacy_or_unchecked_protocol_never_counts_as_a_generated_build(self):
        project = self.project()
        _, report = self.built(project)
        assembly = report["stages"]["assembly"]
        original = dict(assembly["programming_protocol"])
        for key, value in (("profile", "legacy"), ("dsm_clear_instruction_present", True),
                           ("icb_program_instruction_present", True),
                           ("requires_abort_on_first_comparison_failure", False)):
            assembly["programming_protocol"] = {**original, key: value}
            (project.directory / "open_build/candidate_manifest.json").write_text(json.dumps(report))
            with self.subTest(key=key), self.assertRaisesRegex(opened.OpenMax10Error, "guarded"):
                opened.verify_build(project)

    def test_explicit_board_check_cannot_accept_a_configuration_write_report(self):
        command = opened.board_check_command(self.backend(), self.root / "read-only")
        self.assertIn("check-board", command)
        self.assertNotIn("build-candidate", command)
        self.assertNotIn("--force", command)
        directory = self.root / "read-only"
        directory.mkdir()
        report = {"status": "read_only_preflight_passed", "read_only": True,
                  "configuration_write": False, "upload_ready": False}
        path = directory / "board_check_manifest.json"
        path.write_text(json.dumps(report))
        self.assertFalse(opened.verify_board_check(directory)["upload_ready"])
        for key, value in (("read_only", False), ("configuration_write", True), ("upload_ready", True)):
            path.write_text(json.dumps({**report, key: value}))
            with self.subTest(key=key), self.assertRaises(opened.OpenMax10Error):
                opened.verify_board_check(directory)

    def test_user_chip_name_is_preserved_through_project_build_and_verification(self):
        source=SOURCE.replace("HYBRID01","MyOscillator")
        project=self.project(source)
        self.assertEqual(project.top,"MyOscillator")
        self.assertIn("module MyOscillator",(project.directory/"build/MyOscillator.v").read_text())
        self.assertTrue((project.directory/"MyOscillator.sdc").exists())
        command=opened.build_command(project,self.backend())
        self.assertEqual(command[command.index("--top")+1],"MyOscillator")
        image,_=self.built(project)
        self.assertEqual(opened.verify_build(project).programming_file,image)


if __name__ == "__main__":
    unittest.main()
