"""Individual wire removal changes display geometry without changing the circuit."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QContextMenuEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from circuitlab.language.compiler import compile_circuit
from circuitlab.layout.board_layers import wire_subset
from circuitlab.layout.checks import preserves_nets, segments_intersect
from circuitlab.layout.geometry import Layout
from circuitlab.layout.persistence import pack_layout
from circuitlab.layout.wire_visibility import visible_wires
from circuitlab.viewer.perfboard import board_point, underside_offset
from circuitlab.viewer.schematic import SchematicView, point


PARTS = """R1(1k) between(a,b);
R2(2k) between(b,c);
R3(3k) between(b,d);
R4(4k) between(x,y);
R5(5k) between(y,z);
"""


class WireVisibilityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.view = SchematicView()
        self.view.resize(1400, 800)
        self.view.show()
        self.load()

    def tearDown(self):
        self.view.close()
        self.view.deleteLater()
        self.app.processEvents()

    def load(self, *, board=False):
        self.source = ("perf[A-L,1-18];\n" if board else "") + PARTS
        self.circuit = compile_circuit(self.source, render_only=True)
        symbols = [(part, a, b, "+") for part, (a, b) in zip(self.circuit.components,
                   (((2, -2), (4, -2)), ((8, -2), (10, -2)), ((12, -6), (14, -6)),
                    ((2, -9), (4, -9)), ((8, -9), (10, -9))))]
        self.original = Layout(symbols=symbols, positions={part.name: a for part, a, *_ in symbols},
                               pin_grid=1, wires={
                                   "b": [((4, -2), (4, -6)), ((4, -6), (8, -6)),
                                         ((8, -6), (8, -2)), ((8, -6), (12, -6))],
                                   "y": [((4, -9), (8, -9))]})
        self.view.clear()
        self.view.draw(self.circuit, layout=self.original)
        self.app.processEvents()
        self.key = None, "auto"

    def at(self, at, *, back=False):
        if back:
            at = board_point(self.circuit.perfboard, at, underside=True,
                             offset=underside_offset(self.circuit.perfboard))
        return self.view.mapFromScene(point(at))

    def choose(self, title, at=None, *, back=False):
        position = self.at(at, back=back) if at is not None else self.view.viewport().rect().bottomRight()
        actions = []

        def activate():
            menu = self.app.activePopupWidget()
            actions.extend(action.text() for action in menu.actions())
            action = next((action for action in menu.actions() if action.text() == title), None)
            if action:
                action.trigger()
            menu.close()

        QTimer.singleShot(0, activate)
        self.view.contextMenuEvent(QContextMenuEvent(QContextMenuEvent.Reason.Mouse, position,
                                                   self.view.viewport().mapToGlobal(position)))
        self.assertIn(title, actions)

    def assert_only_first_branch_removed(self):
        drawing = self.view.layout
        self.assertTrue(drawing.wires_visible)
        self.assertEqual(drawing.wires, self.original.wires)
        self.assertEqual(drawing.symbols, self.original.symbols)
        self.assertEqual(visible_wires(drawing)["y"], self.original.wires["y"])
        hidden = [((4, -2), (4, -6)), ((4, -6), (8, -6))]
        self.assertTrue(wire_subset(hidden, drawing.hidden_wires["b"]))
        self.assertEqual(set(visible_wires(drawing)["b"]),
                         {((8, -6), (8, -2)), ((8, -6), (12, -6))})
        self.assertIsNone(self.view.nearest_wire(self.at((6, -6))))
        self.assertEqual(self.view.nearest_wire(self.at((10, -6)))[1], "b")
        self.assertEqual(self.view.nearest_wire(self.at((6, -9)))[1], "y")
        self.assertTrue(preserves_nets(self.circuit, drawing))

    def test_ordinary_wire_menu_removes_only_clicked_branch_and_undo_is_exact(self):
        self.choose("Remove wire", (6, -6))
        self.assert_only_first_branch_removed()
        at = self.at((6, -6))
        QTest.mousePress(self.view.viewport(), Qt.MouseButton.LeftButton, pos=at)
        self.assertTrue(self.view.drag is None or self.view.drag.kind != "wire")
        QTest.mouseRelease(self.view.viewport(), Qt.MouseButton.LeftButton, pos=at)
        self.view.undo()
        self.assertEqual(self.view.layout, self.original)

    def test_perfboard_pin_menu_can_restore_the_removed_branch(self):
        self.load(board=True)
        self.choose("Remove wire", (4, -2))
        self.assert_only_first_branch_removed()
        self.choose("Add wire", (4, -2))
        self.assertFalse(self.view.layout.hidden_wires)
        self.assertEqual(self.view.layout.wires, self.original.wires)
        self.assertIsNotNone(self.view.nearest_wire(self.at((6, -6))))

    def test_background_add_removed_wires_restores_multiple_nets_in_one_undo_step(self):
        self.choose("Remove wire", (6, -6))
        self.choose("Remove wire", (6, -9))
        removed = self.view.layout
        self.assertEqual(set(removed.hidden_wires), {"b", "y"})
        self.choose("Add removed wires")
        self.assertFalse(self.view.layout.hidden_wires)
        self.assertEqual(self.view.layout.wires, self.original.wires)
        self.view.undo()
        self.assertEqual(self.view.layout, removed)

    def test_underside_remove_hides_back_wire_without_changing_its_face(self):
        self.load(board=True)
        self.view.set_board_wire_layer(self.key, "b", edge=((4, -6), (8, -6)), underside=True)
        before = self.view.layout
        self.choose("Remove wire", (6, -6), back=True)
        self.assert_only_first_branch_removed()
        self.assertEqual(self.view.layout.underside_wires, before.underside_wires)
        self.assertIsNone(self.view.nearest_wire(self.at((6, -6), back=True)))
        back_paths = [item.path() for item in self.view.scene().items() if item.data(0) == "back-wire"]
        self.assertFalse(any(path.elementCount() for path in back_paths))
        self.view.undo()
        self.assertEqual(self.view.layout, before)
        self.assertIsNotNone(self.view.nearest_wire(self.at((6, -6), back=True)))

    def test_removed_branch_survives_save_and_reopen(self):
        self.load(board=True)
        self.choose("Remove wire", (6, -6))
        hidden = self.view.layout.hidden_wires
        saved = pack_layout(self.view.layout)
        self.view.clear()
        self.view.placement_records[self.key] = saved
        self.view.draw(compile_circuit(self.source, render_only=True))
        self.assertEqual(self.view.layout.hidden_wires, hidden)
        self.assert_only_first_branch_removed()
        self.view.restore_removed_wires()
        self.assertFalse(self.view.layout.hidden_wires)
        self.assertIsNotNone(self.view.nearest_wire(self.at((6, -6))))

    def test_remove_all_and_add_wires_preserve_individual_removals(self):
        self.load(board=True)
        self.choose("Remove wire", (6, -6))
        self.view.set_wires_visible(False)
        self.assertTrue(self.view.layout.hidden_wires)
        self.view.set_wires_visible(True)
        self.assertTrue(self.view.layout.wires_visible)
        self.assertTrue(self.view.layout.hidden_wires)
        self.assertTrue(preserves_nets(self.circuit, self.view.layout))
        self.view.restore_removed_wires()
        self.assertFalse(self.view.layout.hidden_wires)

    def test_removed_branch_stays_removed_when_its_component_moves(self):
        self.load(board=True)
        self.choose("Remove wire", (4, -2))
        start, end = self.at((3, -2)), self.at((4, -2))
        self.view.start_drag("component", "R1", self.key, start, only_symbol=True)
        self.view.preview_drag(end)
        self.assertFalse(self.view.drag.blocked)
        QTest.mouseRelease(self.view.viewport(), Qt.MouseButton.LeftButton, pos=end)
        drawing = self.view.layout
        pin = (5, -2)
        self.assertEqual(drawing.positions["R1"], (3, -2))
        self.assertTrue(any(segments_intersect((pin, pin), edge) for edge in drawing.hidden_wires["b"]))
        self.assertFalse(any(segments_intersect((pin, pin), edge) for edge in visible_wires(drawing)["b"]))
        self.assertTrue(preserves_nets(self.circuit, drawing))
        self.view.restore_removed_wires()
        self.assertTrue(any(segments_intersect((pin, pin), edge)
                            for edge in visible_wires(self.view.layout)["b"]))


if __name__ == "__main__":
    unittest.main()
