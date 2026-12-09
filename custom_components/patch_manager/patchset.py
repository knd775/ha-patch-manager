"""Patch sets on disk: loading, evaluating, applying and reverting.

Everything here is synchronous and free of Home Assistant imports; the integration runs it
in the executor.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tarfile
import tempfile
from typing import Literal

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version
import voluptuous as vol
import yaml

from .diff import DiffError, FilePatch, HunkMismatch, apply_file_patch, parse_diff

# Files are decoded this way so that any byte sequence round-trips unchanged.
_ENCODING = "utf-8"
_ERRORS = "surrogateescape"

_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_DOMAIN = re.compile(r"^[a-z0-9_]+$")
_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

CONFIG_FILE = "patch.yaml"
BACKUP_META = "meta.json"
BACKUP_FILES = "files"


def _specifier(value: object) -> SpecifierSet:
    try:
        return SpecifierSet(str(value))
    except InvalidSpecifier as err:
        raise vol.Invalid(f"invalid version specifier: {value}") from err


CONFIG_SCHEMA = vol.Schema(
    {
        vol.Required("target"): vol.All(str, vol.Match(_DOMAIN)),
        vol.Required("versions"): _specifier,
        vol.Optional("description", default=""): str,
        vol.Optional("auto_restart", default=False): bool,
        # Overrides for when the HACS update entity or GitHub repository can't be
        # discovered automatically.
        vol.Optional("update_entity"): vol.All(str, vol.Match(r"^update\.[a-z0-9_]+$")),
        vol.Optional("repository"): vol.All(str, vol.Match(_REPOSITORY)),
    },
    extra=vol.PREVENT_EXTRA,
)


class PatchSetError(Exception):
    """A patch set can't be loaded or acted on."""


class PathRefused(PatchSetError):
    """A diff names a path outside the target integration's folder."""


@dataclass(frozen=True)
class DiffFile:
    name: str
    sha256: str
    patches: tuple[FilePatch, ...]

    @property
    def paths(self) -> list[str]:
        return [p.path for p in self.patches]


@dataclass(frozen=True)
class PatchSetConfig:
    target: str
    versions: SpecifierSet
    description: str = ""
    auto_restart: bool = False
    update_entity: str | None = None
    repository: str | None = None


@dataclass(frozen=True)
class PatchSet:
    """A loaded patch set. `error` is set (and `config` may be None) when loading failed."""

    name: str
    folder: Path
    config: PatchSetConfig | None
    diffs: tuple[DiffFile, ...] = ()
    error: str | None = None

    @property
    def fingerprint(self) -> str:
        digest = hashlib.sha256()
        for diff in self.diffs:
            digest.update(f"{diff.name}:{diff.sha256}\n".encode())
        return digest.hexdigest()


def load_patch_sets(patches_dir: Path) -> list[PatchSet]:
    """Discover patch sets, one per sub-folder that holds a patch.yaml."""
    if not patches_dir.is_dir():
        return []
    sets = []
    for folder in sorted(patches_dir.iterdir()):
        if folder.is_dir() and (folder / CONFIG_FILE).is_file():
            sets.append(load_patch_set(folder))
    return sets


def load_patch_set(folder: Path) -> PatchSet:
    name = folder.name
    if not _NAME.match(name):
        return PatchSet(name, folder, None, error=f"invalid patch set name: {name!r}")
    try:
        raw = yaml.safe_load((folder / CONFIG_FILE).read_text(encoding="utf-8")) or {}
        conf = CONFIG_SCHEMA(raw)
    except (OSError, yaml.YAMLError, vol.Invalid) as err:
        return PatchSet(name, folder, None, error=f"{CONFIG_FILE}: {err}")

    config = PatchSetConfig(
        target=conf["target"],
        versions=conf["versions"],
        description=conf["description"],
        auto_restart=conf["auto_restart"],
        update_entity=conf.get("update_entity"),
        repository=conf.get("repository"),
    )

    diffs = []
    for path in sorted(folder.glob("*.diff")):
        try:
            diffs.append(_load_diff(path, config.target))
        except (OSError, DiffError, PathRefused) as err:
            return PatchSet(name, folder, config, error=f"{path.name}: {err}")

    if not diffs:
        return PatchSet(name, folder, config, error="no *.diff files")
    return PatchSet(name, folder, config, tuple(diffs))


