"""Compact functional diagrams derived from compiled digital signal metadata."""
# Functional blocks come from compiled signal dependencies rather than parsing source again.
# Group compatible output/display bits for readability, condense dependency cycles for layout,
# and retain the exact live signal identities behind every painted block and arrow.

from collections import Counter, defaultdict
from dataclasses import dataclass
import math
import re

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPainterPathStroker, QPen, QPolygonF
from PySide6.QtWidgets import QGraphicsItem, QGraphicsObject, QStyleOptionGraphicsItem

from circuitlab.layout.logic import LogicGeometry
from circuitlab.viewer.name_groups import NameGroup, group_rows


WIDTH, HEIGHT, COLUMN, ROW = 176, 62, 246, 84
FAN_IN_LIMIT = 4  # more incoming wires than this meet at one arrow on the block
GROUP_BLOCKS_OVER = 24  # bigger graphs fold name families (R0–R12, IRQ0_*) into one block
GROUP_BLOCKS_SHOWN = 40  # past this, consecutive rows bundle into openable sections
WIRES_SHOWN = 160  # denser graphs draw a block's wires only while it is hovered


# Collapse strongly connected dependencies before assigning columns so feedback does not
# make a topological layering pass loop forever.
def _layers(names, edges):
    """Condense feedback cycles before assigning dependency columns."""
    children, parents = defaultdict(list), defaultdict(list)
    for source, target in edges:
        children[source].append(target)
        parents[target].append(source)

    # Reverse finish order gives a topological order of strongly connected
    # components. Explicit stacks also handle long chains without recursion.
    visited, finished = set(), []
    for name in names:
        if name in visited:
            continue
        visited.add(name)
        pending = [(name, iter(children[name]))]
        while pending:
            source, targets = pending[-1]
            if (target := next(targets, None)) is None:
                finished.append(source)
                pending.pop()
            elif target not in visited:
                visited.add(target)
                pending.append((target, iter(children[target])))
    owner, groups = {}, []
    for name in reversed(finished):
        if name in owner:
            continue
        index = len(groups)
        owner[name] = index
        members, pending = [], [name]
        while pending:
            target = pending.pop()
            members.append(target)
            for source in parents[target]:
                if source not in owner:
                    owner[source] = index
                    pending.append(source)
        groups.append(members)

    ranks = [0] * len(groups)
    for index, members in enumerate(groups):
        for source in members:
            for target in children[source]:
                target_group = owner[target]
                if target_group != index:
                    ranks[target_group] = max(ranks[target_group], ranks[index] + 1)

    rows, positions = defaultdict(int), {}
    for name in names:
        column = ranks[owner[name]]
        positions[name] = column, rows[column]
        rows[column] += 1
    return positions


@dataclass(frozen=True)
class BehaviorBlock:
    name: str
    kind: str
    width: int
    members: tuple[str, ...]
    caption: str
    detail: str
    states: tuple[str, ...] = ()
    group_key: str = ""  # set for a folded name family (kind 'group')
    opened: bool = False  # an opened family keeps a header block to close it
    member_widths: tuple[int, ...] = ()

    @property
    def title(self):
        return self.name.removeprefix('ooc_logic.')

    def value(self, values):
        if self.group_key or any(name not in values for name in self.members):
            return None
        if len(self.members) == 1:
            return values[self.members[0]]
        return sum(values[name] << index for index, name in enumerate(self.members))

    def value_text(self, values):
        if self.group_key:
            levels = [values.get(name) for name in self.members]
            if self.member_widths and set(self.member_widths) == {1} and None not in levels:
                return f'{sum(map(bool, levels))} of {len(levels)} high'
            return f'{len(self.members)} signals'
        value = self.value(values)
        if value is None:
            return '—'
        state = next((name.rsplit('.', 1)[-1] for name in self.states if values.get(name) == value), None)
        return f'{state} ({value})' if state else str(value) if self.width == 1 else f'0x{value:X}'


# Group only output bits whose compiled dependencies justify one functional block.
# Keep every source binding available so grouped shapes still probe the correct signal.
def behavior_graph(simulation, *, open_groups=frozenset()):
    """Group physical displays and proven output slices; retain dependencies.

    A graph with more than GROUP_BLOCKS_OVER blocks also folds name families
    into one 'group' block each, unless their key is in open_groups.
    """
    blocks, edges = _behavior_blocks(simulation)
    if len(blocks) <= GROUP_BLOCKS_OVER:
        return blocks, edges
    return fold_name_groups(blocks, edges, open_groups)


