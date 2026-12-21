# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

import dataclasses
import os
import time
from unittest import mock

import pytest

from mozphab import mozphab
from mozphab.exceptions import Error
from mozphab.models import RemoteDiff, Revision

from .conftest import git_out, hg_out, with_stack_graph


@mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
@mock.patch("mozphab.conduit.ConduitAPI.get_diffs")
@mock.patch("mozphab.conduit.ConduitAPI.call")
@mock.patch("builtins.print")
def test_patch_raw(
    m_print,
    m_call_conduit,
    m_get_diffs,
    m_get_revs,
    in_process,
    config,
    hg_repo_path,
    git_repo_path,
):
    def init(path):
        os.chdir(path)
        m_get_revs.return_value = [REV_1]
        m_get_diffs.return_value = {"PHID-DIFF-1": DIFF_1}
        m_get_revs.side_effect = None
        m_call_conduit.side_effect = None

    # `patch --raw` generates different output for hg vs git

    # git tests
    init(git_repo_path)

    m_print.reset_mock()
    m_call_conduit.return_value = PATCH_1_DIFF
    mozphab.main(["patch", "D1", "--raw"], config, is_development=True)
    assert m_print.call_args_list == [mock.call(PATCH_1_DIFF)]

    m_print.reset_mock()
    m_call_conduit.return_value = BIN_PATCH_DIFF
    mozphab.main(["patch", "D1", "--raw"], config, is_development=True)
    assert m_print.call_args_list == [mock.call(BIN_PATCH_DIFF)]

    m_print.reset_mock()
    m_call_conduit.return_value = BIN_PATCH_DIFF
    mozphab.main(["patch", "D1", "--raw"], config, is_development=True)
    assert m_print.call_args_list == [mock.call(BIN_PATCH_DIFF)]

    m_print.reset_mock()
    # Stack: REV_1 (root) -> REV_2 (child). Target is D2.
    rev2_with_graph = with_stack_graph(
        REV_2, {"PHID-REV-2": ["PHID-REV-1"], "PHID-REV-1": []}
    )
    m_get_revs.side_effect = ([rev2_with_graph], [REV_1])
    m_get_diffs.return_value = {"PHID-DIFF-1": DIFF_1, "PHID-DIFF-2": DIFF_2}
    # Use a function-based `side_effect` so parallel downloads get deterministic
    # results regardless of thread execution order.
    m_call_conduit.side_effect = lambda method, args: {
        1: PATCH_1_DIFF,
        2: PATCH_2_DIFF,
    }[args["diffID"]]
    mozphab.main(["patch", "D2", "--raw"], config, is_development=True)
    assert m_print.call_args_list == [mock.call(PATCH_1_DIFF), mock.call(PATCH_2_DIFF)]

    # hg tests
    init(hg_repo_path)

    m_print.reset_mock()
    m_call_conduit.return_value = PATCH_1_DIFF
    mozphab.main(["patch", "D1", "--raw"], config, is_development=True)
    assert m_print.call_args_list == [mock.call(PATCH_1_META + PATCH_1_DIFF)]

    m_print.reset_mock()
    m_call_conduit.return_value = BIN_PATCH_DIFF
    mozphab.main(["patch", "D1", "--raw"], config, is_development=True)
    assert m_print.call_args_list == [mock.call(BIN_PATCH_META + BIN_PATCH_DIFF)]

    m_print.reset_mock()
    m_call_conduit.return_value = BIN_PATCH_DIFF
    mozphab.main(["patch", "D1", "--raw"], config, is_development=True)
    assert m_print.call_args_list == [mock.call(BIN_PATCH_META + BIN_PATCH_DIFF)]

    m_print.reset_mock()
    rev2_with_graph = with_stack_graph(
        REV_2, {"PHID-REV-2": ["PHID-REV-1"], "PHID-REV-1": []}
    )
    m_get_revs.side_effect = ([rev2_with_graph], [REV_1])
    m_get_diffs.return_value = {"PHID-DIFF-1": DIFF_1, "PHID-DIFF-2": DIFF_2}
    m_call_conduit.side_effect = lambda method, args: {
        1: PATCH_1_DIFF,
        2: PATCH_2_DIFF,
    }[args["diffID"]]
    mozphab.main(["patch", "D2", "--raw"], config, is_development=True)
    assert m_print.call_args_list == [
        mock.call(PATCH_1_META + PATCH_1_DIFF),
        mock.call(PATCH_2_META + PATCH_2_DIFF),
    ]


