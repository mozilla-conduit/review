from __future__ import annotations

import json
import os
import re
import sys
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from packaging.version import Version

from mozphab import environment

from .commits import Commit
from .conduit import ConduitAPI
from .diff import Diff
from .exceptions import CommandError, Error, StackSelectionError
from .git import Git
from .helpers import (
    format_as_git_patch,
    is_valid_email,
    short_node,
    temporary_binary_file,
    temporary_file,
)
from .logger import logger
from .repository import (
    DEFAULT_REPOSITORY_OPTIONS,
    PatchAttempt,
    PatchRefs,
    Repository,
    RepositoryOptions,
    StackSelection,
)
from .spinner import wait_message
from .subprocess_wrapper import (
    check_call,
    check_output,
    check_output_text,
    subprocess,
)
from .vcs import Vcs

JJ_DESCRIBE_EDITOR = str(Path(__file__).with_name("jj_describe_editor.py"))

# The ends of the current stack of mutable changes.
STACK_ROOTS = 'roots(immutable()..@- | present(@ ~ description(exact:"")))'
STACK_HEADS = 'heads(immutable()..@- | present(@ ~ description(exact:"")))'


def contained_in_template(revset: str) -> str:
    """Return the template telling whether a commit is in `revset`."""
    quoted = revset.replace("\\", "\\\\").replace('"', '\\"')
    return f'self.contained_in("{quoted}")'


IN_STACK_ROOTS = contained_in_template(STACK_ROOTS)
IN_STACK_HEADS = contained_in_template(STACK_HEADS)


def multiple_stack_ends_error(kind: str, revset: str) -> StackSelectionError:
    """Return the error for a stack with more than one of its `kind` of ends."""
    return StackSelectionError(
        f"Multiple mutable {kind} found (revset `{revset}`), unable to continue"
    )


@dataclass(frozen=True)
class LogEntry:
    """What `Jujutsu.commit_stack` asks `jj log` about a commit, one field per line."""

    author_date: str
    author_name: str
    author_email: str
    parents: str
    change_id: str
    commit_id: str
    conflict: str
    is_head: str
    is_root: str
    description: str


