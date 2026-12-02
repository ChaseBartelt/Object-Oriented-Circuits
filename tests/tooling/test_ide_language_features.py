"""Run VS Code language-provider lifecycle and process protocol regressions."""

from pathlib import Path
import shutil
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]


class EditorLanguageFeaturesTest(unittest.TestCase):
    def test_editor_lifecycle_and_worker_protocol(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js is unavailable.')
        result = subprocess.run([node, str(Path(__file__).with_name('ide_language_harness.js')),
                                 str(ROOT / 'ide/vscode/language-features.js'), sys.executable],
                                cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('passed', result.stdout)
