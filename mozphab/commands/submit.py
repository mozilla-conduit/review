# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

from __future__ import annotations

import argparse
import concurrent.futures
import logging
import re
import shlex
import textwrap
import threading
import time
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path

import urllib3

from mozphab import environment
from mozphab.bmo import BMOAPI, BMOAPIError
from mozphab.checks import DIFF_CHECKS, OVERRIDE_HINTS, failed_checks
from mozphab.commits import AiReviewState, Commit, MergeConflictDiffs
from mozphab.conduit import ConduitAPI, ConduitAPIError, normalise_reviewer
from mozphab.config import Config
from mozphab.diff import Diff
from mozphab.exceptions import (
    CommandError,
    Error,
    NotFoundError,
    StackSelectionError,
)
from mozphab.helpers import (
    BLOCKING_REVIEWERS_RE,
    augment_commits_from_body,
    has_arc_rejections,
    move_drev_to_original,
    prompt,
    strip_differential_revision,
    strip_dontbuild,
    update_commit_title_previews,
)
from mozphab.logger import logger
from mozphab.models import (
    Bug,
    DiffCommit,
    PhabricatorRepository,
    RemoteDiff,
    Revision,
    RevisionStatus,
    Transaction,
    TransactionType,
    merge_stack_graphs,
    revision_monogram,
)
from mozphab.profiler import profiler
from mozphab.repository import Repository, StackSelection, same_changes
from mozphab.session import RepoSession
from mozphab.spinner import wait_message
from mozphab.telemetry import telemetry
from mozphab.user import UserData


@dataclass(frozen=True)
class MergeConflict:
    """The merge conflict an uplift hit, to show before its resolution."""

    # The file holding the conflicted tree as a raw unified diff.
    path: Path

    # The SHA, or a prefix of it, of the commit whose revision shows the conflict.
    commit: str

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> MergeConflict | None:
        """Build the merge conflict from `--merge-conflict` and its commit, if given."""
        if args.merge_conflict is None and args.merge_conflict_commit is None:
            return None

        if args.merge_conflict is None or args.merge_conflict_commit is None:
            raise Error(
                "`--merge-conflict` and `--merge-conflict-commit` must be used "
                "together."
            )

        return cls(path=args.merge_conflict, commit=args.merge_conflict_commit)


@dataclass(frozen=True)
class UpliftSettings:
    """What `submit` needs to know when it runs on behalf of `uplift`."""

    # The release train's repository, which the revisions are submitted to.
    repository: PhabricatorRepository

    train: str | None = None

    no_rebase: bool = False

    merge_conflict: MergeConflict | None = None


@dataclass(frozen=True)
class SubmitOptions:
    """The command line flags and config knobs that control `submit`, resolved once."""

    yes: bool = False
    interactive: bool = False
    message: str | None = None
    test_plan: str | None = None
    force: bool = False
    # The names of the diff checks to submit despite.
    bypass_check: tuple[str, ...] = ()
    bug: str | None = None
    no_bug: bool = False
    reviewers: tuple[str, ...] = ()
    blockers: tuple[str, ...] = ()
    wip: bool = False
    no_wip: bool = False
    no_stack: bool = False
    stack: StackSelection = StackSelection()
    force_delete: bool = False
    ai: bool = False
    less_context: bool = False
    force_vcs: bool = False
    # Set when `moz-phab` ran `submit` because no command was given.
    fallback: bool = False
    # Set when `submit` runs on behalf of `moz-phab uplift`.
    uplift: UpliftSettings | None = None
    # Submit without asking, unless `--interactive` is given.
    auto_submit: bool = False
    # Request AI review on new revisions, as `--ai` does for every revision.
    ai_review: bool = False
    # Make every reviewer blocking when no reviewers are given with `-r` or `-R`.
    always_blocking: bool = False
    warn_untracked: bool = True
    # Seconds between review queue reminders, or `0` to never show them.
    review_queue_reminder_frequency: int = 3600
    review_queue_reminder_include_groups: bool = True

    @property
    def is_uplift(self) -> bool:
        """Return `True` if `submit` runs on behalf of `moz-phab uplift`."""
        return self.uplift is not None

    @property
    def merge_conflict(self) -> MergeConflict | None:
        """Return the merge conflict `uplift` was given, if any."""
        return self.uplift.merge_conflict if self.uplift else None

    @property
    def can_prompt(self) -> bool:
        """Return `True` if `submit` may ask questions, which `--yes` never allows."""
        return not self.yes and (self.interactive or not self.auto_submit)

    @classmethod
    def from_args(
        cls,
        args: argparse.Namespace,
        config: Config,
        uplift: UpliftSettings | None = None,
    ) -> SubmitOptions:
        """Build the options from the parsed command line and the user's config.

        `uplift` passes its `UpliftSettings` once it has found the release train.
        """
        return cls(
            yes=args.yes,
            interactive=args.interactive,
            message=args.message,
            test_plan=args.test_plan,
            force=args.force,
            bypass_check=tuple(args.bypass_check),
            bug=args.bug,
            no_bug=args.no_bug,
            reviewers=tuple(args.reviewer or ()),
            blockers=tuple(args.blocker or ()),
            wip=args.wip,
            no_wip=args.no_wip,
            no_stack=args.no_stack,
            stack=StackSelection(
                start_rev=args.start_rev, end_rev=args.end_rev, single=args.single
            ),
            force_delete=args.force_delete,
            ai=args.ai,
            less_context=args.lesscontext,
            force_vcs=args.force_vcs,
            fallback=args.fallback,
            uplift=uplift,
            auto_submit=config.auto_submit,
            ai_review=config.ai_review,
            always_blocking=config.always_blocking,
            warn_untracked=config.warn_untracked,
            review_queue_reminder_frequency=config.review_queue_reminder_frequency,
            review_queue_reminder_include_groups=(
                config.review_queue_reminder_include_groups
            ),
        )


def morph_blocking_reviewers(commits: list[Commit]) -> None:
    """Automatically fix common typo by replacing r!user with r=user!"""

    def morph_reviewer(matchobj: re.Match[str]) -> str:
        if matchobj.group(1) == "r!":
            nick = matchobj.group(2)

            # strip trailing , or . so we can put it back later
            if nick[-1] in (",", "."):
                suffix = nick[-1]
                nick = nick[:-1]
            else:
                suffix = ""

            # split on comma to support r!a,b -> r=a!,b!
            return "r=%s%s" % (
                ",".join(["%s!" % n.rstrip("!") for n in nick.split(",")]),
                suffix,
            )
        else:
            return matchobj.group(0)

    for commit in commits:
        commit.title = BLOCKING_REVIEWERS_RE.sub(morph_reviewer, commit.title)


def amend_revision_url(body: str, new_url: str) -> str:
    """Append or replace the Differential Revision URL in a commit body."""
    body = strip_differential_revision(body)
    if body:
        body += "\n\n"
    body += "Differential Revision: %s" % new_url
    return body


def log_commit_stack_with_messages(
    commits: list[Commit],
    messages: dict[str, list[str]] | None = None,
    initial_indent: str = "",
    subsequent_indent: str = "",
    level: int = logging.WARNING,
) -> None:
    """Log the commit stack in a human readable form."""
    messages = messages or {}

    # Keep output in columns by sizing the action column to the longest rev ID.
    max_len = max(
        (
            len(f"({revision_monogram(commit.rev_id)})")
            for commit in commits
            if commit.rev_id
        ),
        default="",
    )
    action_template = f"%{max_len}s %s %s"

    for commit in reversed(commits):
        action = f"({revision_monogram(commit.rev_id)})" if commit.rev_id else "(New)"
        logger.info(action_template, action, commit.name, commit.revision_title())
        for message in messages.get(commit.name, []):
            logger.log(
                level,
                textwrap.fill(
                    message,
                    initial_indent=initial_indent,
                    subsequent_indent=subsequent_indent,
                ),
            )


