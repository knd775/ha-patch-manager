"""Shared helpers for building config directories and release archives in tests."""

import difflib
import io
import json
from pathlib import Path
import shutil
import tarfile

from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.issue_registry import IssueEntry
from homeassistant.util.json import JsonValueType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.patch_manager.const import DOMAIN

FIXTURES = Path(__file__).parent / "fixtures" / "acme"
FIX_DIFF = FIXTURES / "0001-retry-unauthorized.diff"
CLIENT = "custom_components/acme/client.py"
MANIFEST = "custom_components/acme/manifest.json"
ORIGINAL = (FIXTURES / "v1.1.0" / "client.py").read_text()


async def setup_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, title="Patch Manager")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def unified(before: str, after: str) -> str:
    """A diff of Acme's client.py, as `diff -u` writes it."""
    lines = difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        f"a/{CLIENT}",
        f"b/{CLIENT}",
    )
    return "".join(lines)


def client_text(config_dir: Path) -> str:
    return (config_dir / CLIENT).read_text()


def rename_diff(old: str, new: str) -> str:
    """A git diff for Acme 1.1.0 that replaces one string."""
    after = ORIGINAL.replace(old, new, 1)
    assert after != ORIGINAL
    return f"diff --git a/{CLIENT} b/{CLIENT}\n" + unified(ORIGINAL, after)


def state_of(hass: HomeAssistant, entity_id: str) -> State:
    state = hass.states.get(entity_id)
    assert state is not None, f"{entity_id} has no state"
    return state


def placeholders(issue: IssueEntry) -> dict[str, str]:
    assert issue.translation_placeholders is not None
    return issue.translation_placeholders


def dig(value: JsonValueType, *keys: str | int) -> JsonValueType:
    """Walk a JSON response, failing the test if a step isn't there."""
    for key in keys:
        if isinstance(key, int):
            assert isinstance(value, list), value
            value = value[key]
        else:
            assert isinstance(value, dict), value
            value = value[key]
    return value


def install_acme(config_dir: Path, tag: str = "v1.1.0", version: str | None = None) -> None:
    """Put a Acme release's client.py and manifest.json under custom_components."""
    target = config_dir / "custom_components" / "acme"
    target.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FIXTURES / tag / "client.py", target / "client.py")
    manifest = json.loads((FIXTURES / tag / "manifest.json").read_text())
    if version is not None:
        manifest["version"] = version
    (target / "manifest.json").write_text(json.dumps(manifest))


def write_patch_set(
    config_dir: Path,
    name: str = "acme",
    *,
    yaml_text: str | None = None,
    diffs: dict[str, str] | None = None,
) -> Path:
    folder = config_dir / "patches" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "patch.yaml").write_text(
        yaml_text
        if yaml_text is not None
        else 'target: acme\nversions: ">=1.1,<1.3"\ndescription: retry on 401\n'
    )
    if diffs is None:
        diffs = {"0001-retry-unauthorized.diff": FIX_DIFF.read_text()}
    for filename, text in diffs.items():
        (folder / filename).write_text(text)
    return folder


def release_tarball(tag: str, version: str | None = None, top: str = "acme-1.2.0") -> bytes:
    """A GitHub-style source archive of a Acme release built from the fixtures."""
    manifest = json.loads((FIXTURES / tag / "manifest.json").read_text())
    if version is not None:
        manifest["version"] = version
    members = {
        f"{top}/{CLIENT}": (FIXTURES / tag / "client.py").read_bytes(),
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
