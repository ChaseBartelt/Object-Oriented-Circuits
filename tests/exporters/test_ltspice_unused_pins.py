"""Export packages whose pins join no component (NC, offset trim) to LTspice."""
# Such a pin's net has no node in the solver graph, yet the parent sheet still draws
# and flags its contact. It must keep a net of its own instead of failing the export.

import unittest
from pathlib import Path

from circuitlab.exporters.ltspice import export_hierarchy
from circuitlab.language.compiler import compile_circuit
from circuitlab.layout.hierarchy import hood_levels
from circuitlab.layout.routing import fast_layout, schematic_layout
from circuitlab.math.report import component_labels
from tests.exporters.test_ltspice import read_connections

ROOT = Path(__file__).resolve().parents[2]
BUFFER = "chip Buf(a, b, nc) {\n R1(1k) between(a, b);\n}\n"


def block_pins(files):
    return {name.removesuffix(".asy"): [tuple(map(int, row.split()[1:3])) for row in text.splitlines()
                                        if row.startswith("PIN ")]
            for name, text in files.items() if name.endswith(".asy")}


class UnusedPackagePinTest(unittest.TestCase):
    def export(self, source, mode="fast", path=None):
        circuit = compile_circuit(source, path=path)
        top = next(hood_levels(circuit, set()))[1]
        labels = component_labels(top)
        layout = fast_layout(top, labels) if mode == "fast" else schematic_layout(top, labels, mode)
        return export_hierarchy(circuit, layout)

    def test_unused_pin_keeps_its_own_net_on_the_parent_sheet(self):
        source = BUFFER + "main {\n V1(5) between(in, 0);\n Buf(in, out, spare);\n R2(1k) between(out, 0);\n}"
        for mode in ("fast", "auto", "labeled"):
            with self.subTest(mode=mode):
                sheet, files, _ = self.export(source, mode)
                actual = read_connections(sheet, block_pins(files))
                self.assertEqual(actual["X_Buf"][0], ("in", "out", "spare"))
                self.assertEqual(actual["R2"][0], ("out", "0"))

    def test_unused_pin_net_differing_only_in_case_is_renamed(self):
        source = BUFFER + "main {\n V1(5) between(in, 0);\n Buf(in, out, OUT);\n R2(1k) between(out, 0);\n}"
        sheet, files, _ = self.export(source)
        self.assertEqual(read_connections(sheet, block_pins(files))["X_Buf"][0], ("in", "out", "OUT_2"))

    def test_unused_pin_of_a_nested_package_is_named_on_its_child_sheet(self):
        source = ("chip Inner(a, b, nc) {\n R1(1k) between(a, b);\n}\n"
                  "chip Outer(x, y) {\n Inner(x, y, loose);\n}\n"
                  "main {\n V1(5) between(in, 0);\n Outer(in, out);\n R2(1k) between(out, 0);\n}")
        sheet, files, _ = self.export(source)
        pins = block_pins(files)
        self.assertEqual(read_connections(sheet, pins)["X_Outer"][0], ("in", "out"))
        outer, = (text for name, text in files.items() if name.startswith("ec_outer_") and name.endswith(".asc"))
        self.assertEqual(read_connections(outer, pins)["X_Inner"][0], ("x", "y", "Outer_1_loose"))

    def test_bundled_op_amp_example_exports_its_trim_and_nc_pins(self):
        path = ROOT / "examples" / "lab9chip.ckt"
        sheet, files, _ = self.export(path.read_text(encoding="utf-8-sig"), path=path)
        self.assertEqual(read_connections(sheet, block_pins(files))["X_LT1677"][0],
                         ("trim1", "w1", "0", "vee", "nc5", "output", "vcc", "trim8"))


if __name__ == "__main__":
    unittest.main()
