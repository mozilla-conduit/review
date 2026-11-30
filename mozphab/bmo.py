# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

import copy
import json
import time
import urllib.error as url_error
import urllib.parse as url_parse
import urllib.request as url_request

from .conduit import conduit
from .environment import USER_AGENT
from .exceptions import Error
from .logger import logger
from .models import Bug
from .profiler import profiler


class BMOAPIError(Error):
    """Raised when the Bugzilla API returns an error response."""

    def __init__(self, msg: str | None = None):
        super().__init__(f"Bugzilla Error: {msg if msg else 'Unknown Error'}")


class BMOAPI:
    def get(self, method: str, headers: dict | None = None) -> dict:
        req_args = self._build_request(method=method, headers=headers)
        logger.debug("%s %s", req_args["url"], self._sanitise_req(req_args))

        try:
            with (
                profiler.network_marker(req_args["url"]) as marker_data,
                url_request.urlopen(url_request.Request(**req_args)) as r,
            ):
                marker_data["responseStatus"] = r.status
                res = json.load(r)
        except (url_error.HTTPError, OSError) as err:
            raise BMOAPIError(str(err))
        except json.JSONDecodeError:
            raise BMOAPIError("Malformed JSON")

        if "error" in res and res["error"]:
            raise BMOAPIError(
                res.get("message", "Error #%s" % res.get("code", "Unknown error"))
            )
        return res

    @staticmethod
    def _build_request(*, method: str, headers: dict | None = None) -> dict:
        """Return dict with Request args for calling the specified BMO method."""
        bmo_url = conduit.repo.bmo_url
        if not bmo_url:
            raise BMOAPIError("No Bugzilla URL is configured for this repository.")

        headers = headers or {}
        return {
            "url": url_parse.urljoin(bmo_url, "rest/%s" % method),
            "method": "GET",
            "headers": {**headers, "User-Agent": USER_AGENT},
        }

    @staticmethod
    def _sanitise_req(req_args: dict) -> dict:
        sanitised = copy.deepcopy(req_args)
        if "X-PHABRICATOR-TOKEN" in sanitised.get("headers", {}):
            sanitised["headers"]["X-PHABRICATOR-TOKEN"] = "cli-XXXX"
        return sanitised

    def _req_with_retries(
        self, endpoint: str, headers: dict | None = None, retries: int = 3
    ) -> dict:
        for attempt in range(retries):
            try:
                result = self.get(endpoint, headers)
                break
            except BMOAPIError as e:
                logger.debug(e)

            with profiler.sleep_marker(f"Retrying Bugzilla /{endpoint}"):
                time.sleep(1.0 * attempt)
        else:
            raise BMOAPIError(f"Reached maximum retries for BMO API (/{endpoint}).")

        return result

    def whoami(self) -> dict:
        return self._req_with_retries(
            "whoami", headers={"X-PHABRICATOR-TOKEN": conduit.load_api_token()}
        )

    def bugs(self, bug_ids: list[str]) -> list[Bug]:
        """Return the bugs with the given IDs, fetched in a single request.

        Bugs that don't exist, or that the user can't see, eg. security bugs,
        are left out.
        """
        query = url_parse.urlencode(
            {"id": ",".join(bug_ids), "include_fields": ",".join(Bug.FIELDS)}
        )
        res = self.get(
            f"bug?{query}",
            headers={"X-PHABRICATOR-TOKEN": conduit.load_api_token()},
        )
        return [Bug.from_bmo(bug) for bug in res.get("bugs", [])]


bmo = BMOAPI()
