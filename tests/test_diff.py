# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

# coding=utf-8
from __future__ import annotations

import textwrap
from unittest import mock

import pytest

from mozphab import environment
from mozphab.commits import Commit
from mozphab.conduit import ConduitAPI
from mozphab.diff import Diff
from mozphab.exceptions import Error
from mozphab.git import DiffTreeChange, Git, RawRecord, split_diff_tree

from .conftest import assert_attributes, git_out


@mock.patch("mozphab.git.Git.git_out")
def test_create(m_git_out, git):
    raw = (
        "000000 100644 0000000000000000000000000000000000000000 "
        "78981922613b2afb6025042ff6bd878ac1994e85 A\x00a"
    )
    diff = Diff()
    blobs = {"78981922613b2afb6025042ff6bd878ac1994e85": b"a\n"}

    change = git.parse_diff_change(RawRecord.parse(raw), diff, blobs)
    m_git_out.assert_not_called()
    assert change.file_type is Diff.FileType.TEXT
    assert change.kind is Diff.Kind.ADD
    assert change.cur_mode == "100644"
    assert len(change.hunks) == 1
    assert_attributes(
        change.hunks[0],
        {
            "old_off": 0,
            "old_len": 0,
            "new_off": 1,
            "new_len": 1,
            "old_eof_newline": True,
            "new_eof_newline": True,
            "added": 1,
            "deleted": 0,
            "corpus": "+a\n",
        },
    )


@mock.patch("mozphab.git.Git.git_out_binary")
def test_change_file(m_git_out, git):
    raw = (
        "100644 100644 78981922613b2afb6025042ff6bd878ac1994e85 "
        "422c2b7ab3b3c668038da977e4e93a5fc623169c M\x00a"
    )
    diff = Diff()
    blobs = {
        "78981922613b2afb6025042ff6bd878ac1994e85": b"a\n",
        "422c2b7ab3b3c668038da977e4e93a5fc623169c": b"a\nb\n",
    }
    m_git_out.return_value = b"""\
diff --git a/78981922613b2afb6025042ff6bd878ac1994e85 \
b/422c2b7ab3b3c668038da977e4e93a5fc623169c
index 7898192..422c2b7 100644
--- a/78981922613b2afb6025042ff6bd878ac1994e85\n+++ \
b/422c2b7ab3b3c668038da977e4e93a5fc623169c
@@ -1 +1,2 @@
 a
+b"""

    change = git.parse_diff_change(RawRecord.parse(raw), diff, blobs)
    m_git_out.assert_called_once_with(
        [
            "diff",
            "--submodule=short",
            "--no-ext-diff",
            "--no-color",
            "--no-textconv",
            "--diff-algorithm=myers",
            "--indent-heuristic",
            "--inter-hunk-context=0",
            "-U%s" % environment.MAX_CONTEXT_SIZE,
            "78981922613b2afb6025042ff6bd878ac1994e85",
            "422c2b7ab3b3c668038da977e4e93a5fc623169c",
        ],
    )
    assert change.file_type is Diff.FileType.TEXT
    assert change.kind is Diff.Kind.CHANGE
    assert change.old_mode is None
    assert change.cur_mode is None
    assert change.old_path == "a"
    assert len(change.hunks) == 1
    assert_attributes(
        change.hunks[0],
        {
            "old_off": 1,
            "old_len": 1,
            "new_off": 1,
            "new_len": 2,
            "old_eof_newline": True,
            "new_eof_newline": True,
            "added": 1,
            "deleted": 0,
            "corpus": " a\n+b",
        },
    )


@mock.patch("mozphab.git.Git.git_out")
def test_create_empty(m_git_out, git):
    raw = (
        "000000 100644 0000000000000000000000000000000000000000 "
        "78981922613b2afb6025042ff6bd878ac1994e85 A\x00a"
    )
    diff = Diff()
    blobs = {"78981922613b2afb6025042ff6bd878ac1994e85": b""}

    change = git.parse_diff_change(RawRecord.parse(raw), diff, blobs)
    m_git_out.assert_not_called()
    assert change.file_type is Diff.FileType.TEXT
    assert change.hunks == []
    assert change.kind is Diff.Kind.ADD
    assert change.cur_mode == "100644"


