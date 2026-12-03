"""Small-signal frequency response between two nets: the numbers behind a Bode plot."""
# The sweep reuses the linear AC backend, one solve per frequency. The input net is driven by a
# 1 V test source (or by the voltage source already on it) while every other independent source
# is switched off, so supplies become AC ground exactly as in a small-signal analysis. The
# response is V(output) / V(input); it does not depend on the circuit's own AC amplitude or mode.

import math
from dataclasses import dataclass, replace

import numpy as np

from circuitlab.math.linear import NodalBackend
from circuitlab.model.graph import Component, CircuitError

DEFAULT_START_HZ = 20.0
DEFAULT_STOP_HZ = 20_000.0
DEFAULT_POINTS = 121
TEST_SOURCE = "Vsweep"
NONLINEAR_KINDS = {"D": "diodes", "Q": "transistors", "S": "controlled switches"}


@dataclass(frozen=True)
class FrequencyResponse:
    """Gain and phase of output relative to input at each swept frequency."""

    frequencies: np.ndarray          # Hz, ascending
    response: np.ndarray             # complex V(output) / V(input); nan where the input is 0 V
    input: str
    output: str
    source: str                      # the source that drove the sweep
    unmodeled: tuple = ()            # pinout-only chips that were left unconnected

    @property
    def gain_db(self):
        with np.errstate(divide="ignore", invalid="ignore"):
            return 20 * np.log10(np.abs(self.response))

    @property
    def phase_deg(self):
        """Continuous phase in degrees, starting within (-180, 180]."""
        phase = np.full(len(self.response), np.nan)
        known = np.isfinite(self.response) & (np.abs(self.response) > 0)
        if known.any():
            unwrapped = np.degrees(np.unwrap(np.angle(self.response[known])))
            turns = math.ceil((unwrapped[0] - 180) / 360)
            phase[known] = unwrapped - 360 * turns
        return phase

    def at(self, frequency):
        """Interpolated (gain dB, phase degrees) at one frequency."""
        x = np.log10(self.frequencies)
        return (float(np.interp(math.log10(frequency), x, self.gain_db)),
                float(np.interp(math.log10(frequency), x, self.phase_deg)))

    def cutoffs(self, drop_db=3.0):
        """Frequencies where the gain crosses drop_db below its peak, lowest first."""
        gain = self.gain_db
        if not np.isfinite(gain).any():
            return []
        level = np.nanmax(gain) - drop_db
        x = np.log10(self.frequencies)
        found = []
        for index in range(len(gain) - 1):
            a, b = gain[index], gain[index + 1]
            if np.isfinite(a) and np.isfinite(b) and (a - level) * (b - level) < 0:
                found.append(float(10 ** (x[index] + (level - a) / (b - a) * (x[index + 1] - x[index]))))
        return found


def sweep_frequencies(start=DEFAULT_START_HZ, stop=DEFAULT_STOP_HZ, points=DEFAULT_POINTS):
    """Logarithmically spaced frequencies including both ends."""
    if not (math.isfinite(start) and math.isfinite(stop) and 0 < start < stop):
        raise CircuitError("Sweep frequencies must be positive, with the start below the stop.")
    return np.geomspace(start, stop, max(2, int(points)))


def sweep_nodes(circuit):
    """Nets a sweep can drive or observe, in circuit order, without the ground references."""
    return [node for node in circuit.nodes if node not in circuit.grounds]


class FrequencySweep:
    """A circuit prepared for repeated AC solves between one input and one output net."""

    def __init__(self, circuit, input, output, *, backend=None):
        self.backend = backend or NodalBackend()
        self.input = circuit.resolve_wire(input)
        self.output = circuit.resolve_wire(output)
        for name, node in (("input", self.input), ("output", self.output)):
            if node not in circuit.nodes:
                raise CircuitError(f'The sweep {name} "{node}" is not a net of this circuit.')
        if self.input in circuit.grounds:
            raise CircuitError("Choose an input net other than ground.")
        blocked = sorted({NONLINEAR_KINDS[part.kind] for part in circuit.components
                          if part.kind in NONLINEAR_KINDS})
        if blocked or circuit.comparators:
            kinds = ", ".join(blocked + (["comparators"] if circuit.comparators else []))
            raise CircuitError(f"A frequency sweep needs a linear circuit, and this one has {kinds}. "
                               "Use the oscilloscope for its time-domain response.",
                               code="UnsupportedComponent")
        # A pinout-only chip has no electrical model: for a sweep its pins are simply open.
        self.unmodeled = tuple(dict.fromkeys(
            instance.name for instance in circuit.instances if not instance.model_available))
        if self.unmodeled:
            circuit = replace(circuit, instances=[i for i in circuit.instances if i.model_available])
        self.circuit, self.source = self._small_signal(circuit)

    def _small_signal(self, circuit):
        # Drive through the voltage source already on the input net when there is one; a second
        # ideal source across the same two nets would make the network inconsistent.
        own = next((part.name for part in circuit.components
                    if part.kind == "V" and part.is_source
                    and {part.p, part.n} - circuit.grounds == {self.input}), None)
        parts = []
        for part in circuit.components:
            if part.kind in "VI" and part.is_source:
                amplitude = 0
                if part.name == own:
                    amplitude = 1 if part.p == self.input else -1
                part = replace(part, value=amplitude, dc=0, pulse=None, dc_only=False)
            elif part.kind == "O" and part.opamp is not None:
                # Rail limits and slew are large-signal effects; the sweep is small-signal.
                part = replace(part, opamp=replace(part.opamp, output_min=None, output_max=None, slew=None))
            parts.append(part)
        if own is None:
            ground = "0" if "0" in circuit.grounds else next(iter(circuit.grounds), "0")
            taken = {part.name.casefold() for part in parts}
            name = TEST_SOURCE
            while name.casefold() in taken:
                name += "_"
            parts.append(Component(name, "V", self.input, ground, 1))
        known = {key: value for key, value in circuit.known.items() if key not in {"f", "T", "w"}}
        return replace(circuit, mode="ac", components=parts, known=known), own or "test source"

    def point(self, frequency):
        """Complex V(output) / V(input) at one frequency."""
        network = self.backend.solve(self.circuit, ac=True, frequency=float(frequency))
        index = {node: position for position, node in enumerate(network.nodes)}

        def voltage(node):
            return complex(network.voltage[index[node]]) if node in index else 0j

        reference = voltage(self.input)
        return voltage(self.output) / reference if abs(reference) > 1e-300 else complex("nan")

    def run(self, frequencies):
        frequencies = np.asarray(frequencies, dtype=float)
        response = np.array([self.point(frequency) for frequency in frequencies], dtype=complex)
        return FrequencyResponse(frequencies, response, self.input, self.output, self.source, self.unmodeled)


def frequency_response(circuit, input, output, *, start=DEFAULT_START_HZ, stop=DEFAULT_STOP_HZ,
                       points=DEFAULT_POINTS, backend=None):
    """Sweep the gain and phase of output relative to input over a logarithmic range."""
    return FrequencySweep(circuit, input, output, backend=backend).run(sweep_frequencies(start, stop, points))
