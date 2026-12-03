"""Automatic drawings label busy supply and reference nets instead of wiring them."""

import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

from circuitlab.language.compiler import compile_circuit
from circuitlab.layout.checks import preserves_nets
from circuitlab.layout.hierarchy import hood_levels
from circuitlab.layout.persistence import pack_layout, restore_layout
from circuitlab.layout.editing import move_symbol
from circuitlab.layout.rails import RAIL_PINS, SUPPLY_PINS, label_rails, rail_nets, restore_rails, split_rails
from circuitlab.layout.route_quality import crossing_count
from circuitlab.layout.routing import schematic_layout
from circuitlab.layout.shorten import wire_length
from circuitlab.math.report import component_labels
from circuitlab.model.graph import Circuit, Component
from circuitlab.viewer.schematic import build_schematic_layout

ROOT = Path(__file__).parent.parent.parent
MIXER = ROOT / "tests" / "fixtures" / "three_band_mixer.ckt"
# Three chip stages in a row sharing two supplies, each with its own decoupling capacitors.
CHIPS = """
include("LT1677");
f = 1k;
Vin(100mV) between(input, 0);
Vpos(5V) between(vcc, 0);
Vneg(-5V) between(vee, 0);
main {
    C1(560nF) between(input, a_in);
    R1(10k) between(a_in, a_minus);
    R2(22k) between(a_out, a_minus);
    LT1677(t1, a_minus, 0, vee, n1, a_out, vcc, t2);
    Ca(100nF) between(vcc, 0);
    Cb(100nF) between(vee, 0);
    R3(10k) between(a_out, b_minus);
    R4(10k) between(b_out, b_minus);
    LT1677(t3, b_minus, 0, vee, n2, b_out, vcc, t4);
    Cc(100nF) between(vcc, 0);
    Cd(100nF) between(vee, 0);
    R5(10k) between(b_out, c_minus);
    R6(47k) between(c_out, c_minus);
    LT1677(t5, c_minus, 0, vee, n3, c_out, vcc, t6);
    Ce(100nF) between(vcc, 0);
    Cf(100nF) between(vee, 0);
    Rload(100) between(c_out, out);
}
"""


def top_level(source):
    text = source if isinstance(source, str) else source.read_text(encoding="utf-8")
    _, circuit, _, _ = next(hood_levels(compile_circuit(text, render_only=True), set()))
    return circuit


def biased(loads, *, mode="mixed", second_source=True):
    """A signal source, a 2.5 V reference and `loads` resistors hanging on that reference."""
    parts = [Component("Vref", "V", "ref", "0", 0, dc=2.5)]
    if second_source:
        parts.append(Component("Vin", "V", "input", "0", 1))
    for index in range(loads):
        parts.append(Component(f"R{index + 1}", "R", "ref", f"n{index + 1}", 1000))
        parts.append(Component(f"C{index + 1}", "C", f"n{index + 1}", "input" if second_source else "0", 1e-6))
    return Circuit(mode, components=parts)


