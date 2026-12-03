"""Engine support for the oscilloscope: cancellation, topology checks, DC seeding and BDF2."""

import math
from pathlib import Path
from threading import Event
import unittest
from unittest.mock import patch

import numpy as np

from circuitlab.language.compiler import compile_circuit
from circuitlab.math.nonlinear import BDF2_RESTART_STEPS, SimulationCancelled, TimeDomain
from circuitlab.model.graph import CircuitError
from circuitlab.tooling.session import CircuitSession

ROOT = Path(__file__).resolve().parents[2]
DIODE_RC = "V1(5) between(vin,0);\nR1(1k) between(vin,out);\nD.rect1 between(out,0);\nC1(1u) between(out,0);"
RAILS = ("Vsignal(1V) between(input, 0);\nRl(1k) between(out,0);\n"
         "main {\n op1(input, out, out, railp, railn);\n analog op1 { %s }\n}")


def load_example(relative):
    session = CircuitSession()
    session.load(ROOT / relative)
    session.compile("auto")
    return session.drawing


def fit_sine(times, values, omega):
    basis = np.vstack([np.cos(omega * times), np.sin(omega * times), np.ones(len(times))]).T
    a, b, _ = np.linalg.lstsq(basis, values, rcond=None)[0]
    return math.hypot(a, b), math.degrees(math.atan2(-b, a))


class CancellationTest(unittest.TestCase):
    def test_cancel_attribute_exists_before_any_advance(self):
        simulation = TimeDomain(compile_circuit(DIODE_RC), 1e-5)
        self.assertIsNone(simulation._cancel)
        rhs = simulation.target.copy()
        self.assertIsNotNone(simulation.iterate(simulation.state, rhs))

    def test_cancel_token_checked_in_newton_iterations(self):
        simulation = TimeDomain(compile_circuit(DIODE_RC), 1e-5)
        token = Event()
        token.set()
        simulation._cancel = token
        with self.assertRaises(SimulationCancelled):
            simulation.iterate(simulation.state, simulation.target.copy())
        simulation._cancel = None
        with self.assertRaises(SimulationCancelled):
            simulation.advance(cancel=token)
        self.assertIsNone(simulation._cancel)
        self.assertEqual(simulation.time, 0.0)

    def test_cancel_token_aborts_inside_half_step_recursion_without_committing(self):
        simulation = TimeDomain(compile_circuit(DIODE_RC), 1e-5)
        for _ in range(3):
            simulation.advance()
        time, state = simulation.time, simulation.state.copy()
        memory = simulation.previous_capacitor_voltage.copy()
        token = Event()
        original = TimeDomain.advance_once
        depths = []

        def failing(self):
            depth = round(math.log2(1e-5 / self.step))
            depths.append(depth)
            if depth < 2:
                raise CircuitError("forced", code="NonlinearConvergence")
            token.set()
            return original(self)

        with patch.object(TimeDomain, "advance_once", failing):
            with self.assertRaises(SimulationCancelled):
                simulation.advance(cancel=token)
        self.assertGreaterEqual(max(depths), 2)
        self.assertEqual(simulation.time, time)
        np.testing.assert_array_equal(simulation.state, state)
        np.testing.assert_array_equal(simulation.previous_capacitor_voltage, memory)
        self.assertIsNone(simulation._cancel)
        # The simulation keeps working from its last committed sample.
        simulation.advance()
        self.assertAlmostEqual(simulation.time, time + 1e-5)

    def test_reconfigure_raises_topology_changed_when_solver_nodes_differ(self):
        simulation = TimeDomain(compile_circuit(RAILS % "gain = 100000;"), 1e-5)
        simulation.advance()
        with self.assertRaises(CircuitError) as caught:
            simulation.reconfigure(compile_circuit(RAILS % "output.max = vplus;"))
        self.assertEqual(caught.exception.code, "TopologyChanged")
        self.assertIn("Restart", str(caught.exception))


