"""Small component badges for placement locks, independent of drag handling."""

from PySide6.QtCore import QPointF
from PySide6.QtGui import QBrush, QColor, QPainterPath, QPen

from circuitlab.layout.geometry import symbol_bounds


def paint_placement_locks(scene, drawing, *, scale, offset, key):
    """Mark locked bodies without changing their layout or label placement.

    ``offset`` is the level's scene offset in pixels, as used by the schematic
    painter. Badge identities match component handles so their normal context
    menus remain available on the badge itself.
    """
    offset = offset if isinstance(offset, QPointF) else QPointF(*offset)
    path = QPainterPath()
    path.addRoundedRect(0, 5, 8, 6, 1.2, 1.2)
    path.moveTo(1.7, 5)
    path.lineTo(1.7, 2.5)
    path.cubicTo(1.7, -.8, 6.3, -.8, 6.3, 2.5)
    path.lineTo(6.3, 5)
    path.moveTo(4, 7)
    path.lineTo(4, 9)
    pen = QPen(QColor("#65745e"), 1)
    brush = QBrush(QColor("#edf3e9"))
    badges = []
    for symbol in drawing.symbols:
        part = symbol[0]
        if part.name not in drawing.locked_parts:
            continue
        first, last = symbol_bounds(symbol, drawing.rotations.get(part.name, 0), body_only=True)
        right = max(first[0], last[0]) * scale
        top = -max(first[1], last[1]) * scale
        badge = scene.addPath(path, pen, brush)
        badge.setPos(offset + QPointF(right + 2, top - 13))
        badge.setZValue(4)
        badge.setData(0, "hood" if part.kind == "H" else "component")
        badge.setData(1, part.name)
        badge.setData(2, key)
        badge.setData(6, "placement-lock")
        badge.setToolTip("Locked in place · right-click to unlock")
        badges.append(badge)
    return badges
