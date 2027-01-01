# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

from __future__ import annotations

import base64
import concurrent.futures
import datetime
import hashlib
import json
import operator
import os
import time
import urllib.parse as url_parse
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import (
    TYPE_CHECKING,
    Any,
)

import urllib3

from .commits import WIP_RE, Commit
from .diff import Diff, UploadType
from .environment import INSTALL_CERT_MSG, MOZILLA_PHABRICATOR_URL, USER_AGENT
from .exceptions import (
    CommandError,
    Error,
    NotFoundError,
)
from .helpers import (
    conduit_api_url,
    get_arcrc_path,
    parse_reviewers,
    read_json_field,
    strip_differential_revision,
)
from .logger import logger
from .models import (
    CreateRawDiffResult,
    PhabricatorRepository,
    RemoteDiff,
    ReviewerStatus,
    Revision,
    RevisionStatus,
    Transaction,
    TransactionType,
)
from .profiler import profiler
from .simplecache import SimpleCache
from .vcs import Vcs

if TYPE_CHECKING:
    # `repository` imports this module, so the import can only happen when
    # a type checker resolves the annotations below.
    from .repository import Repository

# How many diffs `ConduitAPI.create_diffs` creates concurrently. Bounded by
# `urllib3.PoolManager(maxsize=10)`, leaving headroom for the nested
# `upload_files_from_diff` pools (5 workers each).
DIFF_CREATION_MAX_WORKERS = 5

# How many raw diffs `ConduitAPI.get_raw_diffs` downloads concurrently.
RAW_DIFF_MAX_WORKERS = 4


def normalise_reviewer(reviewer: str, strip_group: bool = True) -> str:
    """This provide a canonical form of the reviewer for comparison."""
    reviewer = reviewer.rstrip("!").lower()
    if strip_group:
        reviewer = reviewer.lstrip("#")
    return reviewer


def strip_blocking_phid(transaction_value: str) -> str:
    """Return the underlying PHID from a reviewer transaction value."""
    if transaction_value.startswith("blocking(") and transaction_value.endswith(")"):
        return transaction_value[len("blocking(") : -1]
    return transaction_value


@dataclass(frozen=True)
class ReviewerAdditions:
    reviewer_names_to_add: dict[str, list[str]]
    transaction_values_to_add: list[str]


# Default socket timeout for Conduit API calls (seconds).
CONDUIT_CALL_TIMEOUT = 120

# Max retry attempts on connection-level failures for idempotent methods.
CONDUIT_MAX_RETRIES = 3

# Methods sending file contents, which aren't worth serializing once more for
# the URLs shown in profiler markers, as these URLs are truncated.
PROFILER_HIDDEN_ARGS_METHODS = {
    "differential.creatediff",
    "differential.createrawdiff",
    "file.upload",
    "file.uploadchunk",
}

# Phabricator's search endpoints return one page of at most this many results.
CONDUIT_SEARCH_PAGE_SIZE = 100

# urllib3 PoolManager sizing. moz-phab talks to a single Phabricator host so
# one pool is enough in practice; a small num_pools cap leaves headroom for
# uncommon hosts (e.g. file.querychunks redirects) without unbounded growth.
# maxsize is the per-host connection cap: the parallel fan-outs in submit
# (raw diff downloads, then AI review, max_workers=5) and patch (raw diff
# downloads, max_workers=4) never exceed 10 concurrent in-flight requests, so
# 10 keeps every worker served from the pool without idle slots.
CONDUIT_POOL_NUM_POOLS = 4
CONDUIT_POOL_MAXSIZE = 10


# Read-only lookup methods that are safe to retry on transient failures.
# Mutation methods (differential.revision.edit, differential.creatediff, etc.)
# are intentionally excluded: a retry after a successful POST can create
# duplicate revisions/diffs.
IDEMPOTENT_CONDUIT_METHODS = frozenset(
    {
        "conduit.ping",
        "user.whoami",
        "user.query",
        "project.search",
        "differential.revision.search",
        "differential.diff.search",
        "differential.getrawdiff",
        "diffusion.repository.search",
        "file.querychunks",
        "edge.search",
    }
)


# Reviewer statuses that mean the reviewer has acted on the current diff, as
# opposed to `added`, `blocking`, `commented` or the `-older` statuses left
# behind when a new diff voids an earlier review.
REVIEWED_REVIEWER_STATUSES = frozenset(
    {ReviewerStatus.ACCEPTED, ReviewerStatus.REJECTED, ReviewerStatus.RESIGNED}
)


class ConduitAPIError(Error):
    """Raised when the Phabricator Conduit API returns an error response."""

    def __init__(self, msg: str | None = None) -> None:
        super().__init__(f"Phabricator Error: {msg if msg else 'Unknown Error'}")


