"""Frequency sweep window: gain and phase between two nets on a logarithmic axis (a Bode plot)."""
# The numbers come from circuitlab.math.frequency_response; this module only chooses the nets,
# solves a few points per event-loop turn so typing stays responsive, and paints the result.

import math
import re
import time

import numpy as np
from PySide6.QtCore import QPointF, QRectF, QSignalBlocker, QTimer, Qt
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import (
    QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit, QSpinBox, QToolButton, QVBoxLayout, QWidget,
)

from circuitlab.math.frequency_response import (
    DEFAULT_POINTS, DEFAULT_START_HZ, DEFAULT_STOP_HZ, FrequencyResponse, FrequencySweep,
    sweep_frequencies, sweep_nodes,
)
from circuitlab.model.graph import CircuitError

GAIN_COLOR = "#69bcf6"
PHASE_COLOR = "#f6b14d"
TICK_BUDGET_S = 0.012          # solve time per event-loop turn
GAIN_STEPS = (1, 2, 5, 10, 20, 40, 80)
PHASE_STEPS = (5, 10, 15, 30, 45, 90, 180, 360)
_SUFFIX = {"": 1.0, "m": 1e-3, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9}


def parse_hz(text):
    """Read '20', '20k', '1.5 kHz' or '2e3' as hertz; None when it is not a positive frequency."""
    match = re.fullmatch(r"\s*([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)\s*([mkKMG]?)\s*(?:[hH][zZ])?\s*", text or "")
    if not match:
        return None
    value = float(match.group(1)) * _SUFFIX[match.group(2)]
    return value if math.isfinite(value) and value > 0 else None


def format_hz(value, digits=3):
    """Short frequency text: '20 Hz', '1.59 kHz', '2 MHz'."""
    if value is None or not math.isfinite(value) or value <= 0:
        return "—"
    for scale, unit in ((1e9, "GHz"), (1e6, "MHz"), (1e3, "kHz"), (1.0, "Hz"), (1e-3, "mHz")):
        if value >= scale * 0.9995 or unit == "mHz":
            return f"{float(f'{value / scale:.{digits}g}'):g} {unit}"


def signed(value, digits):
    """'+1.50', '−3.01' or '0.00': a typographic minus and no negative zero."""
    value = round(value, digits) + 0.0
    return f"{value:+.{digits}f}".replace("-", "−") if value else f"{0:.{digits}f}"


def _axis(low, high, steps, lines=6):
    """Round a value range outward to a tick step that gives at most `lines` intervals."""
    if not (math.isfinite(low) and math.isfinite(high)):
        low, high = -1.0, 1.0
    if high - low < steps[0]:
        middle = (low + high) / 2
        low, high = middle - steps[0], middle + steps[0]
    step = next((step for step in steps if (high - low) / step <= lines), steps[-1])
    while (math.ceil(high / step - 1e-9) - math.floor(low / step + 1e-9)) > lines + 1:
        step *= 2
    low, high = math.floor(low / step + 1e-9) * step, math.ceil(high / step - 1e-9) * step
    count = round((high - low) / step)
    return low, high, [low + index * step for index in range(count + 1)]


