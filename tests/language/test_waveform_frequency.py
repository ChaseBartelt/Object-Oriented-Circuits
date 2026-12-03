"""A standalone cosine's angular frequency must be a finite number."""

import math
import unittest

from circuitlab.language.compiler import compile_circuit
from circuitlab.model.graph import CircuitError


class WaveformFrequencyTest(unittest.TestCase):
    def test_overflowing_angular_frequency_is_a_located_error(self):
        for source in ("v(t) = 5cos(1e999t) V", "R = 10\n\ni(t) = 2cos(9e400t - 30) A"):
            with self.subTest(source):
                with self.assertRaises(CircuitError) as caught:
                    compile_circuit(source, "ac")
                self.assertEqual(caught.exception.line, len(source.splitlines()))

    def test_finite_angular_frequencies_keep_their_values(self):
        for text, expected in (("377", 377.0), ("1e3", 1000.0), (".5", 0.5), ("120.", 120.0), ("2.5E-1", 0.25)):
            with self.subTest(text):
                known = compile_circuit(f"v(t) = 5cos({text}t + 30) V", "ac").known
                self.assertEqual(known["w"], expected)
                self.assertIsInstance(known["w"], float)
                self.assertTrue(math.isfinite(known["w"]))
                self.assertEqual((known["Vpk"], known["phaseV"]), (5, 30))


if __name__ == "__main__":
    unittest.main()
