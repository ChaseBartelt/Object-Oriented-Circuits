"""Mixed documents: electrical parts that set a digital design's inputs.

A document with adc(net, SIGNAL, low, high) rows pairs an electrical circuit
(supplies, potentiometers, dividers) with a digital main in the same file.
Each side compiles from its own copy of the source in which the other side's
lines are blank, so diagnostics keep their line numbers. The adc rows join
them: the DC voltage on an electrical net, scaled from low to high volts,
sets a top-level digital input (0 at low, the input's top value at high,
clamped outside). A 1-bit input reads 1 from halfway up.
"""

from dataclasses import dataclass, replace
from math import floor
import re

from circuitlab.language.comments import mask_comments
from circuitlab.language.linked import read_includes
from circuitlab.language.syntax import (
    CHIP, DIGITAL_MAIN, INCLUDE, PIN_DIRECTION, PIN_DIRECTION_BLOCK, has_chip, source_rows,
)
from circuitlab.math.numbers import real, scalar
from circuitlab.model.graph import CircuitError, MethodInstance

ADC = re.compile(r"adc\s*\((.*)\)\s*;?", re.I | re.S)
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
USAGE = ("Use adc(net, SIGNAL, low, high), for example adc(knob, PITCH_HZ, 0V, 3.3V), "
         "or adc(net, SIGNAL, high) to start at 0 V.")


@dataclass(frozen=True)
class AdcLink:
    """One electrical net read into one digital input."""

    net: str
    signal: str
    low: float
    high: float
    line: int

    def value(self, voltage, width):
        """The input value for a voltage: low maps to 0, high to the top value."""
        top = (1 << width) - 1
        fraction = (voltage - self.low) / (self.high - self.low)
        return min(top, max(0, floor(fraction * top + .5)))  # halfway rounds up

    def describe(self, voltage=None):
        reading = "" if voltage is None else f" = {voltage:.4g} V"
        return f"Set by the schematic: {self.net}{reading} ({self.low:g} V to {self.high:g} V)"


@dataclass(frozen=True)
class MixedSource:
    """The electrical and digital halves of one document, and their links."""

    electrical: str
    digital: str
    links: tuple


def parse_adc(arguments, line):
    fields = [field.strip() for field in arguments.split(",")]
    if len(fields) not in (3, 4) or not all(NAME.fullmatch(name) for name in fields[:2]):
        raise CircuitError(USAGE, line)
    try:
        volts = [real(scalar(text, "V")) for text in fields[2:]]
    except CircuitError as error:
        raise CircuitError(f"{error.message} {USAGE}", line) from error
    low, high = ([0.0] + volts) if len(volts) == 1 else volts
    if not high > low:
        raise CircuitError("adc needs a high voltage above its low voltage.", line)
    return AdcLink(fields[0], fields[1], low, high, line)


def _include_is_digital(row, path, read_source):
    files, _ = read_includes(row, path, read_source)
    return any(has_chip(text) for text in files.values())


