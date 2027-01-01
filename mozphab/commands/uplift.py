# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

import argparse
import json
import urllib.error as url_error
import urllib.request as url_request
import webbrowser
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mozphab.commits import Commit
from mozphab.conduit import (
    ConduitAPI,
)
from mozphab.config import Config
from mozphab.environment import (
    USER_AGENT,
)
from mozphab.exceptions import (
    Error,
)
from mozphab.logger import (
    logger,
)
from mozphab.models import PhabricatorRepository, revision_monogram
from mozphab.profiler import profiler
from mozphab.session import RepoSession, Session
from mozphab.spinner import (
    wait_message,
)

from .submit import (
    MergeConflict,
    SubmitOptions,
    UpliftSettings,
    add_submit_arguments,
    run_submit,
)

UPLIFT_REPOSITORY_TAG_SLUG = "uplift"


@dataclass(frozen=True)
class UpliftOptions:
    """The `uplift` flags and config knobs, besides those it shares with `submit`."""

    train: str | None = None
    no_rebase: bool = False
    assessment_id: int | None = None
    open_browser: bool = True
    output_file: Path | None = None

    @classmethod
    def from_args(cls, args: argparse.Namespace, config: Config) -> UpliftOptions:
        """Build the options from the parsed command line and the user's config."""
        return cls(
            train=args.train,
            no_rebase=args.no_rebase,
            assessment_id=args.assessment_id,
            open_browser=(
                args.open_browser
                if args.open_browser is not None
                else config.open_browser
            ),
            output_file=args.output_file,
        )


def map_train_arg_to_repo(conduit: ConduitAPI, train_repo_shortname: str) -> dict:
    """Attempt to map the value of `--train` to a Phabricator repo."""
    repo = conduit.get_repository_by_shortname(train_repo_shortname)
    if not repo:
        raise Error(f"No repo named {train_repo_shortname} on Phabricator!")

    uplift_repos = conduit.get_repositories_with_tag(UPLIFT_REPOSITORY_TAG_SLUG)
    if not uplift_repos:
        raise Error("No uplift repos found on Phabricator! Please file a bug.")

    uplift_repo_shortnames = {uplift["fields"]["shortName"] for uplift in uplift_repos}

    if repo["fields"]["shortName"] not in uplift_repo_shortnames:
        raise Error(f"Repo {train_repo_shortname} is not an uplift repository.")

    return repo


def list_trains(conduit: ConduitAPI) -> None:
    """List all uplift repositories on Phabricator.

    Queries the Phabricator repository search endpoint for all repositories
    with the `uplift` tag set on them, and displays their shortnames as a list
    of valid values for `--train`.
    """
    repositories = conduit.get_repositories_with_tag(UPLIFT_REPOSITORY_TAG_SLUG)
    if not repositories:
        raise Error("Found no repos with `uplift` tag on Phabricator.")

    logger.info("Available trains for uplift:")
    for repository in repositories:
        logger.info(f"   - {repository['fields']['shortName']}")


def build_assessment_linking_url(
    lando_url: str, tip_commit_id: int, assessment_id: int | None = None
) -> str:
    """Return the URL for linking revisions."""
    # Ensure `lando_url` doesn't have a trailing slash.
    base_url = lando_url.rstrip("/")

    # Build the URL with `revisions` parameter.
    url = f"{base_url}/uplift/request/?revisions={tip_commit_id}"

    # Add `assessment_id` if provided.
    if assessment_id is not None:
        url += f"&assessment_id={assessment_id}"

    return url


def link_assessment(
    lando_url: str, revision_id: int, assessment_id: int, api_token: str
) -> dict[str, Any]:
    """Link an uplift revision to an existing assessment via the Lando API."""
    api_url = f"{lando_url.rstrip('/')}/api/uplift/assessments/link"
    payload = json.dumps(
        {"revision_id": revision_id, "assessment_id": assessment_id}
    ).encode()

    request = url_request.Request(
        url=api_url,
        method="POST",
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            "X-Phabricator-API-Key": api_token,
        },
        data=payload,
    )

    logger.debug(
        "Linking revision %s to assessment %s.",
        revision_monogram(revision_id),
        assessment_id,
    )

    try:
        with (
            profiler.network_marker(api_url, "POST") as marker_data,
            url_request.urlopen(request) as response,
        ):
            marker_data["responseStatus"] = response.status
            return json.load(response)
    except url_error.HTTPError as err:
        body = err.read().decode("utf-8", errors="replace")

        # Parse RFC 7807 Problem Details `detail` from Lando.
        try:
            detail = json.loads(body).get("detail", body)
        except (json.JSONDecodeError, TypeError):
            detail = body

        raise Error(f"Failed to link assessment (HTTP {err.code}): {detail}")
    except url_error.URLError as err:
        raise Error(f"Failed to connect to Lando: {err.reason}")


def attempt_link_assessment(
    lando_url: str, revision_id: int, assessment_id: int, api_token: str
) -> bool:
    """Attempt to link an uplift revision to an assessment, returning success status."""
    try:
        with wait_message(
            f"Linking assessment {assessment_id} to {revision_monogram(revision_id)}"
        ):
            link_assessment(lando_url, revision_id, assessment_id, api_token)
    except Error as err:
        logger.warning("Failed to automatically link assessment: %s", err)
        return False
    else:
        return True


