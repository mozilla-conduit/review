# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

"""Typed, immutable views of the data returned by the Phabricator and Bugzilla APIs."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import ClassVar


class RevisionStatus(str, Enum):
    """The statuses of a Phabricator revision."""

    NEEDS_REVIEW = "needs-review"
    NEEDS_REVISION = "needs-revision"
    CHANGES_PLANNED = "changes-planned"
    ACCEPTED = "accepted"
    PUBLISHED = "published"
    ABANDONED = "abandoned"
    DRAFT = "draft"

    @property
    def label(self) -> str:
        """Return the status as Phabricator shows it, eg. `Needs Review`."""
        return self.value.replace("-", " ").title()


class ReviewerStatus(str, Enum):
    """The statuses of a reviewer on a Phabricator revision."""

    ADDED = "added"
    BLOCKING = "blocking"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    COMMENTED = "commented"
    RESIGNED = "resigned"
    # Left behind when a new diff voids an earlier review.
    ACCEPTED_OLDER = "accepted-older"
    REJECTED_OLDER = "rejected-older"


class TransactionType(str, Enum):
    """The `differential.revision.edit` transactions moz-phab sends."""

    TITLE = "title"
    SUMMARY = "summary"
    TEST_PLAN = "testPlan"
    BUG_ID = "bugzilla.bug-id"
    COMMENT = "comment"
    UPDATE = "update"
    PARENTS_ADD = "parents.add"
    PARENTS_REMOVE = "parents.remove"
    PLAN_CHANGES = "plan-changes"
    REQUEST_REVIEW = "request-review"
    REVIEWERS_SET = "reviewers.set"
    REVIEWERS_ADD = "reviewers.add"
    ABANDON = "abandon"
    CHILDREN_SET = "children.set"
    CHILDREN_REMOVE = "children.remove"


@dataclass(frozen=True)
class Transaction:
    """A `differential.revision.edit` transaction, eg. setting a revision's title.

    `value` holds PHIDs for the `parents.*`, `children.*` and `reviewers.*` types,
    `True` for the status changes, and text otherwise.
    """

    type: TransactionType
    value: str | bool | tuple[str, ...]

    def to_conduit(self) -> dict:
        """Return the transaction as `differential.revision.edit` expects it."""
        value = list(self.value) if isinstance(self.value, tuple) else self.value
        return {"type": self.type.value, "value": value}


class RefType(str, Enum):
    """The kinds of ref a Phabricator diff records, eg. the commit it's based on."""

    BASE = "base"
    BRANCH = "branch"