class RailNetsTest(unittest.TestCase):
    def test_busy_reference_held_by_a_steady_source_is_a_rail(self):
        self.assertEqual(rail_nets(biased(RAIL_PINS - 1)), {"ref"})      # the source pin counts too
        self.assertEqual(rail_nets(biased(RAIL_PINS - 2)), frozenset())  # one pin short: stays wired

    def test_in_a_dc_circuit_every_busy_source_net_counts(self):
        # Without an AC signal nothing tells an input from a supply, so pin count decides.
        self.assertEqual(rail_nets(biased(RAIL_PINS, mode="dc")), {"ref", "input"})
        self.assertEqual(rail_nets(biased(RAIL_PINS, mode="mixed")), {"ref"})

    def test_the_only_source_is_the_input_and_stays_wired(self):
        self.assertEqual(rail_nets(biased(8, mode="dc", second_source=False)), frozenset())
        self.assertEqual(rail_nets(top_level(ROOT / "examples" / "diodes.ckt")), frozenset())

    def test_signal_sources_ports_and_ground_are_never_rails(self):
        circuit = biased(6)
        self.assertNotIn("input", rail_nets(circuit))                     # six pins, but it carries the signal
        self.assertNotIn("0", rail_nets(circuit))
        self.assertEqual(rail_nets(circuit, boundary={"ref": (0, 0)}), frozenset())
        circuit.connector_pins = ("ref",)
        self.assertEqual(rail_nets(circuit), frozenset())

    def test_amplifier_supply_nets_are_rails_once_busy(self):
        def powered(count):
            parts = [Component("Vin", "V", "input", "0", 1), Component("Vcc", "V", "vcc", "0", 9)]
            for index in range(count):
                parts.append(Component(f"U{index}", "O", f"out{index}", "0", in_plus="input",
                                       in_minus=f"out{index}", vplus="vcc", vminus="0"))
            return Circuit("ac", components=parts)
        self.assertEqual(rail_nets(powered(SUPPLY_PINS - 1)), {"vcc"})
        self.assertEqual(rail_nets(powered(SUPPLY_PINS - 2)), frozenset())

    def test_a_chip_names_its_supply_pins(self):
        # In an AC file a plain 5 V source is not marked steady, so the pin names decide.
        self.assertEqual(rail_nets(top_level(CHIPS)), {"vcc", "vee"})

    def test_example_circuits(self):
        self.assertEqual(rail_nets(top_level(MIXER)), {"ref"})
        self.assertEqual(rail_nets(top_level(ROOT / "examples/advanced/schematics/03_active_crossover.ckt")), frozenset())


class SplitRailsTest(unittest.TestCase):
    def test_every_rail_pin_gets_its_own_net_and_nothing_else_changes(self):
        circuit = biased(5)
        split, alias = split_rails(circuit, {"ref"})
        self.assertEqual(len(alias), 6)
        self.assertEqual(set(alias.values()), {"ref"})
        nets = Counter(net for part in split.components for net in part.terminal_nets)
        self.assertTrue(all(nets[name] == 1 for name in alias))
        self.assertNotIn("ref", nets)
        for before, after in zip(circuit.components, split.components):
            self.assertEqual(before.name, after.name)
            self.assertEqual([net for net in before.terminal_nets if net != "ref"],
                             [net for net in after.terminal_nets if net not in alias])

    def test_restore_gives_back_the_real_parts_under_one_shared_label(self):
        circuit = biased(5)
        labels = component_labels(circuit)
        drawing = schematic_layout(circuit, labels, "auto")
        self.assertTrue(preserves_nets(circuit, drawing))
        self.assertEqual(Counter(part for part, *_ in drawing.symbols), Counter(circuit.components))
        marks = [(net, name) for net, _, name, *_ in drawing.connectors]
        self.assertEqual(marks, [("ref", "ref")] * 6)
        self.assertTrue(all(net in {part_net for part in circuit.components for part_net in part.terminal_nets}
                            for net in drawing.wires))

    def test_restore_without_rails_is_the_same_drawing(self):
        circuit = biased(2)
        drawing = schematic_layout(circuit, component_labels(circuit), "auto")
        self.assertIs(restore_rails(circuit, drawing, {}), drawing)
        self.assertIsNone(restore_rails(circuit, None, {"x": "ref"}))

    def test_rail_label_avoids_a_name_another_connector_uses(self):
        circuit = biased(5)
        split, alias = split_rails(circuit, {"ref"})
        drawing = schematic_layout(split, component_labels(circuit), "labeled")
        taken = next(index for index, item in enumerate(drawing.connectors) if item[0] not in alias)
        net, at, _, *rest = drawing.connectors[taken]
        for index, item in enumerate(drawing.connectors):
            if item[0] == net:
                drawing.connectors[index] = (net, item[1], "REF", *item[3:])
        restored = restore_rails(circuit, drawing, alias)
        names = {name for rail, _, name, *_ in restored.connectors if rail == "ref"}
        self.assertEqual(names, {"ref2"})
        self.assertTrue(preserves_nets(circuit, restored))


