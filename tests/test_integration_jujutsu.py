# coding=utf-8
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

from unittest import mock

from mozphab.jujutsu import Jujutsu
from mozphab.repository import RepositoryOptions, StackSelection

from .conftest import git_out, jj_out, write_text


def test_commit_stack_tree_hashes(jj_colocated_repo_path):
    jj_out("config", "set", "--repo", "user.name", "Developer")
    jj_out("config", "set", "--repo", "user.email", "developer@mozilla.com")
    write_text(jj_colocated_repo_path / "first.txt", "first\n")
    jj_out("commit", "--message", "First commit")
    write_text(jj_colocated_repo_path / "second.txt", "second\n")
    jj_out("commit", "--message", "Second commit")

    repo = Jujutsu(str(jj_colocated_repo_path))
    git_repo = repo._Jujutsu__git_repo  # type: ignore[attr-defined]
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
    assert (
        m_git_out.call_count == 1
    ), "The tree hashes of the stack should be read by one `git rev-parse`."


def test_apply_patch_tracks_new_files(in_process, jj_colocated_repo_path):
    """Verify `apply_patch` commits new files when `snapshot.auto-track` doesn't match
    them, even if they're ignored locally."""
    jj_out("config", "set", "--repo", "snapshot.auto-track", "none()")
    write_text(jj_colocated_repo_path / "oldfile.txt", "old content\n")
    write_text(jj_colocated_repo_path / ".gitignore", "ignored.txt\n")
    jj_out("file", "track", "oldfile.txt", ".gitignore")
    jj_out("commit", "--message", "add file to rename and .gitignore")

    repo = Jujutsu(str(jj_colocated_repo_path))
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

    repo = Jujutsu(str(jj_colocated_repo_path), options=options)

    assert repo._Jujutsu__git_repo.get_base_remotes() == [  # type: ignore[attr-defined]
        "upstream"
    ], "The wrapped Git repo should use the `--upstream` remotes."
