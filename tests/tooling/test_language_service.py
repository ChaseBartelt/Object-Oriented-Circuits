"""Exercise the compiler-backed editor protocol without opening Qt or simulating."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from circuitlab.tooling.language_service import respond


ROOT = Path(__file__).resolve().parents[2]


class LanguageServiceTest(unittest.TestCase):
    def request(self, source, method="check", *, file=None, documents=(), marker=None):
        request = {"method": method, "source": source, "file": str(file) if file else None,
                   "documents": list(documents)}
        if marker is not None:
            offset = source.index(marker) + len(marker)
            before = source[:offset]
            request.update(line=before.count("\n"), column=len(before.rsplit("\n", 1)[-1].encode("utf-16-le")) // 2)
        return respond(request)

    def test_analog_errors_and_between_quick_fix_use_unsaved_source(self):
        source = 'V1(1V) between(input, 0);\nmain {\n  R1(1k) between input, pos;\n}'
        result = self.request(source)
        issue, = result["diagnostics"]
        self.assertEqual(issue["range"]["start"]["line"], 2)
        self.assertIn("parentheses", issue["message"])
        fix, = issue["fixes"]
        self.assertEqual(fix["expected"], "between input, pos")
        self.assertEqual(fix["text"], "between(input, pos)")
        corrected = source.replace(fix["expected"], fix["text"])
        self.assertFalse(self.request(corrected)["diagnostics"])

    def test_chip_only_library_checks_its_child_calls_in_place(self):
        path = ROOT / "examples/advanced/FPGAOSC/Osc.ckt"
        source = path.read_text(encoding="utf-8")
        self.assertEqual(self.request(source, file=path)["diagnostics"], [])
        call = "    OscPhase(clk, tick, reset, sync, step, phase, wrap);"
        broken = source.replace(call, call.replace("step,", "width,"))
        issue, = self.request(broken, file=path)["diagnostics"]
        self.assertEqual(issue["range"]["start"]["line"], source.split("\n").index(call))
        self.assertIn("different width", issue["message"])

    def test_adc_documents_check_each_half_and_their_links(self):
        path = ROOT / "examples/advanced/FPGAOSC/Osc_Knobs.ckt"
        source = path.read_text(encoding="utf-8")
        self.assertEqual(self.request(source, file=path)["diagnostics"], [])
        row = "adc(level_knob, LEVEL, 0V, 3.3V);"
        line = source[:source.index(row)].count("\n")
        for broken, message in ((row.replace("level_knob", "levle_knob"), "no wire named levle_knob"),
                                (row.replace("LEVEL,", "AUDIO,"), "AUDIO is not an input")):
            with self.subTest(message=message):
                issue, = self.request(source.replace(row, broken), file=path)["diagnostics"]
                self.assertIn(message, issue["message"])
                self.assertEqual(issue["range"]["start"]["line"], line)

    def test_digital_width_pin_and_expression_errors_come_from_real_compiler(self):
        sources = [
            'chip Bad(a,y) { a = input; y[0] = output; y = a; }',
            'chip Bad(a,y) { a = input; y = output; y = missing; }',
            'chip Bad(a,y) { a = input; y = output; y = a &&; }',
            'chip Bad(a,y) { a = input; y = output; y = a; } main { Bad(a); }',
        ]
        for source in sources:
            with self.subTest(source=source):
                self.assertTrue(self.request(source)["diagnostics"])

    def test_units_arity_and_unknown_methods_are_checked_without_solving(self):
        for source in ('R1(1banana) between(a,0);', 'op1(a,b);', 'main { NoSuchChip(a,b); }'):
            with self.subTest(source=source):
                self.assertTrue(self.request(source)["diagnostics"])
        self.assertFalse(self.request('main { D.Schot1 between(a,0); }')["diagnostics"])

    def test_include_buffer_overrides_and_file_line_origins(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            child = root / "part.ckt"
            child.write_text('chip Buffer(a,y) { a = input; y = output; y = a; }', encoding="utf-8")
            entry = root / "main.ckt"
            source = 'include("part.ckt");\nmain { a = input; y = output; Buffer(a,y); }'
            self.assertFalse(self.request(source, file=entry)["diagnostics"])
            override = 'chip Buffer(a,y) {\n a = input; y = output;\n y = missing;\n}'
            result = self.request(source, file=entry, documents=[{"file": str(child), "source": override}])
            issue, = result["diagnostics"]
            self.assertEqual(Path(issue["file"]), child.resolve())
            self.assertEqual(issue["range"]["start"]["line"], 2)
            self.assertTrue(result["dependencies"])
            self.assertNotIn("missing", child.read_text(encoding="utf-8"))

    def test_completions_include_methods_includes_and_local_names(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            child = root / "parts.ckt"
            child.write_text('chip Amplifier(a,y) { }', encoding="utf-8")
            source = 'include("parts.ckt");\nchip Board(signal,y) {\n input { signal; }\n y = output;\n Amp\n}'
            result = self.request(source, "complete", file=root / "main.ckt", marker="Amp")
            self.assertIn("Amplifier", {item["label"] for item in result["items"]})
        source = 'chip First(other) { other = input; }\nchip Second(signal,y) { y = sig }'
        result = self.request(source, "complete", marker="y = sig")
        self.assertIn("signal", {item["label"] for item in result["items"]})
        result = self.request(source, "complete", marker="y = ")
        self.assertNotIn("other", {item["label"] for item in result["items"]})

    def test_keyword_component_and_si_unit_suggestions(self):
        self.assertIn("output", {item["label"] for item in self.request('main { out', "complete", marker="out")["items"]})
        self.assertTrue(any(item.get("snippet") for item in self.request('main { cap', "complete", marker="cap")["items"]))
        result = self.request('main { C1(100n', "complete", marker="100n")
        self.assertEqual([item["label"] for item in result["items"]], ["nF"])
        # A completion on an empty final line must not index past splitlines().
        self.assertTrue(self.request('main {\n', "complete", marker='main {\n')["items"])

    def test_signatures_count_nested_arguments_and_respect_pin_order(self):
        source = 'chip Device(data[3:0], y) { }\nmain { Device(a, (b | c), '
        result = self.request(source, "signature", marker='(b | c), ')
        self.assertEqual(result["signatures"][0]["parameters"], ['data3', 'data2', 'data1', 'data0', 'y'])
        self.assertEqual(result["activeParameter"], 2)
        result = self.request('main { op1(a, b, ', "signature", marker='op1(a, b, ')
        self.assertEqual(len(result["signatures"]), 3)
        self.assertEqual(result["activeParameter"], 2)

    def test_comments_strings_and_multiline_pin_lists_do_not_suggest_code(self):
        for source in ('// output ', '# output ', '/* output ', 'input "output ',
                       'main {\n pins[1:0] = "a,\n out'):
            with self.subTest(source=source):
                self.assertFalse(self.request(source, "complete", marker=source)["items"])
                self.assertIsNone(self.request(source, "signature", marker=source))

    def test_utf16_columns_and_crlf_quick_fixes(self):
        source = 'V1(1V) between(a,0);\r\nmain { /* 😀 */ R1(1k) between a,b; }'
        issue, = self.request(source)["diagnostics"]
        expected = len(source.splitlines()[1].split("between")[0].encode("utf-16-le")) // 2
        self.assertEqual(issue["range"]["start"]["character"], expected)

    def test_fixes_do_not_rewrite_quoted_paths_or_comment_text(self):
        issue, = self.request('include("between a,b");')["diagnostics"]
        self.assertFalse(issue["fixes"])

    def test_spelling_quick_fix_does_not_invent_connections(self):
        source = 'chip Demo(a,y) {\n a = input; y = output;\n y = aa;\n}'
        issue, = self.request(source)["diagnostics"]
        self.assertTrue(all(fix["text"] != "0" for fix in issue["fixes"]))
        source = 'chip Amplifier(a,y) { a = input; y = output; y = a; }\nmain { a = input; y = output; Amplifer(a,y); }'
        issue, = self.request(source)["diagnostics"]
        self.assertIn('Amplifier', [fix["text"] for fix in issue["fixes"]])

    def test_real_cortex_memory_multiline_expressions_and_firmware_check(self):
        path = ROOT / 'examples/advanced/CortexM7/CortexM7_Firmware.ckt'
        self.assertFalse(self.request(path.read_text(encoding='utf-8-sig'), file=path)["diagnostics"])

    def test_persistent_json_protocol_and_bad_requests_do_not_import_qt(self):
        requests = [
            {"id": 1, "method": "complete", "source": "out", "line": 0, "column": 3},
            {"id": 2, "method": "invalid", "source": ""},
            {"id": 3, "method": "check", "source": "R1(1k) between(a,0);"},
        ]
        result = subprocess.run([sys.executable, '-m', 'circuitlab.tooling.language_service'],
                                input=''.join(json.dumps(request) + '\n' for request in requests),
                                capture_output=True, text=True, timeout=20, cwd=ROOT)
        self.assertEqual(result.returncode, 0, result.stderr)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([item['id'] for item in replies], [1, 2, 3])
        self.assertIn('error', replies[1])
        self.assertFalse(replies[2]['result']['diagnostics'])
        headless = subprocess.run([sys.executable, '-c',
            "import sys; import circuitlab.tooling.language_service; "
            "assert not any(name.startswith('PySide6') for name in sys.modules)"],
            capture_output=True, text=True, timeout=10, cwd=ROOT)
        self.assertEqual(headless.returncode, 0, headless.stderr)


if __name__ == '__main__':
    unittest.main()
