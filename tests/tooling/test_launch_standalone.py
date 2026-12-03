"""The IDE viewer started without an IDE commits schematic edits by itself."""
# The installed shortcut runs pythonw -m circuitlab --editor, which has no standard streams,
# and the README starts the same command from a terminal. Neither has an editor to apply and
# acknowledge a source edit, so a switch click must reach the file instead of timing out.

import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = """
import io, json, os, sys
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox
from circuitlab.__main__ import main
from circuitlab.viewer.window import ViewerWindow

result = {'warnings': []}
QMessageBox.warning = lambda parent, title, text, *rest: result['warnings'].append(text)
original = ViewerWindow.show
def show(window):
    original(window)
    def toggle():
        try:
            switch = next(part.name for part in window.schematic.circuit.components if part.kind == 'K')
            window.source_tools.toggle_switch(switch)
            result.update(pending=bool(window.source_tools.pending), enabled=window.schematic.isEnabled())
        finally:
            QApplication.exit(0)
    QTimer.singleShot(250, toggle)
ViewerWindow.show = show
report = sys.stdout
if sys.argv[2] == 'pythonw':
    sys.stdin = sys.stdout = sys.stderr = None
else:
    class Console(io.StringIO):
        def isatty(self):
            return True
    sys.stdin = Console()
main(['--editor', sys.argv[1]])
print(json.dumps(result), file=report, flush=True)
os._exit(0)
"""


class StandaloneLaunchTest(unittest.TestCase):
    def test_switch_click_is_written_when_no_ide_is_attached(self):
        for streams in ("pythonw", "terminal"):
            with self.subTest(streams=streams), TemporaryDirectory() as directory:
                circuit = Path(directory) / "switch.ckt"
                circuit.write_bytes(b"V1(5) between(a, 0);\nS1(open) between(a, b);\nR1(1k) between(b, 0);\n")
                done = subprocess.run([sys.executable, "-X", "utf8", "-c", SCRIPT, str(circuit), streams],
                                      cwd=ROOT, capture_output=True, text=True, timeout=90)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(json.loads(done.stdout), {"warnings": [], "pending": False, "enabled": True})
                self.assertIn(b"S1(closed) between(a, b);", circuit.read_bytes())


if __name__ == "__main__":
    unittest.main()
