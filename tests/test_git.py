# coding=utf-8
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

import logging
from pathlib import Path
from unittest import mock

import pytest
from callee import Contains

from mozphab import environment, exceptions, mozphab
from mozphab.commits import Commit
from mozphab.models import PhabricatorRepository
from mozphab.repository import (
    PatchAttempt,
    PatchRefs,
    RepositoryOptions,
    StackSelection,
)

from .conftest import create_temp_fn


@pytest.mark.parametrize(
    "revisions, expected",
    (
        (
            [
                "a1b2c3d4e5f6g7h8i9j0aabbccddeeff00112233",  # oldest unpublished
                "b1c2d3e4f5g6h7i8j9k0aabbccddeeff00112234",
                "c1d2e3f4g5h6i7j8k9l0aabbccddeeff00112235",  # newest unpublished
                "-1234567890abcdef1234567890abcdef12345678",  # last published commit
            ],
            "c1d2e3f4g5h6i7j8k9l0aabbccddeeff00112235",
        ),
        (["-abcdef1234567890abcdef1234567890abcdef12"], None),
        ([], None),
    ),
)
@mock.patch("mozphab.git.Git.git_out")
def test_first_unpublished(m_git_git_out, git, revisions, expected):
    m_git_git_out.return_value = revisions

    result = git.get_first_unpublished_node()
    assert result == expected, "Incorrect first unpublished node detected."


@mock.patch("mozphab.git.Git.git_out")
def test_get_public_base_node(m_git_out, git):
    git.options = RepositoryOptions(upstream=("origin",))
    m_git_out.return_value = []
    assert git.get_public_base_node("public") is None

    m_git_out.return_value = ["draft", "-public-parent"]
    assert git.get_public_base_node("draft-parent") == "public-parent"

    m_git_out.return_value = ["draft-a", "draft-b"]
    assert git.get_public_base_node("no-public") is None


@mock.patch("mozphab.git.config")
@mock.patch("mozphab.git.Git.git_out")
def test_get_base_remotes_with_git_remote(mock_git_out, mock_config, git):
    mock_config.git_remote = ["custom"]
    mock_git_out.return_value = ["origin", "upstream"]

    remotes = git.get_base_remotes()
    assert remotes == ["custom"], (
        "`git_remote` config option should override any found remotes."
    )
    mock_git_out.assert_not_called()


@mock.patch("mozphab.git.config")
@mock.patch("mozphab.git.Git.git_out")
def test_get_base_remotes_with_remote_arg(mock_git_out, mock_config, git):
    mock_config.git_remote = ["origin"]
    git.options = RepositoryOptions(upstream=("custom",))

    remotes = git.get_base_remotes()
    assert remotes == ["custom"], "--upstream arg should take priority."
    mock_git_out.assert_not_called()


@mock.patch("mozphab.git.config")
@mock.patch("mozphab.git.Git.git_out")
def test_get_base_remotes_single(
    mock_git_out, mock_config, git, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.INFO)
    mock_config.git_remote = []
    mock_git_out.return_value = ["onlyremote"]

    remotes = git.get_base_remotes()

    assert remotes == ["onlyremote"], (
        "Single remote in the repo should be returned as the base."
    )
    assert caplog.messages == ["Using the only available remote: onlyremote"]


@mock.patch("mozphab.git.config")
@mock.patch("mozphab.git.Git.git_out")
def test_get_base_remotes_with_origin(
    mock_git_out, mock_config, git, caplog: pytest.LogCaptureFixture
):
    mock_config.git_remote = []
    mock_git_out.return_value = ["upstream", "origin", "custom"]

    remotes = git.get_base_remotes()

    assert remotes == ["origin"], (
        "`origin` should be returned when multiple remotes are found."
    )
    assert caplog.messages == [Contains("Defaulting to 'origin'")]


@mock.patch("mozphab.git.config")
@mock.patch("mozphab.git.Git.git_out")
def test_get_base_remotes_multiple_without_origin(
    mock_git_out, mock_config, git, caplog: pytest.LogCaptureFixture
):
    mock_config.git_remote = []
    mock_git_out.return_value = ["upstream", "custom"]

    remotes = git.get_base_remotes()

    assert remotes == [
        "upstream",
        "custom",
    ], "All remotes should be returned when multiple remotes found without `origin`."
    assert caplog.messages == [
        Contains("Multiple remotes found, and no `origin` present.")
    ]


