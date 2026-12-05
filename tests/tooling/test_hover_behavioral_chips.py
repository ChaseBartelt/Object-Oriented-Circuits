# A wire trace draws only the connected parts. Behavioral chips elsewhere in the circuit carry
# equations and model issues tied to their instance; hovering a wire must still return a preview
# instead of ending the editor's hover process.
import base64
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
from circuitlab.tooling.hover import HoverRenderer

AMPLIFIER = """chip MyAmplifier(input, out, gnd) {
    analog {
        properties { gain = 10; }
        %s
    }
}

Vsignal(0.5V) between(input, 0);
main { MyAmplifier(input, out, 0); }
"""


class BehavioralChipHoverTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.renderer = HoverRenderer()
        for widget in (self.renderer.device, self.renderer.view):
            self.addCleanup(widget.deleteLater)

    def preview(self, source, token, offset=0):
        before = source[:source.index(token) + offset]
        return self.renderer.preview({"file": str(Path(self.temp.name) / "hover.ckt"), "source": source,
                                      "line": before.count("\n"), "column": len(before.rsplit("\n", 1)[-1])})

    def test_wire_trace_beside_a_behavioral_chip_or_an_incomplete_model(self):
        # A complete equation, then one whose model is reported as incomplete.
        for body in ("V(out, gnd) = gain * V(input, gnd);", ")      V(out, gnd) = min(gain * V(input, gnd), 12);"):
            with self.subTest(body=body):
                result = self.preview(AMPLIFIER % body, "between(input, 0)", len("between("))
                self.assertIn("Wire: input", result["text"])
                self.assertEqual(result["nets"], ["input"])
                self.assertEqual(result["components"], ["Vsignal"])
                self.assertTrue(base64.b64decode(result["image"]).startswith(b"\x89PNG\r\n\x1a\n"))

    def test_digital_chip_lines_do_not_attempt_an_electrical_wire_trace(self):
        source = ("chip OscHz48k(hz, step) {\n    hz[16] = input;\n    step[32] = output;\n"
                  "    bounded[16] = hz > 24000 ? 24000 : hz;\n"
                  "    step = (bounded * 5864062015 + 32768) >> 16;\n}\n")
        for token in ("step = (", "(bounded *", "5864062015"):
            with self.subTest(token=token):
                result = self.preview(source, token, 2)
                self.assertNotIn("Preview unavailable", (result or {}).get("text", ""))


if __name__ == "__main__":
    unittest.main()