def split_mixed(source, path=None, read_source=None):
    """Split a document with adc rows; None when it has none."""
    rows = list(source_rows(source))
    if not any(ADC.fullmatch(text) for text, _, _ in rows):
        return None
    # Top-level items in order: (first line, side), side being "electrical",
    # "digital" or "link". A block runs from its header to its closing brace
    # and is digital when its body declares inputs or outputs.
    items, links, depth, block = [], [], 0, None
    for text, line, _ in rows:
        if depth:
            if depth == 1 and (PIN_DIRECTION.fullmatch(text) or PIN_DIRECTION_BLOCK.fullmatch(text)):
                block[1] = "digital"
            if text == "}":
                depth -= 1
            elif text.endswith("{"):
                depth += 1
            continue
        if CHIP.fullmatch(text) or DIGITAL_MAIN.fullmatch(text):
            depth, block = 1, [line, "electrical"]
            items.append(block)
        elif match := ADC.fullmatch(text):
            links.append(parse_adc(match[1], line))
            items.append([line, "link"])
        elif INCLUDE.fullmatch(text):
            items.append([line, "digital" if _include_is_digital(text, path, read_source) else "electrical"])
        else:
            items.append([line, "electrical"])
    if not any(side == "digital" for _, side in items):
        raise CircuitError("adc sets an input of a digital main in this file; add one with input "
                           "declarations, or include the file that defines it.", links[0].line)
    # Each physical line belongs to the item that starts on it or before it.
    # Comment-only and blank lines stay in both halves.
    lines = source.splitlines(keepends=True)
    masked = mask_comments(source).splitlines()
    owner = [None] * len(lines)
    for index, (first, side) in enumerate(items):
        if index + 1 < len(items) and items[index + 1][0] == first and items[index + 1][1] != side:
            raise CircuitError("Put adc rows, digital blocks and electrical parts on separate lines.", first)
        last = items[index + 1][0] - 1 if index + 1 < len(items) else len(lines)
        for number in range(first, last + 1):
            owner[number - 1] = side

    def keep(sides):
        return "".join(
            text if owner[index] in sides or index >= len(masked) or not masked[index].strip()
            else ("\n" if text.endswith("\n") else "")
            for index, text in enumerate(lines))

    return MixedSource(keep({None, "electrical"}), keep({None, "digital"}), tuple(links))


def wire_names(circuit):
    """Every wire a compiled circuit's parts connect to."""
    return {net for part in circuit.components for net in part.terminal_nets if net}


def check_links(mixed, design, circuit=None):
    """Each link reads a wire of the compiled electrical circuit (when given)
    into an input of the digital main."""
    if design is None:
        return
    if len(design.modules) != 1:
        raise CircuitError("adc needs one digital main to set inputs on.", mixed.links[0].line)
    directions = dict(design.modules[0][1])
    nodes = None if circuit is None else wire_names(circuit)
    for link in mixed.links:
        if directions.get(link.signal) != "input":
            inputs = ", ".join(name for name, kind in directions.items() if kind == "input") or "none"
            raise CircuitError(f"adc: {link.signal} is not an input of the digital main (inputs: {inputs}).",
                               link.line)
        if nodes is not None and link.net not in nodes:
            raise CircuitError(f"adc: the electrical circuit has no wire named {link.net}.", link.line)


def draw_design(drawing, mixed, design, path=None):
    """Add the digital design's chips to the electrical drawing, in place.

    A linked input's pin sits on its electrical wire, so the schematic wires
    the potentiometer's wiper straight to the chip. Other top-level signals
    keep their names as labelled pins (with "_logic" added when an electrical
    wire already uses the name, so the two are never joined by accident).
    """
    if len(design.modules) != 1:
        return
    wires = wire_names(drawing)
    links = {link.signal: link.net for link in mixed.links}

    def net(name):
        if name in links:
            return links[name]
        return f"{name}_logic" if name in wires else name

    name, pins, body, _ = design.modules[0]
    # Like a digital file's drawing: its top-level chips, or main as one block.
    chips = design.instances if design.named_wires else (
        MethodInstance("chip", name, None, tuple((pin, pin) for pin, _ in pins), body, path=path),)
    offset = len(drawing.instances)
    for chip in chips:
        drawing.instances.append(replace(
            chip, parent=None if chip.parent is None else chip.parent + offset,
            pins=tuple((pin, net(signal)) for pin, signal in chip.pins)))
    drawing.named_wires.update(net(signal) for signal in design.named_wires if signal not in links)


def link_voltages(mixed, solution):
    """{link: DC voltage} for each link whose net the solution has."""
    network = None if solution is None else solution.network
    if network is None or solution.circuit.mode != "dc":
        return {}
    voltages = {}
    for link in mixed.links:
        if link.net in network.nodes:
            voltage = network.voltage[network.nodes.index(link.net)]
            voltages[link] = float(getattr(voltage, "real", voltage))
    return voltages
