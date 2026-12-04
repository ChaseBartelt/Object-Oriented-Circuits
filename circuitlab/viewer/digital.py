"""Interactive ideal digital signals, cycle stepping and bounded waveforms."""
# Qt controls drive the existing ideal digital simulator and display its actual cycle positions.
# Wall-clock pacing, pause/resume accounting, and bounded trace history are UI concerns;
# they must not alter edge semantics or report simulated cycles that have not been processed.

from bisect import bisect_left, bisect_right
from collections import deque
from copy import deepcopy
import gc
from itertools import accumulate, islice
from operator import itemgetter
from math import ceil
from types import SimpleNamespace
from time import perf_counter

import numpy as np

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSignalBlocker, QSize, QTimer, Qt, Signal
from PySide6.QtGui import (
    QActionGroup, QColor, QFont, QGuiApplication, QIcon, QImage, QPainter, QPen, QPixmap, QPolygonF,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QFrame, QGridLayout, QGroupBox, QHBoxLayout,
    QHeaderView, QInputDialog, QLabel, QLayout, QLineEdit, QMenu, QMessageBox, QPushButton, QScrollArea, QSizePolicy,
    QSplitter, QStyle, QStyleOptionComboBox, QStylePainter, QTableWidget, QTableWidgetItem, QTabWidget,
    QToolButton, QVBoxLayout, QWidget,
)

from circuitlab.math.digital import DigitalSimulation
from circuitlab.model.graph import CircuitError
from circuitlab.viewer.logic_scene import LogicSceneView
from circuitlab.viewer.seven_segment import SevenSegmentDisplay
from circuitlab.viewer.widgets import button


HIGH = "#55d991"
LOW = "#999999"
TRACE_COLORS = ("#55d991", "#6fc5ff", "#ffcf70", "#d7a2ff")
RUN_WORK_SECONDS = .020
# Run keeps the window responsive first. Each tick measures the UI work since
# the last simulation burst (refresh, repaint, Qt) and gives the simulator only
# what is left of a ~30 frames/s frame, never more than RUN_WORK_SECONDS and
# never less than MIN_RUN_WORK_SECONDS, so a slow design cannot starve clicks.
FRAME_SECONDS = 1 / 30
MIN_RUN_WORK_SECONDS = .005
# That budget runs in slices this long, with the event loop handling clicks,
# hovers and repaints between them, so the window answers within a slice
# instead of waiting for the whole frame's simulation.
SLICE_SECONDS = .004
# The waveform is the costliest repaint; while running it redraws at most this
# often. Labels and the schematic still update every tick, and pausing,
# stepping or clicking always draws the current state at once.
WAVE_FRAME_SECONDS = 1 / 15
HISTORY_POINTS = 4096
BIT_PITCH, BUS_PITCH = 38, 96  # vertical space for a one-bit row and a multi-bit bus row
ROWS_TOP, AXIS_SPACE = 16, 40
MIN_SPAN = 8  # zooming in stops at eight cycles across the plot
# A probe on a big chip can depend on thousands of signals (a Cortex-M7's
# SYSCLK reaches ~6,400). Only the nearest ones are traced: every sample
# stores each traced value, and nobody scrolls through thousands of rows.
MAX_TRACED_ROWS = 512
WAVE_BACKGROUND = "#191919"
# Dragging the divider under a row resizes it, within these limits. A bus row
# keeps room for its three label lines (name, value, view range).
MIN_BIT_PITCH, MIN_BUS_PITCH, MAX_PITCH = 26, 70, 600
ROW_GAP, ROW_GRIP = 12, 5  # gap between rows; grab distance above the divider line


def display_value(value, width):
    return str(value) if width == 1 else f"0x{value:X}"


def bus_value(value):
    return f"0x{value:X} ({value:,})"


# Compact controls for the waveform header, matching the oscilloscope's look.
WAVE_SHEET = """
QToolButton { background: #393939; border: 1px solid #666; border-radius: 3px; padding: 3px 8px; }
QToolButton:hover { background: #4b4b4b; }
QToolButton:checked { background: #31556b; border-color: #72a6c5; }
QToolButton:disabled { color: #7a7a7a; }
QComboBox { padding: 2px 6px; }
QLabel#waveRange { color: #9a9a9a; }
"""
INPUT_ROWS_SHOWN = 3  # the input area grows to this many rows, then scrolls
OUTPUT_COLUMNS = 5


class FlowLayout(QLayout):
    """Lay widgets out left to right, starting a new row when the width runs out."""

    def __init__(self, parent=None, spacing=6):
        super().__init__(parent)
        self._items = []
        self.setSpacing(spacing)

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index):
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self):
        return Qt.Orientation(0)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._arrange(QRect(0, 0, width, 0), apply=False)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._arrange(rect, apply=True)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        return size + QSize(margins.left() + margins.right(), margins.top() + margins.bottom())

    def _arrange(self, rect, *, apply):
        margins = self.contentsMargins()
        area = rect.adjusted(margins.left(), margins.top(), -margins.right(), -margins.bottom())
        x, y, row_height, spacing = area.x(), area.y(), 0, self.spacing()
        for item in self._items:
            hint = item.sizeHint()
            if x > area.x() and x + hint.width() > area.right() + 1:
                x, y, row_height = area.x(), y + row_height + spacing, 0
            if apply:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x += hint.width() + spacing
            row_height = max(row_height, hint.height())
        return y + row_height - rect.y() + margins.bottom()


class WrappingScroll(QScrollArea):
    """Vertical-only scroll area as tall as its wrapped content, up to a cap."""

    def __init__(self, content, maximum_rows=INPUT_ROWS_SHOWN):
        super().__init__()
        self.maximum_rows = maximum_rows
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setWidget(content)

    def fit(self):
        content = self.widget()
        layout = content.layout()
        rows = [layout.itemAt(i).sizeHint().height() for i in range(layout.count())]
        if not rows:
            return
        width = self.viewport().width() if self.isVisible() else self.width()
        wanted = content.heightForWidth(max(1, width))
        spacing = layout.spacing()
        cap = self.maximum_rows * (max(rows) + spacing) + content.contentsMargins().top() * 2
        height = max(1, min(wanted, cap))
        if height != self.height():
            self.setFixedHeight(height)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit()


