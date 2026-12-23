# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

import email.message
import io
import json
from unittest import mock
from urllib.error import HTTPError

import pytest

from mozphab import mozphab
from mozphab.commands.submit import (
    RemoteState,
    UpliftSettings,
    local_uplift_if_possible,
    update_commits_for_uplift,
)
from mozphab.commands.uplift import (
    UpliftOptions,
    attempt_link_assessment,
    build_assessment_linking_url,
    link_assessment,
    list_trains,
    list_trains_command,
    uplift,
)
from mozphab.commits import Commit
from mozphab.config import Config
from mozphab.exceptions import Error
from mozphab.helpers import ORIGINAL_DIFF_REV_RE
from mozphab.models import PhabricatorRepository, Revision
from mozphab.repository import Repository


class Repo(Repository):
    """`Repository` stand-in recording whether an uplift was attempted."""

    def __init__(self, unified_head="beta", is_descendant=True, phid="PHID-beta"):
        # `Repository.__init__` reads `.arcconfig` files and the Phabricator URL.
        self.unified_head = unified_head
        self._is_descendant = is_descendant
        self.uplift_called = False
        # Read back by the `Repository.phid` property.
        self._phid = phid

    def get_repo_head_branch(self, repository: PhabricatorRepository) -> str | None:
        return self.unified_head

    def is_descendant(self, node: str) -> bool:
        return self._is_descendant

    def uplift_commits(self, dest: str, commits: list[Commit]) -> list[Commit]:
        self.uplift_called = True
        return commits


# The release train repository `uplift` submits to in the tests.
BETA = PhabricatorRepository(
    phid="PHID-REPO-BETA", short_name="firefox-beta", default_branch="beta"
)


def test_local_uplift_if_possible():
    commits = [
        Commit(
            title="A",
            reviewers={"granted": ["john"], "request": []},
            bug_id=None,
            body="",
            rev_id=1,
        ),
    ]

    repo = Repo()

    uplift = UpliftSettings(repository=BETA, train="train", no_rebase=True)
    assert local_uplift_if_possible(uplift, repo, commits) == (
        True,
        "beta",
    ), "Should do a one-off uplift when `--no-rebase` is set, based on the head."

    repo = Repo(is_descendant=False)
    assert local_uplift_if_possible(uplift, repo, commits) == (
        True,
        None,
    ), "`--no-rebase` commits off the unified head shouldn't report it as the base."

    uplift = UpliftSettings(repository=BETA, train="train")
    repo = Repo(unified_head=None)

    assert local_uplift_if_possible(uplift, repo, commits) == (
        True,
        None,
    ), "Should avoid do a one-off when no unified head is found."

    repo = Repo(is_descendant=True)
    assert local_uplift_if_possible(uplift, repo, commits) == (
        False,
        "beta",
    ), "Should avoid uplifting commits locally when destination is a descendant."

    # Rebase-uplift case.
    repo = Repo(
        is_descendant=False,
        unified_head="beta",
    )
    uplift = UpliftSettings(repository=BETA, train="beta", no_rebase=False)
    assert local_uplift_if_possible(uplift, repo, commits) == (
        False,
        "beta",
    ), "Uplifting commits locally should amend them as well."
    assert repo.uplift_called, (
        "Should call `uplift_commits` when non-descendant unified head found."
    )


def test_update_commits_for_uplift_sets_relman_review():
    commits = [
        Commit(
            title="A",
            reviewers={"granted": ["john"], "request": []},
            bug_id=None,
            body="",
            rev_id=None,
        ),
        Commit(
            title="B",
            reviewers={"granted": ["john"], "request": ["doe"]},
            bug_id=None,
            body="",
            rev_id=None,
        ),
    ]

    update_commits_for_uplift(
        commits, PhabricatorRepository(phid="PHID-beta"), RemoteState()
    )

    reviewers = commits[0].reviewers

    assert not reviewers["request"], (
        "Uplifted patch should have no requested reviewers initially."
    )
    assert not reviewers["granted"], (
        "Uplifted patch should have no granted reviewers initially."
    )

    reviewers = commits[1].reviewers

    assert not reviewers["request"], (
        "Uplifted patch should have no requested reviewers initially."
    )
    assert not reviewers["granted"], (
        "Uplifted patch should have no granted reviewers initially."
    )


