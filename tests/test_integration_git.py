# coding=utf-8
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

import json
import logging
import os
import pathlib
import platform
import shutil
import subprocess
from pathlib import Path
from unittest import mock

import pytest
from callee import Contains, Matching

from mozphab import exceptions, mozphab
from mozphab.conduit import ConduitAPI
from mozphab.git import Git
from mozphab.repository import same_changes

from .conftest import conduit_responses, git_out, search_diff, search_rev

call_conduit = mock.Mock()


def by_line_mock(*args, **_kwargs):
    # join args to catch unicode errors
    " ".join(*args)
    return ["Revision URI: http://example.test/D123"]


check_call_by_line = mock.Mock()
check_call_by_line.side_effect = by_line_mock

initial_sha = None


def test_submit_create(in_process, config, git_repo_path: pathlib.Path, init_sha):
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        # ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # user search
        [{"userName": "alice", "phid": "PHID-USER-1"}],
        # differential.creatediff
        {"phid": "PHID-DIFF-1", "diffid": "1"},
        # differential.revision.edit
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        # differential.setdiffproperty
        {},
    )
    (git_repo_path / "X").write_text("ą\nb\nc\n", encoding="utf-8")
    (git_repo_path / "Y").write_text("no line ending")
    git_out("add", ".")
    (git_repo_path / "msg").write_text("Ą r?alice", encoding="utf-8")
    git_out("commit", "--file", "msg")
    (git_repo_path / "untracked").write_text("a\n")

    mozphab.main(
        ["submit", "--yes", "--bug", "1", init_sha], config, is_development=True
    )

    log = git_out("log", "--format=%s%n%n%b", "-1")
    expected = """
Bug 1 - Ą r?alice

Differential Revision: http://example.test/D123

"""
    assert log.strip() == expected.strip()
    assert mock.call("conduit.ping", {}) in call_conduit.call_args_list
    assert (
        mock.call("user.query", {"usernames": ["alice"]}) in call_conduit.call_args_list
    )
    assert (
        mock.call(
            "diffusion.repository.search",
            {"limit": 1, "constraints": {"callsigns": ["TEST"]}},
        )
        in call_conduit.call_args_list
    )
    assert (
        mock.call(
            "differential.creatediff",
            {
                "sourceControlPath": "/",
                "sourceControlSystem": "git",
                "lintStatus": "none",
                "sourcePath": mock.ANY,
                "unitStatus": "none",
                "sourceMachine": "http://example.test",
                "sourceControlBaseRevision": mock.ANY,
                "repositoryPHID": "PHID-REPO-1",
                "branch": "HEAD",
                "changes": [
                    {
                        "commitHash": mock.ANY,
                        "awayPaths": [],
                        "newProperties": {"unix:filemode": "100644"},
                        "oldPath": None,
                        "hunks": [
                            {
                                "oldOffset": 0,
                                "oldLength": 0,
                                "newOffset": 1,
                                "newLength": 3,
                                "addLines": 3,
                                "delLines": 0,
                                "corpus": "+ą\n+b\n+c\n",
                                "isMissingOldNewline": False,
                                "isMissingNewNewline": False,
                            }
                        ],
                        "oldProperties": {},
                        "currentPath": "X",
                        "fileType": 1,
                        "type": 1,
                        "metadata": {},
                    },
                    {
                        "commitHash": mock.ANY,
                        "awayPaths": [],
                        "newProperties": {"unix:filemode": "100644"},
                        "oldPath": None,
                        "hunks": [
                            {
                                "oldOffset": 0,
                                "oldLength": 0,
                                "newOffset": 1,
                                "newLength": 1,
                                "addLines": 1,
                                "delLines": 0,
                                "corpus": (
                                    "+no line ending\n\\ No newline at end of file\n"
                                ),
                                "isMissingOldNewline": False,
                                "isMissingNewNewline": True,
                            }
                        ],
                        "oldProperties": {},
                        "currentPath": "Y",
                        "fileType": 1,
                        "type": 1,
                        "metadata": {},
                    },
                ],
                "creationMethod": "moz-phab-git",
            },
        )
        in call_conduit.call_args_list
    )
    assert (
        mock.call(
            "differential.setdiffproperty",
            {"diff_id": "1", "name": "local:commits", "data": ~Contains('"rev":')},
        )
        in call_conduit.call_args_list
    )
    call_conduit.assert_any_call(
        "differential.revision.edit",
        {
            "transactions": [
                {"type": "title", "value": "Bug 1 - Ą r?alice"},
                {"type": "summary", "value": ""},
                {"type": "reviewers.set", "value": ["PHID-USER-1"]},
                {"type": "bugzilla.bug-id", "value": "1"},
                {"type": "update", "value": "PHID-DIFF-1"},
            ]
        },
    )


def test_submit_leaves_worktree_untouched(
    in_process, config, git_repo_path: pathlib.Path, init_sha
):
    """Submit must not touch worktree files.

    `Git.cleanup` / `Git.finalize` used to `git checkout` the branch
    unconditionally to restore HEAD. Submit never moves HEAD (it rewrites
    commits with `commit-tree` + `update-ref`), so that checkout only ever
    re-stat'd the worktree, which is enough to invalidate a build system's
    caches on a large tree.

    `.git/index` isn't watched: the uncommitted-changes check runs
    `git status`, which may opportunistically refresh the index.
    """
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        # ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # user search
        [{"userName": "alice", "phid": "PHID-USER-1"}],
        # differential.creatediff
        {"phid": "PHID-DIFF-1", "diffid": "1"},
        # differential.revision.edit
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        # differential.setdiffproperty
        {},
    )
    (git_repo_path / "X").write_text("a\nb\nc\n")
    git_out("add", ".")
    git_out("commit", "-m", "Bug 1 - mtime test r?alice")

    watched = [git_repo_path / "X"]
    before = {path: path.stat().st_mtime_ns for path in watched}

    mozphab.main(
        ["submit", "--yes", "--bug", "1", init_sha], config, is_development=True
    )

    after = {path: path.stat().st_mtime_ns for path in watched}
    assert after == before, (
        "submit modified files it has no business modifying: "
        f"{[str(path) for path in watched if after[path] != before[path]]}"
    )


def test_submit_create_added_not_commited(
    in_process, config, git_repo_path: pathlib.Path, init_sha
):
    call_conduit.side_effect = (
        # ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # user search
        [{"userName": "alice", "phid": "PHID-USER-1"}],
        # differential.creatediff
        {"phid": "PHID-DIFF-1", "diffid": "1"},
        # differential.revision.edit
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        # differential.setdiffproperty
        {},
    )
    (git_repo_path / "X").write_text("ą\r\nb\nc\n", encoding="utf-8")
    (git_repo_path / "Y").write_text("no line ending")
    git_out("add", ".")
    (git_repo_path / "msg").write_text("Ą r?alice", encoding="utf-8")
    git_out("commit", "--file", "msg")
    (git_repo_path / "untracked").write_text("a\n")
    git_out("add", "untracked")

    with pytest.raises(exceptions.Error) as excinfo:
        mozphab.main(
            ["submit", "--yes", "--bug", "1", init_sha], config, is_development=True
        )

    assert "Uncommitted changes present." in str(excinfo.value)


