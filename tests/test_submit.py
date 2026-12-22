# coding=utf-8
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

import copy
import dataclasses
import shlex
import threading
import unittest
import uuid
from typing import Any
from unittest import mock

import pytest
from callee import Contains

from mozphab import exceptions, helpers, mozphab, repository
from mozphab.args import parse_args
from mozphab.bmo import BMOAPI, BMOAPIError
from mozphab.commands import submit
from mozphab.commits import Commit, MergeConflictDiffs
from mozphab.conduit import ConduitAPI, ConduitAPIError
from mozphab.config import Config
from mozphab.diff import Diff
from mozphab.exceptions import CommandError
from mozphab.models import (
    Bug,
    CreateRawDiffResult,
    DiffCommit,
    PhabricatorRepository,
    RemoteDiff,
    Revision,
    Transaction,
    TransactionType,
)
from mozphab.user import UserData

from .conftest import (
    repo_session,
    search_remote_diff,
    search_revision,
    with_stack_graph,
)


def reviewers_dict(reviewers=None):
    return {
        "request": reviewers[0] if reviewers else [],
        "granted": reviewers[1] if reviewers else [],
    }


def commit(
    bug_id=None,
    reviewers=None,
    rev_id=None,
    node=None,
    title="",
    body="",
    wip=False,
    bug_id_orig=None,
    submit=True,
):
    node = node or f"{uuid.uuid4().hex}12345678"
    return Commit(
        name=helpers.short_node(node),
        title=title,
        title_preview=title,
        bug_id=bug_id,
        bug_id_orig=bug_id_orig,
        reviewers=reviewers_dict(reviewers),
        body=body,
        rev_id=rev_id,
        node=node,
        orig_node=node,
        submit=submit,
        wip=wip,
    )


# The release train repository `uplift` submits to in the tests.
BETA = PhabricatorRepository(
    phid="PHID-REPO-BETA", short_name="firefox-beta", default_branch="beta"
)


def validate(
    commits: list[Commit],
    options: submit.SubmitOptions,
    conduit: ConduitAPI | None = None,
) -> submit.StackValidation:
    """Validate `commits`, loading their remote state as `submit_stack` does."""
    conduit = conduit or ConduitAPI()
    remote = submit.load_remote_state(conduit, commits, options)
    return submit.validate_commit_stack(conduit, commits, options, remote)


