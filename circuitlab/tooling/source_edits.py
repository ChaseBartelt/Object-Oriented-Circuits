"""Checked source changes requested by the schematic editor."""
# Schematic edits are plans containing before/after source, not immediate unchecked writes.
# Locate one unambiguous original statement, validate the edited circuit, then let the caller
# commit it through its existing file/IDE acknowledgement and undo machinery.
import re
from dataclasses import dataclass
from pathlib import Path

from circuitlab.model.diode import DIODE_NAME
from circuitlab.language.diodes import parse_diode
from circuitlab.language.comments import mask_comments
from circuitlab.language.compiler import compile_circuit
from circuitlab.language.mixed import split_mixed
from circuitlab.math.numbers import scalar
from circuitlab.language.syntax import UNITS, parse_potentiometer


@dataclass(frozen=True)
class SourceEdit:
    path: Path
    before: str
    after: str
    description: str


PLACED = re.compile(rf'(?P<name>{DIODE_NAME}|[RCLZVIPS]\w*)(?P<value_clause>\s*\((?P<value>[^()\r\n]*)\))?\s+between\s*\((?P<pins>[^()\r\n]+)\)', re.I)
# Match a complete grouped entry without mistaking a component argument in
# a method call for an independently editable part.
GROUP_PART = re.compile(
    r'(?:^|(?<=[;{}])|\(\s*(?:series|parallel)\s*\))[ \t]*'
    rf'(?P<name>{DIODE_NAME}|[RCLZS]\w*)[ \t]*\((?P<value>[^()\r\n]*)\)'
    r'(?=[ \t]*(?:[;}]|$|\(\s*end\s+(?:series|parallel)\s*\)))',
    re.I,
)
DIODE_ENTRY = re.compile(
    rf'(?:^|(?<=[;{{}}]))[ \t]*(?P<name>{DIODE_NAME})'
    r'(?P<value_clause>\s*\((?P<value>[^()\r\n]*)\))?'
    r'(?=[ \t]*(?:[;}]|$))', re.I,
)
LEGACY = re.compile(r'(?P<name>[RCLZVIS]\w*)[ \t]+(?P<a>\S+)[ \t]+(?P<b>\S+)[ \t]+(?P<value>[^;#\r\n]+)', re.I)
ASSIGN = re.compile(rf'(?P<name>{DIODE_NAME}|[RCLZS]\w*)\s*=\s*(?P<value>[^;#\r\n]*)', re.I)
CALL = re.compile(r'(?P<name>[A-Za-z_]\w*)\s*\((?P<pins>[^()\r\n]*)\)')


# Source lines and instance names identify the original declaration. Reject ambiguous
# generated statements rather than editing a nearby component with a similar name.
def source_target(circuit, name, root, source, read_source):
    """Find one explicit statement; never guess a generated gate/loop body."""
    line, path = circuit.component_lines.get(name), circuit.component_files.get(name, root)
    path = Path(path or root).resolve()
    text = source if path == Path(root).resolve() else read_source(path)
    # Number lines as the compiler does, after masking: a form feed or Unicode line
    # separator inside a comment is not a break. Masking keeps every offset.
    masked = mask_comments(text)
    rows = masked.splitlines(keepends=True)
    if not line or not 1 <= line <= len(rows):
        raise ValueError('This generated component has no editable source statement. Edit its definition in the IDE.')
    offset = sum(map(len, rows[:line-1]))
    code = masked.splitlines()[line-1]
    key = name.casefold()
    matches = []
    for pattern in (PLACED, DIODE_ENTRY, GROUP_PART, ASSIGN, LEGACY, CALL):
        for match in pattern.finditer(code):
            raw = match['name'].casefold()
            if key == raw or key.startswith(raw + '_'):
                matches.append(match)
        if matches:
            break
    if len(matches) != 1:
        raise ValueError('This component is generated or its source is ambiguous. Edit its definition in the IDE.')
    return path, text, offset, matches[0]


