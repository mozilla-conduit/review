# coding=utf-8
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

import json
from contextlib import contextmanager
from unittest import mock

import pytest
import urllib3
from immutabledict import immutabledict

from mozphab import exceptions, repository
from mozphab.commits import Commit
from mozphab.conduit import (
    CONDUIT_SEARCH_PAGE_SIZE,
    ConduitAPI,
    ConduitAPIError,
    normalise_reviewer,
)
from mozphab.diff import Diff
from mozphab.models import (
    CreateRawDiffResult,
    PhabricatorRepository,
    RemoteDiff,
    Revision,
    RevisionStatus,
)
from tests.conftest import search_diff, search_rev, search_revision


class Repo(repository.Repository):
    """`Repository` stand-in holding only the attributes Conduit reads."""

    api_url = "https://api_url"
    dot_path = "dot_path"
    phab_url = "phab_url"
    path = "path"
    cvs = "git"

    def __init__(self):
        # `Repository.__init__` reads `.arcconfig` files and the Phabricator URL.
        pass


# The release train repository `uplift` submits to in the tests.
BETA = PhabricatorRepository(phid="PHID-BETA", short_name="firefox-beta")


def test_set_args_from_repo(conduit):
    repo = Repo()
    conduit.set_repo(repo)
    assert conduit.repo == repo


def test_normalise_reviewer_can_preserve_group_marker():
    assert normalise_reviewer("#Reviewers!", strip_group=False) == "#reviewers"


@pytest.mark.parametrize(
    ("diff", "expected"),
    [
        (search_diff(message="Title r?alice\n\nBody"), "Title r?alice"),
        (search_diff(message=""), ""),
        (
            {
                "id": 1,
                "phid": "PHID-DIFF-1",
                "attachments": {"commits": {"commits": [{}]}},
            },
            "",
        ),
        (
            {
                "id": 1,
                "phid": "PHID-DIFF-1",
                "attachments": {"commits": {"commits": []}},
            },
            "",
        ),
        ({"id": 1, "phid": "PHID-DIFF-1"}, ""),
    ],
)
def test_diff_commit_title(diff, expected):
    assert RemoteDiff.from_conduit(diff).commit_title == expected, (
        "The title should be the first line of the diff's commit message."
    )


@pytest.mark.no_mock_token
@mock.patch("mozphab.conduit.read_json_field")
def test_load_api_token(m_read, conduit):
    m_read.return_value = False
    conduit.set_repo(Repo())
    with pytest.raises(ConduitAPIError):
        conduit.load_api_token()

    m_read.return_value = "x"
    assert conduit.load_api_token() == "x"


def test_api_url_comes_from_the_repository(conduit):
    conduit.set_repo(Repo())

    assert conduit.api_url == "https://api_url", (
        "The API URL should be the repository's."
    )


def test_api_url_defaults_to_mozilla_without_a_repository(monkeypatch, conduit):
    monkeypatch.delenv("MOZPHAB_PHABRICATOR_URL", raising=False)
    conduit.set_repo(None)

    assert conduit.api_url == "https://phabricator.services.mozilla.com/api/", (
        "Without a repository, Mozilla's Phabricator should be used."
    )


def test_api_url_can_be_overridden_without_a_repository(monkeypatch, conduit):
    monkeypatch.setenv("MOZPHAB_PHABRICATOR_URL", "https://phab.example.com")
    conduit.set_repo(None)

    assert conduit.api_url == "https://phab.example.com/api/", (
        "`MOZPHAB_PHABRICATOR_URL` should override the default."
    )


def test_api_url_must_be_https_without_a_repository(monkeypatch, conduit):
    monkeypatch.setenv("MOZPHAB_PHABRICATOR_URL", "http://phab.example.com")
    monkeypatch.setattr("mozphab.helpers.environment.HTTP_ALLOWED", False)
    conduit.set_repo(None)

    with pytest.raises(exceptions.Error, match="Only https connections are allowed"):
        _ = conduit.api_url


@pytest.mark.no_mock_token
def test_load_api_token_from_env(monkeypatch, conduit):
    monkeypatch.setenv("MOZPHAB_PHABRICATOR_API_TOKEN", "api-token123")

    conduit.set_repo(Repo())
    token = conduit.load_api_token()

    assert token == "api-token123", "API token should be loaded from environment."


@mock.patch("mozphab.conduit.ConduitAPI.load_api_token")
def test_build_request(m_load_api_token, conduit):
    m_load_api_token.return_value = "saved-token"
    conduit.set_repo(Repo())

    # default token
    assert conduit.build_request(
        method="method",
        args={"call": "args"},
        token=None,
    ) == {
        "data": (
            b"params=%7B%22"
            b"call%22%3A%22args%22%2C%22"
            b"__conduit__%22%3A%7B%22"
            b"token%22%3A%22saved-token%22%7D%7D&"
            b"output=json&"
            b"__conduit__=True"
        ),
        "method": "POST",
        "url": "https://api_url/method",
        "headers": {"User-Agent": mock.ANY},
    }

    # provided token
    assert conduit.build_request(
        method="method",
        args={"call": "args"},
        token="my-token",
    ) == {
        "data": (
            b"params=%7B%22"
            b"call%22%3A%22args%22%2C%22"
            b"__conduit__%22%3A%7B%22"
            b"token%22%3A%22my-token%22%7D%7D&"
            b"output=json&"
            b"__conduit__=True"
        ),
        "method": "POST",
        "url": "https://api_url/method",
        "headers": {"User-Agent": mock.ANY},
    }

    # unicode
    assert conduit.build_request(
        method="method",
        args={"call": "ćwikła"},
        token=None,
    ) == {
        "data": (
            b"params=%7B%22"
            b"call%22%3A%22%5Cu0107wik%5Cu0142a%22%2C%22"
            b"__conduit__%22%3A%7B%22"
            b"token%22%3A%22saved-token%22%7D%7D&"
            b"output=json&"
            b"__conduit__=True"
        ),
        "method": "POST",
        "url": "https://api_url/method",
        "headers": {"User-Agent": mock.ANY},
    }

    # empty dict, empty list
    assert conduit.build_request(
        method="method",
        args={"empty_dict": {}, "empty_list": []},
        token=None,
    ) == {
        "data": (
            b"params=%7B%22"
            b"empty_dict%22%3A%7B%7D%2C%22empty_list%22%3A%5B%5D%2C%22"
            b"__conduit__%22%3A%7B%22"
            b"token%22%3A%22saved-token%22%7D%7D&"
            b"output=json&"
            b"__conduit__=True"
        ),
        "method": "POST",
        "url": "https://api_url/method",
        "headers": {"User-Agent": mock.ANY},
    }


def _mock_pool_response(body: dict, status: int = 200) -> mock.MagicMock:
    resp = mock.MagicMock()
    resp.status = status
    resp.data = json.dumps(body).encode()
    return resp


@mock.patch("mozphab.conduit.ConduitAPI._get_http_pool")
@mock.patch("mozphab.conduit.ConduitAPI.load_api_token")
def test_call(m_load_api_token, m_get_pool, conduit):
    m_load_api_token.return_value = "token"
    conduit.set_repo(Repo())

    pool = mock.MagicMock()
    m_get_pool.return_value = pool

    # success
    pool.request.return_value = _mock_pool_response(
        {"result": "result", "error_code": False}
    )
    assert conduit.call("method", {"call": "args"}) == "result"

    # error
    pool.request.return_value = _mock_pool_response(
        {"error_info": "aieee", "error_code": 1}
    )
    with pytest.raises(ConduitAPIError) as conduit_error:
        conduit.call("method", {"call": "args"})
    assert conduit_error.value.args[0].startswith("Phabricator Error: ")


