"""Shared helpers for building config directories and release archives in tests."""

from __future__ import annotations

import io
import json
from pathlib import Path
import shutil
import tarfile

FIXTURES = Path(__file__).parent / "fixtures" / "localthings"
OWNER_UUID_DIFF = FIXTURES / "0001-owner-uuid.diff"
CONFIG_FLOW = "custom_components/localthings/config_flow.py"
MANIFEST = "custom_components/localthings/manifest.json"


def install_localthings(config_dir: Path, tag: str = "v0.41.0", version: str | None = None) -> None:
    """Put a LocalThings release's config_flow.py and manifest.json under custom_components."""
    target = config_dir / "custom_components" / "localthings"
    target.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FIXTURES / tag / "config_flow.py", target / "config_flow.py")
    manifest = json.loads((FIXTURES / tag / "manifest.json").read_text())
    if version is not None:
        manifest["version"] = version
    (target / "manifest.json").write_text(json.dumps(manifest))


def write_patch_set(
    config_dir: Path,
    name: str = "localthings",
    *,
    yaml_text: str | None = None,
    diffs: dict[str, str] | None = None,
) -> Path:
    folder = config_dir / "patches" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "patch.yaml").write_text(
        yaml_text
        if yaml_text is not None
        else 'target: localthings\nversions: ">=0.41,<0.43"\ndescription: owner UUID retry\n'
    )
    if diffs is None:
        diffs = {"0001-owner-uuid.diff": OWNER_UUID_DIFF.read_text()}
    for filename, text in diffs.items():
        (folder / filename).write_text(text)
    return folder


def release_tarball(tag: str, version: str | None = None, top: str = "localthings-0.42.0") -> bytes:
    """A GitHub-style source archive of a LocalThings release built from the fixtures."""
    manifest = json.loads((FIXTURES / tag / "manifest.json").read_text())
    if version is not None:
        manifest["version"] = version
    members = {
        f"{top}/{CONFIG_FLOW}": (FIXTURES / tag / "config_flow.py").read_bytes(),
        f"{top}/{MANIFEST}": json.dumps(manifest).encode(),
        f"{top}/README.md": b"readme",
    }
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()
