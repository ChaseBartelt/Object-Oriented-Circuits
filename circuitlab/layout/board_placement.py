"""Compact movable perfboard parts while respecting physical locks and spans."""

from collections import Counter, defaultdict
from dataclasses import replace
from functools import lru_cache
from math import ceil, floor
from statistics import median
from time import monotonic

from circuitlab.layout.assignment import PASSIVES, _tree_length
from circuitlab.layout.board_routing import _groups, optimize_board_wiring
from circuitlab.layout.geometry import routed_pins, symbol_bounds
from circuitlab.layout.perfboard import excluded_parts, valid_perfboard_layout
from circuitlab.layout.route_quality import wiring_cost
from circuitlab.layout.stage_selection import local_stage_selection
from circuitlab.layout.wire_edit import clean_point


@lru_cache(maxsize=8192)
def _footprint(symbol, turns):
    contacts = [at for _, at in routed_pins(symbol, turns, 1)]
    first, last = symbol_bounds(symbol, turns, body_only=True)
    left = min(first[0], last[0], *(x for x, _ in contacts))
    right = max(first[0], last[0], *(x for x, _ in contacts))
    bottom = min(first[1], last[1], *(y for _, y in contacts))
    top = max(first[1], last[1], *(y for _, y in contacts))
    holes = frozenset((x, y) for x in range(ceil(left - 1e-7), floor(right + 1e-7) + 1)
                      for y in range(ceil(bottom - 1e-7), floor(top + 1e-7) + 1))
    return contacts, holes, (left, bottom, right, top)


def _compactness(drawing, excluded):
    bounds = [_footprint(symbol, drawing.rotations.get(symbol[0].name, 0))[2]
              for symbol in drawing.symbols if symbol[0].name not in excluded]
    if not bounds:
        return 0.0
    width = max(box[2] for box in bounds) - min(box[0] for box in bounds)
    height = max(box[3] for box in bounds) - min(box[1] for box in bounds)
    chips = [(a[0] + b[0]) / 2 for part, a, b, _ in drawing.symbols
             if part.kind == "H" and not part.base and part.name not in excluded]
    alignment = sum(abs(x - median(chips)) for x in chips) if chips else 0
    upright = sum(min(turns, 4 - turns) for part, *_ in drawing.symbols
                  if part.kind == "H" and not part.base and part.name not in excluded
                  for turns in (drawing.rotations.get(part.name, 0),))
    return .04 * width * height + .3 * (width + height) + 1.2 * alignment + 8 * upright


