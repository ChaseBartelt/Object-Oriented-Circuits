"""Reject break/continue left at chip level instead of declaring a register."""
# Switch and loop lowering consume every valid use. A leftover word used to be
# read as a one-bit state declaration and exported as `reg break`.

import unittest

from circuitlab.exporters.verilog import compile_chips, export_verilog
from circuitlab.model.graph import CircuitError


class StrayLoopControlTest(unittest.TestCase):
    def test_stray_word_in_a_chip_is_a_source_error_at_its_line(self):
        for word in ("break", "continue"):
            with self.subTest(word=word):
                with self.assertRaises(CircuitError) as caught:
                    compile_chips(f"chip C(a, y) {{\n a = input; y = output;\n {word};\n y = a;\n}}")
                self.assertEqual(caught.exception.line, 3)
                self.assertIn(f'"{word}"', caught.exception.message)

    def test_stray_word_in_an_instantiated_chip_is_rejected_too(self):
        source = ("chip A(a, y) {\n a = input; y = output;\n continue;\n y = a;\n}\n"
                  "main {\n a = input; y = output;\n A(a, y);\n}")
        with self.assertRaises(CircuitError) as caught:
            export_verilog(source)
        self.assertEqual(caught.exception.line, 3)

    def test_break_still_ends_a_switch_case(self):
        source = ("chip C(a, y) {\n a[2] = input; y = output;\n switch (a) {\n case 0:\n y = 1;\n break;\n"
                  " default:\n y = 0;\n break;\n }\n}")
        verilog = export_verilog(source)
        self.assertIn("assign y = ", verilog)
        self.assertNotIn("break", verilog)


if __name__ == "__main__":
    unittest.main()
