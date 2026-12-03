"""Reject a bit assignment to a scalar output wherever it appears in the chip."""
# A scalar that is assigned whole and then indexed used to reach range(None) and
# escape as a TypeError; the indexed row is the source mistake to report.

import unittest

from circuitlab.exporters.verilog import compile_chips, export_verilog
from circuitlab.model.graph import CircuitError

CHIP = "chip T(a, b, x) {{\n a, b = input; x = output;\n{body}\n}}"


class IndexedScalarOutputTest(unittest.TestCase):
    def test_index_after_whole_assignment_reports_the_indexed_row(self):
        with self.assertRaises(CircuitError) as caught:
            export_verilog(CHIP.format(body=" x = a;\n x[0] = b;"))
        self.assertEqual(caught.exception.line, 4)
        self.assertIn('outside declared vector "x"', caught.exception.message)

    def test_index_before_whole_assignment_reports_the_indexed_row(self):
        with self.assertRaises(CircuitError) as caught:
            export_verilog(CHIP.format(body=" x[0] = b;\n x = a;"))
        self.assertEqual(caught.exception.line, 3)

    def test_out_of_range_index_on_a_one_line_chip_is_a_source_error(self):
        with self.assertRaises(CircuitError) as caught:
            compile_chips("chip C(y) { y = output; y = 1; y[32] = 100; }")
        self.assertEqual(caught.exception.line, 1)

    def test_scalar_wire_indexed_inside_a_branch_is_a_source_error(self):
        body = " w = wire;\n w = a;\n if (b) {\n x = w;\n } else {\n w[0] = a;\n x = a;\n }"
        with self.assertRaises(CircuitError):
            export_verilog(CHIP.format(body=body))

    def test_vector_bits_still_combine_with_scalar_outputs(self):
        source = "chip T(a, b, x, y) {\n a, b = input; x[2] = output; y = output;\n x[0] = a;\n x[1] = b;\n y = a & b;\n}"
        verilog = export_verilog(source)
        self.assertIn("assign y = a & b;", verilog)
        self.assertIn("{b, a}", verilog)


if __name__ == "__main__":
    unittest.main()