def show_commit_stack(commits: list[Commit], phab_url: str) -> None:
    """Show the commits that were submitted and their URLs."""
    submitted_commits = []
    urls = {}

    for commit in commits:
        if not commit.rev_id or not commit.submit:
            continue
        submitted_commits.append(commit)
        urls[commit.name] = [f"{phab_url}/D{commit.rev_id}"]
        if commit.ai_review_state != AiReviewState.NOT_REQUESTED:
            urls[commit.name][0] += f" (AI review {commit.ai_review_state.value})"

    log_commit_stack_with_messages(submitted_commits, urls, "-> ")


def start_review_queue_check(
    session: RepoSession, commits: list[Commit], options: SubmitOptions
) -> concurrent.futures.Future | None:
    """Start counting the reviews waiting on the user, if a reminder is due.

    Returns the count as a future for `show_review_queue_reminder`, which only
    shows it once the submission is over, so `submit` can fetch it meanwhile.

    A reminder is only due when something was submitted for review; Work In
    Progress revisions aren't asking for anyone else's time yet.

    Due at most once every `submit.review_queue_reminder_frequency`
    seconds, so that submitting a series of stacks doesn't repeat it every
    time.  Setting that to zero turns the reminder off entirely.
    """
    frequency = options.review_queue_reminder_frequency
    if frequency <= 0:
        return None

    conduit = session.conduit
    user_data = session.user_data

    if not any(commit.submit and not commit.wip for commit in commits):
        return None

    # A stamp in the future means the clock moved backwards; remind rather
    # than stay quiet until it catches up.
    elapsed = int(time.time()) - (user_data.review_queue_last_reminder or 0)
    if 0 <= elapsed < frequency:
        logger.debug("Review queue reminder shown recently, skipping.")
        return None

    pending_reviews: concurrent.futures.Future = concurrent.futures.Future()

    def count_reviews() -> None:
        try:
            pending_reviews.set_result(
                conduit.get_pending_reviews(
                    include_groups=options.review_queue_reminder_include_groups
                )
            )
        except Exception as e:
            pending_reviews.set_exception(e)

    # A daemon thread doesn't keep a failed submission waiting for the count.
    threading.Thread(target=count_reviews, daemon=True).start()
    return pending_reviews


def show_review_queue_reminder(
    session: RepoSession, pending_reviews: concurrent.futures.Future | None
) -> None:
    """Remind the user of the reviews waiting on them.

    `pending_reviews` is the count `start_review_queue_check` started, if a
    reminder is due. Only users who actually have reviews pending get one.
    """
    if not pending_reviews:
        return

    now = int(time.time())
    try:
        with wait_message("Checking your review queue..."):
            count, has_more = pending_reviews.result()
    except ConduitAPIError as e:
        # The submission itself succeeded; a reminder isn't worth failing for.
        logger.debug("Failed to check the review queue: %s", e)
        return

    # Save it here so that we don't recheck over-and-over for people that have
    # no outstanding reviews.
    session.user_data.save_user_info(review_queue_last_reminder=now)

    if not count:
        return

    # `has_more` means the search hit its limit, so the queue is "100+" long.
    pending = f"{count}+" if has_more else str(count)
    plural = "" if count == 1 else "s"

    logger.warning(
        "\nYou have %s revision%s waiting on your review:\n"
        "-> %s/differential/\n"
        "(set submit.review_queue_reminder_frequency to 0 in %s to hide this)",
        pending,
        plural,
        session.repo.phab_url,
        session.config.filename,
    )


CONTRIBUTING_URL = (
    "https://firefox-source-docs.mozilla.org/setup/contributing_code.html"
    "#how-to-contribute-code-to-firefox"
)


def find_unassigned_bugs(
    commits: list[Commit], user_data: UserData, bmo: BMOAPI | None
) -> list[Bug]:
    """Return the bugs of new revisions that a contributor isn't assigned to.

    Staff, and users whose status is unknown, are never checked.  Bugs that
    can't be looked up, and good first bugs that nobody is assigned to, are
    skipped rather than warned about.
    """
    if user_data.is_employee is not False or not bmo:
        return []

    bug_ids = list(
        dict.fromkeys(
            commit.bug_id
            for commit in commits
            if commit.submit and not commit.rev_id and commit.bug_id
        )
    )
    if not bug_ids:
        return []

    try:
        login = bmo.whoami()["name"]
        bugs = bmo.bugs(bug_ids)
    except (BMOAPIError, KeyError) as e:
        logger.debug("Failed to check the assignees of the bugs: %s", e)
        return []

    unassigned = [
        bug
        for bug in bugs
        if not bug.is_assigned_to(login)
        and (bug.is_assigned or not bug.is_good_first_bug)
    ]
    return sorted(unassigned, key=lambda bug: bug_ids.index(bug.id))


def is_unsuitable(bug: Bug) -> bool:
    """Return `True` if the bug is unassigned but not suitable for contributors.

    A bug is suitable for contributors if it's mentored, or marked as a good
    first or next bug.
    """
    return not bug.is_assigned and not bug.is_for_contributors


def describe_unassigned_bug(bug: Bug) -> str:
    if bug.is_assigned:
        text = (
            f"Bug {bug.id} is assigned to someone else, who may already be "
            "working on it."
        )
    else:
        text = f"Bug {bug.id} is not assigned to you."
    if is_unsuitable(bug):
        text += (
            " It isn't mentored or marked as a good-first-bug or good-next-bug, "
            "so it may not be a suitable bug to work on."
        )
    return textwrap.fill(text, width=72, break_on_hyphens=False)


def confirm_unassigned_bugs(
    session: RepoSession, commits: list[Commit], options: SubmitOptions
) -> bool:
    """Warn contributors submitting for bugs they aren't assigned to.

    Return `False` if the user chose not to submit.
    """
    with wait_message("Checking bug assignees..."):
        bmo_url = session.repo.bmo_url
        bmo = BMOAPI(bmo_url, session.conduit.load_api_token()) if bmo_url else None
        unassigned = find_unassigned_bugs(commits, session.user_data, bmo)
    if not unassigned:
        return True

    if all(bug.is_assigned for bug in unassigned):
        advice = (
            "Patches for bugs that aren't assigned to you may be closed without "
            "review. If you really think nobody is working on it, comment on the "
            "bug to ask to be assigned, and wait for a reply."
        )
    else:
        advice = (
            "Patches for bugs that aren't assigned to you may be closed without "
            "review, as reviewer time is limited. Before submitting a patch, "
            "comment on the bug to ask to be assigned, and wait for a reply."
        )
    docs = (
        "If you're looking for something to work on, start here:"
        if any(is_unsuitable(bug) for bug in unassigned)
        else "As a reminder, please follow the guidelines for contributing code:"
    )
    logger.warning(
        "\n%s\n\n%s\n\n%s\n-> %s\n",
        "\n".join(describe_unassigned_bug(bug) for bug in unassigned),
        textwrap.fill(advice, width=72, break_on_hyphens=False),
        docs,
        CONTRIBUTING_URL,
    )

    if not options.can_prompt:
        return True
    return prompt("Submit anyway", ["No", "Yes"]) == "Yes"


@dataclass(frozen=True)
class RemoteState:
    """The revisions and diffs on Phabricator of the commits being submitted."""

    # Keyed by revision ID.
    revisions: Mapping[int, Revision] = field(default_factory=dict)

    # Keyed by diff PHID.
    diffs: Mapping[str, RemoteDiff] = field(default_factory=dict)

    def has_reviewers(self, commit: Commit) -> bool:
        """Return `True` if the commit's revision has reviewers on Phabricator."""
        revision = self.revisions.get(commit.rev_id) if commit.rev_id else None
        return bool(revision and revision.reviewer_phids)


