"""Launch the IDE viewer or optional source editor."""
# Choose the lightweight IDE viewer or the optional source editor at startup.
# Qt and window classes are loaded inside main so importing the package does not open a GUI.

import argparse
import sys
import json


# Use the stdin bridge only for IDE-controlled windows; standalone files use the editor shell.
def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", nargs="?", help="Circuit source file")
    parser.add_argument("--editor", action="store_true",
                        help="Show the IDE viewer and accept reload requests on stdin")
    args = parser.parse_args(argv)
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    app = QApplication([sys.argv[0]])
    if args.editor:
        from circuitlab.tooling.editor_bridge import EditorBridge
        from circuitlab.viewer.window import ViewerWindow

        window = ViewerWindow()
        # An IDE talks over pipes. The installed shortcut (pythonw) has no standard streams and
        # a terminal has a console: with nobody to acknowledge a source edit, leave the viewer
        # to write it to the file itself.
        attached = sys.stdin is not None and sys.stdout is not None and not sys.stdin.isatty()
        if attached:
            bridge = EditorBridge(window)
            bridge.requested.connect(window.open_from_editor, Qt.ConnectionType.QueuedConnection)
            bridge.refreshed.connect(window.refresh_from_editor, Qt.ConnectionType.QueuedConnection)
            bridge.edited.connect(window.source_tools.result, Qt.ConnectionType.QueuedConnection)
            window.source_tools.sender = lambda request: print(json.dumps(request), flush=True)
    else:
        from circuitlab.viewer.legacy import MainWindow
        window = MainWindow()
    if args.file:
        window.open_path(args.file)
    window.show()
    if args.editor and attached:
        bridge.start(sys.stdin)
    return app.exec()


if __name__ == "__main__":
    if not __package__:
        from pathlib import Path

        # Replace the script directory so local modules cannot shadow the standard library.
        script_dir = Path(__file__).resolve().parent
        if sys.path and Path(sys.path[0]).resolve() == script_dir:
            sys.path.pop(0)
        sys.path.insert(0, str(script_dir.parent))

    raise SystemExit(main())