class ProbeBox(QComboBox):
    """The waveform probe list.

    A click traces one signal followed by the signals it depends on. Ctrl+click
    (or Ctrl+Space) picks signals instead, and the waveform then shows only the
    picked ones, in the order they were picked; the list stays open so several
    can be picked in a row. A plain click on any signal drops the picks again.
    """

    selection_changed = Signal()
    popup_closed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.picked = []
        self._marked = set()
        self._checks = {}
        self.currentIndexChanged.connect(self._index_changed)
        self.activated.connect(self._activated)
        # view() builds the popup, which filters the list's clicks to close
        # itself; filters installed later run first, so Ctrl+click can keep it open.
        view = self.view()
        view.installEventFilter(self)
        view.viewport().installEventFilter(self)

    def popup_open(self):
        return self.view().isVisible()

    def hidePopup(self):
        super().hidePopup()
        self.popup_closed.emit()

    def _index_changed(self, _index):
        if not self.picked:
            self.selection_changed.emit()

    def _activated(self, _index):
        # A plain click in the list. Choosing the current signal emits no
        # currentIndexChanged, so dropping the picks has to announce itself.
        if self.picked:
            self.set_picks(())

    def set_names(self, names, current=None):
        """Replace the list (emitting nothing) and keep the picks that still exist."""
        with QSignalBlocker(self):
            self.clear()
            self.addItems(names)
            if current is not None:
                self.setCurrentText(current)
        present = set(names)
        self.picked = [name for name in self.picked if name in present]
        self._marked = set()
        self._mark()

    def probe_one(self, name):
        """Trace one signal and its dependencies, dropping any picks."""
        if self.findText(name) < 0:
            return False
        had_picks = bool(self.picked)
        if had_picks:
            self.picked = []
            self._mark()
        if self.currentText() != name:
            self.setCurrentText(name)
        elif had_picks:
            self.selection_changed.emit()
        return True

    def toggle_pick(self, name):
        if self.findText(name) < 0:
            return
        picks = [picked for picked in self.picked if picked != name]
        if len(picks) == len(self.picked):
            picks.append(name)
        self.set_picks(picks)

    def set_picks(self, names):
        names = [name for name in dict.fromkeys(names) if self.findText(name) >= 0]
        if names != self.picked:
            self.picked = names
            self._mark()
            self.selection_changed.emit()

    def _check(self, order):
        """A check mark in the colour the picked row will have in the waveform."""
        color = TRACE_COLORS[order % len(TRACE_COLORS)]
        if color not in self._checks:
            pixmap = QPixmap(14, 14)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QPen(QColor(color), 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                                Qt.PenJoinStyle.RoundJoin))
            painter.drawPolyline(QPolygonF([QPointF(2.5, 7.5), QPointF(5.5, 10.5), QPointF(11.5, 3.5)]))
            painter.end()
            self._checks[color] = QIcon(pixmap)
        return self._checks[color]

    def _mark(self):
        """Check marks and bold names on the picked rows of the list."""
        order = {name: index for index, name in enumerate(self.picked)}
        bold = QFont(self.font())
        bold.setBold(True)
        for name in self._marked | set(order):
            row = self.findText(name)
            if row < 0:
                continue
            index = order.get(name)
            self.setItemData(row, self._check(index) if index is not None else None,
                             Qt.ItemDataRole.DecorationRole)
            self.setItemData(row, bold if index is not None else None, Qt.ItemDataRole.FontRole)
        self._marked = set(order)
        self.update()

    def summary(self):
        if not self.picked:
            return self.currentText()
        return f"{len(self.picked)} picked: " + ", ".join(self.picked)

    def paintEvent(self, event):
        if not self.picked:
            super().paintEvent(event)
            return
        painter = QStylePainter(self)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        field = self.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, option,
                                            QStyle.SubControl.SC_ComboBoxEditField, self)
        option.currentIcon = QIcon()
        option.currentText = self.fontMetrics().elidedText(
            self.summary(), Qt.TextElideMode.ElideRight, max(20, field.width() - 4))
        painter.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, option)
        painter.drawControl(QStyle.ControlElement.CE_ComboBoxLabel, option)

    def eventFilter(self, watched, event):
        view = self.view()
        kind = event.type()
        if watched is view.viewport() and kind in (
                QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick):
            if (event.button() == Qt.MouseButton.LeftButton
                    and event.modifiers() & Qt.KeyboardModifier.ControlModifier):
                if kind == QEvent.Type.MouseButtonRelease:
                    index = view.indexAt(event.position().toPoint())
                    if index.isValid():
                        self.toggle_pick(self.itemText(index.row()))
                        view.viewport().update()
                return True
        elif (watched is view and kind == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Space
              and event.modifiers() & Qt.KeyboardModifier.ControlModifier):
            if view.currentIndex().isValid():
                self.toggle_pick(self.itemText(view.currentIndex().row()))
                view.viewport().update()
            return True
        return super().eventFilter(watched, event)


class OutputsPopup(QFrame):
    """Drop-down panel listing every output; closes on any click outside it."""

    closed = Signal()

    def __init__(self, content, parent=None):
        super().__init__(parent, Qt.WindowType.Popup)
        self.setObjectName("outputsPopup")
        self.setStyleSheet("QFrame#outputsPopup { background: #262626; border: 1px solid #6a6a6a; }")
        # A click that closes the popup must not also re-open it through the button.
        self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Filter outputs by name")
        self.filter.setClearButtonEnabled(True)
        layout.addWidget(self.filter)
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setWidget(content)
        layout.addWidget(self.scroll)

    def open_below(self, anchor):
        content = self.scroll.widget()
        content.layout().activate()
        hint = content.layout().totalSizeHint()
        chrome = self.layout().contentsMargins()
        extra_width = chrome.left() + chrome.right() + self.scroll.verticalScrollBar().sizeHint().width() + 8
        extra_height = (chrome.top() + chrome.bottom() + self.filter.sizeHint().height()
                        + self.layout().spacing() + 8)
        screen = (anchor.screen() or QGuiApplication.primaryScreen()).availableGeometry()
        window = anchor.window().frameGeometry()
        width = min(hint.width() + extra_width, window.width() - 24, screen.width() - 24)
        height = min(hint.height() + extra_height, int(window.height() * .7), screen.height() - 24)
        corner = anchor.mapToGlobal(QPoint(0, anchor.height() + 2))
        x = max(screen.left() + 4, min(corner.x(), screen.right() - width - 4))
        y = min(corner.y(), screen.bottom() - height - 4)
        self.setGeometry(x, y, max(240, width), max(90, height))
        self.show()
        self.filter.setFocus()

    def hideEvent(self, event):
        super().hideEvent(event)
        self.closed.emit()


