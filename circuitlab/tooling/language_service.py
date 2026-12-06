"""Headless editor diagnostics, completions and call signatures over JSON lines.

Validation uses the real electrical/digital compilers, without solving, rendering,
or simulating. Open buffers override disk reads, including unsaved include edits.
The editor runs validation separately from interactive completion requests.
"""

import contextlib
import difflib
import json
import os
from pathlib import Path
import re
import sys

from circuitlab.exporters.verilog import check_chips, compile_digital_design
from circuitlab.language.comments import mask_comments
from circuitlab.language.compiler import compile_circuit
from circuitlab.language.gates import GATE_HELP, gate_signature
from circuitlab.language.linked import imported_definitions, read_includes
from circuitlab.language.math_blocks import FUNCTION_ARITY, STATE_ARITY
from circuitlab.language.mixed import check_links
from circuitlab.math.numbers import SCALES
from circuitlab.model.graph import CircuitError
from circuitlab.model.diode import DIODE_NAME
from circuitlab.tooling.session import CircuitSession, issue_for
from circuitlab.tooling.source_info import SourceInfo, STATE_FUNCTION_HELP


MAX_MESSAGE = 8 * 1024 * 1024
WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
KEYWORDS = """main chip circuit gate series parallel input output wire analog digital
    if else for int while do switch case default break clock every arm clear
    include connector properties property measure perf exclude count""".split()
CALLS = {
    "between": [("wire1", "wire2"), ("high", "wiper", "low")],
    "clock": [("clock_pin", "frequency")], "every": [("interval",)],
    "include": [("path",)], "arm": [("address", "word", "valid")],
    "sevenseg": [("value",), ("value", "decimal_point")],
    "V": [("positive",), ("positive", "negative")], "I": [("component",)],
}
SNIPPETS = {
    "resistor": "${1:R1}(${2:1k}) between(${3:in}, ${4:out});",
    "capacitor": "${1:C1}(${2:100nF}) between(${3:in}, ${4:0});",
    "inductor": "${1:L1}(${2:1mH}) between(${3:in}, ${4:out});",
    "diode": "${1:D1} between(${2:anode}, ${3:cathode});",
    "opamp": "${1:op1}(${2:plus}, ${3:minus}, ${4:out});",
}
UNITS = {"R": "ohm", "C": "F", "L": "H", "V": "V", "I": "A"}


def _key(path):
    return os.path.normcase(str(Path(path).resolve()))


def _units(text):
    return len(text.encode("utf-16-le")) // 2


def _range(source, line, start, end):
    text = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")[line]
    return {"start": {"line": line, "character": _units(text[:start])},
            "end": {"line": line, "character": _units(text[:end])}}


class EditorSource:
    def __init__(self, request):
        self.source = request["source"]
        self.path = Path(request["file"]).resolve() if request.get("file") else None
        self.buffers = {_key(item["file"]): item["source"]
                        for item in request.get("documents", [])}
        if self.path:
            self.buffers[_key(self.path)] = self.source
        self.reads = {}

    def read(self, path):
        key = _key(path)
        # Record attempted reads too, so fixing a missing include retriggers checks.
        self.reads[key] = None
        text = self.buffers[key] if key in self.buffers else path.read_text(encoding="utf-8-sig")
        self.reads[key] = text
        return text

    def imports(self, source):
        try:
            files, dependencies = read_includes(source, self.path, self.read)
            return tuple(imported_definitions(next(iter(files)), files, dependencies).values())
        except CircuitError:
            return ()  # Suggestions must remain available in unfinished source.

    def info(self):
        return SourceInfo(self.source, self.imports)

    def cursor(self, request):
        info = self.info()
        location = info.position(request["line"], request["column"])
        if location is None:
            return None
        _, column = location
        offset = sum(len(line) + 1 for line in info.lines[:request["line"]]) + column
        comments = []
        code = mask_comments(info.source, spans=comments)
        for start, end in comments:
            raw = info.source[start:end]
            if start < offset < end or (offset == end and not raw.endswith("*/")):
                return None
        strings = list(re.finditer(r'"(?:\\[\s\S]|[^"\\])*"?', code))
        for match in strings:
            closed = len(match[0]) > 1 and match[0].endswith('"')
            if match.start() < offset < match.end() or (offset == match.end() and not closed):
                return None
        code = re.sub(r'"(?:\\[\s\S]|[^"\\])*"?', lambda m: re.sub(r"[^\n]", " ", m[0]), code)
        return info, column, offset, code


def _scope(code, offset):
    """Limit local-name suggestions to the containing definition, tolerating EOF."""
    for match in re.finditer(r"\b(?:chip|circuit|gate|main|series|parallel)\b[^{};]*\{", code):
        if match.start() > offset:
            break
        depth = 1
        end = match.end()
        while end < len(code) and depth:
            depth += (code[end] == "{") - (code[end] == "}")
            end += 1
        if offset < end or depth:
            return code[match.start():end]
    return code[:offset]


