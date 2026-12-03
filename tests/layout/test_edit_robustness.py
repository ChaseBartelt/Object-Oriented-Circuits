"""Edits and restored placements cope with stale references instead of raising."""

import json
import unittest

from circuitlab.language.compiler import compile_circuit
from circuitlab.layout.checks import preserves_nets
from circuitlab.layout.editing import move_symbol, move_symbols, move_wire, symbol_wire_alignments
from circuitlab.layout.geometry import Layout
from circuitlab.layout.grid import align_layout
from circuitlab.layout.perfboard import rotate_perfboard_part
from circuitlab.layout.persistence import pack_layout, restore_layout
from circuitlab.model.graph import CircuitError


class StaleReferenceTest(unittest.TestCase):
    def setUp(self):
        self.circuit = compile_circuit("R1(1k) between(a,b);\nC1(1u) between(b,0);", render_only=True)
        resistor, capacitor = self.circuit.components
        self.ground = (6, -1)
        self.drawing = Layout(
            symbols=[(resistor, (0, 0), (2, 0), "+"), (capacitor, (4, 0), (6, 0), "+")],
            positions={"R1": (0, 0), "C1": (4, 0)},
            wires={"b": [((2, 0), (4, 0))], "0": [((6, 0), self.ground)]},
            grounds=[self.ground],
            ground_rotations={self.ground: 1},
        )
        self.assertTrue(preserves_nets(self.circuit, self.drawing))

    def test_restore_drops_names_and_rotations_of_grounds_that_no_longer_exist(self):
        record = json.loads(json.dumps(pack_layout(self.drawing)))
        record["ground_names"].append([[9, 9], "0"])
        record["ground_rotations"].append([[9, 9], 2])
        restored = restore_layout(record, self.circuit, ())
        self.assertIsNotNone(restored)
        self.assertEqual(restored.grounds, [self.ground])
        self.assertEqual(restored.ground_names, {})
        self.assertEqual(restored.ground_rotations, {self.ground: 1})
        # Dragging a selection rebuilds both tables from the grounds it knows about.
        moved = move_symbols(self.circuit, restored, {"R1"}, (0, 1))
        self.assertIsNotNone(moved)
        self.assertTrue(preserves_nets(self.circuit, moved))
        self.assertEqual(moved.ground_rotations, {self.ground: 1})

    def test_restore_still_rejects_a_malformed_entry_for_a_missing_ground(self):
        for field, entry in (("ground_rotations", [[9, 9], 7]), ("ground_names", [[9], "0"])):
            with self.subTest(field=field):
                record = json.loads(json.dumps(pack_layout(self.drawing)))
                record[field].append(entry)
                self.assertIsNone(restore_layout(record, self.circuit, ()))

    def test_restore_rejects_a_ground_or_connector_label_offset_without_a_position(self):
        for key in (["ground", 6], ["connector", "a", "b"], ["ground", 6, -1, 0], ["connector", 6, None]):
            with self.subTest(key=key):
                record = json.loads(json.dumps(pack_layout(self.drawing)))
                record["label_offsets"].append([key, [0, .5]])
                self.assertIsNone(restore_layout(record, self.circuit, ()))
        record = json.loads(json.dumps(pack_layout(self.drawing)))
        record["label_offsets"] = [[["ground", 6, -1], [0, .5]], [["net", "b"], [0, .25]],
                                   [["component", "R1"], [1, 0]]]
        restored = restore_layout(record, self.circuit, ())
        self.assertEqual(restored.label_offsets, {("ground", 6, -1): (0, .5), ("net", "b"): (0, .25),
                                                  ("component", "R1"): (1, 0)})
        # Aligning snaps the positions inside ground and connector keys.
        aligned = align_layout(self.circuit, restored)
        self.assertIsNotNone(aligned)
        self.assertIn(("ground", 6, -1), aligned.label_offsets)

    def test_moving_or_aligning_a_symbol_that_is_not_in_the_drawing_is_refused(self):
        self.assertIsNone(move_symbol(self.circuit, self.drawing, "R9", (1, 0)))
        self.assertIsNone(move_symbol(self.circuit, self.drawing, "R9", (0, 0), rotate=1))
        self.assertEqual(symbol_wire_alignments(self.drawing, "R9"), (None, {}))

    def test_sliding_a_wire_of_a_net_without_wires_changes_nothing(self):
        self.assertNotIn("a", self.drawing.wires)
        moved, offset = move_wire(self.circuit, self.drawing, "a", ((0, 0), (0, 1)), .5)
        self.assertIs(moved, self.drawing)
        self.assertIsNone(offset)

    def test_rotating_a_perfboard_part_that_is_not_placed_reports_a_circuit_error(self):
        circuit = compile_circuit("perf[A-R,1-24];\nR1(1k) between(a,b);\nC1(1u) between(b,0);",
                                  render_only=True)
        resistor, capacitor = circuit.components
        drawing = Layout(
            symbols=[(resistor, (0, 0), (2, 0), "+"), (capacitor, (4, 0), (6, 0), "+")],
            positions={"R1": (0, 0), "C1": (4, 0)}, wires={"b": [((2, 0), (4, 0))]}, pin_grid=1,
        )
        with self.assertRaisesRegex(CircuitError, 'Part "R9" is not in this perfboard layout'):
            rotate_perfboard_part(circuit, drawing, "R9", 1)
        self.assertIs(rotate_perfboard_part(circuit, drawing, "R9", 4), drawing)


if __name__ == "__main__":
    unittest.main()