@mock.patch("mozphab.conduit.time.sleep")
@mock.patch("mozphab.conduit.ConduitAPI._get_http_pool")
@mock.patch("mozphab.conduit.ConduitAPI.load_api_token")
def test_call_retries_idempotent_methods(
    m_load_api_token, m_get_pool, m_sleep, conduit
):
    """Transient connection errors are retried for idempotent methods."""
    m_load_api_token.return_value = "token"
    conduit.set_repo(Repo())

    pool = mock.MagicMock()
    m_get_pool.return_value = pool

    # First two attempts fail with a urllib3 error, third succeeds.
    pool.request.side_effect = [
        urllib3.exceptions.MaxRetryError(
            pool, "u", ConnectionError("connection refused")
        ),
        urllib3.exceptions.MaxRetryError(
            pool, "u", ConnectionError("connection refused")
        ),
        _mock_pool_response({"result": {}, "error_code": False}),
    ]

    assert conduit.call("conduit.ping", {}) == {}
    assert pool.request.call_count == 3
    assert m_sleep.call_count == 2


@mock.patch("mozphab.conduit.time.sleep")
@mock.patch("mozphab.conduit.ConduitAPI._get_http_pool")
@mock.patch("mozphab.conduit.ConduitAPI.load_api_token")
def test_call_retries_on_http_error_status(
    m_load_api_token, m_get_pool, m_sleep, conduit
):
    """Non-2xx HTTP responses trigger the retry path for idempotent methods."""
    m_load_api_token.return_value = "token"
    conduit.set_repo(Repo())

    pool = mock.MagicMock()
    m_get_pool.return_value = pool

    # Two 500s, then a 200 success.
    pool.request.side_effect = [
        _mock_pool_response({}, status=500),
        _mock_pool_response({}, status=502),
        _mock_pool_response({"result": {}, "error_code": False}, status=200),
    ]

    assert conduit.call("conduit.ping", {}) == {}
    assert pool.request.call_count == 3
    assert m_sleep.call_count == 2


@mock.patch("mozphab.conduit.time.sleep")
@mock.patch("mozphab.conduit.ConduitAPI._get_http_pool")
@mock.patch("mozphab.conduit.ConduitAPI.load_api_token")
def test_call_no_retry_for_mutation_methods(
    m_load_api_token, m_get_pool, m_sleep, conduit
):
    """Mutation methods must not be retried (could create duplicates)."""
    m_load_api_token.return_value = "token"
    conduit.set_repo(Repo())

    pool = mock.MagicMock()
    m_get_pool.return_value = pool
    pool.request.side_effect = urllib3.exceptions.MaxRetryError(
        pool, "u", ConnectionError("connection refused")
    )

    with pytest.raises(urllib3.exceptions.MaxRetryError):
        conduit.call("differential.revision.edit", {})
    assert pool.request.call_count == 1
    assert m_sleep.call_count == 0


@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_ping(m_call, conduit):
    m_call.return_value = {}
    assert conduit.ping()

    m_call.side_effect = ConduitAPIError
    assert not conduit.ping()

    m_call.side_effect = exceptions.CommandError
    assert not conduit.ping()


@mock.patch("mozphab.conduit.ConduitAPI.call")
@mock.patch("mozphab.conduit.ConduitAPI.ping")
@mock.patch("mozphab.conduit.os")
@mock.patch("builtins.open")
def test_check(m_open, m_os, m_ping, m_call, conduit):
    conduit.set_repo(Repo())
    check = conduit.check

    m_os.path.join.return_value = "x"
    m_os.path.isfile.return_value = True
    assert check()
    m_os.utimie.assert_not_called()

    m_os.path.isfile.return_value = False
    m_ping.return_value = True
    assert check()
    m_open.assert_called_once_with("x", "a")
    m_os.utime.assert_called_once_with("x", None)

    m_ping.return_value = False
    assert not check()


@pytest.fixture
def get_revs(conduit):
    conduit.set_repo(repository.Repository("", "", "dummy", conduit=conduit))
    return conduit.get_revisions


@pytest.fixture
def m_call():
    with mock.patch("mozphab.conduit.ConduitAPI.call") as xmock:
        yield xmock


def test_get_revisions_both_ids_and_phids_fails(get_revs, m_call):
    with pytest.raises(ValueError):
        get_revs(ids=[1], phids=["PHID-1"])


def test_get_revisions_none_ids_fails(get_revs, m_call):
    with pytest.raises(ValueError):
        get_revs(ids=None)


def test_get_revisions_none_phids_fails(get_revs, m_call):
    with pytest.raises(ValueError):
        get_revs(phids=None)


basic_phab_result = immutabledict({"data": [{"id": 1, "phid": "PHID-1"}]})


def test_get_revisions_search_by_revid(get_revs, m_call):
    """Search `differential.revision.search` by revision ID."""
    m_call.return_value = basic_phab_result

    assert len(get_revs(ids=[1])) == 1
    m_call.assert_called_with(
        "differential.revision.search",
        {"constraints": {"ids": [1]}, "attachments": {"reviewers": True}},
    )


def test_get_revisions_search_by_phid(get_revs, m_call):
    """Search `differential.revision.search` by PHID."""
    m_call.return_value = basic_phab_result

    assert len(get_revs(phids=["PHID-1"])) == 1
    m_call.assert_called_with(
        "differential.revision.search",
        {"constraints": {"phids": ["PHID-1"]}, "attachments": {"reviewers": True}},
    )


def test_get_revisions_search_by_revid_with_dups(get_revs, m_call):
    """Search `differential.revision.search` by revision ID with duplicates."""
    m_call.return_value = basic_phab_result

    assert len(get_revs(ids=[1, 1])) == 2
    m_call.assert_called_with(
        "differential.revision.search",
        {"constraints": {"ids": [1]}, "attachments": {"reviewers": True}},
    )


def test_get_revisions_search_by_phid_with_dups(get_revs, m_call):
    """Search `differential.revision.search` by PHID with duplicates."""
    m_call.return_value = basic_phab_result

    assert len(get_revs(phids=["PHID-1", "PHID-1"])) == 2
    m_call.assert_called_with(
        "differential.revision.search",
        {"constraints": {"phids": ["PHID-1"]}, "attachments": {"reviewers": True}},
    )


multiple_phab_result = immutabledict(
    {
        "data": [
            {"id": 1, "phid": "PHID-1"},
            {"id": 2, "phid": "PHID-2"},
            {"id": 3, "phid": "PHID-3"},
        ]
    }
)


def test_get_revisions_search_by_revids_ordering(get_revs, m_call):
    """Ordering of results must match input when querying by revision IDs."""
    m_call.return_value = multiple_phab_result
    assert get_revs(ids=[2, 1, 3]) == [
        Revision(id=2, phid="PHID-2"),
        Revision(id=1, phid="PHID-1"),
        Revision(id=3, phid="PHID-3"),
    ]


def test_get_revisions_search_by_phids_ordering(get_revs, m_call):
    """Ordering of results must match input when querying by PHIDs."""
    m_call.return_value = multiple_phab_result
    assert get_revs(phids=["PHID-2", "PHID-1", "PHID-3"]) == [
        Revision(id=2, phid="PHID-2"),
        Revision(id=1, phid="PHID-1"),
        Revision(id=3, phid="PHID-3"),
    ]


def test_get_revisions_search_by_revids_missing(get_revs, m_call):
    """Phabricator does not return info on all revision IDs."""
    m_call.return_value = multiple_phab_result
    assert get_revs(ids=[2, 4, 1, 3]) == [
        Revision(id=2, phid="PHID-2"),
        Revision(id=1, phid="PHID-1"),
        Revision(id=3, phid="PHID-3"),
    ]


def test_get_revisions_search_by_phids_missing(get_revs, m_call):
    """Phabricator does not return info on all PHIDs, e.g. restricted access."""
    m_call.return_value = multiple_phab_result
    assert get_revs(phids=["PHID-2", "PHID-4", "PHID-1", "PHID-3"]) == [
        Revision(id=2, phid="PHID-2"),
        Revision(id=1, phid="PHID-1"),
        Revision(id=3, phid="PHID-3"),
    ]


