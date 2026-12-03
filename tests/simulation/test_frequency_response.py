"""A frequency sweep gives the small-signal gain and phase between two nets."""

import math
import unittest
from pathlib import Path

import numpy as np

from circuitlab.language.compiler import compile_circuit
from circuitlab.math.frequency_response import (
    FrequencySweep, frequency_response, sweep_frequencies, sweep_nodes,
)
from circuitlab.model.graph import CircuitError

EXAMPLES = Path(__file__).parent.parent.parent / "examples"
RC = "V1({amplitude}) between(vin, 0);\nR1(1k) between(vin, out);\nC1(159.15494nF) between(out, 0);\n"


def load(relative):
    return compile_circuit((EXAMPLES / relative).read_text(encoding="utf-8"))


class FrequencyResponseTest(unittest.TestCase):
    def test_rc_low_pass_has_its_corner_at_one_kilohertz(self):
        response = frequency_response(compile_circuit(RC.format(amplitude="1V")), "vin", "out")
        gain, phase = response.at(1000)
        self.assertAlmostEqual(gain, -3.0103, places=2)
        self.assertAlmostEqual(phase, -45.0, places=1)
        self.assertEqual(response.source, "V1")
        self.assertEqual(len(response.frequencies), 121)
        self.assertAlmostEqual(response.frequencies[0], 20)
        self.assertAlmostEqual(response.frequencies[-1], 20_000)
        (cutoff,) = response.cutoffs()
        self.assertAlmostEqual(cutoff, 1000, delta=10)
        # One decade above the corner a single pole has fallen 20 dB.
        self.assertAlmostEqual(response.at(10_000)[0], -20.04, places=1)

    def test_result_ignores_the_source_amplitude_and_the_circuit_mode(self):
        reference = frequency_response(compile_circuit(RC.format(amplitude="1V")), "vin", "out").response
        for source in (RC.format(amplitude="5V"), "f = 250;\n" + RC.format(amplitude="20mV")):
            with self.subTest(source=source):
                response = frequency_response(compile_circuit(source), "vin", "out").response
                np.testing.assert_allclose(response, reference, rtol=1e-9)

    def test_an_undriven_input_net_gets_a_test_source(self):
        circuit = compile_circuit("R1(1k) between(a, b);\nR2(1k) between(b, 0);\n")
        response = frequency_response(circuit, "a", "b")
        self.assertEqual(response.source, "test source")
        np.testing.assert_allclose(response.gain_db, 20 * math.log10(.5), atol=1e-9)
        np.testing.assert_allclose(response.phase_deg, 0, atol=1e-9)

    def test_other_sources_are_switched_off(self):
        # With the 5 V rail at AC ground, R3 loads the divider: 500 / 1500.
        circuit = compile_circuit(
            "V1(1V) between(vin, 0);\nV2(5V) between(vcc, 0);\n"
            "R1(1k) between(vin, out);\nR2(1k) between(out, 0);\nR3(1k) between(vcc, out);\n")
        response = frequency_response(circuit, "vin", "out")
        np.testing.assert_allclose(np.abs(response.response), 1 / 3, rtol=1e-9)

    def test_pinout_only_chips_are_left_unconnected(self):
        circuit = load("advanced/synth/HeadphoneJack_DaisySeed3.ckt")
        response = frequency_response(circuit, "audio_left", "headphone_tip", start=1, stop=100_000)
        self.assertEqual(response.unmodeled, ("DaisySeed3", "HeadphoneJack5"))
        gain, phase = response.at(1000)
        self.assertAlmostEqual(gain, 0, delta=.05)              # inverting, unity gain
        self.assertAlmostEqual(abs(phase), 180, delta=1)
        # Three 560 nF capacitors into 10 k: 1 / (2 pi 10k 1.68 uF) = 9.47 Hz.
        self.assertAlmostEqual(response.cutoffs()[0], 9.47, delta=.2)

    def test_phase_is_continuous_through_a_resonance(self):
        circuit = load("advanced/schematics/02_state_variable_filter.ckt")
        response = frequency_response(circuit, "input", "bp")
        phase = response.phase_deg
        self.assertLess(np.abs(np.diff(phase)).max(), 45)
        self.assertGreater(phase[0], -180)
        self.assertLess(phase[-1], -180)
        peak = int(np.argmax(response.gain_db))
        self.assertAlmostEqual(response.frequencies[peak], 1591.5, delta=60)

    def test_a_virtual_ground_reports_no_signal(self):
        circuit = load("advanced/schematics/02_state_variable_filter.ckt")
        response = frequency_response(circuit, "input", "integrator_1.minus")
        self.assertFalse(np.isfinite(response.gain_db).any())
        self.assertEqual(response.cutoffs(), [])

    def test_nonlinear_circuits_are_refused_with_a_reason(self):
        circuit = load("diodes.ckt")
        nodes = sweep_nodes(circuit)
        with self.assertRaises(CircuitError) as caught:
            FrequencySweep(circuit, nodes[0], nodes[-1])
        self.assertIn("diodes", str(caught.exception))
        self.assertEqual(caught.exception.code, "UnsupportedComponent")

    def test_bad_nets_and_ranges_are_rejected(self):
        circuit = compile_circuit(RC.format(amplitude="1V"))
        for input, output in (("nowhere", "out"), ("vin", "nowhere"), ("0", "out")):
            with self.subTest(input=input, output=output), self.assertRaises(CircuitError):
                FrequencySweep(circuit, input, output)
        for start, stop in ((20, 20), (0, 100), (100, 20), (20, math.inf)):
            with self.subTest(start=start, stop=stop), self.assertRaises(CircuitError):
                sweep_frequencies(start, stop)
        self.assertNotIn("0", sweep_nodes(circuit))


if __name__ == "__main__":
    unittest.main()
