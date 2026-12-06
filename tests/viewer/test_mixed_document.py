"""A potentiometer on the schematic drives a running digital design's input."""
# adc rows link the two simulators: turning the pot, from either tab, sets the
# input live; letting go saves the file and keeps the same simulation running.
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from circuitlab.viewer.window import ViewerWindow


SOURCE = """V1(3.3V) between(vcc, 0);
P1(10k,25%) between(vcc, knob, 0);
adc(knob, LEVEL, 0V, 3.3V);
chip Hold(clk, level, out) {
    clk = input;
    level[8] = input;
    out[8] = output;
    held[8];
    clock(clk, 1kHz) { held = level; }
    out = held;
}
main {
    CLK = input;
    LEVEL[8] = input;
    OUT[8] = output;
    Hold(CLK, LEVEL, OUT);
}
"""


class MixedDocumentViewerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.directory = TemporaryDirectory()
        self.path = Path(self.directory.name) / 'knobs.ckt'
        self.path.write_text(SOURCE, encoding='utf-8')
        # A modal warning would stall the test; record it instead.
        self.warnings = []
        warn = patch.object(QMessageBox, 'warning', side_effect=lambda *args: self.warnings.append(args[2]))
        warn.start()
        self.addCleanup(warn.stop)
        self.window = ViewerWindow()
        self.window.resize(1200, 800)
        self.window.show()
        self.window.open_path(self.path)
        self.app.processEvents()
        self.digital = self.window.digital
        self.tools = self.window.source_tools

    def tearDown(self):
        self.digital.shutdown()
        self.tools.cancel_position()
        self.tools.checkpoint()
        self.window.placement_dirty = False
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        self.directory.cleanup()
        self.assertEqual(self.warnings, [])

    def wait_for(self, predicate):
        deadline = monotonic() + 4
        while not predicate() and monotonic() < deadline:
            QTest.qWait(10)
        self.assertTrue(predicate())

    def level(self):
        return self.digital.simulation.values['LEVEL']

    def test_opening_sets_the_linked_input_from_the_wiper(self):
        self.assertEqual(self.window.session.issues, [])
        self.assertEqual(self.level(), round(.25 * 255))
        button = self.digital.input_buttons['LEVEL']
        self.assertFalse(button.isEnabled())
        self.assertIn('Set by the schematic: knob', button.toolTip())
        knob = self.digital.pot_sliders['LEVEL']
        self.assertFalse(knob.isHidden())
        self.assertTrue(self.digital.input_sliders['LEVEL'].isHidden())
        self.assertEqual((knob.pot, knob.value()), ('P1', 250))  # tenths of a percent

    def test_the_schematic_draws_the_chip_and_waveforms_open_beside_it(self):
        chip, = self.window.schematic.circuit.instances
        self.assertEqual(dict(chip.pins)['level'], 'knob')  # wired to the wiper
        self.assertEqual([part.name for part in self.window.schematic.circuit.components], ['V1', 'P1'])
        tabs = [self.window.views.tabText(index) for index in range(self.window.views.count())]
        self.assertNotIn('Logic simulation', tabs)
        self.assertTrue(self.digital.docked)
        self.assertIs(self.digital.parentWidget(), self.window.scope_sidebar.logic_panel)
        # The button shows, but the panel waits for a click.
        self.assertTrue(self.window.logic_toggle.isVisible() and not self.window.logic_toggle.isChecked())
        self.assertFalse(self.digital.isVisible())
        self.window.logic_toggle.click()
        self.assertTrue(self.digital.isVisible() and self.digital.wave_panel.isVisible())
        self.assertFalse(self.digital.tabs.isVisible())
        self.window.logic_toggle.click()
        self.assertFalse(self.window.scope_sidebar.logic_panel.isVisible())
        # A logic-only file keeps the panel and button where they were.
        logic = Path(self.directory.name) / 'logic.ckt'
        logic.write_text(SOURCE[SOURCE.index('chip Hold'):], encoding='utf-8')
        self.window.open_path(logic)
        self.app.processEvents()
        self.assertTrue(self.window.logic_available)
        self.assertFalse(self.window.logic_toggle.isChecked())
        self.assertEqual(self.window.views.indexOf(self.digital), -1)
        # An analog file hides the button; logic coming back shows it again.
        analog = Path(self.directory.name) / 'analog.ckt'
        analog.write_text(SOURCE[:SOURCE.index('adc(')], encoding='utf-8')
        self.window.open_path(analog)
        self.app.processEvents()
        self.assertFalse(self.window.logic_available)
        self.window.open_path(self.path)
        self.app.processEvents()
        self.assertTrue(self.window.logic_available and not self.window.logic_toggle.isChecked())

    def test_logic_tab_knob_sets_the_input_live_and_release_saves(self):
        self.digital.toggle()
        sim = self.digital.simulation
        self.assertTrue(self.digital.timer.isActive())
        knob = self.digital.pot_sliders['LEVEL']
        knob.setSliderDown(True)
        for percent in (10, 50, 80):
            knob.setValue(percent * 10)
        self.wait_for(lambda: self.level() == round(.8 * 255))
        self.assertEqual(self.path.read_text(encoding='utf-8'), SOURCE)
        knob.setSliderDown(False)
        self.wait_for(lambda: 'P1(10k,80%)' in self.path.read_text(encoding='utf-8'))
        self.assertEqual(self.path.read_text(encoding='utf-8'), SOURCE.replace('25%', '80%'))
        self.app.processEvents()
        self.assertIs(self.digital.simulation, sim)
        self.assertTrue(self.digital.timer.isActive())
        self.assertEqual(self.level(), round(.8 * 255))

    def test_a_drag_that_never_pauses_still_moves_the_input_as_it_goes(self):
        # Each solve lands after the slider has moved on; showing it anyway
        # keeps the input tracking the knob instead of waiting for a pause.
        self.digital.toggle()
        knob = self.digital.pot_sliders['LEVEL']
        knob.setSliderDown(True)
        seen = set()
        for step in range(250, 1001, 15):
            knob.setValue(step)
            QTest.qWait(12)
            seen.add(self.level())
        self.assertGreater(len(seen), 10)
        self.wait_for(lambda: self.level() == 255)
        knob.setSliderDown(False)
        self.wait_for(lambda: 'P1(10k,100%)' in self.path.read_text(encoding='utf-8'))

    def test_tenths_of_a_percent_are_saved(self):
        knob = self.digital.pot_sliders['LEVEL']
        knob.setSliderDown(True)
        knob.setValue(374)
        self.wait_for(lambda: self.level() == round(.374 * 255))
        knob.setSliderDown(False)
        self.assertEqual(self.path.read_text(encoding='utf-8'), SOURCE.replace('25%', '37.4%'))

    def test_schematic_drag_sets_the_input_live(self):
        self.digital.toggle()
        sim = self.digital.simulation
        self.tools.open_potentiometer('P1')
        self.tools.adjust_position('P1', 40)
        self.wait_for(lambda: self.level() == round(.4 * 255))
        self.assertEqual(self.digital.pot_sliders['LEVEL'].value(), 400)
        self.tools.adjust_position('P1', 40, final=True)
        self.assertEqual(self.path.read_text(encoding='utf-8'), SOURCE.replace('25%', '40%'))
        self.app.processEvents()
        self.assertIs(self.digital.simulation, sim)
        self.assertEqual(self.level(), round(.4 * 255))

    def test_a_drag_rewrites_the_pot_caption_without_redrawing_the_schematic(self):
        view = self.window.schematic
        caption = view.part_captions['P1'][0]
        self.tools.open_potentiometer('P1')
        with patch.object(view, '_redraw', wraps=view._redraw) as redraw:
            self.tools.adjust_position('P1', 62.5)
            self.wait_for(lambda: '62.5%' in caption.text())
        self.assertIn('62.5%', caption.text())
        self.assertIs(view.part_captions['P1'][0], caption)
        redraw.assert_not_called()
        # A source refresh rebuilds the scene with the new caption.
        self.tools.adjust_position('P1', 62.5, final=True)
        self.app.processEvents()
        self.assertIn('62.5%', view.part_captions['P1'][0].text())


if __name__ == '__main__':
    unittest.main()