@mock.patch("mozphab.git.config")
@mock.patch("mozphab.git.Git.git_out")
def test_get_base_remotes_is_cached(
    mock_git_out, mock_config, git, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.INFO)
    mock_config.git_remote = []
    mock_git_out.return_value = ["onlyremote"]

    remotes = git.get_base_remotes()
    remotes.append("mutated")

    assert git.get_base_remotes() == ["onlyremote"], (
        "Mutating the returned list shouldn't corrupt the cached value."
    )
    assert mock_git_out.call_count == 1, "Remotes should only be looked up once."
    assert caplog.messages == ["Using the only available remote: onlyremote"], (
        "The remote selection should only be logged once."
    )


@mock.patch("mozphab.git.Git.get_base_remotes")
def test_get_base_remote_args_with_result(mock_get_base_remotes, git):
    mock_get_base_remotes.return_value = ["origin", "custom"]
    remote_args = git.get_base_remote_args()
    assert remote_args == ["--remotes=origin", "--remotes=custom"]


@mock.patch("mozphab.git.Git.get_base_remotes")
def test_get_base_remote_args_empty(mock_get_base_remotes, git):
    mock_get_base_remotes.return_value = []
    remote_args = git.get_base_remote_args()
    assert remote_args == ["--remotes"]


@mock.patch("mozphab.git.Git.git_out")
@mock.patch("mozphab.git.Git.get_base_remote_args")
def test_is_public(mock_get_base_remote_args, m_git_out, git):
    mock_get_base_remote_args.return_value = ["--remotes=origin"]

    m_git_out.return_value = []
    assert git.is_public("sha111") is True

    m_git_out.return_value = ["sha111"]
    assert git.is_public("sha111") is False

    m_git_out.assert_called_with(
        ["rev-list", "-1", "sha111", "--not", "--remotes=origin"]
    )


@mock.patch("mozphab.git.Git.git_out_text")
@mock.patch("mozphab.git.Git.get_base_remote_args")
def test_get_latest_landing_node(mock_get_base_remote_args, m_git_out_text, git):
    mock_get_base_remote_args.return_value = ["--remotes=origin"]

    m_git_out_text.return_value = "sha222"
    assert git.get_latest_landing_node() == "sha222"
    m_git_out_text.assert_called_with(
        [
            "log",
            "--remotes=origin",
            "-1",
            "-E",
            "--grep",
            r"^Merge autoland to mozilla-central",
            "--grep",
            r"^Merge firefox-autoland to firefox-main",
            "--format=%H",
        ]
    )

    m_git_out_text.return_value = ""
    assert git.get_latest_landing_node() is None


@mock.patch("mozphab.git.Git.git_out_text")
@mock.patch("mozphab.git.Git.get_base_remote_args")
def test_get_latest_landing_node_before(mock_get_base_remote_args, m_git_out_text, git):
    mock_get_base_remote_args.return_value = ["--remotes=origin"]
    m_git_out_text.return_value = "sha222"

    assert git.get_latest_landing_node(before=1547806078) == "sha222"
    m_git_out_text.assert_called_with(
        [
            "log",
            "--remotes=origin",
            "--before=@1547806078",
            "-1",
            "-E",
            "--grep",
            r"^Merge autoland to mozilla-central",
            "--grep",
            r"^Merge firefox-autoland to firefox-main",
            "--format=%H",
        ]
    )