def fold_name_groups(blocks, edges, open_groups=frozenset()):
    """Replace name families (and, on huge graphs, sections) with one block each.

    Wires merge onto the group blocks. An opened group keeps a header block to
    close it and shows its contents, whose own groups stay folded until opened.
    Ports fold too (r0–r12 outputs): on a big block they are much of the clutter.
    """
    rows = group_rows(list(blocks), when_over=0, max_rows=GROUP_BLOCKS_SHOWN)
    owner, folded = {}, {}

    def add(rows):
        for row in rows:
            if not isinstance(row, NameGroup):
                folded[row] = blocks[row]
                owner[row] = row
                continue
            opened = row.key in open_groups
            label = row.label + (' ▾' if opened else '')
            members = [blocks[name] for name in row.members]
            widths = tuple(member.width for member in members)
            listed = ', '.join(member.title for member in members[:40]) + ('…' if len(members) > 40 else '')
            kind = 'section' if row.children else 'family'
            folded[label] = BehaviorBlock(
                label, 'group', sum(widths), tuple(signal for member in members for signal in member.members),
                f'{len(members)} blocks · click to ' + ('close' if opened else 'open'),
                f'{row.label}: {kind} of {len(members)} blocks\n{listed}', group_key=row.key, opened=opened,
                member_widths=widths)
            if opened:
                add(row.children or row.members)
            else:
                owner.update((name, label) for name in row.members)

    add(rows)
    # Wires inside one closed group stay inside it.
    merged = tuple(dict.fromkeys((owner[source], owner[target]) for source, target in edges
                                 if owner[source] != owner[target] or source == target
                                 and folded[owner[source]].group_key == ''))
    return folded, merged


def _behavior_blocks(simulation):
    sim = simulation
    kinds = getattr(sim, 'signal_kinds', {})
    expressions = getattr(sim, 'signal_expressions', {})
    clocks = getattr(sim, 'signal_clocks', {})
    names = [name for name in sim.signals if name not in sim.clocks and kinds.get(name) != 'constant']
    bundles = defaultdict(list)
    displays = defaultdict(list)
    for name in sim.outputs:
        # On DE10-Lite the first digit identifies the display, the second its
        # segment. Group the physical display even when separate expressions
        # drive its segments; the edges below retain all their dependencies.
        display = re.fullmatch(r'((?:\w+\.)*HEX[0-5])([0-7])', name)
        if display and sim.signals[name] == 1:
            displays[display[1]].append((int(display[2]), name))
            continue
        output = re.fullmatch(r'(.+?)(\d+)', name)
        expression = re.fullmatch(re.escape(name) + r'\s*=\s*([\w.]+)(?:\[(\d+):(\d+)\])?\[(\d+)\]', expressions.get(name, ''))
        if output and expression and sim.signals[name] == 1:
            index, bit = int(output[2]), int(expression[4]) + int(expression[3] or 0)
            bundles[output[1], expression[1], bit - index].append((index, name))
    grouped = {}
    for prefix, entries in displays.items():
        entries.sort()
        if [index for index, _ in entries] != list(range(8)):
            continue
        members = tuple(member for _, member in entries)
        block = BehaviorBlock(f'{prefix}[7:0]', 'output', 8, members,
                              'Seven-segment display · active low',
                              'Bits 0–6: a–g; bit 7: decimal point\n' + ', '.join(members))
        grouped.update((member, block) for member in members)
    for (prefix, driver, offset), entries in bundles.items():
        entries.sort()
        runs = []
        for entry in entries:
            if not runs or entry[0] != runs[-1][-1][0] + 1:
                runs.append([])
            runs[-1].append(entry)
        for run in runs:
            if len(run) < 2:
                continue
            low, high = run[0][0], run[-1][0]
            name = f'{prefix}[{high}:{low}]'
            members = tuple(member for _, member in run)
            block = BehaviorBlock(name, 'output', len(run), members,
                                  f'{driver}[{high + offset}:{low + offset}]',
                                  'Output bus\n' + ', '.join(members) + '\nDriven by ' + driver)
            grouped.update((member, block) for member in members)
    blocks = {}
    owner = {}
    for name in names:
        block = grouped.get(name)
        if block is None:
            kind = 'input' if name in sim.inputs else 'output' if name in sim.outputs else kinds.get(name, 'register')
            width = sim.signals[name]
            expression = expressions.get(name, '')
            states = []
            caption = f'{width}-bit {kind}'
            if kind == 'register' and re.search(re.escape(name) + r'\s*=\s*\(' + re.escape(name) + r'\s*[+-]', expression):
                caption = f'Counter / accumulator · {width} bit'
            elif kind == 'register':
                assigned = ' '.join(re.findall(re.escape(name) + r'\s*=\s*([^\n]+)', expression))
                states = [source for source in sim.dependencies.get(name, ())
                          if kinds.get(source) == 'constant' and re.search(r'\b' + re.escape(source) + r'\b', assigned)]
                if len(states) >= 2:
                    caption = f'State machine · {width} bit'
            elif kind in {'output', 'wire'} and '?' in expression:
                caption = f'{width}-bit select'
            elif kind in {'output', 'wire'}:
                operations = [label for token, label in (('&', 'AND'), ('|', 'OR'), ('^', 'XOR'), ('!', 'NOT'))
                              if token in expression]
                if operations:
                    caption = ' / '.join(operations)
            if clock := clocks.get(name):
                caption += ' · ↑'
            period = re.search(re.escape(name) + r' == (\d+)', expression)
            if re.search(r'(?:^|\.)ooc_every_\d+$', name) and period and getattr(sim, 'frequency', 0):
                milliseconds = (int(period[1]) + 1) * 1000 / sim.frequency
                caption = f'Every {milliseconds:g} ms · ↑'
            constants = [source for source in sim.dependencies.get(name, ()) if kinds.get(source) == 'constant']
            detail = f'{name}\n{kind}, {width} bit(s)'
            if clock:
                detail += f'\nClock: {clock}'
            if expression:
                detail += '\n' + expression[:500]
            if constants:
                detail += '\nConstants: ' + ', '.join(constants)
            block = BehaviorBlock(name, kind, width, (name,), caption, detail, tuple(states))
        blocks[block.name] = block
        owner[name] = block.name
    edges = tuple(dict.fromkeys((owner[source], owner[target]) for target in names
                                for source in sim.dependencies.get(target, ()) if source in owner))
    return blocks, edges