def test_submit_create_conflict_markers(
    in_process,
    config,
    git_repo_path: pathlib.Path,
    init_sha,
    caplog: pytest.LogCaptureFixture,
):
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        # ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
    )
    (git_repo_path / "X").write_text("<<<<<<< HEAD\na\n=======\nb\n>>>>>>> other\n")
    git_out("add", ".")
    git_out("commit", "-m", "conflicted")

    with pytest.raises(exceptions.Error) as excinfo:
        mozphab.main(
            ["submit", "--yes", "--bug", "1", init_sha], config, is_development=True
        )

    assert "Conflict markers found in:" in str(excinfo.value)
    assert " X" in str(excinfo.value)
    assert "Use --bypass-check conflict-markers to submit anyway." in str(excinfo.value)
    methods = [c.args[0] for c in call_conduit.call_args_list]
    assert "differential.creatediff" not in methods

    # ping is skipped this time, as its success is cached on disk.
    call_conduit.side_effect = (
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # differential.creatediff
        {"phid": "PHID-DIFF-1", "diffid": "1"},
        # differential.revision.edit
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        # differential.setdiffproperty
        {},
    )
    caplog.clear()
    mozphab.main(
        ["submit", "--yes", "--force", "--bug", "1", init_sha],
        config,
        is_development=True,
    )
    methods = [c.args[0] for c in call_conduit.call_args_list]
    assert "differential.creatediff" in methods
    assert any(
        record.levelno == logging.WARNING
        and "Conflict markers found in:" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.parametrize(
    "add_file,message,path,check",
    [
        pytest.param(
            lambda repo: (repo / "link").symlink_to("X"),
            "Symlinks found in:",
            "link",
            "symlinks",
            id="symlink",
        ),
        pytest.param(
            lambda repo: (repo / "try_task_config.json").write_text("{}"),
            "Try task config found in:",
            "try_task_config.json",
            "try-task-config",
            id="try_task_config",
        ),
        pytest.param(
            lambda repo: (repo / ".gitmodules").write_text(
                '[submodule "sub"]\n\tpath = sub\n\turl = https://example.com\n'
            ),
            "Git submodules found in:",
            ".gitmodules",
            "submodules",
            id="submodule",
        ),
    ],
)
def test_submit_create_rejected_files(
    in_process,
    config,
    git_repo_path: pathlib.Path,
    init_sha,
    caplog: pytest.LogCaptureFixture,
    add_file,
    message,
    path,
    check,
):
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        # ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
    )
    add_file(git_repo_path)
    git_out("add", ".")
    git_out("commit", "-m", "rejected")

    with pytest.raises(exceptions.Error) as excinfo:
        mozphab.main(
            ["submit", "--yes", "--bug", "1", init_sha], config, is_development=True
        )

    assert message in str(excinfo.value)
    assert f" {path}" in str(excinfo.value)
    assert f"Use --bypass-check {check} to submit anyway." in str(excinfo.value)
    methods = [c.args[0] for c in call_conduit.call_args_list]
    assert "differential.creatediff" not in methods

    # ping is skipped this time, as its success is cached on disk.
    call_conduit.side_effect = (
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # differential.creatediff
        {"phid": "PHID-DIFF-1", "diffid": "1"},
        # differential.revision.edit
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        # differential.setdiffproperty
        {},
    )
    caplog.clear()
    mozphab.main(
        ["submit", "--yes", "--bypass-check", check, "--bug", "1", init_sha],
        config,
        is_development=True,
    )
    methods = [c.args[0] for c in call_conduit.call_args_list]
    assert "differential.creatediff" in methods
    assert any(
        record.levelno == logging.WARNING and message in record.getMessage()
        for record in caplog.records
    )


@mock.patch("mozphab.commands.submit.prompt", return_value="Yes")
def test_submit_create_adds_override_hint(
    m_prompt, in_process, config, git_repo_path: pathlib.Path, init_sha
):
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        # ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # differential.creatediff
        {"phid": "PHID-DIFF-1", "diffid": "1"},
        # differential.revision.edit
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        # differential.setdiffproperty
        {},
    )
    (git_repo_path / ".github" / "workflows").mkdir(parents=True)
    (git_repo_path / ".github" / "workflows" / "ci.yml").write_text("on: push\n")
    git_out("add", ".")
    git_out("commit", "-m", "Bug 1 - workflow")

    mozphab.main(["submit", "--bug", "1", init_sha], config, is_development=True)

    assert "DOT_GITHUB_OVERRIDE" in m_prompt.call_args_list[-1].args[0]
    assert (
        git_out("log", "--format=%s", "-1").strip()
        == "Bug 1 - workflow DOT_GITHUB_OVERRIDE"
    )
    edit = next(
        c
        for c in call_conduit.call_args_list
        if c.args[0] == "differential.revision.edit"
    )
    assert {
        "type": "title",
        "value": "Bug 1 - workflow DOT_GITHUB_OVERRIDE",
    } in edit.args[1]["transactions"]


@mock.patch("mozphab.commands.submit.prompt", return_value="Yes")
def test_submit_create_force_skips_override_prompt(
    m_prompt,
    in_process,
    config,
    git_repo_path: pathlib.Path,
    init_sha,
    caplog: pytest.LogCaptureFixture,
):
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        # ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # differential.creatediff
        {"phid": "PHID-DIFF-1", "diffid": "1"},
        # differential.revision.edit
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        # differential.setdiffproperty
        {},
    )
    (git_repo_path / ".github" / "workflows").mkdir(parents=True)
    (git_repo_path / ".github" / "workflows" / "ci.yml").write_text("on: push\n")
    git_out("add", ".")
    git_out("commit", "-m", "Bug 1 - workflow")

    mozphab.main(
        ["submit", "--force", "--bug", "1", init_sha], config, is_development=True
    )

    # Only the "Submit to" confirmation is shown.
    prompts = [c.args[0] for c in m_prompt.call_args_list]
    assert any("Submit to" in p for p in prompts)
    assert not any("DOT_GITHUB_OVERRIDE" in p for p in prompts)
    assert git_out("log", "--format=%s", "-1").strip() == "Bug 1 - workflow"
    assert any(
        record.levelno == logging.WARNING
        and "without DOT_GITHUB_OVERRIDE" in record.getMessage()
        for record in caplog.records
    )


def test_submit_create_no_bug(
    in_process, config, git_repo_path: pathlib.Path, init_sha
):
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        # ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # user search
        [{"userName": "alice", "phid": "PHID-USER-1"}],
        # differential.creatediff
        {"phid": "PHID-DIFF-1", "diffid": "1"},
        # differential.revision.edit
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        # differential.setdiffproperty
        {},
    )
    testfile = git_repo_path / "X"
    testfile.write_text("a\n")
    git_out("add", ".")
    msgfile = git_repo_path / "msg"
    msgfile.write_text("A r?alice")
    git_out("commit", "--file", "msg")

    mozphab.main(["submit", "--yes", "--no-bug", init_sha], config, is_development=True)

    log = git_out("log", "--format=%s%n%n%b", "-1")
    expected = """
A r?alice

Differential Revision: http://example.test/D123
"""
    assert log.strip() == expected.strip()


def test_submit_create_binary(
    in_process, config, git_repo_path: pathlib.Path, init_sha, data_file
):
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        # ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # file.allocate
        {"filePHID": None, "upload": True},
        # file.upload
        {},
        # differential.creatediff
        {"phid": "PHID-DIFF-1", "diffid": "1"},
        # differential.revision.edit
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        # differential.setdiffproperty
        {},
    )
    shutil.copyfile(str(data_file), str(git_repo_path / "img.png"))
    git_out("add", ".")
    git_out("commit", "-m", "IMG")

    mozphab.main(
        ["submit", "--yes", "--bug", "1", init_sha], config, is_development=True
    )

    log = git_out("log", "--format=%s%n%n%b", "-1")
    expected = """
Bug 1 - IMG

Differential Revision: http://example.test/D123
"""
    assert log.strip() == expected.strip()
    assert (
        mock.call(
            "file.allocate",
            {"name": "img.png", "contentHash": mock.ANY, "contentLength": 182},
        )
        in call_conduit.call_args_list
    )
    assert (
        mock.call("file.upload", {"data_base64": mock.ANY, "name": "img.png"})
        in call_conduit.call_args_list
    )