def _load_diff(path: Path, target: str) -> DiffFile:
    data = path.read_bytes()
    patches = tuple(parse_diff(data.decode(_ENCODING, _ERRORS)))
    for patch in patches:
        for side in (patch.old_path, patch.new_path):
            if side is not None:
                check_relative_path(side, target)
    return DiffFile(path.name, hashlib.sha256(data).hexdigest(), patches)


def check_relative_path(rel: str, target: str) -> PurePosixPath:
    """Lexical check: the path must sit under custom_components/<target>/."""
    # Split by hand: PurePosixPath silently drops "." and doubled slashes.
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts) or "\\" in rel or "\0" in rel:
        raise PathRefused(f"refusing path {rel!r}")
    if len(parts) < 3 or parts[0] != "custom_components" or parts[1] != target:
        raise PathRefused(f"refusing path {rel!r}: outside custom_components/{target}/")
    return PurePosixPath(rel)


class Workspace:
    """The target integration's folder, with every access checked for containment."""

    def __init__(self, config_dir: Path, target: str) -> None:
        self.config_dir = config_dir
        self.target = target
        self.root = config_dir / "custom_components" / target

    def resolve(self, rel: str) -> Path:
        parts = check_relative_path(rel, self.target).parts[2:]
        if self.root.is_symlink():
            raise PathRefused(f"refusing to write through symlinked folder {self.root}")
        real_root = self.root.resolve()
        current = self.root
        for part in parts:
            current = current / part
            if current.is_symlink():
                raise PathRefused(f"refusing path {rel!r}: {current} is a symlink")
        if not current.resolve().is_relative_to(real_root):
            raise PathRefused(f"refusing path {rel!r}: resolves outside {self.root}")
        return current

    def exists(self) -> bool:
        return self.root.is_dir()

    def read(self, rel: str) -> str | None:
        path = self.resolve(rel)
        try:
            return path.read_bytes().decode(_ENCODING, _ERRORS)
        except FileNotFoundError:
            return None

    def write(self, rel: str, content: str | None) -> None:
        path = self.resolve(rel)
        if content is None:
            path.unlink(missing_ok=True)
            return
        _atomic_write(path, content.encode(_ENCODING, _ERRORS))

    def manifest_version(self) -> str | None:
        return manifest_version_from(self.read(f"custom_components/{self.target}/manifest.json"))


def manifest_version_from(text: str | None) -> str | None:
    if text is None:
        return None
    try:
        version = json.loads(text).get("version")
    except ValueError, AttributeError:
        return None
    return str(version) if version is not None else None


def version_allowed(version: str | None, versions: SpecifierSet) -> bool:
    if version is None:
        return False
    try:
        # A beta of an otherwise-covered release should still be patched.
        return versions.contains(Version(version), prereleases=True)
    except InvalidVersion:
        return False


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = path.stat().st_mode & 0o7777
    except FileNotFoundError:
        mode = 0o644
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@dataclass(frozen=True)
class Failure:
    diff: str
    file: str
    hunk: int | None  # 1-based, None when the whole file is the problem
    header: str | None
    reason: str

    def describe(self) -> str:
        where = f"hunk #{self.hunk} `{self.header}`" if self.hunk else "file"
        return f"{self.diff}: {self.file}: {where}: {self.reason}"

    def as_dict(self) -> dict[str, object]:
        return {
            "diff": self.diff,
            "file": self.file,
            "hunk": self.hunk,
            "header": self.header,
            "reason": self.reason,
        }


