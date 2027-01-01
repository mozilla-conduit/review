#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

# coding=utf-8

"""CLI to support submission of a series of commits to Phabricator."""

from __future__ import annotations

import argparse
import configparser
import os
import ssl
import subprocess
import sys
import traceback

from packaging.version import Version

from mozphab import environment
from mozphab.profiler import profiler

from .args import parse_args
from .commands.list import OutputFormat
from .conduit import ConduitAPI, ConduitAPIError
from .config import Config, load_config
from .detect_repository import open_repository
from .exceptions import Error
from .logger import disable_stdout_logging, init_logging, logger, stop_logging
from .repository import RepositoryOptions
from .sentry import init_sentry, report_to_sentry
from .session import RepoSession, Session
from .spinner import wait_message
from .telemetry import configure_telemetry, telemetry
from .updater import (
    check_for_updates,
    is_uv_tool_install,
    log_windows_update_message,
    self_upgrade,
)
from .user import load_user_data


def restart_mozphab() -> None:
    """Restart `moz-phab`, re-using the previous command line."""
    logger.info("Restarting...")

    # Explicitly close the log files to avoid issues with processes holding
    # exclusive logs on the files on Windows.
    stop_logging()

    # It's best to ignore errors here as they will be reported by the
    # new moz-phab process.
    p = subprocess.run(sys.argv)
    sys.exit(p.returncode)


def assert_api_token_is_present(session: RepoSession, args: argparse.Namespace) -> None:
    """Assert a local API token is present.

    Prompt for install by running `install-certificate` if missing,
    unless the user is already running `install-certificate` themselves.
    """
    if args.command == "install-certificate":
        return

    try:
        session.conduit.load_api_token()
    except ConduitAPIError:
        logger.info("No API token detected, running `install-certificate`...")
        install = parse_args(["install-certificate"], session.config)
        install.func(session, install)
        logger.info("Token installed, resuming original command")


def should_disable_logging(args: argparse.Namespace) -> bool:
    """Return `True` if logging would mix with data the command writes to stdout."""
    # `patch --raw` and `patch --format-patch` only output the patches, which they
    # always print (see `PatchOptions.from_args`).
    if args.command == "patch":
        return args.raw or args.format_patch

    # Ensure that `list --format json` only outputs JSON
    if args.command == "list":
        return OutputFormat(args.format) is OutputFormat.JSON

    return False


def main(argv: list[str], config: Config, *, is_development: bool) -> None:
    try:
        if not config.profiler_enabled:
            profiler.disable()

        if not is_development and config.report_to_sentry:
            init_sentry()

        os.makedirs(environment.MOZBUILD_PATH, exist_ok=True)

        if config.no_ansi:
            environment.HAS_ANSI = False
        os.environ["MOZPHAB"] = "1"

        try:
            args = parse_args(argv, config)
        except SystemExit:
            # Don't let help output or argument errors push out the profiles
            # worth keeping.
            profiler.disable()
            raise
        if not args.fallback:
            profiler.set_track_name(f"moz-phab {args.command}")

        if args.trace:
            environment.DEBUG = True
        if environment.DEBUG:
            environment.SHOW_SPINNER = False

        init_logging()

        logger.debug("%s (%s)", environment.MOZPHAB_NAME, environment.MOZPHAB_VERSION)

        logger.debug("Reading user info.")
        user_data = load_user_data()

        if should_disable_logging(args):
            environment.SHOW_SPINNER = False
            disable_stdout_logging()

        elif args.command != "self-update":
            new_version = check_for_updates(config)

            if new_version and environment.IS_WINDOWS and not is_uv_tool_install():
                log_windows_update_message()
            elif new_version and config.self_auto_update:
                try:
                    with wait_message(f"Upgrading to version {new_version}"):
                        self_upgrade(config.get_pre_releases)
                    restart_mozphab()
                except Exception as e:
                    logger.warning(
                        f"Failed to upgrade: {e};"
                        " continuing with current version..."
                        " Please report a bug if this behaviour persists."
                    )

        conduit = ConduitAPI()
        session = Session(config=config, user_data=user_data, conduit=conduit)
        repo = None
        # A command that only prefers a repository, such as `uplift --list-trains`,
        # uses the one it is run in, for its Phabricator URL, and works without.
        repo_optional = getattr(args, "repo_optional", False)
        if args.needs_repo or repo_optional:
            try:
                with wait_message("Starting up.."):
                    repo = open_repository(
                        RepositoryOptions.from_args(args, config), conduit
                    )
            except Error as err:
                if not repo_optional:
                    raise

                logger.debug("Continuing without a repository: %s", err)

        if repo is not None:
            conduit.set_repo(repo)
            session = RepoSession(
                config=config, user_data=user_data, conduit=conduit, repo=repo
            )

        if not is_development:
            with profiler.phase("Configuring telemetry"):
                configure_telemetry(args, session)

        if isinstance(session, RepoSession):
            assert_api_token_is_present(session, args)

            telemetry().set_vcs(session.repo)
            try:
                args.func(session, args)
            finally:
                with profiler.phase("Cleaning up"):
                    session.repo.cleanup()

        else:
            args.func(session, args)

        telemetry().usage.command_time.stop()
        telemetry().submit()

    except KeyboardInterrupt:
        pass
    except ssl.SSLCertVerificationError as e:
        logger.error(e)

        if e.reason == "CERTIFICATE_VERIFY_FAILED":
            # Leave a helpful error message if the local issuer certificate
            # can't be found.
            logger.error(
                "\nYour Python installation is incomplete as you lack a local issuer "
                "certificate.\n"
                "See the following link for steps to resolve your problem:\n"
                "https://stackoverflow.com/questions/52805115/"
                "certificate-verify-failed-unable-to-get-local-issuer-certificate\n"
                "\n"
                "If you still experience trouble please file a bug."
            )

        sys.exit(1)
    except Error as e:
        logger.error(e)
        sys.exit(1)
    except Exception as e:
        if environment.DEBUG:
            logger.error(traceback.format_exc())
        else:
            logger.error("%s: %s", e.__class__.__name__, e)
            logger.error("Run moz-phab again with '--trace' to show debugging output")
        report_to_sentry(e)
        sys.exit(1)


def save_profile(config: Config) -> None:
    try:
        if path := profiler.save(config.profiles_to_keep):
            logger.debug("Profile saved to %s", path)
    except Exception as e:
        # Profiling must never make a command fail.
        logger.debug("Failed to save the profile: %s", e)


def run() -> None:
    is_development = Version(environment.MOZPHAB_VERSION).is_prerelease
    profiler.add_startup_phase()
    try:
        config = load_config()
    except (configparser.Error, ValueError) as e:
        logger.error("Failed to read the config file: %s", e)
        sys.exit(1)

    try:
        main(sys.argv[1:], config, is_development=is_development)
    finally:
        save_profile(config)


if __name__ == "__main__":
    run()
