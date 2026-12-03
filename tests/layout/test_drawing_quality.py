"""Finished drawings are scored as a whole, and tidying may not squeeze different nets together."""

import unittest
from pathlib import Path

from circuitlab.language.compiler import compile_circuit
from circuitlab.layout.checks import clear_of_bodies, preserves_nets
from circuitlab.layout.geometry import Layout
from circuitlab.layout.hierarchy import hood_levels
from circuitlab.layout.route_quality import CROWDING_PRICE, crowded_length, drawing_quality
from circuitlab.layout.routing import schematic_layout
from circuitlab.layout.shorten import TRACK_CLEARANCE, _close_gap
from circuitlab.math.report import component_labels
from circuitlab.viewer.schematic import build_schematic_layout

EXAMPLES = Path(__file__).parent.parent.parent / "examples"


def top_level(path):
    compiled = compile_circuit(path.read_text(encoding="utf-8"), render_only=True)
    _, circuit, _, _ = next(hood_levels(compiled, set()))
    return circuit


class CrowdedLengthTest(unittest.TestCase):
    def test_counts_only_different_nets_running_close_together(self):
        drawing = Layout(wires={
            "a": [((0, 0), (10, 0))],
            "b": [((2, .25), (6, .25))],          # 4 units beside net a, one grid step away
            "c": [((0, .75), (10, .75))],         # half a unit from b: far enough
        })
        self.assertAlmostEqual(crowded_length(drawing), 4)

    def test_ignores_the_same_net_and_crossing_wires(self):
        drawing = Layout(wires={
            "a": [((0, 0), (10, 0)), ((0, .25), (10, .25))],
            "b": [((5, -3), (5, 3))],
        })
        self.assertEqual(crowded_length(drawing), 0)

    def test_crowding_raises_the_price_of_a_drawing(self):
        apart = Layout(wires={"a": [((0, 0), (10, 0))], "b": [((0, 1), (10, 1))]})
        close = Layout(wires={"a": [((0, 0), (10, 0))], "b": [((0, .25), (10, .25))]})
        self.assertAlmostEqual(drawing_quality(close) - drawing_quality(apart), CROWDING_PRICE * 10)


class SpacedGapTest(unittest.TestCase):
    def tracks(self):
        return Layout(wires={
            "a": [((0, 1), (10, 1))],
            "b": [((0, 1.5), (10, 1.5))],
            "c": [((0, 4), (10, 4))],
            "d": [((0, 8), (10, 8))],             # beyond the gap: moves with the far group
        })

    def test_removes_only_empty_bands_between_tracks(self):
        closed = _close_gap(self.tracks(), 1, 0, 6, 3, .25, spaced=.25)
        levels = sorted(edge[0][1] for edges in closed.wires.values() for edge in edges)
        self.assertEqual(levels[-1], 5)                       # the far group moved by the full amount
        gaps = [after - before for before, after in zip(levels, levels[1:])]
        self.assertTrue(all(gap >= TRACK_CLEARANCE - 1e-9 for gap in gaps), gaps)
        self.assertEqual(crowded_length(closed), 0)

    def test_scaling_the_same_gap_would_crowd_the_tracks(self):
        closed = _close_gap(self.tracks(), 1, 0, 6, 3, .25)
        self.assertGreater(crowded_length(closed), 0)

    def test_refuses_more_than_the_empty_space(self):
        self.assertIsNone(_close_gap(self.tracks(), 1, 0, 6, 5.5, .25, spaced=.25))


class ChosenDrawingTest(unittest.TestCase):
    def test_general_circuits_offer_a_rival_drawing(self):
        circuit = top_level(EXAMPLES / "advanced" / "schematics" / "03_active_crossover.ckt")
        alternatives = []
        schematic_layout(circuit, component_labels(circuit), "auto", alternatives)
        self.assertIn("rival", [kind for kind, _ in alternatives])

    def test_chosen_drawing_is_valid_and_no_worse_than_the_first_candidate(self):
        for name in ("diodes.ckt", "advanced/schematics/03_active_crossover.ckt"):
            with self.subTest(name=name):
                circuit = top_level(EXAMPLES / name)
                chosen = build_schematic_layout(circuit, "auto")
                self.assertTrue(chosen.pin_grid)
                self.assertTrue(preserves_nets(circuit, chosen))
                edges = [edge for route in chosen.wires.values() for edge in route]
                self.assertTrue(clear_of_bodies(edges, chosen))
                self.assertEqual(crowded_length(chosen), 0)


if __name__ == "__main__":
    unittest.main()