class LabeledRailDrawingTest(unittest.TestCase):
    def test_other_modes_keep_their_wiring_style(self):
        circuit = biased(5)
        labels = component_labels(circuit)
        self.assertFalse(schematic_layout(circuit, labels, "wired").connectors)
        self.assertTrue(preserves_nets(circuit, schematic_layout(circuit, labels, "labeled")))

    def test_mixer_reference_is_labeled_and_the_drawing_has_far_fewer_crossings(self):
        circuit = top_level(MIXER)
        drawing = build_schematic_layout(circuit, "auto")
        self.assertTrue(drawing.pin_grid)
        self.assertTrue(preserves_nets(circuit, drawing))
        self.assertEqual({net for net, *_ in drawing.connectors}, {"ref"})
        self.assertEqual({name for _, _, name, *_ in drawing.connectors}, {"ref"})
        self.assertLess(crossing_count(drawing), 45)          # 66 with the reference wired
        restored = restore_layout(pack_layout(drawing), circuit, ())
        self.assertTrue(preserves_nets(circuit, restored))
        self.assertEqual(len(restored.connectors), len(drawing.connectors))


class ChipRailDrawingTest(unittest.TestCase):
    """Chip drawings keep their placement; only the rail wiring is cut back to labels."""

    @classmethod
    def setUpClass(cls):
        cls.circuit = top_level(CHIPS)
        labels = component_labels(cls.circuit)
        cls.drawing = schematic_layout(cls.circuit, labels, "auto")
        with mock.patch("circuitlab.layout.routing.rail_nets", return_value=frozenset()):
            cls.wired = schematic_layout(cls.circuit, labels, "auto")

    def test_parts_stay_put_and_supplies_become_labels(self):
        self.assertFalse(self.wired.connectors and {"vcc", "vee"} & {net for net, *_ in self.wired.connectors})
        self.assertEqual([(part.name, a, b) for part, a, b, _ in self.drawing.symbols],
                         [(part.name, a, b) for part, a, b, _ in self.wired.symbols])
        self.assertTrue(preserves_nets(self.circuit, self.drawing))
        marks = Counter(net for net, *_ in self.drawing.connectors if net in {"vcc", "vee"})
        self.assertEqual(set(marks), {"vcc", "vee"})
        self.assertEqual({name for net, _, name, *_ in self.drawing.connectors if net in marks}, {"vcc", "vee"})
        self.assertLess(crossing_count(self.drawing), crossing_count(self.wired))
        self.assertLess(wire_length(self.drawing), .75 * wire_length(self.wired))

    def test_neighbouring_pins_keep_their_wire_and_share_a_label(self):
        # Seven pins sit on each supply; the three decoupling capacitors stay on one short bus.
        marks = Counter(net for net, *_ in self.drawing.connectors)
        pins = Counter(net for net, _ in self.drawing.pins())
        for rail in ("vcc", "vee"):
            self.assertEqual(pins[rail], 7)
            self.assertLess(marks[rail], pins[rail])
            self.assertGreater(marks[rail], 1)

    def test_one_tight_cluster_stays_wired(self):
        circuit = top_level("""
        V1(1V) between(vin, 0);
        R1(1k) between(vin, out);
        C1(1uF) between(out, 0);
        """)
        drawing = schematic_layout(circuit, component_labels(circuit), "auto")
        self.assertIs(label_rails(drawing, {"out"}), drawing)
        self.assertIs(label_rails(drawing, frozenset()), drawing)

    def test_viewer_drawing_snaps_persists_and_can_be_edited(self):
        drawing = build_schematic_layout(self.circuit, "auto")
        self.assertTrue(drawing.pin_grid)
        self.assertTrue(preserves_nets(self.circuit, drawing))
        self.assertEqual({net for net, *_ in drawing.connectors} & {"vcc", "vee"}, {"vcc", "vee"})
        restored = restore_layout(pack_layout(drawing), self.circuit, ())
        self.assertTrue(preserves_nets(self.circuit, restored))
        self.assertEqual(len(restored.connectors), len(drawing.connectors))
        chip = next(part.name for part, *_ in drawing.symbols if part.kind == "H")
        moved = move_symbol(self.circuit, drawing, chip, (1, 0))
        self.assertTrue(moved is None or preserves_nets(self.circuit, moved))


if __name__ == "__main__":
    unittest.main()