@mock.patch("mozphab.git.Git.git_out")
def test_change_empty(m_git_out, git):
    raw = (
        "100644 100755 0000000000000000000000000000000000000000 "
        "78981922613b2afb6025042ff6bd878ac1994e85 M\x00a"
    )
    diff = Diff()
    blobs = {"78981922613b2afb6025042ff6bd878ac1994e85": b""}

    change = git.parse_diff_change(RawRecord.parse(raw), diff, blobs)
    m_git_out.assert_not_called()
    assert change.file_type is Diff.FileType.TEXT, (
        "The file should be recognized as a TEXT file"
    )
    assert change.hunks == [], (
        "`change.hunks` should be an empty list when parsing empty files"
    )
    assert change.kind is Diff.Kind.CHANGE, (
        "File mode changes should be recognized as a CHANGE"
    )
    assert change.old_mode == "100644", (
        "The file's original mode should be set to 100644"
    )
    assert change.cur_mode == "100755", (
        "The file's current mode should be set to 100755"
    )


@mock.patch("mozphab.mercurial.Mercurial.hg_run")
@mock.patch("mozphab.mercurial.Mercurial.get_file_meta")
@mock.patch("mozphab.mercurial.Mercurial._get_parent")
@mock.patch("mozphab.mercurial.Mercurial.get_file_modes")
@mock.patch("uuid.uuid4")
def test_change_empty_hg(
    m_uuid4, m_get_file_modes, m_get_parent, m_get_file_meta, m_hg_run, hg
):
    commit = Commit(
        name="78981922613b",
        node="78981922613b2afb6025042ff6bd878ac1994e85",
        orig_node="78981922613b2afb6025042ff6bd878ac1994e85",
        parent="422c2b7ab3b3",
        title="test",
        body="test",
    )
    m_get_parent.return_value = "422c2b7ab3b3c668038da977e4e93a5fc623169c"
    m_get_file_modes.return_value = {
        "fn": {
            "old_mode": "100644",
            "new_mode": "100755",
        },
    }
    m_uuid4.side_effect = [
        mock.Mock(hex="abc123"),
        mock.Mock(hex="def456"),
    ]
    m_hg_run.side_effect = [
        # hg checkout
        "",
        # hg log
        "--abc123----def456----abc123----def456--fn--abc123----def456----abc123--",
    ]
    m_get_file_meta.side_effect = [
        {
            "binary": False,
            "bin_body": b"",
            "body": "",
            "file_size": 0,
        },
        {
            "binary": False,
            "bin_body": b"",
            "body": "",
            "file_size": 0,
        },
    ]

    diff = hg.get_diff(commit)
    change = diff.changes.get("fn")

    assert change.kind is Diff.Kind.CHANGE, (
        "File mode changes should be recognized as a CHANGE"
    )
    assert change.old_mode == "100644", (
        "The file's original mode should be set to 100644"
    )
    assert change.cur_mode == "100755", (
        "The file's current mode should be set to 100755"
    )
    assert change.hunks == [], (
        "`change.hunks` should be an empty list when parsing empty files"
    )


@mock.patch("mozphab.git.Git.git_out")
def test_delete_file(m_git_out, git):
    raw = (
        "100644 000000 61780798228d17af2d34fce4cfbdf35556832472 "
        "0000000000000000000000000000000000000000 D\x00a"
    )
    diff = Diff()
    blobs = {"61780798228d17af2d34fce4cfbdf35556832472": b"a\nb\n"}

    change = git.parse_diff_change(RawRecord.parse(raw), diff, blobs)
    m_git_out.assert_not_called()
    assert change.file_type is Diff.FileType.TEXT
    assert_attributes(
        change.hunks[0],
        {
            "old_off": 1,
            "old_len": 2,
            "new_off": 0,
            "new_len": 0,
            "old_eof_newline": True,
            "new_eof_newline": True,
            "added": 0,
            "deleted": 2,
            "corpus": "-a\n-b\n",
        },
    )


@mock.patch("mozphab.git.Git.git_out")
def test_delete_empty_file(m_git_out, git):
    raw = (
        "100644 000000 61780798228d17af2d34fce4cfbdf35556832472 "
        "0000000000000000000000000000000000000000 D\x00a"
    )
    diff = Diff()
    blobs = {"61780798228d17af2d34fce4cfbdf35556832472": b""}

    change = git.parse_diff_change(RawRecord.parse(raw), diff, blobs)
    m_git_out.assert_not_called()
    assert change.file_type is Diff.FileType.TEXT
    assert change.hunks == []


