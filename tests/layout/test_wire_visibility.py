"""Selective wire hiding changes presentation, never source connectivity."""

from dataclasses import replace
import unittest

from circuitlab.language.compiler import compile_circuit
from circuitlab.layout.board_layers import layer_wires, set_wire_layer, wire_subset
from circuitlab.layout.checks import mark_crossings, preserves_nets
from circuitlab.layout.editing import move_symbol, move_wire
from circuitlab.layout.geometry import Layout
from circuitlab.layout.persistence import pack_layout
from circuitlab.layout.wire_visibility import (
    remap_hidden_wires, restore_hidden_wires, set_wire_visible, visible_wire_layout, visible_wires,
)


class WireVisibilityTest(unittest.TestCase):
    def branch(self, *, board=False):
        source = """R1(1k) between(a,b);
        R2(2k) between(a,c);
        R3(3k) between(a,d);
        R4(4k) between(x,y);
        R5(5k) between(x,z);
        """ + ("\nperf[A-R,1-24];" if board else "")
        circuit = compile_circuit(source, render_only=True)
        first, second, third, fourth, fifth = circuit.components
        symbols = [(first, (0, 0), (0, -2), "+"), (second, (6, 0), (8, 0), "+"),
                   (third, (3, 4), (5, 4), "+"), (fourth, (10, -5), (12, -5), "+"),
                   (fifth, (10, -8), (12, -8), "+")]
        drawing = Layout(symbols=symbols, positions={part.name: a for part, a, *_ in symbols}, pin_grid=1 if board else .25,
                         wires={"a": [((0, 0), (6, 0)), ((3, 0), (3, 4))],
                                "x": [((10, -5), (10, -8))]})
        return circuit, drawing

    def test_pin_removes_only_its_branch_and_keeps_the_electrical_union(self):
        circuit, original = self.branch()
        before = pack_layout(original)
        hidden = set_wire_visible(original, "a", pin=(0, 0))
        self.assertEqual(hidden.hidden_wires, {"a": [((0, 0), (3, 0))]})
        self.assertEqual(hidden.wires, original.wires)
        self.assertEqual(hidden.symbols, original.symbols)
        self.assertEqual(hidden.underside_wires, original.underside_wires)
        self.assertEqual(visible_wires(hidden)["x"], original.wires["x"])
        self.assertTrue(wire_subset([((3, 0), (6, 0)), ((3, 0), (3, 4))], visible_wires(hidden)["a"]))
        self.assertTrue(preserves_nets(circuit, hidden))
        self.assertEqual(pack_layout(original), before)
        self.assertEqual(replace(hidden, hidden_wires={}), original)

    def test_click_location_on_a_long_wire_selects_the_correct_side_of_a_tee(self):
        _, original = self.branch()
        hidden = set_wire_visible(original, "a", edge=((0, 0), (6, 0)), point=(5, 0))
        self.assertEqual(hidden.hidden_wires, {"a": [((3, 0), (6, 0))]})
        self.assertTrue(wire_subset([((0, 0), (3, 0))], visible_wires(hidden)["a"]))

    def test_restore_one_branch_one_net_or_every_hidden_wire(self):
        _, original = self.branch()
        hidden = set_wire_visible(set_wire_visible(original, "a", pin=(0, 0)), "x")
        restored = set_wire_visible(hidden, "a", pin=(0, 0), visible=True)
        self.assertNotIn("a", restored.hidden_wires)
        self.assertIn("x", restored.hidden_wires)
        self.assertEqual(restore_hidden_wires(hidden, "a"), restored)
        self.assertEqual(restore_hidden_wires(hidden), original)
        self.assertIs(restore_hidden_wires(original), original)
        self.assertIs(set_wire_visible(hidden, "x"), hidden)

    def test_partial_hidden_subsegment_can_be_restored_from_edge_or_pin(self):
        _, original = self.branch()
        hidden = replace(original, hidden_wires={"a": [((1.25, 0), (2.5, 0))]})
        shown = visible_wires(hidden)["a"]
        self.assertTrue(wire_subset([((0, 0), (1.25, 0)), ((2.5, 0), (6, 0))], shown))
        self.assertFalse(wire_subset([((1.25, 0), (2.5, 0))], shown))
        self.assertEqual(set_wire_visible(hidden, "a", edge=((1.25, 0), (2.5, 0)), visible=True), original)
        self.assertEqual(set_wire_visible(hidden, "a", pin=(0, 0), visible=True), original)

    def test_perfboard_underside_branch_removal_does_not_reassign_faces(self):
        circuit, original = self.branch(board=True)
        original = set_wire_layer(original, "a", pin=(0, 0))
        original = set_wire_layer(original, "x", pin=(10, -5))
        hidden = set_wire_visible(original, "a", edge=((0, 0), (3, 0)), point=(1, 0))
        self.assertEqual(hidden.underside_wires, original.underside_wires)
        self.assertEqual(layer_wires(hidden, underside=True), layer_wires(original, underside=True))
        self.assertEqual(visible_wires(hidden)["x"], visible_wires(original)["x"])
        self.assertTrue(preserves_nets(circuit, hidden))

    def test_hidden_source_pin_intent_follows_component_moves(self):
        circuit, original = self.branch()
        original = set_wire_visible(original, "a", pin=(0, 0))
        moved = move_symbol(circuit, original, "R1", (-2, 1))
        self.assertIsNotNone(moved)
        result = remap_hidden_wires(original, moved)
        self.assertTrue(result.hidden_wires)
        self.assertTrue(wire_subset([((3, 0), (6, 0)), ((3, 0), (3, 4))], visible_wires(result)["a"]))
        self.assertFalse(any((-2, 1) in edge for edge in visible_wires(result).get("a", ())))
        self.assertTrue(preserves_nets(circuit, result))
        self.assertEqual(result.underside_wires, moved.underside_wires)

    def test_hidden_branch_intent_follows_wire_slides_without_hiding_other_arms(self):
        circuit, original = self.branch()
        original = set_wire_visible(original, "a", pin=(0, 0))
        moved, _ = move_wire(circuit, original, "a", ((0, 0), (6, 0)), -1)
        self.assertIsNotNone(moved)
        result = remap_hidden_wires(original, moved)
        self.assertFalse(any((0, 0) in edge for edge in visible_wires(result).get("a", ())))
        self.assertTrue(wire_subset([((3, -1), (6, -1)), ((3, -1), (3, 4))], visible_wires(result)["a"]))
        self.assertTrue(preserves_nets(circuit, result))

    def test_legacy_whole_view_visibility_and_empty_remap_remain_compatible(self):
        _, original = self.branch()
        self.assertEqual(visible_wires(replace(original, wires_visible=False)), {})
        self.assertIs(remap_hidden_wires(original, original), original)

    def test_hidden_crossing_leaves_no_gap_in_the_remaining_visible_wire(self):
        _, original = self.branch()
        crossing = replace(original, wires={**original.wires, "x": [((2, -2), (2, 2))]},
                           crossings={}, junctions={}, labels={"a": (2, 0)})
        mark_crossings(crossing)
        self.assertTrue(crossing.crossings)
        before = pack_layout(crossing)
        hidden = set_wire_visible(crossing, "x")
        painted = visible_wire_layout(hidden)
        self.assertNotIn("x", painted.wires)
        self.assertFalse(painted.crossings)
        self.assertEqual(pack_layout(crossing), before)
        self.assertEqual(hidden.crossings, crossing.crossings)

    def test_removed_tee_arm_erases_the_orphan_dot_but_other_tees_keep_theirs(self):
        _, original = self.branch()
        original = replace(original, junctions={"a": [(3, 0)]})
        self.assertIs(visible_wire_layout(original), original)
        hidden = set_wire_visible(original, "a", pin=(0, 0))
        self.assertNotIn((3, 0), visible_wire_layout(hidden).junctions.get("a", ()))
        other = set_wire_visible(original, "x")
        self.assertIn((3, 0), visible_wire_layout(other).junctions["a"])

    def test_paint_layout_clips_back_metadata_without_changing_real_faces(self):
        _, original = self.branch(board=True)
        original = set_wire_layer(original, "a", pin=(0, 0))
        hidden = set_wire_visible(original, "a", pin=(0, 0))
        self.assertTrue(hidden.underside_wires)
        painted = visible_wire_layout(hidden)
        self.assertFalse(painted.underside_wires)
        self.assertEqual(hidden.underside_wires, original.underside_wires)

    def test_fresh_reroute_with_empty_metadata_retains_hidden_pin_intent(self):
        circuit, original = self.branch()
        original = set_wire_layer(original, "x", pin=(10, -5))
        original = set_wire_visible(original, "a", pin=(0, 0))
        routed = replace(original, hidden_wires={}, wires={**original.wires,
                         "a": [((0, 0), (0, 1)), ((0, 1), (3, 1)), ((3, 1), (3, 0)),
                               ((3, 0), (6, 0)), ((3, 0), (3, 4))]})
        remapped = remap_hidden_wires(original, routed)
        self.assertTrue(remapped.hidden_wires)
        self.assertFalse(any((0, 0) in edge for edge in visible_wires(remapped).get("a", ())))
        self.assertTrue(wire_subset([((3, 0), (6, 0)), ((3, 1), (3, 4))], visible_wires(remapped)["a"]))
        self.assertEqual(remapped.underside_wires, original.underside_wires)
        self.assertTrue(preserves_nets(circuit, remapped))
        restored = restore_hidden_wires(original)
        self.assertIs(remap_hidden_wires(original, restored), restored)


if __name__ == "__main__":
    unittest.main()
