"""Live diagnostics locate their line the way the editor counts lines."""
# VS Code breaks lines at \r\n, \r and \n only, and most Windows files use \r\n. A diagnostic
# must stay on the reported line, keep its quick fix, and take spelling candidates from the
# definition that contains the error.
import unittest

from circuitlab.tooling.language_service import respond


class DiagnosticLineTest(unittest.TestCase):
    def issue(self, source):
        issue, = respond({"method": "check", "source": source})["diagnostics"]
        return issue

    def test_crlf_spelling_fixes_come_from_the_enclosing_definition(self):
        first = ("chip First(otherlongname,y) {\n" + " // padding\n" * 40
                 + " otherlongname = input; y = output;\n y = otherlongname;\n}\n")
        second = "chip Second(signalx,y) {\n y = %s; signalx = input; y = output;\n}"
        for ending in ("\n", "\r\n"):
            for misspelt, expected in (("signalz", ["signalx"]), ("otherlongnam", [])):
                with self.subTest(ending=ending, misspelt=misspelt):
                    issue = self.issue((first + second % misspelt).replace("\n", ending))
                    self.assertIn(misspelt, issue["message"])
                    self.assertEqual(issue["range"]["start"], {"line": 45, "character": 5})
                    self.assertEqual([fix["text"] for fix in issue["fixes"]], expected)

    def test_form_feed_and_unicode_separators_are_not_line_breaks(self):
        for separator in ("\x0c", "\x1c", "\x85", " "):
            with self.subTest(separator=separator):
                # In code the compiler numbers a later line; the diagnostic must survive.
                issue = self.issue(f"main {{{separator}R1(1k) between a, 0;{separator}}}")
                self.assertEqual(issue["range"]["start"]["line"], 0)
                self.assertEqual(issue["fixes"][0]["expected"], "between a, 0")
                # In a comment neither side counts it, so the range is the statement itself.
                issue = self.issue(f"main {{ // page{separator}break\n  R2(1k) between c, d;\n}}")
                self.assertEqual(issue["range"]["start"], {"line": 1, "character": 9})
                self.assertEqual(issue["fixes"][0]["expected"], "between c, d")

    def test_trailing_newline_and_empty_source_keep_their_ranges(self):
        for ending in ("", "\n", "\r\n"):
            with self.subTest(ending=ending):
                issue = self.issue("main {\n  R1(1k) between a, b;\n}" + ending)
                self.assertEqual(issue["range"]["start"], {"line": 1, "character": 9})
        self.assertFalse(respond({"method": "check", "source": ""})["diagnostics"])


if __name__ == "__main__":
    unittest.main()