def load_remote_state(
    conduit: ConduitAPI, commits: list[Commit], options: SubmitOptions
) -> RemoteState:
    """Fetch the commits' revisions and diffs, and their reviewers into the cache.

    The reviewers are looked up before the options replace them, so the names from
    both the commits and the options are fetched. `uplift` clears the reviewers.
    """
    reviewer_names = set()
    if not options.is_uplift:
        for commit in commits:
            for bucket in commit.reviewers.values():
                reviewer_names.update(bucket)
        reviewer_names.update(options.reviewers)
        reviewer_names.update(options.blockers)

    user_names = set()
    group_slugs = set()
    for reviewer in reviewer_names:
        normalised = normalise_reviewer(reviewer, strip_group=False)
        if normalised.startswith("#"):
            group_slugs.add(normalised)
        else:
            user_names.add(normalised)

    with wait_message("Loading revision data..."):
        revisions, diffs = conduit.preload_for_validation(
            commits, user_names, group_slugs
        )
    return RemoteState(revisions=revisions, diffs=diffs)


def same_message_and_author(commit: Commit, phab_commit: DiffCommit) -> bool:
    """Whether `commit` has the message and author recorded on Phabricator.

    The author date is left out, as `moz-phab patch` doesn't preserve it.
    """
    return (
        phab_commit.author_name == commit.author_name
        and phab_commit.author_email == commit.author_email
        and phab_commit.message == commit.build_arc_commit_message()
    )


def sha1_changed(commit: Commit, diff: RemoteDiff) -> bool:
    """Return `True` if `commit` isn't the commit recorded on `diff`."""
    return not diff.commits or diff.commits[0].identifier != commit.node


def find_unchanged_patches(
    conduit: ConduitAPI,
    repo: Repository,
    commits: list[Commit],
    remote: RemoteState,
) -> frozenset[str]:
    """Return the nodes of the rewritten commits whose patch and message are unchanged.

    Rewriting a commit, e.g. by rewording an earlier one of the stack, changes
    its SHA1, but not necessarily what Lando would land: the raw diff of the
    revision's current diff. Comparing the patches is only an optimisation, so
    if it fails, the commits are treated as changed.
    """
    # The diff to compare each rewritten commit with, keyed by node.
    rewritten = {}
    for commit in commits:
        if not commit.rev_id or not (revision := remote.revisions.get(commit.rev_id)):
            continue
        diff = remote.diffs[revision.diff_phid]
        if (
            sha1_changed(commit, diff)
            and diff.commits
            and same_message_and_author(commit, diff.commits[0])
        ):
            rewritten[commit.node] = diff.id
    if not rewritten:
        return frozenset()

    try:
        # The local patches are read while the raw diffs are downloaded.
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            patches_future = executor.submit(repo.get_patches, list(rewritten))
            raw_diffs = conduit.get_raw_diffs(rewritten.values())
            patches = patches_future.result()
        return frozenset(
            node
            for node, diff_id in rewritten.items()
            if same_changes(patches[node], raw_diffs[diff_id].encode())
        )
    except (Error, CommandError, OSError, urllib3.exceptions.HTTPError) as e:
        logger.debug("Failed to compare patches of commits with a new SHA1: %s", e)
        return frozenset()


@dataclass(frozen=True)
class StackValidation:
    """What `validate_commit_stack` found, without changing the commits."""

    warnings: dict[str, list[str]] = field(default_factory=dict)

    errors: dict[str, list[str]] = field(default_factory=dict)

    # The names of the commits whose revisions haven't changed, so aren't submitted.
    unchanged: frozenset[str] = frozenset()

    # The PHID of each commit's existing revision, keyed by the commit's name.
    revision_phids: Mapping[str, str] = field(default_factory=dict)


def validate_commit_stack(
    conduit: ConduitAPI,
    commits: list[Commit],
    options: SubmitOptions,
    remote: RemoteState,
    unchanged_patches: frozenset[str] = frozenset(),
) -> StackValidation:
    """Validate commit stack is suitable for review.

    `unchanged_patches` holds the nodes of the commits that were rewritten,
    but whose patch and message are unchanged: see `find_unchanged_patches`.

    Return the warnings and errors, and which commits don't need submitting.
    """
    revisions = remote.revisions
    diffs = remote.diffs
    warnings = {}
    errors = {}
    nodes = {}
    unchanged = set()
    revision_phids = {}

    for commit in commits:
        reviewer_names_to_validate = commit.reviewers
        if commit.rev_id is not None and (revision := revisions.get(commit.rev_id)):
            if commit.name != (dupe := nodes.setdefault(commit.rev_id, commit.name)):
                errors.setdefault(commit.name, []).append(
                    f"Phabricator revisions should be unique, but commit {dupe} refers "
                    f"to the same one {revision_monogram(commit.rev_id)}."
                )
                # Don't show more for this commit because it's probably wrong.
                continue

            revision_phids[commit.name] = revision.phid

            # WIP if either in changes-planned state, or if the revision has the
            # `draft` flag set.
            revision_is_wip = (
                revision.status == RevisionStatus.CHANGES_PLANNED or revision.is_draft
            )

            # Check if target bug ID is the same as in the Phabricator revision.
            bug_id_changed = bool(revision.bug_id and commit.bug_id != revision.bug_id)

            # Check if comandeering is required.
            whoami = conduit.whoami()
            different_author = revision.author_phid != whoami["phid"]

            reviewers_changed = False
            if commit.has_reviewers and not commit.wip:
                diff = diffs[revision.diff_phid]
                reviewer_additions = conduit.commit_reviewer_additions(
                    commit,
                    revision,
                    diff,
                )
                reviewer_names_to_validate = reviewer_additions.reviewer_names_to_add
                reviewers_changed = any(reviewer_names_to_validate.values())

            # If neither the SHA1 nor the patch has changed
            # and we're not changing the WIP or draft status
            # and we're not changing reviewers
            # and we're not changing the bug ID
            # then don't submit.
            new_sha1 = sha1_changed(commit, diffs[revision.diff_phid])
            if (
                (not new_sha1 or commit.node in unchanged_patches)
                and commit.wip == revision_is_wip
                and not reviewers_changed
                and not bug_id_changed
                and not revision.is_closed
                and not options.force
                and not commit.test_plan
            ):
                unchanged.add(commit.name)
                if new_sha1:
                    logger.debug(
                        "%s: the SHA1 changed, but the patch and the message are "
                        "the same as on %s.",
                        commit.name,
                        revision.monogram,
                    )
                warnings.setdefault(commit.name, []).append(
                    "This revision has not changed and will not be submitted."
                )
                continue

            if not commit.wip and revision_is_wip:
                warnings.setdefault(commit.name, []).append(
                    '"Changes Planned" status will change to "Request Review"'
                )
            elif commit.wip and not revision_is_wip:
                warnings.setdefault(commit.name, []).append(
                    '"Request Review" status will change to "Changes Planned"'
                )
            if bug_id_changed:
                warnings.setdefault(commit.name, []).append(
                    "Bug ID in Phabricator revision will change from "
                    f"{revision.bug_id} to {commit.bug_id}"
                )
            if different_author:
                warnings.setdefault(commit.name, []).append(
                    "You don't own this revision. Normally, you should only update "
                    'revisions you own. You can "Commandeer" this revision from the '
                    "web interface if you want to become the owner."
                )
            latest_diff = diffs[revision.diff_phid]
            if (
                latest_diff.author_phid
                and latest_diff.author_phid != whoami["phid"]
                and not (
                    latest_diff.commits
                    and is_local_node(conduit, latest_diff.commits[0].identifier)
                )
            ):
                warnings.setdefault(commit.name, []).append(
                    "Someone else uploaded the latest diff. If you don't have their "
                    "changes, submitting will replace them."
                )
            if revision.is_closed:
                warnings.setdefault(commit.name, []).append(
                    "This revision is closed! It will be reopened if submission "
                    "proceeds. You can stop now and refine the stack range."
                )
        elif commit.rev_id:
            errors.setdefault(commit.name, []).append(
                "Phabricator didn't return a query result for revision "
                f"{revision_monogram(commit.rev_id)}. It might be inaccessible or not "
                "exist at all."
            )
            # Unrecoverable error for this commit.
            continue

        overridable_errors = []

        if not commit.bug_id and not options.no_bug:
            overridable_errors.append("Missing bug ID")

        if has_arc_rejections(commit.body):
            overridable_errors.append("Contains arc fields")

        if (
            any(reviewer_names_to_validate.values())
            and not commit.wip
            and (
                invalid := conduit.check_for_invalid_reviewers(
                    reviewer_names_to_validate
                )
            )
        ):
            for reviewer in invalid:
                if "disabled" in reviewer:
                    message = f"User {reviewer['name']} is disabled"
                elif "until" in reviewer:
                    message = (
                        f"{reviewer['name']} isn't available until {reviewer['until']} "
                        "(override with `-f`)"
                    )
                else:
                    message = f"{reviewer['name']} isn't a valid reviewer name"
                overridable_errors.append(message)

        if overridable_errors:
            if options.force:
                # Downgrade to warnings if `-f` was passed.
                warnings.setdefault(commit.name, []).extend(overridable_errors)
            else:
                errors.setdefault(commit.name, []).extend(overridable_errors)

        if commit.bug_id_orig and commit.bug_id != commit.bug_id_orig:
            warnings.setdefault(commit.name, []).append(
                f"Bug ID changed from {commit.bug_id_orig} to {commit.bug_id}"
            )

        if commit.wip and not options.wip:
            warnings.setdefault(commit.name, []).append(
                'It will be submitted as "Changes Planned". Run submit again with '
                "`--no-wip` to prevent this."
            )

    return StackValidation(
        warnings=warnings,
        errors=errors,
        unchanged=frozenset(unchanged),
        revision_phids=revision_phids,
    )


