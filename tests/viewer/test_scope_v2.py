"""Oscilloscope v2 behaviour: acquisition, trigger, display, errors, layout and channels (Qt)."""

import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PySide6.QtCore import QEventLoop, QPoint, QPointF, QTimer, Qt
from PySide6.QtGui import QFontDatabase, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

from circuitlab.language.compiler import compile_circuit
from circuitlab.math.nonlinear import SimulationCancelled
from circuitlab.model.graph import CircuitError
from circuitlab.tooling.session import CircuitSession
from circuitlab.viewer import scope as scope_module
from circuitlab.viewer import scope_model as sm
from circuitlab.viewer.scope import (
    BatchControl, Oscilloscope, ScopeSidebar, Waveform, format_error, sample_batch,
)
from circuitlab.viewer.widgets import STYLESHEET

ROOT = Path(__file__).resolve().parents[2]
AC = "battery test { Vrms=2; phaseV=30; f=1k; wire=vin; }\nmain { series { R1=1k; } }"
RC_AC = "f=1k;\nV1(1 Vrms) between(vin,0);\nR1(1k) between(vin,out);\nC1(159n) between(out,0);"
RC_DC = "V1(5) between(vin,0);\nR1(1k) between(vin,out);\nC1(1u) between(out,0);"
SMALL = "f=1k;\nV1(70.71068mV) between(vin,0);\nR1(1k) between(vin,out);\nR2(1k) between(out,0);"
RAILS = ("Vsignal(1V) between(input, 0);\nRl(1k) between(out,0);\n"
         "main {\n op1(input, out, out, railp, railn);\n analog op1 { %s }\n}")
_CACHE = {}


class StubSimulation:
    """Stands in for a TimeDomain in sample_batch: every sample costs `cost` seconds of wall time."""

    nodes = ("out",)

    def __init__(self, cost=0.0):
        self.cost, self.time = cost, 0.0

    def advance(self, cancel=None):
        until = time.perf_counter() + self.cost
        while time.perf_counter() < until:
            pass
        self.time += 1e-5
        return np.zeros(1)


def load_example(relative):
    if relative not in _CACHE:
        session = CircuitSession()
        session.load(ROOT / relative)
        session.compile("auto")
        _CACHE[relative] = session.drawing
    return _CACHE[relative]


class ScopeCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.scopes = []

    def tearDown(self):
        for scope in self.scopes:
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

    def make(self, source=None, *, compact=False, size=(820, 520), show=True, circuit=None, **kwargs):
        scope = Oscilloscope(compact=compact, **kwargs)
        self.scopes.append(scope)
        scope.resize(*size)
        if circuit is None and source is not None:
            circuit = compile_circuit(source)
        if circuit is not None:
            scope.set_circuit(circuit)
        if show:
            scope.show()
        self.app.processEvents()
        return scope

    def collect(self, scope, count=1):
        for _ in range(count):
            if scope.pending is None:
                scope.advance()
            if scope.pending is None:
                return
            scope.pending[1].result(timeout=20)
            scope.advance()

    def run_until(self, scope, sim_time, limit=4000):
        if not scope.timer.isActive():
            scope.toggle()
        ticks = 0
        while scope.simulation is not None and scope.simulation.time < sim_time and ticks < limit:
            self.collect(scope)
            ticks += 1
            if not scope.timer.isActive():
                break

    def pause_and_collect(self, scope):
        scope.pause()
        if scope.pending:
            scope.pending[1].result(timeout=20)
        scope.finish_batch()

    def wait_for(self, predicate, timeout=5.0):
        until = time.monotonic() + timeout
        while not predicate() and time.monotonic() < until:
            QTest.qWait(10)
        return predicate()

    def run_loop(self, ms):
        """Run a real event loop, as the application does. QTest.qWait is no stand-in when the
        worker's speed matters: it keeps the GIL while it sleeps (the worker then only runs
        while a GUI slot gives the GIL up) and serves events only every 10 ms."""
        loop = QEventLoop()
        QTimer.singleShot(ms, loop.quit)
        loop.exec()


# --------------------------------------------------------------------------- acquisition