def echo_search(method, api_call_args):
    """Return one result per id or phid in the search constraints."""
    ((key, values),) = api_call_args["constraints"].items()
    if key == "ids":
        return {"data": [{"id": v, "phid": "PHID-%s" % v} for v in values]}
    return {"data": [{"id": int(v[5:]), "phid": v} for v in values]}


def paged_values(values):
    page_size = CONDUIT_SEARCH_PAGE_SIZE
    return [values[:page_size], values[page_size:]]


@pytest.mark.parametrize("key", ("ids", "phids"))
def test_get_revisions_search_in_pages(get_revs, m_call, key):
    """More values than fit in a result page are queried in pages and merged."""
    m_call.side_effect = echo_search
    ids = list(range(1, CONDUIT_SEARCH_PAGE_SIZE + 2))
    values = ids if key == "ids" else ["PHID-%s" % i for i in ids]

    revs = get_revs(**{key: values})

    assert [r.id for r in revs] == ids
    assert m_call.call_args_list == [
        mock.call(
            "differential.revision.search",
            {"constraints": {key: page}, "attachments": {"reviewers": True}},
        )
        for page in paged_values(sorted(values))
    ]


@pytest.fixture
def get_revs_for_author(conduit):
    conduit.set_repo(repository.Repository("", "", "dummy", conduit=conduit))
    return conduit.get_revisions_for_author


def test_get_revisions_for_author(get_revs_for_author, m_call):
    """Search `differential.revision.search` by author PHID."""
    m_call.return_value = basic_phab_result

    assert len(get_revs_for_author("PHID-USER-1")) == 1
    m_call.assert_called_with(
        "differential.revision.search",
        {
            "constraints": {"authorPHIDs": ["PHID-USER-1"]},
            "attachments": {"reviewers": True},
            "order": "updated",
        },
    )


@pytest.mark.parametrize("statuses", ([], ["accepted"], ["published", "needs-review"]))
def test_get_revisions_for_author_with_status(get_revs_for_author, m_call, statuses):
    """Search `differential.revision.search` by author PHID and status."""
    m_call.return_value = basic_phab_result

    assert len(get_revs_for_author("PHID-USER-1", statuses=statuses)) == 1
    m_call.assert_called_with(
        "differential.revision.search",
        {
            "constraints": {"authorPHIDs": ["PHID-USER-1"], "statuses": statuses},
            "attachments": {"reviewers": True},
            "order": "updated",
        },
    )


@pytest.fixture
def get_diffs(conduit):
    conduit.set_repo(repository.Repository("", "", "dummy", conduit=conduit))
    return conduit.get_diffs


def test_get_diffs_both_ids_and_phids_fails(get_diffs, m_call):
    with pytest.raises(ValueError):
        get_diffs(ids=[1], phids=["PHID-1"])


def test_get_diffs_none_ids_fails(get_diffs, m_call):
    with pytest.raises(ValueError):
        get_diffs(ids=None)


def test_get_diffs_none_phids_fails(get_diffs, m_call):
    with pytest.raises(ValueError):
        get_diffs(phids=None)


def test_get_diffs_by_phid(get_diffs, m_call):
    m_call.return_value = basic_phab_result

    assert len(get_diffs(phids=["PHID-1"])) == 1, (
        "Should be a length of 1 when given 1 PHID"
    )
    m_call.assert_called_with(
        "differential.diff.search",
        {"constraints": {"phids": ["PHID-1"]}, "attachments": {"commits": True}},
    )


def test_get_diffs_by_id(get_diffs, m_call):
    m_call.return_value = basic_phab_result

    assert len(get_diffs(ids=[1])) == 1, "Should be a length of 1 when given 1 ID"
    m_call.assert_called_with(
        "differential.diff.search",
        {"constraints": {"ids": [1]}, "attachments": {"commits": True}},
    )


def test_get_diffs_search_by_phid_with_dups(get_diffs, m_call):
    """Search `differential.diff.search` by PHID with duplicates."""
    m_call.return_value = basic_phab_result

    assert len(get_diffs(phids=["PHID-1", "PHID-1"])) == 1, (
        "Should not include redundant/duplicate diffs via PHID"
    )
    m_call.assert_called_with(
        "differential.diff.search",
        {"constraints": {"phids": ["PHID-1"]}, "attachments": {"commits": True}},
    )


def test_get_diffs_search_by_diffid_with_dups(get_diffs, m_call):
    """Search `differential.diff.search` by diff ID with duplicates."""
    m_call.return_value = basic_phab_result

    assert len(get_diffs(ids=[1, 1])) == 1, (
        "Should not include redundant/duplicate diffs via ID"
    )
    m_call.assert_called_with(
        "differential.diff.search",
        {"constraints": {"ids": [1]}, "attachments": {"commits": True}},
    )


def test_get_diffs_search_by_diffids_missing(get_diffs, m_call):
    """Phabricator does not return info on all diff IDs."""
    m_call.return_value = multiple_phab_result

    diff_dict = get_diffs(ids=[2, 4, 1, 3])
    assert diff_dict.get("PHID-1") == RemoteDiff(id=1, phid="PHID-1"), (
        "Should return Diff 1"
    )
    assert diff_dict.get("PHID-2") == RemoteDiff(id=2, phid="PHID-2"), (
        "Should return Diff 2"
    )
    assert diff_dict.get("PHID-3") == RemoteDiff(id=3, phid="PHID-3"), (
        "Should return Diff 3"
    )
    assert not diff_dict.get("PHID-4"), "Should not return dict of non-existent diff"


def test_get_diffs_cached(get_diffs, m_call):
    """Second call for the same diffs hits the cache and makes no API call."""
    m_call.return_value = basic_phab_result

    assert get_diffs(phids=["PHID-1"]) == {"PHID-1": RemoteDiff(id=1, phid="PHID-1")}, (
        "First call populates the cache."
    )
    assert m_call.call_count == 1

    assert get_diffs(phids=["PHID-1"]) == {"PHID-1": RemoteDiff(id=1, phid="PHID-1")}, (
        "Second call with the same PHID must be a cache hit (no extra API call)."
    )
    assert m_call.call_count == 1

    assert get_diffs(ids=[1]) == {"PHID-1": RemoteDiff(id=1, phid="PHID-1")}, (
        "Lookup by ID also uses the cache after the initial phid-based fetch."
    )
    assert m_call.call_count == 1


def test_get_diffs_partial_cache(get_diffs, m_call):
    """Only uncached diffs are fetched; cached ones are served from memory."""
    m_call.return_value = {
        "data": [
            {"id": 1, "phid": "PHID-1"},
            {"id": 2, "phid": "PHID-2"},
        ]
    }

    # Prime the cache with PHID-1 + PHID-2.
    get_diffs(phids=["PHID-1", "PHID-2"])
    assert m_call.call_count == 1

    # Now request one cached + one uncached. Only PHID-3 should be queried.
    m_call.return_value = {"data": [{"id": 3, "phid": "PHID-3"}]}
    result = get_diffs(phids=["PHID-1", "PHID-3"])
    assert result == {
        "PHID-1": RemoteDiff(id=1, phid="PHID-1"),
        "PHID-3": RemoteDiff(id=3, phid="PHID-3"),
    }
    assert m_call.call_count == 2
    _, api_args = m_call.call_args.args
    assert api_args["constraints"] == {"phids": ["PHID-3"]}, (
        "The second call must have asked only for the uncached PHID."
    )