# Retain cycle coordinates and transition boundaries so skipped rendering samples do not
# turn a real pulse or plateau into an invented diagonal waveform.
class DigitalWaveform(QWidget):
    """One step trace per port/probe, using actual simulated cycle positions.

    Multi-bit buses get taller rows scaled to the values in view. The wheel over
    the traces zooms the time axis around the pointer, dragging pans, a double
    click fits the whole history, and hovering reads every row at that cycle.
    Dragging the divider under a row makes that row taller or shorter; a double
    click on the divider restores its default size.
    """

    view_changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.history = deque(maxlen=HISTORY_POINTS)
        self.traces = ()
        # recorded is what each sample stores: the rows shown, or more while
        # rows are being picked from them, so picking one, then another, never
        # loses the history of the second (see trim()).
        self.recorded = ()
        self.column = {}  # recorded name -> its index in each sample's value tuple
        self._pick = lambda values: ()
        self.widths = {}
        self.clocked = True
        self.event_index = -1
        self.tops = [ROWS_TOP]
        # span is the visible cycle count (None fits all history); back is how
        # far the window's right edge sits before the latest sample (0 = live).
        self.span, self.back = None, 0
        self.hover_x = None
        self._drag = None
        # Row heights the user dragged, by signal name. They outlive configure(),
        # so a row keeps its size when the probe changes and comes back.
        self.heights = {}
        self._resize = None  # (row, press y, starting pitch) while dragging a divider
        self._grip_row = None  # the row whose divider is under the pointer
        # Buses draw as a smooth line through their held values; steps=True
        # shows the exact sample-and-hold staircase instead.
        self.steps = False
        # Drawing is cached per row. Paints draw from a snapshot of the history
        # (the view); hover, scrolling and the divider highlight reuse the
        # cached rows, and only zooming, panning, resizing or refresh() (new
        # samples to show) redraws them.
        self._version = 0  # bumps whenever the history changes
        self._shown = 0  # the history version the next new view may show
        self._layout = 0  # bumps whenever row positions change
        self._view_key, self._view, self._rows = None, None, {}
        self.setMouseTracking(True)
        self.setMinimumHeight(150)
        self.setToolTip("Scroll over the traces to zoom time, drag to pan, double-click to fit all. "
                        "Scroll over the names to move between rows. Hover to read values. "
                        "Drag the line under a row to resize it; double-click the line to reset it.")

    def configure(self, traces, widths, *, clocked=True, keep_history=False):
        """Set the rows. keep_history keeps the recorded samples (and zoom) when
        every new row is already being recorded, e.g. after picking a few rows."""
        traces = tuple(traces)
        kept = (keep_history and traces and clocked == self.clocked
                and set(traces) <= set(self.recorded) and self.history)
        self.traces, self.widths = traces, dict(widths)
        self._drag = self._resize = None
        if not kept:
            self._record(traces)
            self.clocked, self.event_index = clocked, -1
            self.history.clear()
            self.span, self.back = None, 0
            self._version += 1
        self._show_grip(None)
        self._relayout()
        self.refresh()
        self.view_changed.emit()

    def _record(self, names):
        """Store these names' values, in this order, as each sample's tuple."""
        self.recorded = names
        self.column = {name: index for index, name in enumerate(names)}
        if len(names) > 1:
            self._pick = itemgetter(*names)
        elif names:
            self._pick = lambda values, name=names[0]: (values[name],)
        else:
            self._pick = lambda values: ()

    def value(self, index, name):
        """The value of name in the history point at index."""
        return self.history[index][1][self.column[name]]

    def values_of(self, name):
        column = self.column[name]
        return [values[column] for _, values in self.history]

    def refresh(self):
        """Repaint, showing the samples recorded since the last refresh."""
        self._shown = self._version
        self.update()

    def _limits(self, name):
        """(default, smallest) pitch for a row."""
        return (BUS_PITCH, MIN_BUS_PITCH) if self.widths[name] > 1 else (BIT_PITCH, MIN_BIT_PITCH)

    def pitch(self, name):
        """Vertical space for one row, including the gap below it."""
        return self.heights.get(name) or self._limits(name)[0]

    def _relayout(self):
        self.tops = list(accumulate((self.pitch(name) for name in self.traces), initial=ROWS_TOP))
        self._layout += 1
        self.setMinimumHeight(max(150, self.tops[-1] + AXIS_SPACE))
        self.update()

    def resize_row(self, name, pitch):
        """Set a row's pitch (None restores the default), clamped to its limits."""
        if pitch is None:
            self.heights.pop(name, None)
        else:
            self.heights[name] = max(self._limits(name)[1], min(MAX_PITCH, round(pitch)))
        self._relayout()

    def _divider_at(self, y):
        """The row whose bottom divider is under y, or None.

        The grip covers the divider line, a few pixels above it and the gap
        below it, so it is easy to catch without covering the traces.
        """
        index = bisect_left(self.tops, y)
        if 1 <= index < len(self.tops) and self.tops[index] - y <= ROW_GAP + ROW_GRIP:
            return index - 1
        return None

    def _show_grip(self, row):
        """Resize cursor and a lit divider while the pointer is on one."""
        if row != self._grip_row:
            if row is None:
                self.unsetCursor()
            elif self._grip_row is None:
                self.setCursor(Qt.CursorShape.SizeVerCursor)
            self._grip_row = row

    def trim(self):
        """Record only the rows shown from now on, dropping the others' history."""
        if self.recorded != self.traces:
            columns = [self.column[name] for name in self.traces]
            self._record(self.traces)
            self.history = deque(((cycle, tuple(values[column] for column in columns))
                                  for cycle, values in self.history), maxlen=HISTORY_POINTS)
            self._version += 1
            self.refresh()

    def sample(self, cycle, values):
        self.event_index += 1
        point = (cycle if self.clocked else self.event_index, self._pick(values))
        # Preserve the first and latest point of a plateau, plus every observed
        # transition. During Run, fast-changing buses are sampled; Step always
        # records the complete settled state of the next cycle.
        if len(self.history) >= 2 and self.history[-1][1] == point[1] == self.history[-2][1]:
            self.history[-1] = point
        else:
            self.history.append(point)
        self._version += 1
        # The owner schedules the repaint with refresh()
        # (DigitalSimulator._update_waveform), once per frame, not per sample.

    @property
    def zoomed(self):
        return self.span is not None

    def window(self):
        """Visible (start, end) cycles. A live zoom keeps following new samples."""
        first, last = self.history[0][0], self.history[-1][0]
        full = max(1, last - first)
        if self.span is None or self.span >= full:
            return first, first + full
        end = max(first + self.span, last - self.back)
        return end - self.span, end

    def _plot_x(self):
        return min(145, self.width() // 3), self.width() - 16

    def _set_window(self, start, span):
        first, last = self.history[0][0], self.history[-1][0]
        if span >= last - first:
            self.span, self.back = None, 0
        else:
            end = min(last, max(first + span, start + span))
            self.span, self.back = span, last - end
        self.update()
        self.view_changed.emit()

    def wheelEvent(self, event):
        left, right = self._plot_x()
        x = event.position().x()
        if not self.history or x < left or not event.angleDelta().y():
            event.ignore()  # Names column: let the scroll area move between rows.
            return
        start, end = self.window()
        fraction = min(1.0, (x - left) / max(1, right - left))
        anchor = start + fraction * (end - start)
        span = max(MIN_SPAN, (end - start) * (.8 if event.angleDelta().y() > 0 else 1.25))
        self._set_window(anchor - fraction * span, span)
        event.accept()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            row = self._divider_at(event.position().y())
            if row is not None:
                self._resize = (row, event.position().y(), self.pitch(self.traces[row]))
            elif self.history and self.zoomed:
                self._drag = (event.position().x(), *self.window())
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        x = event.position().x()
        if self._resize is not None:
            row, origin, pitch = self._resize
            self.resize_row(self.traces[row], pitch + event.position().y() - origin)
        else:
            self._show_grip(self._divider_at(event.position().y()))
        if self._drag is not None:
            left, right = self._plot_x()
            origin, start, end = self._drag
            shift = (origin - x) / max(1, right - left) * (end - start)
            self._set_window(max(self.history[0][0], start + shift), end - start)
        left, right = self._plot_x()
        self.hover_x = x if left <= x <= right else None
        self.update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag = self._resize = None
        super().mouseReleaseEvent(event)

    def fit(self):
        """Show the whole history again (also a double click on the traces)."""
        if self.span is not None or self.back:
            self.span, self.back = None, 0
            self.update()
            self.view_changed.emit()

    def mouseDoubleClickEvent(self, event):
        row = self._divider_at(event.position().y())
        if row is not None:
            self.resize_row(self.traces[row], None)
        elif self.history:
            self.fit()
        super().mouseDoubleClickEvent(event)

    def leaveEvent(self, event):
        self.hover_x = None
        if self._resize is None:
            self._show_grip(None)
        self.update()
        super().leaveEvent(event)

    @staticmethod
    def _smooth_line(xf, yf, right):
        """Antialiased path for a bus: a curve through its held values.

        xf/yf are float sample positions, earliest first. Each held value
        becomes one point at the middle of its plateau, and neighbouring points
        are joined directly, so a sampled sine reads as a curve rather than a
        staircase. Values that change within one pixel column keep their full
        swing as a vertical stroke, so a fast bus never looks quieter than it is.
        The first value holds from its first sample and the latest to the edge,
        so the line spans everything recorded.
        """
        if not len(yf):
            return QPolygonF()
        change = np.flatnonzero(np.r_[True, yf[1:] != yf[:-1]])
        held = yf[change]
        middle = (xf[change] + np.r_[xf[change[1:]], xf[-1]]) / 2
        column = np.floor(middle).astype(np.int64)
        starts = np.flatnonzero(np.r_[True, column[1:] != column[:-1]])
        ends = np.r_[starts[1:] - 1, len(held) - 1]
        lows, highs = np.minimum.reduceat(held, starts), np.maximum.reduceat(held, starts)
        centre = column[starts] + .5
        xs = np.stack([middle[starts], centre, centre, middle[ends]], axis=1)
        ys = np.stack([held[starts], lows, highs, held[ends]], axis=1)
        busy = highs - lows > 1.5
        keep = np.stack([np.ones(len(starts), dtype=bool), busy, busy, ends != starts], axis=1)
        points = [QPointF(x, y) for x, y in zip(xs[keep].tolist(), ys[keep].tolist())]
        if xf[0] < points[0].x():  # the first value holds from its first sample
            points.insert(0, QPointF(xf[0], held[0]))
        points.append(QPointF(right, held[-1]))  # the latest value holds to the edge
        return QPolygonF(points)

    @staticmethod
    def _trace_pixels(xs, ys, level, width, height):
        """Row and column indexes of a step trace's pixels, before thickening.

        xs/ys are the in-view samples' columns (0..width-1) and rows; level is
        the row of the last sample before the view, or None. Every column gets
        the vertical span its samples reached, joined to the held level, so a
        bus changing many times inside one pixel still shows its full swing.
        Built with numpy and scattered straight into the image: no Python loop
        runs per sample, and no pixel the trace does not touch is visited.
        """
        none = level is None
        if len(ys):
            starts = np.flatnonzero(np.r_[True, xs[1:] != xs[:-1]])
            sampled = xs[starts]
            lows, highs = np.minimum.reduceat(ys, starts), np.maximum.reduceat(ys, starts)
            lasts = ys[np.r_[starts[1:] - 1, len(ys) - 1]]
            # A sampled column also joins the level carried in from the left.
            carried = np.r_[lows[0] if none else level, lasts[:-1]]
            # Between sampled columns the trace holds the last value it reached.
            index = np.searchsorted(sampled, np.arange(width), side="right") - 1
            low = lasts[np.maximum(index, 0)]
            if not none:
                low = np.where(index >= 0, low, level)
            high = low.copy()
            low[sampled] = np.minimum(lows, carried)
            high[sampled] = np.maximum(highs, carried)
            if none:  # nothing to draw left of the first sample
                high[:sampled[0]] = -1
        elif not none:
            low = np.full(width, level, dtype=np.int64)
            high = low.copy()
        else:
            return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.int64)
        low, high = np.clip(low, 0, height - 1), np.clip(high, -1, height - 1)
        counts = np.maximum(high - low + 1, 0)
        columns = np.repeat(np.arange(width), counts)
        first = np.repeat(np.cumsum(counts) - counts, counts)
        rows = np.repeat(low, counts) + np.arange(len(columns)) - first
        return rows, columns

    @classmethod
    def _trace_mask(cls, xs, ys, level, width, height):
        """The trace as a (height + 1, width + 1) boolean image, 2 px thick."""
        rows, columns = cls._trace_pixels(xs, ys, level, width, height)
        mask = np.zeros((height + 1, width + 1), dtype=bool)
        mask[rows, columns] = True
        mask[rows + 1, columns + 1] = True  # second pixel, one down and right
        return mask

    def _make_view(self):
        """Snapshot what the traces show: the window, the samples in it (plus
        the one before, which sets the level at the left edge) and their x."""
        left, right = self._plot_x()
        start, end = self.window()
        scale = max(1, right - left) / max(1, end - start)
        cycles = [point[0] for point in self.history]
        first_in = bisect_left(cycles, start)
        last_in = bisect_right(cycles, end)
        exact_x = left + (np.array(cycles[first_in:last_in], dtype=float) - start) * scale
        before = self.history[first_in - 1] if first_in else None
        return SimpleNamespace(
            left=left, right=right, start=start, end=end, scale=scale,
            cycles=cycles[max(0, first_in - 1):last_in],
            points=list(islice(self.history, max(0, first_in - 1), last_in)),
            before=before is not None, exact_x=exact_x, xs=np.rint(exact_x).astype(np.int64),
            before_x=left + (before[0] - start) * scale if before is not None else None,
            latest=self.history[-1][1], columns={})

    def _view_series(self, view, name):
        """One row's values in the view: floats for buses up to 53 bits (exact),
        Python integers for wider ones. The first is the earlier point if any."""
        series = view.columns.get(name)
        if series is None:
            column = self.column[name]
            values = (values[column] for _, values in view.points)
            if self.widths[name] <= 53:
                series = np.fromiter(values, dtype=float, count=len(view.points))
            else:
                series = list(values)
            view.columns[name] = series
        return series

    def _paint_row(self, row, view, lit):
        """One row (label, grid and trace) as a pixmap the paints reuse."""
        name = self.traces[row]
        top, pitch = self.tops[row], self.tops[row + 1] - self.tops[row]
        band = pitch - ROW_GAP
        left, right = view.left, view.right
        ratio = self.devicePixelRatioF()
        pixmap = QPixmap(ceil(self.width() * ratio), ceil(pitch * ratio))
        pixmap.setDevicePixelRatio(ratio)
        pixmap.fill(QColor(WAVE_BACKGROUND))
        painter = QPainter(pixmap)
        painter.setFont(self.font())
        painter.translate(0, -top)  # draw in widget coordinates
        width = self.widths[name]
        color = QColor(TRACE_COLORS[row % len(TRACE_COLORS)])
        value = view.latest[self.column[name]]
        series = self._view_series(view, name)
        raw = series[1:] if view.before else series
        earlier = view.points[0][1][self.column[name]] if view.before else None
        normal = painter.font()
        small = QFont(normal)
        small.setPointSizeF(max(6.0, normal.pointSizeF() * .85))
        painter.setPen(QColor("#f2f2f2"))
        if width == 1:
            label = painter.fontMetrics().elidedText(
                f"{name}  {display_value(value, width)}", Qt.TextElideMode.ElideRight, left - 12)
            painter.drawText(QRectF(6, top, left - 12, band), Qt.AlignmentFlag.AlignVCenter, label)
            base, height, low, span = top + band, band - 4, 0, 1
        else:
            if width <= 53:
                low, high = int(series.min()), int(series.max())  # floats hold these exactly
            else:
                low, high = min(series), max(series)
            metrics = painter.fontMetrics()
            painter.drawText(QRectF(6, top + 2, left - 12, 18), Qt.AlignmentFlag.AlignVCenter,
                             metrics.elidedText(name, Qt.TextElideMode.ElideRight, left - 12))
            painter.setPen(color)
            painter.drawText(QRectF(6, top + 20, left - 12, 18), Qt.AlignmentFlag.AlignVCenter,
                             metrics.elidedText(bus_value(value), Qt.TextElideMode.ElideRight, left - 12))
            painter.setFont(small)
            painter.setPen(QColor("#8c8c8c"))
            painter.drawText(QRectF(6, top + 40, left - 12, 16), Qt.AlignmentFlag.AlignVCenter,
                             painter.fontMetrics().elidedText(
                                 f"view {low:,} – {high:,}", Qt.TextElideMode.ElideRight, left - 12))
            inner = band - 8
            if high == low:
                base, height, span = top + band / 2, 0, 1
            else:
                base, height, span = top + 4 + inner, inner, high - low
            painter.setPen(QColor("#2a2a2a"))
            for level in (top + 4, top + 4 + inner / 2, top + 4 + inner):
                painter.drawLine(QPointF(left, level), QPointF(right, level))
        painter.setPen(QColor("#6f9cc0" if lit else "#393939"))
        painter.drawLine(QPointF(0 if lit else left, top + band), QPointF(right, top + band))
        # Floats hold buses up to 53 bits exactly. Wider ones subtract as
        # Python integers first, so a view spanning only a few counts of a
        # 64+ bit bus still lands on the right rows.
        if width <= 53:
            fractions = (raw - low) / span
        else:
            fractions = np.array([(v - low) / span for v in raw], dtype=float)
        if width > 1 and not self.steps:
            exact_y = base - height * fractions
            if earlier is not None:
                exact_y = np.r_[base - height * (earlier - low) / span, exact_y]
            line = self._smooth_line(np.r_[view.before_x, view.exact_x] if earlier is not None
                                     else view.exact_x, exact_y, right)
            painter.setClipRect(QRectF(left, top, right - left + 1, band + 2))
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            # Two 1 px antialiased passes, 0.8 px apart: a smooth ~1.8 px
            # line on Qt's fast path (a wider pen goes through the slow
            # stroker on busy, self-overlapping traces).
            painter.setPen(QPen(color, 1))
            painter.drawPolyline(line)
            line.translate(0, .8)
            painter.drawPolyline(line)
        else:
            # Step traces are horizontal and vertical runs on whole pixels, so
            # they are rasterized directly: stroking a 4096-point polyline cost
            # ~10 ms per row and stalled Run. Rows are relative to this row's
            # top, columns to the plot's left edge.
            ys = np.clip(np.rint(base - height * fractions).astype(np.int64) - top, 0, band)
            level = (min(band, max(0, round(base - height * (earlier - low) / span) - top))
                     if earlier is not None else None)
            rows, columns = self._trace_pixels(view.xs - left, ys, level, right - left + 1, band + 1)
            pixels = np.zeros((band + 2, right - left + 2), dtype=np.uint32)
            pixels[rows, columns] = color.rgba()
            pixels[rows + 1, columns + 1] = color.rgba()  # 2 px: one down and right
            image = QImage(pixels.data, pixels.shape[1], pixels.shape[0], pixels.shape[1] * 4,
                           QImage.Format.Format_ARGB32_Premultiplied)
            painter.drawImage(QPointF(left, top), image)
        painter.end()
        return pixmap

    def paintEvent(self, event):
        painter = QPainter(self)
        dirty = event.rect()
        painter.fillRect(dirty, QColor(WAVE_BACKGROUND))
        painter.setPen(QColor("#f2f2f2"))
        if not self.history:
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "No digital signal data")
            return
        key = (self._shown, self.span, self.back, self.width(), self.steps, self._layout,
               self.devicePixelRatioF())
        if key != self._view_key:
            self._view_key, self._view, self._rows = key, self._make_view(), {}
        view = self._view
        # A CPU probe can have hundreds of rows. Paint only rows in the
        # exposed region of the scroll area, including partial rows.
        first_row = max(0, bisect_right(self.tops, dirty.top()) - 1)
        last_row = min(len(self.traces), bisect_left(self.tops, dirty.bottom()))
        for row in range(first_row, last_row):
            lit = row == self._grip_row
            cached = self._rows.get(row)
            if cached is None or cached[0] != lit:
                cached = self._rows[row] = (lit, self._paint_row(row, view, lit))
            painter.drawPixmap(QPointF(0, self.tops[row]), cached[1])
        if len(self._rows) > 2 * max(1, last_row - first_row) + 16:
            # Keep the rows around what is on screen; scrolled-away rows redraw.
            keep = range(max(0, 2 * first_row - last_row), 2 * last_row - first_row)
            self._rows = {row: cached for row, cached in self._rows.items() if row in keep}
        hovered = None
        if self.hover_x is not None:
            hovered = view.start + (self.hover_x - view.left) / view.scale
            self._paint_hover(painter, view, hovered, first_row, last_row)
        bottom = self.tops[-1] + 20
        if dirty.bottom() < bottom - 16:
            return
        axis = "Cycle" if self.clocked else "Event"
        painter.setPen(QColor("#bbbbbb"))
        painter.drawText(QPointF(view.left, bottom), f"{axis} {round(view.start):,}")
        painter.drawText(QRectF(view.left, bottom - 16, view.right - view.left, 20),
                         Qt.AlignmentFlag.AlignRight, f"{axis} {round(view.end):,}")
        if hovered is not None:
            painter.setPen(QColor("#f2f2f2"))
            painter.drawText(QRectF(view.left, bottom - 16, view.right - view.left, 20),
                             Qt.AlignmentFlag.AlignHCenter, f"{axis} {round(hovered):,}")

    def _paint_hover(self, painter, view, hovered, first_row, last_row):
        """The dashed cursor and each row's value at it, over the cached rows."""
        values = view.points[max(0, bisect_right(view.cycles, hovered) - 1)][1]
        small = QFont(self.font())
        small.setPointSizeF(max(6.0, small.pointSizeF() * .85))
        painter.setFont(small)
        metrics = painter.fontMetrics()
        for row in range(first_row, last_row):
            name = self.traces[row]
            width = self.widths[name]
            top, band = self.tops[row], self.tops[row + 1] - self.tops[row] - ROW_GAP
            tag = values[self.column[name]]
            tag = display_value(tag, width) if width == 1 else bus_value(tag)
            box = metrics.boundingRect(tag).adjusted(-4, -2, 4, 2)
            x = (self.hover_x + 6 if self.hover_x + 10 + box.width() < view.right
                 else self.hover_x - 6 - box.width())
            box.moveTo(round(x), round(top + band / 2 - box.height() / 2))
            painter.fillRect(box, QColor(25, 25, 25, 220))
            painter.setPen(QColor(TRACE_COLORS[row % len(TRACE_COLORS)]))
            painter.drawText(box, Qt.AlignmentFlag.AlignCenter, tag)
        painter.setFont(self.font())
        painter.setPen(QPen(QColor("#9a9a9a"), 1, Qt.PenStyle.DashLine))
        painter.drawLine(QPointF(self.hover_x, ROWS_TOP), QPointF(self.hover_x, self.tops[-1]))