@dataclass
class Evaluation:
    state: Literal["applied", "pending", "failed"]
    originals: dict[str, str | None] = field(default_factory=dict)
    results: dict[str, str | None] = field(default_factory=dict)
    failure: Failure | None = None

    @property
    def changed(self) -> dict[str, str | None]:
        return {p: c for p, c in self.results.items() if c != self.originals.get(p)}


Reader = Callable[[str], str | None]


def evaluate(diffs: Iterable[DiffFile], read: Reader) -> Evaluation:
    """Work out whether a patch set is applied, pending, or broken, without writing.

    1. If every diff reverses cleanly (last diff first), the whole set is already in place.
    2. Otherwise apply diffs in order on an in-memory copy. A step that won't apply
       forward but reverses cleanly is already in place and is skipped, which covers a set
       that gained a new diff after the earlier ones were applied.
    """
    steps = [(diff.name, patch) for diff in diffs for patch in diff.patches]
    originals: dict[str, str | None] = {}

    def load(state: dict[str, str | None], path: str) -> str | None:
        if path not in state:
            if path not in originals:
                originals[path] = read(path)
            state[path] = originals[path]
        return state[path]

    reverse_state: dict[str, str | None] = {}
    try:
        for _, patch in reversed(steps):
            rev = patch.reversed()
            reverse_state[rev.path] = apply_file_patch(load(reverse_state, rev.path), rev)
    except HunkMismatch:
        pass
    else:
        return Evaluation("applied", originals=dict(originals))

    state: dict[str, str | None] = {}
    for diff_name, patch in steps:
        current = load(state, patch.path)
        try:
            state[patch.path] = apply_file_patch(current, patch)
        except HunkMismatch as err:
            try:
                apply_file_patch(current, patch.reversed())
            except HunkMismatch:
                hunk = err.hunk_index + 1 if err.hunk else None
                header = err.hunk.header if err.hunk else None
                failure = Failure(diff_name, err.path, hunk, header, err.reason)
                return Evaluation("failed", originals=dict(originals), failure=failure)

    evaluation = Evaluation("pending", originals=dict(originals), results=state)
    if not evaluation.changed:
        evaluation.state = "applied"
    return evaluation


def apply(workspace: Workspace, diffs: Iterable[DiffFile], backup_dir: Path) -> Evaluation:
    """Evaluate against disk and, if pending, write every changed file or none of them.

    Originals go to `backup_dir` first. A backup taken on a different target version is
    replaced only once the new write has succeeded.
    """
    evaluation = evaluate(diffs, workspace.read)
    if evaluation.state != "pending":
        return evaluation

    version = workspace.manifest_version()
    changed = evaluation.changed
    meta = _read_backup_meta(backup_dir)

    if meta is not None and meta.get("target_version") == version:
        # Same install: keep the oldest original of each file, add any new ones.
        staging = None
        _write_backup(
            backup_dir,
            version,
            {p: evaluation.originals[p] for p in changed if p not in meta["files"]},
            existing=meta["files"],
        )
    else:
        staging = backup_dir.with_name(f"{backup_dir.name}.new")
        shutil.rmtree(staging, ignore_errors=True)
        _write_backup(staging, version, {p: evaluation.originals[p] for p in changed})

    written: list[str] = []
    try:
        for path, content in changed.items():
            workspace.write(path, content)
            written.append(path)
    except BaseException:
        for path in written:
            workspace.write(path, evaluation.originals[path])
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        raise

    if staging is not None:
        shutil.rmtree(backup_dir, ignore_errors=True)
        staging.rename(backup_dir)
    return evaluation