class AcquisitionTest(ScopeCase):
    def test_batches_are_time_budgeted_with_twelve_sample_floor(self):
        from circuitlab.math.nonlinear import TimeDomain
        simulation = TimeDomain(compile_circuit(RC_AC), 1e-5)
        self.assertEqual(len(sample_batch(StubSimulation(), BatchControl(budget_s=0.0)).times), 12)
        result = sample_batch(simulation, BatchControl(budget_s=0.05))
        self.assertGreater(len(result.times), 12)
        self.assertTrue(np.all(np.diff(result.times) > 0))
        self.assertEqual(result.voltages.shape, (len(result.times), len(simulation.nodes)))
        stopped = BatchControl()
        stopped.set()
        self.assertEqual(len(sample_batch(simulation, stopped).times), 0)
        self.assertGreaterEqual(len(sample_batch(StubSimulation(), Event()).times), 12)   # plain Event works
        capped = BatchControl(budget_s=10.0, max_samples=50)
        self.assertEqual(len(sample_batch(simulation, capped).times), 50)

    def test_sample_floor_gives_way_after_one_full_budget(self):
        # At 3 ms per sample the twelve-sample floor would hold every batch, and the GUI, for 36 ms.
        for budget in (0.0, sm.MIN_BATCH_BUDGET_S, sm.BATCH_BUDGET_S):
            result = sample_batch(StubSimulation(0.003), BatchControl(budget_s=budget))
            self.assertTrue(1 <= len(result.times) <= 5, len(result.times))
        self.assertGreaterEqual(len(sample_batch(StubSimulation(0.003), BatchControl(budget_s=0.03)).times), 6)
        self.assertEqual(len(sample_batch(StubSimulation(0.05), BatchControl(budget_s=0.0)).times), 1)

    def measure_throughput(self, scope, circuit, ms=1500):
        """(samples/s under a real event loop, bare engine steps/s, the budget of every tick)."""
        from circuitlab.math.nonlinear import TimeDomain

        # The raw engine speed on this machine right now, the slower of a reading on each side of
        # the run (the target scales with it, so a loaded or throttled machine does not fail a
        # scope doing its job).
        def engine_rate():
            raw = TimeDomain(circuit, 1e-5, method="bdf2")
            began, steps = time.perf_counter(), 0
            while time.perf_counter() - began < 0.3:
                raw.advance()
                steps += 1
            return steps / (time.perf_counter() - began)

        budgets = []
        judge = scope.budget.next_budget

        def recording(*args):
            budgets.append(judge(*args))
            return budgets[-1]

        before = engine_rate()
        scope.budget.next_budget = recording
        scope.toggle()
        self.run_loop(300)
        del budgets[:]
        start_rows, start_wall = len(scope.history), time.perf_counter()
        self.run_loop(ms)
        rate = (len(scope.history) - start_rows) / (time.perf_counter() - start_wall)
        scope.pause()
        return rate, min(before, engine_rate()), list(budgets)

    def test_event_loop_throughput_beats_baseline(self):
        circuit = load_example("tests/fixtures/rc_lowpass.ckt")
        rate, engine, budgets = self.measure_throughput(self.make(circuit=circuit), circuit)
        detail = (f"{rate:.0f} samples/s, engine {engine:.0f}/s, budget median "
                  f"{1e3 * sorted(budgets)[len(budgets) // 2]:.1f} ms over {len(budgets)} ticks")
        # A full budget is 12 ms of every 16 ms frame; with the GIL shared with the GUI thread
        # that comes to about half of what the bare engine does at the same moment (measured:
        # 39 to 72%), and to 9 to 14% with the budget held at its 2 ms floor. The old scope was
        # capped at 12 samples / 35 ms = 343/s however fast the engine; spec target >= 800/s.
        self.assertGreaterEqual(rate, 0.25 * engine, detail)
        # Nor does the timer's own irregularity pin the budget at its floor (measured: at most 1%
        # of the ticks there, also in a process Windows throttles; the old controller: 86 to 100%
        # there, which the rate above does not show, the sample floor then filling the frame).
        self.assertLess(sum(budget <= sm.MIN_BATCH_BUDGET_S for budget in budgets), 0.5 * len(budgets), detail)

    def test_hidden_scope_throttles_but_keeps_running(self):
        host = QWidget()
        host.setStyleSheet(STYLESHEET)
        layout = QVBoxLayout(host)
        sidebar = ScopeSidebar(QLabel("schematic"))
        layout.addWidget(sidebar)
        host.resize(1100, 520)
        sidebar.set_open(True)
        host.show()
        scope = sidebar.scope
        self.scopes.append(scope)
        try:
            sidebar.set_circuit(compile_circuit(RC_AC))
            scope.toggle()
            QTest.qWait(100)
            self.assertEqual(scope.timer.interval(), sm.FRAME_INTERVAL_MS)
            simulation = scope.simulation
            sidebar.set_open(False)
            self.assertTrue(self.wait_for(lambda: scope.timer.interval() == sm.HIDDEN_FRAME_INTERVAL_MS, 2))
            self.assertTrue(self.wait_for(lambda: scope.stop_batch.budget_s == sm.HIDDEN_BATCH_BUDGET_S, 2))
            self.assertTrue(scope.timer.isActive())
            self.assertIs(scope.simulation, simulation)
            sidebar.set_open(True)
            self.app.processEvents()
            self.assertEqual(scope.timer.interval(), sm.FRAME_INTERVAL_MS)
        finally:
            host.close()
            host.deleteLater()

    def test_pause_collects_in_flight_batch_through_event_loop(self):
        scope = self.make(RC_AC)
        scope.toggle()
        QTest.qWait(100)
        scope.pause()
        QTest.qWait(100)
        self.assertIsNone(scope.pending)
        self.assertEqual(scope.buffer.last_time, scope.simulation.time)
        self.assertEqual(scope.run.text(), "Resume")

    def test_step_box_applies_on_editing_finished_not_each_keystroke(self):
        scope = self.make(RC_DC)
        scope.toggle()
        self.pause_and_collect(scope)
        simulation = scope.simulation
        calls = []
        original = simulation.reconfigure

        def counting(*args, **kwargs):
            calls.append(args)
            return original(*args, **kwargs)

        with patch.object(simulation, "reconfigure", counting):
            scope.step.setFocus()
            scope.step.selectAll()
            QTest.keyClicks(scope.step, "25")
            self.assertEqual(calls, [])
            QTest.keyClick(scope.step, Qt.Key.Key_Return)
        self.assertEqual(len(calls), 1)
        self.assertAlmostEqual(scope.simulation.step, 25e-6)
        self.assertFalse(scope.step_auto)

    def test_restamp_waits_for_worker_and_applies_newest_edit_only(self):
        source = "V1(5) between(vin,0);\nP1(10k,25%) between(vin,out,0);\nC1(1u) between(out,0);"
        scope = self.make(source)
        scope.toggle()
        self.pause_and_collect(scope)
        started, release = Event(), Event()
        calls = []

        def held(simulation, stop):
            started.set()
            release.wait(5)
            return sample_batch(simulation, stop)

        original = scope.simulation.reconfigure

        def counting(circuit, *args, **kwargs):
            calls.append(circuit)
            return original(circuit, *args, **kwargs)

        try:
            with patch.object(scope.simulation, "reconfigure", counting), \
                    patch("circuitlab.viewer.scope.sample_batch", held):
                scope.toggle()
                self.assertTrue(started.wait(2))
                first = compile_circuit(source.replace("25%", "50%"))
                newest = compile_circuit(source.replace("25%", "75%"))
                scope.set_circuit(first, preserve_state=True)
                scope.set_circuit(newest, preserve_state=True)
                self.assertEqual(calls, [])
                release.set()
                self.assertTrue(self.wait_for(lambda: calls, 2))
            self.assertEqual(calls, [newest])
        finally:
            release.set()

    def test_view_only_actions_never_restamp(self):
        scope = self.make(load_example("tests/fixtures/rc_lowpass.ckt").__class__ and None,
                          circuit=load_example("tests/fixtures/rc_lowpass.ckt"), compact=True, size=(330, 520))
        scope.toggle()
        self.collect(scope, 3)
        simulation = scope.simulation
        calls = []
        original = simulation.reconfigure

        def counting(*args, **kwargs):
            calls.append(args)
            return original(*args, **kwargs)

        with patch.object(simulation, "reconfigure", counting):
            scope.volts_per_div.setCurrentIndex(scope.volts_per_div.currentIndex() + 1)
            scope.auto_voltage.click()
            scope.auto_voltage.click()
            scope.coupling.click()
            scope.coupling.click()
            scope.trigger_source.setCurrentText("CH1 ↓")
            scope.trigger_level.setValue(0.1)
            scope.trigger_source.setCurrentText("Sync")
            scope.set_advanced_visible(True)
            scope.set_advanced_visible(False)
            scope.time_unit.setCurrentText("ms")
            scope.channel_buttons["ch2"].click()
            scope.channel_buttons["ch1"].click()
            self.collect(scope, 2)
            self.assertEqual(calls, [])
            self.assertTrue(scope.timer.isActive())
            self.assertEqual(scope.run.text(), "Pause")
            self.pause_and_collect(scope)
            scope.time_div.setCurrentIndex(scope.time_div.currentIndex() - 2)
            scope.time_div.setCurrentIndex(scope.time_div.currentIndex() + 1)
            self.assertTrue(scope.refresh_simulation())
        self.assertEqual(calls, [])
        self.assertEqual(scope.message.text(), "")
        self.assertIs(scope.simulation, simulation)


# --------------------------------------------------------------------------- errors & lifecycle

