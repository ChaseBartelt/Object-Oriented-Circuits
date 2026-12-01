"""Placement lock badges remain readable and retain their component identity."""

import os
import unittest
from dataclasses import replace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF
from PySide6.QtWidgets import QApplication, QGraphicsScene

from circuitlab.layout.geometry import ChipPackage, Layout, symbol_bounds
from circuitlab.model.graph import Component
from circuitlab.viewer.placement_locks import paint_placement_locks


class PlacementLocksPaintTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.scene = QGraphicsScene()
        self.resistor = Component("R1", "R", "a", "b", 1000)
        self.other = Component("C1", "C", "b", "0", 1e-6)
        self.chip = ChipPackage("@method:0", "H", "", "", label="Amplifier",
                                package_pins=(("1", "a"), ("2", "b"), ("3", "c"), ("4", "0")),
                                physical_pin_count=4, pin_pitch=1)
        self.drawing = Layout(symbols=[(self.resistor, (1, -2), (5, -2), "+"),
                                       (self.other, (7, -2), (7, -4), "+"),
                                       (self.chip, (10, -2), (13, -2), "+")],
                              locked_parts=frozenset({"R1", "@method:0"}))

    def tearDown(self):
        self.scene.clear()

    def paint(self, drawing=None, offset=QPointF()):
        return paint_placement_locks(self.scene, drawing or self.drawing,
                                     scale=38, offset=offset, key=(None, "auto"))

    def test_only_locked_parts_get_badges_with_normal_context_menu_identity(self):
        badges = self.paint()
        self.assertEqual(len(badges), 2)
        by_name = {item.data(1): item for item in badges}
        self.assertEqual(by_name["R1"].data(0), "component")
        self.assertEqual(by_name["@method:0"].data(0), "hood")
        for badge in badges:
            self.assertEqual(badge.data(2), (None, "auto"))
            self.assertEqual(badge.data(6), "placement-lock")
            self.assertIn("right-click to unlock", badge.toolTip())
            self.assertGreater(badge.zValue(), 0)

    def test_rotated_body_and_scene_offset_determine_badge_position(self):
        drawing = replace(self.drawing, rotations={"R1": 1})
        offset = QPointF(120, 45)
        badge = next(item for item in self.paint(drawing, offset) if item.data(1) == "R1")
        first, last = symbol_bounds(drawing.symbols[0], 1, body_only=True)
        rect = badge.sceneBoundingRect()
        self.assertGreater(rect.left(), max(first[0], last[0]) * 38 + offset.x())
        self.assertLess(rect.bottom(), -max(first[1], last[1]) * 38 + offset.y())
        self.assertTrue(badge.transform().isIdentity())

    def test_empty_locks_draw_nothing_and_do_not_mutate_layout(self):
        drawing = replace(self.drawing, locked_parts=frozenset())
        symbols = list(drawing.symbols)
        self.assertEqual(self.paint(drawing), [])
        self.assertEqual(self.scene.items(), [])
        self.assertEqual(drawing.symbols, symbols)
        self.assertEqual(drawing.rotations, {})

    def test_tuple_scene_offset_and_unknown_lock_name_are_tolerated(self):
        drawing = replace(self.drawing, locked_parts=frozenset({"R1", "removed"}))
        badge, = self.paint(drawing, (120, 45))
        self.assertEqual(badge.data(1), "R1")
        self.assertLess(badge.boundingRect().width(), 12)
        self.assertLess(badge.boundingRect().height(), 14)


if __name__ == "__main__":
    unittest.main()