@pytest.mark.parametrize("command", ["patch", "apply"])
@mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
@mock.patch("mozphab.conduit.ConduitAPI.get_diffs")
@mock.patch("mozphab.conduit.ConduitAPI.call")
@mock.patch("builtins.print")
def test_patch_format_patch(
    m_print,
    m_call_conduit,
    m_get_diffs,
    m_get_revs,
    command,
    in_process,
    config,
    hg_repo_path,
    git_repo_path,
    tmp_path,
):
    def init(path):
        os.chdir(path)
        m_get_revs.return_value = [REV_1]
        m_get_diffs.return_value = {"PHID-DIFF-1": DIFF_1}
        m_get_revs.side_effect = None
        m_call_conduit.side_effect = None

    # git: a `git format-patch`-style mailbox that `git am` creates commits from.
    init(git_repo_path)

    m_print.reset_mock()
    m_call_conduit.return_value = PATCH_1_DIFF
    mozphab.main([command, "D1", "--format-patch"], config, is_development=True)
    assert m_print.call_args_list == [mock.call(PATCH_1_MBOX + PATCH_1_DIFF)]

    mbox = tmp_path / "D1.patch"
    mbox.write_text(m_print.call_args[0][0] + "\n", encoding="utf-8")
    git_out("am", str(mbox))
    # `%B` is followed by the newline `log` ends each commit with.
    assert git_out("log", "-1", "--format=%an <%ae>%n%at%n%B") == (
        "user <author@example.com>\n"
        "1547806078\n"
        "title R1\n"
        "\n"
        "ą\n"
        "\n"
        "Differential Revision: http://example.test/D1\n"
        "\n"
    ), "`git am` should recreate the author, date and full commit message."
    assert (git_repo_path / "X").read_text() == "a\n"

    m_print.reset_mock()
    # Stack: REV_1 (root) -> REV_2 (child). Target is D2.
    rev2_with_graph = with_stack_graph(
        REV_2, {"PHID-REV-2": ["PHID-REV-1"], "PHID-REV-1": []}
    )
    m_get_revs.side_effect = ([rev2_with_graph], [REV_1])
    m_get_diffs.return_value = {"PHID-DIFF-1": DIFF_1, "PHID-DIFF-2": DIFF_2}
    m_call_conduit.side_effect = lambda method, args: {
        1: PATCH_1_DIFF,
        2: PATCH_2_DIFF,
    }[args["diffID"]]
    mozphab.main([command, "D2", "--format-patch"], config, is_development=True)
    assert m_print.call_args_list == [
        mock.call(PATCH_1_MBOX + PATCH_1_DIFF),
        mock.call(PATCH_2_MBOX + PATCH_2_DIFF),
    ]

    # hg: the same `hg import`-able changeset patch as `--raw`.
    init(hg_repo_path)

    m_print.reset_mock()
    m_call_conduit.return_value = PATCH_1_DIFF
    mozphab.main([command, "D1", "--format-patch"], config, is_development=True)
    assert m_print.call_args_list == [mock.call(PATCH_1_META + PATCH_1_DIFF)]


