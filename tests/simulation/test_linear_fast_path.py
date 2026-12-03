"""TimeDomain's linear fast path: Newton replayed with a cached factorisation of the stamped matrix.

Every result is compared byte for byte with the same circuit built with fast_path=False, the
unchanged Newton path. Stamps are checked in their first call ("armed at once") unless a test says
it runs with the default warm-up, so that short runs really exercise the replay.
"""

from contextlib import contextmanager
from dataclasses import replace
from functools import lru_cache
import os
from pathlib import Path
from threading import Event
import unittest
from unittest.mock import patch
import warnings

import numpy as np
from scipy import linalg

from circuitlab.language.compiler import compile_circuit
from circuitlab.math import nonlinear
from circuitlab.math.nonlinear import SimulationCancelled, TimeDomain, source_frequency
from circuitlab.model.graph import CircuitError
from circuitlab.tooling.session import CircuitSession

ROOT = Path(__file__).resolve().parents[2]
BREADBOARD = "examples/advanced/synth/breadboard.ckt"
MIXER = "tests/fixtures/three_band_mixer.ckt"
RC_AC = "f=1k;\nV1(1 Vrms) between(in,0);\nR1(1.6k) between(in,out);\nC1(100n) between(out,0);"
RC_DC = "V1(5) between(in,0);\nR1(1k) between(in,out);\nC1(1u) between(out,0);"
RC_PULSE = ("V1(pulse(0, 5, 100u, 1n, 1n, 200u, 800u)) between(in,0);\nR1(1k) between(in,out);\n"
            "C1(100n) between(out,0);")
DIVIDER = "V1(5) between(in,0);\nR1(1k) between(in,out);\nR2(1k) between(out,0);"
LC_TANK = "R1(1M) between(t,0);\nL1(10m) between(t,0);\nC1(1u) between(t,0);"
RLC_RING = ("V1(pulse(0, 5, 100u, 1u, 1u, 1m, 2m)) between(in,0);\nR1(10) between(in,a);\n"
            "L1(10m) between(a,out);\nC1(1u) between(out,0);")
CURRENT_INTO_C = "I1(1mA) between(0,a);\nC1(1u) between(a,0);"
AC_CURRENT = ("f=1k;\nV1(1 Vrms) between(in,0);\nI1(2<90 mArms) between(0,out);\nR1(1k) between(in,out);\n"
              "C1(220n) between(out,0);\nR2(4.7k) between(out,0);")
INVERTING = ("f=1k;\nV1(1 Vrms) between(in,0);\nR1(1k) between(in,inv);\nR2(10k) between(inv,out);\n"
             "C1(1n) between(inv,out);\nop1(0,inv,out);")
STAGE = ("f=1k;\nV1(1 Vrms) between(in,0);\nR1(1k) between(in,inv);\nR2(10k) between(inv,out);\n"
         "C1(1n) between(inv,out);\nopamp op1 { gain=100000; bandwidth=1MHz; offset=1mV; }\nop1(0,inv,out);")
# R, L, C and a modelled op amp in one circuit; EDITS below change one cached quantity each.
EVERYTHING = ("f=1k;\nV1(1 Vpk) between(in,0);\nR1(1k) between(in,a);\nL1(10m) between(a,b);\n"
              "C1(100n) between(b,0);\nR2(10k) between(b,inv);\nR3(22k) between(inv,out);\nRl(10k) between(out,0);\n"
              "opamp op1 { gain=100000; bandwidth=1MHz; }\nop1(0,inv,out);")
FOLLOWER = ("{head}V1({source}) between(in,0);\nRl(10k) between(out,0);\nC1(1n) between(out,0);{rails}\n"
            "main {{\n op1(in,out,out{pins});\n analog op1 {{ {model} }}\n}}")
PULSE = "pulse(0, 5, 100u, 1u, 1u, 400u, 1m)"
SLEW = "slew=20000V/s;"
LIMITS = "output.min=-2V; output.max=2V;"
COMMON_RANGE = ("f=1k;\nV1(1 Vpk) between(in,0);\nVp(5V) between(pos,0);\nVn(-5V) between(neg,0);\n"
                "Rl(10k) between(out,0);\nmain {\n op1(in,out,out,pos,neg);\n"
                " analog op1 { slew=0.5V/us; common.min=vminus+4.5V; common.max=vplus-4.5V; }\n}")
INELIGIBLE = {
    "diode": ("V1(5) between(vin,0);\nR1(1k) between(vin,out);\nD.rect1 between(out,0);\nC1(1u) between(out,0);", 1e-5),
    "BJT": ("f=1k;\nVcc(5 | 0) between(vcc,0);\nVb(.65 | .05 Vpk) between(drive,0);\nRb(1k) between(drive,base);\n"
            "Rc(1k) between(vcc,out);\nC1(10n) between(out,0);\ntransQ1(base,out,0,npn);", 1e-5),
    "controlled switch": ("f=1k;\nV1(2 Vpk) between(vin,0);\nswitch1(vin,0,vin,out,0.5,1000,1G);\n"
                          "C1(100n) between(out,0);\nR1(10k) between(out,0);", 1e-5),
    "behavioural source": ("V1(pulse(0, 2, 100u, 10u, 10u, 300u, 800u)) between(in,0);\nmain {\n"
                           " analog V(out) = V(in) * 3 + 1V;\n Rl(10k) between(out,0);\n C1(10n) between(out,0);\n}", 1e-5),
    "comparator": ('include("LM393");\nVpower(5V) between(pos,0);\nVin(pulse(0, 2, 100u, 1u, 1u, 400u, 1m)) between(input,0);\n'
                   "Vreference(1V) between(reference,0);\nRpull2(10k) between(pos,out2);\nRpull(1k) between(pos,out);\n"
                   "main {LM393(out,reference,input,0,reference,reference,out2,pos);}\n", 1e-7),
}
# Stamps on which a getrf look-alike once passed 64 dense probes and the run then left the 1e-12 V bound.
KV_11K9 = ("V1(pulse(0, 11869.7, 1.07803e-07, 8.62423e-07, 8.62423e-07, 1.94045e-05, 4.31211e-05)) between(a,0);\n"
           "R1(93.7953) between(a,b);\nC1(9.12681e-08) between(b,0);", 2.1560569243144472e-08)
KV_35K6 = ("V1(pulse(0, 35591.7, 7.62795e-08, 6.10236e-07, 6.10236e-07, 1.37303e-05, 3.05118e-05)) between(a,0);\n"
           "R1(62.4473) between(a,b);\nC1(6.09012e-08) between(b,0);", 1.525590988926713e-08)
LADDER_1A = ("f=50;\nI1(1 Arms) between(0,n0);\nR0(1552.46) between(n0,0);\nR1(37.1528) between(n0,n1);\n"
             "C1(1.49365e-09) between(n1,0);\nR2(694.909) between(n1,n2);\nC2(4.35074e-10) between(n2,0);\n"
             "R3(134.085) between(n2,n3);\nC3(7.69753e-09) between(n3,0);\nR4(467.865) between(n3,n4);\n"
             "C4(2.16511e-07) between(n4,0);\nR5(15467.9) between(n4,n5);\nC5(2.41739e-07) between(n5,0);\n"
             "R6(82.4035) between(n5,n6);\nC6(4.04567e-10) between(n6,0);\nR7(10926.7) between(n6,n7);\n"
             "C7(4.74804e-10) between(n7,0);\nR8(12202.5) between(n7,n8);\nC8(2.01804e-09) between(n8,0);",
             2.795036020722354e-05)


@lru_cache(maxsize=None)
def compiled(source):
    return compile_circuit(source)


@lru_cache(maxsize=None)
def example(relative):
    session = CircuitSession()
    session.load(ROOT / relative)
    session.compile("auto", solve=False)        # what the viewer hands to the oscilloscope
    return session.drawing


def scope_step(circuit):
    frequency = source_frequency(circuit)
    return 1 / (100 * frequency) if frequency else 1e-5


