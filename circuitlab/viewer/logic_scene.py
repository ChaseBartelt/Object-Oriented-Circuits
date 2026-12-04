"""Interactive digital ports and an expandable, source-backed dependency graph."""
# Digital graph nodes and edges keep source/runtime identities behind their screen positions.
# An input click changes logic; output and dependency clicks probe values. A drag changes
# presentation geometry and must not accidentally perform the click action on release.

import math
from copy import deepcopy

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QFontMetricsF, QKeySequence, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QGraphicsObject, QGraphicsPathItem, QGraphicsScene, QGraphicsView, QMenu,
                               QStyleOptionGraphicsItem)

from circuitlab.layout.logic import LogicGeometry
from circuitlab.layout.logic_hierarchy import logic_hierarchy
from circuitlab.viewer.behavior_diagram import (_layers, arrowhead, behavior_graph, block_positions, dependency_routes,
                                                fan_ins, too_dense)
from circuitlab.viewer.behavior_scope import chip_diagram_model
from circuitlab.viewer.name_groups import NameGroup


HIGH, LOW, BUS = "#55d991", "#999999", "#cccccc"
NODE_WIDTH, NODE_HEIGHT, COLUMN, ROW = 180, 58, 244, 82
HIERARCHY_PREFERENCE = 120
# The package view draws the chip as the schematic does: pins down the left and
# back up the right, or on all four sides once it has more than 32 pins.
QUAD_PINS_OVER = 32
PIN_PITCH, TAB_LENGTH, TAB_WIDTH, VALUE_LENGTH = 30, 26, 16, 96
# Zoomed out, package text keeps about this on-screen size instead of shrinking
# with the drawing, up to what the pin spacing leaves room for.
READABLE_PX, PIN_TEXT_PX, MAX_VALUE_REACH = 11, 11, 320
TITLE_BOX = (280, 180)  # the package title's area in the middle of the body
MIN_FIT_PX = 8.5  # a long name near a corner may shrink to this on-screen size to fit


def _readable_px(painter, base, cap):
    """Scene pixel size that shows as at least READABLE_PX on screen, capped."""
    scale = QStyleOptionGraphicsItem.levelOfDetailFromTransform(painter.worldTransform())
    return min(cap, max(base, READABLE_PX / max(scale, .01)))


def _text_along(painter, anchor, angle, text, offset, length, align_far=False, thickness=18):
    """Text starting `offset` from anchor, running in direction `angle` (degrees).

    Leftward text is drawn unrotated and right-aligned so it stays readable;
    up/down text is turned to run along the pin, as schematic pin labels are.
    """
    painter.save()
    painter.translate(anchor)
    half = thickness / 2
    if angle == 180:
        painter.drawText(QRectF(-offset - length, -half, length, thickness),
                         Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, text)
    else:
        painter.rotate(angle)
        painter.drawText(QRectF(offset, -half, length, thickness),
                         (Qt.AlignmentFlag.AlignRight if align_far else Qt.AlignmentFlag.AlignLeft)
                         | Qt.AlignmentFlag.AlignVCenter, text)
    painter.restore()


