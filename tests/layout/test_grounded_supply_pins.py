"""Grounded op-amp supply pins keep their own ground symbols in routed drawings."""
# Two grounded amplifier inputs share one symbol through a short link. A grounded supply pin is
# not next to an input, so the same link would leave it hanging or touching the other input.

import unittest

from circuitlab.language.compiler import compile_circuit
from circuitlab.layout.checks import preserves_nets
from circuitlab.layout.geometry import symbol_pins
from circuitlab.layout.hierarchy import hood_levels
from circuitlab.layout.routing import connected_layout, fast_layout, schematic_layout
from circuitlab.math.report import component_labels


SINGLE_SUPPLY = (
    'V1(5) between(vcc,0);\nV2(1) between(input,0);\n'
    'R1(10k) between(input,minus);\nR2(10k) between(minus,out);\n'
)
STAGE_CHIP = """
chip Stage(input, out, vcc, gnd) {
    R1(10k) between(input, minus);
    R2(10k) between(minus, out);
    op1(gnd, minus, out, vcc, gnd);
}
V1(5) between(vcc, 0);
V2(1) between(signal, 0);
main { Stage(signal, out, vcc, 0); }
"""


def grounded_pins(drawing, name):
    amp = next(symbol for symbol in drawing.symbols if symbol[0].name == name)
    return [at for net, at in symbol_pins(*amp) if net == "0"]


class GroundedSupplyPinsTest(unittest.TestCase):
    def assert_each_pin_has_a_ground(self, circuit, drawing, name="op1"):
        self.assertTrue(preserves_nets(circuit, drawing))
        for pin in grounded_pins(drawing, name):
            lead, = [edge for edge in drawing.wires["0"] if pin in edge]
            self.assertIn(lead[lead[0] == pin], drawing.grounds)

    def test_single_supply_amplifier_routes_with_a_grounded_input(self):
        for amplifier in ('op1(0,minus,out,vcc,0);', 'op1(0,minus,out,0,vcc);', 'op1(0,minus,out,0,0);'):
            circuit = compile_circuit(SINGLE_SUPPLY + amplifier, render_only=True)
            labels = component_labels(circuit)
            with self.subTest(amplifier=amplifier, style="fast"):
                self.assert_each_pin_has_a_ground(circuit, fast_layout(circuit, labels))
            for style, build in (
                ("connected", lambda: connected_layout(circuit, labels)),
                ("auto", lambda: schematic_layout(circuit, labels, "auto")),
                ("routed", lambda: schematic_layout(circuit, labels, "routed")),
            ):
                with self.subTest(amplifier=amplifier, style=style):
                    self.assertTrue(preserves_nets(circuit, build()))

    def test_lone_amplifier_with_both_supplies_grounded(self):
        circuit = compile_circuit('op1(plus,minus,out,0,0);', render_only=True)
        labels = component_labels(circuit)
        for mode in ("auto", "routed"):
            with self.subTest(mode=mode):
                drawing = schematic_layout(circuit, labels, mode)
                self.assertTrue(preserves_nets(circuit, drawing))
                self.assertEqual(len(drawing.grounds), 2)

    def test_opened_chip_draws_its_single_supply_stage(self):
        circuit = compile_circuit(STAGE_CHIP, render_only=True)
        _, inner, _, boundary = list(hood_levels(circuit, {"@method:0"}))[-1]
        drawing = fast_layout(inner, component_labels(inner), boundary=boundary)
        name = next(part.name for part in inner.components if part.kind == "O")
        self.assert_each_pin_has_a_ground(inner, drawing, name)

    def test_two_grounded_inputs_still_share_one_ground_symbol(self):
        circuit = compile_circuit('op1(0,0,out,vcc,vee);', render_only=True)
        drawing = fast_layout(circuit, component_labels(circuit))
        self.assertTrue(preserves_nets(circuit, drawing))
        upper, lower = sorted(grounded_pins(drawing, "op1"), key=lambda at: -at[1])
        self.assertEqual(len(drawing.grounds), 1)
        self.assertIn(((upper[0] - .6, lower[1]), (upper[0] - .6, upper[1])), drawing.wires["0"])


if __name__ == "__main__":
    unittest.main()
