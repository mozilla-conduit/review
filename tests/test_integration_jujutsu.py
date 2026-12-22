# coding=utf-8
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

from unittest import mock

import pytest

from mozphab.conduit import ConduitAPI
from mozphab.exceptions import StackSelectionError
from mozphab.jujutsu import Jujutsu
from mozphab.repository import RepositoryOptions, StackSelection
from mozphab.subprocess_wrapper import check_call, check_output_text

from .conftest import git_out, jj_out, write_text


def jj_stack(path) -> tuple[Jujutsu, list]:
    """Commit three files to the Jujutsu repository at `path`, returning the stack."""
    jj_out("config", "set", "--repo", "user.name", "Developer")
    jj_out("config", "set", "--repo", "user.email", "developer@mozilla.com")
    for name in ("first", "second", "third"):
        write_text(path / f"{name}.txt", f"{name}\n")
        jj_out("commit", "--message", f"Bug 1 - {name}\n\nThe {name} body.")

    repo = Jujutsu(str(path), conduit=ConduitAPI())
    repo.select_stack(StackSelection())
    return repo, (repo.commit_stack() or [])[-3:]


def jj_descriptions() -> list[str]:
    """Return the description of the last three commits of the stack."""
    log = jj_out(
        "log",
        "--no-graph",
        "--reversed",
        "--revisions",
        "@---::@-",
        "--template",
        'description ++ "\\0"',
    )
    return log.split("\0")[:-1]


def test_amend_commits(jj_colocated_repo_path):
    repo, (first, second, third) = jj_stack(jj_colocated_repo_path)
    first.body = "The first body.\n\nDifferential Revision: http://example.test/D1"
    third.title = "WIP: Bug 1 - third"

    with mock.patch("mozphab.jujutsu.check_call", wraps=check_call) as m_check_call:
        repo.amend_commits([first, third], [first, second, third])

    assert m_check_call.call_count == 1, (
        "The commits should be amended by one `jj describe`."
    )
    assert jj_descriptions() == [
        "Bug 1 - first\n\nThe first body.\n\n"
        "Differential Revision: http://example.test/D1\n",
        "Bug 1 - second\n\nThe second body.\n",
        "WIP: Bug 1 - third\n\nThe third body.\n",
    ]


def test_amend_commits_trailers(jj_colocated_repo_path):
    repo, (first, second, third) = jj_stack(jj_colocated_repo_path)
    trailer = "Signed-off-by: Developer <developer@mozilla.com>"
    jj_out("config", "set", "--repo", "templates.commit_trailers", f"'\"{trailer}\"'")
    first.body = "The first body.\n\nDifferential Revision: http://example.test/D1"
    second.body = "The second body.\n\nDifferential Revision: http://example.test/D2"
    third.body = "The third body.\n\nTested-by: Tester <tester@mozilla.com>"

    with mock.patch("mozphab.jujutsu.check_call", wraps=check_call) as m_check_call:
        repo.amend_commits([first, third], [first, second, third])
    assert m_check_call.call_count == 1
    repo.amend_commit(second, [first, second, third])

    assert jj_descriptions() == [
        "Bug 1 - first\n\nThe first body.\n\n"
        f"Differential Revision: http://example.test/D1\n\n{trailer}\n",
        "Bug 1 - second\n\nThe second body.\n\n"
        f"Differential Revision: http://example.test/D2\n\n{trailer}\n",
        "Bug 1 - third\n\nThe third body.\n\n"
        f"Tested-by: Tester <tester@mozilla.com>\n{trailer}\n",
    ], "One `jj describe` should add the trailers like `jj describe --stdin` does."


def test_amend_commits_one_at_a_time(jj_colocated_repo_path):
    repo, (first, second, third) = jj_stack(jj_colocated_repo_path)
    first.title = "WIP: Bug 1 - first"
    third.title = "WIP: Bug 1 - third"
    # The editor fails when a commit `jj describe` lists has no message.
    third.node = "0" * 40

    with mock.patch("mozphab.jujutsu.check_call", wraps=check_call) as m_check_call:
        repo.amend_commits([first, third], [first, second, third])

    assert m_check_call.call_count == 3, (
        "Each commit should be amended on its own after the failure."
    )
    assert jj_descriptions() == [
        "WIP: Bug 1 - first\n\nThe first body.\n",
        "Bug 1 - second\n\nThe second body.\n",
        "WIP: Bug 1 - third\n\nThe third body.\n",
    ]


def test_amend_commits_keeps_jj_lines(jj_colocated_repo_path):
    repo, (first, second, third) = jj_stack(jj_colocated_repo_path)
    first.body = "JJ: not a comment"
    third.title = "WIP: Bug 1 - third"

    with mock.patch("mozphab.jujutsu.check_call", wraps=check_call) as m_check_call:
        repo.amend_commits([first, third], [first, second, third])

    assert m_check_call.call_count == 2, (
        "Each commit should be amended on its own, for `jj` to keep the line."
    )
    assert jj_descriptions() == [
        "Bug 1 - first\n\nJJ: not a comment\n",
        "Bug 1 - second\n\nThe second body.\n",
        "WIP: Bug 1 - third\n\nThe third body.\n",
    ]


def test_default_stack_one_log(jj_colocated_repo_path):
    with mock.patch(
        "mozphab.jujutsu.check_output_text", wraps=check_output_text
    ) as m_check_output_text:
        repo, commits = jj_stack(jj_colocated_repo_path)

    logs = [
        call.args[0]
        for call in m_check_output_text.call_args_list
        if call.args[0][1] == "log"
    ]
    assert len(logs) == 1, "The default stack should be loaded by one `jj log`."
    assert [commit.title for commit in commits] == [
        "Bug 1 - first",
        "Bug 1 - second",
        "Bug 1 - third",
    ]