# noinspection PyPep8Naming,PyBroadException
class Commits(unittest.TestCase):
    def _assertNoError(self, callableObj, *args, **kwargs):
        try:
            callableObj(*args, **kwargs)
        except exceptions.Error as e:
            self.fail("%s raised" % e)

    def _assertError(self, callableObj, expected, *args, **kwargs):
        with pytest.raises(exceptions.Error, match=expected):
            callableObj(*args, **kwargs)

    @mock.patch("mozphab.conduit.ConduitAPI.get_groups")
    @mock.patch("mozphab.conduit.ConduitAPI.get_users")
    @mock.patch("mozphab.conduit.ConduitAPI.check_for_invalid_reviewers")
    @mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
    def test_commit_stack_validation_errors(
        self, m_revs, check_reviewers, m_get_users, m_get_groups
    ):
        check_reviewers.return_value = []
        m_revs.return_value = []
        m_get_users.return_value = []
        m_get_groups.return_value = []

        validation = validate([commit("1", (["r"], []))], submit.SubmitOptions())
        assert validation.errors == {}

        validation = validate(
            [
                commit("1", (["r1"], [])),
                commit("2", (["r1"], [])),
                commit("3", (["r1", "r2"], [])),
            ],
            submit.SubmitOptions(),
        )
        assert validation.errors == {}

        validation = validate([commit("1", None)], submit.SubmitOptions())
        assert validation.errors == {}

        validation = validate(
            [commit("1", (["r"], [])), commit("1", None)], submit.SubmitOptions()
        )
        assert validation.errors == {}

        validation = validate([commit(None, (["r"], []))], submit.SubmitOptions())
        assert list(validation.errors.values()) == [[Contains("Missing bug ID")]]

        validation = validate(
            [commit(None, (["r"], []))], submit.SubmitOptions(no_bug=True)
        )
        assert validation.errors == {}

        validation = validate([commit("", (["r"], []))], submit.SubmitOptions())
        assert list(validation.errors.values()) == [[Contains("Missing bug ID")]]

        validation = validate(
            [commit("1", (["r"], [])), commit("", (["r"], []))], submit.SubmitOptions()
        )
        assert list(validation.errors.values()) == [[Contains("Missing bug ID")]]

        validation = validate(
            [commit("1", (["r"], [])), commit("", (["r"], []))],
            submit.SubmitOptions(no_bug=True),
        )
        assert validation.errors == {}

        validation = validate(
            [commit("1", (["r"], []), body="Summary: blah\nReviewers: r")],
            submit.SubmitOptions(),
        )
        assert list(validation.errors.values()) == [[Contains("Contains arc fields")]]

        validation = validate([commit(bug_id="1", rev_id=1)], submit.SubmitOptions())
        assert list(validation.errors.values()) == [
            [Contains("didn't return a query result for revision D1")]
        ]

    @mock.patch("mozphab.conduit.ConduitAPI.get_groups")
    @mock.patch("mozphab.conduit.ConduitAPI.get_users")
    @mock.patch("mozphab.conduit.ConduitAPI.check_for_invalid_reviewers")
    @mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
    @mock.patch("mozphab.conduit.ConduitAPI.get_diffs")
    @mock.patch("mozphab.conduit.ConduitAPI.whoami")
    def test_invalid_reviewers_fails_the_stack_validation_check(
        self, m_whoami, m_diffs, m_revs, check_reviewers, m_get_users, m_get_groups
    ):
        m_get_users.return_value = []
        m_get_groups.return_value = []

        def fail_gonzo(reviewers):
            # Replace the check_for_invalid_reviewers() function with something that
            # fails for certain reviewers.
            if "gonzo" in reviewers["request"]:
                return [{"name": "gonzo"}]
            elif "goober" in reviewers["request"]:
                return [{"name": "goober", "until": "string"}]
            elif "goofus" in reviewers["request"]:
                return [{"name": "goofus", "disabled": True}]
            else:
                return []

        check_reviewers.side_effect = fail_gonzo
        m_revs.return_value = []
        m_diffs.return_value = {"PHID-DIFF-1": search_remote_diff()}
        m_whoami.return_value = {"phid": "PHID-USER-1"}

        validation = validate(
            # Build a stack with an invalid reviewer in the middle.
            [
                commit("1", (["alice"], [])),
                commit("2", (["bob", "gonzo"], [])),
                commit("3", (["charlie"], [])),
            ],
            submit.SubmitOptions(),
        )
        assert list(validation.errors.values()) == [
            [Contains("gonzo isn't a valid reviewer")]
        ]

        validation = validate(
            # Build a stack with an unavailable reviewer in the middle.
            [
                commit("1", (["alice"], [])),
                commit("2", (["bob", "goober"], [])),
                commit("3", (["charlie"], [])),
            ],
            submit.SubmitOptions(),
        )
        assert list(validation.errors.values()) == [
            [Contains("goober isn't available until string")]
        ]

        validation = validate(
            [
                commit("1", (["alice"], [])),
                commit("2", (["bob", "goober"], [])),
                commit("3", (["charlie"], [])),
            ],
            submit.SubmitOptions(force=True),
        )
        assert list(validation.warnings.values()) == [
            [Contains("goober isn't available until string")]
        ]
        assert validation.errors == {}

        validation = validate([commit("1", (["goofus"], []))], submit.SubmitOptions())
        assert list(validation.errors.values()) == [[Contains("goofus is disabled")]]

        # An unchanged disabled reviewer should not block unrelated updates.
        m_revs.return_value = [search_revision(reviewers=["PHID-USER-2"])]
        m_diffs.return_value = {"PHID-DIFF-1": search_remote_diff(message="1 r?goofus")}
        validation = validate(
            [commit("1", (["goofus"], []), rev_id=1)], submit.SubmitOptions()
        )
        assert validation.errors == {}

        # Only genuinely new reviewers are validated in a mixed reviewer list.
        check_reviewers.reset_mock()
        validation = validate(
            [commit("1", (["goofus", "alice"], []), rev_id=1)], submit.SubmitOptions()
        )
        assert validation.errors == {}
        check_reviewers.assert_called_once_with({"request": ["alice"], "granted": []})

        # A newly introduced disabled reviewer should still fail validation.
        m_diffs.return_value = {"PHID-DIFF-1": search_remote_diff(message="1 r?alice")}
        validation = validate(
            [commit("1", (["goofus"], []), rev_id=1)], submit.SubmitOptions()
        )
        assert list(validation.errors.values()) == [[Contains("goofus is disabled")]]

        # An unresolved new reviewer on an otherwise unchanged revision must
        # still reach validation instead of being treated as no change.
        m_diffs.return_value = {
            "PHID-DIFF-1": search_remote_diff(node="same-node", message="1 r?alice")
        }
        validation = validate(
            [commit("1", (["gonzo"], []), rev_id=1, node="same-node")],
            submit.SubmitOptions(),
        )
        assert list(validation.errors.values()) == [
            [Contains("gonzo isn't a valid reviewer")]
        ]

    @mock.patch("mozphab.conduit.ConduitAPI.get_groups")
    @mock.patch("mozphab.conduit.ConduitAPI.get_users")
    @mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
    @mock.patch("mozphab.conduit.ConduitAPI.get_diffs")
    @mock.patch("mozphab.conduit.ConduitAPI.whoami")
    @mock.patch("mozphab.conduit.ConduitAPI.check_for_invalid_reviewers")
    def test_validate_duplicate_revision(
        self, check_reviewers, m_whoami, m_diffs, m_revs, m_get_users, m_get_groups
    ):
        check_reviewers.return_value = []
        m_get_users.return_value = []
        m_get_groups.return_value = []
        m_revs.return_value = [
            search_revision(rev=1),
            search_revision(rev=2),
            search_revision(rev=3),
        ]
        m_diffs.return_value = {"PHID-DIFF-1": search_remote_diff()}
        m_whoami.return_value = {"phid": "PHID-USER-1"}

        validation = validate(
            [
                commit("1", (["r"], []), node="a"),
                commit("2", (["r"], []), node="b"),
                commit("3", (["r"], []), node="c"),
            ],
            submit.SubmitOptions(),
        )
        assert validation.errors == {}

        validation = validate(
            [
                commit("1", (["r"], []), rev_id=1, node="a"),
                commit("2", (["r"], []), rev_id=2, node="b"),
                commit("3", (["r"], []), rev_id=3, node="c"),
            ],
            submit.SubmitOptions(),
        )
        assert validation.errors == {}

        validation = validate(
            [
                commit("1", (["r"], []), rev_id=1, node="a"),
                commit("2", (["r"], []), rev_id=2, node="b"),
                commit("3", (["r"], []), rev_id=1, node="c"),
            ],
            submit.SubmitOptions(),
        )
        assert validation.errors == {
            "c": [Contains("commit a refers to the same one D1")]
        }

        validation = validate(
            [
                commit("1", (["r"], []), rev_id=1, node="a"),
                commit("2", (["r"], []), rev_id=2, node="b"),
                commit("3", (["r"], []), rev_id=1, node="c"),
                commit("4", (["r"], []), rev_id=2, node="d"),
            ],
            submit.SubmitOptions(),
        )
        assert validation.errors == {
            "c": [Contains("commit a refers to the same one D1")],
            "d": [Contains("commit b refers to the same one D2")],
        }

    @mock.patch("mozphab.conduit.ConduitAPI.get_groups")
    @mock.patch("mozphab.conduit.ConduitAPI.get_users")
    @mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
    @mock.patch("mozphab.conduit.ConduitAPI.check_for_invalid_reviewers")
    def test_reviewer_lookups_batched_across_commits(
        self, m_check_reviewers, m_revs, m_get_users, m_get_groups
    ):
        """All commit reviewers are preloaded with one `get_users`/`get_groups` call.

        This avoids one call per commit.
        """
        m_check_reviewers.return_value = []
        m_revs.return_value = []
        m_get_users.return_value = []
        m_get_groups.return_value = []

        validate(
            [
                commit("1", (["alice", "bob"], [])),
                commit("2", (["bob", "#release-managers"], [])),
                commit("3", (["charlie", "#release-managers!"], [])),
            ],
            submit.SubmitOptions(),
        )

        # Single batch call for users; deduped across commits.
        assert m_get_users.call_count == 1
        assert sorted(m_get_users.call_args.args[0]) == ["alice", "bob", "charlie"]
        # Single batch call for groups; deduped across commits.
        assert m_get_groups.call_count == 1
        assert sorted(m_get_groups.call_args.args[0]) == ["#release-managers"]

    def test_commit_preview(self):
        build = helpers.build_commit_title

        assert (
            build(commit("1", ([], ["turnip"]), title="bug 1, blah, r=turnip"))
            == "Bug 1, blah, r=turnip"
        )
        assert (
            build(commit("1", ([], ["turnip"]), title="blah (bug 1) r=turnip"))
            == "blah (Bug 1) r=turnip"
        )
        assert (
            build(commit("1", (["turnip"], []), title="blah r?turnip"))
            == "Bug 1 - blah r?turnip"
        )

        assert (
            build(commit("", ([], ["turnip"]), title="blah r=turnip"))
            == "blah r=turnip"
        )
        assert build(commit("1", None, title="Bug 1 - blah r?turnip")) == "Bug 1 - blah"
        assert build(commit("1", None, title="Bug 1 - blah r=turnip")) == "Bug 1 - blah"
        assert (
            build(commit("1", None, title="Bug 1 - helper_bug2.html"))
            == "Bug 1 - helper_bug2.html"
        )

    @mock.patch("mozphab.helpers.build_commit_title")
    def test_update_commit_title_previews(self, m_build_commit_title):
        m_build_commit_title.side_effect = lambda x: x.title + " preview"
        commits = [Commit(title="a"), Commit(title="b")]
        helpers.update_commit_title_previews(commits)
        assert commits == [
            Commit(title="a", title_preview="a preview"),
            Commit(title="b", title_preview="b preview"),
        ]

    def test_replace_request_reviewers(self):
        replace = helpers.replace_reviewers
        assert replace("", reviewers_dict()) == ""
        assert replace("Title", reviewers_dict()) == "Title"
        assert (
            replace("Title\n\nr?one r=two", reviewers_dict()) == "Title\n\nr?one r=two"
        )
        assert replace("", reviewers_dict([["one"], []])) == "r?one"
        assert replace("r?one", reviewers_dict([["one"], []])) == "r?one"
        assert replace("", reviewers_dict([["one", "two"], []])) == "r?one,two"
        assert (
            replace("Some Title", reviewers_dict([["one", "two"], []]))
            == "Some Title r?one,two"
        )
        assert (
            replace("Title\n\nDescr\niption", reviewers_dict([["one"], []]))
            == "Title r?one\n\nDescr\niption"
        )
        assert (
            replace("Title\n\nr?two", reviewers_dict([["one", "two"], []]))
            == "Title r?one,two\n\nr?two"
        )

        assert replace("Title r?one", reviewers_dict()) == "Title"
        assert replace("Title r?one,two", reviewers_dict()) == "Title"
        assert replace("Title r?one r?two", reviewers_dict()) == "Title"
        assert replace("Title r?one!", reviewers_dict([["one!"], []])) == "Title r?one!"
        assert replace("Title r?one!", reviewers_dict([["one"], []])) == "Title r?one"
        assert replace("Title r?one", reviewers_dict([["one!"], []])) == "Title r?one!"
        assert replace("Title r?one", reviewers_dict([["one"], []])) == "Title r?one"
        assert (
            replace("Title r? one", reviewers_dict([["one"], []])) == "Title r?one one"
        )
        assert (
            replace("Title r?one,two", reviewers_dict([["one", "two"], []]))
            == "Title r?one,two"
        )
        assert (
            replace("Title r?two", reviewers_dict([["one", "two"], []]))
            == "Title r?one,two"
        )
        assert (
            replace("Title r?one r?two", reviewers_dict([["one", "two"], []]))
            == "Title r?one,two"
        )
        assert replace("Title r=one", reviewers_dict([["one"], []])) == "Title r?one"
        assert (
            replace("Title r=one,two", reviewers_dict([["one"], []])) == "Title r?one"
        )
        assert (
            replace("Title r=one,two", reviewers_dict([["one", "two"], []]))
            == "Title r?one,two"
        )
        assert (
            replace("Title r=one r=two", reviewers_dict([["one", "two"], []]))
            == "Title r?one,two"
        )
        assert (
            replace("Title r?one r=two", reviewers_dict([["one", "two"], []]))
            == "Title r?one,two"
        )

    def test_replace_granted_reviewers(self):
        replace = helpers.replace_reviewers
        assert replace("", reviewers_dict([[], ["one"]])) == "r=one"
        assert replace("r=one", reviewers_dict([[], ["one"]])) == "r=one"
        assert replace("", reviewers_dict([[], ["one", "two"]])) == "r=one,two"
        assert (
            replace("Some Title", reviewers_dict([[], ["one", "two"]]))
            == "Some Title r=one,two"
        )
        assert (
            replace("Title\n\nDescr\niption", reviewers_dict([[], ["one"]]))
            == "Title r=one\n\nDescr\niption"
        )
        assert (
            replace("Title\n\nr?two", reviewers_dict([[], ["one", "two"]]))
            == "Title r=one,two\n\nr?two"
        )
        assert replace("Title r=one", reviewers_dict()) == "Title"
        assert replace("Title r=one,two", reviewers_dict()) == "Title"
        assert replace("Title r=one r=two", reviewers_dict()) == "Title"
        assert replace("Title r=one", reviewers_dict([[], ["one"]])) == "Title r=one"
        assert replace("Title r=one!", reviewers_dict([[], ["one!"]])) == "Title r=one!"
        assert replace("Title r=one!", reviewers_dict([[], ["one"]])) == "Title r=one"
        assert replace("Title r=one", reviewers_dict([[], ["one!"]])) == "Title r=one!"
        assert (
            replace("Title r= one", reviewers_dict([[], ["one"]])) == "Title r=one one"
        )
        assert (
            replace("Title r=one,two", reviewers_dict([[], ["one", "two"]]))
            == "Title r=one,two"
        )
        assert (
            replace("Title r=two", reviewers_dict([[], ["one", "two"]]))
            == "Title r=one,two"
        )
        assert (
            replace("Title r=one r=two", reviewers_dict([[], ["one", "two"]]))
            == "Title r=one,two"
        )
        assert replace("Title r?one", reviewers_dict([[], ["one"]])) == "Title r=one"
        assert (
            replace("Title r?one,two", reviewers_dict([[], ["one"]])) == "Title r=one"
        )
        assert (
            replace("Title r?one,two", reviewers_dict([[], ["one", "two"]]))
            == "Title r=one,two"
        )
        assert (
            replace("Title r?one r?two", reviewers_dict([[], ["one", "two"]]))
            == "Title r=one,two"
        )
        assert (
            replace("Title r=one r?two", reviewers_dict([[], ["one", "two"]]))
            == "Title r=one,two"
        )

    def test_replace_mixed_reviewers(self):
        replace = helpers.replace_reviewers
        assert (
            replace("Title", reviewers_dict([["one"], ["two"]])) == "Title r?one r=two"
        )
        assert (
            replace("Title r=one r?two", reviewers_dict([["one"], ["two"]]))
            == "Title r?one r=two"
        )
        assert (
            replace("Title r?two r=one", reviewers_dict([["one"], ["two"]]))
            == "Title r?one r=two"
        )
        assert (
            replace("Title r=one r?two", reviewers_dict([["one", "two"], ["three"]]))
            == "Title r?one,two r=three"
        )
        assert (
            replace("Title r=one r?two", reviewers_dict([["one"], ["two", "three"]]))
            == "Title r?one r=two,three"
        )

    @unittest.skip("These tests should pass we should fix the function")
    def test_badly_replaced_reviewers(self):
        replace = helpers.replace_reviewers
        # r?two
        assert replace("r?two", reviewers_dict([["one"], []])) == "r?one"
        # r=one
        assert replace("r=one", reviewers_dict([["one"], []])) == "r?one"
        # r? one
        assert replace("r? one", reviewers_dict([["one"], []])) == "r?one one"
        # r?one,
        assert replace("r?one,", reviewers_dict([["one"], []])) == "r?one"
        # r?one
        assert replace("r?one", reviewers_dict([["one", "two"], []])) == "r?one,two"
        # r?one,two
        assert replace("r?one,two", reviewers_dict([["one"], []])) == "r?one"
        # Title r?one,two,,two
        assert (
            replace("Title r?one,,two", reviewers_dict([["one"], ["two"], []]))
            == "Title r?one,two"
        )
        # r?one
        assert replace("r?one", reviewers_dict()) == ""
        # r?one,two
        assert replace("r?one,two", reviewers_dict()) == ""
        # r?one
        assert replace("r?one r?two", reviewers_dict()) == ""
        # r?two
        assert replace("r?two", reviewers_dict([["one", "two"], []])) == "r?one,two"
        # r?one r?one,two
        assert (
            replace("r?one r?two", reviewers_dict([["one", "two"], []])) == "r?one,two"
        )
        # r=one
        assert replace("r=one", reviewers_dict([["one"], []])) == "r?one"
        # r=one,two
        assert replace("r=one,two", reviewers_dict([["one"], []])) == "r?one"
        # r=one,two
        assert replace("r=one,two", reviewers_dict([["one", "two"], []])) == "r?one,two"
        # r=one, r?one,two
        assert (
            replace("r=one r=two", reviewers_dict([["one", "two"], []])) == "r?one,two"
        )
        # r? one, r?one,two
        assert (
            replace("r?one r=two", reviewers_dict([["one", "two"], []])) == "r?one,two"
        )

        # Granted
        # r=two
        assert replace("r=two", reviewers_dict([[], ["one"]])) == "r=one"
        # r?one
        assert replace("r?one", reviewers_dict([[], ["one"]])) == "r=one"
        # r?one
        assert replace("r=one", reviewers_dict([[], ["one", "two"]])) == "r=one,two"
        # r?one,two
        assert replace("r?one,two", reviewers_dict([["one"], []])) == "r?one"

    def test_show_commit_stack(self):
        with self.assertLogs() as logging_watcher:
            submit.log_commit_stack_with_messages([commit(node="aaa000", title="A")])
        assert logging_watcher.output == [Contains("(New) aaa000 A")]

        with self.assertLogs() as logging_watcher:
            submit.log_commit_stack_with_messages(
                [commit(rev_id=12, node="aaa000", title="A")]
            )
        assert logging_watcher.output == [Contains("(D12) aaa000 A")]

        with self.assertLogs() as logging_watcher:
            submit.log_commit_stack_with_messages(
                [
                    commit(node="aaa000", title="A"),
                    commit(node="bbb000", title="B"),
                ]
            )
        assert logging_watcher.output == [
            Contains("(New) bbb000 B"),
            Contains("(New) aaa000 A"),
        ]

        with self.assertLogs() as logging_watcher:
            submit.show_commit_stack(
                [commit(rev_id=123, node="aaa000", title="A")], "http://phab"
            )
        assert logging_watcher.output == [
            Contains("(D123) aaa000 A"),
            Contains("-> http://phab/D123"),
        ]

        # Only show commits that were submitted.
        with self.assertLogs() as logging_watcher:
            submit.show_commit_stack(
                [commit(rev_id=1, submit=False), commit(rev_id=2), commit(rev_id=3)],
                "http://phab",
            )
        assert logging_watcher.output == [
            Contains("(D3)"),
            Contains("-> http://phab/D3"),
            Contains("(D2)"),
            Contains("-> http://phab/D2"),
        ]

    @mock.patch("mozphab.conduit.ConduitAPI.get_pending_reviews")
    def test_show_review_queue_reminder(self, m_get_pending_reviews):
        repo = repository.Repository("", "", "http://phab", conduit=ConduitAPI())
        m_get_pending_reviews.return_value = (3, False)

        def reminder_text(
            commits: list[Commit],
            is_employee: bool = True,
            frequency: int = 3600,
            include_groups: bool = True,
        ):
            """Return what the reminder logged, empty if it stayed quiet."""
            # A fresh `UserData` starts outside the "reminded recently" window.
            user_data = UserData()
            user_data.is_employee = is_employee
            options = submit.SubmitOptions(
                review_queue_reminder_frequency=frequency,
                review_queue_reminder_include_groups=include_groups,
            )
            with (
                mock.patch.object(submit, "logger") as m_logger,
                mock.patch.object(user_data, "save_user_info"),
            ):
                session = repo_session(repo, user_data=user_data)
                submit.show_review_queue_reminder(
                    session, submit.start_review_queue_check(session, commits, options)
                )

            if not m_logger.warning.called:
                return ""
            args = m_logger.warning.call_args.args
            return args[0] % args[1:]

        def is_reminded(commits, **kwargs):
            return bool(reminder_text(commits, **kwargs))

        assert "3 revisions waiting on your review" in reminder_text([commit(rev_id=1)])
        m_get_pending_reviews.assert_called_with(include_groups=True)
        assert "3 revisions waiting on your review" in reminder_text(
            [commit(rev_id=1)], include_groups=False
        )
        m_get_pending_reviews.assert_called_with(include_groups=False)
        assert "http://phab/differential/" in reminder_text([commit(rev_id=1)])

        # A capped count is shown as "100+", and one review is singular.
        m_get_pending_reviews.return_value = (100, True)
        assert "100+ revisions waiting" in reminder_text([commit(rev_id=1)])

        m_get_pending_reviews.return_value = (1, False)
        assert "1 revision waiting" in reminder_text([commit(rev_id=1)])

        # An empty review queue is not worth mentioning.
        m_get_pending_reviews.return_value = (0, False)
        assert not is_reminded([commit(rev_id=1)])

        # A failure to check the queue must not be shown after a successful
        # submission.
        m_get_pending_reviews.side_effect = ConduitAPIError("nope")
        assert not is_reminded([commit(rev_id=1)])
        m_get_pending_reviews.side_effect = None

        m_get_pending_reviews.return_value = (3, False)

        # Work In Progress revisions don't ask for anyone's time.
        assert not is_reminded([commit(rev_id=1, wip=True)])
        assert is_reminded([commit(rev_id=1, wip=True), commit(rev_id=2)]), (
            "A stack with a single non-WIP commit should still remind."
        )

        # Commits that aren't being submitted don't count.
        assert not is_reminded([commit(rev_id=1, submit=False)])

        # Contributors, and users whose status is unknown, are reminded too.
        assert is_reminded([commit(rev_id=1)], is_employee=False), (
            "Contributors should be reminded too."
        )
        assert is_reminded([commit(rev_id=1)], is_employee=None), (
            "Users with unknown employee status should be reminded."
        )

        # Opted-out users are left alone.
        assert not is_reminded([commit(rev_id=1)], frequency=0)

        # The review queue isn't queried when the reminder wouldn't be shown.
        m_get_pending_reviews.reset_mock()
        is_reminded([commit(rev_id=1)], frequency=0)
        is_reminded([commit(rev_id=1, wip=True)])
        m_get_pending_reviews.assert_not_called()

    @mock.patch("mozphab.commands.submit.time.time")
    @mock.patch("mozphab.conduit.ConduitAPI.get_pending_reviews")
    def test_review_queue_reminder_frequency(self, m_get_pending_reviews, m_time):
        repo = repository.Repository("", "", "http://phab", conduit=ConduitAPI())
        m_get_pending_reviews.return_value = (3, False)
        commits = [commit(rev_id=1)]
        now = 1000000
        m_time.return_value = now

        frequency = 3600

        user_data = UserData()

        options = submit.SubmitOptions(review_queue_reminder_frequency=frequency)

        def remind():
            session = repo_session(repo, user_data=user_data)
            submit.show_review_queue_reminder(
                session, submit.start_review_queue_check(session, commits, options)
            )

        with (
            mock.patch.object(submit, "logger") as m_logger,
            mock.patch.object(user_data, "save_user_info") as m_save,
        ):
            # The first submission reminds, and records when it did.
            remind()
            assert m_logger.warning.called
            m_save.assert_called_once_with(review_queue_last_reminder=now)
            user_data.review_queue_last_reminder = now

            # Submitting again within the hour stays quiet, without even
            # checking the queue.
            m_logger.reset_mock()
            m_get_pending_reviews.reset_mock()
            m_time.return_value = now + frequency - 1
            remind()
            assert not m_logger.warning.called
            m_get_pending_reviews.assert_not_called()

            # Once the window has passed, remind again.
            m_time.return_value = now + frequency
            remind()
            assert m_logger.warning.called
            assert m_save.call_args.kwargs == {
                "review_queue_last_reminder": m_time.return_value
            }
            user_data.review_queue_last_reminder = m_time.return_value

            # A stamp in the future, e.g. after the clock moved backwards,
            # doesn't silence the reminder until the clock catches up.
            m_logger.reset_mock()
            user_data.review_queue_last_reminder = m_time.return_value + 10000
            remind()
            assert m_logger.warning.called

            # Finding an empty queue also uses up the window, so that people
            # with nothing to review aren't re-queried on every submit.
            m_logger.reset_mock()
            m_save.reset_mock()
            m_get_pending_reviews.return_value = (0, False)
            user_data.review_queue_last_reminder = 0
            remind()
            assert not m_logger.warning.called
            m_save.assert_called_once_with(
                review_queue_last_reminder=m_time.return_value
            )

    @mock.patch("mozphab.conduit.ConduitAPI.get_groups")
    @mock.patch("mozphab.conduit.ConduitAPI.get_users")
    @mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
    @mock.patch("mozphab.conduit.ConduitAPI.get_diffs")
    @mock.patch("mozphab.conduit.ConduitAPI.whoami")
    @mock.patch("mozphab.conduit.ConduitAPI.check_for_invalid_reviewers")
    def test_validate_commit_stack(
        self,
        m_check_reviewers,
        m_whoami,
        m_get_diffs,
        m_get_revisions,
        m_get_users,
        m_get_groups,
    ):

        # Shared by each validation, so the reviewers it caches carry over.
        conduit = ConduitAPI()

        def _users(reviewers):
            phids = {
                "alice": "PHID-USER-2",
                "bob": "PHID-USER-3",
            }
            return [
                {"phid": phids[reviewer.rstrip("!")], "userName": reviewer.rstrip("!")}
                for reviewer in reviewers
            ]

        m_get_users.side_effect = _users
        m_get_groups.return_value = []

        def _commit(
            node=None,
            title="A",
            rev=None,
            bug="1",
            bug_orig=None,
            granted=None,
            request=None,
            wip=False,
        ):
            granted = granted or []
            request = request or []
            return commit(
                node=node,
                title=title,
                rev_id=rev,
                bug_id_orig=bug_orig,
                bug_id=bug,
                reviewers=(request, granted),
                wip=wip,
            )

        m_whoami.return_value = {"phid": "PHID-USER-1"}
        m_get_revisions.return_value = [search_revision()]
        m_get_diffs.return_value = {"PHID-DIFF-1": search_remote_diff()}
        m_check_reviewers.return_value = []

        validation = validate([], submit.SubmitOptions(), conduit)
        assert (validation.warnings, validation.errors) == ({}, {})

        validation = validate(
            [_commit(bug_orig="2", bug="1", granted=["alice"])],
            submit.SubmitOptions(),
            conduit,
        )
        assert list(validation.warnings.values()) == [["Bug ID changed from 2 to 1"]]

        # Submit with missing bug ID.
        validation = validate(
            [_commit(bug="", request=["bob"])],
            submit.SubmitOptions(force=True),
            conduit,
        )
        assert list(validation.warnings.values()) == [["Missing bug ID"]]

        # Submit with existing revision reviewers.
        m_get_revisions.return_value = [search_revision(reviewers=["PHID-USER-2"])]
        validation = validate([_commit(rev=1)], submit.SubmitOptions(), conduit)
        assert (validation.warnings, validation.errors) == ({}, {})

        # Do not update not changed commits
        m_get_revisions.return_value = [
            search_revision(),
            search_revision(rev=2, phid="PHID-REV-2", diff="PHID-DIFF-2"),
        ]
        m_get_diffs.return_value = {
            "PHID-DIFF-1": search_remote_diff(),
            "PHID-DIFF-2": search_remote_diff(),
        }
        # we're changing bug id in the first revision to 2
        validation = validate(
            [
                _commit(node="aaa000aaa000", rev=1, bug="2", granted=["alice"]),
                _commit(node="bbb000bbb000", title="B", rev=2, granted=["alice"]),
            ],
            submit.SubmitOptions(),
            conduit,
        )
        assert validation.warnings == {
            "aaa000aaa000": [Contains("revision will change from 1 to 2")]
        }

        # Adding only commit-title reviewers is enough to submit the revision.
        m_get_revisions.return_value = [search_revision(reviewers=["PHID-USER-2"])]
        m_get_diffs.return_value = {
            "PHID-DIFF-1": search_remote_diff(
                node="aaa000aaa000",
                message="A r?alice",
            )
        }
        changed_reviewers_commit = _commit(node="aaa000aaa000", rev=1, granted=["bob"])
        validation = validate(
            [changed_reviewers_commit], submit.SubmitOptions(), conduit
        )
        assert (validation.warnings, validation.errors) == ({}, {})
        assert changed_reviewers_commit.name not in validation.unchanged

        # Reviewers that were previously requested locally but removed in
        # Phabricator should not be re-added on a reviewer-only resubmit.
        m_get_revisions.return_value = [search_revision(reviewers=[])]
        removed_reviewer_commit = _commit(node="aaa000aaa000", rev=1, granted=["alice"])
        validation = validate(
            [removed_reviewer_commit], submit.SubmitOptions(), conduit
        )
        assert validation.errors == {}
        assert validation.warnings == {
            "aaa000aaa000": [Contains("revision has not changed")]
        }
        assert removed_reviewer_commit.name in validation.unchanged

        # Resigned reviewers remain in the revision attachment and should not
        # be re-added even when they are newly introduced in the local title.
        m_get_revisions.return_value = [
            search_revision(
                reviewers=[
                    {
                        "reviewerPHID": "PHID-USER-2",
                        "status": "resigned",
                        "isBlocking": False,
                    }
                ]
            )
        ]
        m_get_diffs.return_value = {
            "PHID-DIFF-1": search_remote_diff(
                node="aaa000aaa000",
                message="A",
            )
        }
        resigned_reviewer_commit = _commit(
            node="aaa000aaa000", rev=1, granted=["alice"]
        )
        validation = validate(
            [resigned_reviewer_commit], submit.SubmitOptions(), conduit
        )
        assert validation.errors == {}
        assert validation.warnings == {
            "aaa000aaa000": [Contains("revision has not changed")]
        }
        assert resigned_reviewer_commit.name in validation.unchanged

        # Reviewers first requested on a WIP diff still need to be added once
        # the revision is ready, even if the commit SHA1 is unchanged.
        m_get_revisions.return_value = [search_revision(reviewers=[])]
        m_get_diffs.return_value = {
            "PHID-DIFF-1": search_remote_diff(
                node="aaa000aaa000",
                message="WIP: A r?alice",
            )
        }
        wip_reviewer_commit = _commit(node="aaa000aaa000", rev=1, granted=["alice"])
        with mock.patch.object(conduit, "latest_non_wip_diff", return_value=None):
            validation = validate(
                [wip_reviewer_commit], submit.SubmitOptions(), conduit
            )
        assert (validation.warnings, validation.errors) == ({}, {})
        assert wip_reviewer_commit.name not in validation.unchanged

        m_whoami.return_value = {"phid": "PHID-USER-2"}
        validation = validate(
            [_commit(rev=1, granted=["alice"])], submit.SubmitOptions(), conduit
        )
        assert list(validation.warnings.values()) == [[Contains("Commandeer")]]

        # Information about not updating the commit if not changed
        m_whoami.return_value = {"phid": "PHID-USER-1"}
        m_get_revisions.return_value = [search_revision(reviewers=["PHID-USER-2"])]
        m_get_diffs.return_value = {
            "PHID-DIFF-1": search_remote_diff(node="aaa000aaa000")
        }

        validation = validate(
            [_commit(node="aaa000aaa000", rev=1, granted=["alice"])],
            submit.SubmitOptions(),
            conduit,
        )
        assert validation.warnings == {
            "aaa000aaa000": [Contains("revision has not changed")]
        }

        # Removing the WIP state from the revision without changing the commit's SHA1
        m_get_revisions.return_value = [search_revision(status="changes-planned")]
        validation = validate(
            [_commit(node="aaa000aaa000", rev=1, granted=["alice"])],
            submit.SubmitOptions(),
            conduit,
        )
        assert validation.warnings == {
            "aaa000aaa000": [Contains('"Changes Planned" status will change')]
        }

        # Adding the WIP state to the revision without changing the commit's SHA1
        m_get_revisions.return_value = [search_revision()]
        validation = validate(
            [_commit(node="aaa000aaa000", rev=1, granted=["alice"], wip=True)],
            submit.SubmitOptions(wip=True),
            conduit,
        )
        assert validation.warnings == {
            "aaa000aaa000": [Contains('status will change to "Changes Planned"')]
        }

        # Submit a new patch with reviewers.
        validation = validate(
            [_commit(request=["alice"])], submit.SubmitOptions(), conduit
        )
        assert (validation.warnings, validation.errors) == ({}, {})

        # Submit a new patch without reviewers.
        validation = validate(
            [_commit(rev=None, request=[], wip=True)], submit.SubmitOptions(), conduit
        )
        assert list(validation.warnings.values()) == [
            [Contains('submitted as "Changes Planned"')]
        ]

        # Submit a new WIP patch with reviewers.
        validation = validate(
            [_commit(rev=None, request=["alice"], wip=True)],
            submit.SubmitOptions(wip=True),
            conduit,
        )
        assert (validation.warnings, validation.errors) == ({}, {})

        # Submit a new patch with the WIP prefix.
        validation = validate(
            [_commit(title="WIP: A", request=["alice"], wip=True)],
            submit.SubmitOptions(),
            conduit,
        )
        assert list(validation.warnings.values()) == [
            [Contains('submitted as "Changes Planned"')]
        ]

        # Submitting a stack of two commits with one revision already on Phabricator
        # should find the existing revision's PHID.
        commits = [_commit(title="submitted", rev=1), _commit(title="new", rev=None)]
        validation = validate(commits, submit.SubmitOptions(), conduit)
        assert validation.revision_phids == {commits[0].name: "PHID-DREV-1"}, (
            "Only the already submitted commit should have a revision PHID."
        )

        # Submitting a new uplift clears reviewers and shouldn't warn.
        validation = validate(
            [_commit(rev=None, granted=[], request=[])],
            submit.SubmitOptions(uplift=submit.UpliftSettings(repository=BETA)),
            conduit,
        )
        assert (validation.warnings, validation.errors) == ({}, {})

    @mock.patch("mozphab.conduit.ConduitAPI.get_groups")
    @mock.patch("mozphab.conduit.ConduitAPI.get_users")
    @mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
    @mock.patch("mozphab.conduit.ConduitAPI.get_diffs")
    @mock.patch("mozphab.conduit.ConduitAPI.whoami")
    @mock.patch("mozphab.conduit.ConduitAPI.check_for_invalid_reviewers")
    def test_rewritten_but_unchanged(
        self,
        m_check_reviewers,
        m_whoami,
        m_get_diffs,
        m_get_revisions,
        m_get_users,
        m_get_groups,
    ):
        conduit = ConduitAPI()
        m_get_users.return_value = []
        m_get_groups.return_value = []
        m_check_reviewers.return_value = []
        m_whoami.return_value = {"phid": "PHID-USER-1"}

        def _commit(i, title="A"):
            c = commit(
                node=f"new{i}" * 8,
                # The previous title has the reviewers, so none are added.
                title=f"{title} r=alice",
                rev_id=i,
                bug_id="1",
                reviewers=([], ["alice"]),
            )
            c.author_name = "Author"
            c.author_email = "author@example.com"
            c.author_date_epoch = 1000
            return c

        # Revisions D1 to D3 were submitted from the "old" commits, which have
        # since been rewritten as the "new" commits, e.g. by `moz-phab patch`,
        # which doesn't preserve the author date.
        m_get_revisions.return_value = [
            search_revision(
                rev=i,
                phid=f"PHID-DREV-{i}",
                diff=f"PHID-DIFF-{i}",
                reviewers=["PHID-USER-2"],
            )
            for i in range(1, 4)
        ]
        m_get_diffs.return_value = {
            f"PHID-DIFF-{i}": RemoteDiff(
                id=i,
                phid=f"PHID-DIFF-{i}",
                commits=(
                    DiffCommit(
                        identifier=f"old{i}" * 8,
                        message=_commit(i).build_arc_commit_message(),
                        author_name="Author",
                        author_email="author@example.com",
                    ),
                ),
            )
            for i in range(1, 4)
        }
        raw_diffs = {
            i: f"diff --git a/X b/X\n@@ -{i},2 +{i},2 @@\n a\n-b\n+{i}\n"
            for i in (2, 3)
        }

        def call(method, args):
            assert method == "differential.getrawdiff"
            return raw_diffs[args["diffID"]]

        def find_unchanged_patches(commits):
            remote = submit.load_remote_state(conduit, commits, submit.SubmitOptions())
            return submit.find_unchanged_patches(conduit, repo, commits, remote)

        repo = mock.Mock()
        repo.get_patches.return_value = {
            "new2" * 8: b"diff --git a/X b/X\n@@ -1,2 +1,2 @@\n a\n-b\n+changed\n",
            "new3" * 8: b"diff --git a/X b/X\n@@ -1,2 +1,2 @@\n a\n-b\n+3\n",
        }

        # Only the commit whose message and patch are unchanged is found.
        commits = [_commit(1, title="reworded"), _commit(2), _commit(3)]
        with mock.patch("mozphab.conduit.ConduitAPI.call", side_effect=call) as m_call:
            unchanged = find_unchanged_patches(commits)
        assert unchanged == frozenset(["new3" * 8])
        # Patches are only compared when the message is the same.
        repo.get_patches.assert_called_once_with(["new2" * 8, "new3" * 8])
        assert m_call.call_count == 2

        # The revisions with an unchanged patch and message aren't submitted.
        options = submit.SubmitOptions()
        validation = submit.validate_commit_stack(
            conduit,
            commits,
            options,
            submit.load_remote_state(conduit, commits, options),
            unchanged_patches=unchanged,
        )
        assert validation.unchanged == frozenset([commits[2].name])
        assert validation.warnings == {
            commits[2].name: [Contains("revision has not changed")]
        }

        # With --force, everything is submitted.
        commits = [_commit(3)]
        options = submit.SubmitOptions(force=True)
        validation = submit.validate_commit_stack(
            conduit,
            commits,
            options,
            submit.load_remote_state(conduit, commits, options),
            unchanged_patches=unchanged,
        )
        assert validation.unchanged == frozenset()

        # Changing the author is submitted, without comparing patches.
        repo.get_patches.reset_mock()
        commits = [_commit(3)]
        commits[0].author_email = "other@example.com"
        assert find_unchanged_patches(commits) == frozenset()
        repo.get_patches.assert_not_called()

        # Failing to compare the patches submits the commits.
        repo.get_patches.side_effect = CommandError("boom")
        with mock.patch("mozphab.conduit.ConduitAPI.call", side_effect=call):
            assert find_unchanged_patches([_commit(3)]) == frozenset()

    def test_update_commits_from_options(self):
        def lwr(revs):
            return [r.lower() for r in revs]

        update = submit.update_commits_from_options

        _commits = [
            Commit(title="A", reviewers={"granted": [], "request": []}, bug_id=None),
            Commit(
                title="B",
                reviewers={"granted": [], "request": ["one"]},
                bug_id="1",
            ),
        ]

        # No change if noreviewer  args provided
        commits = copy.deepcopy(_commits)
        commits[1].reviewers["granted"].append("two")
        update(commits, submit.SubmitOptions(), submit.RemoteState())
        assert commits == [
            Commit(
                title="A",
                reviewers={"granted": [], "request": []},
                bug_id=None,
                wip=False,
            ),
            Commit(
                title="B",
                reviewers={"granted": ["two"], "request": ["one"]},
                bug_id="1",
                wip=False,
            ),
        ]

        # Adding and removing reviewers, forcing the bug ID
        commits = copy.deepcopy(_commits)
        update(
            commits,
            submit.SubmitOptions(reviewers=("two", "three"), bug="2"),
            submit.RemoteState(),
        )
        assert commits[0].title == "A"
        assert commits[0].bug_id == "2"
        assert "two" in commits[0].reviewers["granted"]
        assert "three" in commits[0].reviewers["granted"]

        assert commits[1].title == "B"
        assert commits[1].bug_id == "2"
        assert "two" in commits[1].reviewers["granted"]
        assert "three" in commits[1].reviewers["granted"]

        # Removing duplicates
        commits = copy.deepcopy(_commits)
        update(
            commits,
            submit.SubmitOptions(
                reviewers=("Two", "two", "two!", "three", "Three", "THREE!"),
                blockers=("Two", "THREE!", "three", "two", "three"),
            ),
            submit.RemoteState(),
        )
        assert commits[0].title == "A"
        assert commits[0].bug_id is None
        assert "two!" in lwr(commits[0].reviewers["granted"])
        assert "three!" in lwr(commits[0].reviewers["granted"])

        assert commits[1].title == "B"
        assert commits[1].bug_id == "1"
        assert "two!" in lwr(commits[1].reviewers["granted"])
        assert "three!" in lwr(commits[1].reviewers["granted"])

        # Adding blocking reviewers via args
        commits = copy.deepcopy(_commits)
        commits[1].reviewers["request"].append("three")
        commits[1].reviewers["granted"].append("four")
        commits[1].reviewers["granted"].append("five")
        update(
            commits,
            submit.SubmitOptions(
                reviewers=("one", "two!", "four"),
                blockers=("three", "four!"),
            ),
            submit.RemoteState(),
        )
        assert commits[0].title == "A"
        assert commits[0].bug_id is None
        assert "one" in lwr(commits[0].reviewers["granted"])
        assert "two!" in lwr(commits[0].reviewers["granted"])
        assert "three!" in lwr(commits[0].reviewers["granted"])
        assert "four!" in lwr(commits[0].reviewers["granted"])

        assert commits[1].title == "B"
        assert commits[1].bug_id == "1"
        assert "four!" in commits[1].reviewers["granted"]
        assert "two!" in commits[1].reviewers["granted"]
        assert "one" in commits[1].reviewers["request"]
        assert "three!" in commits[1].reviewers["request"]

        # reviewerless should result in WIP commits
        commits = copy.deepcopy(_commits)
        commits.append(Commit(title="Bug 2 - A", bug_id="2", rev_id=2))
        remote = submit.RemoteState(
            revisions={
                2: Revision(id=2, phid="PHID-DREV-2", reviewer_phids=("PHID-USER-1",))
            }
        )
        update(commits, submit.SubmitOptions(), remote)
        assert not commits[0].wip
        assert not commits[1].wip
        assert not commits[2].wip

        # Force WIP
        commits = copy.deepcopy(_commits)
        update(commits, submit.SubmitOptions(wip=True), submit.RemoteState())
        assert commits[0].wip
        assert commits[1].wip

        # reviewerless with --no-wip shouldn't be WIP
        commits = copy.deepcopy(_commits)
        commits.append(Commit(title="WIP: Bug 2 - A", bug_id="2", wip=True))
        update(commits, submit.SubmitOptions(no_wip=True), submit.RemoteState())
        assert not commits[0].wip
        assert not commits[1].wip
        assert not commits[2].wip

        # Reviewerless uplift commits should not be marked as WIP, since
        # uplift clears reviewers and `#release-managers` is set by automation.
        commits = copy.deepcopy(_commits)
        update(
            commits,
            submit.SubmitOptions(uplift=submit.UpliftSettings(repository=BETA)),
            submit.RemoteState(),
        )
        assert not commits[0].wip, "Uplift commit without reviewers should not be WIP."
        assert not commits[1].wip, "Uplift commit with reviewers should not be WIP."

        # Forcing blocking reviewers
        commits = copy.deepcopy(_commits)
        commits[1].reviewers["granted"].append("two")
        update(
            commits, submit.SubmitOptions(always_blocking=True), submit.RemoteState()
        )
        assert commits == [
            Commit(
                title="A",
                reviewers={"granted": [], "request": []},
                bug_id=None,
                wip=False,
            ),
            Commit(
                title="B",
                reviewers={"granted": ["two!"], "request": ["one!"]},
                bug_id="1",
                wip=False,
            ),
        ]

    def test_update_commits_from_options_test_plan_single_commit(self):
        commits = [Commit(title="A", reviewers={"granted": [], "request": []})]
        submit.update_commits_from_options(
            commits, submit.SubmitOptions(test_plan="Run tests"), submit.RemoteState()
        )
        assert commits[0].test_plan == "Run tests"

    def test_update_commits_from_options_test_plan_multi_commit_raises(self):
        commits = [
            Commit(title="A", reviewers={"granted": [], "request": []}),
            Commit(title="B", reviewers={"granted": ["r"], "request": []}),
        ]
        with pytest.raises(exceptions.Error) as cm:
            submit.update_commits_from_options(
                commits,
                submit.SubmitOptions(test_plan="Run tests"),
                submit.RemoteState(),
            )

        assert "--test-plan" in str(cm.value)

    def test_single_fails_with_end_rev(self):
        # --single is working with one SHA1 provided only
        self._assertNoError(repository.StackSelection, single=True)
        self._assertError(
            repository.StackSelection,
            "Option --single can be used with only one identifier.",
            single=True,
            end_rev="endrev",
        )