def follower(source, model, *, ac=True, rails=False):
    return compiled(FOLLOWER.format(head="f=1k;\n" if ac else "", source=source, model=model,
                                    rails="\nVp(5V) between(pos,0);\nVn(-5V) between(neg,0);" if rails else "",
                                    pins=",pos,neg" if rails else ""))


def snapshot(sim):
    """Everything a step commits, as comparable bytes."""
    older = sim.older_inductor_current
    return (sim.state.tobytes(), sim.previous_capacitor_voltage.tobytes(), sim.older_capacitor_voltage.tobytes(),
            tuple((row, float(older[row]).hex()) for row in sorted(older)), float(sim.time).hex(),
            bool(sim.history_ready), int(sim.be_restart), float(sim.behavior_state.time).hex())


@contextmanager
def spy(owner, name):
    """Record the positional arguments of every call of owner.name while it keeps working."""
    calls = []
    original = getattr(owner, name)

    def recording(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)
    with patch.object(owner, name, recording):
        yield calls


def newton_calls(sim, steps):
    """evaluate() calls per step: 0 on a replayed step, three on a linear step of the Newton path."""
    counts = []
    with spy(TimeDomain, "evaluate") as calls:
        for _ in range(steps):
            before = len(calls)
            sim.advance()
            counts.append(len(calls) - before)
    return counts


def scipy_solve(matrix, vector):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", linalg.LinAlgWarning)
        return linalg.solve(matrix, vector, check_finite=False)


def solver_for(matrix):
    """The production solver check, run to its verdict: a function b -> x, or False."""
    return list(nonlinear._solver_check(matrix))[-1]


def engine_shaped(matrix, rng, count):
    """Right-hand sides like a step's residual: sparse, spanning 20 decades, unit vectors, M @ x, rounding-sized."""
    size = len(matrix)
    for k in range(count):
        kind = k % 6
        if kind == 0:
            yield rng.standard_normal(size) * (rng.random(size) < 0.3)
        elif kind == 1:
            yield rng.standard_normal(size) * 10.0 ** rng.uniform(-16, 6, size)
        elif kind == 2:
            vector = np.zeros(size)
            vector[rng.integers(size)] = rng.choice([-1.0, 1.0]) * 10.0 ** rng.uniform(-14, 4)
            yield vector
        elif kind == 3:
            yield matrix @ (rng.standard_normal(size) * 10.0 ** rng.uniform(-9, 2) * (rng.random(size) < 0.6))
        elif kind == 4:
            yield rng.standard_normal(size) * 10.0 ** rng.uniform(-18, -11) * (rng.random(size) < 0.7)
        else:
            yield rng.standard_normal(size) * 10.0 ** rng.uniform(-12, 3) * (rng.random(size) < 0.5)


class PollToken:
    """A cancel token whose k-th poll, and every later one, answers True (never when k is None)."""

    def __init__(self, trip_at=None):
        self.trip_at = trip_at
        self.polls = 0

    def is_set(self):
        self.polls += 1
        return self.trip_at is not None and self.polls >= self.trip_at


class FastPathCase(unittest.TestCase):
    armed = True

    def setUp(self):
        if self.armed:
            self.settings(FAST_PATH_WARMUP=0, FAST_PATH_PROBES_PER_CALL=nonlinear.FAST_PATH_PROBES)

    def settings(self, **constants):
        """Patch module constants of the engine for the rest of this test."""
        patcher = patch.multiple(nonlinear, **constants)
        patcher.start()
        self.addCleanup(patcher.stop)

    def defaults(self):
        self.settings(FAST_PATH_WARMUP=32, FAST_PATH_PROBES=64, FAST_PATH_PROBES_PER_CALL=2, FAST_PATH_AUDIT=256)

    def pair(self, circuit, step=1e-5, method="be"):
        """The same circuit on the fast path and on the Newton path."""
        circuit = compiled(circuit) if isinstance(circuit, str) else circuit
        return (TimeDomain(circuit, step, method=method, fast_path=True),
                TimeDomain(circuit, step, method=method, fast_path=False))

    def lockstep(self, fast, slow, steps):
        for index in range(steps):
            a, b = fast.advance(), slow.advance()
            if a.tobytes() != b.tobytes():
                self.fail(f"sample {index + 1} of {steps} differs: fast {a!r}, slow {b!r}")
        self.assertEqual(snapshot(fast), snapshot(slow))

    def replayed(self, fast, slow, steps):
        """lockstep(), and not one Newton evaluation on the fast side (its half-step children included)."""
        with spy(TimeDomain, "evaluate") as calls:
            self.lockstep(fast, slow, steps)
        self.assertEqual(sum(args[0].fast_path for args in calls), 0, "the fast path fell back to Newton")

    def both(self, fast, slow, action):
        """Apply an edit to both simulations; reconfigure() returns the new pair."""
        return tuple(action(sim) or sim for sim in (fast, slow))


class SwitchTest(FastPathCase):
    def test_default_is_on_and_keyword_or_environment_turns_it_off(self):
        circuit = compiled(RC_AC)
        with patch.dict(os.environ):
            os.environ.pop("CIRCUITLAB_FAST_PATH", None)
            self.assertIs(TimeDomain(circuit, 1e-5).fast_path, True)
            self.assertIs(TimeDomain(circuit, 1e-5, fast_path=False).fast_path, False)
            for text, expected in (("0", False), ("off", False), ("False", False), (" NO ", False),
                                   ("1", True), ("on", True), ("", True)):
                os.environ["CIRCUITLAB_FAST_PATH"] = text
                self.assertIs(TimeDomain(circuit, 1e-5).fast_path, expected, text)
            os.environ["CIRCUITLAB_FAST_PATH"] = "0"
            self.assertIs(TimeDomain(circuit, 1e-5, fast_path=True).fast_path, True)     # the keyword wins
            os.environ["CIRCUITLAB_FAST_PATH"] = "1"
            self.assertIs(TimeDomain(circuit, 1e-5, fast_path=False).fast_path, False)

    def test_switch_reaches_reconfigured_bias_and_half_step_instances(self):
        circuit = compiled(STAGE)
        for flag in (True, False):
            with self.subTest(fast_path=flag):
                sim = TimeDomain(circuit, 1e-5, method="bdf2", fast_path=flag)
                self.assertIs(sim.reconfigure(circuit).fast_path, flag)
                self.assertIs(sim.reconfigure(circuit, 5e-6, method="be").fast_path, flag)
                built, construct = [], TimeDomain.__init__

                def recording(self, *args, **kwargs):
                    built.append(kwargs.get("fast_path"))
                    construct(self, *args, **kwargs)
                with patch.object(TimeDomain, "__init__", recording):
                    sim.seed_operating_point()
                self.assertEqual(built, [flag])
                # One forced convergence failure makes _advance() build its half-step child.
                failed, once = [], TimeDomain.advance_once

                def failing(self):
                    if not failed:
                        failed.append(self)
                        raise CircuitError("forced", code="NonlinearConvergence")
                    return once(self)
                with patch.object(TimeDomain, "advance_once", failing):
                    sim.advance()
                self.assertIs(sim.half_step.fast_path, flag)

    def test_switched_off_means_newton_on_every_step(self):
        slow = TimeDomain(compiled(STAGE), 1e-5, fast_path=False)
        with spy(TimeDomain, "_fast_iterate") as attempts:
            self.assertEqual(set(newton_calls(slow, 40)), {3})
        self.assertEqual(attempts, [])
        self.assertIs(slow._fast, False)

    def test_switch_is_read_once_on_the_first_step(self):
        late = TimeDomain(compiled(STAGE), 1e-5, fast_path=True)
        late.advance()
        late.fast_path = False                       # too late: the plan exists
        self.assertEqual(sum(newton_calls(late, 40)), 0)
        early = TimeDomain(compiled(STAGE), 1e-5, fast_path=True)
        early.fast_path = False                      # before the first step: honoured
        self.assertEqual(set(newton_calls(early, 40)), {3})
        self.assertIs(early._fast, False)


