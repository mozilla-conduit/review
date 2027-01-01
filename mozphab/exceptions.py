# coding=utf-8
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations


class Error(Exception):
    """Errors thrown explicitly by this script; won't generate a stack trace."""


class StackSelectionError(Error):
    """Errors raised when the selected stack can't be worked on."""


class NotFoundError(Exception):
    """Errors raised when data is not found."""


class NonLinearException(Exception):
    """Errors raised when multiple children or parents found."""


class CommandError(Exception):
    """Errors raised by external commands."""

    status: int
    stderr: str

    def __init__(self, msg: str = "", status: int = 1, stderr: str = "") -> None:
        self.status = status
        self.stderr = stderr
        super().__init__(msg)
