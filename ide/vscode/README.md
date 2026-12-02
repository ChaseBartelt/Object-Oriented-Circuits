# OOC for VS Code

Language support for .ckt files: highlighting, snippets, Outline, folding, navigation, live diagnostics, autocomplete, parameter hints, Quick Fixes and gate/chip/wire hover previews. Edit syntaxes/OOC.json for highlighting rules and snippets/ooc.code-snippets for snippets.

## Live checking and suggestions

In trusted workspaces, OOC checks unsaved editor text after a short pause. Red squiggles and the Problems panel show errors from the same analog/digital compilers used by **Check Circuit**, including invalid expressions, units, names, pin counts, widths and includes. Open include buffers override saved versions. Checks never solve, simulate or lay out a circuit. The compiler reports its first error; fixing it reveals subsequent errors.

Use **Ctrl+Space** for keyword, local-name, included-chip, function, component-snippet and SI-unit suggestions. Typing `(` or `,` shows call parameters, including custom chip pin order. **Ctrl+.** offers safe fixes such as adding missing `between(...)` parentheses or correcting a misspelled chip/signal name. A valid connection or capacitor value cannot be identified as a design mistake without knowing the intended circuit, so those are not automatically rewritten.

`ooc.liveDiagnostics` enables checking; `ooc.diagnosticsDelay` defaults to 600 ms and `ooc.diagnosticsTimeout` to 15 seconds. Expensive checks run separately from suggestions, at most two at a time, and edits cancel obsolete checks. Timeouts and missing Python runtimes are reported in the OOC output channel. Manual **Check Circuit** remains available for projects that need more time. Restricted Mode retains highlighting, snippets and navigation; compiler-backed language services require workspace trust.

Compiler-backed editing needs the matching Python backend containing `circuitlab.tooling.language_service`. A source checkout uses its updated backend directly; installing only a new VSIX does not update an older standalone OOC application's Python files.

## Run a circuit

Install OOC or set up the [source checkout](../../README.md#quick-start). Open your circuit folder, save a .ckt file, and click the play button or **OOC: Run Circuit / Open Schematic**. Save again to update the same viewer. **OOC: Check Circuit** validates source; **OOC: Solve Circuit** prints electrical results.

The extension discovers a checkout or installed runtime. Use **OOC: Project Root**, **OOC: Python Path**, or **OOC: Installation Path** when needed. Workspace trust is required before compiler commands run. Save included files before running their entry circuit.

Hover a gate/chip name for its reference symbol or pinout, and a wire argument for its connected path. F12 navigates definitions and includes. Digital syntax supports buses, clock blocks, +=, Hz increments, every(...), and behavioral chip assembly. Electrical and digital source have separate execution rules.

In a `.ckt` editor, select lines and press **Ctrl+#** (**Ctrl+Shift+3** on a US keyboard) or **Ctrl+/** to toggle line comments. The shortcut removes both `#` and `//` from a fully commented selection. New line comments use `//`. You can also run **OOC: Toggle Line Comment** from the Command Palette.

## Declaration groups and hardware folding

Anonymous or named `input`, `output`, and `wire` blocks appear in the Outline.
Only their keywords use orange, blue and teal respectively. Chip header parameters use orange for inputs and blue for outputs; group labels are white and members retain normal colors.
Multiline quoted connection lists keep one string color on every line.
`memory_pins`, `core_pins`, multiline calls, groups, `clear` blocks, ARM code,
control blocks and include sections can be folded from their opening lines.
Generated identifiers accept both `R*{i}` and `R${i}`, with matching
highlighting and folding. Ordinary multiplication and wire counters keep
their existing syntax.

Operators have separate colors for comparisons, logical operations, bitwise
operations, shifts, conditional selection, arithmetic and assignment. Paired
comparisons such as `<` and `>` share a color. ARM blocks use dark red for
instructions and directives, blue registers, green labels and targets,
orange immediates and grey comments.

## Build the extension from source

From the checkout root:

    .\.venv\Scripts\python.exe ide/vscode/package_extension.py ide/vscode/dist/ooc-language.vsix

Install ide/vscode/dist/ooc-language-<version>.vsix with **Extensions: Install from VSIX**. The builder also creates the local update manifest and runtime bundle. Increment package.json before packaging a new extension release; rebuilding the same version does not trigger updates.

Source checkouts watch this local feed. Compatible runtime.js, structure.js, hover-client.js and language-features.js updates can apply live; grammar, registration and bootstrap changes can require reload. Python changes require restarting their running processes. Installed users use **OOC: Check for Updates** for the complete application bundle.

Packaging and syntax tests live in tests/tooling. Run them with `python -m unittest discover -s tests/tooling -t .`; use `node --check` on the extension's JavaScript files for syntax checks.

Analog and digital blocks, model properties, math/state functions, component calls, constants, SI units, wire counters, and control flow have distinct syntax scopes. Both editors use blue (`#659CD7`) for `analog`, `digital`, and `count`, light blue (`#AED6FF`) for `measure`, and orange (`#F6A652`) for `@override`. Other VS Code syntax follows your active theme. Quoted paths and comments retain their own colors. FPGA declarations, signals, bit widths/selectors, and clock/timing shortcuts also remain highlighted. After installing a grammar update, use **Developer: Reload Window** to load the new highlighting.