class ConduitAPI:
    def __init__(self) -> None:
        self._repo: Repository | None = None
        # Lazy-initialised urllib3 pool. Holding it on the instance (rather
        # than as a module global) keeps test isolation simple and avoids
        # leaking pool state between successive ConduitAPI instances.
        # urllib3's own Retry is disabled because call() does method-aware
        # retries: blindly retrying a POST that actually succeeded could
        # duplicate mutations.
        self._http_pool: urllib3.PoolManager | None = None
        # API responses already fetched by this instance, keyed by what was asked.
        self.cache = SimpleCache()

    @property
    def repo(self) -> Repository:
        """Return the repository the API calls are made against."""
        if self._repo is None:
            raise Error("Phabricator API used before the repository was set.")
        return self._repo

    @repo.setter
    def repo(self, repo: Repository | None) -> None:
        self._repo = repo

    def set_repo(self, repo: Repository | None) -> None:
        self.repo = repo

    @property
    def api_url(self) -> str:
        """Return the base URL of the API, which is Mozilla's without a repository."""
        if self._repo is not None:
            return self._repo.api_url

        return conduit_api_url(
            os.getenv("MOZPHAB_PHABRICATOR_URL") or MOZILLA_PHABRICATOR_URL
        )

    def _get_http_pool(self) -> urllib3.PoolManager:
        if self._http_pool is None:
            self._http_pool = urllib3.PoolManager(
                num_pools=CONDUIT_POOL_NUM_POOLS,
                maxsize=CONDUIT_POOL_MAXSIZE,
                retries=urllib3.Retry(total=0),
            )
        return self._http_pool

    @property
    def repo_phid(self) -> str:
        return self.repo.phid

    def load_api_token(self) -> str:
        """Return an API Token for the given repository.

        Returns:
            API Token string
        """
        try:
            return os.environ["MOZPHAB_PHABRICATOR_API_TOKEN"]
        except KeyError:
            pass

        if "api_token" in self.cache:
            return str(self.cache.get("api_token"))

        token = read_json_field([get_arcrc_path()], ["hosts", self.api_url, "token"])
        if not token:
            raise ConduitAPIError(INSTALL_CERT_MSG)
        self.cache.set("api_token", token)
        return token

    def save_api_token(self, token: str) -> None:
        filename = get_arcrc_path()
        created = False
        try:
            with (
                profiler.file_io("read", filename),
                open(filename, "r", encoding="utf-8") as f,
            ):
                rc = json.load(f)
        except FileNotFoundError:
            rc = {}
            created = True

        rc.setdefault("hosts", {})
        rc["hosts"].setdefault(self.api_url, {})
        rc["hosts"][self.api_url]["token"] = token

        with (
            profiler.file_io("write", filename),
            open(filename, "w", encoding="utf-8") as f,
        ):
            json.dump(rc, f, sort_keys=True, indent=2)

        if created:
            os.chmod(filename, 0o600)

    def call(
        self, api_method: str, api_call_args: dict, *, api_token: str | None = None
    ) -> Any:
        """Call Conduit API and return the JSON API call result.

        The result is whatever the called method returns: a dict for most
        methods, but also a list or a raw string for some.

        Args:
            api_method: The API method name to call, like 'differential.revision.edit'.
            api_call_args: JSON dict of call args to send.
            api_token: Use specific token to authentication instead of saved value.

        Returns:
            JSON API call result object

        Raises:
            ConduitAPIError if the API threw an error back at us.
        """
        req_args = self.build_request(
            method=api_method,
            args=api_call_args,
            token=api_token,
        )
        logger.debug("%s %s", req_args["url"], api_call_args)

        retryable = api_method in IDEMPOTENT_CONDUIT_METHODS
        max_attempts = CONDUIT_MAX_RETRIES if retryable else 1
        pool = self._get_http_pool()
        # The arguments are sent in the POST body, but show them as a query
        # string so that the profile tells what was requested.
        profiler_uri = req_args["url"]
        if profiler.enabled and api_method not in PROFILER_HIDDEN_ARGS_METHODS:
            profiler_uri += (
                "?params=%s" % (json.dumps(api_call_args, separators=(",", ":"))[:1000])
            )
        for attempt in range(max_attempts):
            try:
                with profiler.network_marker(
                    profiler_uri, req_args["method"]
                ) as marker_data:
                    resp = pool.request(
                        req_args["method"],
                        req_args["url"],
                        headers=req_args["headers"],
                        body=req_args["data"],
                        timeout=CONDUIT_CALL_TIMEOUT,
                    )
                    marker_data.update(
                        responseStatus=resp.status,
                        count=len(resp.data),
                        contentType=resp.headers.get("Content-Type"),
                    )
                # PoolManager.request does not raise on non-2xx (unlike
                # urlopen, which would throw HTTPError). Without this check
                # we'd feed an HTML/empty error body straight into
                # json.loads. Raising here funnels server errors through
                # the same retry path as connection failures.
                if resp.status >= 400:
                    raise urllib3.exceptions.HTTPError(
                        f"HTTP {resp.status} from {req_args['url']}"
                    )
                res = json.loads(resp.data)
                break
            except (
                urllib3.exceptions.HTTPError,
                TimeoutError,
                ConnectionError,
            ) as err:
                if attempt >= max_attempts - 1:
                    raise
                backoff = 0.5 * (attempt + 1)
                logger.debug(
                    "Conduit call %s failed (attempt %d/%d): %s; retrying in %.1fs",
                    api_method,
                    attempt + 1,
                    max_attempts,
                    err,
                    backoff,
                )
                with profiler.sleep_marker(f"Retrying {api_method}"):
                    time.sleep(backoff)
        else:
            raise ConduitAPIError(f"Conduit call {api_method} was not attempted.")

        if res["error_code"]:
            raise ConduitAPIError(res.get("error_info", "Error %s" % res["error_code"]))
        return res["result"]

    def build_request(
        self, *, method: str, args: dict, token: str | None
    ) -> dict[str, Any]:
        """Return dict with Request args for calling the specified conduit method."""
        return {
            "url": url_parse.urljoin(self.api_url, method),
            "method": "POST",
            "headers": {"User-Agent": USER_AGENT},
            "data": url_parse.urlencode(
                {
                    "params": json.dumps(
                        {
                            **args,
                            "__conduit__": {"token": token or self.load_api_token()},
                        },
                        separators=(",", ":"),
                    ),
                    "output": "json",
                    "__conduit__": True,
                }
            ).encode(),
        }

    def ping(self) -> bool:
        """Sends a ping to the Phabricator server using `conduit.ping` API.

        Returns: `True` if no error, otherwise - `False`
        """
        try:
            self.call("conduit.ping", {})
        except ConduitAPIError as err:
            logger.error(err)
            return False
        except CommandError as err:
            logger.error(err)
            return False
        return True

    def check(self) -> bool:
        """Check if raw Conduit API can be used."""
        # Check if the cache file exists
        path = os.path.join(self.repo.dot_path, ".moz-phab_conduit-configured")
        with profiler.file_io("stat", path):
            if os.path.isfile(path):
                return True

        if self.ping():
            # Create the cache file
            with profiler.file_io("write", path), open(path, "a"):
                os.utime(path, None)
            return True

        return False

    def get_projects(self, slugs: list[str]) -> list[dict]:
        """Search for tags by hashtags."""
        response = self.call("project.search", {"constraints": {"slugs": slugs}})
        return response.get("data")

    def get_project_phid(self, slug: str) -> str | None:
        projects = self.get_projects([slug])
        if not projects:
            return None

        return projects[0]["phid"]

    def ids_to_phids(self, rev_ids: list[int]) -> list[str]:
        """Convert revision ids to PHIDs.

        Parameters:
            rev_ids (list): A list of revision ids

        Returns:
            A list of PHIDs.
        """
        return [revision.phid for revision in self.get_revisions(ids=rev_ids)]

    def id_to_phid(self, rev_id: int) -> str:
        """Convert revision id to PHID."""
        phids = self.ids_to_phids([rev_id])
        if phids:
            return phids[0]

        raise NotFoundError("revision {} not found".format(rev_id))

    def phids_to_ids(self, phids: list[str]) -> list[str]:
        """Convert revision PHIDs to ids.

        Parameteres:
            phids (list): A list of PHIDs

        Returns:
            A list of ids.
        """
        return [revision.monogram for revision in self.get_revisions(phids=phids)]

    def phid_to_id(self, phid: str) -> str:
        """Convert revision PHID to id."""
        ids = self.phids_to_ids([phid])
        if ids:
            return ids[0]

        raise NotFoundError("revision {} not found".format(phid))

    def search_in_pages(
        self, method: str, key: str, values: list, attachments: dict
    ) -> list[dict]:
        """Call a `*.search` method constrained on `key` for every value in `values`.

        `values` is split into chunks of `CONDUIT_SEARCH_PAGE_SIZE` so each call
        fits in one result page.  Each value must match at most one result (e.g.
        `ids` or `phids`), otherwise a chunk's results could be truncated.

        Returns the combined `data` of all calls.
        """
        data = []
        for start in range(0, len(values), CONDUIT_SEARCH_PAGE_SIZE):
            api_call_args = {
                "constraints": {key: values[start : start + CONDUIT_SEARCH_PAGE_SIZE]},
                "attachments": attachments,
            }
            data.extend(self.call(method, api_call_args).get("data") or [])
        return data

    def get_revisions(
        self, ids: Sequence[int] | None = None, phids: list[str] | None = None
    ) -> list[Revision]:
        """Get revisions info from Phabricator.

        Args:
            ids - list of revision ids
            phids - list of revision phids

        Returns a list of revisions ordered by ids or phids
        """
        if (ids and phids) or (not ids and not phids):
            raise ValueError("Internal Error: Invalid args to get_revisions")

        rev_ids = [str(rev_id) for rev_id in ids or []]
        rev_phids = phids or []

        # Initialise depending on if we're passed revision IDs or PHIDs.
        if rev_ids:
            phids_by_id = {
                rev_id: self.cache.get("rev-id-%s" % rev_id)
                for rev_id in rev_ids
                if "rev-id-%s" % rev_id in self.cache
            }
            found_phids = list(phids_by_id.values())
            query_field = "ids"
            query_values = [
                int(rev_id) for rev_id in set(rev_ids) - set(phids_by_id.keys())
            ]

        else:
            phids_by_id = {}
            found_phids = rev_phids.copy()
            query_field = "phids"
            query_values = {
                phid for phid in rev_phids if "rev-%s" % phid not in self.cache
            }

        # Revisions metadata keyed by PHID.
        revisions = {
            phid: self.cache.get("rev-%s" % phid)
            for phid in found_phids
            if "rev-%s" % phid in self.cache
        }

        # Query Phabricator if we don't have cached values for revisions.
        if query_values:
            for data in self.search_in_pages(
                "differential.revision.search",
                query_field,
                sorted(query_values),
                {"reviewers": True},
            ):
                revision = Revision.from_conduit(data)
                phids_by_id[str(revision.id)] = revision.phid
                revisions[revision.phid] = revision
                self.cache.set("rev-id-%s" % revision.id, revision.phid)
                self.cache.set("rev-%s" % revision.phid, revision)

        # Return revisions in the same order requested.
        if rev_ids:
            # Skip revisions for which we do not have a query result.
            return [
                revisions[phids_by_id[rev_id]]
                for rev_id in rev_ids
                if rev_id in phids_by_id
            ]
        else:
            # Skip revisions for which we do not have a query result.
            return [revisions[phid] for phid in rev_phids if phid in revisions]

    def get_revisions_for_author(
        self,
        authorphid: str,
        statuses: list[str] | None = None,
        order: str = "updated",
    ) -> list[dict]:
        """Get revisions info from Phabricator.

        Args:
            authorphid - target user's phid

        Returns a list of revisions created by authorphid.
        Note: the endpoint returns at most 100 results (one page).
        """
        api_call_args = {
            "constraints": {
                "authorPHIDs": [authorphid],
            },
            "attachments": {"reviewers": True},
            "order": order,
        }
        if statuses is not None:
            api_call_args["constraints"]["statuses"] = statuses

        response = self.call("differential.revision.search", api_call_args)
        return response.get("data")

    def get_usernames_for_phids(self, phids: list[str]) -> dict[str, str]:
        """Get a PHID-to-username mapping for the given user PHIDs.

        Args:
            phids - list of user PHIDs to resolve

        Returns a dict mapping PHID to username.
        """
        if not phids:
            return {}
        response = self.call("user.search", {"constraints": {"phids": phids}})
        return {
            user["phid"]: user["fields"]["username"]
            for user in response.get("data", [])
        }

    def get_diffs(
        self, ids: list[int] | None = None, phids: list[str] | None = None
    ) -> dict[str, RemoteDiff]:
        """Get diffs from Phabricator.

        Args:
            ids - a list of diff IDs to pull
            phids - a list of diff PHIDs to pull

        Returns a dict of diffs identified by their PHID
        """
        if (ids and phids) or (not ids and not phids):
            raise ValueError("Internal Error: Invalid args to get_diffs")

        # Serve known diffs from the cache and only query Phabricator for the
        # ones we haven't seen yet. Diffs are immutable once created, so a
        # per-process cache is safe.
        cached_diffs: dict[str, RemoteDiff] = {}
        if ids:
            uncached_ids = []
            for diff_id in set(ids):
                phid = self.cache.get("diff-id-%s" % diff_id)
                if phid and (diff := self.cache.get("diff-%s" % phid)):
                    cached_diffs[phid] = diff
                else:
                    uncached_ids.append(diff_id)
            constraint_key, constraint_values = "ids", uncached_ids
        else:
            uncached_phids = []
            for phid in set(phids or []):
                if diff := self.cache.get("diff-%s" % phid):
                    cached_diffs[phid] = diff
                else:
                    uncached_phids.append(phid)
            constraint_key, constraint_values = "phids", uncached_phids

        diff_dict = dict(cached_diffs)

        for data in self.search_in_pages(
            "differential.diff.search",
            constraint_key,
            constraint_values,
            {"commits": True},
        ):
            diff = RemoteDiff.from_conduit(data)
            diff_dict[diff.phid] = diff
            self.cache.set("diff-%s" % diff.phid, diff)
            self.cache.set("diff-id-%s" % diff.id, diff.phid)

        return diff_dict

    def get_users(self, usernames: list[str]) -> list[dict]:
        """Get users using the user.query API.

        Caches the result in the process.
        Returns a list of existing Phabricator users data.
        """
        to_collect = []
        users = []
        for user in usernames:
            u = user.rstrip("!")
            key = "user-%s" % u
            if key in self.cache:
                users.append(self.cache.get(key))
            else:
                to_collect.append(u)

        if not to_collect:
            return users

        api_call_args = {"usernames": to_collect}
        # We're using the deprecated user.query API as the user.search does not
        # provide the user availability information.
        # See https://phabricator.services.mozilla.com/conduit/method/user.query/
        response = self.call("user.query", api_call_args)
        for user in response:
            users.append(user)
            key = "user-%s" % user["userName"]
            self.cache.set(key, user)
            self.cache.set(user["phid"], key)

        return users

    def get_groups(self, slugs: list[str]) -> list[dict]:
        to_collect = []
        groups = []
        for slug in slugs:
            s = slug.rstrip("!")
            key = "group-%s" % s
            if key in self.cache:
                groups.append(self.cache.get(key))
            else:
                to_collect.append(s)

        if not to_collect:
            return groups

        # See https://phabricator.services.mozilla.com/conduit/method/project.search/
        api_call_args = {"queryKey": "active", "constraints": {"slugs": to_collect}}
        response = self.call("project.search", api_call_args)
        for data in response.get("data"):
            group = {"name": data["fields"]["slug"], "phid": data["phid"]}
            groups.append(group)
            key = "group-%s" % group["name"]
            self.cache.set(key, group)

        # projects might be received by an alias.
        maps = response["maps"]["slugMap"]
        for alias in maps.keys():
            name = normalise_reviewer(alias)
            group = {"name": name, "phid": maps[alias]["projectPHID"]}
            key = "group-%s" % alias
            if key not in self.cache:
                groups.append(group)
                self.cache.set(key, group)

        return groups

    def preload_for_validation(
        self,
        commits: list[Commit],
        user_names: Iterable[str],
        group_slugs: Iterable[str],
    ) -> tuple[dict[int, Revision], dict[str, RemoteDiff]]:
        """Fetch everything `submit` needs from Phabricator in few round-trips.

        Loads the existing revisions for the commits that have a `rev_id`,
        the diffs those revisions currently point at, and the given reviewer
        users and groups. The users and groups are only fetched to warm the
        cache so the per-commit `check_for_invalid_reviewers` calls don't
        hit the network.

        The revision, user and group lookups are independent of each other,
        so they run concurrently; the diff lookup depends on the revisions and
        follows them on the same worker.

        Returns a tuple of revisions keyed by revision ID and diffs keyed by
        diff PHID.
        """

        def load_revisions_and_diffs() -> tuple[
            dict[int, Revision], dict[str, RemoteDiff]
        ]:
            ids = [commit.rev_id for commit in commits if commit.rev_id]
            revisions = {
                revision.id: revision
                for revision in (self.get_revisions(ids=ids) if ids else [])
            }
            diff_phids = [revision.diff_phid for revision in revisions.values()]
            diffs = self.get_diffs(phids=diff_phids) if diff_phids else {}
            return revisions, diffs

        user_names = sorted(user_names)
        group_slugs = sorted(group_slugs)

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
            revisions_future = executor.submit(load_revisions_and_diffs)
            users_future = (
                executor.submit(self.get_users, user_names) if user_names else None
            )
            groups_future = (
                executor.submit(self.get_groups, group_slugs) if group_slugs else None
            )

            revisions, diffs = revisions_future.result()
            # Propagate any exception from the reviewer lookups.
            if users_future:
                users_future.result()
            if groups_future:
                groups_future.result()

        return revisions, diffs

    def create_revision(
        self,
        commit: Commit,
        diff_phid: str,
        parent_rev_phid: str | None = None,
    ) -> dict:
        """Create a new revision in Phabricator."""
        transactions = [
            Transaction(TransactionType.TITLE, commit.revision_title()),
            Transaction(TransactionType.SUMMARY, commit.body),
        ]
        if commit.test_plan:
            transactions.append(
                Transaction(TransactionType.TEST_PLAN, commit.test_plan)
            )
        if commit.has_reviewers and not commit.wip:
            self.set_initial_revision_reviewers(transactions, commit)

        if commit.bug_id:
            transactions.append(Transaction(TransactionType.BUG_ID, commit.bug_id))

        return self.edit_revision(
            transactions=transactions,
            diff_phid=diff_phid,
            wip=commit.wip,
            parent_rev_phid=parent_rev_phid,
        )

    def update_revision(
        self,
        commit: Commit,
        diff_phid: str | None = None,
        comment: str | None = None,
        parent_rev_phid: str | None = None,
    ) -> dict:
        """Update an existing revision in Phabricator."""
        # Update the title and summary
        transactions = [
            Transaction(TransactionType.TITLE, commit.revision_title()),
            Transaction(
                TransactionType.SUMMARY, strip_differential_revision(commit.body)
            ),
        ]
        if commit.test_plan:
            transactions.append(
                Transaction(TransactionType.TEST_PLAN, commit.test_plan)
            )

        # Add update comment
        if comment:
            transactions.append(Transaction(TransactionType.COMMENT, comment))

        revision = None

        if commit.has_reviewers and not commit.wip and commit.rev_id:
            revision = self.get_revisions(ids=[commit.rev_id])[0]
            diff = self.get_diffs(phids=[revision.diff_phid])[revision.diff_phid]
            self.add_newly_introduced_reviewers(
                transactions,
                commit,
                revision,
                diff,
            )

        # Update bug id if different
        if commit.bug_id and commit.rev_id:
            revision = revision or self.get_revisions(ids=[commit.rev_id])[0]
            if revision.bug_id != commit.bug_id:
                transactions.append(Transaction(TransactionType.BUG_ID, commit.bug_id))

        return self.edit_revision(
            transactions=transactions,
            diff_phid=diff_phid,
            rev_id=commit.rev_id,
            wip=commit.wip,
            parent_rev_phid=parent_rev_phid,
        )

    def edit_revision(
        self,
        transactions: list[Transaction] | None = None,
        diff_phid: str | None = None,
        rev_id: int | str | None = None,
        wip: bool | None = False,
        parent_rev_phid: str | None = None,
    ) -> dict:
        """Edit (create or update) a revision."""
        trans = transactions or []
        post_trans: list[Transaction] = []

        # diff_phid is not present for changes in revision settings (like WIP)
        if diff_phid:
            trans.append(Transaction(TransactionType.UPDATE, diff_phid))

        # Add revision parents.
        if parent_rev_phid:
            trans.append(Transaction(TransactionType.PARENTS_ADD, (parent_rev_phid,)))

        existing_status = None
        if rev_id:
            try:
                revision_id = int(rev_id)
            except ValueError:
                # `rev_id` holds a PHID rather than a revision id.
                existing_revision = self.get_revisions(phids=[str(rev_id)])[0]
            else:
                existing_revision = self.get_revisions(ids=[revision_id])[0]

            existing_status = existing_revision.status

        # Set revision for changes-planned or needs-review as required.
        # Phabricator will throw an error if we attempt to set a status to the same
        # as the current status.
        if wip:
            # Phabricator will automatically set the revision to needs-review
            # after the call to differential.revision.edit. If we are a creating a new
            # revision, we can add the `plan-changes` transaction to our create call.
            # Existing revisions must make a subsequent API call to set the status to
            # `changes-planned` to match our WIP state.
            plan_changes_transaction = Transaction(TransactionType.PLAN_CHANGES, True)
            if existing_status == RevisionStatus.CHANGES_PLANNED:
                post_trans.append(plan_changes_transaction)
            else:
                trans.append(plan_changes_transaction)

        # Let the Phabricator sort out the correct status for new revisions to avoid
        # emails being sent before phabbugs has processed the revision.
        # Updates to existing reviews that have been accepted shouldn't be triggered
        # for re-review.
        elif existing_status and existing_status not in (
            RevisionStatus.NEEDS_REVIEW,
            RevisionStatus.ACCEPTED,
        ):
            trans.append(Transaction(TransactionType.REQUEST_REVIEW, True))

        # Call differential.revision.edit
        api_call_args: dict[str, Any] = {
            "transactions": [transaction.to_conduit() for transaction in trans]
        }
        if rev_id:
            api_call_args["objectIdentifier"] = rev_id
        revision = self.call("differential.revision.edit", api_call_args)
        if not revision:
            raise ConduitAPIError("Can't edit the revision.")

        # Run post-edit transactions if required.
        if post_trans:
            revision = self.call(
                "differential.revision.edit",
                {
                    "objectIdentifier": rev_id,
                    "transactions": [
                        transaction.to_conduit() for transaction in post_trans
                    ],
                },
            )

        return revision

    def apply_transactions_to_revision(
        self, rev_id: str, transactions: list[Transaction]
    ) -> None:
        """Apply transactions to the specified revision."""
        self.call(
            "differential.revision.edit",
            {
                "objectIdentifier": rev_id,
                "transactions": [
                    transaction.to_conduit() for transaction in transactions
                ],
            },
        )

    def request_ai_review(self, rev_id: int) -> dict:
        """Request an AI-generated review for a revision."""
        return self.call(
            "reviewhelper.request",
            {"revisionID": rev_id},
        )

    # AI review fan-out: 5 keeps wall time bounded for 10+ commit stacks
    # without slamming the reviewhelper endpoint -- larger pools showed
    # diminishing returns in benchmarking, and reviewhelper.request is
    # cheap enough that a handful of in-flight requests is sufficient.
    AI_REVIEW_MAX_WORKERS = 5

    def get_raw_diffs(self, diff_ids: Iterable[int]) -> dict[int, str]:
        """Download the raw diff of each diff in parallel, keyed by diff ID.

        The threading is hidden here so callers stay in command-layer code.
        """
        raw_diffs = {}
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=RAW_DIFF_MAX_WORKERS
        ) as executor:
            futures = {
                diff_id: executor.submit(
                    self.call, "differential.getrawdiff", {"diffID": diff_id}
                )
                for diff_id in diff_ids
            }
            try:
                for diff_id, future in futures.items():
                    raw_diffs[diff_id] = future.result()
            except Exception:
                executor.shutdown(wait=False, cancel_futures=True)
                raise
        return raw_diffs

    def request_ai_reviews(
        self, rev_ids: list[int]
    ) -> dict[int, ConduitAPIError | None]:
        """Request AI reviews for several revisions in parallel.

        Returns a dict mapping each rev_id to ``None`` on success, or to
        the ``ConduitAPIError`` raised by the underlying call. The
        threading is hidden here so callers stay in command-layer code.
        """
        results: dict[int, ConduitAPIError | None] = {}
        if not rev_ids:
            return results
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=self.AI_REVIEW_MAX_WORKERS
        ) as executor:
            futures = {
                executor.submit(self.request_ai_review, rev_id): rev_id
                for rev_id in rev_ids
            }
            for future in concurrent.futures.as_completed(futures):
                rev_id = futures[future]
                try:
                    future.result()
                    results[rev_id] = None
                except ConduitAPIError as exc:
                    results[rev_id] = exc
        return results

    def get_repository_by_callsign(self, call_sign: str) -> dict:
        """Get repository info for a repo on Phabricator by callsign."""
        return self.repository_search_single("callsigns", call_sign)

    def get_repository_by_shortname(self, short_name: str) -> dict:
        """Get repository info for a repo on Phabricator by shortname."""
        return self.repository_search_single("shortNames", short_name)

    def repository_search_single(self, constraint: str, value: str) -> dict:
        """Get the information about a single repository from Phabricator.

        Takes a `constraint` to be passed to `diffusion.repository.search`
        and a `value` to be passed as the value of `constraint`. `value`
        must be a single element and will be passed in a list to Conduit.
        """
        api_call_args = {"constraints": {constraint: [value]}, "limit": 1}
        data = self.call("diffusion.repository.search", api_call_args)
        if not data.get("data"):
            raise NotFoundError("Repository %s not found" % value)

        repo = data["data"][0]
        return repo

    def get_repositories_with_tag(self, tag: str) -> dict:
        """Get repository information for repos associated with the given tag."""
        api_call_args: dict[str, Any] = {
            "constraints": {
                "projects": [tag],
            }
        }

        data = self.call("diffusion.repository.search", api_call_args).get("data")
        if not data:
            raise NotFoundError(f"No repositories found with tag {tag}")

        return data

    def build_creation_method(self, is_uplift: bool = False) -> str:
        """Build the creationMethod string for differential.creatediff."""
        creation_method = ["moz-phab", self.repo.vcs.value]

        if (self.repo.vcs in (Vcs.GIT, Vcs.JJ)) and self.repo.is_cinnabar_required:
            creation_method.append("cinnabar")

        # Add uplift indicator if this is an uplift command
        if is_uplift:
            creation_method.append("uplift")

        # Indicate Lando as the creation method when the
        # API key is set programmatically from the environment.
        # In theory a user could set this variable themselves,
        # so we should come up with a better way to check this
        # in the future.
        if "MOZPHAB_PHABRICATOR_API_TOKEN" in os.environ:
            creation_method.append("lando")

        return "-".join(creation_method)

    def create_diff(
        self,
        diff: Diff,
        commit: Commit,
        uplift_repository: PhabricatorRepository | None = None,
    ) -> Diff:
        """Upload a diff's attachments and create it on Phabricator.

        `diff` is updated in place with the `phid` and `id` returned by
        `differential.creatediff`, and returned for convenience.
        """
        self.upload_files_from_diff(diff)
        result = self.submit_diff(diff, commit, uplift_repository=uplift_repository)
        diff.phid = result["phid"]
        diff.id = result["diffid"]
        return diff

    def create_diffs(
        self,
        commit_diffs: list[tuple[Commit, Diff]],
        uplift_repository: PhabricatorRepository | None = None,
    ) -> None:
        """Create several diffs on Phabricator, overlapping the round-trips.

        Each `Diff` is updated in place, exactly as `create_diff` does for a
        single one. Nothing is returned.

        `differential.creatediff` has no inter-commit dependency -- every call
        carries its own commit's payload and gets back only that diff's
        PHID/ID -- so running a stack's calls concurrently just overlaps their
        latency. The revision create/update phase that consumes these diffs
        still has to run serially, because it chains revisions via
        `parent_rev_phid` and amends commits in place.

        A worker raising aborts the whole batch: pending calls are cancelled
        and in-flight ones are joined before the error propagates, so Ctrl-C
        doesn't leave a stack's worth of `creatediff` calls still firing.
        Diffs created by workers that already succeeded stay on the server
        with no revision attached; Phabricator garbage-collects those.
        """
        workers = min(DIFF_CREATION_MAX_WORKERS, len(commit_diffs))
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
        try:
            futures = {
                executor.submit(
                    self.create_diff, diff, commit, uplift_repository=uplift_repository
                ): commit
                for commit, diff in commit_diffs
            }
            for future in concurrent.futures.as_completed(futures):
                commit = futures[future]
                try:
                    future.result()
                except Error as e:
                    # The failure happens before the main submit loop has
                    # named any commit on screen, so say which one it was.
                    raise Error(f"{commit.name}: {e}") from e
        finally:
            # `cancel_futures` drops calls that haven't started; without it
            # the implicit `shutdown(wait=True)` would run every queued
            # `creatediff` to completion after the user hit Ctrl-C.
            executor.shutdown(cancel_futures=True)

    def submit_diff(
        self,
        diff: Diff,
        commit: Commit,
        uplift_repository: PhabricatorRepository | None = None,
    ) -> dict:
        """Create the diff on Phabricator, for `uplift_repository` if uplifting."""
        files_changed = sorted(
            diff.changes.values(), key=operator.attrgetter("cur_path")
        )
        changes = [
            change.to_conduit(self.repo.get_public_node(commit.node))
            for change in files_changed
        ]

        base_revision = self.repo.get_public_node(commit.parent)

        creation_method_str = self.build_creation_method(uplift_repository is not None)

        # Use the repo of the existing revision if this is an update.
        revs = self.get_revisions(ids=[commit.rev_id]) if commit.rev_id else []
        if revs:
            diff_repo_phid = revs[0].repository_phid
        elif uplift_repository:
            diff_repo_phid = uplift_repository.phid
        else:
            diff_repo_phid = self.repo_phid

        api_call_args = {
            "changes": changes,
            "sourceMachine": self.repo.phab_url,
            "sourceControlSystem": self.repo.phab_vcs,
            "sourceControlPath": "/",
            "sourceControlBaseRevision": base_revision,
            "creationMethod": creation_method_str,
            "lintStatus": "none",
            "unitStatus": "none",
            "repositoryPHID": diff_repo_phid,
            "sourcePath": self.repo.path,
            "branch": "HEAD" if self.repo.phab_vcs == Vcs.GIT else "default",
        }
        return self.call("differential.creatediff", api_call_args)

    def create_raw_diff(self, diff_text: str, repo_phid: str) -> CreateRawDiffResult:
        """Create a diff in the repository `repo_phid` from a raw unified diff.

        Unlike `create_diff`, the diff isn't built from a local commit, so it
        skips the checks `submit` runs, eg. for conflict markers.
        """
        api_call_args = {"diff": diff_text, "repositoryPHID": repo_phid}
        return CreateRawDiffResult.from_conduit(
            self.call("differential.createrawdiff", api_call_args)
        )

    def set_diff_property(
        self,
        diff_id: str,
        commit: Commit,
        message: str,
        first_public_parent: str | None,
    ) -> None:
        """Add information about our local commit to the diff."""
        data = {
            commit.node: {
                "author": commit.author_name,
                "authorEmail": commit.author_email,
                "time": commit.author_date_epoch,
                "summary": commit.revision_title(),
                "message": message,
                "commit": self.repo.get_public_node(commit.node),
                "parents": [self.repo.get_public_node(commit.parent)],
            }
        }
        if first_public_parent:
            data[commit.node]["firstPublicParent"] = first_public_parent

        if commit.tree_hash:
            data[commit.node]["tree"] = commit.tree_hash

        if self.repo.phab_vcs == Vcs.HG:
            data[commit.node]["rev"] = commit.node

        api_call_args = {
            "diff_id": diff_id,
            "name": "local:commits",
            "data": json.dumps(data),
        }
        self.call("differential.setdiffproperty", api_call_args)

    def upload_files_from_diff(self, diff: Diff) -> None:
        # Files are uploaded in parallel using a pool of threads.
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
            futures = []
            for change in diff.changes.values():
                for upload in change.uploads:
                    path = (
                        change.cur_path
                        if upload["type"] is UploadType.NEW
                        else change.old_path
                    )
                    futures.append(executor.submit(self.upload_file, upload, path))

            # Wait for all uploads to be finished.
            concurrent.futures.wait(futures)

            # Check that all went well. If not, propagate the first error here
            # by calling the future's result() method.
            for upload in futures:
                upload.result()

    def upload_file(self, upload: dict, path: str) -> None:
        data: bytes = upload["value"]
        if not data:
            return
        name = os.path.basename(path)
        allocation = self.call(
            "file.allocate",
            {
                "name": name,
                "contentLength": len(data),
                "contentHash": hashlib.sha256(data).hexdigest(),
            },
        )
        file_phid = allocation["filePHID"]
        if allocation["upload"]:
            if not file_phid:
                data_base64 = base64.standard_b64encode(data)
                file_phid = self.call(
                    "file.upload", {"data_base64": data_base64.decode(), "name": name}
                )
            else:
                chunks = self.call("file.querychunks", {"filePHID": file_phid})
                for chunk in chunks:
                    if chunk["complete"]:
                        continue
                    byte_start = int(chunk["byteStart"])
                    byte_end = int(chunk["byteEnd"])
                    data_base64 = base64.standard_b64encode(data[byte_start:byte_end])
                    self.call(
                        "file.uploadchunk",
                        {
                            "filePHID": file_phid,
                            "byteStart": byte_start,
                            "data": data_base64.decode(),
                            "dataEncoding": "base64",
                        },
                    )

        upload["phid"] = str(file_phid)

    def whoami(self, *, api_token: str | None = None) -> dict:
        if "whoami" in self.cache:
            return dict(self.cache.get("whoami"))

        who = self.call("user.whoami", {}, api_token=api_token)
        self.cache.set("whoami", who)
        return who

    def get_reviewer_phids(self) -> list[str]:
        """Return the PHIDs the current user can be asked for review as.

        That's the user themselves, plus every project (review group) they are
        a member of.
        """
        if "reviewer-phids" in self.cache:
            return self.cache.get("reviewer-phids")

        user_phid = self.whoami()["phid"]
        response = self.call(
            "project.search", {"constraints": {"members": [user_phid]}}
        )
        phids = [user_phid] + [
            project["phid"] for project in response.get("data") or []
        ]
        self.cache.set("reviewer-phids", phids)
        return phids

    def get_pending_reviews(
        self, limit: int = 100, *, include_groups: bool = True
    ) -> tuple[int, bool]:
        """Return how many revisions are waiting on the current user's review.

        When include groups is true, revisions requested from a review group
        the user is a member of are counted too, matching what Differential
        shows the user.

        Returns a tuple of the number of revisions found and a bool indicating
        that the count was capped by `limit`.
        """
        user_phid = self.whoami()["phid"]
        reviewer_phids = self.get_reviewer_phids() if include_groups else [user_phid]
        response = self.call(
            "differential.revision.search",
            {
                "constraints": {
                    "reviewerPHIDs": reviewer_phids,
                    "statuses": [RevisionStatus.NEEDS_REVIEW.value],
                },
                "attachments": {"reviewers": True},
                "limit": limit,
            },
        )

        count = 0
        reviewer_phid_set = set(reviewer_phids)
        for revision in response.get("data") or []:
            # The user's own revisions are waiting on their reviewers, not on
            # them; they can show up here via a group they're a member of.
            if revision["fields"]["authorPHID"] == user_phid:
                continue

            reviewers = revision["attachments"]["reviewers"]["reviewers"]
            # A revision needing review from someone else isn't pending on
            # this user if they, or a group they're in, have already had their
            # say on this diff.
            if any(
                reviewer["reviewerPHID"] in reviewer_phid_set
                and reviewer.get("status") not in REVIEWED_REVIEWER_STATUSES
                for reviewer in reviewers
            ):
                count += 1

        has_more = bool((response.get("cursor") or {}).get("after"))
        return count, has_more

    def revision_reviewer_phids(self, revision: Revision) -> set[str]:
        """Return reviewer PHIDs for a Phabricator revision."""
        return set(revision.reviewer_phids)

    def commit_reviewer_transaction_values(self, commit: Commit) -> list[str]:
        """Return reviewer transaction values for a commit's reviewers."""
        all_reviewing = commit.reviewers["request"] + commit.reviewers["granted"]

        all_reviewers = [r for r in all_reviewing if not r.startswith("#")]
        self.get_users(all_reviewers)
        reviewers = [r for r in all_reviewers if not r.endswith("!")]
        blocking_reviewers = [r.rstrip("!") for r in all_reviewers if r.endswith("!")]
        reviewer_transaction_values = [
            user["phid"] for user in self.get_users(reviewers)
        ]
        blocking_reviewer_transaction_values = [
            "blocking(%s)" % user["phid"] for user in self.get_users(blocking_reviewers)
        ]

        all_groups = [g for g in all_reviewing if g.startswith("#")]
        groups = [g for g in all_groups if not g.endswith("!")]
        blocking_groups = [g.rstrip("!") for g in all_groups if g.endswith("!")]
        self.get_groups(all_groups)
        group_transaction_values = [group["phid"] for group in self.get_groups(groups)]
        blocking_group_transaction_values = [
            "blocking(%s)" % group["phid"] for group in self.get_groups(blocking_groups)
        ]

        return (
            reviewer_transaction_values
            + blocking_reviewer_transaction_values
            + group_transaction_values
            + blocking_group_transaction_values
        )

    def reviewer_transaction_values_by_name(
        self, reviewer_names: dict[str, list[str]]
    ) -> dict[str, str]:
        """Return transaction values keyed by the reviewer names that resolved."""
        all_reviewing = reviewer_names["request"] + reviewer_names["granted"]
        all_reviewers = [r for r in all_reviewing if not r.startswith("#")]
        all_groups = [g for g in all_reviewing if g.startswith("#")]

        users_by_name = {
            normalise_reviewer(user["userName"], strip_group=False): user["phid"]
            for user in self.get_users(all_reviewers)
        }
        groups_by_name = {
            f"#{normalise_reviewer(group['name'])}": group["phid"]
            for group in self.get_groups(all_groups)
        }

        transaction_values_by_name = {}
        for reviewer in all_reviewing:
            normalised = normalise_reviewer(reviewer, strip_group=False)
            phid = (
                groups_by_name.get(normalised)
                if reviewer.startswith("#")
                else users_by_name.get(normalised)
            )
            if phid:
                transaction_values_by_name[reviewer] = (
                    f"blocking({phid})" if reviewer.endswith("!") else phid
                )
        return transaction_values_by_name

    def previous_commit_reviewer_names(
        self, revision: Revision, diff: RemoteDiff | None = None
    ) -> set[str]:
        """Return normalized reviewer names from the previous commit title."""
        if diff is None:
            diff = self.get_diffs(phids=[revision.diff_phid])[revision.diff_phid]

        title = diff.commit_title or revision.title
        cache_key = "reviewer-names-{}-{}-{}".format(
            revision.phid,
            diff.phid,
            hashlib.sha256(title.encode()).hexdigest(),
        )
        if cache_key in self.cache:
            return set(self.cache.get(cache_key))

        if title and WIP_RE.search(title):
            non_wip_diff = self.latest_non_wip_diff(revision)
            if non_wip_diff is None:
                reviewer_names = set()
                self.cache.set(cache_key, reviewer_names)
                return set(reviewer_names)
            title = non_wip_diff.commit_title

        reviewers = parse_reviewers(title)

        reviewer_names = {
            normalise_reviewer(reviewer, strip_group=False)
            for reviewers_by_type in reviewers.values()
            for reviewer in reviewers_by_type
        }
        self.cache.set(cache_key, reviewer_names)
        return set(reviewer_names)

    def latest_non_wip_diff(self, revision: Revision) -> RemoteDiff | None:
        """Return the latest diff whose commit was not submitted as WIP."""
        api_call_args = {
            "constraints": {"revisionPHIDs": [revision.phid]},
            "attachments": {"commits": True},
            "order": "newest",
            "limit": 100,
        }
        first_page = object()
        after = first_page
        while after:
            page_args: dict[str, Any] = dict(api_call_args)
            if after is not first_page:
                page_args["after"] = after

            response = self.call("differential.diff.search", page_args)
            for data in response.get("data", []):
                diff = RemoteDiff.from_conduit(data)
                title = diff.commit_title
                if not title:
                    # Diffs uploaded outside moz-phab have no local commit
                    # metadata and carry no commit-title reviewer provenance.
                    logger.debug(
                        "Diff %s has no recorded commit title; skipping",
                        diff.id,
                    )
                    continue
                if not WIP_RE.search(title):
                    return diff

            after = response.get("cursor", {}).get("after")
        return None

    def new_commit_reviewer_names(
        self, commit: Commit, revision: Revision, diff: RemoteDiff | None = None
    ) -> dict[str, list[str]]:
        """Return reviewer names absent from the previous submitted title."""
        previous_reviewer_names = self.previous_commit_reviewer_names(revision, diff)
        reviewer_names = {"request": [], "granted": []}
        for reviewer_type in ("request", "granted"):
            reviewer_names[reviewer_type] = [
                reviewer
                for reviewer in commit.reviewers[reviewer_type]
                if normalise_reviewer(reviewer, strip_group=False)
                not in previous_reviewer_names
            ]

        return reviewer_names

    def commit_reviewer_additions(
        self, commit: Commit, revision: Revision, diff: RemoteDiff | None = None
    ) -> ReviewerAdditions:
        """Return reviewer names and transaction values to add."""
        reviewer_names_to_add = {"request": [], "granted": []}
        transaction_values_to_add = []
        new_reviewer_names = self.new_commit_reviewer_names(commit, revision, diff)

        remote_reviewer_phids = self.revision_reviewer_phids(revision)
        transaction_values_by_name = self.reviewer_transaction_values_by_name(
            new_reviewer_names
        )
        for reviewer_type in ("request", "granted"):
            for reviewer_name in new_reviewer_names[reviewer_type]:
                transaction_value = transaction_values_by_name.get(reviewer_name)
                if (
                    transaction_value
                    and strip_blocking_phid(transaction_value) in remote_reviewer_phids
                ):
                    continue
                reviewer_names_to_add[reviewer_type].append(reviewer_name)
                if transaction_value:
                    transaction_values_to_add.append(transaction_value)
        return ReviewerAdditions(
            reviewer_names_to_add,
            transaction_values_to_add,
        )

    def set_initial_revision_reviewers(
        self, transactions: list[Transaction], commit: Commit
    ) -> None:
        """Append the reviewers.set transaction used when creating a revision."""
        transactions.append(
            Transaction(
                TransactionType.REVIEWERS_SET,
                tuple(self.commit_reviewer_transaction_values(commit)),
            )
        )

    def add_newly_introduced_reviewers(
        self,
        transactions: list[Transaction],
        commit: Commit,
        revision: Revision,
        diff: RemoteDiff | None = None,
    ) -> None:
        # Existing revisions only add reviewers newly introduced in the local
        # commit title, preserving remote reviewer resignations and Herald changes.
        additions = self.commit_reviewer_additions(commit, revision, diff)
        if additions.transaction_values_to_add:
            transactions.append(
                Transaction(
                    TransactionType.REVIEWERS_ADD,
                    tuple(additions.transaction_values_to_add),
                )
            )

    def check_for_invalid_reviewers(self, reviewers: dict) -> list[dict[str, Any]]:
        """Return a list of invalid reviewer names.

        Args:
            reviewers: A commit reviewers dict of granted and requested reviewers.
        """

        # Combine the lists of requested reviewers and granted reviewers.
        all_reviewers = []
        found_names = []
        for sublist in list(reviewers.values()):
            all_reviewers.extend(
                [
                    normalise_reviewer(r, strip_group=False)
                    for r in sublist
                    if not r.startswith("#")
                ]
            )

        users = []
        if all_reviewers:
            users = self.get_users(all_reviewers)
            found_names = [
                normalise_reviewer(data["userName"], strip_group=False)
                for data in users
            ]

        # Group reviewers are represented by a "#" prefix
        all_groups = []
        found_groups = []
        for sublist in list(reviewers.values()):
            all_groups.extend(
                [
                    normalise_reviewer(r, strip_group=False)
                    for r in sublist
                    if r.startswith("#")
                ]
            )

        if all_groups:
            groups = self.get_groups(all_groups)
            found_groups = [
                "#%s" % normalise_reviewer(group["name"]) for group in groups
            ]

        all_reviewers.extend(all_groups)
        found_names.extend(found_groups)
        invalid = list(set(all_reviewers) - set(found_names))

        # Find users availability:
        unavailable = [
            {
                "name": r["userName"],
                "until": datetime.datetime.fromtimestamp(
                    r["currentStatusUntil"]
                ).strftime("%Y-%m-%d %H:%M"),
            }
            for r in users
            if r.get("currentStatus") == "away"
        ]

        # Find disabled users:
        disabled = [
            {"name": r["userName"], "disabled": True}
            for r in users
            if "disabled" in r.get("roles", [])
        ]
        return disabled + unavailable + [{"name": r} for r in invalid]
