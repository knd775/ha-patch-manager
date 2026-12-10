"""Unified diff parsing and hunk application in pure Python.

Nothing here imports Home Assistant, so it can be tested and reasoned about on its own.

Lines are kept with their terminator ("\\n" or nothing for a final line with no newline), so
comparisons are exact, including the end-of-file newline. Context must match byte for byte;
hunks may move (offset) but are never fuzzed.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
import re

_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_DEV_NULL = "/dev/null"

# Extended git headers that describe changes this applier can't make. Refusing them is
# louder and safer than silently applying only the textual part.
_UNSUPPORTED_HEADERS = (
    "rename from",
    "rename to",
    "copy from",
    "copy to",
    "old mode",
    "new mode",
    "GIT binary patch",
    "Binary files",
)


class DiffError(Exception):
    """Base class for diff problems."""


class DiffParseError(DiffError):
    """The diff text is malformed or uses a feature that isn't supported."""


class HunkMismatch(DiffError):
    """A hunk's context or removed lines weren't found in the file."""

    def __init__(self, path: str, hunk_index: int, hunk: Hunk | None, reason: str) -> None:
        self.path = path
        self.hunk_index = hunk_index
        self.hunk = hunk
        self.reason = reason
        where = f"hunk #{hunk_index + 1} ({hunk.header})" if hunk else "file"
        super().__init__(f"{path}: {where}: {reason}")


@dataclass(frozen=True)
class Hunk:
    """One `@@` block. `lines` holds (tag, text) pairs where tag is ' ', '-' or '+'."""

    old_start: int
    old_len: int
    new_start: int
    new_len: int
    header: str
    lines: tuple[tuple[str, str], ...]

    @property
    def old_lines(self) -> list[str]:
        return [text for tag, text in self.lines if tag != "+"]

    @property
    def new_lines(self) -> list[str]:
        return [text for tag, text in self.lines if tag != "-"]

    def reversed(self) -> Hunk:
        swap = {"+": "-", "-": "+", " ": " "}
        return Hunk(
            old_start=self.new_start,
            old_len=self.new_len,
            new_start=self.old_start,
            new_len=self.old_len,
            header=self.header,
            lines=tuple((swap[tag], text) for tag, text in self.lines),
        )


@dataclass(frozen=True)
class FilePatch:
    """All hunks for one file. A path of None stands for /dev/null (create or delete)."""

    old_path: str | None
    new_path: str | None
    hunks: tuple[Hunk, ...] = field(default_factory=tuple)

    @property
    def path(self) -> str:
        path = self.new_path or self.old_path
        assert path is not None  # the parser rejects /dev/null on both sides
        return path

    def reversed(self) -> FilePatch:
        return FilePatch(
            old_path=self.new_path,
            new_path=self.old_path,
            hunks=tuple(h.reversed() for h in self.hunks),
        )


def split_lines(text: str) -> list[str]:
    """Split on "\\n" only, keeping terminators.

    `str.splitlines` also splits on form feeds and other separators, which would corrupt
    files that contain them.
    """
    if not text:
        return []
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _strip_path(raw: str, strip: int) -> str | None:
    # Timestamps from `diff -u` follow a tab.
    path = raw.split("\t", 1)[0].rstrip("\r")
    if path == _DEV_NULL:
        return None
    if path.startswith('"'):
        raise DiffParseError(f"quoted paths are not supported: {path}")
    parts = path.split("/")
    if len(parts) <= strip:
        raise DiffParseError(f"cannot strip {strip} component(s) from {path!r}")
    return "/".join(parts[strip:])


def parse_diff(text: str, strip: int = 1) -> list[FilePatch]:
    """Parse unified diff text (as produced by `git diff` or `diff -u`).

    `strip` follows `patch -p` semantics. Text outside file sections, such as a
    `git format-patch` commit message, is ignored.
    """
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()

    patches: list[FilePatch] = []
    i = 0
    # Set while inside a `diff --git` section whose ---/+++ header hasn't appeared yet.
    # A section that never gets one (binary, mode-only, empty new file) is refused.
    open_section: str | None = None
    unsupported: str | None = None

    def close_section() -> None:
        if unsupported:
            raise DiffParseError(f"unsupported diff feature: {unsupported}")
        if open_section:
            raise DiffParseError(f"section has no textual changes: {open_section}")

    while i < len(lines):
        line = lines[i]

        if line.startswith("diff --git "):
            close_section()
            open_section = line.rstrip("\r")
            i += 1
            continue
        if open_section and any(line.startswith(h) for h in _UNSUPPORTED_HEADERS):
            unsupported = line.rstrip("\r")
            i += 1
            continue

        if line.startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ "):
            if unsupported:
                raise DiffParseError(f"unsupported diff feature: {unsupported}")
            open_section = None
            old_path = _strip_path(line[4:], strip)
            new_path = _strip_path(lines[i + 1][4:], strip)
            if old_path is None and new_path is None:
                raise DiffParseError("both sides of a file header are /dev/null")
            i += 2
            hunks: list[Hunk] = []
            while i < len(lines) and lines[i].startswith("@@"):
                hunk, i = _parse_hunk(lines, i)
                hunks.append(hunk)
            if not hunks:
                raise DiffParseError(f"no hunks for {new_path or old_path}")
            patches.append(FilePatch(old_path, new_path, tuple(hunks)))
            continue

        i += 1

    close_section()
    if not patches:
        raise DiffParseError("no file changes found")
    return patches