def is_local_node(conduit: ConduitAPI, node: str) -> bool:
    """Return `True` if `node` is in the local repository.

    `node` may be a Mercurial SHA1, which is mapped to Git with cinnabar.
    """
    try:
        conduit.repo.check_node(node)
    except NotFoundError:
        return False
    return True


@dataclass(frozen=True)
class ReorgAdvice:
    """How to fix the stale dependencies with `moz-phab reorg`."""

    revisions: tuple[Revision, ...]
    # `reorg` always refuses the stack as non-linear without `--force`.
    force: bool = False
    # The stacks on Phabricator have revisions outside the submitted range, which
    # `reorg` can abandon or unlink.
    outside_range: bool = False


def plan_reorg_advice(
    commits: list[Commit], remote: RemoteState, options: SubmitOptions
) -> ReorgAdvice | None:
    """Return how to fix the dependencies that don't match the local stack, if any.

    `submit` only sets the parent of the revisions it creates, so when commits are
    inserted or reordered, the existing revisions keep their old dependencies until
    `moz-phab reorg` changes them. This runs before `submit` creates any revision.

    A revision is stale when the previous commit gets a new revision, or when its
    parents among the selected revisions aren't exactly the previous commit's
    revision. Parents outside the selection aren't compared, as the stack may go on
    beyond it, and neither are revisions whose parents are unknown.
    """
    if options.no_stack or options.is_uplift:
        return None

    stack_graph = merge_stack_graphs(remote.revisions.values())
    revisions = [
        remote.revisions.get(commit.rev_id) if commit.rev_id else None
        for commit in commits
    ]
    selected_phids = {revision.phid for revision in revisions if revision}

    stale = []
    for index, revision in enumerate(revisions):
        if not revision:
            continue
        if index and not commits[index - 1].rev_id:
            stale.append(revision)
            continue
        parents = stack_graph.get(revision.phid)
        if parents is None:
            continue
        previous = revisions[index - 1] if index else None
        expected_parents = {previous.phid} if previous else set()
        if selected_phids.intersection(parents) != expected_parents:
            stale.append(revision)
    if not stale:
        return None

    selected_parents = {
        parent for phid in selected_phids for parent in stack_graph.get(phid, ())
    }
    # A new revision gets the previous one as its parent, which gives that parent
    # a second child when a selected revision already depends on it.
    force = any(
        not commit.rev_id and previous and previous.phid in selected_parents
        for commit, previous in zip(commits[1:], revisions[:-1], strict=True)
    )
    return ReorgAdvice(
        revisions=tuple(stale),
        force=force,
        outside_range=bool(stack_graph.keys() - selected_phids),
    )


def log_reorg_advice(
    repo: Repository, commits: list[Commit], advice: ReorgAdvice
) -> None:
    """Suggest the `moz-phab reorg` command that fixes the stale dependencies."""
    # Without a range, `reorg` would work on the stack ending at the working copy,
    # which may not be the stack that was submitted.
    start_rev, end_rev = repo.stack_range(commits)
    # `moz-phab --avoid-jj-vcs reorg` would fall back to `submit` in a repository,
    # so the global option has to follow the command.
    command = ["moz-phab", "reorg"]
    if repo.options.avoid_jj:
        command.append("--avoid-jj-vcs")
    if repo.options.safe_mode:
        command.append("--safe-mode")
    if advice.force:
        command.append("--force")
    command += [start_rev, end_rev]
    # `reorg` finds the repository like `submit` does, but has no `--path`.
    location = f" in {repo.options.path}" if repo.options.path else ""
    logger.warning(
        "Run `%s`%s to update the dependencies of %s on Phabricator%s.",
        shlex.join(command),
        location,
        describe_revisions(advice.revisions),
        "" if advice.force else ", with `--force` if it says the stack isn't linear",
    )
    if advice.outside_range:
        logger.warning(
            "Review its plan before confirming, as it can abandon or unlink the "
            "revisions outside the range. %s keeps them open, but their links can "
            "still change.",
            (
                "`--no-abandon-unconnected`"
                if advice.force
                else "`--no-abandon` (or `--no-abandon-unconnected` with `--force`)"
            ),
        )


def describe_revisions(revisions: Sequence[Revision]) -> str:
    """Return the revisions' monograms as a phrase, eg. `D1, D2 and D3`."""
    monograms = [revision.monogram for revision in revisions]
    if len(monograms) == 1:
        return monograms[0]
    return f"{', '.join(monograms[:-1])} and {monograms[-1]}"


@dataclass(frozen=True)
class CommitPlan:
    """What `submit` does with one commit, decided before anything is written."""

    # The commit's position in the stack.
    index: int

    # Update the commit's existing revision, rather than creating one.
    is_update: bool

    # The position of the commit whose revision a new revision depends on.
    parent_index: int | None

    request_ai_review: bool


def plan_revisions(commits: list[Commit], options: SubmitOptions) -> list[CommitPlan]:
    """Plan the revision each commit being submitted creates or updates."""
    plans = []
    for index, commit in enumerate(commits):
        if not commit.submit:
            continue

        # Only revisions being updated have an ID. Newly created ones don't.
        is_update = bool(commit.rev_id)
        plans.append(
            CommitPlan(
                index=index,
                is_update=is_update,
                # Stack new revisions on the previous commit's, unless `--no-stack`.
                parent_index=(
                    index - 1
                    if index and not is_update and not options.no_stack
                    else None
                ),
                request_ai_review=options.ai or (options.ai_review and not is_update),
            )
        )
    return plans


def make_blocking(reviewers: list[str]) -> list[str]:
    """Convert a list of reviewer strings into a list of blocking reviewer strings."""
    return ["%s!" % r.rstrip("!") for r in reviewers]


def remove_duplicates(reviewers: list[str]) -> list[str]:
    """Remove all duplicate items from the list.

    Args:
        reviewers: list of strings representing IRC nicks of reviewers.

    Returns: list of unique reviewers.

    Duplicates with excalamation mark are preferred.
    """
    unique = []
    nicks = []
    for reviewer in reviewers:
        nick = reviewer.lower().strip("!")
        if reviewer.endswith("!") and nick in nicks:
            nicks.remove(nick)
            unique = [r for r in unique if r.lower().strip("!") != nick]

        if nick not in nicks:
            nicks.append(nick)
            unique.append(reviewer)

    return unique


