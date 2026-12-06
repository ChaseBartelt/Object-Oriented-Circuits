"""Run or pause a built-in time simulation and show it on a triggered two-channel oscilloscope."""
# The scope owns bounded sampling work and a ring of every solver-node voltage. A worker thread
# advances the TimeDomain in wall-clock-budgeted batches; the GUI thread collects them on a
# 16 ms frame tick, selects a triggered sweep (scope_model.find_sweep) and paints it on a fixed
# timebase. Pause/resume preserves physical state; value-only updates restamp a compatible
# circuit without treating a slider gesture or a new monitored node as a fresh simulation.

from concurrent.futures import CancelledError, ThreadPoolExecutor
from dataclasses import dataclass, replace
import math
import os
import threading
import time
from types import SimpleNamespace

import numpy as np
from PySide6.QtCore import QPointF, QRectF, QSignalBlocker, QTimer, Qt, Signal
from PySide6.QtGui import QAction, QActionGroup, QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFrame, QHBoxLayout,
    QLabel, QMenu, QMessageBox, QSizePolicy, QSplitter, QStackedWidget, QToolButton, QVBoxLayout, QWidget,
)

from circuitlab.model.graph import CircuitError
from circuitlab.math.nonlinear import SimulationCancelled, TimeDomain, source_frequency
from circuitlab.math.opamps import has_output_limits
from circuitlab.viewer.scope_model import (
    BATCH_BUDGET_S, CENTRE_PRETRIGGER_DIV, CHANNEL_COLORS, DEFAULT_PRETRIGGER_DIV, FRAME_INTERVAL_MS,
    GUTTER_DETENT_PX, HIDDEN_FRAME_INTERVAL_MS, LEVEL_AUTO, MATH_MODES, MAX_BATCH_SAMPLES, MIN_BATCH_SAMPLES,
    MINUS, REFRESH_POLL_MS, SAMPLE_DEADLINE_S, SINGLE_FIT_DIVS, STACK_FIT_DIVS, STACK_POSITION_DIV,
    TIME_DIVISIONS, TRIGGER_HYSTERESIS_DIV, VERTICAL_DIVISIONS, BudgetController, Frame, HistoryView,
    SampleBuffer, Stimulus, Sweep, Timebase, TraceSamples, TraceView, TriggerSettings, TriggerState,
    VerticalScale, alias_note, auto_level, auto_step, autoset_timebase, axis_labels, default_channels,
    default_timebase, edge_note, find_sweep, format_125, format_si, ladder_values, measure, relate,
    slow_sweep_notes, step_125,
    stimulus_from_circuit, time_labels, time_readout, time_unit_for, trace_points, visible_nodes,
)
from circuitlab.viewer.scope_model import _window_integrals


# --------------------------------------------------------------------------- worker batches

SAMPLE_CLOCK = time.thread_time   # looked up at BatchControl construction (tests patch it)


class BatchControl(threading.Event):
    """Cancellation token plus the batch budget and a per-sample CPU-time watchdog.

    pause/reset/edit/shutdown call set(). On the worker thread is_set() also becomes true
    when the sample in progress has used more than SAMPLE_DEADLINE_S of that thread's CPU
    time, so a stuck Newton/half-step recursion stops with a SolverTimeout instead of
    blocking forever. The GUI thread never sees the watchdog (sample_deadline starts at inf).
    """

    def __init__(self, budget_s=BATCH_BUDGET_S, min_samples=MIN_BATCH_SAMPLES, max_samples=MAX_BATCH_SAMPLES):
        super().__init__()
        self.budget_s = budget_s
        self.min_samples = min_samples
        self.max_samples = max_samples
        self.clock = SAMPLE_CLOCK
        self.sample_deadline = math.inf
        self.worker_ident = None
        self.timed_out = False

    def arm_sample(self):
        self.worker_ident = threading.get_ident()
        self.sample_deadline = self.clock() + SAMPLE_DEADLINE_S

    def disarm_sample(self):
        self.sample_deadline = math.inf

    def is_set(self):
        if super().is_set():
            return True
        if (self.worker_ident is not None and threading.get_ident() == self.worker_ident
                and self.clock() > self.sample_deadline):
            self.timed_out = True
            return True
        return False


@dataclass(frozen=True)
class BatchResult:
    times: np.ndarray
    voltages: np.ndarray
    nodes: tuple
    error: BaseException | None
    end_time: float
    phase_offset: float
    wall: float

    @classmethod
    def empty(cls, simulation, error=None):
        nodes = tuple(getattr(simulation, "nodes", ()))
        return cls(np.zeros(0), np.zeros((0, len(nodes))), nodes, error,
                   float(getattr(simulation, "time", 0.0)), float(getattr(simulation, "phase_offset", 0.0)), 0.0)


def _noop():
    return None


# Advance until the wall-clock budget expires (but at least min_samples unless cancelled),
# copying each returned voltage vector before the next step mutates solver arrays. The sample
# floor yields once a batch has lasted a full budget: with a circuit that needs over a
# millisecond per sample it would otherwise hold every batch, and the GUI, past a frame.
def sample_batch(simulation, stop):
    started = time.perf_counter()
    deadline = started + getattr(stop, "budget_s", BATCH_BUDGET_S)
    floor_deadline = max(deadline, started + BATCH_BUDGET_S)
    minimum = getattr(stop, "min_samples", MIN_BATCH_SAMPLES)
    maximum = getattr(stop, "max_samples", MAX_BATCH_SAMPLES)
    arm = getattr(stop, "arm_sample", _noop)
    disarm = getattr(stop, "disarm_sample", _noop)
    times, rows = [], []
    error = None
    try:
        while (not stop.is_set() and len(rows) < maximum
               and (time.perf_counter() < deadline
                    or (len(rows) < minimum and (not rows or time.perf_counter() < floor_deadline)))):
            arm()
            voltage = simulation.advance(cancel=stop)
            disarm()
            times.append(simulation.time)
            rows.append(voltage.copy())
    except SimulationCancelled:
        if getattr(stop, "timed_out", False):
            error = CircuitError(f"One sample used over {SAMPLE_DEADLINE_S:g} s of CPU time.", code="SolverTimeout")
    except AssertionError:
        raise
    except Exception as failure:  # keep the partial samples and report what stopped
        error = failure
    nodes = tuple(simulation.nodes)
    voltages = np.vstack(rows) if rows else np.zeros((0, len(nodes)))
    return BatchResult(np.asarray(times, dtype=float), voltages, nodes, error, float(simulation.time),
                       float(getattr(simulation, "phase_offset", 0.0)), time.perf_counter() - started)


ERROR_HINTS = {
    "NonlinearConvergence": "Try a smaller Solver step (Advanced) or set an initial capacitor voltage.",
    "SolverTimeout": "One sample used over 5 s of CPU time; try a smaller Solver step.",
    "CommonModeRange": "An op-amp input left its declared common-mode range; check the bias network and supply rails.",
}


def format_error(error, stop_time=None):
    """'Stopped at t = …: <error>. <hint>' per error code (§6.7)."""
    where = f"Stopped at t = {format_si(stop_time, 's')}: " if stop_time is not None else ""
    if not isinstance(error, CircuitError):
        return f"{where}Internal error: {type(error).__name__}: {error}"
    text = str(error)
    if error.code == "SolverTimeout":
        return f"{where}{ERROR_HINTS['SolverTimeout']}"
    hint = ERROR_HINTS.get(error.code)
    return f"{where}{text}" + (f" {hint}" if hint else "")


# --------------------------------------------------------------------------- small widgets

LOCAL_SHEET = """
QToolButton { background: #393939; border: 1px solid #666; border-radius: 3px; padding: 2px 5px; }
QToolButton:hover { background: #4b4b4b; }
QToolButton:checked { background: #31556b; border-color: #72a6c5; }
QToolButton:disabled { color: #7a7a7a; }
QToolButton::menu-indicator { image: none; width: 0px; }
QComboBox { padding: 2px 4px; }
QAbstractSpinBox { padding: 1px 2px; }
QFrame#scopeAdvanced { background: #303030; border: 1px solid #6a6a6a; border-radius: 3px; }
"""


class LevelSpinBox(QDoubleSpinBox):
    """Trigger level in raw volts; the minimum is the Auto sentinel (level=None)."""

    def __init__(self):
        super().__init__()
        self.setKeyboardTracking(False)
        self.setDecimals(3)
        self.setRange(LEVEL_AUTO, 1e6)
        self.setSpecialValueText("Auto")
        self.setValue(LEVEL_AUTO)
        self.auto_level = None   # callable returning the current auto level

    def is_auto(self):
        return self.value() <= LEVEL_AUTO

    def stepBy(self, steps):
        if self.is_auto() and self.auto_level is not None:
            level = self.auto_level()
            if level is not None and math.isfinite(level):
                self.setValue(level)
                return
        super().stepBy(steps)


def _tool(text, tip="", *, checkable=False):
    button = QToolButton()
    button.setText(text)
    button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
    button.setCheckable(checkable)
    if tip:
        button.setToolTip(tip)
    return button


def _select_data(combo, value):
    """Select the item whose float data equals value (relative 1e-9); keeps signals blocked."""
    with QSignalBlocker(combo):
        for index in range(combo.count()):
            data = combo.itemData(index)
            if isinstance(data, float) and value is not None and abs(data - value) <= 1e-9 * abs(value):
                combo.setCurrentIndex(index)
                return True
        return False


CHANNEL_NUMBERS = {"ch1": "1", "ch2": "2", "math": "M"}
RENDER_INTERVAL_S = 0.03   # timer-driven repaint cap (~33 Hz)
COMPACT_MIN_WIDTH = 280    # floor; the control rows' own minimum wins when wider


# --------------------------------------------------------------------------- plot

