"""Compact board placement respects physical locks, lengths, and source nets."""

from dataclasses import replace
import unittest
from unittest.mock import patch

from circuitlab.language.compiler import compile_circuit
from circuitlab.layout.board_placement import optimize_board_placement
from circuitlab.layout.board_routing import _physical_owners, optimize_board_wiring
from circuitlab.layout.checks import preserves_nets
from circuitlab.layout.editing import split_wire
from circuitlab.layout.geometry import Layout, routed_pins
from circuitlab.layout.hierarchy import hood_levels
from circuitlab.layout.perfboard import valid_perfboard_layout
from circuitlab.layout.persistence import pack_layout
from circuitlab.layout.route_quality import wire_length


class BoardPlacementTest(unittest.TestCase):
    def spread(self, *, excluded=False):
        source = """perf[A-R,1-24] EXCLUSION;
        Ranchor(1k) between(a,b);
        C1(100n) between(b,c);
        Rload(2k) between(c,0);
        """.replace("EXCLUSION", "exclude[Vexternal]" if excluded else "")
        if excluded:
            source += "\nVexternal(5V) between(a,0);"
        circuit = compile_circuit(source, render_only=True)
        anchor, capacitor, load = circuit.components[:3]
        symbols = [(anchor, (2, -3), (4, -3), "+"), (capacitor, (14, -3), (20, -3), "+"),
                   (load, (18, -12), (20, -12), "+")]
        if excluded:
            symbols.append((circuit.components[3], (3, 3), (3, 5), "+"))
        drawing = Layout(symbols=symbols, positions={part.name: a for part, a, *_ in symbols}, pin_grid=1,
                         locked_parts=frozenset({"Ranchor"}),
                         wires={"b": [((4, -3), (14, -3))],
                                "c": [((20, -3), (22, -3)), ((22, -3), (22, -10)),
                                      ((22, -10), (16, -10)), ((16, -10), (16, -12)),
                                      ((16, -12), (18, -12))]})
        return circuit, drawing

    def test_moves_and_rotates_unlocked_parts_near_their_connected_locked_anchor(self):
        circuit, original = self.spread()
        before = pack_layout(original)
        baseline = optimize_board_wiring(circuit, original)
        optimized = optimize_board_placement(circuit, original)
        self.assertEqual(optimized.symbols[0], original.symbols[0])
        self.assertEqual(optimized.rotations.get("Ranchor", 0), original.rotations.get("Ranchor", 0))
        self.assertEqual(optimized.locked_parts, original.locked_parts)
        self.assertNotEqual(optimized.symbols[1:], original.symbols[1:])
        self.assertLess(wire_length(optimized), wire_length(baseline))
        self.assertTrue(valid_perfboard_layout(circuit, optimized))
        self.assertTrue(preserves_nets(circuit, optimized))
        self.assertEqual([part for part, *_ in optimized.symbols], circuit.components)
        capacitor = next(symbol for symbol in optimized.symbols if symbol[0].name == "C1")
        pins = [at for _, at in routed_pins(capacitor, optimized.rotations.get("C1", 0), 1)]
        self.assertEqual(sum(abs(a - b) for a, b in zip(*pins)), 6)
        self.assertEqual(pack_layout(original), before)

    def test_all_locked_parts_keep_exact_endpoints_rotation_and_identity(self):
        circuit, original = self.spread()
        original = replace(original, locked_parts=frozenset(part.name for part, *_ in original.symbols),
                           rotations={"C1": 2})
        optimized = optimize_board_placement(circuit, original)
        self.assertEqual(optimized.symbols, original.symbols)
        self.assertEqual(optimized.rotations, original.rotations)
        self.assertEqual(optimized.positions, original.positions)

    def test_external_exclusions_remain_fixed_off_board(self):
        circuit, original = self.spread(excluded=True)
        optimized = optimize_board_placement(circuit, original)
        self.assertEqual(optimized.symbols[-1], original.symbols[-1])
        self.assertEqual(optimized.positions["Vexternal"], original.positions["Vexternal"])
        self.assertTrue(valid_perfboard_layout(circuit, optimized))
        self.assertTrue(preserves_nets(circuit, optimized))

    def test_original_split_islands_stay_with_their_source_pins_after_moves(self):
        circuit, original = self.spread()
        original = split_wire(circuit, original, "b", ((4, -3), (14, -3)), (8, -3), grid=.5, repair=True)
        self.assertIsNotNone(original)
        optimized = optimize_board_placement(circuit, original)
        self.assertEqual(optimized.connectors, original.connectors)
        owners = _physical_owners(optimized, "b")
        left, right = [item[1] for item in original.connectors]
        self.assertNotEqual(owners[left], owners[right])
        self.assertEqual(owners[(4, -3)], owners[left])
        capacitor = next(symbol for symbol in optimized.symbols if symbol[0].name == "C1")
        first = routed_pins(capacitor, optimized.rotations.get("C1", 0), 1)[0][1]
        self.assertEqual(owners[first], owners[right])
        self.assertTrue(preserves_nets(circuit, optimized))

    def test_unlocked_chips_stay_upright_and_stack_in_a_compact_column(self):
        compiled = compile_circuit("""chip Block(a,b,c,d) { model = unavailable; }
        main {
            Block(n1, link, 0, supply);
            Block(link, n2, 0, supply);
            perf[A-R,1-24];
        }
        """, render_only=True)
        _, circuit, _, _ = next(hood_levels(compiled, set()))
        first, second = circuit.components
        symbols = [(first, (2, -2.5), (5, -2.5), "+"), (second, (17, -12.5), (20, -12.5), "+")]
        original = Layout(symbols=symbols, positions={part.name: a for part, a, *_ in symbols}, pin_grid=1)
        optimized = optimize_board_placement(circuit, original)
        self.assertFalse(optimized.rotations)
        self.assertEqual(optimized.symbols[0][1][0], optimized.symbols[1][1][0])
        self.assertNotEqual(optimized.symbols[0][1][1], optimized.symbols[1][1][1])
        self.assertTrue(valid_perfboard_layout(circuit, optimized))
        self.assertTrue(preserves_nets(circuit, optimized))

    def test_inverted_unlocked_chip_normalizes_upright_but_lock_preserves_inversion(self):
        compiled = compile_circuit("""chip Block(a,b,c,d) { model = unavailable; }
        main { Block(n1,n2,n3,n4); perf[A-R,1-24]; }
        """, render_only=True)
        _, circuit, _, _ = next(hood_levels(compiled, set()))
        part, = circuit.components
        original = Layout(symbols=[(part, (8, -5.5), (11, -5.5), "+")], positions={part.name: (8, -5.5)},
                          rotations={part.name: 2}, pin_grid=1)
        optimized = optimize_board_placement(circuit, original)
        self.assertEqual(optimized.rotations.get(part.name, 0), 0)
        self.assertTrue(valid_perfboard_layout(circuit, optimized))
        self.assertTrue(preserves_nets(circuit, optimized))
        locked = replace(original, locked_parts=frozenset({part.name}))
        fixed = optimize_board_placement(circuit, locked)
        self.assertEqual(fixed.symbols, original.symbols)
        self.assertEqual(fixed.rotations, original.rotations)

    def test_unwired_parts_also_compact_without_changing_their_source_values(self):
        circuit = compile_circuit("""perf[A-R,1-24];
        R1(1k) between(a,b);
        R2(2k) between(c,d);
        """, render_only=True)
        first, second = circuit.components
        symbols = [(first, (3, -3), (5, -3), "+"), (second, (15, -12), (17, -12), "+")]
        original = Layout(symbols=symbols, positions={part.name: a for part, a, *_ in symbols}, pin_grid=1)
        optimized = optimize_board_placement(circuit, original)
        self.assertNotEqual(optimized.symbols, original.symbols)
        self.assertEqual([part for part, *_ in optimized.symbols], circuit.components)
        self.assertTrue(valid_perfboard_layout(circuit, optimized))
        self.assertTrue(preserves_nets(circuit, optimized))

    def test_failed_reroute_cannot_leave_a_moved_body_over_an_existing_front_wire(self):
        circuit = compile_circuit("""perf[A-R,1-24];
        Rleft(1k) between(a,b);
        Rright(2k) between(a,c);
        Rfree(3k) between(x,y);
        """, render_only=True)
        left, right, free = circuit.components
        symbols = [(left, (2, -4), (0, -4), "+"), (right, (14, -4), (16, -4), "+"),
                   (free, (8, -9), (8, -11), "+")]
        original = Layout(symbols=symbols, positions={part.name: a for part, a, *_ in symbols}, pin_grid=1,
                          locked_parts=frozenset({"Rleft", "Rright"}), wires={"a": [((2, -4), (14, -4))]})
        unsafe = replace(original, symbols=[*symbols[:2], (free, (8, -3), (8, -5), "+")],
                         positions={**original.positions, "Rfree": (8, -3)})
        self.assertTrue(preserves_nets(circuit, unsafe))
        self.assertTrue(valid_perfboard_layout(circuit, unsafe, wiring=False))
        self.assertFalse(valid_perfboard_layout(circuit, unsafe))
        with (
            patch("circuitlab.layout.board_placement._PlacementSearch.parts", lambda search: setattr(search, "current", unsafe)),
            patch("circuitlab.layout.board_placement.optimize_board_wiring", side_effect=lambda circuit, drawing, **kwargs: drawing),
        ):
            self.assertIs(optimize_board_placement(circuit, original), original)


if __name__ == "__main__":
    unittest.main()
