"""Pure data model for the oscilloscope: sample ring, trigger, scales, labels and measurements.

Nothing here imports Qt. The widget layer (scope.py) owns threads, timers and painting; this
module owns the arithmetic that decides what a trustworthy scope shows: which recorded samples
form the current sweep, where it is triggered, how the axes are labelled, how a trace is
decimated and clipped, and what the measurement strip reads.
"""

from __future__ import annotations

import bisect
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
import math

import numpy as np

from circuitlab.model.graph import CircuitError


# --------------------------------------------------------------------------- constants

FRAME_INTERVAL_MS = 16            # foreground Qt.PreciseTimer frame tick
HIDDEN_FRAME_INTERVAL_MS = 100    # tick while hidden or minimized (timer stays active)
BATCH_BUDGET_S = 0.012            # max foreground worker wall time per batch
MIN_BATCH_BUDGET_S = 0.002        # back-off floor
HIDDEN_BATCH_BUDGET_S = 0.002
LATENESS_BACKOFF_S = 0.002        # mean tick lateness beyond the timer's own that shrinks the budget (regrows below half)
MIN_BATCH_SAMPLES = 12            # the original fixed batch, now a floor while it fits one full budget
MAX_BATCH_SAMPLES = 8192
SAMPLE_DEADLINE_S = 5.0           # per-sample watchdog, measured in WORKER CPU time
REFRESH_POLL_MS = 5
RING_BYTES = 32 * 2**20
RING_FLOOR = 1024
RING_INITIAL = 16384
RING_MAX = 2**20
VERTICAL_DIVISIONS = 8
TIME_DIVISIONS = 10
POINTS_PER_PERIOD = 100
POINTS_PER_SCREEN = 200
EDGE_POINTS_PER_SCREEN = 2000
DC_DEFAULT_STEP = 10e-6
DC_DEFAULT_DIV = 1e-3
ALIAS_MIN_POINTS = 20
SLOW_SWEEP_SAMPLES = 50_000       # warn when one repetition (period, or span if DC) needs more
DEFAULT_PRETRIGGER_DIV = 1.0
CENTRE_PRETRIGGER_DIV = 5.0
TRIGGER_HYSTERESIS_DIV = 0.1
SLOW_SWEEP_WALL_S = 0.3          # a sweep slower than this (wall s) is drawn while in progress
SLOW_SWEEP_EXIT_RATIO = 0.5       # ...and stays slow until it is faster than half of that
AUTO_TIMEOUT_WALL_S = 0.5
AUTO_TIMEOUT_MAX_S = 5.0
AUTO_TIMEOUT_FACTOR = 2.5
AUTO_FLOOR_V = 1e-6
AUTO_FLOOR_REL = 1e-6             # auto V/div floor = max(AUTO_FLOOR_V, AUTO_FLOOR_REL*|centre|)
STACK_FIT_DIVS = 3.2
SINGLE_FIT_DIVS = 6.0
STACK_POSITION_DIV = 2.0
GUTTER_DETENT_PX = 25
LEVEL_AUTO = -1e9

CHANNEL_COLORS = {"ch1": "#69bcf6", "ch2": "#f6b14d", "math": "#c792ea"}
MATH_MODES = {"a-b": "CH1 − CH2", "b-a": "CH2 − CH1", "a+b": "CH1 + CH2"}
MINUS = "−"
_LARGEST = math.nextafter(math.inf, 0)


# --------------------------------------------------------------------------- 1-2-5 and SI text

def _clean(value):
    # 2*10**-1 is 0.2 exactly as printed; trim float noise so ladders stay comparable.
    return float(f"{value:.12g}")


def nice_125(x, direction="ceil"):
    """Snap a positive value to the 1-2-5 sequence ('ceil', 'floor' or 'nearest')."""
    if not math.isfinite(x) or x <= 0:
        if x == math.inf:
            return _LARGEST
        raise ValueError("nice_125 needs a finite positive value")
    exponent = math.floor(math.log10(x))
    candidates = [_clean(m * 10.0 ** e) for e in (exponent - 1, exponent, exponent + 1) for m in (1, 2, 5)]
    candidates = [c for c in candidates if math.isfinite(c) and c > 0]
    tolerance = 1e-9
    if direction == "ceil":
        fits = [c for c in candidates if c >= x * (1 - tolerance)]
        return min(fits) if fits else max(candidates)
    if direction == "floor":
        fits = [c for c in candidates if c <= x * (1 + tolerance)]
        return max(fits) if fits else min(candidates)
    if direction == "nearest":
        return min(candidates, key=lambda c: abs(math.log(c / x)))
    raise ValueError(f"unknown direction {direction!r}")


def _ladder_index(x):
    value = nice_125(x, "nearest")
    exponent = math.floor(math.log10(value) + 1e-12)
    mantissa = round(value / 10 ** exponent)
    return 3 * exponent + {1: 0, 2: 1, 5: 2}.get(mantissa, 0)


def _ladder_value(index):
    exponent, position = divmod(index, 3)
    return _clean((1, 2, 5)[position] * 10.0 ** exponent)


def step_125(x, steps):
    """Move `steps` detents along 1-2-5 from the nearest ladder value (negative = smaller)."""
    return _ladder_value(_ladder_index(x) + int(steps))


def ladder_values(low, high):
    """All 1-2-5 values from low to high inclusive (both should be ladder values)."""
    return [_ladder_value(i) for i in range(_ladder_index(low), _ladder_index(high) + 1)]


_PREFIXES = {-15: "f", -12: "p", -9: "n", -6: "µ", -3: "m", 0: "", 3: "k", 6: "M", 9: "G", 12: "T"}


def _engineering(value):
    if value == 0 or not math.isfinite(value):
        return 0
    exponent = 3 * math.floor(math.log10(abs(value)) / 3)
    return max(-15, min(12, exponent))


def format_si(value, unit="", digits=4):
    """Engineering text with significant digits: '199.9 mV', '1.000 kHz', '−5.750 mA'."""
    if value is None:
        return "—"
    try:
        value = float(value)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(value):
        return "—"
    space = " " if unit else ""
    if abs(value) < 1e-15:
        return f"{0:.{max(0, digits - 1)}f}{space}{unit}"
    exponent = _engineering(value)
    scaled = value / 10 ** exponent
    if abs(scaled) < 1 and exponent > -15:
        # log10 rounding can put 999.9999 in the next decade; keep 1 <= |scaled| < 1000.
        exponent -= 3
        scaled = value / 10 ** exponent
    whole = math.floor(math.log10(abs(scaled))) + 1 if scaled else 1
    decimals = max(0, digits - whole)
    text = f"{abs(scaled):.{decimals}f}"
    if float(text) >= 1000 and exponent < 12:
        exponent += 3
        scaled = value / 10 ** exponent
        decimals = max(0, digits - 1)
        text = f"{abs(scaled):.{decimals}f}"
    sign = MINUS if value < 0 and float(text) != 0 else ""
    return f"{sign}{text}{space}{_PREFIXES[exponent]}{unit}"


def format_125(value, unit=""):
    """Short ladder text without trailing zeros: '200 µs', '1 ms', '50 mV'."""
    exponent = _engineering(value)
    scaled = _clean(value / 10 ** exponent)
    number = f"{scaled:g}"
    return f"{number} {_PREFIXES[exponent]}{unit}"


def _label_number(value, scale, decimals, prefix=""):
    number = value / scale
    text = f"{abs(number):.{decimals}f}"
    if float(text) == 0:
        return "0"
    return f"{MINUS if number < 0 else ''}{text}{prefix}"


def _decimals_for(values, step, scale):
    """Fewest decimals that keep labels distinct and resolve the labelled step."""
    for decimals in range(0, 10):
        texts = [f"{v / scale:.{decimals}f}" for v in values]
        exact = all(abs(float(text) * scale - v) <= 0.01 * abs(step) for text, v in zip(texts, values))
        if exact and len(set(texts)) == len(texts):
            return decimals
    return 9


# --------------------------------------------------------------------------- vertical scale