class TestUpdateCommitSummary(unittest.TestCase):
    @mock.patch("mozphab.conduit.ConduitAPI.get_users")
    def test_set_initial_revision_reviewers(self, m_get_users):
        # From https://phabricator.services.mozilla.com/api/differential.revision.edit
        #
        # Example call format we are aiming for:
        #
        # $ echo '{
        #   "transactions": [
        #     {
        #       "type": "reviewers.set",
        #       "value": ["PHID-USER-1", "blocking(PHID-USER-2)"]
        #     }
        #   ],
        #   "objectIdentifier": "D8095"
        # }' | arc call-conduit --conduit-uri \
        #       https://phabricator.services.mozilla.com/ \
        #       --conduit-token <conduit-token> differential.revision.edit
        conduit = ConduitAPI()
        m_get_users.side_effect = (
            [
                {"phid": "PHID-USER-1"},
                {"phid": "PHID-USER-2"},
                {"phid": "PHID-USER-3"},
            ],
            [{"phid": "PHID-USER-1"}],
            [{"phid": "PHID-USER-2"}, {"phid": "PHID-USER-3"}],
        )
        c = commit(rev_id="123", reviewers=[["alice", "bob!"], ["frankie!"]])
        t = []

        expected = [
            Transaction(
                TransactionType.REVIEWERS_SET,
                ("PHID-USER-1", "blocking(PHID-USER-2)", "blocking(PHID-USER-3)"),
            )
        ]
        conduit.set_initial_revision_reviewers(t, c)

        assert m_get_users.call_args_list == [
            mock.call(["alice", "bob!", "frankie!"]),
            mock.call(["alice"]),
            mock.call(["bob", "frankie"]),
        ]
        assert t == expected

    def test_parse_api_response_with_no_problems(self):
        # Response comes from running:
        # $ echo '{... (some valid update summary JSON) ...}' | \
        #   arc call-conduit differential.revision.edit
        api_response = (
            '{"error":null,"errorMessage":null,"response":{"object":{'
            '"id":56,"phid":"PHID-DREV-ke6jhbdnwd5chtnk2q5w"},'
            '"transactions":[{"phid":"PHID-XACT-DREV-itlxgx7rsjrcnta"}]}} '
        )
        assert helpers.parse_api_error(api_response) is None

    def test_parse_api_response_with_errors(self):
        # Error response from running:
        # $ echo '{}' | arc call-conduit differential.revision.edit
        api_response = (
            '{"error":"ERR-CONDUIT-CORE", '
            '"errorMessage":"ERR-CONDUIT-CORE: Parameter '
            '\\"transactions\\" is not a list of transactions.",'
            '"response":null} '
        )
        assert (
            helpers.parse_api_error(api_response)
            == 'ERR-CONDUIT-CORE: Parameter "transactions" is not a list of '
            "transactions."
        )


