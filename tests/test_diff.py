"""Unit tests for the unified diff parser and hunk applier."""

import difflib
import random

import pytest

from custom_components.patch_manager.diff import (
    DiffParseError,
    HunkMismatch,
    apply_file_patch,
    parse_diff,
    split_lines,
)


def make_diff(before: str, after: str, path: str = "custom_components/x/f.py", n: int = 3) -> str:
    """A git-style diff between two texts, produced independently of the code under test."""
    lines = difflib.unified_diff(
        split_lines(before), split_lines(after), f"a/{path}", f"b/{path}", n=n
    )
    out = []
    for line in lines:
        out.append(line)
        if not line.endswith("\n"):
            out.append("\n\\ No newline at end of file\n")
    return f"diff --git a/{path} b/{path}\n" + "".join(out)


def apply(text: str, diff: str) -> str | None:
    (patch,) = parse_diff(diff)
    return apply_file_patch(text, patch)


BASE = "".join(f"line {i}\n" for i in range(1, 41))


def edit(text: str, replacements: dict[int, str]) -> str:
    lines = split_lines(text)
    for index, value in replacements.items():
        lines[index] = value
    return "".join(lines)


class TestParse:
    def test_git_diff_paths_and_hunks(self) -> None:
        diff = make_diff(BASE, edit(BASE, {4: "five\n", 30: "thirty-one\n"}))
        (patch,) = parse_diff(diff)
        assert patch.old_path == patch.new_path == "custom_components/x/f.py"
        assert [(h.old_start, h.old_len, h.new_start, h.new_len) for h in patch.hunks] == [
            (2, 7, 2, 7),
            (28, 7, 28, 7),
        ]

    def test_header_without_counts_means_one_line(self) -> None:
        diff = "--- a/c/x/f\n+++ b/c/x/f\n@@ -1 +1 @@\n-a\n+b\n"
        (patch,) = parse_diff(diff)
        assert patch.hunks[0].old_len == patch.hunks[0].new_len == 1
        assert apply_file_patch("a\n", patch) == "b\n"

    def test_format_patch_preamble_and_signature_ignored(self) -> None:
        body = make_diff(BASE, edit(BASE, {0: "first\n"}))
        diff = (
            "From 1234 Mon Sep 17 00:00:00 2001\nSubject: [PATCH] tweak\n\n---\n"
            " f.py | 2 +-\n\n" + body + "-- \n2.43.0\n"
        )
        assert apply(BASE, diff) == edit(BASE, {0: "first\n"})

    def test_body_lines_that_look_like_headers(self) -> None:
        before = "a\n-- x\n++ y\nb\n"
        after = "a\n--- x\n+++ y\nb\n"
        assert apply(before, make_diff(before, after)) == after

    def test_blank_context_line_without_leading_space(self) -> None:
        diff = "--- a/c/x/f\n+++ b/c/x/f\n@@ -1,3 +1,3 @@\n a\n\n-b\n+B\n"
        assert apply("a\n\nb\n", diff) == "a\n\nB\n"

    def test_trailing_blank_context_trimmed_by_a_form(self) -> None:
        before = "x\ny\nz\nb\n\n\n"
        after = "x\ny\nz\nB\n\n\n"
        trimmed = make_diff(before, after).rstrip()
        assert apply(before, trimmed) == after
        # The missing lines are taken as blank, so other content doesn't match.
        with pytest.raises(HunkMismatch):
            apply("x\ny\nz\nb\nc\nd\n", trimmed)
        # At the start of a file there's no leading context to compare against.
        at_start = make_diff("a\n\n\n\nb\n", "A\n\n\n\nb\n").rstrip()
        assert apply("a\n\n\n\nb\n", at_start) == "A\n\n\n\nb\n"

    def test_timestamps_after_tab_are_dropped(self) -> None:
        diff = "--- a/c/x/f\t2024-01-01 00:00:00\n+++ b/c/x/f\t2024-01-02\n@@ -1 +1 @@\n-a\n+b\n"
        (patch,) = parse_diff(diff)
        assert patch.path == "c/x/f"

    def test_multiple_files(self) -> None:
        diff = make_diff("a\n", "b\n", "custom_components/x/one.py") + make_diff(
            "c\n", "d\n", "custom_components/x/two.py"
        )
        assert [p.path for p in parse_diff(diff)] == [
            "custom_components/x/one.py",
            "custom_components/x/two.py",
        ]

    @pytest.mark.parametrize(
        ("diff", "message"),
        [
            ("", "no file changes"),
            ("just some text\n", "no file changes"),
            ("--- a/c/x/f\n+++ b/c/x/f\n@@ -1,3 +1,3 @@\n a\n-b\n", "truncated"),
            # Cut off before the change: padding with blank context would make a no-op.
            ("--- a/c/x/f\n+++ b/c/x/f\n@@ -1,3 +1,3 @@\n a\n\n", "truncated"),
            # Cut off after more trailing context than the leading context allows.
            ("--- a/c/x/f\n+++ b/c/x/f\n@@ -2,4 +2,4 @@\n a\n-b\n+B\n c\n", "truncated"),
            ("--- a/c/x/f\n+++ b/c/x/f\n@@ -1,1 +1,2 @@\n a\n b\n", "don't match"),
            ("--- a/c/x/f\n+++ b/c/x/f\n@@ -1 +1 @@\n*a\n", "unexpected line"),
            ("--- a/c/x/f\n+++ b/c/x/f\n@@ bogus @@\n", "malformed"),
            ("--- a/c/x/f\n+++ b/c/x/f\n", "no hunks"),
            ('--- "a/c/x/f"\n+++ "b/c/x/f"\n@@ -1 +1 @@\n-a\n+b\n', "quoted"),
            ("--- f\n+++ f\n@@ -1 +1 @@\n-a\n+b\n", "cannot strip"),
            ("--- /dev/null\n+++ /dev/null\n@@ -0,0 +1 @@\n+a\n", "both sides"),
            ("--- a/c/x/f\n+++ b/c/x/f\n@@ -1 +1 @@\n\\ No newline\n-a\n+b\n", "misplaced"),
        ],
    )
    def test_malformed(self, diff: str, message: str) -> None:
        with pytest.raises(DiffParseError, match=message):
            parse_diff(diff)

    @pytest.mark.parametrize(
        "extended",
        [
            "similarity index 90%\nrename from c/x/a\nrename to c/x/b\n",
            "old mode 100644\nnew mode 100755\n",
            "index 1234567..89abcde\nBinary files a/c/x/f and b/c/x/f differ\n",
            "new file mode 100644\nindex 0000000..e69de29\n",
        ],
    )
    def test_refuses_changes_it_cannot_make(self, extended: str) -> None:
        diff = "diff --git a/c/x/f b/c/x/f\n" + extended
        with pytest.raises(DiffParseError):
            parse_diff(diff)
        # Also when a normal section follows, so it can't be skipped silently.
        with pytest.raises(DiffParseError):
            parse_diff(diff + make_diff("a\n", "b\n"))


