"""Explicit-wire parts reserve their final names like every other component."""
# Part names identify probes, SPICE elements, and source maps, so a second
# definition is a source diagnostic. Method instances still qualify local names.

import unittest
from pathlib import Path

from circuitlab.language.compiler import compile_circuit
from circuitlab.model.graph import CircuitError


class DuplicatePartNamesTest(unittest.TestCase):
    def test_second_explicit_definition_is_rejected_at_its_line(self):
        path = Path.cwd() / "duplicate.ckt"
        source = """V1(12V) between(vcc, 0);
main {
  R1(1k) between(vcc, out);
  R1(-2k) between(out, 0);
  measure = V out 0;
}
"""
        for render_only in (False, True):
            with self.subTest(render_only=render_only), self.assertRaises(CircuitError) as caught:
                compile_circuit(source, path=path, render_only=render_only)
            self.assertEqual(caught.exception.line, 4)
            self.assertEqual(Path(caught.exception.path), path)
            self.assertEqual(caught.exception.message, 'Duplicate component name "R1".')

    def test_every_explicit_row_form_and_spelling_is_checked(self):
        for first, second in (
            ("C1(1u) between(a, 0);", "c1(2u) between(a, 0);"),
            ("L1 a 0 1m", "L1 a 0 2m"),
            ("V2 = 5 : wire = a", "V2(3) between(a, 0);"),
            ("I1(1m) between(a, 0);", "I1(2m) between(a, 0);"),
        ):
            source = f"V1(5) between(a, 0);\n{first}\n{second}\nR9(1k) between(a, 0);"
            with self.subTest(second=second), self.assertRaises(CircuitError) as caught:
                compile_circuit(source, render_only=True)
            self.assertEqual(caught.exception.line, 3)
            self.assertIn("Duplicate component name", caught.exception.message)

    def test_explicit_rows_share_names_with_grouped_parts(self):
        grouped = "series(a, 0) {\n R1 = 1k;\n}"
        explicit = "R1(2k) between(a, 0);"
        for rows, line in (((grouped, explicit), 6), ((explicit, grouped), 5)):
            source = "V1(5) between(a, 0);\nmain {\n" + "\n".join(rows) + "\n}"
            with self.subTest(first=rows[0]), self.assertRaises(CircuitError) as caught:
                compile_circuit(source)
            self.assertEqual(caught.exception.line, line)
            self.assertEqual(caught.exception.message, 'Duplicate component name "R1".')

    def test_same_local_name_in_method_instances_and_loops_stays_legal(self):
        source = """
        circuit divider(top, mid) {
            R1(1k) between(top, mid);
            R2(1k) between(mid, 0);
        }
        V1(5) between(vcc, 0);
        main {
            divider(vcc, a);
            for (int i = 0; i < 2; i++) {
                divider(vcc, b${i});
            }
        }
        """
        names = [part.name for part in compile_circuit(source).components]
        self.assertEqual(names, [
            "V1", "R1_divider_1", "R2_divider_1", "R1_divider_2", "R2_divider_2",
            "R1_divider_3", "R2_divider_3",
        ])

    def test_duplicate_inside_one_method_instance_uses_its_qualified_name(self):
        source = """circuit divider(top, mid) {
    R1(1k) between(top, mid);
    R1(1k) between(mid, 0);
}
V1(5) between(vcc, 0);
main { divider(vcc, a); }
"""
        with self.assertRaises(CircuitError) as caught:
            compile_circuit(source)
        self.assertEqual(caught.exception.line, 3)
        self.assertIn('Duplicate component name "R1_divider_1".', caught.exception.message)

    def test_legacy_measure_still_requires_a_grouped_component(self):
        grouped = "Vpk = 10\nphaseV = 0\nf = 1k\n(series)\nR1 = 1k\nC1 = 1u\n(end series)\nmeasure = C1"
        self.assertEqual(compile_circuit(grouped, "ac").legacy_measure, "C1")
        explicit = "f = 60 Hz\nV1(10 Vrms) between(a, 0);\nR1(1k) between(a, b);\nC1(1u) between(b, 0);\nmeasure = R1"
        with self.assertRaisesRegex(CircuitError, "Name a component in a series or parallel block"):
            compile_circuit(explicit)


if __name__ == "__main__":
    unittest.main()