@pytest.fixture
def m_conduit():
    m = mock.MagicMock(spec=ConduitAPI)
    m.check.return_value = True
    m.check_for_invalid_reviewers.return_value = []
    m.get_revisions.return_value = []
    m.preload_for_validation.return_value = ({}, {})
    m.upload_files_from_diff.return_value = None
    m.submit_diff.return_value = {"phid": "PHID-DIFF-1", "diffid": "1"}
    m.create_revision.return_value = {"object": {"id": "123", "phid": "PHID-DREV-123"}}
    m.update_revision.return_value = {"object": {"id": "456", "phid": "PHID-DREV-456"}}
    m.set_diff_property.return_value = None
    m.request_ai_review.return_value = {}
    m.get_pending_reviews.return_value = (0, False)

    # Drive the parallel wrapper through the per-rev mock so tests can
    # keep asserting against ``request_ai_review`` directly while
    # exercising the public ``request_ai_reviews`` API used by submit.
    def fake_request_ai_reviews(rev_ids):
        results = {}
        for rev_id in rev_ids:
            try:
                m.request_ai_review(rev_id)
                results[rev_id] = None
            except ConduitAPIError as exc:
                results[rev_id] = exc
        return results

    m.request_ai_reviews.side_effect = fake_request_ai_reviews
    return m


