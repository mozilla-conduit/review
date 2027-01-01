# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

import argparse
import platform

from mozphab.config import Config
from mozphab.environment import MOZPHAB_NAME, MOZPHAB_VERSION
from mozphab.logger import logger
from mozphab.session import Session


def log_current_version(session: Session, args: argparse.Namespace) -> None:
    py_version = platform.python_version()
    system = platform.system()

    logger.info(f"{MOZPHAB_NAME} {MOZPHAB_VERSION} (Python {py_version}, {system})")


def add_parser(parser: argparse._SubParsersAction, config: Config) -> None:
    ver_parser = parser.add_parser("version", help="Get version number.")
    ver_parser.set_defaults(func=log_current_version, needs_repo=False)