@mock.patch("mozphab.git.Git.git_out")
def test_recognize_binary(m_git_out, git):
    raw = (
        "000000 100644 0000000000000000000000000000000000000000 "
        "21be03052ed0c8dc31dff33eeb9275430241a727 A\x00sample.bin"
    )
    diff = Diff()
    content = b"\x08\x00\x00\x10"
    blobs = {"21be03052ed0c8dc31dff33eeb9275430241a727": content}

    change = git.parse_diff_change(RawRecord.parse(raw), diff, blobs)
    m_git_out.assert_not_called()
    assert change.file_type is Diff.FileType.BINARY
    assert change.uploads == [
        {"type": "old", "value": b"", "mime": "application/octet-stream", "phid": None},
        {
            "type": "new",
            "value": content,
            "mime": "application/octet-stream",
            "phid": None,
        },
    ]
    assert not change.hunks


@mock.patch("mozphab.git.Git.git_out")
def test_recognize_long_text_as_binary(m_git_out, git, monkeypatch):
    raw = (
        "000000 100644 0000000000000000000000000000000000000000 "
        "78981922613b2afb6025042ff6bd878ac1994e85 A\x00a"
    )
    diff = Diff()
    content = b"a\n"
    # Lower the limit rather than allocate a buffer over the real one.
    monkeypatch.setattr(environment, "MAX_TEXT_SIZE", len(content) - 1)
    blobs = {"78981922613b2afb6025042ff6bd878ac1994e85": content}

    change = git.parse_diff_change(RawRecord.parse(raw), diff, blobs)
    m_git_out.assert_not_called()
    assert change.file_type is Diff.FileType.BINARY
    assert change.uploads == [
        {"type": "old", "value": b"", "mime": "", "phid": None},
        {"type": "new", "value": content, "mime": "", "phid": None},
    ]
    assert not change.hunks


@mock.patch("mozphab.git.Git.git_out_binary")
def test_less_context(m_git_out, git, monkeypatch):
    raw = (
        "100644 100644 78981922613b2afb6025042ff6bd878ac1994e85 "
        "422c2b7ab3b3c668038da977e4e93a5fc623169c M\x00a"
    )
    diff = Diff()
    blobs = {
        "78981922613b2afb6025042ff6bd878ac1994e85": b"a\n",
        "422c2b7ab3b3c668038da977e4e93a5fc623169c": b"a\nb\n",
    }
    m_git_out.return_value = b"""\
diff --git a/78981922613b2afb6025042ff6bd878ac1994e85 \
b/422c2b7ab3b3c668038da977e4e93a5fc623169c
index 7898192..422c2b7 100644
--- a/78981922613b2afb6025042ff6bd878ac1994e85\n+++ \
b/422c2b7ab3b3c668038da977e4e93a5fc623169c
@@ -1 +1,2 @@
 a
+b"""
    git.parse_diff_change(RawRecord.parse(raw), diff, blobs, less_context=True)
    m_git_out.assert_called_once_with(
        [
            "diff",
            "--submodule=short",
            "--no-ext-diff",
            "--no-color",
            "--no-textconv",
            "--diff-algorithm=myers",
            "--indent-heuristic",
            "--inter-hunk-context=0",
            "-U100",
            "78981922613b2afb6025042ff6bd878ac1994e85",
            "422c2b7ab3b3c668038da977e4e93a5fc623169c",
        ],
    )

    # A file over MAX_CONTEXT_SIZE gets less context too; lower the limit
    # rather than allocate a buffer over the real one.
    monkeypatch.setattr(environment, "MAX_CONTEXT_SIZE", len(b"a\nb\n") - 1)
    m_git_out.reset_mock()

    git.parse_diff_change(RawRecord.parse(raw), diff, blobs)
    m_git_out.assert_called_once_with(
        [
            "diff",
            "--submodule=short",
            "--no-ext-diff",
            "--no-color",
            "--no-textconv",
            "--diff-algorithm=myers",
            "--indent-heuristic",
            "--inter-hunk-context=0",
            "-U100",
            "78981922613b2afb6025042ff6bd878ac1994e85",
            "422c2b7ab3b3c668038da977e4e93a5fc623169c",
        ],
    )


def test_multiple_hunks():
    git_diff = textwrap.dedent(
        """
        diff --git a/fn b/fn
        --- a/fn
        +++ b/fn
        @@ -4,3 +4,2 @@ c
        d
        -e
        f
        @@ -11,3 +10,2 @@ j
        k
        -l
        m
        @@ -25,2 +21,1 @@ x
        y
        -z
        """
    )

    change = Diff.Change("x")
    change.from_git_diff(git_diff)

    assert len(change.hunks) == 3
    assert_attributes(
        change.hunks[0],
        {
            "old_off": 4,
            "old_len": 3,
            "new_off": 4,
            "new_len": 2,
            "old_eof_newline": True,
            "new_eof_newline": True,
            "added": 0,
            "deleted": 1,
            "corpus": "d\n-e\nf\n",
        },
    )
    assert_attributes(
        change.hunks[1],
        {
            "old_off": 11,
            "old_len": 3,
            "new_off": 10,
            "new_len": 2,
            "old_eof_newline": True,
            "new_eof_newline": True,
            "added": 0,
            "deleted": 1,
            "corpus": "k\n-l\nm\n",
        },
    )
    assert_attributes(
        change.hunks[2],
        {
            "old_off": 25,
            "old_len": 2,
            "new_off": 21,
            "new_len": 1,
            "old_eof_newline": True,
            "new_eof_newline": True,
            "added": 0,
            "deleted": 1,
            "corpus": "y\n-z\n",
        },
    )


