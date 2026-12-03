"""Oscilloscope and frequency-sweep error paths: infinite samples, failed exports, closed windows."""

import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from circuitlab.language.compiler import compile_circuit
from circuitlab.viewer.scope import Oscilloscope
from circuitlab.viewer.scope_model import edge_crossings

RC = "V1(1V) between(vin, 0);\nR1(1k) between(vin, out);\nC1(159.15494nF) between(out, 0);\n"
RC_AC = "f=1k;\nV1(1 Vrms) between(vin,0);\nR1(1k) between(vin,out);\nC1(159n) between(out,0);"
NO_FREQUENCY = RC_AC.replace("f=1k;\n", "")
RAILS = ("Vsignal(1V) between(input, 0);\nRl(1k) between(out,0);\n"
         "main {\n op1(input, out, out, railp, railn);\n analog op1 { %s }\n}")


class EdgeCrossingTest(unittest.TestCase):
    def test_crossing_beside_an_infinite_sample_has_a_finite_time(self):
        inf = math.inf
        for times, values, level, slope, expected in (
                ([0.0, 1.0, 2.0], [-inf, 1.0, 1.0], 0.0, +1, [1.0]),     # inf/inf: at the later sample
                ([0.0, 1.0, 2.0], [-inf, inf, 1.0], 0.0, +1, [1.0]),
                ([0.0, 1.0, 2.0], [inf, -1.0, -1.0], 0.0, -1, [1.0]),
                ([0.0, 1.0], [1.0, inf], inf, +1, [1.0]),
                ([0.0, 1.0, 2.0], [-1.0, inf, 1.0], 0.0, +1, [0.0]),     # already finite before
                ([0.0, 1.0], [-1.0, 1.0], 0.0, +1, [0.5])):
            with self.subTest(values=values, level=level, slope=slope):
                found, _ = edge_crossings(times, values, level, slope)
                self.assertEqual(found.tolist(), expected)


class ScopeCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make(self, source, **kwargs):
        scope = Oscilloscope(**kwargs)
        self.addCleanup(self.discard, scope)
        scope.resize(820, 520)
        scope.set_circuit(compile_circuit(source))
        scope.show()
        return scope

    def discard(self, scope):
        pending = scope.pending
        scope.shutdown()
        if pending:
            try:
                pending[1].result(timeout=10)
            except Exception:
                pass
        scope.close()
        scope.deleteLater()
        self.app.processEvents()

    def collect(self, scope):
        if scope.pending is None:
            scope.advance()
        if scope.pending is not None:
            scope.pending[1].result(timeout=20)
            scope.advance()


class InfiniteSampleTest(ScopeCase):
    def test_edge_trigger_on_a_channel_with_infinite_samples_keeps_painting(self):
        scope = self.make(RC_AC)
        scope.node.setCurrentIndex(scope.node.findText("out"))
        scope.node2.setCurrentIndex(scope.node2.findData("vin"))
        scope.trigger_source.setCurrentIndex(scope.trigger_source.findText("CH1 ↑"))
        times = np.arange(2000) * 1e-5
        # Every period of CH1 steps from -inf straight up to 1 V.
        out = np.where(np.arange(2000) % 100 < 50, 1.0, -math.inf)
        vin = np.sin(math.tau * 1000 * times)
        scope.buffer.append(times, np.column_stack((out, vin)), ("out", "vin"))
        scope.update_frame()
        self.assertTrue(scope.trig_state.triggers)
        self.assertTrue(all(math.isfinite(t) for t in scope.trig_state.triggers))
        sweep = scope.frame.sweep
        self.assertTrue(sweep.triggered)
        self.assertTrue(math.isfinite(sweep.t0) and math.isfinite(sweep.t1))
        self.assertTrue(scope.waveform.time_label_texts())
        self.assertFalse(scope.waveform.grab().isNull())