class Waveform(QWidget):
    """Plot widget: grid, traces, markers, header and readouts for one Frame.

    Standalone (no Frame, as in tests) it plots `samples` from first to last time with an
    auto-fitted scale; inside the Oscilloscope it paints whatever set_frame() last received.
    """

    voltage_auto_changed = Signal(bool)
    scale_changed = Signal(str)
    pan_requested = Signal(float)
    plot_clicked = Signal()
    wheel_time = Signal(int)
    cursor_moved = Signal()
    level_dragged = Signal(float)        # S7: raw trigger level from the T◄ marker
    pretrigger_dragged = Signal(float)   # S7: trigger position (divisions) from the ▼ marker
    VOLTAGE_DIVISIONS = VERTICAL_DIVISIONS

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(145)
        self.setMouseTracking(True)
        self.compact = False
        self.samples = TraceSamples()
        self.scales = {key: VerticalScale() for key in CHANNEL_COLORS}
        self.active_key = "ch1"
        self.frame = None
        self.idle_hint = ""
        self.pan_enabled = False
        self.cursors = None        # S2: [a, b] seconds relative to the sweep's t_ref, or None
        self.time_label, self.time_scale = "µs", 1e-6
        self._fit_version = None
        self._drag = None
        self._hover = None
        self.setToolTip("Drag the left voltage axis to change V/div in 1-2-5 steps; double-click it to fit again. "
                        "Drag a 0 V marker on the right edge to move a trace. Scroll over the plot to change time/div.")

    # Scale --------------------------------------------------------------------
    @property
    def auto_voltage(self):
        return self.scales[self.active_key].auto

    @auto_voltage.setter
    def auto_voltage(self, enabled):
        self.scales[self.active_key].auto = bool(enabled)

    def set_time_unit(self, label, scale):
        """Change only the standalone axis labels; stored sample times always remain seconds."""
        if not math.isfinite(scale) or scale <= 0:
            raise ValueError("A time unit must have a finite positive scale.")
        self.time_label, self.time_scale = label, scale
        self.update()

    def _standalone_fit(self):
        if self.frame is not None:
            return
        scale = self.scales[self.active_key]
        version = self.samples.version
        if scale.auto and version != self._fit_version:
            force = self._fit_version is None
            _, values = self.samples.arrays()
            scale.fit(values, slot_divs=SINGLE_FIT_DIVS, position_div=0.0, force=force)
            self._fit_version = version

    def voltage_bounds(self):
        """The active channel's visible volts; a manual scale ignores incoming samples."""
        self._standalone_fit()
        return self.scales[self.active_key].bounds()

    def set_auto_voltage(self, enabled=True):
        enabled = bool(enabled)
        scale = self.scales[self.active_key]
        if enabled == scale.auto:
            return
        scale.auto = enabled
        self._drag = None
        if enabled:
            self._fit_version = None
        self.voltage_auto_changed.emit(enabled)
        self.update()

    def set_frame(self, frame):
        self.frame = frame
        self.update()

    # Geometry -----------------------------------------------------------------
    def _gutter(self):
        if not self.compact:
            return 60
        scale = self.scales[self.active_key]
        key = (scale.volts_per_div, scale.offset, scale.position_div, self.font().key())
        cached = getattr(self, "_gutter_cache", None)
        if cached is not None and cached[0] == key:
            return cached[1]
        labels, _ = axis_labels(scale, every=2)
        metrics = self.fontMetrics()
        width = max(36, max((metrics.horizontalAdvance(text) for text in labels), default=0) + 8)
        self._gutter_cache = (key, width)
        return width

    def plot_area(self):
        spacing = self.fontMetrics().lineSpacing()
        top = max(32, 2 * spacing + 3) if self.compact else max(18, spacing + 3)
        return QRectF(self.rect()).adjusted(self._gutter(), top, -20, -20)

    def _rect_tuple(self, area):
        return area.left(), area.top(), area.right(), area.bottom()

    def _on_voltage_axis(self, position):
        area = self.plot_area()
        return 0 <= position.x() < area.left() and area.top() - 8 <= position.y() <= area.bottom() + 8

    # Composition (shared by paintEvent and the test hooks) -----------------------
    def _compose(self):
        area = self.plot_area()
        rect = self._rect_tuple(area)
        scene = SimpleNamespace(area=area, traces=[], ghosts=[], axis=[], axis_color="#dedede", time=[], header=[],
                                header_right=[], header_left_parts=[], badges=[], markers={}, trigger_x=None, stop_x=None,
                                idle="", hover=None, hover_x=None, edits=[], cursors=[], rails=[],
                                cursor_text="", standalone=self.frame is None)
        if area.width() <= 0 or area.height() <= 0:
            return scene
        div_px = area.height() / VERTICAL_DIVISIONS
        centre = area.center().y()
        every = 2 if self.compact else 1
        frame = self.frame
        if frame is None:
            self._standalone_fit()
            scale = self.scales[self.active_key]
            times, values = self.samples.arrays()
            if len(times):
                t0, t1 = float(times[0]), float(times[-1])
                if t1 > t0:
                    scene.traces.append(("ch1", CHANNEL_COLORS["ch1"], trace_points(times, values, t0, t1, scale, rect)))
                else:
                    y = centre - scale.to_div(float(values[-1])) * div_px
                    if math.isfinite(y) and area.top() <= y <= area.bottom():
                        scene.traces.append(("ch1", CHANNEL_COLORS["ch1"],
                                             [np.array([[area.center().x() - 1, y], [area.center().x() + 1, y]])]))
                scene.time = [(area.left(), f"{t0 / self.time_scale:.4g} {self.time_label}", "left"),
                              (area.right(), f"{t1 / self.time_scale:.4g} {self.time_label}", "right")]
            labels, suffix = axis_labels(scale, every=every)
            scene.axis = self._axis_positions(labels, every, area)
            scene.header = [[(f"{format_si(scale.volts_per_div, 'V', 3)}/div {suffix}".strip(), "#dedede")]]
            return scene
        sweep = frame.sweep
        active = self.scales.get(self.active_key, VerticalScale())
        labels, suffix = axis_labels(active, every=every)
        scene.axis = self._axis_positions(labels, every, area)
        scene.axis_color = CHANNEL_COLORS.get(self.active_key, "#dedede")
        scene.header = [[(text, color) for text, color, _ in frame.legend]]
        # Status-line parts in the order they are dropped when space runs out (§3.1): the
        # trigger text goes first, the time/div and 'whole run …' / '+t0' context stay.
        parts = [(f"{format_125(frame.seconds_per_div, 's')}/div", "timebase")]
        if frame.trigger_text:
            parts.append((frame.trigger_text, "trigger"))
        if frame.header_suffix:
            parts.append((frame.header_suffix, "context"))
        scene.header_right = self._state_parts(frame)
        scene.badges = list(frame.badges)
        if sweep is not None and sweep.t1 > sweep.t0:
            t0, t1 = sweep.t0, sweep.t1
            order = sorted(frame.traces, key=lambda tv: ({"math": 0, "ch2": 1, "ch1": 2}[tv.key], tv.active))
            for tv in order:
                if len(tv.ghost_times):
                    scene.ghosts.append((tv.key, tv.color,
                                         trace_points(tv.ghost_times, tv.ghost_values, t0, t1, tv.scale, rect)))
                scene.traces.append((tv.key, tv.color, trace_points(tv.times, tv.values, t0, t1, tv.scale, rect)))
            labels, unit, axis_suffix = time_labels(sweep, frame.seconds_per_div, every)
            scene.time = self._time_positions(labels, unit, area)
            if axis_suffix:
                parts.append((axis_suffix, "context"))

            def x_of(t):
                return area.left() + (t - t0) / (t1 - t0) * area.width()

            if sweep.triggered:
                scene.trigger_x = x_of(sweep.t_ref)
            if frame.stop_time is not None and t0 <= frame.stop_time <= t1:
                scene.stop_x = x_of(frame.stop_time)
            scene.edits = [x_of(t) for t in frame.edits if t0 <= t <= t1]
            if frame.cursors:
                scene.cursors = [(x_of(t), t) for t in frame.cursors]
                scene.cursor_text = frame.cursor_text
            for key, low, high in frame.rails:
                tv = next((tv for tv in frame.traces if tv.key == key), None)
                if tv is not None:
                    scene.rails.extend(centre - tv.scale.to_div(v - tv.coupling_mean) * div_px for v in (low, high))
            scene.markers = self._markers(frame, area, centre, div_px)
        scene.header_left_parts = parts
        scene.header_left = _join_status(parts)
        has_samples = any(len(tv.times) for tv in frame.traces)
        if not has_samples and frame.idle_hint:
            scene.idle = frame.idle_hint
        if self._hover is not None and sweep is not None and area.contains(self._hover):
            scene.hover_x = self._hover.x()
            scene.hover = self._hover_text(frame, area)
        return scene

    def _axis_positions(self, labels, every, area):
        div_px = area.height() / VERTICAL_DIVISIONS
        half = VERTICAL_DIVISIONS // 2
        ks = [k for k in range(half, -half - 1, -1) if (k + half) % every == 0]
        return [(area.center().y() - k * div_px, text) for k, text in zip(ks, labels)]

    def _time_positions(self, labels, unit, area):
        metrics = self.fontMetrics()
        placed = []
        for x_div, text in labels:
            x = area.left() + x_div * area.width() / TIME_DIVISIONS
            placed.append([x, text])
        kept = []
        for index, (x, text) in enumerate(placed):
            shown = text + (f" {unit}" if index == len(placed) - 1 else "")
            width = metrics.horizontalAdvance(shown)
            if x - width / 2 < area.left() - 0.5 or x + width / 2 > area.right() + 18:
                continue
            kept.append([x, text, "centre"])
        if kept:
            kept[-1][1] = f"{kept[-1][1]} {unit}"
        return [tuple(item) for item in kept]

    def _state_parts(self, frame):
        if frame.state == "Paused view" and frame.sweep is not None:
            # Two times would be ambiguous: name the view start and the end of the data.
            parts = [f"Paused · view {format_si(frame.sweep.t0, 's', 4)}"]
            if frame.data_end is not None:
                parts.append(f"end {format_si(frame.data_end, 's', 4)}")
            return parts
        if frame.state == "Armed" and frame.next_trigger_wall:
            parts = [f"Armed · next trigger in {frame.next_trigger_wall:.1f} s"]
        else:
            parts = [frame.state]
        if frame.data_end is not None:
            parts.append(f"t {format_si(frame.data_end, 's', 4)}")
        if frame.sim_rate:
            parts.append(format_si(frame.sim_rate, "s/s", 2))
        return parts

    def _markers(self, frame, area, centre, div_px):
        entries = []
        for tv in frame.traces:
            y = centre - tv.scale.to_div(0.0) * div_px
            entries.append((CHANNEL_NUMBERS[tv.key], y, tv.color))
        if frame.trigger_key and frame.trigger_level is not None:
            tv = next((tv for tv in frame.traces if tv.key == frame.trigger_key), None)
            if tv is not None:
                y = centre - tv.scale.to_div(frame.trigger_level - tv.coupling_mean) * div_px
                entries.append(("T", y, tv.color))
        metrics = self.fontMetrics()
        markers = {}
        placed = []     # (left, right, y) of the labels drawn so far
        for name, y, color in sorted(entries, key=lambda item: item[1] if math.isfinite(item[1]) else 0):
            pinned = None
            if not math.isfinite(y) or y < area.top():
                y, pinned = area.top(), "▲"
            elif y > area.bottom():
                y, pinned = area.bottom(), "▼"
            text = name + (pinned or "◄")
            width = metrics.horizontalAdvance(text)
            # The first label sits in the right margin; colliding ones step left by their own
            # width (into the plot), so labels at the same height never overprint.
            x = min(area.right() + 2, self.width() - width - 1)
            for left, right, other_y in sorted(placed, reverse=True):
                if abs(y - other_y) < metrics.height() * 0.8 and x < right + 2 and x + width > left - 2:
                    x = left - 2 - width
            placed.append((x, x + width, y))
            markers[name] = SimpleNamespace(x=x, y=y, pinned=pinned, color=color, text=text)
        return markers

    def _hover_text(self, frame, area):
        sweep = frame.sweep
        t = sweep.t0 + (self._hover.x() - area.left()) / area.width() * (sweep.t1 - sweep.t0)
        stamp = f"t {time_readout(sweep, frame.seconds_per_div, t, 2 if self.compact else 1)}"
        parts = [stamp]
        previous = False
        for tv in sorted(frame.traces, key=lambda tv: {"ch1": 0, "ch2": 1, "math": 2}[tv.key]):
            finite = np.isfinite(tv.raw)
            if not finite.any() or not len(tv.times):
                continue
            times, raw = tv.times[finite], tv.raw[finite]
            value = None
            if times[0] <= t <= times[-1]:
                value = float(np.interp(t, times, raw))
            elif len(tv.ghost_times) and t > times[-1]:
                # Beyond the write point the dimmed trace is the previous complete sweep.
                ghost = np.isfinite(tv.ghost_raw)
                ghost_times, ghost_raw = tv.ghost_times[ghost], tv.ghost_raw[ghost]
                if len(ghost_times) and ghost_times[0] <= t <= ghost_times[-1]:
                    value = float(np.interp(t, ghost_times, ghost_raw))
                    previous = True
            parts.append(f"{CHANNEL_NUMBERS[tv.key]}: {format_si(value, 'V', 4)}")
        if previous:
            parts[0] += " (prev)"
        return " │ ".join(parts)

    # Test hooks ---------------------------------------------------------------
    def axis_label_texts(self):
        return [text for _, text in self._compose().axis]

    def time_label_texts(self):
        return [item[1] for item in self._compose().time]

    def trace_polylines(self):
        return {key: paths for key, _, paths in self._compose().traces}

    def header_texts(self):
        scene = self._compose()
        lines = ["  ".join(text for text, _ in scene.header[0])] if scene.header else []
        if not scene.standalone:
            lines.append(f"{scene.header_left}   {' · '.join(scene.header_right)}")
        return lines

    def painted_status_line(self):
        """(left text, right text) of the status line as paintEvent elides it."""
        scene = self._compose()
        if scene.standalone:
            return "", ""
        metrics = self.fontMetrics()
        left = max(scene.area.left(), 6)
        width = self.width() - left - 4
        if not self.compact:
            segments = scene.header[0] if scene.header else []
            legend_width = sum(metrics.horizontalAdvance(t + "  ") for t, _ in segments)
            width -= min(width * 0.55, legend_width + 12)
        left_text, right_parts = self.status_line_texts(scene.header_left_parts, scene.header_right, width,
                                                        metrics.horizontalAdvance)
        return left_text, " · ".join(right_parts)

    def ghost_polylines(self):
        return {key: paths for key, _, paths in self._compose().ghosts}

    def badge_texts(self):
        return list(self._compose().badges)

    def marker_positions(self):
        return {name: (m.x, m.y, m.pinned is not None) for name, m in self._compose().markers.items()}

    def hover_text(self):
        return self._compose().hover or ""

    # Painting -----------------------------------------------------------------
    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#333333"))
        scene = self._compose()
        area = scene.area
        if area.width() <= 0 or area.height() <= 0:
            return
        metrics = painter.fontMetrics()
        painter.fillRect(area, QColor("#2d2d2d"))
        painter.setPen(QColor("#444444"))
        for division in range(1, VERTICAL_DIVISIONS):
            y = area.top() + division * area.height() / VERTICAL_DIVISIONS
            painter.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
        for division in range(1, TIME_DIVISIONS):
            x = area.left() + division * area.width() / TIME_DIVISIONS
            painter.drawLine(QPointF(x, area.top()), QPointF(x, area.bottom()))
        painter.setPen(QColor("#5a5a5a"))
        painter.drawLine(QPointF(area.left(), area.center().y()), QPointF(area.right(), area.center().y()))
        painter.drawLine(QPointF(area.center().x(), area.top()), QPointF(area.center().x(), area.bottom()))
        painter.setPen(QColor("#929292"))
        painter.drawRect(area)
        # Traces
        painter.save()
        painter.setClipRect(area.adjusted(-1, -1, 1, 1))
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        for y in scene.rails:
            if math.isfinite(y) and area.top() <= y <= area.bottom():
                pen = QPen(QColor("#e06c75"))
                pen.setStyle(Qt.PenStyle.DashLine)
                painter.setPen(pen)
                painter.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
        for key, color, paths in scene.ghosts:
            # The previous complete sweep beyond the write point of a sweep still being drawn.
            faded = QColor(color)
            faded.setAlpha(80)
            painter.setPen(QPen(faded, 1.0))
            for path in paths:
                painter.drawPolyline(QPolygonF([QPointF(x, y) for x, y in path.tolist()]))
        for key, color, paths in scene.traces:
            pen = QPen(QColor(color))
            pen.setWidthF(1.3 if key == self.active_key else 1.0)
            painter.setPen(pen)
            for path in paths:
                painter.drawPolyline(QPolygonF([QPointF(x, y) for x, y in path.tolist()]))
        painter.restore()
        # Gutter labels in the active channel's colour
        painter.setPen(QColor(scene.axis_color))
        for y, text in scene.axis:
            label = QRectF(2, y - metrics.height() / 2, area.left() - 6, metrics.height())
            painter.drawText(label, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, text)
        painter.setPen(QColor("#c8c8c8"))
        baseline = area.bottom() + metrics.ascent() + 3
        for x, text, align in scene.time:
            width = metrics.horizontalAdvance(text)
            left = x if align == "left" else x - width if align == "right" else x - width / 2
            painter.drawText(QPointF(left, baseline), text)
        # Markers: trigger time, stop, edits, cursors, channel references
        if scene.trigger_x is not None:
            painter.setPen(QColor("#e8e8e8"))
            painter.drawText(QPointF(scene.trigger_x - metrics.horizontalAdvance("▼") / 2,
                                     area.top() + metrics.ascent() - 2), "▼")
        if scene.stop_x is not None:
            pen = QPen(QColor("#e05555"))
            pen.setStyle(Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.drawLine(QPointF(scene.stop_x, area.top()), QPointF(scene.stop_x, area.bottom()))
            painter.drawText(QPointF(scene.stop_x + 3, area.top() + metrics.ascent() + 2), "✕")
        painter.setPen(QColor("#d7ba7d"))
        for x in scene.edits:
            painter.drawLine(QPointF(x, area.bottom() - 5), QPointF(x, area.bottom()))
        for index, (x, _) in enumerate(scene.cursors):
            pen = QPen(QColor("#9fd3a8"))
            pen.setStyle(Qt.PenStyle.DotLine)
            painter.setPen(pen)
            painter.drawLine(QPointF(x, area.top()), QPointF(x, area.bottom()))
            painter.fillRect(QRectF(x - 4, area.top(), 8, 6), QColor("#9fd3a8"))
            painter.drawText(QPointF(x + 3, area.top() + metrics.ascent() + 6), "AB"[index])
        if scene.cursor_text:
            text = metrics.elidedText(scene.cursor_text, Qt.TextElideMode.ElideLeft, int(area.width() - 8))
            width = metrics.horizontalAdvance(text) + 8
            box = QRectF(area.right() - width - 2, area.top() + metrics.height() + 6, width, metrics.height() + 2)
            painter.fillRect(box, QColor(30, 30, 30, 210))
            painter.setPen(QColor("#9fd3a8"))
            painter.drawText(box.adjusted(4, 0, 0, 0), Qt.AlignmentFlag.AlignVCenter, text)
        for marker in scene.markers.values():
            painter.setPen(QColor(marker.color))
            painter.drawText(QPointF(marker.x, marker.y + metrics.ascent() / 2 - 1), marker.text)
        # Badge band (translucent, bottom of the plot; no layout change)
        if scene.badges:
            band = QRectF(area.left() + 1, area.bottom() - metrics.height() - 3, area.width() - 2, metrics.height() + 2)
            painter.fillRect(band, QColor(60, 45, 20, 200))
            painter.setPen(QColor("#f0c674"))
            text = metrics.elidedText(" · ".join(scene.badges), Qt.TextElideMode.ElideRight, int(band.width() - 6))
            painter.drawText(band.adjusted(3, 0, -3, 0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)
        self._paint_header(painter, scene, metrics)
        if scene.idle:
            painter.setPen(QColor("#9a9a9a"))
            painter.drawText(area, Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, scene.idle)
        if scene.hover_x is not None:
            painter.setPen(QColor(220, 220, 220, 110))
            painter.drawLine(QPointF(scene.hover_x, area.top()), QPointF(scene.hover_x, area.bottom()))
            text = metrics.elidedText(scene.hover, Qt.TextElideMode.ElideRight, int(area.width() - 8))
            box = QRectF(area.left() + 2, area.top() + 2, metrics.horizontalAdvance(text) + 8, metrics.height() + 2)
            painter.fillRect(box, QColor(30, 30, 30, 210))
            painter.setPen(QColor("#f2f2f2"))
            painter.drawText(box.adjusted(4, 0, 0, 0), Qt.AlignmentFlag.AlignVCenter, text)

    def _paint_header(self, painter, scene, metrics):
        area = scene.area
        left = max(area.left(), 6)
        width = self.width() - left - 4
        segments = scene.header[0] if scene.header else []
        if scene.standalone:
            painter.setPen(QColor("#dedede"))
            text = "  ".join(t for t, _ in segments)
            painter.drawText(QPointF(left, area.top() - 5), text)
            return
        right_parts = list(scene.header_right)
        left_parts = list(scene.header_left_parts)
        if self.compact:
            y1 = metrics.ascent()
            y2 = y1 + metrics.lineSpacing()
            self._paint_legend(painter, segments, left, y1, width, metrics)
            self._paint_status_line(painter, left_parts, right_parts, left, y2, width, metrics)
        else:
            y = area.top() - 5
            legend_width = sum(metrics.horizontalAdvance(t + "  ") for t, _ in segments)
            self._paint_legend(painter, segments, left, y, min(width * 0.55, legend_width + 4), metrics)
            start = left + min(width * 0.55, legend_width + 12)
            self._paint_status_line(painter, left_parts, right_parts, start, y, width - (start - left), metrics)

    def _paint_legend(self, painter, segments, left, y, width, metrics):
        texts = [t for t, _ in segments]
        def total(items):
            return sum(metrics.horizontalAdvance(t) for t in items) + 10 * max(0, len(items) - 1)
        if total(texts) > width:
            texts = [_elide_legend(t, 6) for t in texts]
        if total(texts) > width:
            texts = [_drop_name(t) for t in texts]
        x = left
        for text, (_, color) in zip(texts, segments):
            painter.setPen(QColor(color))
            painter.drawText(QPointF(x, y), text)
            x += metrics.horizontalAdvance(text) + 10

    @staticmethod
    def status_line_texts(left_parts, right_parts, width, advance):
        """Elide the status line to `width` (§3.1): drop the rate, then the trigger text, then
        the data-end time; time/div and its 'whole run'/'+t0' context stay, then elide."""
        left_parts, right_parts = list(left_parts), list(right_parts)

        def fits():
            return advance(_join_status(left_parts)) + advance(" · ".join(right_parts)) + 12 <= width

        while not fits():
            if len(right_parts) > 2:
                right_parts.pop()
            elif any(kind == "trigger" for _, kind in left_parts):
                left_parts = [part for part in left_parts if part[1] != "trigger"]
            elif len(right_parts) > 1:
                right_parts.pop()
            elif len(left_parts) > 1 and any(kind == "context" and text.startswith("+") for text, kind in left_parts):
                left_parts = [part for part in left_parts if not (part[1] == "context" and part[0].startswith("+"))]
            else:
                break
        return _join_status(left_parts), right_parts

    def _paint_status_line(self, painter, left_parts, right_parts, left, y, width, metrics):
        left_text, right_parts = self.status_line_texts(left_parts, right_parts, width, metrics.horizontalAdvance)
        right = " · ".join(right_parts)
        room = width - metrics.horizontalAdvance(left_text) - 12
        if metrics.horizontalAdvance(right) > room:
            right = metrics.elidedText(right, Qt.TextElideMode.ElideRight, int(max(0, room)))
        painter.setPen(QColor("#c8c8c8"))
        painter.drawText(QPointF(left, y), left_text)
        painter.drawText(QPointF(left + width - metrics.horizontalAdvance(right) - 2, y), right)

    # Mouse ----------------------------------------------------------------------
    def _marker_at(self, position):
        """'ch1'/'ch2'/'math' for a 0 V marker, 'T' for the trigger-level marker, else None."""
        if self.frame is None:
            return None
        best, distance = None, math.inf
        for name, marker in self._compose().markers.items():
            if abs(position.y() - marker.y) <= 8 and marker.x - 4 <= position.x() <= marker.x + 18:
                # Staggered markers overlap: take the one whose glyph centre is nearest.
                gap = abs(position.x() - (marker.x + 5)) + abs(position.y() - marker.y)
                if gap < distance:
                    best, distance = name, gap
        if best is None:
            return None
        return "T" if best == "T" else {"1": "ch1", "2": "ch2", "M": "math"}[best]

    def _cursor_at(self, position):
        if self.frame is None or not self.frame.cursors:
            return None
        area = self.plot_area()
        if position.y() > area.top() + 14:
            return None
        for index, (x, _) in enumerate(self._compose().cursors):
            if abs(position.x() - x) <= 6:
                return index
        return None

    def _trigger_marker_at(self, position):
        scene = self._compose()
        if scene.trigger_x is None:
            return False
        area = scene.area
        return abs(position.x() - scene.trigger_x) <= 7 and area.top() - 4 <= position.y() <= area.top() + 14

    def mousePressEvent(self, event):
        position = event.position()
        if event.button() == Qt.MouseButton.LeftButton:
            if self._on_voltage_axis(position):
                scale = self.scales[self.active_key]
                if scale.auto:
                    self.set_auto_voltage(False)
                self._drag = ("gutter", position.y(), scale.volts_per_div)
                self.setCursor(Qt.CursorShape.SizeVerCursor)
                event.accept()
                return
            key = self._marker_at(position)
            if key == "T":
                self._drag = ("level", self.frame.trigger_key)
                event.accept()
                return
            if key is not None:
                self._drag = ("marker", key, position.y(), self.scales[key].position_div)
                event.accept()
                return
            cursor = self._cursor_at(position)
            if cursor is not None:
                self._drag = ("cursor", cursor)
                event.accept()
                return
            if self._trigger_marker_at(position):
                self._drag = ("pretrigger",)
                event.accept()
                return
            if self.plot_area().contains(position):
                self.plot_clicked.emit()
                if self.pan_enabled:
                    self._drag = ("pan", position.x())
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        position = event.position()
        drag = self._drag
        if drag is not None and drag[0] == "gutter":
            steps = int((position.y() - drag[1]) / GUTTER_DETENT_PX)
            vdiv = step_125(drag[2], steps)
            vdiv = max(1e-9, min(max(100.0, drag[2]), vdiv))
            scale = self.scales[self.active_key]
            if vdiv != scale.volts_per_div:
                scale.volts_per_div = vdiv
                self.scale_changed.emit(self.active_key)
                self.update()
            event.accept()
            return
        if drag is not None and drag[0] == "marker":
            key, start, origin = drag[1], drag[2], drag[3]
            div_px = self.plot_area().height() / VERTICAL_DIVISIONS
            scale = self.scales[key]
            if scale.auto:
                if key == self.active_key:
                    self.set_auto_voltage(False)
                else:
                    scale.auto = False
            scale.position_div = max(-100.0, min(100.0, origin - (position.y() - start) / div_px))
            self.scale_changed.emit(key)
            self.update()
            event.accept()
            return
        if drag is not None and drag[0] == "cursor" and self.frame is not None and self.frame.sweep is not None:
            area = self.plot_area()
            sweep = self.frame.sweep
            fraction = max(0.0, min(1.0, (position.x() - area.left()) / area.width()))
            if self.cursors is not None:
                self.cursors[drag[1]] = sweep.t0 + fraction * (sweep.t1 - sweep.t0) - sweep.t_ref
                self.cursor_moved.emit()
            event.accept()
            return
        if drag is not None and drag[0] == "level" and self.frame is not None:
            tv = next((tv for tv in self.frame.traces if tv.key == drag[1]), None)
            if tv is not None:
                area = self.plot_area()
                division = (area.center().y() - position.y()) / (area.height() / VERTICAL_DIVISIONS)
                self.level_dragged.emit(float(tv.scale.from_div(division) + tv.coupling_mean))
            event.accept()
            return
        if drag is not None and drag[0] == "pretrigger":
            area = self.plot_area()
            divisions = max(0.0, min(float(TIME_DIVISIONS), (position.x() - area.left()) / area.width() * TIME_DIVISIONS))
            self.pretrigger_dragged.emit(round(divisions * 2) / 2)
            event.accept()
            return
        if drag is not None and drag[0] == "pan":
            dx = position.x() - drag[1]
            self._drag = ("pan", position.x())
            if dx:
                self.pan_requested.emit(dx)
            event.accept()
            return
        self._hover = position if self.plot_area().contains(position) else None
        self.setCursor(Qt.CursorShape.SizeVerCursor if self._on_voltage_axis(position)
                       else Qt.CursorShape.ArrowCursor)
        self.update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._drag is not None:
            self._drag = None
            self.setCursor(Qt.CursorShape.SizeVerCursor if self._on_voltage_axis(event.position())
                           else Qt.CursorShape.ArrowCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._on_voltage_axis(event.position()):
            self.set_auto_voltage(True)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event):
        steps = 1 if event.angleDelta().y() < 0 else -1 if event.angleDelta().y() > 0 else 0
        if not steps:
            return super().wheelEvent(event)
        position = event.position()
        if self._on_voltage_axis(position):
            scale = self.scales[self.active_key]
            if scale.auto:
                self.set_auto_voltage(False)
            scale.volts_per_div = max(1e-9, min(max(100.0, scale.volts_per_div), step_125(scale.volts_per_div, steps)))
            self.scale_changed.emit(self.active_key)
            self.update()
            event.accept()
            return
        if self.plot_area().contains(position) and self.frame is not None:
            self.wheel_time.emit(steps)
            event.accept()
            return
        super().wheelEvent(event)

    def leaveEvent(self, event):
        if self._drag is None:
            self.unsetCursor()
        self._hover = None
        self.update()
        super().leaveEvent(event)


def _join_status(parts):
    """'200 µs/div Sync  whole run 20.1 ms' from (text, kind) parts."""
    text = ""
    for value, kind in parts:
        if not text:
            text = value
        else:
            text += (" " if kind == "trigger" else "  ") + value
    return text


def _signed(value, absolute=False):
    if value is None or not math.isfinite(value):
        return "—"
    magnitude = abs(value)
    digits = 4
    whole = math.floor(math.log10(magnitude)) + 1 if magnitude >= 1 else 1
    text = f"{magnitude:.{max(0, digits - whole)}f}"
    if absolute:
        return (MINUS if value < 0 else "") + text
    return (MINUS if value < 0 else "+") + text


def _elide_legend(text, keep):
    # "■1 amp_left 100 mV" → "■1 amp…ft 100 mV"
    parts = text.split(" ")
    if len(parts) < 4 or len(parts[1]) <= keep:
        return text
    name = parts[1]
    head = (keep - 1) // 2 + 1
    tail = keep - 1 - head + 1
    parts[1] = name[:head] + "…" + name[-tail:] if tail > 0 else name[:head] + "…"
    return " ".join(parts)


def _drop_name(text):
    parts = text.split(" ")
    if len(parts) >= 4:
        return " ".join([parts[0]] + parts[2:])
    return text


# --------------------------------------------------------------------------- oscilloscope

TIME_DIV_VALUES = ladder_values(1e-9, 10.0)
VOLT_DIV_VALUES = ladder_values(1e-9, 100.0)
START_MODES = (("Automatic", "auto"), ("Settled bias (DC op point)", "dc"), ("Power-on (all at 0 V)", "zero"))
TRIGGER_ITEMS = (("Sync", ("sync", 1)), ("CH1 ↑", ("ch1", 1)), ("CH1 ↓", ("ch1", -1)),
                 ("CH2 ↑", ("ch2", 1)), ("CH2 ↓", ("ch2", -1)))


def _integrator_choice(integrator):
    if integrator is None:
        integrator = os.environ.get("CIRCUITLAB_SCOPE_INTEGRATOR", "bdf2")
    integrator = str(integrator).strip().lower()
    return integrator if integrator in {"be", "bdf2"} else "bdf2"


class Oscilloscope(QWidget):
    run_state_changed = Signal(str)

    def __init__(self, *, compact=False, integrator=None):
        super().__init__()
        self.compact = compact
        self.integrator = _integrator_choice(integrator)
        self.circuit = None
        self.simulation = None
        self.frequency = None
        self._frequency_error = False    # set_circuit reported the circuit's AC frequency as unusable
        self.stimulus = Stimulus()
        self._signature = None
        self.closed = False
        self.parked = False
        self.sweep_dialog = None
        self._resume_after_park = False
        self._resume_after_restamp = False
        self._timer_driven = False
        self._last_render = 0.0
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="waveform")
        self.pending = None
        self.buffer = SampleBuffer()
        self.history = HistoryView(self.buffer)
        self.stop_batch = BatchControl()
        self.budget = BudgetController()
        self._last_tick = None
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.setInterval(FRAME_INTERVAL_MS)
        self.timer.timeout.connect(self.advance)
        self.refresh_timer = QTimer(self)
        self.refresh_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.refresh_timer.setSingleShot(True)
        self.refresh_timer.setInterval(REFRESH_POLL_MS)
        self.refresh_timer.timeout.connect(self.refresh_simulation)
        self.timebase = Timebase()
        self.trigger = TriggerSettings(source="ch1")
        self.trig_state = TriggerState()
        self.step_auto = True
        self._pending_step = None
        self.stop_time = None
        self.manual_view = None      # (t0, span, whole_run) while paused
        self.sim_rate = None
        self._rate_mark = None
        self.notes = []
        self.edit_times = []
        self.frame = None
        self._sweep = None
        self._remember = {}
        self._extra_nets = []
        self._force_fit = set(CHANNEL_COLORS)
        self._ac_means = {}
        self._couplings = {key: "dc" for key in CHANNEL_COLORS}
        self._state_override = None
        self._level_before_sync = LEVEL_AUTO
        self._in_update = False
        self._measurements = {}
        self._relation = None
        self._rails = []
        self.start_note = ""
        self.same_vdiv = False
        self.probe_armed = False
        self.realtime = False
        self._wall_start = None
        self.active_key = "ch1"
        self._build_controls()
        self._build_layout()
        self._build_menu()
        self._connect()
        self._apply_channels(force=True)
        self.update_frame()
        self.hide()

    # Construction -------------------------------------------------------------
    def _build_controls(self):
        self.setStyleSheet(LOCAL_SHEET)
        self.waveform = Waveform()
        self.waveform.compact = self.compact
        self.run = _tool("Run", "Run, pause or resume the simulation.")
        self.reset = _tool("Restart", "Restart the simulation from t = 0 with the current start mode and initial conditions")
        self.single = _tool("Single", "Capture one triggered sweep, then pause.")
        self.autoset = _tool("Autoset", "Fit every channel, choose time/div from the stimulus or CH1's period, "
                                        "and trigger on Sync or CH1 ↑. Never restarts the run.")
        self.menu_button = _tool("⋯", "More: trigger mode and position, history, export, Advanced…")
        self.menu_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        # Channels
        self.channel_buttons = {}
        self.channel_group = QButtonGroup(self)
        self.channel_group.setExclusive(True)
        for key, text in CHANNEL_NUMBERS.items():
            chip = _tool(text, {"ch1": "Edit CH1", "ch2": "Edit CH2", "math": "Edit Math"}[key], checkable=True)
            chip.setFixedWidth(22)
            self.channel_buttons[key] = chip
            self.channel_group.addButton(chip)
        self.channel_buttons["ch1"].setChecked(True)
        self.node = QComboBox()
        self.node.setToolTip("CH1 probe: the net plotted in blue.")
        self.node2 = QComboBox()
        self.node2.setToolTip("CH2 probe: the net plotted in orange, or Off.")
        self.node2.addItem("Off", None)
        self.math_mode = QComboBox()
        self.math_mode.setToolTip("Math trace computed per sample from CH1 and CH2.")
        self.math_mode.addItem("Off", None)
        for data, text in MATH_MODES.items():
            self.math_mode.addItem(text, data)
        self.selector = QStackedWidget()
        # Row B is the widest compact row; 3-character minimums keep it under 300 px with
        # Segoe UI 9 while the combos still grow to show full names when there is room.
        for combo in (self.node, self.node2, self.math_mode):
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(3)
            self.selector.addWidget(combo)
        self.selector.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.volts_per_div = QComboBox()
        for value in VOLT_DIV_VALUES:
            self.volts_per_div.addItem(format_125(value, "V"), value)
        self.volts_per_div.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.volts_per_div.setMinimumContentsLength(3)
        self.volts_per_div.setToolTip("Volts per division for the active channel (sets it to manual).")
        self.auto_voltage = _tool("Fit", "Auto vertical scale for the active channel", checkable=True)
        self.auto_voltage.setChecked(True)
        self.coupling = _tool("AC", "AC coupling: remove the active channel's mean from the display. "
                                    "Measurements and the trigger always use DC values.", checkable=True)
        # Horizontal & trigger
        self.time_div = QComboBox()
        for value in TIME_DIV_VALUES:
            self.time_div.addItem(format_125(value, "s"), value)
        self.time_div.setToolTip("Time per division")
        self.time_div.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.time_div.setMinimumContentsLength(4)
        self.trigger_source = QComboBox()
        self.trigger_source.setToolTip("Trigger source: Sync locks to the circuit's AC/pulse source; "
                                       "CH1/CH2 trigger on an interpolated edge.")
        self.trigger_source.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.trigger_source.setMinimumContentsLength(4)
        self.trigger_level = LevelSpinBox()
        self.trigger_level.setToolTip("Trigger level at the node, before AC coupling")
        self.trigger_level.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.trigger_level.setMinimumWidth(40)
        self.trigger_level.auto_level = lambda: self._resolved_level
        self._resolved_level = None
        # Readouts
        self.measurements = QLabel()
        self.measurements.setTextFormat(Qt.TextFormat.RichText)
        self.measurements.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.status = QLabel()
        self.status.setStyleSheet("color: #9a9a9a;")
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.message = QLabel()
        self.message.setWordWrap(True)
        self.message.setStyleSheet("color: #f0a0a0;")
        self.message.hide()
        # Advanced
        self.start_mode = QComboBox()
        for text, data in START_MODES:
            self.start_mode.addItem(text, data)
        self.start_mode.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.start_mode.setMinimumContentsLength(6)
        self.start_mode.setToolTip("Automatic: settled DC bias when the circuit has an AC or pulse source, "
                                   "power-on (all at 0 V) otherwise. Applies at Restart.")
        self.step = QDoubleSpinBox()
        self.step.setDecimals(6)
        self.step.setRange(0.000001, 1e11)
        self.step.setValue(10)
        self.step.setKeyboardTracking(False)
        self.step.setMinimumWidth(0)
        self.step.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._step_scale = 1e-6
        self._step_seconds = 10 * self._step_scale
        self.time_unit = QComboBox()
        for unit, scale in (("ns", 1e-9), ("µs", 1e-6), ("ms", 1e-3), ("s", 1.0)):
            self.time_unit.addItem(unit, scale)
        self.time_unit.setCurrentIndex(1)
        self.time_unit.setFixedWidth(58)
        self.time_unit.setToolTip("Solver step unit. Changing units keeps the same physical time step.")
        self.step.setToolTip("Solver step: interval between simulated samples, in the selected unit. "
                             "Editing it turns off 'from timebase'.")
        self.waveform.set_time_unit("µs", self._step_scale)
        self.step_auto = True
        self.step_auto_box = QCheckBox("from timebase")
        self.step_auto_box.setChecked(True)
        self.step_auto_box.setToolTip("Derive the solver step from the stimulus and time/div.")
        self.initial = QComboBox()
        self.initial.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.initial.setMinimumContentsLength(5)
        self.voltage = QDoubleSpinBox()
        self.voltage.setRange(-100, 100)
        self.voltage.setSuffix(" V")
        self.voltage.setKeyboardTracking(False)
        for control in (self.initial, self.voltage):
            control.setToolTip("Initial conditions apply after Restart; changing them does not interrupt a running circuit.")
        self.show_internal = QCheckBox("Show generated (@) nets")
        self.speed = QComboBox()
        self.speed.addItem("Max", False)
        self.speed.addItem("Real time", True)
        self.speed.setToolTip("Max runs the solver as fast as the budget allows; Real time caps simulated time at wall time.")

    def _row(self, *widgets, stretch=None):
        row = QHBoxLayout()
        row.setSpacing(3)
        row.setContentsMargins(0, 0, 0, 0)
        for index, widget in enumerate(widgets):
            if widget is None:
                row.addStretch()
            elif isinstance(widget, str):
                row.addWidget(QLabel(widget))
            else:
                row.addWidget(widget, (stretch or {}).get(index, 0))
        return row

    def _build_layout(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        chips = [self.channel_buttons[k] for k in CHANNEL_NUMBERS]
        if self.compact:
            self.setMinimumWidth(COMPACT_MIN_WIDTH)
            self.row_a =self._row(self.run, self.reset, self.single, self.autoset, None, self.menu_button)
            self.row_b = self._row(*chips, self.selector, self.volts_per_div, self.auto_voltage, self.coupling,
                                   stretch={3: 1})
            self.row_c_widget = QWidget()
            row_c = self._row(self.time_div, self.trigger_source, self.trigger_level, stretch={0: 3, 1: 2, 2: 3})
            self.row_c_widget.setLayout(row_c)
            layout.addLayout(self.row_a)
            layout.addLayout(self.row_b)
            layout.addWidget(self.row_c_widget)
            self.advanced = QFrame(self)
            self.advanced.setObjectName("scopeAdvanced")
            self.advanced.setAutoFillBackground(True)
            box = QVBoxLayout(self.advanced)
            box.setContentsMargins(6, 6, 6, 6)
            box.setSpacing(4)
            box.addLayout(self._row("Start", self.start_mode, stretch={1: 1}))
            box.addLayout(self._row("Solver step", self.step, self.time_unit, stretch={1: 1}))
            box.addLayout(self._row(self.step_auto_box, None, "Speed", self.speed))
            box.addLayout(self._row("Initial capacitor", self.initial, self.voltage, stretch={1: 1}))
            box.addLayout(self._row(self.show_internal, None))
            self.advanced.hide()
            self.status.hide()
        else:
            row = self._row(self.run, self.reset, self.single, self.autoset, *chips, self.selector,
                            self.volts_per_div, self.auto_voltage, self.coupling, self.time_div,
                            self.trigger_source, self.trigger_level, self.menu_button, stretch={7: 1})
            self.trigger_level.setMinimumWidth(80)
            layout.addLayout(row)
            self.advanced = QWidget()
            box = QVBoxLayout(self.advanced)
            box.setContentsMargins(0, 0, 0, 0)
            box.setSpacing(3)
            box.addLayout(self._row("Start", self.start_mode, "Solver step", self.step, self.time_unit,
                                    self.step_auto_box, "Speed", self.speed, stretch={3: 1}))
            box.addLayout(self._row("Initial capacitor", self.initial, self.voltage, self.show_internal, None))
            layout.addWidget(self.advanced)
        layout.addWidget(self.waveform, 1)
        layout.addWidget(self.measurements)
        metrics = self.measurements.fontMetrics()
        if self.compact:
            self.measurements.setFixedHeight(2 * metrics.lineSpacing() + 4)
        else:
            self.measurements.setFixedHeight(metrics.lineSpacing() + 4)
        layout.addWidget(self.status)
        layout.addWidget(self.message)
        self.ensurePolished()
        width = max(self.run.fontMetrics().horizontalAdvance(text) for text in ("Run", "Pause", "Resume"))
        self.run.setFixedWidth(width + 14)
        self.update_minimum_width()

    def update_minimum_width(self):
        """Compact: never narrower than the control rows need, so no control is clipped."""
        if not self.compact:
            return self.minimumWidth()
        layout = self.layout()
        layout.invalidate()
        width = max(COMPACT_MIN_WIDTH, layout.minimumSize().width())
        if width != self.minimumWidth():
            self.setMinimumWidth(width)
        return width

    def _build_menu(self):
        self.menu = QMenu(self)
        self.menu_button.setMenu(self.menu)
        mode_menu = self.menu.addMenu("Trigger mode")
        group = QActionGroup(self)
        self.trigger_mode_actions = {}
        for key, text in (("auto", "Auto"), ("normal", "Normal")):
            action = mode_menu.addAction(text)
            action.setCheckable(True)
            group.addAction(action)
            action.triggered.connect(lambda _=False, key=key: self.set_trigger_mode(key))
            self.trigger_mode_actions[key] = action
        self.trigger_mode_actions["auto"].setChecked(True)
        position_menu = self.menu.addMenu("Trigger position")
        group = QActionGroup(self)
        self.position_actions = {}
        for value, text in ((DEFAULT_PRETRIGGER_DIV, "Left (1 div)"), (CENTRE_PRETRIGGER_DIV, "Centre (5 div)")):
            action = position_menu.addAction(text)
            action.setCheckable(True)
            group.addAction(action)
            action.triggered.connect(lambda _=False, value=value: self.set_trigger_position(value))
            self.position_actions[value] = action
        self.position_actions[DEFAULT_PRETRIGGER_DIV].setChecked(True)
        self.advanced_action = self.menu.addAction("Advanced…")
        self.advanced_action.setCheckable(True)
        self.advanced_action.setVisible(self.compact)
        self.advanced_action.toggled.connect(self.set_advanced_visible)
        self.fit_all_action = self.menu.addAction("Fit all channels")
        self.fit_all_action.triggered.connect(self.fit_all)
        self.same_vdiv_action = self.menu.addAction("Same V/div")
        self.same_vdiv_action.setCheckable(True)
        self.same_vdiv_action.toggled.connect(self.set_same_vdiv)
        self.menu.addSeparator()
        self.whole_run_action = self.menu.addAction("Show whole run")
        self.whole_run_action.triggered.connect(self.show_whole_run)
        self.latest_action = self.menu.addAction("Back to latest")
        self.latest_action.triggered.connect(self.back_to_latest)
        self.cursor_action = self.menu.addAction("Cursors")
        self.cursor_action.setCheckable(True)
        self.cursor_action.toggled.connect(self.set_cursors)
        self.probe_action = self.menu.addAction("Probe a wire for CH1")
        self.probe_action.setCheckable(True)
        self.probe_action.toggled.connect(self._arm_probe)
        self.sweep_action = self.menu.addAction("Frequency sweep (Bode)…")
        self.sweep_action.triggered.connect(self.open_frequency_sweep)
        self.menu.addSeparator()
        self.export_action = self.menu.addAction("Export CSV…")
        self.export_action.triggered.connect(self._export_dialog)
        self.copy_image_action = self.menu.addAction("Copy image")
        self.copy_image_action.triggered.connect(self.copy_image)
        self.save_image_action = self.menu.addAction("Save image…")
        self.save_image_action.triggered.connect(self._save_image_dialog)
        self.menu.aboutToShow.connect(self._update_menu)

    def _connect(self):
        self.run.clicked.connect(self.toggle)
        self.reset.clicked.connect(self.restart)
        self.single.clicked.connect(self.single_capture)
        self.autoset.clicked.connect(self.autoset_now)
        self.channel_group.buttonClicked.connect(self._chip_clicked)
        self.node.currentIndexChanged.connect(self.show_node)
        self.node2.currentIndexChanged.connect(self._node2_changed)
        self.math_mode.currentIndexChanged.connect(self._math_changed)
        self.volts_per_div.currentIndexChanged.connect(self._vdiv_chosen)
        self.auto_voltage.toggled.connect(self.waveform.set_auto_voltage)
        self.waveform.voltage_auto_changed.connect(self._auto_changed)
        self.waveform.scale_changed.connect(self._scale_dragged)
        self.waveform.pan_requested.connect(self.pan)
        self.waveform.plot_clicked.connect(lambda: self.set_advanced_visible(False))
        self.waveform.wheel_time.connect(self._wheel_time)
        self.waveform.cursor_moved.connect(lambda: self.update_frame(reselect=False))
        self.waveform.level_dragged.connect(self._level_dragged)
        self.waveform.pretrigger_dragged.connect(self.set_trigger_position)
        self.coupling.toggled.connect(self._coupling_toggled)
        self.time_div.currentIndexChanged.connect(self._time_div_chosen)
        self.trigger_source.currentIndexChanged.connect(self._trigger_source_chosen)
        self.trigger_level.valueChanged.connect(self._trigger_level_changed)
        self.step.valueChanged.connect(self.change_step)
        self.time_unit.currentIndexChanged.connect(self.change_time_unit)
        self.step_auto_box.toggled.connect(self._step_auto_toggled)
        self.show_internal.toggled.connect(self._show_internal_toggled)
        self.speed.currentIndexChanged.connect(lambda *_: setattr(self, "realtime", bool(self.speed.currentData())))
        _select_data(self.time_div, self.timebase.seconds_per_div)
        self._refresh_trigger_items()

    def open_frequency_sweep(self):
        """Show the Bode plot window for the current circuit, starting from the scope's channels."""
        from circuitlab.viewer.frequency_sweep import FrequencySweepDialog
        if self.sweep_dialog is None:
            self.sweep_dialog = FrequencySweepDialog(self.window())
        self.sweep_dialog.set_circuit(self.circuit, self._channel_node("ch1"), self._channel_node("ch2"))
        self.sweep_dialog.show()
        self.sweep_dialog.raise_()
        self.sweep_dialog.activateWindow()
        return self.sweep_dialog

    @property
    def history_nodes(self):
        """Column order of `history` items (the ring's solver nodes)."""
        return self.buffer.nodes

    # Visibility -------------------------------------------------------------------
    def update_visibility(self):
        circuit = self.circuit
        supported = circuit is not None and circuit.mode in {"dc", "ac", "mixed"} and bool(circuit.components or circuit.behavior)
        self.setVisible(supported or self.parked)
        return supported

    def _foreground(self):
        if not self.isVisible():
            return False
        window = self.window()
        return not (window.windowState() & Qt.WindowState.WindowMinimized)

    def showEvent(self, event):
        super().showEvent(event)
        # A parent's style sheet or font (applied after construction) changes the rows' widths.
        self.update_minimum_width()
        if self.timer.isActive() and self.timer.interval() != FRAME_INTERVAL_MS:
            self.timer.setInterval(FRAME_INTERVAL_MS)
            self._last_tick = None
        self.update_frame(reselect=False)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.compact and self.advanced.isVisible():
            self._place_advanced()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self.compact and self.advanced.isVisible():
            self.set_advanced_visible(False)
            event.accept()
            return
        super().keyPressEvent(event)

    def set_advanced_visible(self, visible):
        """Show the compact Advanced overlay (no-op in the non-compact layout)."""
        if not self.compact:
            return
        visible = bool(visible) and not self.closed
        if visible:
            self._place_advanced()
            self.advanced.show()
            self.advanced.raise_()
            self.advanced.layout().activate()
        else:
            self.advanced.hide()
        with QSignalBlocker(self.advanced_action):
            self.advanced_action.setChecked(visible)

    def _place_advanced(self):
        top = self.row_c_widget.geometry().bottom() + 2
        height = self.advanced.sizeHint().height()
        self.advanced.setGeometry(0, top, max(self.width(), self.advanced.minimumSizeHint().width()), height)
        self.advanced.layout().activate()

    # Step and units -------------------------------------------------------------
    def step_seconds(self):
        """Return canonical seconds, independent of the chosen display unit."""
        return self._step_seconds

    def _set_step_seconds(self, seconds):
        # Keep the physical value independently of decimal display rounding.
        # Unit-only changes must not restamp a running solver by a few ULPs.
        self._step_seconds = min(100000.0, max(1e-12, seconds))
        with QSignalBlocker(self.step):
            self.step.setValue(self._step_seconds / self._step_scale)

    def change_time_unit(self, *_):
        """Convert the step display and standalone axis, leaving simulation/history untouched."""
        self._step_scale = self.time_unit.currentData()
        with QSignalBlocker(self.step):
            self.step.setDecimals((3, 6, 9, 12)[self.time_unit.currentIndex()])
            self.step.setRange(1e-12 / self._step_scale, 100000 / self._step_scale)
            self.step.setValue(self._step_seconds / self._step_scale)
        self.waveform.set_time_unit(self.time_unit.currentText(), self._step_scale)

    def change_step(self, *_):
        """A user edit of the Solver step: manual step, restamped between batches."""
        self._step_seconds = self.step.value() * self._step_scale
        self._pending_step = None
        if self.step_auto:
            self.step_auto = False
            with QSignalBlocker(self.step_auto_box):
                self.step_auto_box.setChecked(False)
        if self.simulation is not None:
            self.stop_batch.set()
            self.refresh_simulation()
        self.update_frame(reselect=False)

    def _step_auto_toggled(self, checked):
        self.step_auto = bool(checked)
        if checked:
            self._rederive_step()
        self.update_frame(reselect=False)

    def _rederive_step(self):
        """Apply the auto step now (running or idle) or at Resume (paused, §5.1)."""
        if not self.step_auto:
            self._pending_step = None
            return
        step, self.notes = auto_step(self.stimulus, self.timebase)
        running = self.timer.isActive()
        if self.simulation is not None and not running:
            self._pending_step = step if step != self._step_seconds else None
            return
        self._pending_step = None
        if step != self._step_seconds:
            self._set_step_seconds(step)
            if running:
                self.stop_batch.set()

    # Circuit ---------------------------------------------------------------------
    def _remember_names(self):
        if self.node.count():
            self._remember["node"] = self.node.currentText()
            self._remember["node2"] = self.node2.currentData()
            self._remember["math"] = self.math_mode.currentData()
            self._remember["initial"] = self.initial.currentData()

    def set_circuit(self, circuit, *, preserve_state=False):
        # While parked, self.circuit is already None: a plain set_circuit(None) (another file
        # opened, an explicit compile, a failed render) must still clear the parked run so it
        # can never be restamped with a different file's circuit later.
        if circuit is self.circuit and not (self.parked and not preserve_state):
            return
        self._remember_names()
        if circuit is None and preserve_state and self.simulation is not None and not self.closed:
            self._park()
            return
        was_parked, resume = self.parked, self._resume_after_park
        self.parked = False
        self._resume_after_park = False
        self.run.setEnabled(not self.closed)
        self.circuit = circuit
        if self.sweep_dialog is not None and self.sweep_dialog.isVisible():
            self.sweep_dialog.set_circuit(circuit)
        supported = self.update_visibility()
        if not preserve_state or not supported:
            self.restart()
        phase = self.stimulus.phase_offset if preserve_state else 0.0
        self.stimulus = (stimulus_from_circuit(circuit) if supported else Stimulus()).with_phase(phase)
        self._populate(circuit if supported else None)
        if supported:
            try:
                self.frequency = source_frequency(circuit)
                if self._frequency_error:
                    # An edit that keeps the scope's state supplied the missing frequency.
                    self._frequency_error = False
                    self._set_message("")
            except CircuitError as error:
                self.frequency = None
                self._frequency_error = True
                self._set_message(str(error))
            self._apply_signature(preserve_state)
        self._apply_channels(force=True)
        if preserve_state and supported and self.simulation is not None:
            self.stop_batch.set()
            # Leaving the parked state resumes once the restamp has been applied, which may
            # be deferred until the worker releases an in-flight batch.
            self._resume_after_restamp = was_parked and resume
            applied = self.refresh_simulation()
            if applied and self._resume_after_restamp:
                self._resume_after_restamp = False
                if self.simulation is not None and not self.timer.isActive():
                    self.toggle()
        self.update_frame()

    def _populate(self, circuit):
        remembered = self._remember
        with QSignalBlocker(self.node), QSignalBlocker(self.node2), QSignalBlocker(self.math_mode), \
                QSignalBlocker(self.initial):
            self.node.clear()
            self.node2.clear()
            self.node2.addItem("Off", None)
            self.initial.clear()
            self.initial.addItem("None", None)
            if circuit is None:
                self._extra_nets = []
                return
            nets = visible_nodes(circuit, self.show_internal.isChecked())
            all_nets = set(visible_nodes(circuit, True))
            self._extra_nets = [n for n in self._extra_nets if n in all_nets and n not in nets]
            nets = nets + self._extra_nets
            ch1, ch2, math_mode = default_channels(circuit, nets)
            self.node.addItems(nets)
            for net in nets:
                self.node2.addItem(net, net)
            first = remembered.get("node")
            self.node.setCurrentIndex(max(0, self.node.findText(first) if first in nets else self.node.findText(ch1 or "")))
            if "node2" in remembered:
                second = remembered["node2"]
                second = second if second is None or second in nets else ch2
                mode = remembered.get("math") if second is not None else None
            else:
                second, mode = ch2, math_mode
            self.node2.setCurrentIndex(max(0, self.node2.findData(second)) if second is not None else 0)
            self.math_mode.setCurrentIndex(max(0, self.math_mode.findData(mode)) if mode else 0)
            for part in circuit.components:
                if part.kind == "C" and part.name not in circuit.modeled_members:
                    self.initial.addItem(part.label, part.name)
            self.initial.setCurrentIndex(max(0, self.initial.findData(remembered.get("initial"))))
        self._refresh_trigger_items()

    def _apply_signature(self, preserve_state):
        signature = self.stimulus.signature()
        changed = signature != self._signature
        if changed:
            if not preserve_state:
                self.step_auto = True
                with QSignalBlocker(self.step_auto_box):
                    self.step_auto_box.setChecked(True)
            if not preserve_state or not self.timebase.user_set:
                self.timebase.user_set = False
                self.timebase.seconds_per_div = default_timebase(self.stimulus)
                _select_data(self.time_div, self.timebase.seconds_per_div)
            if not preserve_state or (self.trigger.source == "sync" and not self.stimulus.driven):
                self._default_trigger()
        elif not self.timebase.user_set:
            self.timebase.seconds_per_div = default_timebase(self.stimulus)
            _select_data(self.time_div, self.timebase.seconds_per_div)
        if self.trigger.source == "sync" and not self.stimulus.driven:
            self._default_trigger()
        self._signature = signature
        if self.step_auto:
            step, self.notes = auto_step(self.stimulus, self.timebase)
            if not preserve_state or step != self._step_seconds:
                self._set_step_seconds(step)
        else:
            self.notes = []

    def _default_trigger(self):
        self.trigger.source = "sync" if self.stimulus.driven else "ch1"
        self.trigger.slope = +1
        self.trigger.level = None
        self.trigger.single_after = None
        self._refresh_trigger_items()

    def _park(self):
        self._resume_after_park = self.timer.isActive() or self._resume_after_park
        self.pause()
        self.circuit = None
        self.parked = True
        self.run.setEnabled(False)
        self.update_visibility()
        self.update_frame(reselect=False)

    # Channels ---------------------------------------------------------------------
    def _channel_node(self, key):
        if key == "ch1":
            return self.node.currentText() or None
        if key == "ch2":
            return self.node2.currentData()
        return None

    def _channels_on(self):
        on = []
        if self._channel_node("ch1"):
            on.append("ch1")
        if self._channel_node("ch2"):
            on.append("ch2")
        if self.math_mode.currentData() and len(on) == 2:
            on.append("math")
        return on

    def _chip_clicked(self, button):
        key = next(k for k, b in self.channel_buttons.items() if b is button)
        self.active_key = key
        self._apply_channels()
        self.update_frame(reselect=False)

    def _apply_channels(self, force=False):
        """Bind samples/controls to the active channel; never touches the solver."""
        key = self.active_key
        self.selector.setCurrentIndex({"ch1": 0, "ch2": 1, "math": 2}[key])
        self.waveform.active_key = key
        node = self._channel_node("ch1" if key == "math" else key) or self._channel_node("ch1")
        self.waveform.samples.bind(self.buffer, node)
        scale = self.waveform.scales[key]
        with QSignalBlocker(self.auto_voltage):
            self.auto_voltage.setChecked(scale.auto)
        with QSignalBlocker(self.coupling):
            self.coupling.setChecked(self._couplings[key] == "ac")
        _select_data(self.volts_per_div, scale.volts_per_div)
        if force:
            self._force_fit.update(CHANNEL_COLORS)
        self._style_chips()

    def _style_chips(self):
        on = set(self._channels_on())
        if on == getattr(self, "_chip_style", None):
            return          # restyling every frame costs ~0.4 ms of GUI-thread time
        self._chip_style = on
        for key, chip in self.channel_buttons.items():
            color = CHANNEL_COLORS[key]
            if key in on:
                sheet = (f"QToolButton {{ color: {color}; font-weight: bold; border: 1px solid {color}; padding: 1px; }}"
                         f"QToolButton:checked {{ background: {color}; color: #1d1d1d; }}")
            else:
                sheet = (f"QToolButton {{ color: #8a8a8a; border: 1px dashed {color}; padding: 1px; }}"
                         f"QToolButton:checked {{ background: #3a3a3a; color: {color}; }}")
            chip.setStyleSheet(sheet)

    def show_node(self, *_):
        """Change the CH1 probe using the same recorded samples, without touching the solver."""
        self._force_fit.add("ch1")
        self._force_fit.add("math")
        if self.trigger.source == "ch1":
            self.trig_state.reset()
        self._ac_means.pop("ch1", None)
        self._apply_channels()
        self.update_frame()

    def _node2_changed(self, *_):
        # CH2 on/off re-slots both channels (stacked or single).
        self._force_fit.update(CHANNEL_COLORS)
        self._ac_means.pop("ch2", None)
        if self.trigger.source == "ch2":
            if self._channel_node("ch2") is None:
                self._default_trigger()
            self.trig_state.reset()
        self._refresh_trigger_items()
        self._apply_channels()
        self.update_frame()

    def _math_changed(self, *_):
        self._force_fit.add("math")
        self._apply_channels()
        self.update_frame(reselect=False)

    def _show_internal_toggled(self, *_):
        self._remember_names()
        circuit = self.circuit
        if circuit is not None:
            self._populate(circuit)
            self._apply_channels()
            self.update_frame()

    def probe_net(self, net):
        """Show `net` on the active channel (CH1 when Math is active); display-only."""
        if self.circuit is None or not net:
            return False
        all_nets = visible_nodes(self.circuit, True)
        if net not in all_nets:
            return False
        if self.node.findText(net) < 0:
            self._extra_nets.append(net)
            with QSignalBlocker(self.node), QSignalBlocker(self.node2):
                self.node.addItem(net)
                self.node2.addItem(net, net)
        key = "ch1" if self.active_key == "math" else self.active_key
        if key == "ch1":
            self.node.setCurrentIndex(self.node.findText(net))
        else:
            self.node2.setCurrentIndex(self.node2.findData(net))
        return True

    def probe_label(self):
        return "CH2" if self.active_key == "ch2" else "CH1"

    def _arm_probe(self, armed):
        self.probe_armed = bool(armed)

    def disarm_probe(self):
        self.probe_armed = False
        with QSignalBlocker(self.probe_action):
            self.probe_action.setChecked(False)

    # Vertical controls --------------------------------------------------------
    def _auto_changed(self, enabled):
        with QSignalBlocker(self.auto_voltage):
            self.auto_voltage.setChecked(enabled)
        if enabled:
            self._force_fit.add(self.active_key)
            self.update_frame(reselect=False)
        else:
            self._sync_scale_controls()

    def _scale_dragged(self, key):
        self._sync_scale_controls()
        self.update_frame(reselect=False)

    def _vdiv_chosen(self, *_):
        value = self.volts_per_div.currentData()
        if value is None:
            return
        scale = self.waveform.scales[self.active_key]
        if scale.auto:
            self.waveform.set_auto_voltage(False)
        scale.volts_per_div = value
        self.update_frame(reselect=False)

    def _coupling_toggled(self, checked):
        self._couplings[self.active_key] = "ac" if checked else "dc"
        self._ac_means.pop(self.active_key, None)
        self._force_fit.add(self.active_key)
        self.update_frame(reselect=False)

    def _sync_scale_controls(self):
        scale = self.waveform.scales[self.active_key]
        _select_data(self.volts_per_div, scale.volts_per_div)
        with QSignalBlocker(self.auto_voltage):
            self.auto_voltage.setChecked(scale.auto)
        if self.trigger.source in {"ch1", "ch2"}:
            source_scale = self.waveform.scales[self.trigger.source]
            step = 0.1 * source_scale.volts_per_div
            # At least millivolt resolution, more only when the step itself needs it.
            needed = next((d for d in range(10) if abs(step * 10 ** d - round(step * 10 ** d))
                           <= 1e-6 * max(1.0, step * 10 ** d)), 9)
            decimals = max(3, min(9, needed))
            with QSignalBlocker(self.trigger_level):
                if self.trigger_level.decimals() != decimals:
                    self.trigger_level.setDecimals(decimals)
                self.trigger_level.setSingleStep(step)

    def fit_all(self):
        for scale in self.waveform.scales.values():
            scale.auto = True
        self._force_fit.update(CHANNEL_COLORS)
        with QSignalBlocker(self.auto_voltage):
            self.auto_voltage.setChecked(True)
        self.update_frame(reselect=False)

    def set_same_vdiv(self, enabled):
        self.same_vdiv = bool(enabled)
        self._force_fit.update(CHANNEL_COLORS)
        self.update_frame(reselect=False)

    # Horizontal and trigger controls --------------------------------------------
    def _time_div_chosen(self, *_):
        value = self.time_div.currentData()
        if value is None:
            return
        self.set_time_div(value, user=True)

    def set_time_div(self, value, *, user=True):
        self.timebase.seconds_per_div = value
        self.timebase.user_set = user or self.timebase.user_set
        _select_data(self.time_div, value)
        self.manual_view = None
        self._rederive_step()
        self.update_frame()

    def _wheel_time(self, steps):
        index = max(0, min(self.time_div.count() - 1, self.time_div.currentIndex() + steps))
        if index != self.time_div.currentIndex():
            self.time_div.setCurrentIndex(index)

    def set_trigger_position(self, divisions):
        self.timebase.pretrigger_div = divisions
        action = self.position_actions.get(divisions)
        if action is not None:
            action.setChecked(True)
        self.update_frame()

    def set_trigger_mode(self, mode):
        if mode not in {"auto", "normal"}:
            raise ValueError("trigger mode must be 'auto' or 'normal'")
        self.trigger.mode = mode
        self.trigger_mode_actions[mode].setChecked(True)
        self.update_frame()

    def _refresh_trigger_items(self):
        items = [item for item in TRIGGER_ITEMS
                 if (item[1][0] != "sync" or self.stimulus.driven)
                 and (item[1][0] != "ch2" or self._channel_node("ch2") is not None)]
        with QSignalBlocker(self.trigger_source):
            self.trigger_source.clear()
            for text, data in items:
                self.trigger_source.addItem(text, data)
            wanted = (self.trigger.source, self.trigger.slope if self.trigger.source != "sync" else 1)
            index = next((i for i, (_, data) in enumerate(items) if data == wanted), -1)
            if index < 0:
                self.trigger.source, self.trigger.slope = items[0][1] if items else ("ch1", 1)
                index = 0
            self.trigger_source.setCurrentIndex(index)
        self._sync_level_box()

    def _sync_level_box(self):
        sync = self.trigger.source == "sync"
        with QSignalBlocker(self.trigger_level):
            self.trigger_level.setEnabled(not sync and not self.closed)
            if sync:
                self.trigger_level.setSpecialValueText("0° phase")
                self.trigger_level.setValue(LEVEL_AUTO)
            else:
                self.trigger_level.setSpecialValueText("Auto")
                self.trigger_level.setValue(LEVEL_AUTO if self.trigger.level is None else self.trigger.level)

    def _trigger_source_chosen(self, *_):
        data = self.trigger_source.currentData()
        if data is None:
            return
        source, slope = data
        if source == "sync" and self.trigger.source != "sync":
            self._level_before_sync = LEVEL_AUTO if self.trigger.level is None else self.trigger.level
        leaving_sync = self.trigger.source == "sync" and source != "sync"
        self.trigger.source, self.trigger.slope = source, slope
        if leaving_sync:
            self.trigger.level = None if self._level_before_sync <= LEVEL_AUTO else self._level_before_sync
        self.trig_state.reset()
        self._sync_level_box()
        self._sync_scale_controls()
        self.update_frame()

    def _trigger_level_changed(self, value):
        if self.trigger.source == "sync":
            return
        self.trigger.level = None if value <= LEVEL_AUTO else float(value)
        self.update_frame()

    def _level_dragged(self, level):
        if self.trigger.source != "sync" and math.isfinite(level):
            self.trigger_level.setValue(level)

    # History navigation (paused) -------------------------------------------------
    def _paused_with_data(self):
        return self.simulation is not None and not self.timer.isActive() and self.buffer.count > 0

    def pan(self, dx):
        if not self._paused_with_data():
            return
        area = self.waveform.plot_area()
        sweep = self._sweep
        if sweep is None or area.width() <= 0:
            return
        span = sweep.t1 - sweep.t0
        whole = self.manual_view[2] if self.manual_view else False
        t0 = sweep.t0 - dx * span / area.width()
        first, last = self.buffer.first_time, self.buffer.last_time
        t0 = max(first - span / 2, min(last - span / 2, t0))
        self.manual_view = (t0, span, whole)
        self.update_frame()

    def show_whole_run(self):
        if not self._paused_with_data():
            return
        first, last = self.buffer.first_time, self.buffer.last_time
        if last <= first:
            return
        self.manual_view = (first, last - first, True)
        self.update_frame()

    def back_to_latest(self):
        self.manual_view = None
        self.update_frame()

    def set_cursors(self, enabled):
        """S2: two time cursors, kept relative to the trigger so they ride along with sweeps."""
        if enabled:
            span = self.timebase.span
            pre = self.timebase.pre
            self.waveform.cursors = [0.3 * span - pre, 0.7 * span - pre]
        else:
            self.waveform.cursors = None
        with QSignalBlocker(self.cursor_action):
            self.cursor_action.setChecked(bool(enabled))
        self.update_frame(reselect=False)

    def _cursor_readout(self, sweep, traces):
        if not self.waveform.cursors or sweep is None:
            return None, ""
        t_a, t_b = (sweep.t_ref + offset for offset in self.waveform.cursors)
        unit, scale = time_unit_for(sweep, sweep.span / TIME_DIVISIONS if sweep.manual else self.timebase.seconds_per_div,
                                    2 if self.compact else 1)
        delta = abs(t_b - t_a)
        parts = [f"Δt {_signed(delta / scale, absolute=True)} {unit}"]
        if delta > 0:
            parts.append(f"1/Δt {format_si(1 / delta, 'Hz')}")
        active = next((tv for tv in traces if tv.key == self.active_key), traces[0] if traces else None)
        if active is not None:
            finite = np.isfinite(active.raw)
            times, raw = active.times[finite], active.raw[finite]
            if len(times) and times[0] <= min(t_a, t_b) and max(t_a, t_b) <= times[-1]:
                dv = float(np.interp(t_b, times, raw) - np.interp(t_a, times, raw))
                parts.append(f"ΔV {format_si(dv, 'V')}")
        return (t_a, t_b), " · ".join(parts)

    def _update_menu(self):
        paused = self._paused_with_data()
        self.whole_run_action.setEnabled(paused)
        self.latest_action.setEnabled(self.manual_view is not None)
        self.probe_action.setText(f"Probe a wire for {self.probe_label()}")
        self.same_vdiv_action.setEnabled(self._channel_node("ch2") is not None)
        has_data = self.buffer.count > 0
        self.export_action.setEnabled(has_data)

    # Export (S3) --------------------------------------------------------------------
    def export_csv(self, path, *, all_nodes=False):
        """Write the whole ring: time plus visible channels, or every solver node."""
        if all_nodes:
            columns = list(self.buffer.nodes)
            header = ["time_s"] + columns
        else:
            keys = [k for k in self._channels_on() if k != "math"]
            columns = [self._channel_node(k) for k in keys]
            header = ["time_s"] + [f"CH{CHANNEL_NUMBERS[k]} {n}" for k, n in zip(keys, columns)]
        times, values = self.buffer.take(0, self.buffer.count, columns)
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(",".join(header) + "\n")
            for t, row in zip(times.tolist(), values.tolist()):
                handle.write(",".join([repr(t)] + [repr(v) for v in row]) + "\n")
        return len(times)

    def _export_dialog(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export oscilloscope data", "scope.csv", "CSV (*.csv)")
        if path:
            try:
                self.export_csv(path)
            except OSError as error:    # read-only folder, or the file is open in a spreadsheet
                QMessageBox.warning(self, "Export oscilloscope data", str(error))

    def copy_image(self):
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setPixmap(self.waveform.grab())

    def _save_image_dialog(self):
        path, _ = QFileDialog.getSaveFileName(self, "Save oscilloscope image", "scope.png", "PNG (*.png)")
        if path and not self.waveform.grab().save(path):
            QMessageBox.warning(self, "Save oscilloscope image", f"Could not write {path}.")

    # Run control ------------------------------------------------------------------
    def _run_state(self):
        if self.closed:
            return "closed"
        if self.timer.isActive():
            return "running"
        if self.parked:
            return "parked"
        return "paused" if self.simulation is not None else "idle"

    def _set_message(self, text):
        self.message.setText(text)
        self.message.setVisible(bool(text))

    def pause(self):
        self.timer.stop()
        self.stop_batch.set()
        # A pending Single ends with the pause; the next Run is continuous again.
        self.trigger.single_after = None
        if self.pending is not None and not self.closed:
            self.refresh_timer.start()
        self.run.setText("Resume" if self.simulation is not None else "Run")
        self.run_state_changed.emit(self._run_state())
        if not self._in_update:
            # Re-select: with no more data coming, show the last complete sweep.
            self.update_frame()

    def shutdown(self):
        """Stop timers and cancel queued work; idempotent. Later Run/advance are ignored."""
        if self.closed:
            return
        self.closed = True
        self.timer.stop()
        self.refresh_timer.stop()
        self.stop_batch.set()
        self.worker.shutdown(wait=False, cancel_futures=True)
        self.pending = None
        if self.sweep_dialog is not None:
            self.sweep_dialog.close()
        for control in (self.run, self.reset, self.single, self.autoset, self.menu_button, self.trigger_level,
                        self.trigger_source, self.time_div, self.volts_per_div, self.auto_voltage, self.coupling,
                        self.node, self.node2, self.math_mode, *self.channel_buttons.values()):
            control.setEnabled(False)
        if self.compact:
            self.advanced.hide()
        self.run_state_changed.emit("closed")

    def restart(self):
        self.refresh_timer.stop()
        self.simulation = None
        self.pause()
        self.buffer.clear()
        self.trig_state = TriggerState()
        self.stop_time = None
        self.manual_view = None
        self.sim_rate = None
        self._rate_mark = None
        self.edit_times = []
        self._pending_step = None
        self.trigger.single_after = None
        self._state_override = None
        self._resume_after_restamp = False
        self._ac_means.clear()
        self._measurements = {}
        self._relation = None
        self.start_note = ""
        if self.parked:
            self.parked = False
            self._resume_after_park = False
            self.run.setEnabled(not self.closed)
            self.update_visibility()
        self._set_message("")
        self._force_fit.update(CHANNEL_COLORS)
        self.update_frame()

    def _start_simulation(self):
        simulation = TimeDomain(self.circuit, self.step_seconds(), method=self.integrator)
        mode = self.start_mode.currentData()
        use_bias = mode == "dc" or (mode == "auto" and self.stimulus.driven)
        self.start_note = "power-on"
        if use_bias:
            try:
                simulation.seed_operating_point()
                self.start_note = "settled bias"
            except AssertionError:
                raise
            except Exception as error:
                detail = error.message if isinstance(error, CircuitError) else f"{type(error).__name__}: {error}"
                self.start_note = f"power-on (DC operating point failed: {detail})"
        if self.initial.currentData():
            simulation.set_initial_voltage(self.initial.currentData(), self.voltage.value())
        self.simulation = simulation
        self.stop_time = None

    def toggle(self):
        if self.closed:
            return
        if self.timer.isActive():
            self.pause()
            return
        if self.parked or not self.circuit or not self.node.currentText():
            return
        try:
            if self.simulation is None:
                self._start_simulation()
            elif self._pending_step is not None:
                self._set_step_seconds(self._pending_step)
                self._pending_step = None
            self._set_message("")
            self.stop_batch = BatchControl()
            self.manual_view = None
            self._state_override = None
            self.trig_state.arm(time.perf_counter(), self.buffer.last_time)
            self._rate_mark = None
            self._wall_start = (time.perf_counter(), self.simulation.time)
            self.timer.setInterval(FRAME_INTERVAL_MS if self._foreground() else HIDDEN_FRAME_INTERVAL_MS)
            self.timer.start()
            self.run.setText("Pause")
            self.run_state_changed.emit(self._run_state())
            self._last_tick = None
            self.advance()
            self.update_frame(reselect=False)
        except AssertionError:
            raise
        except CircuitError as error:
            self._set_message(str(error))
        except Exception as error:
            self._set_message(f"Internal error: {type(error).__name__}: {error}")

    def single_capture(self):
        if self.closed or self.circuit is None or self.parked:
            return
        last = self.buffer.last_time
        self.trigger.single_after = last if last is not None else -math.inf
        self._state_override = None
        if self.timer.isActive():
            self.trig_state.arm(time.perf_counter(), last)
            self.update_frame()
        else:
            self.toggle()
            if not self.timer.isActive():
                self.trigger.single_after = None

    def autoset_now(self):
        """Fit vertically, choose time/div and the trigger (§5.11); never restarts the run."""
        if self.closed or self.circuit is None:
            return
        node = self._channel_node("ch1")
        if self.stimulus.driven:
            seconds = default_timebase(self.stimulus)
        else:
            times, values = self.buffer.tail(20000, [node]) if node else (None, None)
            seconds = autoset_timebase(self.stimulus, times, values[:, 0] if values is not None else None)
        self.timebase.seconds_per_div = seconds
        self.timebase.user_set = False
        self.timebase.pretrigger_div = DEFAULT_PRETRIGGER_DIV
        self.position_actions[DEFAULT_PRETRIGGER_DIV].setChecked(True)
        _select_data(self.time_div, seconds)
        self.trigger = TriggerSettings(source="sync" if self.stimulus.driven else "ch1")
        self.trigger_mode_actions["auto"].setChecked(True)
        self.trig_state.reset()
        self._refresh_trigger_items()
        self._rederive_step()
        self.manual_view = None
        for scale in self.waveform.scales.values():
            scale.auto = True
        self._force_fit.update(CHANNEL_COLORS)
        with QSignalBlocker(self.auto_voltage):
            self.auto_voltage.setChecked(True)
        self.update_frame()

    # Acquisition -------------------------------------------------------------------
    def advance(self):
        if self.closed or not self.timer.isActive():
            return
        now = time.perf_counter()
        nominal = self.timer.interval() / 1000
        gap = now - self._last_tick if self._last_tick is not None else nominal
        self._last_tick = now
        foreground = self._foreground()
        # Every tick is judged, also one that finds the batch still running: leaving those out
        # hides the short gaps with which a coarse timer makes up for its long ones.
        budget = self.budget.next_budget(foreground, gap, nominal)
        self._timer_driven = self.sender() is self.timer
        try:
            refreshed = self.refresh_simulation()
        finally:
            self._timer_driven = False
        if not refreshed:
            return
        if not self.timer.isActive() or self.simulation is None:
            return
        interval = FRAME_INTERVAL_MS if foreground else HIDDEN_FRAME_INTERVAL_MS
        if self.timer.interval() != interval:
            self.timer.setInterval(interval)
            self._last_tick = None      # the next gap belongs to neither interval
        if self.pending is None:
            limits = {}
            if self.realtime and self._wall_start is not None:
                # S6: never let simulated time run ahead of wall time, even within a batch.
                wall0, sim0 = self._wall_start
                allowed = math.floor(((now - wall0) - (self.simulation.time - sim0)) / self.simulation.step)
                if allowed < 1:
                    return
                limits = {"min_samples": min(MIN_BATCH_SAMPLES, allowed), "max_samples": min(MAX_BATCH_SAMPLES, allowed)}
            self.stop_batch = BatchControl(budget_s=budget, **limits)
            simulation = self.simulation
            self.pending = simulation, self.worker.submit(sample_batch, simulation, self.stop_batch)

    # Accept results only from the current simulation owner. The ring remaps columns by
    # node name when compatible source edits reorder or add solver nodes.
    def finish_batch(self):
        if self.pending is None:
            return True
        owner, future = self.pending
        if not future.done():
            return False
        self.pending = None
        try:
            result = future.result()
        except AssertionError:
            raise
        except CancelledError:
            return True
        except Exception as error:
            result = BatchResult.empty(owner, error)
        if owner is not self.simulation or self.closed:
            return True
        if not isinstance(result, BatchResult):
            result = _legacy_result(owner, result)
        self.buffer.append(result.times, result.voltages, result.nodes)
        self.stimulus = self.stimulus.with_phase(result.phase_offset)
        self._update_rate(result)
        if result.error is not None:
            self.stop_time = result.end_time
            self.pause()
            self._set_message(format_error(result.error, result.end_time))
        self.update_frame()
        return True

    def _update_rate(self, result):
        now = time.perf_counter()
        if self._rate_mark is not None and len(result.times):
            sim0, wall0 = self._rate_mark
            elapsed = now - wall0
            if elapsed > 0 and result.end_time >= sim0:
                sample = (result.end_time - sim0) / elapsed
                self.sim_rate = sample if self.sim_rate is None else 0.8 * self.sim_rate + 0.2 * sample
        if self.timer.isActive():
            self._rate_mark = (result.end_time, now)

    # Wait for the worker to release its state before restamping values or the time step.
    # An incompatible topology requires a restart; a value edit preserves stored energy.
    def refresh_simulation(self):
        """Apply the newest value change only after the worker releases its state."""
        if not self.finish_batch():
            if not self.closed:
                self.refresh_timer.start()
            return False
        self.refresh_timer.stop()
        simulation = self.simulation
        if simulation is None or self.circuit is None:
            return True
        step = self.step_seconds()
        method = getattr(simulation, "method", "be")
        if simulation.circuit is not self.circuit or simulation.step != step or method != self.integrator:
            try:
                self.simulation = simulation.reconfigure(self.circuit, step, method=self.integrator)
                self.edit_times.append(simulation.time)
                del self.edit_times[:-64]
                self._set_message("")
            except AssertionError:
                raise
            except CircuitError as error:
                self._resume_after_restamp = False
                if error.code == "TopologyChanged":
                    self.restart()
                else:
                    self.pause()
                self._set_message(str(error))
                return False
            except Exception as error:
                self._resume_after_restamp = False
                self.pause()
                self._set_message(f"Internal error while applying the edit: {type(error).__name__}: {error}. "
                                  "Restart to run the new circuit.")
                return False
        if self._resume_after_restamp and not self.parked:
            self._resume_after_restamp = False
            if not self.timer.isActive():
                self.toggle()
        return True

    # Display pipeline (§5.4) ------------------------------------------------------
    def _trigger_node(self):
        if self.trigger.source in {"ch1", "ch2"}:
            return self._channel_node(self.trigger.source)
        return None

    def _select_sweep(self, now, running):
        if self.manual_view is not None and not running:
            t0, span, _ = self.manual_view
            return Sweep(t0, t0, t0 + span, complete=True, triggered=False, absolute=True, manual=True)
        self.manual_view = None if running else self.manual_view
        source = self._trigger_node()
        scale = self.waveform.scales.get(self.trigger.source, self.waveform.scales["ch1"])
        hysteresis = TRIGGER_HYSTERESIS_DIV * scale.volts_per_div
        level = self.trigger.level
        if self.trigger.source != "sync" and source is not None and level is None:
            level = auto_level(self.buffer, source, self.timebase.span, scale.volts_per_div, self.trig_state)
        self._resolved_level = level
        trigger = self.trigger
        if trigger.source == "sync" and not self.stimulus.driven:
            trigger = TriggerSettings(source="ch1", slope=1, level=None, mode=trigger.mode,
                                      single_after=trigger.single_after)
        sweep, _ = find_sweep(self.buffer, source or "", self.timebase, trigger, self.stimulus, self.trig_state,
                              now, self.sim_rate if running else None, hysteresis=hysteresis, level=level,
                              running=running)
        return sweep

    def update_frame(self, reselect=True):
        """Trigger bookkeeping on every collect; slicing and painting only while visible."""
        if self._in_update:
            return
        self._in_update = True
        try:
            running = self.timer.isActive()
            if reselect or self._sweep is None:
                self._sweep = self._select_sweep(time.perf_counter(), running)
                if self.trig_state.single_complete and running:
                    self.trigger.single_after = None
                    self._state_override = "Single"
                    self.pause()
            if self.isVisible():
                # Collects driven by the frame timer repaint at most ~33 Hz, which halves the
                # GIL time the GUI takes from the worker; everything else renders at once.
                now = time.perf_counter()
                if (self._timer_driven and self.timer.isActive()
                        and now - self._last_render < RENDER_INTERVAL_S):
                    return
                self._last_render = now
                self._render(self._sweep)
        finally:
            self._in_update = False

    def _state_label(self):
        if self.manual_view is not None and not self.timer.isActive():
            return "Paused view"
        if self._state_override:
            return self._state_override
        if not self.timer.isActive():
            return "Stopped"
        return self.trig_state.label

    def _measurement_window(self, sweep):
        """(window, partial): the data the strip, relation, AC mean and auto-fit measure.

        A complete sweep measures itself. While a slow sweep is still being drawn it would
        measure a growing fragment (Vpp climbing from zero, no frequency), so the newest
        complete triggered sweep is measured instead, or for untriggered pages the last full
        span of data. Only when neither exists is the fragment measured (partial=True, '≈').
        """
        if sweep is None or sweep.complete or sweep.manual:
            return sweep, False
        complete = self.trig_state.complete_sweep
        if sweep.triggered and complete is not None:
            return complete, False
        first, last = self.buffer.first_time, self.buffer.last_time
        span = sweep.span
        if last is not None and span > 0 and last - span >= first:
            return Sweep(last - span, last - span, last, complete=True, triggered=False, absolute=True), False
        return sweep, True

    def _ghost(self, sweep, names):
        """(times, columns) of the newest complete sweep beyond the write point of a sweep in
        progress, shifted onto its time axis; None when there is nothing to show."""
        complete = self.trig_state.complete_sweep
        last = self.buffer.last_time
        if (sweep is None or sweep.complete or not sweep.triggered or sweep.manual or complete is None
                or last is None or complete.t_ref >= sweep.t_ref):
            return None
        start = complete.t_ref + (last - sweep.t_ref)
        if start >= complete.t1:
            return None
        times, columns = self.buffer.slice(start, complete.t1, names, pad=1)
        if not len(times):
            return None
        return times + (sweep.t_ref - complete.t_ref), columns

    def _render(self, sweep):
        on = self._channels_on()
        node1, node2 = self._channel_node("ch1"), self._channel_node("ch2")
        names = [node1 or "", node2 or ""]
        traces = []
        self._measurements = {}
        self._relation = None
        times = np.zeros(0)
        columns = np.zeros((0, 2))
        if sweep is not None and self.buffer.count:
            times, columns = self.buffer.slice(sweep.t0, sweep.t1, names, pad=1)
        inside = (times >= sweep.t0) & (times <= sweep.t1) if sweep is not None else np.zeros(0, dtype=bool)
        window, partial = self._measurement_window(sweep)
        if window is sweep:
            m_times, m_columns, m_inside = times, columns, inside
        else:
            m_times, m_columns = self.buffer.slice(window.t0, window.t1, names, pad=1)
            m_inside = (m_times >= window.t0) & (m_times <= window.t1)
        ghost = self._ghost(sweep, names)
        stacked = "ch1" in on and "ch2" in on
        period_hint = 1 / self.stimulus.fundamental if self.stimulus.fundamental else None
        for key in on:
            raw = self._channel_raw(key, columns)
            m_raw = raw if window is sweep else self._channel_raw(key, m_columns)
            # Duty/rise (S4) only appear on strip line 2 for the active channel when CH2 is off.
            edges = self.compact and key == self.active_key and not stacked
            result = (measure(m_times[m_inside], m_raw[m_inside], period_hint, edges=edges) if len(m_times)
                      else measure([], []))
            if partial:
                result = replace(result, partial=True)
            self._measurements[key] = result
            mean = 0.0
            if self._couplings[key] == "ac":
                mean = self._coupling_mean(key, result, m_raw[m_inside], window)
            values = raw - mean
            scale = self.waveform.scales[key]
            if scale.auto:
                if key == "math" or not stacked:
                    slot, position, half = SINGLE_FIT_DIVS, 0.0, None
                else:
                    slot, position, half = STACK_FIT_DIVS, (STACK_POSITION_DIV if key == "ch1" else -STACK_POSITION_DIV), 2.0
                # Fit to the complete window as well, so a sweep that has just started (a few
                # samples on a flat stretch) never zooms the scale in and out once per sweep.
                fitted = values[inside] if window is sweep else np.concatenate((values[inside], m_raw[m_inside] - mean))
                scale.fit(fitted, slot_divs=slot, position_div=position, slot_half=half,
                          force=key in self._force_fit)
            self._force_fit.discard(key)
            extra = {}
            if ghost is not None:
                ghost_raw = self._channel_raw(key, ghost[1])
                extra = dict(ghost_times=ghost[0], ghost_values=ghost_raw - mean, ghost_raw=ghost_raw)
            traces.append(TraceView(key, self._channel_label(key), CHANNEL_COLORS[key], key == self.active_key,
                                    times, values, raw, mean, scale, **extra))
        if self.same_vdiv and "ch1" in on and "ch2" in on:
            s1, s2 = self.waveform.scales["ch1"], self.waveform.scales["ch2"]
            common = max(s1.volts_per_div, s2.volts_per_div)
            for scale in (s1, s2):
                if scale.volts_per_div != common:
                    scale.volts_per_div = common
                    scale.offset = round(scale.offset / common) * common
        if "ch2" in on and len(m_times) and not self._measurements.get("ch2", measure([], [])).flat:
            self._relation = self._compute_relation(window, m_times[m_inside], m_columns[m_inside])
        cursors, cursor_text = self._cursor_readout(sweep, traces)
        frame = Frame(
            sweep=sweep, seconds_per_div=(sweep.span / TIME_DIVISIONS if sweep is not None and sweep.manual
                                          else self.timebase.seconds_per_div),
            traces=tuple(traces),
            trigger_key=self.trigger.source if self.trigger.source in {"ch1", "ch2"} and self.trigger.source in on else None,
            trigger_level=self._resolved_level if self.trigger.source != "sync" else None,
            state=self._state_label(), data_end=self.buffer.last_time, stop_time=self.stop_time,
            sim_rate=self.sim_rate if self.timer.isActive() else None,
            next_trigger_wall=self.trig_state.next_trigger_wall if self.timer.isActive() else None,
            badges=tuple(self._badges(sweep, times, inside, columns)), trigger_text=self._trigger_text(),
            legend=tuple(self._legend(on)),
            header_suffix=(f"whole run {format_si(sweep.span, 's', 3)}" if sweep is not None and self.manual_view
                           and self.manual_view[2] else ""),
            status_tooltip=self._status_text(), idle_hint=self._idle_hint(on),
            edits=tuple(self.edit_times), cursors=cursors, cursor_text=cursor_text,
            rails=tuple(self._rails),
        )
        self.frame = frame
        self.waveform.pan_enabled = self._paused_with_data()
        self.waveform.set_frame(frame)
        self.waveform.setToolTip(frame.status_tooltip)
        self.status.setText(frame.status_tooltip)
        self._sync_scale_controls()
        self._style_chips()
        self.measurements.setText(self._strip_html())

    def _channel_raw(self, key, columns):
        if key == "ch1":
            return columns[:, 0]
        if key == "ch2":
            return columns[:, 1]
        a, b = columns[:, 0], columns[:, 1]
        return {"a-b": a - b, "b-a": b - a, "a+b": a + b}[self.math_mode.currentData()]

    def _period_mean(self, key, sweep):
        """Mean over the last whole stimulus period ending at the sweep's data end, from the ring."""
        frequency = self.stimulus.fundamental
        last, first = self.buffer.last_time, self.buffer.first_time
        if not frequency or sweep is None or last is None:
            return None
        period = 1 / frequency
        end = min(sweep.t1, last)
        if end - period < first:
            return None
        times, columns = self.buffer.slice(end - period, end, [self._channel_node("ch1") or "",
                                                               self._channel_node("ch2") or ""], pad=1)
        raw = self._channel_raw(key, columns)
        finite = np.isfinite(raw)
        if finite.sum() < 3:
            return None
        integral, _ = _window_integrals(times[finite], raw[finite], end - period, end)
        return integral / period

    def _coupling_mean(self, key, result, raw, sweep=None):
        if result.whole_periods and result.mean is not None:
            self._ac_means[key] = result.mean
            return result.mean
        # An in-progress sweep may hold less than a period: use the last whole period.
        mean = self._period_mean(key, sweep)
        if mean is not None:
            self._ac_means[key] = mean
            return mean
        finite = raw[np.isfinite(raw)]
        if not len(finite):
            return self._ac_means.get(key, 0.0)
        mean = float(np.mean(finite))
        previous = self._ac_means.get(key)
        vdiv = self.waveform.scales[key].volts_per_div
        if previous is None or abs(mean - previous) > 0.5 * vdiv:
            self._ac_means[key] = mean
            return mean
        return previous

    def _compute_relation(self, sweep, times, columns):
        frequency = self.stimulus.fundamental
        covered = times[-1] - times[0] if len(times) > 1 else 0.0
        if frequency and sweep is not None and covered * frequency < 1:
            # The sweep (or the part of an in-progress sweep received so far) holds less than
            # one period: use whole periods of ring data ending where the sweep's data ends.
            end = min(sweep.t1, self.buffer.last_time)
            count = max(1, math.floor(sweep.span * frequency))
            times, columns = self.buffer.slice(end - count / frequency, end,
                                               [self._channel_node("ch1"), self._channel_node("ch2")], pad=1)
        if not len(times):
            return None
        return relate(times, columns[:, 0], columns[:, 1], frequency, 1 / frequency if frequency else None)

    def _channel_label(self, key):
        if key == "math":
            return MATH_MODES.get(self.math_mode.currentData(), "Math")
        return self._channel_node(key) or ""

    def _legend(self, on):
        legend = []
        for key in on:
            scale = self.waveform.scales[key]
            _, suffix = axis_labels(scale)
            vdiv = (format_125(scale.volts_per_div, "V") if _is_ladder(scale.volts_per_div)
                    else format_si(scale.volts_per_div, "V", 3))
            name = self._channel_label(key).replace(" ", "")
            text = f"■{CHANNEL_NUMBERS[key]} {name} {vdiv}" + (f" {suffix}" if suffix else "")
            if self._couplings[key] == "ac":
                text += " AC"
            legend.append((text, CHANNEL_COLORS[key], key))
        return legend

    def _trigger_text(self):
        if self.trigger.source == "sync":
            return "Sync" if self.stimulus.driven else "CH1 ↑"
        arrow = "↑" if self.trigger.slope > 0 else "↓"
        level = self._resolved_level
        text = f"CH{CHANNEL_NUMBERS[self.trigger.source]} {arrow}"
        if level is not None:
            text += f" {format_si(level, 'V', 3)}"
        if self.trigger.mode == "normal":
            text += " Norm"
        return text

    def _idle_hint(self, on):
        if self.circuit is None:
            return "Source has errors — showing the last good run." if self.parked else ""
        names = ", ".join(f"CH{CHANNEL_NUMBERS[k]} {self._channel_label(k)}" for k in on if k != "math")
        return f"Press Run · {names}" if names else "Press Run"

    def _badges(self, sweep, times, inside, columns):
        badges = []
        step = self._step_seconds
        # Aliasing only arises from a manual step; edge and slow-sweep warnings apply to both.
        notes = [] if self.step_auto else [alias_note(self.stimulus, step)]
        notes.append(edge_note(self.stimulus, step))
        rate = self.sim_rate if self.timer.isActive() else None
        notes.extend(slow_sweep_notes(self.stimulus, self.timebase, step, rate / step if rate else None))
        badges.extend(note for note in notes if note)
        self._rails = []
        for key, node in (("ch1", self._channel_node("ch1")), ("ch2", self._channel_node("ch2"))):
            badge = self._rail_badge(key, node, sweep)
            if badge:
                badges.append(badge)
        if self.parked:
            badges.append("Source has errors — showing the last good run (paused).")
        return badges

    def _rail_badge(self, key, node, sweep):
        """S11: an ideal op-amp output beyond its own supply nets."""
        if node is None or sweep is None or self.circuit is None or not self.buffer.count:
            return None
        for part in self.circuit.components:
            if part.kind != "O" or part.p != node or not part.vplus or not part.vminus:
                continue
            if part.opamp is not None and has_output_limits(part.opamp):
                continue
            if self.buffer.index_of(part.vplus) is None or self.buffer.index_of(part.vminus) is None:
                continue
            _, data = self.buffer.slice(sweep.t0, sweep.t1, [node, part.vplus, part.vminus], pad=0)
            if not len(data):
                continue
            over = np.nanmax(data[:, 0] - data[:, 1]) if np.isfinite(data[:, 0] - data[:, 1]).any() else -1
            under = np.nanmax(data[:, 2] - data[:, 0]) if np.isfinite(data[:, 2] - data[:, 0]).any() else -1
            if over > 1e-3 or under > 1e-3:
                self._rails.append((key, float(np.nanmean(data[:, 2])), float(np.nanmean(data[:, 1]))))
                return f"⚠ {node} goes beyond its supply rails (op-amp model has no output limits)"
        return None

    def _status_text(self):
        parts = [f"Solver step {format_si(self._step_seconds, 's', 4)}" + (" (from timebase)" if self.step_auto else " (manual)")]
        fundamental = self.stimulus.fundamental
        if fundamental:
            parts.append(f"{1 / (fundamental * self._step_seconds):.0f} samples/period")
        if self.sim_rate and self.timer.isActive():
            parts.append(f"{self.sim_rate / self._step_seconds:.0f} samples/s")
        if self.start_note:
            parts.append(f"Start: {self.start_note}")
        parts.append(f"Integrator {self.integrator.upper()}")
        if self._pending_step is not None:
            parts.append(f"Solver step will change to {format_si(self._pending_step, 's', 3)} on Resume")
        if self.simulation is not None:
            parts.append(f"Run time {format_si(self.simulation.time, 's', 4)}")
        return " · ".join(parts)

    # Measurement strip -------------------------------------------------------------
    def _segments(self, key):
        result = self._measurements.get(key)
        if result is None or result.vpp is None:
            return [("—", None)], []
        approx = "" if result.whole_periods else "≈"
        # Extremes of a sweep that is still being drawn are only a lower bound on the swing.
        rough = "≈" if result.partial else ""
        # A zero-mean sine integrates to ~1e-18 V; show resolution, not femtovolt residue.
        magnitude = max(abs(result.vmax), abs(result.vmin))
        mean = 0.0 if abs(result.mean) < 1e-6 * magnitude else result.mean
        # Likewise a floor that settles at 50 pV on a 4 V swing reads 0, not '49.70 pV'.
        vmax = 0.0 if abs(result.vmax) < 1e-6 * magnitude else result.vmax
        vmin = 0.0 if abs(result.vmin) < 1e-6 * magnitude else result.vmin
        if result.flat:
            line1 = [(f"flat (< {format_si(2 * result.floor, 'V', 1)}pp)", None),
                     (f"Mean {approx}{format_si(mean, 'V')}", None)]
        else:
            line1 = [(f"Vpp {rough}{format_si(result.vpp, 'V')}", None), (f"Mean {approx}{format_si(mean, 'V')}", None)]
            if result.frequency:
                line1.append((f"f {rough}{format_si(result.frequency, 'Hz')}", None))
        line2 = [(f"RMS ac {approx}{format_si(result.ac_rms, 'V')}", None),
                 (f"Max {rough}{format_si(vmax, 'V')}", None), (f"Min {rough}{format_si(vmin, 'V')}", None)]
        if result.duty is not None and not result.flat:
            line2.append((f"Duty {result.duty * 100:.1f} %", None))
        if result.rise is not None and not result.flat:
            line2.append((f"Rise {format_si(result.rise, 's', 3)}", None))
        return line1, line2

    def _relation_text(self):
        relation = self._relation
        if relation is None or relation.ratio is None:
            return "CH1/CH2 —"
        approx = "≈" if relation.method == "rms" else ""
        db = ""
        if relation.db is not None:
            value = 0.0 if abs(relation.db) < 0.005 else relation.db
            db = f" ({value:.2f} dB)".replace("-", MINUS)
        phase = " ∠ —"
        if relation.phase_deg is not None:
            value = 0.0 if abs(relation.phase_deg) < 0.05 else relation.phase_deg
            phase = f" ∠ {value:.1f}°".replace("-", MINUS)
        return f"CH1/CH2 {approx}×{relation.ratio:.3f}{db}{phase}"

    def _strip_html(self):
        metrics = self.measurements.fontMetrics()
        width = max(120, self.measurements.width() or self.width())
        active = self.active_key if self.active_key in self._measurements else next(iter(self._measurements), None)

        def cell(text, color=None):
            style = f' style="color:{color}"' if color else ""
            return f"<span{style}>{_html(text)}</span>"

        def fit(parts, prefix_width):
            kept, used = [], prefix_width
            for text, _ in parts:
                advance = metrics.horizontalAdvance(text + "   ")
                if used + advance > width and kept:
                    break
                kept.append(text)
                used += advance
            return kept

        if active is None:
            return ""
        if self.compact:
            line1, line2 = self._segments(active)
            swatch = f"■{_strip_key(active)} "
            first = fit(line1, metrics.horizontalAdvance(swatch))
            html = cell(swatch, CHANNEL_COLORS[active]) + "&nbsp;&nbsp;".join(_html(t) for t in first)
            if "ch2" in self._measurements and "ch1" in self._measurements:
                second = _html(self._relation_text())
            else:
                second = "&nbsp;&nbsp;".join(_html(t) for t in fit(line2, 0))
            return f"<div style='white-space:pre'>{html}<br>{second}</div>"
        pieces = []
        for key in self._measurements:
            line1, line2 = self._segments(key)
            texts = [t for t, _ in line1] + [t for t, _ in line2[:1]]
            pieces.append(cell(f"■{_strip_key(key)} ", CHANNEL_COLORS[key]) + "&nbsp;&nbsp;".join(_html(t) for t in texts))
        if "ch2" in self._measurements:
            pieces.append(_html(self._relation_text()))
        return "&nbsp;&nbsp;│&nbsp;&nbsp;".join(pieces)


def _html(text):
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _strip_key(key):
    """Measurement-strip channel name: 'CH1', 'CH2', or 'M' for Math (as in the legend)."""
    return "M" if key == "math" else f"CH{CHANNEL_NUMBERS[key]}"


def _is_ladder(value):
    try:
        exponent = math.floor(math.log10(value) + 1e-12)
        mantissa = value / 10 ** exponent
        return any(abs(mantissa - m) < 1e-9 for m in (1, 2, 5))
    except ValueError:
        return False


def _legacy_result(simulation, result):
    """Accept the original (samples, error) tuple from patched or external batch functions."""
    samples, error = result
    nodes = tuple(simulation.nodes)
    times = np.array([t for t, _ in samples], dtype=float)
    voltages = np.vstack([v for _, v in samples]) if samples else np.zeros((0, len(nodes)))
    return BatchResult(times, voltages, nodes, error, float(simulation.time),
                       float(getattr(simulation, "phase_offset", 0.0)), 0.0)


# --------------------------------------------------------------------------- sidebar

class ScopeSidebar(QSplitter):
    """Give the schematic the full width whenever the scope is closed."""

    def __init__(self, schematic):
        super().__init__(Qt.Orientation.Horizontal)
        self.scope = Oscilloscope(compact=True)
        self.panel = QWidget()
        self.empty = QLabel("Open or render an electrical circuit to use the oscilloscope.")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        layout = QVBoxLayout(self.panel)
        layout.setContentsMargins(4, 4, 4, 4)
        self._sync_minimum()
        layout.addWidget(self.scope, 1)
        layout.addWidget(self.empty, 1)
        # A second panel, right of the scope's: the logic simulation of a file
        # whose chips this schematic draws (ViewerWindow.dock_logic).
        self.logic_panel = QWidget()
        logic = QVBoxLayout(self.logic_panel)
        logic.setContentsMargins(4, 4, 4, 4)
        self.addWidget(schematic)
        self.addWidget(self.panel)
        self.addWidget(self.logic_panel)
        self.setChildrenCollapsible(False)
        self.setStretchFactor(0, 3)
        self.setStretchFactor(1, 1)
        self.setStretchFactor(2, 2)
        self.setSizes([750, 330, 0])
        self.panel.hide()
        self.logic_panel.hide()

    def _sync_minimum(self):
        """Panel minimum = the scope's control-row minimum plus the panel margins."""
        margins = self.panel.layout().contentsMargins()
        self.panel.setMinimumWidth(self.scope.update_minimum_width() + margins.left() + margins.right())

    def set_circuit(self, circuit, *, preserve_state=False):
        self.scope.set_circuit(circuit, preserve_state=preserve_state)
        self.empty.setVisible(self.scope.isHidden())
        self._sync_minimum()

    def set_open(self, opened):
        self.panel.setVisible(opened)
        if opened:
            self._sync_minimum()

    def set_logic_open(self, opened):
        self.logic_panel.setVisible(opened)
        sizes = self.sizes()
        if opened and self.isVisible() and sizes[2] < 420:
            # Waveforms read better wide: take about 45% from the schematic.
            total = sum(sizes)
            side = max(420, round(total * .45))
            self.setSizes([max(240, total - side - sizes[1]), sizes[1], side])


class ScopeToggle(QToolButton):
    BASE_TOOLTIP = "Show or hide the oscilloscope beside the schematic."
    HIDDEN_NOTE = " The oscilloscope is still running in the background at reduced speed."

    def __init__(self, views, sidebar):
        super().__init__(views)
        self.setObjectName("scopeToggle")
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        action = QAction("Oscilloscope", self)
        action.setCheckable(True)
        action.setToolTip(self.BASE_TOOLTIP)
        self.setDefaultAction(action)
        self.sidebar = sidebar

        def toggle(opened):
            if opened:
                views.setCurrentIndex(0)
            sidebar.set_open(opened)
            self._update_tooltip()

        action.toggled.connect(toggle)
        sidebar.scope.run_state_changed.connect(lambda *_: self._update_tooltip())

    def _update_tooltip(self):
        scope = self.sidebar.scope
        running_hidden = scope.timer.isActive() and not self.sidebar.panel.isVisible()
        self.defaultAction().setToolTip(self.BASE_TOOLTIP + (self.HIDDEN_NOTE if running_hidden else ""))
