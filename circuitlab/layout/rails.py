"""Draw busy supply, reference and bias nets as matching labels instead of long wires."""
# A rail reaches many parts, so wiring it crosses most of the drawing. The automatic layout
# gives every rail pin its own short stub ending in a named connector, exactly as the labeled
# view does for all nets. The general router never learns about rails: it is handed a copy of
# the circuit in which each rail pin sits on a private one-pin net, which it already draws as
# a stub and connector, and the finished drawing is then mapped back onto the real circuit.
# Chip drawings keep their placement instead: label_rails cuts the finished rail wiring back
# to the first stretch leaving each pin.

from collections import Counter, defaultdict
from dataclasses import replace
from itertools import count
from math import dist

from circuitlab.layout.checks import mark_crossings
from circuitlab.layout.geometry import along
from circuitlab.layout.wire_edit import clean_point, wire_graph

RAIL_PINS = 5        # pins on a net held by a steady source before it is labeled
SUPPLY_PINS = 4      # pins on a net feeding amplifier supply pins before it is labeled
SUPPLY_PIN_NAMES = frozenset({"vcc", "vdd", "vee", "vss", "vplus", "vminus", "vpos", "vneg", "vp", "vn",
                              "v+", "v-", "vs+", "vs-", "avdd", "avss", "dvdd", "dvss"})
STUB = .72           # lead left on a rail pin, as long as the one a lone pin gets
LOCAL = 3            # rail pins with no more wire than this between them keep it and share a label
NET_FIELDS = ("p", "n", "in_plus", "in_minus", "base", "wiper", "vplus", "vminus", "gain1", "gain8", "bypass")
_PRIVATE = 0xE000    # first private-use code point; one marks each split pin


def rail_nets(circuit, boundary=()):
    """Nets to draw as labels: busy supplies and steady references, never the signal path."""
    parts = circuit.components
    pins = Counter(net for part in parts for net in part.terminal_nets if net)
    supplies = {net for part in parts for net in (part.vplus, part.vminus) if net}
    # A chip names its own supply pins, whatever kind of source the file ties them to.
    supplies.update(net for part in parts for pin, net in part.package_pins
                    if str(pin).casefold() in SUPPLY_PIN_NAMES)
    held = set()
    sources = [part for part in parts if part.is_source]
    # A circuit's only source is its input, however many branches it feeds.
    if len(sources) > 1:
        for part in sources:
            steady = part.dc_only or circuit.mode == "dc" or not part.value
            if part.kind == "V" and steady:
                held.update(live for live, other in ((part.p, part.n), (part.n, part.p))
                            if other in circuit.grounds)
    rails = ({net for net in held if pins[net] >= RAIL_PINS}
             | {net for net in supplies if pins[net] >= SUPPLY_PINS})
    # Ports keep their own markers, and nets read by an equation stay whole for its inputs.
    fixed = set(circuit.grounds).union(boundary, circuit.connector_pins, circuit.terminals or (), circuit.port or ())
    fixed.update(net for part in parts if part.behavior for net in part.behavior.inputs)
    return frozenset(rails - fixed)


def split_rails(circuit, rails):
    """Copy the circuit with every rail pin on its own net; return it and {private net: rail}."""
    alias, marks = {}, count(_PRIVATE)

    def private(net):
        if net not in rails:
            return net
        name = net + chr(next(marks))
        alias[name] = net
        return name

    parts = []
    for part in circuit.components:
        changes = {name: private(getattr(part, name)) for name in NET_FIELDS if getattr(part, name) in rails}
        parts.append(replace(part, **changes) if changes else part)
    return replace(circuit, components=parts), alias


def _captions(others, rails):
    """One display name per rail that none of the other connectors uses."""
    taken = {name.casefold(): net for net, _, name, *_ in others}
    captions = {}
    for rail in sorted(rails):
        plain = "." not in rail and not rail.startswith("@") and len(rail) <= 16
        base = caption = rail if plain else "RAIL"
        number = 1
        while taken.get(caption.casefold(), rail) != rail:
            number += 1
            caption = f"{base}{number}"
        taken[caption.casefold()] = rail
        captions[rail] = caption
    return captions


