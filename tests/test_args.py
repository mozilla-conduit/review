# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

from unittest import mock

import pytest

from mozphab.args import parse_args, should_fallback_to_submit
from mozphab.config import Config


@mock.patch("mozphab.args.find_repo_root")
def test_should_fallback_to_submit(m_repo_root):
    commands = {"submit", "install-certificate"}

    m_repo_root.return_value = "someroot"

    argv = []
    assert should_fallback_to_submit(argv, commands), (
        "Empty run of `moz-phab` should fallback."
    )

    argv = ["-h"]
    assert not should_fallback_to_submit(argv, commands), (
        "Running `moz-phab` with `-h` should not fallback."
    )

    argv = ["--help"]
    assert not should_fallback_to_submit(argv, commands), (
        "Running `moz-phab` with `--help` should not fallback."
    )

    argv = ["blah", "-h"]
    assert not should_fallback_to_submit(argv, commands), (
        "Running `moz-phab` with `-h` should not fallback."
    )

    argv = ["blah", "--help"]
    assert not should_fallback_to_submit(argv, commands), (
        "Running `moz-phab` with `--help` should not fallback."
    )

    argv = ["bad-command", "argument"]
    assert should_fallback_to_submit(argv, commands), (
        "Running `moz-phab` with unknown command should result in fallback."
    )

    m_repo_root.return_value = None
    assert not should_fallback_to_submit(argv, commands), (
        "Running `moz-phab` with unknown command outside of repo root should "
        "not result in fallback."
    )


def test_parse_args_help_shows_the_config(capsys):
    config = Config(should_access_file=False)
    config.auto_submit = True

    with pytest.raises(SystemExit):
        parse_args(["submit", "--help"], config)

    help_text = " ".join(capsys.readouterr().out.split())
    assert "Submit without confirmation (default: True)." in help_text, (
        "The help should show the defaults from the given config."
    )
