"""Implicit time-domain simulation and nonlinear transistor operating points."""
# Time simulation retains capacitor voltage and inductor current between implicit steps.
# Nonlinear device currents are iterated against that stamped network, with bounded retries
# at difficult transitions rather than silently accepting an unconverged sample.

import math
import os
import warnings
from itertools import chain
from types import SimpleNamespace

import numpy as np
from scipy import linalg

from circuitlab.model.graph import CircuitError, ground_references
from circuitlab.model.potentiometer import expand_potentiometers
from circuitlab.math.diodes import diode_current, diode_charge
from circuitlab.model.diode import DiodeModel, THERMAL_VOLTAGE as DIODE_THERMAL_VOLTAGE
from circuitlab.math.equations import solve_known
from circuitlab.math.results import Network, fold_potentiometers
from circuitlab.math.behavioral import equation_value, expand_math, fold_math
from circuitlab.math.behavior_state import BehaviorState
from circuitlab.math.audio import expand_audio, fold_audio
from circuitlab.math.comparators import expand_comparators, fold_comparators, validate_comparator_ranges
from circuitlab.math.opamps import (common_inputs, common_inverse, common_results,
                                   has_output_limits, validate_common_ranges, validate_output_limits)

# Generic room-temperature Ebers–Moll parameters.
# All native BJTs share these idealized parameters; named SPICE models
# are not evaluated here. Junction voltages are normalized by thermal
# voltage, and forward/reverse gains determine the associated base currents.
SATURATION_CURRENT = 1e-15
THERMAL_VOLTAGE = 0.02585
FORWARD_GAIN = 100
REVERSE_GAIN = 2
# Step refinement is bounded and is triggered by nonlinear convergence
# failure. It is not a local truncation-error estimator for waveform accuracy.
MAX_STEP_HALVINGS = 18
# Voltage-controlled switches use a smooth tanh transition around their
# threshold. This voltage scale sets its width, avoiding a discontinuous
# conductance jump in the Newton equations.
SWITCH_TRANSITION = 0.05
# Integration methods for capacitor and inductor companions. Backward Euler is the
# engine default; second-order Gear (BDF2) is opt-in and falls back to a BE step
# whenever it lacks two equally spaced history points.
INTEGRATION_METHODS = ("be", "bdf2")
# Backward Euler steps after a pulse corner before BDF2 resumes. BDF2 rings (complex roots)
# on stiff nodes with h/tau > 0.5; restarting right after a source kink leaves about 1 % of
# the remaining error to ring past the source's level. Five damped BE steps first keep a
# pulse-driven RC within ~0.01 % of its source levels at any h/tau.
BDF2_RESTART_STEPS = 5
# Linear fast path (TimeDomain._fast_iterate): when a cached factorisation of a stamp may replace
# scipy.linalg.solve. A stamp first serves FAST_PATH_WARMUP calls on the Newton path, so instances
# that live for a few samples (one per value edit in the oscilloscope) never pay for the check.
FAST_PATH_WARMUP = 32
# The cached solver must then equal scipy.linalg.solve byte for byte on FAST_PATH_PROBES right-hand
# sides, FAST_PATH_PROBES_PER_CALL of them per call so that no sample pays for the whole check.
FAST_PATH_PROBES = 64
FAST_PATH_PROBES_PER_CALL = 2
# Afterwards every FAST_PATH_AUDIT-th replayed call repeats the comparison on its own right-hand side.
FAST_PATH_AUDIT = 256


class SimulationCancelled(Exception):
    """A caller's cancel token stopped advance() before the sample was committed.

    Deliberately not a CircuitError/ValueError, so step-refinement retries never
    swallow it; the simulation remains at its last fully committed sample.
    """

    def __init__(self, time=None):
        super().__init__("Simulation step cancelled.")
        self.time = time


def source_frequency(circuit):
    """Resolve the shared AC source frequency without assuming a default waveform."""
    # DC sources need no oscillator. AC/mixed sources need one shared frequency
    # to turn their RMS phasors into instantaneous cosine waveforms.
    if circuit.mode == "dc":
        return None
    if circuit.mode not in {"ac", "mixed"}:
        raise CircuitError("Run time simulation on a connected DC, AC, or DC + AC circuit.")
    # Reuse reversible f, T, w inference without feeding unrelated circuit
    # quantities into that solve. Conflicting frequency descriptions are an
    # error, and a missing frequency is never replaced by an arbitrary default.
    known = {key: value for key, value in circuit.known.items() if key in {"f", "T", "w"}}
    values, notes, _ = solve_known("ac", known)
    if any("conflict" in note.lower() for note in notes):
        raise CircuitError("Resolve the conflicting AC frequency quantities before running.")
    if "f" not in values:
        raise CircuitError("Enter the AC frequency (f, T, or w) before running the oscilloscope.",
                           code="MissingFrequency")
    return values["f"]