def revert(workspace: Workspace, backup_dir: Path) -> list[str]:
    """Restore stored originals. Refuses if the target was updated since the backup."""
    meta = _read_backup_meta(backup_dir)
    if meta is None:
        raise PatchSetError("no backup to restore")
    version = workspace.manifest_version()
    if meta.get("target_version") != version:
        raise PatchSetError(
            f"backup was taken on version {meta.get('target_version')}, "
            f"but {version} is installed now; refusing to restore"
        )

    restore: dict[str, str | None] = {}
    for rel, info in meta["files"].items():
        if info.get("existed"):
            data = (backup_dir / BACKUP_FILES / rel).read_bytes()
            restore[rel] = data.decode(_ENCODING, _ERRORS)
        else:
            restore[rel] = None

    current = {rel: workspace.read(rel) for rel in restore}
    written: list[str] = []
    try:
        for rel, content in restore.items():
            workspace.write(rel, content)
            written.append(rel)
    except BaseException:
        for rel in written:
            workspace.write(rel, current[rel])
        raise

    shutil.rmtree(backup_dir)
    return sorted(restore)


def has_backup(backup_dir: Path) -> bool:
    return _read_backup_meta(backup_dir) is not None


def _read_backup_meta(backup_dir: Path) -> dict | None:
    try:
        meta = json.loads((backup_dir / BACKUP_META).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(meta, dict) or not isinstance(meta.get("files"), dict):
        return None
    return meta


def _write_backup(
    backup_dir: Path,
    version: str | None,
    originals: dict[str, str | None],
    existing: dict[str, dict] | None = None,
) -> None:
    files = dict(existing or {})
    for rel, content in originals.items():
        # The relative path was already checked to be under custom_components/<target>/.
        if content is not None:
            _atomic_write(backup_dir / BACKUP_FILES / rel, content.encode(_ENCODING, _ERRORS))
        files[rel] = {"existed": content is not None}
    meta = {"target_version": version, "files": files}
    _atomic_write(backup_dir / BACKUP_META, json.dumps(meta, indent=2).encode())


@dataclass(frozen=True)
class PreflightResult:
    state: Literal["applied", "pending", "failed"]
    version: str | None
    message: str | None = None
    failure: Failure | None = None


def preflight_paths(patch_set: PatchSet) -> set[str]:
    """Files a pre-flight needs from a release: everything the diffs touch, plus the manifest."""
    assert patch_set.config is not None
    paths = {path for diff in patch_set.diffs for path in diff.paths}
    paths.add(f"custom_components/{patch_set.config.target}/manifest.json")
    return paths


def read_tarball(data: bytes, wanted: set[str]) -> dict[str, str]:
    """Read selected files from a GitHub source archive, in memory.

    GitHub archives wrap everything in one `<repo>-<ref>/` folder, which is dropped.
    Nothing is extracted to disk, so member names can't escape anywhere.
    """
    files: dict[str, str] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
            for member in archive:
                if not member.isfile():
                    continue
                _, _, rel = member.name.partition("/")
                if rel in wanted and (handle := archive.extractfile(member)) is not None:
                    files[rel] = handle.read().decode(_ENCODING, _ERRORS)
    except (tarfile.TarError, EOFError, OSError) as err:
        raise PatchSetError(f"unreadable release archive: {err}") from err
    return files


def preflight(patch_set: PatchSet, files: dict[str, str]) -> PreflightResult:
    """Dry-run a patch set against files taken from a release that isn't installed yet."""
    assert patch_set.config is not None
    config = patch_set.config
    manifest = files.get(f"custom_components/{config.target}/manifest.json")
    if manifest is None:
        raise PatchSetError(f"release has no custom_components/{config.target}/manifest.json")
    version = manifest_version_from(manifest)
    if not version_allowed(version, config.versions):
        return PreflightResult(
            "failed", version, f"{config.target} {version} is outside {config.versions}"
        )
    evaluation = evaluate(patch_set.diffs, files.get)
    message = evaluation.failure.describe() if evaluation.failure else None
    if evaluation.state == "applied":
        message = "the release already contains these changes"
    return PreflightResult(evaluation.state, version, message, evaluation.failure)