class ErrorsTest(ScopeCase):
    def test_worker_exception_pauses_keeps_partial_samples_and_reports(self):
        scope = self.make(RC_AC)
        scope.toggle()
        self.collect(scope)
        before = len(scope.history)
        original = scope.simulation.advance
        count = {"n": 0}

        def failing(*args, **kwargs):
            count["n"] += 1
            if count["n"] > 5:
                raise RuntimeError("boom")
            return original(*args, **kwargs)

        with patch.object(scope.simulation, "advance", failing):
            for _ in range(5):
                if scope.pending is None:
                    break
                scope.pending[1].result(timeout=10)
                scope.advance()
        self.assertFalse(scope.timer.isActive())
        self.assertEqual(scope.run.text(), "Resume")
        self.assertIn("Internal error: RuntimeError: boom", scope.message.text())
        self.assertGreater(len(scope.history), before)
        self.assertTrue(scope.message.isVisibleTo(scope))

    def test_assertion_errors_are_not_swallowed(self):
        scope = self.make(RC_DC)
        scope.toggle()
        self.pause_and_collect(scope)
        with patch.object(scope.simulation, "reconfigure", side_effect=AssertionError("sentinel")):
            with self.assertRaises(AssertionError):
                scope.set_circuit(compile_circuit(RC_DC.replace("1k", "2k")), preserve_state=True)

    def test_circuit_error_mid_batch_keeps_partial_samples_and_marks_stop_time(self):
        scope = self.make(RC_AC)
        scope.toggle()
        self.collect(scope)
        original = scope.simulation.advance
        count = {"n": 0}

        def failing(*args, **kwargs):
            count["n"] += 1
            if count["n"] > 7:
                raise CircuitError("The built-in nonlinear solver could not advance.", code="NonlinearConvergence")
            return original(*args, **kwargs)

        with patch.object(scope.simulation, "advance", failing):
            for _ in range(2):
                if scope.pending:
                    scope.pending[1].result(timeout=10)
                scope.advance()
        self.assertFalse(scope.timer.isActive())
        self.assertTrue(scope.message.text().startswith("Stopped at t = "))
        self.assertIn("Try a smaller Solver step", scope.message.text())
        self.assertEqual(scope.stop_time, scope.simulation.time)
        self.assertEqual(scope.buffer.last_time, scope.simulation.time)
        self.assertEqual(scope.frame.stop_time, scope.stop_time)

    def test_reconfigure_keyerror_case_restarts_with_message_instead_of_raising(self):
        for running in (True, False):
            with self.subTest(running=running):
                scope = self.make(RAILS % "gain = 100000;")
                scope.toggle()
                self.collect(scope)
                if not running:
                    self.pause_and_collect(scope)
                scope.set_circuit(compile_circuit(RAILS % "output.max = vplus;"), preserve_state=True)
                if running:
                    if scope.pending:
                        scope.pending[1].result(timeout=10)
                    scope.refresh_simulation()
                self.assertIsNone(scope.simulation)
                self.assertIn("Restart the oscilloscope", scope.message.text())
                self.assertEqual(scope.run.text(), "Run")
                scope.toggle()
                self.collect(scope)
                self.assertIsNotNone(scope.simulation)

    def test_error_hint_matches_error_code(self):
        self.assertIn("smaller Solver step", format_error(CircuitError("x", code="NonlinearConvergence"), 0.01))
        self.assertIn("common-mode range", format_error(CircuitError("x", code="CommonModeRange"), 0.01))
        self.assertIn("5 s of CPU time", format_error(CircuitError("x", code="SolverTimeout"), 0.01))
        plain = format_error(CircuitError("Bad math.", code="MathState"), 0.0125)
        self.assertEqual(plain, "Stopped at t = 12.50 ms: Bad math.")
        self.assertEqual(format_error(ValueError("v"), 0.001), "Stopped at t = 1.000 ms: Internal error: ValueError: v")

    def test_solver_watchdog_reports_solver_timeout(self):
        scope = self.make(RC_AC)
        scope.toggle()
        self.collect(scope)
        self.pause_and_collect(scope)
        ticks = {"t": 0.0}

        def fake_clock():
            ticks["t"] += 10.0
            return ticks["t"]

        def spinning(*args, cancel=None, **kwargs):
            while not cancel.is_set():
                time.sleep(0.001)
            raise SimulationCancelled()

        with patch.object(scope_module, "SAMPLE_CLOCK", fake_clock), \
                patch.object(scope.simulation, "advance", spinning):
            scope.toggle()
            scope.pending[1].result(timeout=10)
            scope.advance()
        self.assertFalse(scope.timer.isActive())
        self.assertIn("5 s of CPU time", scope.message.text())

    def test_batch_control_never_times_out_before_arming(self):
        control = BatchControl()
        self.assertEqual(control.sample_deadline, math.inf)
        self.assertFalse(control.is_set())
        control.arm_sample()            # armed on this thread...
        control.sample_deadline = -1.0  # ...and already past its deadline
        self.assertTrue(control.is_set())
        self.assertTrue(control.timed_out)
        other = BatchControl()
        other.worker_ident = -1         # a different thread's watchdog never fires here
        other.sample_deadline = -1.0
        self.assertFalse(other.is_set())

    def test_shutdown_is_idempotent_and_run_after_shutdown_is_ignored(self):
        scope = self.make(RC_AC)
        scope.toggle()
        self.collect(scope)
        scope.shutdown()
        scope.shutdown()
        self.assertFalse(scope.timer.isActive())
        self.assertIsNone(scope.pending)
        rows = len(scope.history)
        scope.toggle()
        scope.advance()
        scope.single_capture()
        scope.autoset_now()
        self.assertFalse(scope.timer.isActive())
        self.assertIsNone(scope.pending)
        self.assertEqual(len(scope.history), rows)
        self.assertFalse(scope.run.isEnabled())

    def test_failed_live_compile_parks_simulation_and_resumes_on_fix(self):
        scope = self.make(RC_AC)
        scope.toggle()
        self.collect(scope, 2)
        simulation = scope.simulation
        scope.set_circuit(None, preserve_state=True)
        self.assertTrue(scope.parked)
        self.assertFalse(scope.isHidden())
        self.assertFalse(scope.timer.isActive())
        self.assertFalse(scope.run.isEnabled())
        self.assertIs(scope.simulation, simulation)
        self.assertTrue(any("last good run" in badge for badge in scope.waveform.badge_texts()))
        scope.set_circuit(compile_circuit(RC_AC.replace("R1(1k)", "R1(2k)")), preserve_state=True)
        self.assertFalse(scope.parked)
        # Resumes as soon as the in-flight batch (if any) is collected and the edit restamped.
        self.assertTrue(self.wait_for(scope.timer.isActive, 2))
        self.assertTrue(scope.run.isEnabled())
        elapsed = scope.buffer.last_time
        self.collect(scope, 2)
        self.assertGreater(scope.buffer.last_time, elapsed)
        self.assertEqual(next(p.value for p in scope.simulation.circuit.components if p.name == "R1"), 2000)

    def test_plain_set_circuit_none_clears_a_parked_run(self):
        scope = self.make(RC_AC)
        scope.toggle()
        self.collect(scope, 2)
        scope.set_circuit(None, preserve_state=True)
        self.assertTrue(scope.parked)
        scope.set_circuit(None, preserve_state=True)          # another failed edit: stays parked
        self.assertTrue(scope.parked)
        scope.set_circuit(None)                               # another file, explicit compile, ...
        self.assertFalse(scope.parked)
        self.assertIsNone(scope.simulation)
        self.assertEqual(scope.buffer.count, 0)
        self.assertTrue(scope.isHidden())
        self.assertTrue(scope.run.isEnabled())

    def test_parked_run_never_leaks_into_another_file(self):
        from circuitlab.viewer.window import ViewerWindow
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        broken = RC_AC.replace("C1(159n) between(out,0);", "C1(159n) between(out,;")
        a, b = Path(directory.name) / "a.ckt", Path(directory.name) / "b.ckt"
        a.write_text(RC_AC, encoding="utf-8")
        b.write_text(broken, encoding="utf-8")
        window = ViewerWindow()
        window.show()
        try:
            window.open_path(a)
            window.scope_toggle.click()
            self.app.processEvents()
            scope = window.scope
            self.run_until(scope, 3e-3)
            self.assertGreater(scope.simulation.time, 2e-3)
            a.write_text(broken, encoding="utf-8")
            window.refresh_from_editor(str(a))
            self.assertTrue(scope.parked)
            window.open_from_editor(str(b))                   # a different (broken) file
            self.assertFalse(scope.parked)
            self.assertIsNone(scope.simulation)
            self.assertEqual(scope.buffer.count, 0)
            b.write_text(RC_AC.replace("R1(1k)", "R1(5k)"), encoding="utf-8")
            window.refresh_from_editor(str(b))                # B fixed in the IDE
            self.assertFalse(scope.parked)
            # B starts its own run (or waits for Run); it never continues A's.
            self.assertTrue(scope.simulation is None or scope.simulation.time < 1e-3)
            self.assertTrue(scope.buffer.count == 0 or scope.buffer.first_time < 1e-3)
        finally:
            window.placement_dirty = False
            window.close()
            window.deleteLater()
            self.app.processEvents()

    def test_park_requests_without_simulation_restart_and_hide(self):
        scope = self.make(RC_AC)
        scope.set_circuit(None, preserve_state=True)
        self.assertFalse(scope.parked)
        self.assertTrue(scope.isHidden())
        from circuitlab.viewer.window import ViewerWindow
        directory = TemporaryDirectory()
        try:
            path = Path(directory.name) / "scope.ckt"
            path.write_text(RC_AC, encoding="utf-8")
            window = ViewerWindow()
            window.show()
            window.open_path(path)
            window.scope_toggle.click()
            self.app.processEvents()
            window.scope.toggle()
            self.collect(window.scope)
            simulation = window.scope.simulation
            path.write_text(RC_AC.replace("R1(1k)", "R1(1k"), encoding="utf-8")
            window.open_path(path, show_errors=False, preserve_scope=True)
            self.assertTrue(window.scope.parked)
            self.assertIs(window.scope.simulation, simulation)
            path.write_text(RC_AC.replace("R1(1k)", "R1(3k)"), encoding="utf-8")
            window.open_path(path, show_errors=False, preserve_scope=True)
            self.assertFalse(window.scope.parked)
            self.assertTrue(window.scope.timer.isActive())
            path.write_text("", encoding="utf-8")
            window.open_path(path, show_errors=False, preserve_scope=True)
            self.assertIsNone(window.scope.simulation)
            self.assertTrue(window.scope.isHidden())
            window.placement_dirty = False
            window.close()
            window.deleteLater()
            self.app.processEvents()
        finally:
            directory.cleanup()


# --------------------------------------------------------------------------- display

