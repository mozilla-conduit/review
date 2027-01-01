# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

import argparse

from mozphab.config import Config
from mozphab.environment import (
    IS_WINDOWS,
    MOZPHAB_VERSION,
)
from mozphab.logger import logger
from mozphab.session import Session
from mozphab.spinner import wait_message
from mozphab.updater import (
    check_for_updates,
    is_uv_tool_install,
    log_windows_update_message,
    self_upgrade,
)


def self_update(session: Session, args: argparse.Namespace) -> None:
    """Run the `self-update` command, which updates this package."""
    new_version = check_for_updates(session.config, force_check=True)

    if not new_version:
        logger.info(
            f"You are running the latest version of `moz-phab`, {MOZPHAB_VERSION}."
        )
        return

    # `uv` can replace its own tool executables on Windows, so only fall back to
    # the manual upgrade message for non-`uv` Windows installs.
    if IS_WINDOWS and not is_uv_tool_install():
        log_windows_update_message()
        return

    with wait_message(f"Upgrading to version {new_version}"):
        self_upgrade(session.config.get_pre_releases)

    logger.info(f"Upgraded to version {new_version}")


def add_parser(parser: argparse._SubParsersAction, config: Config) -> None:
    update_parser = parser.add_parser("self-update", help="Update review script.")
    update_parser.set_defaults(func=self_update, needs_repo=False)