class EligibilityTest(FastPathCase):
    def test_plan_only_for_linear_and_op_amp_guarded_circuits(self):
        eligible = {"RC": (compiled(RC_AC), 0), "RLC": (compiled(RLC_RING), 0), "ideal op amp": (compiled(INVERTING), 0),
                    "modelled op amp": (compiled(STAGE), 0), "slew": (follower("1 Vpk", SLEW), 1),
                    "output limits": (follower("1 Vpk", LIMITS), 1), "breadboard": (example(BREADBOARD), 2)}
        for name, (circuit, guarded) in eligible.items():
            with self.subTest(name):
                sim = TimeDomain(circuit, 1e-5, fast_path=True)
                self.assertIsNone(sim._fast)
                sim.advance()
                self.assertTrue(sim._fast)
                self.assertEqual(len(sim._fast.guard), guarded)
                self.assertEqual([slot.matrix is sim.matrix for slot in sim._fast.slots.values()], [True])
        for name, (source, step) in INELIGIBLE.items():
            with self.subTest(name):
                sim = TimeDomain(compiled(source), step, fast_path=True)
                sim.advance()
                self.assertIs(sim._fast, False)
        bias = TimeDomain(compiled(RC_DC), None, fast_path=True)
        bias.advance()
        self.assertIs(bias._fast, False)
        off = TimeDomain(compiled(RC_AC), 1e-5, fast_path=False)
        off.advance()
        self.assertIs(off._fast, False)

    def test_ineligible_circuits_never_reach_the_replay(self):
        with spy(TimeDomain, "_fast_iterate") as attempts:
            for name, (source, step) in INELIGIBLE.items():
                sim = TimeDomain(compiled(source), step, method="bdf2", fast_path=True)
                for _ in range(50):
                    sim.advance()
        self.assertEqual(attempts, [])

    def test_stamps_are_read_only_once_planned_and_never_shared(self):
        self.defaults()
        circuit = compiled(RC_AC)
        sim = TimeDomain(circuit, 1e-5, method="bdf2", fast_path=True)
        self.assertTrue(sim.matrix.flags.writeable)
        sim.advance()
        for stamp in (sim.matrix, sim.bdf2_matrix):
            self.assertFalse(stamp.flags.writeable)
            with self.assertRaises(ValueError):
                stamp[0, 0] += 1.0
        off = TimeDomain(circuit, 1e-5, method="bdf2", fast_path=False)
        off.advance()
        self.assertTrue(off.matrix.flags.writeable and off.bdf2_matrix.flags.writeable)
        # A restamp starts from nothing: its own arrays, no plan, then a plan around exactly those arrays.
        updated = sim.reconfigure(circuit)
        self.assertIsNone(updated._fast)
        self.assertTrue(updated.matrix.flags.writeable)
        for new, old in ((updated.matrix, sim.matrix), (updated.bdf2_matrix, sim.bdf2_matrix)):
            self.assertFalse(np.shares_memory(new, old))
        updated.advance()
        slots = list(updated._fast.slots.values())
        self.assertEqual({id(slot.matrix) for slot in slots}, {id(updated.matrix), id(updated.bdf2_matrix)})
        self.assertEqual(set(updated._fast.slots), {id(updated.matrix), id(updated.bdf2_matrix)})
        for slot in slots:
            self.assertIsNone(slot.solver)
            self.assertLessEqual(slot.calls, 1)

    def test_validation_block_skipped_only_when_nothing_is_declared(self):
        cases = {"RC": (compiled(RC_AC), True), "breadboard": (example(BREADBOARD), True),
                 "common-mode range": (compiled(COMMON_RANGE), False), "output limit": (follower("1 Vpk", LIMITS), False)}
        for name, (circuit, plain) in cases.items():
            with self.subTest(name):
                sim = TimeDomain(circuit, 1e-5, fast_path=True)
                with spy(nonlinear, "validate_common_ranges") as checks:
                    for _ in range(8):
                        sim.advance()
                self.assertIs(sim._fast.plain, plain)
                self.assertEqual(len(checks), 0 if plain else 8)
                self.assertEqual(sim.behavior_state.time, sim.time)


class SolverCheckTest(FastPathCase):
    def test_solver_check_equals_scipy_solve_or_refuses(self):
        rng = np.random.default_rng(20261202)
        u = lambda low, high: f"{10 ** rng.uniform(low, high):.6g}"

        def ladder(stages):
            lines = ["I1(1m) between(0,n0);", f"R0({u(2, 4)}) between(n0,0);"]
            for k in range(1, stages + 1):
                lines += [f"R{k}({u(1.5, 4.5)}) between(n{k - 1},n{k});", f"C{k}({u(-9.5, -6.5)}) between(n{k},0);"]
            return "\n".join(lines)

        cases = []      # (family, source, step, "armed" | "refused" | "mostly armed")
        for _ in range(40):
            cases.append(("RC", f"V1(1) between(a,0);\nR1({u(1, 6)}) between(a,b);\nC1({u(-10, -4)}) between(b,0);",
                          float(u(-7, -3)), "mostly armed"))
            cases.append(("loaded RC", f"V1(1) between(a,0);\nR1({u(1, 6)}) between(a,b);\nC1({u(-10, -4)}) between(b,0);\n"
                                       f"R2({u(1, 6)}) between(b,0);", float(u(-7, -3)), "mostly armed"))
        for k in range(20):
            cases.append(("divider", f"V1(1) between(a,0);\nR1({u(1, 6)}) between(a,b);\nR2({u(1, 6)}) between(b,0);",
                          float(u(-7, -3)), "mostly armed"))
            cases.append(("series RLC", f"V1(1) between(a,0);\nR1({u(0, 4)}) between(a,b);\nL1({u(-5, -1)}) between(b,c);\n"
                                        f"C1({u(-9, -5)}) between(c,0);", float(u(-7, -4)), "armed"))
            cases.append(("op-amp stage", f"V1(1) between(in,0);\nR1({u(2, 5)}) between(in,inv);\n"
                                          f"R2({u(2, 5)}) between(inv,out);\nC1({u(-10, -7)}) between(inv,out);\n"
                                          "op1(0,inv,out);", float(u(-7, -4)), "armed"))
            cases.append(("current-driven ladder", ladder((3, 5, 8, 12)[k % 4]), float(u(-6, -4.5)), "refused"))
            cases.append(("positive-definite mesh",
                          f"I1(1m) between(0,a);\nR0({u(2, 4)}) between(a,0);\nR1({u(1, 5)}) between(a,b);\n"
                          f"R2({u(1, 5)}) between(b,c);\nR3({u(1, 5)}) between(a,c);\nR4({u(1, 5)}) between(c,d);\n"
                          f"R5({u(1, 5)}) between(a,d);\nC1({u(-9, -6)}) between(b,0);\nC2({u(-9, -6)}) between(c,0);\n"
                          f"C3({u(-9, -6)}) between(d,0);\nC4({u(-9, -6)}) between(b,d);", float(u(-6, -4)), "refused"))
            cases.append(("two-node RC", f"I1(1m) between(0,a);\nR1({u(1, 6)}) between(a,b);\nC1({u(-10, -4)}) between(b,0);\n"
                                         f"R2({u(1, 6)}) between(a,0);", float(u(-7, -3)), "refused"))
        cases += [("11.9 kV pulse RC", *KV_11K9, "armed"), ("35.6 kV pulse RC", *KV_35K6, "armed"),
                  ("1 A ladder", *LADDER_1A, "refused")]
        armed, seen = {}, {}
        for family, source, step, expected in cases:
            sim = TimeDomain(compile_circuit(source), step, method="bdf2")
            for stamp in (sim.matrix, sim.bdf2_matrix):
                with spy(nonlinear.linalg, "solve") as solves:
                    solver = solver_for(stamp)
                seen[family] = seen.get(family, 0) + 1
                if expected == "refused":
                    # Decided by structure alone: scipy has a dedicated routine for these stamps.
                    self.assertIs(solver, False, family)
                    self.assertEqual(solves, [], family)
                    continue
                if expected == "armed":
                    self.assertTrue(callable(solver), f"{family} at h={step!r}")
                if solver is False:
                    continue
                armed[family] = armed.get(family, 0) + 1
                for vector in engine_shaped(stamp, rng, 300):
                    if solver(vector).tobytes() != scipy_solve(stamp, vector).tobytes():
                        self.fail(f"{family} at h={step!r}: the cached solver is not scipy.linalg.solve's")
        for family in ("RC", "loaded RC", "divider"):
            # A scipy that solves these stamps by a routine outside the two candidates would leave none armed.
            self.assertGreaterEqual(armed.get(family, 0), 0.95 * seen[family], family)

    def test_singular_stamps_are_refused_without_raising(self):
        parallel = TimeDomain(compiled("V1(5) between(a,0);\nV2(5) between(a,0);\nR1(1k) between(a,0);"), 1e-5).matrix
        self.assertIs(solver_for(parallel), False)
        self.assertIs(solver_for(np.ones((4, 4))), False)
        self.assertIs(solver_for(np.zeros((3, 3))), False)
        nearly = np.array([[1.0, 2.0, 3.0], [4.0, 5.0, 6.0], [7.0, 8.0, 9.0]])
        verdict = solver_for(nearly)                 # scipy warns or raises here; either way no exception escapes
        self.assertTrue(verdict is False or callable(verdict))

    def test_only_a_single_surviving_candidate_is_armed(self):
        matrix = TimeDomain(compiled(STAGE), 1e-5).matrix
        exact = lambda vector: scipy_solve(matrix, vector)
        twin = lambda vector: scipy_solve(matrix, vector)

        def look_alike():
            calls = [0]

            def solve(vector):                       # scipy's answer, but one unit in the last place off now and then
                calls[0] += 1
                found = scipy_solve(matrix, vector)
                return np.nextafter(found, np.inf) if calls[0] % 7 == 0 else found
            return solve

        for name, candidates, expected in (("two exact", [exact, twin], False),
                                           ("exact and look-alike", [look_alike(), exact], exact),
                                           ("look-alike alone", [look_alike()], False), ("none", [], False)):
            with self.subTest(name), patch.object(nonlinear, "_solver_candidates", lambda stamp: list(candidates)):
                self.assertIs(solver_for(matrix), expected)

    def test_check_is_spread_two_probes_per_call(self):
        self.defaults()
        matrix = TimeDomain(compiled(STAGE), 1e-5).matrix
        with spy(nonlinear.linalg, "solve") as solves:
            verdicts = []
            for verdict in nonlinear._solver_check(matrix):
                verdicts.append((verdict, len(solves)))
        self.assertEqual(len(verdicts), 32)
        self.assertEqual([count for _, count in verdicts], list(range(2, 65, 2)))
        self.assertTrue(all(verdict is None for verdict, _ in verdicts[:-1]) and callable(verdicts[-1][0]))


