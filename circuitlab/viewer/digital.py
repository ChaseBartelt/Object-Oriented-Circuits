"""Interactive ideal digital signals, cycle stepping and bounded waveforms."""
# Qt controls drive the existing ideal digital simulator and display its actual cycle positions.
# Wall-clock pacing, pause/resume accounting, and bounded trace history are UI concerns;
# they must not alter edge semantics or report simulated cycles that have not been processed.

from bisect import bisect_left, bisect_right
from collections import deque
from copy import deepcopy
import gc
from itertools import accumulate, islice
from math import ceil
from time import perf_counter

import numpy as np

from PySide6.QtCore import QPointF, QRectF, QSignalBlocker, QTimer, Qt, Signal
from PySide6.QtGui import QActionGroup, QColor, QImage, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QFrame, QGridLayout, QGroupBox, QHBoxLayout,
    QHeaderView, QInputDialog, QLabel, QMenu, QMessageBox, QPushButton, QScrollArea, QSplitter, QTableWidget,
    QTableWidgetItem, QTabWidget, QToolButton, QVBoxLayout, QWidget,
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
# The waveform is the costliest repaint; while running it redraws at most this
# often. Labels and the schematic still update every tick, and pausing,
# stepping or clicking always draws the current state at once.
WAVE_FRAME_SECONDS = 1 / 15
HISTORY_POINTS = 4096
BIT_PITCH, BUS_PITCH = 38, 96  # vertical space for a one-bit row and a multi-bit bus row
ROWS_TOP, AXIS_SPACE = 16, 40
MIN_SPAN = 8  # zooming in stops at eight cycles across the plot


def display_value(value, width):
    return str(value) if width == 1 else f"0x{value:X}"


def bus_value(value):
    return f"0x{value:X} ({value:,})"