class _PlacementSearch:
    def __init__(self, circuit, drawing, reference):
        self.circuit, self.original, self.current = circuit, drawing, drawing
        self.excluded = excluded_parts(circuit)
        self.fixed = self.excluded | drawing.locked_parts
        self.groups = _groups(reference, drawing)
        locations = {(owner[0], clean_point(at)): owner for owner, group in self.groups.items() for at in group["points"]}
        self.memberships, used = {}, defaultdict(Counter)
        for symbol in drawing.symbols:
            name = symbol[0].name
            for index, (net, at) in enumerate(routed_pins(symbol, drawing.rotations.get(name, 0), 1)):
                owner = locations.get((net, clean_point(at)), (net, None))
                self.memberships[name, index] = owner
                used[owner][clean_point(at)] += 1
        self.anchors = {owner: list((Counter(map(clean_point, group["points"])) - used[owner]).elements())
                        for owner, group in self.groups.items()}
        self.deadline, self.evaluations = monotonic() + 1.5, 0

    def expired(self):
        return self.evaluations >= 4000 or monotonic() >= self.deadline

    def points(self, drawing):
        result = {owner: list(points) for owner, points in self.anchors.items()}
        for symbol in drawing.symbols:
            name = symbol[0].name
            for index, (net, at) in enumerate(routed_pins(symbol, drawing.rotations.get(name, 0), 1)):
                owner = self.memberships.get((name, index), (net, None))
                result.setdefault(owner, []).append(clean_point(at))
        return result

    def score(self, drawing):
        self.evaluations += 1
        return sum(_tree_length(tuple(sorted(set(points)))) for points in self.points(drawing).values()) + _compactness(drawing, self.excluded)

    def fits(self, drawing, names):
        occupied = set()
        for symbol in drawing.symbols:
            if symbol[0].name not in names:
                occupied.update(_footprint(symbol, drawing.rotations.get(symbol[0].name, 0))[1])
        spec = self.circuit.perfboard
        for symbol in drawing.symbols:
            if symbol[0].name not in names:
                continue
            contacts, holes, (left, bottom, right, top) = _footprint(symbol, drawing.rotations.get(symbol[0].name, 0))
            if (any(abs(value - round(value)) > 1e-7 for at in contacts for value in at)
                    or any(x < 0 or x >= spec.column_count or y > 0 or y <= -spec.row_count for x, y in contacts)
                    or left < -.5 or right > spec.column_count - .5 or top > .5 or bottom < -spec.row_count + .5
                    or holes & occupied):
                return False
            occupied.update(holes)
        return True

    def translated(self, drawing, names, dx, dy):
        symbols = [(part, (a[0] + dx, a[1] + dy), (b[0] + dx, b[1] + dy), top)
                   if part.name in names else (part, a, b, top) for part, a, b, top in drawing.symbols]
        return replace(drawing, symbols=symbols, positions={part.name: a for part, a, *_ in symbols})

    def clusters(self):
        chips = [symbol for symbol in self.current.symbols if symbol[0].kind == "H" and not symbol[0].base]
        for chip in chips:
            if chip[0].name in self.fixed or self.expired():
                continue
            names = local_stage_selection(self.circuit, self.current, {chip[0].name}) - self.fixed
            original, best_cost = self.current, self.score(self.current)
            own = _footprint(chip, original.rotations.get(chip[0].name, 0))[2]
            for other in chips:
                if other[0].name == chip[0].name:
                    continue
                target = _footprint(other, original.rotations.get(other[0].name, 0))[2]
                dx = round(other[1][0] - chip[1][0])
                for dy in (floor(target[1] - own[3] - 2), ceil(target[3] - own[1] + 2)):
                    candidate = self.translated(original, names, dx, dy)
                    if self.fits(candidate, names):
                        value = self.score(candidate)
                        if value < best_cost - 1e-7:
                            self.current, best_cost = candidate, value

    def parts(self):
        for _ in range(2):
            improved = False
            for index in sorted(range(len(self.current.symbols)), key=lambda i: (self.current.symbols[i][0].kind != "H", i)):
                original = self.current
                symbol = original.symbols[index]
                part, a, b, top = symbol
                if part.name in self.fixed or self.expired():
                    continue
                turns = original.rotations.get(part.name, 0)
                targets = self.points(original)
                best, best_cost = original, self.score(original)
                if part.kind in PASSIVES:
                    rotations_to_try = (turns, (turns + 1) % 4, (turns + 2) % 4, (turns + 3) % 4)
                elif part.kind == "H" and not part.base:
                    rotations_to_try = tuple(dict.fromkeys((0, turns)))
                else:
                    rotations_to_try = (turns,)
                for rotation in rotations_to_try:
                    prototype = part, a, b, top
                    anchor = routed_pins(prototype, rotation, 1)[0][1]
                    dx, dy = (round(value) - value for value in anchor)
                    prototype = part, (a[0] + dx, a[1] + dy), (b[0] + dx, b[1] + dy), top
                    shifts = {(0, 0)}
                    center = tuple((x + y) / 2 for x, y in zip(prototype[1], prototype[2]))
                    neighbors = sorted((other for other in original.symbols if other[0].name != part.name),
                                       key=lambda other: sum(abs((other[1][axis] + other[2][axis]) / 2 - center[axis])
                                                             for axis in (0, 1)))[:2]
                    for other in neighbors:
                        target = tuple((x + y) / 2 for x, y in zip(other[1], other[2]))
                        for x, y in ((3, 0), (-3, 0), (0, 3), (0, -3)):
                            shifts.add((round(target[0] - center[0]) + x, round(target[1] - center[1]) + y))
                    for pin, (_, at) in enumerate(routed_pins(prototype, rotation, 1)):
                        owner = self.memberships[part.name, pin]
                        nearby = sorted(set(targets[owner]) - {clean_point(at)}, key=lambda p: (abs(p[0] - at[0]) + abs(p[1] - at[1]), p))[:4]
                        for point in nearby:
                            for x, y in ((1, 0), (-1, 0), (0, 1), (0, -1), (2, 0), (-2, 0), (0, 2), (0, -2)):
                                shifts.add((round(point[0] - at[0]) + x, round(point[1] - at[1]) + y))
                    for dx, dy in sorted(shifts, key=lambda offset: (abs(offset[0]) + abs(offset[1]), offset)):
                        if self.expired():
                            break
                        moved = part, (prototype[1][0] + dx, prototype[1][1] + dy), (prototype[2][0] + dx, prototype[2][1] + dy), top
                        symbols = list(original.symbols)
                        symbols[index] = moved
                        rotations = dict(original.rotations)
                        if rotation:
                            rotations[part.name] = rotation
                        else:
                            rotations.pop(part.name, None)
                        candidate = replace(original, symbols=symbols, rotations=rotations,
                                            positions={part.name: first for part, first, *_ in symbols})
                        if self.fits(candidate, {part.name}):
                            value = self.score(candidate)
                            if value < best_cost - 1e-7:
                                best, best_cost = candidate, value
                if best is not original:
                    self.current, improved = best, True
            if not improved or self.expired():
                break


def optimize_board_placement(circuit, drawing, *, reference=None):
    """Compact unlocked parts and finish with safe routing on both board faces."""
    if circuit.perfboard is None:
        return drawing
    reference = reference or drawing
    baseline = optimize_board_wiring(circuit, drawing, reference=reference)
    search = _PlacementSearch(circuit, drawing, reference)
    search.clusters()
    search.parts()
    candidate = search.current
    if candidate.symbols == drawing.symbols and candidate.rotations == drawing.rotations:
        return baseline
    if not valid_perfboard_layout(circuit, candidate, wiring=False):
        return baseline
    candidate = optimize_board_wiring(circuit, candidate, reference=reference)
    if not valid_perfboard_layout(circuit, replace(candidate, wires_visible=True), wiring=True):
        return baseline
    if not valid_perfboard_layout(circuit, replace(baseline, wires_visible=True), wiring=True):
        return candidate
    old = wiring_cost(baseline) + _compactness(baseline, search.excluded)
    new = wiring_cost(candidate) + _compactness(candidate, search.excluded)
    return candidate if new < old - 1e-7 else baseline