class ReplayTest(FastPathCase):
    def test_moving_circuit_stops_calling_newton(self):
        self.settings(FAST_PATH_AUDIT=10 ** 9)       # no audit: not one scipy.linalg.solve call may remain
        cases = {"RC": (compiled(RC_AC), 1e-5, {3}), "op-amp filter": (compiled(STAGE), 1e-5, {3}),
                 "breadboard": (example(BREADBOARD), scope_step(example(BREADBOARD)), None)}
        for name, (circuit, step, slow_calls) in cases.items():
            for method in ("be", "bdf2"):
                with self.subTest(name, method=method):
                    fast, slow = self.pair(circuit, step, method)
                    with spy(nonlinear.linalg, "solve") as solves:
                        counts = newton_calls(fast, 300)
                    self.assertEqual(sum(counts), 0)
                    # 64 probes per stamp in its first call, and nothing afterwards.
                    self.assertEqual(len(solves), 64 * len(fast._fast.slots))
                    with spy(nonlinear.linalg, "solve") as solves:
                        counts = newton_calls(slow, 60)
                    self.assertGreaterEqual(min(counts), 3)
                    self.assertGreaterEqual(len(solves), 120)
                    if slow_calls:
                        self.assertEqual((set(counts), len(solves)), (slow_calls, 120))

    def test_both_stamps_of_a_bdf2_instance_are_replayed(self):
        fast, slow = self.pair(RC_PULSE, 1e-5, "bdf2")
        stamps, solve = [], TimeDomain.solve

        def watching(self, rhs, matrix=None):
            if self is fast:
                stamps.append("be" if matrix is None else "bdf2")
            return solve(self, rhs, matrix)
        with patch.object(TimeDomain, "solve", watching):
            self.replayed(fast, slow, 200)
        self.assertGreater(stamps.count("be"), 10)       # start step, pulse corners and restart steps
        self.assertGreater(stamps.count("bdf2"), 100)
        slots = fast._fast.slots
        self.assertTrue(all(callable(slot.solver) for slot in slots.values()))
        self.assertIsNot(slots[id(fast.matrix)].solver, slots[id(fast.bdf2_matrix)].solver)

    def test_audit_drops_a_solver_that_is_not_scipys(self):
        def spoil(sim):
            slot = sim._fast.slots[id(sim.matrix)]
            good = slot.solver
            slot.solver = lambda vector: np.nextafter(good(vector), np.inf)      # a neighbouring double
            return slot

        self.settings(FAST_PATH_AUDIT=1)
        fast, slow = self.pair(RC_AC)
        self.replayed(fast, slow, 5)
        slot = spoil(fast)
        with spy(TimeDomain, "evaluate") as calls:
            self.lockstep(fast, slow, 1)
            self.assertIs(slot.solver, False)
            self.lockstep(fast, slow, 30)
        self.assertEqual(sum(args[0] is fast for args in calls), 3 * 31)         # Newton again, from that very call
        # With the default period the wrong solver is caught no later than its 256th counted call.
        self.settings(FAST_PATH_AUDIT=256)
        fast = TimeDomain(compiled(RC_AC), 1e-5, fast_path=True)
        fast.advance()
        slot = spoil(fast)
        for _ in range(300):
            if slot.solver is False:
                break
            fast.advance()
        self.assertIs(slot.solver, False)
        self.assertLessEqual(slot.calls, 256)

    def test_plain_runs_bit_identical(self):
        mixer, breadboard = example(MIXER), example(BREADBOARD)
        cases = {"AC RC": (compiled(RC_AC), 1e-5, None), "DC RC": (compiled(RC_DC), 1e-5, None),
                 "pulse RC": (compiled(RC_PULSE), 1e-5, None), "LC tank": (compiled(LC_TANK), 1e-5, 1.0),
                 "series RLC": (compiled(RLC_RING), 1e-5, None), "current into C": (compiled(CURRENT_INTO_C), 1e-5, None),
                 "AC current source": (compiled(AC_CURRENT), 1e-5, None), "ideal inverting": (compiled(INVERTING), 1e-5, None),
                 "gain + bandwidth + offset": (compiled(STAGE), 1e-5, None),
                 "three_band_mixer": (mixer, scope_step(mixer), None), "breadboard": (breadboard, scope_step(breadboard), None)}
        for name, (circuit, step, initial) in cases.items():
            for method in ("be", "bdf2"):
                with self.subTest(name, method=method):
                    fast, slow = self.pair(circuit, step, method)
                    if initial is not None:
                        fast.set_initial_voltage("C1", initial)
                        slow.set_initial_voltage("C1", initial)
                    self.lockstep(fast, slow, 2000)

    def test_event_sequences_bit_identical_and_replayed_after_every_event(self):
        breadboard = example(BREADBOARD)
        target = next(part for part in breadboard.components if part.kind == "R")
        cases = {"RC": (compiled(RC_AC), compiled(RC_AC.replace("R1(1.6k)", "R1(3.3k)")), 1e-5),
                 "op-amp stage": (compiled(STAGE), compiled(STAGE.replace("R2(10k)", "R2(22k)")), 1e-5),
                 "breadboard": (breadboard, replace(breadboard, components=[
                     replace(part, value=part.value * 1.5) if part is target else part
                     for part in breadboard.components]), scope_step(breadboard))}
        for name, (base, edited, step) in cases.items():
            for method in ("be", "bdf2"):
                with self.subTest(name, method=method):
                    fast, slow = self.pair(base, step, method)
                    capacitor = fast.parts[next(iter(fast.capacitors))].name
                    other = "be" if method == "bdf2" else "bdf2"
                    events = (lambda sim: sim.seed_operating_point(),
                              lambda sim: sim.set_initial_voltage(capacitor, 0.25),
                              lambda sim: sim.reconfigure(edited),
                              lambda sim: sim.reconfigure(edited, step / 2),
                              lambda sim: sim.reconfigure(base, step / 2),
                              lambda sim: sim.reconfigure(base, step / 2, method=other),
                              lambda sim: sim.reconfigure(base, step),
                              lambda sim: sim.set_initial_voltage(capacitor, -0.1))
                    for index, event in enumerate(events):
                        fast, slow = self.both(fast, slow, event)
                        if index:                    # seed and initial voltage come before the first run
                            self.replayed(fast, slow, 60)

    def test_settled_rc_holds_at_the_engine_value(self):
        fast, slow = self.pair(RC_DC)
        values = []
        for _ in range(2200):
            a, b = fast.advance(), slow.advance()
            self.assertEqual(a.tobytes(), b.tobytes())
            values.append(a[fast.nodes.index("out")])
        settled = next(index for index in range(len(values)) if values[index:] == [values[-1]] * (len(values) - index))
        # Newton keeps the start state once residual and correction are under its tolerances, short of 5 V.
        self.assertEqual((settled + 1, values[-1]), (1712, 4.999999800115974))
        state = fast.state
        fast.advance()
        self.assertIs(fast.state, state)

    def test_pulse_corners_and_restart_steps(self):
        # Corners in steps 4, 16 and 34 of 40: each is a backward-Euler step followed by five more.
        pulse_rc = "V1(pulse(0, 5, 350u, 1u, 1u, 1.2m, 3m)) between(in,0);\nR1(1k) between(in,out);\nC1(100n) between(out,0);"
        fast, slow = self.pair(pulse_rc, 1e-4, "bdf2")
        stamps, solve = {True: [], False: []}, TimeDomain.solve

        def watching(self, rhs, matrix=None):
            stamps[self.fast_path].append("be" if matrix is None else "bdf2")
            return solve(self, rhs, matrix)
        with patch.object(TimeDomain, "solve", watching):
            self.replayed(fast, slow, 40)
        self.assertEqual(stamps[True], stamps[False])
        expected = ["bdf2"] * 40
        for first, last in ((1, 1), (4, 9), (16, 21), (34, 39)):
            expected[first - 1:last] = ["be"] * (last - first + 1)
        self.assertEqual(stamps[True], expected)

    def test_long_resonant_run_bit_identical(self):
        for name, source in (("LC tank", LC_TANK), ("series RLC", RLC_RING)):
            with self.subTest(name):
                fast, slow = self.pair(source, 1e-5, "bdf2")
                for sim in (fast, slow):
                    sim.set_initial_voltage("C1", 1.0)
                self.lockstep(fast, slow, 20000)

    def test_returned_arrays_and_history_objects_are_fresh(self):
        fast, _ = self.pair(RLC_RING, 1e-5, "bdf2")
        fast.set_initial_voltage("C1", 1.0)                      # rings from the first step on
        kept, copies = [], []
        for _ in range(50):
            previous, state = fast.previous_capacitor_voltage, fast.state
            kept.append(fast.advance())
            copies.append(kept[-1].copy())
            self.assertIs(fast.older_capacitor_voltage, previous)
            self.assertIsNot(fast.previous_capacitor_voltage, previous)
            self.assertIsNot(fast.state, state)                  # a step that moves makes a new state array
            self.assertIsInstance(fast.older_inductor_current, dict)
        for array, copy in zip(kept, copies):
            self.assertEqual(array.tobytes(), copy.tobytes())
        for sim in self.pair(DIVIDER):                           # a DC divider moves once, then holds
            sim.advance()
            state = sim.state
            sim.advance()
            self.assertIs(sim.state, state)

    def test_edits_of_every_cached_field_restamp_and_replay(self):
        edits = {   # one edit each, naming what it invalidates
            "R (solver)": ("R1(1k)", "R1(2k)"), "R by 1 ppm (solver)": ("R1(1k)", "R1(1000.001)"),
            "C (cap_weights, solver)": ("C1(100n)", "C1(200n)"), "C by 1 ppm": ("C1(100n)", "C1(100.0001n)"),
            "L (ind_impedance, solver)": ("L1(10m)", "L1(20m)"), "L by 1 ppm": ("L1(10m)", "L1(10.00001m)"),
            "bandwidth (amp_memory, solver)": ("bandwidth=1MHz;", "bandwidth=2MHz;"),
            "bandwidth by 1 ppm": ("bandwidth=1MHz;", "bandwidth=1.000001MHz;"),
            "gain (solver)": ("gain=100000;", "gain=50000;"),
            "slew added (guard)": ("bandwidth=1MHz;", "bandwidth=1MHz; slew=1V/us;"),
            "output limit added (guard, plain)": ("bandwidth=1MHz;", "bandwidth=1MHz; output.min=-10V; output.max=10V;"),
            "source amplitude (nothing cached)": ("V1(1 Vpk)", "V1(0.5 Vpk)"),
        }
        for name, (old, new) in edits.items():
            for method in ("be", "bdf2"):
                with self.subTest(name, method=method):
                    self.assertIn(old, EVERYTHING)
                    edited = compiled(EVERYTHING.replace(old, new))
                    fast, slow = self.pair(EVERYTHING, 1e-5, method)
                    self.replayed(fast, slow, 100)
                    fast, slow = self.both(fast, slow, lambda sim: sim.reconfigure(edited))
                    self.replayed(fast, slow, 200)
                    fast, slow = self.both(fast, slow, lambda sim: sim.reconfigure(compiled(EVERYTHING)))
                    self.replayed(fast, slow, 100)                # and back: slew or limit removed again
        slewing = compiled(EVERYTHING.replace("bandwidth=1MHz;", "bandwidth=1MHz; slew=1V/us;"))
        slower = compiled(EVERYTHING.replace("bandwidth=1MHz;", "bandwidth=1MHz; slew=0.5V/us;"))
        for name, change in (("slew rate (guard)", lambda sim: sim.reconfigure(slower)),
                             ("step (everything)", lambda sim: sim.reconfigure(slewing, 2.5e-6)),
                             ("method (slots)", lambda sim: sim.reconfigure(slewing, 1e-5, method="be"))):
            with self.subTest(name):
                fast, slow = self.pair(slewing, 1e-5, "bdf2")
                self.replayed(fast, slow, 100)
                fast, slow = self.both(fast, slow, change)
                self.replayed(fast, slow, 200)