class OperatingPointSeedTest(unittest.TestCase):
    def test_seed_operating_point_starts_ac_coupled_stage_at_bias(self):
        circuit = load_example("examples/advanced/synth/breadboard.ckt")
        simulation = TimeDomain(circuit, 1e-5)
        simulation.seed_operating_point()
        left, tip = simulation.nodes.index("amp_left"), simulation.nodes.index("jack_tip")
        rows = np.array([simulation.advance() for _ in range(100)])
        self.assertAlmostEqual(rows[:, left].mean(), 2.5, delta=1e-3)
        self.assertAlmostEqual(rows[:, tip].mean(), 0.0, delta=1e-3)

    def test_seed_operating_point_failure_leaves_state_untouched(self):
        simulation = TimeDomain(compile_circuit(DIODE_RC), 1e-5)
        simulation.advance()
        state = simulation.state.copy()
        memory = simulation.previous_capacitor_voltage.copy()
        with patch.object(TimeDomain, "advance",
                          side_effect=CircuitError("no bias", code="NonlinearConvergence")):
            with self.assertRaises(CircuitError):
                simulation.seed_operating_point()
        np.testing.assert_array_equal(simulation.state, state)
        np.testing.assert_array_equal(simulation.previous_capacitor_voltage, memory)

    def test_seed_operating_point_evaluates_pulses_at_current_time(self):
        source = "V1(pulse(0, 5, 1m, 1u, 1u, 2m, 10m)) between(vin,0);\nR1(1k) between(vin,out);\nC1(1u) between(out,0);"
        simulation = TimeDomain(compile_circuit(source), 1e-5)
        simulation.seed_operating_point()
        out = simulation.nodes.index("out")
        self.assertAlmostEqual(simulation.previous_capacitor_voltage[-1], 0.0)
        simulation.time = 2e-3            # inside the high part of the pulse
        simulation.seed_operating_point()
        capacitor = next(i for i, part in enumerate(simulation.parts) if part.kind == "C")
        self.assertAlmostEqual(simulation.previous_capacitor_voltage[capacitor], 5.0, places=6)
        self.assertAlmostEqual(simulation.advance()[out], 5.0, places=3)

    def test_seed_operating_point_does_not_touch_behavior_state(self):
        source = "V1(1) between(vin,0);\nR1(1k) between(vin,0);\nanalog V(out)=integrate(1);"
        simulation = TimeDomain(compile_circuit(source), 1e-3)
        for _ in range(5):
            simulation.advance()
        memory = dict(simulation.behavior_state.memory)
        simulation.seed_operating_point()
        self.assertEqual(dict(simulation.behavior_state.memory), memory)


