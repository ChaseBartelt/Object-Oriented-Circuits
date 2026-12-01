"""Run the SDK-free C++ protocol and audio-bridge tests on the host."""

import argparse
import os
from pathlib import Path
import subprocess


def run(args):
    tests = Path(__file__).resolve().parent
    output = args.output.resolve() if args.output else tests.parent / "build/host_tests"
    output.mkdir(parents=True, exist_ok=True)
    zig = args.zig.resolve() if args.zig else None
    if zig and os.name == "nt":
        definition = output / "kernel32.def"
        definition.write_text("LIBRARY KERNEL32.dll\nEXPORTS\nExitProcess\n")
        subprocess.run([str(zig), "dlltool", "-m", "i386:x86-64", "-d",
                        str(definition), "-l", str(output / "kernel32.lib")], check=True)
    for name in ("protocol_test", "bridge_test"):
        source = tests / f"{name}.cpp"
        executable = output / (name + (".exe" if os.name == "nt" else ""))
        if zig and os.name == "nt":
            obj = output / f"{name}.obj"
            subprocess.run([
                str(zig), "-cc1", "-triple", "x86_64-pc-windows-msvc",
                "-std=c++14", "-x", "c++", "-ffreestanding", "-fdeclspec", "-O2",
                "-isystem", str(zig.parent / "lib/include"), "-DSEED3_TEST_NO_CRT",
                "-emit-obj", str(source), "-o", str(obj),
            ], check=True)
            subprocess.run([
                str(zig), "lld-link", "/subsystem:console", "/entry:mainCRTStartup",
                "/nodefaultlib", "/out:" + str(executable), str(obj),
                str(output / "kernel32.lib"),
            ], check=True)
        else:
            compiler = [str(zig), "c++"] if zig else [args.cxx]
            subprocess.run([*compiler, "-std=c++14", "-O2", str(source),
                            "-o", str(executable)], check=True)
        subprocess.run([str(executable)], check=True)
        print(f"{name}: PASS", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zig", type=Path, help="Optional Zig executable (0.15.2 tested)")
    parser.add_argument("--cxx", default="c++", help="Host C++ compiler when not using Zig")
    parser.add_argument("--output", type=Path, help="Defaults to daisy/build/host_tests")
    run(parser.parse_args())