def test_update_commits_for_uplift_sets_original_revision():
    commits = [
        # Check initial submission.
        Commit(
            title="bug 1: firstline r?reviewer",
            reviewers={"granted": ["john"], "request": []},
            bug_id="1",
            body=(
                "bug 1: firstline r?reviewer\n"
                "\n"
                "Differential Revision: https://phabricator.services.mozila.com/D1\n"
            ),
            rev_id=1,
        ),
        # Check update of existing uplift revision.
        Commit(
            title="bug 1: firstline r?reviewer",
            reviewers={"granted": ["john"], "request": []},
            bug_id="1",
            body=(
                "bug 1: firstline r?reviewer\n"
                "\n"
                "Original Revision: https://phabricator.services.mozila.com/D1\n"
                "\n"
                "Differential Revision: https://phabricator.services.mozila.com/D2\n"
            ),
            rev_id=2,
        ),
        # Check another initial submission.
        Commit(
            title="bug 3: commit message",
            reviewers={"granted": [], "request": []},
            bug_id="3",
            body=(
                "bug 3: commit message\n"
                "\n"
                "Differential Revision: https://phabricator.services.mozila.com/D3\n"
            ),
            rev_id=3,
        ),
    ]

    revisions = [
        Revision(id=1, phid="PHID-DREV-1", repository_phid="PHID-mc"),
        Revision(id=2, phid="PHID-DREV-2", repository_phid="PHID-beta"),
        Revision(id=3, phid="PHID-DREV-3", repository_phid="PHID-mc"),
    ]
    update_commits_for_uplift(
        commits,
        PhabricatorRepository(phid="PHID-beta"),
        RemoteState(revisions={revision.id: revision for revision in revisions}),
    )

    # Initial submission.
    body = commits[0].body
    rev_id = commits[0].rev_id

    assert "Differential Revision:" not in body
    assert "Original Revision:" in body
    assert rev_id is None

    # Update of existing uplift.
    body = commits[1].body
    rev_id = commits[1].rev_id

    assert "Differential Revision:" in body
    assert "Original Revision:" in body
    assert rev_id == 2

    # Another initial submission.
    body = commits[2].body
    rev_id = commits[2].rev_id

    assert "Differential Revision:" not in body
    original_revision = ORIGINAL_DIFF_REV_RE.search(body)
    assert original_revision, "The body should carry an `Original Revision` line."
    assert original_revision.group("rev") == "3"
    assert rev_id is None


def test_uplift_beta_commit_to_esr():
    commit = Commit(
        title="bug 2: commit message r=john",
        reviewers={"granted": ["john"], "request": []},
        bug_id="2",
        body=(
            "bug 2: commit message r=john\n"
            "\n"
            "Original Revision: https://phabricator.services.mozila.com/D1\n"
            "\n"
            "Differential Revision: https://phabricator.services.mozila.com/D2\n"
        ),
        rev_id=2,
    )

    revisions = [
        Revision(id=2, phid="PHID-DREV-2", repository_phid="PHID-beta"),
    ]
    update_commits_for_uplift(
        [commit],
        PhabricatorRepository(phid="PHID-esr"),
        RemoteState(revisions={revision.id: revision for revision in revisions}),
    )

    reviewers = commit.reviewers
    body = commit.body
    rev_id = commit.rev_id

    assert not reviewers["request"]
    assert not reviewers["granted"]
    assert "Differential Revision:" not in body
    original_revision = ORIGINAL_DIFF_REV_RE.search(body)
    assert original_revision, "The body should carry an `Original Revision` line."
    assert original_revision.group("rev") == "1"
    assert rev_id is None