def test_submit_create_binary_existing(
    in_process, config, git_repo_path: pathlib.Path, init_sha, data_file
):
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        # ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # file.allocate
        {"filePHID": "PHID-FILE-1", "upload": False},
        # no file.upload call
        # differential.creatediff
        {"phid": "PHID-DIFF-1", "diffid": "1"},
        # differential.revision.edit
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        # differential.setdiffproperty
        {},
    )
    shutil.copyfile(str(data_file), str(git_repo_path / "img.png"))
    git_out("add", ".")
    git_out("commit", "-m", "IMG")

    mozphab.main(
        ["submit", "--yes", "--bug", "1", init_sha], config, is_development=True
    )

    log = git_out("log", "--format=%s%n%n%b", "-1")
    expected = """
Bug 1 - IMG

Differential Revision: http://example.test/D123
"""
    assert log.strip() == expected.strip()
    assert (
        mock.call(
            "file.allocate",
            {"name": "img.png", "contentHash": mock.ANY, "contentLength": 182},
        )
        in call_conduit.call_args_list
    )
    assert mock.call("file.upload", mock.ANY) not in call_conduit.call_args_list


def test_submit_create_binary_chunked(
    in_process, config, git_repo_path: pathlib.Path, init_sha, data_file
):
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        # ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # file.allocate
        {"filePHID": "PHID-FILE-1", "upload": True},
        # file.querychunks
        [
            {"byteStart": "0", "byteEnd": "4194304", "complete": False},
            {"byteStart": "4194304", "byteEnd": "8388608", "complete": False},
            {"byteStart": "8388608", "byteEnd": "8425160", "complete": False},
        ],
        # file.uploadchunk
        {},
        # file.uploadchunk
        {},
        # file.uploadchunk
        {},
        # differential.creatediff
        {"phid": "PHID-DIFF-1", "diffid": "1"},
        # differential.revision.edit
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        # differential.setdiffproperty
        {},
    )
    shutil.copyfile(str(data_file), str(git_repo_path / "img.png"))
    git_out("add", ".")
    git_out("commit", "-m", "IMG")

    mozphab.main(
        ["submit", "--yes", "--bug", "1", init_sha], config, is_development=True
    )

    log = git_out("log", "--format=%s%n%n%b", "-1")
    expected = """
Bug 1 - IMG

Differential Revision: http://example.test/D123
"""
    assert log.strip() == expected.strip()
    assert (
        mock.call(
            "file.allocate",
            {"name": "img.png", "contentHash": mock.ANY, "contentLength": 182},
        )
        in call_conduit.call_args_list
    )
    assert (
        mock.call("file.querychunks", {"filePHID": "PHID-FILE-1"})
        in call_conduit.call_args_list
    )
    assert (
        mock.call(
            "file.uploadchunk",
            {
                "filePHID": "PHID-FILE-1",
                "byteStart": 0,
                "data": mock.ANY,
                "dataEncoding": "base64",
            },
        )
        in call_conduit.call_args_list
    )
    assert (
        mock.call(
            "file.uploadchunk",
            {
                "filePHID": "PHID-FILE-1",
                "byteStart": 4194304,
                "data": mock.ANY,
                "dataEncoding": "base64",
            },
        )
        in call_conduit.call_args_list
    )
    assert (
        mock.call(
            "file.uploadchunk",
            {
                "filePHID": "PHID-FILE-1",
                "byteStart": 8388608,
                "data": mock.ANY,
                "dataEncoding": "base64",
            },
        )
        in call_conduit.call_args_list
    )


def test_submit_create_no_checkout(
    in_process, config, git_repo_path: pathlib.Path, init_sha
):
    """Tests that updates which rewrite the commit message behave correctly.

    They should:

    1. rewrite the commit message,
    2. update all branches containing the rewritten commits,
    3. not update the mtime of touched files.
    """
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        # ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # user search
        [{"userName": "alice", "phid": "PHID-USER-1"}],
        # Diffs are created up front in parallel, then revisions are
        # edited serially.
        # differential.creatediff (commit 1)
        {"phid": "PHID-DIFF-1", "diffid": "1"},
        # differential.creatediff (commit 2)
        {"phid": "PHID-DIFF-2", "diffid": "2"},
        # differential.revision.edit (commit 1)
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        # differential.setdiffproperty (commit 1)
        {},
        # differential.revision.edit (commit 2)
        {"object": {"id": "124", "phid": "PHID-DREV-124"}},
        # differential.setdiffproperty (commit 2)
        {},
    )

    git_out("checkout", "-qb", "first")

    (git_repo_path / "X").write_text("ą\nb\nc\n", encoding="utf-8")
    (git_repo_path / "Y").write_text("no line ending")
    git_out("add", ".")
    (git_repo_path / "msg").write_text("Ą r?alice", encoding="utf-8")
    git_out("commit", "--file", "msg")
    (git_repo_path / "msg").unlink()

    (git_repo_path / "Z").write_text("ą\nb\nc\n", encoding="utf-8")
    git_out("add", ".")
    (git_repo_path / "msg").write_text("B r?alice", encoding="utf-8")
    git_out("commit", "--file", "msg")
    (git_repo_path / "msg").unlink()

    first_branch_tip = git_out("rev-parse", "first")
    first_branch_tree = git_out("rev-parse", "first^{tree}")

    # Create a second branch sharing the bottom commit.
    git_out("checkout", "-qb", "second", "HEAD^")

    AA = git_repo_path / "AA"
    AA.write_text("ą\nb\nc\n", encoding="utf-8")
    git_out("add", ".")
    (git_repo_path / "msg").write_text("C r?alice", encoding="utf-8")
    git_out("commit", "--file", "msg")
    (git_repo_path / "msg").unlink()

    AA_old_mtime = AA.stat().st_mtime
    second_branch_tip = git_out("rev-parse", "second")
    second_branch_tree = git_out("rev-parse", "second^{tree}")

    start_branch = git_out("rev-parse", "--abbrev-ref", "HEAD").strip()

    mozphab.main(
        ["submit", "--yes", "--bug", "1", init_sha], config, is_development=True
    )

    current_branch = git_out("rev-parse", "--abbrev-ref", "HEAD").strip()

    new_first_branch_tip = git_out("rev-parse", "first")
    new_first_branch_tree = git_out("rev-parse", "first^{tree}")
    new_second_branch_tip = git_out("rev-parse", "second")
    new_second_branch_tree = git_out("rev-parse", "second^{tree}")

    # Branches should have been rewritten, but trees should be unchanged.
    assert new_first_branch_tip != first_branch_tip, (
        "The tip of the first branch should have changed."
    )
    assert new_first_branch_tree == first_branch_tree, (
        "The tree of the first branch should not have changed."
    )
    # Ensure commits have been updated in other branches, too.
    first_log = git_out("log", "--format=%s%n%n%b", "-2", "first").strip()
    assert "Differential Revision: http://example.test/D123" in first_log, (
        "Some commits in the first branch should contain the Differential Revision."
    )
    assert "D124" not in first_log, (
        "Unexpected Differential Revision found in first branch."
    )

    assert new_second_branch_tip != second_branch_tip, (
        "The tip of the second branch should have changed."
    )
    assert new_second_branch_tree == second_branch_tree, (
        "The tree of the second branch should not have changed."
    )

    sep = "---sep---"
    second_log = (
        git_out("log", "--format=%s%n%n%b" + sep, "-2", "second").strip().split(sep)
    )
    assert "Differential Revision: http://example.test/D123" in second_log[1], (
        "Commits in the second branch should contain the first Differential Revision."
    )
    assert "Differential Revision: http://example.test/D124" in second_log[0], (
        "Commits in the second branch should contain the second Differential Revision."
    )

    # Files mtimes should not have changed.
    assert AA.stat().st_mtime == AA_old_mtime, (
        "The mtime of file AA should not have changed."
    )

    # Make sure we're still on the same branch
    assert current_branch == start_branch, "The current branch has changed"