def _scipy_solve(matrix, vector):
    """The dense solve iterate() makes, or None where iterate() would abandon its attempt."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", linalg.LinAlgWarning)
            return linalg.solve(matrix, vector, check_finite=False)
    except (ValueError, linalg.LinAlgError):
        return None


def _solver_candidates(matrix):
    """Cached factorisations scipy.linalg.solve may be using for this stamp; empty when none is safe."""
    # scipy picks its LAPACK routine from the matrix structure, differently in different versions. It has
    # dedicated routines for diagonal, triangular and tridiagonal matrices, so a stamp qualifies only with
    # an entry two or more places from the diagonal on both sides.
    if not (np.tril(matrix, -2).any() and np.triu(matrix, 2).any()):
        return []
    getrf, getrs, sytrf, sytrs, sytrf_lwork = linalg.get_lapack_funcs(
        ("getrf", "getrs", "sytrf", "sytrs", "sytrf_lwork"), (matrix,))
    lu, pivots, info = getrf(matrix)
    if info:
        return []
    candidates = [lambda b: getrs(lu, pivots, b)[0]]
    if np.array_equal(matrix, matrix.T):
        # A symmetric stamp is solved by Cholesky if positive definite, otherwise by sytrf (newer scipy)
        # or LU (older). A diagonal entry <= 0 rules Cholesky out; without one the stamp is left alone.
        if (matrix.diagonal() > 0).all():
            return []
        work, _ = sytrf_lwork(len(matrix), lower=0)      # scipy's workspace; another size gives other bits
        ldl, ipiv, info = sytrf(matrix, lower=0, lwork=int(work.real))
        if info == 0:
            candidates.append(lambda b: sytrs(ldl, ipiv, b, lower=0)[0])
    return candidates


def _solver_check(matrix):
    """Generator: None while probes remain, then the cached solver for this stamp, or False."""
    candidates = _solver_candidates(matrix)
    probes = ()
    if candidates:
        rng = np.random.default_rng(len(matrix))
        probes = rng.standard_normal((FAST_PATH_PROBES, len(matrix)))
        # Every other probe is sparse with a wide range of magnitudes, as a step's residual is.
        sparse = probes[1::2]
        sparse *= 10.0 ** rng.uniform(-12, 4, sparse.shape) * (rng.random(sparse.shape) < 0.5)
    for start in range(0, len(probes), FAST_PATH_PROBES_PER_CALL):
        for probe in probes[start:start + FAST_PATH_PROBES_PER_CALL]:
            expected = _scipy_solve(matrix, probe)
            candidates = [solve for solve in candidates
                          if expected is not None and solve(probe).tobytes() == expected.tobytes()]
        if not candidates:
            break
        if start + FAST_PATH_PROBES_PER_CALL < len(probes):
            yield None
    # Two survivors agree with scipy on every probe, yet one of them is not scipy's routine and differs
    # on other right-hand sides. Only a single survivor is trusted.
    yield candidates[0] if len(candidates) == 1 else False


class TimeDomain:
    """Stamp a circuit once and advance its capacitor and inductor state."""

    # Prepare fixed topology, branch indices, and matrix storage once so each sample only
    # updates source targets, history terms, and nonlinear device contributions.
    def __init__(self, circuit, step=None, *, method="be", fast_path=None):
        if method not in INTEGRATION_METHODS:
            raise CircuitError(f"Unknown integration method {method!r}; use 'be' or 'bdf2'.",
                               code="UnknownIntegrator")
        self.method = method
        # A cancel token (any object with is_set()) is installed only for the
        # duration of advance(); iterate() reads it on every Newton iteration.
        self._cancel = None
        # fast_path=False, or CIRCUITLAB_FAST_PATH=0 in the environment, keeps every step on the Newton path.
        # Read once, when the first step builds the plan (_fast_plan); assigning it later changes nothing.
        self.fast_path = (os.environ.get("CIRCUITLAB_FAST_PATH", "1").strip().lower() not in {"0", "off", "false", "no"}
                          if fast_path is None else bool(fast_path))
        self._fast = None      # None: not decided; False: this instance never takes the fast path; else its plan
        # Validate schematic-only models and missing values before allocating a
        # numerical system, preserving the compiler's useful source diagnostics.
        circuit.require_models()
        circuit.require_values()
        self.circuit = circuit
        # Expand potentiometers into electrical legs, retaining a map for reports.
        # The generated leg count/type can change at end stops, so live state
        # transfer below uses identities rather than assuming fixed array indexes.
        self.comparator_circuit = expand_comparators(circuit)
        self.audio_circuit = expand_audio(self.comparator_circuit)
        self.expanded_circuit = expand_math(self.audio_circuit)
        self.parts, self.potentiometers = expand_potentiometers(self.expanded_circuit)
        self.nodes = tuple(dict.fromkeys((*self.comparator_circuit.nodes, *self.expanded_circuit.nodes)))
        # step=None builds a DC-bias system: capacitors are open and inductors
        # have zero voltage drop. A positive step h builds backward-Euler storage
        # companions; their history terms are supplied on each advance.
        self.step = step
        if step is not None and (not math.isfinite(step) or step <= 0):
            raise CircuitError("Enter a positive time step.")
        self.time = 0.0
        # Keep oscillator phase separate from elapsed time so a frequency edit
        # can preserve the phase at the edit instant instead of restarting it.
        self.phase_offset = 0.0
        # A specified frequency-domain impedance has no native time evolution.
        # The native model accepts physical R/C/L plus its supported ideal sources
        # and devices; it does not invent a realization for a theoretical Z.
        if any(part.kind == "Z" for part in self.parts):
            raise CircuitError("Theoretical impedance Z has no time-domain model. "
                               "Use physical R/L/C components for transient or nonlinear simulation.", code="UnsupportedComponent")
        if not self.parts:
            raise CircuitError("Run time simulation on a connected circuit.")
        self.frequency = source_frequency(circuit)
        if len({part.name.casefold() for part in self.parts}) != len(self.parts):
            raise CircuitError("Give each component a unique name before simulating.")
        if any(part.kind not in {"R", "K", "C", "L", "V", "I", "O", "Q", "S", "B", "G", "D"} for part in self.parts):
            raise CircuitError("Use R, C, L, voltage/current sources, ideal op amps, diodes, BJTs, or switches in time simulation.")
        if any(part.kind == "Q" and part.model for part in self.parts):
            raise CircuitError("Named BJT models require SPICE. Omit the model to use the built-in generic transistor.")
        if not any(set(part.terminal_nets) & circuit.grounds for part in self.parts):
            raise CircuitError("Connect the circuit to a ground node.")
        # Choose one voltage reference per detected domain. Q/S terminal sets
        # participate in that domain detection; ideal op amps use only their
        # output branch p/n here, so sensing pins do not join return domains.
        connections = (
            terminals for part in self.parts for terminals in (
                (part.terminal_nets,) if part.kind in {"Q", "S"} else
                ((part.p, part.n), (part.vplus, part.vminus))
                if part.kind == "O" and part.opamp and part.opamp.supply_current else
                ((part.p, part.n),)
            )
        )
        # Finite common input impedances connect their sensing nodes to return.
        self.references = ground_references(circuit.grounds, chain(
            connections, ((p, n) for part in self.parts for p, n, _ in common_inputs(part)),
        ))
        self.references.setdefault("0", "0")
        self.unknown = [i for i, net in enumerate(self.nodes) if self.references.get(net) != net]
        indices = {net: i for i, net in enumerate(self.nodes)}
        self.node_rows = {self.nodes[index]: row for row, index in enumerate(self.unknown)}
        # Here incidence is branch-by-node: each row gives Vp-Vn when multiplied
        # by the full node-voltage vector. This orientation also makes capacitor
        # history arrays naturally indexable by expanded component position.
        self.incidence = np.zeros((len(self.parts), len(self.nodes)))
        # State order is [non-reference node voltages; currents through V/O/L].
        # Voltage sources, ideal op-amp outputs, and inductors require branch-current
        # unknowns. rows maps their component indexes to full matrix/state positions.
        self.voltage_rows = [
            i for i, part in enumerate(self.parts) if part.kind in {"V", "O", "L", "B", "D"}
        ]
        rows = {i: len(self.unknown) + n for n, i in enumerate(self.voltage_rows)}
        size = len(self.unknown) + len(rows)
        if not size:
            raise CircuitError("Connect the circuit to at least one non-ground node.")
        # The fixed real matrix contains linear KCL and voltage constraints.
        # target is the fixed source RHS. Per-step waveforms/history and nonlinear
        # device currents are evaluated separately rather than accumulating into it.
        self.matrix = np.zeros((size, size))
        self.target = np.zeros(size)
        # capacitors maps component index -> C/h; inductors maps current row -> L/h.
        # Waveform dictionaries identify which RHS rows or KCL branches change.
        # Transistor/switch records hold their fixed voltage/current projection data.
        self.capacitors = {}
        self.inductors = {}
        self.pulses = {}
        self.ac_voltage = {}
        self.ac_current = {}
        self.diodes = []
        self.previous_diode_charge = {}
        self.transistors = []
        self.switches = []
        self.opamps = []
        self.output_limits = {}
        self.quiescent = []
        self.behavioral = []
        self.controlled = []
        self.direct_current = np.zeros(len(self.parts))
        self.conductance = np.zeros(len(self.parts))
        self.base_current = {}
        inputs, outputs = [], []

        # Each branch current is positive from p to n. A reduced incidence row
        # projects node unknowns to branch voltage and branch current back to KCL.
        # For a BJT, p/n are collector/emitter; its base is handled separately.
        for i, part in enumerate(self.parts):
            p, n = indices[part.p], indices[part.n]
            self.incidence[i, p] += 1
            self.incidence[i, n] -= 1
            line = self.incidence[i, self.unknown]
            # Ordinary two-terminal branches need distinct nodes. Nonlinear devices
            # may have tied terminals, whose projections cancel through the +=/-= stamps.
            if part.kind not in {"Q", "S"} and p == n:
                raise CircuitError(f"{part.label} needs two distinct nodes.")
            value = part.value
            if part.kind in "RKCL" and (value.imag or not math.isfinite(value.real) or value.real <= 0):
                raise CircuitError(f"{part.label} requires a valid real component value.")
            source = value.real
            # Sources are real DC values or RMS AC phasors plus a real mixed-mode
            # offset. Store sqrt(2)*phasor as a complex peak coefficient; its real
            # projection at the step endpoint supplies the instantaneous waveform.
            if part.kind in "VI":
                if not all(math.isfinite(v) for v in (value.real, value.imag, part.dc.real, part.dc.imag)):
                    raise CircuitError(f"{part.label} requires finite source values.")
                if (self.frequency is None and value.imag) or (circuit.mode == "mixed" and part.dc.imag):
                    raise CircuitError(f"{part.label} requires a real DC value.")
                if self.frequency is not None:
                    source = part.dc.real if circuit.mode == "mixed" or part.dc_only else 0
                    peak = 0j if part.dc_only else math.sqrt(2) * value
                    if not math.isfinite(peak.real) or not math.isfinite(peak.imag):
                        raise CircuitError(f"{part.label} peak source value exceeds the numeric range.")
            # Sense in_plus minus in_minus without assigning input-pin current.
            # The ideal op amp constrains this voltage to zero; a controlled switch
            # uses it to determine output conductance. Op-amp supply pins do not clip output.
            if part.kind in {"O", "S", "G"}:
                sense = np.zeros(len(self.nodes))
                sense[indices[part.in_plus]] += 1
                sense[indices[part.in_minus]] -= 1
                if part.kind == "O":
                    rejection = common_inverse(part.opamp)
                    sense[indices[part.in_plus]] += rejection / 2
                    sense[indices[part.in_minus]] += rejection / 2
                    sense[indices[part.n]] -= rejection
                    for high, low, resistance in common_inputs(part):
                        shunt = np.zeros(len(self.nodes))
                        shunt[indices[high]] += 1
                        shunt[indices[low]] -= 1
                        shunt = shunt[self.unknown]
                        self.matrix[:len(line), :len(line)] += np.outer(shunt, shunt) / resistance
            # R and manual switch K contribute G=1/R. For a capacitor and finite h,
            # backward Euler gives i_new=(C/h)*(v_new-v_old): stamp C/h here and
            # place +(C/h)*v_old on the KCL RHS during advance_once().
            if part.kind in "RKC":
                admittance = 1 / value.real if part.kind in {"R", "K"} else (value.real / step if step else 0)
                self.conductance[i] = admittance
                self.matrix[:len(line), :len(line)] += admittance * np.outer(line, line)
                if step and part.kind == "C":
                    self.capacitors[i] = admittance
            # Move a prescribed p->n current to the KCL RHS with a minus sign.
            # direct_current retains its DC contribution for operating-point reports.
            elif part.kind == "I":
                self.target[:len(line)] -= source * line
                self.direct_current[i] = source
                if self.frequency is not None and value:
                    self.ac_current[i] = peak
            elif part.kind == "G":
                self.matrix[:len(line), :len(line)] += source * np.outer(line, sense[self.unknown])
                self.controlled.append((i, source, sense))
            # A voltage-defined branch adds its unknown current to node KCL. Its
            # extra equation is either a specified branch voltage, ideal op-amp input
            # equality, or the implicit inductor relation.
            elif i in rows:
                row = rows[i]
                self.matrix[:len(line), row] = line
                if part.kind == "D":
                    branch = np.zeros(size)
                    branch[:len(line)] = line
                    self.diodes.append((i, row, branch, part.diode or DiodeModel()))
                    self.previous_diode_charge[i] = 0.0
                elif part.kind == "O":
                    self.matrix[row, :len(line)] = sense[self.unknown]
                    if part.opamp:
                        model = part.opamp
                        memory = 1 / math.tau / model.bandwidth / step if model.bandwidth and step else 0.0
                        inverse = model.inverse_gain + memory
                        self.matrix[row, :len(line)] -= inverse * line
                        self.target[row] = -model.offset
                        signal, output = np.zeros(size), np.zeros(size)
                        signal[:len(line)] = sense[self.unknown]
                        output[:len(line)] = line
                        self.opamps.append((i, row, signal, output, inverse, memory, model))
                        if has_output_limits(model):
                            def bound_projection(limit):
                                if limit is None:
                                    return None
                                gradient = np.zeros(size)
                                for net, coefficient in ((part.vplus, limit.vplus), (part.vminus, limit.vminus)):
                                    if coefficient:
                                        if net in self.node_rows:
                                            gradient[self.node_rows[net]] += coefficient
                                        if part.n in self.node_rows:
                                            gradient[self.node_rows[part.n]] -= coefficient
                                return limit.constant, gradient
                            self.output_limits[i] = (bound_projection(model.output_min),
                                                     bound_projection(model.output_max))
                        if model.supply_current:
                            high, low = indices[part.vplus], indices[part.vminus]
                            supply = np.zeros(len(self.nodes))
                            supply[high] += 1
                            supply[low] -= 1
                            self.target[:len(line)] -= model.supply_current * supply[self.unknown]
                            self.quiescent.append((i, high, low, model.supply_current))
                elif part.kind == "B":
                    self.matrix[row, :len(line)] = line
                    self.behavioral.append((i, row, part.behavior))
                else:
                    self.matrix[row, :len(line)] = line
                    if part.kind == "V":
                        self.target[row] = source
                        if self.frequency is not None and value:
                            self.ac_voltage[row] = peak
                        if part.pulse is not None:
                            self.pulses[row] = part.pulse
                    # For an inductor, v_new=(L/h)*(i_new-i_old). The row therefore has
                    # coefficient -L/h on i_new and later RHS -(L/h)*i_old. With no step,
                    # the diagonal stays zero and this becomes the exact DC short constraint.
                    elif part.kind == "L" and step:
                        self.inductors[row] = value.real / step
                        self.matrix[row, row] = -self.inductors[row]
            # Pad voltage projections to the complete state size. Their auxiliary
            # current entries are zero: switch control/output voltages read node
            # voltages, while branch injects the computed output current into KCL.
            elif part.kind == "S":
                control = np.zeros(size)
                control[:len(line)] = sense[self.unknown]
                branch = np.zeros(size)
                branch[:len(line)] = line
                self.switches.append((i, branch, control))
            # Build base-emitter and base-collector voltage tests. Multiplying both
            # voltages and current-flow vectors by sign lets the same junction model
            # handle NPN (+1) and PNP (-1), including tied transistor pins.
            elif part.kind == "Q":
                base = np.zeros(len(self.nodes))
                base[indices[part.base]] += 1
                sign = -1 if part.transistor_type == "pnp" else 1
                be, bc = base.copy(), base.copy()
                be[n] -= 1
                bc[p] -= 1
                tests = np.zeros((2, size))
                tests[:, :len(line)] = sign * np.array([be[self.unknown], bc[self.unknown]])
                inputs.extend(tests)
                # Each junction current contributes collector/emitter transport plus
                # gain-limited base current. These fixed vectors distribute it among
                # the nodal KCL equations; their terminal currents sum to zero.
                flows = np.zeros((2, size))
                flows[:, :len(line)] = sign * np.array([
                    line + be[self.unknown] / FORWARD_GAIN,
                    -line + bc[self.unknown] / REVERSE_GAIN,
                ])
                outputs.extend(flows)
                self.transistors.append((i, sign, indices[part.base], p, n))

        # For N BJTs, inputs has shape (2*N, size) and outputs (size, 2*N).
        # inputs@state is already normalized junction voltage Vjunction/VT.
        # outputs@junction_current then adds all transistor KCL terms at once.
        # Empty dimensions keep the same algebra valid for circuits without BJTs.
        self.inputs = np.asarray(inputs).reshape(len(inputs), size) / THERMAL_VOLTAGE
        self.outputs = np.asarray(outputs).reshape(len(outputs), size).T
        # Start node/current guesses and capacitor history at zero. Node entries
        # are Newton guesses; inductor-current entries also carry physical history.
        # A capacitor's initial voltage can be set independently before advancing.
        self.state = np.zeros(size)
        self.previous_capacitor_voltage = np.zeros(len(self.parts))
        self.half_step = None
        # BDF2 needs one more history point: v_{n-1} branch voltages and i_{n-1}
        # inductor currents (keyed by state row). history_ready marks that both
        # points exist and are exactly one step apart; otherwise a BE step is used.
        self.older_capacitor_voltage = np.zeros(len(self.parts))
        self.older_inductor_current = {}
        self.history_ready = False
        self.be_restart = 0      # BE steps still due after a pulse corner (BDF2_RESTART_STEPS)
        self.bdf2_matrix = None
        if method == "bdf2" and step:
            # Gear-2 companions: i_C = (C/h)(1.5 v_n - 2 v_{n-1} + 0.5 v_{n-2}) adds
            # 0.5 C/h to the BE stamp; the inductor row coefficient becomes -1.5 L/h.
            bdf2 = self.matrix.copy()
            count = len(self.unknown)
            for i, admittance in self.capacitors.items():
                line = self.incidence[i, self.unknown]
                bdf2[:count, :count] += 0.5 * admittance * np.outer(line, line)
            for row, impedance in self.inductors.items():
                bdf2[row, row] = -1.5 * impedance
            self.bdf2_matrix = bdf2
        # Include generated model equations as well as source-level math.
        self.behavior_state = BehaviorState(step=step, equations=(
            part.behavior for part in self.parts if part.kind == "B" and part.behavior is not None
        ))

    # Compare named terminal identities rather than declaration order, allowing value-only
    # source edits to preserve physical simulation history.
    def same_topology(self, circuit):
        """Value edits may reorder declarations, but must retain named connections."""
        # Compare original component names, kinds, and terminal tuples after sorting.
        # This permits declaration reordering and value/position edits while rejecting
        # changed connections or reference declarations.
        def terminals(model):
            return sorted((part.name, part.kind, part.terminal_nets) for part in model.components)
        def equations(model):
            return sorted((eq.name, eq.output, eq.reference, eq.inputs) for eq in model.behavior)
        def state_operations(model):
            def visit(tree):
                if tree[0] == "state":
                    yield tree[2], tree[1]
                for child in tree[1:]:
                    if isinstance(child, tuple) and child and isinstance(child[0], str):
                        yield from visit(child)
            equations = (*model.behavior,
                         *(part.behavior for part in model.components if part.kind == "B" and part.behavior))
            return {state for eq in equations for state in visit(eq.tree)}
        def comparators(model):
            # A modeled comparator replaces its drawn interior only during numerical
            # expansion. Adding/removing that model changes solver nodes even if the
            # original transistor drawing has exactly the same named connections.
            return sorted((part.name, part.plus, part.minus, part.collector, part.emitter,
                           part.vplus, part.vminus, part.members, sorted(part.internal_nodes))
                          for part in model.comparators)
        return (circuit.grounds == self.circuit.grounds and terminals(circuit) == terminals(self.circuit)
                and equations(circuit) == equations(self.circuit)
                and comparators(circuit) == comparators(self.circuit)
                and state_operations(circuit) == state_operations(self.circuit))

    @staticmethod
    def _part_values(parts):
        """Expanded parts by name; equal maps mean no source or component value changed."""
        return {part.name: part for part in parts}

    # Reuse stored capacitor voltage and inductor current only when the topology agrees.
    # A source/value change must not invent a new initial condition for an already running circuit.
    def reconfigure(self, circuit, step=None, *, method=None):
        """Restamp values while retaining physical history; call between sample batches.

        Capacitor voltage and inductor current are carried into the new equations.
        Generated potentiometer short branches may appear or disappear at end stops,
        so state is transferred by node/component identity rather than array index.
        """
        if not self.same_topology(circuit):
            raise CircuitError("Circuit connections changed. Restart the oscilloscope to run the new circuit.",
                               code="TopologyChanged")
        # Restamp into a separate object so validation failures leave this running
        # simulation usable. New matrix sizes/companion coefficients may differ;
        # copy only compatible physical history after construction succeeds.
        updated = TimeDomain(circuit, self.step if step is None else step,
                             method=self.method if method is None else method, fast_path=self.fast_path)
        # Stored voltages are relative to these anchors. Identical terminal names
        # alone are insufficient if restamping selects different voltage references.
        if self.references != updated.references:
            raise CircuitError("Circuit ground references changed. Restart the oscilloscope.", code="TopologyChanged")
        # A value can make a model require rail nets that were not solver nodes before
        # (for example op-amp output limits that track vplus). Same named connections,
        # different solver equations: no stored voltage exists for the new nodes.
        old_nets = {self.nodes[index] for index in self.unknown}
        if set(updated.nodes) != set(self.nodes) or any(
                updated.nodes[index] not in old_nets for index in updated.unknown):
            raise CircuitError("Circuit connections changed. Restart the oscilloscope to run the new circuit.",
                               code="TopologyChanged")
        updated.time = self.time
        updated.phase_offset = self.phase_offset
        updated.be_restart = self.be_restart
        # A value edit steps the solution (a source level or a component jumps), just like a
        # pulse corner: BDF2 history straddling it rings past the new level on stiff nodes
        # (h/tau > 0.5). Keep the carried v_n / i_n (no stored energy is lost) and the older
        # history, but take the next BDF2_RESTART_STEPS steps with backward Euler.
        if updated.frequency != self.frequency or self._part_values(updated.parts) != self._part_values(self.parts):
            updated.be_restart = BDF2_RESTART_STEPS
        # Maintain theta=offset+2*pi*f*time at the edit instant:
        # new_offset=old_offset+2*pi*(old_f-new_f)*time, modulo a full turn.
        # Subsequent steps use the new rate without a phase reset.
        if self.frequency is not None and updated.frequency is not None:
            updated.phase_offset = math.remainder(
                self.phase_offset + math.tau * (self.frequency - updated.frequency) * self.time, math.tau,
            )
        # Remap node guesses by net name, not by the old unknown ordering.
        # Equal reference maps ensure both systems use the same voltage origins.
        voltages = {self.nodes[index]: self.state[row] for row, index in enumerate(self.unknown)}
        for row, index in enumerate(updated.unknown):
            updated.state[row] = voltages[updated.nodes[index]]
        # Auxiliary rows may move, appear, or disappear when a potentiometer leg
        # becomes an exact short. Preserve matching branch currents by name/type;
        # new voltage-constraint currents can start at zero as Newton guesses.
        currents = {(self.parts[index].name, self.parts[index].kind): self.state[len(self.unknown) + row]
                    for row, index in enumerate(self.voltage_rows)}
        for row, index in enumerate(updated.voltage_rows):
            part = updated.parts[index]
            updated.state[len(updated.unknown) + row] = currents.get((part.name, part.kind), 0.0)
        # Carry capacitor voltage by component name even when branch indexes move.
        # Inductor currents were preserved in the auxiliary-row transfer above.
        # Changing C/L preserves voltage/current history, not necessarily stored energy.
        capacitors = {self.parts[index].name: self.previous_capacitor_voltage[index] for index in self.capacitors}
        for index in updated.capacitors:
            updated.previous_capacitor_voltage[index] = capacitors.get(updated.parts[index].name, 0.0)
        diode_history = {self.parts[i].name: self.previous_diode_charge[i] for i, *_ in self.diodes}
        for i, *_ in updated.diodes:
            updated.previous_diode_charge[i] = diode_history.get(updated.parts[i].name, 0.0)
        # Op-amp pole/slew history is output voltage and uses the same branch
        # history array. Preserve it by identity when parameters or step change.
        amplifier_voltage = {self.parts[i].name: self.previous_capacitor_voltage[i]
                             for i, *_ in self.opamps}
        for i, *_ in updated.opamps:
            updated.previous_capacitor_voltage[i] = amplifier_voltage.get(updated.parts[i].name, 0.0)
        updated.behavior_state = self.behavior_state.clone(step=updated.step, equations=(
            part.behavior for part in updated.parts if part.kind == "B" and part.behavior is not None
        ))
        # BDF2 history is valid only at the same spacing and method; otherwise the
        # next step restarts with backward Euler from the carried v_n / i_n.
        if self.history_ready and updated.step == self.step and updated.method == self.method:
            older = {self.parts[index].name: self.older_capacitor_voltage[index] for index in self.capacitors}
            names = {len(self.unknown) + n: self.parts[index].name for n, index in enumerate(self.voltage_rows)}
            older_current = {names[row]: current for row, current in self.older_inductor_current.items()}
            updated_names = {len(updated.unknown) + n: updated.parts[index].name
                             for n, index in enumerate(updated.voltage_rows)}
            capacitor_names = [updated.parts[index].name for index in updated.capacitors]
            inductor_names = [updated_names[row] for row in updated.inductors]
            if all(name in older for name in capacitor_names) and all(name in older_current for name in inductor_names):
                for index in updated.capacitors:
                    updated.older_capacitor_voltage[index] = older[updated.parts[index].name]
                updated.older_inductor_current = {row: older_current[updated_names[row]] for row in updated.inductors}
                updated.history_ready = True
        return updated

    def seed_operating_point(self):
        """Replace the zero power-on state with the circuit's DC operating point.

        AC sources are zeroed (their mean is zero) and pulse sources are evaluated at
        the present time, so a driven circuit starts at its settled bias instead of
        spending many time constants charging coupling capacitors. Raises CircuitError
        and leaves this simulation untouched when the bias cannot be found.
        """
        bias = TimeDomain(self.circuit, None, fast_path=self.fast_path)
        bias.time = self.time
        bias.phase_offset = self.phase_offset
        bias.ac_voltage.clear()
        bias.ac_current.clear()
        for row, pulse in bias.pulses.items():
            bias.target[row] = pulse.at(self.time)
        voltage = bias.advance()
        if (bias.nodes != self.nodes or list(bias.unknown) != list(self.unknown)
                or list(bias.voltage_rows) != list(self.voltage_rows)):
            raise CircuitError("The DC operating point uses different solver equations than the time simulation.",
                               code="BiasMismatch")
        self.state = bias.state.copy()
        # Capacitor branch voltages and op-amp output pole memories both live in
        # this branch-voltage history array.
        self.previous_capacitor_voltage = self.incidence @ voltage
        self.previous_diode_charge = {i: bias.previous_diode_charge.get(i, 0.0) for i in self.previous_diode_charge}
        self.history_ready = False

    # Set the pre-step capacitor history used by the next implicit equation.
    # This does not solve the current node voltages or overwrite a node guess.
    # Only capacitors with finite-step companion stamps are selectable.
    def set_initial_voltage(self, capacitor, voltage):
        for i in self.capacitors:
            if capacitor in {self.parts[i].name, self.parts[i].label}:
                if not math.isfinite(voltage):
                    break
                self.previous_capacitor_voltage[i] = voltage
                self.history_ready = False
                return
        raise CircuitError("Choose a capacitor and a finite initial voltage.")

    # values is normalized voltage u=Vjunction/VT. Return junction current
    # IS*(exp(u)-1) and its slope with respect to u, not directly to volts.
    # The chain-rule voltage scaling is already included in self.inputs.
    @staticmethod
    def junctions(values):
        # A linear extension above the exponential limit keeps Newton finite.
        # Above u=40, continue along the exponential's tangent instead of clipping
        # current or exponentiating arbitrarily large values. Current and slope
        # remain continuous at the join. expm1 also preserves accuracy near u=0.
        limited = np.minimum(values, 40)
        slope = SATURATION_CURRENT * np.exp(limited)
        return SATURATION_CURRENT * np.expm1(limited) + slope * (values - limited), slope

    # Return output current and its gradient with respect to the full state.
    # The tanh blends off/on conductances, so threshold is the midpoint in
    # conductance rather than the midpoint between the two resistance values.
    def switch_current(self, i, branch, control, state):
        part = self.parts[i]
        fraction = np.tanh((control @ state - part.threshold) / SWITCH_TRANSITION)
        low, high = 1 / part.off_resistance, 1 / part.value
        conductance = low + (high - low) * (1 + fraction) / 2
        voltage = branch @ state
        # Differentiate I=G(Vcontrol)*Vbranch through both voltage dependencies:
        # dI/dstate = G*branch + (dG/dVcontrol)*Vbranch*control.
        derivative = (high - low) * (1 - fraction ** 2) / (2 * SWITCH_TRANSITION)
        return conductance * voltage, conductance * branch + derivative * voltage * control

    # Solve F(x)=M*x + outputs*j(inputs*x) + switch_KCL(x) - rhs = 0.
    # The optional Jacobian combines M with device derivatives. Current-flow
    # projections have zero auxiliary-row entries, so nonlinear currents
    # modify node KCL without replacing ideal voltage equations.
    def evaluate(self, state, matrix, rhs, *, jacobian=False):
        currents, slope = self.junctions(self.inputs @ state)
        residual = matrix @ state + self.outputs @ currents - rhs
        # Broadcast slope over the outputs columns, then multiply by inputs for
        # the junction chain rule. This avoids forming a diagonal slope matrix.
        derivative = matrix + (self.outputs * slope) @ self.inputs if jacobian else None
        for i, row, branch, model in self.diodes:
            voltage = branch @ state - model.resistance * state[row]
            current, slope = diode_current(model, voltage)
            if self.step is not None:
                charge, capacitance = diode_charge(model, voltage)
                current += (charge - self.previous_diode_charge[i]) / self.step
                slope += capacitance / self.step
            residual[row] = state[row] - current
            if jacobian:
                derivative[row] = -slope * branch
                derivative[row, row] += 1 + slope * model.resistance
        for i, branch, control in self.switches:
            current, gradient = self.switch_current(i, branch, control, state)
            residual += current * branch
            if jacobian:
                # The output branch distributes current into KCL; gradient describes how
                # that current changes with each state unknown, giving an outer-product stamp.
                derivative += np.outer(branch, gradient)
        # A backward-Euler pole gives error - inverse*vout = rhs. Slew
        # limiting replaces that equation with a bound on this step's output.
        # With infinite gain/bandwidth, projection expresses the ideal limit
        # without choosing a finite default DC gain.
        # _opamp_rows_linear() repeats this block's decision for the linear fast path: keep the two in step.
        for i, row, signal, output, inverse, memory, model in self.opamps:
            limited = i in self.output_limits
            rate_limited = self.step is not None and model.slew is not None
            if not limited and not rate_limited:
                continue
            voltage = output @ state
            drive = signal @ state - rhs[row]
            # For ideal gain, the fixed point y=clip(y+error,L,U) expresses
            # exact saturation complementarity without inventing finite gain.
            # Project the full constraint error rather than open-loop gain.
            # Dividing by 1/A creates a vanishingly narrow inactive interval
            # for high-gain feedback amplifiers and makes Newton rail-hop.
            desired = (voltage + drive) / (1 + inverse)
            lower, upper, lower_gradient, upper_gradient = -math.inf, math.inf, None, None
            if limited:
                low, high = self.output_limits[i]
                if low is not None:
                    lower, lower_gradient = low[0] + low[1] @ state, low[1]
                if high is not None:
                    upper, upper_gradient = high[0] + high[1] @ state, high[1]
            if rate_limited:
                previous = self.previous_capacitor_voltage[i]
                center = np.clip(previous, lower, upper)
                center_gradient = lower_gradient if previous < lower else upper_gradient if previous > upper else None
                change = model.slew * self.step
                if center - change > lower:
                    lower, lower_gradient = center - change, center_gradient
                if center + change < upper:
                    upper, upper_gradient = center + change, center_gradient
            bound, gradient = ((lower, lower_gradient) if desired < lower else
                               (upper, upper_gradient) if desired > upper else (None, None))
            if bound is not None:
                residual[row] = voltage - bound
                if jacobian:
                    derivative[row] = output if gradient is None else output - gradient
        if self.behavioral:
            voltage = np.zeros(len(self.nodes))
            voltage[self.unknown] = state[:len(self.unknown)]
            values = dict(zip(self.nodes, voltage))
            for i, row, equation in self.behavioral:
                result, gradient = equation_value(equation, values, self.time + (self.step or 0),
                                                   state=self.behavior_state)
                residual[row] = self.incidence[i, self.unknown] @ state[:len(self.unknown)] - result
                if jacobian:
                    derivative[row] = 0
                    derivative[row, :len(self.unknown)] = self.incidence[i, self.unknown]
                    for net, coefficient in gradient.items():
                        if net in self.node_rows:
                            derivative[row, self.node_rows[net]] -= coefficient
        return residual, derivative

    # Require the nonlinear residual to converge before treating the candidate as a valid sample.
    def iterate(self, state, rhs, leakage=0.0, *, matrix=None):
        # Work on a local candidate: accepted Newton trials rebind state rather
        # than editing the caller's array in place. None means the attempt failed;
        # self.state is committed by solve() only after convergence.
        count = len(self.unknown)
        matrix = self.matrix if matrix is None else matrix
        # Linear fast path: replay this call with a cached factorisation. None means the code below decides.
        if self._fast and not leakage:
            found = self._fast_iterate(state, rhs, matrix)
            if found is not None:
                return found
        # Temporary gmin conductance shunts node-voltage unknowns to their voltage
        # reference, helping difficult bias searches. Copy the matrix so this
        # regularization does not accumulate in the permanent circuit stamp.
        if leakage:
            matrix = matrix.copy()
            matrix[np.arange(count), np.arange(count)] += leakage
        # Newton solves J*delta=-F for a correction. Bound iteration count so a
        # failed local solve returns control to bias initialization or step retry.
        cancel = self._cancel
        for _ in range(130):
            if cancel is not None and cancel.is_set():
                raise SimulationCancelled(self.time)
            values = self.inputs @ state
            residual, jacobian = self.evaluate(state, matrix, rhs, jacobian=True)
            error = np.linalg.norm(residual, np.inf)
            try:
                with warnings.catch_warnings():
                    # An ill-conditioning warning alone does not decide convergence. Invalid
                    # or singular solves abandon this attempt; finite corrections must still
                    # pass both residual and update-size checks below.
                    warnings.simplefilter("ignore", linalg.LinAlgWarning)
                    delta = linalg.solve(jacobian, -residual, check_finite=False)
            except (ValueError, linalg.LinAlgError):
                break
            if not np.isfinite(delta).all():
                break
            # Require a small equation residual and a small correction. Either alone
            # could accept a poor state near a steep junction or a weakly determined node.
            if error < 2e-10 and np.linalg.norm(delta, np.inf) < 1e-7:
                return state
            # Limit growth of a forward junction. Reverse-biased movement
            # and steps that turn a junction off can proceed freely.
            change = self.inputs @ delta
            # Limit positive changes in normalized junction voltage using the current
            # bias; negative changes are not restricted by this limiter. With no BJTs,
            # the empty reduction's initial=1 leaves a full Newton step available.
            available = np.maximum(8, 26 - values)
            scale = 1 / np.max(np.maximum(change / available, 1), initial=1)
            for i, row, branch, model in self.diodes:
                voltage = branch @ state - model.resistance * state[row]
                change = branch @ delta - model.resistance * delta[row]
                thermal = DIODE_THERMAL_VOLTAGE * model.ideality
                if change > 0:
                    scale = min(scale, max(8 * thermal, 26 * thermal - voltage) / change)
                elif change < 0:
                    scale = min(scale, max(8 * thermal, 26 * thermal + voltage + model.breakdown) / -change)
            # Backtrack by halving the proposed correction. Accept non-increasing
            # residual within tiny roundoff slack, or a residual already below tolerance.
            # Failure to find an acceptable trial rejects this Newton attempt.
            for _ in range(40 if self.output_limits else 14):
                trial = state + scale * delta
                trial_error = np.linalg.norm(self.evaluate(trial, matrix, rhs)[0], np.inf)
                # A steep amplifier can otherwise bounce between equal-error
                # opposite rails forever. Limited models require actual merit
                # reduction; unchanged models retain their existing tolerance.
                improvement = 1 - 1e-4 * scale if self.output_limits else 1 + 1e-8
                if trial_error < error * improvement or trial_error < 2e-10:
                    state = trial
                    break
                scale /= 2
            else:
                break
        return None

    # Linear fast path. Without diodes, BJTs, controlled switches or behavioural parts, evaluate() is
    # matrix @ state - rhs whenever no op-amp limit or slew bound is active, and Newton on a stamp is
    # two solves with one constant matrix. The plan holds what that needs for the life of this instance:
    # the step, the method and both stamps are fixed here (reconfigure() returns a new instance with no
    # plan). A future in-place restamp must rebuild the stamps and set self._fast = None.
    def _fast_plan(self):
        """This instance's fast-path plan, or False when every step stays on the Newton path."""
        if self._fast is not None:
            return self._fast
        if (not self.fast_path or self.step is None
                or self.diodes or self.transistors or self.switches or self.behavioral):
            self._fast = False
            return False
        plan = SimpleNamespace()
        # evaluate() can only replace the row of an op amp that has an output limit or a slew rate:
        # (i, row, signal, output, 1 + inverse, limits, slew * step) for _opamp_rows_linear().
        plan.guard = [(i, row, signal, output, 1 + inverse, self.output_limits.get(i),
                       None if model.slew is None else model.slew * self.step)
                      for i, row, signal, output, inverse, _, model in self.opamps
                      if i in self.output_limits or model.slew is not None]
        # Capacitor history as advance_once() adds it: (line * C/h) * history on each capacitor's rows.
        rows, slots, weights = [], [], []
        for slot, (i, admittance) in enumerate(self.capacitors.items()):
            line = self.incidence[i, self.unknown] * admittance
            for row in np.flatnonzero(line):
                rows.append(row), slots.append(slot), weights.append(line[row])
        plan.cap_index = np.array(list(self.capacitors), dtype=np.intp)
        plan.cap_rows = np.array(rows, dtype=np.intp)
        plan.cap_slots = np.array(slots, dtype=np.intp)
        plan.cap_weights = np.array(weights, dtype=float)
        plan.ind_rows = np.array(list(self.inductors), dtype=np.intp)
        plan.ind_impedance = np.array(list(self.inductors.values()), dtype=float)
        plan.amp_index = np.array([i for i, *_ in self.opamps], dtype=np.intp)
        plan.amp_rows = np.array([row for _, row, *_ in self.opamps], dtype=np.intp)
        plan.amp_memory = np.array([memory for *_, memory, _ in self.opamps], dtype=float)
        # plain: solve()'s range checks and stateful commit have nothing to look at in this circuit.
        plan.plain = not (self.circuit.comparators or self.behavior_state.nodes
                          or any(part.kind == "O" and part.opamp is not None
                                 and (part.opamp.common_min is not None or part.opamp.common_max is not None
                                      or has_output_limits(part.opamp))
                                 for part in self.comparator_circuit.components))
        # One slot per stamp, holding the stamp itself: a cached solver is reachable only through the
        # array it was factorised from, and that array can no longer be written.
        plan.slots = {id(matrix): SimpleNamespace(matrix=matrix, calls=0, solver=None, check=None)
                      for matrix in (self.matrix, self.bdf2_matrix) if matrix is not None}
        for slot in plan.slots.values():
            slot.matrix.flags.writeable = False
        self._fast = plan
        return plan

    # evaluate()'s op-amp block reduced to its decision: True when no output limit or slew bound would
    # replace a row at this state. Same expressions on the same operands; keep the two in step.
    def _opamp_rows_linear(self, state, rhs):
        for i, row, signal, output, gain, limits, change in self._fast.guard:
            voltage = output @ state
            drive = signal @ state - rhs[row]
            desired = (voltage + drive) / gain
            lower, upper = -math.inf, math.inf
            if limits is not None:
                low, high = limits
                if low is not None:
                    lower = low[0] + low[1] @ state
                if high is not None:
                    upper = high[0] + high[1] @ state
            if change is not None:
                previous = self.previous_capacitor_voltage[i]
                center = previous if limits is None else np.clip(previous, lower, upper)
                if center - change > lower:
                    lower = center - change
                if center + change < upper:
                    upper = center + change
            if not lower <= desired <= upper:      # False for a NaN as well: iterate() decides
                return False
        return True

    # What iterate() does on a linear step, with the stamp's cached solver in place of scipy.linalg.solve:
    # keep the start state if it already converged, else take one full Newton step and confirm it.
    # Any other course, and any doubt, returns None before anything is committed.
    def _fast_iterate(self, state, rhs, matrix):
        """iterate()'s result for this call from a cached factorisation, or None when iterate() must decide."""
        slot = self._fast.slots.get(id(matrix))
        if slot is None:                                   # a gmin copy or any other matrix: not a stamp
            return None
        if slot.solver is None:
            # Warm-up, then a few probes of the solver check per call; such a call stays on the Newton path.
            slot.calls += 1
            if slot.calls <= FAST_PATH_WARMUP:
                return None
            if slot.check is None:
                slot.check = _solver_check(matrix)
            slot.solver = next(slot.check, False)          # None while probes remain
            if slot.solver is None:
                return None
            slot.check = None                              # frees the probes and the losing factorisation
        solver = slot.solver
        if solver is False:
            return None
        cancel = self._cancel
        if cancel is not None and cancel.is_set():
            raise SimulationCancelled(self.time)
        if self._fast.guard and not self._opamp_rows_linear(state, rhs):
            return None
        residual = matrix @ state + 0.0 - rhs              # + 0.0 is evaluate()'s empty junction-current term
        error = np.abs(residual).max()                     # what np.linalg.norm(residual, np.inf) computes
        delta = solver(-residual)
        size = np.abs(delta).max()
        if not math.isfinite(size):
            return None
        slot.calls += 1
        if slot.calls % FAST_PATH_AUDIT == 0:
            expected = _scipy_solve(matrix, -residual)
            if expected is None or expected.tobytes() != delta.tobytes():
                slot.solver = False                        # not scipy's routine on this stamp after all
                return None
        if error < 2e-10 and size < 1e-7:
            return state                                   # hold: the same object, as iterate() returns it
        trial = state + delta
        if cancel is not None and cancel.is_set():
            raise SimulationCancelled(self.time)
        if self._fast.guard and not self._opamp_rows_linear(trial, rhs):
            return None
        residual = matrix @ trial + 0.0 - rhs
        if np.abs(residual).max() < 2e-10 and np.abs(solver(-residual)).max() < 1e-7:
            return trial
        return None

    # Try the last accepted state first. DC-only capacitor initialization and
    # gmin continuation are fallback starting strategies; they do not replace
    # the requirement to converge against the original equations.
    def solve(self, rhs, matrix=None):
        # matrix selects the companion stamp for this step (BE by default, or the
        # BDF2 stamp); every Newton attempt below uses the same equations.
        guess = self.state
        if self.behavioral or self.output_limits:
            # Seed grounded independent drives before evaluating log/division/etc.
            # This changes Newton guesses, never accepted capacitor/amp history.
            guess = self.state.copy()
            for n, i in enumerate(self.voltage_rows):
                if self.parts[i].kind == "V":
                    line = self.incidence[i, self.unknown]
                    contacts = np.flatnonzero(line)
                    if len(contacts) == 1:
                        guess[contacts[0]] = rhs[len(self.unknown) + n] / line[contacts[0]]
        state = self.iterate(guess, rhs, matrix=matrix)
        if state is None and self.output_limits:
            # An ideal open-loop input difference may make the initial
            # unsaturated Jacobian inconsistent. Start on the indicated
            # physical rail, then let the same equations verify saturation
            # or return a feedback amplifier to its interior solution.
            saturated = guess.copy()
            for i, row, signal, output, inverse, _, _ in self.opamps:
                if i not in self.output_limits:
                    continue
                voltage = output @ saturated
                error = signal @ saturated - inverse * voltage - rhs[row]
                low, high = self.output_limits[i]
                bound = high if error > 0 else low if error < 0 else None
                part = self.parts[i]
                if bound is not None and part.p in self.node_rows:
                    target = bound[0] + bound[1] @ saturated
                    saturated[self.node_rows[part.p]] += target - voltage
            state = self.iterate(saturated, rhs, matrix=matrix)
        if state is None and self.step is None:
            state = self.bias_from_capacitors(rhs)
        if state is None:
            state = self.state
            # Warm-start successively weaker shunts, ending with exactly zero leakage.
            # Every continuation stage must converge; the returned state therefore
            # satisfies the unmodified circuit equations, not a permanently leaky model.
            for leakage in (1e-2, 1e-3, 1e-4, 1e-5, 1e-7, 1e-9, 0):
                state = self.iterate(state, rhs, leakage, matrix=matrix)
                if state is None:
                    raise CircuitError(
                        "The built-in nonlinear solver could not find an operating point."
                        if self.step is None else
                        f"The built-in nonlinear solver could not advance past {self.time * 1000:.4g} ms.",
                        code="NonlinearConvergence",
                    )
        # Commit only a converged state and restore omitted reference-node voltages
        # as zero in the full node array returned to the sampler.
        voltage = np.zeros(len(self.nodes))
        voltage[self.unknown] = state[:len(self.unknown)]
        if self._fast and self._fast.plain:
            # No declared range or limit and no stateful math: the checks cannot fire, commit only moves its clock.
            self.behavior_state.commit({}, self.time + self.step)
        else:
            validate_common_ranges(self.comparator_circuit, dict(zip(self.nodes, voltage)))
            validate_output_limits(self.comparator_circuit, dict(zip(self.nodes, voltage)))
            validate_comparator_ranges(self.circuit, dict(zip(self.nodes, voltage)))
            self.behavior_state.commit(dict(zip(self.nodes, voltage)), self.time + (self.step or 0))
        self.state = state
        return voltage

    def bias_from_capacitors(self, rhs):
        """Use one implicit capacitor step as a starting guess for the DC equations."""
        count = len(self.unknown)
        matrix = self.matrix.copy()
        # Temporary C/bias_step conductances act like one implicit step from zero
        # capacitor history. This can supply a better initial bias guess where
        # the open-capacitor DC system is hard to approach from all-zero state.
        bias_step = 1e-3
        has_capacitors = False
        for i, part in enumerate(self.parts):
            if part.kind == "C":
                has_capacitors = True
                lead = self.incidence[i, self.unknown]
                matrix[:count, :count] += (part.value.real / bias_step) * np.outer(lead, lead)
        if not has_capacitors:
            return None
        guess = self.iterate(self.state, rhs, matrix=matrix)
        # Remove the temporary capacitor conductances and solve the original DC
        # equations again. The bias-step state alone is never accepted as the DC result.
        return None if guess is None else self.iterate(guess, rhs)

    # Difficult transitions may need smaller implicit steps. Bound retries so an oscillating
    # or unsolvable numerical state cannot block the UI indefinitely.
    def advance(self, remaining_halvings=MAX_STEP_HALVINGS, *, cancel=None):
        """Advance by the requested interval, retrying difficult switching edges.

        cancel is any object with is_set(); when it becomes set, SimulationCancelled
        is raised at the next Newton iteration or recursion level and nothing from
        the interrupted sample is committed.
        """
        previous, self._cancel = self._cancel, cancel
        try:
            return self._advance(remaining_halvings, cancel)
        finally:
            self._cancel = previous

    def _check_cancel(self, cancel):
        if cancel is not None and cancel.is_set():
            raise SimulationCancelled(self.time)

    def _advance(self, remaining_halvings, cancel):
        self._check_cancel(cancel)
        # Only a convergence failure in a finite-step nonlinear circuit triggers
        # refinement. Other errors propagate directly; this retry path is not a
        # general accuracy controller or a way to repair invalid circuit data.
        try:
            return self.advance_once()
        except CircuitError as error:
            if (
                error.code != "NonlinearConvergence" or self.step is None
                or remaining_halvings == 0 or not (self.transistors or self.switches or self.diodes or self.opamps or self.behavioral)
            ):
                raise
        # BDF2 history for the step after this retry is this interval's start.
        older_capacitor = self.previous_capacitor_voltage
        older_inductor = {row: self.state[row] for row in self.inductors}
        # Cache a freshly stamped h/2 simulator. C/h and L/h depend on step size,
        # so retrying with a smaller time increment alone would use wrong equations.
        # Children always integrate with backward Euler.
        if self.half_step is None:
            self.half_step = TimeDomain(self.circuit, self.step / 2, fast_path=self.fast_path)
        half = self.half_step
        # Start the child from this interval's accepted time, oscillator phase,
        # source targets, and storage history. Newton/advance replace state/history
        # arrays rather than mutating these shared starting arrays in place.
        half.time = self.time
        half.phase_offset = self.phase_offset
        half.target[:] = self.target
        half.state = self.state
        half.previous_capacitor_voltage = self.previous_capacitor_voltage
        half.previous_diode_charge = self.previous_diode_charge.copy()
        half.behavior_state = self.behavior_state.clone(step=half.step, equations=(
            part.behavior for part in half.parts if part.kind == "B" and part.behavior is not None
        ))
        # Both half intervals must succeed, with recursive refinement if needed.
        # The second begins from the first's committed state. Commit their endpoint
        # back to the parent only after the whole requested interval completes.
        self._check_cancel(cancel)
        half.advance(remaining_halvings - 1, cancel=cancel)
        self._check_cancel(cancel)
        voltage = half.advance(remaining_halvings - 1, cancel=cancel)
        corner = self.method == "bdf2" and self.pulse_corner_in_step()
        self.time += self.step
        self.state = half.state
        self.previous_capacitor_voltage = half.previous_capacitor_voltage
        self.previous_diode_charge = half.previous_diode_charge.copy()
        self.behavior_state = half.behavior_state.clone(step=self.step, equations=(
            part.behavior for part in self.parts if part.kind == "B" and part.behavior is not None
        ))
        self.older_capacitor_voltage = older_capacitor
        self.older_inductor_current = older_inductor
        self.history_ready = True
        self.be_restart = BDF2_RESTART_STEPS if corner else max(0, self.be_restart - 1)
        return voltage

    def pulse_corner_in_step(self):
        """True when a pulse corner lies in (t, t+h]; such steps integrate with BE."""
        if self.step is None:
            return False
        start, end = self.time, self.time + self.step
        slack = 1e-9 * self.step
        for pulse in self.pulses.values():
            for offset in (0.0, pulse.rise, pulse.rise + pulse.width, pulse.rise + pulse.width + pulse.fall):
                base = pulse.delay + offset
                if pulse.period > 0 and math.isfinite(pulse.period):
                    count = max(0, math.floor((start - slack - base) / pulse.period) + 1)
                    corner = base + count * pulse.period
                else:
                    corner = base
                if start - slack < corner <= end + slack:
                    return True
        return False

    def advance_once(self):
        # Build a fresh endpoint RHS, leaving fixed source targets untouched.
        # Backward Euler evaluates drives at t+h; a DC operating-point solve with
        # step=None uses the present time without advancing the simulation clock.
        corner = self.method == "bdf2" and self.bdf2_matrix is not None and self.pulse_corner_in_step()
        bdf2 = (self.method == "bdf2" and self.history_ready and self.bdf2_matrix is not None
                and not corner and not self.be_restart)
        rhs = self.target.copy()
        phase = self.source_phase(self.time + (self.step or 0))
        # For RMS phasor V, the instantaneous waveform is
        # sqrt(2)*Re(V*exp(j*theta)). Stored peak coefficients already include
        # sqrt(2) and the source's own phase; mixed DC offsets remain in target.
        for row, peak in self.ac_voltage.items():
            rhs[row] += (peak * phase).real
        # Current-source waveforms use the same cosine phase, with the p->n KCL
        # sign used by the fixed DC component.
        for i, peak in self.ac_current.items():
            rhs[:len(self.unknown)] -= self.incidence[i, self.unknown] * (peak * phase).real
        # A pulse voltage sets the source target at this actual step endpoint.
        # During a half-step retry, each child therefore samples its own t+h/2,
        # not the failed parent step's waveform value.
        if self.step is not None:
            for row, pulse in self.pulses.items():
                rhs[row] = pulse.at(self.time + self.step)
        # Move -(C/h)*v_old from the capacitor companion current to the KCL RHS.
        # History is branch voltage, so capacitors between two non-ground nodes
        # retain the correct differential voltage as well.
        # BDF2 replaces v_old by (2 v_{n-1} - 0.5 v_{n-2}) with the 1.5 C/h stamp.
        previous = self.previous_capacitor_voltage
        currents = {row: self.state[row] for row in self.inductors}
        plan = self._fast_plan()
        if plan:
            # Linear fast path: the three history loops below, with index arrays. Each row receives the
            # same products in the same order (np.add.at is unbuffered), so rhs has the same bits.
            if len(plan.cap_index):
                history = previous[plan.cap_index]
                if bdf2:
                    history = 2 * history - 0.5 * self.older_capacitor_voltage[plan.cap_index]
                np.add.at(rhs, plan.cap_rows, plan.cap_weights * history[plan.cap_slots])
            if len(plan.ind_rows):
                history = self.state[plan.ind_rows]
                if bdf2:
                    history = 2 * history - 0.5 * np.array([self.older_inductor_current[row] for row in self.inductors])
                rhs[plan.ind_rows] = -plan.ind_impedance * history
            if len(plan.amp_rows):
                rhs[plan.amp_rows] -= plan.amp_memory * previous[plan.amp_index]
        else:
            for i, admittance in self.capacitors.items():
                history = 2 * previous[i] - 0.5 * self.older_capacitor_voltage[i] if bdf2 else previous[i]
                rhs[:len(self.unknown)] += self.incidence[i, self.unknown] * admittance * history
            # The inductor row reads v_new-(L/h)*i_new=-(L/h)*i_old.
            # Its old current is already stored at the same auxiliary state row.
            for row, impedance in self.inductors.items():
                history = 2 * currents[row] - 0.5 * self.older_inductor_current[row] if bdf2 else currents[row]
                rhs[row] = -impedance * history
            for i, row, _, _, _, memory, _ in self.opamps:
                rhs[row] -= memory * self.previous_capacitor_voltage[i]
        voltage = self.solve(rhs, self.bdf2_matrix if bdf2 else None)
        # After a successful solve, store the new branch voltages for the next
        # interval. This array covers all branches for simple indexing; only
        # capacitor entries are read as capacitor history. Then advance time.
        self.previous_capacitor_voltage = self.incidence @ voltage
        for i, row, branch, model in self.diodes:
            junction = branch @ self.state - model.resistance * self.state[row]
            self.previous_diode_charge[i] = diode_charge(model, junction)[0]
        if self.step is not None:
            self.older_capacitor_voltage = previous
            self.older_inductor_current = currents
            self.history_ready = True
            # After a pulse corner BDF2 restarts behind BDF2_RESTART_STEPS damped BE steps:
            # history straddling the source's kink makes stiff RC/RL nodes (h/tau > 0.5) ring
            # past the source's levels.
            self.be_restart = BDF2_RESTART_STEPS if corner else max(0, self.be_restart - 1)
            self.time += self.step
        return voltage

    def source_phase(self, time):
        # AC graph values are RMS phasors with the same cosine convention as reports.
        # The shared oscillator contributes exp(j*theta); individual source phase
        # is carried by its complex peak coefficient. Frequency/phase are sampled
        # at the supplied time, including intermediate adaptive endpoints.
        angle = self.phase_offset + math.tau * self.frequency * time if self.frequency is not None else 0
        return complex(math.cos(angle), math.sin(angle))

    # The DC backend calls this on a simulator with step=None: capacitors
    # are open, inductors are shorts, and advance() does not consume time.
    # Wrap the solved bias in the common Network result, including currents
    # that are not directly available as linear branch admittances.
    def operating_point(self):
        voltage = self.advance()
        branch_v = self.incidence @ voltage
        # Recover prescribed current-source and resistive currents first.
        # Voltage-source/op-amp/inductor currents come from auxiliary unknowns;
        # controlled switches and BJTs are evaluated from their device laws below.
        currents = self.direct_current + self.conductance * branch_v
        for i, gm, sense in self.controlled:
            currents[i] += gm * (sense @ voltage)
        phase = self.source_phase(self.time)
        for i, peak in self.ac_current.items():
            currents[i] += (peak * phase).real
        currents[self.voltage_rows] = self.state[len(self.unknown):]
        power = branch_v * currents
        terminal_current = {}
        for i, high, low, iq in self.quiescent:
            power[i] += (voltage[high] - voltage[low]) * iq
            terminal_current[self.parts[i].name] = (0, 0, currents[i], -currents[i], iq, -iq)
        for i, branch, control in self.switches:
            currents[i], _ = self.switch_current(i, branch, control, self.state)
            power[i] = branch_v[i] * currents[i]
        # Report a BJT's branch current as current entering its collector.
        # Store the separately signed base current too; PNP uses the same terminal
        # directions with the polarity transform applied to voltages and currents.
        for i, sign, b, c, e in self.transistors:
            values = sign * np.array([voltage[b] - voltage[e], voltage[b] - voltage[c]])
            (forward, reverse), _ = self.junctions(values / THERMAL_VOLTAGE)
            base = sign * (forward / FORWARD_GAIN + reverse / REVERSE_GAIN)
            collector = sign * (forward - reverse * (1 + 1 / REVERSE_GAIN))
            currents[i] = collector
            # A three-terminal transistor's absorbed power is Vce*Ic+Vbe*Ib.
            # Using only its collector/emitter branch power would omit base input power.
            power[i] = branch_v[i] * collector + (voltage[b] - voltage[e]) * base
            self.base_current[self.parts[i].name] = base
        network = Network(
            self.nodes, tuple(part.name for part in self.parts), voltage, branch_v, currents,
            power, None, references=self.references, base_current=self.base_current,
            terminal_current=terminal_current,
        )
        network = common_results(network, self.parts)
        # Fold generated leg currents/powers back into original component order,
        # retaining potentiometer terminal-current details for probes and reports.
        return fold_comparators(fold_audio(fold_math(fold_potentiometers(network, self.expanded_circuit, self.potentiometers),
                                    self.audio_circuit), self.comparator_circuit), self.circuit)
