"""Tests for loading, evaluating, applying and reverting patch sets on disk."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
from pathlib import Path

from packaging.specifiers import SpecifierSet
import pytest

from custom_components.patch_manager import patchset
from custom_components.patch_manager.patchset import (
    PatchSet,
    PatchSetError,
    PathRefused,
    Workspace,
    load_patch_set,
)

from .helpers import (
    CONFIG_FLOW,
    FIXTURES,
    MANIFEST,
    install_localthings,
    release_tarball,
    write_patch_set,
)

PATCHED_MARKER = "class DeviceUnauthorized(UnexpectedResponse):"


def git_diff(before: str, after: str, path: str) -> str:
    body = difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True), f"a/{path}", f"b/{path}"
    )
    return f"diff --git a/{path} b/{path}\n" + "".join(body)


def git_blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    install_localthings(tmp_path)
    return tmp_path


def load(config_dir: Path, name: str = "localthings") -> PatchSet:
    ps = load_patch_set(config_dir / "patches" / name)
    assert ps.error is None, ps.error
    return ps


def apply(config_dir: Path, ps: PatchSet) -> patchset.Evaluation:
    assert ps.config is not None
    workspace = Workspace(config_dir, ps.config.target)
    backup = config_dir / ".storage/patch_manager" / ps.name
    return patchset.apply(workspace, ps.diffs, backup, workspace.manifest_version())


def read(config_dir: Path, rel: str = CONFIG_FLOW) -> str:
    return (config_dir / rel).read_text()


class TestLocalThingsFixture:
    def test_applies_to_v0_41_0_then_reports_applied(self, config_dir: Path) -> None:
        assert git_blob_id((config_dir / CONFIG_FLOW).read_bytes()).startswith("213e105")
        write_patch_set(config_dir)
        ps = load(config_dir)
        workspace = Workspace(config_dir, "localthings")
        assert patchset.evaluate(ps.diffs, workspace.read).state == "pending"

        result = apply(config_dir, ps)
        assert result.state == "pending"  # it was pending, and has now been written
        # Byte for byte what git produced: the diff's `index 213e105..12da11e` post-image.
        assert git_blob_id((config_dir / CONFIG_FLOW).read_bytes()).startswith("12da11e")

        before = os.stat(config_dir / CONFIG_FLOW).st_mtime_ns
        second = apply(config_dir, ps)
        assert second.state == "applied"
        assert os.stat(config_dir / CONFIG_FLOW).st_mtime_ns == before

    def test_conflicting_release_fails_cleanly(self, tmp_path: Path) -> None:
        install_localthings(tmp_path, "v0.40.0")
        write_patch_set(tmp_path, yaml_text='target: localthings\nversions: ">=0.40"\n')
        original = read(tmp_path)

        result = apply(tmp_path, load(tmp_path))

        assert result.state == "failed"
        assert result.failure is not None
        assert result.failure.file == CONFIG_FLOW
        assert result.failure.diff == "0001-owner-uuid.diff"
        assert result.failure.hunk == 1
        assert result.failure.header is not None
        assert result.failure.header.startswith("@@ -267,6 +267,15 @@")
        assert read(tmp_path) == original
        assert not (tmp_path / ".storage").exists()


class TestLoading:
    def test_loads_config_and_diffs_in_filename_order(self, config_dir: Path) -> None:
        write_patch_set(
            config_dir,
            yaml_text=(
                "target: localthings\nversions: '>=0.41'\nauto_restart: true\n"
                "update_entity: update.localthings_update\nrepository: mbillow/localthings\n"
            ),
            diffs={
                "0002-b.diff": git_diff("a\n", "b\n", "custom_components/localthings/x"),
                "0001-a.diff": git_diff("a\n", "b\n", "custom_components/localthings/y"),
                "notes.txt": "ignored",
            },
        )
        ps = load(config_dir)
        assert ps.config is not None
        assert ps.config.auto_restart is True
        assert ps.config.update_entity == "update.localthings_update"
        assert [d.name for d in ps.diffs] == ["0001-a.diff", "0002-b.diff"]

    def test_discovers_only_folders_with_patch_yaml(self, config_dir: Path) -> None:
        write_patch_set(config_dir, "one")
        (config_dir / "patches" / "not-a-set").mkdir()
        (config_dir / "patches" / "stray.diff").write_text("")
        assert [ps.name for ps in patchset.load_patch_sets(config_dir / "patches")] == ["one"]
        assert patchset.load_patch_sets(config_dir / "missing") == []

    @pytest.mark.parametrize(
        ("yaml_text", "message"),
        [
            ("target: localthings\n", "versions"),
            ("versions: '>=1'\n", "target"),
            ("target: localthings\nversions: 'not a spec'\n", "invalid version specifier"),
            ("target: ../etc\nversions: '>=1'\n", "target"),
            ("target: localthings\nversions: '>=1'\nunknown: 1\n", "unknown"),
            ("target: [unclosed\n", "patch.yaml"),
        ],
    )
    def test_invalid_patch_yaml(self, config_dir: Path, yaml_text: str, message: str) -> None:
        write_patch_set(config_dir, yaml_text=yaml_text)
        ps = load_patch_set(config_dir / "patches" / "localthings")
        assert ps.error is not None
        assert message in ps.error

    def test_no_diffs(self, config_dir: Path) -> None:
        write_patch_set(config_dir, diffs={})
        assert load_patch_set(config_dir / "patches/localthings").error == "no *.diff files"

    def test_unparseable_diff_names_the_file(self, config_dir: Path) -> None:
        write_patch_set(config_dir, diffs={"0001-bad.diff": "nothing here"})
        error = load_patch_set(config_dir / "patches/localthings").error
        assert error is not None
        assert error.startswith("0001-bad.diff:")

    @pytest.mark.parametrize(
        "path",
        [
            "custom_components/other/x.py",
            "custom_components/localthings/../other/x.py",
            "custom_components/localthings",
            "configuration.yaml",
            "custom_components/localthings/./x.py",
        ],
    )
    def test_diffs_outside_the_target_are_refused(self, config_dir: Path, path: str) -> None:
        write_patch_set(config_dir, diffs={"0001.diff": git_diff("a\n", "b\n", path)})
        error = load_patch_set(config_dir / "patches/localthings").error
        assert error is not None
        assert "refusing path" in error

    def test_invalid_set_name(self, config_dir: Path) -> None:
        write_patch_set(config_dir, ".hidden")
        assert "invalid patch set name" in (
            load_patch_set(config_dir / "patches/.hidden").error or ""
        )


class TestContainment:
    def test_symlink_inside_target_pointing_out(self, config_dir: Path, tmp_path: Path) -> None:
        outside = tmp_path / "outside.py"
        outside.write_text("a\n")
        (config_dir / "custom_components/localthings/link.py").symlink_to(outside)
        workspace = Workspace(config_dir, "localthings")
        with pytest.raises(PathRefused, match="symlink"):
            workspace.read("custom_components/localthings/link.py")
        with pytest.raises(PathRefused):
            workspace.write("custom_components/localthings/link.py", "b\n")
        assert outside.read_text() == "a\n"

    def test_symlinked_directory_inside_target(self, config_dir: Path, tmp_path: Path) -> None:
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        (config_dir / "custom_components/localthings/sub").symlink_to(outside)
        with pytest.raises(PathRefused):
            Workspace(config_dir, "localthings").write("custom_components/localthings/sub/x", "")
        assert not (outside / "x").exists()

    def test_symlinked_target_folder(self, tmp_path: Path) -> None:
        real = tmp_path / "real"
        install_localthings(real)
        (tmp_path / "config/custom_components").mkdir(parents=True)
        (tmp_path / "config/custom_components/localthings").symlink_to(
            real / "custom_components/localthings"
        )
        with pytest.raises(PathRefused, match="symlinked folder"):
            Workspace(tmp_path / "config", "localthings").read(CONFIG_FLOW)

    def test_lexical_escape(self, config_dir: Path) -> None:
        workspace = Workspace(config_dir, "localthings")
        for rel in ("custom_components/localthings/../../secrets.yaml", "/etc/passwd"):
            with pytest.raises(PathRefused):
                workspace.write(rel, "x")

    def test_apply_refuses_symlink_added_after_loading(
        self, config_dir: Path, tmp_path: Path
    ) -> None:
        write_patch_set(config_dir)
        ps = load(config_dir)
        outside = tmp_path / "outside.py"
        outside.write_text((FIXTURES / "v0.41.0/config_flow.py").read_text())
        (config_dir / CONFIG_FLOW).unlink()
        (config_dir / CONFIG_FLOW).symlink_to(outside)
        with pytest.raises(PathRefused):
            apply(config_dir, ps)
        assert PATCHED_MARKER not in outside.read_text()


class TestAllOrNothing:
    def two_file_set(self, config_dir: Path, second_before: str = "x\n") -> PatchSet:
        target = config_dir / "custom_components/localthings"
        (target / "a.py").write_text("one\n")
        (target / "b.py").write_text("x\n" if second_before == "x\n" else second_before)
        write_patch_set(
            config_dir,
            diffs={
                "0001.diff": git_diff("one\n", "ONE\n", "custom_components/localthings/a.py"),
                "0002.diff": git_diff("x\n", "X\n", "custom_components/localthings/b.py"),
            },
        )
        return load(config_dir)

    def test_failure_in_a_later_diff_writes_nothing(self, config_dir: Path) -> None:
        ps = self.two_file_set(config_dir, second_before="drifted\n")
        result = apply(config_dir, ps)
        assert result.state == "failed"
        assert result.failure is not None
        assert result.failure.diff == "0002.diff"
        assert read(config_dir, "custom_components/localthings/a.py") == "one\n"
        assert not (config_dir / ".storage").exists()

    def test_write_error_rolls_back_earlier_files(
        self, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ps = self.two_file_set(config_dir)
        real_write = Workspace.write

        def failing_write(self: Workspace, rel: str, content: str | None) -> None:
            if rel.endswith("b.py") and content == "X\n":
                raise OSError("disk full")
            real_write(self, rel, content)

        monkeypatch.setattr(Workspace, "write", failing_write)
        with pytest.raises(OSError, match="disk full"):
            apply(config_dir, ps)
        assert read(config_dir, "custom_components/localthings/a.py") == "one\n"
        assert read(config_dir, "custom_components/localthings/b.py") == "x\n"
        # Neither the new backup nor its staging folder is left behind.
        assert not any((config_dir / ".storage/patch_manager").glob("*"))

    def test_preserves_file_mode(self, config_dir: Path) -> None:
        ps = self.two_file_set(config_dir)
        (config_dir / "custom_components/localthings/a.py").chmod(0o600)
        apply(config_dir, ps)
        mode = (config_dir / "custom_components/localthings/a.py").stat().st_mode & 0o777
        assert mode == 0o600


class TestSequencedDiffs:
    def test_later_diff_builds_on_earlier_one(self, config_dir: Path) -> None:
        target = config_dir / "custom_components/localthings/x.py"
        target.write_text("a\nb\nc\n")
        path = "custom_components/localthings/x.py"
        write_patch_set(
            config_dir,
            diffs={
                "0001.diff": git_diff("a\nb\nc\n", "a\nB\nc\n", path),
                "0002.diff": git_diff("a\nB\nc\n", "a\nB2\nc\n", path),
            },
        )
        ps = load(config_dir)
        assert apply(config_dir, ps).state == "pending"
        assert target.read_text() == "a\nB2\nc\n"
        assert apply(config_dir, ps).state == "applied"

    def test_new_diff_added_after_earlier_ones_were_applied(self, config_dir: Path) -> None:
        write_patch_set(config_dir)
        apply(config_dir, load(config_dir))
        extra = config_dir / "custom_components/localthings/extra.py"
        extra.write_text("x = 1\n")
        write_patch_set(
            config_dir,
            diffs={
                "0002-extra.diff": git_diff(
                    "x = 1\n", "x = 2\n", "custom_components/localthings/extra.py"
                )
            },
        )
        ps = load(config_dir)
        workspace = Workspace(config_dir, "localthings")
        evaluation = patchset.evaluate(ps.diffs, workspace.read)
        assert evaluation.state == "pending"
        assert list(evaluation.changed) == ["custom_components/localthings/extra.py"]
        apply(config_dir, ps)
        assert extra.read_text() == "x = 2\n"
        assert PATCHED_MARKER in read(config_dir)

    def test_new_file(self, config_dir: Path) -> None:
        path = "custom_components/localthings/added/helper.py"
        diff = f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+VALUE = 1\n"
        write_patch_set(config_dir, diffs={"0001.diff": diff})
        ps = load(config_dir)
        assert apply(config_dir, ps).state == "pending"
        assert read(config_dir, path) == "VALUE = 1\n"
        assert apply(config_dir, ps).state == "applied"
        patchset.revert(
            Workspace(config_dir, "localthings"), config_dir / ".storage/patch_manager/localthings"
        )
        assert not (config_dir / path).exists()


def test_diff_must_not_change_the_manifest_version(config_dir: Path) -> None:
    manifest = read(config_dir, MANIFEST) + "\n"
    (config_dir / MANIFEST).write_text(manifest)
    bumped = manifest.replace('"0.41.0"', '"0.41.0+local"')
    write_patch_set(config_dir, diffs={"0001.diff": git_diff(manifest, bumped, MANIFEST)})
    result = apply(config_dir, load(config_dir))
    assert result.state == "failed"
    assert result.failure is not None
    assert result.failure.reason == "diffs must not change the version"
    assert read(config_dir, MANIFEST) == manifest


class TestBackupsAndRevert:
    backup = Path(".storage/patch_manager/localthings")

    def test_backup_then_revert(self, config_dir: Path) -> None:
        original = read(config_dir)
        write_patch_set(config_dir)
        apply(config_dir, load(config_dir))

        meta = json.loads((config_dir / self.backup / "meta.json").read_text())
        assert meta["target"] == "localthings"
        assert meta["target_version"] == "0.41.0"
        assert meta["files"] == {CONFIG_FLOW: {"existed": True}}
        assert (config_dir / self.backup / "files" / CONFIG_FLOW).read_text() == original

        files, version = patchset.revert(
            Workspace(config_dir, "localthings"), config_dir / self.backup
        )
        assert files == [CONFIG_FLOW]
        assert version == "0.41.0"
        assert read(config_dir) == original
        assert not (config_dir / self.backup).exists()

    def test_revert_without_backup(self, config_dir: Path) -> None:
        with pytest.raises(PatchSetError, match="no backup"):
            patchset.revert(Workspace(config_dir, "localthings"), config_dir / self.backup)

    def test_revert_refused_after_target_update(self, config_dir: Path) -> None:
        write_patch_set(config_dir)
        apply(config_dir, load(config_dir))
        install_localthings(config_dir, version="0.42.0")
        with pytest.raises(PatchSetError, match="refusing to restore"):
            patchset.revert(Workspace(config_dir, "localthings"), config_dir / self.backup)

    def test_backup_replaced_only_by_successful_apply_on_new_version(
        self, config_dir: Path
    ) -> None:
        write_patch_set(config_dir)
        ps = load(config_dir)
        apply(config_dir, ps)

        # The update overwrites the file with a version the patch doesn't fit: the old
        # backup must survive the failed attempt.
        install_localthings(config_dir, "v0.40.0", version="0.42.0")
        assert apply(config_dir, ps).state == "failed"
        meta = json.loads((config_dir / self.backup / "meta.json").read_text())
        assert meta["target_version"] == "0.41.0"

        install_localthings(config_dir, version="0.42.0")
        assert apply(config_dir, ps).state == "pending"
        meta = json.loads((config_dir / self.backup / "meta.json").read_text())
        assert meta["target_version"] == "0.42.0"
        assert not (config_dir / ".storage/patch_manager/.staging-localthings").exists()

    def test_same_version_keeps_oldest_original(self, config_dir: Path) -> None:
        original = read(config_dir)
        write_patch_set(config_dir)
        apply(config_dir, load(config_dir))
        extra = config_dir / "custom_components/localthings/extra.py"
        extra.write_text("x = 1\n")
        write_patch_set(
            config_dir,
            diffs={
                "0002.diff": git_diff(
                    "x = 1\n", "x = 2\n", "custom_components/localthings/extra.py"
                )
            },
        )
        apply(config_dir, load(config_dir))

        patchset.revert(Workspace(config_dir, "localthings"), config_dir / self.backup)
        assert read(config_dir) == original
        assert extra.read_text() == "x = 1\n"


class TestPreflight:
    def test_will_apply(self) -> None:
        ps = load_patch_set(self.folder())
        files = patchset.read_tarball(
            release_tarball("v0.41.0", "0.42.0"), patchset.preflight_paths(ps)
        )
        assert set(files) == {CONFIG_FLOW, MANIFEST}
        result = patchset.preflight(ps, files)
        assert result.state == "pending"
        assert result.version == "0.42.0"

    def test_will_break(self) -> None:
        ps = load_patch_set(self.folder())
        files = patchset.read_tarball(
            release_tarball("v0.40.0", "0.42.0"), patchset.preflight_paths(ps)
        )
        result = patchset.preflight(ps, files)
        assert result.state == "failed"
        assert result.failure is not None
        assert result.failure.hunk == 1

    def test_outside_version_range(self) -> None:
        ps = load_patch_set(self.folder())
        files = patchset.read_tarball(
            release_tarball("v0.41.0", "0.43.0"), patchset.preflight_paths(ps)
        )
        result = patchset.preflight(ps, files)
        assert result.state == "failed"
        assert result.message == "localthings 0.43.0 is outside <0.43,>=0.41"

    def test_release_without_manifest(self) -> None:
        ps = load_patch_set(self.folder())
        with pytest.raises(PatchSetError, match="manifest"):
            patchset.preflight(ps, {})

    def test_garbage_archive(self) -> None:
        with pytest.raises(PatchSetError, match="unreadable"):
            patchset.read_tarball(b"not a tarball", set())

    _tmp: Path | None = None

    @pytest.fixture(autouse=True)
    def _folder(self, tmp_path: Path) -> None:
        write_patch_set(tmp_path)
        self._tmp = tmp_path

    def folder(self) -> Path:
        assert self._tmp is not None
        return self._tmp / "patches" / "localthings"


@pytest.mark.parametrize(
    ("version", "allowed"),
    [("0.41.0", True), ("0.42.9", True), ("0.42.0b1", True), ("0.43.0", False), ("junk", False)],
)
def test_version_gate(version: str, allowed: bool) -> None:
    assert patchset.version_allowed(version, SpecifierSet(">=0.41,<0.43")) is allowed
