"""Unsolvable networks and out-of-range quantities are reported as the right CircuitError."""

import unittest

from circuitlab.math.analysis import solve_input
from circuitlab.model.graph import CircuitError


class RankFailureClassification(unittest.TestCase):
    GROUNDED = "V1(5) between(a,0);\nR1(1k) between(a,0);\n"

    def code(self, source):
        with self.assertRaises(CircuitError) as caught:
            solve_input(source)
        return caught.exception.code

    def test_floating_source_loop_is_underdetermined_not_a_conflict(self):
        # The loop's own equations are consistent; only its voltage relative to ground is free.
        for island in ("V2(5) between(c,d);\nR2(1k) between(c,d);",
                       "V2(5) between(c,d);\nR2(1k) between(c,e);\nR3(2k) between(e,d);",
                       "I2(1m) between(c,d);\nR2(1k) between(c,d);",
                       "R2(1k) between(c,d);"):
            with self.subTest(island=island):
                self.assertEqual(self.code(self.GROUNDED + island), "UnderdeterminedNetwork")

    def test_floating_ac_source_loop_is_underdetermined(self):
        source = ("f=1k;\nV1(5 Vrms) between(a,0);\nR1(1k) between(a,0);\n"
                  "V2(5 Vrms) between(c,d);\nR2(1k) between(c,e);\nC3(1u) between(e,d);")
        self.assertEqual(self.code(source), "UnderdeterminedNetwork")

    def test_redundant_equal_sources_are_underdetermined(self):
        source = "V1(5) between(a,0);\nV2(5) between(a,0);\nR1(1k) between(a,0);"
        self.assertEqual(self.code(source), "UnderdeterminedNetwork")

    def test_real_contradictions_stay_inconsistent(self):
        for source in ("V1(5) between(a,0);\nV2(6) between(a,0);\nR1(1k) between(a,0);",
                       "V1(5) between(a,0);\nV2(5.0000001) between(a,0);\nR1(1k) between(a,0);",
                       "I1(1) between(a,0);\nI2(2) between(a,b);\nR1(1k) between(b,0);",
                       "I1(1) between(a,0);\nC1(1u) between(a,0);",
                       "V1(5) between(a,0);\nL1(1m) between(a,0);",
                       self.GROUNDED + "I2(1m) between(c,d);\nC2(1u) between(c,d);"):
            with self.subTest(source=source):
                self.assertEqual(self.code(source), "InconsistentNetwork")


class QuantityRange(unittest.TestCase):
    def test_phasor_magnitude_beyond_the_float_range_is_a_circuit_error(self):
        # Both parts are finite, so the number parses; only |value| overflows.
        for source in ("V = 1.7e308+1.7e308j\nI = 1", "Z = 1.7e308+1.7e308j\nI = 2"):
            with self.subTest(source=source):
                with self.assertRaises(CircuitError) as caught:
                    solve_input(source, "ac")
                self.assertIn("numeric range", caught.exception.message)

    def test_large_finite_phasors_still_solve(self):
        result = solve_input("V = 1e300+1e300j\nZ = 1e300", "ac")
        self.assertAlmostEqual(result.calculated["I"], 1 + 1j)


if __name__ == "__main__":
    unittest.main()