@dataclass
class VerticalScale:
    """Volts/div, the volts drawn at a screen position, and whether auto-fit owns it."""

    volts_per_div: float = 1.0
    offset: float = 0.0        # volts drawn at the channel's position line
    position_div: float = 0.0  # screen division (from centre, +up) where `offset` is drawn
    auto: bool = True

    def to_div(self, value):
        return (value - self.offset) / self.volts_per_div + self.position_div

    def from_div(self, division):
        return self.offset + (division - self.position_div) * self.volts_per_div

    def bounds(self):
        half = VERTICAL_DIVISIONS / 2
        low = self.offset + (-half - self.position_div) * self.volts_per_div
        high = self.offset + (half - self.position_div) * self.volts_per_div
        low = max(-_LARGEST, min(_LARGEST, low)) if not math.isnan(low) else -_LARGEST
        high = max(-_LARGEST, min(_LARGEST, high)) if not math.isnan(high) else _LARGEST
        if not low < high:
            # A large offset may swallow a tiny V/div in rounding: keep distinct finite bounds.
            center = max(-_LARGEST, min(_LARGEST, self.offset))
            span = max(VERTICAL_DIVISIONS * self.volts_per_div, 16 * math.ulp(center))
            low = max(-_LARGEST, center - span / 2)
            high = min(_LARGEST, center + span / 2)
            if not low < high:
                low, high = math.nextafter(center, -math.inf), math.nextafter(center, math.inf)
        return low, high

    def fit(self, values, *, slot_divs=SINGLE_FIT_DIVS, position_div=0.0, slot_half=None, force=False):
        """Fit to the finite values; returns True when the scale changed (§5.6)."""
        values = np.asarray(values, dtype=float)
        values = values[np.isfinite(values)]
        if slot_half is None:
            slot_half = VERTICAL_DIVISIONS / 2 if slot_divs >= SINGLE_FIT_DIVS else STACK_POSITION_DIV
        if not len(values):
            if force and self.position_div != position_div:
                self.position_div = position_div
                return True
            return False
        high, low = float(values.max()), float(values.min())
        half = high / 2 - low / 2
        center = low / 2 + high / 2
        floor = max(AUTO_FLOOR_V, AUTO_FLOOR_REL * abs(center))
        flat = half < floor
        if not force and self.position_div == position_div:
            with np.errstate(over="ignore", invalid="ignore"):
                divisions = (values - self.offset) / self.volts_per_div + self.position_div - position_div
            # A fresh fit always lies within ±slot_half of the position line (see below), so
            # refit exactly when the trace leaves its slot: off screen, or into the other
            # channel's half when stacked.
            inside = bool(np.all(np.abs(divisions) <= slot_half + 1e-9))
            large_enough = 2 * half >= (slot_half / 2) * self.volts_per_div
            if inside and (large_enough or flat):
                return False
        if flat:
            vdiv = nice_125(max(abs(center), 1e-3) / VERTICAL_DIVISIONS, "ceil")
        else:
            span = 2 * half if math.isfinite(2 * half) else _LARGEST
            vdiv = max(nice_125(min(_LARGEST, span / slot_divs), "ceil"), nice_125(floor, "ceil"))
        offset = _slot_offset(low, high, center, vdiv, slot_half)
        for _ in range(3):
            if offset is not None:
                break
            # No whole-division offset keeps the whole trace inside its slot: next 1-2-5 step
            # (one step always suffices: the feasible offset range then exceeds a division).
            try:
                vdiv = step_125(vdiv, 1)
            except OverflowError:
                break
            offset = _slot_offset(low, high, center, vdiv, slot_half)
        if offset is None:
            offset = center
        changed = (vdiv, offset, position_div) != (self.volts_per_div, self.offset, self.position_div)
        self.volts_per_div, self.offset, self.position_div = vdiv, offset, position_div
        return changed


def _slot_offset(low, high, center, vdiv, slot_half):
    """The whole-division offset nearest `center` that keeps [low, high] within ±slot_half divisions.

    None when no multiple of vdiv fits (the caller then steps vdiv up). Non-finite arithmetic
    (values near the float limit) falls back to the centre, as the bounds code expects.
    """
    with np.errstate(over="ignore", invalid="ignore"):
        if not math.isfinite(center / vdiv) or not math.isfinite(slot_half * vdiv):
            return center
        lowest = high - slot_half * vdiv       # offsets below this put the top past the slot
        highest = low + slot_half * vdiv       # offsets above this put the bottom past the slot
    tolerance = 1e-9 * vdiv
    nearest = round(center / vdiv)
    for k in sorted({nearest, nearest - 1, nearest + 1, math.ceil(lowest / vdiv), math.floor(highest / vdiv)},
                    key=lambda k: abs(k * vdiv - center)):
        offset = k * vdiv
        if lowest - tolerance <= offset <= highest + tolerance:
            return offset
    return None


def axis_labels(scale, divisions=VERTICAL_DIVISIONS, every=1):
    """Gutter labels from the top grid line down, and the legend suffix (§5.7).

    Absolute labels when the offset is within 1000 divisions of zero; otherwise labels are
    relative to the offset and the suffix names it ('@ 2.50000 V').
    """
    half = divisions // 2
    ks = [k for k in range(half, -half - 1, -1) if (k + half) % every == 0]
    vdiv = scale.volts_per_div
    step = every * vdiv
    if abs(scale.offset) / vdiv <= 1000:
        values = [scale.offset + (k - scale.position_div) * vdiv for k in ks]
        largest = max((abs(v) for v in values), default=0.0)
        exponent = _engineering(largest) if largest else _engineering(vdiv)
        scale_factor = 10.0 ** exponent
        decimals = _decimals_for(values, step, scale_factor)
        prefix = _PREFIXES[exponent]
        return [_label_number(v, scale_factor, decimals, prefix) for v in values], ""
    relative = [(k - scale.position_div) * vdiv for k in ks]
    largest = max(abs(v) for v in relative) or vdiv
    exponent = _engineering(largest)
    scale_factor = 10.0 ** exponent
    decimals = _decimals_for(relative, step, scale_factor)
    prefix = _PREFIXES[exponent]
    labels = []
    for v in relative:
        text = _label_number(v, scale_factor, decimals, prefix)
        labels.append(text if text == "0" or text.startswith(MINUS) else "+" + text)
    digits = min(15, max(4, math.floor(math.log10(abs(scale.offset) / vdiv)) + 1))
    return labels, "@ " + format_si(scale.offset, "V", digits)


# --------------------------------------------------------------------------- timebase / trigger

@dataclass
class Timebase:
    seconds_per_div: float = DC_DEFAULT_DIV
    pretrigger_div: float = DEFAULT_PRETRIGGER_DIV
    user_set: bool = False

    @property
    def span(self):
        return TIME_DIVISIONS * self.seconds_per_div

    @property
    def pre(self):
        return self.pretrigger_div * self.seconds_per_div

    @property
    def post(self):
        return self.span - self.pre


@dataclass
class TriggerSettings:
    source: str = "sync"          # "sync" | "ch1" | "ch2"
    slope: int = +1
    level: float | None = None    # raw volts; None = auto 50 % of the source channel's recent range
    mode: str = "auto"            # "auto" | "normal"
    single_after: float | None = None


@dataclass(frozen=True)
class Stimulus:
    """The circuit's time reference: one AC frequency and/or periodic pulse sources."""

    frequency: float | None = None
    pulses: tuple = ()            # sorted (delay, rise, fall, width, period, low, high)
    phase_offset: float = 0.0     # the only field taken from batch snapshots

    @property
    def driven(self):
        return self.frequency is not None or bool(self.pulses)

    @property
    def fundamental(self):
        if self.frequency is not None:
            return self.frequency
        if self.pulses and self.pulses[0][4] > 0:
            return 1 / self.pulses[0][4]
        return None

    def signature(self):
        return (self.frequency, tuple(tuple(p[:5]) for p in self.pulses))

    def with_phase(self, phase_offset):
        if phase_offset == self.phase_offset:
            return self
        return replace(self, phase_offset=float(phase_offset))

    def _ac(self):
        omega = math.tau * self.frequency
        shift = math.pi / 2 + self.phase_offset
        return omega, shift

    def sync_times(self, t_lo, t_hi):
        """Rising zero crossings of a 0° cosine source, or pulse starts, in [t_lo, t_hi]."""
        if t_hi < t_lo:
            return np.zeros(0)
        if self.frequency is not None and self.frequency > 0:
            omega, shift = self._ac()
            k_lo = math.ceil((t_lo * omega + shift) / math.tau - 1e-12)
            k_hi = math.floor((t_hi * omega + shift) / math.tau + 1e-12)
            if k_hi - k_lo > 1_000_000:
                k_lo = k_hi - 1_000_000
            ks = np.arange(k_lo, k_hi + 1, dtype=float)
            times = (math.tau * ks - shift) / omega
            return times[(times >= t_lo - 1e-15) & (times <= t_hi + 1e-15)]
        if self.pulses:
            delay, period = self.pulses[0][0], self.pulses[0][4]
            if not period > 0:
                return np.array([delay]) if t_lo <= delay <= t_hi else np.zeros(0)
            k_lo = max(0, math.ceil((t_lo - delay) / period - 1e-12))
            k_hi = math.floor((t_hi - delay) / period + 1e-12)
            if k_hi < k_lo:
                return np.zeros(0)
            k_lo = max(k_lo, k_hi - 1_000_000)
            times = delay + np.arange(k_lo, k_hi + 1, dtype=float) * period
            return times[(times >= t_lo - 1e-15) & (times <= t_hi + 1e-15)]
        return np.zeros(0)

    def latest_sync(self, t):
        """The last synchronisation instant at or before t, or None."""
        if self.frequency is not None and self.frequency > 0:
            omega, shift = self._ac()
            k = math.floor((t * omega + shift) / math.tau + 1e-12)
            value = (math.tau * k - shift) / omega
            if value > t + 1e-15:
                value -= 1 / self.frequency
            return value
        if self.pulses:
            delay, period = self.pulses[0][0], self.pulses[0][4]
            if t < delay:
                return None
            if not period > 0:
                return delay
            k = math.floor((t - delay) / period + 1e-12)
            return delay + k * period
        return None

    def next_sync(self, t):
        """The first synchronisation instant strictly after t, or None."""
        if self.frequency is not None and self.frequency > 0:
            latest = self.latest_sync(t)
            value = latest + 1 / self.frequency
            return value if value > t else value + 1 / self.frequency
        if self.pulses:
            delay, period = self.pulses[0][0], self.pulses[0][4]
            if t < delay:
                return delay
            if not period > 0:
                return None
            k = math.floor((t - delay) / period + 1e-12) + 1
            return delay + k * period
        return None


def _expanded_parts(circuit):
    from circuitlab.math.audio import expand_audio
    from circuitlab.math.behavioral import expand_math
    from circuitlab.math.comparators import expand_comparators
    from circuitlab.model.potentiometer import expand_potentiometers
    parts, _ = expand_potentiometers(expand_math(expand_audio(expand_comparators(circuit))))
    return parts