def test_preload_for_validation(m_call, conduit):
    """Revisions, their diffs, users and groups are fetched and cached."""
    conduit.set_repo(repository.Repository("", "", "dummy", conduit=conduit))

    def fake_call(method, args):
        if method == "differential.revision.search":
            assert args["constraints"] == {"ids": [1, 2]}
            return {
                "data": [
                    search_rev(rev=1, phid="PHID-DREV-1", diff="PHID-DIFF-1"),
                    search_rev(rev=2, phid="PHID-DREV-2", diff="PHID-DIFF-2"),
                ]
            }
        if method == "differential.diff.search":
            assert sorted(args["constraints"]["phids"]) == [
                "PHID-DIFF-1",
                "PHID-DIFF-2",
            ]
            return {
                "data": [
                    search_diff(diff=1, phid="PHID-DIFF-1"),
                    search_diff(diff=2, phid="PHID-DIFF-2"),
                ]
            }
        if method == "user.query":
            assert args == {"usernames": ["alice", "bob"]}
            return [
                {"userName": "alice", "phid": "PHID-USER-alice"},
                {"userName": "bob", "phid": "PHID-USER-bob"},
            ]
        if method == "project.search":
            assert args["constraints"] == {"slugs": ["#team"]}
            return {
                "data": [{"fields": {"slug": "#team"}, "phid": "PHID-PROJ-team"}],
                "maps": {"slugMap": {}},
            }
        raise AssertionError(f"unexpected call {method}")

    m_call.side_effect = fake_call

    commits = [Commit(rev_id=1), Commit(rev_id=None), Commit(rev_id=2)]
    revisions, diffs = conduit.preload_for_validation(
        commits, {"bob", "alice"}, {"#team"}
    )

    assert sorted(revisions) == [1, 2]
    assert revisions[1].phid == "PHID-DREV-1"
    assert revisions[2].phid == "PHID-DREV-2"
    assert sorted(diffs) == ["PHID-DIFF-1", "PHID-DIFF-2"]
    assert sorted(call.args[0] for call in m_call.call_args_list) == [
        "differential.diff.search",
        "differential.revision.search",
        "project.search",
        "user.query",
    ], "Each kind of data is fetched with exactly one API call."

    # The reviewer lookups only exist to warm the cache.
    m_call.reset_mock()
    conduit.get_users(["alice", "bob"])
    conduit.get_groups(["#team"])
    m_call.assert_not_called()


def test_preload_for_validation_nothing_to_load(m_call, conduit):
    """No API calls are made when there is nothing to look up."""
    conduit.set_repo(repository.Repository("", "", "dummy", conduit=conduit))

    revisions, diffs = conduit.preload_for_validation(
        [Commit(rev_id=None)], set(), set()
    )

    assert revisions == {}
    assert diffs == {}
    m_call.assert_not_called()


def test_preload_for_validation_propagates_reviewer_errors(m_call, conduit):
    """A failing user lookup is raised, not swallowed by the revision result."""
    conduit.set_repo(repository.Repository("", "", "dummy", conduit=conduit))

    def fake_call(method, args):
        if method == "user.query":
            raise ConduitAPIError("boom")
        return {"data": []}

    m_call.side_effect = fake_call

    with pytest.raises(ConduitAPIError, match="boom"):
        conduit.preload_for_validation([Commit(rev_id=1)], {"alice"}, set())


@mock.patch("mozphab.conduit.ConduitAPI.whoami")
def test_get_pending_reviews(m_whoami, m_call, conduit):
    conduit.set_repo(repository.Repository("", "", "dummy", conduit=conduit))
    m_whoami.return_value = {"phid": "PHID-USER-me"}

    def reviewer(phid, status):
        return {"reviewerPHID": phid, "status": status}

    def rev(rev_id, reviewers, author="PHID-USER-other"):
        revision = search_rev(rev=rev_id, author=author)
        revision["attachments"]["reviewers"]["reviewers"] = reviewers
        return revision

    def fake_call(method, args):
        if method == "project.search":
            assert args == {"constraints": {"members": ["PHID-USER-me"]}}
            return {"data": [{"phid": "PHID-PROJ-mine"}]}
        assert method == "differential.revision.search"
        return revision_search

    m_call.side_effect = fake_call

    # Excluding groups avoids the project lookup and queries only the user.
    revision_search = {
        "data": [
            rev(1, [reviewer("PHID-USER-me", "added")]),
            rev(2, [reviewer("PHID-PROJ-mine", "added")]),
        ]
    }
    assert conduit.get_pending_reviews(include_groups=False) == (1, False)
    assert m_call.call_args.args == (
        "differential.revision.search",
        {
            "constraints": {
                "reviewerPHIDs": ["PHID-USER-me"],
                "statuses": ["needs-review"],
            },
            "attachments": {"reviewers": True},
            "limit": 100,
        },
    )
    assert all(call.args[0] != "project.search" for call in m_call.call_args_list)

    m_call.reset_mock()
    revision_search = {"data": []}

    # The groups the user belongs to are searched alongside the user.
    assert conduit.get_pending_reviews() == (0, False)
    assert m_call.call_args.args == (
        "differential.revision.search",
        {
            "constraints": {
                "reviewerPHIDs": ["PHID-USER-me", "PHID-PROJ-mine"],
                "statuses": ["needs-review"],
            },
            "attachments": {"reviewers": True},
            "limit": 100,
        },
    )

    revision_search = {
        "data": [
            # Waiting on us.
            rev(1, [reviewer("PHID-USER-me", "added")]),
            rev(2, [reviewer("PHID-USER-me", "blocking")]),
            # We accepted an earlier diff, so the new one needs another look.
            rev(3, [reviewer("PHID-USER-me", "accepted-older")]),
            # Requested from a group we're a member of.
            rev(4, [reviewer("PHID-PROJ-mine", "added")]),
            # Waiting on someone else; we've had our say.
            rev(
                5,
                [
                    reviewer("PHID-USER-me", "accepted"),
                    reviewer("PHID-USER-other", "added"),
                ],
            ),
            rev(6, [reviewer("PHID-USER-me", "resigned")]),
            rev(7, [reviewer("PHID-PROJ-mine", "accepted")]),
            # Requested from a group we don't belong to.
            rev(8, [reviewer("PHID-PROJ-other", "added")]),
            # Our own revision, in the queue of a group we belong to.
            rev(9, [reviewer("PHID-PROJ-mine", "added")], author="PHID-USER-me"),
        ]
    }
    assert conduit.get_pending_reviews() == (4, False)

    # A capped result set is flagged as such.
    revision_search = {
        "data": [rev(1, [reviewer("PHID-USER-me", "added")])],
        "cursor": {"after": "1"},
    }
    assert conduit.get_pending_reviews(limit=1) == (1, True)

    # The user's groups are only looked up once.
    assert [call.args[0] for call in m_call.call_args_list].count("project.search") == 1


@mock.patch("builtins.open")
@mock.patch("mozphab.conduit.json")
@mock.patch("mozphab.conduit.get_arcrc_path")
@mock.patch("os.chmod")
def test_save_api_token(m_chmod, m_get_arcrc_path, m_json, m_open, git, conduit):
    save_api_token = conduit.save_api_token

    @contextmanager
    def with_open():
        yield None

    m_get_arcrc_path.return_value = ".arcrc"
    git.api_url = "http://test/api/"
    conduit.set_repo(git)
    m_open.side_effect = PermissionError
    with pytest.raises(PermissionError):
        save_api_token("abc")

    m_chmod.reset_mock()
    m_open.side_effect = (FileNotFoundError, with_open())
    save_api_token("abc")
    m_chmod.assert_called_once_with(".arcrc", 0o600)

    m_json.dump.assert_called_once_with(
        {"hosts": {git.api_url: {"token": "abc"}}}, mock.ANY, sort_keys=True, indent=2
    )

    m_chmod.reset_mock()
    m_json.reset_mock()
    m_open.side_effect = None
    m_json.load.return_value = {"existing_key": "existing_value"}
    save_api_token("abc")
    m_json.dump.assert_called_once_with(
        {"hosts": {git.api_url: {"token": "abc"}}, "existing_key": "existing_value"},
        mock.ANY,
        sort_keys=True,
        indent=2,
    )
    m_chmod.assert_not_called()

    m_json.reset_mock()
    m_json.load.return_value = {
        "hosts": {git.api_url: {"token": "token1"}, "address2": {"token": "token2"}},
        "existing_key": "existing_value",
    }
    save_api_token("abc")
    m_json.dump.assert_called_once_with(
        {
            "hosts": {git.api_url: {"token": "abc"}, "address2": {"token": "token2"}},
            "existing_key": "existing_value",
        },
        mock.ANY,
        sort_keys=True,
        indent=2,
    )


