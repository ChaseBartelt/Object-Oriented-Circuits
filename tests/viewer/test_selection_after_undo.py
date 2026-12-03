"""A selection stays usable after an undo moves one of its markers back."""
# Ground marks are selected by position. Undoing a group move returns the mark to its old
# position, so the remembered member no longer exists and must not break the next drag.

import math
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from circuitlab.language.compiler import compile_circuit
from circuitlab.layout.checks import preserves_nets
from circuitlab.viewer.schematic import SchematicView

DIVIDER = "V1(5) between(supply, 0);\nR1(1k) between(supply, out);\nR2(1k) between(out, 0);\n"
LEFT = Qt.MouseButton.LeftButton
CONTROL = Qt.KeyboardModifier.ControlModifier
PLAIN = Qt.KeyboardModifier.NoModifier


class SelectionAfterUndoTest(unittest.TestCase):
    # Qt permits one QApplication per process; reuse it across this test class.
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.circuit = compile_circuit(DIVIDER, render_only=True)
        self.view = SchematicView()
        self.view.resize(900, 600)
        self.view.show()
        self.view.draw(self.circuit)
        self.app.processEvents()
        self.key = None, "auto"

    def tearDown(self):
        self.view.close()
        self.view.deleteLater()
        self.app.processEvents()

    def drawing(self):
        return self.view.manual_layouts.get(self.key, self.view.level_layouts[self.key])

    def handle(self, kind, name, terminal=None):
        """The viewport position of a part or ground handle, not of its caption."""
        for item in self.view.scene().items():
            if (item.data(0) == kind and item.data(1) == name and item.data(2) is not None
                    and item.data(4) is None and terminal in (None, item.data(3))):
                return self.view.mapFromScene(item.sceneBoundingRect().center())
        self.fail(f"No {kind} handle for {name}")

    def drag(self, start, delta):
        viewport = self.view.viewport()
        QTest.mousePress(viewport, LEFT, PLAIN, start)
        QTest.mouseMove(viewport, start + delta)
        QTest.mouseRelease(viewport, LEFT, PLAIN, start + delta)
        self.app.processEvents()

    def test_group_with_a_ground_can_be_dragged_again_after_undo(self):
        view, viewport = self.view, self.view.viewport()
        original = self.drawing()
        resistor = next(symbol for symbol in original.symbols if symbol[0].name == "R2")
        ground = min(original.grounds, key=lambda pos: min(math.dist(pos, end) for end in resistor[1:3]))
        QTest.mouseClick(viewport, LEFT, CONTROL, self.handle("ground", "0", ground))
        QTest.mouseClick(viewport, LEFT, CONTROL, self.handle("component", "R2"))
        self.assertEqual(view.selected_symbols, {("ground", ground), "R2"})

        self.drag(self.handle("component", "R2"), QPoint(60, 40))
        moved = self.drawing()
        self.assertNotIn(ground, moved.grounds)
        moved_ground = next(member for member in view.selected_symbols if isinstance(member, tuple))
        self.assertIn(moved_ground[1], moved.grounds)

        view.undo()
        self.app.processEvents()
        self.assertEqual(self.drawing(), original)

        changes = []
        view.placement_changed.connect(lambda: changes.append(True))
        self.drag(self.handle("component", "R2"), QPoint(60, 40))
        self.assertIsNone(view.drag)
        self.assertEqual(changes, [True])
        # The mark is back where it was: its moved position is no longer a member.
        self.assertEqual(view.selected_symbols, {"R2"})
        self.assertNotEqual(self.drawing(), original)
        self.assertTrue(preserves_nets(self.circuit, self.drawing()))


if __name__ == "__main__":
    unittest.main()