@mock.patch("mozphab.mercurial.Mercurial.is_public", return_value=True)
@mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
@mock.patch("mozphab.conduit.ConduitAPI.get_diffs")
@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_patch_no_commit(
    m_call_conduit,
    m_get_diffs,
    m_get_revs,
    m_hg_is_public,
    in_process,
    config,
    hg_repo_path,
):
    m_get_revs.return_value = [REV_1]
    m_get_diffs.return_value = {"PHID-DIFF-1": DIFF_1}
    # Dispatch by method so parallel env checks (`conduit.ping` racing
    # `diffusion.repository.search` from `repo.check_vcs`) don't depend
    # on an ordered list.
    m_call_conduit.side_effect = lambda method, args: {
        "conduit.ping": {},
        "diffusion.repository.search": {
            "data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "hg"}}]
        },
        "differential.getrawdiff": PATCH_1_DIFF,
    }[method]

    mozphab.main(["patch", "D1", "--no-commit"], config, is_development=True)
    assert sorted(os.listdir(str(hg_repo_path))) == [".arcconfig", ".hg", "X"]
    test_file = hg_repo_path / "X"
    assert test_file.read_text() == "a\n"
    result = hg_out("log", "-G")
    assert "@  changeset:   0:" in result
    test_file.unlink()

    m_call_conduit.side_effect = [BIN_PATCH_DIFF]
    mozphab.main(["patch", "D1", "--no-commit"], config, is_development=True)
    assert sorted(os.listdir(str(hg_repo_path))) == [".arcconfig", ".hg", "sample.bin"]
    test_file = hg_repo_path / "sample.bin"
    test_file.unlink()

    rev2_with_graph = with_stack_graph(
        REV_2, {"PHID-REV-2": ["PHID-REV-1"], "PHID-REV-1": []}
    )
    m_get_revs.side_effect = ([rev2_with_graph], [REV_1])
    m_get_diffs.return_value = {"PHID-DIFF-1": DIFF_1, "PHID-DIFF-2": DIFF_2}
    m_call_conduit.side_effect = lambda method, args: {
        1: PATCH_1_DIFF,
        2: PATCH_2_DIFF,
    }[args["diffID"]]
    mozphab.main(["patch", "D2", "--no-commit"], config, is_development=True)
    assert sorted(os.listdir(str(hg_repo_path))) == [".arcconfig", ".hg", "X"]
    test_file = hg_repo_path / "X"
    assert test_file.read_text() == "b\n"
    test_file.unlink()