class Jujutsu(Repository):
    # 0.36.0 is required for `jj rebase --onto`, used by `rebase_node`.
    MIN_VERSION = Version("0.36.0")

    # `amend_commit` only uses the change ID, and leaves `Commit.node` alone.
    defers_amends = True

    # Whether `select_stack` left the ends of the default stack for `commit_stack`
    # to check.
    is_default_stack = False

    @classmethod
    def is_repo(cls, path: str) -> bool:
        """Quick check for repository at specified path."""
        return os.path.exists(os.path.join(path, ".jj"))

    # ----
    # Methods expected from callers of the `Repository` interface:
    # ----

    def __init__(
        self,
        path: str,
        options: RepositoryOptions = DEFAULT_REPOSITORY_OPTIONS,
        *,
        conduit: ConduitAPI,
    ) -> None:
        dot_path = os.path.join(path, ".jj")
        if not os.path.exists(dot_path):
            raise ValueError(f"{path}: not a Jujutsu repository")

        logger.debug("found Jujutsu repo in %s", path)

        version_str, version = self.__check_and_get_version()
        self.vcs_version = version_str
        self.__version = version

        resolved_path = Path(path).resolve(strict=True)
        logger.debug(f"resolved_path: {resolved_path}")

        # `.jj` already exists, so further issues are internal to `jj` (commonly a
        # broken config). Raise `Error` to surface them, rather than a `ValueError`.
        # Otherwise, `probe_repo` would swallow them as "Not a repository".

        try:
            self.git_path = Path(self.__check_output_text(["jj", "git", "root"]))
        except CommandError as exc:
            # `jj git root` also fails without the Git backend, so only look for
            # the backend once it failed.
            if version >= Version("0.42.0"):
                try:
                    backend_name = self.__check_output_text(
                        ["jj", "util", "backend", "name"]
                    )
                except CommandError as backend_exc:
                    message = (
                        f"{path}: `jj util backend name` failed, your `jj` config may "
                        "be broken."
                    )
                    if backend_exc.stderr:
                        message = f"{message}\n{backend_exc.stderr.rstrip()}"
                    raise Error(message)

                if backend_name != "git":
                    raise Error(
                        "Git backend is not being used for this Jujutsu repository, "
                        "which is not supported"
                    )

            message = f"{path}: `jj git root` failed, your `jj` config may be broken."
            if exc.stderr:
                message = f"{message}\n{exc.stderr.rstrip()}"
            raise Error(message)
        logger.debug(f"git_path: {self.git_path}")

        try:
            is_colocated = (
                resolved_path == self.git_path.parent and self.git_path.name == ".git"
            )
            logger.debug(f"is_colocated: {is_colocated}")
            bare_path = None if is_colocated else str(self.git_path)
            # The wrapped `Git` isn't configured, so `--safe-mode` doesn't isolate
            # its `git` calls from the user's Git configuration.
            self.git_repo = Git(
                path, bare_path=bare_path, options=options, conduit=conduit
            )
            logger.debug("Git repo initialized")
        except Exception as exc:
            raise Error(
                "internal error: failed to initialize Git repo from "
                f"{self.git_path}: {exc}"
            ) from exc

        # Populate common fields expected from a `Repository`
        super().__init__(path, dot_path, options=options, conduit=conduit)

        self.vcs = Vcs.JJ

        self.revset = None
        self.branch = None

        self.__email = self.__check_output_text(
            ["jj", "config", "get", "user.email"]
        ).rstrip()

    def __check_and_get_version(self) -> tuple[str, Version]:
        min_version = Jujutsu.MIN_VERSION

        version_re = re.compile(r"jj (\d+\.\d+\.\d+)(?:-[a-fA-F0-9]{40})?")
        try:
            jj_version_output = self.__check_output_text(["jj", "version"])
        except FileNotFoundError as exc:
            if exc.filename == "jj":
                raise Error("`jj` executable was not found.")
            raise exc

        m = version_re.fullmatch(jj_version_output)
        if not m:
            raise Error("Failed to determine Jujutsu version.")
        version = Version(m.group(1))

        if version < min_version:
            raise Error(f"`moz-phab` requires Jujutsu {min_version} or higher.")
        return m.group(0), version

    def check_vcs(self) -> bool:
        if self.is_cinnabar_required and not self.is_cinnabar_installed:
            raise Error(
                "Git Cinnabar extension is required to work on this repository."
            )

        return True

    def before_submit(self) -> None:
        self.__validate_email()

    def select_stack(self, selection: StackSelection) -> None:
        """Set the revset from `selection`.

        The ends of the default stack are left as revsets, for `commit_stack` to
        resolve and check with the `jj log` that loads the commits. Any other
        selection leaves the revset unset if there's no stack.
        """
        self.is_default_stack = (
            selection.start_rev == environment.DEFAULT_START_REV
            and (selection.single or selection.end_rev == environment.DEFAULT_END_REV)
        )
        if self.is_default_stack:
            self.revset = (
                STACK_HEADS if selection.single else STACK_ROOTS,
                STACK_HEADS,
            )
            return

        if selection.start_rev != environment.DEFAULT_START_REV:
            start_rev = selection.start_rev
        else:
            start_rev = (
                self._get_stack_end("heads", STACK_HEADS)
                if selection.single
                else self._get_stack_end("roots", STACK_ROOTS)
            )
        if not start_rev:
            return

        if selection.single:
            end_rev = start_rev
        elif selection.end_rev != environment.DEFAULT_END_REV:
            end_rev = selection.end_rev
        else:
            end_rev = self._get_stack_end("heads", STACK_HEADS)
        if not end_rev:
            return

        self.revset = (start_rev, end_rev)

    def commit_stack(
        self, single: bool = False, force_delete: bool = False
    ) -> list[Commit] | None:
        """Collect all the info about commits."""
        logger.debug(f"searching with start and end at {self.revset}")
        if not self.revset:
            # No commits found to submit
            return None

        boundary = "--%s--\n" % uuid.uuid4().hex
        # The template has an element for each field of `LogEntry`.
        log = self.cli_log_text(
            use_reversed=True,
            template="".join(
                [
                    "separate('\n', ",
                    "author.timestamp().utc().format('%FT%T%:z'), ",
                    # `separate` leaves out the empty elements, and a commit can
                    # have neither a name nor an email.
                    "author.name() ++ '\n' ++ author.email(), ",
                    "self.parents().map(|c| c.commit_id().short()).join(' '), ",
                    "change_id.short(), ",
                    "commit_id, ",
                    "conflict, ",
                    f"{IN_STACK_HEADS}, ",
                    f"{IN_STACK_ROOTS}, ",
                    "description, ",
                    f'"{boundary}"',
                    ")",
                ]
            ),
            revset=f"({self.revset[0]})::({self.revset[1]})",
            strip=False,
        )[: -len(boundary)]

        entries = []
        for log_line in log.split(boundary):
            if not log_line:
                continue  # TODO: Why would we need this? This seems suspicious.

            entries.append(LogEntry(*log_line.split("\n", len(fields(LogEntry)) - 1)))

        if self.is_default_stack:
            heads = sum(
                Jujutsu.__parse_log_bool("stack heads template segment", entry.is_head)
                for entry in entries
            )
            if heads > 1:
                raise multiple_stack_ends_error("heads", STACK_HEADS)

            roots = sum(
                Jujutsu.__parse_log_bool("stack roots template segment", entry.is_root)
                for entry in entries
            )
            if roots > 1:
                raise multiple_stack_ends_error("roots", STACK_ROOTS)

        commits = []
        first_commit_id = None
        for entry in entries:
            desc = entry.description.splitlines()
            if not desc:
                raise Error(
                    f"Change {entry.change_id} has no description set, unable to "
                    f"continue. Run `jj describe -r {entry.change_id}` and provide a "
                    "commit message."
                )

            parents = entry.parents.split(" ")
            if first_commit_id != entry.commit_id and len(parents) > 1:
                raise Error(
                    f"Multiple parents found for change {entry.change_id}, unable to "
                    "continue"
                )
            first_commit_id = first_commit_id or entry.commit_id

            is_conflicted = Jujutsu.__parse_log_bool(
                "`conflict` template segment", entry.conflict
            )
            if is_conflicted:
                raise Error(
                    f"Change {entry.change_id} is conflicted, unable to continue"
                )

            commit_epoch = int(datetime.fromisoformat(entry.author_date).timestamp())
            commits.append(
                Commit(
                    name=entry.change_id,
                    node=entry.commit_id,
                    orig_node=entry.commit_id,
                    submit=True,
                    title=desc[0],
                    title_preview=desc[0],
                    body="\n".join(desc[1:]).lstrip("\n").rstrip(),
                    bug_id=None,
                    reviewers={"request": [], "granted": []},
                    rev_id=None,
                    parent=parents[0],
                    author_date=entry.author_date,
                    author_date_epoch=commit_epoch,
                    author_name=entry.author_name,
                    author_email=entry.author_email,
                )
            )

        trees = [f"{commit.node}:./" for commit in commits]
        tree_hashes = [
            tree_hash
            for batch in Jujutsu.batch_args(trees)
            for tree_hash in self.git_repo.git_out(["rev-parse", *batch])
        ]
        for commit, tree_hash in zip(commits, tree_hashes, strict=True):
            commit.tree_hash = tree_hash

        return commits

    def after_submit(self) -> None:
        # `moz-phab submit` operations on the Jujutsu backend don't change the change
        # [sic] that the current workspace is working with—including the Git commands
        # we issue, which should be read-only. So, we don't have to do anything. Yay!
        pass

    def untracked(self) -> list[str]:
        # The files of the working copy, if it is descriptionless but changed.
        return self.__cli_log(
            revset='@ & description(exact:"") & ~empty()',
            template='self.diff().files().map(|f| f.path()).join("\n")',
        )

    def get_diff(self, commit: Commit, less_context: bool = False) -> Diff:
        """Create a Diff object with changes."""
        return self.git_repo.get_diff(commit, less_context)

    def get_diffs(
        self, commits: list[Commit], less_context: bool = False
    ) -> list[Diff]:
        """Create the Diff object of each commit."""
        return self.git_repo.get_diffs(commits, less_context)

    def get_patches(self, nodes: list[str]) -> dict[str, bytes]:
        """Return the patch of each commit, with the whole files as context.

        See `Repository.get_patches`.
        """
        return self.git_repo.get_patches(nodes)

    def amend_commit(self, commit: Commit, commits: list[Commit]) -> None:
        """Amend the commit with an updated message.

        Changing commit's message changes also its SHA1.
        All the children within the stack and bookmarks are then updated
        to keep the history.

        Args:
            commit: Information about the commit to be amended
            commits: List of commits within the stack
        """
        updated_message = commit.message

        # # TODO: apply this optimization
        # current_body = self.git_out(
        #     ["show", "-s", "--format=%s%n%b", commit.node]
        # )
        # if current_body == updated_body:
        #     logger.debug("not amending commit %s, unchanged", commit.name)
        #     return

        change_id = commit.name
        with temporary_file(updated_message) as message_path:
            with open(message_path) as message_file:
                check_call(["jj", "describe", change_id, "--stdin"], stdin=message_file)

    def amend_commits(self, amended: list[Commit], commits: list[Commit]) -> None:
        """Amend the commits with their updated messages, in a single `jj describe`.

        `jj describe` only takes a different message for each commit from its
        editor, so `jj_describe_editor.py` stands in for it. The commits are
        amended one at a time if that fails, or if `jj` would alter a message.
        """
        messages = {commit.node: commit.message for commit in amended}
        # `jj describe` removes the lines starting with `JJ:` from the editor's file.
        altered = any(
            line.startswith("JJ:")
            for message in messages.values()
            for line in message.splitlines()
        )
        if len(amended) > 1 and not altered:
            with temporary_file(json.dumps(messages)) as messages_path:
                editor = [sys.executable, JJ_DESCRIBE_EDITOR, messages_path]
                try:
                    check_call(
                        [
                            "jj",
                            "describe",
                            "--config",
                            f"ui.editor={json.dumps(editor)}",
                            *(commit.name for commit in amended),
                        ]
                    )
                    return
                except CommandError:
                    logger.warning(
                        "Failed to update the commits together, updating each of them."
                    )

        super().amend_commits(amended, commits)

    def finalize(self, commits: list[Commit]) -> None:
        pass

    def cleanup(self) -> None:
        # NOTE: This backend only `jj describe`s changes, and doesn't change them, so we
        # haven't changed any state that we might need to restore.
        pass

    def refresh_commit_stack(self, commits: list[Commit]) -> None:
        # TODO: update `commit[n].node` to match current `commit_id`s
        pass

    def stack_range(self, commits: list[Commit]) -> tuple[str, str]:
        # The change ids are still valid after `submit` rewrites the descriptions.
        return commits[0].name, commits[-1].name

    @property
    def is_cinnabar_installed(self) -> bool:
        """Check if Cinnabar extension is callable."""
        return self.git_repo.is_cinnabar_installed

    @property
    def is_cinnabar_required(self) -> bool:
        """Check if local VCS is different than the remote one."""
        return self.git_repo.is_cinnabar_required

    def get_public_node(self, node: str) -> str:
        """Return a Mercurial node if Cinnabar is required."""
        return self.git_repo.get_public_node(node)

    def is_public(self, node: str) -> bool:
        """Return `True` if `node` is an ancestor of an official remote branch."""
        return self.git_repo.is_public(node)

    def get_latest_landing_node(self, before: int | None = None) -> str | None:
        """Return the most recent autoland-to-mozilla-central merge on a remote."""
        return self.git_repo.get_latest_landing_node(before=before)

    def get_current_node(self) -> str:
        """Return the node currently checked out in the working directory."""
        return self.cli_log_text(template='commit_id ++ "\\n"', revset="@")

    def rebase_node(self, source_node: str, dest_node: str) -> None:
        # `source_node` is a shared ancestor (eg. a public commit) that must
        # stay put, so select the exact range to move with a revset instead
        # of `--source`/`--branch`, which would also move `source_node`.
        check_call(["jj", "rebase", "-r", f"{source_node}..@", "--onto", dest_node])

    def get_public_base_node(self, node: str) -> str | None:
        """Return the public ancestor automation should use as the diff base."""
        return self.git_repo.get_public_base_node(node)

    # TODO: Functionality to make `local_uplift_if_possible` work?

    def is_worktree_clean(self) -> bool:
        """Check if the working tree is clean."""
        check_call(["jj", "git", "export"])
        return True

    def check_node(self, node: str) -> str:
        """Check if the node exists.

        Consults `jj log --revisions $node` first, and:

        1. If multiple commits are found, return an error.
        2. If a single commit is found, return it as a node.
        3. If the CLI errors (which happens when there is no match,
           among other things), then fall back to the Git backend's
           behavior.

        Raises NotFoundError if none of the above yield a single commit.
        """
        try:
            commits = self.__cli_log(template='commit_id ++ "\\n"', revset=node)
            if len(commits) > 1:
                raise Error(
                    f"Multiple commits match revset `{node}`, unable to continue"
                )
            return commits[0]
        except CommandError:
            # Call the git backend as well, as it will try to resolve any
            # cinnabar hashes.
            return self.git_repo.check_node(node)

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
            refs - the bookmark to be created
            assume_yes - unused, as Jujutsu has nothing to confirm
        """

        if node:
            with wait_message("Checking out %s.." % short_node(node)):
                check_call(["jj", "new", "--quiet", node])
            logger.info("Checked out %s", short_node(node))

        if name and refs.create_branch:
            branches = set(
                self.__check_output(
                    ["jj", "bookmark", "list", "--template", 'name ++ "\n"'],
                    strip=False,
                )
            )
            branches = [re.sub("[ *]", "", b) for b in branches]
            branch_name = name
            i = 0
            while branch_name in branches:
                i += 1
                branch_name = "%s_%s" % (name, i)

            check_call(
                ["jj", "bookmark", "create", "--quiet", "--revision=@", branch_name]
            )
            logger.info("Created bookmark %s", branch_name)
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

        Unlike Git, `jj` keeps abandoned commits and bookmarks visible in
        `jj log`, so both are removed rather than left for garbage collection.
        """
        if attempt.branch:
            check_call(["jj", "bookmark", "delete", "--quiet", attempt.branch])

        # Abandoning the working-copy commit moves `@` back to the node, with a
        # new, empty commit on top.
        check_call(["jj", "abandon", "--quiet", f"{attempt.node}..@"])

    def apply_patch(
        self,
        diff: str,
        body: str,
        author: str | None,
        author_date: int | None,
        attempt: PatchAttempt | None = None,
    ) -> None:
        # NOTE: `before_patch` ensures that we are editing a new, empty commit on the
        # base we want.

        # apply the patch as a binary file to ensure the correct line endings
        # is used.
        # TODO: Use `jj`'s built-in patching facilities when it exists (see
        # <https://github.com/martinvonz/jj/issues/2702>).
        with temporary_binary_file(diff.encode("utf8")) as patch_file:
            # Determine list of new files prior to applying the patch, so we can check
            # which files do not yet exist.
            new_files = [
                Jujutsu.__root_file_fileset(path)
                for path in self.__patch_paths(patch_file)
                if not os.path.lexists(os.path.join(self.path, path))
            ]
            # NOTE: We avoid `self.git_repo.git_call` because it changes the CWD.
            self.git_repo.git.call(["apply", patch_file], cwd=self.path)

        # New files may not automatically be tracked, either due to `.gitignore`,
        # excessive file size, or `snapshot.auto-track` configuration. We must therefore
        # explicitly track them. When the list of files to track is excessively large we
        # must batch into multiple commands to remain within operating systems' maximum
        # command line lengths.
        for batch in Jujutsu.batch_args(new_files):
            check_call(
                ["jj", "file", "track", "--quiet", "--include-ignored", "--", *batch],
                cwd=self.path,
            )

        # TODO: dedupe with other `describe` usage
        with temporary_file(body) as message_path:
            with open(message_path) as message_file:
                check_call(["jj", "describe", "--quiet", "--stdin"], stdin=message_file)
        # Only set the fields Phabricator gave us, as `git` and `hg` do.
        metaedit_command = ["jj", "metaedit", "--quiet"]
        if author:
            metaedit_command.extend(["--author", author])
        if author_date is not None:
            timestamp = datetime.fromtimestamp(author_date, tz=timezone.utc).isoformat()
            metaedit_command.extend(["--author-timestamp", timestamp])

        if len(metaedit_command) > 3:
            check_call(metaedit_command)

        check_call(["jj", "new", "--quiet"])

        if attempt and attempt.branch:
            # Advance the bookmark `before_patch` created for this patch.

            check_call(
                [
                    "jj",
                    "bookmark",
                    "move",
                    "--quiet",
                    attempt.branch,
                    "--to=@-",
                ]
            )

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

    def fetch_from_upstream(self) -> None:
        """Fetch latest changes from upstream remote without merging."""
        try:
            check_call(["jj", "git", "fetch"])
        except CommandError as e:
            raise Error(f"Failed to fetch from upstream: {str(e)}")

    # ----
    # Methods private to this abstraction.
    # ----

    def __cli_log_command(
        self, *, revset: str, template: str, use_reversed: bool = False
    ) -> list[str]:
        """Build the `jj log` command for the given revset and template."""
        options = []
        if use_reversed:
            options.append("--reversed")
        return (
            [
                "jj",
                "log",
                "--no-pager",
                "--no-graph",
                "--revisions",
                revset,
                "--template",
                template,
            ]
            + options
            + ["--"]
        )

    def __cli_log(
        self, *, revset: str, template: str, use_reversed: bool = False, **kwargs: Any
    ) -> list[str]:
        """Return the `jj log` output as lines."""
        return self.__check_output(
            self.__cli_log_command(
                revset=revset, template=template, use_reversed=use_reversed
            ),
            **kwargs,
        )

    def cli_log_text(
        self, *, revset: str, template: str, use_reversed: bool = False, **kwargs: Any
    ) -> str:
        """Return the `jj log` output as a single string."""
        return self.__check_output_text(
            self.__cli_log_command(
                revset=revset, template=template, use_reversed=use_reversed
            ),
            **kwargs,
        )

    def __validate_email(self) -> None:
        """Validate the user's configured email (user.email)."""

        if not is_valid_email(self.__email):
            raise Error(
                f"Your email configured with Jujutsu ({self.__email}) is not a valid "
                f"format.\n"
                f"Please run `jj config set user.email someone@example.com …` to set "
                f"the correct value.\n"
                # NOTE: Unlike with a Git repository, it's not easy to specify a
                # custom author from the CLI. There is upstream work to track a better
                # CLI for this:
                # <https://github.com/martinvonz/jj/issues/4170>
            )

    def _get_stack_end(self, kind: str, revset: str) -> str | None:
        """Gets the first or last change of the mutable stack, _only_ if there's one.

        `revset` is `STACK_ROOTS` for the first or `STACK_HEADS` for the last, and
        `kind` names them in the error.
        """
        # TODO: Should we do something different when `config.git_remote` or
        # `options.upstream` are specified? Compare with `remotes` checks in Git impl.

        changes = self.__cli_log(template='change_id ++ "\\n"', revset=revset)
        if not changes:
            return None
        elif len(changes) > 1:
            raise multiple_stack_ends_error(kind, revset)
        return changes[0]

    def __patch_paths(self, patch_file: str) -> list[str]:
        """Return every path `patch_file` touches, relative to the repository root.

        This includes added, modified and deleted files, and both the source and
        destination of renames and copies.
        """
        output = self.git_repo.git.output_text(
            ["apply", "--numstat", "-z", patch_file], cwd=self.path, strip=False
        )
        # The output ends with a NUL, so drop the empty field left after it.
        fields = iter(output.split("\0")[:-1])
        paths = []
        for field in fields:
            _added, _deleted, path = field.split("\t", 2)
            if path:
                paths.append(path)
            else:
                # Renames and copies leave `path` empty, and are followed by
                # NUL-separated `source` and `destination` fields.
                paths.append(next(fields))
                paths.append(next(fields))
        return paths

    @staticmethod
    def __root_file_fileset(path: str) -> str:
        """Return a fileset expression matching exactly `path` relative to the root."""
        escaped = path.replace("\\", "\\\\").replace('"', '\\"')
        return f'root-file:"{escaped}"'

    @staticmethod
    def batch_args(args: list[str], max_length: int = 8192) -> Iterator[list[str]]:
        """Split `args` into batches to keep command lines within OS limits."""
        batch = []
        length = 0
        for arg in args:
            # Windows limits a command line to around 32K characters. The default
            # `max_length` comfortably keeps us within this limit even accounting for
            # the rest of the command line other than `args`, escaping, etc.
            if batch and length + len(arg) + 1 > max_length:
                yield batch
                batch = []
                length = 0
            batch.append(arg)
            length += len(arg) + 1
        if batch:
            yield batch

    @staticmethod
    def __parse_log_bool(name: str, s: str) -> bool:
        if s not in ["true", "false"]:
            raise Error(f"internal error: {name} was not `true` or `false`")
        return s == "true"

    def __check_output(self, command: list[str], **kwargs: Any) -> list[str]:
        """Run `command` and return its output as lines."""
        return check_output(command, stderr=subprocess.PIPE, **kwargs)

    def __check_output_text(self, command: list[str], **kwargs: Any) -> str:
        """Run `command` and return its output as a single string."""
        return check_output_text(command, stderr=subprocess.PIPE, **kwargs)