def test_update_commits_for_uplift_strips_dontbuild():
    commits = [
        Commit(
            title="bug 1: fix something r=reviewer DONTBUILD",
            reviewers={"granted": ["reviewer"], "request": []},
            bug_id="1",
            body=(
                "bug 1: fix something r=reviewer DONTBUILD\n"
                "\n"
                "Differential Revision: https://phabricator.services.mozila.com/D1\n"
            ),
            rev_id=1,
        ),
        Commit(
            title="bug 2: another fix r=reviewer DONTBUILD (NPOTB)",
            reviewers={"granted": ["reviewer"], "request": []},
            bug_id="2",
            body=(
                "bug 2: another fix r=reviewer DONTBUILD (NPOTB)\n"
                "\n"
                "Differential Revision: https://phabricator.services.mozila.com/D2\n"
            ),
            rev_id=2,
        ),
    ]

    revisions = [
        Revision(id=1, phid="PHID-DREV-1", repository_phid="PHID-mc"),
        Revision(id=2, phid="PHID-DREV-2", repository_phid="PHID-mc"),
    ]
    update_commits_for_uplift(
        commits,
        PhabricatorRepository(phid="PHID-beta"),
        RemoteState(revisions={revision.id: revision for revision in revisions}),
    )

    assert "DONTBUILD" not in commits[0].title, (
        "DONTBUILD should be stripped from title on uplift."
    )
    assert commits[0].title == "bug 1: fix something r=reviewer", (
        "Title should have DONTBUILD removed."
    )

    assert "DONTBUILD" not in commits[1].title, (
        "DONTBUILD (NPOTB) should be stripped from title on uplift."
    )
    assert commits[1].title == "bug 2: another fix r=reviewer", (
        "Title should have DONTBUILD (NPOTB) removed."
    )


def test_build_assessment_linking_url():
    url = build_assessment_linking_url("https://lando.moz.tools", 123)
    assert url == "https://lando.moz.tools/uplift/request/?revisions=123", (
        "Revision ID only should produce expected URL."
    )

    url = build_assessment_linking_url("https://lando.moz.tools", 123, 5)
    assert (
        url == "https://lando.moz.tools/uplift/request/?revisions=123&assessment_id=5"
    ), "Revision ID and assessment ID should produce expected URL."

    url = build_assessment_linking_url("https://lando.moz.tools/", 456)
    assert url == "https://lando.moz.tools/uplift/request/?revisions=456", (
        "Trailing slash in Lando URL should produce valid URL."
    )

    url = build_assessment_linking_url("https://lando.moz.tools/", 456, 10)
    assert (
        url == "https://lando.moz.tools/uplift/request/?revisions=456&assessment_id=10"
    ), "Trailing slash in Lando URL with assessment ID should produce valid URL."


def make_urlopen_response(data: dict) -> mock.MagicMock:
    """Create a mock context manager matching `urllib.request.urlopen` usage."""
    response = mock.MagicMock()
    response.read.return_value = json.dumps(data).encode()
    response.__enter__ = mock.Mock(return_value=response)
    response.__exit__ = mock.Mock(return_value=False)
    return response


@mock.patch("mozphab.commands.uplift.url_request.urlopen")
def test_link_assessment(m_urlopen):

    response_data = {"revision_id": 123, "assessment_id": 5, "created": True}
    m_urlopen.return_value = make_urlopen_response(response_data)

    result = link_assessment("https://lando.moz.tools", 123, 5, "test-token")

    m_urlopen.assert_called_once()
    request = m_urlopen.call_args[0][0]

    assert request.full_url == "https://lando.moz.tools/api/uplift/assessments/link", (
        "Request URL should point to the Lando assessment linking endpoint."
    )
    assert request.get_header("X-phabricator-api-key") == "test-token", (
        "Request should include the Phabricator API token header."
    )
    assert request.get_header("Content-type") == "application/json", (
        "Request should use JSON content type."
    )
    assert request.get_method() == "POST", "Request should use POST method."

    body = json.loads(request.data)
    assert body == {
        "revision_id": 123,
        "assessment_id": 5,
    }, "Request body should contain `revision_id` and `assessment_id`."

    assert result == response_data, "`link_assessment` should return the API response."