@mock.patch("mozphab.git.Git.git_out")
def test_branches_to_rebase(m_git_git_out, git):
    git_find = git.find_branches_to_rebase

    # No branch returned - not a real case - we don't work without branches
    m_git_git_out.return_value = []
    assert git_find([Commit(orig_node="_aaa", node="aaa")]) == {}

    # No amend, no branches to rebase
    m_git_git_out.return_value = ["branch"]
    assert git_find([Commit(orig_node="aaa", node="aaa")]) == {}

    # One commit, one branch
    m_git_git_out.return_value = ["branch"]
    assert git_find([Commit(orig_node="_aaa", node="aaa")]) == {
        "branch": ["aaa", "_aaa"]
    }

    # Two commits one branch
    m_git_git_out.return_value = ["branch"]
    assert git_find(
        [Commit(orig_node="_aaa", node="aaa"), Commit(orig_node="_bbb", node="bbb")]
    ) == {"branch": ["bbb", "_bbb"]}

    # Two branches one commit
    # ... (branch1)
    # | ... (branch2)
    # |/
    # * aaa
    # More realistic output from the git command
    m_git_git_out.return_value = ["*  branch1", "  branch2"]
    assert git_find([Commit(orig_node="_aaa", node="aaa")]) == {
        "branch1": ["aaa", "_aaa"],
        "branch2": ["aaa", "_aaa"],
    }

    # ... (branch1)
    # | * bbb (branch2)
    # |/
    # * aaa
    m_git_git_out.side_effect = (["branch1", "branch2"], ["branch2"])
    assert git_find(
        [Commit(orig_node="_aaa", node="aaa"), Commit(orig_node="_bbb", node="bbb")]
    ) == {"branch1": ["aaa", "_aaa"], "branch2": ["bbb", "_bbb"]}

    # * ... (master)
    # | * ... (feature1)
    # | | * ... (feature2)
    # | |/
    # |/|
    # | | * ddd (feature1_1)
    # | |/
    # | * ccc
    # |/
    # * bbb
    # * aaa

    m_git_git_out.side_effect = (
        ["master", "feature1", "feature1_1", "feature2"],  # aaa
        ["master", "feature1", "feature1_1", "feature2"],  # bbb
        ["feature1", "feature1_1"],  # ccc
        ["feature1_1"],  # ddd
    )
    assert git_find(
        [
            Commit(orig_node="_aaa", node="aaa"),
            Commit(orig_node="_bbb", node="bbb"),
            Commit(orig_node="_ccc", node="ccc"),
            Commit(orig_node="_ddd", node="ddd"),
        ]
    ) == {
        "master": ["bbb", "_bbb"],
        "feature1": ["ccc", "_ccc"],
        "feature2": ["bbb", "_bbb"],
        "feature1_1": ["ddd", "_ddd"],
    }


def test_get_direct_children(git):
    get_children = git.get_direct_children
    rev_list = ["aaa bbb ccc", "bbb", "ccc ddd"]
    assert get_children("aaa", rev_list) == ["bbb", "ccc"]
    assert get_children("bbb", rev_list) == []
    assert get_children("ccc", rev_list) == ["ddd"]
    assert get_children("xxx", rev_list) == []


def test_is_child(git):
    is_child = git.is_child
    # * ccc
    # * bbb
    # * aaa
    nodes = ["ccc", "bbb ccc", "aaa bbb"]
    assert is_child("aaa", "bbb", nodes)
    assert is_child("aaa", "ccc", nodes)
    assert is_child("bbb", "ccc", nodes)
    assert not is_child("bbb", "aaa", nodes)
    assert not is_child("aaa", "aaa", nodes)
    assert not is_child("bbb", "bbb", nodes)
    assert not is_child("ccc", "ccc", nodes)

    # * ddd
    # | * ccc
    # | | * eee
    # | |/
    # | * bbb
    # |/
    # * aaa
    nodes = ["ddd", "ccc", "eee", "bbb ccc eee", "aaa bbb ddd"]
    assert is_child("aaa", "bbb", nodes)
    assert is_child("aaa", "ccc", nodes)
    assert is_child("aaa", "ddd", nodes)
    assert is_child("aaa", "eee", nodes)
    assert is_child("bbb", "ccc", nodes)
    assert is_child("bbb", "eee", nodes)
    assert not is_child("bbb", "ddd", nodes)
    assert not is_child("ccc", "ddd", nodes)


@mock.patch("mozphab.git.Git.get_first_unpublished_node")
def test_select_stack(m_git_get_first, git):
    git.select_stack(StackSelection(start_rev="start"))
    assert git.revset == ("start", "."), "An explicit start should be exclusive."

    m_git_get_first.return_value = "aaa"
    git.select_stack(StackSelection())
    m_git_get_first.assert_called_once()
    assert git.revset == (
        "aaa^",
        ".",
    ), "The detected start should be included in the range."

    m_git_get_first.reset_mock()
    git.select_stack(StackSelection(start_rev="bbb", end_rev="ccc"))
    m_git_get_first.assert_not_called()
    assert git.revset == ("bbb", "ccc"), "The range should be used as given."

    git.select_stack(StackSelection(single=True))
    m_git_get_first.assert_not_called()
    assert git.revset == ("HEAD^", "HEAD"), "`--single` should select `HEAD`."

    git.select_stack(StackSelection(start_rev="start", single=True))
    m_git_get_first.assert_not_called()
    assert git.revset == (
        "start^",
        "start",
    ), "`--single` with a start should select the start."

    git.revset = None
    m_git_get_first.return_value = None
    git.select_stack(StackSelection())
    assert git.revset is None, "No range should be set without unpublished commits."


