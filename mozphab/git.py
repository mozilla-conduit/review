# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

import mimetypes
import os
import re
import subprocess
import sys
import uuid
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from typing import Any

from mozphab import environment

from .commits import Commit
from .conduit import ConduitAPI
from .diff import Diff
from .exceptions import CommandError, Error, NotFoundError
from .gitcommand import GitCommand
from .helpers import (
    create_hunk_lines,
    format_as_git_patch,
    is_valid_email,
    prompt,
    short_node,
    temporary_binary_file,
    temporary_file,
)
from .logger import logger
from .models import PhabricatorRepository
from .repository import (
    DEFAULT_REPOSITORY_OPTIONS,
    PatchAttempt,
    PatchRefs,
    Repository,
    RepositoryOptions,
    StackSelection,
    parse_patches,
)
from .spinner import wait_message
from .telemetry import telemetry
from .vcs import Vcs

NULL_SHA1 = "0" * 40

# `git diff-tree` and `git diff` don't read the same `diff.*` settings of the user,
# so both are given the ones that shape the hunks, for those to be consistent.
DIFF_HUNK_OPTIONS = [
    "--diff-algorithm=myers",
    "--indent-heuristic",
    "--inter-hunk-context=0",
]


@dataclass(frozen=True)
class RawRecord:
    """The entry of a file in the raw output of `git diff-tree -z`."""

    old_mode: str
    new_mode: str
    old_blob: str
    new_blob: str
    # The letter of the change, followed by a score for a rename or a copy.
    status: str
    old_path: str
    new_path: str

    @classmethod
    def parse(cls, raw: str) -> RawRecord:
        """Parse `<modes> <blobs> <status>`, a NUL, then one or two NUL-split paths."""
        fields, *paths = raw.split("\0")
        old_mode, new_mode, old_blob, new_blob, status = fields.split(" ")
        # Only a rename or a copy has a second path.
        old_path, new_path = paths if len(paths) == 2 else (paths[0], paths[0])
        return cls(old_mode, new_mode, old_blob, new_blob, status, old_path, new_path)


@dataclass(frozen=True)
class DiffTreeChange:
    """A file changed by a commit, in the output of `git diff-tree --patch-with-raw`."""

    record: RawRecord
    # `None` when the patches of the commit couldn't be matched to its records.
    patch: bytes | None

    @property
    def has_hunks(self) -> bool:
        """Whether `patch` has the hunks between the two blobs of `record`.

        It has none for a file that Git treats as binary.
        """
        if self.patch is None:
            return False

        index = f"\nindex {self.record.old_blob}..{self.record.new_blob}".encode()
        return index in self.patch and b"\n@@ " in self.patch


def parse_diff_tree_section(section: bytes, node: str) -> list[DiffTreeChange]:
    """Parse the files changed by `node` from its section of the `git diff-tree` output.

    The section is the node, a NUL, the raw records, two NULs, then the patches.
    """
    header, _, body = section.partition(b"\0")
    if header != node.encode():
        raise Error(f"Failed to parse the `git diff-tree` output of {node}")

    raw, _, patch = body.removeprefix(b"\n").partition(b"\0\0")
    records = raw.rstrip(b"\0").decode("utf-8")[1:].split("\0:") if raw else []
    patches: list[bytes | None] = list(re.split(rb"(?m)^(?=diff --git )", patch)[1:])
    if len(patches) != len(records):
        # The patches can't be matched to the records by their position.
        patches = [None] * len(records)

    return [
        DiffTreeChange(RawRecord.parse(record), file_patch)
        for record, file_patch in zip(records, patches, strict=True)
    ]


def split_diff_tree(
    output: bytes, nodes: list[str], boundary: str
) -> list[list[DiffTreeChange]]:
    """Split the output of `git diff-tree --stdin --always --patch-with-raw -z`.

    `boundary` is what `--format=<boundary>%H` prints before each node.
    Returns the files changed by each node.
    """
    sections = output.split(boundary.encode())[1:]
    if len(sections) != len(nodes):
        raise Error(
            f"Expected {len(nodes)} commits in the `git diff-tree` output, "
            f"got {len(sections)}"
        )

    return [
        parse_diff_tree_section(section, node)
        for section, node in zip(sections, nodes, strict=True)
    ]


# Commit messages used by the bots that merge autoland into mozilla-central.
# The naming changed when the repos were renamed from mozilla-central/autoland
# to firefox-main/firefox-autoland.
#
# We match on these specific messages rather than walking back for the first
# multi-parent commit: most merges in mozilla-central's history are the reverse
# direction ("Merge mozilla-central to autoland"), and the remote branches we
# search also carry release-branch merges ("Update beta to main"), so a generic
# "first merge commit" walk usually finds one of those instead.
#
# Only the start of the subject is matched: landings until 2025-04 used
# "Merge autoland to mozilla-central. a=merge" and other suffixed variants,
# which are the bulk of the landings in mozilla-central's history.
LANDING_MERGE_MESSAGE_PATTERNS = (
    r"^Merge autoland to mozilla-central",
    r"^Merge firefox-autoland to firefox-main",
)


