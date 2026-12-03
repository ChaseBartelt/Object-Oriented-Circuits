"""Pure oscilloscope model: ring buffer, labels, trigger, measurements and geometry (no Qt)."""

import math
from pathlib import Path
import unittest

import numpy as np

from circuitlab.language.compiler import compile_circuit
from circuitlab.math.nonlinear import TimeDomain
from circuitlab.tooling.session import CircuitSession
from circuitlab.viewer import scope_model as sm
from circuitlab.viewer.scope_model import (
    BudgetController, HistoryView, SampleBuffer, Stimulus, Sweep, Timebase, TraceSamples, TriggerSettings,
    TriggerState, VerticalScale, auto_step, autoset_timebase, axis_labels, clip_segment, decimate_minmax,
    default_channels, default_timebase, edge_crossings, find_sweep, format_si, measure, nice_125, relate,
    step_125, stimulus_from_circuit, time_labels, trace_points, visible_nodes,
)

ROOT = Path(__file__).resolve().parents[2]


def load_example(relative):
    session = CircuitSession()
    session.load(ROOT / relative)
    for mode in ("auto", "dc", "ac", "mixed"):
        try:
            session.compile(mode)
        except Exception:
            continue
        drawing = session.drawing
        if drawing is not None and drawing.mode in {"dc", "ac", "mixed"}:
            return drawing
    raise AssertionError(f"could not load {relative}")


def fill(buffer, times, values, nodes=("a",)):
    values = np.asarray(values, dtype=float)
    if values.ndim == 1:
        values = values[:, None]
    buffer.append(np.asarray(times, dtype=float), values, nodes)


class NumbersAndLabelsTest(unittest.TestCase):
    def test_nice_125_rounds_up_down_and_nearest_through_decades(self):
        self.assertEqual(nice_125(0.0625), 0.1)
        self.assertEqual(nice_125(0.3125), 0.5)
        self.assertEqual(nice_125(0.2), 0.2)
        self.assertEqual(nice_125(7, "ceil"), 10)
        self.assertEqual(nice_125(7, "floor"), 5)
        self.assertEqual(nice_125(3.5e-6, "nearest"), 5e-6)
        self.assertEqual(nice_125(1.4e3, "nearest"), 1e3)
        self.assertEqual(nice_125(1.25e-4), 2e-4)
        self.assertEqual(nice_125(9.99e-10, "ceil"), 1e-9)

    def test_step_125_moves_by_detents(self):
        self.assertEqual(step_125(0.5, -1), 0.2)
        self.assertEqual(step_125(0.5, -2), 0.1)
        self.assertEqual(step_125(0.1, 3), 1.0)
        self.assertEqual(step_125(1, 1), 2)
        self.assertEqual(step_125(2e-3, -1), 1e-3)
        self.assertEqual(step_125(0.5, 0), 0.5)

    def test_format_si_prefixes_signs_and_significant_digits(self):
        self.assertEqual(format_si(0.1999, "V"), "199.9 mV")
        self.assertEqual(format_si(1000, "Hz"), "1.000 kHz")
        self.assertEqual(format_si(-5.75e-3, "A"), "−5.750 mA")
        self.assertEqual(format_si(2.5, "V"), "2.500 V")
        self.assertEqual(format_si(0.99996, "V"), "1.000 V")
        self.assertEqual(format_si(None, "V"), "—")
        self.assertEqual(format_si(float("nan"), "V"), "—")
        self.assertEqual(format_si(23.41e-3, "s"), "23.41 ms")

    def test_axis_labels_distinct_for_small_signal_on_large_offset(self):
        for center, spread in ((12.0, 5e-3), (3.3, 0.4e-3), (-5.0, 2e-3)):
            with self.subTest(center=center):
                scale = VerticalScale()
                t = np.linspace(0, 1e-3, 200)
                scale.fit(center + spread * np.sin(2 * np.pi * 1e3 * t), force=True)
                labels, _ = axis_labels(scale)
                self.assertEqual(len(labels), len(set(labels)), labels)
                # Labels sit on multiples of V/div (round numbers).
                self.assertAlmostEqual(scale.offset / scale.volts_per_div, round(scale.offset / scale.volts_per_div))

    def test_axis_labels_relative_mode_header_shows_offset(self):
        scale = VerticalScale(volts_per_div=20e-6, offset=2.5, position_div=0)
        labels, suffix = axis_labels(scale)
        self.assertEqual(labels[0], "+80µ")
        self.assertEqual(labels[4], "0")
        self.assertEqual(labels[-1], "−80µ")
        self.assertEqual(suffix, "@ 2.50000 V")

    def test_axis_labels_follow_position_div(self):
        scale = VerticalScale(volts_per_div=0.1, offset=2.5, position_div=2.0)
        labels, suffix = axis_labels(scale, every=2)
        self.assertEqual(labels, ["2.7", "2.5", "2.3", "2.1", "1.9"])
        self.assertEqual(suffix, "")
        labels, _ = axis_labels(VerticalScale(volts_per_div=0.05, offset=0.25), every=2)
        self.assertEqual(labels, ["450m", "350m", "250m", "150m", "50m"])
        labels, _ = axis_labels(VerticalScale(volts_per_div=1e-5, offset=0))
        self.assertIn("−40µ", labels)
        self.assertIn("0", labels)

    def test_time_labels_anchor_at_trigger_and_skip_edges(self):
        sweep = Sweep(t_ref=0.01875, t0=0.01855, t1=0.02055, complete=True, triggered=True, absolute=False)
        labels, unit, suffix = time_labels(sweep, 200e-6, every=2)
        self.assertEqual([text for _, text in labels], ["0", "0.4", "0.8", "1.2", "1.6"])
        self.assertEqual(unit, "ms")
        self.assertEqual(suffix, "")
        for (x, _), expected in zip(labels, (1, 3, 5, 7, 9)):
            self.assertAlmostEqual(x, expected)
        centre = Sweep(t_ref=1.0, t0=1.0 - 1e-3, t1=1.0 + 1e-3, complete=True, triggered=True, absolute=False)
        labels, unit, _ = time_labels(centre, 200e-6, every=2)
        # The unit is that of the largest label (800 µs), as on every axis.
        self.assertEqual([text for _, text in labels], ["−800", "−400", "0", "400", "800"])
        self.assertEqual(unit, "µs")
        page = Sweep(t_ref=0.02, t0=0.02, t1=0.022, complete=True, triggered=False, absolute=True)
        labels, unit, suffix = time_labels(page, 200e-6, every=2)
        self.assertEqual(unit, "ms")
        self.assertEqual([text for _, text in labels], ["20.0", "20.4", "20.8", "21.2", "21.6", "22.0"])
        late = Sweep(t_ref=123.456, t0=123.456, t1=123.458, complete=True, triggered=False, absolute=True)
        labels, unit, suffix = time_labels(late, 200e-6, every=2)
        self.assertTrue(suffix.startswith("+123.456"), suffix)
        self.assertTrue(all(len(text) <= 7 for _, text in labels), labels)
        self.assertEqual(labels[0][1], "0")