def too_dense(blocks, edges):
    """Too many dependencies to draw at once: show each block's only while hovered.

    Sections of a large flat design depend on each other almost all-to-all; a
    few hundred crossing wires carry no information, and their feedback lanes
    stack into a wall. Such graphs lay out as a compact grid instead.
    """
    return len(edges) > max(WIRES_SHOWN, 4 * len(blocks))


def block_positions(blocks, edges, *, width=WIDTH, height=HEIGHT):
    if too_dense(blocks, edges):
        # A compact grid, in source order, like a table of contents.
        columns = max(2, round(math.sqrt(len(blocks) * 1.6)))
        return {name: QRectF((index % columns) * COLUMN, (index // columns) * ROW, width, height)
                for index, name in enumerate(blocks)}
    positions = _layers(list(blocks), edges)
    returns = defaultdict(int)
    for source, target in edges:
        if positions[source][0] == positions[target][0]:
            returns[positions[source][0]] += 1
    columns = {}
    x = 0
    for column in sorted({position[0] for position in positions.values()}):
        columns[column] = x
        x += max(COLUMN, width + 46 + returns[column] * 7)
    return {name: QRectF(columns[column], row * ROW, width, height)
            for name, (column, row) in positions.items()}


@dataclass(frozen=True)
class Bus:
    """One shared trunk under the blocks, carrying column-skipping dependencies.

    Every dependency that skips a column (or returns upstream) from the same
    source column and in the same direction rides this one line, with a branch
    down from each source and up into each target column.
    """
    y: float
    left: float
    right: float
    members: tuple  # (source, target) block pairs, in edge order


@dataclass(frozen=True)
class FanIn:
    """Many wires entering one block, merged into a single arrow at `point`."""
    target: str
    point: QPointF
    sources: tuple


# Use routing gutters for feedback and long dependencies instead of drawing through
# the functional block bodies.
def dependency_paths(rects, edges):
    """Keep feedback in the inter-column gutters, outside component bodies."""
    return dependency_routes(rects, edges)[0]


def fan_ins(rects, edges):
    """Blocks whose many left-side inputs dependency_routes merges into one arrow."""
    incoming = defaultdict(list)
    for source, target in edges:
        if rects[source].left() != rects[target].left():
            incoming[target].append(source)
    return [FanIn(target, QPointF(rects[target].left(), rects[target].center().y()), tuple(sources))
            for target, sources in incoming.items() if len(sources) > FAN_IN_LIMIT]


def dependency_routes(rects, edges):
    """Edge paths, plus the shared buses that column-skipping edges ride on.

    Long edges used to get one lane each below the blocks; a large chip stacked
    a hundred parallel lines there. They now share one bus per source column
    and direction, and buses that do not overlap share a lane, so the floor
    holds a few labelled trunks instead.
    """
    incoming = Counter(target for _, target in edges)
    merged = {fan.target for fan in fan_ins(rects, edges)}
    incoming_index, lanes, paths = defaultdict(int), defaultdict(int), {}
    columns = {x: index for index, x in enumerate(sorted({rect.left() for rect in rects.values()}))}
    floor = max((rect.bottom() for rect in rects.values()), default=0) + 22
    members, spans, riders = defaultdict(list), defaultdict(list), []
    for source, target in edges:
        a, b = rects[source], rects[target]
        start = QPointF(a.right(), a.center().y())
        incoming_index[target] += 1
        end_y = b.top() + b.height() * incoming_index[target] / (incoming[target] + 1)
        if target in merged and a.left() != b.left():
            end_y = b.center().y()  # one shared arrow instead of a comb of them
        path = QPainterPath(start)
        if a.left() == b.left():
            # Enter from the right too: a feedback return must not pass through
            # the other registers in its strongly-connected column.
            lane = a.right() + 16 + lanes[a.left()] * 7
            lanes[a.left()] += 1
            if source == target:
                end_y = b.top() + 12
            path.lineTo(lane, start.y())
            path.lineTo(lane, end_y)
            end = QPointF(b.right(), end_y)
        else:
            end = QPointF(b.left(), end_y)
            if columns[b.left()] == columns[a.left()] + 1:
                middle = (start.x() + end.x()) / 2
                path.lineTo(middle, start.y())
                path.lineTo(middle, end.y())
            else:
                # Skipping columns or returning upstream rides the shared bus of
                # this source column and direction, below every block. Its lane
                # is only known once every bus is measured, so finish it below.
                key = columns[a.left()], b.left() > a.left()
                out_x, in_x = a.right() + 14, b.left() - 14
                path.lineTo(out_x, start.y())
                members[key].append((source, target))
                spans[key] += [out_x, in_x]
                riders.append((key, path, out_x, in_x, end))
                paths[source, target] = path
                continue
        path.lineTo(end)
        paths[source, target] = path
    # Pack buses into lanes: each takes the highest lane whose last bus ends
    # before it starts, so side-by-side buses do not step down the floor.
    lane_of, lane_ends = {}, []
    for key in sorted(spans, key=lambda key: (min(spans[key]), max(spans[key]))):
        left, right = min(spans[key]), max(spans[key])
        lane = next((index for index, end in enumerate(lane_ends) if end + 10 < left), len(lane_ends))
        if lane == len(lane_ends):
            lane_ends.append(right)
        lane_ends[lane] = right
        lane_of[key] = lane
    for key, path, out_x, in_x, end in riders:
        lane_y = floor + lane_of[key] * 12
        path.lineTo(out_x, lane_y)
        path.lineTo(in_x, lane_y)
        path.lineTo(in_x, end.y())
        path.lineTo(end)
    buses = [Bus(floor + lane_of[key] * 12, min(spans[key]), max(spans[key]), tuple(members[key]))
             for key in members]
    return paths, buses


def arrowhead(path):
    if path.elementCount() < 2:
        return QPolygonF()
    end = path.currentPosition()
    before = path.elementAt(path.elementCount() - 2)
    angle = math.atan2(end.y() - before.y, end.x() - before.x)
    return QPolygonF([end, end - QPointF(8 * math.cos(angle - .45), 8 * math.sin(angle - .45)),
                      end - QPointF(8 * math.cos(angle + .45), 8 * math.sin(angle + .45))])


class BehaviorDiagram(QGraphicsObject):
    """One lightweight item paints the functional blocks and live signal arrows."""
    input_toggled = Signal(str)
    signal_probed = Signal(str)
    placement_changed = Signal(object, object)
    geometry_changed = Signal()

    def __init__(self, simulation, *, dark=False):
        super().__init__()
        self.dark = dark
        self.simulation = simulation
        self.open_groups = set()
        self.blocks, self.edges = behavior_graph(simulation)
        self.values = dict(getattr(simulation, 'values', {}))
        self.rects, self.paths, self.wire_bounds, self.arrows = {}, {}, {}, {}
        self.selected = None
        self.hovered = None
        self.sparse = False  # too many wires: draw only the hovered/selected block's
        self.press = None
        self.drag_target = None
        self.dragged = False
        self.setAcceptHoverEvents(True)
        self.setAcceptedMouseButtons(Qt.MouseButton.LeftButton)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemUsesExtendedStyleOption)
        self.heading = 'Functional schematic · arrows show signal dependencies'
        if simulation.clocks:
            self.heading += '\nClock: ' + ', '.join(simulation.clocks) + ' · ↑ marks clocked blocks'
        self._layout()

    def _layout(self):
        self.sparse = too_dense(self.blocks, self.edges)
        self.heading = self.heading.split('\nToo many')[0]
        if self.sparse:
            self.heading += (f'\nToo many dependencies to draw at once ({len(self.edges)}): '
                             'hover a block to show its wires')
        rects = {name: rect.translated(18, 72) for name, rect
                 in block_positions(self.blocks, self.edges).items()}
        paths = dependency_paths(rects, self.edges)
        routes = {edge: tuple((path.elementAt(i).x, path.elementAt(i).y)
                              for i in range(path.elementCount())) for edge, path in paths.items()}
        self.geometry = LogicGeometry({name: (r.x(), r.y(), r.width(), r.height())
                                       for name, r in rects.items()}, routes)
        self._painted_routes = {}
        self.paths, self.wire_bounds, self.arrows = {}, {}, {}
        self._bounds = QRectF()
        self._update_geometry()

    def toggle_group(self, key):
        """Open or close one folded name family and lay the diagram out again."""
        self.open_groups ^= {key}
        self.selected = self.hovered = None
        self.blocks, self.edges = behavior_graph(self.simulation, open_groups=frozenset(self.open_groups))
        self._layout()

    def _update_geometry(self):
        self.prepareGeometryChange()
        self.rects = {name: QRectF(*rect) for name, rect in self.geometry.rects.items()}
        for edge, points in self.geometry.routes.items():
            if self._painted_routes.get(edge) == points:
                continue
            path = QPainterPath(QPointF(*points[0]))
            for point in points[1:]:
                path.lineTo(*point)
            self.paths[edge] = path
            self.wire_bounds[edge] = path.boundingRect().adjusted(-8, -8, 8, 8)
            self.arrows[edge] = arrowhead(path)
        self._painted_routes = self.geometry.routes
        self._bounds = QRectF(0, 0, 580, 72)
        for rect in self.rects.values():
            self._bounds = self._bounds.united(rect.adjusted(-18, -18, 38, 18))
        for bounds in self.wire_bounds.values():
            self._bounds = self._bounds.united(bounds)
        self.update()
        self.geometry_changed.emit()

    def placement(self):
        return self.geometry.snapshot()

    def restore_placement(self, record):
        if self.geometry.restore(record):
            self._update_geometry()

    def boundingRect(self):
        return self._bounds

    def set_values(self, values):
        self.values = dict(values)
        self.update()

    def _color(self, block):
        value = block.value(self.values)
        return QColor('#777777' if value is None else '#299f68' if value else '#888888')

    def paint(self, painter, option, widget=None):
        exposed = option.exposedRect.intersected(self._bounds)
        detailed = QStyleOptionGraphicsItem.levelOfDetailFromTransform(painter.worldTransform()) >= .45
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, detailed)
        painter.fillRect(exposed, QColor('#252525' if self.dark else '#ffffff'))
        foreground = QColor('#eeeeee' if self.dark else '#292929')
        heading_area = QRectF(18, 9, self._bounds.width() - 36, 52)
        if detailed and heading_area.intersects(exposed):
            painter.setPen(foreground)
            painter.drawText(heading_area, Qt.TextFlag.TextWordWrap, self.heading)
        for edge, bounds in self.wire_bounds.items():
            if not bounds.intersects(exposed) or not self._wire_shown(edge):
                continue
            source, _ = edge
            selected = self.selected in edge
            color = QColor('#278bda') if selected else self._color(self.blocks[source])
            painter.setPen(QPen(color, 2.4 if selected else 1.5))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(self.paths[edge])
            if detailed and self.arrows[edge].boundingRect().intersects(exposed):
                painter.setBrush(color)
                painter.drawPolygon(self.arrows[edge])
        metrics = painter.fontMetrics()
        for name, block in self.blocks.items():
            area = self.rects[name]
            if not area.intersects(exposed):
                continue
            group = bool(block.group_key)
            painter.setBrush(QColor(('#263744' if self.dark else '#e3eef6') if group else
                                    ('#343434' if self.dark else '#f1f1f1')))
            border = '#278bda' if name == self.selected else '#5f93b8' if group else '#999999'
            pen = QPen(QColor(border), 1.8, Qt.PenStyle.DashLine if block.opened else Qt.PenStyle.SolidLine)
            painter.setPen(pen)
            painter.drawRoundedRect(area, 5, 5)
            if not detailed:
                continue
            painter.setPen(foreground)
            label = (('▾ ' if block.opened else '▸ ') + block.title.removesuffix(' ▾')) if group else block.title
            title = metrics.elidedText(label, Qt.TextElideMode.ElideMiddle, WIDTH - 18)
            painter.drawText(area.adjusted(9, 4, -9, -36), Qt.AlignmentFlag.AlignVCenter, title)
            caption = metrics.elidedText(block.caption, Qt.TextElideMode.ElideRight, WIDTH - 18)
            painter.drawText(area.adjusted(9, 23, -9, -17), Qt.AlignmentFlag.AlignVCenter, caption)
            text = metrics.elidedText(block.value_text(self.values), Qt.TextElideMode.ElideRight, WIDTH - 18)
            painter.setPen(self._color(block))
            painter.drawText(area.adjusted(9, 42, -9, -2), Qt.AlignmentFlag.AlignVCenter, text)

    def _wire_shown(self, edge):
        return not self.sparse or self.hovered in edge or self.selected in edge

    def _hit(self, pos):
        for name, area in self.rects.items():
            if area.contains(pos):
                return self.blocks[name], False
        stroker = QPainterPathStroker()
        stroker.setWidth(9)
        for edge, bounds in self.wire_bounds.items():
            if (self._wire_shown(edge) and bounds.contains(pos)
                    and stroker.createStroke(self.paths[edge]).contains(pos)):
                return self.blocks[edge[0]], True
        return None, False

    def hoverMoveEvent(self, event):
        block, wire = self._hit(event.pos())
        self.setToolTip(block.detail if block else self.heading)
        hovered = block.name if block and not wire else None
        if self.sparse and hovered != self.hovered and (hovered or not wire):
            self.hovered = hovered
            self.update()
        super().hoverMoveEvent(event)

    def hoverLeaveEvent(self, event):
        if self.hovered is not None:
            self.hovered = None
            self.update()
        super().hoverLeaveEvent(event)

    def mousePressEvent(self, event):
        self.press = (event.screenPos(), event.pos(), self.placement())
        self.dragged = False
        self.drag_target = None
        block, wire = self._hit(event.pos())
        if block and not wire:
            self.drag_target = ('block', block.name)
        elif segment := self.geometry.nearest_segment((event.pos().x(), event.pos().y()), 8):
            self.drag_target = ('wire', *segment)
        event.accept()

    def mouseMoveEvent(self, event):
        if self.press is not None and self.drag_target is not None:
            screen, start, original = self.press
            if self.dragged or (event.screenPos() - screen).manhattanLength() > 8:
                self.dragged = True
                self.geometry.restore(original)
                delta = event.pos() - start
                if self.drag_target[0] == 'block':
                    self.geometry.move_block(self.drag_target[1], delta.x(), delta.y())
                else:
                    _, edge, segment = self.drag_target
                    a, b = self.geometry.routes[edge][segment:segment + 2]
                    self.geometry.slide_wire(edge, segment, delta.y() if a[1] == b[1] else delta.x())
                self._update_geometry()
        event.accept()

    def mouseReleaseEvent(self, event):
        if self.press is not None and self.dragged:
            before, after = self.press[2], self.placement()
            if before != after:
                self.placement_changed.emit(before, after)
        elif self.press is not None and (event.screenPos() - self.press[0]).manhattanLength() <= 8:
            block, wire = self._hit(event.pos())
            if block and block.group_key and not wire:
                self.toggle_group(block.group_key)
            elif block:
                self.selected = block.name
                self.update()
                signal = self.input_toggled if block.kind == 'input' and block.width == 1 and not wire else self.signal_probed
                signal.emit(block.members[0])
        self.press = None
        self.drag_target = None
        self.dragged = False
        event.accept()