@pytest.fixture
def m_repo():
    with mock.patch("mozphab.commands.submit.Repository") as m:
        m.phab_url = "http://example.test"
        m.defers_amends = False
        diff = mock.MagicMock(phid="PHID-DIFF-1", id="1", changes={})
        m.get_diffs.side_effect = lambda commits, less_context: [diff] * len(commits)
        m.check_vcs.return_value = None
        m.before_submit.return_value = None
        m.after_submit.return_value = None
        m.cleanup.return_value = None
        m.finalize.return_value = None
        m.refresh_commit_stack.return_value = None
        m.amend_commit.return_value = None
        yield m


@pytest.fixture
def m_validate():
    with mock.patch("mozphab.commands.submit.validate_commit_stack") as m:
        m.return_value = submit.StackValidation()
        yield m


@pytest.fixture
def m_logger():
    with mock.patch("mozphab.commands.submit.logger") as m:
        yield m


def test_find_unchanged_patches_reads_patches_during_download():
    local = commit(rev_id=1, title="A", node="new1" * 10)
    remote_commit = DiffCommit(
        identifier="old1" * 10,
        message=local.build_arc_commit_message(),
        author_name=local.author_name,
        author_email=local.author_email,
    )
    remote = mock.Mock(
        revisions={1: mock.Mock(diff_phid="PHID-DIFF-1")},
        diffs={
            "PHID-DIFF-1": RemoteDiff(
                id=1, phid="PHID-DIFF-1", commits=(remote_commit,)
            )
        },
    )
    patch = "diff --git a/X b/X\n@@ -1 +1 @@\n-a\n+b\n"
    reading = threading.Event()

    def get_patches(nodes):
        reading.set()
        return {local.node: patch.encode()}

    def get_raw_diffs(diff_ids):
        assert reading.wait(10), "The patches should be read during the download."
        return {1: patch}

    repo = mock.Mock()
    repo.get_patches.side_effect = get_patches
    conduit = mock.Mock()
    conduit.get_raw_diffs.side_effect = get_raw_diffs
    unchanged = submit.find_unchanged_patches(conduit, repo, [local], remote)

    assert unchanged == frozenset([local.node]), (
        "The commit with the same patch should be found unchanged."
    )


def submit_options(**overrides: Any) -> submit.SubmitOptions:
    """Return the options of a `submit --yes` run, with `overrides` applied."""
    return submit.SubmitOptions(yes=True, **overrides)


def test_ai_review_requested_for_each_commit(m_conduit, m_repo, m_validate, m_logger):
    commits = [commit(bug_id="1"), commit(bug_id="1")]
    m_repo.commit_stack.return_value = commits
    options = submit_options(ai=True)

    submit.submit_stack(repo_session(m_repo, conduit=m_conduit), options)

    assert m_conduit.request_ai_review.call_count == 2


def test_update_revision_error_names_revision(m_conduit, m_repo, m_validate, m_logger):
    """A failing revision update reports which revision it belongs to."""
    validation_error = (
        "Validation errors:\n"
        "  - You can not request review of this revision because it has "
        "already been closed. You can only request review of open revisions."
    )
    m_repo.commit_stack.return_value = [
        commit(
            bug_id="1",
            rev_id=314841,
            body="Differential Revision: http://example.test/D314841",
        )
    ]
    m_conduit.update_revision.side_effect = ConduitAPIError(validation_error)

    with pytest.raises(exceptions.Error) as e:
        submit.submit_stack(repo_session(m_repo, conduit=m_conduit), submit_options())

    assert str(e.value) == f"D314841: Phabricator Error: {validation_error}"


def test_public_base_found_while_loading_revisions(
    m_conduit, m_repo, m_validate, m_logger
):
    looking = threading.Event()
    load_remote_state = submit.load_remote_state

    def get_public_base_node(node):
        looking.set()
        return "public-base"

    def load_revisions(conduit, commits, options):
        assert looking.wait(10), "The public base should be looked up meanwhile."
        return load_remote_state(conduit, commits, options)

    m_repo.get_public_base_node.side_effect = get_public_base_node
    m_repo.commit_stack.return_value = [commit(bug_id="1")]

    with mock.patch.object(submit, "load_remote_state", side_effect=load_revisions):
        submit.submit_stack(repo_session(m_repo, conduit=m_conduit), submit_options())

    _, _, _, first_public_parent = m_conduit.set_diff_property.call_args[0]
    assert first_public_parent == "public-base"


def test_public_base_of_first_submitted_commit(m_conduit, m_repo, m_validate, m_logger):
    """A public commit at the bottom of the stack has no public base itself."""
    commits = [commit(bug_id="1", submit=False), commit(bug_id="1")]
    m_repo.commit_stack.return_value = commits
    m_repo.get_public_base_node.side_effect = lambda node: (
        None if node == commits[0].node else "public-base"
    )

    submit.submit_stack(repo_session(m_repo, conduit=m_conduit), submit_options())

    _, _, _, first_public_parent = m_conduit.set_diff_property.call_args[0]
    assert first_public_parent == "public-base"


def test_review_queue_checked_while_amending(m_conduit, m_repo, m_validate, m_logger):
    checking = threading.Event()

    def get_pending_reviews(include_groups):
        checking.set()
        return (0, False)

    def amend_commits(amended, commits):
        assert checking.wait(10), "The review queue should be checked meanwhile."

    m_repo.defers_amends = True
    m_repo.amend_commits.side_effect = amend_commits
    m_repo.commit_stack.return_value = [commit(bug_id="1", title="A")]
    m_conduit.get_pending_reviews.side_effect = get_pending_reviews
    user_data = UserData()

    # A commit without reviewers would be Work In Progress, and get no reminder.
    options = submit_options(review_queue_reminder_frequency=3600, no_wip=True)
    with mock.patch.object(user_data, "save_user_info") as m_save:
        submit.submit_stack(
            repo_session(m_repo, user_data=user_data, conduit=m_conduit), options
        )

    m_repo.amend_commits.assert_called_once()
    m_save.assert_called_once()


def test_deferred_amends(m_conduit, m_repo, m_validate, m_logger):
    """A VCS deferring its amends gets every commit to amend at once."""
    m_repo.defers_amends = True
    commits = [commit(bug_id="1", title="A"), commit(bug_id="1", title="B")]
    m_repo.commit_stack.return_value = commits

    submit.submit_stack(repo_session(m_repo, conduit=m_conduit), submit_options())

    m_repo.amend_commit.assert_not_called()
    m_repo.amend_commits.assert_called_once_with(commits, commits)


def test_deferred_amends_after_failure(m_conduit, m_repo, m_validate, m_logger):
    """The commits submitted before a failure are still amended."""
    m_repo.defers_amends = True
    commits = [commit(bug_id="1", title="A"), commit(bug_id="1", title="B")]
    m_repo.commit_stack.return_value = commits
    m_conduit.create_revision.side_effect = [
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        ConduitAPIError("failed"),
    ]

    with pytest.raises(exceptions.Error, match="failed"):
        submit.submit_stack(repo_session(m_repo, conduit=m_conduit), submit_options())

    m_repo.amend_commits.assert_called_once_with(commits[:1], commits)


@pytest.mark.parametrize(
    "failure, amended", ((KeyboardInterrupt, True), (SystemExit, False))
)
def test_deferred_amends_after_interrupt(
    m_conduit, m_repo, m_validate, m_logger, failure, amended
):
    """The commits submitted before a Ctrl-C are amended, but not before an exit."""
    m_repo.defers_amends = True
    commits = [commit(bug_id="1", title="A"), commit(bug_id="1", title="B")]
    m_repo.commit_stack.return_value = commits
    m_conduit.create_revision.side_effect = [
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        failure(),
    ]

    with pytest.raises(failure):
        submit.submit_stack(repo_session(m_repo, conduit=m_conduit), submit_options())

    assert m_repo.amend_commits.called == amended


def test_deferred_amends_failing(m_conduit, m_repo, m_validate, m_logger):
    """A failed amend names the revision each commit was left without."""
    m_repo.defers_amends = True
    m_repo.amend_commits.side_effect = CommandError("amend failed")
    m_repo.commit_stack.return_value = [commit(bug_id="1", title="A")]

    with pytest.raises(CommandError, match="amend failed"):
        submit.submit_stack(repo_session(m_repo, conduit=m_conduit), submit_options())

    assert m_logger.error.call_args.args[-1].endswith(
        "Differential Revision: http://example.test/D123"
    )


def test_deferred_amends_failing_after_failure(m_conduit, m_repo, m_validate, m_logger):
    """A failed submission stays the error to report when the amend fails too."""
    m_repo.defers_amends = True
    m_repo.amend_commits.side_effect = CommandError("amend failed")
    m_repo.commit_stack.return_value = [
        commit(bug_id="1", title="A"),
        commit(bug_id="1", title="B"),
    ]
    m_conduit.create_revision.side_effect = [
        {"object": {"id": "123", "phid": "PHID-DREV-123"}},
        ConduitAPIError("create failed"),
    ]

    with pytest.raises(exceptions.Error, match="create failed"):
        submit.submit_stack(repo_session(m_repo, conduit=m_conduit), submit_options())


@pytest.mark.parametrize(
    "error, warned",
    ((exceptions.Error, True), (exceptions.StackSelectionError, False)),
)
def test_run_submit_fallback_warning(m_logger, error, warned):
    """A fallback `submit` only warns about a failure past selecting the stack."""
    with mock.patch.object(submit, "submit_stack", side_effect=error("failed")):
        with pytest.raises(error):
            submit.run_submit(mock.Mock(), submit_options(fallback=True))

    assert m_logger.warning.called == warned


def test_ai_review_not_called_without_flag(m_conduit, m_repo, m_validate, m_logger):
    commits = [commit(bug_id="1")]
    m_repo.commit_stack.return_value = commits
    options = submit_options(ai=False)

    submit.submit_stack(repo_session(m_repo, conduit=m_conduit), options)

    m_conduit.request_ai_review.assert_not_called()


def test_ai_review_failure_does_not_abort_submission(
    m_conduit, m_repo, m_validate, m_logger
):
    commits = [commit(bug_id="1")]
    m_repo.commit_stack.return_value = commits
    m_conduit.request_ai_review.side_effect = ConduitAPIError("AI service unavailable")
    options = submit_options(ai=True)

    result = submit.submit_stack(repo_session(m_repo, conduit=m_conduit), options)

    assert result is not None
    m_logger.error.assert_any_call(
        "Failed to request AI review for %s: %s", mock.ANY, mock.ANY
    )


def test_uplift_first_public_parent_uses_train_head(
    m_conduit, m_repo, m_validate, m_logger
):
    """`firstPublicParent` for uplifts should come from the train's head."""
    commits = [commit(bug_id="1")]
    m_repo.commit_stack.return_value = commits
    m_repo.get_repo_head_branch.return_value = "remotes/origin/beta"
    m_repo.resolve_node.return_value = "beta-head-sha"
    m_repo.get_public_node.side_effect = lambda node: node
    # No local rebase needed, but the train head should still be used.
    m_repo.is_descendant.return_value = True

    options = submit_options(
        uplift=submit.UpliftSettings(repository=BETA, train="beta", no_rebase=False)
    )

    submit.submit_stack(repo_session(m_repo, conduit=m_conduit), options)

    m_repo.get_public_base_node.assert_not_called()
    _, _, _, first_public_parent = m_conduit.set_diff_property.call_args[0]
    assert first_public_parent == "beta-head-sha"
    assert m_conduit.create_diff.call_args.kwargs == {"uplift_repository": BETA}, (
        "Uplift diffs should be created for the release train's repository."
    )


def test_uplift_no_rebase_off_train_uses_public_base(
    m_conduit, m_repo, m_validate, m_logger
):
    """`--no-rebase` off the train should keep the commits' own public base.

    No rebase happens, so the diffs are still based on their original
    parent -- the train head isn't an ancestor of them at all.
    """
    commits = [commit(bug_id="1")]
    m_repo.commit_stack.return_value = commits
    m_repo.get_repo_head_branch.return_value = "remotes/origin/beta"
    m_repo.get_public_node.side_effect = lambda node: node
    m_repo.get_public_base_node.return_value = "central-public-base"
    m_repo.is_descendant.return_value = False

    options = submit_options(
        uplift=submit.UpliftSettings(repository=BETA, train="beta", no_rebase=True)
    )

    submit.submit_stack(repo_session(m_repo, conduit=m_conduit), options)

    m_repo.uplift_commits.assert_not_called()
    _, _, _, first_public_parent = m_conduit.set_diff_property.call_args[0]
    assert first_public_parent == "central-public-base"