class _Node(QGraphicsObject):
    def __init__(self, view, name, kind, width=1, *, height=NODE_HEIGHT, caption="", detail="", module=None):
        super().__init__()
        self.view, self.name, self.kind, self.width = view, name, kind, width
        self.height, self.caption, self.detail = height, caption, detail
        self.module = module
        self.value = None
        self.probe_name = name
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAcceptedMouseButtons(Qt.MouseButton.LeftButton)
        self.setAcceptHoverEvents(True)
        self.setToolTip(detail or name)

    def hoverEnterEvent(self, event):
        self.view.show_wires_of(self.name)
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event):
        self.view.show_wires_of(None)
        super().hoverLeaveEvent(event)

    def boundingRect(self):
        return QRectF(0, 0, NODE_WIDTH, self.height)

    def paint(self, painter, option, widget=None):
        detailed = QStyleOptionGraphicsItem.levelOfDetailFromTransform(painter.worldTransform()) >= .45
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, detailed)
        if self.module is not None:
            self._paint_module(painter, detailed)
            return
        if self.kind == "group":
            self._paint_group(painter, detailed)
            return
        color = QColor(BUS if self.width > 1 else HIGH if self.value else LOW)
        painter.setPen(QPen(color if self.kind != "chip" else QColor("#888888"), 1.8))
        painter.setBrush(QColor("#343434" if self.kind == "chip" else "#282828"))
        painter.drawRoundedRect(self.boundingRect().adjusted(1, 1, -1, -1), 7, 7)
        if not detailed:
            return
        if self.kind == "chip":
            painter.setPen(QColor("#f2f2f2"))
            painter.drawText(QRectF(9, 4, NODE_WIDTH - 18, min(self.height - 8, 116)),
                             Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                             self.caption)
            return
        painter.setBrush(color)
        if self.width > 1:
            painter.drawRect(QRectF(14, 13, 18, 15))
        elif self.kind == "input" and self.probe_name in self.view.inputs:
            painter.drawRoundedRect(QRectF(11, 13, 30, 15), 7, 7)
            painter.setBrush(QColor("#191919"))
            painter.drawEllipse(QPointF(33 if self.value else 19, 20), 5, 5)
        elif self.kind == "output":
            painter.drawEllipse(QPointF(23, 20), 8, 8)
        else:
            painter.drawRect(QRectF(16, 14, 13, 13))
        painter.setPen(QColor("#f2f2f2"))
        label = painter.fontMetrics().elidedText(self.name.removeprefix('ooc_logic.'), Qt.TextElideMode.ElideMiddle, NODE_WIDTH - 55)
        painter.drawText(QRectF(48, 6, NODE_WIDTH - 55, 25), Qt.AlignmentFlag.AlignVCenter, label)
        block = self.view.blocks.get(self.name)
        value = block.value_text(self.view.graph_values) if block else _logic_value(self.value, self.width)
        label = f"{self.kind} · {value}"
        if self.caption:
            label = f"{value} · {self.caption}"
        label = painter.fontMetrics().elidedText(label, Qt.TextElideMode.ElideRight, NODE_WIDTH - 18)
        painter.setPen(color)
        painter.drawText(QRectF(9, self.height - 24, NODE_WIDTH - 18, 20), Qt.AlignmentFlag.AlignVCenter, label)

    def _paint_group(self, painter, detailed):
        _, group, widths = self.view.group_items[self.name]
        opened = self.name in self.view.open_group_nodes
        painter.setPen(QPen(QColor("#81aecb"), 1.8, Qt.PenStyle.DashLine if opened else Qt.PenStyle.SolidLine))
        painter.setBrush(QColor("#1f2b33" if opened else "#263744"))
        painter.drawRoundedRect(self.boundingRect().adjusted(1, 1, -1, -1), 7, 7)
        if not detailed:
            return
        title = f"{'▾' if opened else '▸'} {group.label.removesuffix(' ▾')}"
        painter.setPen(QColor("#f2f2f2"))
        title = painter.fontMetrics().elidedText(title, Qt.TextElideMode.ElideMiddle, NODE_WIDTH - 20)
        painter.drawText(QRectF(10, 5, NODE_WIDTH - 20, 22), Qt.AlignmentFlag.AlignVCenter, title)
        values = [self.view.graph_values.get(name) for name in group.members]
        count = len(group.members)
        if set(widths) == {1} and None not in values:
            summary = f"{sum(map(bool, values))} of {count} high"
        else:
            summary = f"{count} signals"
        summary += " · click to " + ("close" if opened else "open")
        painter.setPen(QColor("#aaccdf"))
        summary = painter.fontMetrics().elidedText(summary, Qt.TextElideMode.ElideRight, NODE_WIDTH - 20)
        painter.drawText(QRectF(10, 30, NODE_WIDTH - 20, 20), Qt.AlignmentFlag.AlignVCenter, summary)

    def _paint_module(self, painter, detailed):
        painter.setPen(QPen(QColor("#81aecb"), 1.8))
        painter.setBrush(QColor("#263744"))
        painter.drawRoundedRect(self.boundingRect().adjusted(1, 1, -1, -1), 7, 7)
        if not detailed:
            return
        outputs = [port for port in self.module.ports if port.direction == "output"]
        ports = sorted(outputs, key=lambda port: not 1 < port.width <= 32)[:2]
        preview = " · ".join(f"{port.label} {_logic_value(self.view.values.get(port.live), port.width)}"
                             for port in ports)
        for text, y, color in ((self.module.title, 5, "#f2f2f2"),
                               (preview or self.module.caption, 30, "#aaccdf")):
            painter.setPen(QColor(color))
            text = painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, NODE_WIDTH - 20)
            painter.drawText(QRectF(10, y, NODE_WIDTH - 20, 20), Qt.AlignmentFlag.AlignVCenter, text)


def _logic_value(value, width):
    if value is None:
        return "—"
    return str(value) if width == 1 else f"0x{value:X}"


class _Edge(QGraphicsPathItem):
    def __init__(self, view, path, source, target):
        super().__init__(path)
        self.view = view
        self.source, self.target = source, target
        self.setZValue(-1)
        self.setAcceptedMouseButtons(Qt.MouseButton.LeftButton)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(f"{source} → {target}")
        self.color = LOW
        self.setPen(QPen(QColor(LOW), 1.7))
        self.arrow = arrowhead(path)

    def set_level(self, width, value):
        color = BUS if width > 1 else HIGH if value else LOW
        if color != self.color:
            self.color = color
            self.setPen(QPen(QColor(color), 2.5 if width > 1 else 1.7))

    def setPath(self, path):
        super().setPath(path)
        self.arrow = arrowhead(path)

    def paint(self, painter, option, widget=None):
        super().paint(painter, option, widget)
        if QStyleOptionGraphicsItem.levelOfDetailFromTransform(painter.worldTransform()) < .45:
            return
        painter.setPen(self.pen())
        painter.setBrush(self.pen().color())
        painter.drawPolygon(self.arrow)

class _Package(_Node):
    """The chip body of the package view: click to open its internals, drag to move."""

    def __init__(self, view, title, width, height, quad):
        super().__init__(view, "__chip__", "chip", height=height,
                         caption=f"{title}\n\nClick to open internals",
                         detail="Expand the source-backed signal dependency graph")
        self.body_width, self.quad = width, quad

    def boundingRect(self):
        return QRectF(0, 0, self.body_width, self.height)

    def paint(self, painter, option, widget=None):
        detailed = QStyleOptionGraphicsItem.levelOfDetailFromTransform(painter.worldTransform()) >= .2
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, detailed)
        body = self.boundingRect()
        painter.setPen(QPen(QColor("#9aaab5"), 1.8))
        painter.setBrush(QColor("#2c353b"))
        if self.quad:
            painter.drawRect(body)
            painter.setBrush(QColor("#9aaab5"))  # a corner dot marks pin 1
            painter.drawEllipse(QPointF(10, 10), 3.2, 3.2)
        else:
            outline = QPainterPath(QPointF(0, 0))  # the notch marks the pin-1 end
            middle = body.width() / 2
            outline.lineTo(middle - 12, 0)
            outline.arcTo(QRectF(middle - 12, -12, 24, 24), 180, 180)
            outline.lineTo(body.width(), 0)
            outline.lineTo(body.width(), body.height())
            outline.lineTo(0, body.height())
            outline.closeSubpath()
            painter.drawPath(outline)
        if detailed:
            font = QFont(painter.font())
            font.setPixelSize(round(_readable_px(painter, 13, 26)))
            painter.setFont(font)
            painter.setPen(QColor("#f2f2f2"))
            # The middle of the body is clear of pin names (see _paint_package).
            middle = body.center()
            area = QRectF(middle.x() - TITLE_BOX[0] / 2, middle.y() - TITLE_BOX[1] / 2,
                          *TITLE_BOX).intersected(body.adjusted(10, 10, -10, -10))
            painter.drawText(area, Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, self.caption)