@mock.patch("mozphab.commands.uplift.url_request.urlopen")
def test_link_assessment_strips_trailing_slash(m_urlopen):

    response_data = {"revision_id": 456, "assessment_id": 10, "created": True}
    m_urlopen.return_value = make_urlopen_response(response_data)

    link_assessment("https://lando.moz.tools/", 456, 10, "test-token")

    request = m_urlopen.call_args[0][0]
    assert request.full_url == "https://lando.moz.tools/api/uplift/assessments/link", (
        "Trailing slash in Lando URL should be stripped."
    )


@mock.patch("mozphab.commands.uplift.url_request.urlopen")
def test_link_assessment_http_error_rfc7807(m_urlopen):
    """Error response with RFC 7807 Problem Details JSON."""

    problem_body = json.dumps(
        {
            "type": "about:blank",
            "title": "Bad Request",
            "status": 400,
            "detail": "Revision D123 is not an uplift revision.",
        }
    ).encode()

    m_urlopen.side_effect = HTTPError(
        url="https://lando.moz.tools/api/uplift/assessments/link",
        code=400,
        msg="Bad Request",
        hdrs=email.message.Message(),
        fp=io.BytesIO(problem_body),
    )

    with pytest.raises(Error, match="Failed to link assessment") as exc_info:
        link_assessment("https://lando.moz.tools", 123, 5, "test-token")

    error_message = str(exc_info.value)
    assert "HTTP 400" in error_message, "Error should include the HTTP status code."
    assert "Revision D123 is not an uplift revision." in error_message, (
        "Error should include the RFC 7807 `detail`."
    )


@mock.patch("mozphab.commands.uplift.url_request.urlopen")
def test_link_assessment_http_error_non_json(m_urlopen):
    """Error response with a non-JSON body falls back to raw text."""

    m_urlopen.side_effect = HTTPError(
        url="https://lando.moz.tools/api/uplift/assessments/link",
        code=500,
        msg="Internal Server Error",
        hdrs=email.message.Message(),
        fp=io.BytesIO(b"Internal Server Error"),
    )

    with pytest.raises(Error, match="Failed to link assessment") as exc_info:
        link_assessment("https://lando.moz.tools", 123, 5, "test-token")

    error_message = str(exc_info.value)
    assert "HTTP 500" in error_message, "Error should include the HTTP status code."
    assert "Internal Server Error" in error_message, (
        "Error should fall back to the raw response body."
    )


@pytest.mark.parametrize(
    "side_effect, expected",
    [
        (None, True),
        (Error("something went wrong"), False),
    ],
    ids=["success", "failure"],
)
@mock.patch("mozphab.commands.uplift.link_assessment")
def test_try_link_assessment(m_link_assessment, side_effect, expected):
    m_link_assessment.side_effect = side_effect

    result = attempt_link_assessment("https://lando.moz.tools", 123, 5, "test-token")

    assert result is expected, (
        f"`try_link_assessment` should return `{expected}` "
        f"when `link_assessment` {'succeeds' if expected else 'raises `Error`'}."
    )
    m_link_assessment.assert_called_once_with(
        "https://lando.moz.tools", 123, 5, "test-token"
    )


def test_uplift_options_from_args():
    """`--open-browser` overrides `ui.open_browser`, which is used otherwise."""
    test_config = Config(should_access_file=False)
    test_config.open_browser = False

    options = UpliftOptions.from_args(
        mozphab.parse_args(
            ["uplift", "--train", "beta"], Config(should_access_file=False)
        ),
        test_config,
    )
    assert options.train == "beta", "`--train` should be kept."
    assert not options.no_rebase, "Uplifts should be rebased by default."
    assert not options.open_browser, (
        "`ui.open_browser` should be used when `--open-browser` isn't passed."
    )

    options = UpliftOptions.from_args(
        mozphab.parse_args(
            ["uplift", "--open-browser"], Config(should_access_file=False)
        ),
        test_config,
    )
    assert options.open_browser, "`--open-browser` should override the config."