class BufferTest(unittest.TestCase):
    def test_sample_buffer_wraps_and_returns_time_ordered_slices(self):
        buffer = SampleBuffer(capacity=1000)  # small ring for the test
        for block in range(25):
            t = np.arange(block * 100, (block + 1) * 100) * 1e-3
            fill(buffer, t, t * 2)
        self.assertEqual(buffer.count, 1000)
        self.assertAlmostEqual(buffer.first_time, 1.5)
        self.assertAlmostEqual(buffer.last_time, 2.499)
        times, values = buffer.slice(2.0, 2.1, ["a"], pad=1)
        self.assertTrue(np.all(np.diff(times) > 0))
        self.assertAlmostEqual(times[0], 1.999)
        self.assertAlmostEqual(times[-1], 2.101)
        np.testing.assert_allclose(values[:, 0], times * 2)
        tail_t, _ = buffer.tail(5)
        np.testing.assert_allclose(tail_t, [2.495, 2.496, 2.497, 2.498, 2.499])

    def test_sample_buffer_remaps_columns_by_name_and_fills_new_nodes_with_nan(self):
        buffer = SampleBuffer()
        buffer.append([0.0, 1.0], [[1, 2], [3, 4]], ("a", "b"))
        buffer.append([2.0], [[5, 6, 7]], ("b", "c", "a"))
        self.assertEqual(buffer.nodes, ("b", "c", "a"))
        times, values = buffer.take(0, 3, ["a", "b", "c"])
        np.testing.assert_array_equal(values[:, 0], [1, 3, 7])
        np.testing.assert_array_equal(values[:, 1], [2, 4, 5])
        self.assertTrue(np.isnan(values[:2, 2]).all())
        self.assertEqual(values[2, 2], 6)
        buffer.append([3.0], [[8]], ("a",))
        self.assertEqual(buffer.nodes, ("a",))
        self.assertEqual(buffer.count, 4)

    def test_sample_buffer_capacity_respects_memory_budget(self):
        for nodes in (13, 1000, 2000):
            capacity = sm.ring_capacity(nodes)
            row_bytes = 8 * (1 + nodes)
            self.assertLessEqual(capacity * row_bytes, max(sm.RING_BYTES, sm.RING_FLOOR * row_bytes))
            self.assertGreaterEqual(capacity, sm.RING_FLOOR)
        self.assertEqual(sm.ring_capacity(1000), 4190)
        self.assertEqual(sm.ring_capacity(40000), sm.RING_FLOOR)

    def test_history_view_items_are_value_tuples_comparable_for_equality(self):
        buffer = SampleBuffer()
        buffer.append([0.0, 1e-5], [[1.0, 2.0], [3.0, 4.0]], ("a", "b"))
        history = HistoryView(buffer)
        self.assertEqual(tuple(history), ((0.0, (1.0, 2.0)), (1e-5, (3.0, 4.0))))
        self.assertEqual(history[-1], (1e-5, (3.0, 4.0)))
        self.assertTrue(history)
        buffer.clear()
        self.assertFalse(history)
        self.assertEqual(tuple(history), ())

    def test_trace_samples_bound_view_tracks_appends_and_supports_negative_index_and_in(self):
        buffer = SampleBuffer()
        samples = TraceSamples()
        samples.bind(buffer, "b")
        self.assertFalse(samples)
        buffer.append([0.0, 1.0], [[1.0, 2.0], [3.0, 4.0]], ("a", "b"))
        self.assertEqual(len(samples), 2)
        self.assertEqual(samples[-1], (1.0, 4.0))
        self.assertIn((0.0, 2.0), samples)
        self.assertNotIn((0.0, 1.0), samples)
        version = samples.version
        buffer.append([2.0], [[5.0, 6.0]], ("a", "b"))
        self.assertNotEqual(samples.version, version)
        self.assertEqual(tuple(samples), ((0.0, 2.0), (1.0, 4.0), (2.0, 6.0)))
        samples.bind(buffer, "missing")
        self.assertEqual(len(samples), 0)
        samples.extend([(0, 1)])
        self.assertFalse(samples.bound)
        self.assertEqual(tuple(samples), ((0.0, 1.0),))
        samples.clear()
        self.assertEqual(len(samples), 0)