class TestApply:
    def test_exact_position(self) -> None:
        after = edit(BASE, {4: "five\n", 30: "thirty-one\n"})
        assert apply(BASE, make_diff(BASE, after)) == after

    def test_offset_when_lines_were_added_above(self) -> None:
        after = edit(BASE, {20: "twenty-one\n", 35: "thirty-six\n"})
        diff = make_diff(BASE, after)
        shifted = "header 1\nheader 2\nheader 3\n" + BASE
        assert apply(shifted, diff) == "header 1\nheader 2\nheader 3\n" + after

    def test_offset_when_lines_were_removed_above(self) -> None:
        after = edit(BASE, {30: "thirty-one\n"})
        diff = make_diff(BASE, after)
        trimmed = "".join(split_lines(BASE)[10:])
        assert apply(trimmed, diff) == "".join(split_lines(after)[10:])

    def test_offset_carries_to_later_hunks(self) -> None:
        # The second hunk's context also appears near its nominal position in the shifted
        # file; only the carried offset finds the right copy first.
        base = "".join(f"l{i}\n" for i in range(60))
        after = edit(base, {10: "X\n", 40: "Y\n"})
        diff = make_diff(base, after, n=1)
        shifted_lines = ["pad\n"] * 15 + split_lines(base)
        shifted_lines[40:43] = ["l39\n", "l40\n", "l41\n"]  # decoy at the unshifted spot
        shifted = "".join(shifted_lines)
        result = split_lines(apply(shifted, diff) or "")
        assert result[25] == "X\n"
        assert result[55] == "Y\n"
        assert result[41] == "l40\n"  # decoy untouched

    def test_nearest_match_wins(self) -> None:
        block = "def f():\n    return 1\n\n"
        text = block * 5
        after_lines = split_lines(text)
        after_lines[10] = "    return 2\n"
        diff = make_diff(text, "".join(after_lines), n=1)
        result = split_lines(apply("# top\n" + text, diff) or "")
        changed = [i for i, line in enumerate(result) if line == "    return 2\n"]
        assert changed == [11]

    def test_no_fuzz_whitespace_difference(self) -> None:
        diff = make_diff(BASE, edit(BASE, {10: "eleven\n"}))
        drifted = edit(BASE, {9: "line 10 \n"})
        with pytest.raises(HunkMismatch) as err:
            apply(drifted, diff)
        assert err.value.hunk_index == 0
        assert err.value.hunk is not None
        assert err.value.hunk.header.startswith("@@ -8,7 +8,7 @@")

    def test_reports_the_failing_hunk(self) -> None:
        diff = make_diff(BASE, edit(BASE, {4: "five\n", 30: "thirty-one\n"}))
        drifted = edit(BASE, {31: "changed upstream\n"})
        with pytest.raises(HunkMismatch) as err:
            apply(drifted, diff)
        assert err.value.hunk_index == 1
        assert "hunk #2" in str(err.value)

    def test_hunks_cannot_match_before_the_previous_hunk(self) -> None:
        text = "a\nb\nc\nd\ne\nf\ng\n"
        diff = (
            "--- a/c/x/f\n+++ b/c/x/f\n@@ -5,2 +5,2 @@\n e\n-f\n+F\n@@ -1,2 +1,2 @@\n a\n-b\n+B\n"
        )
        with pytest.raises(HunkMismatch) as err:
            apply(text, diff)
        assert err.value.hunk_index == 1

    def test_already_applied_does_not_apply_forward(self) -> None:
        after = edit(BASE, {4: "five\n"}) + "extra\n"
        diff = make_diff(BASE, after)
        with pytest.raises(HunkMismatch):
            apply(after, diff)

    def test_reverse_restores_original(self) -> None:
        after = edit(BASE, {2: "x\n", 20: "y\n"}) + "tail\n"
        (patch,) = parse_diff(make_diff(BASE, after))
        assert apply_file_patch(after, patch.reversed()) == BASE
        with pytest.raises(HunkMismatch):
            apply_file_patch(BASE, patch.reversed())

    @pytest.mark.parametrize(
        ("before", "after"),
        [
            ("a\nb", "a\nb\n"),  # add the missing final newline
            ("a\nb\n", "a\nb"),  # remove it
            ("a\nb", "a\nc"),  # edit a final line that has none
        ],
    )
    def test_no_newline_at_end_of_file(self, before: str, after: str) -> None:
        diff = make_diff(before, after)
        assert "\\ No newline at end of file" in diff
        assert apply(before, diff) == after
        (patch,) = parse_diff(diff)
        assert apply_file_patch(after, patch.reversed()) == before

    def test_missing_final_newline_is_not_ignored(self) -> None:
        diff = make_diff("a\nb\n", "a\nc\n")
        with pytest.raises(HunkMismatch):
            apply("a\nb", diff)

    def test_crlf_and_form_feed_preserved(self) -> None:
        before = "a\r\n\x0cpage\r\nb\r\n"
        after = "a\r\n\x0cpage\r\nB\r\n"
        assert apply(before, make_diff(before, after)) == after
        with pytest.raises(HunkMismatch):
            apply(before.replace("\r\n", "\n"), make_diff(before, after))

    def test_zero_context_insertion(self) -> None:
        diff = "--- a/c/x/f\n+++ b/c/x/f\n@@ -2,0 +3,1 @@\n+new\n"
        assert apply("a\nb\nc\n", diff) == "a\nb\nnew\nc\n"

    def test_create_and_delete_files(self) -> None:
        create = "--- /dev/null\n+++ b/c/x/new.py\n@@ -0,0 +1,2 @@\n+one\n+two\n"
        (patch,) = parse_diff(create)
        assert apply_file_patch(None, patch) == "one\ntwo\n"
        with pytest.raises(HunkMismatch, match="already exists"):
            apply_file_patch("one\ntwo\n", patch)
        assert apply_file_patch("one\ntwo\n", patch.reversed()) is None

        delete = "--- a/c/x/old.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-one\n-two\n"
        (patch,) = parse_diff(delete)
        assert apply_file_patch("one\ntwo\n", patch) is None
        with pytest.raises(HunkMismatch, match="not found"):
            apply_file_patch(None, patch)

    def test_patching_a_missing_file(self) -> None:
        with pytest.raises(HunkMismatch, match="file not found"):
            apply(None, make_diff("a\n", "b\n"))  # type: ignore[arg-type]

    @staticmethod
    def _random_edit(rng: random.Random, before: list[str]) -> list[str]:
        after = list(before)
        for _ in range(rng.randint(1, 6)):
            op = rng.choice(("insert", "delete", "replace"))
            index = rng.randint(0, len(after))
            if op == "insert":
                after.insert(index, f"new {rng.random()}\n")
            elif index < len(after):
                if op == "delete":
                    del after[index]
                else:
                    after[index] = f"changed {rng.random()}\n"
        return after

    def test_random_edits_round_trip(self) -> None:
        # Repetitive content, applied in place, including zero-context diffs.
        rng = random.Random(1234)
        words = ["alpha\n", "beta\n", "gamma\n", "pass\n", "\n", "return x\n"]
        for _ in range(300):
            before = [rng.choice(words) for _ in range(rng.randint(0, 60))]
            b, a = "".join(before), "".join(self._random_edit(rng, before))
            if a == b:
                continue
            (patch,) = parse_diff(make_diff(b, a, n=rng.randint(0, 3)))
            assert apply_file_patch(b, patch) == a
            assert apply_file_patch(a, patch.reversed()) == b

    def test_random_edits_with_offset(self) -> None:
        # Distinct lines, so a shifted file has exactly one right place for each hunk.
        rng = random.Random(5678)
        for _ in range(300):
            before = [f"line {i}\n" for i in range(rng.randint(1, 80))]
            b, a = "".join(before), "".join(self._random_edit(rng, before))
            # An empty side leaves the reverse hunk with no context to anchor an offset.
            if a == b or not a:
                continue
            (patch,) = parse_diff(make_diff(b, a, n=rng.randint(1, 3)))
            prefix = "".join(f"pre {i}\n" for i in range(rng.randint(1, 8)))
            assert apply_file_patch(prefix + b, patch) == prefix + a
            assert apply_file_patch(prefix + a, patch.reversed()) == prefix + b