def test_uplift_no_rebase_on_train_uses_train_head(
    m_conduit, m_repo, m_validate, m_logger
):
    """`--no-rebase` commits already on the train should report the train head."""
    commits = [commit(bug_id="1")]
    m_repo.commit_stack.return_value = commits
    m_repo.get_repo_head_branch.return_value = "remotes/origin/beta"
    m_repo.resolve_node.return_value = "beta-head-sha"
    m_repo.get_public_node.side_effect = lambda node: node
    m_repo.is_descendant.return_value = True

    options = submit_options(
        uplift=submit.UpliftSettings(repository=BETA, train="beta", no_rebase=True)
    )

    submit.submit_stack(repo_session(m_repo, conduit=m_conduit), options)

    m_repo.uplift_commits.assert_not_called()
    m_repo.get_public_base_node.assert_not_called()
    _, _, _, first_public_parent = m_conduit.set_diff_property.call_args[0]
    assert first_public_parent == "beta-head-sha"


def test_ai_review_skipped_for_non_submitted_commits(
    m_conduit, m_repo, m_validate, m_logger
):
    submitted = commit(bug_id="1")
    skipped = commit(bug_id="1", submit=False)
    m_repo.commit_stack.return_value = [skipped, submitted]
    options = submit_options(ai=True)

    submit.submit_stack(repo_session(m_repo, conduit=m_conduit), options)

    assert m_conduit.request_ai_review.call_count == 1


def test_ai_review_triggered_by_config(m_conduit, m_repo, m_validate, m_logger):
    commits = [commit(bug_id="1")]
    m_repo.commit_stack.return_value = commits
    options = submit_options(ai=False, ai_review=True)

    submit.submit_stack(repo_session(m_repo, conduit=m_conduit), options)

    assert m_conduit.request_ai_review.call_count == 1


def test_ai_review_config_hint_shown(m_conduit, m_repo, m_validate, m_logger):
    commits = [commit(bug_id="1")]
    m_repo.commit_stack.return_value = commits
    options = submit_options(ai=True, ai_review=False)
    session = repo_session(m_repo, conduit=m_conduit)

    submit.submit_stack(session, options)

    m_logger.info.assert_any_call(
        "Tip: to always request AI review on new revisions, set "
        "submit.ai_review to true in %s",
        session.config.filename,
    )


def test_ai_review_skipped_for_updates_with_config(
    m_conduit, m_repo, m_validate, m_logger
):
    # Commit with rev_id set simulates an update to an existing revision.
    commits = [
        commit(
            bug_id="1",
            rev_id=456,
            body="Differential Revision: http://example.test/D456",
        )
    ]
    m_repo.commit_stack.return_value = commits
    options = submit_options(ai=False, ai_review=True)

    submit.submit_stack(repo_session(m_repo, conduit=m_conduit), options)

    m_conduit.request_ai_review.assert_not_called()


def test_ai_review_requested_for_updates_with_flag(
    m_conduit, m_repo, m_validate, m_logger
):
    # --ai flag should always request AI review, even for updates.
    commits = [
        commit(
            bug_id="1",
            rev_id=456,
            body="Differential Revision: http://example.test/D456",
        )
    ]
    m_repo.commit_stack.return_value = commits
    options = submit_options(ai=True)

    submit.submit_stack(repo_session(m_repo, conduit=m_conduit), options)

    assert m_conduit.request_ai_review.call_count == 1


def test_ai_review_config_hint_not_shown_when_config_set(
    m_conduit, m_repo, m_validate, m_logger
):
    commits = [commit(bug_id="1")]
    m_repo.commit_stack.return_value = commits
    options = submit_options(ai=True, ai_review=True)

    submit.submit_stack(repo_session(m_repo, conduit=m_conduit), options)

    for call in m_logger.info.call_args_list:
        assert "Tip:" not in str(call)


@pytest.mark.parametrize(
    "no_stack, expected_second_parent",
    [
        (True, None),
        (False, "PHID-DREV-123"),
    ],
    ids=["no_stack", "stack_default"],
)
def test_no_stack_linking(
    m_conduit,
    m_repo,
    m_validate,
    m_logger,
    no_stack,
    expected_second_parent,
):
    commits = [commit(bug_id="1"), commit(bug_id="1")]
    m_repo.commit_stack.return_value = commits
    options = submit_options(no_stack=no_stack)

    submit.submit_stack(repo_session(m_repo, conduit=m_conduit), options)

    assert m_conduit.create_revision.call_count == 2
    first_call, second_call = m_conduit.create_revision.call_args_list
    assert first_call.kwargs["parent_rev_phid"] is None
    assert second_call.kwargs["parent_rev_phid"] == expected_second_parent


def workflow_diff():
    diff = Diff()
    diff.change_for(".github/workflows/ci.yml")
    return diff


@mock.patch("mozphab.commands.submit.prompt", return_value="Yes")
def test_check_override_hints_adds_hint(m_prompt, m_logger):
    c = commit(bug_id="1", title="Bug 1 - x r=foo")
    submit.check_override_hints(c, workflow_diff(), can_prompt=True)
    assert c.title_preview == "Bug 1 - x r=foo DOT_GITHUB_OVERRIDE"
    m_logger.warning.assert_not_called()

    # The reviewers are still parsed from the amended title on the next submit.
    c.title = c.title_preview
    assert helpers.parse_reviewers(c.title)["granted"] == ["foo"]
    c.reviewers = {"granted": ["foo", "bar"], "request": []}
    assert helpers.build_commit_title(c) == "Bug 1 - x r=foo,bar DOT_GITHUB_OVERRIDE"


@mock.patch("mozphab.commands.submit.prompt", return_value="No")
def test_check_override_hints_declined(m_prompt, m_logger):
    c = commit(title="Bug 1 - x")
    submit.check_override_hints(c, workflow_diff(), can_prompt=True)
    assert c.title_preview == "Bug 1 - x"
    m_logger.warning.assert_called_once()


@mock.patch("mozphab.commands.submit.prompt")
def test_check_override_hints_cannot_prompt(m_prompt, m_logger):
    c = commit(title="Bug 1 - x")
    submit.check_override_hints(c, workflow_diff(), can_prompt=False)
    assert c.title_preview == "Bug 1 - x"
    m_prompt.assert_not_called()
    assert "DOT_GITHUB_OVERRIDE" in m_logger.warning.call_args.args[0]


@pytest.mark.parametrize(
    "path,hint",
    [
        ("security/nss/lib/ssl/ssl3con.c", "UPGRADE_NSS_RELEASE"),
        ("nsprpub/pr/src/io/prfile.c", "UPGRADE_NSPR_RELEASE"),
    ],
)
@mock.patch("mozphab.commands.submit.prompt")
def test_check_override_hints_warn_only(m_prompt, m_logger, path, hint):
    c = commit(title="Bug 1 - x")
    diff = Diff()
    diff.change_for(path)
    submit.check_override_hints(c, diff, can_prompt=True)
    assert c.title_preview == "Bug 1 - x"
    m_prompt.assert_not_called()
    assert hint in m_logger.warning.call_args.args[0]


@pytest.mark.parametrize(
    "title,path",
    [
        ("Bug 1 - x DOT_GITHUB_OVERRIDE", ".github/workflows/ci.yml"),
        ("Bug 1 - x UPGRADE_NSS_RELEASE", "security/nss/lib/ssl/ssl3con.c"),
        ("Bug 1 - x", "security/nssutil/x.c"),
        ("Bug 1 - x", ".github/dependabot.yml"),
        ("Bug 1 - x", "src/.github/workflows/ci.yml"),
    ],
)
@mock.patch("mozphab.commands.submit.prompt")
def test_check_override_hints_not_needed(m_prompt, m_logger, title, path):
    c = commit(title=title)
    diff = Diff()
    diff.change_for(path)
    submit.check_override_hints(c, diff, can_prompt=True)
    assert c.title_preview == title
    m_prompt.assert_not_called()
    m_logger.warning.assert_not_called()


if __name__ == "__main__":
    unittest.main()


@pytest.mark.parametrize(
    "diff_author,local,node,recorded,warns",
    [
        pytest.param(
            "PHID-USER-2", False, "bbb000bbb000", True, True, id="others-diff-not-local"
        ),
        pytest.param(
            "PHID-USER-2", True, "bbb000bbb000", True, False, id="others-diff-local"
        ),
        pytest.param("PHID-USER-1", False, "bbb000bbb000", True, False, id="own-diff"),
        pytest.param(None, False, "bbb000bbb000", True, False, id="no-uploader"),
        pytest.param(
            "PHID-USER-2", False, "aaa000aaa000", True, False, id="unchanged-commit"
        ),
        pytest.param(
            "PHID-USER-2", True, "bbb000bbb000", False, True, id="no-recorded-commit"
        ),
    ],
)
@mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
@mock.patch("mozphab.conduit.ConduitAPI.get_diffs")
@mock.patch("mozphab.conduit.ConduitAPI.whoami")
def test_validate_commit_stack_warns_on_others_diff(
    m_whoami,
    m_get_diffs,
    m_get_revisions,
    diff_author,
    local,
    node,
    recorded,
    warns,
    conduit,
):
    m_whoami.return_value = {"phid": "PHID-USER-1"}
    m_get_revisions.return_value = [search_revision()]
    diff = search_remote_diff(node="aaa000aaa000", message="A")
    m_get_diffs.return_value = {
        "PHID-DIFF-1": dataclasses.replace(
            diff,
            author_phid=diff_author,
            commits=diff.commits if recorded else (),
        )
    }
    m_repo = mock.Mock()
    if not local:
        m_repo.check_node.side_effect = exceptions.NotFoundError()
    local_commit = commit(bug_id="1", node=node, title="A", rev_id=1)

    conduit.set_repo(m_repo)
    validation = validate([local_commit], submit.SubmitOptions(), conduit)

    assert (
        Contains("Someone else uploaded the latest diff")
        in validation.warnings.get(local_commit.name, [])
    ) is warns
    if diff_author != "PHID-USER-2" or not recorded:
        m_repo.check_node.assert_not_called()


def test_submit_options_from_args():
    """`SubmitOptions.from_args` keeps the flags and marks `uplift` runs."""
    test_config = Config(should_access_file=False)
    options = submit.SubmitOptions.from_args(
        mozphab.parse_args(
            ["submit", "-r", "alice", "-R", "bob", "--wip"], test_config
        ),
        test_config,
    )
    assert options.reviewers == ("alice",), "`-r` should set the reviewers."
    assert options.blockers == ("bob",), "`-R` should set the blocking reviewers."
    assert options.wip, "`--wip` should be kept."
    assert not options.is_uplift, "`submit` shouldn't have uplift settings."

    uplift = submit.UpliftSettings(repository=BETA, train="beta", no_rebase=True)
    options = submit.SubmitOptions.from_args(
        mozphab.parse_args(["uplift", "--train", "beta", "--no-rebase"], test_config),
        test_config,
        uplift=uplift,
    )
    assert options.uplift is uplift, "`uplift` should pass its settings to `submit`."

    test_config.auto_submit = True
    test_config.ai_review = True
    test_config.always_blocking = True
    test_config.warn_untracked = False
    test_config.review_queue_reminder_frequency = 0
    test_config.review_queue_reminder_include_groups = False
    options = submit.SubmitOptions.from_args(
        mozphab.parse_args(["submit"], test_config), test_config
    )
    assert (
        options.auto_submit
        and options.ai_review
        and options.always_blocking
        and not options.warn_untracked
        and options.review_queue_reminder_frequency == 0
        and not options.review_queue_reminder_include_groups
    ), "The `submit` config settings should be read into the options."


@pytest.mark.parametrize(
    "options,can_prompt",
    [
        (submit.SubmitOptions(), True),
        (submit.SubmitOptions(auto_submit=True), False),
        (submit.SubmitOptions(auto_submit=True, interactive=True), True),
        (submit.SubmitOptions(yes=True, interactive=True), False),
    ],
)
def test_submit_options_can_prompt(options, can_prompt):
    assert options.can_prompt is can_prompt, (
        "`--yes` should never prompt, and `--interactive` should override "
        "`auto_submit`."
    )


@pytest.mark.parametrize("force_vcs", [False, True])
def test_force_vcs_skips_the_vcs_check(
    m_conduit, m_repo, m_validate, m_logger, force_vcs
):
    m_repo.commit_stack.return_value = [commit(bug_id="1")]
    options = submit_options(force_vcs=force_vcs)

    submit.submit_stack(repo_session(m_repo, conduit=m_conduit), options)

    assert m_repo.check_vcs.called != force_vcs, (
        "The VCS should be checked unless `--force-vcs` is given."
    )


def test_merge_conflict_from_args(tmp_path):
    """`--merge-conflict` and `--merge-conflict-commit` give the uplift's conflict."""
    conflict_path = tmp_path / "conflict.diff"
    args = mozphab.parse_args(
        [
            "uplift",
            "--train",
            "beta",
            "--merge-conflict",
            str(conflict_path),
            "--merge-conflict-commit",
            "abc123",
        ],
        Config(should_access_file=False),
    )

    assert submit.MergeConflict.from_args(args) == submit.MergeConflict(
        path=conflict_path, commit="abc123"
    ), "`--merge-conflict` and its commit should give the merge conflict."
    assert (
        submit.MergeConflict.from_args(
            mozphab.parse_args(
                ["uplift", "--train", "beta"], Config(should_access_file=False)
            )
        )
        is None
    ), "Uplifts without `--merge-conflict` shouldn't have a merge conflict."


@pytest.mark.parametrize(
    "flags",
    [
        ["--merge-conflict", "conflict.diff"],
        ["--merge-conflict-commit", "abc123"],
    ],
)
def test_merge_conflict_from_args_needs_both_flags(flags):
    """`--merge-conflict` and `--merge-conflict-commit` can't be used alone."""
    args = mozphab.parse_args(
        ["uplift", "--train", "beta", *flags], Config(should_access_file=False)
    )

    with pytest.raises(exceptions.Error, match="must be used together"):
        submit.MergeConflict.from_args(args)


