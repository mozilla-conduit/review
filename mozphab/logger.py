# coding=utf-8
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

import calendar
import contextlib
import logging
import logging.handlers
import os
import re
import sys
import time
from glob import glob

from colorama import just_fix_windows_console

from mozphab import environment
from mozphab.profiler import Category, MarkerType, profiler

logger = logging.getLogger("moz-phab")


LOG_MAX_SIZE = 1024 * 1024 * 50
LOG_BACKUPS = 5


handlers: list[logging.Handler] = []

# Name given to the stdout handler so it can be looked up later (e.g. to
# silence non-error output while keeping the log file complete).
STDOUT_HANDLER_NAME = "moz-phab-stdout"


class ColourFormatter(logging.Formatter):
    def __init__(self) -> None:
        if environment.DEBUG:
            fmt = "%(levelname)-8s %(asctime)-13s %(message)s"
        else:
            fmt = "%(message)s"
        super().__init__(fmt)
        self.log_colours = {"WARNING": 34, "ERROR": 31}  # blue, red
        # wrap stdout and stderr, so that color codes work in the windows console
        just_fix_windows_console()

    def format(self, record: logging.LogRecord) -> str:
        result = super().format(record)
        if environment.HAS_ANSI and record.levelname in self.log_colours:
            result = "\033[%sm%s\033[0m" % (self.log_colours[record.levelname], result)
        return result


class ProfilerFilter(logging.Filter):
    """Record log messages as profiler markers named after their level.

    Debug messages are recorded too, as they are always written to the log
    file, even when they aren't printed to the terminal.
    """

    # Blue is the default marker color, so warnings can't be blue as in the
    # terminal.
    level_colours = {"WARNING": "orange", "ERROR": "red"}

    def filter(self, record: logging.LogRecord) -> bool:
        if not profiler.enabled:
            return True

        # Unlike handlers, filters don't catch errors, e.g. from a message with
        # the wrong number of arguments, which would make the command fail.
        try:
            # Debug messages can contain the whole output of commands.
            data = {"message": record.getMessage()[:10000]}
            if record.levelname in self.level_colours:
                data["color"] = self.level_colours[record.levelname]
            profiler.add_instant_marker(
                record.levelname, Category.LOGGING, MarkerType.LOG, **data
            )
        except Exception:
            pass
        return True


logger.addFilter(ProfilerFilter())


def init_logging() -> None:
    """Initialize logging."""
    log_file = os.path.join(environment.MOZBUILD_PATH, "moz-phab.log")
    handler = logging.StreamHandler(sys.stdout)
    handler.set_name(STDOUT_HANDLER_NAME)
    handler.setFormatter(ColourFormatter())
    handler.setLevel(logging.DEBUG if environment.DEBUG else logging.INFO)
    logger.addHandler(handler)
    handlers.append(handler)

    handler = logging.handlers.RotatingFileHandler(
        filename=log_file,
        maxBytes=LOG_MAX_SIZE,
        backupCount=LOG_BACKUPS,
        encoding="utf8",
    )
    handler.setFormatter(
        logging.Formatter("%(asctime)-13s %(levelname)-8s %(message)s")
    )
    handler.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    handlers.append(handler)

    logger.setLevel(logging.DEBUG)

    # clean up old date-based logs
    now = time.time()
    for filename in sorted(glob("%s/*.log.*" % os.path.dirname(log_file))):
        m = re.search(r"\.(\d\d\d\d)-(\d\d)-(\d\d)$", filename)
        if not m:
            continue
        file_time = calendar.timegm(
            (int(m.group(1)), int(m.group(2)), int(m.group(3)), 0, 0, 0)
        )
        if (now - file_time) / (60 * 60 * 24) > 8:
            logger.debug("deleting old log file: %s" % os.path.basename(filename))
            with contextlib.suppress(IOError):
                os.unlink(filename)


def disable_stdout_logging() -> None:
    """Suppress non-error output on stdout, keeping the log file complete."""
    for handler in handlers:
        if handler.name == STDOUT_HANDLER_NAME:
            handler.setLevel(logging.ERROR)


def stop_logging() -> None:
    """Remove our logging handlers and close files."""

    for handler in handlers:
        logger.removeHandler(handler)
        if isinstance(handler, logging.FileHandler):
            handler.close()