def update_commits_from_options(
    commits: list[Commit], options: SubmitOptions, remote: RemoteState
) -> None:
    """Modify commit description based on the options and configuration.

    Args:
        commits: list of Commits representing the commits in commit stack
        options: the `SubmitOptions`. In this function we're using
            following attributes:
            * reviewers - strings representing reviewers
            * blockers - strings representing blocking reviewers
            * bug - a string representing bug id in Bugzilla

    Command args always overwrite commit desc.
    Overwriting reviewers rules
    (The "-r" are loaded into options.reviewers and "-R" into options.blockers):
        a) Recognize `r=` and `r?` from commit message title.
        b) Modify reviewers only if `-r` or `-R` is used in call arguments.
        c) Add new reviewers using `r=`.
        d) Do not modify reviewers already provided in the title (`r?` or `r=`).
        e) Delete reviewer if `-r` or `-R` is used and the reviewer is not mentioned.

    If no reviewers are provided by args and an `always_blocking` flag is set
    change all reviewers in title to blocking.
    """

    if options.test_plan and len(commits) > 1:
        raise Error(
            "--test-plan can only be used with a single commit. "
            "Use --single or narrow your commit range."
        )

    # Build list of reviewers from args.
    reviewers = list(set(options.reviewers))

    # Order might be changed here `list(set(["one", "two"])) == ['two', 'one']`
    reviewers.sort()
    blockers = [r.rstrip("!") for r in options.blockers]

    # User might use "-r <nick>!" to provide a blocking reviewer.
    # Add all such blocking reviewers to blockers list.
    blockers += [r.rstrip("!") for r in reviewers if r.endswith("!")]
    blockers = list(set(blockers))
    blockers.sort()

    # Remove blocking reviewers from reviewers list
    reviewers_no_flag = [r.strip("!") for r in reviewers]
    reviewers = [r for r in reviewers_no_flag if r.lower() not in blockers]

    # Add all blockers to reviewers list. Reviewers list will contain a list
    # of all reviewers where blocking ones are marked with the "!" suffix.
    reviewers += make_blocking(blockers)
    reviewers = remove_duplicates(reviewers)
    lowercase_reviewers = [r.lower() for r in reviewers]
    lowercase_blockers = [r.lower() for r in blockers]

    for commit in commits:
        if reviewers:
            # Only the reviewers mentioned in command line args will remain.
            # New reviewers will be marked as "granted" (r=).
            granted = reviewers.copy()
            requested = []

            # commit["reviewers"]["request|"] is a list containing reviewers
            # provided in commit's title with an r? mark.
            for reviewer in commit.reviewers["request"]:
                r = reviewer.strip("!")
                # check which request reviewers are provided also via -r
                if r.lower() in lowercase_reviewers:
                    requested.append(r)
                    granted.remove(r)
                # check which request reviewers are provided also via -R
                elif r.lower() in lowercase_blockers:
                    requested.append("%s!" % r)
                    granted.remove("%s!" % r)
        else:
            granted = commit.reviewers.get("granted", [])
            requested = commit.reviewers.get("request", [])

        commit.reviewers = {"granted": granted, "request": requested}

        if options.bug:
            # Bug ID command arg used.
            commit.bug_id = options.bug

        if options.test_plan:
            commit.test_plan = options.test_plan

        # Mark a commit as WIP if --wip is provided.
        # This is after checking for WIP: prefix in helpers.augment_commits_from_body().
        if options.no_wip:
            commit.wip = False
        elif options.wip:
            commit.wip = True
        elif commit.wip is None:
            commit.wip = False

    # Honour config setting to always use blockers
    if not reviewers and options.always_blocking:
        for commit in commits:
            commit.reviewers = {
                "request": make_blocking(commit.reviewers["request"]),
                "granted": make_blocking(commit.reviewers["granted"]),
            }


def update_commits_for_uplift(
    commits: list[Commit], train_repository: PhabricatorRepository, remote: RemoteState
) -> None:
    """Prepares a set of commits for uplifting to the `train_repository` train."""
    for commit in commits:
        # Clear all reviewers from the revision.
        commit.reviewers = {
            "granted": [],
            "request": [],
        }

        # Remove DONTBUILD flag from commit title on uplift.
        commit.title = strip_dontbuild(commit.title)

        # Skip when updating an existing revision on the uplift repo.
        revision = remote.revisions.get(commit.rev_id) if commit.rev_id else None
        if not revision or revision.repository_phid == train_repository.phid:
            continue

        # When uplifting, ensure the `Differential Revision` line is properly
        # moved, and that `rev-id` is updated to not point at the original revision.
        commit.body, commit.rev_id = move_drev_to_original(
            commit.body,
            commit.rev_id,
        )


def local_uplift_if_possible(
    uplift: UpliftSettings, repo: Repository, commits: list[Commit]
) -> tuple[bool, str | None]:
    """If possible, rebase local repository commits onto the target uplift train.

    Uplifts will be performed if the `--no-rebase` argument is not
    passed, if the local repository has a corresponding unified head
    for the uplift train, and if the revset being submitted is not
    already descendant from the target unified head.

    Returns an `(avoid_local_changes, uplift_base_ref)` tuple.

    `avoid_local_changes` indicates if the `commits` should avoid making
    local repository changes to reflect new Phabricator revisions. If
    `True`, `moz-phab` should not amend the local commits. If `False`, they
    may be amended to reflect their state on Phabricator, for example to add
    the `Differential Revision` line.

    `uplift_base_ref` is the unified head when the submitted commits are
    based on it, and `None` when they aren't -- either because there's no
    unified head locally, or because `--no-rebase` left them on their
    original parent. `None` means the caller should find the base another way.
    """
    # Try and find a local repo identifier (hg bookmark, git remote branch) to rebase
    # our revset onto.
    unified_head = repo.get_repo_head_branch(uplift.repository)

    if uplift.no_rebase:
        # If args tell us not to do a rebase, do not make any local changes and
        # return without rebasing. This is the same as submitting an uplift where
        # the original patch is sent to Phabricator without any modifications.
        # In this case we want to avoid local amendments to commits.
        # The diffs are generated against whatever the commits already sit on,
        # so the unified head is only their base if they already descend from it.
        if unified_head and repo.is_descendant(unified_head):
            return True, unified_head

        return True, None

    if not unified_head:
        # If we didn't find a unified head, we intend to submit an uplift without
        # modifying the local repo state via a rebase.
        logger.warning(
            f"Couldn't find a head for {uplift.train} in version control, "
            "submitting without rebase."
        )
        return True, None

    if not repo.is_descendant(unified_head):
        # If we found a head to rebase onto and the commit isn't already a descendant
        # of our target identifier, uplift the commits onto the unified head.
        with wait_message(f"Rebasing commits onto {unified_head}"):
            commits = repo.uplift_commits(unified_head, commits)

    return False, unified_head


def upload_merge_conflict(
    conduit: ConduitAPI, commits: list[Commit], options: SubmitOptions
) -> None:
    """Upload the merge conflict `uplift` was given, if any, to its commit's revision.

    Phabricator orders a revision's diffs by ID, so this must run before
    `_prepare_diffs` creates the commits' own diffs.
    """
    if options.uplift is None or options.uplift.merge_conflict is None:
        return

    merge_conflict = options.uplift.merge_conflict
    commit = find_merge_conflict_commit(commits, merge_conflict.commit)
    commit.merge_conflict = create_merge_conflict_diff(
        conduit, commit, merge_conflict, options.uplift.repository
    )


def find_merge_conflict_commit(commits: list[Commit], sha: str) -> Commit:
    """Return the commit in `commits` whose original SHA is, or starts with, `sha`.

    The original SHA is the one `uplift` was given, before any rebase onto the train.
    """
    matches = [commit for commit in commits if sha and commit.orig_node.startswith(sha)]
    if not matches:
        raise Error(
            f"The merge conflict commit {sha} isn't one of the commits to submit."
        )
    if len(matches) > 1:
        raise Error(
            f"The merge conflict commit {sha} matches more than one of the commits "
            "to submit."
        )
    return matches[0]