def test_submit_update(in_process, config, git_repo_path: pathlib.Path, init_sha):
    call_conduit.reset_mock()
    call_conduit.side_effect = conduit_responses(
        {
            "conduit.ping": [{}],
            "diffusion.repository.search": [
                {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]}
            ],
            "differential.revision.search": [
                {"data": [search_rev(rev=123, reviewers=["PHID-USER-1"])]}
            ],
            "differential.diff.search": [{"data": [search_diff()]}],
            "user.query": [[{"userName": "alice", "phid": "PHID-USER-1"}]],
            "user.whoami": [{"phid": "PHID-USER-1"}],
            "differential.creatediff": [{"phid": "PHID-DIFF-2", "diffid": "2"}],
            "differential.revision.edit": [
                {"object": {"id": "123", "phid": "PHID-DREV-123"}}
            ],
            "differential.setdiffproperty": [{}],
        }
    )
    testfile = git_repo_path / "X"
    testfile.write_text("ą", encoding="utf-8")
    git_out("add", "X")
    msgfile = git_repo_path / "msg"
    msgfile.write_text(
        "Bug 1 - Ą r?alice\n\nDifferential Revision: http://example.test/D123",
        encoding="utf-8",
    )
    git_out("commit", "--file", "msg")

    mozphab.main(
        ["submit", "--yes", "--message", "update message ćwikła", init_sha],
        config,
        is_development=True,
    )

    log = git_out("log", "--format=%s%n%n%b", "-1").strip()
    expected = "Bug 1 - Ą r?alice\n\nDifferential Revision: http://example.test/D123"
    assert log == expected
    call_conduit.assert_any_call(
        "differential.creatediff",
        Matching(lambda x: x.get("repositoryPHID") == "PHID-REPO-1"),
    )
    call_conduit.assert_any_call(
        "differential.revision.edit",
        {
            "objectIdentifier": 123,
            "transactions": [
                {"type": "title", "value": "Bug 1 - Ą r?alice"},
                {"type": "summary", "value": ""},
                {"type": "comment", "value": "update message ćwikła"},
                {"type": "update", "value": "PHID-DIFF-2"},
            ],
        },
    )


def test_submit_update_uplift(
    in_process, config, git_repo_path: pathlib.Path, init_sha
):
    call_conduit.reset_mock()
    call_conduit.side_effect = [
        # conduit.ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # differential.revision.search
        {"data": [search_rev(rev=1000, repo="PHID-REPO-BETA", reviewers=["#group"])]},
        # differential.diff.search
        {"data": [search_diff()]},
        # user.whoami
        {"phid": "PHID-USER-1"},
        # differential.creatediff
        {"phid": "PHID-DIFF-2", "diffid": "2"},
        # differential.revision.edit
        {"object": {"id": "1000", "phid": "PHID-DREV-1"}},
        # differential.setdiffproperty
        {},
    ]
    testfile = git_repo_path / "X"
    testfile.write_text("ą", encoding="utf-8")
    git_out("add", "X")
    msgfile = git_repo_path / "msg"
    msgfile.write_text(
        "Bug 1 - Ą\n\n"
        "Original Revision: http://example.test/D999\n\n"
        "Differential Revision: http://example.test/D1000",
        encoding="utf-8",
    )
    git_out("commit", "--file", "msg")

    mozphab.main(["submit", "-y", init_sha], config, is_development=True)

    log = git_out("log", "--format=%s%n%n%b", "-1").strip()
    expected = (
        "Bug 1 - Ą\n\n"
        "Original Revision: http://example.test/D999\n\n"
        "Differential Revision: http://example.test/D1000"
    )
    assert log == expected
    call_conduit.assert_any_call(
        "differential.creatediff",
        Matching(lambda x: x.get("repositoryPHID") == "PHID-REPO-BETA"),
    )
    call_conduit.assert_any_call(
        "differential.revision.edit",
        {
            "objectIdentifier": 1000,
            "transactions": [
                {"type": "title", "value": "Bug 1 - Ą"},
                {
                    "type": "summary",
                    "value": "Original Revision: http://example.test/D999",
                },
                {"type": "update", "value": "PHID-DIFF-2"},
            ],
        },
    )


def test_submit_update_no_change(
    in_process,
    config,
    git_repo_path: pathlib.Path,
    init_sha,
    git_sha,
    caplog: pytest.LogCaptureFixture,
):
    testfile = git_repo_path / "X"
    testfile.write_text("a")
    git_out("add", ".")
    msgfile = git_repo_path / "msg"
    msgfile.write_text(
        """\
Bug 1 - A, r=test

Differential Revision: http://example.test/D123
"""
    )
    git_out("commit", "--file", "msg")
    sha = git_sha()
    call_conduit.reset_mock()
    call_conduit.side_effect = conduit_responses(
        {
            "conduit.ping": [{}],
            "diffusion.repository.search": [
                {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]}
            ],
            "differential.revision.search": [
                {"data": [search_rev(rev=123, reviewers=("PHID-USER-1",))]}
            ],
            "differential.diff.search": [{"data": [search_diff(node=sha)]}],
            "user.query": [[{"userName": "test", "phid": "PHID-USER-1"}]],
            "user.whoami": [{"phid": "PHID-USER-1"}],
        }
    )

    mozphab.main(
        ["submit", "--yes"] + [init_sha],
        config,
        is_development=True,
    )

    assert "No changes to submit." in caplog.messages


def test_submit_update_test_plan_only(
    in_process,
    config,
    git_repo_path: pathlib.Path,
    init_sha,
    git_sha,
):
    testfile = git_repo_path / "X"
    testfile.write_text("a")
    git_out("add", ".")
    msgfile = git_repo_path / "msg"
    msgfile.write_text(
        "Bug 1 - A, r=test\n\nDifferential Revision: http://example.test/D123\n"
    )
    git_out("commit", "--file", "msg")
    sha = git_sha()
    call_conduit.reset_mock()
    call_conduit.side_effect = conduit_responses(
        {
            "conduit.ping": [{}],
            "diffusion.repository.search": [
                {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]}
            ],
            # Same SHA, so the diff doesn't change.
            "differential.revision.search": [
                {"data": [search_rev(rev=123, reviewers=("PHID-USER-1",))]}
            ],
            "differential.diff.search": [{"data": [search_diff(node=sha)]}],
            "user.query": [[{"userName": "test", "phid": "PHID-USER-1"}]],
            "user.whoami": [{"phid": "PHID-USER-1"}],
            "differential.creatediff": [{"phid": "PHID-DIFF-2", "diffid": "2"}],
            "differential.revision.edit": [
                {"object": {"id": "123", "phid": "PHID-DREV-123"}}
            ],
            "differential.setdiffproperty": [{}],
        }
    )

    mozphab.main(
        ["submit", "--yes", "--test-plan", "New plan", init_sha],
        config,
        is_development=True,
    )

    call_conduit.assert_any_call(
        "differential.revision.edit",
        {
            "objectIdentifier": 123,
            "transactions": [
                {"type": "title", "value": "Bug 1 - A, r=test"},
                {"type": "summary", "value": ""},
                {"type": "testPlan", "value": "New plan"},
                {"type": "update", "value": "PHID-DIFF-2"},
            ],
        },
    )