# Keep the software clock and trace buffers separate from the board programming workflow.
# Inputs and observed outputs refer to the same simulator instance used by live diagrams.
class DigitalSimulator(QWidget):
    """Software simulation only; never opens a programmer or reads physical pins."""

    values_changed = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.source = ""
        self._design = None
        self.simulation = None
        self.layout_records = {}
        self._skip_layout_capture = False
        self.input_buttons, self.output_labels = {}, {}
        self.user_profile = False
        self.speed = 1.0
        self._last_tick = None
        self._work_ended = None  # perf_counter() when the last Run burst finished
        self._wave_painted = float("-inf")  # when the waveform last asked to repaint
        self._gc_frozen = False  # Run moved existing objects out of the collector's way
        self._frame, self._frame_end = 0, 0.0  # the Run frame whose slices are running
        self._target_cycle = 0.0
        self.timer = QTimer(self)
        # A coarse timer on Windows lands on the 15.6 ms system tick, turning
        # 33 ms into ~47 ms (21 frames/s) and making idle time look like UI
        # work to the frame budget in advance(). Precise keeps ~30 frames/s.
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.setInterval(round(FRAME_SECONDS * 1000))
        self.timer.timeout.connect(self.advance)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        toolbar = QHBoxLayout()
        self.profile = QComboBox()
        self.profile.addItem("OOC logic", "ooc")
        self.profile.addItem("DE10-Lite", "de10-lite")
        self.profile.currentIndexChanged.connect(self._profile_changed)
        toolbar.addWidget(self.profile)
        self.run_button = button("Run", self.toggle, toolbar)
        self.step_button = button("Step", self.step, toolbar)
        self.reset_button = button("Reset", self.reset, toolbar)
        self.speed_button = QPushButton("Speed: 100%")
        speed_menu = QMenu(self.speed_button)
        self.speed_actions = QActionGroup(speed_menu)
        for percent in (25, 50, 75, 100):
            action = speed_menu.addAction(f"{percent}%")
            action.setCheckable(True)
            action.setData(percent)
            action.setChecked(percent == 100)
            self.speed_actions.addAction(action)
        self.speed_actions.triggered.connect(lambda action: self.set_speed(action.data()))
        self.speed_button.setMenu(speed_menu)
        toolbar.addWidget(self.speed_button)
        self.pace_label = QLabel()
        self.pace_label.hide()
        toolbar.addWidget(self.pace_label)
        layout.addLayout(toolbar)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.hide()
        layout.addWidget(self.status)
        # Inputs: one area across the full width that wraps equal-width buttons
        # into rows and columns, shown or hidden with the Inputs toggle.
        self.input_group = QGroupBox()
        self.input_grid = FlowLayout(self.input_group)
        self.input_grid.setContentsMargins(6, 6, 6, 6)
        self.input_scroll = WrappingScroll(self.input_group)
        self.input_toggle = self._port_toggle("Inputs", toolbar)
        self.input_toggle.setToolTip("Show or hide the input buttons")
        # Outputs: a drop-down list of every output value, live while it is open.
        self.output_group = QWidget()
        self.output_grid = QGridLayout(self.output_group)
        self.output_grid.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.output_popup = OutputsPopup(self.output_group, self)
        self.output_scroll = self.output_popup.scroll
        self.output_toggle = QToolButton()
        self.output_toggle.setText("Outputs")
        self.output_toggle.setCheckable(True)
        self.output_toggle.setArrowType(Qt.ArrowType.DownArrow)
        self.output_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.output_toggle.setToolTip("List every output value in a drop-down (it keeps updating while open)")
        self.output_toggle.toggled.connect(self._update_port_panels)
        self.output_popup.closed.connect(lambda: self.output_toggle.setChecked(False))
        self.output_popup.filter.textChanged.connect(self._filter_outputs)
        toolbar.addWidget(self.output_toggle)
        toolbar.addStretch()
        layout.addWidget(self.input_scroll)
        self.hex_display = SevenSegmentDisplay()
        self.hex_display.segment_probed.connect(self.select_signal)
        layout.addWidget(self.hex_display)
        # Waveforms open beside the schematic, like the oscilloscope does.
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.port_view = LogicSceneView()
        self.port_view.input_toggled.connect(self.toggle_input)
        self.port_view.signal_probed.connect(self.select_signal)
        self.port_view.setToolTip(
            "Click a chip block to open it. Click a top-level input to toggle it or another signal to probe it. "
            "Drag to arrange, use Ctrl+Z to undo, and scroll the wheel to zoom."
        )
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Signal", "Bits", "Value"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().hide()
        self.tabs = QTabWidget()
        self.tabs.addTab(self.port_view, "Schematic")
        self.tabs.addTab(self.table, "Signals")
        # Like the Oscilloscope button: the waveform panel opens on demand, so the
        # schematic keeps the full height (and nothing repaints) while it is closed.
        self.wave_toggle = QToolButton()
        self.wave_toggle.setObjectName("scopeToggle")
        self.wave_toggle.setText("Waveforms")
        self.wave_toggle.setCheckable(True)
        self.wave_toggle.setToolTip("Show or hide the waveform panel beside the schematic. "
                                    "Probing a signal in the schematic opens it.")
        self.wave_toggle.toggled.connect(self._show_waveforms)
        self.tabs.setCornerWidget(self.wave_toggle, Qt.Corner.TopRightCorner)
        self.splitter.addWidget(self.tabs)
        self.wave_panel = QFrame()
        self.wave_panel.setObjectName("wavePanel")
        self.wave_panel.setStyleSheet(WAVE_SHEET + "QFrame#wavePanel { border-left: 1px solid #555; }")
        wave_layout = QVBoxLayout(self.wave_panel)
        wave_layout.setContentsMargins(6, 4, 4, 0)
        wave_layout.setSpacing(4)
        # Two short rows keep the side panel narrow: the probe list, then the
        # view controls with the cycle range (which may clip, never widen it).
        probes = QHBoxLayout()
        probes.setSpacing(6)
        probes.addWidget(QLabel("Probe"))
        self.probe = ProbeBox()
        self.probe.setMinimumContentsLength(12)
        self.probe.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.probe.setToolTip("Click a signal to trace it, followed by the signals it depends on.\n"
                              "Ctrl+click signals (here or in the schematic) to show only those.")
        self.probe.selection_changed.connect(lambda: self._configure_traces(keep_history=True))
        self.probe.popup_closed.connect(lambda: self.waveform.trim())
        probes.addWidget(self.probe, 1)
        controls = QHBoxLayout()
        controls.setSpacing(6)
        self.all_ports = QToolButton()
        self.all_ports.setText("All ports")
        self.all_ports.setCheckable(True)
        self.all_ports.setToolTip("Add all input/output ports to the selected signal and its dependencies")
        self.all_ports.toggled.connect(lambda: self._configure_traces(keep_history=True))
        controls.addWidget(self.all_ports)
        self.fit_button = QToolButton()
        self.fit_button.setText("Fit")
        self.fit_button.setToolTip("Show the whole recorded history (or double-click the traces)")
        controls.addWidget(self.fit_button)
        self.steps_button = QToolButton()
        self.steps_button.setText("Steps")
        self.steps_button.setCheckable(True)
        self.steps_button.setToolTip("Draw buses as their exact held steps instead of a smooth line "
                                     "through the values (one-bit signals always show crisp edges)")
        controls.addWidget(self.steps_button)
        self.history_label = QLabel(f"{HISTORY_POINTS:,} points · plateaus compressed")
        self.history_label.setObjectName("waveRange")
        self.history_label.setToolTip(
            "Run keeps a bounded, sampled history. Fast buses may change between samples; "
            "use Step to inspect consecutive cycles. Simulation state is not decimated.")
        self.history_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        controls.addWidget(self.history_label, 1)
        wave_layout.addLayout(probes)
        wave_layout.addLayout(controls)
        self.trace_note = QLabel()
        self.trace_note.setObjectName("waveRange")
        self.trace_note.setWordWrap(True)
        self.trace_note.setToolTip(
            "A probe traces the signal and the signals it depends on, nearest first. Big chips can reach "
            f"thousands; past {MAX_TRACED_ROWS:,} rows the rest are left out so Run and the waveform stay quick.")
        self.trace_note.hide()
        wave_layout.addWidget(self.trace_note)
        self.waveform = DigitalWaveform()
        self.waveform.view_changed.connect(self._update_history_label)
        self.fit_button.clicked.connect(self.waveform.fit)
        self.steps_button.toggled.connect(self._set_steps)
        self.wave_scroll = QScrollArea()
        self.wave_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.wave_scroll.setWidgetResizable(True)
        self.wave_scroll.setWidget(self.waveform)
        wave_layout.addWidget(self.wave_scroll)
        self.splitter.addWidget(self.wave_panel)
        self.splitter.setChildrenCollapsible(False)
        self._split_sized = False
        layout.addWidget(self.splitter, 1)
        self._clear()
        self.wave_toggle.setChecked(True)  # waveforms start open beside the schematic

    def _port_toggle(self, title, toolbar):
        toggle = QToolButton()
        toggle.setText(title)
        toggle.setCheckable(True)
        toggle.setChecked(True)
        toggle.setArrowType(Qt.ArrowType.DownArrow)
        toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        def expand(shown):
            toggle.setArrowType(Qt.ArrowType.DownArrow if shown else Qt.ArrowType.RightArrow)
            self._update_port_panels()
        toggle.toggled.connect(expand)
        toolbar.addWidget(toggle)
        return toggle

    def _update_port_panels(self, *_):
        self.input_toggle.setEnabled(bool(self.input_buttons))
        self.output_toggle.setEnabled(bool(self.output_labels))
        show_inputs = bool(self.input_buttons) and self.input_toggle.isChecked()
        show_outputs = bool(self.output_labels) and self.output_toggle.isChecked()
        self.input_group.setVisible(show_inputs)
        self.input_scroll.setVisible(show_inputs)
        if show_inputs:
            self.input_scroll.fit()
        self.output_group.setVisible(show_outputs)
        if show_outputs and not self.output_popup.isVisible() and self.isVisible():
            self.output_popup.open_below(self.output_toggle)
        elif not show_outputs and self.output_popup.isVisible():
            self.output_popup.hide()

    def _set_steps(self, steps):
        self.waveform.steps = steps
        self.waveform.update()

    def _filter_outputs(self, text=""):
        """Re-flow the outputs grid with only the names containing the filter text."""
        needle = text.strip().casefold()
        while self.output_grid.count():
            self.output_grid.takeAt(0)
        shown = [label for name, label in self.output_labels.items() if needle in name.casefold()]
        for label in self.output_labels.values():
            label.setVisible(False)
        for index, label in enumerate(shown):
            self.output_grid.addWidget(label, index // OUTPUT_COLUMNS, index % OUTPUT_COLUMNS)
            label.setVisible(True)

    def _size_waveforms(self):
        total = sum(self.splitter.sizes()) or self.splitter.width()
        side = max(360, round(total * .42))
        self.splitter.setSizes([max(240, total - side), side])

    def showEvent(self, event):
        super().showEvent(event)
        # Before the first show the splitter has no real width to divide.
        if not self._split_sized and self.wave_panel.isVisible():
            self._split_sized = True
            self._size_waveforms()

    def _show_waveforms(self, opened):
        self.wave_panel.setVisible(opened)
        if opened:
            sizes = self.splitter.sizes()
            if self.isVisible() and len(sizes) == 2 and sizes[1] < 260:
                self._size_waveforms()
            self._wave_painted = float("-inf")
            self.waveform.refresh()

    def hideEvent(self, event):
        # Leaving the Logic simulation tab closes the outputs drop-down with it.
        self.output_toggle.setChecked(False)
        super().hideEvent(event)

    def toggle_input(self, name):
        if self.simulation is not None and name in self.simulation.inputs:
            if self.simulation.signals[name] == 1:
                self.set_input(name, 1 - self.simulation.values[name])
            else:
                self.edit_input(name)

    def edit_input(self, name):
        sim = self.simulation
        if sim is None or name not in sim.inputs:
            return
        width = sim.signals[name]
        text, accepted = QInputDialog.getText(
            self, f"Input {name}", f"Unsigned {width}-bit value (decimal, 0x hex, or 0b binary):",
            text=str(sim.values[name]))
        if not accepted or self.simulation is not sim:
            return
        try:
            text = text.strip()
            if len(text) > 4098:
                raise ValueError
            base = 16 if text.lower().startswith("0x") else 2 if text.lower().startswith("0b") else 10
            value = int(text, base)
            if not 0 <= value < (1 << width):
                raise ValueError
        except ValueError:
            QMessageBox.warning(self, "Input value", f"Enter an unsigned value that fits in {width} bits.")
            return
        self.set_input(name, value)

    def select_signal(self, name):
        """Probe a signal; with Ctrl held, add it to (or drop it from) the picked rows."""
        if self.probe.findText(name) < 0:
            return
        if QGuiApplication.keyboardModifiers() & Qt.KeyboardModifier.ControlModifier:
            self.probe.toggle_pick(name)
        else:
            self.probe.probe_one(name)
        self.wave_toggle.setChecked(True)

    def _profile_changed(self, *_):
        self.user_profile = True
        self.set_source(self.source, design=self._design)

    def logic_placements(self):
        if self.simulation is not None and not self._skip_layout_capture:
            self.layout_records[self.simulation.profile] = self.port_view.placement()
        return deepcopy(self.layout_records)

    def load_logic_placements(self, records):
        """Install one file's saved layouts before compiling its new source."""
        self.layout_records = deepcopy(records) if isinstance(records, dict) else {}
        self._skip_layout_capture = True

    def _clear(self):
        if not self._skip_layout_capture:
            self.logic_placements()
        self._skip_layout_capture = False
        self.shutdown()
        self.simulation = None
        while self.input_grid.count():
            item = self.input_grid.takeAt(0)
            item.widget().hide()
            item.widget().deleteLater()
        while self.output_grid.count():
            self.output_grid.takeAt(0)
        for label in self.output_labels.values():  # includes ones the filter hid
            label.hide()
            label.deleteLater()
        self.input_buttons.clear()
        self.output_labels.clear()
        with QSignalBlocker(self.output_popup.filter):
            self.output_popup.filter.clear()
        self.output_toggle.setText("Outputs")
        self._displayed_values = {}
        self._update_port_panels()
        with QSignalBlocker(self.probe):
            self.probe.clear()
        self.table.setRowCount(0)
        self.port_view.configure(None)
        self.hex_display.configure(None)
        self.waveform.configure((), {})
        self.history_label.setText(f"{HISTORY_POINTS:,} points · plateaus compressed")
        for control in (self.run_button, self.step_button, self.reset_button, self.probe, self.all_ports, self.speed_button):
            control.setEnabled(False)
        self._target_cycle = 0.0
        self.status.clear()
        self.status.hide()
        self.values_changed.emit({})

    def _show_error(self, error):
        self.status.setText(str(error))
        self.status.show()

    def selected_profile(self):
        return self.profile.currentData() if self.user_profile else "auto"

    def set_source(self, source, *, design=None):
        self.source = source
        self._design = design
        self._clear()
        if not source.strip():
            return
        try:
            sim = DigitalSimulation(source, profile=self.selected_profile(), design=design)
        except (CircuitError, ValueError) as error:
            self._show_error(error)
            return
        self._show_simulation(sim)

    def set_prepared_source(self, source, simulation, error, *, design=None):
        self.source = source
        self._design = design
        self._clear()
        if error is not None:
            self._show_error(error)
        elif simulation is not None:
            self._show_simulation(simulation)

    def _show_simulation(self, sim):
        self.simulation = sim
        with QSignalBlocker(self.profile):
            self.profile.setCurrentIndex(self.profile.findData(sim.profile))
        self.hex_display.configure(sim)
        for index, name in enumerate(sim.inputs):
            control = QPushButton(name)
            scalar = sim.signals[name] == 1
            control.setCheckable(scalar)
            control.setToolTip(f"Toggle {name} between 0 and 1" if scalar else
                               f"Set {name}: unsigned {sim.signals[name]}-bit bus")
            control.setStyleSheet(f"QPushButton:checked {{ background: #235e43; color: {HIGH}; }}")
            control.clicked.connect(lambda checked=False, pin=name: self.toggle_input(pin))
            self.input_buttons[name] = control
            self.input_grid.addWidget(control)
        # Equal widths line the wrapped buttons up in columns. Size for the
        # longest name and a multi-digit value, so values never resize them.
        if self.input_buttons:
            metrics = next(iter(self.input_buttons.values())).fontMetrics()
            width = max(metrics.horizontalAdvance(f"{name}  0x{(1 << sim.signals[name]) - 1:X}"[:28])
                        for name in self.input_buttons) + 34
            for control in self.input_buttons.values():
                control.setFixedWidth(min(260, max(90, width)))
        for index, name in enumerate(name for name in sim.outputs if name not in self.hex_display.pins):
            label = QLabel()
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setTextFormat(Qt.TextFormat.PlainText)
            width = sim.signals[name]
            if width != 1:
                label.setStyleSheet("color: #cccccc; font-weight: 600; padding: 5px;")
            # Reserve room for the widest value, so columns stay put while values
            # change during Run instead of re-flowing the grid on every update.
            widest = (f"● {name}  1" if width == 1 else
                      f"{name}[{width}]  0x{(1 << min(width, 64)) - 1:X} ({(1 << min(width, 64)) - 1})")
            label.setMinimumWidth(min(420, label.fontMetrics().horizontalAdvance(widest) + 24))
            self.output_labels[name] = label
            self.output_grid.addWidget(label, index // OUTPUT_COLUMNS, index % OUTPUT_COLUMNS)
        self.output_toggle.setText(f"Outputs ({len(self.output_labels)})" if self.output_labels else "Outputs")
        self._update_port_panels()
        self.port_view.configure(sim)
        self.port_view.restore_placement(self.layout_records.get(sim.profile, {}))
        self.table.setRowCount(len(sim.signals))
        with QSignalBlocker(self.probe):
            for row, (name, width) in enumerate(sim.signals.items()):
                self.table.setItem(row, 0, QTableWidgetItem(name))
                self.table.setItem(row, 1, QTableWidgetItem(str(width)))
                self.table.setItem(row, 2, QTableWidgetItem())
        # Picks that still exist survive an edit of the design.
        self.probe.set_names([name for name in sim.signals if name not in sim.clocks],
                             sim.outputs[0] if sim.outputs else None)
        clocked = bool(sim.clocks)
        timed = clocked and sim.frequency is not None
        self.run_button.setEnabled(timed)
        self.run_button.setToolTip("Run at the selected fraction of the declared clock rate" if timed else
                                   "Clockless logic updates immediately when inputs change" if not clocked else
                                   "Declare a clock frequency, e.g. clock(clk, 50MHz), to run in real time")
        self.speed_button.setEnabled(timed)
        self._speed_tooltip()
        self.step_button.setEnabled(clocked)
        self.step_button.setToolTip("Advance one clock edge" if clocked else
                                    "Clockless logic has no clock edges to step")
        self.reset_button.setEnabled(True)
        self.probe.setEnabled(True)
        self.all_ports.setEnabled(True)
        self._configure_traces()

    def _configure_traces(self, *_, keep_history=False):
        if self.simulation is None:
            return
        sim = self.simulation
        picked = [name for name in self.probe.picked if name in sim.signals]
        # Picked signals show alone; a probe brings the signals it depends on.
        pending = deque(() if picked else (self.probe.currentText(),))
        traces, visited = picked, set(sim.clocks) | set(picked)
        reached = 0  # the probe and everything it depends on, nearest first
        while pending:
            name = pending.popleft()
            if name in visited or name not in sim.signals:
                continue
            visited.add(name)
            reached += 1
            if len(traces) < MAX_TRACED_ROWS:
                traces.append(name)
            pending.extend(sim.dependencies.get(name, ()))
        capped = reached > MAX_TRACED_ROWS
        self.trace_note.setVisible(capped)
        if capped:
            self.trace_note.setText(
                f"Showing the nearest {MAX_TRACED_ROWS:,} of {reached:,} signals · "
                "Ctrl+click in Probe to pick others")
        visited = set(traces) | set(sim.clocks)
        if self.all_ports.isChecked():
            traces.extend(name for name in (*sim.inputs, *sim.outputs) if name not in visited)
        self.waveform.configure(traces, sim.signals, clocked=bool(sim.clocks), keep_history=keep_history)
        if not self.probe.popup_open():
            self.waveform.trim()  # while the list is open, more picks may follow
        self.wave_scroll.verticalScrollBar().setValue(0)
        self._refresh(sample=True)

    def _update_waveform(self):
        now = perf_counter()
        if self.timer.isActive() and now - self._wave_painted < WAVE_FRAME_SECONDS:
            return
        self._wave_painted = now
        self.waveform.refresh()

    def _update_history_label(self):
        wave = self.waveform
        if self.simulation is None or not wave.history:
            return
        axis = "Cycles" if self.simulation.clocks else "Events"
        start, end = wave.window()
        state = "zoomed · double-click to fit" if wave.zoomed else "sampled"
        self.history_label.setText(f"{axis} {round(start):,}–{round(end):,} · {state}")

    def _refresh(self, *, sample=False):
        sim = self.simulation
        if sim is None:
            return
        if sample:
            self.waveform.sample(sim.cycles, sim.values)
        self._update_waveform()
        self._update_history_label()
        for name, control in self.input_buttons.items():
            value = sim.values[name]
            if self._displayed_values.get(name) == value:
                continue
            with QSignalBlocker(control):
                control.setChecked(bool(value))
            width = sim.signals[name]
            control.setText(f"{name}  {display_value(value, width)}")
        for name, label in self.output_labels.items():
            value, width = sim.values[name], sim.signals[name]
            if self._displayed_values.get(name) == value:
                continue
            label.setText(f"● {name}  {value}" if width == 1 else f"{name}[{width}]  0x{value:X} ({value})")
            if width == 1:
                label.setStyleSheet(f"color: {HIGH if value else LOW}; font-weight: 600; padding: 5px;")
        for row, (name, width) in enumerate(sim.signals.items()):
            value = sim.values[name]
            if self._displayed_values.get(name) != value:
                self.table.item(row, 2).setText(display_value(value, width))
        self.port_view.set_values(sim.values)
        self.hex_display.set_values(sim.values)
        self._displayed_values = sim.values
        self.values_changed.emit(dict(sim.values))

    def _failure(self, error):
        self._clear()
        self._show_error(error)

    def set_input(self, name, value):
        if self.simulation is None:
            return
        # Catch up on due old-input work for one short slice at most, so the
        # click lands at once. If the design is behind, it applies at the
        # displayed simulation cycle.
        if self.timer.isActive():
            self._run_slice(self._frame, deadline=perf_counter() + SLICE_SECONDS, once=True)
            if self.simulation is None:
                return
        try:
            self.simulation.set_input(name, value)
            self._refresh(sample=True)
        except (CircuitError, ValueError) as error:
            self._failure(error)

    def step(self):
        self.shutdown()
        if self.simulation is None:
            return
        try:
            self.simulation.step()
            self._target_cycle = self.simulation.cycles
            self._refresh(sample=True)
        except (CircuitError, ValueError) as error:
            self._failure(error)

    def toggle(self):
        if self.timer.isActive():
            self.advance()
            self.shutdown()
        elif self.simulation is not None and self.simulation.clocks and self.simulation.frequency:
            self._last_tick = perf_counter()
            # Keep a partial clock period, but never charge paused wall time.
            self._target_cycle = self.simulation.cycles + self._target_cycle % 1
            # A full garbage collection walks every live object (the compiled
            # design, the window's widgets) and froze Run for ~150 ms. While
            # running, set the existing objects aside so collections only scan
            # what the run creates; shutdown() hands them back to the collector.
            if not self._gc_frozen:
                gc.freeze()
                self._gc_frozen = True
            self.timer.start()
            self.run_button.setText("Pause")
        self._refresh()

    def _accrue_time(self, now):
        if self._last_tick is not None:
            self._target_cycle += max(0.0, now - self._last_tick) * self.simulation.frequency * self.speed
        self._last_tick = now

    def _speed_tooltip(self):
        rate = self.simulation.frequency if self.simulation else None
        self.speed_button.setToolTip(
            f"Target: {rate * self.speed:,.0f} cycles/s ({self.speed:.0%} of {rate:,.0f} Hz). "
            "If this computer cannot keep up, Behind target appears; simulated cycles are never discarded."
            if rate else "Requires a declared clock frequency")

    def set_speed(self, percent):
        if percent not in (25, 50, 75, 100):
            raise ValueError("Speed must be 25, 50, 75 or 100 percent")
        if self.timer.isActive():
            self._accrue_time(perf_counter())
        self.speed = percent / 100
        self.speed_button.setText(f"Speed: {percent}%")
        for action in self.speed_actions.actions():
            action.setChecked(action.data() == percent)
        self._speed_tooltip()

    def advance(self):
        """One Run frame: up to the frame's simulation budget, in short slices."""
        if self.simulation is None or not self.timer.isActive():
            return
        now = perf_counter()
        budget = RUN_WORK_SECONDS
        if self._work_ended is not None:
            budget = min(budget, max(MIN_RUN_WORK_SECONDS, FRAME_SECONDS - (now - self._work_ended)))
        self._frame += 1  # any slices left from an earlier frame stop
        self._frame_end = now + budget
        self._run_slice(self._frame, deadline=min(self._frame_end, now + SLICE_SECONDS))

    def _run_slice(self, frame, *, deadline, once=False):
        if self.simulation is None or not self.timer.isActive() or frame != self._frame:
            return
        now = perf_counter()
        self._accrue_time(now)
        sim = self.simulation
        due = max(0, int(self._target_cycle + 1e-7) - sim.cycles)
        try:
            if due:
                sim.advance(due, traces=self.waveform.traces, sample=self.waveform.sample,
                            sample_every=max(1, ceil(due / 128)), deadline=deadline)
            overdue = max(0, int(self._target_cycle + 1e-7) - sim.cycles)
            self._show_pace(overdue / (sim.frequency * self.speed))
            if not once and overdue and perf_counter() < self._frame_end:
                # Let pending clicks, hovers and repaints run, then continue.
                QTimer.singleShot(0, self, lambda: self._run_slice(
                    frame, deadline=min(self._frame_end, perf_counter() + SLICE_SECONDS)))
                return
            self._work_ended = perf_counter()
            self._refresh()
        except (CircuitError, ValueError) as error:
            self._failure(error)

    def _show_pace(self, lag):
        if lag > .1:
            self.pace_label.setText("Behind target")
            self.pace_label.setToolTip(
                f"Simulation is {lag:.2f} s behind the selected pace. "
                "This circuit exceeds the current software throughput. Input clicks apply at the displayed "
                "simulation cycle; use Pause and Step for precise input timing.")
            self.pace_label.show()
        elif lag < .02:
            self.pace_label.hide()

    def reset(self):
        self.shutdown()
        if self.simulation is None:
            return
        try:
            self.simulation.reset()
            self._target_cycle = 0.0
            self._configure_traces()
        except (CircuitError, ValueError) as error:
            self._failure(error)

    def shutdown(self):
        self.timer.stop()
        self._last_tick = None
        self._work_ended = None
        if self._gc_frozen:
            gc.unfreeze()
            self._gc_frozen = False
        self.pace_label.hide()
        self.run_button.setText("Run")

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)