def _parse_hunk(lines: list[str], i: int) -> tuple[Hunk, int]:
    header = lines[i].rstrip("\r")
    match = _HUNK_HEADER.match(header)
    if not match:
        raise DiffParseError(f"malformed hunk header: {header}")
    old_start = int(match.group(1))
    old_len = int(match.group(2)) if match.group(2) is not None else 1
    new_start = int(match.group(3))
    new_len = int(match.group(4)) if match.group(4) is not None else 1
    i += 1

    body: list[list[str]] = []
    old_left, new_left = old_len, new_len
    while old_left > 0 or new_left > 0:
        if i < len(lines):
            line = lines[i]
        elif old_left == new_left and _trimmed_context_fits(body, old_left, old_start):
            # Pasting through a form trims trailing whitespace, which removes blank
            # context lines (" ") from the end. If the missing lines weren't blank, the
            # context check when applying refuses it.
            line = ""
        else:
            raise DiffParseError(f"truncated hunk: {header}")
        if line.startswith("\\"):
            _drop_newline(body, header)
            i += 1
            continue
        # Some editors strip the single space from blank context lines.
        tag, text = (" ", "") if line == "" else (line[0], line[1:])
        if tag == " ":
            old_left -= 1
            new_left -= 1
        elif tag == "-":
            old_left -= 1
        elif tag == "+":
            new_left -= 1
        else:
            raise DiffParseError(f"unexpected line in hunk {header}: {line!r}")
        if old_left < 0 or new_left < 0:
            raise DiffParseError(f"hunk line counts don't match its header: {header}")
        body.append([tag, text + "\n"])
        i += 1

    # A "\ No newline at end of file" marker can follow the hunk's last line.
    if i < len(lines) and lines[i].startswith("\\"):
        _drop_newline(body, header)
        i += 1

    hunk = Hunk(
        old_start=old_start,
        old_len=old_len,
        new_start=new_start,
        new_len=new_len,
        header=header,
        lines=tuple((tag, text) for tag, text in body),
    )
    return hunk, i


def _trimmed_context_fits(body: list[list[str]], missing: int, old_start: int) -> bool:
    """Whether `missing` lines at the end of a hunk can be trailing context.

    Trailing context is at most as long as leading context, except in a hunk at the
    start of a file. A cut-off diff usually breaks this, or leaves a hunk with no changes.
    """
    changes = [n for n, (tag, _) in enumerate(body) if tag != " "]
    if not changes:
        return False
    return old_start <= 1 or len(body) - changes[-1] - 1 + missing <= changes[0]


def _drop_newline(body: list[list[str]], header: str) -> None:
    if not body or not body[-1][1].endswith("\n"):
        raise DiffParseError(f"misplaced 'No newline at end of file' marker in {header}")
    body[-1][1] = body[-1][1][:-1]


def apply_hunks(path: str, lines: Sequence[str], hunks: Sequence[Hunk]) -> list[str]:
    """Apply hunks in order with exact matching, searching outward for an offset.

    Each hunk is searched for nearest-first around its expected position (shifted by the
    offset the previous hunk landed at), never before the end of the previous hunk.
    Raises HunkMismatch naming the first hunk that can't be placed.
    """
    out: list[str] = []
    pos = 0
    offset = 0
    for index, hunk in enumerate(hunks):
        old = hunk.old_lines
        # With no old lines, old_start names the line to insert *after*.
        base = hunk.old_start if hunk.old_len == 0 else hunk.old_start - 1
        expected = base + offset
        found = _find(lines, old, expected, pos)
        if found is None:
            raise HunkMismatch(path, index, hunk, "context not found")
        out.extend(lines[pos:found])
        out.extend(hunk.new_lines)
        pos = found + len(old)
        offset = found - base
    out.extend(lines[pos:])
    return out


def _find(lines: Sequence[str], needle: list[str], expected: int, lo: int) -> int | None:
    n = len(needle)
    hi = len(lines) - n
    if n == 0:
        # Without context there is nothing to anchor an offset to.
        return expected if lo <= expected <= len(lines) else None
    if hi < lo:
        return None

    first = needle[0]

    def matches(start: int) -> bool:
        return lines[start] == first and list(lines[start : start + n]) == needle

    expected = min(max(expected, lo), hi)
    if matches(expected):
        return expected
    for delta in range(1, max(expected - lo, hi - expected) + 1):
        before, after = expected - delta, expected + delta
        if before >= lo and matches(before):
            return before
        if after <= hi and matches(after):
            return after
    return None


def apply_file_patch(content: str | None, patch: FilePatch) -> str | None:
    """Apply one file's hunks. `None` means the file doesn't exist (before or after)."""
    path = patch.path
    if patch.old_path is None:
        if content is not None:
            raise HunkMismatch(path, 0, None, "file to be created already exists")
        source: list[str] = []
    else:
        if content is None:
            raise HunkMismatch(path, 0, None, "file not found")
        source = split_lines(content)

    result = apply_hunks(path, source, patch.hunks)

    if patch.new_path is None:
        if result:
            raise HunkMismatch(path, 0, None, "file to be deleted has unexpected content")
        return None
    return "".join(result)