class Git(Repository):
    def __init__(
        self,
        path: str,
        bare_path: str | None = None,
        options: RepositoryOptions = DEFAULT_REPOSITORY_OPTIONS,
        *,
        conduit: ConduitAPI,
    ) -> None:
        dot_path = bare_path or os.path.join(path, ".git")
        if not os.path.exists(dot_path):
            raise ValueError("%s: not a git repository" % path)

        logger.debug("found git repo in %s", path)
        logger.debug("bare git repo path: %s", bare_path)

        self.git = GitCommand(path, options.git_command, bare_path)

        if os.path.isfile(dot_path):
            # We're working from a worktree. Let's find the dot_path directory.
            dot_path = self.git_out_text(["rev-parse", "--git-common-dir"], path=path)

        super().__init__(path, dot_path, options=options, conduit=conduit)

        self.vcs = Vcs.GIT
        m = re.search(r"\d+\.\d+\.\d+", self.git.output_text(["--version"]))
        if not m:
            raise Error("Failed to determine Git version.")

        self.vcs_version = m.group(0)
        # Set by `select_stack` once the commit range is known.
        self.revset: tuple[str, str] | None = None
        # Set by `before_submit` to the branch to return to afterwards.
        self.branch = ""
        # Cached result of `get_base_remotes`.
        self._base_remotes: list[str] | None = None

    @property
    def required_revset(self) -> tuple[str, str]:
        """Return the commit range, which `select_stack` sets before it's used."""
        if not self.revset:
            raise Error("Internal error: the commit range has not been set.")
        return self.revset

    @property
    def is_cinnabar_installed(self) -> bool:
        """Check if Cinnabar extension is callable."""
        return self.git.is_cinnabar_installed

    @property
    def is_cinnabar_required(self) -> bool:
        """Check if local VCS is different than the remote one."""
        return self.vcs != self.phab_vcs

    def _hg_to_git(self, node: str) -> str | None:
        """Convert Mercurial hashtag to Git."""
        if not self.is_cinnabar_required:
            return None

        return self.git_out_text(["cinnabar", "hg2git", node])

    @lru_cache(maxsize=None)  # noqa: B019
    def _git_to_hg(self, node: str) -> str | None:
        """Convert Git hashtag to Mercurial."""
        if not self.is_cinnabar_required:
            return None

        hg_node = self.git_out_text(["cinnabar", "git2hg", node])
        return hg_node if hg_node != NULL_SHA1 else None

    def _get_public_boundary_refs(self, node: str) -> list[str]:
        return self.git_out(
            [
                "rev-list",
                node,
                "--topo-order",
                "--boundary",
                "--not",
                *self.get_base_remote_args(),
            ]
        )

    def get_patches(self, nodes: list[str]) -> dict[str, bytes]:
        """Return the patch of each commit, with the whole files as context.

        See `Repository.get_patches`.
        """
        log = self.git_out_binary(
            [
                # Don't let the user's config change the patches.
                *("-c", "diff.suppressBlankEmpty=false"),
                *("-c", "core.quotePath=false"),
                "log",
                "--no-walk",
                "--patch",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                f"--unified={environment.MAX_CONTEXT_SIZE}",
                "--binary",
                "--no-color",
                "--no-show-signature",
                "--no-ext-diff",
                "--no-textconv",
                # Detect copies and renames like `get_diff`.
                "-M",
                "-C",
                "--format=%x00%H",
                *nodes,
            ]
        )
        return parse_patches(log)

    def get_public_node(self, node: str) -> str:
        """Return a Mercurial node if Cinnabar is required.

        The `git` lookup behind this is cached by `_git_to_hg`.
        """
        public_node = node
        if self.is_cinnabar_required:
            hg_node = self._git_to_hg(node)
            if hg_node:
                public_node = hg_node

        return public_node

    def get_public_base_node(self, node: str) -> str | None:
        """Return the public ancestor automation should use as the diff base.

        Returns `None` when no public ancestor is reachable through the
        configured remotes.
        """
        for ref in reversed(self._get_public_boundary_refs(node)):
            if ref.startswith("-"):
                return self.get_public_node(ref[1:])

        return None

    def is_index_modified(self) -> bool:
        """Are there any uncommitted changes to tracked files."""
        return bool(self.git.output(["status", "--porcelain", "-uno"]))

    def is_worktree_clean(self) -> bool:
        return all(
            line.startswith("?? ") for line in self.git_out(["status", "--porcelain"])
        )

    def before_submit(self) -> None:
        self.validate_email()

        if self.is_index_modified():
            raise Error(
                "Uncommitted changes present. "
                "Please stash them or commit before submitting."
            )

        # Store current branch (fails if HEAD in detached state)
        try:
            self.branch = self._get_current_head()
        except Exception:
            raise Error(
                "Git failed to read the branch name.\n"
                "The repository is in a detached HEAD state.\n"
                "You need to run the *git checkout <branch-name>* command."
            )

    @classmethod
    def is_repo(cls, path: str) -> bool:
        """Quick check for repository at specified path."""
        return os.path.exists(os.path.join(path, ".git"))

    def git_call(self, command: list[str], **kwargs: Any) -> None:
        """Call git from the repository path."""
        self.git.call(command, cwd=self.path, **kwargs)

    def git_out_binary(
        self, command: list[str], path: str | None = None, **kwargs: Any
    ) -> bytes:
        """Call git from the repository path and return its raw output."""
        return self.git.output_binary(command, cwd=path or self.path, **kwargs)

    def git_out_text(
        self,
        command: list[str],
        path: str | None = None,
        extra_env: dict | None = None,
        **kwargs: Any,
    ) -> str:
        """Call git from the repository path and return its output as one string."""
        return self.git.output_text(
            command, cwd=path or self.path, extra_env=extra_env, **kwargs
        )

    def git_out(
        self,
        command: list[str],
        path: str | None = None,
        extra_env: dict | None = None,
        **kwargs: Any,
    ) -> list[str]:
        """Call git from the repository path and return its output as lines."""
        return self.git.output(
            command, cwd=path or self.path, extra_env=extra_env, **kwargs
        )

    def cleanup(self) -> None:
        if self.branch and not self.is_head_on_branch(self.branch):
            self.checkout(self.branch)

    def find_branches_to_rebase(self, commits: list[Commit]) -> dict:
        """Create a list of branches to rebase."""
        branches_to_rebase = {}
        for commit in commits:
            if commit.node == commit.orig_node:
                continue
            branches = self.git_out(
                ["branch", "--contains", commit.orig_node, "--format=%(refname)"]
            )
            for branch in branches:
                if branch.startswith(("* (", "+ ")):
                    # Omit `* (detached from {SHA1})`
                    # and `+ {anything}` (indicating a checkout in another worktree)
                    continue

                branch = branch.lstrip("* ")
                # Rebase the branch to the last commit from the stack .
                branches_to_rebase[branch] = [commit.node, commit.orig_node]

        return branches_to_rebase

    def finalize(self, commits: list[Commit]) -> None:
        """Rebase all branches based on changed commits from the stack."""
        branches_to_rebase = self.find_branches_to_rebase(commits)

        for branch, (newbase, upstream) in branches_to_rebase.items():
            self.rebase_branch(branch, newbase, upstream)

        # Skip the restoring checkout when HEAD is still on the original branch.
        # Normal submit never moves HEAD: amend/rebase rewrite via commit-tree +
        # update-ref, leaving HEAD, index, and worktree mtimes untouched. Only
        # paths that actually moved HEAD (e.g. uplift's `git switch -c`) need the
        # checkout to restore.
        if self.branch and not self.is_head_on_branch(self.branch):
            self.checkout(self.branch)

    def refresh_commit_stack(self, commits: list[Commit]) -> None:
        """Update revset and names of the commits."""
        for commit in commits:
            commit.name = short_node(commit.node)
        self.revset = (commits[0].node, commits[-1].node)

    def stack_range(self, commits: list[Commit]) -> tuple[str, str]:
        # An explicit start revision is excluded from the range, so it starts at the
        # parent of the bottom commit.
        return short_node(commits[0].parent), short_node(commits[-1].node)

    def get_base_remote_args(self) -> list[str]:
        """Return `--remotes` arguments that limit commits to official remotes."""
        remote_args = [f"--remotes={remote}" for remote in self.get_base_remotes()]

        return remote_args if remote_args else ["--remotes"]

    def get_base_remotes(self) -> list[str]:
        """Return a list of remotes to use for selecting the first unpublished node.

        The result is computed once per repository instance; callers get a copy
        so mutating it can't corrupt the cached value.
        """
        if self._base_remotes is None:
            self._base_remotes = self._find_base_remotes()

        return list(self._base_remotes)

    def _find_base_remotes(self) -> list[str]:
        """Work out which remotes to use, logging how the choice was made."""
        if self.options.upstream:
            upstream = list(self.options.upstream)
            logger.debug(f"Using remote from `--upstream` arg: {upstream}.")
            return upstream

        if self.options.git_remote:
            git_remote = list(self.options.git_remote)
            logger.debug(f"Using remote from `git.remote` config: {git_remote}.")
            return git_remote

        remotes: list[str] = self.git_out(["remote"])

        if len(remotes) == 1:
            logger.info(f"Using the only available remote: {remotes[0]}")
            return remotes

        if "origin" in remotes:
            logger.warning(
                "Multiple remotes found. Defaulting to 'origin'.\n"
                "Set `git.remote` in your moz-phab config to specify another remote."
            )
            return ["origin"]

        logger.warning(
            "Multiple remotes found, and no `origin` present.\n"
            "Attempting all remotes. This may produce incorrect results.\n"
            "Set `git.remote` in your moz-phab config to specify the upstream remote."
        )
        logger.debug(f"Using all detected remotes: {remotes}.")
        return remotes

    def get_first_unpublished_node(self, end: str = "HEAD") -> str | None:
        """Check which commits should be pushed and return the oldest one."""
        # Iterate from the bottom of the list.
        for ref in reversed(self._get_public_boundary_refs(end)):
            if ref.startswith("-"):
                continue

            return ref

        return None

    def is_public(self, node: str) -> bool:
        """Return `True` if `node` is an ancestor of an official remote branch."""
        remote_args = self.get_base_remote_args()
        unpublished = self.git_out(["rev-list", "-1", node, "--not", *remote_args])
        return not unpublished

    def get_latest_landing_node(self, before: int | None = None) -> str | None:
        """Return the most recent autoland-to-mozilla-central merge on a remote."""
        remote_args = self.get_base_remote_args()
        grep_args = []
        for pattern in LANDING_MERGE_MESSAGE_PATTERNS:
            grep_args += ["--grep", pattern]

        before_args = [f"--before=@{before}"] if before else []

        node = self.git_out_text(
            ["log", *remote_args, *before_args, "-1", "-E", *grep_args, "--format=%H"]
        )
        return node or None

    def configure(self) -> None:
        """Read the user's Git configuration."""
        self.git.configure(safe_mode=self.options.safe_mode)

    def select_stack(self, selection: StackSelection) -> None:
        """Set the revset from `selection`, leaving it unset if there's no stack."""
        if selection.start_rev != environment.DEFAULT_START_REV:
            start_rev = selection.start_rev
        elif selection.single:
            start_rev = "HEAD"
        else:
            start_rev = self.get_first_unpublished_node()

        if start_rev is None:
            return

        if selection.start_rev == environment.DEFAULT_START_REV or selection.single:
            # We want inclusive range of commits if start commit is detected
            start = f"{start_rev}^"
        else:
            start = start_rev

        end = start_rev if selection.single else selection.end_rev
        self.revset = (start, end)

    def git_get_children(self, node: str) -> list[str]:
        """Get commits SHA1 with their children.

        Args:
            node: The SHA1 of a node to check for all children

        Returns: A list of "aaaa bbbb cccc"" strings, where bbbb and cccc are
            SHA1 of direct children of aaaa
        """

        # Logging is disabled for this command as it can generate a _lot_ of
        # results, especially on mozilla-central.
        return self.git_out(
            ["rev-list", "--all", "--children", "--not", "%s^@" % node], never_log=True
        )

    @staticmethod
    def get_direct_children(node: str, rev_list: list[str]) -> list[str]:
        """Return direct children of the commit.

        Args:
            node: The SHA1 of a node to check for direct children
            rev_list: A list of SHA1 strings - result of the git_get_children method

        Returns: A list of SHA1 representing direct children of a commit
        """
        # Find the line containing the node to extract its commit's children
        for line in rev_list:
            if line.startswith(node):
                children = line.split(" ")
                children.remove(node)
                return children

        return []

    def get_commits_info(self, start: str, end: str) -> list[str]:
        """Log useful info about the commits within the desired range.

        Returns a list of strings
        An example of a list item:
            Tue, 22 Jan 2019 13:42:48 +0000
            Conduit User
            conduit@mozilla.bugs
            4912923
            b18312ffe929d3482f1d7b1e9716a1885c7a61b8
            5f161c70fef9e59d1966bab693a0a68a9336af80
            Update code references

            Fixes:
            $ moz-phab self-update
            > Failed to download update: HTTP Error 404: Not Found
        """
        boundary = "--%s--\n" % uuid.uuid4().hex
        log = self.git_out_text(
            [
                "log",
                "--reverse",
                "--ancestry-path",
                "--quiet",
                "--format=%aD%n%an%n%ae%n%p%n%T%n%H%n%s%n%n%b{}".format(boundary),
                "{}..{}".format(start, end),
            ],
            strip=False,
        )[: -len(boundary) - 1]
        return log.split("%s\n" % boundary)

    def is_child(self, parent: str, node: str, rev_list: list[str]) -> bool:
        """Check if `node` is a direct or indirect child of the `parent`.

        Args:
            parent: The parent node whose children will be searched
            node: The string we check if it's in parent-child relation to the `parent`
            rev_list: A response from the git git_get_children method - a list of
                "aaaa bbbb cccc"" strings, where "bbbb" and cccc" are SHA1 of direct
                children of "aaaa"

        Returns: a Boolean True if the `node` represents a child of the `parent`.
        """
        direct_children = self.get_direct_children(parent, rev_list)
        if node in direct_children:
            return True

        for child in direct_children:
            if self.is_child(child, node, rev_list):
                return True

        return False

    def commit_stack(
        self, single: bool = False, force_delete: bool = False
    ) -> list[Commit] | None:
        """Collect all the info about commits."""
        if not self.revset:
            # No commits found to submit
            return None

        commits = []
        rev_list: list[str] = []
        first_node = ""
        for log_line in self.get_commits_info(*self.revset):
            if not log_line:
                continue

            commit = self._commit_from_info(log_line, first_node)

            if not single:
                # Check if the commit is a child of the first one
                if not first_node:
                    rev_list = self.git_get_children(commit.node)
                    first_node = commit.node
                elif not self.is_child(first_node, commit.node, rev_list):
                    raise Error(
                        "Commit %s is not a child of %s, unable to continue"
                        % (short_node(commit.node), short_node(first_node))
                    )

            commits.append(commit)

        return commits

    def _commit_from_info(self, log_info: str, first_node: str | None = None) -> Commit:
        """Parse the ouptut of get_commits_info into a Commit object.

        Note: This does some validation to prevent merge commits,
        unless the node currently getting parsed is the `first_node`.
        """
        (
            author_date,
            author_name,
            author_email,
            parents,
            tree_hash,
            node,
            desc,
        ) = log_info.split("\n", 6)
        desc = desc.splitlines()

        # Check if commit has multiple parents, if so - raise an Error
        # We may push the merging commit if it's the first one
        parents = parents.split(" ")
        if first_node and node != first_node and len(parents) > 1:
            raise Error(
                "Multiple parents found for commit %s, unable to continue"
                % short_node(node)
            )

        # Tue, 14 Apr 2020 12:02:20 +0000
        commit_epoch = int(
            datetime.strptime(author_date, "%a, %d %b %Y %H:%M:%S %z").timestamp()
        )

        return Commit(
            name=short_node(node),
            node=node,
            orig_node=node,
            submit=True,
            title=desc[0],
            title_preview=desc[0],
            body="\n".join(desc[1:]).lstrip("\n").rstrip(),
            bug_id=None,
            reviewers={"request": [], "granted": []},
            rev_id=None,
            parent=parents[0],
            tree_hash=tree_hash,
            author_date=author_date,
            author_date_epoch=commit_epoch,
            author_name=author_name,
            author_email=author_email,
        )

    def is_node(self, node: str) -> bool:
        try:
            node_type = self.git_out_text(
                ["cat-file", "-t", node], stderr=subprocess.STDOUT
            )
        except CommandError:
            return False

        return node_type == "commit"

    def check_node(self, node: str) -> str:
        """Check if the node exists.

        Calls `hg2git` if node is not found and cinnabar extension is installed.

        Returns a node if found.

        Raises NotFoundError if not found.
        """
        hashtag = node
        if not self.is_node(hashtag):
            if self.is_cinnabar_required and self.is_cinnabar_installed:
                hashtag = self._hg_to_git(hashtag)
                if not hashtag or hashtag == "0" * 40:
                    # hashtag is not found via hg2git
                    raise NotFoundError(
                        "Mercurial SHA1 not found by the cinnabar extension."
                    )
                elif not self.is_node(hashtag):
                    # the found hashtag is not a valid node in the repository.
                    raise NotFoundError(
                        "Mercurial SHA1 detected, but commit not found in the "
                        "repository."
                    )
            else:
                raise NotFoundError("Cinnabar extension not enabled.")

        return hashtag

    def checkout(self, node: str) -> None:
        self.git_call(["checkout", "--quiet", node])

    def commit(
        self, body: str, author: str | None = None, author_date: int | None = None
    ) -> None:
        """Commit the changes in the working directory.

        `author_date` is the epoch the patch was created at, as `apply_patch`
        receives it from Phabricator.
        """
        commands = ["commit", "-a"]
        if author:
            commands.append('--author="%s"' % author)

        if author_date:
            commands.append('--date="format:raw:%s 0"' % author_date)

        with temporary_file(body) as temp_f:
            commands += ["-F", temp_f]
            self.git_call(commands)

    def before_patch(
        self,
        node: str,
        refs: PatchRefs,
        name: str | None = None,
        assume_yes: bool = False,
    ) -> PatchAttempt:
        """Prepare repository to apply the patches.

        Args:
            node - SHA1 of the base commit
            refs - the branch to be created
            assume_yes - switch to the 'detached HEAD' state without asking
        """
        # Checking out the commit that is already checked out is a no-op that
        # detaches HEAD from the branch it's on, so don't (eg. `--apply-to
        # here`, or a target that resolves to the current commit).
        needs_checkout = bool(node) and self._revparse(node) != self.get_current_node()

        no_new_branch = not refs.create_branch
        is_detached_head = self._is_detached_head()
        will_detach_head = no_new_branch and needs_checkout
        # HEAD is already detached when applying at another base after a failed
        # attempt, so there's nothing left to ask about the second time around.
        if will_detach_head and not assume_yes and not is_detached_head:
            res = prompt(
                "Switching to the 'detached HEAD' state. Do you wish to continue?",
                ["Yes", "No"],
            )
            if res == "No":
                sys.exit(1)

        if will_detach_head and assume_yes:
            logger.warning("Switching to the 'detached HEAD' state.")

        # The commits end up on a detached HEAD either way, whether this call
        # detaches it or it already was.
        if no_new_branch and (will_detach_head or is_detached_head):
            logger.warning(
                "If you want to create a new branch to retain created commits,\n"
                "you may do so by calling `git checkout -b <new-branch-name>`"
            )

        # Checkout sha
        if needs_checkout:
            with wait_message("Checking out %s.." % short_node(node)):
                self.checkout(node)
            logger.info("Checked out %s", short_node(node))

        if name and refs.create_branch:
            branches = self.git_out(["branch", "--list", "%s*" % name])
            branches = [re.sub("[ *]", "", b) for b in branches]
            branch_name = name
            i = 0
            while branch_name in branches:
                i += 1
                branch_name = "%s_%s" % (name, i)

            self.git_call(["checkout", "-q", "-b", branch_name])
            logger.info("Created branch %s", branch_name)
            return PatchAttempt(node, branch=branch_name)

        return PatchAttempt(node)

    def discard_patch_attempt(
        self,
        attempt: PatchAttempt,
        *,
        keep_branch: bool = False,
        original_branch: str | None = None,
    ) -> None:
        """Undo a failed patch attempt, returning the repository to its node.

        With `keep_branch`, reset the current branch without detaching HEAD.
        Otherwise delete the branch `before_patch` created, leaving the commits
        of the failed attempt unreachable.
        """
        if keep_branch:
            if attempt.branch and original_branch:
                self.checkout(original_branch)
                self.git_call(["branch", "--delete", "--force", attempt.branch])
            else:
                self.git_call(["reset", "--hard", "--quiet", attempt.node])
        elif attempt.branch:
            self.checkout(attempt.node)
            self.git_call(["branch", "--delete", "--force", attempt.branch])
        else:
            # Without a branch of our own, the commits landed on whatever HEAD
            # pointed at, which can be a branch `before_patch` left in place
            # (`--apply-to here`), so move that back rather than just detaching.
            self.git_call(["reset", "--hard", "--quiet", attempt.node])
            # Detach at the node: the next attempt applies at another base, and
            # would otherwise prompt about detaching mid-operation.
            self.checkout(attempt.node)

    def apply_patch(
        self,
        diff: str,
        body: str,
        author: str | None,
        author_date: int | None,
        attempt: PatchAttempt | None = None,
    ) -> None:
        # apply the patch as a binary file to ensure the correct line endings
        # is used.
        with temporary_binary_file(diff.encode("utf8")) as patch_file:
            self.git_call(["apply", "--index", patch_file])

        self.commit(body, author, author_date)

    def format_patch(
        self,
        diff: str,
        body: str,
        author: str | None,
        author_date: int | None,
        include_preamble: bool = False,
    ) -> str:
        if not include_preamble:
            return diff
        return format_as_git_patch(diff, body, author, author_date)

    def _get_current_head(self) -> str:
        """Return current's HEAD symbolic link."""
        symbolic = self.git_out_text(["symbolic-ref", "HEAD"])
        return symbolic.split("refs/heads/")[1]

    def get_current_branch(self) -> str | None:
        """Return the current branch, or None for a detached HEAD."""
        try:
            return self._get_current_head()
        except (CommandError, IndexError, OSError):
            return None

    def is_head_on_branch(self, branch: str) -> bool:
        """Return True if HEAD is a symbolic ref to the given branch.

        Returns False when HEAD can't be resolved to a branch name at all
        (detached HEAD makes `symbolic-ref` fail, an unexpected ref shape
        makes the split fail), so callers fall back to an explicit checkout.
        """
        try:
            return self._get_current_head() == branch
        except (CommandError, IndexError):
            return False

    def _is_detached_head(self) -> bool:
        """Return `True` if HEAD doesn't point at a branch."""
        return self.git_out_text(["rev-parse", "--abbrev-ref", "HEAD"]) == "HEAD"

    def get_current_node(self) -> str:
        """Return the node currently checked out in the working directory."""
        return self._revparse("HEAD")

    def resolve_node(self, ref: str) -> str:
        """Return the node `ref` (a branch, bookmark, or other revision) resolves to."""
        return self._revparse(ref)

    def _revparse(self, branch: str) -> str:
        """Return the SHA1 of given branch."""
        return self.git_out_text(["rev-parse", branch])

    def commit_tree(
        self,
        parent: str,
        tree_hash: str,
        message: str,
        author_name: str,
        author_email: str,
        author_date: str,
    ) -> str:
        """Prepare and run `commit-tree` command.

        Creates a new commit for the tree_hash.
        Args:
            parent: SHA1 of the parent commit
            tree_hash: SHA1 of the tree_hash to use for the commit
            message: commit message

        Returns:
            str: SHA1 of the new commit.
        """
        with temporary_file(message) as message_file:
            return self.git_out_text(
                ["commit-tree", "-p", parent, "-F", message_file, tree_hash],
                extra_env={
                    "GIT_AUTHOR_NAME": author_name,
                    "GIT_AUTHOR_EMAIL": author_email,
                    "GIT_AUTHOR_DATE": author_date,
                },
            )

    def amend_commit(self, commit: Commit, commits: list[Commit]) -> None:
        """Amend the commit with an updated message.

        Changing commit's message changes also its SHA1.
        All the children within the stack and branches are then updated
        to keep the history.

        Args:
            commit: Information about the commit to be amended
            commits: List of commits within the stack
        """
        updated_body = commit.message

        # `%b` omits the blank line after the subject, so ask for one explicitly
        # to get the same form as `Commit.message`.
        current_body = self.git_out_text(
            ["show", "-s", "--format=%s%n%n%b", commit.node]
        )
        if current_body == updated_body:
            logger.debug("not amending commit %s, unchanged", commit.name)
            return

        # Create a new commit with the updated body.
        new_parent_sha = self.commit_tree(
            commit.parent,
            commit.tree_hash,
            updated_body,
            commit.author_name,
            commit.author_email,
            commit.author_date,
        )

        # Update commit info
        commit.node = new_parent_sha
        # Update parent for all the children of the `commit` within the stack
        has_children = False
        for stack_commit in commits:
            if not has_children:
                # Find the amended commit info in the list of all commits in the stack.
                # Next commits are children of this one.
                has_children = stack_commit == commit
                continue

            # Update parent information and create a new commit
            stack_commit.parent = new_parent_sha
            new_parent_sha = self.commit_tree(
                new_parent_sha,
                stack_commit.tree_hash,
                stack_commit.message,
                stack_commit.author_name,
                stack_commit.author_email,
                stack_commit.author_date,
            )
            stack_commit.node = new_parent_sha

    def rebase_node(self, source_node: str, dest_node: str) -> None:
        self._rebase(dest_node, source_node)

    def abort_rebase(self) -> None:
        """Abort the rebase left in progress by a conflict."""
        # A rebase that failed before starting (eg. on invalid arguments)
        # leaves nothing to abort.
        with suppress(CommandError):
            self.git_call(["rebase", "--abort"])

    def is_descendant(self, node: str) -> bool:
        try:
            # See `git help merge-base` for more.
            # Note that this function is trying to determine if a commit is a
            # descendant, but `merge-base` supports checking for an ancestor. These
            # are the inverse of each other.
            self.git_out(["merge-base", "--is-ancestor", node, self.required_revset[0]])
        except CommandError as e:
            # Exit code 1 means the commit is not a descendant.
            if e.status == 1:
                return False

            # Any status > 1 is a command error - send that up to the user.
            if e.status > 1:
                raise e

        # If the command ran without an error, the commit is a descendant.
        return True

    def get_repo_head_branch(self, repository: PhabricatorRepository) -> str | None:
        default_branch = repository.default_branch

        remotes = self.get_base_remotes()

        for remote in remotes:
            if not self.is_cinnabar_required:
                unified_head = f"remotes/{remote}/{default_branch}"
            else:
                unified_head = f"remotes/{remote}/bookmarks/{default_branch}"

            if self.is_node(unified_head):
                return unified_head

    def fetch_from_upstream(self) -> None:
        """Fetch latest changes from upstream remote without merging."""
        try:
            self.git_call(["fetch", "--multiple"] + self.get_base_remotes())
        except CommandError as e:
            raise Error(f"Failed to fetch from upstream: {str(e)}")

    def uplift_commits(self, dest: str, commits: list[Commit]) -> list[Commit]:
        # Branch name for the uplift.
        mozphab_uplift_branch = f"{self.branch}_uplift"

        # Create a new branch at the location of the tip of the revset.
        self.git_call(["switch", "-c", mozphab_uplift_branch, self.required_revset[-1]])

        try:
            # Rebase from the other end of the revset onto our target, specifying
            # our revset start rev as the base, since moz-phab on Git uses the base
            # commit as the revset start, unlike Mercurial.
            self.git_call(["rebase", "--onto", dest, self.required_revset[0]])
        except CommandError as exc:
            raise Error(
                f"Rebasing your uplift commits {self.revset} onto {dest} failed.\n\n"
                "This means your patch will fail to apply on landing due to conflicts "
                "with your desired uplift train.\n\n"
                f"Try rebasing the {mozphab_uplift_branch} branch onto {dest} "
                "manually, "
                "resolving merge conflicts, and resubmitting."
            ) from exc

        # Update revset.
        current = self.get_current_node()
        base_rev = f"{current}~{len(commits)}"
        self.revset = self._revparse(base_rev), current

        # Get new commit stack and raise if we can't detect any - this shouldn't happen.
        new_commits = self.commit_stack()
        if not new_commits:
            raise ValueError("Didn't find any new commits after rebase!")

        # Get new commit stack and update.
        return new_commits

    def _rebase(self, newbase: str, upstream: str) -> None:
        self.git_call(["rebase", "--quiet", "--onto", newbase, upstream])

    def rebase_branch(self, branch: str, newbase: str, upstream: str) -> None:
        """Rebase `branch` from `upstream` onto `newbase` without checking it out.

        This rewrites all the commits in `upstream..branch` into new commits rooted in
        `newbase`, reusing the git tree object of the original commit.

        The branch reference is then updated to the last-rewritten commit.

        """
        # Get list of commits from upstream.
        commits = self.get_commits_info(upstream, branch)

        # Rebase each commit on the precedent.
        base = newbase
        for c_info in commits:
            if not c_info:
                continue
            commit = self._commit_from_info(c_info)
            # `_commit_from_info` parses `tree_hash` and `author_date` as necessary for
            # `commit_tree`, even if the `Commit` object allows them to be `None`.
            base = self.commit_tree(
                base,
                commit.tree_hash,
                commit.message,
                commit.author_name,
                commit.author_email,
                commit.author_date,
            )
        # Update the branch ref to use the updated commit tree.
        self.git_call(["update-ref", branch, base])

    def read_blobs(self, blobs: list[str]) -> dict[str, bytes]:
        """Return the content of each blob, read by a single `git cat-file`."""
        if not blobs:
            return {}

        output = self.git_out_binary(
            ["cat-file", "--batch"],
            input="".join(f"{blob}\n" for blob in blobs).encode(),
        )
        contents = {}
        position = 0
        for blob in blobs:
            end = output.find(b"\n", position)
            header = output[position:end].decode("utf-8")
            name, _, size = header.partition(" blob ")
            if end == -1 or name != blob or not size.isdigit():
                raise Error(f"Failed to read the blob {blob}: {header}")
            contents[blob] = output[end + 1 : end + 1 + int(size)]
            # The content is followed by a line feed.
            position = end + int(size) + 2
        return contents

    def parse_diff_change(
        self,
        record: RawRecord,
        diff: Diff,
        blobs: dict[str, bytes],
        less_context: bool = False,
        patch: bytes | None = None,
    ) -> Diff.Change:
        """Parse the changes provided in raw `git` response.

        `blobs` holds the content of the blobs of the change. `patch` is the
        patch of the file from `get_diffs`, used in place of calling `git diff`
        when it has the context the file needs.

        Returns a Diff.Change object.
        """
        a_blob, b_blob = record.old_blob, record.new_blob
        a_path, b_path = record.old_path, record.new_path

        # create a Change object
        change = diff.change_for(b_path)

        # Extract the bodies of blobs to compare
        if a_blob == NULL_SHA1:
            a_blob, a_bytes = None, b""
        else:
            a_bytes = blobs[a_blob]

        if b_blob == NULL_SHA1:
            b_blob, b_bytes = None, b""
        else:
            b_bytes = blobs[b_blob]

        file_size = max(len(a_bytes), len(b_bytes))
        telemetry().submission.files_size.accumulate(file_size)

        # Detect if we're binary, and generate a unified diff
        if (
            b"\0" in a_bytes
            or b"\0" in b_bytes
            or file_size > environment.MAX_TEXT_SIZE
        ):
            change.binary = True

        a_body = b_body = ""
        if not change.binary and a_bytes:
            try:
                a_body = str(a_bytes, "utf-8")
            except UnicodeDecodeError:
                change.binary = True

        if not change.binary and b_bytes:
            try:
                b_body = str(b_bytes, "utf-8")
            except UnicodeDecodeError:
                change.binary = True

        if change.binary:
            change.set_as_binary(
                a_body=a_bytes,
                a_mime=mimetypes.guess_type(a_path)[0] or "",
                b_body=b_bytes,
                b_mime=mimetypes.guess_type(b_path)[0] or "",
            )

        else:
            # We can only diff changed blobs.
            if a_blob == b_blob:
                # No changes in the file contents.
                lines = create_hunk_lines(a_body, " ", False)[0]
                if lines:
                    change.hunks.append(
                        Diff.Hunk(
                            old_off=1,
                            old_len=len(lines),
                            new_off=1,
                            new_len=len(lines),
                            lines=lines,
                        )
                    )
            elif a_blob is None:
                # The file is created.
                lines, eof_missing_newline = create_hunk_lines(b_body, "+")
                if lines:
                    new_len = len(lines)
                    if eof_missing_newline:
                        new_len -= 1
                    change.hunks.append(
                        Diff.Hunk(
                            old_off=0,
                            old_len=0,
                            new_off=1,
                            new_len=new_len,
                            lines=lines,
                        )
                    )

            elif b_blob is None and file_size:
                # The file is removed.
                lines, eof_missing_newline = create_hunk_lines(a_body, "-")
                if lines:
                    old_len = len(lines)
                    if eof_missing_newline:
                        old_len -= 1
                    change.hunks.append(
                        Diff.Hunk(
                            old_off=1,
                            old_len=old_len,
                            new_off=0,
                            new_len=0,
                            lines=lines,
                        )
                    )
            elif b_blob is not None:
                # There are changes in the file.
                if less_context or file_size > environment.MAX_CONTEXT_SIZE:
                    context_size = 100
                else:
                    context_size = environment.MAX_CONTEXT_SIZE

                diff_args = [
                    "diff",
                    "--submodule=short",
                    "--no-ext-diff",
                    "--no-color",
                    "--no-textconv",
                    *DIFF_HUNK_OPTIONS,
                    "-U%s" % context_size,
                    a_blob,
                    b_blob,
                ]
                # `get_diffs` only reduces the context of its patches for
                # `less_context`, not for a file over MAX_CONTEXT_SIZE.
                needs_less_context = context_size == 100 and not less_context
                if patch is None or needs_less_context:
                    patch = self.git_out_binary(diff_args)
                change.from_git_diff(patch.decode("utf-8"))

        diff.set_change_kind(
            change,
            record.status[0],
            record.old_mode,
            record.new_mode,
            a_path,
            b_path,
        )

        return change

    def get_diff(self, commit: Commit, less_context: bool = False) -> Diff:
        """Create a Diff object with changes."""
        return self.get_diffs([commit], less_context)[0]

    def get_diffs(
        self, commits: list[Commit], less_context: bool = False
    ) -> list[Diff]:
        """Create the Diff object of each commit.

        The commits are read with one `git diff-tree` and one `git cat-file`. A
        file is only diffed on its own when its patch can't be used.
        """
        if not commits:
            return []

        nodes = [commit.node for commit in commits]
        context_size = 100 if less_context else environment.MAX_CONTEXT_SIZE
        boundary = f"--{uuid.uuid4().hex}--"
        output = self.git_out_binary(
            [
                "diff-tree",
                "--stdin",
                # Print the commits without changes too, to match them with `nodes`.
                "--always",
                f"--format={boundary}%H",
                "-r",
                "--patch-with-raw",
                "-z",
                "-M",
                "-C",
                "--no-abbrev",
                "--full-index",
                "--no-ext-diff",
                "--no-color",
                "--no-textconv",
                *DIFF_HUNK_OPTIONS,
                f"-U{context_size}",
            ],
            input="".join(f"{node}\n" for node in nodes).encode(),
        )
        changes = split_diff_tree(output, nodes, boundary)

        blobs = self.read_blobs(
            list(
                {
                    blob: None
                    for node_changes in changes
                    for change in node_changes
                    for blob in (change.record.old_blob, change.record.new_blob)
                    if blob != NULL_SHA1
                }
            )
        )

        diffs = []
        for node_changes in changes:
            diff = Diff()
            for change in node_changes:
                self.parse_diff_change(
                    change.record,
                    diff,
                    blobs,
                    less_context,
                    change.patch if change.has_hunks else None,
                )
            diffs.append(diff)

        return diffs

    def check_vcs(self) -> bool:
        if self.is_cinnabar_required and not self.is_cinnabar_installed:
            logger.warning(
                "Git Cinnabar extension is required to work on this repository."
            )

        return True

    def validate_email(self) -> None:
        """Validate the user's configured email (user.email)."""
        if not is_valid_email(self.git.email):
            raise Error(
                f"Your email configured with git ({self.git.email}) is not a valid "
                f"format.\n"
                f"Please run `git config user.email someone@example.com` to set "
                f"the correct value.\n"
                "\n"
                "You can also run `git commit --amend "
                f'--author="Author Name <someone@example.com>" --no-edit` to amend '
                f"the most recent commit."
            )
