# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

from unittest import mock

import pytest

from mozphab import mozphab
from mozphab.conduit import ConduitAPI
from mozphab.config import Config
from mozphab.session import Session


@mock.patch("mozphab.mozphab.check_for_updates", new=mock.Mock(return_value=None))
@mock.patch("mozphab.mozphab.parse_args")
def test_command_is_given_a_session(m_parse_args, user_data):
    args = mock.MagicMock()
    # Skip the filesystem operations a repository would need.
    args.needs_repo = False
    m_parse_args.return_value = args

    config = Config(should_access_file=False)
    mozphab.main([], config, is_development=True)

    ((session, command_args), _) = args.func.call_args
    assert isinstance(session, Session), "Commands should be run with a `Session`."
    assert session.config is config, "The session should hold the config."
    assert isinstance(session.conduit, ConduitAPI), (
        "The session should hold the conduit `main` built."
    )
    assert session.user_data is user_data, "The session should hold the user data."
    assert command_args is args, "Commands should be run with the parsed arguments."


def test_should_disable_logging():
    assert mozphab.should_disable_logging(
        mozphab.parse_args(["patch", "1", "--raw"], Config(should_access_file=False))
    ), "Logging should be disabled when `patch` prints the patches."
    assert mozphab.should_disable_logging(
        mozphab.parse_args(
            ["patch", "1", "--raw", "--no-commit"], Config(should_access_file=False)
        )
    ), "`--raw` should print the patches even with `--no-commit`."
    assert mozphab.should_disable_logging(
        mozphab.parse_args(
            ["patch", "1", "--format-patch"], Config(should_access_file=False)
        )
    ), "Logging should be disabled when `patch` prints `git am`-able patches."
    assert not mozphab.should_disable_logging(
        mozphab.parse_args(["patch", "1"], Config(should_access_file=False))
    ), "Logging should stay on when `patch` applies the patches."
    assert mozphab.should_disable_logging(
        mozphab.parse_args(
            ["list", "--format", "json"], Config(should_access_file=False)
        )
    ), "Logging should be disabled when `list` prints JSON."
    assert not mozphab.should_disable_logging(
        mozphab.parse_args(["version"], Config(should_access_file=False))
    ), "Logging should stay on for other commands."


@mock.patch("mozphab.mozphab.main")
@mock.patch("mozphab.mozphab.load_config", side_effect=ValueError("bad value"))
def test_run_reports_a_bad_config(m_load_config, m_main, caplog):
    with pytest.raises(SystemExit):
        mozphab.run()

    assert "Failed to read the config file: bad value" in caplog.messages, (
        "A bad config file should be reported rather than raised."
    )
    m_main.assert_not_called()
