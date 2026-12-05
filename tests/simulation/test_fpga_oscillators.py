"""The Osc.ckt building blocks: tick rate, pitch, shapes, level, FM and sync."""

from pathlib import Path
import unittest

from circuitlab.math.digital import DigitalSimulation


EXAMPLES = Path(__file__).resolve().parents[2] / "examples/advanced/FPGAOSC"
STEP_PER_HZ = 2 ** 32 / 48000


def design(body):
    return DigitalSimulation('include("Osc.ckt");\n' + body, path=EXAMPLES / "test.ckt")


def bipolar_scale(sample, level):
    distance = abs(sample - 32768)
    scaled = distance if level == 255 else distance * level >> 8
    return 32768 + scaled if sample >= 32768 else 32768 - scaled


class OscillatorBlocksTest(unittest.TestCase):
    def test_tick_averages_exactly_48k_from_50mhz(self):
        sim = design("main { CLK, RESET = input; TICK = output; OscTick48k(CLK, RESET, TICK); }")
        ticks = []
        for cycle in range(31250):  # 31,250 clocks * 48,000 / 50 MHz = 30 ticks
            sim.step()
            if sim.values["TICK"]:
                ticks.append(cycle)
        self.assertEqual(len(ticks), 30)
        self.assertEqual({b - a for a, b in zip(ticks, ticks[1:])}, {1041, 1042})

    def test_hz_to_step_rounds_and_stops_at_24khz(self):
        sim = design("main { HZ[16] = input; STEP[32] = output; OscHz48k(HZ, STEP); }")
        for hz in (0, 1, 27, 440, 1000, 20000, 24000):
            sim.set_input("HZ", hz)
            self.assertEqual(sim.values["STEP"], round(hz * STEP_PER_HZ), hz)
        sim.set_input("HZ", 65535)
        self.assertEqual(sim.values["STEP"], round(24000 * STEP_PER_HZ))

    def test_note_numbers_follow_equal_temperament_from_a440(self):
        sim = design('''main { NOTE[7] = input; HZ[16] = input; STEP[32], HZ_STEP[32] = output;
            OscNote48k(NOTE, STEP); OscHz48k(HZ, HZ_STEP); }''')
        steps = []
        for note in range(128):
            sim.set_input("NOTE", note)
            steps.append(sim.values["STEP"])
            self.assertEqual(steps[-1], round(440 * 2 ** ((note - 69) / 12) * STEP_PER_HZ), note)
        sim.set_input("HZ", 440)
        self.assertEqual(steps[69], sim.values["HZ_STEP"])
        for note in range(116):
            self.assertLessEqual(abs(steps[note + 12] - 2 * steps[note]), 1, note)

    def test_shapes_match_the_waveform_chips_and_pulse_width(self):
        sim = design('''main {
            PHASE[32] = input; SHAPE[3] = input; WIDTH[8] = input;
            OUT[16], SINE[16], TRI[16], SAW[16], STAIR[16], RECT[16] = output;
            OscShape(PHASE, SHAPE, WIDTH, OUT);
            SineWave(PHASE, SINE); TriangleWave(PHASE, TRI); SawWave(PHASE, SAW);
            StairWave(PHASE, STAIR); RectifiedSineWave(PHASE, RECT);
        }''')
        references = {0: "SINE", 1: "TRI", 2: "SAW", 4: "STAIR", 5: "RECT"}
        sim.set_input("WIDTH", 64)
        for phase in (0, 1 << 24, 0x3FFFFFFF, 0x40000000, 0x7FFFFFFF, 0x80000000, 0xC0123456, 0xFFFFFFFF):
            sim.set_input("PHASE", phase)
            for shape in range(8):
                sim.set_input("SHAPE", shape)
                with self.subTest(phase=phase, shape=shape):
                    if shape in references:
                        expected = sim.values[references[shape]]
                    elif shape == 3:
                        expected = 65535 if phase >> 24 < 64 else 0
                    elif shape == 6:
                        expected = sim.values["SAW"] ^ 65535
                    else:
                        expected = 32768
                    self.assertEqual(sim.values["OUT"], expected)

    def test_level_scales_around_the_midpoint(self):
        sim = design("main { IN[16] = input; LEVEL[8] = input; OUT[16] = output; OscLevel(IN, LEVEL, OUT); }")
        for sample in (0, 1, 16384, 32767, 32768, 40000, 65535):
            for level in (0, 1, 128, 200, 254, 255):
                sim.set_input("IN", sample)
                sim.set_input("LEVEL", level)
                self.assertEqual(sim.values["OUT"], bipolar_scale(sample, level), (sample, level))

    def test_fm_swings_the_step_by_depth_and_stops_at_zero(self):
        sim = design('''main { STEP[32] = input; MOD[16], DEPTH[16] = input; OUT[32] = output;
            OscFM48k(STEP, MOD, DEPTH, OUT); }''')
        base = round(440 * STEP_PER_HZ)
        sim.set_input("STEP", base)
        sim.set_input("DEPTH", 100)
        for modulator in (0, 16384, 32768, 49152, 65535):
            sim.set_input("MOD", modulator)
            swing = abs(modulator - 32768) * 100 * 178957 >> 16
            expected = base + swing if modulator >= 32768 else base - swing
            self.assertEqual(sim.values["OUT"], expected, modulator)
            # About 100 Hz at the peaks, to within one step.
            self.assertLessEqual(abs(swing - abs(modulator - 32768) / 32768 * 100 * STEP_PER_HZ), 2)
        sim.set_input("DEPTH", 2000)
        sim.set_input("MOD", 0)
        self.assertEqual(sim.values["OUT"], 0)
        sim.set_input("STEP", 0xFFFFFF00)
        sim.set_input("MOD", 65535)
        self.assertEqual(sim.values["OUT"], 0xFFFFFFFF)

    def test_phase_moves_only_on_ticks_and_sync_restarts_it(self):
        sim = design('''main { CLK, TICK, RESET, SYNC = input; STEP[32] = input;
            PHASE[32] = output; WRAP = output;
            OscPhase(CLK, TICK, RESET, SYNC, STEP, PHASE, WRAP); }''')
        sim.set_input("STEP", 0x60000000)
        sim.step()
        self.assertEqual(sim.values["PHASE"], 0)
        sim.set_input("TICK", 1)
        phases, wraps = [], []
        for _ in range(4):
            sim.step()
            phases.append(sim.values["PHASE"])
            wraps.append(sim.values["WRAP"])
        self.assertEqual(phases, [0x60000000, 0xC0000000, 0x20000000, 0x80000000])
        self.assertEqual(wraps, [0, 0, 1, 0])
        sim.set_input("SYNC", 1)
        sim.step()
        self.assertEqual((sim.values["PHASE"], sim.values["WRAP"]), (0, 0))

    def test_controls_example_plays_the_requested_pitch_shape_and_level(self):
        path = EXAMPLES / "Osc_Controls.ckt"
        sim = DigitalSimulation(path.read_text(), path=path)
        for name, value in (("PITCH_HZ", 440), ("SHAPE", 2), ("LEVEL", 128)):
            sim.set_input(name, value)
        step = round(440 * STEP_PER_HZ)
        sim.advance(1042 * 5)
        phase = sim.values["ControlledVoice_1_voice_phase"]
        self.assertGreater(phase, 0)
        self.assertEqual(phase % step, 0)
        saw = (phase >> 16) ^ 32768
        self.assertEqual(sim.values["AUDIO"], bipolar_scale(saw, 128))
        # With PITCH_HZ at 0, NOTE sets the pitch.
        sim.set_input("PITCH_HZ", 0)
        sim.set_input("NOTE", 60)
        self.assertEqual(sim.values["ControlledVoice_1_voice_step"], round(261.6255653 * STEP_PER_HZ))
        # Hard sync: the voice restarts on the tick after the modulator wraps.
        sim.set_input("MOD_HZ", 1000)
        sim.set_input("SYNC_ON", 1)
        restarted = False
        for _ in range(1042 * 60):
            sim.step()
            if sim.values["ControlledVoice_1_restart"] and sim.values["ControlledVoice_1_tick"]:
                sim.step()
                self.assertEqual(sim.values["ControlledVoice_1_voice_phase"], 0)
                restarted = True
                break
        self.assertTrue(restarted)


if __name__ == "__main__":
    unittest.main()