def _nonzero(value):
    try:
        return bool(value)
    except (TypeError, ValueError):
        return False


def stimulus_from_circuit(circuit):
    """Classify the stimulus with the same expansion TimeDomain uses (§5.9)."""
    if circuit is None:
        return Stimulus()
    from circuitlab.math.nonlinear import source_frequency
    try:
        frequency = source_frequency(circuit)
    except CircuitError:
        frequency = None
    try:
        parts = _expanded_parts(circuit)
    except Exception:
        # Not only CircuitError: TimeDomain repeats this expansion at Run, where the scope reports
        # whatever it raises. Here a failure only means there is no stimulus to follow.
        return Stimulus()
    ac = frequency is not None and any(
        part.kind in {"V", "I"} and not part.dc_only and _nonzero(part.value) for part in parts)
    pulses = tuple(sorted(
        (p.pulse.delay, p.pulse.rise, p.pulse.fall, p.pulse.width, p.pulse.period, p.pulse.low, p.pulse.high)
        for p in parts if p.kind == "V" and p.pulse is not None))
    return Stimulus(frequency if ac else None, pulses)


def _is_stimulus_source(circuit, part):
    if part.pulse is not None:
        return True
    return circuit.mode in {"ac", "mixed"} and not part.dc_only and _nonzero(part.value)


def rail_nets(circuit):
    """Non-ground nets pinned by DC-only voltage sources (supplies and references)."""
    grounds = set(circuit.grounds)
    return {net for part in circuit.components if part.kind == "V" and not _is_stimulus_source(circuit, part)
            for net in (part.p, part.n) if net not in grounds}


def stimulus_nets(circuit):
    """Non-ground nets driven by an AC or pulse voltage source, in declaration order."""
    grounds = set(circuit.grounds)
    nets = []
    for part in circuit.components:
        if part.kind == "V" and _is_stimulus_source(circuit, part):
            for net in (part.p, part.n):
                if net not in grounds and net not in nets:
                    nets.append(net)
    return nets


def opamp_outputs(circuit):
    return [part.p for part in circuit.components if part.kind == "O"]


def visible_nodes(circuit, show_internal=False):
    grounds = set(circuit.grounds)
    return [net for net in circuit.simulation_nodes
            if net not in grounds and (show_internal or not net.startswith("@"))]


def default_channels(circuit, nodes=None):
    """(CH1 net, CH2 net or None, math mode or None) per §5.9."""
    if nodes is None:
        nodes = visible_nodes(circuit)
    nodes = list(nodes)
    if not nodes:
        return None, None, None
    visible = set(nodes)
    grounds = set(circuit.grounds)
    rails = rail_nets(circuit)
    outputs = [net for net in opamp_outputs(circuit) if net in visible]
    probes = [p.targets for p in circuit.probes if p.kind == "V" and p.targets]
    ch1 = probe = None
    for targets in probes:
        if targets[0] in visible and targets[0] in outputs:
            ch1, probe = targets[0], targets
            break
    if ch1 is None:
        for targets in probes:
            if targets[0] in visible and targets[0] not in rails:
                ch1, probe = targets[0], targets
                break
    if ch1 is None:
        ch1 = next((n for n in nodes if n.lower() in {"out", "output"}), None)
    if ch1 is None and outputs:
        ch1 = outputs[0]
    if ch1 is None:
        ch1 = next((n for n in nodes if n not in rails), None) or nodes[0]
    if probe is not None and len(probe) > 1 and probe[1] not in grounds and probe[1] in visible and probe[1] != ch1:
        return ch1, probe[1], "a-b"
    ch2 = next((n for n in stimulus_nets(circuit) if n != ch1 and n in visible), None)
    return ch1, ch2, None


def default_timebase(stimulus):
    """Smallest 1-2-5 s/div that shows two to five periods; DC_DEFAULT_DIV otherwise."""
    period = None
    if stimulus.frequency is not None and stimulus.frequency > 0:
        period = 1 / stimulus.frequency
    elif stimulus.pulses and stimulus.pulses[0][4] > 0:
        period = stimulus.pulses[0][4]
    if period is None:
        return DC_DEFAULT_DIV
    return nice_125(2 * period / TIME_DIVISIONS, "ceil")


def _pulse_edge(rise, fall, width):
    """h_edge: the smallest positive one of rise/2, fall/2 and width/4, or 0 without any."""
    return min((value for value in (rise / 2, fall / 2, width / 4) if value > 0), default=0.0)


def auto_step(stimulus, timebase):
    """Solver step from the stimulus and the timebase, plus warning notes (§5.1)."""
    span = timebase.span
    notes = []
    candidates = []
    if stimulus.frequency is not None and stimulus.frequency > 0:
        candidates.append(1 / (POINTS_PER_PERIOD * stimulus.frequency))
    if stimulus.pulses:
        pulse_steps = []
        for _, rise, fall, width, period, *_ in stimulus.pulses:
            pulse_steps.append(min(period / 200 if period > 0 else math.inf,
                                   max(_pulse_edge(rise, fall, width), span / EDGE_POINTS_PER_SCREEN)))
        candidates.append(min(pulse_steps))
    stimulus_step = min(candidates) if candidates else DC_DEFAULT_STEP
    step = min(stimulus_step, span / POINTS_PER_SCREEN)
    if not math.isfinite(step) or step <= 0:
        step = DC_DEFAULT_STEP
    note = edge_note(stimulus, step)
    if note:
        notes.append(note)
    notes.extend(slow_sweep_notes(stimulus, timebase, step))
    return step, notes


def edge_note(stimulus, step):
    """'edges faster than step' when a pulse's h_edge = min(rise/2, fall/2, width/4) < step."""
    edges = [_pulse_edge(rise, fall, width) for _, rise, fall, width, *_ in stimulus.pulses]
    if edges and min(edges) < step * (1 - 1e-9):
        rise = min(p[1] for p in stimulus.pulses)
        return f"edges faster than step (rise {format_si(rise, 's', 3)}, step {format_si(step, 's', 3)})"
    return None


def slow_sweep_notes(stimulus, timebase, step, rate=None):
    fundamental = stimulus.fundamental
    repetition = 1 / fundamental if fundamental else timebase.span
    if fundamental:
        repetition = max(repetition, 0.0)
    reps = repetition / step if step > 0 else math.inf
    if reps <= SLOW_SWEEP_SAMPLES:
        return []
    count = format_si(reps, "", 3).replace(" ", "")
    wall = f" (~{reps / rate:.0f} s at the current rate)" if rate else ""
    return [f"⚠ each sweep needs {count} samples{wall}; use a larger time/div or set the Solver step"]


def alias_note(stimulus, step):
    fundamental = stimulus.frequency
    if fundamental and step > 0:
        points = 1 / (fundamental * step)
        if points < ALIAS_MIN_POINTS:
            return f"⚠ {points:.0f} samples/period — aliasing"
    return None


def autoset_timebase(stimulus, ch1_times=None, ch1_raw=None):
    """Autoset time/div: stimulus period, else CH1's measured period, else DC_DEFAULT_DIV."""
    if stimulus.driven:
        return default_timebase(stimulus)
    if ch1_times is not None and ch1_raw is not None and len(ch1_times) > 3:
        result = measure(ch1_times, ch1_raw)
        if result.period:
            return nice_125(2 * result.period / TIME_DIVISIONS, "ceil")
    return DC_DEFAULT_DIV


# --------------------------------------------------------------------------- sample ring

