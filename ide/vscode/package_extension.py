"""Build the local OOC VS Code extension package without npm dependencies."""
# Package extension assets and a replaceable JavaScript runtime as one consistent release.
# Normalize text before hashing so Windows line-ending conversion does not masquerade as a
# compatibility change; publish the manifest only after all advertised artifacts are complete.

import argparse
import json
import hashlib
import os
from tempfile import NamedTemporaryFile
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile


EXTENSION = Path(__file__).resolve().parent
REPO = EXTENSION.parents[1]
VSIX_SCHEMA = "http://schemas.microsoft.com/developer/vsx-schema/2011"
CONTENT_SCHEMA = "http://schemas.openxmlformats.org/package/2006/content-types"
RUNTIME_FILES = ("runtime.js", "structure.js", "hover-client.js", "language-features.js")


# Hash loader/editor-registration assets separately from replaceable runtime files.
# Only a compatible loader can apply a feature-runtime update without a window reload.
def runtime_bundle(package, files):
    # Git's Windows line-ending conversion must not change live-update compatibility.
    files = {name: data.replace(b"\r\n", b"\n") for name, data in files.items()}
    # Anything outside the replaceable runtime is a conservative reload boundary.
    registration = {key: value for key, value in package.items() if key != "version"}
    stable = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()
              if name not in {*RUNTIME_FILES, "package.json", "README.md", "LICENSE"}}
    digest = hashlib.sha256(json.dumps([registration, stable], sort_keys=True).encode()).hexdigest()
    return json.dumps({
        "api": 1, "version": package["version"], "compatibility": digest,
        "files": {name: files[name].decode("utf-8") for name in RUNTIME_FILES},
    }, ensure_ascii=False).encode("utf-8")


def vsix_manifest(package, files):
    root = ET.Element("PackageManifest", Version="2.0.0", xmlns=VSIX_SCHEMA)
    metadata = ET.SubElement(root, "Metadata")
    ET.SubElement(
        metadata,
        "Identity",
        Id=package["name"],
        Version=package["version"],
        Publisher=package["publisher"],
        Language="en-US",
    )
    ET.SubElement(metadata, "DisplayName").text = package["displayName"]
    ET.SubElement(metadata, "Description").text = package["description"]
    ET.SubElement(metadata, "Categories").text = ",".join(package.get("categories", ()))
    ET.SubElement(metadata, "License").text = "extension/LICENSE"
    properties = ET.SubElement(metadata, "Properties")
    ET.SubElement(
        properties,
        "Property",
        Id="Microsoft.VisualStudio.Code.Engine",
        Value=package["engines"]["vscode"],
    )
    installation = ET.SubElement(root, "Installation")
    ET.SubElement(installation, "InstallationTarget", Id="Microsoft.VisualStudio.Code")
    ET.SubElement(root, "Dependencies")
    assets = ET.SubElement(root, "Assets")
    for kind, path in (
        ("Manifest", "package.json"),
        ("Details", "README.md"),
        ("License", "LICENSE"),
    ):
        if kind == "Details" and path not in files:
            continue
        ET.SubElement(
            assets,
            "Asset",
            Type=f"Microsoft.VisualStudio.Code.{kind}",
            Path=f"extension/{path}",
            Addressable="true",
        )
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def content_types():
    root = ET.Element("Types", xmlns=CONTENT_SCHEMA)
    for suffix, content_type in (
        (".code-snippets", "application/json"),
        (".js", "text/javascript"),
        (".json", "application/json"),
        (".md", "text/markdown"),
        (".vsixmanifest", "text/xml"),
    ):
        ET.SubElement(root, "Default", Extension=suffix, ContentType=content_type)
    ET.SubElement(root, "Override", PartName="/extension/LICENSE", ContentType="text/plain")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def build(output):
    package_path = EXTENSION / "package.json"
    package = json.loads(package_path.read_text(encoding="utf-8"))
    files = {
        "package.json": package_path,
        "LICENSE": REPO / "LICENSE",
        "extension.js": EXTENSION / "extension.js",
        "runtime.js": EXTENSION / "runtime.js",
        "live-runtime.js": EXTENSION / "live-runtime.js",
        "hover-client.js": EXTENSION / "hover-client.js",
        "language-features.js": EXTENSION / "language-features.js",
        "local-updates.js": EXTENSION / "local-updates.js",
        "installed-updates.js": EXTENSION / "installed-updates.js",
        "structure.js": EXTENSION / "structure.js",
        "language-configuration.json": EXTENSION / "language-configuration.json",
        "syntaxes/OOC.json": EXTENSION / "syntaxes/OOC.json",
    }
    readme = EXTENSION / "README.md"
    if readme.is_file():
        files["README.md"] = readme
    for contribution in package["contributes"].get("snippets", ()):
        path = PurePosixPath(contribution["path"])
        if path.parts[0] != "snippets" or ".." in path.parts:
            raise ValueError(f"Unexpected snippet path {path}")
        files[path.as_posix()] = EXTENSION / path

    files = {name: path.read_text(encoding="utf-8").encode("utf-8") for name, path in files.items()}
    files["runtime-bundle.json"] = runtime_bundle(package, files)
    output.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types())
        archive.writestr("extension.vsixmanifest", vsix_manifest(package, files))
        for name, data in files.items():
            archive.writestr(f"extension/{name}", data)


# Replace the destination only after writing all bytes, so polling editors never read a
# partially written package or release descriptor.
def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(data)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


# Write the package and runtime first, then advertise their matching hashes in latest.json.
def publish(output, directory=None):
    """Advertise only complete packages; running editors poll this local feed."""
    directory = directory or EXTENSION / "dist"
    data = output.read_bytes()
    with ZipFile(output) as archive:
        package = json.loads(archive.read("extension/package.json"))
        bundle = archive.read("extension/runtime-bundle.json")
    version = package["version"]
    filename = f"ooc-language-{version}.vsix"
    atomic_write(directory / filename, data)
    runtime_name = f"ooc-runtime-{version}.json"
    atomic_write(directory / runtime_name, bundle)
    release = {
        "id": f'{package["publisher"]}.{package["name"]}',
        "version": version,
        "file": filename,
        "sha256": hashlib.sha256(data).hexdigest(),
        "runtime": {"file": runtime_name, "sha256": hashlib.sha256(bundle).hexdigest()},
    }
    atomic_write(directory / "latest.json", (json.dumps(release, indent=2) + "\n").encode("utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="Where to write the .vsix package")
    output = parser.parse_args().output
    build(output)
    publish(output)
    print(output.resolve())


if __name__ == "__main__":
    main()