def test_submit_options_merge_conflict(tmp_path):
    """`SubmitOptions.merge_conflict` is the uplift's merge conflict, if any."""
    merge_conflict = submit.MergeConflict(path=tmp_path / "conflict.diff", commit="abc")
    options = submit_options(
        uplift=submit.UpliftSettings(repository=BETA, merge_conflict=merge_conflict)
    )

    assert options.merge_conflict is merge_conflict, (
        "`SubmitOptions.merge_conflict` should be the uplift's merge conflict."
    )
    assert submit_options().merge_conflict is None, (
        "`submit` without `uplift` shouldn't have a merge conflict."
    )


@pytest.fixture
def merge_conflict(tmp_path) -> submit.MergeConflict:
    conflict_path = tmp_path / "conflict.diff"
    conflict_path.write_text("<<<<<<< HEAD\n=======\n>>>>>>> theirs\n")
    return submit.MergeConflict(path=conflict_path, commit="abc")


@pytest.fixture
def m_conflict_conduit(m_conduit):
    """Return the `m_conduit` of an uplift whose conflict diff is `PHID-DIFF-7`."""
    m_conduit.create_raw_diff.return_value = CreateRawDiffResult(
        id=7, phid="PHID-DIFF-7"
    )
    return m_conduit


def merge_conflict_options(merge_conflict, **overrides):
    """Return the options of a `moz-phab uplift --merge-conflict` run."""
    return submit_options(
        uplift=submit.UpliftSettings(
            repository=BETA, train="beta", no_rebase=True, merge_conflict=merge_conflict
        ),
        **overrides,
    )


def revision_calls(m_conduit) -> list[str]:
    """Return the names of the `conduit` calls creating diffs and revisions."""
    names = {
        "create_raw_diff",
        "create_diff",
        "create_diffs",
        "create_revision",
        "update_revision",
        "edit_revision",
        "apply_transactions_to_revision",
        "set_diff_property",
    }
    return [name for name, _, _ in m_conduit.mock_calls if name in names]


def test_merge_conflict_new_revision(
    m_conflict_conduit, m_repo, m_validate, m_logger, merge_conflict
):
    """A new revision gets the merge conflict diff first, then its resolution."""
    commits = [commit(bug_id="1", node="abc" + "0" * 37)]
    m_repo.commit_stack.return_value = commits

    submit.submit_stack(
        repo_session(m_repo, conduit=m_conflict_conduit),
        merge_conflict_options(merge_conflict),
    )

    assert revision_calls(m_conflict_conduit) == [
        "create_raw_diff",
        "create_diff",
        "create_revision",
        "apply_transactions_to_revision",
        "set_diff_property",
    ], "The conflict diff should be created before the resolution's diff."
    m_conflict_conduit.create_raw_diff.assert_called_once_with(
        "<<<<<<< HEAD\n=======\n>>>>>>> theirs\n", BETA.phid
    )
    assert m_conflict_conduit.create_revision.call_args.args[1] == "PHID-DIFF-7", (
        "The revision should be created with the conflict diff."
    )
    m_conflict_conduit.apply_transactions_to_revision.assert_called_once_with(
        "123",
        [Transaction(TransactionType.UPDATE, "PHID-DIFF-1")],
    )
    assert m_conflict_conduit.set_diff_property.call_args.args[0] == "1", (
        "`set_diff_property` should describe the resolution's diff."
    )
    assert commits[0].merge_conflict == MergeConflictDiffs(
        conflict=CreateRawDiffResult(id=7, phid="PHID-DIFF-7"), resolution_id=1
    ), "The conflict and resolution diffs should be recorded on the commit."


def test_find_merge_conflict_commit_matches_original_sha():
    """The merge conflict commit is found by its SHA from before any rebase."""
    rebased = commit(node="def" + "0" * 37)
    rebased.orig_node = "abc" + "0" * 37
    other = commit(node="abd" + "0" * 37)

    assert submit.find_merge_conflict_commit([rebased, other], "abc") is rebased, (
        "`find_merge_conflict_commit` should match the commit's original SHA."
    )


def test_merge_conflict_only_for_matching_commit(
    m_conflict_conduit, m_repo, m_validate, m_logger, merge_conflict
):
    """Only the commit matching `--merge-conflict-commit` gets the conflict diff."""
    commits = [
        commit(bug_id="1", node="def" + "0" * 37),
        commit(bug_id="1", node="abc" + "0" * 37),
    ]
    m_repo.commit_stack.return_value = commits

    submit.submit_stack(
        repo_session(m_repo, conduit=m_conflict_conduit),
        merge_conflict_options(merge_conflict),
    )

    assert revision_calls(m_conflict_conduit) == [
        "create_raw_diff",
        "create_diffs",
        "create_revision",
        "set_diff_property",
        "create_revision",
        "apply_transactions_to_revision",
        "set_diff_property",
    ], "Only the second commit's revision should get the resolution as an update."
    first_diffs = [
        call.args[1] for call in m_conflict_conduit.create_revision.call_args_list
    ]
    assert first_diffs == [
        "PHID-DIFF-1",
        "PHID-DIFF-7",
    ], "Only the matching commit's revision should be created with the conflict."
    assert commits[0].merge_conflict is None, (
        "The other commit shouldn't record a merge conflict."
    )


def test_merge_conflict_skipped_on_update(
    m_conflict_conduit, m_repo, m_validate, m_logger, merge_conflict
):
    """The conflict isn't uploaded when the commit updates an existing revision."""
    commits = [
        commit(
            bug_id="1",
            node="abc" + "0" * 37,
            body="Differential Revision: http://example.test/D5",
        )
    ]
    m_repo.commit_stack.return_value = commits

    submit.submit_stack(
        repo_session(m_repo, conduit=m_conflict_conduit),
        merge_conflict_options(merge_conflict),
    )

    m_conflict_conduit.create_raw_diff.assert_not_called()
    assert (
        m_conflict_conduit.update_revision.call_args.kwargs["diff_phid"]
        == "PHID-DIFF-1"
    ), "The existing revision should be updated with the commit's own diff."
    m_logger.warning.assert_any_call(
        "Not uploading the merge conflict of %s, as it updates %s.",
        commits[0].name,
        "D5",
    )
    assert commits[0].merge_conflict is None, (
        "No merge conflict should be recorded when it isn't uploaded."
    )


@pytest.mark.parametrize(
    "sha,message",
    [
        ("fff", "isn't one of the commits to submit"),
        ("", "isn't one of the commits to submit"),
        ("ab", "matches more than one of the commits"),
    ],
)
def test_merge_conflict_commit_must_match_one_commit(
    m_conflict_conduit,
    m_repo,
    m_validate,
    m_logger,
    merge_conflict,
    sha,
    message,
):
    """`--merge-conflict-commit` must match exactly one commit to submit."""
    m_repo.commit_stack.return_value = [
        commit(bug_id="1", node="abc" + "0" * 37),
        commit(bug_id="1", node="abd" + "0" * 37),
    ]
    options = merge_conflict_options(
        submit.MergeConflict(path=merge_conflict.path, commit=sha)
    )

    with pytest.raises(exceptions.Error, match=message):
        submit.submit_stack(repo_session(m_repo, conduit=m_conflict_conduit), options)

    assert revision_calls(m_conflict_conduit) == [], (
        "Nothing should be submitted when the merge conflict commit doesn't match."
    )


def contributor(is_employee: bool | None = False) -> UserData:
    user_data = UserData()
    user_data.is_employee = is_employee
    return user_data


def bug(bug_id="2", assigned_to="nobody@mozilla.org", keywords=(), mentors=()):
    return Bug(
        id=bug_id,
        assigned_to=assigned_to,
        keywords=frozenset(keywords),
        mentors=tuple(mentors),
    )


def test_find_unassigned_bugs():
    m_bmo = mock.create_autospec(BMOAPI, instance=True)
    m_bmo.whoami.return_value = {"name": "Me@example.com"}
    mine = bug("1", assigned_to="me@example.com")
    unassigned = bug("2")
    taken = bug("3", assigned_to="x@y.com")
    unassigned_gfb = bug("5", keywords=["good-first-bug"])
    taken_gfb = bug("6", assigned_to="x@y.com", keywords=["good-first-bug"])
    # Bugzilla doesn't return the bugs in the order they were asked for.
    m_bmo.bugs.return_value = [taken_gfb, taken, unassigned_gfb, unassigned, mine]

    commits = [commit(bug_id=bug_id) for bug_id in ("1", "2", "5", "3", "6", "4", "2")]
    assert submit.find_unassigned_bugs(commits, contributor(), m_bmo) == [
        unassigned,
        taken,
        taken_gfb,
    ], (
        "Bugs not assigned to the user should be found, in the order of the "
        "stack, except good first bugs that nobody is assigned to."
    )
    (
        m_bmo.bugs.assert_called_once_with(["1", "2", "5", "3", "6", "4"]),
        "Each bug should be asked for once, in a single request.",
    )

    m_bmo.reset_mock()
    for user_data in (contributor(True), contributor(None)):
        assert not submit.find_unassigned_bugs(commits, user_data, m_bmo)
    m_bmo.whoami.assert_not_called()

    assert not submit.find_unassigned_bugs(
        [
            commit(bug_id="2", rev_id=1),
            commit(bug_id="2", submit=False),
            commit(bug_id=None),
        ],
        contributor(),
        m_bmo,
    ), "Only new revisions with a bug should be checked."
    m_bmo.whoami.assert_not_called()

    assert not submit.find_unassigned_bugs(commits, contributor(), None), (
        "The check should be skipped without a Bugzilla URL."
    )

    m_bmo.bugs.side_effect = BMOAPIError("nope")
    assert not submit.find_unassigned_bugs(commits, contributor(), m_bmo), (
        "The check should be skipped if the bugs can't be looked up."
    )

    m_bmo.bugs.side_effect = None
    m_bmo.whoami.side_effect = BMOAPIError("nope")
    assert not submit.find_unassigned_bugs(commits, contributor(), m_bmo)


UNASSIGNED_GNB = bug("2", keywords=["good-next-bug"])
UNASSIGNED_MENTORED = bug("2", mentors=["mentor@example.com"])
UNASSIGNED = bug("2", keywords=["perf"])
TAKEN = bug("3", assigned_to="x@y.com")
TAKEN_GNB = bug("3", assigned_to="x@y.com", keywords=["good-next-bug"])


@pytest.mark.parametrize(
    "unassigned,options,answer,expected",
    [
        ([], submit.SubmitOptions(), None, True),
        ([UNASSIGNED], submit.SubmitOptions(), "Yes", True),
        ([UNASSIGNED], submit.SubmitOptions(), "No", False),
        ([UNASSIGNED], submit.SubmitOptions(yes=True), None, True),
        ([UNASSIGNED], submit.SubmitOptions(auto_submit=True), None, True),
    ],
)
@mock.patch("mozphab.commands.submit.prompt")
@mock.patch("mozphab.commands.submit.find_unassigned_bugs")
def test_confirm_unassigned_bugs(
    m_find, m_prompt, unassigned, options, answer, expected
):
    m_find.return_value = unassigned
    m_prompt.return_value = answer

    with mock.patch.object(submit, "logger") as m_logger:
        assert (
            submit.confirm_unassigned_bugs(
                repo_session(mock.MagicMock(), user_data=contributor()), [], options
            )
            is expected
        )

    assert m_logger.warning.called == bool(unassigned)
    assert m_prompt.called == (bool(unassigned) and options.can_prompt)


def unassigned_bugs_warning(unassigned: list[Bug]) -> str:
    with (
        mock.patch.object(submit, "find_unassigned_bugs", return_value=unassigned),
        mock.patch.object(submit, "logger") as m_logger,
    ):
        submit.confirm_unassigned_bugs(
            repo_session(mock.MagicMock(), user_data=contributor()),
            [],
            submit.SubmitOptions(yes=True),
        )
    args = m_logger.warning.call_args.args
    # Join the wrapped lines back up to check the sentences.
    return " ".join((args[0] % args[1:]).split())


SUITABLE = [
    "Bug 2 is not assigned to you.",
    "may be closed without review, as reviewer time is limited.",
    "Before submitting a patch, comment on the bug",
    "please follow the guidelines for contributing code",
]
NOT_SUITABLE = ["someone else", "mentored", "something to work on", "really think"]


@pytest.mark.parametrize(
    "unassigned,present,absent",
    [
        ([UNASSIGNED_GNB], SUITABLE, NOT_SUITABLE),
        ([UNASSIGNED_MENTORED], SUITABLE, NOT_SUITABLE),
        (
            [UNASSIGNED],
            [
                "Bug 2 is not assigned to you.",
                "isn't mentored or marked as a good-first-bug or good-next-bug",
                "as reviewer time is limited.",
                "If you're looking for something to work on",
            ],
            ["someone else", "guidelines", "really think"],
        ),
        *(
            (
                [taken],
                [
                    "Bug 3 is assigned to someone else, who may already be "
                    "working on it.",
                    "may be closed without review. If you really think nobody is "
                    "working on it, comment on the bug to ask to be assigned",
                    "guidelines for contributing code",
                ],
                ["reviewer time", "mentored", "something to work on", "Before"],
            )
            for taken in (TAKEN, TAKEN_GNB)
        ),
        (
            [UNASSIGNED_GNB, TAKEN],
            [
                "Bug 2 is not assigned to you. Bug 3 is assigned to someone else",
                "as reviewer time is limited.",
                "Before submitting a patch",
                "guidelines for contributing code",
            ],
            ["mentored", "something to work on", "really think"],
        ),
        (
            [UNASSIGNED, TAKEN],
            [
                "Bug 2 is not assigned to you. It isn't mentored",
                "If you're looking for something to work on",
            ],
            ["guidelines"],
        ),
    ],
)
def test_unassigned_bugs_warning(unassigned, present, absent):
    text = unassigned_bugs_warning(unassigned)
    assert submit.CONTRIBUTING_URL in text
    for phrase in present:
        assert phrase in text
    for phrase in absent:
        assert phrase not in text


