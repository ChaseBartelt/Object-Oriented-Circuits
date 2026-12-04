"""Exercise interactive, source-backed digital diagrams without changing source."""
# Use input clicks, output probes, and drags as distinct actions on the same live graph.
# Only geometry changes during movement; values and source-backed dependency identities remain
# valid.

import os
from pathlib import Path
from types import SimpleNamespace
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from circuitlab.math.digital import DigitalSimulation
from PySide6.QtCore import QRectF

from circuitlab.viewer.behavior_diagram import BehaviorDiagram, FAN_IN_LIMIT, dependency_routes, fan_ins
from circuitlab.viewer.logic_scene import HIGH, LOW, LogicSceneView, PIN_PITCH, READABLE_PX, _Bus, _layers, _readable_px


ROOT = Path(__file__).resolve().parents[2]
COMBO = 'chip Logic(a,b,y) { a,b=input; y=output; y=a & !b; }'
COUNTER = '''chip Counter(clk,a,y) {
    clk,a=input; y=output; count[3];
    clock(clk,8Hz) { if(a) { count+=1; } }
    y=count[2];
}'''


class BusRoutingTest(unittest.TestCase):
    def test_column_skipping_wires_share_one_bus_per_source_column(self):
        rect = lambda column, row: QRectF(column * 246, row * 84, 180, 58)
        rects = {f"a{row}": rect(0, row) for row in range(5)}
        rects |= {"b0": rect(1, 0), "c0": rect(2, 0), "c1": rect(2, 1), "d0": rect(3, 0), "e0": rect(4, 0)}
        edges = [(f"a{row}", "c0") for row in range(5)] + [("a1", "c1"), ("b0", "d0"), ("c0", "e0")]
        paths, buses = dependency_routes(rects, edges)
        self.assertEqual(len(buses), 3)  # from column 0, column 1 and column 2
        by_source = {bus.members[0][0][0]: bus for bus in buses}
        self.assertEqual(len(by_source["a"].members), 6)
        lanes = {round(paths[edge].elementAt(2).y) for edge in by_source["a"].members}
        self.assertEqual(lanes, {round(by_source["a"].y)})  # one lane, not six
        # Column 0's bus ends before column 2's starts, so they share a lane;
        # column 1's overlaps both and gets its own.
        self.assertEqual(by_source["c"].y, by_source["a"].y)
        self.assertNotEqual(by_source["b"].y, by_source["a"].y)
        # More than FAN_IN_LIMIT wires into c0 meet at one arrow.
        fans = fan_ins(rects, edges)
        self.assertEqual([fan.target for fan in fans], ["c0"])
        self.assertGreater(len(fans[0].sources), FAN_IN_LIMIT)
        ends = {(paths[edge].currentPosition().x(), paths[edge].currentPosition().y())
                for edge in edges if edge[1] == "c0"}
        self.assertEqual(ends, {(rects["c0"].left(), rects["c0"].center().y())})


