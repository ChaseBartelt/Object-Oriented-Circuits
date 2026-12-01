"""Faint component-side geometry mirrored behind solder-side wiring."""

from PySide6.QtCore import Qt
from PySide6.QtGui import QTransform
from PySide6.QtWidgets import (
    QGraphicsEllipseItem, QGraphicsLineItem, QGraphicsPathItem,
    QGraphicsRectItem, QGraphicsSimpleTextItem,
)


OVERLAY_OPACITY = .28
OVERLAY_Z = -99.75  # Above board fill; beneath copper pads, holes, and routes.


def _visible_ink(item):
    if isinstance(item, QGraphicsSimpleTextItem):
        return bool(item.text()) and item.brush().color().alpha() > 0
    pen = item.pen()
    stroke = pen.style() != Qt.PenStyle.NoPen and pen.color().alpha() > 0
    brush = getattr(item, "brush", lambda: None)()
    fill = brush is not None and brush.style() != Qt.BrushStyle.NoBrush and brush.color().alpha() > 0
    return stroke or fill


def paint_component_overlay(scene, items, board, *, scale, offset, part_name):
    """Reuse top-side primitives, reflecting shapes while keeping text readable.

    Source items use root scene coordinates. ``offset`` is the destination's
    board-coordinate offset, shared with ``paint_perfboard`` and ``board_point``.
    These reference graphics carry no editing handles or electrical identity.
    """
    mirror = QTransform(-1, 0, 0, 1, (board.column_count - 1 + offset[0]) * scale, -offset[1] * scale)
    ghosts = []
    primitives = (QGraphicsPathItem, QGraphicsEllipseItem, QGraphicsRectItem, QGraphicsLineItem,
                  QGraphicsSimpleTextItem)
    for item in items:
        if not isinstance(item, primitives) or not item.isVisible() or not _visible_ink(item):
            continue
        if isinstance(item, QGraphicsSimpleTextItem):
            ghost = scene.addSimpleText(item.text(), item.font())
            ghost.setBrush(item.brush())
            center = mirror.map(item.sceneBoundingRect().center())
            ghost.setPos(center - ghost.boundingRect().center())
        else:
            if isinstance(item, QGraphicsPathItem):
                ghost = scene.addPath(item.path(), item.pen(), item.brush())
            elif isinstance(item, QGraphicsEllipseItem):
                ghost = scene.addEllipse(item.rect(), item.pen(), item.brush())
                ghost.setStartAngle(item.startAngle())
                ghost.setSpanAngle(item.spanAngle())
            elif isinstance(item, QGraphicsRectItem):
                ghost = scene.addRect(item.rect(), item.pen(), item.brush())
            else:
                ghost = scene.addLine(item.line(), item.pen())
            ghost.setTransform(item.sceneTransform() * mirror)
        ghost.setOpacity(OVERLAY_OPACITY * item.effectiveOpacity())
        ghost.setZValue(OVERLAY_Z + .01 * max(-10, min(10, item.zValue())))
        ghost.setData(0, "component-overlay")
        ghost.setData(1, part_name)
        ghost.setData(2, "underside")
        ghost.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        ghost.setAcceptHoverEvents(False)
        ghosts.append(ghost)
    return ghosts