class DisplayTest(ScopeCase):
    def test_triggered_display_is_stationary_across_frames(self):
        scope = self.make(AC)
        self.run_until(scope, 3e-3)     # first complete sweep: sync at 0.75 ms + 1.8 ms
        phases = []
        for _ in range(8):
            self.collect(scope)
            sweep = scope.frame.sweep
            if sweep is not None and sweep.triggered:
                phases.append((sweep.t_ref * 1000) % 1.0)
        self.assertGreaterEqual(len(phases), 5)
        for phase in phases:
            self.assertAlmostEqual(phase, phases[0], delta=1e-9)

    def test_time_axis_does_not_rescale_while_filling(self):
        scope = self.make(AC)
        scope.toggle()
        spans = set()
        for _ in range(10):
            self.collect(scope)
            frame = scope.frame
            self.assertEqual(frame.seconds_per_div, 200e-6)
            spans.add(round((frame.sweep.t1 - frame.sweep.t0) * 1e9))
        self.assertEqual(spans, {2000000})

    def test_sync_zoomed_display_stays_triggered_in_event_loop(self):
        scope = self.make(AC)
        scope.time_div.setCurrentText("20 µs")
        frames = []
        scope.waveform.set_frame = (lambda original: (lambda frame: (frames.append(frame), original(frame))))(
            scope.waveform.set_frame)
        scope.toggle()
        # 1.5 s of wall time on an idle machine; a loaded one may need longer to pass the
        # first complete sweep (sync at 0.75 ms + 0.18 ms) and a few periods after it.
        QTest.qWait(1500)
        self.wait_for(lambda: (scope.buffer.last_time or 0) > 3.5e-3, 10)
        triggered = [f for f in frames if f.sweep is not None and f.sweep.triggered]
        self.assertTrue(triggered)
        first = frames.index(triggered[0])
        self.assertTrue(all(f.sweep.triggered for f in frames[first:] if f.sweep is not None))
        self.assertNotIn("Auto", {f.state for f in frames})

    def test_single_captures_one_sweep_and_pauses(self):
        scope = self.make(AC)
        scope.single.click()
        for _ in range(200):
            if not scope.timer.isActive():
                break
            self.collect(scope)
        self.assertFalse(scope.timer.isActive())
        self.assertEqual(scope.run.text(), "Resume")
        self.assertEqual(scope.frame.state, "Single")
        self.assertTrue(scope.frame.sweep.triggered and scope.frame.sweep.complete)
        self.assertIsNone(scope.trigger.single_after)

    def test_pause_cancels_a_pending_single_so_run_is_continuous(self):
        scope = self.make(AC)
        scope.toggle()
        self.collect(scope, 2)
        scope.single_capture()                   # pressed while running
        self.assertIsNotNone(scope.trigger.single_after)
        scope.toggle()                           # Pause before the capture completes
        self.assertIsNone(scope.trigger.single_after)
        scope.toggle()                           # Run: continuous again
        for _ in range(40):
            self.collect(scope)
        self.assertTrue(scope.timer.isActive())
        self.assertEqual(scope.run.text(), "Pause")
        self.assertNotEqual(scope.frame.state, "Single")

    def test_hidden_scope_completes_single_capture(self):
        scope = self.make(AC)
        scope.hide()
        scope.single_capture()
        for _ in range(200):
            if not scope.timer.isActive():
                break
            self.collect(scope)
        self.assertFalse(scope.timer.isActive())
        self.assertEqual(scope.run.text(), "Resume")
        self.assertEqual(scope._state_label(), "Single")

    def test_normal_mode_holds_last_sweep_when_trigger_lost(self):
        source = "V1(pulse(0, 5, 0.5m, 1u, 1u, 0.2m, 1000)) between(vin,0);\nR1(1k) between(vin,out);\nR2(1k) between(out,0);"
        scope = self.make(source)
        scope.node.setCurrentText("vin")
        scope.trigger_source.setCurrentText("CH1 ↑")
        scope.set_trigger_mode("normal")
        scope.time_div.setCurrentText("100 µs")
        scope.toggle()
        self.assertTrue(self.wait_for(lambda: scope.frame is not None and scope.frame.state == "Trig'd", 5))
        kept = scope.frame.sweep
        # The adaptive timeout is 2.5x the wall time the first trigger took to arrive (about
        # 1.1 s here, longer on a loaded machine), so allow that plus a margin.
        self.assertTrue(self.wait_for(lambda: scope.frame.state == "Waiting",
                                      max(5.0, scope.trig_state.timeout() + 2.0)))
        # The same (only) trigger stays on screen; it may have been shown live while in progress,
        # and an auto level that settles later re-interpolates it within the 1 µs edge.
        self.assertTrue(scope.frame.sweep.triggered)
        self.assertAlmostEqual(scope.frame.sweep.t_ref, kept.t_ref, delta=1e-6)
        self.assertAlmostEqual(scope.frame.sweep.t_ref, 0.5e-3, delta=2e-6)

    def test_ac_coupled_edge_trigger_marker_in_display_coordinates(self):
        scope = self.make(circuit=load_example("examples/advanced/synth/breadboard.ckt"), compact=True, size=(330, 520))
        scope.trigger_source.setCurrentText("CH1 ↑")
        scope.trigger_level.setValue(2.5)
        scope.coupling.setChecked(True)
        self.run_until(scope, 4e-3)
        markers = scope.waveform.marker_positions()
        self.assertIn("T", markers)
        self.assertAlmostEqual(markers["T"][1], markers["1"][1], delta=2)
        self.assertEqual(scope.trigger_level.text().replace(",", "."), "2.500")
        self.assertAlmostEqual(scope.frame.trigger_level, 2.5)

    def test_trigger_level_auto_special_value_and_step_size(self):
        scope = self.make(RC_AC)
        level = scope.trigger_level
        self.assertEqual(scope.trigger_source.currentText(), "Sync")
        self.assertFalse(level.isEnabled())
        self.assertEqual(level.text(), "0° phase")
        width = level.width()
        scope.trigger_source.setCurrentText("CH1 ↑")
        self.assertTrue(level.isEnabled())
        self.assertEqual(level.text(), "Auto")
        self.assertEqual(level.width(), width)
        self.run_until(scope, 3e-3)
        vdiv = scope.waveform.scales["ch1"].volts_per_div
        self.assertAlmostEqual(level.singleStep(), 0.1 * vdiv)
        level.stepBy(1)
        self.assertGreater(level.value(), sm.LEVEL_AUTO)
        self.assertAlmostEqual(level.value(), scope._resolved_level, places=2)
        scope.trigger_level.setValue(0.25)
        scope.trigger_source.setCurrentText("Sync")
        self.assertEqual(level.text(), "0° phase")
        scope.trigger_source.setCurrentText("CH1 ↑")
        self.assertAlmostEqual(level.value(), 0.25)

    def test_header_shows_absolute_time_and_rate(self):
        scope = self.make(AC, compact=True, size=(330, 520))
        scope.toggle()
        QTest.qWait(500)
        header = scope.waveform.header_texts()
        self.assertEqual(len(header), 2)
        self.assertIn("200 µs/div Sync", header[1])
        self.assertRegex(header[1], r"t \d")
        self.assertIn("s/s", header[1])
        self.assertIn("vin", header[0])

    def test_vertical_labels_are_distinct_and_round(self):
        scope = self.make(circuit=load_example("examples/advanced/synth/breadboard.ckt"), compact=True, size=(330, 520))
        self.run_until(scope, 3e-3)
        labels = scope.waveform.axis_label_texts()
        self.assertEqual(labels, ["2.7", "2.5", "2.3", "2.1", "1.9"])
        self.assertEqual(len(set(labels)), len(labels))

    def test_gutter_drag_snaps_to_125_detents(self):
        plot = Waveform()
        plot.resize(520, 350)
        plot.samples.extend((t * 1e-3, math.sin(t / 3)) for t in range(60))
        plot.show()
        self.app.processEvents()
        try:
            start = QPoint(30, round(plot.plot_area().center().y()))
            before = plot.scales["ch1"].volts_per_div
            QTest.mousePress(plot, Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseMove(plot, start + QPoint(0, -30))
            QTest.mouseRelease(plot, Qt.MouseButton.LeftButton, pos=start + QPoint(0, -30))
            after = plot.scales["ch1"].volts_per_div
            self.assertEqual(after, sm.step_125(before, -1))
            self.assertIn(round(after / 10 ** math.floor(math.log10(after)), 6), (1, 2, 5))
        finally:
            plot.close()

    def test_zoomed_trace_crosses_edge_at_correct_x(self):
        plot = Waveform()
        plot.resize(600, 400)
        plot.samples.extend([(0.0, 0.0), (1.0, 10.0)])
        plot.show()
        self.app.processEvents()
        try:
            plot.set_auto_voltage(False)
            scale = plot.scales["ch1"]
            scale.volts_per_div, scale.offset, scale.position_div = 0.1, 0.0, 0.0
            area = plot.plot_area()
            paths = plot.trace_polylines()["ch1"]
            self.assertEqual(len(paths), 1)
            x, y = paths[0][-1]
            # The true line reaches +0.4 V (top edge) at t = 0.04, i.e. 4 % across the plot.
            self.assertAlmostEqual(y, area.top())
            self.assertAlmostEqual(x, area.left() + 0.04 * area.width(), delta=1.0)
        finally:
            plot.close()

    def test_hover_readout_uses_axis_time_unit(self):
        scope = self.make(AC, compact=True, size=(330, 520))
        scope.time_unit.setCurrentText("ns")
        self.run_until(scope, 4e-3)
        area = scope.waveform.plot_area()
        point = QPointF(area.left() + 0.5 * area.width(), area.center().y())
        event = QMouseEvent(QMouseEvent.Type.MouseMove, point, point, Qt.MouseButton.NoButton,
                            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(scope.waveform, event)
        text = scope.waveform.hover_text()
        self.assertTrue(text.startswith("t +0.8"), text)
        self.assertIn(" ms", text.split("│")[0])
        self.assertIn("1: ", text)

    def test_measurement_strip_shows_engineering_values(self):
        # Wide enough for the offscreen fallback font (about twice as wide as Segoe UI).
        scope = self.make(SMALL, compact=True, size=(700, 520))
        scope.node.setCurrentText("vin")
        self.run_until(scope, 5e-3)
        # Paused, the last complete sweep is shown whatever the machine's speed was.
        self.pause_and_collect(scope)
        text = scope.measurements.text()
        self.assertIn("Vpp 200.0 mV", text)
        self.assertIn("f 1.000 kHz", text)

    def test_slow_sweep_in_progress_measures_last_complete_sweep_and_shows_it_dimmed(self):
        # Every sweep counts as slow, as on a loaded machine or a large circuit: the shown sweep
        # is drawn while in progress, yet the strip must read the complete previous sweep.
        with patch.object(sm, "SLOW_SWEEP_WALL_S", 0.0):
            scope = self.make(SMALL, compact=True, size=(700, 520))
            scope.node.setCurrentText("vin")
            scope.node2.setCurrentIndex(scope.node2.findData("out"))
            self.run_until(scope, 5e-3)
            seen = None
            for _ in range(400):
                sweep = scope.frame.sweep
                if (sweep is not None and sweep.triggered and not sweep.complete
                        and scope.trig_state.complete_sweep is not None
                        and scope.buffer.last_time - sweep.t0 < 0.5 * sweep.span):
                    seen = sweep
                    break
                self.collect(scope)
            self.assertIsNotNone(seen, "no in-progress sweep was shown")
            text = scope.measurements.text().replace("&nbsp;", " ")
            self.assertIn("Vpp 200.0 mV", text)
            self.assertIn("f 1.000 kHz", text)
            self.assertNotIn("≈", text.split("<br>")[0])
            self.assertIn("×2.000", text)
            self.assertIn("∠ 0.0°", text)
            # The previous complete sweep is drawn (dimmed) beyond the write point.
            ghosts = scope.waveform.ghost_polylines()
            self.assertTrue(ghosts.get("ch1"))
            area = scope.waveform.plot_area()
            point = QPointF(area.left() + 0.9 * area.width(), area.center().y())
            event = QMouseEvent(QMouseEvent.Type.MouseMove, point, point, Qt.MouseButton.NoButton,
                                Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
            QApplication.sendEvent(scope.waveform, event)
            hover = scope.waveform.hover_text()
            self.assertIn("(prev)", hover)
            self.assertNotIn("1: —", hover)

    def test_autoset_on_ac_circuit_picks_sync_and_default_timebase(self):
        scope = self.make(RC_AC)
        scope.time_div.setCurrentText("5 ms")
        scope.trigger_source.setCurrentText("CH1 ↓")
        self.run_until(scope, 2e-3)
        scope.waveform.scales["ch1"].auto = False
        scope.autoset.click()
        self.assertEqual(scope.timebase.seconds_per_div, 200e-6)
        self.assertEqual(scope.time_div.currentText(), "200 µs")
        self.assertEqual(scope.trigger_source.currentText(), "Sync")
        self.assertTrue(all(s.auto for s in scope.waveform.scales.values()))
        self.assertTrue(scope.timer.isActive())

    def test_autoset_on_multivibrator_picks_edge_trigger_and_period_timebase(self):
        circuit = load_example("examples/advanced/schematics/05_transistor_multivibrator.ckt")
        scope = self.make(circuit=circuit)
        scope.node.setCurrentText("out1")
        scope.step.setValue(5)
        scope.time_div.setCurrentText("10 ms")
        self.run_until(scope, 25e-3)
        start_mode, initial = scope.start_mode.currentData(), scope.initial.currentData()
        simulation = scope.simulation
        scope.autoset.click()
        self.assertEqual(scope.time_div.currentText(), "200 µs")
        self.assertEqual(scope.trigger_source.currentText(), "CH1 ↑")
        self.assertAlmostEqual(scope.step_seconds(), 5e-6)
        self.assertEqual((scope.start_mode.currentData(), scope.initial.currentData()), (start_mode, initial))
        self.assertIs(scope.simulation, simulation)

    def test_default_ch1_and_remembered_choices_survive_set_circuit_none(self):
        breadboard = load_example("examples/advanced/synth/breadboard.ckt")
        scope = self.make(circuit=breadboard, compact=True, size=(330, 520))
        self.assertEqual(scope.node.currentText(), "amp_left")
        self.assertEqual(scope.node2.currentData(), "daisy_audio_out1")
        scope.node.setCurrentText("jack_tip")
        scope.set_circuit(None)
        scope.set_circuit(breadboard)
        self.assertEqual(scope.node.currentText(), "jack_tip")
        scope.set_circuit(compile_circuit(RC_AC))
        self.assertEqual(scope.node.currentText(), "out")

    def test_generated_nets_hidden_by_default_and_shown_by_toggle(self):
        scope = self.make(circuit=load_example("examples/advanced/schematics/NoiseAttenuated.ckt"))
        items = [scope.node.itemText(i) for i in range(scope.node.count())]
        self.assertNotIn("@g1_1", items)
        scope.show_internal.setChecked(True)
        items = [scope.node.itemText(i) for i in range(scope.node.count())]
        self.assertIn("@g1_1", items)
        self.assertEqual(scope.node.currentText(), "output")

    def test_idle_plot_shows_run_hint(self):
        scope = self.make(load_example("tests/fixtures/rc_lowpass.ckt") and None,
                          circuit=load_example("tests/fixtures/rc_lowpass.ckt"))
        self.assertEqual(scope.frame.idle_hint, "Press Run · CH1 out, CH2 vin")
        scope.waveform.grab()


# --------------------------------------------------------------------------- layout

class LayoutTest(ScopeCase):
    def sidebar(self):
        host = QWidget()
        host.setStyleSheet(STYLESHEET)
        layout = QVBoxLayout(host)
        layout.setContentsMargins(0, 0, 0, 0)
        sidebar = ScopeSidebar(QLabel("schematic"))
        layout.addWidget(sidebar)
        host.resize(750 + 330 + sidebar.handleWidth(), 520)
        sidebar.setSizes([750, 330])
        sidebar.set_open(True)
        host.show()
        self.scopes.append(sidebar.scope)
        self.addCleanup(host.deleteLater)
        self.addCleanup(host.close)
        return host, sidebar

    def test_compact_layout_gives_plot_majority_of_height(self):
        host, sidebar = self.sidebar()
        sidebar.set_circuit(load_example("examples/advanced/synth/breadboard.ckt"))
        self.app.processEvents()
        scope = sidebar.scope
        self.assertTrue(all(w.isVisible() for w in (scope.run, scope.single, scope.autoset, scope.node,
                                                    scope.volts_per_div, scope.time_div, scope.trigger_source,
                                                    scope.trigger_level, scope.measurements)))
        self.assertGreaterEqual(scope.waveform.plot_area().height(), 0.55 * 520)

    def test_compact_layout_does_not_reflow_when_badges_or_measurements_change(self):
        host, sidebar = self.sidebar()
        scope = sidebar.scope
        sidebar.set_circuit(compile_circuit(RC_AC))
        self.app.processEvents()
        before = scope.waveform.geometry()
        scope.step.setValue(200)          # manual step → aliasing badge
        scope.toggle()
        self.collect(scope, 3)
        self.app.processEvents()
        self.assertTrue(scope.waveform.badge_texts())
        self.assertIn("CH1/CH2", scope.measurements.text())
        self.assertEqual(scope.waveform.geometry(), before)

    def test_compact_rows_fit_minimum_width(self):
        if not QFontDatabase.families():
            self.skipTest("offscreen Qt has no fonts; run with QT_QPA_FONTDIR to measure widths")
        host, sidebar = self.sidebar()
        scope = sidebar.scope
        sidebar.set_circuit(load_example("examples/advanced/synth/breadboard.ckt"))
        self.app.processEvents()
        self.assertLessEqual(scope.minimumSizeHint().width(), 300)
        scope.resize(322, scope.height())
        self.app.processEvents()
        for widget in (scope.menu_button, scope.coupling, scope.trigger_level, scope.autoset):
            right = widget.mapTo(scope, QPoint(widget.width(), 0)).x()
            self.assertLessEqual(right, scope.width() + 1, widget)

    def test_splitter_minimum_never_clips_compact_controls(self):
        host, sidebar = self.sidebar()
        scope = sidebar.scope
        sidebar.set_circuit(load_example("examples/advanced/synth/breadboard.ckt"))
        self.app.processEvents()
        self.assertGreaterEqual(scope.minimumWidth(), scope.layout().minimumSize().width())
        margins = sidebar.panel.layout().contentsMargins()
        self.assertGreaterEqual(sidebar.panel.minimumWidth(), scope.minimumWidth() + margins.left() + margins.right())
        # Drag the splitter as far as it goes: every control stays whole.
        sidebar.setSizes([2000, 0])
        self.app.processEvents()
        self.assertGreaterEqual(scope.width(), scope.minimumWidth())
        for widget in (scope.menu_button, scope.coupling, scope.trigger_level, scope.node):
            right = widget.mapTo(scope, QPoint(widget.width(), 0)).x()
            self.assertLessEqual(right, scope.width() + 1, widget)
        self.assertGreaterEqual(scope.node.width(), scope.node.minimumSizeHint().width())

    def test_status_line_drops_trigger_before_timebase_and_labels_paused_view_times(self):
        scope = self.make(AC, compact=True, size=(330, 520))
        self.run_until(scope, 4e-3)
        self.pause_and_collect(scope)
        scope.show_whole_run()
        header = scope.waveform.header_texts()[1]
        self.assertIn("Paused · view", header)
        self.assertIn("end ", header)
        advance = scope.waveform.fontMetrics().horizontalAdvance
        parts = scope.waveform._compose().header_left_parts
        right = scope.waveform._compose().header_right
        # Narrow it until something must go: time/div and 'whole run' outlast the trigger text.
        full = advance(scope_module._join_status(parts)) + advance(" · ".join(right)) + 12
        left, kept = scope.waveform.status_line_texts(parts, right, full - 5, advance)
        self.assertIn("/div", left)
        self.assertIn("whole run", left)
        self.assertNotIn("Sync", left)
        self.assertEqual(len(kept), 2)
        left, kept = scope.waveform.status_line_texts(parts, right, advance(left) + 20, advance)
        self.assertIn("/div", left)
        self.assertIn("whole run", left)
        self.assertEqual(len(kept), 1)
        painted_left, _ = scope.waveform.painted_status_line()
        self.assertIn("/div", painted_left)


# --------------------------------------------------------------------------- tier 2

class StepAndStartTest(ScopeCase):
    def test_live_frequency_edit_retunes_auto_step_and_keeps_state(self):
        scope = self.make(AC)
        scope.node.setCurrentText("vin")
        self.run_until(scope, 2e-3)
        elapsed = scope.simulation.time
        scope.set_circuit(compile_circuit(AC.replace("f=1k", "f=100k")), preserve_state=True)
        if scope.pending:
            scope.pending[1].result(timeout=10)
        scope.refresh_simulation()
        self.assertAlmostEqual(scope.step_seconds(), 1e-7)
        self.assertGreaterEqual(scope.simulation.time, elapsed)
        self.assertEqual(scope.time_div.currentText(), "2 µs")
        self.collect(scope, 3)
        times, values = scope.buffer.column("vin")
        recent = values[times > elapsed + 1e-6]
        self.assertAlmostEqual(np.max(np.abs(recent)), 2 * math.sqrt(2), delta=0.01 * 2 * math.sqrt(2))

    def test_paused_time_div_change_is_display_only_until_resume(self):
        scope = self.make(AC)
        self.run_until(scope, 2e-3)
        self.pause_and_collect(scope)
        simulation = scope.simulation
        with patch.object(simulation, "reconfigure", side_effect=AssertionError("paused restamp")):
            scope.time_div.setCurrentText("20 µs")
            self.assertTrue(scope.refresh_simulation())
        self.assertIn("Solver step will change to 1.00 µs on Resume", scope.status.text())
        self.assertAlmostEqual(scope.step_seconds(), 1e-5)
        scope.toggle()
        self.collect(scope)
        self.assertAlmostEqual(scope.simulation.step, 1e-6)

    def test_manual_step_below_twenty_samples_per_period_warns(self):
        scope = self.make(AC)
        scope.step.setValue(100)
        self.assertTrue(any("samples/period — aliasing" in badge for badge in scope.waveform.badge_texts()))

    def test_new_circuit_rederives_step_when_stimulus_changes(self):
        scope = self.make(AC.replace("f=1k", "f=1MHz"))
        self.assertAlmostEqual(scope.step_seconds(), 1e-8)
        scope.set_circuit(compile_circuit(RC_DC))
        self.assertAlmostEqual(scope.step_seconds(), 1e-5)
        self.assertEqual(scope.time_div.currentText(), "1 ms")

    def test_stimulus_signature_stable_between_set_circuit_and_first_batch(self):
        scope = self.make(AC)
        scope.toggle()
        simulation = scope.simulation
        with patch.object(simulation, "reconfigure", side_effect=AssertionError("restamp")):
            self.collect(scope, 3)
        self.assertIs(scope.simulation, simulation)

    def test_auto_start_mode_uses_dc_op_for_driven_and_power_on_for_dc_only(self):
        scope = self.make(circuit=load_example("examples/advanced/synth/breadboard.ckt"))
        scope.toggle()
        self.assertEqual(scope.start_note, "settled bias")
        self.run_until(scope, 1.2e-3)
        times, values = scope.buffer.column("amp_left")
        first_period = values[times <= 1e-3 + 1e-9]
        self.assertEqual(len(first_period), 100)
        self.assertAlmostEqual(float(np.mean(first_period)), 2.5, delta=5e-3)
        dc = self.make(RC_DC)
        dc.toggle()
        self.assertEqual(dc.start_note, "power-on")
        self.assertIn("Start: power-on", dc.status.text())

    def test_dc_op_failure_falls_back_to_zero_state_with_status(self):
        scope = self.make(RC_AC)
        with patch("circuitlab.math.nonlinear.TimeDomain.seed_operating_point",
                   side_effect=CircuitError("no bias", code="NonlinearConvergence")):
            scope.toggle()
        self.assertTrue(scope.timer.isActive())
        self.assertTrue(scope.start_note.startswith("power-on (DC operating point failed: no bias"))
        self.assertIn("DC operating point failed", scope.status.text())

    def test_initial_capacitor_override_applies_after_dc_seed(self):
        from circuitlab.math.nonlinear import TimeDomain
        scope = self.make(RC_AC)
        scope.initial.setCurrentText("C1")
        scope.voltage.setValue(1.5)
        order = []
        seed, initial = TimeDomain.seed_operating_point, TimeDomain.set_initial_voltage
        with patch.object(TimeDomain, "seed_operating_point",
                          lambda self: (order.append("seed"), seed(self))[1]),                 patch.object(TimeDomain, "set_initial_voltage",
                             lambda self, *a: (order.append("initial"), initial(self, *a))[1]):
            scope.toggle()
        self.assertEqual(order, ["seed", "initial"])
        self.assertEqual(scope.start_note, "settled bias")
        self.collect(scope)
        # One 10 µs step of a 159 µs RC from 1.5 V toward the 1.41 V source.
        self.assertAlmostEqual(scope.history[0][1][scope.buffer.index_of("out")], 1.495, delta=0.01)

    def test_initial_capacitor_voltage_applies_after_restart(self):
        scope = self.make(RC_DC)
        scope.toggle()
        self.collect(scope)
        scope.initial.setCurrentText("C1")
        scope.voltage.setValue(2)
        self.assertNotAlmostEqual(scope.simulation.previous_capacitor_voltage[-1], 2)
        scope.reset.click()
        scope.toggle()
        # The first collect may only drain the pre-restart batch (stale, ignored).
        self.collect(scope, 2)
        # First 10 µs step from C1 = 2 V toward 5 V through 1 kΩ: about 2.03 V.
        self.assertAlmostEqual(scope.history[0][1][scope.buffer.index_of("out")], 2.03, delta=0.01)

    def test_scope_defaults_to_bdf2_and_env_override_selects_be(self):
        scope = self.make(RC_AC)
        self.assertEqual(scope.integrator, "bdf2")
        scope.toggle()
        self.assertEqual(scope.simulation.method, "bdf2")
        with patch.dict(os.environ, {"CIRCUITLAB_SCOPE_INTEGRATOR": "be"}):
            other = self.make(RC_AC)
        self.assertEqual(other.integrator, "be")
        self.assertEqual(self.make(RC_AC, integrator="be").integrator, "be")


class ChannelsTest(ScopeCase):
    def test_two_channels_and_math_share_history_without_extra_solving(self):
        scope = self.make(circuit=load_example("tests/fixtures/rc_lowpass.ckt"))
        self.assertEqual(scope.node.currentText(), "out")
        self.assertEqual(scope.node2.currentData(), "vin")
        scope.math_mode.setCurrentIndex(scope.math_mode.findData("b-a"))
        self.run_until(scope, 3e-3)
        self.pause_and_collect(scope)
        rows, simulation = len(scope.history), scope.simulation
        keys = [trace.key for trace in scope.frame.traces]
        self.assertEqual(keys, ["ch1", "ch2", "math"])
        ch1, ch2, math_trace = scope.frame.traces
        np.testing.assert_allclose(math_trace.raw, ch2.raw - ch1.raw)
        self.assertEqual(len(scope.history), rows)
        self.assertEqual(scope.history_nodes, tuple(scope.simulation.nodes))
        self.assertEqual(len(scope.history[-1][1]), len(scope.history_nodes))
        self.assertIs(scope.simulation, simulation)

    def test_two_channels_stack_and_legend_names_both(self):
        scope = self.make(circuit=load_example("examples/advanced/synth/breadboard.ckt"), compact=True, size=(330, 520))
        self.run_until(scope, 3e-3)
        legend = scope.waveform.header_texts()[0]
        self.assertIn("amp_left", legend)
        self.assertIn("daisy_audio_out1", legend)
        self.assertEqual(scope.waveform.scales["ch1"].position_div, 2.0)
        self.assertEqual(scope.waveform.scales["ch2"].position_div, -2.0)
        scope.node2.setCurrentIndex(0)
        self.collect(scope)
        self.assertEqual(scope.waveform.scales["ch1"].position_div, 0.0)

    def test_relation_readout_on_breadboard(self):
        scope = self.make(circuit=load_example("examples/advanced/synth/breadboard.ckt"), compact=True, size=(330, 520))
        self.run_until(scope, 20e-3)       # past the coupling capacitors' AC settling
        second = scope.measurements.text().split("<br>")[1]
        self.assertTrue(second.startswith("CH1/CH2 ×"), second)
        self.assertAlmostEqual(scope._relation.ratio, 1.0, delta=0.02)

    def test_ac_coupling_changes_display_not_measurements(self):
        scope = self.make(circuit=load_example("examples/advanced/synth/breadboard.ckt"))
        self.run_until(scope, 4e-3)
        self.pause_and_collect(scope)
        before = scope._measurements["ch1"]
        dc_trace = scope.frame.traces[0]
        scope.coupling.click()
        after = scope._measurements["ch1"]
        ac_trace = scope.frame.traces[0]
        self.assertAlmostEqual(after.mean, before.mean)
        self.assertAlmostEqual(after.vpp, before.vpp)
        self.assertAlmostEqual(ac_trace.coupling_mean, 2.5, delta=1e-3)
        np.testing.assert_allclose(ac_trace.values + ac_trace.coupling_mean, dc_trace.values)
        self.assertLess(abs(np.nanmean(ac_trace.values)), 0.01)

    def test_probe_net_sets_active_channel_and_ignores_unknown_nets(self):
        scope = self.make(circuit=load_example("examples/advanced/schematics/NoiseAttenuated.ckt"))
        self.assertTrue(scope.probe_net("A"))
        self.assertEqual(scope.node.currentText(), "A")
        scope.channel_buttons["ch2"].click()
        self.assertTrue(scope.probe_net("@g1_1"))
        self.assertEqual(scope.node2.currentData(), "@g1_1")
        self.assertFalse(scope.probe_net("nope"))
        self.assertFalse(scope.probe_net("0"))
        self.assertIsNone(scope.simulation)

    def test_pan_while_paused_and_show_whole_run_and_back_to_latest(self):
        scope = self.make(AC)
        self.run_until(scope, 10e-3)
        QTest.mouseMove(scope.waveform, QPoint(300, 200))
        start = scope.frame.sweep
        area = scope.waveform.plot_area()
        y = round(area.center().y())
        QTest.mousePress(scope.waveform, Qt.MouseButton.LeftButton, pos=QPoint(300, y))
        QTest.mouseMove(scope.waveform, QPoint(400, y))
        QTest.mouseRelease(scope.waveform, Qt.MouseButton.LeftButton, pos=QPoint(400, y))
        self.assertEqual(scope.frame.sweep, start)        # running: drags do nothing
        self.pause_and_collect(scope)
        latest = scope.frame.sweep
        QTest.mousePress(scope.waveform, Qt.MouseButton.LeftButton, pos=QPoint(300, y))
        QTest.mouseMove(scope.waveform, QPoint(400, y))
        QTest.mouseRelease(scope.waveform, Qt.MouseButton.LeftButton, pos=QPoint(400, y))
        panned = scope.frame.sweep
        self.assertTrue(panned.manual and panned.absolute)
        self.assertAlmostEqual(latest.t0 - panned.t0, 100 * latest.span / area.width(), delta=latest.span * 0.02)
        self.assertEqual(scope.frame.state, "Paused view")
        scope.show_whole_run()
        whole = scope.frame.sweep
        self.assertAlmostEqual(whole.t0, scope.buffer.first_time)
        self.assertAlmostEqual(whole.t1, scope.buffer.last_time)
        self.assertIn("whole run", scope.waveform.header_texts()[1])
        self.assertEqual(scope.time_div.currentText(), "200 µs")
        scope.back_to_latest()
        self.assertTrue(scope.frame.sweep.triggered)
        self.assertEqual(scope.frame.sweep, latest)


# --------------------------------------------------------------------------- SHOULD items

class ExtrasTest(ScopeCase):
    def test_export_csv_writes_time_and_visible_channels(self):
        scope = self.make(circuit=load_example("tests/fixtures/rc_lowpass.ckt"))
        self.run_until(scope, 1e-3)
        self.pause_and_collect(scope)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "scope.csv"
            rows = scope.export_csv(path)
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines[0], "time_s,CH1 out,CH2 vin")
            self.assertEqual(len(lines) - 1, rows)
            self.assertEqual(rows, len(scope.history))
            everything = scope.export_csv(path, all_nodes=True)
            self.assertEqual(everything, rows)
            self.assertIn("vin", path.read_text(encoding="utf-8").splitlines()[0])

    def test_duty_cycle_and_rise_time_in_strip_for_pulse_source(self):
        source = "V1(pulse(0, 5, 0, 20u, 20u, 0.3m, 1m)) between(vin,0);\nR1(1k) between(vin,out);\nR2(1k) between(out,0);"
        scope = self.make(source, compact=True, size=(900, 520))
        scope.node.setCurrentText("vin")
        scope.node2.setCurrentIndex(0)
        self.run_until(scope, 4e-3)
        result = scope._measurements["ch1"]
        self.assertAlmostEqual(result.duty, 0.32, delta=0.02)
        self.assertAlmostEqual(result.rise, 16e-6, delta=4e-6)
        self.assertIn("Duty", scope.measurements.text())

    def test_wheel_changes_time_div_over_plot_and_vdiv_over_gutter(self):
        scope = self.make(AC)
        self.run_until(scope, 2e-3)
        before = scope.time_div.currentText()
        area = scope.waveform.plot_area()
        QTest.mouseMove(scope.waveform, QPoint(round(area.center().x()), round(area.center().y())))
        from PySide6.QtGui import QWheelEvent
        point = QPointF(area.center())
        wheel = QWheelEvent(point, scope.waveform.mapToGlobal(point), QPoint(), QPoint(0, -120),
                            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(scope.waveform, wheel)
        self.assertNotEqual(scope.time_div.currentText(), before)
        vdiv = scope.waveform.scales["ch1"].volts_per_div
        gutter = QPointF(20, area.center().y())
        wheel = QWheelEvent(gutter, scope.waveform.mapToGlobal(gutter), QPoint(), QPoint(0, 120),
                            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(scope.waveform, wheel)
        self.assertEqual(scope.waveform.scales["ch1"].volts_per_div, sm.step_125(vdiv, -1))
        self.assertFalse(scope.waveform.scales["ch1"].auto)

    def test_math_strip_key_and_colliding_markers_stay_readable(self):
        scope = self.make(SMALL, compact=True, size=(700, 520))
        scope.node.setCurrentText("vin")
        scope.node2.setCurrentIndex(scope.node2.findData("out"))
        scope.math_mode.setCurrentIndex(scope.math_mode.findData("a-b"))
        self.run_until(scope, 3e-3)
        self.pause_and_collect(scope)
        scope.channel_buttons["math"].click()
        text = scope.measurements.text()
        self.assertIn("■M ", text)
        self.assertNotIn("CHM", text)
        # Pin CH1's and CH2's 0 V markers to the same (bottom) edge: labels must not overprint.
        for key in ("ch1", "ch2"):
            scale = scope.waveform.scales[key]
            scale.auto = False
            scale.volts_per_div, scale.offset, scale.position_div = 0.1, 100.0, 0.0
        scope.update_frame(reselect=False)
        markers = scope.waveform._compose().markers
        one, two = markers["1"], markers["2"]
        self.assertTrue(one.pinned and two.pinned)
        advance = scope.waveform.fontMetrics().horizontalAdvance
        spans = sorted([(one.x, one.x + advance(one.text)), (two.x, two.x + advance(two.text))])
        self.assertLessEqual(spans[0][1], spans[1][0])
        self.assertLessEqual(max(one.x + advance(one.text), two.x + advance(two.text)), scope.waveform.width())

    def test_probe_on_named_pin_keeps_the_scope_on_screen(self):
        from circuitlab.viewer.window import ViewerWindow
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "pin.ckt"
        path.write_text(RC_AC, encoding="utf-8")
        window = ViewerWindow()
        window.show()
        try:
            window.open_path(path)
            self.app.processEvents()
            window.write_pin("vin", "INPUT")
            window.scope_toggle.click()
            self.app.processEvents()
            scope = window.scope
            self.assertTrue(scope.isVisible())
            scope.probe_action.setChecked(True)
            window.probe("pin", "vin")
            self.app.processEvents()
            self.assertEqual(scope.node.currentText(), "vin")
            self.assertTrue(scope.isVisible())
            self.assertIsNot(window.views.currentWidget(), window.results)
            self.assertTrue(window.status.text().endswith(" · CH1 → vin"))
            window.probe("pin", "vin")                         # unarmed: the usual Results lookup
            self.assertIs(window.views.currentWidget(), window.results)
        finally:
            window.placement_dirty = False
            window.close()
            window.deleteLater()
            self.app.processEvents()

    def test_legacy_window_hides_probe_item_it_cannot_route(self):
        from circuitlab.viewer.legacy import MainWindow
        window = MainWindow()
        try:
            self.assertFalse(window.scope.probe_action.isVisible())
        finally:
            window.close()
            window.deleteLater()
            self.app.processEvents()

    def test_value_edit_markers_and_same_vdiv(self):
        scope = self.make(circuit=load_example("tests/fixtures/rc_lowpass.ckt"))
        self.run_until(scope, 2e-3)
        edited = compile_circuit(Path(ROOT / "tests/fixtures/rc_lowpass.ckt").read_text().replace("R1 = 10", "R1 = 20"))
        scope.set_circuit(edited, preserve_state=True)
        if scope.pending:
            scope.pending[1].result(timeout=10)
        scope.refresh_simulation()
        self.assertEqual(len(scope.edit_times), 1)
        self.collect(scope, 2)
        scope.same_vdiv_action.setChecked(True)
        s1, s2 = scope.waveform.scales["ch1"], scope.waveform.scales["ch2"]
        self.assertEqual(s1.volts_per_div, s2.volts_per_div)

    def test_rail_badge_when_opamp_output_exceeds_supply(self):
        source = ("f=1k;\nVp(5V) between(railp,0);\nVn(-5V) between(railn,0);\nVin(1 Vrms) between(input,0);\n"
                  "R1(1k) between(input,minus);\nR2(100k) between(minus,out);\nRl(10k) between(out,0);\n"
                  "main {\n op1(0, minus, out, railp, railn);\n}")
        scope = self.make(source)
        scope.node.setCurrentText("out")
        self.run_until(scope, 2e-3)
        self.assertTrue(any("beyond its supply rails" in badge for badge in scope.waveform.badge_texts()),
                        scope.waveform.badge_texts())

    def test_cursors_toggle_from_menu(self):
        # This machine simulates the AC battery at 1-2x the slow-sweep threshold rate; on a loaded
        # run the sweep would be drawn in progress, with cursor B beyond the write point and so no
        # ΔV. Complete sweeps only here (slow sweeps have their own tests).
        self.enterContext(patch.object(sm, "SLOW_SWEEP_WALL_S", math.inf))
        scope = self.make(AC)
        self.run_until(scope, 4e-3)
        scope.cursor_action.setChecked(True)
        self.assertEqual(len(scope.frame.cursors), 2)
        t_a, t_b = scope.frame.cursors
        self.assertAlmostEqual(t_b - t_a, 0.8e-3)
        self.assertIn("Δt 0.800 ms", scope.frame.cursor_text)
        self.assertIn("1/Δt 1.250 kHz", scope.frame.cursor_text)
        self.assertIn("ΔV", scope.frame.cursor_text)
        self.collect(scope, 2)
        # Cursors ride along with each new triggered sweep (kept relative to the trigger).
        sweep = scope.frame.sweep
        self.assertAlmostEqual(scope.frame.cursors[0] - sweep.t_ref, 0.3 * 2e-3 - 0.2e-3)
        self.assertAlmostEqual(scope.frame.cursors[1] - scope.frame.cursors[0], 0.8e-3)
        scope.cursor_action.setChecked(False)
        self.assertIsNone(scope.frame.cursors)

    def test_trigger_level_and_position_markers_drag(self):
        scope = self.make(AC)
        scope.node.setCurrentText("vin")
        scope.trigger_source.setCurrentText("CH1 ↑")
        self.run_until(scope, 4e-3)
        self.pause_and_collect(scope)
        x, y, _ = scope.waveform.marker_positions()["T"]
        start = QPoint(round(x) + 4, round(y))
        QTest.mousePress(scope.waveform, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(scope.waveform, start + QPoint(0, -20))
        QTest.mouseRelease(scope.waveform, Qt.MouseButton.LeftButton, pos=start + QPoint(0, -20))
        self.assertIsNotNone(scope.trigger.level)
        self.assertGreater(scope.trigger.level, 0.0)
        self.assertAlmostEqual(scope.trigger_level.value(), scope.trigger.level, places=2)
        area = scope.waveform.plot_area()
        trigger_x = area.left() + area.width() / 10
        press = QPoint(round(trigger_x), round(area.top()) + 4)
        target = QPoint(round(area.left() + area.width() / 2), round(area.top()) + 4)
        QTest.mousePress(scope.waveform, Qt.MouseButton.LeftButton, pos=press)
        QTest.mouseMove(scope.waveform, target)
        QTest.mouseRelease(scope.waveform, Qt.MouseButton.LeftButton, pos=target)
        self.assertEqual(scope.timebase.pretrigger_div, 5.0)
        self.assertTrue(scope.position_actions[sm.CENTRE_PRETRIGGER_DIV].isChecked())

    def test_real_time_speed_caps_simulated_time_at_wall_time(self):
        scope = self.make(RC_DC)
        scope.step.setValue(10000)        # 10 ms steps: far faster than real time
        scope.speed.setCurrentText("Real time")
        scope.toggle()
        began = time.perf_counter()
        QTest.qWait(600)
        elapsed = time.perf_counter() - began
        self.assertLessEqual(scope.simulation.time, elapsed + 0.25)
        self.assertGreater(scope.simulation.time, 0.1)

    def test_probe_mode_routes_one_wire_click_and_pin_click_uses_its_net(self):
        from circuitlab.viewer.window import ViewerWindow
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "probe.ckt"
        path.write_text(RC_AC, encoding="utf-8")
        window = ViewerWindow()
        window.show()
        window.open_path(path)
        window.scope_toggle.click()
        self.app.processEvents()
        scope = window.scope
        try:
            self.assertEqual(scope.node.currentText(), "out")
            scope.probe_action.setChecked(True)
            self.assertTrue(scope.probe_armed)
            window.probe("node", "vin")
            self.assertEqual(scope.node.currentText(), "vin")
            self.assertTrue(window.status.text().endswith(" · CH1 → vin"))
            self.assertFalse(scope.probe_armed)
            window.probe("node", "out")                    # plain click: unchanged meaning
            self.assertEqual(scope.node.currentText(), "vin")
            scope.channel_buttons["ch2"].click()
            scope.probe_action.setChecked(True)
            window.probe("pin", "out")
            self.assertEqual(scope.node2.currentData(), "out")
            self.assertTrue(window.status.text().endswith(" · CH2 → out"))
        finally:
            window.placement_dirty = False
            window.close()
            window.deleteLater()
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