class DefaultsTest(FastPathCase):
    """The shipped constants: 32 warm-up calls, then 2 probes per call for 32 calls, then replay."""
    armed = False

    def test_defaults_warm_up_check_then_replay(self):
        warm, probes, per_call = nonlinear.FAST_PATH_WARMUP, nonlinear.FAST_PATH_PROBES, nonlinear.FAST_PATH_PROBES_PER_CALL
        self.assertEqual((warm, probes, per_call, nonlinear.FAST_PATH_AUDIT), (32, 64, 2, 256))
        last = warm + probes // per_call             # the call in which the check completes, and which is replayed
        fast, slow = self.pair(RC_AC)
        with spy(nonlinear.linalg, "solve") as solves, spy(TimeDomain, "evaluate") as evaluations:
            for call in range(1, last + 41):
                before = len(solves), len(evaluations)
                a = fast.advance()
                seen = len(solves) - before[0], len(evaluations) - before[1]
                self.assertEqual(a.tobytes(), slow.advance().tobytes())
                expected = ((2, 3) if call <= warm else (2 + per_call, 3) if call < last else
                            (per_call, 0) if call == last else (0, 0))
                self.assertEqual(seen, expected, f"call {call}: (dense solves, Newton evaluations)")
        self.assertEqual(snapshot(fast), snapshot(slow))
        # A stamp used for a single start step never starts a check.
        sim = TimeDomain(compiled(RC_AC), 1e-5, method="bdf2", fast_path=True)
        for _ in range(last + 10):
            sim.advance()
        start, main = sim._fast.slots[id(sim.matrix)], sim._fast.slots[id(sim.bdf2_matrix)]
        self.assertEqual((start.calls, start.solver, start.check), (1, None, None))
        self.assertTrue(callable(main.solver))
        self.assertIsNone(main.check)

    def test_no_step_pays_for_the_whole_check(self):
        ladder = "V1(pulse(0, 5, 100u, 1n, 1n, 200u, 800u)) between(n0,0);\n" + "".join(
            f"R{k}(1k) between(n{k - 1},n{k});\nC{k}(10n) between(n{k},0);\n" for k in range(1, 61))
        breadboard = example(BREADBOARD)
        for name, circuit, step in (("breadboard", breadboard, scope_step(breadboard)), ("RC ladder x60", compiled(ladder), 1e-5)):
            for method in ("be", "bdf2"):
                with self.subTest(name, method=method):
                    fast, slow = self.pair(circuit, step, method)
                    with spy(nonlinear.linalg, "solve") as solves:
                        for _ in range(110):
                            before = len(solves)
                            fast.advance()
                            checked = len(solves) - before
                            slow.advance()
                            self.assertLessEqual(checked, len(solves) - before - checked + nonlinear.FAST_PATH_PROBES_PER_CALL)
                            self.assertLessEqual(checked, 2 + nonlinear.FAST_PATH_PROBES_PER_CALL)
                    self.assertTrue(any(callable(slot.solver) for slot in fast._fast.slots.values()))

    def test_watchdog_clock_never_sees_more_than_a_step_and_two_probes(self):
        class Clock:                                 # a watchdog that trips after 5 dense solves in one sample
            ticks = 0

            def is_set(self):
                return self.ticks >= 5
        clock, solve = Clock(), linalg.solve

        def ticking(*args, **kwargs):
            clock.ticks += 1
            return solve(*args, **kwargs)
        fast = TimeDomain(example(BREADBOARD), scope_step(example(BREADBOARD)), fast_path=True)
        with patch.object(nonlinear.linalg, "solve", ticking):
            for _ in range(110):
                clock.ticks = 0
                fast.advance(cancel=clock)           # SimulationCancelled here would be the watchdog firing
        self.assertTrue(callable(fast._fast.slots[id(fast.matrix)].solver))

    def test_cancel_during_the_check_keeps_its_progress(self):
        warm, calls = nonlinear.FAST_PATH_WARMUP, nonlinear.FAST_PATH_PROBES // nonlinear.FAST_PATH_PROBES_PER_CALL
        fast, slow = self.pair(RC_AC)
        self.lockstep(fast, slow, warm + 5)          # five check calls done
        slot = fast._fast.slots[id(fast.matrix)]
        before, state = snapshot(fast), fast.state
        with self.assertRaises(SimulationCancelled):
            fast.advance(cancel=PollToken(2))        # trips after this call's two probes, before Newton starts
        self.assertEqual((snapshot(fast), fast._cancel), (before, None))
        self.assertIs(fast.state, state)
        self.assertEqual(slot.calls, warm + 6)
        self.assertIsNone(slot.solver)
        with spy(TimeDomain, "evaluate") as evaluations:
            self.lockstep(fast, slow, calls - 6)     # 32 check calls in total: the last one is replayed
        self.assertEqual(sum(args[0] is fast for args in evaluations), 3 * (calls - 7))
        self.assertTrue(callable(slot.solver))
        self.replayed(fast, slow, 50)

    def test_restamp_every_three_steps_never_starts_a_check(self):
        fast, slow = self.pair(STAGE, 1e-5, "bdf2")
        with spy(nonlinear, "_solver_check") as checks, spy(TimeDomain, "evaluate") as evaluations:
            for _ in range(60):
                fast, slow = self.both(fast, slow, lambda sim: sim.reconfigure(sim.circuit))
                self.lockstep(fast, slow, 3)
        self.assertEqual(checks, [])
        self.assertEqual(sum(args[0].fast_path for args in evaluations), 3 * 180)