def create_merge_conflict_diff(
    conduit: ConduitAPI,
    commit: Commit,
    merge_conflict: MergeConflict,
    repository: PhabricatorRepository,
) -> MergeConflictDiffs | None:
    """Create the diff showing `commit`'s merge conflict in the train's `repository`.

    Only new revisions get one.

    Phabricator orders a revision's diffs by ID, so this must run before the
    diff of `commit` itself is created.
    """
    if commit.rev_id:
        logger.warning(
            "Not uploading the merge conflict of %s, as it updates %s.",
            commit.name,
            revision_monogram(commit.rev_id),
        )
        return None

    try:
        diff_text = merge_conflict.path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise Error(f"Unable to read the merge conflict: {exc}") from exc

    with wait_message("Submitting the merge conflict diff..."):
        return MergeConflictDiffs(conduit.create_raw_diff(diff_text, repository.phid))


def create_new_revision(
    conduit: ConduitAPI, commit: Commit, diff: Diff, parent_rev_phid: str | None
) -> dict:
    """Create the revision for `commit`, showing its merge conflict first if it has one.

    A revision with a merge conflict is created with the conflict diff, then updated
    with `diff`, its resolution, so the two can be compared on Phabricator. Lando
    never submits these as WIP, so the update leaves the status to Phabricator.
    """
    first_diff_phid = (
        commit.merge_conflict.conflict.phid if commit.merge_conflict else diff.phid
    )
    with wait_message("Creating a new revision..."):
        rev = conduit.create_revision(
            commit, first_diff_phid, parent_rev_phid=parent_rev_phid
        )

    if commit.merge_conflict:
        with wait_message("Attaching the merge conflict resolution..."):
            conduit.apply_transactions_to_revision(
                str(rev["object"]["id"]),
                [Transaction(TransactionType.UPDATE, diff.phid)],
            )
        commit.merge_conflict.resolution_id = int(diff.id)

    return rev


def check_override_hints(commit: Commit, diff: Diff, can_prompt: bool) -> None:
    """Warn about changes Lando needs an override hint in the title to land.

    When `can_prompt`, offer to add the hint to the commit title instead.
    """
    for override in OVERRIDE_HINTS:
        paths = override.missing_paths(commit.title_preview, diff)
        if not paths:
            continue
        hint = override.hint
        message = (
            f"{commit.name} changes {', '.join(paths)}, which Lando will not land "
            f"without {hint} in the commit title."
        )
        if (
            override.offer_to_add
            and can_prompt
            and prompt(f"{message}\nAdd {hint} to the title", ["Yes", "No"]) == "Yes"
        ):
            commit.title_preview += f" {hint}"
        else:
            logger.warning(message)


def find_public_base(
    repo: Repository, commit: Commit, uplift_base_ref: str | None
) -> str | None:
    """Return the public base of the stack `commit` is in.

    Stacks are linear, so all their unpublished commits share it. Uplifts that
    are based on the train use its head instead, since `get_public_base_node`
    looks at the local remotes, not the uplift train.
    """
    if uplift_base_ref:
        return repo.get_public_node(repo.resolve_node(uplift_base_ref))

    return repo.get_public_base_node(commit.node)


def _prepare_diffs(
    conduit: ConduitAPI,
    repo: Repository,
    commits: list[Commit],
    options: SubmitOptions,
) -> dict[int, Diff]:
    """Build and create the diff for every submittable commit up front.

    Returns the prepared diffs (with ``phid`` and ``id`` populated), keyed by
    the commit's index in ``commits``. Commits that aren't being submitted
    have no entry.

    Local diff extraction (``repo.get_diffs``) is left to the backend: Git
    reads the whole stack with two ``git`` processes, while Mercurial builds
    one diff at a time, as it issues an ``hg update`` to the target rev. The
    pure-network steps are handed to ``conduit.create_diffs``, which overlaps
    them.

    Note that every diff in the stack is now held in memory simultaneously,
    binary payloads (``change.uploads[...]["value"]``) included, where the
    old serial loop only ever had one live at a time. Peak memory therefore
    scales with stack depth; revisit this if submitting stacks of large
    binaries becomes a problem.
    """
    submittable = [
        (index, commit) for index, commit in enumerate(commits) if commit.submit
    ]
    if not submittable:
        return {}

    with wait_message("Creating local diffs..."):
        local_diffs = repo.get_diffs(
            [commit for _, commit in submittable], options.less_context
        )
    diffs: dict[int, Diff] = {
        index: diff for (index, _), diff in zip(submittable, local_diffs, strict=True)
    }

    found = failed_checks((commit.name, diffs[index]) for index, commit in submittable)
    problems = []
    for check, paths in found.items():
        if not paths:
            continue
        message = f"{check.description}:\n  " + "\n  ".join(paths)
        if options.force or check.name in options.bypass_check:
            logger.warning("Ignoring issues found with commits: %s", message)
        else:
            problems.append(
                f"{message}\n\nUse --bypass-check {check.name} to submit anyway."
            )
    if problems:
        raise Error("Unable to submit commits: " + "\n\n".join(problems))

    for index, commit in submittable:
        check_override_hints(
            commit, diffs[index], options.can_prompt and not options.force
        )

    uplift_repository = options.uplift.repository if options.uplift else None
    count = len(submittable)
    if count == 1:
        index, commit = submittable[0]
        with wait_message("Submitting the diff..."):
            conduit.create_diff(
                diffs[index], commit, uplift_repository=uplift_repository
            )
    else:
        with wait_message(f"Submitting {count} diffs in parallel..."):
            conduit.create_diffs(
                [(commit, diffs[index]) for index, commit in submittable],
                uplift_repository=uplift_repository,
            )

    return diffs


def amend_or_log_urls(
    repo: Repository, amended: list[Commit], commits: list[Commit]
) -> None:
    """Amend the `amended` commits of the stack together.

    The URL of each revision is logged if that fails.
    """
    if not amended:
        return

    try:
        with wait_message("Updating commits.."):
            repo.amend_commits(amended, commits)
    except (Exception, KeyboardInterrupt):
        # A commit without the URL of its revision would create another
        # revision the next time it is submitted.
        logger.error(
            "Failed to update the commits. Add these lines to their "
            "descriptions before submitting them again:\n%s",
            "\n".join(
                f"{commit.name}: Differential Revision: "
                f"{repo.phab_url}/D{commit.rev_id}"
                for commit in amended
            ),
        )
        raise


@contextmanager
def deferred_amends(repo: Repository, commits: list[Commit]) -> Generator[list[Commit]]:
    """Amend together, once the block is over, the commits that it adds to the list.

    For a VCS that defers its amends.
    """
    amended: list[Commit] = []
    try:
        yield amended
    except (Exception, KeyboardInterrupt):
        # The commits submitted before the failure are still amended, so that
        # submitting again updates their revisions rather than creating new
        # ones. That includes a Ctrl-C, after which the VCS still runs. The
        # failure stays the error to report, unless another Ctrl-C interrupts
        # the amend.
        with suppress(Exception):
            amend_or_log_urls(repo, amended, commits)
        raise

    amend_or_log_urls(repo, amended, commits)