def merge_conflict_output(commits: list[Commit]) -> dict | None:
    """Return the revision and diff showing the uplift's merge conflict, if any."""
    for commit in commits:
        if commit.merge_conflict:
            return {
                "rev_id": commit.rev_id,
                "diff_id": commit.merge_conflict.conflict.id,
                "diff_phid": commit.merge_conflict.conflict.phid,
                "resolution_diff_id": commit.merge_conflict.resolution_id,
            }
    return None


def uplift(session: RepoSession, args: argparse.Namespace) -> None:
    options = UpliftOptions.from_args(args, session.config)

    if not options.train:
        raise Error("Missing `--train` argument!")

    # Parsed before finding the train, so a bad pair of flags fails straight away.
    merge_conflict = MergeConflict.from_args(args)
    phab_repo = map_train_arg_to_repo(
        session.conduit, train_repo_shortname=options.train
    )

    # When using `moz-phab uplift`, we perform a standard `submit` but with the
    # revisions sent to the release train's repository instead.
    submit_options = SubmitOptions.from_args(
        args,
        session.config,
        uplift=UpliftSettings(
            repository=PhabricatorRepository.from_conduit(phab_repo),
            train=options.train,
            no_rebase=options.no_rebase,
            merge_conflict=merge_conflict,
        ),
    )
    repo = session.repo
    commits = run_submit(session, submit_options)

    # The tip commit has a revision id once `submit` has sent the stack.
    tip_commit_id = commits[-1].rev_id if commits else None

    if tip_commit_id:
        if options.assessment_id and attempt_link_assessment(
            repo.lando_url,
            tip_commit_id,
            options.assessment_id,
            session.conduit.load_api_token(),
        ):
            logger.warning(
                "\nUplift submitted and linked to assessment. "
                "No further action required."
            )
        else:
            uplift_assessment_linking_url = build_assessment_linking_url(
                repo.lando_url, tip_commit_id, options.assessment_id
            )

            if options.open_browser and webbrowser.open(uplift_assessment_linking_url):
                logger.warning(
                    f"\nOpened {uplift_assessment_linking_url} in your default "
                    "browser. Please save the uplift request form."
                )
            else:
                logger.warning(
                    f"\nPlease navigate to {uplift_assessment_linking_url} and save "
                    "the uplift request form."
                )

    # Output machine-readable data to a file.
    if options.output_file:
        data = {
            "commits": [commit.to_dict() for commit in commits],
            "merge_conflict": merge_conflict_output(commits),
        }

        with options.output_file.open("w") as f:
            json.dump(data, f)


def list_trains_command(session: Session, args: argparse.Namespace) -> None:
    """List the uplift trains, which works with or without a repository."""
    list_trains(session.conduit)


class ListTrainsAction(argparse.Action):
    """Make `uplift` only list the trains, which needs no commits.

    A repository is used when there is one, for the Phabricator it is configured
    with, but is not required.
    """

    def __init__(self, option_strings: Sequence[str], dest: str, **kwargs: Any) -> None:
        super().__init__(
            option_strings,
            dest=argparse.SUPPRESS,
            nargs=0,
            default=argparse.SUPPRESS,
            **kwargs,
        )

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: str | Sequence[Any] | None,
        option_string: str | None = None,
    ) -> None:
        namespace.func = list_trains_command
        namespace.needs_repo = False
        namespace.repo_optional = True


def add_parser(parser: argparse._SubParsersAction, config: Config) -> None:
    uplift_parser = parser.add_parser(
        "uplift",
        help="Submit uplift request commit(s) to Phabricator.",
        description=(
            "MozPhab will create a new revision to request patches be uplifted "
            "to stable release trains.\n"
            "\n"
            "See https://wiki.mozilla.org/index.php?title="
            "Release_Management/Requesting_an_Uplift\n"
            "for more information."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # Add all the same arguments as `moz-phab submit`.
    add_submit_arguments(uplift_parser, config)

    # Add uplift-specific arguments.
    uplift_parser.add_argument(
        "--train",
        help=(
            "Indicate Phabricator shortname of the release train this stack "
            "should be uplifted to (see `--list-trains`)."
        ),
    )
    uplift_parser.add_argument(
        "--list-trains",
        help="List all possible values for `--train`.",
        action=ListTrainsAction,
    )
    uplift_parser.add_argument(
        "--no-rebase",
        help=(
            "Send the specified range of commits as-is for uplift - do not attempt "
            "to rebase."
        ),
        action="store_true",
    )
    uplift_parser.add_argument(
        "--assessment-id",
        type=int,
        help="Existing assessment ID to link the new uplift revision to.",
    )
    uplift_parser.add_argument(
        "--open-browser",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Open the assessment linking URL in your default browser. "
            "Overrides the `ui.open_browser` config option for this invocation."
        ),
    )
    uplift_parser.add_argument(
        "--output-file",
        dest="output_file",
        type=Path,
        help=argparse.SUPPRESS,
    )
    # Lando passes the conflict a cherry-pick hit, so the revision of the
    # commit resolving it can show the conflict before its resolution.
    uplift_parser.add_argument(
        "--merge-conflict",
        dest="merge_conflict",
        type=Path,
        help=argparse.SUPPRESS,
    )
    uplift_parser.add_argument(
        "--merge-conflict-commit",
        dest="merge_conflict_commit",
        help=argparse.SUPPRESS,
    )
    uplift_parser.set_defaults(func=uplift, needs_repo=True)