def test_parse_git_diff():
    parse = Diff.parse_git_diff
    assert parse("@@ -40,9 +50,3 @@ packaging==19.1 \\") == (40, 50, 9, 3)


def test_parse_git_diff_invalid_header():
    with pytest.raises(exceptions.Error) as err:
        Diff.parse_git_diff("not a hunk header")

    assert "Failed to parse hunk header" in str(err.value), (
        "An unparseable header should raise `Error`."
    )


@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_diff_property(m_call, git, hg, conduit):
    git.get_public_node = lambda x: x
    git.cached_phab_vcs = "git"
    conduit.set_repo(git)
    commit = Commit(
        name="abc-name",
        author_name="Author Name",
        author_email="auth@or.email",
        author_date_epoch=1234567,
        title_preview="Title Preview",
        node="abc",
        parent="def",
        wip=False,
    )
    conduit.set_diff_property("1", commit, "message", "public-def")
    m_call.assert_called_once_with(
        "differential.setdiffproperty",
        {
            "diff_id": "1",
            "name": "local:commits",
            "data": json.dumps(
                {
                    "abc": {
                        "author": "Author Name",
                        "authorEmail": "auth@or.email",
                        "time": 1234567,
                        "summary": "Title Preview",
                        "message": "message",
                        "commit": "abc",
                        "parents": ["def"],
                        "firstPublicParent": "public-def",
                    }
                }
            ),
        },
    )

    m_call.reset_mock()
    git.cached_phab_vcs = "hg"
    git.cinnabar_installed = True
    conduit.set_diff_property("1", commit, "message", "public-def")
    m_call.assert_called_once_with(
        "differential.setdiffproperty",
        {
            "diff_id": "1",
            "name": "local:commits",
            "data": json.dumps(
                {
                    "abc": {
                        "author": "Author Name",
                        "authorEmail": "auth@or.email",
                        "time": 1234567,
                        "summary": "Title Preview",
                        "message": "message",
                        "commit": "abc",
                        "parents": ["def"],
                        "firstPublicParent": "public-def",
                        "rev": "abc",
                    }
                }
            ),
        },
    )

    m_call.reset_mock()
    hg.cached_phab_vcs = "hg"
    conduit.set_repo(hg)
    conduit.set_diff_property("1", commit, "message", "public-def")
    m_call.assert_called_once_with(
        "differential.setdiffproperty",
        {
            "diff_id": "1",
            "name": "local:commits",
            "data": json.dumps(
                {
                    "abc": {
                        "author": "Author Name",
                        "authorEmail": "auth@or.email",
                        "time": 1234567,
                        "summary": "Title Preview",
                        "message": "message",
                        "commit": "abc",
                        "parents": ["def"],
                        "firstPublicParent": "public-def",
                        "rev": "abc",
                    }
                }
            ),
        },
    )

    m_call.reset_mock()
    conduit.set_diff_property("1", commit, "message", None)
    m_call.assert_called_once_with(
        "differential.setdiffproperty",
        {
            "diff_id": "1",
            "name": "local:commits",
            "data": json.dumps(
                {
                    "abc": {
                        "author": "Author Name",
                        "authorEmail": "auth@or.email",
                        "time": 1234567,
                        "summary": "Title Preview",
                        "message": "message",
                        "commit": "abc",
                        "parents": ["def"],
                        "rev": "abc",
                    }
                }
            ),
        },
    )


@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_get_projects(m_call, conduit):
    expected_projects = [
        {
            "id": 1,
            "type": "PROJ",
            "phid": "PHID-PROJ-1",
            "attachments": {},
            "fields": {"name": "A", "slug": "a"},
        },
        {
            "id": 2,
            "type": "PROJ",
            "phid": "PHID-PROJ-2",
            "attachments": {},
            "fields": {"name": "B", "slug": "b"},
        },
    ]
    m_call.side_effect = (
        {
            "data": expected_projects,
            "maps": {},
            "query": {"queryKey": None},
            "cursor": {"limit": 100, "after": None, "before": None, "order": None},
        },
    )
    projects = conduit.get_projects(["a", "b"])
    m_call.assert_called_once_with(
        "project.search", {"constraints": {"slugs": ["a", "b"]}}
    )
    assert projects == expected_projects


@mock.patch("mozphab.conduit.ConduitAPI.get_projects")
def test_get_project_phid(m_get_projects, conduit):
    m_get_projects.side_effect = (
        [
            {
                "id": 99,
                "type": "PROJ",
                "phid": "PHID-PROJ-1",
                "fields": {
                    "name": "Release managers",
                    "slug": "release-managers",
                    "subtype": "default",
                    "milestone": None,
                    "depth": 0,
                    "parent": None,
                    "icon": {"key": "tag", "name": "Tag", "icon": "fa-tags"},
                    "color": {"key": "blue", "name": "Blue"},
                    "spacePHID": None,
                    "dateCreated": 1552593979,
                    "dateModified": 1558110482,
                    "policy": {"view": "public", "edit": "admin", "join": "no-one"},
                    "description": "description",
                },
                "attachments": {},
            }
        ],
    )
    phid = conduit.get_project_phid("release-managers")
    m_get_projects.assert_called_once_with(["release-managers"])
    assert phid == "PHID-PROJ-1"


@mock.patch("mozphab.conduit.ConduitAPI.submit_diff")
@mock.patch("mozphab.conduit.ConduitAPI.upload_files_from_diff")
def test_create_diff(m_upload, m_submit_diff, git, conduit):
    conduit.set_repo(git)
    diff = Diff()
    commit = Commit(name="abc-name")
    m_submit_diff.return_value = {"phid": "PHID-DIFF-1", "diffid": "1"}

    assert conduit.create_diff(diff, commit, uplift_repository=BETA) is diff
    m_upload.assert_called_once_with(diff)
    m_submit_diff.assert_called_once_with(diff, commit, uplift_repository=BETA)
    assert diff.phid == "PHID-DIFF-1"
    assert diff.id == "1"


@mock.patch("mozphab.conduit.ConduitAPI.create_diff")
def test_create_diffs(m_create_diff, git, conduit):
    """Every diff in the batch is created, whichever order they finish in."""
    conduit.set_repo(git)
    commit_diffs = [(Commit(name=f"commit-{i}"), Diff()) for i in range(8)]

    conduit.create_diffs(commit_diffs)

    assert sorted(call.args[1].name for call in m_create_diff.call_args_list) == sorted(
        commit.name for commit, _ in commit_diffs
    )


@mock.patch("mozphab.conduit.ConduitAPI.create_diff")
def test_create_diffs_names_failing_commit(m_create_diff, git, conduit):
    """A worker failure is reported against the commit that caused it."""
    conduit.set_repo(git)
    commit_diffs = [(Commit(name=f"commit-{i}"), Diff()) for i in range(3)]

    def create_diff(diff, commit, uplift_repository=None):
        if commit.name == "commit-1":
            raise ConduitAPIError("no soup for you")
        return diff

    m_create_diff.side_effect = create_diff

    with pytest.raises(exceptions.Error) as e:
        conduit.create_diffs(commit_diffs)

    assert str(e.value) == "commit-1: Phabricator Error: no soup for you"


@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_create_raw_diff(m_call, conduit):
    """`create_raw_diff` sends the raw text and returns the new diff's ID and PHID."""
    m_call.return_value = {
        "id": 12,
        "phid": "PHID-DIFF-12",
        "uri": "http://example.test/differential/diff/12/",
    }

    raw_diff = conduit.create_raw_diff("<<<<<<< HEAD", "PHID-REPO-1")

    m_call.assert_called_once_with(
        "differential.createrawdiff",
        {"diff": "<<<<<<< HEAD", "repositoryPHID": "PHID-REPO-1"},
    )
    assert raw_diff == CreateRawDiffResult(id=12, phid="PHID-DIFF-12"), (
        "`create_raw_diff` should return the ID and PHID of the created diff."
    )