@mock.patch("mozphab.git.Git.is_public", return_value=True)
@mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
@mock.patch("mozphab.conduit.ConduitAPI.get_diffs")
@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_git_patch_with_commit(
    m_call_conduit,
    m_get_diffs,
    m_get_revs,
    m_git_is_public,
    in_process,
    config,
    git_repo_path,
):
    sha = git_out("rev-parse", "HEAD").rstrip("\n")
    diff_1 = dataclasses.replace(DIFF_1, base_ref=sha)
    m_get_revs.return_value = [REV_1]
    m_get_diffs.return_value = {"PHID-DIFF-1": diff_1}
    m_call_conduit.side_effect = lambda method, args: {
        "conduit.ping": {},
        "diffusion.repository.search": {
            "data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]
        },
        "differential.getrawdiff": PATCH_1_DIFF,
    }[method]

    mozphab.main(["patch", "D1", "--apply-to", "here"], config, is_development=True)
    assert sorted(os.listdir(str(git_repo_path))) == [".arcconfig", ".git", "X"]
    test_file = git_repo_path / "X"
    assert test_file.read_text() == "a\n"
    result = git_out("log", "--all", "--format=[%at] %an <%ae>%n%s %P%n%b")
    assert result.count("[1547806078] user <author@example.com>") == 1
    assert result.count("title R1") == 1
    assert result.count("Differential Revision: http://example.test/D1") == 1
    result = git_out("branch")
    assert "* phab-D1" in result

    time.sleep(1)  # to ensure the patch is applied with a different timestamp
    m_call_conduit.side_effect = [PATCH_1_DIFF]
    mozphab.main(["patch", "D1"], config, is_development=True)
    assert sorted(os.listdir(str(git_repo_path))) == [".arcconfig", ".git", "X"]
    test_file = git_repo_path / "X"
    assert test_file.read_text() == "a\n"
    result = git_out("log", "--all", "--format=[%at] %an <%ae>%n%s %P%n%b")
    assert result.count("[1547806078] user <author@example.com>") == 2
    assert result.count("title R1") == 2
    assert result.count("Differential Revision: http://example.test/D1") == 2
    result = git_out("branch")
    assert "* phab-D1_1" in result
    assert "  phab-D1" in result

    time.sleep(1)
    m_get_revs.return_value = [REV_BIN]
    m_get_diffs.return_value = {"PHID-DIFF-3": diff_1}
    m_call_conduit.side_effect = [BIN_PATCH_DIFF]
    mozphab.main(["patch", "D3"], config, is_development=True)
    assert sorted(os.listdir(str(git_repo_path))) == [
        ".arcconfig",
        ".git",
        "sample.bin",
    ]
    result = git_out("log", "--all", "--format=[%at] %an <%ae>%n%s %P%n%b")
    assert result.count("[1547806078] user <author@example.com>") == 3
    assert result.count("title BIN") == 1
    assert result.count("Differential Revision: http://example.test/D3") == 1
    assert result.count("title R1") == 2
    assert result.count("Differential Revision: http://example.test/D1") == 2
    result = git_out("branch")
    assert "* phab-D3" in result
    assert "  phab-D1_1" in result
    assert "  phab-D1" in result

    time.sleep(1)
    rev2_with_graph = with_stack_graph(
        REV_2, {"PHID-REV-2": ["PHID-REV-1"], "PHID-REV-1": []}
    )
    m_get_revs.side_effect = ([rev2_with_graph], [REV_1])
    m_get_diffs.return_value = {"PHID-DIFF-1": diff_1, "PHID-DIFF-2": DIFF_2}
    m_call_conduit.side_effect = lambda method, args: {
        1: PATCH_1_DIFF,
        2: PATCH_2_DIFF,
    }[args["diffID"]]
    mozphab.main(["patch", "D2"], config, is_development=True)
    assert sorted(os.listdir(str(git_repo_path))) == [".arcconfig", ".git", "X"]
    test_file = git_repo_path / "X"
    assert test_file.read_text() == "b\n"
    result = git_out("log", "--all", "--format=[%at] %an <%ae>%n%s %P%n%b")
    assert result.count("[1547806078] user <author@example.com>") == 5
    assert result.count("title R1") == 3
    assert result.count("Differential Revision: http://example.test/D1") == 3
    assert result.count("Differential Revision: http://example.test/D2") == 1
    assert result.count("title BIN") == 1
    assert result.count("Differential Revision: http://example.test/D3") == 1
    result = git_out("branch")
    assert "* phab-D2" in result
    assert "  phab-D3" in result
    assert "  phab-D1_1" in result
    assert "  phab-D1" in result

    time.sleep(1)
    m_get_revs.side_effect = ([REV_BIN],)
    m_get_diffs.return_value = {"PHID-DIFF-3": diff_1}
    m_call_conduit.side_effect = (PATCH_UTF8,)
    mozphab.main(["patch", "D4"], config, is_development=True)
    path = git_repo_path / "X"
    with path.open(encoding="utf-8") as f:
        line = f.readline().rstrip()

    assert line == "\u0105"


@mock.patch("mozphab.git.prompt")
@mock.patch("mozphab.git.Git.is_public", return_value=True)
@mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
@mock.patch("mozphab.conduit.ConduitAPI.get_diffs")
@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_git_patch_here_no_branch(
    m_call_conduit,
    m_get_diffs,
    m_get_revs,
    m_git_is_public,
    m_prompt,
    in_process,
    config,
    git_repo_path,
):
    """`--apply-to here --no-branch` applies on the current branch, as-is."""
    branch = git_out("rev-parse", "--abbrev-ref", "HEAD").rstrip("\n")
    diff_1 = dataclasses.replace(
        DIFF_1, base_ref=git_out("rev-parse", "HEAD").rstrip("\n")
    )
    m_get_revs.return_value = [REV_1]
    m_get_diffs.return_value = {"PHID-DIFF-1": diff_1}
    m_call_conduit.side_effect = lambda method, args: {
        "conduit.ping": {},
        "diffusion.repository.search": {
            "data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]
        },
        "differential.getrawdiff": PATCH_1_DIFF,
    }[method]

    mozphab.main(
        ["patch", "D1", "--apply-to", "here", "--no-branch"],
        config,
        is_development=True,
    )

    # No detached HEAD, hence nothing to ask about.
    m_prompt.assert_not_called()
    assert branch == git_out("rev-parse", "--abbrev-ref", "HEAD").rstrip("\n")
    assert "title R1" in git_out("log", "-1", "--format=%s")


