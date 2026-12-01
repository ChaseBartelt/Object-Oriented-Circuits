"""Solder-face component ghosts mirror actual symbols without becoming handles."""

import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QPainterPath, QPen, QTransform
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QGraphicsScene, QGraphicsSimpleTextItem

from circuitlab.language.compiler import compile_circuit
from circuitlab.layout.geometry import Layout
from circuitlab.layout.hierarchy import hood_levels
from circuitlab.model.perfboard import PerfBoard
from circuitlab.viewer.component_overlay import paint_component_overlay
from circuitlab.viewer.perfboard import underside_offset
from circuitlab.viewer.schematic import SCALE, SchematicView, point


class OverlayAssertions:
    def mirror(self, board, offset, scale=SCALE):
        return QTransform(-1, 0, 0, 1, (board.column_count - 1 + offset[0]) * scale,
                          -offset[1] * scale)

    def paths_equal(self, first, second):
        if first.elementCount() != second.elementCount():
            return False
        for index in range(first.elementCount()):
            a, b = first.elementAt(index), second.elementAt(index)
            if a.type != b.type or abs(a.x - b.x) > 1e-6 or abs(a.y - b.y) > 1e-6:
                return False
        return True

    def assert_ghost_style(self, ghost):
        self.assertEqual(ghost.data(0), "component-overlay")
        self.assertEqual(ghost.data(2), "underside")
        self.assertGreater(ghost.opacity(), 0)
        self.assertLessEqual(ghost.opacity(), .3)
        self.assertLess(ghost.zValue(), 0)
        self.assertEqual(ghost.acceptedMouseButtons(), Qt.MouseButton.NoButton)
        self.assertFalse(ghost.acceptHoverEvents())
        self.assertIsNone(ghost.data(4))

    def assert_mirrored_geometry(self, source, ghosts, mirror):
        expected = mirror.map(source.mapToScene(source.shape()))
        matches = [ghost for ghost in ghosts if not isinstance(ghost, QGraphicsSimpleTextItem)
                   and self.paths_equal(expected, ghost.mapToScene(ghost.shape()))]
        self.assertTrue(matches, f"Missing mirrored {type(source).__name__}")