class TriggerTest(unittest.TestCase):
    def test_edge_trigger_interpolates_crossing_to_sub_sample_precision(self):
        t = np.arange(0, 3e-3, 1e-5)
        v = 2.5 + 0.1 * np.sin(2 * np.pi * 1000 * t + 0.3)
        found, _ = edge_crossings(t, v, 2.5, +1, 0.01)
        expected = (np.arange(1, 4) - 0.3 / (2 * np.pi)) / 1000
        expected = expected[expected < 3e-3]
        np.testing.assert_allclose(found, expected, atol=2e-8)
        falling, _ = edge_crossings(t, v, 2.5, -1, 0.01)
        self.assertTrue(np.all(np.abs(np.sin(2 * np.pi * 1000 * falling + 0.3)) < 1e-3))

    def test_edge_trigger_hysteresis_ignores_small_wiggles(self):
        t = np.arange(0, 2e-3, 1e-6)
        v = np.sin(2 * np.pi * 1000 * t) + 0.05 * np.sin(2 * np.pi * 50e3 * t)
        noisy, _ = edge_crossings(t, v, 0.0, +1, 0.0)
        clean, _ = edge_crossings(t, v, 0.0, +1, 0.1)
        self.assertGreater(len(noisy), len(clean))
        self.assertEqual(len(clean), 1)
        # Incremental scans with the carried arm state find the same crossings.
        half = len(t) // 2
        first, armed = edge_crossings(t[:half + 1], v[:half + 1], 0.0, +1, 0.1)
        second, _ = edge_crossings(t[half:], v[half:], 0.0, +1, 0.1, armed)
        np.testing.assert_allclose(np.concatenate((first, second)), clean)

    def test_sync_times_match_source_phase_and_follow_phase_offset(self):
        stimulus = Stimulus(1000.0, ())
        times = stimulus.sync_times(0, 3e-3)
        np.testing.assert_allclose(times, [0.75e-3, 1.75e-3, 2.75e-3], atol=1e-15)
        for t in times:
            self.assertAlmostEqual(math.cos(math.tau * 1000 * t), 0, places=9)
            self.assertGreater(-math.sin(math.tau * 1000 * t), 0)  # rising
        shifted = stimulus.with_phase(math.pi / 2)
        np.testing.assert_allclose(shifted.sync_times(0, 2e-3), [0.5e-3, 1.5e-3], atol=1e-15)
        self.assertAlmostEqual(shifted.latest_sync(1.6e-3), 1.5e-3)
        self.assertAlmostEqual(shifted.next_sync(1.5e-3), 2.5e-3)

    def test_pulse_sync_uses_sorted_first_pulse_delay_and_period(self):
        stimulus = Stimulus(None, tuple(sorted([(2e-3, 0, 0, 1e-3, 5e-3, 0, 5), (1e-3, 0, 0, 1e-3, 2e-3, 0, 5)])))
        np.testing.assert_allclose(stimulus.sync_times(0, 6e-3), [1e-3, 3e-3, 5e-3])
        self.assertIsNone(stimulus.latest_sync(0.5e-3))
        self.assertAlmostEqual(stimulus.next_sync(0), 1e-3)

    def _sync_buffer(self, f=1000.0, step=1e-5, end=0.01):
        buffer = SampleBuffer()
        t = np.arange(1, int(end / step) + 1) * step
        fill(buffer, t, np.cos(2 * np.pi * f * t))
        return buffer

    def test_find_sweep_prefers_latest_complete_sweep_and_shows_slow_sweep_in_progress(self):
        buffer = self._sync_buffer()
        stimulus = Stimulus(1000.0, ())
        timebase = Timebase(200e-6)
        state = TriggerState()
        sweep, state = find_sweep(buffer, "a", timebase, TriggerSettings(), stimulus, state, 0.0, 1.0)
        self.assertTrue(sweep.triggered and sweep.complete)
        self.assertLessEqual(sweep.t1, buffer.last_time + 1e-12)
        # Syncs at 0.75 + k ms; the latest whose 1.8 ms post-trigger part fits before 10 ms.
        self.assertAlmostEqual(sweep.t_ref, 7.75e-3)
        # A slow simulation rate shows the in-progress sweep instead of waiting.
        slow = Timebase(5e-4)
        sweep, _ = find_sweep(buffer, "a", slow, TriggerSettings(), stimulus, TriggerState(), 0.0, 1e-3)
        self.assertFalse(sweep.complete)
        self.assertTrue(sweep.triggered)
        self.assertAlmostEqual(sweep.t_ref, 9.75e-3)

    def test_sync_auto_never_free_runs_when_zoomed_below_half_period(self):
        stimulus = Stimulus(1000.0, ())
        timebase = Timebase(20e-6)
        state = TriggerState()
        state.arm(0.0, None)
        buffer = SampleBuffer()
        step, rate = 1e-5, 1.5e-3
        wall = 0.0
        shown = []
        t_next = step
        while wall < 3.0:
            wall += 0.016
            end = rate * wall
            t = np.arange(t_next, end + 1e-15, step)
            if len(t):
                fill(buffer, t, np.cos(2 * np.pi * 1000 * t))
                t_next = t[-1] + step
            sweep, state = find_sweep(buffer, "a", timebase, TriggerSettings(), stimulus, state, wall, rate)
            if sweep is not None:
                shown.append((sweep, state.label))
        triggered = [s for s, label in shown if label != "Armed" or s.triggered]
        self.assertTrue(triggered)
        first_triggered = next(i for i, (s, _) in enumerate(shown) if s.triggered)
        for sweep, label in shown[first_triggered:]:
            self.assertTrue(sweep.triggered)
            self.assertIn(label, {"Trig'd", "Armed"})

    def _edge_run(self, trigger_walls, until, span=1e-4, interval=0.016):
        """Simulated feed where edges occur at chosen wall times."""
        state = TriggerState()
        state.arm(0.0, None)
        buffer = SampleBuffer()
        timebase = Timebase(span / 10)
        step = 1e-6
        rate = 1e-3
        wall, t_next = 0.0, step
        labels = []
        while wall < until:
            wall += interval
            end = rate * wall
            t = np.arange(t_next, end + 1e-15, step)
            if len(t):
                values = np.zeros(len(t))
                for trigger_wall in trigger_walls:
                    edge = rate * trigger_wall
                    values[(t >= edge) & (t < edge + 2e-5)] = 1.0
                fill(buffer, t, values)
                t_next = t[-1] + step
            sweep, state = find_sweep(buffer, "a", timebase, TriggerSettings(source="ch1"), Stimulus(), state,
                                      wall, rate, hysteresis=0.1, level=0.5)
            labels.append((wall, state.label, sweep))
        return labels, state

    def test_edge_auto_timeout_adapts_to_trigger_interval(self):
        walls = [0.67 * k for k in range(1, 7)]
        labels, state = self._edge_run(walls, walls[-1] + 0.2)
        started = next(i for i, (_, label, _) in enumerate(labels) if label == "Trig'd")
        self.assertNotIn("Auto", [label for _, label, _ in labels[started:]])
        self.assertAlmostEqual(state.interval_ema, 0.67, delta=0.03)
        labels, state = self._edge_run(walls, walls[-1] + 3.0)
        timeout = state.timeout()
        self.assertAlmostEqual(timeout, 2.5 * 0.67, delta=0.15)
        free = [wall for wall, label, _ in labels if label == "Auto" and wall > walls[-1]]
        self.assertTrue(free)
        self.assertGreaterEqual(free[0] - walls[-1], timeout - 0.05)

    def test_auto_free_run_pages_are_fixed_and_absolute(self):
        labels, _ = self._edge_run([], 2.0)
        pages = [sweep for _, label, sweep in labels if label == "Auto"]
        self.assertTrue(pages)
        for sweep in pages:
            self.assertTrue(sweep.absolute)
            self.assertFalse(sweep.triggered)
            self.assertAlmostEqual(sweep.t0 / 1e-4, round(sweep.t0 / 1e-4), places=6)

    def test_normal_mode_keeps_last_sweep_and_reports_waiting(self):
        state = TriggerState()
        state.arm(0.0, None)
        buffer = SampleBuffer()
        t = np.arange(1, 501) * 1e-6
        fill(buffer, t, (t > 1e-4) & (t < 1.2e-4))
        settings = TriggerSettings(source="ch1", mode="normal")
        sweep, state = find_sweep(buffer, "a", Timebase(1e-5), settings, Stimulus(), state, 0.1, 1e-3,
                                  hysteresis=0.1, level=0.5)
        self.assertTrue(sweep.triggered)
        kept = sweep
        t2 = np.arange(501, 3001) * 1e-6
        fill(buffer, t2, np.zeros(len(t2)))
        sweep, state = find_sweep(buffer, "a", Timebase(1e-5), settings, Stimulus(), state, 2.0, 1e-3,
                                  hysteresis=0.1, level=0.5)
        self.assertEqual(sweep, kept)
        self.assertEqual(state.label, "Waiting")

    def _feed(self, timebase, settings, stimulus, values_of, *, step=1e-5, rate=2e-3, until=6.0,
              interval=0.016, level=None, hysteresis=0.0):
        """Feed samples at `rate` simulated s per wall s; return the frames and the final state."""
        state = TriggerState()
        state.arm(0.0, None)
        buffer = SampleBuffer()
        wall, t_next, shown = 0.0, step, []
        while wall < until:
            wall += interval
            t = np.arange(t_next, rate * wall + 1e-15, step)
            if len(t):
                fill(buffer, t, values_of(t))
                t_next = t[-1] + step
            sweep, state = find_sweep(buffer, "a", timebase, settings, stimulus, state, wall, rate,
                                      hysteresis=hysteresis, level=level)
            shown.append((wall, sweep, state.label, state.single_complete, state.complete_sweep))
            if state.single_complete:
                break
        return shown, state

    def test_slow_sweep_is_held_until_complete_when_triggers_come_faster_than_a_sweep(self):
        # 1.07 kHz square wave (period 0.93 ms) at 1 ms/div: 9 ms post-trigger holds ~10 edges.
        # At 2 ms/s a sweep takes 5 s of wall time, so sweeps are drawn while in progress.
        period = 0.93e-3

        def square(t):
            return np.where((t % period) < period / 2, 5.0, 0.0)

        for settings, kwargs in ((TriggerSettings(source="ch1"), dict(level=2.5, hysteresis=0.1)),
                                 (TriggerSettings(), {})):
            stimulus = Stimulus(1 / period, ()) if settings.source == "sync" else Stimulus()
            shown, _ = self._feed(Timebase(1e-3), settings, stimulus, square, until=14.0, **kwargs)
            triggered = [(sweep, complete) for _, sweep, _, _, complete in shown
                         if sweep is not None and sweep.triggered]
            self.assertTrue(any(not sweep.complete for sweep, _ in triggered))
            self.assertTrue(any(sweep.complete for sweep, _ in triggered))
            for (a, _), (b, _) in zip(triggered, triggered[1:]):
                if not a.complete and b.t_ref != a.t_ref:
                    self.fail(f"{settings.source}: jumped from in-progress {a.t_ref} to {b.t_ref}")
                if b.t_ref != a.t_ref:
                    # A new sweep starts only after the shown one ended: no overlapping restarts.
                    self.assertGreaterEqual(b.t_ref, a.t1 - 1e-12)
            # While a later sweep is drawn, the newest complete sweep is there to measure.
            late = [(sweep, complete) for sweep, complete in triggered if not sweep.complete and sweep.t0 > 0.012]
            self.assertTrue(late)
            for sweep, complete in late:
                self.assertTrue(complete is not None and complete.complete)
                self.assertLess(complete.t_ref, sweep.t_ref)

    def _wobble(self, settings, stimulus, values_of, rate_of, *, span_div=1e-3, step=1e-5, chunk=0.5e-3,
                until=0.2, level=None, hysteresis=0.0):
        """Feed `chunk` of data per collect while the reported sim rate follows rate_of(k)."""
        timebase = Timebase(span_div)
        state = TriggerState()
        state.arm(0.0, None)
        buffer = SampleBuffer()
        wall, t_next, shown = 0.0, step, []
        k = 0
        while t_next < until:
            t = np.arange(t_next, t_next + chunk - 1e-15, step)
            fill(buffer, t, values_of(t))
            t_next = t[-1] + step
            rate = rate_of(k, timebase.span)
            k += 1
            wall += chunk / rate
            sweep, state = find_sweep(buffer, "a", timebase, settings, stimulus, state, wall, rate,
                                      hysteresis=hysteresis, level=level)
            shown.append((sweep, state.slow, buffer.last_time))
        return shown

    def _assert_never_abandoned(self, shown, context):
        triggered = [(sweep, last) for sweep, _, last in shown if sweep is not None and sweep.triggered]
        self.assertTrue(triggered, context)
        for (a, _), (b, last) in zip(triggered, triggered[1:]):
            self.assertGreaterEqual(b.t_ref, a.t_ref - 1e-15, f"{context}: jumped back {a.t_ref} -> {b.t_ref}")
            if not a.complete and b.t_ref != a.t_ref:
                # The in-progress sweep had to complete before anything replaced it.
                self.assertLessEqual(a.t1, last + 1e-12, f"{context}: abandoned in-progress {a.t_ref}")

    def test_rate_wobbling_across_slow_threshold_never_jumps_back_or_abandons_a_sweep(self):
        # Measured rates are noisy: around span/SLOW_SWEEP_WALL_S the slow flag used to flip,
        # and each fast frame swapped the in-progress sweep for the older complete one.
        period = 0.93e-3

        def square(t):
            return np.where((t % period) < period / 2, 5.0, 0.0)

        cases = (
            ("±10 % every collect", lambda k, span: span / sm.SLOW_SWEEP_WALL_S * (1.1 if k % 2 else 0.9)),
            ("30/37 ms/s", lambda k, span: 30e-3 if k % 2 else 37e-3),
            ("±10 % every 3 collects", lambda k, span: span / sm.SLOW_SWEEP_WALL_S * (1.1 if k // 3 % 2 else 0.9)),
            # Far beyond the hysteresis band both ways: holdoff alone must prevent the jumps.
            ("0.5x / 3x", lambda k, span: span / sm.SLOW_SWEEP_WALL_S * (3.0 if k // 2 % 2 else 0.5)),
        )
        for settings, kwargs in ((TriggerSettings(source="ch1"), dict(level=2.5, hysteresis=0.1)),
                                 (TriggerSettings(), {})):
            stimulus = Stimulus(1 / period, ()) if settings.source == "sync" else Stimulus()
            for name, rate_of in cases:
                context = f"{settings.source} {name}"
                shown = self._wobble(settings, stimulus, square, rate_of, **kwargs)
                self._assert_never_abandoned(shown, context)
                self.assertTrue(any(not sweep.complete for sweep, *_ in shown if sweep is not None), context)
        # Inside the hysteresis band the classification settles: no flips after the first.
        shown = self._wobble(TriggerSettings(), Stimulus(1 / period, ()), square, cases[0][1])
        flips = sum(1 for (_, a, _), (_, b, _) in zip(shown, shown[1:]) if a != b)
        self.assertLessEqual(flips, 1)

    def test_slow_classification_has_hysteresis(self):
        state = TriggerState()
        span = 3e-3
        threshold = span / sm.SLOW_SWEEP_WALL_S                 # rate where a sweep takes 0.3 s
        self.assertFalse(state.classify_slow(span, threshold * 1.01))
        self.assertTrue(state.classify_slow(span, threshold * 0.99))
        self.assertTrue(state.classify_slow(span, threshold * 1.9))   # 0.158 s: still slow
        self.assertFalse(state.classify_slow(span, threshold * 2.1))  # 0.143 s: fast again
        self.assertFalse(state.classify_slow(span, threshold * 1.5))  # 0.2 s: stays fast
        self.assertFalse(state.classify_slow(span, None))             # unknown rate (paused)
        self.assertFalse(state.slow)

    def test_fast_rate_never_replaces_in_progress_sweep_with_older_complete_one(self):
        buffer = self._sync_buffer(end=0.01)
        stimulus = Stimulus(1000.0, ())
        timebase = Timebase(5e-4)
        state = TriggerState()
        state.arm(0.0, None)
        slow, state = find_sweep(buffer, "a", timebase, TriggerSettings(), stimulus, state, 0.0, 1e-3)
        self.assertFalse(slow.complete)
        t = np.arange(1001, 1101) * 1e-5
        fill(buffer, t, np.cos(2 * np.pi * 1000 * t))
        # The rate jumps far above the threshold: keep drawing the same sweep until it ends.
        held, state = find_sweep(buffer, "a", timebase, TriggerSettings(), stimulus, state, 0.1, 1.0)
        self.assertEqual(held.t_ref, slow.t_ref)
        self.assertFalse(held.complete)
        self.assertLess(state.complete_sweep.t_ref, held.t_ref)
        # Pause (no rate) freezes what is on screen instead of swapping in the older sweep.
        paused, state = find_sweep(buffer, "a", timebase, TriggerSettings(), stimulus, state, 0.15, None,
                                   running=False)
        self.assertEqual((paused.t_ref, paused.complete, state.label), (slow.t_ref, False, "Stopped"))
        t = np.arange(1101, 1601) * 1e-5
        fill(buffer, t, np.cos(2 * np.pi * 1000 * t))
        done, state = find_sweep(buffer, "a", timebase, TriggerSettings(), stimulus, state, 0.2, 1.0)
        self.assertTrue(done.complete)
        self.assertGreaterEqual(done.t_ref, slow.t_ref)

    def test_fast_rate_shows_latest_complete_sweep_only(self):
        shown, _ = self._feed(Timebase(1e-3), TriggerSettings(), Stimulus(1000.0, ()),
                              lambda t: np.cos(2 * np.pi * 1000 * t), rate=0.2, until=1.0)
        sweeps = [sweep for _, sweep, *_ in shown if sweep is not None and sweep.triggered]
        self.assertTrue(sweeps)
        self.assertTrue(all(sweep.complete for sweep in sweeps))

    def test_single_completes_on_slow_sweeps_with_frequent_triggers(self):
        period = 0.93e-3

        def square(t):
            return np.where((t % period) < period / 2, 5.0, 0.0)

        settings = TriggerSettings(source="ch1", single_after=3e-3)
        shown, state = self._feed(Timebase(1e-3), settings, Stimulus(), square, until=14.0, level=2.5,
                                  hysteresis=0.1)
        self.assertTrue(state.single_complete)
        sweep = shown[-1][1]
        self.assertTrue(sweep.complete and sweep.triggered)
        self.assertEqual(state.label, "Single")
        # The first rising edge after 3 ms (edges at k·0.93 ms), not a later one.
        self.assertAlmostEqual(sweep.t_ref, 4 * period, delta=2e-5)
        for _, earlier, *_ in shown[:-1]:
            if earlier is not None and earlier.triggered:
                self.assertAlmostEqual(earlier.t_ref, sweep.t_ref, delta=2e-5)

    def test_single_picks_first_complete_sweep_when_several_arrive_in_one_collect(self):
        buffer = SampleBuffer()
        t = np.arange(1, 1601) * 1e-5
        fill(buffer, t, ((t % 1e-3) < 0.3e-3) & (t > 1e-3))
        settings = TriggerSettings(source="ch1", single_after=12e-3 - 1e-5)
        sweep, state = find_sweep(buffer, "a", Timebase(200e-6), settings, Stimulus(), TriggerState(), 0.0, 1.0,
                                  hysteresis=0.1, level=0.5)
        self.assertTrue(state.single_complete)
        # Edges at 12, 13, 14 ms all have complete sweeps by 16 ms; the first one wins.
        self.assertAlmostEqual(sweep.t_ref, 12e-3, delta=1.1e-5)
        # Paused afterwards, the captured sweep stays even though newer complete sweeps exist.
        settings.single_after = None
        again, state = find_sweep(buffer, "a", Timebase(200e-6), settings, Stimulus(), state, 1.0, None,
                                  hysteresis=0.1, level=0.5, running=False)
        self.assertEqual(again.t_ref, sweep.t_ref)
        self.assertEqual(state.label, "Single")
        state.arm(2.0, buffer.last_time)             # Run/Resume releases it
        latest, _ = find_sweep(buffer, "a", Timebase(200e-6), settings, Stimulus(), state, 2.0, None,
                               hysteresis=0.1, level=0.5, running=False)
        self.assertGreater(latest.t_ref, 13.5e-3)

    def test_edge_trigger_keeps_complete_candidates_with_hundreds_of_edges_per_sweep(self):
        # 10 kHz at 10 ms/div with 10 µs samples: ~900 edges per post-trigger window.
        buffer = SampleBuffer()
        t = np.arange(1, 35001) * 1e-5
        fill(buffer, t, np.where((t % 1e-4) < 0.5e-4, 1.0, 0.0))
        sweep, state = find_sweep(buffer, "a", Timebase(10e-3), TriggerSettings(source="ch1"), Stimulus(),
                                  TriggerState(), 0.0, 10.0, hysteresis=0.1, level=0.5)
        self.assertTrue(sweep.triggered and sweep.complete)
        self.assertGreater(len(state.triggers), 512)
        self.assertGreaterEqual(min(state.triggers), buffer.first_time)

    def test_single_arms_after_time_and_reports_completion(self):
        buffer = self._sync_buffer(end=0.005)
        stimulus = Stimulus(1000.0, ())
        settings = TriggerSettings(single_after=buffer.last_time)
        state = TriggerState()
        sweep, state = find_sweep(buffer, "a", Timebase(200e-6), settings, stimulus, state, 0.0, 1.0)
        self.assertFalse(state.single_complete)
        t = np.arange(501, 801) * 1e-5
        fill(buffer, t, np.cos(2 * np.pi * 1000 * t))
        sweep, state = find_sweep(buffer, "a", Timebase(200e-6), settings, stimulus, state, 0.1, 1.0)
        self.assertTrue(state.single_complete)
        self.assertEqual(state.label, "Single")
        self.assertGreater(sweep.t_ref, 0.005)
        self.assertTrue(sweep.complete)


class MeasurementTest(unittest.TestCase):
    def test_measure_sine_on_bias(self):
        t = np.arange(0, 2e-3 + 1e-12, 1e-5)
        v = 2.5 + 0.1 * np.sin(2 * np.pi * 1000 * t + 0.4)
        result = measure(t, v)
        self.assertAlmostEqual(result.vpp, 0.2, delta=0.2 * 2e-4)
        self.assertAlmostEqual(result.mean, 2.5, delta=1e-4)
        self.assertAlmostEqual(result.ac_rms, 0.1 / math.sqrt(2), delta=0.1 / math.sqrt(2) * 2e-3)
        self.assertAlmostEqual(result.frequency, 1000, delta=1)
        self.assertTrue(result.whole_periods)
        self.assertEqual(format_si(result.vpp, "V"), "200.0 mV")

    def test_measure_extremes_never_overshoot_sharp_corners(self):
        # A multivibrator-like square wave: flat stretches, edges that complete within a sample,
        # and an RC recovery. Parabolic interpolation must not invent overshoot at the corners.
        t = np.arange(0, 4e-3, 1e-5)
        phase = (t % 0.93e-3) / 0.93e-3
        square = np.where(phase < 0.5, 4.281, 0.0)
        recovery = np.where(phase < 0.5, 4.95 - 4.9 * np.exp(-phase / 0.05), 0.021 + 0.0 * phase)
        for v in (square, square + 1e-4 * np.sin(2 * np.pi * 37e3 * t), recovery):
            result = measure(t, v)
            self.assertGreaterEqual(result.vmin, v.min() - 1e-12)
            self.assertLessEqual(result.vmax, v.max() + 1e-12)
            self.assertAlmostEqual(result.vpp, v.max() - v.min(), delta=1e-3)

    def test_measure_flat_and_solver_wobble_report_flat_without_frequency(self):
        t = np.arange(0, 1e-3, 1e-6)
        v = 2.5 + 2e-10 * np.sin(2 * np.pi * 5e3 * t)
        result = measure(t, v)
        self.assertTrue(result.flat)
        self.assertIsNone(result.frequency)
        self.assertAlmostEqual(result.mean, 2.5, places=9)

    def test_measure_uses_whole_periods_for_mean_and_rms(self):
        t = np.arange(0, 2.6e-3, 1e-5)
        v = np.sin(2 * np.pi * 1000 * t)
        result = measure(t, v)
        self.assertTrue(result.whole_periods)
        self.assertAlmostEqual(result.mean, 0.0, delta=2e-3)
        naive = float(np.mean(v))
        self.assertGreater(abs(naive), abs(result.mean))
        self.assertAlmostEqual(result.rms, 1 / math.sqrt(2), delta=2e-3)
        partial = measure(t[:50], v[:50])
        self.assertFalse(partial.whole_periods)

    def test_default_timebase_shows_two_to_five_periods(self):
        self.assertEqual(default_timebase(Stimulus(1000.0)), 200e-6)
        self.assertEqual(default_timebase(Stimulus(60.0)), 5e-3)
        self.assertEqual(default_timebase(Stimulus(100.0)), 2e-3)
        self.assertEqual(default_timebase(Stimulus(None, ((0, 1e-9, 1e-9, 0.5e-3, 1e-3, 0, 5),))), 200e-6)
        self.assertEqual(default_timebase(Stimulus()), sm.DC_DEFAULT_DIV)
        for f in (1.0, 60.0, 440.0, 1e3, 37e3, 1e6):
            span = 10 * default_timebase(Stimulus(f))
            self.assertTrue(2 <= span * f <= 5, f)

    def test_autoset_timebase_from_measured_period_for_dc_only(self):
        t = np.arange(0, 20e-3, 5e-6)
        square = np.where((t % 0.93e-3) < 0.465e-3, 5.0, 0.2)
        self.assertEqual(autoset_timebase(Stimulus(), t, square), 200e-6)
        self.assertEqual(autoset_timebase(Stimulus(), t, np.full(len(t), 3.0)), sm.DC_DEFAULT_DIV)
        self.assertEqual(autoset_timebase(Stimulus(1000.0), t, square), 200e-6)

    def test_vertical_fit_snaps_offset_to_division_and_flat_signal_centres_on_level(self):
        scale = VerticalScale()
        t = np.linspace(0, 1e-3, 100)
        scale.fit(2.5 + 0.1 * np.sin(2 * np.pi * 1e3 * t), force=True)
        self.assertEqual(scale.volts_per_div, 0.05)
        self.assertAlmostEqual(scale.offset, 2.5)
        flat = VerticalScale()
        flat.fit([-2.0, -2.0], force=True)
        self.assertEqual(flat.volts_per_div, 0.5)
        self.assertEqual(flat.offset, -2.0)
        self.assertEqual(flat.bounds(), (-4.0, 0.0))

    def test_vertical_fit_floor_never_zooms_into_solver_wobble(self):
        scale = VerticalScale()
        t = np.linspace(0, 1e-3, 100)
        scale.fit(2.5 + 2e-10 * np.sin(2 * np.pi * 1e3 * t), force=True)
        self.assertGreaterEqual(scale.volts_per_div, 0.1)
        tiny = VerticalScale()
        tiny.fit(2.5 + 2e-5 * np.sin(2 * np.pi * 1e3 * t), force=True)
        self.assertGreaterEqual(tiny.volts_per_div, nice_125(max(sm.AUTO_FLOOR_V, 2.5e-6)))

    def test_vertical_fit_hysteresis_keeps_scale_for_small_changes(self):
        scale = VerticalScale()
        t = np.linspace(0, 1e-3, 100)
        wave = np.sin(2 * np.pi * 1e3 * t)
        scale.fit(wave, force=True)
        before = (scale.volts_per_div, scale.offset)
        self.assertFalse(scale.fit(wave * 1.05))
        self.assertFalse(scale.fit(wave * 0.9 + 0.05))
        self.assertEqual((scale.volts_per_div, scale.offset), before)
        self.assertTrue(scale.fit(wave * 10))
        self.assertTrue(scale.fit(wave * 0.01))

    def test_vertical_bounds_stay_finite_for_extreme_values(self):
        for values in ([-1e308, 1e308], [1e20, 1e20], [0.0], [5e-324, 1e-320]):
            scale = VerticalScale()
            scale.fit(values, force=True)
            low, high = scale.bounds()
            self.assertTrue(math.isfinite(low) and math.isfinite(high), values)
            self.assertLess(low, high)
        weird = VerticalScale(volts_per_div=1e-300, offset=1e300)
        low, high = weird.bounds()
        self.assertLess(low, high)

    def test_relate_gain_and_phase_by_dft_and_by_rms(self):
        t = np.arange(0, 3e-3, 1e-5)
        b = np.sin(2 * np.pi * 1000 * t)
        a = 2 * np.sin(2 * np.pi * 1000 * t - np.pi / 2)
        result = relate(t, a, b, 1000.0)
        self.assertEqual(result.method, "dft")
        self.assertAlmostEqual(result.ratio, 2.0, places=3)
        self.assertAlmostEqual(result.db, 6.0206, places=3)
        self.assertAlmostEqual(result.phase_deg, -90.0, delta=0.1)
        rms = relate(t, a, b)
        self.assertEqual(rms.method, "rms")
        self.assertAlmostEqual(rms.ratio, 2.0, delta=0.02)
        self.assertAlmostEqual(rms.phase_deg, -90.0, delta=1.0)
        self.assertEqual(relate(t, a, np.full(len(t), 1.0), 1000.0).method, "none")

    def test_relate_ignores_unequal_dc_bias_on_any_sample_grid(self):
        # CH1 = 2.5 V bias + 100 mV, CH2 = −1.2 V bias + 200 mV leading by 40°: ×0.5 ∠ −40°.
        # Steps that do not divide the period (7 µs, 13.7 µs) and every fractional offset of
        # the grid must not leak the biases into the single DFT bin.
        f = 1000.0
        for step in (1e-5, 7e-6, 13.7e-6):
            for shift in np.linspace(0, 0.9, 10):
                t = 0.0123 + (np.arange(int(4e-3 / step)) + shift) * step
                a = 2.5 + 0.1 * np.cos(2 * np.pi * f * t)
                b = -1.2 + 0.2 * np.cos(2 * np.pi * f * t + np.radians(40))
                result = relate(t, a, b, f)
                self.assertEqual(result.method, "dft")
                self.assertAlmostEqual(result.ratio, 0.5, delta=0.5e-4, msg=(step, shift))
                self.assertAlmostEqual(result.phase_deg, -40.0, delta=0.01, msg=(step, shift))
        # Float-accumulated sample times (as the solver produces), 30+ ms into the run.
        times, now = [], 0.0
        for _ in range(4000):
            now += 1e-5
            times.append(now)
        t = np.array(times[-200:])
        inverted = relate(t, 2.5 - 0.1 * np.cos(2 * np.pi * f * t), 0.1 * np.cos(2 * np.pi * f * t), f)
        self.assertAlmostEqual(inverted.ratio, 1.0, delta=1e-4)
        self.assertAlmostEqual(abs(inverted.phase_deg), 180.0, delta=0.01)


class StepAndStimulusTest(unittest.TestCase):
    def test_auto_step_rules_for_ac_pulse_dc_and_timebase_cap(self):
        ac = Stimulus(1000.0)
        self.assertAlmostEqual(auto_step(ac, Timebase(default_timebase(ac)))[0], 1e-5)
        self.assertAlmostEqual(auto_step(Stimulus(100.0), Timebase(2e-3))[0], 1e-4)
        self.assertAlmostEqual(auto_step(Stimulus(1e6), Timebase(200e-9))[0], 1e-8)
        self.assertAlmostEqual(auto_step(ac, Timebase(20e-6))[0], 1e-6)          # span/200 cap
        self.assertAlmostEqual(auto_step(Stimulus(), Timebase(1e-3))[0], 1e-5)   # DC default
        pulse = Stimulus(None, ((0, 1e-4, 1e-4, 0.4e-3, 1e-3, 0, 5),))
        self.assertAlmostEqual(auto_step(pulse, Timebase(200e-6))[0], 5e-6)

    def test_pulse_auto_step_has_span_floor_for_nanosecond_edges(self):
        pulse = Stimulus(None, ((0, 1e-9, 1e-9, 0.5e-3, 1e-3, 0, 5),))
        timebase = Timebase(default_timebase(pulse))
        step, notes = auto_step(pulse, timebase)
        self.assertGreaterEqual(step, timebase.span / 2000 * (1 - 1e-12))
        self.assertAlmostEqual(step, 1e-6)
        self.assertTrue(any("edges faster than step" in note for note in notes))

    def test_slow_sweep_note_for_long_dc_timebase(self):
        step, notes = auto_step(Stimulus(), Timebase(1.0))
        self.assertTrue(any("each sweep needs" in note for note in notes), notes)
        _, quick = auto_step(Stimulus(), Timebase(1e-3))
        self.assertFalse(quick)

    def test_stimulus_signature_ignores_phase_and_order_but_not_frequency_or_pulse_timing(self):
        a = Stimulus(1000.0, ((0, 1, 1, 2, 5, 0, 5),))
        self.assertEqual(a.signature(), a.with_phase(1.2).signature())
        self.assertEqual(a.signature(), Stimulus(1000.0, ((0, 1, 1, 2, 5, -1, 9),)).signature())
        self.assertNotEqual(a.signature(), Stimulus(1001.0, a.pulses).signature())
        self.assertNotEqual(a.signature(), Stimulus(1000.0, ((0, 1, 1, 2, 6, 0, 5),)).signature())
        left = compile_circuit("V1(pulse(0, 5, 0, 1u, 1u, 1m, 2m)) between(a,0);\n"
                               "V2(pulse(0, 5, 1m, 1u, 1u, 1m, 4m)) between(b,0);\nR1(1k) between(a,b);")
        right = compile_circuit("V2(pulse(0, 5, 1m, 1u, 1u, 1m, 4m)) between(b,0);\n"
                                "V1(pulse(0, 5, 0, 1u, 1u, 1m, 2m)) between(a,0);\nR1(1k) between(a,b);")
        self.assertEqual(stimulus_from_circuit(left).signature(), stimulus_from_circuit(right).signature())

    def test_stimulus_from_circuit_ignores_dc_only_sources_with_value(self):
        breadboard = load_example("examples/advanced/synth/breadboard.ckt")
        stimulus = stimulus_from_circuit(breadboard)
        self.assertEqual(stimulus.frequency, 1000.0)
        self.assertTrue(stimulus.driven)
        dc = compile_circuit("V1(5) between(vin,0);\nR1(1k) between(vin,out);\nC1(1u) between(out,0);")
        self.assertFalse(stimulus_from_circuit(dc).driven)
        mixed_rail_only = compile_circuit("f=1k;\nV1(0 Vrms) between(vin,0);\nR1(1k) between(vin,out);")
        self.assertIsNone(stimulus_from_circuit(mixed_rail_only).frequency)

    def test_stimulus_from_circuit_matches_time_domain_on_shipped_examples(self):
        for relative in ("examples/advanced/synth/breadboard.ckt", "examples/stateful_analog.ckt",
                         "examples/advanced/schematics/03_active_crossover.ckt",
                         "examples/advanced/schematics/NoiseAttenuated.ckt",
                         "examples/advanced/schematics/05_transistor_multivibrator.ckt", "examples/diodes.ckt"):
            with self.subTest(relative=relative):
                circuit = load_example(relative)
                stimulus = stimulus_from_circuit(circuit)
                simulation = TimeDomain(circuit, 1e-5)
                pulses = tuple(sorted((p.delay, p.rise, p.fall, p.width, p.period, p.low, p.high)
                                      for p in simulation.pulses.values()))
                self.assertEqual(stimulus.pulses, pulses)
                driven = any(peak != 0 for peak in simulation.ac_voltage.values()) or \
                    any(peak != 0 for peak in simulation.ac_current.values()) or bool(pulses)
                self.assertEqual(stimulus.driven, driven)

    def test_default_ch1_on_shipped_examples(self):
        expected = {
            "examples/advanced/synth/breadboard.ckt": "amp_left",
            "examples/lab9chip.ckt": "output",
            "examples/diodes.ckt": "regulated",
            "examples/advanced/schematics/03_active_crossover.ckt": "low",
        }
        for relative, net in expected.items():
            with self.subTest(relative=relative):
                circuit = load_example(relative)
                self.assertEqual(default_channels(circuit)[0], net)
        noise = load_example("examples/advanced/schematics/NoiseAttenuated.ckt")
        self.assertNotIn("@g1_1", visible_nodes(noise))
        self.assertIn("@g1_1", visible_nodes(noise, True))

    def test_default_ch2_and_differential_probe_enable_math(self):
        breadboard = load_example("examples/advanced/synth/breadboard.ckt")
        self.assertEqual(default_channels(breadboard)[1:], ("daisy_audio_out1", None))
        crossover = load_example("examples/advanced/schematics/03_active_crossover.ckt")
        self.assertEqual(default_channels(crossover)[:2], ("low", "input"))
        differential = compile_circuit("f=1k;\nV1(1 Vrms) between(vin,0);\nR1(1k) between(vin,a);\n"
                                       "R2(1k) between(a,b);\nR3(1k) between(b,0);\nmeasure = V a b;")
        self.assertEqual(default_channels(differential), ("a", "b", "a-b"))


class GeometryTest(unittest.TestCase):
    def test_vertical_fit_stacks_two_channels(self):
        t = np.linspace(0, 2e-3, 200)
        ch1, ch2 = VerticalScale(), VerticalScale()
        ch1.fit(2.5 + 0.1 * np.sin(2 * np.pi * 1e3 * t), slot_divs=sm.STACK_FIT_DIVS, position_div=2.0,
                slot_half=2.0, force=True)
        ch2.fit(0.1 * np.sin(2 * np.pi * 1e3 * t), slot_divs=sm.STACK_FIT_DIVS, position_div=-2.0,
                slot_half=2.0, force=True)
        self.assertEqual(ch1.volts_per_div, 0.1)
        self.assertEqual(ch1.offset, 2.5)
        for scale, centre, values in ((ch1, 2.0, 2.5 + 0.1 * np.sin(2 * np.pi * 1e3 * t)),
                                      (ch2, -2.0, 0.1 * np.sin(2 * np.pi * 1e3 * t))):
            divisions = scale.to_div(values)
            self.assertTrue(np.all(np.abs(divisions - centre) <= 2.0))

    def test_stacked_fit_keeps_every_trace_inside_its_half(self):
        rng = np.random.default_rng(7)
        for _ in range(600):
            centre, half = rng.uniform(-5, 5), rng.uniform(0.005, 2)
            values = np.array([centre - half, centre + half])
            for position in (2.0, -2.0):
                scale = VerticalScale()
                scale.fit(values, slot_divs=sm.STACK_FIT_DIVS, position_div=position, slot_half=2.0, force=True)
                divisions = scale.to_div(values) - position
                self.assertTrue(np.all(np.abs(divisions) <= 2.0 + 1e-9), (values, scale))
                # A fresh fit is stable: the hysteresis check accepts it.
                self.assertFalse(scale.fit(values, slot_divs=sm.STACK_FIT_DIVS, position_div=position,
                                           slot_half=2.0))
        # The reviewed case: −3.55…−1.95 V on CH1 used to reach +4.1 div (off the top).
        scale = VerticalScale()
        scale.fit([-3.55, -1.95], slot_divs=sm.STACK_FIT_DIVS, position_div=2.0, slot_half=2.0, force=True)
        self.assertLessEqual(scale.to_div(-1.95), 4.0)
        self.assertGreaterEqual(scale.to_div(-3.55), 0.0)

    def test_hover_time_readout_resolves_late_absolute_views(self):
        page = Sweep(t_ref=12.3456, t0=12.3456, t1=12.3476, complete=True, triggered=False, absolute=True)
        texts = [sm.time_readout(page, 2e-4, page.t0 + f * page.span, 2) for f in (0.1, 0.5, 0.9)]
        self.assertEqual(len(set(texts)), 3, texts)
        late = Sweep(t_ref=0.5004, t0=0.5004, t1=0.50042, complete=True, triggered=False, absolute=True)
        texts = [sm.time_readout(late, 2e-6, late.t0 + f * late.span, 2) for f in (0.1, 0.5, 0.9)]
        self.assertEqual(len(set(texts)), 3, texts)
        trig = Sweep(t_ref=0.01, t0=0.0098, t1=0.0118, complete=True, triggered=True, absolute=False)
        self.assertEqual(sm.time_readout(trig, 2e-4, 0.0108, 2), "+0.800 ms")
        self.assertEqual(sm.time_readout(trig, 2e-4, 0.0099, 2), f"{sm.MINUS}0.100 ms")

    def test_decimate_minmax_preserves_extremes_per_column(self):
        t = np.linspace(0, 1, 100001)
        v = np.sin(2 * np.pi * 7 * t)
        v[50000] = 5.0
        cols, lo, hi, (first, last) = decimate_minmax(t, v, 0, 1, 100)
        self.assertEqual(len(cols), 100)
        self.assertAlmostEqual(hi.max(), 5.0)
        self.assertAlmostEqual(lo.min(), v.min())
        self.assertEqual(first[0], v[0])

    def test_clip_segment_preserves_slope_at_viewport_edge(self):
        rect = (0.0, 0.0, 300.0, 200.0)
        # A steep edge from inside to far below: the clip must follow the true slope.
        clipped = clip_segment(100.0, 100.0, 140.0, 400.0, rect)
        self.assertIsNotNone(clipped)
        x0, y0, x1, y1 = clipped
        self.assertEqual((x0, y0), (100.0, 100.0))
        self.assertAlmostEqual(y1, 200.0)
        self.assertAlmostEqual(x1, 113.333333, places=4)
        self.assertIsNone(clip_segment(-10, -10, -5, -20, rect))
        scale = VerticalScale(volts_per_div=0.1, offset=0.0)
        t = np.array([0.0, 1.0])
        v = np.array([0.0, 10.0])
        paths = trace_points(t, v, 0.0, 1.0, scale, (0.0, 0.0, 1000.0, 800.0))
        self.assertEqual(len(paths), 1)
        crossing = paths[0][-1]
        # y reaches the top edge (+4 div = 0.4 V) at t = 0.04 → x = 40 px of 1000.
        self.assertAlmostEqual(crossing[1], 0.0)
        self.assertAlmostEqual(crossing[0], 40.0, delta=1.0)

    def test_non_finite_samples_break_the_polyline(self):
        scale = VerticalScale(volts_per_div=1.0)
        t = np.arange(10.0)
        v = np.array([0, 1, 0, np.nan, 0, 1, 0, 1, 0, 1], dtype=float)
        paths = trace_points(t, v, 0, 9, scale, (0, 0, 900, 800))
        self.assertEqual(len(paths), 2)
        self.assertTrue(all(np.isfinite(p).all() for p in paths))
        dense_t = np.linspace(0, 1, 20001)
        dense_v = np.sin(dense_t * 50)
        dense_v[10000:10050] = np.nan
        paths = trace_points(dense_t, dense_v, 0, 1, scale, (0, 0, 300, 800))
        self.assertEqual(len(paths), 2)


# --------------------------------------------------------------------------- budget controller

# Frame-tick gaps in ms of a running, visible scope (16 ms Qt.PreciseTimer, Windows 11), recorded
# with a fixed batch budget so that they do not depend on the controller under test:
#   FINE_TIMER_GAPS           QEventLoop.exec() in a process Windows does not throttle, as the
#                             application is; 12 ms budget, idle GUI.
#   COARSE_TIMER_GAPS         the same loop in a process Windows throttles (10 ms timer granularity,
#                             slow cores): short and long gaps in turn and a 42 ms spike, mean 16 ms.
#   QWAIT_THROTTLED_GAPS      QTest.qWait in a throttled process: events are served every 10 ms or
#                             so and ticks are dropped; the mean gap is 19 ms with nothing in the way.
#   LOADED_GAPS               as FINE, while a main-thread timer keeps the GUI busy 10 ms in every 20.
#   LOADED_SMALL_BUDGET_GAPS  the same load with a 2 ms budget: the ticks are on time again, so the
#                             lateness in LOADED_GAPS is the worker's doing.
FINE_TIMER_GAPS = (
    17.6, 14.4, 17.2, 15.0, 16.8, 14.6, 17.2, 15.4, 17.9, 13.5, 17.6, 14.4, 17.9, 14.7, 17.0, 15.1, 17.5, 14.4,
    17.4, 14.1, 17.4, 14.7, 18.7, 13.3, 18.0, 14.6, 17.7, 14.3, 17.3, 14.6, 17.7, 13.9, 17.1, 14.8, 18.9, 13.2,
    17.2, 14.6, 17.7, 14.1, 16.9, 15.1, 17.4, 16.2, 17.9, 13.1, 16.9, 14.5, 17.3, 15.2, 16.5, 15.5, 16.8, 15.4,
    17.5, 13.9, 17.4, 14.5, 18.6, 13.4, 17.2, 14.8, 17.1, 15.0, 16.9, 15.4, 17.3, 14.7, 17.7, 13.9, 17.0, 14.9,
    17.2, 14.8, 17.7, 14.9, 17.8, 14.2, 17.2, 14.8, 17.3, 14.1, 17.9, 14.2, 17.2, 14.8, 18.1, 14.3, 17.2, 14.7,
    17.2, 14.9, 16.9, 14.7, 17.8, 14.8, 16.9, 15.1, 17.4, 14.1,
)
COARSE_TIMER_GAPS = (
    10.7, 20.4, 9.9, 20.2, 20.4, 19.5, 11.0, 15.5, 14.7, 20.3, 10.2, 20.4, 10.2, 20.5, 9.5, 20.1, 20.2, 10.9,
    19.5, 10.3, 20.2, 20.2, 10.2, 20.2, 10.5, 20.2, 10.4, 20.2, 20.4, 16.0, 14.4, 22.4, 9.8, 19.1, 10.7, 10.2,
    21.3, 19.0, 19.4, 11.4, 19.6, 11.2, 17.7, 12.9, 20.4, 9.9, 20.3, 10.5, 20.2, 10.4, 20.2, 20.1, 15.1, 15.4,
    14.5, 15.9, 19.9, 10.3, 20.3, 10.2, 20.1, 10.3, 42.1, 9.7, 18.8, 10.1, 24.5, 6.1, 20.4, 20.3, 20.9, 10.0,
    17.6, 12.7, 16.2, 14.5, 19.8, 10.0, 20.3, 17.8, 12.6, 20.2, 10.3, 20.0, 10.2, 20.2, 10.1, 20.5, 20.2, 14.4,
    16.2, 13.7, 16.5, 14.6, 15.8, 20.1, 10.2, 20.2, 10.0, 19.8, 20.1, 17.5, 13.2, 13.6, 16.7, 16.1, 14.4, 20.2,
    10.1, 20.0, 10.3, 20.3, 20.2, 11.5, 19.0, 13.7, 16.5, 15.7, 15.7, 20.0, 10.0, 20.1, 14.6, 15.7, 15.5,
)
QWAIT_THROTTLED_GAPS = (
    20.6, 10.8, 21.4, 15.5, 20.2, 4.2, 15.9, 21.9, 20.5, 19.9, 23.0, 13.2, 23.5, 12.4, 16.3, 21.6, 29.2, 22.1,
    23.2, 14.9, 15.1, 14.5, 19.1, 18.1, 17.5, 20.9, 18.6, 19.9, 21.0, 17.5, 2.0, 23.7, 13.3, 17.8, 14.2, 15.8,
    25.5, 25.3, 17.2, 21.4, 19.8, 30.6, 25.5, 8.9, 16.7, 19.4, 22.4, 12.6, 17.7, 21.2, 17.2, 20.2, 21.4, 18.9,
    29.6, 21.8, 19.5, 20.8, 20.1, 4.3, 20.6, 15.8, 23.3, 18.5, 19.6, 19.4, 21.3, 20.7, 22.3, 15.1, 17.0, 15.1,
    21.9, 19.9, 21.6, 20.4, 19.4, 29.4, 20.3, 23.8, 17.8, 16.9, 11.7, 24.1, 17.5, 4.2, 18.0, 15.7, 18.4, 17.8,
    16.5, 26.4, 22.3, 15.9, 22.9, 21.4, 15.2, 21.0, 21.8, 26.8, 24.3, 18.1, 25.6, 17.4, 21.7, 21.2, 16.6, 19.5,
    19.4, 22.0, 21.8, 15.2, 2.8, 24.0, 12.1, 32.4, 23.5, 19.5, 23.7, 15.2, 26.9, 3.6, 20.0, 14.9, 19.5, 16.2,
    27.4, 17.2, 18.2, 20.5, 23.8, 12.5, 14.1, 21.2, 18.6, 20.2, 46.0, 10.6, 13.3, 23.7, 18.9, 26.0, 16.2, 19.7,
    19.4, 26.2, 4.4, 22.1, 18.4, 20.9,
)
LOADED_GAPS = (
    25.1, 2.4, 24.2, 17.8, 20.2, 19.3, 25.3, 24.7, 25.7, 14.1, 20.9, 30.7, 26.3, 24.0, 28.2, 19.2, 22.1, 17.8,
    24.2, 25.3, 24.2, 24.7, 26.7, 23.1, 14.9, 10.2, 23.6, 17.8, 18.7, 30.9, 27.8, 14.2, 24.4, 32.5, 28.2, 17.9,
    25.2, 16.3, 20.3, 31.4, 29.0, 17.9, 24.4, 26.3, 24.6, 17.4, 25.4, 18.2, 19.3, 21.5, 19.6, 19.7, 19.6, 19.4,
    19.8, 20.8, 19.8, 19.9, 22.4, 20.5, 20.1, 21.7, 24.2, 15.3, 18.7, 19.0, 28.4, 14.8, 18.3, 20.0, 29.0, 14.7,
    18.9, 32.1, 14.4, 14.8, 22.8, 24.1, 23.1, 22.4, 17.2, 18.3, 25.1, 24.6, 25.2, 24.3, 25.5, 19.1, 13.8, 21.2,
    2.0, 34.9, 28.1, 20.2, 21.8, 19.5, 25.8, 19.3, 20.0, 20.1, 30.5, 26.9, 17.2, 19.3, 20.7, 19.1, 20.7, 18.5,
    21.2, 19.1, 20.2, 20.7, 21.3, 18.3, 20.8, 19.0, 20.4, 19.2, 20.8, 23.8, 23.3, 16.7, 16.9, 18.5, 19.4,
)
LOADED_SMALL_BUDGET_GAPS = (
    29.9, 15.4, 17.9, 8.5, 10.5, 19.1, 14.6, 20.0, 8.0, 16.4, 18.9, 16.0, 20.4, 8.5, 15.8, 19.2, 16.9, 20.3, 8.1,
    16.2, 19.5, 16.6, 20.7, 6.7, 16.2, 19.3, 15.9, 20.9, 7.8, 16.6, 22.6, 12.3, 20.0, 8.4, 16.2, 18.3, 17.7, 19.5,
    7.7, 16.1, 19.4, 17.1, 19.0, 9.0, 16.2, 20.3, 16.9, 19.0, 7.9, 16.1, 19.7, 15.6, 19.8, 8.4, 16.2, 19.5, 16.2,
    19.4, 8.6, 16.2, 19.4, 16.7, 19.5, 8.8, 16.0, 21.9, 15.6, 19.6, 6.4, 16.1, 20.4, 15.2, 19.8, 8.7, 16.1, 19.5,
    15.6, 20.1, 8.6, 16.2, 19.6, 16.0, 19.4, 9.3, 15.5, 18.7, 18.8, 18.9, 7.9, 15.9, 19.6, 16.3, 19.1, 8.9, 16.2,
    19.4, 16.5, 19.1, 9.0, 16.0, 18.6, 17.3, 20.2, 7.6, 15.9, 22.3, 14.8, 18.4, 8.7, 16.4, 17.9, 17.9, 19.7, 7.6,
    16.2, 18.7, 17.0, 20.1, 9.1, 16.2, 19.6, 15.4, 21.3, 7.6, 15.8,
)


def replay(controller, gaps_ms, repeat=1):
    return [controller.next_budget(True, gap / 1e3, sm.FRAME_INTERVAL_MS / 1e3) for _ in range(repeat) for gap in gaps_ms]


class BudgetControllerTest(unittest.TestCase):
    FULL, FLOOR = sm.BATCH_BUDGET_S, sm.MIN_BATCH_BUDGET_S

    def test_hidden_scope_gets_the_throttle_budget_and_is_not_judged(self):
        controller = BudgetController()
        self.assertEqual(controller.next_budget(False, 0.5, 0.1), sm.HIDDEN_BATCH_BUDGET_S)
        self.assertEqual((controller.budget, controller.lateness), (self.FULL, 0.0))
        self.assertEqual(controller.next_budget(True, 0.016, 0.016), self.FULL)

    def test_ordinary_timer_gaps_keep_the_full_budget(self):
        for gaps in (FINE_TIMER_GAPS, COARSE_TIMER_GAPS, LOADED_SMALL_BUDGET_GAPS):
            self.assertEqual(min(replay(BudgetController(), gaps, repeat=8)), self.FULL)

    def test_lone_stall_is_not_lasting_lateness(self):
        controller = BudgetController()
        budgets = replay(controller, FINE_TIMER_GAPS) + replay(controller, (150.0,)) + replay(controller, FINE_TIMER_GAPS)
        self.assertEqual(min(budgets), self.FULL)

    def test_timer_that_is_late_by_itself_does_not_pin_the_budget(self):
        # The old controller (lateness against the nominal interval alone) sat at the floor for
        # 94% of this replay. Lateness that stays when the budget is at the floor is the timer's.
        count = len(QWAIT_THROTTLED_GAPS)
        budgets = replay(BudgetController(), QWAIT_THROTTLED_GAPS, repeat=8)
        self.assertLess(min(budgets[:count]), self.FULL)                 # it does take a look
        at_floor = "".join("f" if budget <= self.FLOOR else "." for budget in budgets)
        self.assertNotIn("f" * 40, at_floor)
        self.assertIn(self.FULL, budgets[count:2 * count])               # full again within 3 s more
        settled = budgets[2 * count:]
        self.assertGreater(sum(settled) / len(settled), 0.85 * self.FULL)
        self.assertGreater(sum(budget >= 0.75 * self.FULL for budget in settled), 0.85 * len(settled))

    def test_sustained_lateness_shrinks_the_budget_within_half_a_second(self):
        controller = BudgetController()
        replay(controller, FINE_TIMER_GAPS)
        budgets = replay(controller, LOADED_GAPS[:25])
        self.assertLess(budgets[-1], 0.5 * self.FULL)
        self.assertGreaterEqual(min(budgets), self.FLOOR)

    def test_budget_stays_backed_off_while_the_worker_is_the_cause_and_recovers(self):
        # Closed loop: each tick's gap lies between the two recordings made under the same GUI
        # load, as far towards the 12 ms one as the controller's own budget is.
        controller = BudgetController()
        self.assertEqual(min(replay(controller, FINE_TIMER_GAPS)), self.FULL)
        budget, under_load = controller.budget, []
        for _ in range(3):
            for small, full in zip(LOADED_SMALL_BUDGET_GAPS, LOADED_GAPS):
                share = (budget - self.FLOOR) / (self.FULL - self.FLOOR)
                budget = controller.next_budget(True, (small + share * (full - small)) / 1e3, 0.016)
                under_load.append(budget)
        self.assertLess(under_load[30], 0.6 * self.FULL)                 # within half a second
        self.assertLess(max(under_load[30:]), 0.75 * self.FULL)          # and it stays down
        self.assertLess(sum(under_load[30:]) / len(under_load[30:]), 0.5 * self.FULL)
        after = replay(controller, FINE_TIMER_GAPS, repeat=2)
        self.assertEqual(after[60], self.FULL)                           # one second later
        self.assertEqual(min(after[60:]), self.FULL)


if __name__ == "__main__":
    unittest.main()