class _Pin(QGraphicsObject):
    """One package pin: a numbered tab, its name inside the body, its value outside."""

    # Direction into the body, and outward, for each side (degrees, screen axes).
    ANGLES = {"left": (0, 180), "right": (180, 0), "top": (90, 270), "bottom": (270, 90)}

    def __init__(self, view, name, kind, width, number, side, edge, label_length, label_room=None):
        super().__init__()
        self.view, self.name, self.kind, self.width = view, name, kind, width
        self.number, self.side, self.edge = number, side, edge
        self.label_length = label_length  # room for the name at 100%
        self.label_room = max(label_length, label_room or 0)  # room zoomed out (pins away from corners)
        self.value = None
        self.probe_name = name
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAcceptedMouseButtons(Qt.MouseButton.LeftButton)
        action = ("click to toggle" if kind == "input" and width == 1 else
                  "click to set" if kind == "input" else
                  "driven by Run / Step" if kind == "clock" else "click to probe")
        self.setToolTip(f"Pin {number}: {name}\n{kind}, {width} bit(s) · {action}")
        inward, outward = self.ANGLES[side]
        x, y = edge.x(), edge.y()

        # A strip along the pin, from outside the tab to inside the body.
        def strip(reach_out, reach_in, thickness):
            half = thickness / 2
            return {
                "left": QRectF(x - reach_out, y - half, reach_out + reach_in, thickness),
                "right": QRectF(x - reach_in, y - half, reach_out + reach_in, thickness),
                "top": QRectF(x - half, y - reach_out, thickness, reach_out + reach_in),
                "bottom": QRectF(x - half, y - reach_in, thickness, reach_out + reach_in),
            }[side]

        self._strip = strip
        # Clicks hit the value, tab and name as last drawn (they grow when
        # zoomed out). The paint area covers their largest size, centred on
        # where the pin meets the body.
        self.growth = 1.0
        reach = max(TAB_LENGTH + MAX_VALUE_REACH, self.label_room + 8)
        self.reach = strip(reach, reach, PIN_PITCH)
        half = TAB_WIDTH / 2
        self.tab = {
            "left": QRectF(x - TAB_LENGTH, y - half, TAB_LENGTH, TAB_WIDTH),
            "right": QRectF(x, y - half, TAB_LENGTH, TAB_WIDTH),
            "top": QRectF(x - half, y - TAB_LENGTH, TAB_WIDTH, TAB_LENGTH),
            "bottom": QRectF(x - half, y, TAB_WIDTH, TAB_LENGTH),
        }[side]
        self.inward, self.outward = inward, outward
        self.setZValue(1)

    def boundingRect(self):
        return self.reach.adjusted(-1, -1, 1, 1)

    @property
    def strip(self):
        value = min(MAX_VALUE_REACH, VALUE_LENGTH * self.growth)
        name = min(self.label_room, self.label_length * self.growth)
        return self._strip(TAB_LENGTH + value, name + 8, TAB_WIDTH)

    def shape(self):
        path = QPainterPath()
        path.addRect(self.strip)
        return path

    def _color(self):
        if self.kind == "clock":
            return QColor("#81aecb")
        return QColor(BUS if self.width > 1 else HIGH if self.value else LOW)

    def paint(self, painter, option, widget=None):
        detailed = QStyleOptionGraphicsItem.levelOfDetailFromTransform(painter.worldTransform()) >= .2
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, detailed)
        color = self._color()
        painter.setPen(QPen(color, 1.4))
        painter.setBrush(QColor("#1f2529") if self.kind != "input" else QColor("#24323b"))
        painter.drawRect(self.tab)
        if not detailed:
            return
        font = QFont(painter.font())
        # Pin numbers grow too, but only as far as the tab holds them.
        number_px = _readable_px(painter, 9, TAB_WIDTH - 3)
        font.setPixelSize(round(number_px))
        painter.setFont(font)
        painter.setPen(color)
        number = str(self.number)
        centre = self.tab.center()
        if self.side in {"top", "bottom"}:
            _text_along(painter, centre + QPointF(0, TAB_LENGTH / 2 - 2 if self.side == "bottom" else -(TAB_LENGTH / 2 - 2)),
                        270 if self.side == "bottom" else 90, number, 0, TAB_LENGTH - 4,
                        thickness=TAB_WIDTH)
        else:
            painter.drawText(self.tab, Qt.AlignmentFlag.AlignCenter, number)
        # Names and values stay readable when zoomed out, up to the pin pitch.
        text_px = _readable_px(painter, PIN_TEXT_PX, PIN_PITCH * .8)
        growth = self.growth = text_px / PIN_TEXT_PX
        font.setPixelSize(round(text_px))
        painter.setFont(font)
        thickness = text_px * 1.45
        room = min(self.label_room, self.label_length * growth)
        needed = painter.fontMetrics().horizontalAdvance(self.name)
        if needed > room:
            # Near a corner the name has less room: shrink it to fit, but not
            # below ~8.5 px on screen, before shortening what is left over.
            scale = QStyleOptionGraphicsItem.levelOfDetailFromTransform(painter.worldTransform())
            floor = min(text_px, max(PIN_TEXT_PX, MIN_FIT_PX / max(scale, .01)))
            name_font = QFont(font)
            name_font.setPixelSize(round(max(floor, text_px * room / needed)))
            painter.setFont(name_font)
        painter.setPen(QColor("#d7e3ea"))
        _text_along(painter, self.edge, self.inward,
                    painter.fontMetrics().elidedText(self.name, Qt.TextElideMode.ElideMiddle, int(room)),
                    6, room, thickness=thickness)
        painter.setFont(font)
        if self.value is not None:
            painter.setPen(color)
            outside = self.edge + {"left": QPointF(-TAB_LENGTH, 0), "right": QPointF(TAB_LENGTH, 0),
                                   "top": QPointF(0, -TAB_LENGTH), "bottom": QPointF(0, TAB_LENGTH)}[self.side]
            reach = min(MAX_VALUE_REACH, VALUE_LENGTH * growth) - 6
            _text_along(painter, outside, self.outward, _logic_value(self.value, self.width), 5, reach,
                        thickness=thickness)