class ComponentOverlayHelperTest(OverlayAssertions, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.scene = QGraphicsScene()
        self.board = PerfBoard(row_end="H", column_end=12)
        self.offset = (17, -3)

    def tearDown(self):
        self.scene.clear()

    def paint(self, items):
        return paint_component_overlay(self.scene, items, self.board, scale=SCALE,
                                       offset=self.offset, part_name="R1")

    def test_existing_paths_rectangles_ellipses_and_lines_keep_exact_mirrored_geometry(self):
        path = QPainterPath(QPointF(0, 0))
        path.lineTo(7, 0)
        path.cubicTo(8, 3, 12, 3, 13, 0)
        path.lineTo(20, 0)
        pen = QPen(QColor("#192633"), 1.5)
        brush = QBrush(QColor("#eaf1f5"))
        items = [self.scene.addPath(path, pen), self.scene.addRect(0, 0, 18, 8, pen, brush),
                 self.scene.addEllipse(0, 0, 8, 8, pen, brush), self.scene.addLine(0, 0, 16, 4, pen)]
        for index, item in enumerate(items):
            item.setPos(35 + index * 30, 80)
            item.setRotation(index * 90)
            item.setScale(.75)
        ghosts = self.paint(items)
        self.assertEqual(len(ghosts), len(items))
        mirror = self.mirror(self.board, self.offset)
        for source in items:
            self.assert_mirrored_geometry(source, ghosts, mirror)
        for ghost in ghosts:
            self.assert_ghost_style(ghost)
            self.assertEqual(ghost.data(1), "R1")

    def test_labels_move_to_mirrored_centers_without_mirroring_their_letters(self):
        font = QFont("Inter")
        font.setPixelSize(12)
        text = self.scene.addSimpleText("LT1677 · pin 1", font)
        text.setPos(90, 160)
        text.setRotation(90)
        text.setData(0, "component")
        text.setData(1, "original")
        text.setData(4, ("component", "original"))
        before = text.sceneBoundingRect()
        ghost, = self.paint([text])
        self.assertIsInstance(ghost, QGraphicsSimpleTextItem)
        self.assertEqual(ghost.text(), text.text())
        self.assertEqual(ghost.font(), font)
        self.assertGreater(ghost.sceneTransform().determinant(), 0)
        expected = self.mirror(self.board, self.offset).map(before.center())
        self.assertAlmostEqual(ghost.sceneBoundingRect().center().x(), expected.x())
        self.assertAlmostEqual(ghost.sceneBoundingRect().center().y(), expected.y())
        self.assertEqual(text.sceneBoundingRect(), before)
        self.assertEqual(text.data(1), "original")
        self.assert_ghost_style(ghost)

    def test_invisible_drag_handles_are_not_duplicated(self):
        handle = self.scene.addRect(0, 0, 80, 40, QPen(Qt.PenStyle.NoPen),
                                    QBrush(QColor(0, 0, 0, 0)))
        handle.setData(0, "component")
        handle.setData(1, "R1")
        self.assertEqual(self.paint([handle]), [])


SOURCE = """include("LT1677");
Vexternal(5V) between(power,0);
R1(1k) between(a,b);
C1(100nF) between(c,d);
D.Schot1 between(e,f);
main {
    LT1677(trim1,minus,plus,vminus,nc,out,vplus,trim2);
    perf[A-P,1-24] exclude[Vexternal];
}
"""


class UndersideComponentOverlayTest(OverlayAssertions, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.circuit = compile_circuit(SOURCE, render_only=True)
        _, visible, _, _ = next(hood_levels(self.circuit, set()))
        slots = {"Vexternal": ((3, 4), (3, 2)), "R1": ((2, -2), (4, -2)),
                 "C1": ((7, -2), (9, -2)), "D.Schot1": ((2, -7), (4, -7)),
                 "@method:0": ((12, -5.5), (15, -5.5))}
        symbols = [(part, *slots[part.name], "+") for part in visible.components]
        self.original = Layout(symbols=symbols, positions={part.name: a for part, a, *_ in symbols},
                               pin_grid=1, rotations={"R1": 1, "C1": 3, "D.Schot1": 2, "@method:0": 2})
        self.view = SchematicView()
        self.view.resize(1400, 800)
        self.view.show()
        self.view.draw(self.circuit, layout=self.original)
        self.app.processEvents()
        self.key = None, "auto"

    def tearDown(self):
        self.view.close()
        self.view.deleteLater()
        self.app.processEvents()

    def ghosts(self, name=None):
        return [item for item in self.view.scene().items() if item.data(0) == "component-overlay"
                and (name is None or item.data(1) == name)]

    def body_bounds(self, name):
        paths = [item.sceneBoundingRect() for item in self.ghosts(name)
                 if not isinstance(item, QGraphicsSimpleTextItem)]
        bounds = paths[0]
        for rect in paths[1:]:
            bounds = bounds.united(rect)
        return bounds

    def test_actual_rotated_symbols_and_chip_notch_are_mirrored_from_their_top_primitives(self):
        captures = {}

        def paint(scene, items, board, **kwargs):
            items = tuple(items)
            ghosts = paint_component_overlay(scene, items, board, **kwargs)
            captures[kwargs["part_name"]] = items, ghosts, board, kwargs["offset"]
            return ghosts

        with patch("circuitlab.viewer.schematic.paint_component_overlay", side_effect=paint):
            self.view.toggle_underside()
        self.assertEqual(set(captures), {"R1", "C1", "D.Schot1", "@method:0"})
        saw_chip_notch = False
        for name, (sources, ghosts, board, offset) in captures.items():
            self.assertTrue(ghosts, name)
            mirror = self.mirror(board, offset)
            for ghost in ghosts:
                self.assert_ghost_style(ghost)
            for source in sources:
                if isinstance(source, QGraphicsSimpleTextItem):
                    matches = [ghost for ghost in ghosts if isinstance(ghost, QGraphicsSimpleTextItem)
                               and ghost.text() == source.text()]
                    self.assertTrue(matches, source.text())
                    self.assertTrue(all(ghost.sceneTransform().determinant() > 0 for ghost in matches))
                elif hasattr(source, "pen") and (source.pen().style() != Qt.PenStyle.NoPen
                        or (hasattr(source, "brush") and source.brush().style() != Qt.BrushStyle.NoBrush
                            and source.brush().color().alpha() > 0)):
                    self.assert_mirrored_geometry(source, ghosts, mirror)
                    if name == "@method:0" and hasattr(source, "path"):
                        saw_chip_notch |= any(source.path().elementAt(i).type == QPainterPath.ElementType.CurveToElement
                                              for i in range(source.path().elementCount()))
        self.assertTrue(saw_chip_notch)
        self.assertEqual(self.view.layout, self.original)
        self.assertEqual(self.circuit.components, compile_circuit(SOURCE, render_only=True).components)
        pad_z = [item.zValue() for item in self.view.scene().items()
                 if item.data(0) in {"back-pin", "perfboard-pad", "back-wire"}]
        self.assertLess(max(item.zValue() for item in self.ghosts()), min(pad_z))

    def test_overlays_are_display_only_and_remain_in_hidden_wire_mode(self):
        self.assertFalse(self.ghosts())
        self.view.set_wires_visible(False)
        self.view.toggle_underside()
        self.assertEqual({item.data(1) for item in self.ghosts()}, {"R1", "C1", "D.Schot1", "@method:0"})
        before = self.view.layout
        center = self.body_bounds("@method:0").center()
        at = self.view.mapFromScene(center)
        QTest.mousePress(self.view.viewport(), Qt.MouseButton.LeftButton, pos=at)
        self.assertIsNone(self.view.drag)
        QTest.mouseRelease(self.view.viewport(), Qt.MouseButton.LeftButton, pos=at)
        self.assertEqual(self.view.layout, before)
        self.assertFalse(self.view.selected_symbols)
        QTest.mouseClick(self.view.viewport(), Qt.MouseButton.LeftButton,
                         Qt.KeyboardModifier.ControlModifier, pos=at)
        self.assertFalse(self.view.selected_symbols)
        self.assertEqual(self.view.layout, before)
        self.view.toggle_underside()
        self.assertFalse(self.ghosts())

    def test_hidden_part_drag_refreshes_mirrored_geometry_and_undo_restores_it(self):
        self.view.set_wires_visible(False)
        self.view.toggle_underside()
        before = self.body_bounds("R1")
        fixed = self.body_bounds("C1")
        start = self.view.mapFromScene(point((3, -2)))
        end = self.view.mapFromScene(point((4, -4)))
        self.view.start_drag("component", "R1", self.key, start, only_symbol=True)
        self.view.preview_drag(end)
        after = self.body_bounds("R1")
        self.assertAlmostEqual(after.center().x() - before.center().x(), -SCALE)
        self.assertAlmostEqual(after.center().y() - before.center().y(), 2 * SCALE)
        self.assertEqual(self.body_bounds("C1"), fixed)
        QTest.mouseRelease(self.view.viewport(), Qt.MouseButton.LeftButton, pos=end)
        self.view.undo()
        self.assertEqual(self.body_bounds("R1"), before)


if __name__ == "__main__":
    unittest.main()
