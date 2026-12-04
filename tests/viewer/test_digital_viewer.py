"""Interact with digital inputs, clocks, profiles and bounded trace history."""
# Exercise pacing and pause/resume against actual simulated cycles and bounded history.
# Slow processing must report lag honestly instead of displaying state from unexecuted cycles.

import os
from pathlib import Path
from time import perf_counter
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from circuitlab.model.graph import CircuitError
from circuitlab.viewer.digital import HISTORY_POINTS, RUN_WORK_SECONDS, DigitalSimulator, DigitalWaveform


ROOT = Path(__file__).resolve().parents[2]
COMBO = 'chip Logic(a,b,y) { a,b=input; y=output; y=a & !b; }'
COUNTER = '''chip Counter(clk,a,y) {
    clk,a=input; y=output; count[3];
    clock(clk,8Hz) { if(a) { count+=1; } }
    y=count[2];
}'''


class DigitalViewerTest(unittest.TestCase):
    # Qt permits one QApplication per process; reuse it across this test class.
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.widget = DigitalSimulator()
        self.events = []
        self.widget.values_changed.connect(lambda values: self.events.append(values))

    def tearDown(self):
        self.widget.shutdown()
        self.widget.close()
        self.widget.deleteLater()
        self.app.processEvents()

    def show_source(self, source):
        self.widget.set_source(source)
        self.widget.resize(1150, 950)
        self.widget.show()
        self.app.processEvents()

    def click_diagram_item(self, item):
        view = self.widget.port_view
        position = view.mapFromScene(item.sceneBoundingRect().center())
        self.assertTrue(view.viewport().rect().contains(position))
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=position)
        self.app.processEvents()

    def test_combinational_clicks_update_led_and_signal_colors(self):
        self.widget.set_source(COMBO)
        self.assertFalse(self.widget.run_button.isEnabled())
        QTest.mouseClick(self.widget.input_buttons['a'], Qt.MouseButton.LeftButton)
        self.assertEqual(self.widget.simulation.values['y'], 1)
        self.assertIn('y  1', self.widget.output_labels['y'].text())
        self.assertEqual(self.widget.port_view.values['y'], 1)
        QTest.mouseClick(self.widget.input_buttons['b'], Qt.MouseButton.LeftButton)
        self.assertEqual(self.widget.simulation.values['y'], 0)
        self.assertEqual(self.events[-1]['y'], 0)
        self.assertEqual(self.widget.source, COMBO)
        self.assertEqual(self.widget.waveform.history[-1][1]['b'], 1)
        self.assertEqual(self.widget.probe.currentText(), 'y')
        self.assertEqual(self.widget.waveform.traces[0], 'y')
        self.assertFalse(self.widget.waveform.clocked)
        self.assertEqual([point[0] for point in self.widget.waveform.history], [0, 1, 2])
        self.assertTrue(self.widget.status.isHidden())

    def test_clockless_board_switches_update_without_run_or_step(self):
        inputs = [f'SW{i}' for i in range(10)]
        outputs = [f'LEDR{i}' for i in range(10)]
        source = (f'chip HYBRID01({", ".join(inputs + outputs)}) {{ '
                  f'{", ".join(inputs)}=input; {", ".join(outputs)}=output; '
                  + ' '.join(f'{led}={switch};' for switch, led in zip(inputs, outputs)) + '}')
        self.widget.set_source(source)
        sim = self.widget.simulation
        self.assertEqual(self.widget.profile.currentData(), 'de10-lite')
        self.assertEqual(sim.clocks, ())
        self.assertIsNone(sim.frequency)
        self.assertFalse(self.widget.run_button.isEnabled())
        self.assertFalse(self.widget.step_button.isEnabled())
        self.assertFalse(self.widget.speed_button.isEnabled())
        self.assertIn('immediately', self.widget.run_button.toolTip())
        self.assertFalse(self.widget.waveform.clocked)
        for switch, led in zip(inputs, outputs):
            QTest.mouseClick(self.widget.input_buttons[switch], Qt.MouseButton.LeftButton)
            self.assertEqual(sim.values[led], 1)
            self.assertEqual(self.widget.port_view.values[led], 1)
        self.widget.toggle()
        self.assertFalse(self.widget.timer.isActive())
        self.assertEqual(sim.cycles, 0)
        self.assertFalse(any(name.startswith('ooc_sw') for name in sim.signals))

    def test_diagram_inputs_toggle_logic_and_outputs_only_probe(self):
        self.show_source(COMBO)
        view = self.widget.port_view
        self.click_diagram_item(view.input_items['a'])
        self.assertEqual(self.widget.simulation.values['a'], 1)
        self.assertEqual(self.widget.simulation.values['y'], 1)
        self.assertTrue(self.widget.input_buttons['a'].isChecked())
        self.assertEqual(view.values['y'], 1)
        self.click_diagram_item(view.output_items['y'])
        self.assertEqual(self.widget.probe.currentText(), 'y')
        self.assertEqual(self.widget.waveform.traces[0], 'y')
        self.assertEqual(self.widget.simulation.values['y'], 1)
        self.click_diagram_item(view.input_items['b'])
        self.assertEqual(self.widget.simulation.values['y'], 0)
        self.click_diagram_item(view.input_items['a'])
        self.assertEqual(self.widget.simulation.values['a'], 0)
        self.assertFalse(self.widget.input_buttons['a'].isChecked())
        self.assertEqual(self.widget.source, COMBO)

    def test_diagram_switch_respects_synchronizer_while_paused(self):
        source = (ROOT / 'tests/fixtures/digital/de10_switch_led.ckt').read_text()
        self.show_source(source)
        self.click_diagram_item(self.widget.port_view.input_items['SW5'])
        self.assertEqual(self.widget.simulation.values['SW5'], 1)
        self.assertEqual(self.widget.simulation.values['LEDR5'], 0)
        self.assertFalse(self.widget.timer.isActive())
        self.assertEqual(self.widget.simulation.cycles, 0)
        self.widget.step_button.click()
        self.assertEqual(self.widget.simulation.values['LEDR5'], 0)
        self.widget.step_button.click()
        self.assertEqual(self.widget.simulation.values['LEDR5'], 1)
        self.assertEqual(self.widget.port_view.values['LEDR5'], 1)
        self.assertEqual(self.widget.source, source)

    def test_zoom_and_hood_controls_preserve_view_during_state_changes(self):
        self.show_source(COUNTER)
        view = self.widget.port_view
        self.assertFalse(view.expanded)
        self.click_diagram_item(view.chip_item)
        self.assertTrue(view.expanded)
        self.assertIn('count', view.node_items)
        before = view.transform().m11()
        view.zoom(1.25)
        zoomed = view.transform().m11()
        self.assertGreater(zoomed, before)
        self.widget.set_input('a', 1)
        self.widget.step_button.click()
        self.assertEqual(self.widget.simulation.values['count'], 1)
        self.assertTrue(view.expanded)
        self.assertAlmostEqual(view.transform().m11(), zoomed)
        self.widget.reset_button.click()
        self.assertEqual(self.widget.simulation.values['count'], 0)
        self.assertTrue(view.expanded)
        self.assertAlmostEqual(view.transform().m11(), zoomed)
        view.zoom(1 / 1.25)
        self.assertLess(view.transform().m11(), zoomed)
        view.fit()
        self.assertGreater(view.transform().m11(), 0)
        self.click_diagram_item(view.chip_item)
        self.assertFalse(view.expanded)
        self.assertEqual(self.widget.source, COUNTER)

    def test_input_and_output_panels_collapse_independently(self):
        self.show_source(COMBO)
        self.assertTrue(self.widget.input_group.isVisible())
        self.assertTrue(self.widget.output_group.isVisible())
        self.widget.input_toggle.click()
        self.assertTrue(self.widget.input_group.isHidden())
        self.assertTrue(self.widget.input_toggle.isVisible())
        self.assertTrue(self.widget.output_group.isVisible())
        self.widget.output_toggle.click()
        self.assertTrue(self.widget.output_group.isHidden())
        self.assertTrue(self.widget.output_toggle.isVisible())
        self.app.processEvents()
        self.click_diagram_item(self.widget.port_view.input_items['a'])
        self.assertEqual(self.widget.simulation.values['y'], 1)
        self.widget.output_toggle.click()
        self.assertTrue(self.widget.output_group.isVisible())
        self.assertIn('y  1', self.widget.output_labels['y'].text())
        self.assertTrue(self.widget.input_group.isHidden())
        self.widget.input_toggle.click()
        self.assertTrue(self.widget.input_group.isVisible())
        self.assertTrue(self.widget.input_buttons['a'].isChecked())

    def test_waveform_keeps_plateau_endpoints_and_each_transition(self):
        wave = DigitalWaveform()
        wave.configure(('out',), {'out': 1})
        for cycle in range(1000):
            wave.sample(cycle, {'out': 0})
        self.assertEqual([point[0] for point in wave.history], [0, 999])
        wave.sample(1000, {'out': 1})
        for cycle in range(1001, 2001):
            wave.sample(cycle, {'out': 1})
        self.assertEqual([point[0] for point in wave.history], [0, 999, 1000, 2000])
        self.assertEqual([point[1]['out'] for point in wave.history], [0, 0, 1, 1])
        wave.close()

    def test_waveform_zoom_follows_live_data_pans_and_fits(self):
        wave = DigitalWaveform()
        wave.configure(('bus', 'bit'), {'bus': 8, 'bit': 1})
        wave.resize(1000, 300)
        for cycle in range(1001):
            wave.sample(cycle, {'bus': cycle % 256, 'bit': cycle // 100 % 2})
        self.assertEqual(wave.window(), (0, 1000))
        self.assertGreater(wave.tops[1] - wave.tops[0], wave.tops[2] - wave.tops[1])

        def wheel(x, delta):
            position = QPointF(x, 40)
            QApplication.sendEvent(wave, QWheelEvent(
                position, wave.mapToGlobal(position), QPoint(), QPoint(0, delta), Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False))

        wheel(wave.width() - 16, 120)  # Zoom in at the right edge: keep following new samples.
        start, end = wave.window()
        self.assertTrue(wave.zoomed)
        self.assertEqual(end, 1000)
        self.assertAlmostEqual(end - start, 800)
        wave.sample(1001, {'bus': 1, 'bit': 0})
        self.assertEqual(wave.window()[1], 1001)
        wheel(20, 120)  # Over the names column the scroll area handles the wheel.
        self.assertAlmostEqual(wave.window()[1] - wave.window()[0], 800)

        left, right = wave._plot_x()
        QTest.mousePress(wave, Qt.MouseButton.LeftButton, pos=QPoint(left + 200, 40))
        QTest.mouseMove(wave, QPoint(left + 400, 40))
        QTest.mouseRelease(wave, Qt.MouseButton.LeftButton, pos=QPoint(left + 400, 40))
        self.assertLess(wave.window()[1], 1001)  # Dragging right shows earlier cycles.
        self.assertFalse(wave.grab().isNull())
        QTest.mouseDClick(wave, Qt.MouseButton.LeftButton, pos=QPoint(left + 10, 40))
        self.assertFalse(wave.zoomed)
        self.assertEqual(wave.window(), (0, 1001))
        wave.close()

    def test_trace_pixels_keep_a_spike_inside_one_column(self):
        import numpy as np
        # Three samples share column 0 and briefly reach row 2; the trace then
        # holds row 10 to the right edge. Nothing exists left of the first sample.
        mask = DigitalWaveform._trace_mask(np.array([0, 0, 0, 5]), np.array([10, 2, 10, 10]), None, 8, 12)
        self.assertEqual(mask.shape, (13, 9))
        self.assertTrue(mask[2:11, 0].all())         # the spike's full swing is drawn
        self.assertTrue(mask[10, :8].all())          # the held level runs to the edge
        self.assertFalse(mask[2, 3])                 # no invented level between samples
        held = DigitalWaveform._trace_mask(np.array([4]), np.array([3]), 9, 8, 12)
        self.assertTrue(held[9, :4].all() and held[3:10, 4].all() and held[3, 5:8].all())

    def test_many_pins_scroll_and_collapse_without_resetting(self):
        pins = [f"out{i}" for i in range(85)]
        source = (
            f"chip Probes(clk, enable, {', '.join(pins)}) {{ "
            "clk, enable=input; count[8]; clock(clk, 1kHz) { if (enable) { count += 1; } } "
            + ", ".join(pin + "[8]" for pin in pins) + "=output; "
            + " ".join(f"{pin}=count;" for pin in pins) + "}"
        )
        self.show_source(source)
        widget = self.widget
        sim = widget.simulation
        scroll = widget.output_scroll.verticalScrollBar()
        self.assertGreater(scroll.maximum(), 0)
        scroll.setValue(scroll.maximum())
        last = widget.output_labels[pins[-1]]
        viewport = widget.output_scroll.viewport()
        self.app.processEvents()
        row = last.mapTo(viewport, last.rect().center()).y()
        self.assertTrue(0 <= row < viewport.height())
        widget.input_buttons['enable'].click()
        widget.input_toggle.click()
        open_height = widget.port_view.height()
        widget.ports_toggle.click()
        self.app.processEvents()
        self.assertTrue(widget.ports_panel.isHidden())
        self.assertGreater(widget.port_view.height(), open_height)
        widget.step_button.click()
        widget.ports_toggle.click()
        self.app.processEvents()
        self.assertIs(widget.simulation, sim)
        self.assertTrue(widget.input_group.isHidden())
        self.assertIn("0x1", last.text())

    def test_board_profile_exposes_all_ten_switches_with_two_edge_latency(self):
        source = (ROOT / 'tests/fixtures/digital/de10_switch_led.ckt').read_text()
        self.widget.set_source(source)
        self.assertEqual(self.widget.profile.currentData(), 'de10-lite')
        self.assertEqual(set(self.widget.input_buttons), {f'SW{i}' for i in range(10)})
        self.assertEqual(set(self.widget.output_labels), {f'LEDR{i}' for i in range(10)})
        self.assertEqual(self.widget.waveform.traces, ('LEDR0', 'ooc_sw0_sync', 'ooc_sw0_meta', 'SW0'))
        self.widget.probe.setCurrentText('LEDR5')
        QTest.mouseClick(self.widget.input_buttons['SW5'], Qt.MouseButton.LeftButton)
        self.assertEqual(self.widget.simulation.values['LEDR5'], 0)
        QTest.mouseClick(self.widget.step_button, Qt.MouseButton.LeftButton)
        self.assertEqual(self.widget.simulation.values['LEDR5'], 0)
        QTest.mouseClick(self.widget.step_button, Qt.MouseButton.LeftButton)
        self.assertEqual(self.widget.simulation.values['LEDR5'], 1)
        self.assertEqual(self.widget.simulation.cycles, 2)
        self.assertEqual([sample[1]['LEDR5'] for sample in self.widget.waveform.history], [0, 0, 0, 1])
        self.assertEqual(self.widget.simulation.frequency, 50_000_000)
        self.assertAlmostEqual(self.widget.simulation.cycles / self.widget.simulation.frequency, 40e-9)
        self.assertTrue(self.widget.status.isHidden())
        self.assertNotIn('MAX10_CLK1_50', [self.widget.probe.itemText(i) for i in range(self.widget.probe.count())])
        self.widget.reset()
        self.assertEqual(self.widget.simulation.cycles, 0)
        self.assertTrue(all(self.widget.simulation.values[f'SW{i}'] == 0 for i in range(10)))
        self.assertTrue(all(self.widget.simulation.values[f'LEDR{i}'] == 0 for i in range(10)))
        self.assertEqual(len(self.widget.waveform.history), 1)

    def test_all_ports_is_optional_and_dependencies_are_cycle_safe(self):
        self.widget.set_source((ROOT / 'tests/fixtures/digital/de10_switch_led.ckt').read_text())
        self.assertFalse(self.widget.all_ports.isChecked())
        self.assertNotIn('SW9', self.widget.waveform.traces)
        self.widget.all_ports.setChecked(True)
        self.assertIn('SW9', self.widget.waveform.traces)
        self.assertIn('LEDR9', self.widget.waveform.traces)
        self.widget.all_ports.setChecked(False)
        self.assertNotIn('SW9', self.widget.waveform.traces)
        self.widget.set_source(COUNTER)
        self.widget.probe.setCurrentText('count')
        self.assertEqual(self.widget.waveform.traces, ('count', 'a'))

    def test_profile_switch_resets_and_literal_ooc_has_no_hidden_sync(self):
        source = (ROOT / 'tests/fixtures/digital/de10_switch_led.ckt').read_text()
        self.widget.set_source(source)
        self.widget.set_input('SW0', 1)
        self.widget.profile.setCurrentIndex(0)
        self.assertEqual(self.widget.simulation.values['SW0'], 0)
        self.widget.set_input('SW0', 1)
        self.assertEqual(self.widget.simulation.values['LEDR0'], 1)
        self.widget.set_source(source)
        self.assertEqual(self.widget.profile.currentData(), 'ooc')
        self.assertEqual(self.widget.simulation.values['SW0'], 0)

    def test_run_matches_elapsed_time_at_all_four_speed_settings(self):
        base = perf_counter() + 60
        with patch('circuitlab.viewer.digital.perf_counter', return_value=base) as clock:
            for percent, expected in ((25, 2), (50, 4), (75, 6), (100, 8)):
                with self.subTest(percent=percent):
                    self.widget.set_source(COUNTER)
                    self.widget.set_input('a', 1)
                    action = next(action for action in self.widget.speed_actions.actions()
                                  if action.data() == percent)
                    action.trigger()
                    self.assertEqual(self.widget.speed_button.text(), f'Speed: {percent}%')
                    clock.return_value = base
                    self.widget.toggle()
                    clock.return_value = base + 1
                    self.widget.advance()
                    self.assertEqual(self.widget.simulation.cycles, expected)
                    self.assertEqual(self.widget.simulation.values['count'], expected % 8)
                    self.assertTrue(self.widget.pace_label.isHidden())
                    self.widget.shutdown()

    def test_low_frequency_accumulates_fractional_cycles_between_timer_ticks(self):
        self.widget.set_source(COUNTER)
        self.widget.set_input('a', 1)
        base = perf_counter() + 60
        with patch('circuitlab.viewer.digital.perf_counter', return_value=base) as clock:
            self.widget.toggle()
            for tick in range(1, 9):
                clock.return_value = base + tick * .033
                self.widget.advance()
                self.assertEqual(self.widget.simulation.cycles, int(tick * .033 * 8))
        self.assertEqual(self.widget.simulation.cycles, 2)
        self.assertEqual(self.widget.simulation.values['count'], 2)

    def test_partial_slow_clock_period_does_not_claim_backend_is_behind(self):
        self.widget.set_source(COUNTER)
        self.widget.set_speed(25)
        base = perf_counter() + 60
        with patch('circuitlab.viewer.digital.perf_counter', return_value=base) as clock:
            self.widget.toggle()
            clock.return_value = base + .25  # Half a cycle at the selected 2 cycles/s.
            self.widget.advance()
            self.assertEqual(self.widget.simulation.cycles, 0)
            self.assertTrue(self.widget.pace_label.isHidden())

    def test_speed_change_preserves_prior_elapsed_time_state_and_history(self):
        self.widget.set_source(COUNTER)
        self.widget.set_input('a', 1)
        history = list(self.widget.waveform.history)
        base = perf_counter() + 60
        with patch('circuitlab.viewer.digital.perf_counter', return_value=base) as clock:
            self.widget.toggle()
            clock.return_value = base + .5
            self.widget.set_speed(50)
            self.assertEqual(self.widget.simulation.cycles, 0)
            self.assertEqual(list(self.widget.waveform.history), history)
            self.assertEqual(self.widget.simulation.values['a'], 1)
            clock.return_value = base + 1
            self.widget.advance()
            self.assertEqual(self.widget.simulation.cycles, 6)  # 4 at 100%, then 2 at 50%.
            self.assertEqual(self.widget.simulation.values['count'], 6)
            self.assertEqual(self.widget.waveform.history[-1][0], 6)
            self.assertTrue(self.widget.timer.isActive())
            self.assertEqual(self.widget.source, COUNTER)

    def test_pause_excludes_paused_time_and_step_and_reset_are_exact(self):
        self.widget.set_source(COUNTER)
        self.widget.set_input('a', 1)
        base = perf_counter() + 60
        with patch('circuitlab.viewer.digital.perf_counter', return_value=base) as clock:
            self.widget.toggle()
            self.assertEqual(self.widget.run_button.text(), 'Pause')
            clock.return_value = base + .5
            self.widget.toggle()
            self.assertEqual(self.widget.simulation.cycles, 4)
            self.assertFalse(self.widget.timer.isActive())
            clock.return_value = base + 100
            self.widget.advance()
            self.assertEqual(self.widget.simulation.cycles, 4)
            self.widget.toggle()
            clock.return_value = base + 100.5
            self.widget.advance()
            self.assertEqual(self.widget.simulation.cycles, 8)
            self.widget.step()
            self.assertEqual(self.widget.simulation.cycles, 9)
        self.assertFalse(self.widget.timer.isActive())
        self.assertEqual(self.widget.simulation.values['count'], 1)
        self.widget.reset()
        self.assertEqual(self.widget.simulation.cycles, 0)
        self.assertEqual(self.widget.simulation.values['count'], 0)
        self.assertEqual(self.widget.simulation.values['a'], 0)
        self.assertEqual(len(self.widget.waveform.history), 1)
        self.assertFalse(self.widget.timer.isActive())
        self.assertTrue(self.widget.status.isHidden())

    def test_pause_preserves_partial_cycle(self):
        self.widget.set_source(COUNTER)
        base = perf_counter() + 60
        with patch('circuitlab.viewer.digital.perf_counter', return_value=base) as clock:
            self.widget.toggle()
            clock.return_value = base + .0625  # Half an 8 Hz cycle.
            self.widget.toggle()
            self.assertEqual(self.widget.simulation.cycles, 0)
            clock.return_value = base + 10
            self.widget.toggle()
            clock.return_value = base + 10.0625
            self.widget.advance()
            self.assertEqual(self.widget.simulation.cycles, 1)

    def test_running_input_changes_take_effect_after_due_old_input_cycles(self):
        self.widget.set_source(COUNTER)
        base = perf_counter() + 60
        with patch('circuitlab.viewer.digital.perf_counter', return_value=base) as clock:
            self.widget.toggle()
            clock.return_value = base + .5
            self.widget.set_input('a', 1)
            self.assertEqual(self.widget.simulation.cycles, 4)
            self.assertEqual(self.widget.simulation.values['count'], 0)
            clock.return_value = base + 1
            self.widget.advance()
            self.assertEqual(self.widget.simulation.cycles, 8)
            self.assertEqual(self.widget.simulation.values['count'], 4)

    def test_clock_without_frequency_allows_step_but_not_realtime_run(self):
        self.widget.set_source(COUNTER.replace('clock(clk,8Hz)', 'clock(clk)'))
        self.assertIsNotNone(self.widget.simulation)
        self.assertIsNone(self.widget.simulation.frequency)
        self.assertFalse(self.widget.run_button.isEnabled())
        self.assertFalse(self.widget.speed_button.isEnabled())
        self.assertTrue(self.widget.step_button.isEnabled())
        self.widget.toggle()
        self.assertFalse(self.widget.timer.isActive())
        self.widget.step()
        self.assertEqual(self.widget.simulation.cycles, 1)

    def test_slow_backend_has_bounded_work_and_honest_lag_indicator(self):
        self.widget.set_source(COUNTER)
        base = perf_counter() + 60
        with patch('circuitlab.viewer.digital.perf_counter', return_value=base) as clock:
            self.widget.toggle()
            clock.return_value = base + .25
            with patch.object(self.widget.simulation, 'advance', return_value=0) as advance:
                self.widget.advance()
                advance.assert_called_once()
                args, kwargs = advance.call_args
                self.assertEqual(args[0], 2)
                self.assertAlmostEqual(kwargs['deadline'], base + .25 + RUN_WORK_SECONDS)
            self.assertEqual(self.widget.simulation.cycles, 0)
            self.assertFalse(self.widget.pace_label.isHidden())
            self.assertEqual(self.widget.pace_label.text(), 'Behind target')
            self.assertIn('0.25 s', self.widget.pace_label.toolTip())
            self.widget.advance()
            self.assertEqual(self.widget.simulation.cycles, 2)
            self.assertTrue(self.widget.pace_label.isHidden())

    def test_probe_history_limit_and_paint(self):
        self.widget.set_source(COUNTER)
        self.widget.probe.setCurrentText('count')
        self.widget.set_input('a', 1)
        for _ in range(HISTORY_POINTS + 8):
            self.widget.simulation.step()
            self.widget.waveform.sample(self.widget.simulation.cycles, self.widget.simulation.values)
        self.widget._refresh()
        self.assertEqual(len(self.widget.waveform.history), HISTORY_POINTS)
        self.assertEqual(self.widget.waveform.history[0][0], 9)
        self.assertEqual(self.widget.waveform.history[-1][0], HISTORY_POINTS + 8)
        self.assertIn('count', self.widget.waveform.traces)
        self.assertEqual(self.widget.waveform.traces[0], 'count')
        self.assertNotIn('clk', self.widget.waveform.traces)
        self.widget.resize(900, 720)
        self.widget.show()
        self.app.processEvents()
        self.assertFalse(self.widget.grab().isNull())
        self.assertEqual(self.widget.source, COUNTER)

    def test_invalid_and_empty_sources_clear_running_values(self):
        self.show_source(COUNTER)
        self.widget.toggle()
        self.widget.set_source('chip broken')
        self.assertIsNone(self.widget.simulation)
        self.assertFalse(self.widget.timer.isActive())
        self.assertFalse(self.widget.input_buttons)
        self.assertFalse(self.widget.output_labels)
        self.assertFalse(self.widget.port_view.values)
        self.assertFalse(self.widget.waveform.history)
        self.assertFalse(self.widget.run_button.isEnabled())
        self.assertEqual(self.events[-1], {})
        self.assertTrue(self.widget.status.isVisible())
        self.assertTrue(self.widget.status.text())
        self.widget.set_source('')
        self.assertEqual(self.widget.status.text(), '')
        self.assertTrue(self.widget.status.isHidden())

    def test_source_reload_and_runtime_failure_clear_old_values(self):
        self.show_source(COUNTER)
        self.widget.set_input('a', 1)
        self.widget.step()
        self.widget.set_source(COUNTER)
        self.assertEqual(self.widget.simulation.cycles, 0)
        self.assertEqual(self.widget.simulation.values['count'], 0)
        with patch.object(self.widget.simulation, 'step', side_effect=CircuitError('Stopped test simulation')):
            self.widget.step()
        self.assertIsNone(self.widget.simulation)
        self.assertFalse(self.widget.waveform.history)
        self.assertEqual(self.events[-1], {})
        self.assertIn('Stopped test simulation', self.widget.status.text())
        self.assertTrue(self.widget.status.isVisible())

    def test_run_sets_live_objects_aside_from_the_collector_and_pause_returns_them(self):
        import gc
        self.widget.set_source(COUNTER)
        self.assertEqual(self.widget.timer.timerType(), Qt.TimerType.PreciseTimer)
        before = gc.get_freeze_count()
        self.widget.toggle()
        self.assertTrue(self.widget.timer.isActive())
        self.assertGreater(gc.get_freeze_count(), before)
        self.widget.toggle()
        self.assertFalse(self.widget.timer.isActive())
        self.assertEqual(gc.get_freeze_count(), 0)

    def test_shutdown_stops_pending_run_timer(self):
        self.widget.set_source(COUNTER)
        self.widget.toggle()
        self.widget.shutdown()
        QTest.qWait(50)
        self.assertEqual(self.widget.simulation.cycles, 0)
        self.assertFalse(self.widget.timer.isActive())
        self.assertEqual(self.widget.run_button.text(), 'Run')