class _Bus(QGraphicsObject):
    """A labelled trunk standing for every wire that shares it; click to list them."""

    COLOR = "#81aecb"

    def __init__(self, view, bus):
        super().__init__()
        self.view, self.bus = view, bus
        self.setZValue(-.5)  # above the thin member wires, below the blocks
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAcceptedMouseButtons(Qt.MouseButton.LeftButton)
        lines = [f"{view.title_of(source)} → {view.title_of(target)}" for source, target in bus.members]
        shown = "\n".join(lines[:24]) + (f"\n… and {len(lines) - 24} more" if len(lines) > 24 else "")
        self.setToolTip(f"{self.label} on this bus · click to pick one to probe\n{shown}")

    @property
    def label(self):
        sources = len({source for source, _ in self.bus.members})
        return f"{len(self.bus.members)} wires" if sources == 1 else f"{sources} signals"

    def boundingRect(self):
        bus = self.bus
        return QRectF(bus.left - 4, bus.y - 26, bus.right - bus.left + 8, 32)

    def shape(self):
        path = QPainterPath()
        bus = self.bus
        path.addRect(QRectF(bus.left - 4, bus.y - 6, bus.right - bus.left + 8, 12))
        path.addRect(self._label_rect())
        return path

    def _label_rect(self):
        return QRectF(self.bus.left + 6, self.bus.y - 25, 9 * len(self.label) + 14, 18)

    def paint(self, painter, option, widget=None):
        bus = self.bus
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(self.COLOR), 5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawLine(QPointF(bus.left, bus.y), QPointF(bus.right, bus.y))
        if QStyleOptionGraphicsItem.levelOfDetailFromTransform(painter.worldTransform()) < .3:
            return
        font = QFont(painter.font())
        font.setPointSizeF(max(7.0, font.pointSizeF() * .9))
        painter.setFont(font)
        rect = self._label_rect()
        rect.setWidth(painter.fontMetrics().horizontalAdvance(self.label) + 14)
        painter.setPen(QPen(QColor(self.COLOR), 1))
        painter.setBrush(QColor("#263744"))
        painter.drawRoundedRect(rect, 8, 8)
        painter.setPen(QColor("#dcecf6"))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, self.label)


class _FanInBadge(QGraphicsObject):
    """Count of the wires merged into one arrow on a block; click to list them."""

    def __init__(self, view, fan):
        super().__init__()
        self.view, self.fan = view, fan
        self.label = str(len(fan.sources))
        self.setZValue(1)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAcceptedMouseButtons(Qt.MouseButton.LeftButton)
        names = [view.title_of(source) for source in fan.sources]
        shown = "\n".join(names[:24]) + (f"\n… and {len(names) - 24} more" if len(names) > 24 else "")
        self.setToolTip(f"{len(names)} inputs to {view.title_of(fan.target)} · click to pick one to probe\n{shown}")
        self.setPos(fan.point - QPointF(36, 9))

    def boundingRect(self):
        return QRectF(0, 0, 24, 18)

    def paint(self, painter, option, widget=None):
        if QStyleOptionGraphicsItem.levelOfDetailFromTransform(painter.worldTransform()) < .3:
            return
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(_Bus.COLOR), 1))
        painter.setBrush(QColor("#263744"))
        painter.drawRoundedRect(self.boundingRect().adjusted(.5, .5, -.5, -.5), 8, 8)
        font = QFont(painter.font())
        font.setPointSizeF(max(7.0, font.pointSizeF() * .85))
        painter.setFont(font)
        painter.setPen(QColor("#dcecf6"))
        painter.drawText(self.boundingRect(), Qt.AlignmentFlag.AlignCenter, self.label)