def test_list_trains_needs_no_repository():
    args = mozphab.parse_args(
        ["uplift", "--list-trains"], Config(should_access_file=False)
    )

    assert args.func is list_trains_command, (
        "`--list-trains` should only list the trains."
    )
    assert not args.needs_repo, (
        "Listing the trains shouldn't need a repository, or commits to uplift."
    )
    assert args.repo_optional, (
        "Listing the trains should use the repository it is run in, if any."
    )


def test_uplift_still_needs_a_repository():
    args = mozphab.parse_args(
        ["uplift", "--train", "beta"], Config(should_access_file=False)
    )

    assert args.func is uplift, "Uplifting should still run `uplift`."
    assert args.needs_repo, "Uplifting needs the repository holding the commits."


@mock.patch("mozphab.commands.uplift.logger")
def test_list_trains_lists_the_uplift_repositories(m_logger):
    m_conduit = mock.Mock()
    m_conduit.get_repositories_with_tag.return_value = [
        {"fields": {"shortName": "firefox-beta"}},
        {"fields": {"shortName": "firefox-release"}},
    ]

    list_trains(m_conduit)

    assert [call.args[0] for call in m_logger.info.call_args_list] == [
        "Available trains for uplift:",
        "   - firefox-beta",
        "   - firefox-release",
    ], "Every uplift repository should be listed by its short name."


@mock.patch("mozphab.mozphab.open_repository")
@mock.patch("mozphab.mozphab.check_for_updates", new=mock.Mock(return_value=None))
@mock.patch("mozphab.commands.uplift.list_trains")
def test_main_lists_trains_without_a_repository(
    m_list_trains, m_open_repository, user_data
):
    m_open_repository.side_effect = Error("Not a repository")
    config = Config(should_access_file=False)

    mozphab.main(["uplift", "--list-trains"], config, is_development=True)

    assert m_open_repository.called, "A repository should be looked for."
    assert m_list_trains.call_count == 1, (
        "The trains should be listed when there is no repository."
    )
    conduit = m_list_trains.call_args.args[0]
    assert conduit.api_url == "https://phabricator.services.mozilla.com/api/", (
        "Without a repository, the Conduit client should use Mozilla's Phabricator."
    )


@mock.patch("mozphab.mozphab.open_repository")
@mock.patch("mozphab.mozphab.check_for_updates", new=mock.Mock(return_value=None))
@mock.patch("mozphab.commands.uplift.list_trains")
def test_main_lists_trains_with_the_repository_it_is_run_in(
    m_list_trains, m_open_repository, user_data
):
    repo = mock.MagicMock()
    m_open_repository.return_value = repo
    config = Config(should_access_file=False)

    mozphab.main(["uplift", "--list-trains"], config, is_development=True)

    assert m_list_trains.call_count == 1, "The trains should be listed."
    assert m_list_trains.call_args.args[0].repo is repo, (
        "The Conduit client should use the Phabricator the repository is set up with."
    )
    assert repo.cleanup.called, "The repository should be cleaned up afterwards."


@mock.patch("mozphab.mozphab.open_repository")
@mock.patch("mozphab.mozphab.check_for_updates", new=mock.Mock(return_value=None))
@mock.patch("mozphab.commands.uplift.uplift")
def test_main_still_fails_on_a_missing_repository_for_other_commands(
    m_uplift, m_open_repository, user_data
):
    m_open_repository.side_effect = Error("Not a repository")
    config = Config(should_access_file=False)

    with pytest.raises(SystemExit):
        mozphab.main(["uplift", "--train", "beta"], config, is_development=True)

    assert not m_uplift.called, (
        "A command that needs a repository shouldn't run without one."
    )