def test_submit_remove_cr(in_process, config, git_repo_path: pathlib.Path, init_sha):
    call_conduit.reset_mock()
    call_conduit.side_effect = [
        # ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # user.search
        [{"userName": "alice", "phid": "PHID-USER-1"}],
        # differential.creatediff
        {"phid": "PHID-DIFF-1", "diffid": "1"},
        # differential.revision.edit
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        # differential.setdiffproperty
        {},
    ]
    test_a = git_repo_path / "X"
    with open(test_a, "w", newline="") as f:
        f.write("a\r\nb\n")
    git_out("-c", "core.autocrlf=false", "add", "X")
    git_out("-c", "core.autocrlf=false", "commit", "-m", "A r?alice")
    # removing CR, leaving LF
    with open(test_a, "w", newline="") as f:
        f.write("a\nb\n")
    git_out("-c", "core.autocrlf=false", "add", "X")
    git_out("-c", "core.autocrlf=false", "commit", "-m", "B r?alice")

    mozphab.main(["submit", "--yes", "--bug", "1", "-s"], config, is_development=True)

    call_conduit.assert_any_call(
        "differential.creatediff",
        Matching(lambda x: x["changes"][0]["hunks"][0]["corpus"] == "-a\r\n+a\n b\n"),
    )


def test_submit_remove_form_feed(
    in_process, config, git_repo_path: pathlib.Path, init_sha
):
    """Test deleting a file with a form feed character will not corrupt the diff."""
    call_conduit.side_effect = (
        # CREATE
        # ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # user.search
        [{"userName": "alice", "phid": "PHID-USER-1"}],
        # differential.creatediff
        {"phid": "PHID-DIFF-1", "diffid": "1"},
        # differential.revision.edit
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        # differential.setdiffproperty
        {},
    )

    test_a = git_repo_path / "X"
    test_a.write_text("some line\fcontaining form feed\na second line\n")
    git_out("add", "X")
    git_out("commit", "-am", "A r?alice")

    # delete file
    test_a.unlink()
    git_out("commit", "-am", "B r?alice")

    call_conduit.reset_mock()
    mozphab.main(
        ["submit", "--yes", "--bug", "1", "HEAD~"], config, is_development=True
    )

    failing = True
    for arg in call_conduit.call_args_list:
        if arg[0][0] == "differential.creatediff":
            assert arg[0][1]["changes"][0]["hunks"][0]["corpus"] == (
                "-some line\fcontaining form feed\n-a second line\n"
            )
            failing = False

    assert not failing


def test_submit_single_last(in_process, config, git_repo_path: pathlib.Path, init_sha):
    call_conduit.side_effect = (
        # ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # differential.creatediff
        {"phid": "PHID-DIFF-1", "diffid": "1"},
        # differential.revision.edit
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        # differential.setdiffproperty
        {},
    )
    (git_repo_path / "X").write_text("a\n")
    git_out("add", "X")
    git_out("commit", "-am", "A")
    (git_repo_path / "X").write_text("b\n")
    git_out("commit", "-am", "B")

    mozphab.main(
        ["submit", "--yes", "--bug", "1", "--single"], config, is_development=True
    )

    log = git_out("log", "--format=%s%n%n%b", "-2")
    expected = """\
Bug 1 - B

Differential Revision: http://example.test/D123
A


"""
    assert log == expected


def test_submit_single_first(
    in_process, config, git_repo_path: pathlib.Path, init_sha, git_sha
):
    call_conduit.side_effect = (
        # ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # differential.creatediff
        {"phid": "PHID-DIFF-1", "diffid": "1"},
        # differential.revision.edit
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        # differential.setdiffproperty
        {},
    )
    (git_repo_path / "X").write_text("a\n")
    git_out("add", "X")
    git_out("commit", "-am", "A")
    sha = git_sha()
    (git_repo_path / "X").write_text("b\n")
    git_out("commit", "-am", "B")

    mozphab.main(
        ["submit", "--yes", "--bug", "1", "--single", sha], config, is_development=True
    )

    log = git_out("log", "--format=%s%n%n%b", "-2")
    expected = """\
B


Bug 1 - A

Differential Revision: http://example.test/D123
"""
    assert log == expected


def test_submit_update_no_message(
    in_process, config, git_repo_path: pathlib.Path, init_sha
):
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        # ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        {"data": [search_rev(rev=123)]},
        {"data": [search_diff()]},
        {"phid": "PHID-USER-1"},
        # differential.creatediff
        {"phid": "PHID-DIFF-1", "diffid": "1"},
        # differential.revision.edit
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        # differential.setdiffproperty
        {},
    )
    (git_repo_path / "X").write_text("ą", encoding="utf-8")
    git_out("add", ".")
    (git_repo_path / "msg").write_text(
        """\
Bug 1 - Ą

Differential Revision: http://example.test/D123
""",
        encoding="utf-8",
    )
    git_out("commit", "--file", "msg")

    mozphab.main(
        ["submit", "--yes", "--bug", "1", init_sha], config, is_development=True
    )

    log = git_out("log", "--format=%s%n%n%b", "-1")
    expected = """\
Bug 1 - Ą

Differential Revision: http://example.test/D123

"""
    assert log == expected


def test_submit_update_revision_not_found(
    in_process,
    config,
    git_repo_path: pathlib.Path,
    init_sha,
    caplog: pytest.LogCaptureFixture,
):
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        # conduit.ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # differential.revision.search, from `submit_stack`, then from
        # `validate_commit_stack`, as missing revisions aren't cached.
        {"data": []},
        {"data": []},
    )
    testfile = git_repo_path / "X"
    testfile.write_text("ą", encoding="utf-8")
    git_out("add", "X")
    msgfile = git_repo_path / "msg"
    msgfile.write_text(
        "missing revision\n\nDifferential Revision: http://example.test/D124",
        encoding="utf-8",
    )
    git_out("commit", "--file", "msg")

    with pytest.raises(exceptions.Error, match="Unable to submit commits"):
        mozphab.main(
            ["submit", "--yes"]
            + ["--bug", "1"]
            + ["--no-wip"]
            + ["--message", "update message ćwikła"]
            + [init_sha],
            config,
            is_development=True,
        )

    assert Contains("didn't return a query result for revision D124") in caplog.messages


