"""The source-editor window shows its punctuation, not a mis-decoded copy of it."""
# Menu entries, the title, the quantity picker, diagnostics and probe readings are read by
# the user. An ellipsis, dash or middle dot must never appear as its UTF-8 bytes read in a
# one-byte code page.

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from circuitlab.viewer.legacy import MainWindow

DIVIDER = "V1(5) between(supply, 0);\nR1(1k) between(supply, out);\nR2(1k) between(out, 0);\n"


class EditorWindowTextTest(unittest.TestCase):
    # Qt permits one QApplication per process; reuse it across this test class.
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = MainWindow()
        self.window.show()
        self.app.processEvents()

    def tearDown(self):
        self.window.placement_dirty = False
        self.window.editor.document().setModified(False)
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()

    def shown_text(self):
        window = self.window
        texts = [window.windowTitle(), window.status.text()]
        texts += [action.text() for menu in window.menuBar().actions() for action in menu.menu().actions()]
        texts += [window.picker.itemText(index) for index in range(window.picker.count())]
        texts += [window.issues.item(index).text() for index in range(window.issues.count())]
        return texts

    def test_menus_title_picker_diagnostics_and_probe_use_real_punctuation(self):
        window = self.window
        window.editor.setPlainText(DIVIDER)
        window.compile_source()
        texts = self.shown_text()
        self.assertIn("&Open…", texts)
        self.assertIn("Save &As…", texts)
        self.assertIn("Untitled.ckt[*] — Electric Circuits", texts)
        self.assertIn("DC steady state · Click a wire to trace it or add a named pin.", texts)
        self.assertTrue(any(text.startswith("V · ") for text in texts), texts)
        window.probe("node", "out")
        texts.append(window.status.text())
        self.assertIn("V(out)", texts[-1])

        window.editor.setPlainText("R1(1k) between(a, ;\n")
        window.compile_source()
        window.mode.setCurrentIndex(window.mode.findData("mixed"))
        texts += self.shown_text()
        self.assertTrue(any(text.startswith("Line 1 · error · ") for text in texts), texts)
        self.assertIn("Vdc · DC offset in a battery", texts)

        for text in texts:
            self.assertNotRegex(text, "[Ââ€]")


if __name__ == "__main__":
    unittest.main()