def test_submit_applies_the_validation(m_conduit, m_repo, m_validate, m_logger):
    """`submit_stack` skips the unchanged commits and links the existing revisions."""
    unchanged = commit(bug_id="1", body="Differential Revision: http://example.test/D1")
    changed = commit(bug_id="1", body="Differential Revision: http://example.test/D2")
    unchanged.name, changed.name = "unchanged", "changed"
    m_repo.commit_stack.return_value = [unchanged, changed]
    m_validate.return_value = submit.StackValidation(
        unchanged=frozenset({"unchanged"}),
        revision_phids={"unchanged": "PHID-DREV-1", "changed": "PHID-DREV-2"},
    )

    submit.submit_stack(repo_session(m_repo, conduit=m_conduit), submit_options())

    assert not unchanged.submit, "An unchanged commit should not be submitted."
    assert unchanged.rev_phid == "PHID-DREV-1", "Its revision should be linked."
    assert m_conduit.update_revision.call_count == 1, "Only one revision changed."


def test_remote_state_has_reviewers():
    remote = submit.RemoteState(
        revisions={
            123: Revision(id=123, phid="PHID-DREV-123"),
            456: Revision(id=456, phid="PHID-DREV-456", reviewer_phids=("PHID-1",)),
        }
    )

    assert not remote.has_reviewers(Commit(rev_id=None)), (
        "A commit without a revision has no remote reviewers."
    )
    assert not remote.has_reviewers(Commit(rev_id=123)), (
        "A revision without reviewers has no remote reviewers."
    )
    assert remote.has_reviewers(Commit(rev_id=456)), (
        "A revision with reviewers has remote reviewers."
    )


def test_plan_revisions():
    unchanged = commit(rev_id=1, submit=False)
    updated = commit(rev_id=2)
    created = commit()
    commits = [unchanged, updated, created]

    plans = submit.plan_revisions(commits, submit.SubmitOptions(ai_review=True))
    assert plans == [
        submit.CommitPlan(
            index=1, is_update=True, parent_index=None, request_ai_review=False
        ),
        submit.CommitPlan(
            index=2, is_update=False, parent_index=1, request_ai_review=True
        ),
    ], "Unchanged commits are skipped, and new revisions stack on the previous one."

    plans = submit.plan_revisions(commits, submit.SubmitOptions(no_stack=True, ai=True))
    assert [plan.parent_index for plan in plans] == [
        None,
        None,
    ], "`--no-stack` shouldn't stack new revisions."
    assert all(plan.request_ai_review for plan in plans), (
        "`--ai` should request AI review of every revision."
    )


def stack(local: str, graph: dict[str, str]) -> tuple[list[Commit], submit.RemoteState]:
    """Return the commits of the `local` stack and a remote state with `graph`.

    Each letter of `local` is a commit, from the bottom of the stack, with `N`
    for new commits. `graph` maps each revision's letter to its parents' letters
    in the `stackGraph` of every revision, letters missing from `local` being
    outside the selected stack.
    """
    letters = sorted(set(local + "".join(graph) + "".join(graph.values())) - {"N"})
    ids = {letter: index + 1 for index, letter in enumerate(letters)}
    stack_graph = {
        f"PHID-DREV-{letter}": tuple(f"PHID-DREV-{parent}" for parent in parents)
        for letter, parents in graph.items()
    }
    revisions = {
        ids[letter]: Revision(
            id=ids[letter], phid=f"PHID-DREV-{letter}", stack_graph=stack_graph
        )
        for letter in letters
    }
    commits = [
        commit(rev_id=None if letter == "N" else ids[letter]) for letter in local
    ]
    return commits, submit.RemoteState(revisions=revisions)


@pytest.mark.parametrize(
    "local, graph, stale",
    [
        ("ABC", {"A": "", "B": "A", "C": "B"}, ""),
        ("ABN", {"A": "", "B": "A"}, ""),
        # A new commit inserted in the stack is created on top of the previous one,
        # but the next one still depends on its old parent.
        ("ANB", {"A": "", "B": "A"}, "B"),
        ("NAB", {"A": "", "B": "A"}, "A"),
        # Reordering keeps the old dependencies.
        ("BAC", {"A": "", "B": "A", "C": "B"}, "BAC"),
        ("BA", {"A": "", "B": "A"}, "BA"),
        # A depending on a selected revision other than the previous one.
        ("ABC", {"A": "", "B": "A", "C": "AB"}, "C"),
        # The revisions outside the selected stack aren't compared.
        ("BC", {"A": "", "B": "A", "C": "B"}, ""),
        ("BC", {"B": "Z", "C": "BY"}, ""),
        # A removed revision.
        ("AC", {"A": "", "B": "A", "C": "B"}, "C"),
        # The remote parents of C are unknown.
        ("ABC", {"A": "", "B": "A"}, ""),
        ("NN", {}, ""),
    ],
)
def test_plan_reorg_advice_finds_stale_revisions(local, graph, stale):
    commits, remote = stack(local, graph)

    advice = submit.plan_reorg_advice(commits, remote, submit.SubmitOptions())

    if stale:
        assert advice
        assert "".join(revision.phid[-1] for revision in advice.revisions) == stale
    else:
        assert advice is None


def test_plan_reorg_advice_uses_other_stack_graphs():
    commits, remote = stack("BA", {})
    remote = submit.RemoteState(
        revisions={
            1: with_stack_graph(remote.revisions[1], {"PHID-DREV-B": ["PHID-DREV-A"]}),
            2: remote.revisions[2],
        }
    )

    advice = submit.plan_reorg_advice(commits, remote, submit.SubmitOptions())

    assert advice
    assert [revision.id for revision in advice.revisions] == [2], (
        "B's parents come from A's `stackGraph`, and A's own parents are unknown."
    )


@pytest.mark.parametrize(
    "options",
    [
        submit.SubmitOptions(no_stack=True),
        submit.SubmitOptions(uplift=mock.sentinel.uplift),
    ],
)
def test_plan_reorg_advice_skipped(options):
    commits, remote = stack("BA", {"A": "", "B": "A"})

    assert submit.plan_reorg_advice(commits, remote, options) is None


@pytest.mark.parametrize("changed", [False, True], ids=["unchanged", "changed"])
def test_submit_warns_about_stale_dependencies(
    m_conduit, m_repo, m_validate, m_logger, changed
):
    """A reordered stack gets the `reorg` hint, whether its patches changed or not.

    Once submitted, the hint names the commits as they are after being amended.
    """
    commits, remote = stack("BA", {"A": "", "B": "A"})
    for index, local in enumerate(commits):
        local.bug_id = "1"
        local.body = f"Differential Revision: http://example.test/D{local.rev_id}"
        local.node = f"old{index}"
    m_repo.commit_stack.return_value = commits
    m_conduit.preload_for_validation.return_value = (remote.revisions, {})
    if not changed:
        m_validate.return_value = submit.StackValidation(
            unchanged=frozenset(local.name for local in commits)
        )

    def refresh_commit_stack(commits):
        for index, local in enumerate(commits):
            local.node = f"new{index}"

    m_repo.refresh_commit_stack.side_effect = refresh_commit_stack
    m_repo.options = repository.RepositoryOptions()
    m_repo.stack_range.side_effect = lambda commits: (
        commits[0].node,
        commits[-1].node,
    )

    with mock.patch.object(submit, "find_unchanged_patches", return_value=frozenset()):
        submit.submit_stack(repo_session(m_repo, conduit=m_conduit), submit_options())

    m_repo.stack_range.assert_called_once_with(commits)
    nodes = "new0 new1" if changed else "old0 old1"
    warnings = m_logger.warning.call_args_list
    mismatch = warnings.index(mock.call(Contains("don't match"), "D2 and D1"))
    command = warnings.index(
        mock.call(
            Contains("Run `%s`"),
            f"moz-phab reorg {nodes}",
            "",
            "D2 and D1",
            Contains("with `--force` if"),
        )
    )
    submitted = warnings.index(
        mock.call("\nCompleted") if changed else mock.call("No changes to submit.")
    )
    assert mismatch < submitted < command, (
        "The mismatch is reported before submitting, and the command after."
    )
    assert not any(
        "abandon" in call.args[0] for call in m_logger.warning.call_args_list
    ), "Nothing is outside the submitted stack."
    assert m_conduit.update_revision.call_count == (2 if changed else 0)


@mock.patch("mozphab.commands.submit.prompt", return_value="No")
def test_cancelled_submit_skips_the_reorg_command(
    m_prompt, m_conduit, m_repo, m_validate, m_logger
):
    commits, remote = stack("BA", {"A": "", "B": "A"})
    for local in commits:
        local.bug_id = "1"
        local.body = f"Differential Revision: http://example.test/D{local.rev_id}"
    m_repo.commit_stack.return_value = commits
    m_conduit.preload_for_validation.return_value = (remote.revisions, {})

    with mock.patch.object(submit, "find_unchanged_patches", return_value=frozenset()):
        session = repo_session(m_repo, conduit=m_conduit)
        assert submit.submit_stack(session, submit.SubmitOptions()) == []

    m_prompt.assert_called_once_with(Contains("Submit to"), mock.ANY)
    m_logger.warning.assert_any_call(Contains("don't match"), "D2 and D1")
    m_repo.stack_range.assert_not_called()


@pytest.mark.parametrize(
    "local, graph, stale, force, outside_range",
    [
        ("BA", {"A": "", "B": "A"}, "BA", False, False),
        # N gets A as its parent, which B still depends on.
        ("ANB", {"A": "", "B": "A"}, "B", True, False),
        # N gets no parent, and nothing depends on it.
        ("NAB", {"A": "", "B": "A"}, "A", False, False),
        ("CB", {"A": "", "B": "A", "C": "B"}, "CB", False, True),
    ],
)
def test_plan_reorg_advice(local, graph, stale, force, outside_range):
    commits, remote = stack(local, graph)

    advice = submit.plan_reorg_advice(commits, remote, submit.SubmitOptions())

    assert advice
    assert "".join(revision.phid[-1] for revision in advice.revisions) == stale
    assert (advice.force, advice.outside_range) == (force, outside_range)


@pytest.mark.parametrize(
    "force, flags, suffix, keep_open",
    [
        (
            False,
            [],
            Contains("with `--force` if"),
            "`--no-abandon` (or `--no-abandon-unconnected` with `--force`)",
        ),
        (True, ["--force"], "", "`--no-abandon-unconnected`"),
    ],
)
def test_reorg_advice_outside_the_range(m_logger, force, flags, suffix, keep_open):
    repo = mock.Mock(options=repository.RepositoryOptions())
    repo.stack_range.return_value = ("aaa", "bbb")
    commits, remote = stack("A", {"A": ""})
    advice = submit.ReorgAdvice(
        revisions=tuple(remote.revisions.values()), force=force, outside_range=True
    )

    submit.log_reorg_advice(repo, commits, advice)

    command = " ".join(["moz-phab", "reorg", *flags, "aaa", "bbb"])
    m_logger.warning.assert_any_call(Contains("Run `%s`"), command, "", "D1", suffix)
    m_logger.warning.assert_any_call(Contains("can abandon or unlink"), keep_open)


@pytest.mark.parametrize(
    "options, flags, location",
    [
        (repository.RepositoryOptions(), [], ""),
        (repository.RepositoryOptions(path="../repo"), [], " in ../repo"),
        (repository.RepositoryOptions(avoid_jj=True), ["--avoid-jj-vcs"], ""),
        (repository.RepositoryOptions(safe_mode=True), ["--safe-mode"], ""),
    ],
)
@mock.patch("mozphab.args.find_repo_root")
def test_reorg_advice_finds_the_submitted_repository(
    m_find_repo_root, m_logger, options, flags, location
):
    """`reorg` has no `--path`, and would pick jj over Git without `--avoid-jj-vcs`."""
    repo = mock.Mock(options=options)
    repo.stack_range.return_value = ("aaa", "bbb")
    commits, remote = stack("A", {"A": ""})
    advice = submit.ReorgAdvice(revisions=tuple(remote.revisions.values()))

    submit.log_reorg_advice(repo, commits, advice)

    command = " ".join(["moz-phab", "reorg", *flags, "aaa", "bbb"])
    m_logger.warning.assert_any_call(
        Contains("Run `%s`"), command, location, "D1", mock.ANY
    )

    # Inside a repository, an unknown first argument falls back to `submit`.
    m_find_repo_root.return_value = "/repo"
    args = parse_args(shlex.split(command)[1:], Config(should_access_file=False))
    assert args.command == "reorg"
    assert (args.start_rev, args.end_rev) == ("aaa", "bbb")
    assert args.avoid_jj_vcs == options.avoid_jj
    assert args.safe_mode == options.safe_mode
