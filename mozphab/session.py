# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

from dataclasses import dataclass

from .conduit import ConduitAPI
from .config import Config
from .repository import Repository
from .user import UserData


@dataclass(frozen=True)
class Session:
    """What `main` runs every command with, built once per run."""

    config: Config
    user_data: UserData
    conduit: ConduitAPI


@dataclass(frozen=True)
class RepoSession(Session):
    """A `Session` for the commands run against a repository."""

    repo: Repository