class GuardTest(FastPathCase):
    def test_guard_decision_equals_evaluate(self):
        cases = {"slew": follower("3.5 Vpk", SLEW), "limits": follower("3 Vpk", LIMITS),
                 "rail limits": follower(PULSE, "output.min=vminus+1V; output.max=vplus-1V;", ac=False, rails=True),
                 "slew + bandwidth + limits": follower("3 Vpk", "gbw=100kHz; slew=50000V/s; output.min=-2V; output.max=2V;"),
                 "one-sided limit + slew": follower("3 Vpk", "slew=50000V/s; output.max=2V;")}
        rng = np.random.default_rng(7)
        for name, circuit in cases.items():
            with self.subTest(name):
                sim = TimeDomain(circuit, 1e-5, fast_path=True)
                captured, iterate = [], TimeDomain.iterate

                def capturing(self, state, rhs, leakage=0.0, *, matrix=None):
                    captured.append((state.copy(), rhs.copy(), self.previous_capacitor_voltage.copy()))
                    return iterate(self, state, rhs, leakage, matrix=matrix)
                with patch.object(TimeDomain, "iterate", capturing):
                    for _ in range(150):
                        sim.advance()
                matrix, outcomes = sim.matrix, {True: 0, False: 0}
                i, row, signal, output, gain, limits, change = sim._fast.guard[0]

                def judge(state, rhs):
                    """The guard's answer, checked against what evaluate() does at the same state."""
                    linear = sim._opamp_rows_linear(state, rhs)
                    residual, jacobian = sim.evaluate(state, matrix, rhs, jacobian=True)
                    untouched = (np.array_equal(jacobian, matrix)
                                 and residual.tobytes() == (matrix @ state + 0.0 - rhs).tobytes())
                    if np.isfinite(state).all() and np.isfinite(rhs).all():
                        self.assertEqual(linear, untouched)
                        outcomes[linear] += 1
                    else:
                        self.assertFalse(linear)     # a NaN is never "linear": iterate() decides
                    return linear

                for state, rhs, history in captured[::3]:
                    sim.previous_capacitor_voltage = history.copy()
                    judge(state, rhs)
                    for scale in (1e-9, 1e-3, 1.0):
                        judge(state + scale * rng.standard_normal(len(state)), rhs)
                    if change is not None:
                        for shift in (-1.6, 1.6):    # the output history moved by 1.6 slew windows
                            sim.previous_capacitor_voltage = history.copy()
                            sim.previous_capacitor_voltage[i] += shift * change
                            judge(state, rhs)
                        sim.previous_capacitor_voltage = history.copy()
                    # The projected output exactly on a bound, then the nearest representable value beyond it.
                    def projected(value):            # evaluate()'s desired output when rhs[row] is value
                        return (output @ state + (signal @ state - value)) / gain

                    for sign in (-1.0, 1.0):
                        bound = self.bound(sim, state, sign)
                        if not np.isfinite(bound):
                            continue
                        guess = rhs[row] + (projected(rhs[row]) - bound) * gain
                        width = 1e-6 * max(1.0, abs(guess), abs(bound) * gain)
                        low, high, exact = guess - width, guess + width, None    # projected() falls as rhs[row] grows
                        for _ in range(200):         # bisect rhs[row] until the projection equals the bound
                            middle = 0.5 * (low + high)
                            found = projected(middle)
                            if found == bound:
                                exact = middle
                                break
                            if middle in (low, high):
                                break                # no double lands on this bound
                            low, high = (middle, high) if found > bound else (low, middle)
                        if exact is None:
                            continue
                        on_bound, beyond, reach = rhs.copy(), rhs.copy(), np.spacing(abs(exact))
                        on_bound[row] = exact
                        self.assertTrue(judge(state, on_bound), "exactly on the bound is still linear")
                        while projected(exact - sign * reach) == bound:
                            reach *= 2
                        beyond[row] = exact - sign * reach
                        self.assertFalse(judge(state, beyond), "the nearest value past the bound is not")
                        outcomes["boundary"] = outcomes.get("boundary", 0) + 1
                    for poisoned in (state, rhs):
                        broken = poisoned.copy()
                        broken[row if poisoned is rhs else np.flatnonzero(output)[0]] = np.nan
                        self.assertFalse(judge(broken, rhs) if poisoned is state else judge(state, broken))
                self.assertGreater(outcomes[True], 20)
                self.assertGreater(outcomes[False], 20)
                self.assertGreater(outcomes.get("boundary", 0), 5)

    @staticmethod
    def bound(sim, state, sign):
        """evaluate()'s lower (sign -1) or upper (sign +1) bound for the guarded op amp at this state."""
        i, _, _, _, _, limits, change = sim._fast.guard[0]
        lower, upper = -np.inf, np.inf
        if limits is not None:
            low, high = limits
            lower = lower if low is None else low[0] + low[1] @ state
            upper = upper if high is None else high[0] + high[1] @ state
        if change is not None:
            center = np.clip(sim.previous_capacitor_voltage[i], lower, upper)
            lower, upper = max(lower, center - change), min(upper, center + change)
        return lower if sign < 0 else upper

    def steps(self, fast, slow, count):
        """lockstep() that also returns, per step, whether the fast side ran Newton, and the output samples."""
        newton, outputs, node = [], [], fast.nodes.index("out")
        with spy(TimeDomain, "evaluate") as calls:
            for index in range(count):
                before = sum(args[0] is fast for args in calls)
                a, b = fast.advance(), slow.advance()
                self.assertEqual(a.tobytes(), b.tobytes(), f"sample {index + 1}")
                newton.append(sum(args[0] is fast for args in calls) > before)
                outputs.append(a[node])
        self.assertEqual(snapshot(fast), snapshot(slow))
        return np.array(newton), np.array(outputs)

    def test_slew_below_the_rate_is_replayed(self):
        for method in ("be", "bdf2"):
            fast, slow = self.pair(follower("1 Vpk", SLEW), 1e-5, method)
            newton, _ = self.steps(fast, slow, 20)       # 0 V to the source's 1 V peak: the output slews at first
            self.assertTrue(newton[:3].all())
            self.replayed(fast, slow, 400)

    def test_slew_above_the_rate_always_falls_back(self):
        for method in ("be", "bdf2"):
            fast, slow = self.pair(follower("30 Vpk", SLEW), 1e-5, method)
            newton, outputs = self.steps(fast, slow, 400)
            self.assertTrue(newton.all())
            self.assertLessEqual(np.abs(np.diff(outputs)).max(), 20000 * 1e-5 * (1 + 1e-9))

    def test_slew_crossing_mixes_both_paths(self):
        for name, circuit in (("3.5 Vpk", follower("3.5 Vpk", SLEW)), ("5 V pulse", follower(PULSE, SLEW, ac=False))):
            for method in ("be", "bdf2"):
                with self.subTest(name, method=method):
                    fast, slow = self.pair(circuit, 1e-5, method)
                    newton, _ = self.steps(fast, slow, 1000)
                    for cycle in newton.reshape(10, 100)[1:]:        # every 1 ms period after the first
                        self.assertGreater(cycle.sum(), 5)
                        self.assertGreater((~cycle).sum(), 5)

    def test_output_limits_are_guarded_the_same_way(self):
        for method in ("be", "bdf2"):
            with self.subTest("never clips", method=method):
                fast, slow = self.pair(follower("1 Vpk", LIMITS), 1e-5, method)
                self.replayed(fast, slow, 300)
            with self.subTest("clips", method=method):
                fast, slow = self.pair(follower("3 Vpk", LIMITS), 1e-5, method)
                newton, outputs = self.steps(fast, slow, 400)
                self.assertGreater(newton.sum(), 100)
                self.assertGreater((~newton).sum(), 100)
                self.assertLessEqual(np.abs(outputs).max(), 2.0 + 1e-9)
                self.assertGreater(np.abs(outputs).max(), 2.0 - 1e-6)
            mixed = {"rail limits, pulse": follower(PULSE, "output.min=vminus+1V; output.max=vplus-1V;", ac=False, rails=True),
                     "slew + bandwidth + limits": follower("3 Vpk", "gbw=100kHz; slew=50000V/s; output.min=-2V; output.max=2V;"),
                     "one-sided limit + slew": follower("3 Vpk", "slew=50000V/s; output.max=2V;")}
            for name, circuit in mixed.items():
                with self.subTest(name, method=method):
                    fast, slow = self.pair(circuit, 1e-5, method)
                    newton, _ = self.steps(fast, slow, 400)
                    self.assertGreater(newton.sum(), 20)
                    self.assertGreater((~newton).sum(), 20)