def ring_capacity(node_count):
    row = 8 * (1 + node_count)
    return max(RING_FLOOR, min(RING_MAX, RING_BYTES // row))


class SampleBuffer:
    """Preallocated ring of (time, every solver-node voltage) rows, remapped by node name."""

    def __init__(self, nodes=(), *, capacity=None):
        self.generation = 0
        self.appended = 0
        self._capacity_override = capacity   # tests use a small ring
        self._reset(tuple(nodes))

    def _reset(self, nodes, allocation=None):
        self.nodes = tuple(nodes)
        self._index = {node: i for i, node in enumerate(self.nodes)}
        self.capacity = self._capacity_override or ring_capacity(len(self.nodes))
        size = min(self.capacity, allocation or RING_INITIAL)
        self.times = np.empty(size)
        self.values = np.empty((size, len(self.nodes)))
        self.count = 0
        self.start = 0

    def __len__(self):
        return self.count

    def clear(self):
        self.generation += 1
        self.appended = 0
        self._reset(())

    @property
    def first_time(self):
        return float(self.times[self.start]) if self.count else None

    @property
    def last_time(self):
        if not self.count:
            return None
        return float(self.times[(self.start + self.count - 1) % len(self.times)])

    def index_of(self, node):
        return self._index.get(node)

    def _pieces(self):
        size = len(self.times)
        end = self.start + self.count
        if end <= size:
            return ((self.start, end),)
        return ((self.start, size), (0, end - size))

    def _search(self, t, side="left"):
        pieces = self._pieces()
        a, b = pieces[0]
        first = self.times[a:b]
        if len(pieces) > 1 and len(first) and t > first[-1]:
            c, d = pieces[1]
            return len(first) + int(np.searchsorted(self.times[c:d], t, side))
        return int(np.searchsorted(first, t, side))

    def _columns(self, columns):
        return [self._index.get(node) if isinstance(node, str) else node for node in columns]

    def take(self, i0, i1, columns=None):
        """Contiguous copies of logical rows [i0, i1) for the requested columns."""
        i0 = max(0, min(self.count, i0))
        i1 = max(i0, min(self.count, i1))
        n = i1 - i0
        columns = list(self.nodes) if columns is None else list(columns)
        indices = self._columns(columns)
        times = np.empty(n)
        values = np.full((n, len(indices)), np.nan)
        if not n:
            return times, values
        size = len(self.times)
        p0 = (self.start + i0) % size
        first = min(n, size - p0)
        times[:first] = self.times[p0:p0 + first]
        if first < n:
            times[first:] = self.times[:n - first]
        for out, index in enumerate(indices):
            if index is None:
                continue
            values[:first, out] = self.values[p0:p0 + first, index]
            if first < n:
                values[first:, out] = self.values[:n - first, index]
        return times, values

    def slice(self, t0, t1, columns=None, pad=1):
        """Rows with t0 <= t <= t1 plus `pad` rows beyond each edge (time-ordered copies)."""
        if not self.count:
            return self.take(0, 0, columns)
        i0 = self._search(t0, "left") - pad
        i1 = self._search(t1, "right") + pad
        return self.take(i0, i1, columns)

    def tail(self, n, columns=None):
        return self.take(self.count - n, self.count, columns)

    def column(self, node):
        times, values = self.take(0, self.count, [node])
        return times, values[:, 0]

    def row(self, index):
        if index < 0:
            index += self.count
        if not 0 <= index < self.count:
            raise IndexError("sample index out of range")
        return (self.start + index) % len(self.times)

    def find_time(self, t):
        """Logical index of a sample with exactly this time, or None."""
        if not self.count:
            return None
        index = self._search(t, "left")
        if index < self.count and self.times[self.row(index)] == t:
            return index
        return None

    def remap(self, nodes):
        """Reorder columns by name; new columns are NaN, dropped columns are removed."""
        nodes = tuple(nodes)
        if nodes == self.nodes:
            return
        times, values = self.take(0, self.count, list(nodes))
        self._reset(nodes, max(RING_INITIAL, len(times)))
        self._write(times, values)

    def _grow(self, needed):
        size = len(self.times)
        if needed <= size or size >= self.capacity:
            return
        new_size = min(self.capacity, max(2 * size, needed))
        times, values = self.take(0, self.count)
        self.times = np.empty(new_size)
        self.values = np.empty((new_size, len(self.nodes)))
        self.start = 0
        self.count = len(times)
        self.times[:self.count] = times
        self.values[:self.count] = values

    def _write(self, times, block):
        n = len(times)
        if n == 0:
            return
        if n >= self.capacity:
            times, block = times[-self.capacity:], block[-self.capacity:]
            n = self.capacity
            if len(self.times) < self.capacity:
                self.times = np.empty(self.capacity)
                self.values = np.empty((self.capacity, len(self.nodes)))
            self.times[:n] = times
            self.values[:n] = block
            self.start, self.count = 0, n
            return
        self._grow(self.count + n)
        size = len(self.times)
        end = (self.start + self.count) % size
        first = min(n, size - end)
        self.times[end:end + first] = times[:first]
        self.values[end:end + first] = block[:first]
        if first < n:
            self.times[:n - first] = times[first:]
            self.values[:n - first] = block[first:]
        total = self.count + n
        if total > size:
            self.start = (self.start + total - size) % size
            self.count = size
        else:
            self.count = total

    def append(self, times, block, nodes):
        times = np.asarray(times, dtype=float).reshape(-1)
        nodes = tuple(nodes)
        if nodes != self.nodes:
            if self.count == 0:
                self._reset(nodes)
            else:
                self.remap(nodes)
        if not len(times):
            return
        block = np.asarray(block, dtype=float).reshape(len(times), len(nodes))
        self._write(times, block)
        self.appended += len(times)


class HistoryView(Sequence):
    """Read-only (time, tuple(voltages in buffer.nodes order)) view of the ring."""

    def __init__(self, buffer):
        self.buffer = buffer

    def __len__(self):
        return self.buffer.count

    def __bool__(self):
        return self.buffer.count > 0

    def _item(self, index):
        physical = self.buffer.row(index)
        return float(self.buffer.times[physical]), tuple(self.buffer.values[physical].tolist())

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self._item(i) for i in range(*index.indices(len(self)))]
        return self._item(index)

    def __iter__(self):
        times, values = self.buffer.take(0, self.buffer.count)
        for t, row in zip(times.tolist(), values.tolist()):
            yield t, tuple(row)


class TraceSamples:
    """(time, volts) of the active channel: bound to the ring, or local for a standalone plot."""

    def __init__(self):
        self.buffer = None
        self.node = None
        self._times = []
        self._values = []
        self._version = 0

    # Binding ---------------------------------------------------------------
    def bind(self, buffer, node):
        self.buffer, self.node = buffer, node
        self._version += 1

    def unbind(self):
        if self.buffer is not None:
            self.buffer = self.node = None
            self._times, self._values = [], []
            self._version += 1

    @property
    def bound(self):
        return self.buffer is not None

    @property
    def version(self):
        if self.buffer is not None:
            return (self._version, self.buffer.generation, self.buffer.appended, self.node)
        return self._version

    def _column(self):
        if self.buffer is None or self.node is None:
            return None
        return self.buffer.index_of(self.node)

    def arrays(self):
        if self.buffer is not None:
            if self._column() is None:
                return np.zeros(0), np.zeros(0)
            return self.buffer.column(self.node)
        return np.asarray(self._times, dtype=float), np.asarray(self._values, dtype=float)

    # Local mode -----------------------------------------------------------
    def extend(self, pairs):
        self.unbind()
        for t, v in pairs:
            self._times.append(float(t))
            self._values.append(float(v))
        self._version += 1

    def append(self, pair):
        self.extend((pair,))

    def clear(self):
        self.unbind()
        self._times, self._values = [], []
        self._version += 1

    # Sequence protocol ------------------------------------------------------
    def __len__(self):
        if self.buffer is not None:
            return self.buffer.count if self._column() is not None else 0
        return len(self._times)

    def __bool__(self):
        return len(self) > 0

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(len(self)))]
        if self.buffer is not None:
            column = self._column()
            if column is None:
                raise IndexError("sample index out of range")
            physical = self.buffer.row(index)
            return float(self.buffer.times[physical]), float(self.buffer.values[physical, column])
        return self._times[index], self._values[index]

    def __iter__(self):
        times, values = self.arrays()
        return iter(list(zip(times.tolist(), values.tolist())))

    def __contains__(self, item):
        try:
            t, v = item
        except (TypeError, ValueError):
            return False
        if self.buffer is not None:
            column = self._column()
            index = self.buffer.find_time(t) if column is not None else None
            return index is not None and float(self.buffer.values[self.buffer.row(index), column]) == v
        return any(a == t and b == v for a, b in zip(self._times, self._values))


# --------------------------------------------------------------------------- sweep & frame

@dataclass(frozen=True)
class Sweep:
    t_ref: float          # time shown as 0 (trigger), or page/view start for absolute views
    t0: float
    t1: float
    complete: bool
    triggered: bool
    absolute: bool
    manual: bool = False

    @property
    def span(self):
        return self.t1 - self.t0


@dataclass(frozen=True)
class TraceView:
    key: str
    label: str
    color: str
    active: bool
    times: np.ndarray
    values: np.ndarray       # coupling applied (display values)
    raw: np.ndarray          # DC values (measurements, hover, trigger)
    coupling_mean: float
    scale: VerticalScale
    # While a slow sweep is still being drawn: the newest complete sweep beyond the write
    # point, shifted onto this sweep's time axis and drawn dimmed (like a scope's scan mode).
    ghost_times: np.ndarray = field(default_factory=lambda: np.zeros(0))
    ghost_values: np.ndarray = field(default_factory=lambda: np.zeros(0))
    ghost_raw: np.ndarray = field(default_factory=lambda: np.zeros(0))


@dataclass(frozen=True)
class Frame:
    sweep: Sweep | None
    seconds_per_div: float
    traces: tuple = ()
    trigger_key: str | None = None
    trigger_level: float | None = None
    state: str = "Stopped"
    data_end: float | None = None
    stop_time: float | None = None
    sim_rate: float | None = None
    next_trigger_wall: float | None = None
    badges: tuple = ()
    trigger_text: str = ""
    legend: tuple = ()           # ((text, color, key), ...)
    header_suffix: str = ""      # e.g. 'whole run 23.4 ms' or '+12.0004 s'
    status_tooltip: str = ""
    idle_hint: str = ""
    edits: tuple = ()            # S8 value-edit times
    cursors: tuple | None = None # S2 (t_a, t_b) in absolute seconds
    cursor_text: str = ""        # S2 readout: Δt, 1/Δt, ΔV of the active channel
    rails: tuple = ()            # S11 ((key, low, high), ...)