@mock.patch("mozphab.mozphab.config")
@mock.patch("mozphab.gitcommand.parse_config")
@mock.patch("mozphab.git.Git.get_first_unpublished_node")
@mock.patch("mozphab.git.Git.git_out")
def test_configure(m_git_git_out, m_git_get_first, m_parse_config, m_config, git):
    def configure(safe_mode=False):
        git.options = RepositoryOptions(safe_mode=safe_mode)
        git.configure()

    with pytest.raises(exceptions.Error):
        configure()

    git.git.command = ["git"]
    m_parse_config.return_value = {"user.email": "email"}
    configure()
    assert git.git.command == ["git"]
    m_git_get_first.assert_not_called()

    m_parse_config.return_value = {
        "user.email": "email",
        "user.name": "name",
        "cinnabar.helper": "string",
    }
    configure()
    assert git.git.command == ["git"]
    assert git.git.extensions == ["cinnabar"]

    safe_options = (
        ["git"]
        + ["-c", "user.email=email"]
        + ["-c", "user.name=name"]
        + ["-c", "cinnabar.helper=string"]
    )
    configure(safe_mode=True)
    assert safe_options == git.git.command
    assert git.git.env["HOME"] == ""
    assert git.git.env["XDG_CONFIG_HOME"] == ""


@mock.patch("mozphab.git.Git.git_out")
def test_worktree_clean(m_git_out, git):
    m_git_out.return_value = ""
    assert git.is_worktree_clean()

    m_git_out.return_value = ["xxx"]
    assert not git.is_worktree_clean()

    m_git_out.return_value = ["?? one", "?? two"]
    assert git.is_worktree_clean()

    m_git_out.return_value = ["?? one", "?? two", " M xxx"]
    assert not git.is_worktree_clean()


@mock.patch("mozphab.git.Git.git_call")
def test_commit(m_git, git):
    git.commit("some body")
    m_git.assert_called_once()

    m_git.reset_mock()
    git.commit("some body", "user")
    m_git.assert_called_once()


@mock.patch("mozphab.git.Git._hg_to_git")
@mock.patch("mozphab.git.Git.is_node")
@mock.patch("mozphab.git.Git.phab_vcs")
def test_check_node(m_phab_vcs, m_git_is_node, m_hg2git, git):
    node = "aabbcc"
    mozphab.conduit.set_repo(git)
    assert node == git.check_node(node)

    git.cached_phab_vcs = "hg"
    git.git.cinnabar_installed = False
    m_git_is_node.return_value = False
    with pytest.raises(exceptions.NotFoundError) as e:
        git.check_node(node)
    assert "Cinnabar extension not enabled" in str(e.value)

    git.git.cinnabar_installed = True
    m_hg2git.return_value = "0" * 40
    with pytest.raises(exceptions.NotFoundError) as e:
        git.check_node(node)
    assert "Mercurial SHA1 not found" in str(e.value)

    m_hg2git.return_value = "git_aabbcc"
    with pytest.raises(exceptions.NotFoundError) as e:
        git.check_node(node)
    assert "Mercurial SHA1 detected, but commit not found" in str(e.value)

    m_git_is_node.side_effect = (False, True)
    assert git.check_node(node) == "git_aabbcc"


