"""The open build UI must never dispatch vendor tools or grant upload eligibility."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QProcess, QSettings
from PySide6.QtWidgets import QApplication

from circuitlab.tooling import max10_open
from circuitlab.viewer.fpga import FpgaDialog
from tests.viewer.test_fpga_viewer import FakeProcess


class OpenMax10ViewerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        source = "chip HYBRID01(SW0, LEDR0) { SW0=input; LEDR0=output; LEDR0=SW0; }"
        self.document = [self.root / "switch.ckt", source]
        self.document[0].write_text(source)
        self.patches = [
            patch("circuitlab.viewer.fpga.QProcess", FakeProcess),
            patch("circuitlab.viewer.fpga.QSettings", side_effect=lambda *_: QSettings(
                str(self.root / "settings.ini"), QSettings.Format.IniFormat)),
            patch("circuitlab.tooling.fpga.discover_quartus", side_effect=AssertionError("Vendor discovery")),
            patch("circuitlab.tooling.fpga.prepare_project", side_effect=AssertionError("Vendor project")),
            patch("circuitlab.tooling.fpga.verify_build", side_effect=AssertionError("Vendor verification")),
            patch("circuitlab.tooling.fpga_performance.report_command", side_effect=AssertionError("Vendor timing")),
        ]
        for item in self.patches:
            item.start()
        self.dialog = FpgaDialog(None, lambda: tuple(self.document), build_dir=self.root / "builds")
        self.dialog._tools = Mock(return_value=max10_open.OpenMax10Backend(self.root / "backend", self.root / "python.exe"))

    def tearDown(self):
        self.dialog.operation = None
        self.dialog.close()
        self.dialog.deleteLater()
        self.app.processEvents()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def test_default_build_dispatches_only_external_open_backend(self):
        self.assertTrue(self.dialog.open_backend)
        self.dialog.build()
        executable, arguments = self.dialog.process.started[-1]
        self.assertEqual(executable, str(self.root / "python.exe"))
        self.assertIn("build-candidate", arguments)
        self.assertIn("--source-guard", arguments)
        self.assertIn("--emit-svf", arguments)
        self.assertFalse(self.dialog.backend.isEnabled())
        self.assertFalse(self.dialog.program_button.isEnabled())
        self.assertFalse(self.dialog.refresh_button.isEnabled())
        self.dialog.process.complete(code=1)
        self.assertIn("Open MAX10 build failed", self.dialog.status.text())

    def test_generated_file_never_starts_timing_or_programmer(self):
        self.dialog.build()
        image = self.root / "generated.svf"
        result = SimpleNamespace(programming_file=image, upload_ready=False)
        with patch("circuitlab.tooling.max10_open.verify_build", return_value=result):
            self.dialog.process.complete("generated\n")
        self.assertFalse(self.dialog.busy)
        self.assertEqual(self.dialog._build_image, image)
        self.assertFalse(self.dialog.ready)
        self.dialog.cables.addItem("USB-Blaster")
        self.dialog.program()
        self.assertEqual(len(self.dialog.process.started), 1)
        self.assertFalse(self.dialog.program_button.isEnabled())
        self.assertIn("Experimental programming file generated", self.dialog.status.text())
        self.assertIs(self.dialog.report_tabs.currentWidget(), self.dialog.log)
        self.document[1] += "\n// newer source\n"
        self.dialog.refresh_source()
        self.assertIsNone(self.dialog._build_image)
        self.assertIn("OOC changed", self.dialog.status.text())

    def test_stale_editor_or_failed_verification_does_not_accept_generated_file(self):
        self.dialog.build()
        self.document[1] += "\n// edited during build\n"
        with patch("circuitlab.tooling.max10_open.verify_build", return_value=SimpleNamespace(programming_file=self.root / "old.svf")):
            self.dialog.process.complete()
        self.assertIsNone(self.dialog._build_image)
        self.assertIn("OOC changed", self.dialog.status.text())
        self.dialog.build()
        with patch("circuitlab.tooling.max10_open.verify_build", side_effect=max10_open.OpenMax10Error("SVF hash changed")):
            self.dialog.process.complete()
        self.assertIsNone(self.dialog._build_image)
        self.assertIn("SVF hash changed", self.dialog.status.text())

    def test_backend_switch_discards_artifacts_and_keeps_separate_tool_paths(self):
        self.dialog.tool_path.setText(str(self.root / "open-backend"))
        self.dialog.project = object()
        self.dialog.ready = True
        self.dialog._build_image = self.root / "old.svf"
        self.dialog.backend.setCurrentIndex(self.dialog.backend.findData("quartus"))
        self.assertIsNone(self.dialog.project)
        self.assertFalse(self.dialog.ready)
        self.assertIsNone(self.dialog._build_image)
        self.assertEqual(self.dialog.tool_path.text(), "")
        self.dialog.tool_path.setText(str(self.root / "vendor-bin"))
        self.dialog.backend.setCurrentIndex(self.dialog.backend.findData("open"))
        self.assertEqual(self.dialog.tool_path.text(), str(self.root / "open-backend"))
        self.assertTrue(self.dialog.refresh_button.isEnabled())
        self.assertEqual(self.dialog.refresh_button.text(), "Check board")

    def test_daisy_target_builds_editor_core_and_profile_change_discards_file(self):
        self.document[1] = '''chip Audio(CLK, RESET, SAMPLE_TICK, FM_ON, SAMPLE) {
            CLK, RESET, SAMPLE_TICK, FM_ON=input; SAMPLE[16]=output; SAMPLE=32768;
        }'''
        self.dialog.profile.setCurrentIndex(self.dialog.profile.findData("daisy_audio"))
        self.dialog.build()
        self.assertEqual(self.dialog.project.top, "DaisyFmTop")
        self.assertEqual(self.dialog.project.board_profile, "daisy_audio")
        self.assertFalse(self.dialog.profile.isEnabled())
        command, arguments = self.dialog.process.started[-1]
        self.assertEqual(arguments[arguments.index("--top") + 1], "DaisyFmTop")
        hdl = (self.dialog.project.directory / "build/DaisyFmTop.v").read_text()
        self.assertIn("module DaisyFmCore", hdl)
        self.assertIn("module DaisyFmTop", hdl)
        with patch("circuitlab.tooling.max10_open.verify_build", return_value=SimpleNamespace(programming_file=self.root / "audio.svf")):
            self.dialog.process.complete()
        self.assertIsNotNone(self.dialog._build_image)
        self.dialog.profile.setCurrentIndex(self.dialog.profile.findData("board_io"))
        self.assertIsNone(self.dialog._build_image)
        self.assertIsNone(self.dialog.project)
        self.assertFalse(self.dialog.ready)

    def test_wrong_core_interface_does_not_launch_backend(self):
        self.dialog.profile.setCurrentIndex(self.dialog.profile.findData("daisy_audio"))
        self.dialog.build()
        self.assertEqual(self.dialog.process.started, [])
        self.assertIn("Daisy audio", self.dialog.status.text())

    def test_window_has_no_forced_project_name_and_build_preserves_user_name(self):
        for text in (self.dialog.windowTitle(),self.dialog.status.text(),self.dialog.description.text(),
                     *(self.dialog.profile.itemText(i) for i in range(self.dialog.profile.count()))):
            self.assertNotIn("hybrid01",text.lower())
        self.document[1]="chip MyOscillator(SW0, LEDR0) { SW0=input; LEDR0=output; LEDR0=SW0; }"
        self.dialog.build()
        self.assertEqual(self.dialog.project.top,"MyOscillator")
        command=self.dialog.process.started[-1][1]
        self.assertEqual(command[command.index("--top")+1],"MyOscillator")
        self.assertTrue((self.dialog.project.directory/"build/MyOscillator.v").exists())
        self.dialog.process.complete(code=1)

    def test_board_check_is_explicit_read_only_and_never_enables_upload(self):
        self.assertEqual(self.dialog.process.started, [])
        self.dialog.refresh_button.click()
        self.assertEqual(self.dialog.operation, "board_check")
        self.assertIn("check-board", self.dialog.process.started[-1][1])
        self.assertNotIn("build-candidate", self.dialog.process.started[-1][1])
        with patch("circuitlab.tooling.max10_open.verify_board_check", return_value={"read_only": True}):
            self.dialog.process.complete()
        self.assertFalse(self.dialog.ready)
        self.assertFalse(self.dialog.program_button.isEnabled())
        self.assertIn("no design was programmed", self.dialog.status.text())
        self.dialog.refresh_button.click()
        self.dialog.process.complete(code=1)
        self.assertFalse(self.dialog.ready)
        self.assertIn("board check failed", self.dialog.status.text())


if __name__ == "__main__":
    unittest.main()