# Retain cycle coordinates and transition boundaries so skipped rendering samples do not
# turn a real pulse or plateau into an invented diagonal waveform.
class DigitalWaveform(QWidget):
    """One step trace per port/probe, using actual simulated cycle positions.

    Multi-bit buses get taller rows scaled to the values in view. The wheel over
    the traces zooms the time axis around the pointer, dragging pans, a double
    click fits the whole history, and hovering reads every row at that cycle.
    """

    view_changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.history = deque(maxlen=HISTORY_POINTS)
        self.traces = ()
        self.widths = {}
        self.clocked = True
        self.event_index = -1
        self.tops = [ROWS_TOP]
        # span is the visible cycle count (None fits all history); back is how
        # far the window's right edge sits before the latest sample (0 = live).
        self.span, self.back = None, 0
        self.hover_x = None
        self._drag = None
        self.setMouseTracking(True)
        self.setMinimumHeight(150)
        self.setToolTip("Scroll over the traces to zoom time, drag to pan, double-click to fit all. "
                        "Scroll over the names to move between rows. Hover to read values.")

    def configure(self, traces, widths, *, clocked=True):
        self.traces, self.widths = tuple(traces), dict(widths)
        self.clocked, self.event_index = clocked, -1
        self.history.clear()
        self.tops = list(accumulate((BUS_PITCH if self.widths[name] > 1 else BIT_PITCH
                                     for name in self.traces), initial=ROWS_TOP))
        self.span, self.back, self._drag = None, 0, None
        self.setMinimumHeight(max(150, self.tops[-1] + AXIS_SPACE))
        self.update()
        self.view_changed.emit()

    def sample(self, cycle, values):
        self.event_index += 1
        point = (cycle if self.clocked else self.event_index,
                 {name: values[name] for name in self.traces})
        # Preserve the first and latest point of a plateau, plus every observed
        # transition. During Run, fast-changing buses are sampled; Step always
        # records the complete settled state of the next cycle.
        if len(self.history) >= 2 and self.history[-1][1] == point[1] == self.history[-2][1]:
            self.history[-1] = point
        else:
            self.history.append(point)
        # The owner schedules the repaint (DigitalSimulator._update_waveform),
        # once per refresh rather than once per sample.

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
        if event.button() == Qt.MouseButton.LeftButton and self.history and self.zoomed:
            self._drag = (event.position().x(), *self.window())
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        x = event.position().x()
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
        self._drag = None
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if self.history:
            self.span, self.back = None, 0
            self.update()
            self.view_changed.emit()
        super().mouseDoubleClickEvent(event)

    def leaveEvent(self, event):
        self.hover_x = None
        self.update()
        super().leaveEvent(event)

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

    def paintEvent(self, event):
        painter = QPainter(self)
        dirty = event.rect()
        painter.fillRect(dirty, QColor("#191919"))
        # Every line here is horizontal or vertical: antialiasing only blurs and slows it.
        painter.setPen(QColor("#f2f2f2"))
        if not self.history:
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "No digital signal data")
            return
        left, right = self._plot_x()
        start, end = self.window()
        scale = max(1, right - left) / max(1, end - start)
        cycles = [point[0] for point in self.history]
        first_in = bisect_left(cycles, start)
        last_in = bisect_right(cycles, end)
        points = list(islice(self.history, first_in, last_in))
        before = self.history[first_in - 1] if first_in else None
        xs = np.rint(left + (np.array(cycles[first_in:last_in], dtype=float) - start) * scale).astype(np.int64)
        hovered = None
        if self.hover_x is not None:
            hovered = start + (self.hover_x - left) / scale
            hovered_values = self.history[max(0, bisect_right(cycles, hovered) - 1)][1]
        small = painter.font()
        small.setPointSizeF(max(6.0, small.pointSizeF() * .85))
        normal = painter.font()
        # A CPU probe can have thousands of dependencies. Paint only rows in
        # the exposed region of the scroll area, including partial rows.
        first_row = max(0, bisect_right(self.tops, dirty.top()) - 1)
        last_row = min(len(self.traces), bisect_left(self.tops, dirty.bottom()))
        for row in range(first_row, last_row):
            name = self.traces[row]
            top, band = self.tops[row], self.tops[row + 1] - self.tops[row] - 12
            width = self.widths[name]
            color = QColor(TRACE_COLORS[row % len(TRACE_COLORS)])
            value = self.history[-1][1][name]
            raw = [values[name] for _, values in points]
            earlier = before[1][name] if before is not None else None
            painter.setFont(normal)
            painter.setPen(QColor("#f2f2f2"))
            if width == 1:
                label = painter.fontMetrics().elidedText(
                    f"{name}  {display_value(value, width)}", Qt.TextElideMode.ElideRight, left - 12)
                painter.drawText(QRectF(6, top, left - 12, band), Qt.AlignmentFlag.AlignVCenter, label)
                base, height, low, span = top + band, band - 4, 0, 1
            else:
                shown = raw + ([earlier] if earlier is not None else [])
                low, high = min(shown), max(shown)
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
            painter.setPen(QColor("#393939"))
            painter.drawLine(QPointF(left, top + band), QPointF(right, top + band))
            # Floats hold buses up to 53 bits exactly. Wider ones subtract as
            # Python integers first, so a view spanning only a few counts of a
            # 64+ bit bus still lands on the right rows.
            if width <= 53:
                fractions = (np.array(raw, dtype=float) - low) / span
            else:
                fractions = np.array([(v - low) / span for v in raw], dtype=float)
            # Step traces are horizontal and vertical runs on whole pixels, so
            # they are rasterized directly: stroking a 4096-point polyline cost
            # ~10 ms per row and stalled Run. Rows are relative to this row's
            # top, columns to the plot's left edge.
            ys = np.clip(np.rint(base - height * fractions).astype(np.int64) - top, 0, band)
            level = (min(band, max(0, round(base - height * (earlier - low) / span) - top))
                     if earlier is not None else None)
            rows, columns = self._trace_pixels(xs - left, ys, level, right - left + 1, band + 1)
            pixels = np.zeros((band + 2, right - left + 2), dtype=np.uint32)
            pixels[rows, columns] = color.rgba()
            pixels[rows + 1, columns + 1] = color.rgba()  # 2 px: one down and right
            image = QImage(pixels.data, pixels.shape[1], pixels.shape[0], pixels.shape[1] * 4,
                           QImage.Format.Format_ARGB32_Premultiplied)
            painter.drawImage(QPointF(left, top), image)
            if hovered is not None:
                tag = hovered_values[name]
                tag = display_value(tag, width) if width == 1 else bus_value(tag)
                painter.setFont(small)
                box = painter.fontMetrics().boundingRect(tag).adjusted(-4, -2, 4, 2)
                x = self.hover_x + 6 if self.hover_x + 10 + box.width() < right else self.hover_x - 6 - box.width()
                box.moveTo(round(x), round(top + band / 2 - box.height() / 2))
                painter.fillRect(box, QColor(25, 25, 25, 220))
                painter.setPen(color)
                painter.drawText(box, Qt.AlignmentFlag.AlignCenter, tag)
        painter.setFont(normal)
        axis = "Cycle" if self.clocked else "Event"
        if hovered is not None:
            painter.setPen(QPen(QColor("#9a9a9a"), 1, Qt.PenStyle.DashLine))
            painter.drawLine(QPointF(self.hover_x, ROWS_TOP), QPointF(self.hover_x, self.tops[-1]))
        bottom = self.tops[-1] + 20
        if dirty.bottom() < bottom - 16:
            return
        painter.setPen(QColor("#bbbbbb"))
        painter.drawText(QPointF(left, bottom), f"{axis} {round(start):,}")
        painter.drawText(QRectF(left, bottom - 16, right - left, 20),
                         Qt.AlignmentFlag.AlignRight, f"{axis} {round(end):,}")
        if hovered is not None:
            painter.setPen(QColor("#f2f2f2"))
            painter.drawText(QRectF(left, bottom - 16, right - left, 20),
                             Qt.AlignmentFlag.AlignHCenter, f"{axis} {round(hovered):,}")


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
        self.ports_panel = QWidget()
        self.ports_panel.setMaximumHeight(210)
        ports = QHBoxLayout(self.ports_panel)
        ports.setContentsMargins(0, 0, 0, 0)
        self.input_group = QGroupBox()
        self.output_group = QGroupBox()
        self.input_grid = QGridLayout(self.input_group)
        self.output_grid = QGridLayout(self.output_group)
        self.input_grid.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.output_grid.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.input_scroll = self._scroll_ports(self.input_group)
        self.output_scroll = self._scroll_ports(self.output_group)
        self.ports_toggle = self._port_toggle("Pins", toolbar)
        self.ports_toggle.setToolTip("Collapse or restore the input and output panels")
        self.input_toggle = self._port_toggle("Inputs", toolbar)
        self.output_toggle = self._port_toggle("Outputs", toolbar)
        toolbar.addStretch()
        ports.addWidget(self.input_scroll, 1)
        ports.addWidget(self.output_scroll, 4)
        layout.addWidget(self.ports_panel)
        self.hex_display = SevenSegmentDisplay()
        self.hex_display.segment_probed.connect(self.select_signal)
        layout.addWidget(self.hex_display)
        splitter = QSplitter(Qt.Orientation.Vertical)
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
        tabs = QTabWidget()
        tabs.addTab(self.port_view, "Schematic")
        tabs.addTab(self.table, "Signals")
        splitter.addWidget(tabs)
        wave_panel = QWidget()
        wave_layout = QVBoxLayout(wave_panel)
        wave_layout.setContentsMargins(0, 0, 0, 0)
        probes = QHBoxLayout()
        probes.addWidget(QLabel("Probe"))
        self.probe = QComboBox()
        self.probe.setMinimumContentsLength(12)
        self.probe.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.probe.currentIndexChanged.connect(self._configure_traces)
        probes.addWidget(self.probe, 1)
        self.all_ports = QCheckBox("All ports")
        self.all_ports.setToolTip("Add all input/output ports to the selected signal and its dependencies")
        self.all_ports.toggled.connect(self._configure_traces)
        probes.addWidget(self.all_ports)
        self.history_label = QLabel(f"{HISTORY_POINTS:,} points · plateaus compressed")
        self.history_label.setToolTip(
            "Run keeps a bounded, sampled history. Fast buses may change between samples; "
            "use Step to inspect consecutive cycles. Simulation state is not decimated.")
        probes.addWidget(self.history_label)
        wave_layout.addLayout(probes)
        self.waveform = DigitalWaveform()
        self.waveform.view_changed.connect(self._update_history_label)
        self.wave_scroll = QScrollArea()
        self.wave_scroll.setWidgetResizable(True)
        self.wave_scroll.setWidget(self.waveform)
        wave_layout.addWidget(self.wave_scroll)
        splitter.addWidget(wave_panel)
        splitter.setSizes([500, 220])
        layout.addWidget(splitter, 1)
        self._clear()

    @staticmethod
    def _scroll_ports(group):
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setWidget(group)
        return scroll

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

    def _update_port_panels(self):
        self.input_toggle.setEnabled(bool(self.input_buttons))
        self.output_toggle.setEnabled(bool(self.output_labels))
        self.ports_toggle.setEnabled(bool(self.input_buttons or self.output_labels))
        show_inputs = bool(self.input_buttons) and self.input_toggle.isChecked()
        show_outputs = bool(self.output_labels) and self.output_toggle.isChecked()
        self.input_group.setVisible(show_inputs)
        self.input_scroll.setVisible(show_inputs)
        self.output_group.setVisible(show_outputs)
        self.output_scroll.setVisible(show_outputs)
        self.ports_panel.setVisible(self.ports_toggle.isChecked() and (show_inputs or show_outputs))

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
        if self.probe.findText(name) >= 0:
            self.probe.setCurrentText(name)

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
        for grid in (self.input_grid, self.output_grid):
            while grid.count():
                item = grid.takeAt(0)
                item.widget().hide()
                item.widget().deleteLater()
        self.input_buttons.clear()
        self.output_labels.clear()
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
            self.input_grid.addWidget(control, index // 5, index % 5)
        for index, name in enumerate(name for name in sim.outputs if name not in self.hex_display.pins):
            label = QLabel()
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setTextFormat(Qt.TextFormat.PlainText)
            if sim.signals[name] != 1:
                label.setStyleSheet("color: #cccccc; font-weight: 600; padding: 5px;")
            self.output_labels[name] = label
            self.output_grid.addWidget(label, index // 5, index % 5)
        self._update_port_panels()
        self.port_view.configure(sim)
        self.port_view.restore_placement(self.layout_records.get(sim.profile, {}))
        self.table.setRowCount(len(sim.signals))
        with QSignalBlocker(self.probe):
            for row, (name, width) in enumerate(sim.signals.items()):
                self.table.setItem(row, 0, QTableWidgetItem(name))
                self.table.setItem(row, 1, QTableWidgetItem(str(width)))
                self.table.setItem(row, 2, QTableWidgetItem())
            self.probe.addItems([name for name in sim.signals if name not in sim.clocks])
            if sim.outputs:
                self.probe.setCurrentText(sim.outputs[0])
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

    def _configure_traces(self, *_):
        if self.simulation is None:
            return
        sim = self.simulation
        pending = deque((self.probe.currentText(),))
        traces, visited = [], set(sim.clocks)
        while pending:
            name = pending.popleft()
            if name in visited or name not in sim.signals:
                continue
            visited.add(name)
            traces.append(name)
            pending.extend(sim.dependencies.get(name, ()))
        if self.all_ports.isChecked():
            traces.extend(name for name in (*sim.inputs, *sim.outputs) if name not in visited)
        self.waveform.configure(traces, sim.signals, clocked=bool(sim.clocks))
        self.wave_scroll.verticalScrollBar().setValue(0)
        self._refresh(sample=True)

    def _update_waveform(self):
        now = perf_counter()
        if self.timer.isActive() and now - self._wave_painted < WAVE_FRAME_SECONDS:
            return
        self._wave_painted = now
        self.waveform.update()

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
        # Advance due old-input work within the UI budget. If the design is
        # behind, the click applies at the displayed simulation cycle.
        if self.timer.isActive():
            self.advance()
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
        if self.simulation is None or not self.timer.isActive():
            return
        now = perf_counter()
        self._accrue_time(now)
        sim = self.simulation
        due = max(0, int(self._target_cycle + 1e-7) - sim.cycles)
        budget = RUN_WORK_SECONDS
        if self._work_ended is not None:
            budget = min(budget, max(MIN_RUN_WORK_SECONDS, FRAME_SECONDS - (now - self._work_ended)))
        try:
            if due:
                sim.advance(due, traces=self.waveform.traces, sample=self.waveform.sample,
                            sample_every=max(1, ceil(due / 128)), deadline=now + budget)
            self._work_ended = perf_counter()
            overdue = max(0, int(self._target_cycle + 1e-7) - sim.cycles)
            lag = overdue / (sim.frequency * self.speed)
            if lag > .1:
                self.pace_label.setText("Behind target")
                self.pace_label.setToolTip(
                    f"Simulation is {lag:.2f} s behind the selected pace. "
                    "This circuit exceeds the current software throughput. Input clicks apply at the displayed "
                    "simulation cycle; use Pause and Step for precise input timing.")
                self.pace_label.show()
            elif lag < .02:
                self.pace_label.hide()
            self._refresh()
        except (CircuitError, ValueError) as error:
            self._failure(error)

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