@pytest.mark.parametrize("stack", [False, True], ids=["single", "partial-stack"])
@pytest.mark.parametrize("no_branch", [False, True], ids=["branch", "no-branch"])
@pytest.mark.parametrize(
    "base_kind", ["public", "missing", "current-unlanded", "current-public"]
)
@mock.patch("mozphab.commands.patch.prompt", return_value="No")
@mock.patch("mozphab.git.Git.is_public", return_value=True)
@mock.patch("mozphab.git.Git.fetch_from_upstream")
@mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
@mock.patch("mozphab.conduit.ConduitAPI.get_diffs")
@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_git_patch_here_without_retry_restores_branch(
    m_call_conduit,
    m_get_diffs,
    m_get_revs,
    m_fetch_from_upstream,
    m_is_public,
    m_prompt,
    in_process,
    config,
    git_repo_path,
    stack,
    no_branch,
    base_kind,
):
    """Restore the original tip when a retry is declined or unnecessary."""
    base = git_out("rev-parse", "HEAD").strip()
    m_get_revs.return_value = [REV_1]
    if stack:
        rev2 = with_stack_graph(REV_2, {"PHID-REV-2": ["PHID-REV-1"], "PHID-REV-1": []})
        m_get_revs.side_effect = ([rev2], [REV_1])
    m_call_conduit.side_effect = lambda method, args: {
        "conduit.ping": {},
        "diffusion.repository.search": {
            "data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "git"}}]
        },
        "differential.getrawdiff": (
            PATCH_2_DIFF.replace("-a", "-missing")
            if args.get("diffID") == 2
            else PATCH_1_DIFF
        ),
    }[method]

    # For a stack D1 creates X successfully, then D2 fails. Otherwise D1
    # fails because X already exists. Both paths must restore the original tip.
    local_file = "local" if stack else "X"
    (git_repo_path / local_file).write_text("local\n")
    git_out("add", local_file)
    git_out("commit", "--message", "local change")
    branch = git_out("symbolic-ref", "--short", "HEAD").strip()
    tip = git_out("rev-parse", "HEAD").strip()

    if base_kind == "missing":
        base = "a" * 40
    elif base_kind in ("current-unlanded", "current-public"):
        base = tip
    m_is_public.return_value = base_kind != "current-unlanded"
    m_get_diffs.return_value = {
        "PHID-DIFF-1": dataclasses.replace(DIFF_1, base_ref=base),
        "PHID-DIFF-2": DIFF_2,
    }

    args = ["patch", "D2" if stack else "D1", "--apply-to", "here"]
    if no_branch:
        args.append("--no-branch")

    with pytest.raises(Error, match="Patch failed to apply"):
        mozphab.main(
            args,
            config,
            is_development=True,
        )

    if base_kind == "current-public":
        m_prompt.assert_not_called()
    else:
        m_prompt.assert_called_once()
    m_fetch_from_upstream.assert_not_called()
    assert git_out("symbolic-ref", "--short", "HEAD").strip() == branch
    assert git_out("rev-parse", "HEAD").strip() == tip
    assert (git_repo_path / local_file).read_text() == "local\n"
    if stack:
        assert not (git_repo_path / "X").exists()
    if not no_branch:
        assert "phab-D" not in git_out("branch", "--list")
    assert not git_out("status", "--porcelain").strip()