def submit_revision(
    conduit: ConduitAPI,
    repo: Repository,
    commits: list[Commit],
    plan: CommitPlan,
    diff: Diff,
    options: SubmitOptions,
    first_public_parent: str | None,
    avoid_local_changes: bool,
    deferred_amends: list[Commit],
) -> None:
    """Create or update the revision of a commit, then add its URL to the commit.

    The commit is added to `deferred_amends` rather than amended, with a VCS
    that defers its amends.
    """
    commit = commits[plan.index]

    # Let the user know something's happening.
    if plan.is_update:
        logger.info("\nUpdating revision D%s:", commit.rev_id)
    else:
        logger.info("\nCreating new revision:")

    logger.info("%s %s", commit.name, commit.revision_title())

    telemetry().submission.files_count.add(len(diff.changes))

    if plan.is_update:
        with wait_message("Updating revision..."):
            try:
                rev = conduit.update_revision(
                    commit,
                    diff_phid=diff.phid,
                    comment=options.message,
                )
            except Error as e:
                # Name the revision, as Phabricator's error message
                # doesn't mention it.
                raise Error(f"D{commit.rev_id}: {e}") from e
    else:
        rev = create_new_revision(
            conduit,
            commit,
            diff,
            parent_rev_phid=(
                commits[plan.parent_index].rev_phid
                if plan.parent_index is not None
                else None
            ),
        )

    # Set revision ID and PHID from the Conduit API response.
    commit.rev_id = rev["object"]["id"]
    commit.rev_phid = rev["object"]["phid"]

    revision_url = "%s/D%s" % (repo.phab_url, commit.rev_id)

    # Append/replace div rev url to/in commit description.
    body = amend_revision_url(commit.body, revision_url)

    # Amend the commit if required.
    # As commit rewriting can be expensive we avoid it in some circumstances, such
    # as pre-pending "WIP: " to commits submitted as WIP to Phabricator.
    if commit.title_preview != commit.title or body != commit.body:
        commit.title = commit.title_preview
        commit.body = body

        if not avoid_local_changes:
            if repo.defers_amends:
                deferred_amends.append(commit)
            else:
                with wait_message("Updating commit.."):
                    repo.amend_commit(commit, commits)

    # Diff property has to be set after potential SHA1 change, which only
    # happens with a VCS that doesn't defer its amends.
    if diff:
        with wait_message("Setting diff metadata..."):
            message = commit.build_arc_commit_message()
            conduit.set_diff_property(diff.id, commit, message, first_public_parent)


def submit_stack(session: RepoSession, options: SubmitOptions) -> list[Commit]:
    repo = session.repo
    conduit = session.conduit
    telemetry().submission.preparation_time.start()
    with wait_message("Checking connection to Phabricator."):
        # Check if raw Conduit API can be used
        if not conduit.check():
            raise Error("Failed to use Conduit API")

        # Check if local and remote VCS matches
        if not options.force_vcs:
            repo.check_vcs()

    with profiler.phase("Checking the working directory"):
        repo.before_submit()

    # Find and preview commits to submits.
    with wait_message("Looking for commits.."):
        commits = repo.commit_stack(
            single=options.stack.single, force_delete=options.force_delete
        )
    if not commits:
        raise Error("Failed to find any commits to submit")
    n_commits = len(commits)
    if n_commits > 200:
        raise Error(
            f"Unable to create a stack with {n_commits} unpublished commits.\n\n"
            "This is usually the result of a failure to detect the correct "
            "remote repository.\nTry again with the `--upstream <upstream>` "
            "switch to specify the correct remote repository,\n"
            "or set the `git.remote` moz-phab config option to specify a remote."
        )

    uplift_base_ref = None
    if options.uplift is not None:
        # Perform uplift logic during submission.
        avoid_local_changes, uplift_base_ref = local_uplift_if_possible(
            options.uplift, repo, commits
        )
    else:
        avoid_local_changes = False

    with wait_message("Loading commits.."):
        # Pre-process to load metadata.
        morph_blocking_reviewers(commits)
        augment_commits_from_body(commits)

    # Only the diff properties need the public base, so it is looked up while
    # the revisions are loaded, from the bottom of the stack as the commits to
    # submit aren't known yet.
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        public_base_future = executor.submit(
            find_public_base, repo, commits[0], uplift_base_ref
        )
        remote = load_remote_state(conduit, commits, options)

    with wait_message("Loading commits.."):
        update_commits_from_options(commits, options, remote)
        if options.uplift is not None:
            update_commits_for_uplift(commits, options.uplift.repository, remote)
        update_commit_title_previews(commits)

    # Display a one-line summary of commit and WIP count.
    commit_count = len(commits)
    wip_commit_count = sum(1 for commit in commits if commit.wip)

    if wip_commit_count == commit_count:
        status = "as Work In Progress"
    elif wip_commit_count:
        status = f"{wip_commit_count} as Work In Progress"
    else:
        status = "for review"

    logger.warning(
        f"Submitting {commit_count} commit{'s'[: commit_count ^ 1]} {status}"
    )

    with wait_message("Checking commits..."):
        unchanged_patches = (
            frozenset()
            if options.force
            else find_unchanged_patches(conduit, repo, commits, remote)
        )
        validation = validate_commit_stack(
            conduit, commits, options, remote, unchanged_patches=unchanged_patches
        )
    if validation.errors:
        log_commit_stack_with_messages(
            commits, validation.errors, "- ", "  ", logging.ERROR
        )
        raise Error("Unable to submit commits")
    log_commit_stack_with_messages(commits, validation.warnings, "!! ", "   ")

    for commit in commits:
        commit.rev_phid = validation.revision_phids.get(commit.name, commit.rev_phid)
        if commit.name in validation.unchanged:
            commit.submit = False

    try:
        repo.check_commits_for_submit(commits)
    except Error as e:
        if not options.force:
            raise Error("Unable to submit commits:\n\n%s" % e)
        logger.error("Ignoring issues found with commits:\n\n%s", e)

    reorg_advice = plan_reorg_advice(commits, remote, options)
    if reorg_advice:
        logger.warning(
            "The dependencies of %s on Phabricator don't match the order of the "
            "local commits, and `submit` doesn't change them.",
            describe_revisions(reorg_advice.revisions),
        )

    if any(commit.submit for commit in commits):
        submitted = submit_changes(
            session,
            commits,
            options,
            public_base_future,
            uplift_base_ref,
            avoid_local_changes,
        )
        if not submitted:
            return []
    else:
        logger.warning("No changes to submit.")
        submitted = []

    if reorg_advice:
        # Submitting amends the commits, so the range is only known now.
        log_reorg_advice(repo, commits, reorg_advice)

    return submitted