class FailureTest(FastPathCase):
    def outcome(self, sim, steps):
        """Samples, then (code, message, time) of the error that stopped the run, and whether it left the state alone."""
        samples = []
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            try:
                for _ in range(steps):
                    before, state = snapshot(sim), sim.state
                    samples.append(sim.advance().tobytes())
            except CircuitError as error:
                return samples, (error.code, error.message, sim.time), snapshot(sim) == before and sim.state is state
        return samples, None, True

    def test_failures_have_the_same_code_message_and_time(self):
        island = "V1(1) between(x,0);\nR0(1k) between(x,0);\nR1(1k) between(a,b);\nC1(1u) between(a,b);"
        surge = "V1(10k) between(a,0);\nR1(10m) between(a,b);\nC1(1m) between(b,0);"
        parallel = "V1(5) between(a,0);\nV2(5) between(a,0);\nR1(1k) between(a,0);"
        open_loop = "V1(1) between(vin,0);\nRl(1k) between(out,0);\nmain {\n op1(vin, 0, out);\n}"
        cases = (("ungrounded island", island, "be", 400, None), ("ungrounded island", island, "bdf2", 20, "0.01 ms"),
                 ("10 kV into 10 mohm and 1 mF", surge, "be", 80, "0.48 ms"),
                 ("10 kV into 10 mohm and 1 mF", surge, "bdf2", 20, "0.06 ms"),
                 ("parallel sources", parallel, "be", 5, "0 ms"), ("parallel sources", parallel, "bdf2", 5, "0 ms"),
                 ("op amp without feedback", open_loop, "be", 5, "0 ms"), ("op amp without feedback", open_loop, "bdf2", 5, "0 ms"))
        for name, source, method, steps, where in cases:
            with self.subTest(name, method=method):
                fast, slow = self.pair(source, 1e-5, method)
                seen, expected = self.outcome(fast, steps), self.outcome(slow, steps)
                self.assertEqual(seen, expected)
                self.assertTrue(seen[2])
                if where is None:
                    self.assertIsNone(seen[1])
                else:
                    self.assertEqual(seen[1][0], "NonlinearConvergence")
                    self.assertIn(f"could not advance past {where}.", seen[1][1])

    def test_half_step_rescue_is_reproduced_and_children_replay(self):
        source = ("V1(10k) between(vin,0);\nR1(10m) between(out,b);\nC1(1m) between(b,0);\n"
                  "main {\n op1(vin, out, out);\n analog op1 { gain = 1000000; }\n}")

        def depth(sim):
            return 0 if sim.half_step is None else 1 + depth(sim.half_step)

        for method in ("be", "bdf2"):                # the first rescue is in step 14 (be) or step 3 (bdf2)
            with self.subTest(method=method):
                fast, slow = self.pair(source, 1e-5, method)
                children, inner = [], TimeDomain._fast_iterate

                def watching(self, state, rhs, matrix):
                    found = inner(self, state, rhs, matrix)
                    if found is not None and self is not fast:
                        children.append(self.step)
                    return found
                with patch.object(TimeDomain, "_fast_iterate", watching), warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    self.lockstep(fast, slow, 30)
                self.assertGreater(depth(slow), 0)
                self.assertEqual(depth(fast), depth(slow))
                self.assertTrue(children and max(children) < fast.step)      # children have their own plan and stamps

    def test_common_mode_range_raises_with_nothing_committed(self):
        for method in ("be", "bdf2"):
            fast, slow = self.pair(COMMON_RANGE, 1e-5, method)
            seen, expected = self.outcome(fast, 200), self.outcome(slow, 200)
            self.assertEqual(seen, expected)
            self.assertEqual(seen[1][0], "CommonModeRange")
            self.assertTrue(0 < len(seen[0]) < 200 and seen[2])