@mock.patch("mozphab.git.Git.get_current_node")
@mock.patch("mozphab.git.Git._revparse")
@mock.patch("mozphab.git.Git._is_detached_head")
@mock.patch("mozphab.git.Git.git_out")
@mock.patch("mozphab.git.Git.checkout")
@mock.patch("mozphab.git.Git.git_call")
@mock.patch("mozphab.git.prompt")
def test_before_patch(
    m_prompt,
    m_git,
    m_checkout,
    m_git_out,
    m_is_detached_head,
    m_revparse,
    m_get_current_node,
    git,
    caplog: pytest.LogCaptureFixture,
):
    m_is_detached_head.return_value = False
    m_revparse.side_effect = lambda node: node
    m_get_current_node.return_value = "current_sha"

    m_git_out.side_effect = (["  branch"],)
    assert git.before_patch(
        "sha1", PatchRefs(create_branch=True), name="branch"
    ) == PatchAttempt("sha1", branch="branch_1"), (
        "The attempt should record the branch created for the patches."
    )
    m_checkout.assert_called_with("sha1")
    m_git.assert_called_with(["checkout", "-q", "-b", "branch_1"])

    m_git.reset_mock()
    m_git_out.reset_mock()
    m_checkout.reset_mock()

    m_checkout.reset_mock()
    m_git_out.side_effect = ("the branch name is not here",)
    git.before_patch(None, PatchRefs(create_branch=True), name="branchname")
    m_checkout.assert_not_called()

    m_git.reset_mock()
    m_checkout.reset_mock()
    git.before_patch("abcdef", PatchRefs(create_branch=True))
    m_checkout.assert_called_once_with("abcdef")
    m_git.assert_not_called()

    m_git.reset_mock()
    m_checkout.reset_mock()
    caplog.clear()
    git.before_patch("abcdef", PatchRefs(), name="name", assume_yes=True)
    m_checkout.assert_called_once()
    m_git.assert_not_called()
    assert Contains("git checkout -b") in caplog.messages

    m_git.reset_mock()
    m_checkout.reset_mock()
    caplog.clear()
    git.before_patch("abcdef", PatchRefs(), name="name")
    m_checkout.assert_called_once()
    m_git.assert_not_called()
    m_prompt.assert_called_once()
    assert Contains("git checkout -b") in caplog.messages

    # HEAD is already detached, eg. when applying at another base after a
    # failed attempt: there's nothing left to ask about.
    m_prompt.reset_mock()
    m_is_detached_head.return_value = True
    git.before_patch("abcdef", PatchRefs(), name="name")
    m_prompt.assert_not_called()
    m_is_detached_head.return_value = False

    m_prompt.return_value = "No"
    with pytest.raises(SystemExit):
        git.before_patch("abcdef", PatchRefs(), name="name")

    # The target is already checked out (eg. `--apply-to here`): checking it
    # out again would only detach HEAD from the branch it's on.
    m_prompt.reset_mock()
    m_checkout.reset_mock()
    caplog.clear()
    git.before_patch("current_sha", PatchRefs(), name="name")
    m_checkout.assert_not_called()
    m_prompt.assert_not_called()
    assert Contains("git checkout -b") not in caplog.messages

    # Same, but HEAD is already detached: the commits still end up on a
    # detached HEAD, so the hint about retaining them is still relevant.
    caplog.clear()
    m_is_detached_head.return_value = True
    git.before_patch("current_sha", PatchRefs(), name="name")
    m_prompt.assert_not_called()
    assert Contains("git checkout -b") in caplog.messages
    m_is_detached_head.return_value = False


@mock.patch("mozphab.git.Git.git_call")
@mock.patch("mozphab.git.Git.checkout")
def test_discard_patch_attempt(m_checkout, m_git_call, git):
    # Without a branch of our own the commits may have advanced the branch
    # HEAD is on, so reset it before detaching at `node`.
    git.discard_patch_attempt(PatchAttempt("sha111"))
    m_git_call.assert_called_once_with(["reset", "--hard", "--quiet", "sha111"])
    m_checkout.assert_called_once_with("sha111")

    m_git_call.reset_mock()
    m_checkout.reset_mock()
    git.discard_patch_attempt(PatchAttempt("sha111", branch="phab-D1"))
    m_checkout.assert_called_once_with("sha111")
    m_git_call.assert_called_once_with(["branch", "--delete", "--force", "phab-D1"])


@mock.patch("mozphab.git.Git.git_call")
def test_abort_rebase(m_git_call, git):
    # A rebase that never started leaves nothing to abort.
    m_git_call.side_effect = exceptions.CommandError("no rebase in progress")
    git.abort_rebase()
    m_git_call.assert_called_once_with(["rebase", "--abort"])


@mock.patch("mozphab.git.temporary_binary_file")
@mock.patch("mozphab.git.Git.git_call")
@mock.patch("mozphab.git.Git.commit")
def test_apply_patch(m_commit, m_git, m_temp_fn, git):
    m_temp_fn.return_value = create_temp_fn("filename")
    git.apply_patch("diff", "commit message", "user", 1)
    m_git.assert_called_once_with(["apply", "--index", "filename"])
    m_commit.assert_called_with("commit message", "user", 1)
    m_temp_fn.assert_called_once_with(b"diff")