class LogicSceneView(QGraphicsView):
    input_toggled = Signal(str)
    signal_probed = Signal(str)
    placement_changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setScene(QGraphicsScene(self))
        self.setBackgroundBrush(QColor("#191919"))
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setMinimumHeight(220)
        self.simulation = None
        self.inputs, self.outputs, self.values = (), (), {}
        self.input_items, self.output_items, self.node_items, self.edge_items = {}, {}, {}, {}
        self.pin_items = {}  # package view pins, children of the chip body
        self.bus_items = []
        self.sparse = False  # too many wires: show only the hovered block's
        self.group_items = {}  # node name -> NameGroup for collapsed/expanded group rows
        self.open_groups = set()  # NameGroup keys the user opened, per design
        self.chip_item = None
        self.blocks = {}
        self.graph_values, self.bindings, self.edge_signals = {}, {}, {}
        self.scope = None
        self.expanded = False
        self._pan = None
        self.geometry = None
        self._placements, self._history = {}, []
        self._drag = None

    def configure(self, simulation):
        self.geometry = None
        if simulation is not self.simulation:
            self.open_groups = set()
        self._placements, self._history = {}, []
        self._drag = None
        self.simulation = simulation
        self.inputs = tuple(simulation.inputs) if simulation else ()
        self.outputs = tuple(simulation.outputs) if simulation else ()
        self.values = dict(simulation.values) if simulation else {}
        # Start with the immediate modules on larger hierarchical designs.
        self.expanded = False
        if self.instances:
            omitted = set(simulation.clocks) | set(self.outputs)
            kinds = getattr(simulation, "signal_kinds", {})
            ungrouped = sum(name not in omitted and kinds.get(name) != "constant"
                            for name in simulation.signals)
            self.expanded = max(ungrouped, len(self.inputs) + len(self.outputs)) > HIERARCHY_PREFERENCE
        self.scope = None
        self._build()

    @property
    def instances(self):
        return getattr(self.simulation, "instances", ())

    def _node(self, name, kind, x, y):
        sim = self.simulation
        expression = getattr(sim, "signal_expressions", {}).get(name, "")
        clock = getattr(sim, "signal_clocks", {}).get(name)
        caption = f"{sim.signals[name]}-bit register" if kind == "register" else kind
        if kind in {"output", "constant"} and expression:
            caption = expression
        if clock:
            caption += f" @ {clock}"
        detail = f"{name}\n{kind}, {sim.signals[name]} bit(s)"
        if clock:
            detail += f"\nClock: {clock}"
        if expression:
            detail += f"\n{expression}"
        item = _Node(self, name, kind, sim.signals[name], caption=caption, detail=detail)
        item.setPos(x, y)
        self.scene().addItem(item)
        self.node_items[name] = item
        if kind == "input":
            self.input_items[name] = item
        elif kind == "output":
            self.output_items[name] = item
        return item

    @property
    def open_group_nodes(self):
        return {name for name, (key, _, _) in self.group_items.items() if key in self.open_groups}

    def _block_groups(self):
        """Open internal families for the current block (keys are per opened block)."""
        prefix = f"blocks:{self.scope}:"
        return frozenset(key.removeprefix(prefix) for key in self.open_groups if key.startswith(prefix))

    @staticmethod
    def _name_room(side, edge, width, height, quad, label_length):
        """How far a pin's name may run into the body when zoomed-out text is larger.

        The body splits along its diagonals like an envelope: each side owns
        the triangle in front of it, so a name stops where its distance to the
        nearer corner says the next side's names begin. Names from neighbouring
        sides then never meet (text is at most 0.8 pitch tall, under the 36 px
        those triangles leave between them). The title box in the middle stays
        clear. Near a corner this is the name's length at 100%.
        """
        title_x, title_y = TITLE_BOX[0] / 2 + 12, TITLE_BOX[1] / 2 + 12
        offset = 6 + 18  # names start 6 px in; keep 18 px from the diagonal
        if side in {"left", "right"}:
            room = (min(edge.y(), height - edge.y()) if quad else width / 2 - 8) - offset
            if abs(edge.y() - height / 2) < title_y + PIN_PITCH:
                room = min(room, width / 2 - title_x - 6)
        else:
            room = min(edge.x(), width - edge.x()) - offset
            if abs(edge.x() - width / 2) < title_x + PIN_PITCH:
                room = min(room, height / 2 - title_y - 6)
        return max(label_length, room)

    def _paint_package(self, sim):
        """The chip with its pins in header order, laid out like the schematic's package."""
        ports = list(getattr(sim, "ports", ()) or (*sim.clocks, *self.inputs, *self.outputs))
        count = max(1, len(ports))
        metrics = QFontMetricsF(self.font())
        label_length = min(190.0, max((metrics.horizontalAdvance(name) for name in ports), default=40) * .95 + 10)
        quad = count > QUAD_PINS_OVER
        if quad:
            rows, extra = divmod(count, 4)
            counts = [rows + (index < extra) for index in range(4)]
            # Keep each side's pins a label's length from the corners, so names
            # on neighbouring sides cannot run into each other.
            width = height = max((max(counts) - 1) * PIN_PITCH + 2 * (label_length + 18),
                                 2 * label_length + 160)
        else:
            left = (count + 1) // 2
            counts = [left, 0, count - left, 0]
            height = max(3 * PIN_PITCH, (left + 1) * PIN_PITCH)
            width = max(2 * label_length + 150, 240)
        self.chip_item = _Package(self, getattr(sim, 'name', 'Digital chip'), width, height, quad)
        self.chip_item.setPos(0, 0)
        self.scene().addItem(self.chip_item)
        kinds = {name: "clock" for name in sim.clocks}
        kinds.update({name: "input" for name in self.inputs})
        kinds.update({name: "output" for name in self.outputs})
        names = iter(ports)
        number = 0
        # Numbering starts at the upper left: down the left side, across the
        # bottom, up the right side and back across the top.
        for side, pins in zip(("left", "bottom", "right", "top"), counts):
            length = height if side in {"left", "right"} else width
            first = (length - (pins - 1) * PIN_PITCH) / 2
            for row in range(pins):
                name = next(names)
                number += 1
                along = first + row * PIN_PITCH
                edge = {"left": QPointF(0, along), "bottom": QPointF(along, height),
                        "right": QPointF(width, height - along), "top": QPointF(width - along, 0)}[side]
                kind = kinds.get(name, "output")
                room = self._name_room(side, edge, width, height, quad, label_length)
                pin = _Pin(self, name, kind, sim.signals.get(name, 1), number, side, edge, label_length, room)
                pin.setParentItem(self.chip_item)
                self.pin_items[name] = pin
                if kind == "input":
                    self.input_items[name] = pin
                elif kind == "output":
                    self.output_items[name] = pin

    def toggle_group(self, name):
        """Open or close one pin or block group; the layout is regenerated."""
        if name not in self.group_items:
            return
        key = self.group_items[name][0]
        self.open_groups ^= {key}
        # Rows below the group move, so a remembered arrangement of this view no
        # longer fits it; start from the regenerated layout.
        self._placements.pop(self._mode(), None)
        self._build()

    def _connect(self, source, target, start, end):
        path = QPainterPath(start)
        if start.y() != end.y():
            middle = (start.x() + end.x()) / 2
            path.lineTo(middle, start.y())
            path.lineTo(middle, end.y())
        path.lineTo(end)
        edge = _Edge(self, path, source, target)
        self.edge_items[source, target] = edge
        self.scene().addItem(edge)

    def _build(self):
        self.geometry = None
        scene = self.scene()
        scene.clear()
        self.input_items, self.output_items, self.node_items, self.edge_items = {}, {}, {}, {}
        self.pin_items = {}
        self.bus_items = []
        self.sparse = False
        self.group_items = {}
        self.chip_item = None
        self.blocks = {}
        self.graph_values, self.bindings, self.edge_signals = {}, {}, {}
        sim = self.simulation
        if sim is None:
            self.resetTransform()
            self.setSceneRect(QRectF())
            return
        if self.expanded:
            blocks, edges, hierarchy = self._open_graph()
            title = scene.addText(self._graph_title(hierarchy))
            title.setDefaultTextColor(QColor("#bbbbbb"))
            title.setPos(0, -55)
            self._paint_graph(blocks, edges, hierarchy)
            self._dense_note(title)
        else:
            self._paint_package(sim)
        items = dict(self.node_items)
        if not self.expanded:
            items['__chip__'] = self.chip_item
        rects = {name: (item.pos().x(), item.pos().y(), item.boundingRect().width(), item.boundingRect().height())
                 for name, item in items.items()}
        routes = {}
        for edge, item in self.edge_items.items():
            path = item.path()
            routes[edge] = tuple((path.elementAt(index).x, path.elementAt(index).y) for index in range(path.elementCount()))
        self.geometry = LogicGeometry(rects, routes, self._placements.get(self._mode()))
        self._apply_geometry()
        self.set_values(self.values)
        self._frame_initial()

    def _open_graph(self):
        if self.instances:
            hierarchy = logic_hierarchy(self.simulation, self.instances, self.scope)
            if hierarchy.blocks:
                self.edge_signals = hierarchy.edge_signals
                return hierarchy.blocks, hierarchy.edges, True
        sim = self.simulation
        if self.scope is not None:
            sim, self.bindings = chip_diagram_model(self.instances, self.scope, sim)
        blocks, edges = behavior_graph(sim, open_groups=self._block_groups())
        return blocks, edges, False

    def _graph_title(self, hierarchy):
        if not self.instances:
            return "Functional schematic · arrows show signal dependencies"
        names = [self.simulation.name]
        index = self.scope
        while index is not None:
            instance = self.instances[index]
            names.insert(1, instance.name)
            index = instance.parent
        return " / ".join(names) + ("   ·   Click a block to open it" if hierarchy else "")

    def _dense_note(self, title):
        if self.sparse:
            title.setPlainText(title.toPlainText() + f"   ·   {len(self.edge_items)} dependencies: "
                               "hover a block to show its wires")

    def _paint_graph(self, blocks, edges, hierarchy):
        scene = self.scene()
        self.blocks = blocks
        positions = block_positions(blocks, edges, width=NODE_WIDTH, height=NODE_HEIGHT)
        for name, rectangle in positions.items():
            block = blocks[name]
            item = _Node(self, name, block.kind, block.width, caption=block.caption,
                         detail=block.detail, module=block if hierarchy else None)
            if not hierarchy:
                item.probe_name = self.bindings.get(block.members[0], block.members[0])
            if getattr(block, "group_key", ""):
                self.group_items[name] = (f"blocks:{self.scope}:{block.group_key}",
                                          NameGroup(block.group_key, block.name, block.members),
                                          block.member_widths)
            item.setPos(rectangle.topLeft() + QPointF(0, 70))
            scene.addItem(item)
            self.node_items[name] = item
            if block.kind == "input":
                self.input_items[name] = item
            elif block.kind == "output":
                self.output_items[name] = item
        if self.scope is not None:
            caption = "‹ Back"
        else:
            caption = "‹ Package pins" if hierarchy else "Functional schematic\nClick to close"
        self.chip_item = _Node(self, "__chip__", "chip", caption=caption, height=48)
        scene.addItem(self.chip_item)
        rectangles = {name: item.sceneBoundingRect() for name, item in self.node_items.items()}
        paths, buses = dependency_routes(rectangles, edges)
        self.sparse = too_dense(blocks, edges)
        for (source, target), path in paths.items():
            edge = _Edge(self, path, source, target)
            if signals := self.edge_signals.get((source, target)):
                edge.setToolTip(", ".join(signals))
            edge.setVisible(not self.sparse)
            self.edge_items[source, target] = edge
            scene.addItem(edge)
        if self.sparse:
            return  # bus labels and badges would only summarise hidden wires
        for bus in buses:
            if len(bus.members) > 1:
                item = _Bus(self, bus)
                self.bus_items.append(item)
                scene.addItem(item)
        for fan in fan_ins(rectangles, edges):
            item = _FanInBadge(self, fan)
            self.bus_items.append(item)
            scene.addItem(item)

    def show_wires_of(self, name):
        """On a graph too dense to wire fully, show only this block's wires."""
        if self.sparse:
            for (source, target), item in self.edge_items.items():
                item.setVisible(name in (source, target))

    def title_of(self, name):
        block = self.blocks.get(name)
        return getattr(block, "title", None) or name.removeprefix('ooc_logic.')

    def edge_probe(self, source, target):
        """The live signal a click on this dependency should probe."""
        if signals := self.edge_signals.get((source, target)):
            return signals[0]
        return self.node_items[target if source == '__chip__' else source].probe_name

    def bus_menu(self, bus_item):
        """One entry per signal on the bus (or into the block); choosing probes it."""
        menu = QMenu(self)
        if isinstance(bus_item, _FanInBadge):
            members = tuple((source, bus_item.fan.target) for source in bus_item.fan.sources)
            title = f"{len(members)} inputs to {self.title_of(bus_item.fan.target)}"
        else:
            members, title = bus_item.bus.members, f"{bus_item.label} on this bus"
        header = menu.addAction(title)
        header.setEnabled(False)
        menu.addSeparator()
        targets = {}
        for source, target in members:
            targets.setdefault(source, []).append(self.title_of(target))
        for source, ends in targets.items():
            text = f"{self.title_of(source)}  →  {', '.join(ends)}"
            action = menu.addAction(text if len(text) <= 90 else text[:89] + "…")
            target = next(target for s, target in members if s == source)
            probe = self.edge_probe(source, target)
            action.triggered.connect(lambda checked=False, name=probe: self.signal_probed.emit(name))
        return menu

    def _frame_initial(self):
        """Start readable at the top; Fit remains an explicit whole-graph view."""
        area = self.scene().itemsBoundingRect().adjusted(-25, -25, 25, 25)
        self.setSceneRect(area)
        self.resetTransform()
        if isinstance(self.chip_item, _Package):
            # The whole package, so a big chip is recognisable at a glance;
            # never magnified past its natural size.
            viewport = self.viewport().rect()
            scale = min(1.0, viewport.width() / max(area.width(), 1), viewport.height() / max(area.height(), 1))
            self.scale(scale, scale)
            self.centerOn(area.center())
            return
        scale = max(.8, min(1.0, self.viewport().width() / max(area.width(), 1)))
        self.scale(scale, scale)
        visible_width = min(area.width(), self.viewport().width() / scale)
        self.centerOn(area.left() + visible_width / 2, area.top() + self.viewport().height() / (2 * scale))

    # Update existing node/edge values without rebuilding the graph or refitting the viewport.
    def set_values(self, values):
        self.values = dict(values)
        self.graph_values = ({name: values[live] for name, live in self.bindings.items() if live in values}
                             if self.bindings else self.values)
        for name, item in self.node_items.items():
            if item.module:
                value = tuple(values.get(port.live) for port in item.module.ports)
                if value != item.value:
                    item.setToolTip(item.module.title + "\n" + "\n".join(
                        f"{port.label} ({port.direction})  {_logic_value(level, port.width)}"
                        + (f"  ·  {port.live}" if port.live != port.label else "")
                        for port, level in zip(item.module.ports, value)))
            elif name in self.group_items:
                value = tuple(self.graph_values.get(member) for member in self.group_items[name][1].members)
            else:
                block = self.blocks.get(name)
                value = block.value(self.graph_values) if block else self.values.get(name)
            if value != item.value:
                item.value = value
                item.update()
        for name, pin in self.pin_items.items():
            if (value := self.values.get(name)) != pin.value:
                pin.value = value
                pin.update()
        for (source, target), item in self.edge_items.items():
            if signals := self.edge_signals.get((source, target)):
                width = sum(self.simulation.signals[signal] for signal in signals)
                value = self.values.get(signals[0], 0)
            else:
                node = self.node_items[target if source == '__chip__' else source]
                width, value = node.width, node.value
                if node.kind == "group":
                    value = any(value or ())
            item.set_level(width, value)

    def toggle_hood(self):
        if self.simulation is not None:
            self._remember_placement()
            if self.scope is None:
                self.expanded = not self.expanded
            else:
                self.scope = self.instances[self.scope].parent
            self._build()

    def _open_instance(self, index, simulation):
        if (self.simulation is not simulation or not self.expanded
                or simulation.instances[index].parent != self.scope):
            return
        self._remember_placement()
        self.scope = index
        self._build()

    def _mode(self):
        if self.scope is not None:
            return f"instance:{self.scope}:{self.instances[self.scope].name}"
        if self.expanded and self.instances:
            return "hierarchy"
        return 'internals' if self.expanded else 'ports'

    def _remember_placement(self):
        if self.geometry is not None:
            self._placements[self._mode()] = self.geometry.snapshot()

    def placement(self):
        self._remember_placement()
        return deepcopy(self._placements)

    # Restore only compatible presentation records; runtime logic and signal bindings are unchanged.
    def restore_placement(self, payload):
        self._placements = deepcopy(payload) if isinstance(payload, dict) else {}
        self._history.clear()
        self._drag = None
        if self.geometry is not None:
            self.geometry.restore(self._placements.get(self._mode()))
            self._apply_geometry()
            self._expand_extent()

    def _apply_geometry(self):
        if self.geometry is None:
            return
        for name, (x, y, _, _) in self.geometry.rects.items():
            item = self.chip_item if name == '__chip__' else self.node_items[name]
            item.setPos(x, y)
        for edge, points in self.geometry.routes.items():
            path = QPainterPath(QPointF(*points[0]))
            for point in points[1:]:
                path.lineTo(*point)
            self.edge_items[edge].setPath(path)

    def _expand_extent(self):
        center = self.mapToScene(self.viewport().rect().center())
        self.setSceneRect(self.sceneRect().united(self.scene().itemsBoundingRect().adjusted(-25, -25, 25, 25)))
        self.centerOn(center)

    def undo_placement(self):
        if self._drag is not None or not self._history:
            return False
        mode, before = self._history.pop()
        self._placements[mode] = before
        if mode == self._mode() and self.geometry is not None:
            self.geometry.restore(before)
            self._apply_geometry()
            self._expand_extent()
        self.placement_changed.emit()
        return True

    def _activate(self, item):
        if isinstance(item, _Pin):
            if item.kind == "input":
                self.input_toggled.emit(item.name)
            elif item.kind != "clock":
                self.signal_probed.emit(item.name)
            return
        if isinstance(item, _Node):
            if item.module:
                index, simulation = item.module.instance, self.simulation
                QTimer.singleShot(0, self, lambda: self._open_instance(index, simulation))
            elif item.kind == 'chip':
                QTimer.singleShot(0, self.toggle_hood)
            elif item.kind == 'group':
                QTimer.singleShot(0, self, lambda name=item.name: self.toggle_group(name))
            elif item.kind == 'input' and item.probe_name in self.inputs:
                self.input_toggled.emit(item.probe_name)
            else:
                self.signal_probed.emit(item.probe_name)
        elif isinstance(item, _Edge):
            self.signal_probed.emit(self.edge_probe(item.source, item.target))
        elif isinstance(item, (_Bus, _FanInBadge)):
            self.bus_menu(item).exec(QCursor.pos())

    def fit(self):
        area = self.scene().itemsBoundingRect().adjusted(-25, -25, 25, 25)
        self.setSceneRect(area)
        if not area.isEmpty():
            self.fitInView(area, Qt.AspectRatioMode.KeepAspectRatio)

    def zoom(self, factor):
        if not math.isfinite(factor) or factor <= 0:
            return
        current = self.transform().m11()
        desired = min(6.0, max(.08, current * factor))
        # Fit can lie outside the manual zoom range; never reverse the request.
        desired = max(current, desired) if factor > 1 else min(current, desired)
        if current:
            self.scale(desired / current, desired / current)

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        if delta:
            self.zoom(1.15 if delta > 0 else 1 / 1.15)
        event.accept()

    def mousePressEvent(self, event):
        item = self.itemAt(event.position().toPoint())
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        if event.button() == Qt.MouseButton.LeftButton and self.geometry is not None:
            point = self.mapToScene(event.position().toPoint())
            bundle = isinstance(item, (_Node, _Pin, _Bus, _FanInBadge))
            segment = None if bundle else self.geometry.nearest_segment(
                (point.x(), point.y()), 7 / max(self.transform().m11(), .01))
            if bundle or segment is not None:
                if segment is not None:
                    item = self.edge_items[segment[0]]
                self._drag = dict(item=item, segment=segment, origin=point,
                                  screen=event.position().toPoint(), before=self.geometry.snapshot(), moved=False)
                event.accept()
                return
        if event.button() == Qt.MouseButton.MiddleButton or (event.button() == Qt.MouseButton.LeftButton and not isinstance(item, (_Node, _Edge))):
            self._pan = event.position().toPoint()
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag is not None:
            drag = self._drag
            if (event.position().toPoint() - drag['screen']).manhattanLength() > 8:
                drag['moved'] = True
            if drag['moved']:
                delta = self.mapToScene(event.position().toPoint()) - drag['origin']
                self.geometry.restore(drag['before'])
                item, segment = drag['item'], drag['segment']
                if segment is not None:
                    edge, index = segment
                    a, b = self.geometry.routes[edge][index:index + 2]
                    self.geometry.slide_wire(edge, index, delta.y() if a[1] == b[1] else delta.x())
                elif isinstance(item, _Node) and item.name in self.geometry.rects:
                    self.geometry.move_block(item.name, delta.x(), delta.y())
                self._apply_geometry()
            event.accept()
            return
        if self._pan is not None:
            point = event.position().toPoint()
            delta = point - self._pan
            self._pan = point
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - delta.x())
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - delta.y())
            event.accept()
            return
        super().mouseMoveEvent(event)

    # Commit a valid drag separately from click activation so moving an input does not toggle it.
    def mouseReleaseEvent(self, event):
        if self._drag is not None:
            drag, self._drag = self._drag, None
            if self.geometry.snapshot() != drag['before']:
                self._history.append((self._mode(), drag['before']))
                del self._history[:-100]
                self._remember_placement()
                self._expand_extent()
                self.placement_changed.emit()
            elif not drag['moved']:
                self._activate(drag['item'])
            event.accept()
            return
        if self._pan is not None:
            self._pan = None
            self.viewport().unsetCursor()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self._drag is not None:
            self.geometry.restore(self._drag['before'])
            self._drag = None
            self._apply_geometry()
            event.accept()
            return
        if event.matches(QKeySequence.StandardKey.Undo) and self.undo_placement():
            event.accept()
            return
        super().keyPressEvent(event)