@dataclass(frozen=True)
class Revision:
    """A revision, parsed from a `differential.revision.search` result."""

    id: int
    phid: str
    title: str = ""
    summary: str = ""
    status: RevisionStatus | None = None
    is_closed: bool = False
    is_draft: bool = False
    author_phid: str = ""
    diff_phid: str = ""
    repository_phid: str | None = None
    bug_id: str | None = None
    test_plan: str = ""
    # Each revision in the stack's PHID, mapped to the PHIDs of its parents.
    stack_graph: Mapping[str, Sequence[str]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    reviewer_phids: tuple[str, ...] = ()

    @property
    def is_abandoned(self) -> bool:
        """Return `True` if the revision has been abandoned."""
        return self.status == RevisionStatus.ABANDONED

    @property
    def monogram(self) -> str:
        """Return the revision's monogram, eg. `D123`."""
        return revision_monogram(self.id)

    @classmethod
    def from_conduit(cls, data: dict) -> Revision:
        """Parse a revision from its `differential.revision.search` result.

        Only the ID and PHID are required, as Phabricator instances differ in the
        fields they return, eg. Mozilla's `bugzilla.bug-id`.
        """
        fields = data.get("fields", {})
        status = fields.get("status", {})
        reviewers = (
            data.get("attachments", {}).get("reviewers", {}).get("reviewers", [])
        )
        return cls(
            id=int(data["id"]),
            phid=data["phid"],
            title=fields.get("title", ""),
            summary=fields.get("summary", ""),
            status=RevisionStatus(status["value"]) if "value" in status else None,
            is_closed=bool(status.get("closed", False)),
            is_draft=bool(fields.get("isDraft", False)),
            author_phid=fields.get("authorPHID", ""),
            diff_phid=fields.get("diffPHID", ""),
            repository_phid=fields.get("repositoryPHID"),
            bug_id=fields.get("bugzilla.bug-id") or None,
            test_plan=fields.get("testPlan", ""),
            stack_graph=MappingProxyType(
                {
                    phid: tuple(parents)
                    for phid, parents in fields.get("stackGraph", {}).items()
                }
            ),
            reviewer_phids=tuple(reviewer["reviewerPHID"] for reviewer in reviewers),
        )


def merge_stack_graphs(revisions: Iterable[Revision]) -> dict[str, Sequence[str]]:
    """Merge the revisions' `stackGraph`s into one.

    Each `stackGraph` holds the revision's whole stack, so repeated revisions have
    the same parents.
    """
    return {
        phid: parents
        for revision in revisions
        for phid, parents in revision.stack_graph.items()
    }


# The Bugzilla login of the assignee of bugs that nobody is assigned to.
BUGZILLA_NOBODY = "nobody@mozilla.org"
GOOD_FIRST_BUG = "good-first-bug"
CONTRIBUTOR_KEYWORDS = frozenset({GOOD_FIRST_BUG, "good-next-bug"})


@dataclass(frozen=True)
class Bug:
    """A bug, parsed from a Bugzilla `/bug` result."""

    # The fields to ask Bugzilla for, with `include_fields`.
    FIELDS: ClassVar[tuple[str, ...]] = ("id", "assigned_to", "keywords", "mentors")

    id: str
    assigned_to: str
    keywords: frozenset[str] = frozenset()
    mentors: tuple[str, ...] = ()

    @property
    def is_assigned(self) -> bool:
        """Return `True` if somebody is assigned to the bug."""
        return self.assigned_to.lower() != BUGZILLA_NOBODY

    @property
    def is_for_contributors(self) -> bool:
        """Return `True` if the bug is suitable for contributors to work on.

        Bugs are suitable if they're mentored, or have the `good-first-bug` or
        `good-next-bug` keyword.
        """
        return bool(self.mentors or self.keywords & CONTRIBUTOR_KEYWORDS)

    @property
    def is_good_first_bug(self) -> bool:
        """Return `True` if the bug has the `good-first-bug` keyword."""
        return GOOD_FIRST_BUG in self.keywords

    def is_assigned_to(self, login: str) -> bool:
        """Return `True` if the Bugzilla user `login` is assigned to the bug."""
        return self.assigned_to.lower() == login.lower()

    @classmethod
    def from_bmo(cls, data: dict) -> Bug:
        """Parse a bug from a Bugzilla `/bug` result."""
        return cls(
            id=str(data["id"]),
            assigned_to=data["assigned_to"],
            keywords=frozenset(data.get("keywords", ())),
            mentors=tuple(data.get("mentors", ())),
        )


def revision_monogram(revision_id: int) -> str:
    """Return the monogram Phabricator shows for the revision `revision_id`, eg. `D123`.

    Use this when only the ID is at hand; otherwise use `Revision.monogram`.
    """
    return f"D{revision_id}"


@dataclass(frozen=True)
class DiffCommit:
    """A local commit recorded on a diff, from the diff's `commits` attachment."""

    identifier: str = ""
    message: str = ""
    author_name: str | None = None
    author_email: str | None = None

    @classmethod
    def from_conduit(cls, data: dict) -> DiffCommit:
        """Parse a commit from a diff's `commits` attachment."""
        author = data.get("author", {})
        return cls(
            identifier=data.get("identifier", ""),
            message=data.get("message", ""),
            author_name=author.get("name"),
            author_email=author.get("email"),
        )


@dataclass(frozen=True)
class RemoteDiff:
    """A diff on Phabricator, parsed from a `differential.diff.search` result.

    Named to tell it apart from `mozphab.diff.Diff`, the local diff to submit.
    """

    id: int
    phid: str
    revision_phid: str | None = None
    # The user who uploaded the diff.
    author_phid: str | None = None
    # The node the diff was based on, if the diff recorded one.
    base_ref: str | None = None
    # Unlike `dateModified`, this doesn't change for comments or reviewer edits.
    date_created: int | None = None
    commits: tuple[DiffCommit, ...] = ()

    @property
    def commit_title(self) -> str:
        """Return the first line of the recorded commit message, if any."""
        if not self.commits or not self.commits[0].message:
            return ""
        return self.commits[0].message.splitlines()[0]

    @classmethod
    def from_conduit(cls, data: dict) -> RemoteDiff:
        """Parse a diff from its `differential.diff.search` result."""
        fields = data.get("fields", {})
        commits = data.get("attachments", {}).get("commits", {}).get("commits", [])
        base_refs = [
            ref["identifier"]
            for ref in fields.get("refs", [])
            if ref["type"] == RefType.BASE
        ]
        return cls(
            id=int(data["id"]),
            phid=data["phid"],
            revision_phid=fields.get("revisionPHID"),
            author_phid=fields.get("authorPHID"),
            base_ref=base_refs[0] if base_refs else None,
            date_created=fields.get("dateCreated"),
            commits=tuple(DiffCommit.from_conduit(commit) for commit in commits),
        )


@dataclass(frozen=True)
class CreateRawDiffResult:
    """The diff `differential.createrawdiff` created, identified by its ID and PHID."""

    # The ID of the new diff.
    id: int

    # The PHID of the new diff.
    phid: str

    @classmethod
    def from_conduit(cls, data: dict) -> CreateRawDiffResult:
        """Parse a diff from its `differential.createrawdiff` result."""
        return cls(id=int(data["id"]), phid=data["phid"])


@dataclass(frozen=True)
class PhabricatorRepository:
    """A repository, parsed from a `diffusion.repository.search` result."""

    phid: str
    call_sign: str = ""
    short_name: str = ""
    default_branch: str = ""
    vcs: str = ""

    @classmethod
    def from_conduit(cls, data: dict) -> PhabricatorRepository:
        """Parse a repository from its `diffusion.repository.search` result."""
        fields = data.get("fields", {})
        return cls(
            phid=data["phid"],
            call_sign=fields.get("callsign") or "",
            short_name=fields.get("shortName") or "",
            default_branch=fields.get("defaultBranch") or "",
            vcs=fields.get("vcs") or "",
        )