@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_submit_diff(m_call, git, conduit):
    conduit.set_repo(git)
    diff = Diff()
    commit = Commit(
        name="abc-name",
        author_name="Author Name",
        author_email="auth@example.com",
        author_date_epoch=1234567,
        title_preview="Title Preview",
        body="Additional summary.",
        bug_id="777",
        rev_id=456,
        node="abc",
        parent="def",
    )
    m_call.side_effect = [
        # differential.revision.search
        {"data": [search_rev(rev=456, repo="PHID-BETA")]},
        # differential.creatediff
        {},
    ]
    conduit.submit_diff(diff, commit)
    m_call.assert_any_call(
        "differential.creatediff",
        {
            "changes": mock.ANY,
            "sourceMachine": mock.ANY,
            "sourceControlSystem": "git",
            "sourceControlPath": "/",
            "sourceControlBaseRevision": "def",
            "creationMethod": "moz-phab-git",
            "lintStatus": "none",
            "unitStatus": "none",
            "repositoryPHID": "PHID-BETA",
            "sourcePath": mock.ANY,
            "branch": "HEAD",
        },
    )


@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_submit_diff_uplift(m_call, git, conduit):
    """Test that uplift command adds 'uplift' to creationMethod."""
    conduit.set_repo(git)
    diff = Diff()
    commit = Commit(
        name="abc-name",
        author_name="Author Name",
        author_email="auth@example.com",
        author_date_epoch=1234567,
        title_preview="Title Preview",
        body="Additional summary.",
        bug_id="777",
        rev_id=456,
        node="abc",
        parent="def",
    )
    m_call.side_effect = [
        # differential.revision.search
        {"data": [search_rev(rev=456, repo="PHID-BETA")]},
        # differential.creatediff
        {},
    ]
    conduit.submit_diff(diff, commit, uplift_repository=BETA)
    m_call.assert_any_call(
        "differential.creatediff",
        {
            "changes": mock.ANY,
            "sourceMachine": mock.ANY,
            "sourceControlSystem": "git",
            "sourceControlPath": "/",
            "sourceControlBaseRevision": "def",
            "creationMethod": "moz-phab-git-uplift",
            "lintStatus": "none",
            "unitStatus": "none",
            "repositoryPHID": "PHID-BETA",
            "sourcePath": mock.ANY,
            "branch": "HEAD",
        },
    )


@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_submit_diff_lando(m_call, git, monkeypatch, conduit):
    """Test that `MOZPHAB_PHABRICATOR_API_TOKEN` adds `lando` to `creationMethod`."""
    monkeypatch.setenv("MOZPHAB_PHABRICATOR_API_TOKEN", "some-token")
    conduit.set_repo(git)
    diff = Diff()
    commit = Commit(
        name="abc-name",
        author_name="Author Name",
        author_email="auth@example.com",
        author_date_epoch=1234567,
        title_preview="Title Preview",
        body="Additional summary.",
        bug_id="777",
        rev_id=456,
        node="abc",
        parent="def",
    )
    m_call.side_effect = [
        # differential.revision.search
        {"data": [search_rev(rev=456, repo="PHID-BETA")]},
        # differential.creatediff
        {},
    ]
    conduit.submit_diff(diff, commit)
    m_call.assert_any_call(
        "differential.creatediff",
        {
            "changes": mock.ANY,
            "sourceMachine": mock.ANY,
            "sourceControlSystem": "git",
            "sourceControlPath": "/",
            "sourceControlBaseRevision": "def",
            "creationMethod": "moz-phab-git-lando",
            "lintStatus": "none",
            "unitStatus": "none",
            "repositoryPHID": "PHID-BETA",
            "sourcePath": mock.ANY,
            "branch": "HEAD",
        },
    )


@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_submit_diff_uplift_and_lando(m_call, git, monkeypatch, conduit):
    """Test that the uplift command and `lando` env var are in `creationMethod`."""
    monkeypatch.setenv("MOZPHAB_PHABRICATOR_API_TOKEN", "some-token")
    conduit.set_repo(git)
    diff = Diff()
    commit = Commit(
        name="abc-name",
        author_name="Author Name",
        author_email="auth@example.com",
        author_date_epoch=1234567,
        title_preview="Title Preview",
        body="Additional summary.",
        bug_id="777",
        rev_id=456,
        node="abc",
        parent="def",
    )
    m_call.side_effect = [
        # differential.revision.search
        {"data": [search_rev(rev=456, repo="PHID-BETA")]},
        # differential.creatediff
        {},
    ]
    conduit.submit_diff(diff, commit, uplift_repository=BETA)
    m_call.assert_any_call(
        "differential.creatediff",
        {
            "changes": mock.ANY,
            "sourceMachine": mock.ANY,
            "sourceControlSystem": "git",
            "sourceControlPath": "/",
            "sourceControlBaseRevision": "def",
            "creationMethod": "moz-phab-git-uplift-lando",
            "lintStatus": "none",
            "unitStatus": "none",
            "repositoryPHID": "PHID-BETA",
            "sourcePath": mock.ANY,
            "branch": "HEAD",
        },
    )


@mock.patch("mozphab.git.Git.get_public_node")
@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_submit_diff_cinnabar_uplift_lando(
    m_call, m_get_public_node, git, monkeypatch, conduit
):
    """Test that cinnabar, uplift and lando appear in `creationMethod` in order."""
    git.cinnabar_installed = True
    # Make cinnabar required by setting phab_vcs different from local vcs
    git.cached_phab_vcs = "hg"  # git.vcs is "git", so is_cinnabar_required will be True
    monkeypatch.setenv("MOZPHAB_PHABRICATOR_API_TOKEN", "some-token")
    # Mock get_public_node to just return the node as-is
    m_get_public_node.side_effect = lambda x: x
    conduit.set_repo(git)
    diff = Diff()
    commit = Commit(
        name="abc-name",
        author_name="Author Name",
        author_email="auth@example.com",
        author_date_epoch=1234567,
        title_preview="Title Preview",
        body="Additional summary.",
        bug_id="777",
        rev_id=456,
        node="abc",
        parent="def",
    )
    m_call.side_effect = [
        # differential.revision.search
        {"data": [search_rev(rev=456, repo="PHID-BETA")]},
        # differential.creatediff
        {},
    ]
    conduit.submit_diff(diff, commit, uplift_repository=BETA)
    m_call.assert_any_call(
        "differential.creatediff",
        {
            "changes": mock.ANY,
            "sourceMachine": mock.ANY,
            # When `phab_vcs` is "hg", `sourceControlSystem` is "hg".
            "sourceControlSystem": "hg",
            "sourceControlPath": "/",
            "sourceControlBaseRevision": "def",
            "creationMethod": "moz-phab-git-cinnabar-uplift-lando",
            "lintStatus": "none",
            "unitStatus": "none",
            "repositoryPHID": "PHID-BETA",
            "sourcePath": mock.ANY,
            "branch": "default",  # When phab_vcs is "hg", branch is "default"
        },
    )


@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_create_revision(m_call, conduit):
    commit = Commit(
        name="abc-name",
        author_name="Author Name",
        author_email="auth@example.com",
        author_date_epoch=1234567,
        title_preview="Title Preview",
        body="Additional summary.",
        bug_id="777",
        node="abc",
        parent="def",
        wip=False,
    )
    conduit.create_revision(commit, "PHID-DIFF-7")
    m_call.assert_called_once_with(
        "differential.revision.edit",
        {
            "transactions": [
                {"type": "title", "value": "Title Preview"},
                {"type": "summary", "value": "Additional summary."},
                {"type": "bugzilla.bug-id", "value": "777"},
                {"type": "update", "value": "PHID-DIFF-7"},
            ]
        },
    )