def submit_changes(
    session: RepoSession,
    commits: list[Commit],
    options: SubmitOptions,
    public_base_future: concurrent.futures.Future[str | None],
    uplift_base_ref: str | None,
    avoid_local_changes: bool,
) -> list[Commit]:
    """Submit the commits once confirmed, returning them, or `[]` if cancelled."""
    repo = session.repo
    conduit = session.conduit
    # Show a warning if there are untracked files.
    if options.warn_untracked:
        untracked = repo.untracked()
        if untracked:
            logger.warning(
                "Warning: found %s untracked file%s (will not be submitted):",
                len(untracked),
                "" if len(untracked) == 1 else "s",
            )
            if len(untracked) <= 5:
                for filename in untracked:
                    logger.info("  %s", filename)

    # Show a warning if -m is used and there are new commits.
    if options.message and any(commit for commit in commits if not commit.rev_id):
        logger.warning(
            "Warning: --message works with updates only, and will not\n"
            "result in a comment on new revisions."
        )

    telemetry().submission.preparation_time.stop()
    telemetry().submission.commits_count.add(len(commits))

    if not confirm_unassigned_bugs(session, commits, options):
        return []

    # Confirmation prompt.
    if options.yes:
        pass
    elif not options.can_prompt:
        logger.info(
            "Automatically submitting (as per submit.auto_submit in %s)",
            session.config.filename,
        )
    else:
        res = prompt(f"Submit to {repo.phab_url}", ["Yes", "No", "Always"])
        if res == "No":
            return []
        if res == "Always":
            session.config.auto_submit = True
            session.config.write()

    # Process.
    telemetry().submission.process_time.start()

    plans = plan_revisions(commits, options)
    has_new_revisions = any(not plan.is_update for plan in plans)

    upload_merge_conflict(conduit, commits, options)

    # Prepare every diff (get_diffs + upload + creatediff) up front, creating
    # them on Phabricator in parallel. The revision phase below still runs
    # serially due to parent_rev_phid chaining and amend_commit mutating
    # downstream commits.
    prepared_diffs = _prepare_diffs(conduit, repo, commits, options)
    first_public_parent = public_base_future.result()
    # The bottom of the stack has no public base when it is public itself.
    # `submit_stack` only calls this when there is a commit to submit.
    first_submitted = next(c for c in commits if c.submit)
    if first_public_parent is None and first_submitted is not commits[0]:
        first_public_parent = find_public_base(repo, first_submitted, uplift_base_ref)

    # Only shown at the end, so it is fetched while the revisions are submitted.
    pending_reviews = start_review_queue_check(session, commits, options)

    # Collected during the main loop; AI review is requested in parallel
    # after all revisions have been created/updated.
    ai_review_commits: list[Commit] = []

    with deferred_amends(repo, commits) as amended:
        for plan in plans:
            submit_revision(
                conduit,
                repo,
                commits,
                plan,
                # Diff was prepared up front in parallel; just consume it here.
                prepared_diffs[plan.index],
                options,
                first_public_parent,
                avoid_local_changes,
                amended,
            )
            if plan.request_ai_review:
                ai_review_commits.append(commits[plan.index])

    # AI review only needs commit.rev_id (set inside the loop above), so
    # the requests have no ordering dependency. Threading lives in
    # conduit.request_ai_reviews so this layer doesn't need to know how
    # the fan-out is implemented.
    if ai_review_commits:
        # The loop above set `rev_id` on each of these commits.
        reviewed = [
            (commit, commit.rev_id) for commit in ai_review_commits if commit.rev_id
        ]
        with wait_message("Requesting AI review..."):
            ai_results = conduit.request_ai_reviews([rev_id for _, rev_id in reviewed])
        for commit, rev_id in reviewed:
            error = ai_results.get(rev_id)
            if error is None:
                commit.ai_review_state = AiReviewState.REQUESTED
            else:
                commit.ai_review_state = AiReviewState.FAILED
                logger.error(
                    "Failed to request AI review for %s: %s",
                    revision_monogram(rev_id),
                    error,
                )

    # Cleanup (eg. strip nodes) and refresh to ensure the stack is right for the
    # final showing.
    with wait_message("Cleaning up.."):
        if not options.is_uplift:
            repo.finalize(commits)
        repo.after_submit()
        repo.cleanup()
        repo.refresh_commit_stack(commits)

    logger.warning("\nCompleted")
    show_commit_stack(commits, repo.phab_url)
    show_review_queue_reminder(session, pending_reviews)

    if options.ai and not options.ai_review and has_new_revisions:
        logger.info(
            "Tip: to always request AI review on new revisions, set "
            "submit.ai_review to true in %s",
            session.config.filename,
        )

    telemetry().submission.process_time.stop()

    # Indicate that commits were submitted.
    return commits


def submit(session: RepoSession, args: argparse.Namespace) -> list[Commit]:
    return run_submit(session, SubmitOptions.from_args(args, session.config))


def run_submit(session: RepoSession, options: SubmitOptions) -> list[Commit]:
    """Submit the commits, as `submit` and `uplift` do."""
    repo = session.repo
    # Selecting the stack fails like a bad argument would, rather than like a
    # failed `submit`.
    repo.select_stack(options.stack)
    try:
        return submit_stack(session, options)
    except StackSelectionError:
        raise
    except Exception as e:
        # Check if the `fallback` flag was set and print a warning message.
        if options.fallback:
            logger.warning(
                "You didn't specify a valid command, so we ran `submit` for you, "
                "and it failed."
            )

        raise e


def add_parser(parser: argparse._SubParsersAction, config: Config) -> None:
    submit_parser = parser.add_parser(
        "submit",
        aliases=["upload"],
        help="Submit commit(s) to Phabricator.",
        description=(
            "MozPhab will change the working directory and amend the commits during "
            "the submission process."
        ),
    )
    add_submit_arguments(submit_parser, config)
    submit_parser.set_defaults(func=submit, needs_repo=True)


def add_submit_arguments(parser: argparse.ArgumentParser, config: Config) -> None:
    """Add `moz-phab submit` command line arguments to a parser."""
    parser.add_argument(
        "--path", "-p", help="Set path to repository (default: detected)."
    )
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Submit without confirmation (default: %s)." % config.auto_submit,
    )
    parser.add_argument(
        "--interactive",
        "-i",
        action="store_true",
        help="Submit with confirmation (default: %s)." % (not config.auto_submit),
    )
    parser.add_argument(
        "--message",
        "-m",
        help="Provide a custom update message (default: none).",
    )
    parser.add_argument(
        "--test-plan",
        help=(
            "Set the Test Plan field on the Phabricator revision (single commit only)."
        ),
    )
    parser.add_argument(
        "--force",
        "-f",
        action="store_true",
        help="Override sanity checks and force submission; a tool of last resort.",
    )
    parser.add_argument(
        "--force-delete",
        action="store_true",
        help="Mercurial only: Ignore error caused by a DAG branch point without "
        "evolve installed.",
    )
    parser.add_argument(
        "--bypass-check",
        action="append",
        default=[],
        choices=[check.name for check in DIFF_CHECKS],
        help="Submit even if the changes fail the given check. Can be repeated.",
    )
    parser.add_argument(
        "--bug",
        "-b",
        help="Set Bug ID for all commits (default: from commit).",
        type=str,
    )
    parser.add_argument(
        "--no-bug",
        action="store_true",
        help="Continue if a bug number is not provided.",
    )
    parser.add_argument(
        "--reviewer",
        "--reviewers",
        "-r",
        action="append",
        help="Set review(s) for all commits (default: from commit).",
    )
    parser.add_argument(
        "--blocker",
        "--blockers",
        "-R",
        action="append",
        help="Set blocking review(s) for all commits (default: from commit).",
    )
    wip_group = parser.add_mutually_exclusive_group()
    wip_group.add_argument(
        "--wip",
        "--plan-changes",
        action="store_true",
        help="Create or update a revision without requesting a code review.",
    )
    wip_group.add_argument(
        "--no-wip",
        action="store_true",
        help=(
            "Force revisions to not be marked as work-in-progress. The status of "
            "commits without reviewers can be overridden for example."
        ),
    )
    parser.add_argument(
        "--less-context",
        "--lesscontext",
        action="store_true",
        dest="lesscontext",
        help=(
            "Normally, files are diffed with full context: the entire file "
            "is sent to Phabricator so reviewers can 'show more' and see "
            "it. If you are making changes to very large files with tens of "
            "thousands of lines, this may not work well. With this flag, a "
            "revision will be created that has only a few lines of context."
        ),
    )
    parser.add_argument(
        "--no-stack",
        action="store_true",
        help="Submit multiple commits, but do not mark them as dependent.",
    )
    parser.add_argument(
        "--upstream",
        "--remote",
        "-u",
        action="append",
        help=(
            "Git only: Set remote to detect the starting commit. Overrides "
            "`git.remote` in config."
        ),
    )
    parser.add_argument(
        "--force-vcs",
        action="store_true",
        help="EXPERIMENTAL: Override VCS compatibility check.",
    )
    parser.add_argument(
        "--safe-mode",
        dest="safe_mode",
        action="store_true",
        help="Run VCS with only necessary extensions.",
    )
    parser.add_argument(
        "--single",
        "-s",
        action="store_true",
        help="Submit a single commit.",
    )
    parser.add_argument(
        "--ai",
        action="store_true",
        help="Request an AI-generated review for each submitted revision (default: %s)."
        % config.ai_review,
    )
    parser.add_argument(
        "start_rev",
        nargs="?",
        default=environment.DEFAULT_START_REV,
        help="Start revision of range to submit (default: detected).",
    )
    parser.add_argument(
        "end_rev",
        nargs="?",
        default=environment.DEFAULT_END_REV,
        help="End revision of range to submit (default: current commit).",
    )