@mock.patch("mozphab.mercurial.Mercurial.is_public", return_value=True)
@mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
@mock.patch("mozphab.conduit.ConduitAPI.get_diffs")
@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_hg_patch_with_commit(
    m_call_conduit,
    m_get_diffs,
    m_get_revs,
    m_hg_is_public,
    in_process,
    config,
    hg_repo_path,
):
    m_get_revs.return_value = [REV_1]
    m_get_diffs.return_value = {"PHID-DIFF-1": DIFF_1}
    m_call_conduit.side_effect = lambda method, args: {
        "conduit.ping": {},
        "diffusion.repository.search": {
            "data": [{"phid": "PHID-REPO-1", "fields": {"vcs": "hg"}}]
        },
        "differential.getrawdiff": PATCH_1_DIFF,
    }[method]

    mozphab.main(["patch", "D1", "--apply-to", "here"], config, is_development=True)
    assert sorted(os.listdir(str(hg_repo_path))) == [".arcconfig", ".hg", "X"]
    test_file = hg_repo_path / "X"
    assert test_file.read_text() == "a\n"
    result = hg_out("log", "-G")
    assert "@  changeset:   1:" in result
    assert "|  bookmark:    phab-D1" in result
    assert "|  user:        user <author@example.com>" in result
    assert "|  date:        Fri Jan 18" in result
    assert "|  summary:     title R1" in result
    assert "o  changeset:   0:" in result

    m_call_conduit.side_effect = [BIN_PATCH_DIFF, 67]
    mozphab.main(["patch", "D1"], config, is_development=True)
    assert sorted(os.listdir(str(hg_repo_path))) == [".arcconfig", ".hg", "sample.bin"]
    result = hg_out("log", "-G")
    assert "@  changeset:   2" in result
    assert "|  bookmark:    phab-D1_1" in result
    assert "|  parent:      0" in result
    assert "| o  changeset:   1" in result
    assert "|/   bookmark:    phab-D1" in result

    testfile = hg_repo_path / "unknown"
    testfile.write_text("not added to repository")
    rev2_with_graph = with_stack_graph(
        REV_2, {"PHID-REV-2": ["PHID-REV-1"], "PHID-REV-1": []}
    )
    m_get_revs.side_effect = ([rev2_with_graph], [REV_1])
    m_get_diffs.return_value = {"PHID-DIFF-1": DIFF_1, "PHID-DIFF-2": DIFF_2}
    m_call_conduit.side_effect = lambda method, args: {
        1: PATCH_1_DIFF,
        2: PATCH_2_DIFF,
    }[args["diffID"]]
    mozphab.main(["patch", "D2"], config, is_development=True)
    assert sorted(os.listdir(str(hg_repo_path))) == [
        ".arcconfig",
        ".hg",
        "X",
        "unknown",
    ]
    test_file = hg_repo_path / "X"
    assert test_file.read_text() == "b\n"
    result = hg_out("log", "-G")
    assert "@  changeset:   3:" in result
    assert "|  bookmark:    phab-D2" in result
    assert "|  parent:      1" in result
    assert "|  summary:     title R2" in result
    assert "| o  changeset:   2" in result
    assert "| |  bookmark:    phab-D1_1" in result
    assert "| |  parent:      0" in result
    assert "o |  changeset:   1" in result
    assert "|/   bookmark:    phab-D1" in result

    # Same, but this time request a specific bookmark name.
    rev2_with_graph = with_stack_graph(
        REV_2, {"PHID-REV-2": ["PHID-REV-1"], "PHID-REV-1": []}
    )
    m_get_revs.side_effect = ([rev2_with_graph], [REV_1])
    m_get_diffs.return_value = {"PHID-DIFF-1": DIFF_1, "PHID-DIFF-2": DIFF_2}
    m_call_conduit.side_effect = lambda method, args: {
        1: PATCH_1_DIFF,
        2: PATCH_2_DIFF,
    }[args["diffID"]]
    mozphab.main(["patch", "--name=myfeature", "D2"], config, is_development=True)
    result = hg_out("log", "-G")
    assert "@  changeset:   3:" in result
    assert "|  bookmark:    myfeature" in result
    assert "|  parent:      1" in result
    assert "|  summary:     title R2" in result
    assert "| o  changeset:   2" in result
    assert "| |  bookmark:    phab-D1_1" in result
    assert "| |  parent:      0" in result
    assert "o |  changeset:   1" in result
    assert "|/   bookmark:    phab-D1" in result