def _value_span(match):
    start, end = match.span('value')
    raw = match['value']
    start += len(raw) - len(raw.lstrip())
    return start, max(start, end - (len(raw) - len(raw.rstrip())))


# Replace only the value span, then recompile the proposed source with its include reader.
# The returned plan remains reversible and has not written a file yet.
def _check_compiles(source, mode, root, read_source):
    """Refuse an edit that leaves the circuit unable to compile. A mixed
    document (with adc rows) is checked by its electrical half."""
    mixed = split_mixed(source, Path(root), read_source)
    compile_circuit(source if mixed is None else mixed.electrical, mode=mode,
                    render_only=True, path=Path(root), read_source=read_source)


def edit_value(circuit, name, value, root, source, read_source):
    part = next(p for p in circuit.components if p.name == name)
    if part.kind not in {'R', 'C', 'L', 'Z', 'P', 'D'}:
        raise ValueError('Value editing is available for resistors, capacitors, inductors, impedances, potentiometers and diodes.')
    if value.strip():
        if part.kind == 'D':
            parse_diode('D.' + (part.diode.kind if part.diode else 'rect'), value)
        elif part.kind == 'P':
            parse_potentiometer(value)
        else:
            scalar(value, UNITS[part.kind])
    if any(c in value for c in ';\r\n#{}'):
        raise ValueError('Enter a component value, such as 1k, 100n, 10m, or 2-j2 for an impedance.')
    path, before, offset, match = source_target(circuit, name, root, source, read_source)
    groups = match.groupdict()
    if 'value' not in groups:
        raise ValueError('Edit the parameter or shared definition that supplies this value in the IDE.')
    replacement = value.strip()
    if 'value_clause' in groups and groups['value_clause'] is None:
        start = end = match.end('name')
        replacement = f'({replacement})' if replacement else ''
    elif 'a' in groups and not replacement:
        # Legacy node rows need an explicit placement when their value is removed.
        start = match.start()
        end = start + len(match[0].rstrip())
        replacement = f'{match["name"]} between({match["a"]}, {match["b"]})'
    else:
        start, end = _value_span(match)
        if 'value_clause' in groups and not replacement:
            clause_start, clause_end = match.span('value_clause')
            if before[offset+clause_start:offset+clause_end] == match['value_clause']:
                start, end = clause_start, clause_end
    if before[offset+start:offset+end] != match.string[start:end]:
        raise ValueError('This value contains a comment. Edit it in the IDE to keep the comment.')
    after = before[:offset+start] + replacement + before[offset+end:]
    def reader(filename):
        return after if Path(filename).resolve() == path else read_source(filename)
    _check_compiles(after if path == Path(root).resolve() else source, circuit.mode, root, reader)
    return SourceEdit(path, before, after, f'Change {match["name"]} value')


# Canonicalize the selected state while preserving terminal names, surrounding whitespace,
# and comments; shared-definition edits continue to affect all of that definition's instances.
def edit_switch(circuit, name, closed, root, source, read_source):
    """Change one manual switch state without changing its connections."""
    part = next(p for p in circuit.components if p.name == name)
    if part.kind != 'K' or not isinstance(closed, bool):
        raise ValueError('Choose an open or closed state for a manual switch.')
    path, before, offset, match = source_target(circuit, name, root, source, read_source)
    groups = match.groupdict()
    if 'value' not in groups:
        raise ValueError('Edit this generated switch in its source definition.')
    replacement = 'closed' if closed else 'open'
    if 'value_clause' in groups and groups['value_clause'] is None:
        start = end = match.end('name')
        replacement = f'({replacement})'
    else:
        start, end = _value_span(match)
    after = before[:offset+start] + replacement + before[offset+end:]

    def reader(filename):
        return after if Path(filename).resolve() == path else read_source(filename)

    _check_compiles(after if path == Path(root).resolve() else source, circuit.mode, root, reader)
    return SourceEdit(path, before, after, f'{"Close" if closed else "Open"} {match["name"]}')