@mock.patch("mozphab.git.Git.git_out_text")
def test_is_node(m_git_out, git):
    m_git_out.return_value = "commit"
    assert git.is_node("aaa")

    m_git_out.return_value = "something else"
    assert not git.is_node("aaa")

    m_git_out.side_effect = exceptions.CommandError
    assert not git.is_node("aaa")


@mock.patch("mozphab.git.Git.git_out")
def test_is_descendant(m_git_out, git):
    git.revset = ("abc", "def")

    m_git_out.return_value = ""
    assert git.is_descendant("aabbcc") is True, (
        "Call to merge-base with 0 return code should indicate node is a descendant."
    )

    m_git_out.side_effect = exceptions.CommandError("", 1)
    assert git.is_descendant("aabbcc") is False, (
        "Call to merge-base with 1 return code should indicated node is not descendant."
    )

    m_git_out.side_effect = exceptions.CommandError("test", 255)
    with pytest.raises(exceptions.CommandError) as e:
        git.is_descendant("aabbcc")

    assert e.value.status == 255, (
        "Original command exception was not raised to the caller."
    )
    assert str(e.value) == "test", "The original error message should be preserved."


@mock.patch("mozphab.gitcommand.which")
@mock.patch("mozphab.gitcommand.GitCommand.output_text")
@mock.patch("mozphab.gitcommand.GitCommand.output")
def test_is_cinnabar_installed(m_git_out, m_git_out_text, m_which, git, tmp_path):
    def _without_str(calls):
        # Debuggers call __str__ on mocked functions, strip them
        return [c for c in calls if c[0] != "__str__"]

    # cinnabar installed as visible external command
    m_git_out.return_value = ["External commands", "   cinnabar", "   revise"]
    assert git.is_cinnabar_installed
    m_git_out.assert_called_once_with(["help", "--all"])

    # cached request (primed by 'cinnabar installed' test)
    m_git_out.reset_mock()
    m_git_out.return_value = ["External commands", "   cinnabar", "   revise"]
    assert git.is_cinnabar_installed
    m_git_out.assert_not_called()

    # create a fake cinnabar in exec-path for git to find
    cinnabar = Path(tmp_path) / "git-cinnabar"
    cinnabar.write_text("")
    cinnabar.chmod(0o755)

    # cinnabar installed in exec-path
    m_git_out.reset_mock()
    m_git_out.return_value = ["External commands", "   revise"]
    m_git_out_text.return_value = str(tmp_path)
    git.git.cinnabar_installed = None
    assert git.is_cinnabar_installed
    assert _without_str(m_git_out.mock_calls) == [mock.call(["help", "--all"])]
    m_git_out_text.assert_called_once_with(["--exec-path"])

    # remove cinnabar from exec-path so we fall back to looking on the path
    cinnabar.unlink()

    # cinnabar installed somewhere on path
    m_git_out.reset_mock()
    m_git_out.return_value = ["External commands", "   revise"]
    m_which.return_value = str(cinnabar)
    git.git.cinnabar_installed = None
    assert git.is_cinnabar_installed
    assert _without_str(m_git_out.mock_calls) == [mock.call(["help", "--all"])]

    # cinnabar not installed
    m_git_out.reset_mock()
    m_git_out.return_value = ["External commands", "   revise"]
    m_which.return_value = None
    git.git.cinnabar_installed = None
    assert not git.is_cinnabar_installed
    assert _without_str(m_git_out.mock_calls) == [mock.call(["help", "--all"])]


@mock.patch("mozphab.git.Git.git_out_text")
def test_unicode_in_windows_env(m_git_out, git, monkeypatch):
    monkeypatch.setattr(environment, "IS_WINDOWS", True)
    git.commit_tree("parent", "tree_hash", "message", "ćwikła", "ćwikła", "date")
    m_git_out.assert_called_once_with(
        ["commit-tree", "-p", "parent", "-F", mock.ANY, "tree_hash"],
        extra_env={
            "GIT_AUTHOR_NAME": "ćwikła",
            "GIT_AUTHOR_EMAIL": "ćwikła",
            "GIT_AUTHOR_DATE": "date",
        },
    )


def test_check_vcs(git):
    assert git.check_vcs()

    git.git.cinnabar_installed = True
    git.cached_phab_vcs = "hg"
    assert git.check_vcs()

    git.git.cinnabar_installed = False

    # This just produces a warning now.
    # See bug 1963878.
    git.check_vcs()