REV_1 = Revision.from_conduit(
    {
        "id": 1,
        "phid": "PHID-REV-1",
        "fields": {
            "title": "title R1",
            "summary": "\u0105",
            "diffPHID": "PHID-DIFF-1",
            "stackGraph": {"PHID-REV-1": []},
            "status": {"value": "needs-review"},
        },
    }
)

REV_2 = Revision.from_conduit(
    {
        "id": 2,
        "phid": "PHID-REV-2",
        "fields": {
            "title": "title R2",
            "summary": "\u0105",
            "diffPHID": "PHID-DIFF-2",
            "stackGraph": {"PHID-REV-2": []},
            "status": {"value": "needs-review"},
        },
    }
)

REV_BIN = Revision.from_conduit(
    {
        "id": 3,
        "phid": "PHID-REV-3",
        "fields": {
            "title": "title BIN",
            "summary": "\u0105",
            "diffPHID": "PHID-DIFF-3",
            "stackGraph": {"PHID-REV-3": []},
            "status": {"value": "needs-review"},
        },
    }
)
ATTACHMENTS = {
    "commits": {
        "commits": [
            {"author": {"name": "user", "email": "author@example.com", "epoch": None}}
        ]
    }
}

DIFF_1 = RemoteDiff.from_conduit(
    {
        "fields": {
            "dateCreated": 1547806078,
            "refs": [{"identifier": "0", "type": "base"}],
        },
        "id": 1,
        "phid": "PHID-DIFF-1",
        "attachments": ATTACHMENTS,
    }
)

DIFF_2 = RemoteDiff.from_conduit(
    {
        "fields": {"dateCreated": 1547806078},
        "id": 2,
        "phid": "PHID-DIFF-2",
        "attachments": ATTACHMENTS,
    }
)

PATCH_1_META = """\
# HG changeset patch
# User user <author@example.com>
# Date 1547806078 0
title R1

ą

Differential Revision: http://example.test/D1
"""
PATCH_1_MBOX = """\
From 0000000000000000000000000000000000000000 Mon Sep 17 00:00:00 2001
From: user <author@example.com>
Date: Fri, 18 Jan 2019 10:07:58 -0000
Subject: [PATCH] title R1

ą

Differential Revision: http://example.test/D1

---
"""
PATCH_1_DIFF = """\
diff --git a/X b/X
new file mode 100644
--- /dev/null
+++ b/X
@@ -0,0 +1 @@
+a

"""

PATCH_2_META = """\
# HG changeset patch
# User user <author@example.com>
# Date 1547806078 0
title R2

ą

Differential Revision: http://example.test/D2
"""
PATCH_2_MBOX = """\
From 0000000000000000000000000000000000000000 Mon Sep 17 00:00:00 2001
From: user <author@example.com>
Date: Fri, 18 Jan 2019 10:07:58 -0000
Subject: [PATCH] title R2

ą

Differential Revision: http://example.test/D2

---
"""
PATCH_2_DIFF = """\
diff --git a/X b/X
--- a/X
+++ b/X
@@ -1 +1 @@
-a
+b

"""

PATCH_UTF8 = """\
diff --git a/X b/X
new file mode 100644
--- /dev/null
+++ b/X
@@ -0,0 +1 @@
+\u0105

"""

BIN_PATCH_META = """\
# HG changeset patch
# User user <author@example.com>
# Date 1547806078 0
title R1

ą

Differential Revision: http://example.test/D1
"""
BIN_PATCH_DIFF = """\
diff --git a/sample.bin b/sample.bin
new file mode 100644
index 0000000000000000000000000000000000000000..ea9bc1d9ecfd0d99001e388c9b70dd588b1ba265
GIT binary patch
literal 3072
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
O!n%`!v-e$`d$Yhe6Zzr*

literal 0
Hc$@<O00001


"""