def restore_rails(circuit, drawing, alias):
    """Map a drawing of the split circuit back onto the real parts and net names."""
    if drawing is None or not alias:
        return drawing
    parts = {part.name: part for part in circuit.components}
    if any(part.name not in parts for part, *_ in drawing.symbols):
        return None
    captions = _captions([port for port in drawing.connectors if port[0] not in alias], set(alias.values()))

    def real(net):
        return alias.get(net, net)

    def merged(by_net):
        result = defaultdict(list)
        for net, items in by_net.items():
            result[real(net)].extend(items)
        return dict(result)

    return replace(
        drawing,
        symbols=[(parts[part.name], a, b, top) for part, a, b, top in drawing.symbols],
        wires=merged(drawing.wires),
        junctions=merged(drawing.junctions),
        labels={real(net): at for net, at in drawing.labels.items()},
        crossings={(real(net), a, b): gaps for (net, a, b), gaps in drawing.crossings.items()},
        connectors=[(real(net), at, captions[alias[net]] if net in alias else name, *rest)
                    for net, at, name, *rest in drawing.connectors],
    )


def _local_paths(graph, start, pins):
    """Wire paths from one rail pin to the others no more than LOCAL away."""
    pending = [(0, (start,))]
    while pending:
        length, path = pending.pop()
        for point in graph[path[-1]]:
            reach = length + dist(path[-1], point)
            if point in path or reach > LOCAL:
                continue
            if point in pins:
                yield path + (point,)
            else:
                pending.append((reach, path + (point,)))


def label_rails(drawing, rails):
    """Cut each rail's wiring back to a short lead and a matching label at every pin.

    The parts stay where they are, and pins a short wire apart keep it and share one label.
    Returns None when some group of pins has no wire end to carry its label.
    """
    pins = defaultdict(set)
    for net, point in drawing.pins():
        if net in rails:
            pins[net].add(clean_point(point))
    captions = _captions(drawing.connectors, pins)
    wires, junctions, labels = dict(drawing.wires), dict(drawing.junctions), dict(drawing.labels)
    connectors = list(drawing.connectors)
    for net, points in sorted(pins.items()):
        graph = wire_graph(drawing.wires.get(net, ()), points)
        island, kept = {pin: {pin} for pin in points}, set()
        for pin in sorted(points):
            for path in _local_paths(graph, pin, points):
                kept.update(map(frozenset, zip(path, path[1:])))
                joined = set(path).union(*(island.get(point, ()) for point in path))
                island.update(dict.fromkeys(joined, joined))
        groups = sorted({id(group): group for group in island.values()}.values(), key=min)
        if len(groups) < 2:
            continue                 # one tight cluster reads best as the wiring it already has
        leads = sorted(tuple(sorted(edge)) for edge in kept)
        for group in groups:
            exits = sorted((a, b) for a in group for b in graph[a] if b not in group)
            if not exits:
                return None
            a, b = exits[0]
            length = dist(a, b)
            end = clean_point(along(a, b, min(STUB, length / 3 if b in island else length) / length))
            leads.append((a, end))
            connectors.append((net, end, captions[net], end[0] < a[0], end[1] < a[1]))
        ends = Counter(point for edge in leads for point in edge)
        wires[net] = leads
        junctions[net] = [point for point in map(clean_point, drawing.junctions.get(net, ()))
                          if ends[point] > 2 - (point in points)]
        labels.pop(net, None)
    if len(connectors) == len(drawing.connectors):
        return drawing
    result = replace(drawing, wires=wires, connectors=connectors, junctions=junctions, labels=labels, crossings={})
    # Wires that hopped over a rail no longer need their gaps.
    marked = replace(result, junctions={}, labels={})
    mark_crossings(marked)
    return replace(result, crossings=marked.crossings)