@mock.patch("mozphab.repository.get_lando_url_for_phabricator")
def test_uplift_create(
    m_lando_url,
    in_process,
    config,
    git_repo_path: pathlib.Path,
    init_sha: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    m_lando_url.return_value = "https://lando.example.com"

    call_conduit.reset_mock()
    call_conduit.side_effect = [
        # diffusion.repository.search
        {
            "data": [
                {
                    "phid": "PHID-BETA-2",
                    "fields": {
                        "shortName": "firefox-beta",
                        "defaultBranch": "beta",
                        "callsign": "BETA",
                        "vcs": "git",
                    },
                }
            ]
        },
        # diffusion.repository.search
        {"data": [{"fields": {"shortName": "firefox-beta"}}]},
        # conduit.ping
        {},
        # diffusion.repository.search, for the local repository's VCS.
        {
            "data": [
                {"phid": "PHID-REPO-1", "fields": {"callsign": "TEST", "vcs": "git"}}
            ]
        },
        # differential.revision.search
        {"data": [search_rev()]},
        # differential.diff.search, for the revision the uplift is copied from.
        {"data": [search_diff()]},
        # differential.creatediff
        {"phid": "PHID-DIFF-2", "diffid": "2"},
        # differential.revision.edit
        {"object": {"id": "2", "phid": "PHID-DREV-2"}},
        # differential.setdiffproperty
        {},
    ]

    # Fake a `beta` branch on the `origin` remote.
    git_out("remote", "add", "origin", "https://example.com/git-repo")
    remote_branches = git_repo_path / ".git" / "refs" / "remotes" / "origin"
    remote_branches.mkdir(parents=True)
    shutil.copy(
        git_repo_path / ".git" / "refs" / "heads" / "main",
        remote_branches / "beta",
    )

    testfile = git_repo_path / "X"
    testfile.write_text("ą", encoding="utf-8")
    git_out("add", "X")
    msgfile = git_repo_path / "msg"
    msgfile.write_text(
        "Bug 1 - Ą r=alice\n\nDifferential Revision: http://example.test/D1",
        encoding="utf-8",
    )
    git_out("commit", "--file", "msg")

    out_file = tmp_path / "output.json"

    mozphab.main(
        [
            "uplift",
            "-y",
            "--train",
            "firefox-beta",
            "--output-file",
            str(out_file),
            init_sha,
        ],
        config,
        is_development=True,
    )

    call_conduit.assert_any_call(
        "differential.creatediff",
        Matching(lambda x: x.get("repositoryPHID") == "PHID-BETA-2"),
    )
    call_conduit.assert_any_call(
        "differential.revision.edit",
        {
            "transactions": [
                {"type": "title", "value": "Bug 1 - Ą"},
                {
                    "type": "summary",
                    "value": "Original Revision: http://example.test/D1",
                },
                {"type": "bugzilla.bug-id", "value": "1"},
                {"type": "update", "value": "PHID-DIFF-2"},
            ]
        },
    )
    call_conduit.assert_any_call(
        "differential.setdiffproperty",
        {
            "diff_id": "2",
            "name": "local:commits",
            "data": Contains('"summary": "Bug 1 - \\u0104"')
            & Contains(
                "Summary:\\n\\n"
                "Original Revision: http://example.test/D1\\n\\n"
                "Differential Revision: http://example.test/D2"
            ),
        },
    )
    assert (
        "Couldn't find a head for firefox-beta in version control" not in caplog.text
    ), (
        "Git branch mapping from Phabricator was not correctly performed, and the "
        "uplift base could not be found."
    )

    assert out_file.exists(), "Expected `--output-file` to be created."
    data = json.loads(out_file.read_text(encoding="utf-8"))

    assert "commits" in data, "Output should contain `commits` key."
    commits = data["commits"]
    assert len(commits) == 1, "One commit should have been created."
    assert data["commits"][0]["rev_id"] == "2", "Output should contain new revision."
    assert data["merge_conflict"] is None, (
        "Output should have no merge conflict without `--merge-conflict`."
    )


@mock.patch("mozphab.repository.get_lando_url_for_phabricator")
def test_uplift_create_with_merge_conflict(
    m_lando_url,
    in_process,
    config,
    git_repo_path: pathlib.Path,
    init_sha: str,
    tmp_path: Path,
):
    """The revision shows the merge conflict as its first diff, then its resolution."""
    m_lando_url.return_value = "https://lando.example.com"

    call_conduit.reset_mock()
    call_conduit.side_effect = [
        # diffusion.repository.search
        {
            "data": [
                {
                    "phid": "PHID-BETA-2",
                    "fields": {
                        "shortName": "firefox-beta",
                        "defaultBranch": "beta",
                        "callsign": "BETA",
                        "vcs": "git",
                    },
                }
            ]
        },
        # diffusion.repository.search
        {"data": [{"fields": {"shortName": "firefox-beta"}}]},
        # conduit.ping
        {},
        # diffusion.repository.search, for the local repository's VCS.
        {
            "data": [
                {"phid": "PHID-REPO-1", "fields": {"callsign": "TEST", "vcs": "git"}}
            ]
        },
        # differential.revision.search
        {"data": [search_rev()]},
        # differential.diff.search, for the revision the uplift is copied from.
        {"data": [search_diff()]},
        # differential.createrawdiff
        {
            "id": 1,
            "phid": "PHID-DIFF-1",
            "uri": "http://example.test/differential/diff/1/",
        },
        # differential.creatediff
        {"phid": "PHID-DIFF-2", "diffid": "2"},
        # differential.revision.edit
        {"object": {"id": "2", "phid": "PHID-DREV-2"}},
        # differential.revision.edit
        {"object": {"id": "2", "phid": "PHID-DREV-2"}},
        # differential.setdiffproperty
        {},
    ]

    # Fake a `beta` branch on the `origin` remote.
    git_out("remote", "add", "origin", "https://example.com/git-repo")
    remote_branches = git_repo_path / ".git" / "refs" / "remotes" / "origin"
    remote_branches.mkdir(parents=True)
    shutil.copy(
        git_repo_path / ".git" / "refs" / "heads" / "main",
        remote_branches / "beta",
    )

    testfile = git_repo_path / "X"
    testfile.write_text("resolved\n", encoding="utf-8")
    git_out("add", "X")
    msgfile = git_repo_path / "msg"
    msgfile.write_text(
        "Bug 1 - Ą r=alice\n\nDifferential Revision: http://example.test/D1",
        encoding="utf-8",
    )
    git_out("commit", "--file", "msg")
    head_sha = git_out("rev-parse", "HEAD").strip()

    conflict_diff = (
        "diff --git a/X b/X\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/X\n"
        "@@ -0,0 +1,5 @@\n"
        "+<<<<<<< HEAD\n"
        "+beta\n"
        "+=======\n"
        "+central\n"
        "+>>>>>>> theirs\n"
    )
    conflict_file = tmp_path / "conflict.diff"
    conflict_file.write_text(conflict_diff, encoding="utf-8")
    out_file = tmp_path / "output.json"

    mozphab.main(
        [
            "uplift",
            "--yes",
            "--no-rebase",
            "--train",
            "firefox-beta",
            "--output-file",
            str(out_file),
            "--merge-conflict",
            str(conflict_file),
            "--merge-conflict-commit",
            head_sha[:12],
            init_sha,
            "HEAD",
        ],
        config,
        is_development=True,
    )

    call_conduit.assert_any_call(
        "differential.createrawdiff",
        {"diff": conflict_diff, "repositoryPHID": "PHID-BETA-2"},
    )
    edits = [
        call.args[1]
        for call in call_conduit.call_args_list
        if call.args[0] == "differential.revision.edit"
    ]
    assert edits == [
        {
            "transactions": [
                {"type": "title", "value": "Bug 1 - Ą"},
                {
                    "type": "summary",
                    "value": "Original Revision: http://example.test/D1",
                },
                {"type": "bugzilla.bug-id", "value": "1"},
                {"type": "update", "value": "PHID-DIFF-1"},
            ]
        },
        {
            "objectIdentifier": "2",
            "transactions": [{"type": "update", "value": "PHID-DIFF-2"}],
        },
    ], "The revision should be created with the conflict, then updated to resolve it."
    call_conduit.assert_any_call(
        "differential.setdiffproperty",
        Matching(lambda args: args["diff_id"] == "2"),
    )

    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["commits"][0]["rev_id"] == "2", (
        "Output should contain the new revision."
    )
    assert data["merge_conflict"] == {
        "rev_id": "2",
        "diff_id": 1,
        "diff_phid": "PHID-DIFF-1",
        "resolution_diff_id": 2,
    }, "Output should contain the revision and the diffs to compare."


def test_empty_file(in_process, config, git_repo_path: pathlib.Path, init_sha):
    # Add an empty file
    call_conduit.side_effect = (
        # ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # differential.creatediff
        {"phid": "PHID-DIFF-1", "diffid": "1"},
        # differential.revision.edit
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        # differential.setdiffproperty
        {},
    )
    testfile = git_repo_path / "X"
    testfile.touch()
    git_out("add", ".")
    git_out("commit", "--message", "A")

    mozphab.main(
        ["submit", "--yes", "--bug", "1", init_sha], config, is_development=True
    )

    # Check the raw message: `%b` would hide a stray blank line after the title.
    assert (
        git_out("log", "--format=%B", "-1")
        == "Bug 1 - A\n\nDifferential Revision: http://example.test/D123\n"
    )
    assert (
        mock.call(
            "differential.creatediff",
            {
                "changes": [
                    {
                        "metadata": {},
                        "oldPath": None,
                        "currentPath": "X",
                        "awayPaths": [],
                        "oldProperties": {},
                        "newProperties": {"unix:filemode": "100644"},
                        "commitHash": mock.ANY,
                        "type": 1,
                        "fileType": 1,
                        "hunks": [],
                    }
                ],
                "sourceMachine": "http://example.test",
                "sourceControlSystem": "git",
                "sourceControlPath": "/",
                "sourceControlBaseRevision": mock.ANY,
                "creationMethod": "moz-phab-git",
                "lintStatus": "none",
                "unitStatus": "none",
                "repositoryPHID": "PHID-REPO-1",
                "sourcePath": mock.ANY,
                "branch": "HEAD",
            },
        )
        in call_conduit.call_args_list
    ), (
        "The diff should have populated fields and "
        "`change.hunks` should be an empty list"
    )

    # Modify a file's mode
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        # differential.creatediff
        {"phid": "PHID-DIFF-2", "diffid": "2"},
        # differential.revision.edit
        {"object": {"id": "124", "phid": "PHID-DREV-124"}},
        # differential.setdiffproperty
        {},
    )
    # Windows cannot update UMASK bits in the same way Unix
    # systems can, so use Git's update-index command to
    # directly modify the index for the file.
    if platform.system() == "Windows":
        git_out("update-index", "--chmod=+x", str(testfile))
    else:
        os.chmod(testfile, 0o0755)
    git_out("commit", "-a", "--message", "B")
    mozphab.main(
        ["submit", "--yes", "--bug", "1", "HEAD~"], config, is_development=True
    )
    log = git_out("log", "--format=%s%n%n%b", "-1")
    expected = """
Bug 1 - B

Differential Revision: http://example.test/D124
"""
    assert log.strip() == expected.strip()
    assert (
        mock.call(
            "differential.creatediff",
            {
                "changes": [
                    {
                        "metadata": {},
                        "oldPath": "X",
                        "currentPath": "X",
                        "awayPaths": [],
                        "oldProperties": {"unix:filemode": "100644"},
                        "newProperties": {"unix:filemode": "100755"},
                        "commitHash": mock.ANY,
                        "type": 2,
                        "fileType": 1,
                        "hunks": [],
                    }
                ],
                "sourceMachine": "http://example.test",
                "sourceControlSystem": "git",
                "sourceControlPath": "/",
                "sourceControlBaseRevision": mock.ANY,
                "creationMethod": "moz-phab-git",
                "lintStatus": "none",
                "unitStatus": "none",
                "repositoryPHID": "PHID-REPO-1",
                "sourcePath": mock.ANY,
                "branch": "HEAD",
            },
        )
        in call_conduit.call_args_list
    ), (
        "The diff should contain filemode changes and "
        "`change.hunks` should be an empty list"
    )

    # Remove an empty file
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        # differential.creatediff
        {"phid": "PHID-DIFF-3", "diffid": "3"},
        # differential.revision.edit
        {"object": {"id": "125", "phid": "PHID-DREV-125"}},
        # differential.setdiffproperty
        {},
    )
    testfile.unlink()
    git_out("commit", "-a", "--message", "C")
    mozphab.main(
        ["submit", "--yes", "--bug", "1", "HEAD~"], config, is_development=True
    )
    log = git_out("log", "--format=%s%n%n%b", "-1")
    expected = """
Bug 1 - C

Differential Revision: http://example.test/D125
"""
    assert log.strip() == expected.strip()
    assert (
        mock.call(
            "differential.creatediff",
            {
                "changes": [
                    {
                        "metadata": {},
                        "oldPath": "X",
                        "currentPath": "X",
                        "awayPaths": [],
                        "oldProperties": {"unix:filemode": "100755"},
                        "newProperties": {},
                        "commitHash": mock.ANY,
                        "type": 3,
                        "fileType": 1,
                        "hunks": [],
                    }
                ],
                "sourceMachine": "http://example.test",
                "sourceControlSystem": "git",
                "sourceControlPath": "/",
                "sourceControlBaseRevision": mock.ANY,
                "creationMethod": "moz-phab-git",
                "lintStatus": "none",
                "unitStatus": "none",
                "repositoryPHID": "PHID-REPO-1",
                "sourcePath": mock.ANY,
                "branch": "HEAD",
            },
        )
        in call_conduit.call_args_list
    ), (
        "The diff should have empty `newProperties` and "
        "`change.hunks` should be an empty list"
    )


