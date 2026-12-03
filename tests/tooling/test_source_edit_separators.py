"""Schematic edits find their statement below a comment holding an unusual separator."""
# Text pasted from a datasheet can carry a form feed or a Unicode line separator. Inside a
# comment the compiler does not count it as a line, so the edit must land on the same
# statement the compiler reported and leave the comment untouched.
from pathlib import Path
import unittest

from circuitlab.language.compiler import compile_circuit
from circuitlab.tooling.source_edits import edit_switch, edit_value


ROOT = Path(__file__).with_name("board.ckt").resolve()


class SeparatorEditTest(unittest.TestCase):
    def test_switch_and_value_edits_below_a_comment_with_a_separator(self):
        for separator in ("\x0c", "\x1c", "\x85", " "):
            source = (f"// datasheet page{separator}break: keep this comment exactly as written\n"
                      "V1(5) between(a, 0);\nS1(open) between(a, b);\nS2 between(a, c);\n"
                      "R1(1k) between(b, 0);\nR2(1k) between(c, 0);\n")
            circuit = compile_circuit(source, render_only=True, path=ROOT)
            for edit, before, after in (
                (edit_switch(circuit, "S1", True, ROOT, source, None), "S1(open)", "S1(closed)"),
                (edit_switch(circuit, "S2", True, ROOT, source, None), "S2 between", "S2(closed) between"),
                (edit_value(circuit, "R1", "2k", ROOT, source, None), "R1(1k)", "R1(2k)"),
            ):
                with self.subTest(separator=separator, after=after):
                    self.assertEqual(edit.before, source)
                    self.assertEqual(edit.after, source.replace(before, after))


if __name__ == "__main__":
    unittest.main()
