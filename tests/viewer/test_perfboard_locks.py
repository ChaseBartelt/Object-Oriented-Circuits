"""Locked board parts remain fixed while unlocked placement can improve."""

import math
import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QContextMenuEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from circuitlab.language.compiler import compile_circuit
from circuitlab.layout.checks import preserves_nets
from circuitlab.layout.geometry import Layout, routed_pins
from circuitlab.layout.perfboard import valid_perfboard_layout
from circuitlab.layout.persistence import pack_layout
from circuitlab.layout.route_quality import wire_length
from circuitlab.viewer.schematic import SchematicView, point


SOURCE = """perf[A-L,1-20];
R1(1k) between(a,b);
R2(2k) between(b,c);
C1(100nF) between(c,0);
"""


class PerfboardLockTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.circuit = compile_circuit(SOURCE, render_only=True)
        r1, r2, c1 = self.circuit.components
        symbols = [(r1, (2, -2), (4, -2), "+"), (r2, (14, -8), (16, -8), "+"),
                   (c1, (14, -2), (14, -4), "+")]
        self.original = Layout(symbols=symbols, positions={p.name: a for p, a, *_ in symbols}, pin_grid=1,
                               wires={"b": [((4, -2), (10, -2)), ((10, -2), (10, -8)), ((10, -8), (14, -8))],
                                      "c": [((16, -8), (17, -8)), ((17, -8), (17, -1)),
                                             ((17, -1), (14, -1)), ((14, -1), (14, -2))]})
        self.assertTrue(valid_perfboard_layout(self.circuit, self.original))
        self.view = SchematicView()
        self.view.resize(1100, 750)
        self.view.show()
        self.view.draw(self.circuit, layout=self.original)
        self.app.processEvents()
        self.key = None, "auto"

    def tearDown(self):
        self.view.close()
        self.view.deleteLater()
        self.app.processEvents()

    def choose_lock(self, name):
        caption = next(i for i in self.view.captions if i.data(0) == "component" and i.data(1) == name)
        at = self.view.mapFromScene(caption.sceneBoundingRect().center())
        found = []

        def trigger():
            menu = self.app.activePopupWidget()
            action = next((a for a in menu.actions() if a.text() == "Lock in place"), None)
            if action:
                found.append(action.isCheckable())
                action.trigger()
            menu.close()

        QTimer.singleShot(0, trigger)
        self.view.contextMenuEvent(QContextMenuEvent(QContextMenuEvent.Reason.Mouse, at,
                                                   self.view.viewport().mapToGlobal(at)))
        self.assertEqual(found, [True])

    def test_right_click_locks_one_part_with_a_badge_and_one_undo(self):
        self.choose_lock("R1")
        self.assertEqual(self.view.layout.locked_parts, frozenset({"R1"}))
        self.assertEqual(self.view.layout.symbols, self.original.symbols)
        self.assertEqual(self.view.layout.wires, self.original.wires)
        self.assertTrue(any(i.data(6) == "placement-lock" and i.data(1) == "R1"
                            for i in self.view.scene().items()))
        self.view.undo()
        self.assertEqual(self.view.layout, self.original)

    def test_selected_parts_lock_and_unlock_together_and_save(self):
        self.view.selection_key = self.key
        self.view.selected_symbols = {"R1", "R2"}
        self.choose_lock("R1")
        locked = self.view.layout
        self.assertEqual(locked.locked_parts, frozenset({"R1", "R2"}))
        saved = pack_layout(locked)
        self.choose_lock("R2")
        self.assertFalse(self.view.layout.locked_parts)
        self.view.clear()
        self.view.placement_records[self.key] = saved
        self.view.draw(compile_circuit(SOURCE, render_only=True))
        self.assertEqual(self.view.layout.locked_parts, locked.locked_parts)

    def test_locked_part_ignores_direct_drag_rotation_and_resize(self):
        self.choose_lock("R1")
        locked = self.view.layout
        start = self.view.mapFromScene(point((3, -2)))
        end = self.view.mapFromScene(point((3, -4)))
        self.view.start_drag("component", "R1", self.key, start, only_symbol=True)
        QTest.mouseRelease(self.view.viewport(), Qt.MouseButton.LeftButton, pos=end)
        self.assertEqual(self.view.layout, locked)
        self.view.rotate_component(self.key, "R1")
        with patch("circuitlab.viewer.schematic.QInputDialog.getInt") as dialog:
            self.view.adjust_component_length(self.key, "R1")
        dialog.assert_not_called()
        self.assertEqual(self.view.layout, locked)

    def test_dragging_a_mixed_selection_moves_only_the_unlocked_members(self):
        self.choose_lock("R1")
        self.view.selection_key = self.key
        self.view.selected_symbols = {"R1", "R2"}
        locked = self.view.layout.symbols[0]
        start = self.view.mapFromScene(point((15, -8)))
        end = self.view.mapFromScene(point((14, -8)))
        self.view.start_drag("component", "R2", self.key, start)
        QTest.mouseRelease(self.view.viewport(), Qt.MouseButton.LeftButton, pos=end)
        self.assertEqual(self.view.layout.symbols[0], locked)
        self.assertNotEqual(self.view.layout.symbols[1], self.original.symbols[1])
        self.assertTrue(preserves_nets(self.circuit, self.view.layout))

    def test_mixed_batch_rotation_and_length_change_leave_the_locked_part_fixed(self):
        self.choose_lock("R1")
        self.view.selection_key = self.key
        self.view.selected_symbols = {"R1", "R2"}
        self.view.rotate_component(self.key, "R2")
        with patch("circuitlab.viewer.schematic.QInputDialog.getInt", return_value=(5, True)):
            self.view.adjust_component_length(self.key, "R2")
        drawing = self.view.layout
        self.assertEqual(drawing.symbols[0], self.original.symbols[0])
        self.assertNotIn("R1", drawing.rotations)
        symbol = next(s for s in drawing.symbols if s[0].name == "R2")
        contacts = [at for _, at in routed_pins(symbol, drawing.rotations.get("R2", 0), 1)]
        self.assertAlmostEqual(math.dist(*contacts), 4)

    def test_optimize_compacts_unlocked_parts_and_restores_everything_in_one_undo(self):
        self.choose_lock("R1")
        before = self.view.layout
        self.view.optimize_wiring()
        drawing = self.view.layout
        self.assertEqual(drawing.symbols[0], before.symbols[0])
        self.assertEqual(drawing.locked_parts, before.locked_parts)
        self.assertNotEqual(drawing.symbols[1:], before.symbols[1:])
        self.assertLess(wire_length(drawing), wire_length(before))
        self.assertTrue(valid_perfboard_layout(self.circuit, drawing))
        self.view.undo()
        self.assertEqual(self.view.layout, before)


if __name__ == "__main__":
    unittest.main()
