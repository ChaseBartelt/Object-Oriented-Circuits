"""Prepare and verify experimental Open MAX10 builds without running tools.

The existing DE10-Lite board compiler supplies conditioned HDL and pin
constraints. An external open backend performs synthesis through SVF generation.
Generated files do not qualify timing, hardware behavior, or programming.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
import re
from pathlib import Path
import tempfile

from circuitlab.exporters.verilog import compile_chips
from circuitlab.tooling import fpga
from circuitlab.tooling import daisy_audio


class OpenMax10Error(fpga.FpgaError):
    """An open build is unavailable, stale, or outside the qualified profile."""


GUARDED_PROTOCOL = "10M50DA_guarded_initialized_cram_12mhz_v1"


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _write_json(path, value):
    Path(path).write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def _guard(project):
    path = project.directory / "source-guard.json"
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != project.guard_sha256:
        raise OpenMax10Error("The open build project changed; create a new build.")
    guard = json.loads(data)
    if guard.get("schema_version") != 1 or not isinstance(guard.get("files"), dict) or not guard["files"]:
        raise OpenMax10Error("The open build source guard is incomplete.")
    if any(_sha(path) != expected for path, expected in guard["files"].items()):
        raise OpenMax10Error("An OOC include or generated board input changed; build again.")
    record = json.loads((project.directory / "openmax10-project.json").read_text())
    expected_top = project.top if project.board_profile == "board_io" else daisy_audio.TOP if project.board_profile == "daisy_audio" else None
    if (project.top != expected_top or record.get("top") != project.top or
        not isinstance(project.top,str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*",project.top) or
        record.get("board_profile") != project.board_profile or record.get("source_sha256") != project.source_sha256):
        raise OpenMax10Error("The open build board profile changed; create a new build.")
    return guard


@dataclass(frozen=True)
class OpenMax10Project:
    directory: Path
    source_sha256: str
    guard_sha256: str
    source_path: Path | None = None
    top: str = fpga.TOP
    board_profile: str = "board_io"

    def matches_source(self, source):
        if self.source_sha256 != fpga.source_digest(source):
            return False
        try:
            _guard(self)
            return True
        except (OSError, ValueError, KeyError, TypeError):
            return False


@dataclass(frozen=True)
class OpenMax10Backend:
    directory: Path
    python: Path

    @property
    def database(self):
        return self.directory / "artifacts"


@dataclass(frozen=True)
class OpenMax10Build:
    programming_file: Path
    report: dict
    upload_ready: bool = field(default=False, init=False)
    timing_verified: bool = field(default=False, init=False)
    hardware_verified: bool = field(default=False, init=False)


def discover_backend(path=""):
    """Find an explicitly configured open backend; never fall back to Quartus."""
    selected = path or os.environ.get("OOC_MAX10_BACKEND", "")
    if not selected:
        raise OpenMax10Error("Select the Open MAX10 backend folder, or set OOC_MAX10_BACKEND.")
    root = Path(selected).expanduser().resolve()
    interpreters = (root / ".venv/Scripts/python.exe", root / ".venv/bin/python")
    python = next((candidate for candidate in interpreters if candidate.is_file()), None)
    required = (root / "max10_open/__main__.py", root / "artifacts/device_architecture_10m50/architecture_manifest.json",
                root / "artifacts/routing_graph_10m50.sqlite", root / "artifacts/routing_switches_10m50.sqlite",
                root / "artifacts/terminal_muxes_10m50.sqlite", root / "artifacts/native_features_10m50_bound.sqlite",
                root / "artifacts/svf_model_10m50_native_attributes/model.json")
    if python is None or any(not candidate.is_file() for candidate in required):
        raise OpenMax10Error("The selected Open MAX10 folder needs its Python runtime, backend package, and device data.")
    return OpenMax10Backend(root, python)


def prepare_project(source, build_dir, *, source_path=None, board_profile="board_io"):
    """Snapshot the editor buffer and includes, preserving board conditioning.

    The main source is the current editor text. Included files are read once
    relative to source_path, then fingerprinted for the entire external build.
    """
    if board_profile not in {"board_io", "daisy_audio"}:
        raise OpenMax10Error("Choose the board_io or daisy_audio board profile.")
    origin = Path(source_path).expanduser().resolve() if source_path is not None else None
    dependencies, loaded = {}, {}

    def read_source(filename):
        path = Path(filename).resolve()
        if origin is not None and path == origin:
            return source
        if path not in loaded:
            data = path.read_bytes()
            dependencies[str(path)] = hashlib.sha256(data).hexdigest()
            loaded[path] = data.decode("utf-8-sig")
        return loaded[path]

    modules = compile_chips(source, path=origin, read_source=read_source)
    if board_profile == "daisy_audio":
        audio = daisy_audio.prepare_daisy_audio(modules, read_source=read_source)
        hdl, qsf, sdc, pins, top = audio.hdl, audio.qsf, audio.sdc, audio.pins, daisy_audio.TOP
    else:
        if any(name == "AUDIO_OUT" for module in modules for name, _ in module[1]):
            raise OpenMax10Error("AUDIO_OUT requires the board's 4mA drive profile. The open backend currently qualifies 8mA outputs only.")
        hdl, qsf, sdc = fpga.prepare_de10_lite(modules)
        pins = {name: fpga.PINS[name] for name, _ in modules[0][1]}
        top = modules[0][0]
    root = Path(build_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="open-max10-", dir=root))
    (directory / "build").mkdir()
    inputs = {"source_snapshot.ckt": source, f"build/{top}.v": hdl,
              f"{top}.qsf": qsf, f"{top}.sdc": sdc}
    for name, text in inputs.items():
        (directory / name).write_text(text, encoding="utf-8")
    _write_json(directory / "pins.json", pins)
    files = {str(directory / name): _sha(directory / name) for name in (*inputs, "pins.json")}
    source_sha = fpga.source_digest(source)
    _write_json(directory / "openmax10-project.json", {
        "schema_version": 1, "backend": "max10_open", "device": fpga.DEVICE, "top": top,
        "board_profile": board_profile,
        "source_path": str(origin) if origin is not None else None, "source_sha256": source_sha,
        "input_format": "verilog", "board_conditioning_preserved": True,
        "source_snapshot": str(directory / "source_snapshot.ckt"),
        "include_sha256": dependencies, "generated_input_sha256": files,
        "project_profile": "DE10-Lite unregistered3.3V_LVTTL_8mA_fast_no_external_VREF",
        "requires_existing_Daisy_pcm_bridge": board_profile == "daisy_audio",
        "timing_qualified": False, "hardware_verified": False, "programming_qualified": False,
    })
    files[str(directory / "openmax10-project.json")] = _sha(directory / "openmax10-project.json")
    files.update(dependencies)
    guard = directory / "source-guard.json"
    _write_json(guard, {"schema_version": 1, "files": files})
    return OpenMax10Project(directory, source_sha, _sha(guard), origin, top, board_profile)


# Fixed Python bootstrap, with all paths and build arguments passed as argv.
# QProcess can keep the project working directory; no shell or PYTHONPATH is used.
_LAUNCHER = "import sys;sys.path.insert(0,sys.argv[1]);from max10_open.__main__ import main;raise SystemExit(main(sys.argv[2:]))"


def build_command(project, backend):
    _guard(project)
    backend = backend if isinstance(backend, OpenMax10Backend) else discover_backend(backend)
    database = backend.database
    command = [str(backend.python), "-c", _LAUNCHER, str(backend.directory), "build-candidate",
        str(project.directory / f"build/{project.top}.v"), "--input-format", "verilog", "--top", project.top,
        "--source-guard", str(project.directory / "source-guard.json"), "--emit-svf",
        "--database", str(database), "--proof-dir", str(database),
        "--serializer-model", str(database / "svf_model_10m50_native_attributes"),
        "--out", str(project.directory / "open_build"), "--pins", str(project.directory / "pins.json"),
        "--include-io", "--max-slices-per-lab", "8",
        "--clock-profile-reference", str(database / "primitive_counter_reference"),
        "--ff-profile-reference", str(database / "packed_counter_reference")]
    ports = json.loads((project.directory / "pins.json").read_text())
    if "MAX10_CLK1_50" in ports:
        command.extend(["--clock-period", "MAX10_CLK1_50=20"])
    return command


def verify_build(project):
    """Verify a fresh generated research SVF, without granting programming."""
    try:
        _guard(project)
        manifest_path = project.directory / "open_build/candidate_manifest.json"
        manifest_bytes = manifest_path.read_bytes()
        report = json.loads(manifest_bytes)
        hdl = project.directory / f"build/{project.top}.v"
        if (report.get("status") != "experimental_programming_file_generated" or
            report.get("device") != fpga.DEVICE or report.get("source") != str(hdl) or
            report.get("source_sha256") != _sha(hdl) or report.get("input_format") != "verilog" or
            report.get("top") != project.top or report.get("source_guard_sha256") != project.guard_sha256 or
            report.get("quartus_invoked") is not False or report.get("cached_design_used") is not False or
            report.get("upload_ready") is not False or report.get("programmable") is not False):
            raise OpenMax10Error("The open backend did not produce a fresh matching experimental build.")
        assembly = report["stages"]["assembly"]
        protocol = assembly.get("programming_protocol", {})
        if (protocol.get("profile") != GUARDED_PROTOCOL or
            protocol.get("native_branch_static_control_flow_verified") is not True or
            protocol.get("dsm_clear_instruction_present") is not False or
            protocol.get("icb_program_instruction_present") is not False or
            protocol.get("flash_erase_or_program_instruction_present") is not False or
            protocol.get("requires_tdo_comparison_enforcement") is not True or
            protocol.get("requires_abort_on_first_comparison_failure") is not True):
            raise OpenMax10Error("The generated file lacks the guarded initialized-device programming profile; rebuild.")
        image = Path(assembly["programming_file"]).resolve()
        if (not image.is_relative_to(project.directory) or image.suffix.lower() != ".svf" or
            assembly.get("fresh_native_configuration_assembled") is not True or
            assembly.get("compiled_image_overlay_used") is not False or
            assembly.get("upload_ready") is not False or
            assembly.get("hardware_access_performed") is not False or _sha(image) != assembly["programming_file_sha256"]):
            raise OpenMax10Error("The generated experimental SVF changed or lacks native assembly evidence.")
        fingerprints = {"source_guard_sha256": project.guard_sha256,
            "candidate_manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(), "svf_sha256": _sha(image)}
        verified = project.directory / "openmax10-generated.json"
        if verified.exists() and json.loads(verified.read_text()) != fingerprints:
            raise OpenMax10Error("Previously checked open build files changed; create a new build.")
        _write_json(verified, fingerprints)
        return OpenMax10Build(image, report)
    except (OSError, KeyError, TypeError, UnicodeError, json.JSONDecodeError) as exc:
        raise OpenMax10Error("Cannot verify the experimental open build; rebuild and inspect its log.") from exc


def program_command(*_args, **_kwargs):
    raise OpenMax10Error("Open MAX10 programming remains unavailable until timing, hardware, and JTAG side effects are qualified.")


def board_check_command(backend, output_dir):
    """Plan an explicitly requested, read-only device/chain check."""
    backend = backend if isinstance(backend, OpenMax10Backend) else discover_backend(backend)
    return [str(backend.python), "-c", _LAUNCHER, str(backend.directory), "check-board",
            "--database", str(backend.database), "--out", str(Path(output_dir).resolve())]


def verify_board_check(output_dir):
    try:
        report = json.loads((Path(output_dir) / "board_check_manifest.json").read_text())
        if (report.get("status") != "read_only_preflight_passed" or report.get("read_only") is not True or
            report.get("configuration_write") is not False or report.get("upload_ready") is not False):
            raise OpenMax10Error("The read-only board check did not pass. Programming remains unavailable.")
        return report
    except (OSError, ValueError, TypeError) as error:
        raise OpenMax10Error("Cannot verify the read-only board check; inspect the log.") from error
