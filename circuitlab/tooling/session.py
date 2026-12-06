"""A source document and its compiled views, without any editor or Qt objects.

Source remains authoritative for electrical connections. A session can build a
render graph even when its operating point cannot be solved. Geometry and user
interface state belong to the caller, not to the electrical graph.
"""
# The accepted source revision owns compilation results, diagnostics, and a separate drawing.
# Changing source invalidates derived data immediately; a renderable package may still be
# shown when its numerical model or operating point is unavailable.

from dataclasses import dataclass, field
from pathlib import Path

from circuitlab.language.comments import mask_comments
from circuitlab.language.compiler import compile_circuit
from circuitlab.language.digital_structure import digital_library_interfaces
from circuitlab.language.linked import CHIP_LIBRARY, imported_definitions, includes_files, read_includes
from circuitlab.language.mixed import check_links, draw_design, split_mixed
from circuitlab.language.syntax import INCLUDE, MAIN, SECTION, has_chip, source_rows
from circuitlab.math.analysis import Diagnostic, analyze, diagnostics
from circuitlab.model.graph import Circuit, CircuitError, MethodInstance
from circuitlab.exporters.spice import export_spice
from circuitlab.exporters.verilog import DigitalDesign, compile_digital_design, export_verilog
from circuitlab.tooling.pins import apply_pin_overrides, read_pins


def issue_for(error):
    """Use the same actionable solver diagnostics in every presentation."""
    if error.code == "NonlinearConvergence":
        return Diagnostic(
            "error", error.line,
            error.message + " Try a transient in Results or export to SPICE.",
            error.path,
        )
    return Diagnostic("error", error.line, error.message, error.path)


