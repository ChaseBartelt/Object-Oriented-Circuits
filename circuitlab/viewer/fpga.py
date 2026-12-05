"""Build OOC for a DE10-Lite with an explicitly selected backend."""
# The dialog sequences asynchronous build, report, chain-scan, and programming processes.
# A successful report or cached image is not sufficient to enable programming: the verified
# build must still match the current source and selected hardware when the user requests it.

from pathlib import Path
import re
from uuid import uuid4

from PySide6.QtCore import QProcess, QSettings, QStandardPaths, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QTextCursor
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit, QProgressBar, QPushButton, QTabWidget, QVBoxLayout,
)

from circuitlab.model.graph import CircuitError
from circuitlab.tooling import fpga
from circuitlab.tooling import fpga_performance
from circuitlab.tooling import max10_open
from circuitlab.viewer.fpga_performance import PerformancePanel
from circuitlab.viewer.widgets import button


# Only one external process sequence runs at a time. Source changes invalidate the image
# while asynchronous results are in flight, preventing an older build from becoming current.
class FpgaDialog(QDialog):
    """One process at a time; programming requires an explicit button click."""

    def __init__(self, parent, current_document, *, build_dir=None):
        super().__init__(parent)
        self.current_document = current_document
        self.build_dir = Path(build_dir) if build_dir else (
            Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.CacheLocation))
            / "OOC" / "fpga" / "de10_lite"
        )
        self.project = None
        self.built_path = None
        self.ready = False
        self._build_image = None
        self._build_error = ""
        self._build_clocked = True
        self.operation = None
        self.output = bytearray()
        self.process = QProcess(self)
        self.process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.process.readyReadStandardOutput.connect(self._read_output)
        self.process.finished.connect(self._finished)
        self.process.errorOccurred.connect(self._process_error)
        self.setWindowTitle("FPGA — DE10-Lite")
        self.resize(1020, 800)
        layout = QVBoxLayout(self)
        self.description = QLabel()
        self.description.setWordWrap(True)
        layout.addWidget(self.description)
        self.source_label = QLabel()
        self.source_label.setTextFormat(Qt.TextFormat.PlainText)
        self.source_label.setWordWrap(True)
        layout.addWidget(self.source_label)
        self.settings = QSettings("Electric Circuits", "Object-Oriented Circuits")
        backend_row = QHBoxLayout()
        backend_row.addWidget(QLabel("Build backend"))
        self.backend = QComboBox()
        self.backend.addItem("Open MAX10 (experimental)", "open")
        self.backend.addItem("Quartus", "quartus")
        selected = self.settings.value("fpga/backend", "open", type=str)
        self.backend.setCurrentIndex(max(0, self.backend.findData(selected)))
        self._selected_backend = self.backend.currentData()
        backend_row.addWidget(self.backend, 1)
        layout.addLayout(backend_row)
        profile_row = QHBoxLayout()
        profile_row.addWidget(QLabel("Board target"))
        self.profile = QComboBox()
        self.profile.addItem("Switches, LEDs and displays", "board_io")
        self.profile.addItem("Daisy audio — frame-synchronized sample core", "daisy_audio")
        selected_profile = self.settings.value("fpga/open_profile", "board_io", type=str)
        self.profile.setCurrentIndex(max(0, self.profile.findData(selected_profile)))
        profile_row.addWidget(self.profile, 1)
        layout.addLayout(profile_row)
        tool_row = QHBoxLayout()
        self.tool_label = QLabel()
        tool_row.addWidget(self.tool_label)
        self.tool_path = QLineEdit(self.settings.value(self._path_key(), "", type=str))
        tool_row.addWidget(self.tool_path, 1)
        self.browse_button = button("Browse…", self._browse, tool_row)
        layout.addLayout(tool_row)
        actions = QHBoxLayout()
        self.build_button = button("Build from OOC", self.build, actions)
        self.refresh_button = button("Refresh cables", self.refresh_cables, actions)
        self.cables = QComboBox()
        self.cables.setMinimumContentsLength(20)
        self.cables.currentIndexChanged.connect(self._update_controls)
        actions.addWidget(self.cables, 1)
        self.program_button = button("Program FPGA", self.program, actions)
        layout.addLayout(actions)
        self.status = QLabel("Build your saved OOC design to begin.")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.hide()
        layout.addWidget(self.progress)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(6000)
        self.report_tabs = QTabWidget()
        self.performance = PerformancePanel(self.build_dir)
        self.report_tabs.addTab(self.performance, "Performance")
        self.report_tabs.addTab(self.log, "Build log")
        layout.addWidget(self.report_tabs, 1)
        footer = QHBoxLayout()
        self.folder_button = button("Open build folder", self._open_folder, footer)
        footer.addStretch()
        self.close_button = button("Close", self.close, footer)
        layout.addLayout(footer)
        for control in self.findChildren(QPushButton):
            control.setStyleSheet("QPushButton:disabled { color: #888; background: #303030; border-color: #444; }")
        # A failed scan for an old installation must not keep its cable choices.
        self.tool_path.textChanged.connect(self.cables.clear)
        self.backend.currentIndexChanged.connect(self._backend_changed)
        self.profile.currentIndexChanged.connect(self._profile_changed)
        self._set_backend_labels()
        self.refresh_source()

    @property
    def busy(self):
        return self.operation is not None

    @property
    def open_backend(self):
        return self.backend.currentData() == "open"

    @property
    def audio_profile(self):
        return self.open_backend and self.profile.currentData() == "daisy_audio"

    def _path_key(self):
        return "fpga/open_max10_root" if self.open_backend else "fpga/quartus_bin"

    def _set_backend_labels(self):
        self.tool_label.setText("Open MAX10 folder" if self.open_backend else "Quartus bin folder")
        self.tool_path.setPlaceholderText("Folder containing max10_open and device data" if self.open_backend
                                          else "Auto-detect installed Quartus")
        self.report_tabs.setTabEnabled(self.report_tabs.indexOf(self.performance), not self.open_backend)
        self.refresh_button.setText("Check board" if self.open_backend else "Refresh cables")
        self.cables.setVisible(not self.open_backend)

    def _backend_changed(self, *_):
        if self.busy:
            return
        previous_key = "fpga/open_max10_root" if self._selected_backend == "open" else "fpga/quartus_bin"
        self.settings.setValue(previous_key, self.tool_path.text().strip())
        self._selected_backend = self.backend.currentData()
        self.settings.setValue("fpga/backend", self._selected_backend)
        self.tool_path.setText(self.settings.value(self._path_key(), "", type=str))
        self.project = self.built_path = self._build_image = None
        self.ready = False
        self.cables.clear()
        self.log.clear()
        self.report_tabs.setCurrentWidget(self.log)
        self._set_backend_labels()
        self.status.setText("Build your saved OOC design with the selected backend.")
        self.refresh_source()

    def _profile_changed(self, *_):
        if self.busy:
            return
        self.settings.setValue("fpga/open_profile", self.profile.currentData())
        self.project = self.built_path = self._build_image = None
        self.ready = False
        self.log.clear()
        self.status.setText("Build the OOC source for the selected board target.")
        self.refresh_source()

    def refresh_source(self):
        path, source = self.current_document()
        mode = 'Declare MAX10_CLK1_50 for synchronized switches, or omit it for clockless combinational logic.'
        try:
            _, _, constraints = fpga.compile_de10_lite(source)
            mode = ('50 MHz · switch inputs synchronized across two clock edges.'
                    if re.search(r'(?m)^create_clock\b', constraints) else
                    'Clockless combinational · switches drive logic directly; no synchronizers.')
        except (ValueError, CircuitError):
            pass
        description = (
            "Write and save OOC in your IDE. Build here, select the board's USB-Blaster, "
            "then program the FPGA. Quartus runs in the background.\n"
            "DE10-Lite · SW0–SW9 · LEDR0–LEDR9 · HEX0–HEX5 active-low displays · optional audio on JP1 pin 1. " + mode + "\n"
            "Programming lasts until power-off; it does not write flash.")
        if self.open_backend:
            description = (
                "Compile OOC with Open MAX10: open synthesis, placement, routing and programming-file generation. "
                "Quartus is not invoked. Timing and hardware validation remain incomplete, so programming is unavailable.\n"
                "DE10-Lite · SW0–SW9 · LEDR0–LEDR9 · HEX0–HEX5 · 8mA GPIO profile. " + mode)
            if self.audio_profile:
                description = (
                    "Build an OOC sample core for the DE10-Lite → Daisy PCM bridge without Quartus. "
                    "Core inputs: CLK, RESET, SAMPLE_TICK, FM_ON; output: SAMPLE[16], unsigned and centered at 32768.\n"
                    "The wrapper supplies 50MHz logic, Daisy frame ticks, signed24 PCM and acknowledged UART control. "
                    "Use the Daisy_FM example. Timing and hardware validation remain incomplete; programming is unavailable.")
        self.description.setText(description)
        self.source_label.setText(f"Source: {path or 'No OOC file loaded'}")
        self.performance.set_source(path, source)
        has_image = self.ready or (self.open_backend and self._build_image is not None)
        if has_image and (path != self.built_path or not self.project.matches_source(source)):
            self.ready = False
            self._build_image = None
            if not self.busy:
                self.status.setText("OOC changed. Build again before using the generated file.")
        self._update_controls()

    def _update_controls(self, *_):
        idle = not self.busy
        self.build_button.setEnabled(idle)
        self.refresh_button.setEnabled(idle)
        self.program_button.setEnabled(idle and self.ready and self.cables.currentIndex() >= 0)
        for control in (self.tool_path, self.browse_button, self.backend, self.close_button):
            control.setEnabled(idle)
        self.cables.setEnabled(idle and not self.open_backend)
        self.profile.setEnabled(idle and self.open_backend)
        self.folder_button.setEnabled(self.project is not None)
        self.progress.setVisible(not idle)
        self.performance.building = self.operation in ("build", "performance")
        self.performance.refresh()

    def _browse(self):
        title = "Select Open MAX10 backend folder" if self.open_backend else "Select Quartus bin64 folder"
        folder = QFileDialog.getExistingDirectory(self, title, self.tool_path.text())
        if folder:
            self.tool_path.setText(folder)

    def _tools(self):
        if self.open_backend:
            backend = max10_open.discover_backend(self.tool_path.text().strip())
            self.settings.setValue("fpga/open_max10_root", str(backend.directory))
            return backend
        folder = fpga.discover_quartus(self.tool_path.text().strip())
        self.settings.setValue("fpga/quartus_bin", str(folder))
        return folder

    def _open_folder(self):
        if self.project:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.project.directory)))

    def build(self):
        if self.busy:
            return
        self.ready = False
        self._build_image = None
        self._build_error = ""
        self._update_controls()
        try:
            path, source = self.current_document()
            if path is None:
                raise ValueError("Open and save your OOC file in the IDE first.")
            self.tool_bin = self._tools()
            if self.open_backend:
                self.project = max10_open.prepare_project(source, self.build_dir, source_path=path,
                                                          board_profile=self.profile.currentData())
            else:
                self.project = fpga.prepare_project(source, self.build_dir)
            top = self.project.top
            constraints = (self.project.directory / (top + '.sdc')).read_text(encoding='utf-8')
            self._build_clocked = bool(re.search(r'(?m)^create_clock\b', constraints))
            self.built_path = path
            self.log.clear()
            self.report_tabs.setCurrentWidget(self.log)
            self.log.appendPlainText(f"Building OOC: {path}\nBuild folder: {self.project.directory}\n")
            command = (max10_open.build_command(self.project, self.tool_bin) if self.open_backend else
                       fpga.build_command(self.project, self.tool_bin))
            message = ("Building with Open MAX10… synthesizing, placing, routing and generating an experimental SVF."
                       if self.open_backend else "Building for DE10-Lite… Quartus is compiling and checking timing.")
            self._start("build", command, message)
        except (OSError, ValueError, CircuitError) as error:
            self._fail(str(error))

    def refresh_cables(self):
        if self.busy:
            return
        if self.open_backend:
            try:
                self.tool_bin = self._tools()
                self._board_check_out = self.build_dir / "board-checks" / uuid4().hex
                command = max10_open.board_check_command(self.tool_bin, self._board_check_out)
                self.report_tabs.setCurrentWidget(self.log)
                self._start("board_check", command, "Checking the DE10-Lite chain and device status (read-only)…")
            except (OSError, ValueError) as error:
                self._fail(str(error))
            return
        self.cables.clear()
        try:
            self.tool_bin = self._tools()
            self._start("cables", fpga.cable_list_command(self.tool_bin), "Looking for USB-Blaster cables…")
        except (OSError, ValueError) as error:
            self._fail(str(error))

    def program(self):
        if self.busy or self.open_backend:
            return
        self.refresh_source()
        if not self.ready or self.cables.currentIndex() < 0:
            return
        try:
            self.tool_bin = self._tools()
            # Validate the current source and image before scanning the selected chain.
            fpga.program_command(self.project, self.tool_bin, self.cables.currentText(),
                                 source=self.current_document()[1])
            self.selected_cable = self.cables.currentText()
            self._start("chain", fpga.chain_command(self.tool_bin), "Checking the selected JTAG chain…")
        except (OSError, ValueError, CircuitError) as error:
            self._fail(str(error))

    def _start(self, operation, command, message):
        self.operation = operation
        self.output.clear()
        self.status.setText(message)
        self.log.appendPlainText("\n" + message)
        self.process.setWorkingDirectory(str(self.project.directory if self.project else Path.cwd()))
        self._update_controls()
        self.process.start(str(command[0]), [str(arg) for arg in command[1:]])

    def _read_output(self):
        data = bytes(self.process.readAllStandardOutput())
        self.output.extend(data)
        self.log.moveCursor(QTextCursor.MoveOperation.End)
        self.log.insertPlainText(data.decode("utf-8", errors="replace"))

    def _process_error(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            message = ("Could not start Open MAX10: " if self.open_backend else "Could not start Quartus: ") + self.process.errorString()
            if self.operation == "performance":
                self.operation = None
                self._complete_performance(message)
            else:
                self._fail(message)

    def _finished(self, exit_code, exit_status):
        self._read_output()
        operation, self.operation = self.operation, None
        if operation is None:
            return
        output = self.output.decode("utf-8", errors="replace")
        if operation == "build":
            self._build_finished(exit_code, exit_status)
            return
        if operation == "performance":
            error = ""
            if exit_code or exit_status != QProcess.ExitStatus.NormalExit:
                error = f"Detailed timing-path extraction failed (exit {exit_code}); see Build log."
            self._complete_performance(error)
            return
        if operation == "board_check":
            try:
                if exit_code or exit_status != QProcess.ExitStatus.NormalExit:
                    raise ValueError("Read-only board check failed. Inspect the log; no design was programmed.")
                max10_open.verify_board_check(self._board_check_out)
                self.status.setText("Read-only chain and device checks passed. Timing and upload qualification remain; no design was programmed.")
            except (OSError, ValueError) as error:
                self._fail(str(error))
            self._update_controls()
            return
        try:
            if exit_code or exit_status != QProcess.ExitStatus.NormalExit:
                raise ValueError(f"Quartus {operation} failed (exit {exit_code}). Read the log below.")
            if operation == "cables":
                self.cables.addItems(fpga.parse_cables(output))
                self.status.setText("Select the USB-Blaster connected to your DE10-Lite.")
            elif operation == "chain":
                fpga.verify_chain(output, self.selected_cable)
                self.refresh_source()
                if not self.ready:
                    raise ValueError("OOC changed. Build again before programming.")
                command = fpga.program_command(self.project, self.tool_bin, self.selected_cable,
                                               source=self.current_document()[1])
                self._start("program", command, "Programming FPGA volatile memory…")
                return
            elif operation == "program":
                fpga.programmer_success(output)
                self.status.setText("FPGA programmed successfully. The design runs until power-off or reprogramming.")
                self.refresh_source()
        except (OSError, ValueError, CircuitError) as error:
            self._fail(str(error))
        self._update_controls()

    def _build_finished(self, exit_code, exit_status):
        self._build_image = None
        self._build_error = ""
        if self.open_backend:
            self._open_build_finished(exit_code, exit_status)
            return
        try:
            if exit_code or exit_status != QProcess.ExitStatus.NormalExit:
                raise ValueError(f"Quartus build failed (exit {exit_code}). Read the Build log.")
            self._build_image = fpga.verify_build(self.project)
        except (OSError, ValueError, CircuitError) as error:
            self._build_error = str(error)
            self.log.appendPlainText("\n" + self._build_error)
        # Reporting is useful even when timing fails. It never grants permission
        # to program; only the existing build verification above can do that.
        timing = self.project.directory / f"build/output_files/{self.project.top}.sta.rpt"
        analyzer = self.tool_bin / "quartus_sta.exe"
        if timing.is_file() and analyzer.is_file():
            try:
                self._start("performance", fpga_performance.report_command(self.project, self.tool_bin),
                            "Collecting performance results and worst setup paths…")
                return
            except (OSError, ValueError) as error:
                self._complete_performance(f"Detailed timing paths unavailable: {error}")
                return
        self._complete_performance("Detailed timing paths unavailable: no timing report or Quartus timing analyzer.")

    def _open_build_finished(self, exit_code, exit_status):
        try:
            if exit_code or exit_status != QProcess.ExitStatus.NormalExit:
                raise ValueError(f"Open MAX10 build failed (exit {exit_code}). Read the Build log.")
            result = max10_open.verify_build(self.project)
            path, source = self.current_document()
            if path != self.built_path or not self.project.matches_source(source):
                raise ValueError("OOC changed. Build again before using the generated file.")
            self._build_image = result.programming_file
            self.log.appendPlainText(f"\nGenerated: {result.programming_file}")
            self.status.setText("Experimental programming file generated. Timing, hardware and JTAG protocol validation remain; programming is unavailable.")
        except (OSError, ValueError, CircuitError) as error:
            self._build_error = str(error)
            self.status.setText(self._build_error)
            self.log.appendPlainText("\n" + self._build_error)
        self.ready = False
        self._update_controls()

    def _complete_performance(self, extraction_error=""):
        try:
            report = fpga_performance.read_report(
                self.project, source_path=str(self.built_path),
                verified=self._build_image is not None, verification_error=self._build_error,
            )
            if extraction_error:
                report["notes"].append(extraction_error)
            self.performance.set_report(report)
            self.report_tabs.setCurrentWidget(self.performance)
        except (OSError, ValueError) as error:
            extraction_error = f"Performance report unavailable: {error}"
        if extraction_error:
            self.log.appendPlainText("\n" + extraction_error)
        self.ready = self._build_image is not None
        if self._build_error:
            self.status.setText(self._build_error)
        else:
            message = ("Build and timing checks passed. " if self._build_clocked else
                       "Clockless build and pin-to-pin delay checks passed. ")
            message += "Select a cable, then Program FPGA."
            if extraction_error:
                message += " Detailed performance information is incomplete; see Build log."
            self.status.setText(message)
        self.refresh_source()

    def _fail(self, message):
        self.operation = None
        self.status.setText(message)
        self.log.appendPlainText("\n" + message)
        self._update_controls()

    def reject(self):
        if not self.busy:
            super().reject()

    def closeEvent(self, event):
        if self.busy:
            self.status.setText("Wait for the FPGA operation to finish before closing this window.")
            event.ignore()
        else:
            event.accept()
