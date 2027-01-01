# coding=utf-8
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

import os
import re
from pathlib import Path
from shutil import which
from typing import (
    Any,
)

from .exceptions import Error
from .helpers import parse_config, which_path
from .subprocess_wrapper import check_call, command_output


class GitCommand:
    def __init__(
        self, path: str, command: tuple[str, ...], bare_repo_path: str | None = None
    ) -> None:
        """Check if Git is available, set initial values."""
        self.command = list(command)
        if not which_path(self.command[0]):
            raise Error("Failed to find Git executable ({})".format(self.command[0]))

        # `self.env` is a dict representing environment used in all git commands.
        self.env = os.environ.copy()
        if bare_repo_path:
            self.env["GIT_DIR"] = bare_repo_path
            self.env["GIT_WORK_TREE"] = path

        self.extensions = []
        self.cinnabar_installed = None
        self.email = ""

    def call(self, git_args: list[str], **kwargs: Any) -> None:
        unicode_args = [
            "-c",
            "i18n.logOutputEncoding=UTF-8",
            "-c",
            "i18n.commitEncoding=UTF-8",
        ]
        check_call(self.command + unicode_args + git_args, env=self.env, **kwargs)

    def command_output(
        self, git_args: list[str], extra_env: dict | None = None, **kwargs: Any
    ) -> Any:
        """Run git command and return its output.

        Call one of the `output*` methods below, which name the type they return.
        """
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)

        unicode_args = [
            "-c",
            "i18n.logOutputEncoding=UTF-8",
            "-c",
            "i18n.commitEncoding=UTF-8",
        ]
        return command_output(self.command + unicode_args + git_args, env=env, **kwargs)

    def output_binary(
        self, git_args: list[str], extra_env: dict | None = None, **kwargs: Any
    ) -> bytes:
        """Run git command and return its raw output."""
        return self.command_output(
            git_args, extra_env=extra_env, expect_binary=True, **kwargs
        )

    def output_text(
        self, git_args: list[str], extra_env: dict | None = None, **kwargs: Any
    ) -> str:
        """Run git command and return its output as a single string."""
        return self.command_output(git_args, extra_env=extra_env, **kwargs)

    def output(
        self,
        git_args: list[str],
        extra_env: dict | None = None,
        keep_ends: bool = False,
        **kwargs: Any,
    ) -> list[str]:
        """Run git command and return its output split into lines."""
        return self.output_text(git_args, extra_env=extra_env, **kwargs).splitlines(
            keep_ends
        )

    def configure(self, safe_mode: bool = False) -> None:
        """Read the user's Git configuration, ignoring most of it in `safe_mode`."""
        git_config = parse_config(self.output(["config", "--list"], never_log=True))

        safe_options = []

        # Need to use the correct username.
        if "user.email" not in git_config:
            raise Error("user.email is not configured in your gitconfig")

        self.email = git_config["user.email"]
        safe_options.extend(["-c", "user.email=%s" % git_config["user.email"]])

        if "user.name" in git_config:
            safe_options.extend(["-c", "user.name=%s" % git_config["user.name"]])

        if "cinnabar.helper" in git_config:
            self.extensions.append("cinnabar")
            safe_options.extend(
                ["-c", "cinnabar.helper=%s" % git_config["cinnabar.helper"]]
            )

        if safe_mode:
            # Ignore the user's Git config
            # To make Git not read the `~/.gitconfig` we need to temporarily change the
            # `$HOME` variable.
            self.env["HOME"] = ""
            self.env["XDG_CONFIG_HOME"] = ""
            self.command.extend(safe_options)

    @property
    def is_cinnabar_installed(self) -> bool:
        """Check if Cinnabar extension is callable."""
        if self.cinnabar_installed is None:
            # Unfortunately we cannot use --list-cmds as it requires git v2.18+

            # Normally cinnabar will be listed in the 'External commands' section.
            for line in self.output(["help", "--all"]):
                if re.search(r"^\s+cinnabar\b", line):
                    self.cinnabar_installed = True
                    break

            # Cinnabar might be installed in git's exec-path, which won't be
            # included in the `git help --all` output, nor is it necessarily
            # on the path.
            if not self.cinnabar_installed:
                exec_path = Path(self.output_text(["--exec-path"]))
                if (exec_path / "git-cinnabar").exists():
                    self.cinnabar_installed = True

            # Finally check on the system path.
            if not self.cinnabar_installed:
                self.cinnabar_installed = which("git-cinnabar") is not None

        return self.cinnabar_installed