@dataclass
class CircuitSession:
    """Own one accepted source revision and results derived from that revision."""

    path: Path | None = None
    source: str = ""
    disk_bytes: bytes | None = None
    revision: int = 0
    solution: object = None
    drawing: Circuit | None = None
    issues: list = field(default_factory=list)
    pin_overrides: dict = field(default_factory=dict)
    read_source: object = None
    preview_only: bool = False
    interface_preview: bool = False
    digital_design: DigitalDesign | None = field(default=None, init=False, repr=False)
    _mixed: tuple = field(default=(None, None), init=False, repr=False)  # (revision, MixedSource or None)

    @property
    def pins(self):
        return apply_pin_overrides(read_pins(self.source), self.pin_overrides)

    def load(self, filename):
        """Accept a saved file only after its bytes have decoded successfully."""
        path = Path(filename).resolve()
        data = path.read_bytes()
        source = data.decode("utf-8-sig")
        self.path, self.disk_bytes = path, data
        self.set_source(source)
        self.pin_overrides = {}

    # A new source revision invalidates both the numeric solution and the drawing immediately;
    # later compilation must not accidentally present results from the previous document.
    def set_source(self, source):
        """Invalidate old results immediately when source is replaced."""
        self.source = source
        self.revision += 1
        self._clear_results()

    def _clear_results(self):
        self.solution = None
        self.drawing = None
        self.issues = []
        self.preview_only = False
        self.interface_preview = False
        self.digital_design = None

    def read_linked_source(self, path):
        if self.read_source is not None:
            return self.read_source(path)
        return path.read_text(encoding="utf-8-sig")

    def build_circuit(self, mode="auto", *, render_only=False, source=None):
        return compile_circuit(
            self.source if source is None else source, mode,
            render_only=render_only, path=self.path,
            read_source=self.read_linked_source,
        )

    def mixed_source(self):
        """The electrical and digital halves when adc rows link them, else None."""
        revision, mixed = self._mixed
        if revision != (self.revision, self.source):
            mixed = split_mixed(self.source, self.path, self.read_linked_source)
            self._mixed = (self.revision, self.source), mixed
        return mixed

    @property
    def digital_source(self):
        """The text the digital design compiles from (a mixed document's digital half)."""
        mixed = self.mixed_source()
        return self.source if mixed is None else mixed.digital

    def is_digital(self):
        """Recognize a digital entry, including an entry made only of includes.

        A mixed document (with adc rows) is electrical first: its digital half
        runs beside the electrical circuit (see mixed_source).
        """
        if self.mixed_source() is not None:
            return False
        if has_chip(self.source):
            return True
        rows = list(source_rows(self.source))
        if rows and all(INCLUDE.fullmatch(text) for text, _, _ in rows):
            files, _ = read_includes(self.source, self.path, self.read_linked_source)
            return any(has_chip(text) for text in files.values())
        return False

    def library_preview(self):
        """Instantiate a library chip for inspection without an editor widget."""
        if self.path is None or not self.path.is_relative_to(CHIP_LIBRARY):
            return None
        if any(MAIN.fullmatch(row) for row, _, _ in source_rows(self.source)):
            return None
        definitions = []
        if includes_files(self.source):
            files, imports = read_includes(self.source, self.path, self.read_linked_source)
            definitions.extend(imported_definitions(next(iter(files)), files, imports).values())
        definitions.append(self.source)
        signatures = {}
        for text in definitions:
            for row, _, _ in source_rows(text):
                match = SECTION.fullmatch(row)
                if match and match[1].casefold() == "chip":
                    signatures[match[2].casefold()] = (match[2], match[3] or "")
        stem = self.path.stem.casefold()
        signature = signatures.get(stem) or signatures.get("sn" + stem)
        if signature:
            name, pins = signature
            return f"\nmain {{ {name}({pins}); }}\n"
        return None

    # Choose a digital package preview or an electrical drawing independently of numerical
    # analysis, so a missing analog model does not hide a useful pinout.
    def render(self, mode="auto"):
        """Produce the electrical or digital package view without solving it."""
        source = self.source
        self.interface_preview = False
        if self.is_digital():
            interfaces = digital_library_interfaces(source)
            if interfaces is not None:
                # A reusable structural definition can expose its package without
                # inventing a running circuit or resolving another board's model.
                self.interface_preview = True
                self.digital_design = None
                modules, instances, named_wires = interfaces, (), ()
            else:
                design = self.digital_design = compile_digital_design(
                    source, path=self.path, read_source=self.read_linked_source,
                )
                modules, instances, named_wires = design.modules, design.instances, design.named_wires
            self.drawing = Circuit(
                "dc",
                instances=list(instances) if named_wires else [
                    MethodInstance(
                        "chip", name, None,
                        tuple((pin, pin if len(modules) == 1 else f"@{name}.{pin}") for pin, _ in pins),
                        () if self.interface_preview else body,
                        path=self.path, model_available=not self.interface_preview,
                    )
                    for name, pins, body, _ in modules
                ],
            )
            self.drawing.named_wires.update(named_wires)
        elif (mixed := self.mixed_source()) is not None:
            # The electrical parts with the digital design's chips, linked
            # inputs wired to their electrical wires (language.mixed).
            drawing = self.build_circuit(mode, render_only=True, source=mixed.electrical)
            if self.digital_design is None:
                # Render without a solve; compile reports the digital half's errors.
                try:
                    self.digital_design = compile_digital_design(
                        mixed.digital, path=self.path, read_source=self.read_linked_source,
                    )
                except CircuitError:
                    pass
            if self.digital_design is not None:
                draw_design(drawing, mixed, self.digital_design, self.path)
            self.drawing = drawing
        else:
            self.digital_design = None
            preview = self.library_preview()
            self.drawing = self.build_circuit(mode, render_only=True, source=source + (preview or ""))
        return self.drawing

    # Try solving and rendering as separate operations. Keep useful geometry when solving fails,
    # and avoid reporting a missing drawing as an error for quantity-only calculations.
    def compile(self, mode="auto", *, solve=True):
        """Refresh diagnostics, solution and drawing for the current source.

        Analysis and drawing intentionally remain distinct: legacy reduced-group
        calculations do not contain the same graph used for schematic geometry.
        """
        self._clear_results()
        if not mask_comments(self.source).strip():
            return
        try:
            mixed = self.mixed_source()
            self.preview_only = mixed is None and (self.is_digital() or bool(self.library_preview()))
        except CircuitError as error:
            self.issues = [issue_for(error)]
            return
        electrical = self.source if mixed is None else mixed.electrical
        if solve and not self.preview_only:
            try:
                self.solution = analyze(self.build_circuit(mode, source=electrical))
                self.issues = diagnostics(electrical, self.solution)
            except CircuitError as error:
                self.issues = [issue_for(error)]
        if mixed is not None:
            # The digital half runs in Logic simulation; adc rows set its inputs
            # from the electrical solution (circuitlab.language.mixed).
            try:
                self.digital_design = compile_digital_design(
                    mixed.digital, path=self.path, read_source=self.read_linked_source,
                )
                check_links(mixed, self.digital_design, None if self.solution is None else self.solution.circuit)
            except CircuitError as error:
                self.issues.append(issue_for(error))
        try:
            self.render("dc" if self.preview_only else mode)
        except CircuitError as error:
            # A valid quantity-only calculation has no schematic to draw.
            quantities_only = self.solution is not None and not self.solution.circuit.components
            if not self.issues and not quantities_only:
                self.issues = [issue_for(error)]

    def spice(self, mode="auto"):
        return export_spice(
            self.source, mode, path=self.path, read_source=self.read_linked_source,
        )

    def verilog(self):
        return export_verilog(self.source, path=self.path, read_source=self.read_linked_source)