class CancelTest(FastPathCase):
    def test_set_token_cancels_a_replayed_step_without_committing(self):
        fast, slow = self.pair(RC_AC)
        self.replayed(fast, slow, 10)
        token = Event()
        token.set()
        before, state = snapshot(fast), fast.state
        with self.assertRaises(SimulationCancelled) as caught:
            fast.advance(cancel=token)
        self.assertEqual((caught.exception.time, snapshot(fast), fast._cancel), (fast.time, before, None))
        self.assertIs(fast.state, state)
        fast._cancel = token                         # the replay itself polls, like the Newton loop it stands in for
        with spy(TimeDomain, "evaluate") as evaluations, self.assertRaises(SimulationCancelled):
            fast.iterate(fast.state, fast.target.copy())
        fast._cancel = None
        self.assertEqual(evaluations, [])
        self.replayed(fast, slow, 20)

    def test_token_tripping_at_each_poll_of_a_step(self):
        def replayed_step():
            fast, slow = self.pair(RC_AC)
            self.lockstep(fast, slow, 10)
            return fast, slow

        def guard_fallback_step():
            fast, slow = self.pair(follower("3.5 Vpk", SLEW))
            self.lockstep(fast, slow, 3)             # still slewing up from 0 V: the guard sends the call to Newton
            return fast, slow

        def check_call():
            fast, slow = self.pair(RC_AC)
            self.lockstep(fast, slow, 40)
            return fast, slow

        for name, make, polls in (("replayed", replayed_step, 3), ("guard fallback", guard_fallback_step, 4),
                                  ("check call", check_call, 3)):
            with self.subTest(name):
                if name == "check call":
                    self.defaults()
                fast, slow = make()
                counter = PollToken()
                fast.advance(cancel=counter)
                self.assertEqual(counter.polls, polls)           # a replayed moving step polls three times, as Newton does
                slow_counter = PollToken()
                slow.advance(cancel=slow_counter)
                if name != "guard fallback":
                    self.assertEqual(slow_counter.polls, polls)
                for trip in range(1, 7):
                    fast, slow = make()
                    before, state = snapshot(fast), fast.state
                    try:
                        fast.advance(cancel=PollToken(trip))
                        cancelled = False
                    except SimulationCancelled:
                        cancelled = True
                        self.assertEqual((snapshot(fast), fast._cancel), (before, None))
                        self.assertIs(fast.state, state)
                        fast.advance()
                    self.assertEqual(cancelled, trip <= polls, f"poll {trip}")
                    slow.advance()
                    self.assertEqual(snapshot(fast), snapshot(slow))
                    self.lockstep(fast, slow, 10)


class LifecycleTest(FastPathCase):
    def test_seed_and_time_assignment_after_the_solver_exists(self):
        for method in ("be", "bdf2"):
            fast, slow = self.pair("V1(pulse(0, 5, 1m, 1u, 1u, 2m, 10m)) between(vin,0);\nR1(1k) between(vin,out);\n"
                                   "C1(100n) between(out,0);", 1e-5, method)
            self.replayed(fast, slow, 100)
            for sim in (fast, slow):
                sim.seed_operating_point()
            self.replayed(fast, slow, 100)
            for sim in (fast, slow):
                sim.time = 2e-3                      # into the pulse's flat top; the plan caches nothing time writes
                sim.seed_operating_point()
            self.replayed(fast, slow, 100)
            for sim in (fast, slow):
                sim.time = 0.99e-2
            self.replayed(fast, slow, 100)

    def test_scope_batches_on_a_worker_thread_with_restamps_between(self):
        from concurrent.futures import ThreadPoolExecutor
        from circuitlab.viewer.scope import BatchControl, sample_batch
        breadboard = example(BREADBOARD)
        target = next(part for part in breadboard.components if part.kind == "R")
        edited = replace(breadboard, components=[replace(part, value=part.value * 1.5) if part is target else part
                                                 for part in breadboard.components])
        step = scope_step(breadboard)

        def play(flag):
            sim = TimeDomain(breadboard, step, method="bdf2", fast_path=flag)
            sim.seed_operating_point()
            rows, hits, inner = [], [0], TimeDomain._fast_iterate

            def counting(self, state, rhs, matrix):
                found = inner(self, state, rhs, matrix)
                hits[0] += found is not None
                return found
            with ThreadPoolExecutor(max_workers=1) as pool, patch.object(TimeDomain, "_fast_iterate", counting):
                for index in range(20):
                    control = BatchControl(budget_s=0.0, min_samples=25, max_samples=25)
                    result = pool.submit(sample_batch, sim, control).result()        # the worker advances
                    self.assertIsNone(result.error)
                    rows.append(result.voltages.tobytes())
                    circuit = edited if index % 2 == 0 else breadboard               # the caller's thread restamps
                    sim = sim.reconfigure(circuit, step / 2 if index % 5 == 4 else step, method="bdf2")
            return rows, snapshot(sim), hits[0]

        fast, slow = play(True), play(False)
        self.assertEqual(fast[:2], slow[:2])
        self.assertEqual(slow[2], 0)
        self.assertGreaterEqual(fast[2], 20 * 25)

    def test_reconfigure_that_adds_and_removes_models(self):
        base = "gain=100000; bandwidth=1MHz;"
        models = (base + " slew=20000V/s;", base, base + " output.min=-2V; output.max=2V;",
                  base + " output.min=-2V; output.max=2V; slew=20000V/s;", "gain=100000; bandwidth=100kHz; slew=20000V/s;",
                  "slew=2000V/s;", base)
        for method in ("be", "bdf2"):
            with self.subTest(method=method):
                fast, slow = self.pair(follower("3.5 Vpk", base), 1e-5, method)
                self.replayed(fast, slow, 120)
                for model in models:
                    fast, slow = self.both(fast, slow, lambda sim: sim.reconfigure(follower("3.5 Vpk", model)))
                    self.lockstep(fast, slow, 120)
                self.replayed(fast, slow, 120)       # the plain model again: nothing is left of the guards
                # A common-mode range the input leaves: the same error at the same time on both paths.
                ranged = follower("3.5 Vpk", base + " common.min=-0.3V; common.max=0.3V;")
                fast, slow = self.both(fast, slow, lambda sim: sim.reconfigure(ranged))
                errors = []
                for sim in (fast, slow):
                    before = snapshot(sim)
                    with self.assertRaises(CircuitError) as caught:
                        for _ in range(100):
                            before = snapshot(sim)
                            sim.advance()
                    self.assertEqual(snapshot(sim), before)
                    errors.append((caught.exception.code, caught.exception.message, sim.time))
                self.assertEqual(errors[0], errors[1])
                self.assertEqual(errors[0][0], "CommonModeRange")

    def test_restamp_every_three_steps(self):
        fast, slow = self.pair(STAGE, 1e-5, "bdf2")
        with spy(TimeDomain, "evaluate") as evaluations:
            for _ in range(60):
                fast, slow = self.both(fast, slow, lambda sim: sim.reconfigure(sim.circuit))
                self.lockstep(fast, slow, 3)
        self.assertEqual(sum(args[0].fast_path for args in evaluations), 0)      # armed at once: replayed all the same


if __name__ == "__main__":
    unittest.main()