@dataclass
class TriggerState:
    """Mutable trigger bookkeeping kept between collects (§5.3)."""

    generation: int = -1
    key: tuple = ()
    scan_end: float | None = None
    armed: bool = False
    triggers: list = field(default_factory=list)
    auto_level: float | None = None
    auto_range: tuple | None = None
    shown: Sweep | None = None
    label: str = "Stopped"
    last_trigger_time: float | None = None
    last_trigger_wall: float | None = None
    interval_ema: float | None = None
    data_mark: float | None = None
    wall_mark: float | None = None
    single_complete: bool = False
    next_trigger_wall: float | None = None
    complete_sweep: Sweep | None = None   # newest complete triggered sweep (measurements, ghost)
    single_ref: float | None = None       # trigger of the captured Single sweep, kept while paused
    # Slow-sweep classification with hysteresis (enter above SLOW_SWEEP_WALL_S of wall time per
    # sweep, leave below SLOW_SWEEP_EXIT_RATIO of it), so a noisy rate near the threshold cannot
    # flip the display between in-progress and complete sweeps on every collect.
    slow: bool = False

    def classify_slow(self, span, rate):
        """Update and return the slow flag for one sweep of `span` at `rate` (None: unknown)."""
        if rate is None:
            return False        # no rate yet (or paused): nothing is drawn while in progress
        wall = span / rate
        threshold = SLOW_SWEEP_WALL_S * (SLOW_SWEEP_EXIT_RATIO if self.slow else 1.0)
        self.slow = wall > threshold
        return self.slow

    def arm(self, now_wall, last_time):
        """Run/Resume/Single: restart the timeout clock without losing found triggers."""
        self.wall_mark = now_wall
        self.data_mark = last_time
        self.last_trigger_wall = None
        self.single_complete = False
        self.single_ref = None

    def reset(self):
        self.generation = -1
        self.key = ()
        self.scan_end = None
        self.armed = False
        self.triggers = []
        self.auto_level = None
        self.auto_range = None
        self.shown = None
        self.last_trigger_time = None
        self.complete_sweep = None
        self.single_ref = None

    def timeout(self):
        if self.interval_ema is None:
            return AUTO_TIMEOUT_WALL_S
        return min(AUTO_TIMEOUT_MAX_S, max(AUTO_TIMEOUT_WALL_S, AUTO_TIMEOUT_FACTOR * self.interval_ema))


def edge_crossings(times, values, level, slope=+1, hysteresis=0.0, armed=False):
    """Interpolated crossing times of `level` with hysteresis; returns (times, armed_at_end).

    A rising crossing at i (v[i-1] < level <= v[i]) counts only if the signal went below
    level - hysteresis since the previous counted crossing. Vectorised: each below-sample arms
    the first candidate after it.
    """
    t = np.asarray(times, dtype=float)
    v = np.asarray(values, dtype=float)
    if slope < 0:
        v, level = -v, -level
    n = len(v)
    with np.errstate(invalid="ignore"):
        below = v < level - abs(hysteresis)
    below_idx = np.flatnonzero(below)
    if armed:
        below_idx = np.concatenate(([-1], below_idx))
    if n < 2:
        return np.zeros(0), bool(len(below_idx))
    with np.errstate(invalid="ignore"):
        candidates = np.flatnonzero((v[:-1] < level) & (v[1:] >= level)) + 1
    if not len(candidates) or not len(below_idx):
        return np.zeros(0), bool(len(below_idx))
    position = np.searchsorted(candidates, below_idx, side="right")
    valid = np.unique(candidates[position[position < len(candidates)]])
    armed_end = bool(len(below_idx)) and (not len(valid) or below_idx[-1] >= valid[-1])
    if not len(valid):
        return np.zeros(0), armed_end
    before, after = valid - 1, valid
    dv = v[after] - v[before]
    with np.errstate(divide="ignore", invalid="ignore"):
        fraction = (level - v[before]) / dv
    # 0/0 on a flat step, inf/inf beside an infinite sample: the level is reached at the later one.
    fraction = np.where(np.isnan(fraction), 1.0, fraction)
    crossing = t[before] + np.clip(fraction, 0, 1) * (t[after] - t[before])
    return crossing, armed_end


TRIGGER_CAP = 65536   # kept edge times; far more than one sweep can hold at sane sample counts


def _scan_edges(buffer, source, trigger, state, hysteresis, span, level, post=None):
    """Incrementally extend state.triggers with valid edge crossings of the source column.

    The list is trimmed by time, not count: every trigger whose pre-trigger data may still be
    in the ring is kept, so a fast signal on a long timebase (hundreds of edges per sweep)
    still has its newest complete-sweep trigger available.
    """
    key = (source, trigger.slope, level, hysteresis)
    if state.generation != buffer.generation or state.key != key:
        state.generation = buffer.generation
        state.key = key
        state.scan_end = None
        state.armed = False
        state.triggers = []
    if buffer.index_of(source) is None or not buffer.count:
        return
    # A fresh scan (new settings or level) looks back a bounded 64 sweeps, not the whole ring,
    # so an auto level that follows a drifting signal never rescans a million rows per frame.
    lookback = buffer.last_time - 64 * span
    if state.scan_end is None:
        times, values = buffer.slice(lookback, math.inf, [source], pad=0)
    else:
        times, values = buffer.slice(state.scan_end, math.inf, [source], pad=0)
        if not len(times) or times[0] != state.scan_end:
            # The boundary sample was overwritten by the ring: rescan what is left.
            times, values = buffer.slice(lookback, math.inf, [source], pad=0)
            state.armed = False
    if len(times) < 1:
        return
    found, state.armed = edge_crossings(times, values[:, 0], level, trigger.slope, hysteresis, state.armed)
    state.scan_end = float(times[-1])
    triggers = state.triggers
    if len(found):
        if triggers:
            found = found[found > triggers[-1]]
        triggers.extend(found.tolist())
    # A trigger before the ring's first sample can never have its pre-trigger data again.
    del triggers[:bisect.bisect_left(triggers, buffer.first_time)]
    if len(triggers) > TRIGGER_CAP:
        keep_from = len(triggers) - TRIGGER_CAP
        newest_complete = (bisect.bisect_right(triggers, buffer.last_time - post) - 1) if post is not None else -1
        if 0 <= newest_complete < keep_from:
            triggers[:keep_from] = [triggers[newest_complete]]
        else:
            del triggers[:keep_from]


def auto_level(buffer, source, span, vdiv, state):
    """50 % of the source's range over the last 2·span, recomputed after > 1 div of change."""
    last = buffer.last_time
    if last is None or buffer.index_of(source) is None:
        return None
    _, values = buffer.slice(last - 2 * span, last, [source], pad=0)
    values = values[:, 0]
    values = values[np.isfinite(values)]
    if not len(values):
        return state.auto_level
    low, high = float(values.min()), float(values.max())
    if state.auto_range is not None and state.auto_level is not None:
        old_low, old_high = state.auto_range
        if abs(low - old_low) <= vdiv and abs(high - old_high) <= vdiv:
            return state.auto_level
    state.auto_range = (low, high)
    state.auto_level = low / 2 + high / 2
    return state.auto_level


def page_sweep(t0, span, last, *, manual=False):
    return Sweep(t_ref=t0, t0=t0, t1=t0 + span, complete=t0 + span <= last, triggered=False,
                 absolute=True, manual=manual)


class _SyncCandidates:
    """Sync trigger times (rising zero crossings / pulse starts) usable as sweep references."""

    def __init__(self, stimulus, earliest, last, post, tiny):
        self.stimulus, self.earliest, self.last, self.post, self.tiny = stimulus, earliest, last, post, tiny

    def _usable(self, t):
        return t is not None and self.earliest - self.tiny <= t <= self.last + self.tiny

    def latest(self):
        t = self.stimulus.latest_sync(self.last) if self.stimulus.driven else None
        return t if self._usable(t) else None

    def latest_complete(self):
        t = self.stimulus.latest_sync(self.last - self.post + self.tiny) if self.stimulus.driven else None
        return t if self._usable(t) else None

    def first_after(self, t):
        if not self.stimulus.driven:
            return None
        after = self.stimulus.next_sync(max(t + self.tiny, self.earliest - 2 * self.tiny))
        return after if self._usable(after) else None

    def count_after(self, t, newest):
        fundamental = self.stimulus.fundamental
        if newest is None or not fundamental:
            return 0
        return max(1, round((newest - t) * fundamental))


class _EdgeCandidates:
    """Interpolated edge times from TriggerState.triggers (sorted), searched by bisection."""

    def __init__(self, triggers, earliest, last, post, tiny):
        self.triggers, self.last, self.tiny = triggers, last, tiny
        self.low = bisect.bisect_left(triggers, earliest)
        self.complete_end = bisect.bisect_right(triggers, last - post + tiny)

    def latest(self):
        return self.triggers[-1] if len(self.triggers) > self.low else None

    def latest_complete(self):
        index = self.complete_end - 1
        return self.triggers[index] if index >= self.low else None

    def first_after(self, t):
        index = max(self.low, bisect.bisect_right(self.triggers, t + self.tiny))
        return self.triggers[index] if index < len(self.triggers) else None

    def count_after(self, t, newest):
        return len(self.triggers) - max(self.low, bisect.bisect_right(self.triggers, t + self.tiny))


