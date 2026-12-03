"""A main block nested inside a chip body is reported at its own line."""

import unittest

from circuitlab.exporters.verilog import compile_chips, compile_digital_design
from circuitlab.language.digital_structure import assemble_digital, digital_library_interfaces
from circuitlab.model.graph import CircuitError


INVERT = "chip Invert(a,y) { a=input; y=output; y=!a; }"
NESTED = """chip Copy(a,y) {
    a=input; y=output;
    main {
    }
    y = a;
}
"""


class NestedDigitalMainTest(unittest.TestCase):
    def test_main_inside_a_chip_is_a_located_error(self):
        for compile_source in (assemble_digital, compile_chips, compile_digital_design):
            with self.subTest(compile_source.__name__):
                with self.assertRaises(CircuitError) as caught:
                    compile_source(NESTED)
                self.assertEqual(caught.exception.line, 3)

    def test_misplaced_closing_brace_reports_the_swallowed_main(self):
        source = "chip Copy(a,y) {\n    a=input; y=output; y=a;\nmain { x=input; z=output; Copy(x,z); }\n}\n"
        with self.assertRaises(CircuitError) as caught:
            compile_chips(source)
        self.assertEqual(caught.exception.line, 3)
        self.assertIn("top level", caught.exception.message)

    def test_top_level_main_and_chip_only_sources_are_unchanged(self):
        self.assertIsNone(assemble_digital(INVERT))
        top, pins, _, _ = assemble_digital(INVERT + "\nmain { a=input; y=output; Invert(a,y); }")
        self.assertEqual((top, pins), ("main", ("a", "y")))
        self.assertIsNone(digital_library_interfaces(NESTED))


if __name__ == "__main__":
    unittest.main()
