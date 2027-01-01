# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

import configparser
import io
import os
from pathlib import Path
from typing import (
    Any,
)

from mozphab import environment
from mozphab.profiler import profiler

from .logger import logger


class Config(object):
    def __init__(
        self, should_access_file: bool = True, filename: Path | None = None
    ) -> None:
        """Sets default config and overrides it with values from the config file.

        Kwargs:
            should_access_file (bool) - should the file be read/write?
            filename (string) - file to read/write the config - used only for testing.
        """
        self._should_access_file = should_access_file

        self.filename = filename or (environment.HOME_DIR / ".moz-phab-config")

        # Default values.
        defaults = """
            [ui]
            no_ansi = False
            hyperlinks = True
            open_browser = True

            [vcs]
            safe_mode = False

            [git]
            remote =
            command_path =

            [hg]
            command_path =

            [submit]
            auto_submit = False
            always_blocking = False
            warn_untracked = True
            ai_review = False
            review_queue_reminder_frequency = 3600
            review_queue_reminder_include_groups = True

            [patch]
            apply_to = base
            create_bookmark = True
            create_topic = False
            create_branch = True
            always_full_stack = False
            branch_name_template = phab-D{rev_id}
            create_commit = True

            [updater]
            self_last_check = 0
            self_auto_update = True
            get_pre_releases = False

            [error_reporting]
            report_to_sentry = True

            [telemetry]
            enabled = False

            [profiler]
            enabled = True
            profiles_to_keep = 20
            origin = https://profiler.firefox.com
            """

        self._config = configparser.ConfigParser()
        self._config.read_file(
            io.StringIO("\n".join([line.strip() for line in defaults.splitlines()]))
        )

        if self._config.has_section("arc"):
            self._config.remove_section("arc")

        if should_access_file:
            with profiler.file_io("read", self.filename):
                self._config.read([self.filename])

        self.no_ansi = self._getboolean("ui", "no_ansi")
        self.hyperlinks = self._getboolean("ui", "hyperlinks")
        self.open_browser = self._getboolean("ui", "open_browser")
        self.safe_mode = self._getboolean("vcs", "safe_mode")
        self.auto_submit = self._getboolean("submit", "auto_submit")
        self.always_blocking = self._getboolean("submit", "always_blocking")
        self.warn_untracked = self._getboolean("submit", "warn_untracked")
        self.ai_review = self._getboolean("submit", "ai_review")
        self.review_queue_reminder_frequency = self._getint(
            "submit", "review_queue_reminder_frequency"
        )
        self.review_queue_reminder_include_groups = self._getboolean(
            "submit", "review_queue_reminder_include_groups"
        )
        self.apply_patch_to = self._config.get("patch", "apply_to")
        self.create_bookmark = self._getboolean("patch", "create_bookmark")
        self.create_topic = self._getboolean("patch", "create_topic")
        self.create_branch = self._getboolean("patch", "create_branch")
        self.always_full_stack = self._getboolean("patch", "always_full_stack")
        self.branch_name_template = self._config.get("patch", "branch_name_template")
        self.create_commit = self._getboolean("patch", "create_commit")
        self.self_last_check = self._getint("updater", "self_last_check")
        self.self_auto_update = self._getboolean("updater", "self_auto_update")
        self.get_pre_releases = self._getboolean("updater", "get_pre_releases")
        git_remote = self._config.get("git", "remote")
        self.git_remote = git_remote.replace(" ", "").split(",") if git_remote else []
        self.report_to_sentry = self._getboolean("error_reporting", "report_to_sentry")
        self.telemetry_enabled = self._getboolean("telemetry", "enabled")
        self.profiler_enabled = self._getboolean("profiler", "enabled")
        self.profiles_to_keep = self._getint("profiler", "profiles_to_keep")
        if self.profiles_to_keep < 0:
            raise ValueError(
                "profiler.profiles_to_keep should be 0 (unlimited) or more, "
                f"not {self.profiles_to_keep}"
            )
        self.profiler_origin = self._config.get("profiler", "origin").rstrip("/")
        self._git_command = self._config.get("git", "command_path")
        self.git_command = (
            [self._git_command] if self._git_command else environment.GIT_COMMAND
        )
        self._hg_command = self._config.get("hg", "command_path")
        self.hg_command = (
            [self._hg_command] if self._hg_command else environment.HG_COMMAND
        )

        if should_access_file and not os.path.exists(self.filename):
            self.write()

    def set_option(self, section: str, option: str, value: Any) -> None:
        if not self._config.has_section(section):
            self._config.add_section(section)
        self._config.set(section, option, str(value))

    def _getboolean(self, section: str, option: str) -> bool:
        try:
            return self._config.getboolean(section, option)
        except ValueError as e:
            raise ValueError(
                f"could not convert {section}.{option} to a boolean: {str(e)}"
            )

    def _getint(self, section: str, option: str) -> int:
        try:
            return self._config.getint(section, option)
        except ValueError as e:
            raise ValueError(
                f"could not convert {section}.{option} to an integer: {str(e)}"
            )

    def write(self) -> None:
        if not self._should_access_file:
            return

        if os.path.exists(self.filename):
            logger.debug("updating %s", self.filename)
            self.set_option("submit", "auto_submit", self.auto_submit)
            self.set_option("submit", "ai_review", self.ai_review)
            self.set_option("patch", "always_full_stack", self.always_full_stack)
            self.set_option("updater", "self_last_check", self.self_last_check)
            self.set_option("updater", "self_auto_update", self.self_auto_update)
            self.set_option("updater", "get_pre_releases", self.get_pre_releases)
            self.set_option("telemetry", "enabled", self.telemetry_enabled)

        else:
            logger.debug("creating %s", self.filename)
            self.set_option("ui", "no_ansi", self.no_ansi)
            self.set_option("ui", "hyperlinks", self.hyperlinks)
            self.set_option("ui", "open_browser", self.open_browser)
            self.set_option("vcs", "safe_mode", self.safe_mode)
            self.set_option("git", "remote", ", ".join(self.git_remote))
            self.set_option("git", "command_path", ", ".join(self._git_command))
            self.set_option("hg", "command_path", ", ".join(self.hg_command))
            self.set_option("submit", "auto_submit", self.auto_submit)
            self.set_option("submit", "always_blocking", self.always_blocking)
            self.set_option("submit", "warn_untracked", self.warn_untracked)
            self.set_option("submit", "ai_review", self.ai_review)
            self.set_option(
                "submit",
                "review_queue_reminder_frequency",
                self.review_queue_reminder_frequency,
            )
            self.set_option(
                "submit",
                "review_queue_reminder_include_groups",
                self.review_queue_reminder_include_groups,
            )
            self.set_option("patch", "apply_to", self.apply_patch_to)
            self.set_option("patch", "create_bookmark", self.create_bookmark)
            self.set_option("patch", "create_topic", self.create_topic)
            self.set_option("patch", "create_branch", self.create_branch)
            self.set_option("patch", "always_full_stack", self.always_full_stack)
            self.set_option("patch", "create_commit", self.create_commit)
            self.set_option("telemetry", "enabled", self.telemetry_enabled)

        with (
            profiler.file_io("write", self.filename),
            self.filename.open("w", encoding="utf-8") as f,
        ):
            self._config.write(f)


def load_config() -> Config:
    """Read the user's config, or the defaults if `MOZPHAB_NO_USER_CONFIG` is set."""
    return Config(
        should_access_file=not os.environ.get("MOZPHAB_NO_USER_CONFIG", False)
    )