def find_sweep(buffer, source, timebase, trigger, stimulus, state, now_wall, sim_rate, *,
               hysteresis=0.0, level=None, running=True):
    """Choose the sweep to display and update the trigger state machine (§5.3).

    `source` is the solver node of the trigger channel (ignored for Sync); `level` is the
    resolved raw trigger level for edge sources. Returns (Sweep or None, state).

    A new sweep is drawn while still in progress only when sweeps are slow: one whole sweep
    takes longer than SLOW_SWEEP_WALL_S of wall time at the current rate (with hysteresis, see
    TriggerState.classify_slow). Otherwise the newest complete sweep is shown. Whatever the
    rate is now, a triggered sweep that is shown while still in progress is held (holdoff)
    until it completes: newer triggers inside it are ignored and an older complete sweep never
    replaces it, so the display neither restarts on every trigger nor jumps backward when the
    measured rate wobbles. state.complete_sweep is the newest complete triggered sweep, which
    the caller measures while the shown one is still being drawn.
    """
    state.single_complete = False
    state.next_trigger_wall = None
    state.complete_sweep = None
    first, last = buffer.first_time, buffer.last_time
    if first is None:
        state.shown = None
        state.label = "Armed" if running else "Stopped"
        return None, state
    span, pre, post = timebase.span, timebase.pre, timebase.post
    rate = sim_rate if sim_rate and sim_rate > 0 else None
    tiny = 1e-12 * max(1.0, abs(last))
    earliest = first + pre - tiny
    single_after = trigger.single_after

    def make(t):
        return Sweep(t, t - pre, t + post, complete=t + post <= last + tiny, triggered=True, absolute=False)

    if trigger.source == "sync":
        candidates = _SyncCandidates(stimulus, earliest, last, post, tiny)
    else:
        if level is None:
            _, values = buffer.tail(1, [source])
            level = float(values[0, 0]) if len(values) else 0.0
        _scan_edges(buffer, source, trigger, state, hysteresis, span, level, post)
        candidates = _EdgeCandidates(state.triggers, earliest, last, post, tiny)
    complete_c = candidates.latest_complete()
    newest = candidates.latest()
    arrival = newest
    if single_after is not None and arrival is not None and arrival <= single_after + tiny:
        arrival = None      # while Single is armed, only triggers after it was pressed count
    new_count = 0
    if arrival is not None and state.last_trigger_time is not None:
        new_count = candidates.count_after(state.last_trigger_time, arrival)
    # Wall-clock bookkeeping of trigger arrivals for the adaptive Auto timeout.
    if arrival is not None and (state.last_trigger_time is None or arrival > state.last_trigger_time + tiny):
        since = state.last_trigger_wall if state.last_trigger_wall is not None else state.wall_mark
        if running and since is not None:
            sample = (now_wall - since) / max(1, new_count)
            state.interval_ema = sample if state.interval_ema is None else 0.7 * state.interval_ema + 0.3 * sample
        state.last_trigger_time = arrival
        if running:
            state.last_trigger_wall = now_wall
            state.data_mark = last
    if complete_c is not None:
        state.complete_sweep = make(complete_c)
    sweep = None
    label = "Trig'd"
    shown = state.shown if state.shown is not None and state.shown.triggered and not state.shown.manual else None
    # A held sweep must still have its pre-trigger data in the ring.
    held = make(shown.t_ref) if shown is not None and shown.t_ref >= earliest else None
    # "No trigger for the adaptive timeout" is measured from the newest trigger *arrival*,
    # so an old complete sweep never hides a lost trigger (edge sources only; Sync is exact).
    since = state.last_trigger_wall if state.last_trigger_wall is not None else state.wall_mark
    timed_out = running and since is not None and now_wall - since > state.timeout()
    mark = state.data_mark if state.data_mark is not None else first
    enough = last - mark >= 2 * span
    edge = trigger.source != "sync"
    lost = edge and single_after is None and timed_out
    slow = state.classify_slow(span, rate)
    waiting_for = None      # Sync: the trigger the display waits for (header countdown)
    if not running and state.single_ref is not None:
        # A captured Single stays on screen while paused, re-cut for the current timebase.
        sweep, label = make(state.single_ref), "Single"
    elif single_after is not None:
        # Single shows the *first* sweep triggered after it was pressed, never a later one.
        first_single = candidates.first_after(single_after)
        if first_single is not None:
            candidate = make(first_single)
            if candidate.complete:
                sweep, label = candidate, "Single"
                state.single_complete = True
                state.single_ref = first_single
            elif slow:
                sweep = candidate
    elif held is not None and not held.complete:
        # Holdoff at any rate: finish drawing the shown sweep before anything replaces it.
        # (A rate that just dropped below the slow threshold must not swap it for the older
        # complete sweep, and newer triggers inside it never restart it.)
        sweep = held
    elif lost and trigger.mode == "auto" and enough:
        t0 = math.floor(last / span) * span
        sweep, label = page_sweep(t0, span, last), "Auto"
    elif slow:
        start = held.t1 - tiny if held is not None else -math.inf
        if newest is not None and newest >= start:
            sweep = make(newest)            # the newest trigger after the held sweep ended
        elif held is not None:
            sweep = held
            if not edge and stimulus.driven:
                waiting_for = stimulus.next_sync(max(last, held.t1 - tiny))
        elif complete_c is not None:
            sweep = make(complete_c)
    elif complete_c is not None:
        # Never step back to a complete sweep older than the one already shown.
        sweep = held if held is not None and complete_c < held.t_ref - tiny else make(complete_c)
    if sweep is not None and lost and trigger.mode == "normal":
        label = "Waiting"
    if sweep is None:
        if single_after is not None:
            sweep, label = (held or shown, "Armed") if shown else (_armed_page(first, last, span), "Armed")
        elif trigger.source == "sync":
            if shown is not None:
                sweep = held or shown
                waiting_for = stimulus.next_sync(last) if stimulus.driven else None
            else:
                sweep, label = _armed_page(first, last, span), "Armed"
        elif trigger.mode == "normal":
            if shown is not None:
                sweep, label = held or shown, ("Waiting" if timed_out else "Trig'd")
            else:
                sweep, label = None, ("Waiting" if timed_out else "Armed")
        elif shown is not None:
            sweep = held or shown
        else:
            sweep, label = _armed_page(first, last, span), "Armed"
    if waiting_for is not None and rate and label == "Trig'd":
        # Slow sweeps start drawing at the trigger; complete-only sweeps appear at its end.
        wait = ((waiting_for if slow else waiting_for + post) - last) / rate
        if wait > SLOW_SWEEP_WALL_S:
            label = "Armed"
            state.next_trigger_wall = wait
    if not running and label not in {"Single"}:
        label = "Stopped"
    state.shown = sweep
    state.label = label
    return sweep, state


def _armed_page(first, last, span):
    pages = math.floor((last - first) / span) if span > 0 else 0
    return page_sweep(first + pages * span, span, last)


# --------------------------------------------------------------------------- axis text

def time_labels(sweep, seconds_per_div, every=1, divisions=TIME_DIVISIONS):
    """Time-axis labels as ([(x_div, text)], unit, header_suffix) (§5.5).

    Triggered sweeps are labelled relative to the trigger (t = 0); absolute views at
    multiples of the label step in absolute time, switching to page-relative labels with a
    '+t0' header suffix when a label would exceed 7 characters. The unit is written once by
    the painter, after the last label.
    """
    step = every * seconds_per_div
    if sweep is None or step <= 0 or not math.isfinite(step):
        return [], "s", ""
    width = sweep.t1 - sweep.t0
    div = width / divisions if width > 0 else seconds_per_div
    if not sweep.absolute:
        ks = range(math.ceil((sweep.t0 - sweep.t_ref) / step - 1e-9),
                   math.floor((sweep.t1 - sweep.t_ref) / step + 1e-9) + 1)
        values = [k * step for k in ks]
        positions = [(sweep.t_ref + v - sweep.t0) / div for v in values]
        return _format_times(positions, values, step) + ("",)
    ks = range(math.ceil(sweep.t0 / step - 1e-9), math.floor(sweep.t1 / step + 1e-9) + 1)
    values = [k * step for k in ks]
    positions = [(v - sweep.t0) / div for v in values]
    labels, unit = _format_times(positions, values, step)
    if any(len(text) > 7 for _, text in labels):
        relative = [v - sweep.t0 for v in values]
        labels, unit = _format_times(positions, relative, step)
        return labels, unit, "+" + format_si(sweep.t0, "s", 6)
    return labels, unit, ""


def _format_times(positions, values, step):
    largest = max((abs(v) for v in values), default=0.0) or step
    exponent = _engineering(largest)
    scale = 10.0 ** exponent
    decimals = _decimals_for(values, step, scale) if values else 0
    unit = _PREFIXES[exponent] + "s"
    return [(x, _label_number(v, scale, decimals)) for x, v in zip(positions, values)], unit


def _unit_scale(unit):
    """Seconds in one axis unit: 1e-3 for 'ms'."""
    return 10.0 ** next((e for e, p in _PREFIXES.items() if p == unit[:-1]), 0)


def time_unit_for(sweep, seconds_per_div, every=1):
    """(unit text, scale seconds) used by the axis, hover and cursor readouts."""
    _, unit, _ = time_labels(sweep, seconds_per_div, every)
    return unit, _unit_scale(unit)


def time_readout(sweep, seconds_per_div, t, every=1):
    """Hover text for time t in the axis's own frame and unit, two digits finer than its labels.

    Triggered sweeps read relative to the trigger ('+0.812 ms'); absolute views read absolute
    time ('12.345678 s'), or page-relative time when the axis labels are page-relative (they
    carry a '+t0' header suffix), so late in a long run every pixel still reads differently.
    """
    labels, unit, suffix = time_labels(sweep, seconds_per_div, every)
    scale = _unit_scale(unit)
    decimals = max((len(text.split(".")[1]) if "." in text else 0 for _, text in labels), default=0) + 2
    decimals = min(12, decimals)
    if not sweep.absolute:
        value = (t - sweep.t_ref) / scale
        return f"{MINUS if value < 0 else '+'}{abs(value):.{decimals}f} {unit}"
    value = (t - sweep.t0 if suffix else t) / scale
    text = f"{abs(value):.{decimals}f}"
    sign = MINUS if value < 0 and float(text) != 0 else ""
    return f"{'+' if suffix else ''}{sign}{text} {unit}"