def _catalog(info):
    items = {name: {"label": name, "kind": "keyword", "detail": "OOC keyword"}
             for name in KEYWORDS}
    for name, body in SNIPPETS.items():
        items[name] = {"label": name, "kind": "snippet", "insertText": body,
                       "snippet": True, "detail": "OOC component placement"}
    for name, description in GATE_HELP.items():
        items[name] = {"label": name, "kind": "function",
                       "detail": f"{name}({gate_signature(name)})", "documentation": description}
    for name in {*CALLS, *FUNCTION_ARITY, *STATE_ARITY}:
        items.setdefault(name, {"label": name, "kind": "function", "detail": "OOC function",
                                "documentation": STATE_FUNCTION_HELP.get(name, "")})
    for _, name, pins in info.method_signatures().values():
        items[name] = {"label": name, "kind": "function", "detail": f"{name}({pins})"}
    return items


def completions(editor, request):
    cursor = editor.cursor(request)
    if cursor is None:
        return {"items": []}
    info, column, offset, masked = cursor
    before = masked[:offset].rsplit("\n", 1)[-1]
    unit = re.search(r"\b([RCLVI])[A-Za-z0-9_]*\([^()\n]*?(?:\d+(?:\.\d*)?|\.\d+)([A-Za-zµμΩ]*)$", before, re.I)
    if unit:
        suffix = UNITS[unit[1].upper()]
        prefix = unit[2]
        bounds = _range(info.source, request["line"], unit.start(2), column)
        return {"items": [{"label": scale + suffix, "kind": "unit", "range": bounds,
                            "detail": "SI unit"} for scale in SCALES
                           if (scale + suffix).startswith(prefix)]}
    match = re.search(r"[A-Za-z_][A-Za-z0-9_]*$", before)
    prefix = match[0] if match else ""
    items = _catalog(info)
    for name in set(WORD.findall(_scope(masked, offset))):
        items.setdefault(name, {"label": name, "kind": "variable", "detail": "Local name"})
    bounds = _range(info.source, request["line"], match.start() if match else column, column)
    values = sorted((dict(item, range=bounds) for name, item in items.items()
                     if name.casefold().startswith(prefix.casefold())), key=lambda item: item["label"])
    return {"items": values[:200], "incomplete": len(values) > 200}


def signature(editor, request):
    cursor = editor.cursor(request)
    if cursor is None:
        return None
    info, _, offset, masked = cursor
    code = masked[:offset]
    frames = []
    for match in re.finditer(r"[()\[\]{},]", code):
        token = match[0]
        if token in "([{":
            name = re.search(r"([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\s*$", code[:match.start()]) if token == "(" else None
            frames.append([token, name[1] if name else None, 0])
        elif token == "," and frames and frames[-1][0] == "(":
            frames[-1][2] += 1
        elif frames and token == {"(": ")", "[": "]", "{": "}"}[frames[-1][0]]:
            frames.pop()
    frame = next((item for item in reversed(frames) if item[1]), None)
    if not frame:
        return None
    _, name, argument = frame
    options = CALLS.get(name, [])
    method = info.method_signatures().get(name.casefold())
    if method:
        options = [tuple(pin.strip() for pin in method[2].split(",") if pin.strip())]
    elif re.fullmatch(r"op\d+", name, re.I):
        pins = ("plus", "minus", "out", "vplus", "vminus", "gain1", "gain8", "bypass")
        options = [pins[:count] for count in (3, 5, 8)]
    elif name.lower() in GATE_HELP:
        options = [tuple(gate_signature(name.lower()).split(", "))]
    elif name in FUNCTION_ARITY or name in STATE_ARITY:
        minimum, maximum = {**FUNCTION_ARITY, **STATE_ARITY}[name]
        options = [tuple(f"value{i + 1}" for i in range(count)) for count in range(minimum, min(maximum, minimum + 2) + 1)]
    elif re.fullmatch(r"[RCLVI][A-Za-z0-9_]*", name, re.I):
        options = [({"R": "resistance", "C": "capacitance", "L": "inductance",
                     "V": "voltage", "I": "current"}[name[0].upper()],)]
    elif re.fullmatch(DIODE_NAME, name, re.I):
        options = [("voltage_or_model_parameters",)]
    if not options:
        return None
    signatures = [{"label": f'{name}({", ".join(pins)})', "parameters": list(pins),
                   "documentation": STATE_FUNCTION_HELP.get(name, GATE_HELP.get(name.lower(), ""))}
                  for pins in options]
    active = next((i for i, pins in enumerate(options) if argument < len(pins)), len(options) - 1)
    return {"signatures": signatures, "activeSignature": active,
            "activeParameter": min(argument, max(0, len(options[active]) - 1))}


