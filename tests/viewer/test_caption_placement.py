"""Caption placement counts wire strokes exactly without shaping every item underneath."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF
from PySide6.QtGui import QPainterPath
from PySide6.QtWidgets import QApplication, QGraphicsRectItem

from circuitlab.language.compiler import compile_circuit
from circuitlab.viewer.schematic import NET, SchematicView


SOURCE = """
V1(1) between(input,0);
R1(10k) between(input,0);
"""
# Far from the drawn circuit so only the test's own items surround the caption.
FAR = (200, 200)


class ShapeCountingItem(QGraphicsRectItem):
    def __init__(self, rect):
        super().__init__(rect)
        self.shape_calls = 0

    def shape(self):
        self.shape_calls += 1
        return super().shape()


class CaptionPlacementTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.view = SchematicView()
        self.view.resize(900, 650)
        self.view.draw(compile_circuit(SOURCE, render_only=True))
        self.app.processEvents()
        # An unobstructed caption stays at its anchor; remember where that is.
        probe = self.place()
        self.base, self.bounds = probe.pos(), probe.sceneBoundingRect()
        self.view.captions.remove(probe)
        self.view.scene().removeItem(probe)

    def tearDown(self):
        self.view.close()
        self.view.deleteLater()
        self.app.processEvents()

    def place(self):
        return self.view.place_caption("far", FAR, NET, ("node", "far"))

    # Painted like _paint_level: one subpath per segment, so the wire has no fill area.
    def wire(self, *segments):
        path = QPainterPath()
        for a, b in segments:
            path.moveTo(a)
            path.lineTo(b)
        item = self.view.scene().addPath(path, self.view.pen(NET, 1.15))
        item.setData(0, "wire")
        return item

    def test_wire_bounding_box_alone_is_not_a_collision(self):
        # The L-shaped wire's bounding box covers the caption, but its strokes stay clear.
        b = self.bounds
        bend = QPointF(b.right() + 20, b.top() - 20)
        corner = self.wire((QPointF(b.left() - 20, b.top() - 20), bend),
                           (bend, QPointF(b.right() + 20, b.bottom() + 20)))
        self.assertTrue(corner.sceneBoundingRect().contains(b))
        self.assertEqual(self.place().pos(), self.base)

    def test_wire_stroke_through_caption_moves_it(self):
        b = self.bounds
        crossing = self.wire((QPointF(b.left() - 20, b.center().y()), QPointF(b.right() + 20, b.center().y())))
        caption = self.place()
        self.assertNotEqual(caption.pos(), self.base)
        self.assertFalse(crossing.collidesWithItem(caption))

    def test_non_wire_items_are_not_shaped(self):
        # Perfboard holes and other decorations never count, so their shapes are not built.
        hole = ShapeCountingItem(self.bounds.adjusted(-30, -30, 30, 30))
        hole.setData(0, "perfboard-hole")
        self.view.scene().addItem(hole)
        self.assertEqual(self.place().pos(), self.base)
        self.assertEqual(hole.shape_calls, 0)


if __name__ == "__main__":
    unittest.main()