# --------------------------------------------------------------------------- geometry

def decimate_minmax(t, v, t0, t1, columns):
    """Per pixel-column (min, max, first, last) of finite samples within [t0, t1].

    Returns (x_cols, lo, hi, (first, last)) for the occupied columns, in order.
    """
    t = np.asarray(t, dtype=float)
    v = np.asarray(v, dtype=float)
    keep = (t >= t0) & (t <= t1) & np.isfinite(v)
    t, v = t[keep], v[keep]
    if not len(t) or t1 <= t0 or columns < 1:
        empty = np.zeros(0)
        return np.zeros(0, dtype=int), empty, empty, (empty, empty)
    cols = np.minimum(columns - 1, ((t - t0) / (t1 - t0) * columns).astype(int))
    starts = np.flatnonzero(np.concatenate(([True], cols[1:] != cols[:-1])))
    lo = np.minimum.reduceat(v, starts)
    hi = np.maximum.reduceat(v, starts)
    ends = np.concatenate((starts[1:], [len(v)])) - 1
    return cols[starts], lo, hi, (v[starts], v[ends])


def clip_segment(x0, y0, x1, y1, rect):
    """Liang–Barsky clip of one segment to rect=(left, top, right, bottom); None if outside."""
    left, top, right, bottom = rect
    dx, dy = x1 - x0, y1 - y0
    u0, u1 = 0.0, 1.0
    for p, q in ((-dx, x0 - left), (dx, right - x0), (-dy, y0 - top), (dy, bottom - y0)):
        if p == 0:
            if q < 0:
                return None
            continue
        r = q / p
        if p < 0:
            if r > u1:
                return None
            u0 = max(u0, r)
        else:
            if r < u0:
                return None
            u1 = min(u1, r)
    return x0 + u0 * dx, y0 + u0 * dy, x0 + u1 * dx, y0 + u1 * dy


def clip_polyline(x, y, rect):
    """Split a polyline into clipped subpaths; NaN or clipped-away gaps start a new one."""
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    n = len(x)
    if not n:
        return []
    left, top, right, bottom = rect
    finite = np.isfinite(x) & np.isfinite(y)
    with np.errstate(invalid="ignore"):
        inside = finite & (x >= left) & (x <= right) & (y >= top) & (y <= bottom)
    if n == 1:
        return [np.array([[x[0], y[0]]])] if inside[0] else []
    points = np.column_stack((x, y))
    segment_inside = inside[:-1] & inside[1:]
    change = np.flatnonzero(segment_inside[1:] != segment_inside[:-1]) + 1
    starts = np.concatenate(([0], change))
    ends = np.concatenate((change, [n - 1]))
    paths, current = [], []
    last = None

    def flush():
        nonlocal current, last
        if current:
            path = np.vstack(current)
            if len(path) >= 2:
                paths.append(path)
        current, last = [], None

    for a, e in zip(starts.tolist(), ends.tolist()):
        if segment_inside[a]:
            block = points[a:e + 1]
            if last is not None and last[0] == block[0, 0] and last[1] == block[0, 1]:
                current.append(block[1:])
            else:
                flush()
                current.append(block)
            last = (block[-1, 0], block[-1, 1])
            continue
        for s in range(a, e):
            if not (finite[s] and finite[s + 1]):
                flush()
                continue
            clipped = clip_segment(points[s, 0], points[s, 1], points[s + 1, 0], points[s + 1, 1], rect)
            if clipped is None:
                flush()
                continue
            ax, ay, bx, by = clipped
            if last is not None and abs(last[0] - ax) < 1e-9 and abs(last[1] - ay) < 1e-9:
                current.append(np.array([[bx, by]]))
            else:
                flush()
                current.append(np.array([[ax, ay], [bx, by]]))
            last = (bx, by)
            if (ax, ay, bx, by) != (points[s, 0], points[s, 1], points[s + 1, 0], points[s + 1, 1]) and \
                    (bx, by) != (points[s + 1, 0], points[s + 1, 1]):
                flush()
    flush()
    return paths


def trace_points(times, values, t0, t1, scale, rect):
    """Pixel polyline for a trace: raw when sparse, min/max columns when dense (§5.8)."""
    left, top, right, bottom = rect
    width, height = right - left, bottom - top
    if t1 <= t0 or width <= 0 or height <= 0:
        return []
    div_px = height / VERTICAL_DIVISIONS
    centre = top + height / 2
    times = np.asarray(times, dtype=float)
    values = np.asarray(values, dtype=float)

    def to_y(v):
        with np.errstate(over="ignore", invalid="ignore"):
            return centre - ((v - scale.offset) / scale.volts_per_div + scale.position_div) * div_px

    def to_x(t):
        return left + (t - t0) / (t1 - t0) * width

    columns = max(1, int(width))
    inside = int(np.count_nonzero((times >= t0) & (times <= t1)))
    if inside <= 2 * columns:
        return clip_polyline(to_x(times), to_y(values), rect)
    paths = []
    # Decimate each finite run separately so a NaN gap stays a gap.
    finite = np.isfinite(values)
    breaks = np.flatnonzero(np.diff(finite.astype(np.int8)) != 0) + 1
    edges = np.concatenate(([0], breaks, [len(values)]))
    for a, b in zip(edges[:-1], edges[1:]):
        if not finite[a]:
            continue
        run_t, run_v = times[a:b], values[a:b]
        cols, lo, hi, (head, tail) = decimate_minmax(run_t, run_v, t0, t1, columns)
        if not len(cols):
            continue
        xs = left + (cols + 0.5) * width / columns
        x = np.repeat(xs, 4)
        y = np.column_stack((head, lo, hi, tail)).reshape(-1)
        # Join the samples just outside the window so edges still reach the frame.
        before = np.flatnonzero(run_t < t0)
        after = np.flatnonzero(run_t > t1)
        if len(before):
            x = np.concatenate(([to_x(run_t[before[-1]])], x))
            y = np.concatenate(([run_v[before[-1]]], y))
        if len(after):
            x = np.concatenate((x, [to_x(run_t[after[0]])]))
            y = np.concatenate((y, [run_v[after[0]]]))
        paths.extend(clip_polyline(x, to_y(y), rect))
    return paths


# --------------------------------------------------------------------------- measurements

@dataclass(frozen=True)
class Measurements:
    vmax: float | None = None
    vmin: float | None = None
    vpp: float | None = None
    mean: float | None = None
    rms: float | None = None
    ac_rms: float | None = None
    frequency: float | None = None
    period: float | None = None
    whole_periods: bool = False
    flat: bool = False
    floor: float = AUTO_FLOOR_V
    duty: float | None = None
    rise: float | None = None
    fall: float | None = None
    partial: bool = False   # measured on an incomplete window: extremes shown with '≈'


def _peak(values, index, sign):
    """The extreme sample, refined by a parabola only where the peak is smooth.

    The vertex of the parabola through the sample and its neighbours recovers a sine's true
    peak between samples. At a sharp corner (a square wave's foot, an RC charge that switches)
    the same parabola invents an overshoot of up to 1/8 of the edge's one-sample jump, so the
    vertex is used only when the curvature is locally symmetric: the second differences
    centred on both neighbours agree in sign and stay within a factor of two of the centre's.
    """
    n = len(values)
    y1 = values[index]
    if 0 < index < n - 1:
        y0, y2 = values[index - 1], values[index + 1]
        if (sign > 0 and y0 < y1 and y2 < y1) or (sign < 0 and y0 > y1 and y2 > y1):
            denominator = y0 - 2 * y1 + y2
            if denominator != 0:
                p = 0.5 * (y0 - y2) / denominator
                smooth = True
                for centre in (index - 1, index + 1):
                    if 0 < centre < n - 1:
                        neighbour = values[centre - 1] - 2 * values[centre] + values[centre + 1]
                        ratio = neighbour / denominator
                        if not 0.5 <= ratio <= 2.0:
                            smooth = False
                if smooth and abs(p) <= 0.5:
                    return float(y1 - 0.25 * (y0 - y2) * p)
    return float(y1)


def rising_crossings(times, values, vmax, vmin):
    middle = vmax / 2 + vmin / 2
    found, _ = edge_crossings(times, values, middle, +1, 0.1 * (vmax - vmin))
    return found


def _window_integrals(t, v, a, b):
    """Trapezoid integrals of v and v² over [a, b] with linearly interpolated ends."""
    i0 = int(np.searchsorted(t, a, "right"))
    i1 = int(np.searchsorted(t, b, "left"))
    tt = np.concatenate(([a], t[i0:i1], [b]))
    vv = np.concatenate(([np.interp(a, t, v)], v[i0:i1], [np.interp(b, t, v)]))
    dt = np.diff(tt)
    mean_v = (vv[:-1] + vv[1:]) / 2
    sq = (vv[:-1] ** 2 + vv[1:] ** 2) / 2
    return float(np.sum(dt * mean_v)), float(np.sum(dt * sq))