class BDF2Test(unittest.TestCase):
    RC = "f=1k;\nV1(1 Vrms) between(vin,0);\nR1(1k) between(vin,out);\nC1(159.1549431n) between(out,0);"
    LC = "C1(1u) between(a,0);\nL1(1m) between(a,0);"

    def corner(self, method):
        simulation = TimeDomain(compile_circuit(self.RC), 1e-5, method=method)
        out = simulation.nodes.index("out")
        rows = [(simulation.time + 1e-5, simulation.advance()[out]) for _ in range(6000)]
        times, values = np.array(rows[-1000:]).T
        amplitude, phase = fit_sine(times, values, math.tau * 1000)
        return 100 * (amplitude - 1.0), phase

    def test_default_method_is_backward_euler_and_unknown_method_rejected(self):
        circuit = compile_circuit(self.RC)
        self.assertEqual(TimeDomain(circuit, 1e-5).method, "be")
        with self.assertRaises(CircuitError):
            TimeDomain(circuit, 1e-5, method="trapezoid")
        simulation = TimeDomain(circuit, 1e-5, method="bdf2")
        self.assertEqual(simulation.reconfigure(circuit).method, "bdf2")
        self.assertEqual(simulation.reconfigure(circuit, method="be").method, "be")

    def test_bdf2_rc_corner_amplitude_and_phase(self):
        error, phase = self.corner("bdf2")
        self.assertLess(abs(error), 0.15)
        self.assertLess(abs(phase + 45), 0.1)
        be_error, _ = self.corner("be")
        self.assertLess(be_error, -1.4)

    def test_bdf2_lc_tank_keeps_amplitude(self):
        period = math.tau * math.sqrt(1e-3 * 1e-6)
        peaks = {}
        for method in ("be", "bdf2"):
            simulation = TimeDomain(compile_circuit(self.LC), period / 100, method=method)
            simulation.set_initial_voltage("C1", 1.0)
            a = simulation.nodes.index("a")
            values = np.array([simulation.advance()[a] for _ in range(1000)])
            peaks[method] = np.abs(values[-100:]).max()
        self.assertGreaterEqual(peaks["bdf2"], 0.98)
        self.assertLess(peaks["be"], 0.2)

    def test_bdf2_driven_rlc_q10_resonance_within_one_percent(self):
        # Series RLC at resonance: |V_R| equals the source; Q = (1/R)·sqrt(L/C) = 10.
        f0 = 1 / (math.tau * math.sqrt(1e-3 * 1e-6))
        source = (f"f={f0:.10g};\nV1(1 Vrms) between(vin,0);\nL1(1m) between(vin,a);\n"
                  "C1(1u) between(a,b);\nR1(3.16227766) between(b,0);")
        simulation = TimeDomain(compile_circuit(source), 1 / (100 * f0), method="bdf2")
        b = simulation.nodes.index("b")
        rows = [(simulation.time + simulation.step, simulation.advance()[b]) for _ in range(100 * 120)]
        times, values = np.array(rows[-2000:]).T
        amplitude, _ = fit_sine(times, values, math.tau * f0)
        self.assertAlmostEqual(amplitude, math.sqrt(2), delta=0.01 * math.sqrt(2))

    def test_bdf2_value_edit_keeps_history_and_step_change_restarts_with_backward_euler(self):
        circuit = compile_circuit(self.RC)
        simulation = TimeDomain(circuit, 1e-5, method="bdf2")
        for _ in range(10):
            simulation.advance()
        self.assertTrue(simulation.history_ready)
        self.assertEqual(simulation.be_restart, 0)
        edited = simulation.reconfigure(compile_circuit(self.RC.replace("R1(1k)", "R1(2k)")))
        self.assertTrue(edited.history_ready)
        np.testing.assert_array_equal(edited.older_capacitor_voltage[edited.capacitors.__iter__().__next__()],
                                      simulation.older_capacitor_voltage[next(iter(simulation.capacitors))])
        # A value edit keeps the history but restarts BDF2 behind damped BE steps, as after a
        # pulse corner; restamping identical values (same circuit) restarts nothing.
        self.assertEqual(edited.be_restart, BDF2_RESTART_STEPS)
        self.assertEqual(simulation.reconfigure(circuit).be_restart, 0)
        self.assertEqual(simulation.reconfigure(compile_circuit(self.RC)).be_restart, 0)
        with patch.object(TimeDomain, "solve", autospec=True, side_effect=TimeDomain.solve) as solve:
            for _ in range(BDF2_RESTART_STEPS):
                edited.advance()
                self.assertIsNone(solve.call_args.args[2] if len(solve.call_args.args) > 2 else None)
            edited.advance()
            self.assertIs(solve.call_args.args[2], edited.bdf2_matrix)
        restepped = simulation.reconfigure(circuit, 5e-6)
        self.assertFalse(restepped.history_ready)
        with patch.object(TimeDomain, "solve", autospec=True, side_effect=TimeDomain.solve) as solve:
            restepped.advance()
            self.assertIsNone(solve.call_args.args[2] if len(solve.call_args.args) > 2 else None)
            restepped.advance()
            self.assertIs(solve.call_args.args[2], restepped.bdf2_matrix)
        seeded = TimeDomain(circuit, 1e-5, method="bdf2")
        seeded.advance()
        seeded.set_initial_voltage("C1", 1.0)
        self.assertFalse(seeded.history_ready)

    def test_bdf2_half_step_retry_uses_backward_euler_children(self):
        simulation = TimeDomain(compile_circuit(DIODE_RC), 1e-5, method="bdf2")
        simulation.advance()
        simulation.advance()
        original = TimeDomain.advance_once
        calls = {"forced": False}

        def flaky(self):
            if self is simulation and not calls["forced"]:
                calls["forced"] = True
                raise CircuitError("forced", code="NonlinearConvergence")
            return original(self)

        before = simulation.previous_capacitor_voltage.copy()
        with patch.object(TimeDomain, "advance_once", flaky):
            simulation.advance()
        self.assertEqual(simulation.half_step.method, "be")
        self.assertTrue(simulation.history_ready)
        np.testing.assert_array_equal(simulation.older_capacitor_voltage, before)

    def test_bdf2_uses_backward_euler_on_pulse_corner_steps(self):
        source = "V1(pulse(0, 5, 1m, 0.5m, 0.5m, 1m, 4m)) between(vin,0);\nR1(1k) between(vin,out);\nC1(1u) between(out,0);"
        simulation = TimeDomain(compile_circuit(source), 1e-4, method="bdf2")
        used = []
        original = TimeDomain.solve

        def spy(self, rhs, matrix=None):
            if self is simulation:
                used.append((round(self.time / 1e-4), matrix is not None))
            return original(self, rhs, matrix)

        with patch.object(TimeDomain, "solve", spy):
            for _ in range(40):
                simulation.advance()
        be_steps = {step for step, bdf2 in used if not bdf2}
        # Step 0 has no history; corners at 1.0, 1.5, 2.5 and 3.0 ms end steps 10, 15, 25 and 30.
        self.assertTrue({0, 9, 14, 24, 29} <= be_steps, sorted(be_steps))
        self.assertIn((5, True), used)
        # BDF2 restarts behind damped BE steps after each corner, then resumes.
        from circuitlab.math.nonlinear import BDF2_RESTART_STEPS
        self.assertTrue(set(range(30, 30 + BDF2_RESTART_STEPS)) <= be_steps, sorted(be_steps))
        self.assertIn((39, True), used)

    def test_bdf2_pulse_driven_rc_stays_within_source_levels(self):
        # Stiff nodes (tau at or below the step) used to ring past the source: up to 2.8 %.
        for r, c, step in (("100", "1n", 1e-6), ("1k", "1n", 1e-6), ("500", "1n", 1e-6), ("1k", "1n", 1e-5)):
            source = (f"V1(pulse(0, 5, 100u, 1u, 1u, 500u, 1m)) between(vin,0);\n"
                      f"R1({r}) between(vin,out);\nC1({c}) between(out,0);")
            simulation = TimeDomain(compile_circuit(source), step, method="bdf2")
            out = simulation.nodes.index("out")
            values = np.array([simulation.advance()[out] for _ in range(int(2.2e-3 / step))])
            self.assertLessEqual(values.max(), 5.0 + 5e-3 * 0.2, (r, c, step))     # within 0.02 %
            self.assertGreaterEqual(values.min(), -5e-3 * 0.2, (r, c, step))

    def test_bdf2_value_edit_step_on_stiff_rc_stays_within_new_level(self):
        # A live edit that steps a source (0 V -> 5 V) used to ring past the new level with the
        # scope's BDF2 integrator: 5.023 V at h/tau = 1, 5.104 V (2.1 %) at h/tau = 10.
        rc = "V1({v}V) between(vin,0);\nR1(1k) between(vin,out);\nC1({c}) between(out,0);"
        for c, step in (("1n", 1e-6), ("1n", 2e-6), ("100p", 1e-6)):
            simulation = TimeDomain(compile_circuit(rc.format(v=0, c=c)), step, method="bdf2")
            for _ in range(30):
                simulation.advance()
            simulation = simulation.reconfigure(compile_circuit(rc.format(v=5, c=c)))
            out = simulation.nodes.index("out")
            values = np.array([simulation.advance()[out] for _ in range(60)])
            self.assertLessEqual(values.max(), 5.0 * 1.0005, (c, step))           # within 0.05 %
            self.assertAlmostEqual(values[-1], 5.0, delta=1e-4)


if __name__ == "__main__":
    unittest.main()
