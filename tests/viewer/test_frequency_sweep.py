"""The frequency sweep window picks nets, solves in the event loop and paints a Bode plot."""

import os
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from circuitlab.language.compiler import compile_circuit
from circuitlab.viewer.frequency_sweep import BodePlot, FrequencySweepDialog, format_hz, parse_hz, signed
from circuitlab.viewer.scope import Oscilloscope

EXAMPLES = Path(__file__).parent.parent.parent / "examples"
RC = "V1(1V) between(vin, 0);\nR1(1k) between(vin, out);\nC1(159.15494nF) between(out, 0);\n"


class FrequencyTextTest(unittest.TestCase):
    def test_parse_hz_accepts_engineering_suffixes(self):
        for text, value in (("20", 20), ("20k", 20e3), ("1.5 MHz", 1.5e6), ("2e3", 2000), (" 500 hz ", 500),
                            ("250m", .25)):
            with self.subTest(text=text):
                self.assertAlmostEqual(parse_hz(text), value)
        for text in ("", "abc", "0", "-5", "10 volts"):
            with self.subTest(text=text):
                self.assertIsNone(parse_hz(text))

    def test_format_hz_round_trips_through_parse_hz(self):
        for value, text in ((20, "20 Hz"), (1591.5, "1.59 kHz"), (20_000, "20 kHz"), (3.58e6, "3.58 MHz")):
            with self.subTest(value=value):
                self.assertEqual(format_hz(value), text)
                self.assertAlmostEqual(parse_hz(text), value, delta=value * .01)

    def test_signed_has_no_negative_zero(self):
        self.assertEqual(signed(-0.001, 2), "0.00")
        self.assertEqual(signed(-3.0103, 2), "−3.01")
        self.assertEqual(signed(6, 1), "+6.0")


class FrequencySweepDialogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def dialog(self, circuit, first=None, second=None):
        dialog = FrequencySweepDialog()
        self.addCleanup(dialog.close)
        dialog.set_circuit(circuit, first, second)
        return dialog

    def test_sweep_fills_the_plot_and_the_summary(self):
        dialog = self.dialog(compile_circuit(RC))
        self.assertEqual((dialog.input.currentText(), dialog.output.currentText()), ("vin", "out"))
        response = dialog.finish()
        self.assertEqual(len(response.frequencies), 121)
        self.assertEqual(len(dialog.plot.trace_points("gain")), 121)
        self.assertEqual(len(dialog.plot.trace_points("phase")), 121)
        self.assertIn("−3 dB at ", dialog.status.text())
        self.assertAlmostEqual(response.cutoffs()[0], 1000, delta=10)
        self.assertIn("driven by V1", dialog.status.text())
        self.assertEqual(dialog.plot.readout(1000), "1 kHz   −3.01 dB   −45.0°")
        gain_area, phase_area = dialog.plot.areas()
        for which, area in (("gain", gain_area), ("phase", phase_area)):
            for point in dialog.plot.trace_points(which):
                self.assertTrue(area.adjusted(-1, -1, 1, 1).contains(point), (which, point))
        dialog.resize(760, 560)
        self.assertFalse(dialog.grab().isNull())

    def test_scope_channels_choose_the_default_nets(self):
        circuit = compile_circuit(RC)
        for first, second in (("vin", "out"), ("out", "vin"), ("out", None), (None, None)):
            with self.subTest(first=first, second=second):
                dialog = self.dialog(circuit, first, second)
                self.assertEqual((dialog.input.currentText(), dialog.output.currentText()), ("vin", "out"))

    def test_supply_rails_are_not_a_default_net(self):
        circuit = compile_circuit((EXAMPLES / "advanced/synth/HeadphoneJack_DaisySeed3.ckt").read_text(encoding="utf-8"))
        dialog = self.dialog(circuit, "amp_out", "vcc")
        self.assertEqual((dialog.input.currentText(), dialog.output.currentText()), ("audio_left", "amp_out"))
        dialog.finish()
        self.assertIn("DaisySeed3", dialog.status.text())

    def test_range_and_net_changes_restart_the_sweep(self):
        dialog = self.dialog(compile_circuit(RC))
        dialog.finish()
        dialog.start.setText("100")
        dialog.stop.setText("1M")
        dialog.points.setValue(31)
        response = dialog.finish()
        self.assertEqual(len(response.frequencies), 31)
        self.assertAlmostEqual(response.frequencies[0], 100)
        self.assertAlmostEqual(response.frequencies[-1], 1e6)
        self.assertEqual(dialog.plot.span, (100, 1e6))
        dialog.swap_nets()
        self.assertEqual((dialog.input.currentText(), dialog.output.currentText()), ("out", "vin"))
        self.assertIsNotNone(dialog.finish())

    def test_problems_are_explained_instead_of_plotted(self):
        dialog = self.dialog(compile_circuit(RC))
        dialog.stop.setText("10")
        dialog.restart()
        self.assertIn("start frequency below", dialog.status.text())
        self.assertEqual(dialog.plot.trace_points("gain"), [])
        dialog.stop.setText("20k")
        dialog.output.setCurrentText("vin")
        self.assertIn("different input and output", dialog.status.text())
        diodes = self.dialog(compile_circuit((EXAMPLES / "diodes.ckt").read_text(encoding="utf-8")))
        self.assertIn("linear circuit", diodes.status.text())
        empty = self.dialog(None)
        self.assertIn("compile a circuit", empty.status.text())

    def test_keeps_the_chosen_nets_when_the_circuit_is_edited(self):
        dialog = self.dialog(compile_circuit(RC))
        dialog.swap_nets()
        dialog.set_circuit(compile_circuit(RC.replace("1k", "2k")))
        self.assertEqual((dialog.input.currentText(), dialog.output.currentText()), ("out", "vin"))

    def test_empty_plot_paints(self):
        plot = BodePlot()
        plot.resize(600, 400)
        self.assertFalse(plot.grab().isNull())
        self.assertEqual(plot.readout(1000), "")


class ScopeSweepTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_scope_menu_opens_a_sweep_that_follows_the_circuit(self):
        scope = Oscilloscope()
        self.addCleanup(scope.shutdown)
        scope.set_circuit(compile_circuit(RC))
        self.assertIn(scope.sweep_action, scope.menu.actions())
        dialog = scope.open_frequency_sweep()
        self.assertTrue(dialog.isVisible())
        self.assertAlmostEqual(dialog.finish().cutoffs()[0], 1000, delta=10)
        scope.set_circuit(compile_circuit(RC.replace("1k", "2k")))
        self.assertAlmostEqual(dialog.finish().cutoffs()[0], 500, delta=5)
        self.assertIs(scope.open_frequency_sweep(), dialog)
        scope.shutdown()
        self.assertFalse(dialog.isVisible())


if __name__ == "__main__":
    unittest.main()