def test_set_as_binary():
    change = Diff.Change("x")
    change.set_as_binary(
        a_body=b"a",
        a_mime="pdf/",
        b_body=b"b",
        b_mime="pdf/",
    )
    assert change.binary
    assert change.uploads == [
        {"type": "old", "value": b"a", "mime": "pdf/", "phid": None},
        {"type": "new", "value": b"b", "mime": "pdf/", "phid": None},
    ]
    assert change.file_type is Diff.FileType.BINARY

    change = Diff.Change("x")
    change.set_as_binary(
        a_body=b"a",
        a_mime="image/jpeg",
        b_body=b"b",
        b_mime="pdf/",
    )
    assert change.file_type is Diff.FileType.IMAGE

    change = Diff.Change("x")
    change.set_as_binary(
        a_body=b"a",
        a_mime="image/jpeg",
        b_body=b"b",
        b_mime="pdf/",
    )
    assert change.file_type is Diff.FileType.IMAGE


def test_binary_change_metadata_keys():
    change = Diff.Change("image.png")
    change.set_as_binary(
        a_body=b"old", a_mime="image/png", b_body=b"newer", b_mime="image/png"
    )
    change.uploads[0]["phid"] = "PHID-FILE-1"
    change.uploads[1]["phid"] = "PHID-FILE-2"

    assert change.to_conduit("node")["metadata"] == {
        "old:binary-phid": "PHID-FILE-1",
        "old:file:size": 3,
        "old:file:mime-type": "image/png",
        "new:binary-phid": "PHID-FILE-2",
        "new:file:size": 5,
        "new:file:mime-type": "image/png",
    }, "The metadata keys should start with the upload type's value, `old` or `new`."


def git_commit_all(message: str) -> Commit:
    """Commit the index of the Git repository in the working directory."""
    git_out("commit", "--allow-empty", "--message", message)
    return Commit(node=git_out("rev-parse", "HEAD").strip())


def conduit_changes(diff: Diff) -> list:
    """Return everything `diff` would send to Phabricator."""
    return [
        (change.to_conduit("node"), [upload["value"] for upload in change.uploads])
        for change in diff.changes.values()
    ]


def test_get_diffs_git(git_repo_path):
    (git_repo_path / "text").write_bytes(b"a\nb\nc\n")
    (git_repo_path / "binary").write_bytes(b"a\0b")
    (git_repo_path / "mode").write_bytes(b"a\n")
    (git_repo_path / "deleted").write_bytes(b"a\n")
    git_out("add", "--all")
    commits = [git_commit_all("Add files"), git_commit_all("Change nothing")]

    git_out("mv", "text", "renamed")
    (git_repo_path / "renamed").write_bytes(b"a\nB\nc\n")
    (git_repo_path / "binary").write_bytes(b"a\0c")
    (git_repo_path / "added").write_bytes(b"a")
    git_out("rm", "--quiet", "deleted")
    git_out("add", "--all")
    git_out("update-index", "--chmod=+x", "mode")
    commits.append(git_commit_all("Change files"))

    git = Git(str(git_repo_path), conduit=ConduitAPI())
    with mock.patch.object(
        git, "git_out_binary", wraps=git.git_out_binary
    ) as m_git_out:
        diffs = git.get_diffs(commits)
    assert m_git_out.call_count == 2, (
        "The stack should be read by one `git diff-tree` and one `git cat-file`."
    )

    def without_patches(output, nodes, boundary):
        return [
            [DiffTreeChange(change.record, None) for change in changes]
            for changes in split_diff_tree(output, nodes, boundary)
        ]

    with mock.patch("mozphab.git.split_diff_tree", side_effect=without_patches):
        expected = git.get_diffs(commits)
    assert [conduit_changes(diff) for diff in diffs] == [
        conduit_changes(diff) for diff in expected
    ], "The patches of the stack should match `git diff` on each file."

    added, unchanged, changed = diffs
    assert list(added.changes) == ["binary", "deleted", "mode", "text"]
    assert unchanged.changes == {}
    assert {path: change.kind for path, change in changed.changes.items()} == {
        "added": Diff.Kind.ADD,
        "binary": Diff.Kind.CHANGE,
        "deleted": Diff.Kind.DELETE,
        "renamed": Diff.Kind.MOVE_HERE,
        "text": Diff.Kind.MOVE_AWAY,
        "mode": Diff.Kind.CHANGE,
    }
    assert [hunk.corpus for hunk in changed.changes["renamed"].hunks] == [
        " a\n-b\n+B\n c\n"
    ]
    assert changed.changes["binary"].uploads[1]["value"] == b"a\0c"
    assert changed.changes["mode"].cur_mode == "100755"