@mock.patch("mozphab.git.Git.get_commits_info")
@mock.patch("mozphab.git.Git.git_get_children")
@mock.patch("mozphab.git.Git.is_child")
def test_commit_stack_single(_1, _2, _3, git):
    git.get_commits_info.return_value = [
        """\
Tue, 22 Jan 2019 13:42:48 +0000
Conduit User
conduit@mozilla.bugs
4912923
b18312ffe929d3482f1d7b1e9716a1885c7a61b8
aaa000aaa000aaa000aaa000aaa000aaa000aaa0
title

description
"""
    ]
    git.revset = ["HEAD^", "HEAD"]
    git.commit_stack(single=True)
    git.git_get_children.assert_not_called()
    git.is_child.assert_not_called()


@pytest.mark.parametrize(
    "current_message,amended",
    (
        ("title\n\ndescription", False),
        ("title\n\nold description", True),
        ("title", True),
    ),
)
@mock.patch("mozphab.git.Git.commit_tree")
@mock.patch("mozphab.git.Git.git_out_text")
def test_amend_commit_skips_unchanged_message(
    m_git_out_text, m_commit_tree, git, current_message, amended
):
    m_git_out_text.return_value = current_message
    commit = Commit(
        name="abc",
        node="abcdef",
        title="title",
        body="description",
        parent="parent",
        tree_hash="tree",
        author_name="Conduit User",
        author_email="conduit@mozilla.bugs",
        author_date="Tue, 22 Jan 2019 13:42:48 +0000",
    )

    git.amend_commit(commit, [commit])

    m_git_out_text.assert_called_once_with(
        ["show", "-s", "--format=%s%n%n%b", "abcdef"]
    )
    assert m_commit_tree.called == amended
    if amended:
        assert m_commit_tree.call_args.args[2] == "title\n\ndescription"


@pytest.mark.parametrize(
    "description,expected_message",
    (
        ("title\n\ndescription\n", "title\n\ndescription"),
        ("title\n", "title"),
    ),
)
@mock.patch("mozphab.git.Git.git_call")
@mock.patch("mozphab.git.Git.commit_tree")
@mock.patch("mozphab.git.Git.get_commits_info")
def test_rebase_branch_keeps_commit_message(
    m_get_commits_info, m_commit_tree, m_git_call, git, description, expected_message
):
    m_get_commits_info.return_value = [
        """\
Tue, 22 Jan 2019 13:42:48 +0000
Conduit User
conduit@mozilla.bugs
4912923
b18312ffe929d3482f1d7b1e9716a1885c7a61b8
aaa000aaa000aaa000aaa000aaa000aaa000aaa0
"""
        + description
    ]
    m_commit_tree.return_value = "new_node"

    git.rebase_branch("refs/heads/topic", "new_base", "upstream")

    m_commit_tree.assert_called_once_with(
        "new_base",
        "b18312ffe929d3482f1d7b1e9716a1885c7a61b8",
        expected_message,
        "Conduit User",
        "conduit@mozilla.bugs",
        "Tue, 22 Jan 2019 13:42:48 +0000",
    )
    m_git_call.assert_called_once_with(["update-ref", "refs/heads/topic", "new_node"])


@pytest.mark.parametrize(
    "cinnabar_required,remotes,unified_head",
    (
        (True, ["origin"], "remotes/origin/bookmarks/beta"),
        (False, ["origin"], "remotes/origin/beta"),
        (True, ["origin", "upstream"], "remotes/origin/bookmarks/beta"),
        (False, ["origin", "upstream"], "remotes/origin/beta"),
        (True, ["upstream"], "remotes/upstream/bookmarks/beta"),
        (False, ["upstream"], "remotes/upstream/beta"),
    ),
)
@mock.patch("mozphab.git.Git.is_node")
@mock.patch("mozphab.git.Git.is_cinnabar_required", new_callable=mock.PropertyMock)
@mock.patch("mozphab.git.Git.get_base_remotes")
def test_git_get_repo_head_branch(
    m_get_base_remotes,
    m_is_cinnabar_required,
    m_is_node,
    git,
    cinnabar_required,
    remotes,
    unified_head,
):
    m_get_base_remotes.return_value = remotes
    m_is_cinnabar_required.return_value = cinnabar_required

    # If head is not a node in the repo, raise `ValueError`.
    repository = PhabricatorRepository(phid="PHID-REPO-1", default_branch="beta")
    m_is_node.return_value = False
    assert git.get_repo_head_branch(repository) is None, (
        "No found heads should have returned `None`."
    )

    # If head is a node in the repo, should map to a remote branch.
    m_is_node.return_value = True
    assert git.get_repo_head_branch(repository) == unified_head, (
        "beta did not correctly map to a branch"
    )


