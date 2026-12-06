"""adc rows split one document into an electrical circuit and a digital design."""
# Each half keeps every line number; the links scale a wire's DC voltage into an input.

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from circuitlab.exporters.verilog import compile_digital_design
from circuitlab.language.compiler import compile_circuit
from circuitlab.language.mixed import AdcLink, check_links, link_voltages, split_mixed
from circuitlab.math.analysis import analyze
from circuitlab.model.graph import CircuitError
from circuitlab.tooling.session import CircuitSession

SOURCE = """// knobs
V1(3.3V) between(vcc, 0);
P1(10k, 25%) between(vcc, knob, 0);
adc(knob, LEVEL, 0V, 3.3V);
chip Hold(clk, level, out) {
    clk = input;
    level[8] = input;
    out[8] = output;
    held[8];
    clock(clk, 1kHz) { held = level; }
    out = held;
}
main {
    CLK = input;
    LEVEL[8] = input;
    OUT[8] = output;
    Hold(CLK, LEVEL, OUT);
}
"""


class MixedDocumentTest(unittest.TestCase):
    def test_each_half_keeps_its_own_lines_and_every_line_number(self):
        mixed = split_mixed(SOURCE)
        lines = SOURCE.splitlines()
        electrical, digital = mixed.electrical.splitlines(), mixed.digital.splitlines()
        self.assertEqual((len(electrical), len(digital)), (len(lines), len(lines)))
        self.assertEqual([number for number, text in enumerate(electrical, 1) if text.strip()], [1, 2, 3])
        self.assertEqual([number for number, text in enumerate(digital, 1) if text.strip()],
                         [1] + list(range(5, 19)))
        self.assertEqual(mixed.links, (AdcLink("knob", "LEVEL", 0.0, 3.3, 4),))

    def test_both_halves_compile_and_the_link_reads_the_wiper(self):
        mixed = split_mixed(SOURCE)
        solution = analyze(compile_circuit(mixed.electrical, "auto"))
        design = compile_digital_design(mixed.digital)
        check_links(mixed, design, solution.circuit)
        (link, voltage), = link_voltages(mixed, solution).items()
        self.assertAlmostEqual(voltage, 3.3 * .25)
        self.assertEqual(link.value(voltage, 8), round(.25 * 255))

    def test_scaling_clamps_and_a_one_bit_input_switches_halfway(self):
        link = AdcLink("knob", "X", 1.0, 3.0, 1)
        self.assertEqual([link.value(volts, 12) for volts in (0, 1, 2, 3, 5)], [0, 0, 2048, 4095, 4095])
        self.assertEqual([link.value(volts, 1) for volts in (1.9, 2.0, 2.1)], [0, 1, 1])
        one_value, = split_mixed(SOURCE.replace("0V, 3.3V", "5V")).links
        self.assertEqual((one_value.low, one_value.high), (0.0, 5.0))

    def test_documents_without_adc_rows_are_not_mixed(self):
        self.assertIsNone(split_mixed("V1(5) between(a, 0);\nR1(1k) between(a, 0);\n"))
        self.assertIsNone(split_mixed(SOURCE.replace("adc(knob, LEVEL, 0V, 3.3V);", "")))

    def test_mistakes_are_reported_on_the_adc_line(self):
        for source, message in (
            (SOURCE.replace("adc(knob, LEVEL, 0V, 3.3V)", "adc(knob, LEVEL)"), "Use adc(net, SIGNAL"),
            (SOURCE.replace("0V, 3.3V", "3V, 1V"), "high voltage above"),
            (SOURCE.replace("0V, 3.3V", "0A, 3.3A"), "Expected unit V"),
            ("V1(3.3) between(knob, 0);\nadc(knob, LEVEL, 3.3V);\n", "digital main"),
        ):
            with self.subTest(message=message), self.assertRaises(CircuitError) as caught:
                split_mixed(source)
            self.assertIn(message, caught.exception.message)
        for source, message in (
            (SOURCE.replace("adc(knob, LEVEL", "adc(knob, OUT"), "OUT is not an input"),
            (SOURCE.replace("adc(knob,", "adc(missing,"), "no wire named missing"),
        ):
            with self.subTest(message=message):
                mixed = split_mixed(source)
                solution = analyze(compile_circuit(mixed.electrical, "auto"))
                with self.assertRaises(CircuitError) as caught:
                    check_links(mixed, compile_digital_design(mixed.digital), solution.circuit)
                self.assertIn(message, caught.exception.message)
                self.assertEqual(caught.exception.line, 4)

    def test_session_solves_the_circuit_and_compiles_the_design(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "knobs.ckt"
            path.write_text(SOURCE, encoding="utf-8")
            session = CircuitSession()
            session.load(path)
            session.compile()
            self.assertEqual(session.issues, [])
            self.assertFalse(session.is_digital())
            self.assertEqual([part.name for part in session.drawing.components], ["V1", "P1"])
            self.assertEqual(session.digital_design.modules[0][0], "main")
            self.assertEqual(session.digital_source, session.mixed_source().digital)
            session.set_source(SOURCE.replace("adc(knob,", "adc(missing,"))
            session.compile()
            self.assertEqual([(issue.line, "no wire named missing" in issue.message) for issue in session.issues],
                             [(4, True)])


if __name__ == "__main__":
    unittest.main()