class ExportFailureTest(ScopeCase):
    def test_a_file_that_cannot_be_written_is_reported(self):
        scope = self.make(RC_AC)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        missing = Path(directory.name) / "no_such_folder"
        for method, name, title in ((scope._export_dialog, "scope.csv", "Export oscilloscope data"),
                                    (scope._save_image_dialog, "scope.png", "Save oscilloscope image")):
            with self.subTest(name=name):
                with patch.object(QFileDialog, "getSaveFileName", return_value=(str(missing / name), "")), \
                        patch.object(QMessageBox, "warning") as warning:
                    method()
                warning.assert_called_once()
                self.assertEqual(warning.call_args.args[1], title)
                self.assertFalse((missing / name).exists())

    def test_a_successful_export_shows_no_warning(self):
        scope = self.make(RC_AC)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for method, name in ((scope._export_dialog, "scope.csv"), (scope._save_image_dialog, "scope.png")):
            path = Path(directory.name) / name
            with patch.object(QFileDialog, "getSaveFileName", return_value=(str(path), "")), \
                    patch.object(QMessageBox, "warning") as warning:
                method()
            warning.assert_not_called()
            self.assertTrue(path.is_file())


class StaleMessageTest(ScopeCase):
    def test_frequency_message_clears_when_a_live_edit_supplies_the_frequency(self):
        scope = self.make(NO_FREQUENCY)
        self.assertIn("AC frequency", scope.message.text())
        scope.set_circuit(compile_circuit(RC_AC), preserve_state=True)
        self.assertEqual(scope.message.text(), "")
        self.assertTrue(scope.message.isHidden())
        scope.set_circuit(compile_circuit(NO_FREQUENCY), preserve_state=True)
        self.assertIn("AC frequency", scope.message.text())

    def test_restart_message_survives_later_live_edits(self):
        scope = self.make(RAILS % "gain = 100000;")
        scope.toggle()
        self.collect(scope)
        scope.pause()
        if scope.pending:
            scope.pending[1].result(timeout=20)
        scope.finish_batch()
        scope.set_circuit(compile_circuit(RAILS % "output.max = vplus;"), preserve_state=True)
        self.assertIsNone(scope.simulation)
        self.assertIn("Restart the oscilloscope", scope.message.text())
        scope.set_circuit(compile_circuit(RAILS % "output.max = vplus; gain = 1000;"), preserve_state=True)
        self.assertIn("Restart the oscilloscope", scope.message.text())


class SweepWindowTest(ScopeCase):
    def open_sweep(self, scope, points=1001):
        dialog = scope.open_frequency_sweep()
        dialog.points.setValue(points)       # restarts: nothing is solved until the event loop turns
        self.assertTrue(dialog.timer.isActive())
        return dialog

    def test_closing_the_window_stops_an_unfinished_sweep(self):
        scope = self.make(RC)
        for close in ("close", "reject", "hide"):
            with self.subTest(close=close):
                dialog = self.open_sweep(scope)
                getattr(dialog, close)()
                self.assertFalse(dialog.isVisible())
                self.assertFalse(dialog.timer.isActive())
        # Reopening sweeps again from the start, and a closed window can still be finished.
        dialog = self.open_sweep(scope, 201)
        dialog.close()
        self.assertEqual(len(dialog.finish().frequencies), 201)
        self.assertIn("−3 dB at ", dialog.status.text())

    def test_scope_shutdown_stops_an_unfinished_sweep(self):
        scope = self.make(RC)
        dialog = self.open_sweep(scope)
        scope.shutdown()
        self.assertFalse(dialog.isVisible())
        self.assertFalse(dialog.timer.isActive())

    def test_closing_a_hidden_window_stops_its_sweep(self):
        scope = self.make(RC)
        dialog = self.open_sweep(scope)
        dialog.hide()
        dialog.restart()
        self.assertTrue(dialog.timer.isActive())
        dialog.close()
        self.assertFalse(dialog.timer.isActive())


if __name__ == "__main__":
    unittest.main()