@mock.patch("mozphab.git.Git._get_current_head")
def test_is_head_on_branch(m_get_current_head, git):
    m_get_current_head.return_value = "branch"
    assert git.is_head_on_branch("branch") is True
    assert git.is_head_on_branch("other") is False

    # A detached HEAD makes `git symbolic-ref HEAD` fail, and an
    # unexpected ref shape makes the `refs/heads/` split fail. Both mean
    # "HEAD isn't on that branch", so the caller restores explicitly.
    m_get_current_head.side_effect = exceptions.CommandError("detached HEAD")
    assert git.is_head_on_branch("branch") is False

    m_get_current_head.side_effect = IndexError
    assert git.is_head_on_branch("branch") is False


@mock.patch("mozphab.git.Git.checkout")
@mock.patch("mozphab.git.Git.is_head_on_branch")
@mock.patch("mozphab.git.Git.git_call")
def test_cleanup_skips_checkout_when_head_on_branch(
    m_git_call, m_is_head_on_branch, m_checkout, git
):
    git.branch = "branch"

    # HEAD is still on the branch: the restoring checkout is pointless.
    m_is_head_on_branch.return_value = True
    git.cleanup()
    m_checkout.assert_not_called()
    # Git garbage-collects on its own; we must not run `git gc` ourselves.
    m_git_call.assert_not_called()

    # Something moved HEAD (e.g. uplift's `git switch -c`): restore it.
    m_is_head_on_branch.return_value = False
    git.cleanup()
    m_checkout.assert_called_once_with("branch")


@mock.patch("mozphab.git.Git.checkout")
@mock.patch("mozphab.git.Git.is_head_on_branch")
@mock.patch("mozphab.git.Git.find_branches_to_rebase")
def test_finalize_skips_checkout_when_head_on_branch(
    m_find_branches, m_is_head_on_branch, m_checkout, git
):
    m_find_branches.return_value = {}
    git.branch = "branch"

    m_is_head_on_branch.return_value = True
    git.finalize([])
    m_checkout.assert_not_called()

    m_is_head_on_branch.return_value = False
    git.finalize([])
    m_checkout.assert_called_once_with("branch")


def test_git_validate_email(git):
    with pytest.raises(exceptions.Error):
        git.validate_email()

    git.git.email = "test@mozilla.com"
    assert git.validate_email() is None, "validate_email() executes without error"


@pytest.mark.parametrize("branch", [None, "phab-D1"])
@mock.patch("mozphab.git.Git.git_call")
@mock.patch("mozphab.git.Git.checkout")
def test_discard_patch_attempt_keeps_branch(m_checkout, m_git_call, git, branch):
    git.discard_patch_attempt(PatchAttempt("sha111", branch=branch), keep_branch=True)
    m_git_call.assert_called_once_with(["reset", "--hard", "--quiet", "sha111"])
    m_checkout.assert_not_called()


@mock.patch("mozphab.git.Git.git_call")
@mock.patch("mozphab.git.Git.checkout")
def test_discard_patch_attempt_restores_original_branch(m_checkout, m_git_call, git):
    git.discard_patch_attempt(
        PatchAttempt("sha111", branch="phab-D1"),
        keep_branch=True,
        original_branch="feature",
    )
    m_checkout.assert_called_once_with("feature")
    m_git_call.assert_called_once_with(["branch", "--delete", "--force", "phab-D1"])


@pytest.mark.parametrize(
    "result,error,expected",
    [
        ("feature/topic", None, "feature/topic"),
        (None, exceptions.CommandError("detached HEAD"), None),
        (None, IndexError(), None),
        (None, OSError(), None),
    ],
)
@mock.patch("mozphab.git.Git._get_current_head")
def test_get_current_branch(m_get_current_head, git, result, error, expected):
    m_get_current_head.return_value = result
    m_get_current_head.side_effect = error
    assert git.get_current_branch() == expected