def test_submit_create_with_test_plan(
    in_process, config, git_repo_path: pathlib.Path, init_sha
):
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        # ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # user search
        [{"userName": "alice", "phid": "PHID-USER-1"}],
        # differential.creatediff
        {"phid": "PHID-DIFF-1", "diffid": "1"},
        # differential.revision.edit
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        # differential.setdiffproperty
        {},
    )
    (git_repo_path / "X").write_text("a\n")
    git_out("add", ".")
    git_out("commit", "-m", "Bug 1 - test r=alice")

    mozphab.main(
        ["submit", "--yes", "--bug", "1", "--test-plan", "Run the tests", init_sha],
        config,
        is_development=True,
    )

    call_conduit.assert_any_call(
        "differential.revision.edit",
        {
            "transactions": [
                {"type": "title", "value": "Bug 1 - test r=alice"},
                {"type": "summary", "value": ""},
                {"type": "testPlan", "value": "Run the tests"},
                {"type": "reviewers.set", "value": ["PHID-USER-1"]},
                {"type": "bugzilla.bug-id", "value": "1"},
                {"type": "update", "value": "PHID-DIFF-1"},
            ]
        },
    )


def test_submit_create_without_test_plan_sends_no_testPlan_transaction(
    in_process, config, git_repo_path: pathlib.Path, init_sha
):
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        # ping
        {},
        # diffusion.repository.search
        {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]},
        # user search
        [{"userName": "alice", "phid": "PHID-USER-1"}],
        # differential.creatediff
        {"phid": "PHID-DIFF-1", "diffid": "1"},
        # differential.revision.edit
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        # differential.setdiffproperty
        {},
    )
    (git_repo_path / "X").write_text("a\n")
    git_out("add", ".")
    git_out("commit", "-m", "Bug 1 - test r=alice")

    mozphab.main(
        ["submit", "--yes", "--bug", "1", init_sha], config, is_development=True
    )

    revision_edit_calls = [
        args
        for args, _ in call_conduit.call_args_list
        if args[0] == "differential.revision.edit"
    ]
    assert revision_edit_calls, "differential.revision.edit should have been called"
    for _, _call_kwargs in [(c, {}) for c in revision_edit_calls]:
        transactions = revision_edit_calls[0][1]["transactions"]
        assert not any(t["type"] == "testPlan" for t in transactions), (
            "No testPlan transaction should be sent when --test-plan is not used"
        )