class BodePlot(QWidget):
    """Gain (dB) above phase (degrees), sharing one logarithmic frequency axis."""

    def __init__(self):
        super().__init__()
        self.response = None
        self.span = (DEFAULT_START_HZ, DEFAULT_STOP_HZ)
        self.hover = None
        self.setMinimumSize(520, 340)
        self.setMouseTracking(True)

    def set_response(self, response, span=None):
        self.response = response
        if span is not None:
            self.span = span
        self.update()

    # ------------------------------------------------------------------ geometry
    def areas(self):
        metrics = self.fontMetrics()
        left = metrics.horizontalAdvance("−180°") + 34
        top, gap, bottom = metrics.height() + 10, metrics.height() + 12, metrics.height() + 12
        right = metrics.horizontalAdvance("Hz") + 16
        width = max(10, self.width() - left - right)
        height = max(20, self.height() - top - gap - bottom)
        gain = QRectF(left, top, width, round(height * .56))
        phase = QRectF(left, gain.bottom() + gap, width, height - gain.height())
        return gain, phase

    def _x(self, frequency, area):
        low, high = (math.log10(value) for value in self.span)
        return area.left() + (math.log10(frequency) - low) / (high - low) * area.width()

    def frequency_at(self, x):
        gain, _ = self.areas()
        if not gain.left() <= x <= gain.right():
            return None
        low, high = (math.log10(value) for value in self.span)
        return 10 ** (low + (x - gain.left()) / gain.width() * (high - low))

    def _series(self):
        if self.response is None or not len(self.response.frequencies):
            return None
        return self.response.frequencies, self.response.gain_db, self.response.phase_deg

    def axes(self):
        """((gain low, high, ticks), (phase low, high, ticks)) for the data on show."""
        series = self._series()
        gain = series[1][np.isfinite(series[1])] if series else np.array([])
        phase = series[2][np.isfinite(series[2])] if series else np.array([])
        gain_range = (float(gain.min()), float(gain.max())) if len(gain) else (-1.0, 1.0)
        phase_range = (float(phase.min()), float(phase.max())) if len(phase) else (-90.0, 90.0)
        pad = max(.5, (gain_range[1] - gain_range[0]) * .06)
        return (_axis(gain_range[0] - pad, gain_range[1] + pad, GAIN_STEPS),
                _axis(phase_range[0] - 2, phase_range[1] + 2, PHASE_STEPS))

    def trace_points(self, which):
        """Painted polyline of the 'gain' or 'phase' trace, in widget pixels."""
        series = self._series()
        if series is None:
            return []
        areas, axes = self.areas(), self.axes()
        index = 0 if which == "gain" else 1
        area, (low, high, _) = areas[index], axes[index]
        points = []
        for frequency, value in zip(series[0], series[1 + index]):
            if math.isfinite(value):
                points.append(QPointF(self._x(frequency, area),
                                      area.bottom() - (value - low) / (high - low) * area.height()))
        return points

    def readout(self, frequency=None):
        """'1 kHz   −3.01 dB   −45.0°' under the cursor, or '' without data there."""
        frequency = self.hover if frequency is None else frequency
        series = self._series()
        if frequency is None or series is None or not series[0][0] <= frequency <= series[0][-1]:
            return ""
        gain, phase = self.response.at(frequency)
        if not (math.isfinite(gain) and math.isfinite(phase)):
            return format_hz(frequency)
        return f"{format_hz(frequency)}   {signed(gain, 2)} dB   {signed(phase, 1)}°"

    # ------------------------------------------------------------------ events
    def mouseMoveEvent(self, event):
        self.hover = self.frequency_at(event.position().x())
        self.update()

    def leaveEvent(self, event):
        self.hover = None
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor("#333333"))
        metrics = painter.fontMetrics()
        (gain_area, phase_area), (gain_axis, phase_axis) = self.areas(), self.axes()
        low_decade = math.floor(math.log10(self.span[0]) + 1e-9)
        high_decade = math.ceil(math.log10(self.span[1]) - 1e-9)
        decades = math.log10(self.span[1] / self.span[0])
        for area, (low, high, ticks), unit, color, title in (
                (gain_area, gain_axis, " dB", GAIN_COLOR, "Gain"),
                (phase_area, phase_axis, "°", PHASE_COLOR, "Phase")):
            painter.fillRect(area, QColor("#2d2d2d"))
            for decade in range(low_decade, high_decade + 1):
                for multiple in range(1, 10):
                    frequency = multiple * 10.0 ** decade
                    if not self.span[0] * (1 - 1e-9) <= frequency <= self.span[1] * (1 + 1e-9):
                        continue
                    x = self._x(frequency, area)
                    painter.setPen(QColor("#5a5a5a" if multiple == 1 else "#3d3d3d"))
                    painter.drawLine(QPointF(x, area.top()), QPointF(x, area.bottom()))
                    labeled = multiple == 1 or (decades <= 3.2 and multiple in (2, 5))
                    if labeled and area is phase_area:
                        text = format_hz(frequency).replace(" Hz", "").replace(" ", "").replace("Hz", "")
                        painter.setPen(QColor("#929292"))
                        painter.drawText(QRectF(x - 40, area.bottom() + 3, 80, metrics.height()),
                                         Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, text)
            for tick in ticks:
                y = area.bottom() - (tick - low) / (high - low) * area.height()
                painter.setPen(QColor("#5a5a5a" if abs(tick) < 1e-9 else "#444444"))
                painter.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
                painter.setPen(QColor("#929292"))
                painter.drawText(QRectF(0, y - metrics.height() / 2, area.left() - 6, metrics.height()),
                                 Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                                 f"{tick:g}{unit}".replace("-", "−"))
            painter.setPen(QColor(color))
            painter.drawText(QRectF(area.left(), area.top() - metrics.height() - 3, area.width(), metrics.height()),
                             Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, title)
        painter.setPen(QColor("#929292"))
        painter.drawText(QRectF(phase_area.right() + 6, phase_area.bottom() - metrics.height(), 60, metrics.height()),
                         Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom, "Hz")
        for which, area, color in (("gain", gain_area, GAIN_COLOR), ("phase", phase_area, PHASE_COLOR)):
            points = self.trace_points(which)
            if len(points) > 1:
                painter.save()
                painter.setClipRect(area)
                painter.setPen(QPen(QColor(color), 1.8))
                painter.drawPolyline(QPolygonF(points))
                painter.restore()
        text = self.readout()
        if text:
            x = self._x(self.hover, gain_area)
            painter.setPen(QPen(QColor("#9a9a9a"), 1, Qt.PenStyle.DashLine))
            for area in (gain_area, phase_area):
                painter.drawLine(QPointF(x, area.top()), QPointF(x, area.bottom()))
            gain, phase = self.response.at(self.hover)
            for area, (low, high, _), value, color in ((gain_area, gain_axis, gain, GAIN_COLOR),
                                                       (phase_area, phase_axis, phase, PHASE_COLOR)):
                if math.isfinite(value):
                    y = area.bottom() - (value - low) / (high - low) * area.height()
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QColor(color))
                    painter.drawEllipse(QPointF(x, y), 3.5, 3.5)
            painter.setPen(QColor("#e8e8e8"))
            painter.drawText(QRectF(gain_area.left(), gain_area.top() - metrics.height() - 3,
                                    gain_area.width(), metrics.height()),
                             Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, text)
        painter.end()


