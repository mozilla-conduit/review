# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

from __future__ import annotations

import json
import mimetypes
import os
import re
import sys
import time
import uuid
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from functools import lru_cache, partial
from typing import (
    Any,
    NoReturn,
    cast,
)

import hglib
import hglib.client
from packaging.version import Version

from mozphab import environment

from .commits import Commit
from .conduit import ConduitAPI
from .diff import Diff
from .exceptions import CommandError, Error, NotFoundError
from .helpers import (
    create_hunk_lines,
    is_valid_email,
    parse_config,
    short_node,
    temporary_file,
    which_path,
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
from .spinner import clear_terminal_line, wait_message
from .subprocess_wrapper import debug_log_command, profiler_marker
from .telemetry import telemetry
from .vcs import Vcs

MINIMUM_MERCURIAL_VERSION = Version("4.3.3")

# Map the flags reported by `hg files -T {flags}` onto `git` file modes.
HG_FLAGS_TO_FILE_MODE = {
    "l": "120000",
    "x": "100755",
}
DEFAULT_FILE_MODE = "100644"

# Commit messages used by the bots that merge autoland into mozilla-central.
# The naming changed when the repos were renamed from mozilla-central/autoland
# to firefox-main/firefox-autoland. Only the start of the description is
# matched: landings until 2025-04 used "Merge autoland to mozilla-central.
# a=merge" and other suffixed variants.
LANDING_MERGE_DESC_REVSET = (
    "re:^Merge (autoland to mozilla-central|firefox-autoland to firefox-main)"
)


class HgPhase(str, Enum):
    """The phases of a Mercurial commit."""

    PUBLIC = "public"
    DRAFT = "draft"
    SECRET = "secret"


@dataclass(frozen=True)
class FileChange:
    """A file touched by a commit, with the method that describes it in a `Diff`."""

    filename: str
    kind: str
    func: Callable[[Diff.Change, str, str, str, str], None]
    old_filename: str | None = None


class Mercurial(Repository):
    def __init__(
        self,
        path: str,
        options: RepositoryOptions = DEFAULT_REPOSITORY_OPTIONS,
        *,
        conduit: ConduitAPI,
    ) -> None:
        dot_path = os.path.join(path, ".hg")
        if not os.path.isdir(dot_path):
            raise ValueError("%s: not a hg repository" % path)
        logger.debug("found hg repo in %s", path)

        super().__init__(path, dot_path, options=options, conduit=conduit)
        self.vcs = Vcs.HG
        self._hg_binary = options.hg_command[0]
        # Set by `select_stack` once the commit range is known.
        self.revset = ""
        self.strip_nodes = []
        self.status = None
        # Set by `configure` when the obsstore has to be removed on cleanup.
        self.obsstore = ""
        self.unlink_obsstore = False
        self.use_evolve = False
        self.use_topic = False
        self.has_mq = False
        self.has_shelve = False
        # Set by `before_submit` to the commit to restore afterwards.
        self.previous_bookmark = ""
        self.has_temporary_bookmark = False
        self.username = ""

        # Check for `hg` presence
        if not which_path(self._hg_binary):
            raise Error(f"Failed to find hg executable ({self._hg_binary})")

        self.config_options = {}
        self._safe_config_options = {}
        self.extra_options = {}
        self._safe_mode = False
        self._repo_path = path
        # `hglib` spawns `hg` from this global, which it types as its default
        # value, so the configured path needs a cast to be assignable.
        hglib.HGPATH = cast(Any, self._hg_binary)
        self.cached_repository = None
        self._configs = []
        major, minor, micro, *_ = self.repository.version
        self.mercurial_version = Version(f"{major}.{minor}.{micro}")
        self.vcs_version = str(self.mercurial_version)
        if self.mercurial_version < MINIMUM_MERCURIAL_VERSION:
            raise Error(
                f"You are currently running Mercurial {self.mercurial_version}.  "
                f"Mercurial {MINIMUM_MERCURIAL_VERSION} or newer is required."
            )

        # Some Mercurial commands require the current working directory to be
        # set to the repository root (eg. `hg files`).
        os.chdir(self._repo_path)

    @property
    def repository(self) -> hglib.client.hgclient:
        """Returns the hglib.hgclient instance.

        If the config has changed, recreate the instance.
        """
        configs = [f"{key}={value}" for key, value in self.get_config_options()]
        configs.sort()
        # returns the repo instance if the config has not changed.
        if self.cached_repository is not None and self._configs == configs:
            return self.cached_repository

        if self.cached_repository:
            self.cached_repository.close()

        self._configs = configs
        self.cached_repository = hglib.open(
            self._repo_path, encoding="UTF-8", configs=configs
        )
        return self.cached_repository

    def get_config_options(self) -> list[tuple]:
        """Returns the `--config` options for `hg`.

        Updated with the safe ones when safe mode is used.
        """
        options = dict(self.config_options)
        if self._safe_mode:
            options.update(self._safe_config_options)
        return list(options.items())

    @classmethod
    def is_repo(cls, path: str) -> bool:
        """Quick check for repository at specified path."""
        return os.path.exists(os.path.join(path, ".hg"))

    @staticmethod
    def _get_extension(extension: str, hg_config: dict) -> str | None:
        for prefix in ("extensions.%s", "extensions.hgext.%s"):
            field = prefix % extension
            if field in hg_config:
                return hg_config.get(field, "")
        return None

    @staticmethod
    def get_extensions(setting_names: Iterable[str]) -> list[str]:
        """Return the extensions enabled by the given `hg` setting names."""
        return sorted(
            re.sub(r"^extensions\.(?:hgext\.)?", "", name)
            for name in setting_names
            if name.startswith("extensions.")
        )

    def is_worktree_clean(self) -> bool:
        status = self._status()
        return not status["T"]

    def hg(self, command: list[str], **kwargs: Any) -> None:
        """Run `hg`, printing its output."""
        self.hg_run(command, capture=False, **kwargs)

    def hg_run(
        self,
        command: list[str],
        capture: bool = True,
        expect_binary: bool = False,
        strip: bool = True,
        never_log: bool = False,
    ) -> Any:
        """Run `hg`, returning its output when `capture` is set.

        Call `hg` or one of the `hg_out*` methods below, which name the type they
        return.
        """

        def error_handler(exit_code: int, stdout: bytes, stderr: bytes) -> NoReturn:
            if not capture:
                clear_terminal_line()
                if stderr:
                    print(stderr.decode(), file=sys.stderr, end="")
                if stdout:
                    print(stdout.decode(), end="")

            if not never_log:
                if stderr:
                    logger.debug(stderr.decode().rstrip())
                if stdout:
                    logger.debug(stdout.decode().rstrip())

            raise CommandError(
                "command '%s' failed to complete successfully"
                % command_bytes[0].decode(),
                exit_code,
            )

        for arg, value in self.extra_options.items():
            command.extend([arg, value])

        debug_log_command(["hg"] + command)
        command_bytes = [c.encode() for c in command]
        with profiler_marker(["hg"] + command):
            out = self.repository.rawcommand(command_bytes, eh=error_handler)

        if expect_binary:
            logger.debug("%s bytes of data received", len(out))
            return out

        out = out.decode()
        if strip:
            out = out.rstrip()
        if out and not never_log:
            logger.debug(out)

        if capture:
            return out

        clear_terminal_line()
        print(out, end="")
        return None

    def hg_out_binary(self, command: list[str], **kwargs: Any) -> bytes:
        """Run `hg` and return its raw output."""
        return self.hg_run(command, expect_binary=True, **kwargs)

    def hg_out_text(self, command: list[str], **kwargs: Any) -> str:
        """Run `hg` and return its output as a single string."""
        return self.hg_run(command, **kwargs)

    def hg_out(self, command: list[str], **kwargs: Any) -> list[str]:
        """Run `hg` and return its output split into lines."""
        return self.hg_out_text(command, **kwargs).splitlines()

    def hg_log_command(self, revset: str, select: str = "node") -> list[str]:
        """Build the `hg log` command for the given revset and field."""
        return ["log", "-T", "{%s}\n" % select, "-r", revset]

    def hg_log(self, revset: str, select: str = "node") -> list[str]:
        """Return the `hg log` output as lines."""
        return self.hg_out(self.hg_log_command(revset, select))

    def hg_log_text(self, revset: str, select: str = "node") -> str:
        """Return the `hg log` output as a single string."""
        return self.hg_out_text(self.hg_log_command(revset, select))

    def get_patches(self, nodes: list[str]) -> dict[str, bytes]:
        """Return the patch of each commit, with the whole files as context.

        See `Repository.get_patches`.
        """
        log = self.hg_out_binary(
            [
                "log",
                "--patch",
                "--git",
                # HGPLAIN doesn't reset the user's diff options.
                *("--config", f"diff.unified={environment.MAX_CONTEXT_SIZE}"),
                *("--config", "diff.ignorews=false"),
                *("--config", "diff.ignorewsamount=false"),
                *("--config", "diff.ignorewseol=false"),
                *("--config", "diff.ignoreblanklines=false"),
                *("-T", r"\0{node}\n"),
                *[arg for node in nodes for arg in ("-r", node)],
            ]
        )
        return parse_patches(log)

    def get_public_base_node(self, node: str) -> str | None:
        """Return the public ancestor automation should use as the diff base.

        Returns `None` when no public ancestor is reachable.
        """
        nodes = self.hg_log(f"last(ancestors({node}) and public())")
        return nodes[0] if nodes else None

    def before_submit(self) -> None:
        self.validate_email()

        # Remember the currently checked out commit.  If a bookmark is active
        # just use that, otherwise create a randomly named bookmark which will
        # be deleted in cleanup(). Mercurial will automatically move the
        # bookmark to the successors as we update commits.
        for active, bookmark in [
            line.split(" ", 1)
            for line in self.hg_out(["bookmark", "-T", "{active} {bookmark}\n"])
        ]:
            if active == "True":
                self.previous_bookmark = bookmark
                break
        else:
            self.previous_bookmark = "moz-phab_%s" % self.hg_out_text(
                ["id", "-q"], strip=True
            )
            self.has_temporary_bookmark = True
            self.hg(["bookmark", self.previous_bookmark])

    def after_submit(self) -> None:
        # Restore the previously active commit.
        self.hg(["update", self.previous_bookmark, "--quiet"])

    def cleanup(self) -> None:
        # Remove the store of obsolescence markers; if the user doesn't have evolve
        # installed mercurial will warn if this exists.
        if not self.use_evolve and self.unlink_obsstore:
            with suppress(FileNotFoundError):
                os.unlink(self.obsstore)

        if self.strip_nodes:
            # With the obsstore deleted the amended nodes are no longer hidden, so
            # we need to strip them completely from the repo.
            self.hg(["strip", "--hidden"] + self.strip_nodes)
            self.strip_nodes = []

        # Remove temporary bookmark
        if self.has_temporary_bookmark:
            bookmarks = self.hg_out(["bookmark", "-T", "{bookmark}\n"])
            if self.previous_bookmark in bookmarks:
                self.hg(["bookmark", "--delete", self.previous_bookmark])
            self.previous_bookmark = ""
            self.has_temporary_bookmark = False

    def _status(self) -> dict[str, list[str]]:
        # `hg status` is slow on large repos.  As we'll need both uncommitted changes
        # and untracked files separately, run it once and cache results.
        if self.status is None:
            self.status = {"T": [], "U": []}
            for line in self.hg_out(
                ["status", "--added", "--deleted", "--modified", "--unknown"]
            ):
                status, path = line.split(" ", 1)
                self.status["U" if status == "?" else "T"].append(path)
        return self.status

    def untracked(self) -> list[str]:
        return self._status()["U"]

    def _refresh_commit(
        self, commit: Commit, node: str, rev: str | None = None
    ) -> None:
        """Update commit's node and name from node and rev."""
        if not rev:
            rev = self.hg_log_text(node, select="rev")
        commit.node = node
        commit.name = f"{rev}:{short_node(node)}"

    def get_successor(self, node: str) -> tuple[str | None, str | None]:
        """Get the successor of the commit represented by its node.

        Returns: a tuple containing rev and node.
        """
        hg_log = self.hg_out(
            ["log"]
            + ["-T", "{rev} {node}\n"]
            + ["--hidden"]
            + ["-r", "successors(%s) and not obsolete()" % node]
        )
        if not hg_log:
            return None, None

        # Not sure the best way to handle multiple successors, so just bail out.
        if len(hg_log) > 1:
            raise Error("Multiple successors found for %s, unable to continue" % node)

        rev, successor_node = hg_log[0].split(" ", 1)
        return rev, successor_node

    def refresh_commit_stack(self, commits: list[Commit]) -> None:
        """Update all commits to point to their superseded commit."""
        for commit in commits:
            (rev, node) = self.get_successor(commit.node)
            if rev and node:
                self._refresh_commit(commit, node, rev)

        self.revset = "%s::%s" % (commits[0].node, commits[-1].node)

    def stack_range(self, commits: list[Commit]) -> tuple[str, str]:
        return short_node(commits[0].node), short_node(commits[-1].node)

    def configure(self) -> None:
        """Sets up the right environment for hg, prior to running it.

        Sets:
        - all the --config options (includes safe mode)
        - extra options
        """
        # Load hg config into hg_config.  We'll specify specific settings on
        # the command line when calling hg; all other user settings are ignored.
        # Do not parse shell alias extensions.
        hg_config = parse_config(
            self.hg_out(["config"], never_log=True),
            lambda name, value: (
                not (name.startswith("extensions.") and value.startswith("!"))
            ),
        )

        self._safe_mode = self.options.safe_mode
        self._safe_config_options.clear()
        self.config_options.clear()
        self.extra_options.clear()

        # Need to use the correct username.
        if "ui.username" not in hg_config:
            raise Error("ui.username is not configured in your hgrc")
        self._safe_config_options["ui.username"] = hg_config["ui.username"]
        self.username = hg_config["ui.username"]

        # Always need rebase.
        self.config_options["extensions.rebase"] = ""

        # Mercurial should never paginate the response.
        self.extra_options["--pager"] = "never"

        # Perform rebases in-memory to improve performance (requires v4.5+).
        if not self._safe_mode and self.mercurial_version >= Version("4.5"):
            self.config_options["rebase.experimental.inmemory"] = "true"

        # Enable evolve if the user's currently using it.  evolve makes amending
        # commits with children trivial (amongst other things).
        ext_evolve = self._get_extension("evolve", hg_config)
        if ext_evolve is not None:
            self._safe_config_options["extensions.evolve"] = ext_evolve
            self.use_evolve = True

        # Otherwise just enable obsolescence markers, and when we're done remove
        # the obsstore we created.
        else:
            self.config_options["experimental.evolution.createmarkers"] = "true"
            self.config_options["extensions.strip"] = ""
            self.use_evolve = False
            self.obsstore = os.path.join(self.path, ".hg", "store", "obsstore")
            self.unlink_obsstore = not os.path.exists(self.obsstore)

            # Warn users that `evolve` is not enabled and direct
            # them to `mach vcs-setup`.
            logger.warning(
                "moz-phab detected that hg isn't configured with `evolve`. This "
                "usually causes severe performance issues. Run `./mach vcs-setup` "
                "to configure evolve."
            )

        # User may wish to use topics rather than bookmarks.
        ext_topic = self._get_extension("topic", hg_config)
        if ext_topic is not None:
            self._safe_config_options["extensions.topic"] = ext_topic
            self.use_topic = True

        # This script interacts poorly with mq.
        ext_mq = self._get_extension("mq", hg_config)
        self.has_mq = ext_mq is not None
        if self.has_mq:
            self._safe_config_options["extensions.mq"] = ext_mq

        # `shelve` is useful for dealing with uncommitted changes; track if it's
        # currently enabled so we can tailor our error accordingly.
        self.has_shelve = self._get_extension("shelve", hg_config) is not None

        # Disable the user's hgrc file, to ensure we run without rogue extensions.
        if self._safe_mode:
            os.environ["HGRCPATH"] = ""
            options = self.get_config_options()
            logger.debug(
                "hg extensions (safe mode): %s",
                ", ".join(self.get_extensions(name for name, _value in options)),
            )
        else:
            logger.debug(
                "hg extensions: %s",
                ", ".join(self.get_extensions(hg_config)),
            )

    def select_stack(self, selection: StackSelection) -> None:
        """Set the revset from `selection`."""
        # Set the default start revision.
        if selection.start_rev == environment.DEFAULT_START_REV:
            if selection.single:
                start_rev = selection.end_rev
            else:
                start_rev = "ancestors(.) and not public() and not obsolete()"
        else:
            start_rev = selection.start_rev

        # Resolve to nodes as that's nicer to read.
        try:
            start = self.hg_log(start_rev)[0]
        except IndexError:
            if selection.start_rev == environment.DEFAULT_START_REV:
                raise Error("Failed to find draft commits to submit")
            else:
                raise Error("Failed to start of commit range: %s" % selection.start_rev)

        if selection.single:
            self.revset = start
            return

        end_rev = selection.end_rev

        try:
            end = self.hg_log(end_rev)[0]
        except IndexError:
            raise Error("Failed to end of commit range: %s" % end_rev)

        self.revset = "%s::%s" % (short_node(start), short_node(end))

    def commit_stack(
        self, single: bool = False, force_delete: bool = False
    ) -> list[Commit]:
        # Grab all the info we need about the commits, using randomness as a delimiter.
        boundary = "--%s--\n" % uuid.uuid4().hex
        hg_log = self.hg_out_text(
            ["log"]
            + [
                "-T",
                "{rev}\n{node}\n{date|hgdate}\n{author|person}\n{author|email}\n"
                "{desc}%s" % boundary,
            ]
            + ["-r", self.revset],
            strip=False,
        )[: -len(boundary)]

        # Guard against conditions where the stack is empty (see bug 1547083).
        if not hg_log:
            return []

        commits = []
        nodes = []
        branching_children = []
        for log_line in hg_log.split(boundary):
            rev, node, author_date, author_name, author_email, desc = log_line.split(
                "\n", 5
            )
            desc = desc.splitlines()

            children = self.hg_log("children(%s)" % node)
            if len(children) > 1 and not self.use_evolve:
                branching_children.extend(children)

            commits.append(
                Commit(
                    name=f"{rev}:{short_node(node)}",
                    node=node,
                    submit=True,
                    orig_node=node,
                    title=desc[0],
                    title_preview=desc[0],
                    body="\n".join(desc[1:]).lstrip("\n").rstrip(),
                    bug_id=None,
                    reviewers={"request": [], "granted": []},
                    rev_id=None,
                    author_date_epoch=int(author_date.split(" ")[0]),
                    author_name=author_name,
                    author_email=author_email,
                )
            )
            nodes.append(node)

        if branching_children:
            will_be_deleted = [
                short_node(c) for c in branching_children if c not in nodes
            ]
            msg = "following commits will be DELETED:\n%s" % will_be_deleted
            if not force_delete:
                raise Error(
                    "DAG branch point detected. Please install the evolve extension.\n"
                    "(https://www.mercurial-scm.org/doc/evolution/)\n"
                    "If you continue with `--force-delete` the %s" % msg
                )
            else:
                logger.warning("`--force-delete` used. The %s", msg)

        return commits

    def is_node(self, node: str) -> bool:
        try:
            self.hg_out(["identify", "-q", "-r", node])
        except CommandError:
            return False

        return True

    def check_node(self, node: str) -> str:
        if not self.is_node(node):
            raise NotFoundError()

        return node

    def is_public(self, node: str) -> bool:
        """Return `True` if `node` is a public (landed) commit."""
        return self.hg_log_text(node, select="phase") == HgPhase.PUBLIC

    def get_latest_landing_node(self, before: int | None = None) -> str | None:
        """Return the most recent autoland-to-mozilla-central merge in the repo."""
        branch = self.get_repo_head_branch(self.phabricator_repository)
        scope = f"ancestors({branch})" if branch else "public()"
        if before:
            before_str = datetime.fromtimestamp(before, tz=timezone.utc).strftime(
                "%Y-%m-%d %H:%M:%S+0000"
            )
            scope = f"{scope} and date('<{before_str}')"
        revset = f"last({scope} and desc('{LANDING_MERGE_DESC_REVSET}'))"
        try:
            return self.hg_log_text(revset) or None
        except CommandError:
            # `branch` may not be present locally (eg. this checkout never
            # pulled it), which makes the revset invalid.
            return None

    def get_current_node(self) -> str:
        """Return the node currently checked out in the working directory."""
        return self.hg_log_text(".")

    def get_current_branch(self) -> str | None:
        """Return the active bookmark, or None when none is active."""
        try:
            return (
                self.hg_out_text(["log", "-r", ".", "-T", "{activebookmark}"]) or None
            )
        except (CommandError, OSError):
            return None

    def resolve_node(self, ref: str) -> str:
        """Return the node `ref` (a branch, bookmark, or other revision) resolves to."""
        return self.hg_log_text(ref)

    def checkout(self, node: str) -> None:
        self.hg(["update", "--quiet", node])

    def commit(self, body: str) -> None:
        """Commit the changes in the working directory."""
        with temporary_file(body) as temp_f:
            self.hg(["commit", "--logfile", temp_f])

    def before_patch(
        self,
        node: str,
        refs: PatchRefs,
        name: str | None = None,
        assume_yes: bool = False,
    ) -> PatchAttempt:
        """Prepare repository to apply the patches.

        Args:
            node - SHA1 or revision of the base commit
            refs - the bookmark/topic to be created
            assume_yes - unused, as Mercurial has nothing to confirm
        """
        # Checkout sha
        if node:
            with wait_message("Checking out %s.." % short_node(node)):
                self.checkout(node)
            logger.info("Checked out %s", short_node(node))

        bookmark_name = None
        if name and refs.create_bookmark:
            bookmarks = self.hg_out(["bookmarks", "-T", "{bookmark}\n"])
            bookmark_name = name
            i = 0
            while bookmark_name in bookmarks:
                i += 1
                bookmark_name = "%s_%s" % (name, i)

            self.hg(["bookmark", bookmark_name])
            logger.info("Bookmark set to %s", bookmark_name)

        if name and self.use_topic and refs.create_topic:
            topics = self.hg_out(["topics", "-T", "{topic}\n"])
            topic_name = name
            i = 0
            while topic_name in topics:
                i += 1
                topic_name = "%s_%s" % (name, i)

            self.hg(["topic", topic_name])

        return PatchAttempt(node, branch=bookmark_name)

    def apply_patch(
        self,
        diff: str,
        body: str,
        author: str | None,
        author_date: int | None,
        attempt: PatchAttempt | None = None,
    ) -> None:
        # Import the diff to apply the changes then commit separately to
        # ensure correct parsing of the commit message.
        with temporary_file(diff) as diff_file, temporary_file(body) as msg_file:
            # Apply the patch with `--no-commit`, with file rename detection
            # (similarity). Using 95 as the similarity to match automv's default.
            self.hg(["import", "--no-commit", "-s", "95", diff_file, "--quiet"])

            commit_cmd = ["commit", "--logfile", msg_file]
            if author:
                commit_cmd.extend(["--user", author])
            if author_date:
                commit_cmd.extend(["--date", f"{author_date} 0"])

            self.hg(commit_cmd)

    def format_patch(
        self,
        diff: str,
        body: str,
        author: str | None,
        author_date: int | None,
        include_preamble: bool = False,
    ) -> str:
        # To preserve the original behavior of `--raw` with Mercurial repos, the
        # preamble is always included, whatever `include_preamble` says.
        changeset = ["# HG changeset patch"]
        if author:
            changeset.append("# User {}".format(author))
        if author_date:
            changeset.append("# Date {} 0".format(author_date))
        changeset.extend([body, diff])
        return "\n".join(changeset)

    def _amend_commit_body(self, node: str, body: str) -> None:
        with temporary_file(body) as body_file:
            self.checkout(node)
            self.hg(["commit", "--amend", "--logfile", body_file])

    def _get_parent(self, node: str) -> str:
        return self.hg_out_text(["log", "-T", "{node}", "-r", "parents(%s)" % node])

    def finalize(self, commits: list[Commit]) -> None:
        """Rebase stack children commits if needed."""
        # Currently we do all rebases in `amend_commit` if the evolve extension
        # is not installed.

        if not self.use_evolve:
            return

        parent = None
        for commit in commits:
            commit_parent = self._get_parent(commit.node)
            if parent and parent.node not in commit_parent:
                self.rebase_commit(commit, parent)
                (rev, node) = self.get_successor(commit.node)
                if rev and node:
                    self._refresh_commit(commit, node, rev)

            parent = commit

    def amend_commit(self, commit: Commit, commits: list[Commit]) -> None:
        updated_body = commit.message
        current_body = self.hg_out_text(["log", "-T", "{desc}", "-r", commit.node])
        if current_body == updated_body:
            logger.debug("not amending commit %s, unchanged", commit.name)
            return

        # Find our position in the stack.
        parent_node = None
        first_child = None
        is_parent = True
        for stack_commit in commits:
            if stack_commit.node == commit.node:
                is_parent = False
            elif is_parent:
                parent_node = stack_commit.node
            elif not first_child:
                first_child = stack_commit
                break

        # Track children of this commit which aren't part of the stack.
        stack_nodes = [stack_commit.node for stack_commit in commits]
        non_stack_children = [
            n for n in self.hg_log(f"children({commit.node})") if n not in stack_nodes
        ]

        if self.use_evolve:
            # If evolve is installed this is trivial.
            self._amend_commit_body(commit.node, updated_body)

        elif not first_child and not non_stack_children:
            # Without evolve things are much more exciting.

            # If there's no children we can just amend.
            self._amend_commit_body(commit.node, updated_body)

            # This should always result in an amended node, but we need to be
            # extra careful not to strip the original node.
            amended_node = self.hg_log_text(".")
            if amended_node != commit.node:
                self.strip_nodes.append(commit.node)

        else:
            # Brace yourself.  We need to create a dummy commit with the same parent as
            # the commit, rebase a copy of the commit onto the dummy, amend, rebase the
            # amended commit back onto the original parent, rebase the children onto
            # that, then strip the original commit and dummy commits.

            # Find a parent for the first commit in the stack
            if not parent_node:
                parent_node = self.hg_log(f"parents({commit.node})")[0]

            # Create the dummy commit.
            self.checkout(parent_node)
            self.hg(
                ["commit"]
                + ["--message", "dummy"]
                + ["--config", "ui.allowemptycommit=true"]
            )
            dummy_node = self.hg_log_text(".")

            # Rebase a copy of this commit onto the dummy.
            self.hg(["rebase", "--keep", "--rev", commit.node, "--dest", dummy_node])
            rebased_node = self.hg_log_text("children(.)")

            # Amend.
            self._amend_commit_body(rebased_node, updated_body)
            amended_node = self.hg_log_text(".")

            # Rebase back onto parent
            self.hg(["rebase"] + ["--source", amended_node] + ["--dest", parent_node])
            rebased_amended_node = self.hg_log_text(".")

            # Update the commit object now.
            original_node = commit.node
            self._refresh_commit(commit, rebased_amended_node)

            # Note what nodes need to be stripped when we're all done.
            self.strip_nodes.extend([original_node, dummy_node])

            # And rebase children.
            if first_child:
                self.rebase_commit(first_child, commit)

        # Ensure our view of the stack is up to date.
        self.refresh_commit_stack(commits)

        # Commits that aren't part of the stack need to be re-parented.
        for node in non_stack_children:
            self.hg(["rebase", "--source", node, "--dest", commit.node])

    def is_descendant(self, node: str) -> bool:
        # Query the log for all commits that are both in the revset and descendants of
        # `node`. If we get any results, then our revset is already based off of `node`.
        out = self.hg_out_text(
            ["log", "-r", f"{node}:: and {self.revset}", "-T", "{node}\n"],
        )

        # If the command output is empty, our revset does not descend from `node`.
        if not out:
            return False

        return True

    def get_repo_head_branch(self, repository: PhabricatorRepository) -> str | None:
        shortname = repository.short_name
        if not self.is_node(shortname):
            return None

        return shortname

    def rebase_commit(self, source_commit: Commit, dest_commit: Commit) -> None:
        self.hg(
            ["rebase"] + ["--source", source_commit.node] + ["--dest", dest_commit.node]
        )

    def rebase_node(self, source_node: str, dest_node: str) -> None:
        # `--source`/`--base` both move `source_node` itself along with its
        # descendants. We only want the descendants (source_node is a shared
        # ancestor, eg. a public commit, that must stay put), so select the
        # exact range with a revset instead: everything reachable from the
        # working copy but not from `source_node`.
        revset = f"({source_node}::.)-{source_node}"
        if not self.hg_log_text(revset):
            # Nothing to move.
            return

        # The range's parent may already be `dest_node` (possibly spelled
        # differently, eg. a revision number vs. its full node hash), in
        # which case there's nothing to move either; `hg rebase` would
        # error with "nothing to rebase" instead of no-oping like `git
        # rebase` does.
        if not self.hg_log_text(f"parents(min({revset})) - {dest_node}"):
            return
        self.hg(["rebase", "-r", revset, "-d", dest_node])

    def abort_rebase(self) -> None:
        """Abort the rebase left in progress by a conflict."""
        # A rebase that failed before starting (eg. on invalid arguments)
        # leaves nothing to abort.
        with suppress(CommandError):
            self.hg(["rebase", "--abort"])

    def fetch_from_upstream(self) -> None:
        """Fetch latest changes from upstream remote without merging."""
        try:
            # Pull without updating working directory
            self.hg(["pull"])
        except CommandError as e:
            raise Error(f"Failed to fetch from upstream: {str(e)}")

    def uplift_commits(self, dest: str, commits: list[Commit]) -> list[Commit]:
        try:
            out = self.hg_out_text(
                [
                    "rebase",
                    "-r",
                    self.revset,
                    "-d",
                    dest,
                    # Don't obsolete the original changesets.
                    "--keep",
                    "-T",
                    "json",
                    # Send messages to `stderr` so `stdout` is pure JSON.
                    "--config",
                    "ui.message-output=stderr",
                ],
            )
        except CommandError as exc:
            raise Error(
                f"Rebasing your uplift commits {self.revset} onto {dest} failed.\n\n"
                "This means your patch will fail to apply on landing due to conflicts "
                "with your desired uplift train.\n\n"
                f"Try rebasing with `hg rebase -r {self.revset} -d {dest} --keep`, "
                "resolving merge conflicts, and resubmitting."
            ) from exc

        # Capture the JSON output from rebase and use it to refresh our commit stack.
        # We need to do this since using `--keep` with rebase causes the newly produced
        # changesets to not be marked as successors of the original revisions, which
        # means `refresh_commit_stack` won't find any updates to make.
        nodechanges = json.loads(out)[0]["nodechanges"]

        if len(nodechanges) != len(commits):
            raise ValueError(
                f"Rebase created {len(nodechanges)} new changesets; "
                f"{len(commits)} expected"
            )

        for commit in commits:
            # We should have a single new commit for each commit we want to uplift.
            # Error out if we don't as progressing with an inconsistent stack might
            # cause behaviour we can't handle.
            new = nodechanges.get(commit.node)
            if len(new) != 1:
                raise ValueError(f"Should only have a single new item, got {new}")

            self._refresh_commit(commit, new[0])

        # Set revset to the new range of commits.
        self.revset = f"{commits[0].node}::{commits[-1].node}"

        return commits

    def check_commits_for_submit(self, commits: list[Commit]) -> None:
        # 'Greatest Common Ancestor'/'Merge Base' should be included in the revset.
        ancestor = self.hg_log_text("ancestor(%s)" % self.revset)
        if not any(commit.node == ancestor for commit in commits):
            raise Error(
                "Non-linear commit stack (common ancestor %s missing from stack)"
                % short_node(ancestor)
            )

        # Merge base needs to have a public parent.
        parent_phases = self.hg_out(
            ["log", "-T", "{phase} {node}\n", "-r", "parents(%s)" % ancestor]
        )
        for parent in parent_phases:
            (phase, node) = parent.split(" ", 1)
            if phase != HgPhase.PUBLIC:
                logger.warning(
                    "%s is based off non-public commit %s",
                    short_node(ancestor),
                    short_node(node),
                )

        # Can't submit merge requests.
        if self.hg_log("%s and merge()" % self.revset):
            raise Error("Commit stack contains a merge commit")

        # mq isn't currently supported.
        if self.has_mq and self.hg_out(["qapplied"]):
            raise Error("Found patches applied with `mq`, unable to continue")

        # Uncommitted changes can interact poorly when we update to a different commit.
        status = self._status()
        if status["T"]:
            err = [
                "%s uncommitted change%s present"
                % (len(status["T"]), " is" if len(status["T"]) == 1 else "s are")
            ]
            err.extend(
                [
                    "Commit changes, or use `hg shelve` to store uncommitted changes,",
                    "restoring with `hg unshelve` after submission",
                ]
            )
            if not self.has_shelve:
                err.append("You can enable the shelve extension via `hg config --edit`")
            raise Error("\n".join(err))

    def get_file_modes(self, commit: Commit) -> dict:
        """Get modes of the modified files."""

        # build list of modified files
        # using a -T template here doesn't output all files (eg. source files from
        # a copy operation are skipped), so we have to parse the default output
        modified_files = [
            line[2:].replace("\\", "/")  # strip leading status char and space
            for line in self.hg_out(["status", "--change", commit.node, "--copies"])
        ]

        def _to_mode_dict(mode_list: list[str]) -> dict[str, str]:
            mode_dict = {}
            for line in mode_list:
                flag, mode_path = line.split(":", 1)
                mode_dict[mode_path] = HG_FLAGS_TO_FILE_MODE.get(
                    flag, DEFAULT_FILE_MODE
                )
            return mode_dict

        # get before/after file modes
        # .arcconfig is added to the file list to try to avoid the situation where
        # none of the files specified by -I are present in the commit.
        try:
            old_modes = _to_mode_dict(
                self.hg_out(
                    ["files"]
                    + ["--rev", commit.parent]
                    + ["-T", "{flags}:{path}\n"]
                    + ["-I%s" % f for f in modified_files]
                    + ["-I.arcconfig"]
                )
            )
        except CommandError:
            # Mercurial will return an error if none of the files on the -I list are
            # valid for the specified revision.  Treat any error here as an empty
            # result.
            old_modes = {}

        new_modes = _to_mode_dict(
            self.hg_out(
                ["files"]
                + ["--rev", commit.node]
                + ["-T", "{flags}:{path}\n"]
                + ["-I%s" % f for f in modified_files]
                + ["-I.arcconfig"]
            )
        )

        # build response
        file_modes = {}
        for path in modified_files:
            if path in old_modes:
                file_modes.setdefault(path, {})
                file_modes[path]["old_mode"] = old_modes[path]
            if path in new_modes:
                file_modes.setdefault(path, {})
                file_modes[path]["new_mode"] = new_modes[path]

        return file_modes

    def get_diff(self, commit: Commit, less_context: bool = False) -> Diff:
        """Create a Diff object containing all changes for this commit."""
        self.checkout(commit.node)
        parent = self._get_parent(commit.node)
        commit.parent = parent
        file_modes = self.get_file_modes(commit)

        # Get changed files.
        file_divider = "--%s--" % uuid.uuid4().hex
        type_divider = "--%s--" % uuid.uuid4().hex
        all_files = self.hg_out_text(
            ["log"]
            + ["-r", commit.node]
            + [
                "-T",
                "{{join(file_adds, '{file_divider}')}}{type_divider}"
                "{{join(file_dels, '{file_divider}')}}{type_divider}"
                "{{join(file_mods, '{file_divider}')}}{type_divider}"
                "{{join(file_copies, '{file_divider}')}}".format(
                    file_divider=file_divider, type_divider=type_divider
                ),
            ],
        )
        fn_adds, fn_dels, fn_mods, fn_renames_str = [
            fn.split(file_divider) for fn in all_files.split(type_divider)
        ]
        changes = []
        change_mod_with_context = partial(self.change_mod, less_context=less_context)

        fn_renames = []
        fn_renamed = []  # collection of `old_fn`.
        # fn_renames_str is returning "new filename (old filename)"
        for fn in fn_renames_str:
            m = re.match(r"(?P<filename>[^(]+) \((?P<old_filename>[^)]+)\)", fn)
            if m:
                old_fn = m.group("old_filename")
                new_fn = m.group("filename")
                # A file can be mved only once.
                is_move = old_fn in fn_dels and old_fn not in fn_renamed
                changes.append(
                    FileChange(
                        filename=new_fn,
                        old_filename=old_fn,
                        kind="R" if is_move else "C",
                        func=change_mod_with_context,
                    )
                )
                fn_renames.append((new_fn, old_fn))
                fn_renamed.append(old_fn)

        # remove renames from adds and dels
        fn_adds = [fn for fn in fn_adds if fn and fn not in [c[0] for c in fn_renames]]
        fn_dels = [fn for fn in fn_dels if fn and fn not in [c[1] for c in fn_renames]]

        # remove empty string from mods
        fn_mods = [fn for fn in fn_mods if fn]

        changes.extend(
            FileChange(filename=fn, kind="A", func=self.change_add) for fn in fn_adds
        )
        changes.extend(
            FileChange(filename=fn, kind="D", func=self.change_del) for fn in fn_dels
        )
        changes.extend(
            FileChange(filename=fn, kind="M", func=change_mod_with_context)
            for fn in fn_mods
        )

        # Create changes.
        diff = Diff()
        for file_change in changes:
            filename = file_change.filename
            change = diff.change_for(filename)
            old_fn = file_change.old_filename or filename
            file_change.func(change, filename, old_fn, parent, commit.node)
            a_mode = (
                file_modes[old_fn]["old_mode"]
                if old_fn in file_modes and "old_mode" in file_modes[old_fn]
                else "000000"
            )
            b_mode = (
                file_modes[filename]["new_mode"]
                if filename in file_modes and "new_mode" in file_modes[filename]
                else "000000"
            )
            diff.set_change_kind(
                change, file_change.kind, a_mode, b_mode, old_fn, filename
            )

        return diff

    @lru_cache(maxsize=None)  # noqa: B019
    def hg_cat(self, filename: str, node: str) -> bytes:
        return self.hg_out_binary(["cat", "-r", node, filename])

    @lru_cache(maxsize=128)  # noqa: B019
    def get_file_meta(self, filename: str, rev: str) -> dict:
        """Collect information about the file."""
        binary = False
        bin_body = self.hg_cat(filename, rev)
        file_size = len(bin_body)
        meta: dict[str, Any] = {
            "mime": "TEXT",
            "bin_body": bin_body,
            "file_size": file_size,
        }

        if file_size > environment.MAX_TEXT_SIZE:
            binary = True

        if not binary:
            if b"\0" in bin_body:
                binary = True

        body: bytes | str = bin_body
        if not binary:
            try:
                body = str(bin_body, "utf-8")
            except UnicodeDecodeError:
                binary = True

        meta["body"] = body
        meta["binary"] = binary

        if binary:
            meta["mime"] = mimetypes.guess_type(filename)[0] or ""

        return meta

    def change_add(
        self,
        change: Diff.Change,
        filename: str,
        _old_filename: str,
        _parent: str,
        node: str,
    ) -> None:
        """Create a change about adding a file to the commit."""
        meta = self.get_file_meta(filename, node)
        telemetry().submission.files_size.accumulate(meta["file_size"])

        if meta["binary"]:
            change.set_as_binary(
                a_body=b"",
                a_mime="",
                b_body=meta["bin_body"],
                b_mime=meta["mime"],
            )
            return

        # Empty files don't have any hunks.
        if meta["file_size"] == 0:
            return

        lines, eof_missing_newline = create_hunk_lines(meta["body"], "+")
        new_len = len(lines)
        if eof_missing_newline:
            new_len -= 1

        change.hunks.append(
            Diff.Hunk(
                old_off=0,
                new_off=1,
                old_len=0,
                new_len=new_len,
                lines=lines,
            )
        )

    def change_del(
        self,
        change: Diff.Change,
        filename: str,
        _old_filename: str,
        parent: str,
        _node: str,
    ) -> None:
        """Create a change about deleting a file from the commit."""
        meta = self.get_file_meta(filename, parent)
        telemetry().submission.files_size.accumulate(meta["file_size"])

        if meta["binary"]:
            change.set_as_binary(
                a_body=meta["bin_body"],
                a_mime=meta["mime"],
                b_body=b"",
                b_mime="",
            )
            return

        # Empty files don't have any hunks.
        if meta["file_size"] == 0:
            return

        lines = create_hunk_lines(meta["body"], "-")[0]
        old_len = len(lines)

        change.hunks.append(
            Diff.Hunk(
                old_off=1,
                new_off=0,
                old_len=old_len,
                new_len=0,
                lines=lines,
            )
        )

    def change_mod(
        self,
        change: Diff.Change,
        filename: str,
        old_filename: str,
        parent: str,
        node: str,
        less_context: bool = False,
    ) -> None:
        """Create a change about modified file in the commit."""
        a_meta = self.get_file_meta(old_filename, parent)
        b_meta = self.get_file_meta(filename, node)
        file_size = max(a_meta["file_size"], b_meta["file_size"])
        telemetry().submission.files_size.accumulate(file_size)

        if a_meta["binary"] or b_meta["binary"]:
            # Binary file.
            change.set_as_binary(
                a_body=a_meta["bin_body"],
                a_mime=a_meta["mime"],
                b_body=b_meta["bin_body"],
                b_mime=b_meta["mime"],
            )
            return

        # Empty files don't have any hunks.
        if a_meta["file_size"] == 0 and b_meta["file_size"] == 0:
            return

        if a_meta["body"] == b_meta["body"]:
            # File contents unchanged.
            lines = create_hunk_lines(a_meta["body"], " ", check_eof=False)[0]
            change.hunks.append(
                Diff.Hunk(
                    old_off=1,
                    new_off=1,
                    old_len=len(lines),
                    new_len=len(lines),
                    lines=lines,
                )
            )
            return

        if less_context or file_size > environment.MAX_CONTEXT_SIZE:
            context_size = 100
        else:
            context_size = environment.MAX_CONTEXT_SIZE

        start = time.process_time()

        # Using binary here to ensure we avoid converting newlines
        git_diff = self.hg_out_binary(
            [
                "diff",
                "--git",
                "--unified",
                str(context_size),
                "--rev",
                parent,
                filename,
            ],
        ).decode("utf-8")
        change.from_git_diff(git_diff)

        if file_size > environment.MAX_CONTEXT_SIZE / 2:
            logger.debug(
                "Splitting the diff (size: %s) took %ss",
                file_size,
                time.process_time() - start,
            )

    def validate_email(self) -> None:
        email = self.extract_email_from_username()
        if not is_valid_email(email):
            raise Error(
                f"Your username configured with Mercurial ({email}) "
                f"must contain a valid email.\n"
                f"Please see https://www.mercurial-scm.org/doc/hgrc.5.html "
                f"for more information on editing your Mercurial configuration."
                f"\n\nYou can also amend a commit via "
                f'`hg commit --amend --user "username <someone@example.com>"'
            )

    def extract_email_from_username(self) -> str:
        """Extracts an email from a Mercurial username, if it exists.

        Not guaranteed to return a valid email, make sure to validate."""
        return self.username.split("<").pop().replace(">", "")