@mock.patch("mozphab.conduit.ConduitAPI.get_groups")
@mock.patch("mozphab.conduit.ConduitAPI.get_users")
@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_update_revision_adds_new_commit_reviewers(
    m_call, m_get_users, m_get_groups, conduit
):
    commit = Commit(
        title_preview="Title Preview",
        body="Additional summary.",
        rev_id=456,
        wip=False,
        reviewers={"granted": [], "request": ["bob"]},
    )
    m_call.side_effect = [
        {"data": [search_rev(rev=456, reviewers=["PHID-USER-2"])]},
        {
            "data": [
                search_diff(
                    phid="PHID-DIFF-1",
                    node="aaa",
                    message="Title Preview r?alice",
                )
            ]
        },
        {"object": {"id": 456}},
    ]
    m_get_users.side_effect = lambda reviewers: [
        {
            "phid": {
                "alice": "PHID-USER-2",
                "bob": "PHID-USER-3",
            }[reviewer.rstrip("!")],
            "userName": reviewer.rstrip("!"),
        }
        for reviewer in reviewers
    ]
    m_get_groups.side_effect = lambda groups: []

    conduit.update_revision(commit, "PHID-DIFF-7")

    m_call.assert_has_calls(
        [
            mock.call(
                "differential.revision.edit",
                {
                    "transactions": [
                        {"type": "title", "value": "Title Preview"},
                        {"type": "summary", "value": "Additional summary."},
                        {"type": "reviewers.add", "value": ["PHID-USER-3"]},
                        {"type": "update", "value": "PHID-DIFF-7"},
                    ],
                    "objectIdentifier": 456,
                },
            )
        ]
    )


@pytest.mark.parametrize(
    (
        "previous_title",
        "remote_reviewers",
        "current_reviewer",
        "expected_validation",
        "expected_additions",
    ),
    [
        ("Title r?alice", [], "alice", [], []),
        (
            "Title",
            [
                {
                    "reviewerPHID": "PHID-USER-2",
                    "status": "resigned",
                    "isBlocking": False,
                }
            ],
            "alice",
            [],
            [],
        ),
        (
            "Title r?alice",
            [{"reviewerPHID": "PHID-USER-3", "isBlocking": True}],
            "bob",
            [],
            [],
        ),
        ("Title r?alice", [], "bob", ["bob"], ["PHID-USER-3"]),
        ("Title r?alice!", [], "alice", [], []),
        (
            "Title",
            [],
            "bob!",
            ["bob!"],
            ["blocking(PHID-USER-3)"],
        ),
        ("Title", [], "unknown", ["unknown"], []),
    ],
    ids=[
        "removed",
        "resigned",
        "existing-blocking",
        "new",
        "removed-blocking-marker-changed",
        "new-blocking",
        "unresolved",
    ],
)
@mock.patch("mozphab.conduit.ConduitAPI.get_groups")
@mock.patch("mozphab.conduit.ConduitAPI.get_users")
def test_commit_reviewer_additions(
    m_get_users,
    m_get_groups,
    previous_title,
    remote_reviewers,
    current_reviewer,
    expected_validation,
    expected_additions,
    conduit,
):
    user_phids = {"alice": "PHID-USER-2", "bob": "PHID-USER-3"}
    m_get_users.side_effect = lambda reviewers: [
        {"phid": user_phids[reviewer.rstrip("!")], "userName": reviewer.rstrip("!")}
        for reviewer in reviewers
        if reviewer.rstrip("!") in user_phids
    ]
    m_get_groups.return_value = []
    commit = Commit(reviewers={"granted": [], "request": [current_reviewer]})
    revision = search_revision(rev=456, reviewers=remote_reviewers)
    diff = RemoteDiff.from_conduit(search_diff(message=previous_title))

    additions = conduit.commit_reviewer_additions(commit, revision, diff)
    assert additions.reviewer_names_to_add == {
        "granted": [],
        "request": expected_validation,
    }
    assert additions.transaction_values_to_add == expected_additions


@pytest.mark.parametrize(
    ("history_has_ready_diff", "expected_names", "expected_values"),
    [
        (False, ["alice"], ["PHID-USER-2"]),
        (True, [], []),
    ],
    ids=["first-requested-while-wip", "removal-preserved-across-wip"],
)
@mock.patch("mozphab.conduit.ConduitAPI.get_groups")
@mock.patch("mozphab.conduit.ConduitAPI.get_users")
def test_commit_reviewer_additions_from_wip(
    m_get_users,
    m_get_groups,
    m_call,
    history_has_ready_diff,
    expected_names,
    expected_values,
    conduit,
):
    m_get_users.side_effect = lambda reviewers: [
        {"phid": "PHID-USER-2", "userName": reviewer.rstrip("!")}
        for reviewer in reviewers
    ]
    m_get_groups.return_value = []
    commit = Commit(reviewers={"granted": [], "request": ["alice"]})
    revision = search_revision(rev=456, reviewers=[])
    wip_diff = search_diff(
        diff=2,
        phid="PHID-DIFF-2",
        message="WIP: Title Preview r?alice",
    )
    history = [wip_diff]
    if history_has_ready_diff:
        history.append(
            search_diff(
                diff=1,
                phid="PHID-DIFF-1",
                message="Title Preview r?alice",
            )
        )
    m_call.return_value = {"data": history, "cursor": {"after": None}}

    additions = conduit.commit_reviewer_additions(
        commit, revision, RemoteDiff.from_conduit(wip_diff)
    )
    assert additions.reviewer_names_to_add == {
        "request": expected_names,
        "granted": [],
    }
    assert additions.transaction_values_to_add == expected_values


@mock.patch("mozphab.conduit.ConduitAPI.get_groups")
@mock.patch("mozphab.conduit.ConduitAPI.get_users")
def test_commit_reviewer_additions_resolves_blocking_group(
    m_get_users, m_get_groups, conduit
):
    m_get_users.return_value = []
    m_get_groups.return_value = [
        {"phid": "PHID-PROJ-1", "name": "reviewers"},
    ]
    commit = Commit(reviewers={"granted": [], "request": ["#reviewers!"]})
    revision = search_revision(rev=456, reviewers=[])
    diff = RemoteDiff.from_conduit(search_diff(message="Title"))

    additions = conduit.commit_reviewer_additions(commit, revision, diff)

    assert additions.reviewer_names_to_add == {
        "request": ["#reviewers!"],
        "granted": [],
    }
    assert additions.transaction_values_to_add == [
        "blocking(PHID-PROJ-1)",
    ]


def test_previous_commit_reviewers_pages_wip_history(m_call, conduit):
    revision = search_revision(rev=456)
    wip_diff = search_diff(
        diff=3,
        phid="PHID-DIFF-3",
        message="WIP: Title Preview r?bob",
    )
    ready_diff = search_diff(
        diff=1,
        phid="PHID-DIFF-1",
        message="Title Preview r?alice",
    )
    m_call.side_effect = [
        {"data": [wip_diff], "cursor": {"after": "next-page"}},
        {"data": [ready_diff], "cursor": {"after": None}},
    ]

    assert conduit.previous_commit_reviewer_names(
        revision, RemoteDiff.from_conduit(wip_diff)
    ) == {"alice"}
    assert conduit.previous_commit_reviewer_names(
        revision, RemoteDiff.from_conduit(wip_diff)
    ) == {"alice"}
    m_call.assert_has_calls(
        [
            mock.call(
                "differential.diff.search",
                {
                    "constraints": {"revisionPHIDs": ["PHID-DREV-1"]},
                    "attachments": {"commits": True},
                    "order": "newest",
                    "limit": 100,
                },
            ),
            mock.call(
                "differential.diff.search",
                {
                    "constraints": {"revisionPHIDs": ["PHID-DREV-1"]},
                    "attachments": {"commits": True},
                    "order": "newest",
                    "limit": 100,
                    "after": "next-page",
                },
            ),
        ]
    )
    assert m_call.call_count == 2