class FrequencySweepDialog(QDialog):
    """Pick an input and an output net, a frequency range, and read the Bode plot."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Frequency sweep")
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self.circuit = None
        self.sweep = None
        self.frequencies = np.array([])
        self.values = []
        self.input = QComboBox()
        self.input.setToolTip("Net driven by the 1 V test signal. Every other source is switched off.")
        self.output = QComboBox()
        self.output.setToolTip("Net whose gain and phase are plotted relative to the input.")
        self.swap = QToolButton()
        self.swap.setText("Swap")
        self.swap.setToolTip("Swap input and output.")
        self.start = QLineEdit(format_hz(DEFAULT_START_HZ))
        self.stop = QLineEdit(format_hz(DEFAULT_STOP_HZ))
        for field in (self.start, self.stop):
            field.setFixedWidth(84)
            field.setToolTip("Frequency such as 20, 20k or 1.5 MHz.")
        self.points = QSpinBox()
        self.points.setRange(11, 2001)
        self.points.setValue(DEFAULT_POINTS)
        self.points.setToolTip("Number of frequencies solved, spaced evenly on the log axis.")
        self.plot = BodePlot()
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        row = QHBoxLayout()
        for item in ("Input", self.input, self.swap, "Output", self.output, None,
                     "From", self.start, "to", self.stop, "Points", self.points):
            if item is None:
                row.addStretch(1)
            else:
                row.addWidget(QLabel(item) if isinstance(item, str) else item)
        layout = QVBoxLayout(self)
        layout.addLayout(row)
        layout.addWidget(self.plot, 1)
        layout.addWidget(self.status)
        self.resize(760, 560)
        self.timer = QTimer(self)
        self.timer.setInterval(0)
        self.timer.timeout.connect(self._solve_some)
        self.input.currentIndexChanged.connect(self.restart)
        self.output.currentIndexChanged.connect(self.restart)
        self.swap.clicked.connect(self.swap_nets)
        self.start.editingFinished.connect(self.restart)
        self.stop.editingFinished.connect(self.restart)
        self.points.valueChanged.connect(self.restart)

    # ------------------------------------------------------------------ circuit and nets
    def set_circuit(self, circuit, first=None, second=None):
        """Show a circuit. first/second are the scope's CH1/CH2 nets, used to pick defaults."""
        chosen = (self.input.currentText(), self.output.currentText()) if self.circuit is not None else ("", "")
        self.circuit = circuit
        nodes = sweep_nodes(circuit) if circuit is not None else []
        with QSignalBlocker(self.input), QSignalBlocker(self.output):
            for combo in (self.input, self.output):
                combo.clear()
                combo.addItems(nodes)
            if nodes:
                before = chosen if chosen[0] in nodes and chosen[1] in nodes else None
                source, target = before or self._default_nets(circuit, nodes, first, second)
                self.input.setCurrentText(source)
                self.output.setCurrentText(target)
        self.restart()

    @staticmethod
    def _default_nets(circuit, nodes, first, second):
        # Supply rails are neither an interesting input nor an output for a first look.
        rails = {net for part in circuit.components for net in (part.vplus, part.vminus) if net}
        signals = [node for node in nodes if node not in rails] or list(nodes)
        driven = [net for part in circuit.components if part.kind == "V" and part.is_source and not part.dc_only
                  for net in (part.p, part.n) if net in signals]
        picks = [net for net in dict.fromkeys((first, second)) if net in signals]
        if len(picks) == 2:
            # The channel sitting on a source is the input; otherwise CH1 feeds CH2.
            return (picks[1], picks[0]) if picks[1] in driven and picks[0] not in driven else (picks[0], picks[1])
        target = picks[0] if picks else signals[-1]
        source = next((net for net in (*driven, *signals) if net != target), target)
        return source, target

    def swap_nets(self):
        source, target = self.input.currentText(), self.output.currentText()
        with QSignalBlocker(self.input), QSignalBlocker(self.output):
            self.input.setCurrentText(target)
            self.output.setCurrentText(source)
        self.restart()

    # ------------------------------------------------------------------ solving
    def span(self):
        start, stop = parse_hz(self.start.text()), parse_hz(self.stop.text())
        if start is None or stop is None or start >= stop:
            return None
        return start, stop

    def restart(self, *_):
        """Begin a fresh sweep with the current nets and range."""
        self.timer.stop()
        self.sweep, self.values = None, []
        if self.circuit is None or not self.input.count():
            self._fail("Open and compile a circuit to sweep it.")
            return
        span = self.span()
        if span is None:
            self._fail("Enter a start frequency below the stop frequency, such as 20 and 20k.")
            return
        if self.input.currentText() == self.output.currentText():
            self._fail("Choose different input and output nets.")
            return
        try:
            self.sweep = FrequencySweep(self.circuit, self.input.currentText(), self.output.currentText())
            self.frequencies = sweep_frequencies(*span, self.points.value())
        except CircuitError as error:
            self._fail(str(error))
            return
        self.plot.span = span
        self.status.setText("Sweeping…")
        self.timer.start()

    def _fail(self, text):
        self.sweep = None
        self.plot.set_response(None)
        self.status.setText(text)

    def _solve_some(self):
        began = time.perf_counter()
        try:
            while len(self.values) < len(self.frequencies):
                self.values.append(self.sweep.point(self.frequencies[len(self.values)]))
                if time.perf_counter() - began > TICK_BUDGET_S:
                    break
        except (CircuitError, ArithmeticError, np.linalg.LinAlgError) as error:
            self.timer.stop()
            self._fail(str(error) or "The circuit could not be solved at this frequency.")
            return
        done = len(self.values) == len(self.frequencies)
        if done:
            self.timer.stop()
        self.plot.set_response(self.response(), self.plot.span)
        if done:
            self.status.setText(self.summary())

    def finish(self):
        """Solve every remaining point now (tests, and exports that need the whole curve)."""
        while self.sweep is not None and len(self.values) < len(self.frequencies):
            self._solve_some()
        return self.response()

    # Nothing reads the plot of a closed window, and reopening it starts a fresh sweep
    # (set_circuit), so the rest of an unfinished sweep is not solved behind the user's back.
    # Minimizing hides spontaneously and keeps the sweep going.
    def hideEvent(self, event):
        if not event.spontaneous():
            self.timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event):
        self.timer.stop()
        super().closeEvent(event)

    def response(self):
        if self.sweep is None or not self.values:
            return None
        count = len(self.values)
        return FrequencyResponse(self.frequencies[:count], np.array(self.values, dtype=complex),
                                 self.sweep.input, self.sweep.output, self.sweep.source, self.sweep.unmodeled)

    def summary(self):
        response = self.response()
        if response is None:
            return ""
        gain = response.gain_db
        parts = []
        if np.isfinite(gain).any():
            peak = int(np.nanargmax(gain))
            parts.append(f"Peak {signed(float(gain[peak]), 2)} dB at {format_hz(float(response.frequencies[peak]))}")
            cutoffs = response.cutoffs()
            if cutoffs:
                parts.append("−3 dB at " + " and ".join(format_hz(value) for value in cutoffs[:4]))
        else:
            parts.append(f"No signal reaches {response.output} from {response.input}")
        driver = "a 1 V test source" if response.source == "test source" else response.source
        parts.append(f"{response.output} relative to {response.input}, driven by {driver}")
        if response.unmodeled:
            parts.append("left unconnected (no simulation model): " + ", ".join(response.unmodeled))
        return " · ".join(parts)