def test_commit_stack_commit_without_author(jj_colocated_repo_path):
    repo, _ = jj_stack(jj_colocated_repo_path)
    jj_out(
        *("new", "--config", "user.name=", "--config", "user.email=", "@-"),
        *("--message", "Bug 1 - fourth"),
    )
    repo.select_stack(StackSelection())

    commits = repo.commit_stack() or []

    assert [commit.title for commit in commits][-4:] == [
        "Bug 1 - first",
        "Bug 1 - second",
        "Bug 1 - third",
        "Bug 1 - fourth",
    ], "A commit without an author shouldn't break loading the stack."


def test_untracked(jj_colocated_repo_path):
    repo, _ = jj_stack(jj_colocated_repo_path)
    assert repo.untracked() == [], "An empty working copy has nothing to report."

    write_text(jj_colocated_repo_path / "changed.txt", "changed\n")
    assert repo.untracked() == ["changed.txt"]

    jj_out("describe", "--message", "Bug 1 - fourth")
    assert repo.untracked() == [], "A described working copy is part of the stack."


def test_default_stack_multiple_roots(jj_colocated_repo_path):
    repo, commits = jj_stack(jj_colocated_repo_path)
    jj_out("new", "root()", "--message", "Bug 1 - other root")
    jj_out("new", "@", commits[-1].name, "--message", "Bug 1 - merge")
    jj_out("new")

    repo.select_stack(StackSelection())
    with pytest.raises(StackSelectionError, match="Multiple mutable roots found"):
        repo.commit_stack()


def test_default_stack_multiple_heads(jj_colocated_repo_path):
    repo, commits = jj_stack(jj_colocated_repo_path)
    jj_out("new", "root()", "--message", "Bug 1 - other root")
    jj_out("new", "@", commits[-1].name)

    repo.select_stack(StackSelection(single=True))
    with pytest.raises(StackSelectionError, match="Multiple mutable heads found"):
        repo.commit_stack(single=True)


def test_commit_stack_tree_hashes(jj_colocated_repo_path):
    jj_out("config", "set", "--repo", "user.name", "Developer")
    jj_out("config", "set", "--repo", "user.email", "developer@mozilla.com")
    write_text(jj_colocated_repo_path / "first.txt", "first\n")
    jj_out("commit", "--message", "First commit")
    write_text(jj_colocated_repo_path / "second.txt", "second\n")
    jj_out("commit", "--message", "Second commit")

    repo = Jujutsu(str(jj_colocated_repo_path), conduit=ConduitAPI())
    git_repo = repo.git_repo
    repo.select_stack(StackSelection())
    with mock.patch.object(git_repo, "git_out", wraps=git_repo.git_out) as m_git_out:
        commits = repo.commit_stack() or []

    assert [commit.title for commit in commits][-2:] == [
        "First commit",
        "Second commit",
    ]
    assert [commit.tree_hash for commit in commits] == [
        git_out("rev-parse", f"{commit.node}^{{tree}}").strip() for commit in commits
    ], "Each commit should have the hash of its own tree."
    assert m_git_out.call_count == 1, (
        "The tree hashes of the stack should be read by one `git rev-parse`."
    )


def test_apply_patch_tracks_new_files(in_process, jj_colocated_repo_path):
    """Verify `apply_patch` commits new files that `snapshot.auto-track` doesn't match.

    This holds even if the files are ignored locally.
    """
    jj_out("config", "set", "--repo", "snapshot.auto-track", "none()")
    write_text(jj_colocated_repo_path / "oldfile.txt", "old content\n")
    write_text(jj_colocated_repo_path / ".gitignore", "ignored.txt\n")
    jj_out("file", "track", "oldfile.txt", ".gitignore")
    jj_out("commit", "--message", "add file to rename and .gitignore")

    repo = Jujutsu(str(jj_colocated_repo_path), conduit=ConduitAPI())
    diff = (
        "diff --git a/newfile.txt b/newfile.txt\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/newfile.txt\n"
        "@@ -0,0 +1 @@\n"
        "+new content\n"
        "diff --git a/ignored.txt b/ignored.txt\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/ignored.txt\n"
        "@@ -0,0 +1 @@\n"
        "+ignored content\n"
        "diff --git a/oldfile.txt b/renamed.txt\n"
        "similarity index 100%\n"
        "rename from oldfile.txt\n"
        "rename to renamed.txt\n"
    )
    repo.apply_patch(diff, "Bug 1 - Add files", None, None)

    files = jj_out(
        "log", "--no-graph", "--revisions", "@-", "--template", "diff.summary()"
    )
    assert sorted(files.splitlines()) == [
        "A ignored.txt",
        "A newfile.txt",
        "R {oldfile.txt => renamed.txt}",
    ], "The new, ignored and renamed files should be committed."


def test_wrapped_git_repo_uses_the_options(jj_colocated_repo_path):
    """The Git repo `Jujutsu` wraps finds published commits on `--upstream`."""
    options = RepositoryOptions(upstream=("upstream",))

    repo = Jujutsu(str(jj_colocated_repo_path), options=options, conduit=ConduitAPI())

    assert repo.git_repo.get_base_remotes() == ["upstream"], (
        "The wrapped Git repo should use the `--upstream` remotes."
    )