def test_get_diffs_git_large_file(git_repo_path, monkeypatch):
    lines = [f"line {number}\n" for number in range(500)]
    (git_repo_path / "file").write_text("".join(lines), newline="\n")
    git_out("add", "--all")
    git_commit_all("Add a file")
    lines[250] = "changed\n"
    (git_repo_path / "file").write_text("".join(lines), newline="\n")
    git_out("add", "--all")
    commit = git_commit_all("Change a line")

    # Lower the limit rather than commit a file over the real one.
    monkeypatch.setattr(environment, "MAX_CONTEXT_SIZE", 10)
    hunks = (
        Git(str(git_repo_path), conduit=ConduitAPI())
        .get_diffs([commit])[0]
        .changes["file"]
        .hunks
    )

    assert [hunk.old_len for hunk in hunks] == [201], (
        "A file over MAX_CONTEXT_SIZE should be diffed with 100 lines of context."
    )


def test_raw_record_parse():
    old_blob = "78981922613b2afb6025042ff6bd878ac1994e85"
    new_blob = "422c2b7ab3b3c668038da977e4e93a5fc623169c"

    assert RawRecord.parse(f"100644 100755 {old_blob} {new_blob} M\0a") == RawRecord(
        "100644", "100755", old_blob, new_blob, "M", "a", "a"
    ), "A record with one path should have it as its old and its new path."
    assert RawRecord.parse(
        f"100644 100644 {old_blob} {new_blob} R066\0a\0b"
    ) == RawRecord("100644", "100644", old_blob, new_blob, "R066", "a", "b"), (
        "A rename should have the path it comes from as its old path."
    )


def test_diff_tree_change_has_hunks():
    record = RawRecord("100644", "100644", "a" * 40, "b" * 40, "M", "a", "a")
    index = f"diff --git a/a b/a\nindex {'a' * 40}..{'b' * 40} 100644\n".encode()

    assert DiffTreeChange(
        record, index + b"--- a/a\n+++ b/a\n@@ -1 +1 @@\n-a\n+b\n"
    ).has_hunks
    assert not DiffTreeChange(
        record, index + b"Binary files a/a and b/a differ\n"
    ).has_hunks, "A file that Git treats as binary should have no hunks."
    assert not DiffTreeChange(
        record, b"diff --git a/a b/a\nold mode 100644\nnew mode 100755\n"
    ).has_hunks, "A patch for other blobs should not be used for the record."
    assert not DiffTreeChange(record, None).has_hunks


def test_split_diff_tree():
    old_blob = "78981922613b2afb6025042ff6bd878ac1994e85"
    new_blob = "422c2b7ab3b3c668038da977e4e93a5fc623169c"
    record = f"100644 100644 {old_blob} {new_blob} M\0a"
    patch = (
        f"diff --git a/a b/a\nindex {old_blob}..{new_blob} 100644\n"
        "--- a/a\n+++ b/a\n@@ -1 +1 @@\n-a\n+b\n"
    ).encode()
    output = b"--b--1\0--b--2\0\n:" + record.encode() + b"\0\0" + patch

    assert split_diff_tree(output, ["1", "2"], "--b--") == [
        [],
        [DiffTreeChange(RawRecord.parse(record), patch)],
    ]


def test_split_diff_tree_missing_commit():
    with pytest.raises(Error, match="Expected 2 commits .* got 1"):
        split_diff_tree(b"--b--1\0", ["1", "2"], "--b--")


def test_split_diff_tree_unexpected_node():
    with pytest.raises(Error, match="Failed to parse the `git diff-tree` output of 1"):
        split_diff_tree(b"--b--2\0", ["1"], "--b--")


def test_read_blobs_missing(git_repo_path):
    with pytest.raises(Error, match="Failed to read the blob"):
        Git(str(git_repo_path), conduit=ConduitAPI()).read_blobs(["1" * 40])
