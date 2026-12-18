"""Patch sets on disk: loading, evaluating, applying and reverting.

Everything here is synchronous and free of Home Assistant imports; the integration runs it
in the executor.
"""

from collections.abc import Callable, Iterable, Mapping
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
import time
from typing import Literal

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version
import probatio
import yaml

from .diff import DiffError, FilePatch, HunkMismatch, apply_file_patch, parse_diff, split_lines

# Files are decoded this way so that any byte sequence round-trips unchanged.
_ENCODING = "utf-8"
_ERRORS = "surrogateescape"


def decode_diff(data: bytes) -> str:
    return data.decode(_ENCODING, _ERRORS)


_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_DOMAIN = re.compile(r"^[a-z0-9_]+$")
_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

CONFIG_FILE = "patch.yaml"
# The diff a set added from the UI keeps; other *.diff files in its folder are left alone.
PATCH_FILE = "patch.diff"
BACKUP_META = "meta.json"
BACKUP_FILES = "files"


def _specifier(value: object) -> SpecifierSet:
    try:
        return SpecifierSet(str(value))
    except InvalidSpecifier as err:
        raise probatio.Invalid(f"invalid version specifier: {value}") from err


CONFIG_SCHEMA = probatio.Schema(
    {
        probatio.Required("target"): probatio.All(str, probatio.Match(_DOMAIN)),
        probatio.Required("versions"): _specifier,
        probatio.Optional("description", default=""): str,
        probatio.Optional("enabled", default=True): bool,
        probatio.Optional("auto_restart", default=False): bool,
        # Overrides for when the Marketplace update entity or GitHub repository can't be
        # discovered automatically.
        probatio.Optional("update_entity"): probatio.All(
            str, probatio.Match(r"^update\.[a-z0-9_]+$")
        ),
        probatio.Optional("repository"): probatio.All(str, probatio.Match(_REPOSITORY)),
        # Where the diff was fetched from. Only read when refetching, which is always manual.
        probatio.Optional("source_url"): probatio.All(str, probatio.Match(r"^https?://\S+$")),
    },
    extra=probatio.PREVENT_EXTRA,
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
    source_url: str | None = None
    enabled: bool = True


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
    except (OSError, yaml.YAMLError, probatio.Invalid) as err:
        return PatchSet(name, folder, None, error=f"{CONFIG_FILE}: {err}")

    config = PatchSetConfig(
        target=conf["target"],
        versions=conf["versions"],
        description=conf["description"],
        enabled=conf["enabled"],
        auto_restart=conf["auto_restart"],
        update_entity=conf.get("update_entity"),
        repository=conf.get("repository"),
        source_url=conf.get("source_url"),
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
    patches = _parse_for_target(data.decode(_ENCODING, _ERRORS), target)
    return DiffFile(path.name, hashlib.sha256(data).hexdigest(), patches)


def _parse_for_target(text: str, target: str) -> tuple[FilePatch, ...]:
    patches = tuple(parse_diff(text))
    for patch in patches:
        for side in (patch.old_path, patch.new_path):
            if side is not None:
                check_relative_path(side, target)
    return patches


class NothingForTarget(PatchSetError):
    """After dropping other files, the diff changes nothing in the target integration."""


@dataclass(frozen=True)
class PreparedDiff:
    text: str
    files: list[str]
    dropped: list[str]


def prepare_diff(text: str, target: str) -> PreparedDiff:
    """Keep the parts of a diff for `target` and validate them the way loading would.

    Raises NothingForTarget, or DiffError/PathRefused for a diff that can't be used.
    """
    text, dropped = target_sections(text, target)
    if not text.strip():
        raise NothingForTarget(f"nothing under custom_components/{target}/")
    files = sorted({patch.path for patch in _parse_for_target(text, target)})
    return PreparedDiff(text, files, dropped)


def valid_name(name: str) -> bool:
    return bool(_NAME.match(name))


def valid_versions(value: str) -> bool:
    # An empty specifier matches every version, which defeats the version gate.
    if not value.strip():
        return False
    try:
        _specifier(value)
    except probatio.Invalid:
        return False
    return True


_GIT_HEADER = "diff --git "
_GITHUB_CHANGE = re.compile(
    r"^https://github\.com/([^/?#]+/[^/?#]+)/(?:pull/\d+/(?=commits/))?"
    r"(pull/\d+|commits?/[0-9a-fA-F]{7,40}|compare/[^?#]+?)"
    r"(?:/(?:files|commits))?/?(?:[?#].*)?$"
)


def github_diff_url(url: str) -> str:
    """Turn a GitHub pull request, commit or compare page into the URL of its raw diff."""
    url = url.strip()
    match = _GITHUB_CHANGE.match(url)
    if match is None or match.group(2).endswith((".diff", ".patch")):
        return url
    # A commit seen inside a pull request is at pull/<n>/commits/<sha>.
    change = match.group(2).replace("commits/", "commit/", 1)
    return f"https://github.com/{match.group(1)}/{change}.diff"


def target_sections(text: str, target: str) -> tuple[str, list[str]]:
    """Keep only the file sections of a git diff that touch the target integration.

    Upstream changes usually also touch tests, docs or CI, which would otherwise make the
    whole set fail to load. Returns the kept text and the paths that were dropped. Diffs
    without git headers are returned unchanged; loading then reports any stray path.
    """
    lines = split_lines(text)
    if not any(line.startswith(_GIT_HEADER) for line in lines):
        return text, []
    prefix = f"custom_components/{target}/"
    kept: list[str] = []
    dropped: list[str] = []
    keep = False
    for line in lines:
        if line.startswith(_GIT_HEADER):
            paths = line[len(_GIT_HEADER) :].rstrip("\r\n")
            keep = paths.startswith(f"a/{prefix}") or f" b/{prefix}" in paths
            if not keep:
                path = paths.rsplit(" b/", 1)[-1]
                if path not in dropped:
                    dropped.append(path)
        if keep:
            kept.append(line)
    return "".join(kept), dropped


def installed_integrations(config_dir: Path) -> list[tuple[str, str, str | None]]:
    """(domain, display name, version) for every custom integration except this one."""
    found = []
    root = config_dir / "custom_components"
    if not root.is_dir():
        return []
    for folder in sorted(root.iterdir()):
        domain = folder.name
        if domain == "patch_manager" or not _DOMAIN.match(domain):
            continue
        try:
            text = (folder / "manifest.json").read_text(encoding="utf-8")
            manifest = json.loads(text)
        except OSError, ValueError:
            continue
        name = manifest.get("name") if isinstance(manifest, dict) else None
        label = name if isinstance(name, str) and name else domain
        found.append((domain, label, manifest_version_from(text)))
    return found


def merge_config(folder: Path, updates: Mapping[str, object | None]) -> dict[str, object]:
    """patch.yaml with `updates` merged in, validated but not written.

    A None value removes the key. Keys the update doesn't mention, such as overrides added
    by hand, are kept.
    """
    if not valid_name(folder.name):
        raise PatchSetError(f"invalid patch set name: {folder.name!r}")
    config: dict[str, object] = {}
    try:
        existing = yaml.safe_load((folder / CONFIG_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        existing = None
    except (OSError, yaml.YAMLError) as err:
        raise PatchSetError(f"{CONFIG_FILE}: {err}") from err
    if isinstance(existing, dict):
        config.update(existing)
    for key, value in updates.items():
        if value is None:
            config.pop(key, None)
        else:
            config[key] = value
    try:
        CONFIG_SCHEMA(dict(config))
    except probatio.Invalid as err:
        raise PatchSetError(f"{CONFIG_FILE}: {err}") from err
    return config


def write_set_files(folder: Path, config: Mapping[str, object], diff_text: str | None) -> None:
    """Write patch.yaml, from merge_config, and the set's diff when given."""
    folder.mkdir(parents=True, exist_ok=True)
    if diff_text is not None:
        _atomic_write(folder / PATCH_FILE, diff_text.encode(_ENCODING, _ERRORS))
    # Written last: a folder only counts as a set once patch.yaml exists.
    text = yaml.safe_dump(dict(config), sort_keys=False, allow_unicode=True)
    _atomic_write(folder / CONFIG_FILE, text.encode("utf-8"))


def read_patch_file(folder: Path) -> str | None:
    try:
        return (folder / PATCH_FILE).read_bytes().decode(_ENCODING, _ERRORS)
    except FileNotFoundError:
        return None


def dry_run(
    config_dir: Path, folder: Path, config: Mapping[str, object], backup_dir: Path, text: str
) -> Failure | None:
    """Check a replacement diff before anything is written or reverted.

    The set's other diffs are checked along with it, against the files as they'd be once
    the set's current patch is reverted, using its backup. Returns None if it applies, or
    if the installed version isn't covered (that set is then skipped, which isn't an error).
    """
    conf = CONFIG_SCHEMA(dict(config))
    workspace = Workspace(config_dir, conf["target"])
    installed = workspace.manifest_version()
    if not version_allowed(installed, conf["versions"]):
        return None
    meta = _read_backup_meta(backup_dir)
    existed = meta.existed if meta is not None and meta.target_version == installed else {}

    def read(rel: str) -> str | None:
        if rel not in existed:
            return workspace.read(rel)
        if not existed[rel]:
            return None
        return (backup_dir / BACKUP_FILES / rel).read_bytes().decode(_ENCODING, _ERRORS)

    data = text.encode(_ENCODING, _ERRORS)
    others = [
        _load_diff(path, conf["target"])
        for path in sorted(folder.glob("*.diff"))
        if path.name != PATCH_FILE
    ]
    diff = DiffFile(
        PATCH_FILE, hashlib.sha256(data).hexdigest(), _parse_for_target(text, conf["target"])
    )
    # Loading applies a folder's diffs in filename order.
    return evaluate(sorted([*others, diff], key=lambda d: d.name), read).failure


def delete_set_files(folder: Path, backup_dir: Path) -> None:
    for path in (folder, backup_dir):
        if path.is_symlink():
            path.unlink()
        else:
            shutil.rmtree(path, ignore_errors=True)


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


def parse_version(value: str | None) -> Version | None:
    if value is None:
        return None
    try:
        return Version(value)
    except InvalidVersion:
        return None


def version_allowed(version: str | None, versions: SpecifierSet) -> bool:
    parsed = parse_version(version)
    # A beta of an otherwise-covered release should still be patched.
    return parsed is not None and versions.contains(parsed, prereleases=True)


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
        else:
            # The installed version drives the version gate, backups and revert, so a
            # diff mustn't move it.
            if _is_manifest(patch.path) and manifest_version_from(
                state[patch.path]
            ) != manifest_version_from(originals[patch.path]):
                failure = Failure(
                    diff_name, patch.path, None, None, "diffs must not change the version"
                )
                return Evaluation("failed", originals=dict(originals), failure=failure)

    evaluation = Evaluation("pending", originals=dict(originals), results=state)
    if not evaluation.changed:
        evaluation.state = "applied"
    return evaluation


def _is_manifest(path: str) -> bool:
    parts = path.split("/")
    return len(parts) == 3 and parts[2] == "manifest.json"


def apply(
    workspace: Workspace, diffs: Iterable[DiffFile], backup_dir: Path, version: str | None
) -> Evaluation:
    """Evaluate against disk and, if pending, write every changed file or none of them.

    Originals go to `backup_dir` first, tagged with the target's `version`. A backup taken
    on a different version is replaced only once the new write has succeeded.
    """
    evaluation = evaluate(diffs, workspace.read)
    if evaluation.state != "pending":
        return evaluation

    changed = evaluation.changed
    meta = _read_backup_meta(backup_dir)

    if meta is not None and meta.target_version == version:
        # Same install: keep the oldest original of each file, add any new ones.
        staging = None
        _write_backup(
            backup_dir,
            workspace.target,
            version,
            {p: evaluation.originals[p] for p in changed if p not in meta.existed},
            existing=meta.existed,
        )
    else:
        # Set names can't start with a dot, so this can't be another set's backup folder.
        staging = backup_dir.with_name(f".staging-{backup_dir.name}")
        shutil.rmtree(staging, ignore_errors=True)
        _write_backup(
            staging, workspace.target, version, {p: evaluation.originals[p] for p in changed}
        )

    try:
        _write_all(workspace, changed, evaluation.originals)
    except BaseException:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        raise

    if staging is not None:
        shutil.rmtree(backup_dir, ignore_errors=True)
        staging.rename(backup_dir)
    return evaluation


def revert(workspace: Workspace, backup_dir: Path) -> tuple[list[str], str | None]:
    """Restore stored originals. Refuses if the target was updated since the backup.

    Returns the restored paths and the target version they were restored on.
    """
    meta = _read_backup_meta(backup_dir)
    if meta is None:
        raise PatchSetError("no backup to restore")
    version = workspace.manifest_version()
    if meta.target_version != version:
        raise PatchSetError(
            f"backup was taken on version {meta.target_version}, "
            f"but {version} is installed now; refusing to restore"
        )

    restore: dict[str, str | None] = {}
    for rel, existed in meta.existed.items():
        if existed:
            data = (backup_dir / BACKUP_FILES / rel).read_bytes()
            restore[rel] = data.decode(_ENCODING, _ERRORS)
        else:
            restore[rel] = None

    _write_all(workspace, restore, {rel: workspace.read(rel) for rel in restore})
    shutil.rmtree(backup_dir)
    return sorted(restore), version


def _write_all(
    workspace: Workspace, new: dict[str, str | None], old: dict[str, str | None]
) -> None:
    """Write every file in `new`; if any write fails, put the ones already written back."""
    written: list[str] = []
    try:
        for rel, content in new.items():
            workspace.write(rel, content)
            written.append(rel)
    except BaseException:
        for rel in written:
            workspace.write(rel, old[rel])
        raise


@dataclass(frozen=True)
class BackupInfo:
    target: str
    applied_at: int
    files: frozenset[str]
    # False once the target has been updated: the backup no longer matches what's
    # installed, and the patch it guards is no longer on disk either.
    restorable: bool


def backup_info(config_dir: Path, backup_dir: Path) -> BackupInfo | None:
    meta = _read_backup_meta(backup_dir)
    if meta is None or meta.target is None or not _DOMAIN.match(target := meta.target):
        return None
    try:
        installed = Workspace(config_dir, target).manifest_version()
    except PathRefused, OSError:
        installed = None
    return BackupInfo(
        target=target,
        applied_at=meta.applied_at,
        files=frozenset(meta.existed),
        restorable=installed is not None and installed == meta.target_version,
    )


@dataclass(frozen=True)
class _BackupMeta:
    target: str | None
    target_version: str | None
    applied_at: int
    # path -> whether the file existed before the set was applied
    existed: dict[str, bool]


def _read_backup_meta(backup_dir: Path) -> _BackupMeta | None:
    """Parse meta.json, or None if it's missing or not in the expected shape."""
    try:
        raw = json.loads((backup_dir / BACKUP_META).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(raw, dict) or not isinstance(files := raw.get("files"), dict):
        return None
    existed: dict[str, bool] = {}
    for rel, info in files.items():
        if not isinstance(info, dict) or not isinstance(flag := info.get("existed"), bool):
            return None
        existed[str(rel)] = flag
    target = raw.get("target")
    version = raw.get("target_version")
    applied_at = raw.get("applied_at")
    return _BackupMeta(
        target=target if isinstance(target, str) else None,
        target_version=version if isinstance(version, str) else None,
        applied_at=applied_at if isinstance(applied_at, int) else 0,
        existed=existed,
    )


def _write_backup(
    backup_dir: Path,
    target: str,
    version: str | None,
    originals: dict[str, str | None],
    existing: dict[str, bool] | None = None,
) -> None:
    existed = dict(existing or {})
    for rel, content in originals.items():
        # The relative path was already checked to be under custom_components/<target>/.
        if content is not None:
            _atomic_write(backup_dir / BACKUP_FILES / rel, content.encode(_ENCODING, _ERRORS))
        existed[rel] = content is not None
    # applied_at orders sets that patch the same files, so revert can undo the last first.
    meta = {
        "target": target,
        "target_version": version,
        "applied_at": time.time_ns(),
        "files": {rel: {"existed": flag} for rel, flag in existed.items()},
    }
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


def read_tarball(data: bytes | bytearray, wanted: set[str]) -> dict[str, str]:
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
                    if len(files) == len(wanted):
                        break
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