def _diagnostic(editor, error):
    issue = issue_for(error)
    path = Path(issue.path).resolve() if issue.path else editor.path
    source = editor.source if path == editor.path else editor.reads.get(_key(path))
    if source is None:
        source = editor.read(path) if path else editor.source
    # Count lines and offsets as the editor does (see _range): \r\n is one break, and the form
    # feeds or Unicode separators that splitlines() also honours do not start a line.
    source = source.replace("\r\n", "\n").replace("\r", "\n")
    lines = source.removesuffix("\n").split("\n")
    line = min(max(0, (issue.line or 1) - 1), len(lines) - 1)
    text = lines[line]
    start = len(text) - len(text.lstrip())
    end = max(start + 1, len(text.rstrip()))
    fixes = []
    message = issue.message
    # A compiler-rejected placement has one unambiguous, non-electrical repair.
    code = re.sub(r'"(?:\\.|[^"\\])*"?', lambda m: " " * len(m[0]), mask_comments(text))
    bare = re.search(r"\b(between)\s+(?!\()((?:0|[A-Za-z_]\w*)\s*,\s*(?:0|[A-Za-z_]\w*)(?:\s*,\s*(?:0|[A-Za-z_]\w*))?)\s*(?=;|$|})", code, re.I)
    if bare:
        start, end = bare.span(1)
        stop = bare.end(2)
        bounds = _range(source, line, start, stop)
        fixes.append({"title": "Add parentheses to between(...) connections", "range": bounds,
                      "text": f"between({text[bare.start(2):stop]})", "expected": text[start:stop]})
        message += " Use between(wire1, wire2) with parentheses around the connections."
    else:
        unknown = re.search(r'Unknown (?:behavioral chip|section|digital signal|pin) "([^"\n]+)"', message)
        if unknown and (word := re.search(r"\b" + re.escape(unknown[1]) + r"\b", code)):
            start, end = word.span()
            # Offer spelling corrections, never invent a wire or silently change a value.
            info = SourceInfo(source, editor.imports)
            candidates = set(_catalog(info))
            offset = sum(len(row) + 1 for row in lines[:line]) + start
            candidates.update(WORD.findall(_scope(mask_comments(source), offset)))
            candidates.discard(unknown[1])
            for name in difflib.get_close_matches(unknown[1], sorted(candidates), n=3, cutoff=0.75):
                fixes.append({"title": f"Change to {name}", "range": _range(source, line, start, end),
                              "text": name, "expected": unknown[1]})
    return {"file": str(path) if path else None, "range": _range(source, line, start, end),
            "message": message, "severity": issue.severity, "code": error.code or "OOC001", "fixes": fixes}


def check(editor):
    try:
        session = CircuitSession(path=editor.path, source=editor.source, read_source=editor.read)
        if (mixed := session.mixed_source()) is not None:
            # adc rows: check the electrical parts and the digital design apart,
            # then that each link joins a wire to an input (language.mixed).
            circuit = compile_circuit(mixed.electrical, path=editor.path, read_source=editor.read)
            design = compile_digital_design(mixed.digital, path=editor.path, read_source=editor.read)
            check_links(mixed, design, circuit)
        elif session.is_digital():
            check_chips(editor.source, path=editor.path, read_source=editor.read)
        else:
            compile_circuit(editor.source, path=editor.path, read_source=editor.read)
        problems = []
    except CircuitError as error:
        problems = [_diagnostic(editor, error)]
    return {"diagnostics": problems, "dependencies": list(editor.reads)}


def respond(request):
    if not isinstance(request.get("source"), str):
        raise ValueError("Expected source text.")
    editor = EditorSource(request)
    operation = request.get("method")
    if operation == "check":
        return check(editor)
    if operation == "complete":
        return completions(editor, request)
    if operation == "signature":
        return signature(editor, request)
    raise ValueError("Unknown editor request.")


def main():
    while raw := sys.stdin.buffer.readline(MAX_MESSAGE + 1):
        if len(raw) > MAX_MESSAGE:
            break
        request = {}
        try:
            decoded = json.loads(raw)
            if not isinstance(decoded, dict):
                raise ValueError("Expected an editor request object.")
            request = decoded
            # Compiler/tool debug output must never corrupt the protocol stream.
            with contextlib.redirect_stdout(sys.stderr):
                result = respond(request)
            response = {"id": request["id"], "result": result}
        except Exception as error:
            response = {"id": request.get("id"), "error": f"{type(error).__name__}: {error}"}
        print(json.dumps(response, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    main()