def test_previous_commit_reviewers_uses_revision_title_for_incomplete_wip_diff(
    m_call,
    conduit,
):
    revision = Revision.from_conduit(
        search_rev(rev=456, title="WIP: Title Preview r?bob")
    )
    incomplete_wip_diff = search_diff(phid="PHID-DIFF-3", message="")
    ready_diff = search_diff(
        diff=1,
        phid="PHID-DIFF-1",
        message="Title Preview r?alice",
    )
    m_call.return_value = {
        "data": [incomplete_wip_diff, ready_diff],
        "cursor": {"after": None},
    }

    assert conduit.previous_commit_reviewer_names(
        revision, RemoteDiff.from_conduit(incomplete_wip_diff)
    ) == {"alice"}


def test_previous_commit_reviewers_skips_incomplete_history(m_call, conduit):
    revision = search_revision(rev=456)
    wip_diff = search_diff(
        diff=3,
        phid="PHID-DIFF-3",
        message="WIP: Title Preview r?bob",
    )
    incomplete_diff = search_diff(diff=2, phid="PHID-DIFF-2", message="")
    ready_diff = search_diff(
        diff=1,
        phid="PHID-DIFF-1",
        message="Title Preview r?alice",
    )
    m_call.return_value = {
        "data": [wip_diff, incomplete_diff, ready_diff],
        "cursor": {"after": None},
    }

    assert conduit.previous_commit_reviewer_names(
        revision, RemoteDiff.from_conduit(wip_diff)
    ) == {"alice"}


class TestEditRevision:
    @staticmethod
    def _get_revisions(status):
        return [Revision(id=1, phid="PHID-DREV-1", status=status)]

    @mock.patch("mozphab.conduit.ConduitAPI.call")
    def test_new_wip(self, m_call, conduit):
        conduit.edit_revision(wip=True)
        m_call.assert_called_once_with(
            "differential.revision.edit",
            {
                "transactions": [
                    {"type": "plan-changes", "value": True},
                ],
            },
        )

    @mock.patch("mozphab.conduit.ConduitAPI.call")
    def test_new_no_wip(self, m_call, conduit):
        conduit.edit_revision(wip=False)
        m_call.assert_called_once_with(
            "differential.revision.edit",
            {
                "transactions": [],
            },
        )

    @mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
    @mock.patch("mozphab.conduit.ConduitAPI.call")
    def test_update_wip_changes_planned(self, m_call, m_get_revisions, conduit):
        # wip + changes-planned -> plan-changes
        m_get_revisions.return_value = self._get_revisions("changes-planned")
        conduit.edit_revision(rev_id=1, wip=True)
        call_args = m_call.call_args_list
        assert len(call_args) == 2
        assert call_args[0] == mock.call(
            "differential.revision.edit",
            {
                "transactions": [],
                "objectIdentifier": 1,
            },
        )
        assert call_args[1] == mock.call(
            "differential.revision.edit",
            {
                "transactions": [
                    {"type": "plan-changes", "value": True},
                ],
                "objectIdentifier": 1,
            },
        )

    @mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
    @mock.patch("mozphab.conduit.ConduitAPI.call")
    def test_update_wip_needs_review(self, m_call, m_get_revisions, conduit):
        # wip + needs-review -> plan-changes
        m_get_revisions.return_value = self._get_revisions("needs-review")
        conduit.edit_revision(rev_id=1, wip=True)
        m_call.assert_called_once_with(
            "differential.revision.edit",
            {
                "transactions": [
                    {"type": "plan-changes", "value": True},
                ],
                "objectIdentifier": 1,
            },
        )

    @mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
    @mock.patch("mozphab.conduit.ConduitAPI.call")
    def test_update_wip_accepted(self, m_call, m_get_revisions, conduit):
        # wip + accepted -> plan-changes
        m_get_revisions.return_value = self._get_revisions("accepted")
        conduit.edit_revision(rev_id=1, wip=True)
        m_call.assert_called_once_with(
            "differential.revision.edit",
            {
                "transactions": [
                    {"type": "plan-changes", "value": True},
                ],
                "objectIdentifier": 1,
            },
        )

    @mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
    @mock.patch("mozphab.conduit.ConduitAPI.call")
    def test_update_no_wip_changes_planned(self, m_call, m_get_revisions, conduit):
        # no-wip + changes-planned -> request-review
        m_get_revisions.return_value = self._get_revisions("changes-planned")
        conduit.edit_revision(rev_id=1, wip=False)
        m_call.assert_called_once_with(
            "differential.revision.edit",
            {
                "transactions": [
                    {"type": "request-review", "value": True},
                ],
                "objectIdentifier": 1,
            },
        )

    @mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
    @mock.patch("mozphab.conduit.ConduitAPI.call")
    def test_update_no_wip_needs_review(self, m_call, m_get_revisions, conduit):
        # no-wip + needs-review -> no-op
        m_get_revisions.return_value = self._get_revisions("needs-review")
        conduit.edit_revision(rev_id=1, wip=False)
        m_call.assert_called_once_with(
            "differential.revision.edit",
            {
                "transactions": [],
                "objectIdentifier": 1,
            },
        )

    @mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
    @mock.patch("mozphab.conduit.ConduitAPI.call")
    def test_update_no_wip_accepted(self, m_call, m_get_revisions, conduit):
        # no-wip + accepted -> no-op
        m_get_revisions.return_value = self._get_revisions("accepted")
        conduit.edit_revision(rev_id=1, wip=False)
        m_call.assert_called_once_with(
            "differential.revision.edit",
            {
                "transactions": [],
                "objectIdentifier": 1,
            },
        )

    @mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
    @mock.patch("mozphab.conduit.ConduitAPI.call")
    def test_edit_revision_sets_parent(self, m_call, m_get_revisions, conduit):
        m_get_revisions.return_value = self._get_revisions("accepted")
        conduit.edit_revision(rev_id=1, wip=False, parent_rev_phid="PHID-DREV-123")
        m_call.assert_called_once_with(
            "differential.revision.edit",
            {
                "transactions": [{"type": "parents.add", "value": ["PHID-DREV-123"]}],
                "objectIdentifier": 1,
            },
        )


@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_request_ai_review(m_call, conduit):
    m_call.return_value = {}
    conduit.request_ai_review(rev_id=123)
    m_call.assert_called_once_with(
        "reviewhelper.request",
        {"revisionID": 123},
    )


def test_conduit_instances_have_their_own_cache():
    """A `ConduitAPI` doesn't see the responses another instance cached."""
    first, second = ConduitAPI(), ConduitAPI()

    first.cache.set("whoami", {"phid": "PHID-USER-1"})

    assert "whoami" in first.cache, "The instance should keep what it cached."
    assert "whoami" not in second.cache, "Other instances shouldn't share the cache."


@pytest.mark.parametrize("key", ("ids", "phids"))
def test_get_diffs_search_in_pages(get_diffs, m_call, key):
    """More values than fit in a result page are queried in pages and merged."""
    m_call.side_effect = echo_search
    ids = list(range(1, CONDUIT_SEARCH_PAGE_SIZE + 2))
    values = ids if key == "ids" else ["PHID-%s" % i for i in ids]

    diffs = get_diffs(**{key: values})

    assert sorted(d.id for d in diffs.values()) == ids
    pages = [c.args[1]["constraints"][key] for c in m_call.call_args_list]
    assert [len(p) for p in pages] == [len(p) for p in paged_values(values)], (
        "Should request one full page and one partial page"
    )
    assert sorted(v for p in pages for v in p) == sorted(values)


def test_conduit_methods_use_their_own_instance(git):
    """A `ConduitAPI` looks revisions up itself, not through the module's instance."""
    other = ConduitAPI()
    other.set_repo(git)
    revision = Revision(id=1, phid="PHID-DREV-1", status=RevisionStatus.NEEDS_REVIEW)

    with (
        mock.patch.object(other, "get_revisions", return_value=[revision]) as m_get,
        mock.patch.object(other, "call", return_value={"object": {}}),
    ):
        other.edit_revision(transactions=[], rev_id=1)

    m_get.assert_called_once_with(ids=[1])