class LogicSceneTest(unittest.TestCase):
    # Qt permits one QApplication per process; reuse it across this test class.
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.view = LogicSceneView()
        self.view.resize(1000, 700)
        self.view.show()
        self.app.processEvents()
        self.toggles, self.probes = [], []
        self.view.input_toggled.connect(self.toggles.append)
        self.view.signal_probed.connect(self.probes.append)

    def tearDown(self):
        self.view.close()
        self.view.deleteLater()
        self.app.processEvents()

    def configure(self, source=COMBO, profile='ooc'):
        self.sim = DigitalSimulation(source, profile=profile)
        self.view.configure(self.sim)
        self.app.processEvents()

    def click(self, item):
        point = self.view.mapFromScene(item.sceneBoundingRect().center())
        self.assertTrue(self.view.viewport().rect().contains(point))
        QTest.mouseClick(self.view.viewport(), Qt.MouseButton.LeftButton, pos=point)
        self.app.processEvents()

    def test_package_view_draws_the_chip_like_the_schematic(self):
        # Up to 32 pins: down the left side and back up the right, header order.
        small = DigitalSimulation(COUNTER)
        self.view.configure(small)
        pins = self.view.pin_items
        self.assertFalse(self.view.chip_item.quad)
        self.assertEqual([pins[name].number for name in ('clk', 'a', 'y')], [1, 2, 3])
        self.assertEqual((pins['clk'].side, pins['a'].side, pins['y'].side), ('left', 'left', 'right'))
        self.assertEqual(pins['clk'].kind, 'clock')
        self.assertIs(self.view.input_items['a'], pins['a'])
        # Over 32 pins: a square, numbered down the left, across the bottom,
        # up the right and back across the top, clear of the corners.
        outputs = [f"out{i}" for i in range(40)]
        source = (f"chip Wide(a, {', '.join(outputs)}) {{ a = input; {', '.join(outputs)} = output; "
                  + " ".join(f"{name} = a;" for name in outputs) + " }")
        wide = DigitalSimulation(source)
        self.view.configure(wide)
        chip, pins = self.view.chip_item, self.view.pin_items
        self.assertTrue(chip.quad)
        self.assertEqual(chip.boundingRect().width(), chip.boundingRect().height())
        sides = [pins[name].side for name in wide.ports]
        self.assertEqual(sides, ['left'] * 11 + ['bottom'] * 10 + ['right'] * 10 + ['top'] * 10)
        corner = pins[wide.ports[10]].edge.y()  # last left pin, nearest the bottom-left corner
        self.assertLessEqual(corner + pins['a'].label_length, chip.boundingRect().height())
        # Names may grow toward the middle of every side, top and bottom included,
        # up to the diagonals; pins at a corner keep their 100% length.
        bottom = [pins[name] for name in wide.ports[11:21]]
        middle = bottom[len(bottom) // 2]
        self.assertGreater(middle.label_room, middle.label_length)
        self.assertLess(bottom[0].label_room, middle.label_room)
        size = chip.boundingRect().width()
        for pin in pins.values():  # never past the diagonal toward the next side
            along = pin.edge.y() if pin.side in {'left', 'right'} else pin.edge.x()
            self.assertLessEqual(pin.label_room, max(pin.label_length, min(along, size - along) - 24))
        wide.set_input('a', 1)
        self.view.set_values(wide.values)
        self.assertEqual(self.view.output_items['out7'].value, 1)

    def test_package_text_stays_readable_when_zoomed_out(self):
        from PySide6.QtGui import QImage, QPainter
        image = QImage(10, 10, QImage.Format.Format_ARGB32)
        painter = QPainter(image)
        try:
            self.assertEqual(_readable_px(painter, 11, PIN_PITCH * .8), 11)  # 100%: natural size
            painter.scale(.5, .5)
            self.assertEqual(_readable_px(painter, 11, PIN_PITCH * .8), READABLE_PX / .5)  # same size on screen
            painter.scale(.2, .2)
            self.assertEqual(_readable_px(painter, 11, PIN_PITCH * .8), PIN_PITCH * .8)  # never past the pin pitch
        finally:
            painter.end()

    def test_bus_lists_its_signals_and_probes_the_one_picked(self):
        source = ('chip Skip(a, b, c, y) { a, b, c = input; y = output; '
                  'w1[1] = a ^ b; w2[1] = w1 & c; y = w2 | a | b | c; }')
        simulation = DigitalSimulation(source)
        self.view.configure(simulation)
        if not self.view.expanded:
            self.view.toggle_hood()
        buses = [item for item in self.view.bus_items if isinstance(item, _Bus)]
        self.assertEqual(len(buses), 1)
        self.assertEqual({source for source, _ in buses[0].bus.members}, {"a", "b", "c"})
        self.assertEqual(buses[0].label, "3 signals")
        probed = []
        self.view.signal_probed.connect(probed.append)
        menu = self.view.bus_menu(buses[0])
        choices = [action for action in menu.actions() if action.isEnabled() and action.text()]
        self.assertEqual(len(choices), 3)
        choices[0].trigger()
        self.assertIn(probed[0], {"a", "b", "c"})
        self.assertIn(probed[0], choices[0].text())

    def open_groups_with(self, *names):
        """Open the folded name families hiding these blocks, as clicking them would."""
        for name in names:
            if name not in self.view.node_items:
                node = next(node for node, (_, group, _) in self.view.group_items.items() if name in group.members)
                self.view.toggle_group(node)
        return [self.view.node_items[name] for name in names]

    def test_inputs_toggle_but_outputs_probe_without_changing_inputs(self):
        self.configure()
        self.click(self.view.input_items['a'])
        self.assertEqual(self.toggles, ['a'])
        self.assertEqual(self.probes, [])
        self.click(self.view.output_items['y'])
        self.assertEqual(self.probes, ['y'])
        self.assertEqual(self.sim.values['a'], 0)  # The owner applies requested changes.

    def test_chip_click_expands_and_header_click_collapses_safely(self):
        self.configure()
        self.click(self.view.chip_item)
        self.assertTrue(self.view.expanded)
        self.assertEqual(set(self.view.edge_items), {('a', 'y'), ('b', 'y')})
        self.click(self.view.chip_item)
        self.assertFalse(self.view.expanded)
        self.assertIn('Logic', self.view.chip_item.caption)

    def test_expanded_wire_click_probes_its_source(self):
        self.configure()
        self.view.toggle_hood()
        edge = self.view.edge_items['a', 'y']
        point = self.view.mapFromScene(edge.path().pointAtPercent(.5))
        QTest.mouseClick(self.view.viewport(), Qt.MouseButton.LeftButton, pos=point)
        self.assertEqual(self.probes, ['a'])

    def test_octant_opens_cpu_modules_and_steps_the_same_live_state(self):
        source = (ROOT / 'examples/advanced/octant/octant_cpu.ckt').read_text(encoding='utf-8')
        self.configure(source)
        self.assertTrue(self.view.expanded)
        self.assertTrue(any('BUS_ADDR' in signals for signals in self.view.edge_signals.values()))
        self.assertTrue(any('BUS_RDATA' in signals for signals in self.view.edge_signals.values()))

        def open_chip(name):
            item = next(item for item in self.view.node_items.values()
                        if item.module and self.sim.instances[item.module.instance].name == name)
            self.view.centerOn(item)
            self.click(item)
            self.assertEqual(self.sim.instances[self.view.scope].name, name)

        def back():
            self.view.centerOn(self.view.chip_item)
            self.click(self.view.chip_item)

        def step(count):
            before, transform = dict(self.view.node_items), self.view.transform()
            for _ in range(count):
                self.sim.step()
                self.view.set_values(self.sim.values)
            self.assertEqual(self.view.node_items, before)
            self.assertEqual(self.view.transform(), transform)

        for channel in (2, 5):
            self.sim.set_input(f'TRIP{channel}', 1)
        self.view.set_values(self.sim.values)
        open_chip('OctantCpuCore')
        open_chip('OctantCpuROM')
        first_word = self.view.node_items['word'].value
        step(1)
        word = self.view.node_items['word']
        self.assertNotEqual(word.value, first_word)
        self.assertEqual(word.value, self.sim.values['IR'])
        self.view.centerOn(word)
        self.click(word)
        self.assertEqual(self.probes, ['IR'])

        back()
        open_chip('OctantCpuALU')
        self.assertEqual(self.view.node_items['address'].value, self.sim.values['BUS_ADDR'])
        step(1)
        self.assertEqual(self.view.node_items['pc_next'].value, 12)
        back()
        open_chip('OctantCpuRegisterFile')
        step(5)
        register, = self.open_groups_with('r3')
        self.assertEqual(register.value, 0x24)

        back()
        back()
        open_chip('OctantCpuMemory')
        open_chip('OctantCpuRAM')
        step(6)
        word, = self.open_groups_with('word0')
        self.assertEqual(word.value, 0x24)
        self.assertEqual(self.view.node_items['word1'].value, 2)

        back()
        back()
        open_chip('OctantAlerts')
        open_chip('OctantCapture')
        self.assertEqual(self.view.node_items['pending'].value, 0x24)
        step(2)
        self.assertEqual(self.view.node_items['pending'].value, 0)
        self.assertEqual(self.sim.values['LAST_ACK'], 0x24)
        self.assertEqual(self.sim.cycles, 15)

    def test_generated_memory_windows_open_individually_with_live_words(self):
        from tests.exporters.test_stm32h750_memory_bank import WINDOWS, bank_simulation

        self.sim = bank_simulation(WINDOWS, {}, True)
        self.sim.set_input('READY', 1)
        self.sim.set_input('SIZE', 2)
        for index, (base, _) in enumerate(WINDOWS):
            self.sim.set_input('ADDRESS', base)
            self.sim.set_input('WDATA', 0x12340000 + index)
            self.sim.set_input('WRITE', 1)
            self.sim.step()
        self.sim.set_input('WRITE', 0)
        self.view.configure(self.sim)
        self.app.processEvents()

        bank = next(item for item in self.view.node_items.values() if item.module)
        self.view.centerOn(bank)
        self.click(bank)
        windows = [item.module.instance for item in self.view.node_items.values()
                   if item.module and self.sim.instances[item.module.instance].name
                   == 'M7FirmwareMemoryWindow']
        self.assertEqual(len(windows), len(WINDOWS))
        for index, instance in enumerate(windows):
            item = next(item for item in self.view.node_items.values()
                        if item.module and item.module.instance == instance)
            ports = {port.label: port.live for port in item.module.ports}
            self.assertEqual(self.sim.values[ports['base']], WINDOWS[index][0])
            self.view.centerOn(item)
            self.click(item)
            self.assertEqual(self.view.scope, instance)
            ram = next(item for item in self.view.node_items.values() if item.module)
            words = next(port.live for port in ram.module.ports if port.label == 'first_words')
            self.assertEqual(self.sim.values[words] & 0xFFFFFFFF,
                             0x12340000 + index)
            self.view.centerOn(self.view.chip_item)
            self.click(self.view.chip_item)

    def test_values_update_colors_without_rebuilding_or_changing_view(self):
        self.configure()
        self.view.toggle_hood()
        self.view.zoom(1.5)
        transform = self.view.transform()
        center = self.view.mapToScene(self.view.viewport().rect().center())
        nodes = dict(self.view.node_items)
        edges = dict(self.view.edge_items)
        self.sim.set_input('a', 1)
        self.view.set_values(self.sim.values)
        self.assertEqual(nodes, self.view.node_items)
        self.assertEqual(edges, self.view.edge_items)
        self.assertEqual(transform, self.view.transform())
        self.assertEqual(center, self.view.mapToScene(self.view.viewport().rect().center()))
        self.assertEqual(self.view.output_items['y'].value, 1)
        self.assertEqual(self.view.edge_items['a', 'y'].pen().color().name(), HIGH)
        self.assertEqual(self.view.edge_items['b', 'y'].pen().color().name(), LOW)

    def test_feedback_and_clock_metadata_are_source_backed(self):
        self.configure(COUNTER)
        self.view.toggle_hood()
        expected = {(source, target) for target, sources in self.sim.dependencies.items()
                    for source in sources if source not in self.sim.clocks}
        self.assertEqual(set(self.view.edge_items), expected)
        self.assertIn(('count', 'count'), expected)
        self.assertNotIn('clk', self.view.node_items)
        self.assertIn('Clock: clk', self.view.node_items['count'].toolTip())
        self.assertIn('if', self.view.node_items['count'].toolTip())
        positions = _layers(['a', 'x', 'z', 'y'], [('a', 'x'), ('x', 'z'), ('z', 'x'), ('z', 'y')])
        self.assertEqual(positions['x'][0], positions['z'][0])
        self.assertLess(positions['a'][0], positions['x'][0])
        self.assertLess(positions['z'][0], positions['y'][0])

    def test_board_hood_has_four_dependency_columns_and_two_edge_delay(self):
        source = (ROOT / 'tests/fixtures/digital/de10_switch_led.ckt').read_text(encoding='utf-8')
        self.configure(source, 'de10-lite')
        self.view.toggle_hood()
        chain = ['SW0', 'ooc_sw0_meta', 'ooc_sw0_sync', 'LEDR0']
        positions = [item.pos().x() for item in self.open_groups_with(*chain)]
        self.assertEqual(positions, sorted(set(positions)))
        for left, right in zip(chain, chain[1:]):
            self.assertIn((left, right), self.view.edge_items)
        self.sim.set_input('SW0', 1)
        self.sim.step()
        self.view.set_values(self.sim.values)
        self.assertEqual(self.view.output_items['LEDR0'].value, 0)
        self.sim.step()
        self.view.set_values(self.sim.values)
        self.assertEqual(self.view.output_items['LEDR0'].value, 1)
        self.assertGreaterEqual(self.view.transform().m11(), .8)

    def test_middle_button_pans_zoomed_graph(self):
        self.configure()
        self.view.zoom(3)
        before = (self.view.horizontalScrollBar().value(), self.view.verticalScrollBar().value())
        start = self.view.viewport().rect().center()
        QTest.mousePress(self.view.viewport(), Qt.MouseButton.MiddleButton, pos=start)
        QTest.mouseMove(self.view.viewport(), start + QPoint(45, 35))
        QTest.mouseRelease(self.view.viewport(), Qt.MouseButton.MiddleButton, pos=start + QPoint(45, 35))
        after = (self.view.horizontalScrollBar().value(), self.view.verticalScrollBar().value())
        self.assertNotEqual(before, after)

    def test_zoom_never_reverses_direction_outside_manual_limits(self):
        self.configure()
        self.view.resetTransform()
        self.view.scale(.04, .04)
        self.view.zoom(.8)
        self.assertLessEqual(self.view.transform().m11(), .04)
        self.view.zoom(1.2)
        self.assertGreater(self.view.transform().m11(), .04)
        self.view.resetTransform()
        self.view.scale(7, 7)
        self.view.zoom(1.2)
        self.assertGreaterEqual(self.view.transform().m11(), 7)
        self.view.zoom(.8)
        self.assertLess(self.view.transform().m11(), 7)

    def test_large_dependency_graph_remains_interactive_in_both_views(self):
        names = [f'n{i}' for i in range(451)]
        dependencies = {
            name: [names[(index - offset) % len(names)] for offset in range(1, 6)]
            for index, name in enumerate(names)
        }
        dependencies[names[0]].extend(names[1:3])
        signals = dict.fromkeys(names, 1)
        values = dict.fromkeys(names, 0)
        sim = SimpleNamespace(inputs=(), outputs=(names[-1],), values=values,
                              signals=signals, clocks=(), dependencies=dependencies, name='Large')
        self.view.configure(sim)
        self.view.toggle_hood()
        expected = {(source, target) for target, sources in dependencies.items() for source in sources}
        self.assertEqual(len(expected), 2257)
        self.assertTrue(self.view.expanded)
        # 451 numbered blocks fold into one family until it is opened.
        self.assertEqual(set(self.view.node_items), {'n0–n450'})
        self.open_groups_with(names[0])
        self.assertEqual(set(self.view.node_items) - {'n0–n450 ▾'}, set(names))
        self.assertEqual(set(self.view.edge_items), expected)
        # 2257 wires among 451 blocks: too dense to draw, so a block's wires
        # show while it is hovered and the rest stay hidden.
        self.assertTrue(self.view.sparse)
        self.assertFalse(any(item.isVisible() for item in self.view.edge_items.values()))
        self.view.show_wires_of(names[10])
        shown = {edge for edge, item in self.view.edge_items.items() if item.isVisible()}
        self.assertEqual(shown, {edge for edge in expected if names[10] in edge})
        self.view.show_wires_of(None)
        self.view.fit()
        self.view.zoom(1.15)
        self.assertGreater(self.view.transform().m11(), 0)
        self.view.resetTransform()
        output = self.view.node_items[names[-1]]
        self.view.ensureVisible(output)
        self.click(output)
        self.assertEqual(self.probes, [names[-1]])

        values[names[-1]] = 1
        self.view.set_values(values)
        self.assertEqual(output.value, 1)
        inline = BehaviorDiagram(sim)
        self.assertEqual(set(inline.rects), {'n0–n450'})
        inline.toggle_group(inline.blocks['n0–n450'].group_key)
        self.assertEqual(set(inline.rects) - {'n0–n450 ▾'}, set(names))
        self.assertTrue(inline.sparse)
        self.assertIn('hover a block', inline.heading)
        self.assertEqual(set(inline.paths), expected)
        self.assertTrue(inline.geometry.move_block(names[-1], 20, 40))
        placement = inline.placement()
        self.assertTrue(inline.geometry.reset())
        inline.restore_placement(placement)
        self.assertEqual(inline.placement(), placement)

    def test_layering_accepts_a_deep_chain_without_recursion(self):
        names = [str(i) for i in range(1600)]
        edges = tuple(zip(names, names[1:]))
        self.assertEqual(_layers(names, edges)[names[-1]], (len(names) - 1, 0))

    def test_clearing_source_removes_all_stale_items_and_values(self):
        self.configure()
        self.view.toggle_hood()
        self.view.configure(None)
        self.assertFalse(self.view.expanded)
        self.assertEqual(self.view.values, {})
        self.assertEqual(self.view.inputs, ())
        self.assertEqual(self.view.outputs, ())
        self.assertEqual(self.view.node_items, {})
        self.assertEqual(self.view.edge_items, {})
        self.assertIsNone(self.view.chip_item)
        self.assertEqual(self.view.scene().items(), [])

    def drag(self, point, delta):
        start = self.view.mapFromScene(point)
        end = self.view.mapFromScene(point + delta)
        QTest.mousePress(self.view.viewport(), Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(self.view.viewport(), end)
        return end

    def release(self, point):
        QTest.mouseRelease(self.view.viewport(), Qt.MouseButton.LeftButton, pos=point)
        self.app.processEvents()

    def test_drag_moves_input_and_wire_live_without_toggling_or_refitting(self):
        self.configure(COUNTER)
        self.view.toggle_hood()
        for _ in range(3):
            self.sim.step()
        self.view.set_values(self.sim.values)
        changes = []
        self.view.placement_changed.connect(lambda: changes.append(1))
        item = self.view.input_items['a']
        before, transform = item.pos(), self.view.transform()
        endpoint = self.view.geometry.routes['a', 'count'][0]
        end = self.drag(item.sceneBoundingRect().center(), QPointF(53, 27))
        self.assertEqual(item.pos() - before, QPointF(50, 30))
        moved = self.view.geometry.routes['a', 'count'][0]
        self.assertEqual((moved[0] - endpoint[0], moved[1] - endpoint[1]), (50, 30))
        self.assertEqual(changes, [])
        self.release(end)
        self.assertEqual(changes, [1])
        self.assertEqual(self.toggles, [])
        self.assertEqual(self.sim.cycles, 3)
        self.assertEqual(self.view.transform(), transform)
        QTest.keyClick(self.view, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(item.pos(), before)
        self.assertEqual(changes, [1, 1])

    def test_drag_collapsed_chip_keeps_all_port_connections(self):
        self.configure()
        before = self.view.chip_item.pos()
        original = dict(self.view.geometry.routes)
        end = self.drag(self.view.chip_item.sceneBoundingRect().center(), QPointF(40, 30))
        self.release(end)
        self.assertFalse(self.view.expanded)
        self.assertEqual(self.view.chip_item.pos() - before, QPointF(40, 30))
        for edge, points in self.view.geometry.routes.items():
            index = 0 if edge[0] == '__chip__' else -1
            self.assertEqual(points[index], (original[edge][index][0] + 40, original[edge][index][1] + 30))
            self.assertEqual(points[-1 if index == 0 else 0], original[edge][-1 if index == 0 else 0])

    def test_wire_drag_changes_route_preserving_endpoints_and_undo(self):
        self.configure()
        self.view.toggle_hood()
        edge = ('a', 'y')
        before = self.view.geometry.snapshot()
        points = self.view.geometry.routes[edge]
        a, b = points[0:2]
        midpoint = QPointF((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
        end = self.drag(midpoint, QPointF(0, 40))
        self.assertNotEqual(self.view.geometry.routes[edge], points)
        self.release(end)
        moved = self.view.geometry.routes[edge]
        self.assertEqual((moved[0], moved[-1]), (points[0], points[-1]))
        self.assertEqual(self.probes, [])
        self.assertTrue(self.view.undo_placement())
        self.assertEqual(self.view.geometry.snapshot(), before)

    def test_cancel_and_return_to_origin_do_not_dirty_or_toggle(self):
        self.configure()
        item = self.view.input_items['a']
        point = item.sceneBoundingRect().center()
        before = self.view.geometry.snapshot()
        changes = []
        self.view.placement_changed.connect(lambda: changes.append(1))
        end = self.drag(point, QPointF(30, 30))
        QTest.keyClick(self.view, Qt.Key.Key_Escape)
        self.release(end)
        self.assertEqual(self.view.geometry.snapshot(), before)
        end = self.drag(point, QPointF(30, 30))
        origin = self.view.mapFromScene(point)
        QTest.mouseMove(self.view.viewport(), origin)
        self.release(origin)
        self.assertEqual(self.view.geometry.snapshot(), before)
        self.assertEqual(changes, [])
        self.assertEqual(self.toggles, [])

    def test_placements_survive_hood_changes_and_explicit_round_trip_only(self):
        self.configure()
        # The package view moves as one part: drag the chip body.
        end = self.drag(self.view.chip_item.sceneBoundingRect().center(), QPointF(40, 20))
        self.release(end)
        ports = self.view.geometry.snapshot()
        self.view.toggle_hood()
        end = self.drag(self.view.output_items['y'].sceneBoundingRect().center(), QPointF(30, 30))
        self.release(end)
        internals = self.view.geometry.snapshot()
        record = self.view.placement()
        self.view.toggle_hood()
        self.assertEqual(self.view.geometry.snapshot(), ports)
        self.view.toggle_hood()
        self.assertEqual(self.view.geometry.snapshot(), internals)
        self.configure()
        self.assertNotEqual(self.view.geometry.snapshot(), ports)
        self.view.restore_placement(record)
        self.assertEqual(self.view.geometry.snapshot(), ports)
        self.view.toggle_hood()
        self.assertEqual(self.view.geometry.snapshot(), internals)


if __name__ == '__main__':
    unittest.main()