def test_submit_update_without_test_plan_preserves_existing(
    in_process, config, git_repo_path: pathlib.Path, init_sha
):
    call_conduit.reset_mock()
    call_conduit.side_effect = conduit_responses(
        {
            "conduit.ping": [{}],
            "diffusion.repository.search": [
                {"data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]}
            ],
            # An existing revision with a test plan.
            "differential.revision.search": [
                {
                    "data": [
                        search_rev(
                            rev=123,
                            reviewers=["PHID-USER-1"],
                            test_plan="Existing plan",
                        )
                    ]
                }
            ],
            "differential.diff.search": [{"data": [search_diff()]}],
            "user.query": [[{"userName": "alice", "phid": "PHID-USER-1"}]],
            "user.whoami": [{"phid": "PHID-USER-1"}],
            "differential.creatediff": [{"phid": "PHID-DIFF-2", "diffid": "2"}],
            "differential.revision.edit": [
                {"object": {"id": "123", "phid": "PHID-DREV-123"}}
            ],
            "differential.setdiffproperty": [{}],
        }
    )
    testfile = git_repo_path / "X"
    testfile.write_text("a\n")
    git_out("add", "X")
    git_out(
        "commit",
        "-m",
        "Bug 1 - test r=alice\n\nDifferential Revision: http://example.test/D123",
    )

    mozphab.main(["submit", "--yes", init_sha], config, is_development=True)

    revision_edit_calls = [
        args
        for args, _ in call_conduit.call_args_list
        if args[0] == "differential.revision.edit"
    ]
    assert revision_edit_calls, "differential.revision.edit should have been called"
    transactions = revision_edit_calls[0][1]["transactions"]
    assert not any(t["type"] == "testPlan" for t in transactions), (
        "No testPlan transaction should be sent when --test-plan is not used, "
        "even if the revision already has a test plan"
    )


def raw_diff(node, *args):
    """Return the patch of `node` as Phabricator's raw diffs have it."""
    return subprocess.check_output(
        ["git", "log", "--no-walk", "--patch", "--unified=5", *args, "--format=", node]
    )


def test_get_patches(git_repo_path: pathlib.Path):
    def commit(message, lines, binary):
        content = "".join(f"{line}\n" for line in lines).encode("latin-1")
        (git_repo_path / "X").write_bytes(content)
        (git_repo_path / "B").write_bytes(binary)
        git_out("add", ".")
        git_out("commit", "--allow-empty", "-m", message)
        return git_out("rev-parse", "HEAD").strip()

    lines = [f"line {i}" for i in range(20)]
    base = commit("Base", lines, b"\0a")

    def stack(parent_edits, child_edits, binary=b"\0a", parent="Parent"):
        """Commit `child_edits` of lines on top of a commit making `parent_edits`."""
        git_out("checkout", "--quiet", "--detach", base)
        edited = list(lines)
        for index, line in parent_edits.items():
            edited[index] = line
        commit(parent, edited, b"\0a")
        for index, line in child_edits.items():
            edited[index] = line
        return commit("Child", edited, binary)

    patched = {15: "patched"}
    original = stack({}, patched, binary=b"\0b")
    submitted = raw_diff(original, "--binary")
    # Rewording or changing the parent elsewhere makes the same changes.
    same = [
        stack({}, patched, binary=b"\0b", parent="Reworded"),
        stack({2: "changed"}, patched, binary=b"\0b"),
    ]
    # Changing a context line doesn't, nor do whitespace, line ending, encoding
    # and binary changes.
    changed = [
        stack({13: "changed"}, patched, binary=b"\0b"),
        stack({}, {15: "patched "}, binary=b"\0b"),
        stack({}, {15: "patched\r"}, binary=b"\0b"),
        stack({}, {15: "patch\xe9"}, binary=b"\0b"),
        stack({}, patched, binary=b"\0c"),
    ]

    # The user's diff config doesn't change the patches.
    git_out("config", "diff.noprefix", "true")
    git_out("config", "diff.suppressBlankEmpty", "true")
    nodes = [original, *same, *changed]
    patches = Git(str(git_repo_path), conduit=ConduitAPI()).get_patches(nodes)
    assert len(set(nodes)) == len(nodes)
    for node in [original, *same]:
        assert same_changes(patches[node], submitted)
    for node in changed:
        assert not same_changes(patches[node], submitted)


def test_get_patches_repeated_context(git_repo_path: pathlib.Path):
    block = [f"line {i}\n" for i in range(12)]

    def commit(edited_block):
        git_out("checkout", "--quiet", "--detach", base)
        blocks = [list(block), list(block)]
        blocks[edited_block][6] = "changed\n"
        (git_repo_path / "X").write_text("".join(blocks[0] + blocks[1]))
        git_out("commit", "-am", "Change")
        return git_out("rev-parse", "HEAD").strip()

    (git_repo_path / "X").write_text("".join(block * 2))
    git_out("add", "X")
    git_out("commit", "-m", "Base")
    base = git_out("rev-parse", "HEAD").strip()
    original = commit(1)
    submitted = raw_diff(original)

    # The context of the change matches both blocks, so changing the first one
    # instead changes what the raw diff would apply.
    moved = commit(0)
    patches = Git(str(git_repo_path), conduit=ConduitAPI()).get_patches(
        [original, moved]
    )
    assert same_changes(patches[original], submitted)
    assert not same_changes(patches[moved], submitted)


def test_get_patches_copy(git_repo_path: pathlib.Path):
    lines = [f"line {i}\n" for i in range(40)]

    def commit(message, edits, copy_edits=None):
        for index, line in edits.items():
            lines[index] = line
        (git_repo_path / "X").write_text("".join(lines))
        if copy_edits is not None:
            copy = list(lines)
            for index, line in copy_edits.items():
                copy[index] = line
            (git_repo_path / "Y").write_text("".join(copy))
        git_out("add", ".")
        git_out("commit", "-m", message)
        return git_out("rev-parse", "HEAD").strip()

    base = commit("Base", {})
    commit("A", {10: "a\n"})
    old_b = commit("B", {30: "b\n"}, copy_edits={5: "y\n"})
    # Phabricator stores Y as a copy of X.
    submitted = raw_diff(old_b, "-M", "-C")

    # Changing A elsewhere in the copied file changes B's changes.
    git_out("reset", "--quiet", "--hard", base)
    lines = [f"line {i}\n" for i in range(40)]
    commit("Changed A", {10: "changed\n"})
    git_out("cherry-pick", old_b)
    new_b = git_out("rev-parse", "HEAD").strip()

    patches = Git(str(git_repo_path), conduit=ConduitAPI()).get_patches([old_b, new_b])
    assert same_changes(patches[old_b], submitted)
    assert not same_changes(patches[new_b], submitted)