def measure(times, raw, period_hint=None, *, edges=True):
    """Vpp/extremes (parabolic), mean/RMS over whole periods, frequency (§4.7).

    edges=False skips duty cycle and rise/fall times (S4), which the strip shows only
    for the active channel.
    """
    t = np.asarray(times, dtype=float)
    v = np.asarray(raw, dtype=float)
    keep = np.isfinite(t) & np.isfinite(v)
    t, v = t[keep], v[keep]
    if len(t) < 2 or t[-1] <= t[0]:
        if len(t) == 1:
            value = float(v[0])
            return Measurements(value, value, 0.0, value, abs(value), 0.0, flat=True)
        return Measurements()
    vmax = _peak(v, int(np.argmax(v)), +1)
    vmin = _peak(v, int(np.argmin(v)), -1)
    vpp = vmax - vmin
    whole_integral, _ = _window_integrals(t, v, t[0], t[-1])
    overall_mean = whole_integral / (t[-1] - t[0])
    floor = max(AUTO_FLOOR_V, AUTO_FLOOR_REL * abs(overall_mean))
    flat = vpp < 2 * floor
    crossings = np.zeros(0) if flat else rising_crossings(t, v, vmax, vmin)
    period = frequency = None
    window = None
    if len(crossings) >= 2:
        period = float(np.mean(np.diff(crossings)))
        frequency = 1 / period if period > 0 else None
        window = (float(crossings[0]), float(crossings[-1]))
    elif period_hint and period_hint > 0 and t[-1] - t[0] >= period_hint:
        count = math.floor((t[-1] - t[0]) / period_hint + 1e-9)
        window = (float(t[-1] - count * period_hint), float(t[-1]))
    if window is not None and window[1] > window[0]:
        integral, square = _window_integrals(t, v, *window)
        duration = window[1] - window[0]
        whole = True
    else:
        integral, square = _window_integrals(t, v, t[0], t[-1])
        duration = t[-1] - t[0]
        whole = False
    mean = integral / duration
    rms = math.sqrt(max(square / duration, 0.0))
    ac_rms = math.sqrt(max(rms * rms - mean * mean, 0.0))
    duty = rise = fall = None
    if edges and period and not flat:
        duty, rise, fall = _edges(t, v, vmax, vmin, crossings, period)
    return Measurements(vmax, vmin, vpp, mean, rms, ac_rms, frequency, period, whole, flat, floor, duty, rise, fall)


def _edges(t, v, vmax, vmin, crossings, period):
    """Duty cycle and 10–90 % rise/fall times (S4)."""
    middle = vmax / 2 + vmin / 2
    falling, _ = edge_crossings(t, v, middle, -1, 0.1 * (vmax - vmin))
    duty = None
    if len(crossings) and len(falling):
        start = crossings[0]
        after = falling[falling > start]
        if len(after):
            high = after[0] - start
            duty = max(0.0, min(1.0, high / period))
    low10, high90 = vmin + 0.1 * (vmax - vmin), vmin + 0.9 * (vmax - vmin)
    hyst = 0.05 * (vmax - vmin)
    r10, _ = edge_crossings(t, v, low10, +1, hyst)
    r90, _ = edge_crossings(t, v, high90, +1, hyst)
    f90, _ = edge_crossings(t, v, high90, -1, hyst)
    f10, _ = edge_crossings(t, v, low10, -1, hyst)

    def spans(starts, stops):
        values = []
        for a in starts:
            later = stops[stops > a]
            if len(later) and later[0] - a < period / 2:
                values.append(later[0] - a)
        return float(np.median(values)) if values else None

    return duty, spans(r10, r90), spans(f90, f10)


@dataclass(frozen=True)
class Relation:
    ratio: float | None = None
    db: float | None = None
    phase_deg: float | None = None
    method: str = "none"


def _wrap_degrees(value):
    wrapped = math.remainder(value, 360.0)
    return 180.0 if wrapped == -180.0 else wrapped


def _dft(t, v, frequency, a, b):
    """Single-bin DFT of v at `frequency` over exactly [a, b] (whole periods), DC removed.

    The window gets linearly interpolated end samples, as _window_integrals does, so it spans
    exactly count/f however the sample grid falls. Without them the window is up to one step
    short and a DC bias leaks into the bin by about DC·δ, which is comparable to the AC term
    for a small signal on a large bias. The trapezoid-weighted window mean is also subtracted,
    so no residual DC can reach the bin.
    """
    i0 = int(np.searchsorted(t, a, "right"))
    i1 = int(np.searchsorted(t, b, "left"))
    if i1 - i0 < 2 or not b > a:
        return None
    tt = np.concatenate(([a], t[i0:i1], [b]))
    vv = np.concatenate(([np.interp(a, t, v)], v[i0:i1], [np.interp(b, t, v)]))
    dt = np.diff(tt)
    weights = np.zeros(len(tt))
    weights[:-1] += dt / 2
    weights[1:] += dt / 2
    total = float(np.sum(weights))
    if not total > 0:
        return None
    mean = float(np.sum(weights * vv)) / total
    # Phase is taken from the window start: both channels share it, and small arguments keep
    # the exponential precise late in a long run.
    return complex(np.sum(weights * (vv - mean) * np.exp(-1j * math.tau * frequency * (tt - a))))


def relate(t, a, b, frequency=None, period_hint=None):
    """Gain and phase of CH1 (a) relative to CH2 (b) (§4.7)."""
    t = np.asarray(t, dtype=float)
    a = np.asarray(a, dtype=float)
    b = np.asarray(b, dtype=float)
    keep = np.isfinite(t) & np.isfinite(a) & np.isfinite(b)
    t, a, b = t[keep], a[keep], b[keep]
    if len(t) < 3:
        return Relation()
    # Flat reference check without a full measurement (the DFT path needs nothing else).
    b_high, b_low = float(b.max()), float(b.min())
    if b_high / 2 - b_low / 2 < max(AUTO_FLOOR_V, AUTO_FLOOR_REL * abs(b_low / 2 + b_high / 2)):
        return Relation()
    if frequency and frequency > 0:
        count = math.floor((t[-1] - t[0]) * frequency + 1e-9)
        if count >= 1:
            end = t[-1]
            start = end - count / frequency
            x1 = _dft(t, a, frequency, start, end)
            x2 = _dft(t, b, frequency, start, end)
            if x1 is not None and x2 is not None and abs(x2) > 0:
                ratio = abs(x1) / abs(x2)
                db = 20 * math.log10(ratio) if ratio > 0 else None
                phase = _wrap_degrees(math.degrees(np.angle(x1) - np.angle(x2)))
                return Relation(ratio, db, phase, "dft")
    reference = measure(t, b, period_hint, edges=False)
    signal = measure(t, a, period_hint, edges=False)
    if reference.flat or not reference.ac_rms:
        return Relation()
    ratio = signal.ac_rms / reference.ac_rms if signal.ac_rms is not None else None
    db = 20 * math.log10(ratio) if ratio else None
    phase = None
    period = reference.period
    if period and not signal.flat:
        ref_cross = rising_crossings(t, b, reference.vmax, reference.vmin)
        sig_cross = rising_crossings(t, a, signal.vmax, signal.vmin)
        if len(ref_cross) and len(sig_cross):
            t2 = ref_cross[0]
            t1 = sig_cross[int(np.argmin(np.abs(sig_cross - t2)))]
            phase = _wrap_degrees(-360.0 * (t1 - t2) / period)
    return Relation(ratio, db, phase, "rms")


# --------------------------------------------------------------------------- budget

class BudgetController:
    """Shrink the worker's batch budget when GUI ticks run late; throttle when hidden (§5.13).

    Late means later than this timer ticks by itself, not later than its nominal interval. A
    coarse system timer serves a 16 ms interval after 10 and 20 ms in turn, and an event loop
    that only wakes every 10 ms (QTest.qWait, a throttled background process) also drops ticks
    and averages 19 to 20 ms, both with nothing in the way. Counting only the late gaps reads
    either as lasting lateness and pins the budget at its floor. So the excess over the nominal
    interval is smoothed with its sign (a tick that catches up cancels the late one before it),
    one tick counts as at most one interval late (a lone stall is not lasting lateness), and
    whatever excess remains while the budget is at its floor is the timer's own: only lateness
    beyond that is held against the worker.
    """

    def __init__(self):
        self.budget = BATCH_BUDGET_S
        self.excess = 0.0       # smoothed (tick gap - nominal interval), signed, over about 16 ticks
        self.slow = 0.0         # the same over about a second (16 ticks while at the floor)
        self.normal = 0.0       # the excess this timer shows with the worker out of its way
        self.lateness = 0.0     # excess - normal

    def next_budget(self, foreground, tick_gap_s, nominal_s):
        if not foreground:
            return HIDDEN_BATCH_BUDGET_S
        late = min(tick_gap_s - nominal_s, nominal_s)
        at_floor = self.budget <= MIN_BATCH_BUDGET_S
        self.excess += (late - self.excess) / 16
        self.slow += (late - self.slow) / (16 if at_floor else 64)
        # Learnt at the floor. Above it the normal only falls (the timer got better): rising
        # there, it would also take in the lateness the worker causes. At the floor it closes
        # on the excess tick by tick, so the budget never stays pinned there.
        self.normal = max(0.0, self.slow if at_floor else min(self.normal, self.slow))
        self.lateness = self.excess - self.normal
        if self.lateness > LATENESS_BACKOFF_S:
            shrunk = max(MIN_BATCH_BUDGET_S, 0.75 * self.budget)
            # What the worker costs shrinks with its budget; the smoothed excess would only
            # show that many ticks later and cut the budget to the floor in the meantime.
            self.excess -= (1 - shrunk / self.budget) * self.lateness
            self.budget = shrunk
        elif self.lateness < LATENESS_BACKOFF_S / 2:
            self.budget = min(BATCH_BUDGET_S, 1.1 * self.budget)
        return self.budget
