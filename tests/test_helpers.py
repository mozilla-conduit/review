# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

import builtins
import datetime
import logging
import subprocess
import unittest
from pathlib import Path
from unittest import mock

import pytest

from mozphab import (
    conduit,
    detect_repository,
    environment,
    exceptions,
    helpers,
    mozphab,
    simplecache,
    subprocess_wrapper,
)
from mozphab.commands import submit
from mozphab.commits import Commit
from mozphab.jujutsu import Jujutsu
from mozphab.repository import RepositoryOptions
from mozphab.subprocess_wrapper import check_output_text


class Helpers(unittest.TestCase):
    @mock.patch("builtins.open")
    @mock.patch("mozphab.helpers.json")
    def test_read_json_field(self, m_json, m_open):
        m_open.side_effect = FileNotFoundError
        self.assertEqual(None, helpers.read_json_field(["nofile"], ["not existing"]))

        m_open.side_effect = NotADirectoryError
        with self.assertRaises(NotADirectoryError):
            helpers.read_json_field(["nofile"], ["not existing"])

        m_open.side_effect = ValueError()
        self.assertEqual(None, helpers.read_json_field(["nofile"], ["not existing"]))

        m_open.side_effect = None
        m_json.load.return_value = {"a": "value A", "b": 3}
        self.assertEqual(None, helpers.read_json_field(["filename"], ["not existing"]))
        self.assertEqual("value A", helpers.read_json_field(["filename"], ["a"]))

        m_json.load.side_effect = (
            {"a": "value A", "b": 3},
            {"b": "value B", "c": {"a": "value CA"}},
        )
        self.assertEqual(3, helpers.read_json_field(["file_a", "file_b"], ["b"]))
        m_json.load.side_effect = (
            {"b": "value B", "c": {"a": "value CA"}},
            {"a": "value A", "b": 3},
        )
        self.assertEqual(
            "value B", helpers.read_json_field(["file_b", "file_a"], ["b"])
        )
        m_json.load.side_effect = (
            {"a": "value A", "b": 3},
            {"b": "value B", "c": {"a": "value CA"}},
        )
        self.assertEqual(
            "value CA", helpers.read_json_field(["file_a", "file_b"], ["c", "a"])
        )

    @mock.patch.object(builtins, "input")
    @mock.patch("mozphab.mozphab.sys")
    def test_prompt(self, m_sys, m_input):
        input_response = None

        def _input(_):
            return input_response

        m_input.side_effect = _input

        # Default
        input_response = ""
        self.assertEqual("AAA", helpers.prompt("", ["AAA", "BBB"]))

        # Escape
        m_sys.exit.side_effect = SystemExit()
        with self.assertRaises(SystemExit):
            input_response = chr(27)
            helpers.prompt("", ["AAA"])

        with self.assertRaises(SystemExit):
            input_response = chr(27)
            helpers.prompt("")

        input_response = "aaa"
        self.assertEqual("AAA", helpers.prompt("", ["AAA", "BBB"]))
        input_response = "a"
        self.assertEqual("AAA", helpers.prompt("", ["AAA", "BBB"]))
        input_response = "b"
        self.assertEqual("BBB", helpers.prompt("", ["AAA", "BBB"]))
        input_response = "abc"
        self.assertEqual("abc", helpers.prompt(""))

    def test_strip_differential_revision_from_commit_body(self):
        self.assertEqual("", helpers.strip_differential_revision("\n\n"))
        self.assertEqual(
            "",
            helpers.strip_differential_revision(
                "\nDifferential Revision: http://phabricator.test/D123"
            ),
        )
        self.assertEqual(
            "",
            helpers.strip_differential_revision(
                "Differential Revision: http://phabricator.test/D123"
            ),
        )
        self.assertEqual(
            "title",
            helpers.strip_differential_revision(
                "title\nDifferential Revision: http://phabricator.test/D123"
            ),
        )
        self.assertEqual(
            "title",
            helpers.strip_differential_revision(
                "title\n\nDifferential Revision: http://phabricator.test/D123"
            ),
        )
        self.assertEqual(
            "title\n\nsummary",
            helpers.strip_differential_revision(
                "title\n\n"
                "summary\n\n"
                "Differential Revision: http://phabricator.test/D123"
            ),
        )

    def test_amend_commit_message_body_with_new_revision_url(self):
        self.assertEqual(
            "Differential Revision: http://phabricator.test/D123",
            submit.amend_revision_url("", "http://phabricator.test/D123"),
        )
        self.assertEqual(
            "title\n\nDifferential Revision: http://phabricator.test/D123",
            submit.amend_revision_url("title", "http://phabricator.test/D123"),
        )
        self.assertEqual(
            "Differential Revision: http://phabricator.test/D123",
            submit.amend_revision_url(
                "Differential Revision: http://phabricator.test/D999",
                "http://phabricator.test/D123",
            ),
        )

    @mock.patch("mozphab.helpers.os.access")
    @mock.patch("mozphab.helpers.os.path")
    @mock.patch("mozphab.helpers.which")
    def test_which_path(self, m_which, m_os_path, m_os_access):
        m_os_path.exists.side_effect = (True, False)
        m_os_access.return_value = True
        m_os_path.isdir.return_value = False

        path = "x"
        self.assertEqual(path, helpers.which_path(path))
        m_which.assert_not_called()
        helpers.which_path(path)
        m_which.assert_called_once_with(path)


@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_valid_reviewers_in_phabricator_returns_no_errors(call_conduit):
    # See https://phabricator.services.mozilla.com/api/user.search
    call_conduit.side_effect = (
        # user.query
        [{"userName": "alice", "phid": "PHID-USER-1"}],
        # project.search
        {
            "data": [{"fields": {"slug": "user-group"}, "phid": "PHID-PROJ-1"}],
            "maps": {
                "slugMap": {
                    "alias1": {"slug": "name1", "projectPHID": "PHID-PROJ-2"},
                    "#alias2": {"slug": "name2", "projectPHID": "PHID-PROJ-3"},
                }
            },
        },
    )
    reviewers = {
        "granted": [],
        "request": ["alice", "#user-group", "#alias1", "#alias2"],
    }
    assert [] == conduit.conduit.check_for_invalid_reviewers(reviewers)


@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_disabled_reviewers(call_conduit):
    reviewers = {"granted": [], "request": ["alice", "goober"]}
    call_conduit.side_effect = (
        # user.query
        [
            {"userName": "alice", "phid": "PHID-USER-1"},
            {"userName": "goober", "phid": "PHID-USER-2", "roles": ["disabled"]},
        ],
        # project.search
        {"data": [], "maps": {"slugMap": {}}},
    )
    expected_errors = [{"name": "goober", "disabled": True}]
    assert expected_errors == conduit.conduit.check_for_invalid_reviewers(reviewers)


@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_non_existent_reviewers_or_groups_generates_error_list(call_conduit):
    ts = 1543622400
    ts_str = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    reviewers = {
        "granted": [],
        "request": [
            "alice",
            "goober",
            "goozer",
            "#user-group",
            "#goo-group",
            "#gon-group",
        ],
    }
    call_conduit.side_effect = (
        # user.query
        [
            {"userName": "alice", "phid": "PHID-USER-1"},
            {
                "userName": "goober",
                "phid": "PHID-USER-2",
                "currentStatus": "away",
                "currentStatusUntil": ts,
            },
        ],
        # project.search
        {
            "data": [{"fields": {"slug": "user-group"}, "phid": "PHID-PROJ-1"}],
            "maps": {"slugMap": {}},
        },
    )
    expected_errors = [
        {"name": "#gon-group"},
        {"name": "#goo-group"},
        {"name": "goober", "until": ts_str},
        {"name": "goozer"},
    ]

    errors = conduit.conduit.check_for_invalid_reviewers(reviewers)
    errors.sort(key=lambda k: k["name"])
    assert expected_errors == errors


@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_reviewer_case_sensitivity(call_conduit):
    reviewers = {"granted": [], "request": ["Alice", "#uSeR-gRoUp"]}
    call_conduit.side_effect = (
        # See https://phabricator.services.mozilla.com/conduit/method/user.query/
        [{"userName": "alice", "phid": "PHID-USER-1"}],
        # See https://phabricator.services.mozilla.com/conduit/method/project.search/
        {
            "data": [{"fields": {"slug": "user-group"}, "phid": "PHID-PROJ-1"}],
            "maps": {"slugMap": {}},
        },
    )
    assert [] == conduit.conduit.check_for_invalid_reviewers(reviewers)


def test_get_users_no_users():
    conduit = mozphab.conduit
    assert [] == conduit.get_users([])


@mock.patch("mozphab.conduit.ConduitAPI.call")
def test_get_users_with_user(m_conduit):
    conduit = mozphab.conduit

    user = {"userName": "alice", "phid": "PHID-USER-1"}
    m_conduit.return_value = [user]
    assert [user] == conduit.get_users(["alice"])
    m_conduit.assert_called_once()

    conduit.get_users(["alice"])
    m_conduit.assert_called_once()

    conduit.cache.reset()
    m_conduit.reset_mock()
    m_conduit.return_value = []
    assert [] == conduit.get_users(["alice"])
    m_conduit.assert_called_once()


def test_simple_cache():
    cache = simplecache.SimpleCache()
    assert cache.get("nothing") is None

    cache.set("something", 123)
    assert cache.get("something") == 123

    assert cache.get("SoMeThInG") == 123

    cache.set("something", "foo")
    assert cache.get("something") == "foo"

    cache.delete("something")
    assert cache.get("something") is None


@mock.patch("subprocess.check_output")
def test_check_output(m_check_output, caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.DEBUG)
    m_check_output.side_effect = subprocess.CalledProcessError(
        cmd=["some", "cmd"], returncode=2, output="output msg", stderr="stderr msg"
    )

    with pytest.raises(exceptions.CommandError) as e:
        subprocess_wrapper.check_output(["command"])

    assert e.value.status == 2
    assert str(e.value).startswith("command 'command'")
    assert "stderr msg" in caplog.messages
    assert "output msg" in caplog.messages

    m_check_output.side_effect = ("response \nline \n",)
    assert ["response ", "line"] == subprocess_wrapper.check_output(["command"])

    m_check_output.side_effect = ("response \nline \n",)
    assert ["response ", "line "] == subprocess_wrapper.check_output(
        ["command"], strip=False
    )

    m_check_output.side_effect = ("response \nline \n",)
    assert "response \nline" == subprocess_wrapper.check_output_text(["command"])


def test_git_find_repo(git_repo_path):
    path = str(git_repo_path)
    assert path == detect_repository.find_repo_root(path)
    subdir = git_repo_path / "test_dir"
    subdir.mkdir()
    assert path == detect_repository.find_repo_root(str(subdir))


def test_hg_find_repo(hg_repo_path):
    path = str(hg_repo_path)
    assert path == detect_repository.find_repo_root(path)


def test_jj_find_colocated_repo_at_root(jj_colocated_repo_path):
    path = str(jj_colocated_repo_path)
    assert path == detect_repository.find_repo_root(path)


def test_jj_find_colocated_repo_in_subdir(jj_colocated_repo_path):
    path = str(jj_colocated_repo_path)
    assert path == detect_repository.find_repo_root(path)
    subdir = jj_colocated_repo_path / "test_dir"
    subdir.mkdir()
    assert path == detect_repository.find_repo_root(str(subdir))


def test_avoid_jj_find_colocated_git_repo(jj_colocated_repo_path):
    path = str(jj_colocated_repo_path)
    assert path == detect_repository.find_repo_root(path, avoid_jj=True)
    subdir = jj_colocated_repo_path / "test_dir"
    subdir.mkdir()
    assert path == detect_repository.find_repo_root(str(subdir))


def test_jj_broken_config_surfaces_error(monkeypatch, jj_colocated_repo_path, tmp_path):
    # A TOML-valid but revset-invalid alias makes repository commands fail while
    # `jj version` still succeeds, matching the reported failure mode. Which
    # command fails first depends on the `jj` version, so only assert that one of
    # them surfaced the config error.
    broken_config = tmp_path / "broken.toml"
    broken_config.write_text(
        "[revset-aliases]\n"
        '"immutable_heads()" = "builtin_immutable_heads() | '
        "remote_bookmarks(exact:'release'\"\n"
    )
    monkeypatch.setenv("JJ_CONFIG", str(broken_config))

    path = str(jj_colocated_repo_path)

    with pytest.raises(exceptions.Error) as excinfo:
        Jujutsu(path)
    assert "your `jj` config may be broken" in str(
        excinfo.value
    ), "A broken `jj` config should surface the failing `jj` command."
    assert "Config error" in str(
        excinfo.value
    ), "The underlying `jj` config error should be included in the message."

    # `probe_repo` should propagate the `Error` rather than swallow it.
    with pytest.raises(exceptions.Error):
        detect_repository.probe_repo(path)


def test_jj_without_git_backend(tmp_path):
    (tmp_path / ".jj").mkdir()

    def jj_output(command, **kwargs):
        if command == ["jj", "version"]:
            return "jj 0.42.0"
        if command == ["jj", "util", "backend", "name"]:
            return "simple"
        raise exceptions.CommandError("command 'jj' failed to complete successfully")

    with mock.patch("mozphab.jujutsu.check_output_text", side_effect=jj_output):
        with pytest.raises(exceptions.Error, match="Git backend is not being used"):
            Jujutsu(str(tmp_path))


def test_jj_backend_not_looked_up(jj_colocated_repo_path):
    with mock.patch(
        "mozphab.jujutsu.check_output_text", wraps=check_output_text
    ) as m_check_output_text:
        Jujutsu(str(jj_colocated_repo_path))

    assert ["jj", "util", "backend", "name"] not in [
        call.args[0] for call in m_check_output_text.call_args_list
    ], "The backend should only be looked up when `jj git root` fails."


def test_jj_invalid_email_error(monkeypatch, jj_colocated_repo_path, tmp_path):
    """Reporting an invalid `jj` email should not raise `AttributeError`."""
    config = tmp_path / "invalid-email.toml"
    config.write_text('[user]\nemail = "not-an-email"\nname = "moz-phab tests"\n')
    monkeypatch.setenv("JJ_CONFIG", str(config))

    repo = Jujutsu(str(jj_colocated_repo_path))

    with pytest.raises(exceptions.Error) as excinfo:
        repo.before_submit()

    assert "not-an-email" in str(
        excinfo.value
    ), "The invalid email should be quoted in the error message."


def test_fail_find_repo():
    path = "/non/existing/path"
    assert detect_repository.find_repo_root(path) is None


@mock.patch("mozphab.detect_repository.Mercurial")
@mock.patch("mozphab.detect_repository.Git")
@mock.patch("mozphab.detect_repository.Jujutsu")
def test_probe_repo(m_jj, m_git, m_hg):
    m_hg.return_value = "HG"

    assert "HG" == detect_repository.probe_repo("path")

    m_hg.side_effect = ValueError

    m_jj.return_value = "JJ"
    assert "JJ" == detect_repository.probe_repo("path")

    m_git.return_value = "GIT"
    assert "GIT" == detect_repository.probe_repo("path", avoid_jj=True)

    m_jj.side_effect = ValueError
    assert "GIT" == detect_repository.probe_repo("path")

    m_git.side_effect = ValueError
    assert detect_repository.probe_repo("path") is None


@mock.patch("mozphab.detect_repository.probe_repo")
def test_open_repository(m_probe):
    # TODO test walking the path
    repo = None

    def probe_repo(*_args, **_kwargs):
        return repo

    m_probe.side_effect = probe_repo
    options = RepositoryOptions(path="some path")

    with pytest.raises(exceptions.Error):
        detect_repository.open_repository(options)

    repo = mock.MagicMock()
    assert repo == detect_repository.open_repository(options)
    m_probe.assert_called_with("some path", avoid_jj=False, options=options)
    repo.configure.assert_called_once_with()


def test_parse_config():
    res = helpers.parse_config(
        ["key=value 1", "key2 = value2 ", "key3=", "key4=one=two=three"]
    )
    assert res == {
        "key": "value 1",
        "key2": "value2",
        "key3": "",
        "key4": "one=two=three",
    }


def test_parse_config_key_only():
    assert helpers.parse_config(["key"]) == {}


def test_parse_config_with_filter():
    def _filter(name, value):
        if name != "out":
            return True

    res = helpers.parse_config(["imin=I'm in", "out=not here"], _filter)
    assert res == {"imin": "I'm in"}


@mock.patch("os.path.expanduser")
@mock.patch("os.path.join")
@mock.patch("os.path.isfile")
@mock.patch("os.stat")
@mock.patch("os.chmod")
@mock.patch("os.getenv")
def test_get_arcrc_path(m_getenv, m_chmod, m_stat, m_isfile, m_join, m_expand):
    arcrc = helpers.get_arcrc_path

    m_expand.return_value = "arcrc file"
    m_isfile.return_value = False
    arcrc()
    m_chmod.assert_not_called()

    class Stat:
        st_mode = 0o100600

    stat = Stat()
    m_stat.return_value = stat
    m_isfile.return_value = True

    m_chmod.reset_mock()
    arcrc()
    m_chmod.assert_not_called()

    m_chmod.reset_mock()
    m_getenv.reset_mock()
    m_join.reset_mock()
    m_getenv.side_effect = ("/app_data",)
    stat.st_mode = 0o100640
    arcrc()
    if environment.IS_WINDOWS:
        m_getenv.assert_called_once_with("APPDATA", "")
        m_join.assert_called_once_with("/app_data", ".arcrc")
    else:
        m_chmod.assert_called_once_with("arcrc file", 0o600)


def test_short_node():
    assert (
        helpers.short_node("b016b6080ff9fa6d9ac459950e24bdcdaa939be0") == "b016b6080ff9"
    )
    assert (
        helpers.short_node("this-is-not-a-sha-this-is-not-a-sha-test")
        == "this-is-not-a-sha-this-is-not-a-sha-test"
    )
    assert helpers.short_node("b016b6080ff9") == "b016b6080ff9"
    assert helpers.short_node("b016b60") == "b016b60"
    assert helpers.short_node("mozilla-central") == "mozilla-central"


def test_format_as_git_patch():
    diff = "diff --git a/X b/X\n--- a/X\n+++ b/X\n@@ -1 +1 @@\n-a\n+b\n"
    body = "title\n\nsummary line\n\nDifferential Revision: http://example.test/D1"

    assert helpers.format_as_git_patch(
        diff, body, "user <author@example.com>", 1547806078
    ) == (
        "From 0000000000000000000000000000000000000000 Mon Sep 17 00:00:00 2001\n"
        "From: user <author@example.com>\n"
        "Date: Fri, 18 Jan 2019 10:07:58 -0000\n"
        "Subject: [PATCH] title\n"
        "\n"
        "summary line\n"
        "\n"
        "Differential Revision: http://example.test/D1\n"
        "\n"
        "---\n" + diff
    ), "The patch should carry the author, date and full commit message."

    assert helpers.format_as_git_patch(diff, "title", None, None) == (
        "From 0000000000000000000000000000000000000000 Mon Sep 17 00:00:00 2001\n"
        "Subject: [PATCH] title\n"
        "\n"
        "---\n" + diff
    ), "An unknown author and date should be left out, as should an empty body."


def test_temporary_file_unicode():
    message = "ćwikła"
    with helpers.temporary_file(message) as fname:
        with Path(fname).open(encoding="utf-8") as f:
            assert f.readline() == message


@pytest.mark.parametrize("prefix", ("+", "-", " "))
@pytest.mark.parametrize("linesep", ("\n", "\r\n"))
class TestCreateHunkLines:
    def test_create_hunk_lines_empty_body_do_not_check_eof(self, prefix, linesep):
        """Expect no lines when provided a completely empty file."""
        lines, eof_has_no_new_line = helpers.create_hunk_lines(
            body="", prefix=prefix, check_eof=False
        )
        assert lines == []
        assert eof_has_no_new_line is None

    def test_create_hunk_lines_empty_body_check_eof(self, prefix, linesep):
        """Expect "no newline message" when provided a completely empty file."""
        lines, eof_had_no_newline = helpers.create_hunk_lines(
            body="", prefix=prefix, check_eof=True
        )
        if prefix != "+":
            assert lines == [
                "\\ No newline at end of file\n",
            ]
            assert eof_had_no_newline
        else:
            assert lines == []
            assert eof_had_no_newline is None

    def test_create_hunk_lines_empty_line_do_not_check_eof(self, prefix, linesep):
        """Expect a prefixed line to be returned and the EOF check to not proceed.

        NOTE: Though this functionality is currently implemented, it does not match
        what Mercurial does with new, empty files that do not have any content. In those
        cases, Mercurial does not provide any hunks at all regardless if a newline
        characters exists or does not exist at the end of the file.
        """
        lines, eof_has_no_new_line = helpers.create_hunk_lines(
            body=f"{linesep}", prefix=prefix, check_eof=False
        )
        assert lines == [f"{prefix}{linesep}"]
        assert eof_has_no_new_line is None

    def test_create_hunk_lines_empty_line_check_eof(self, prefix, linesep):
        """Expect a prefixed line to be returned, and the EOF check to pass.

        NOTE: Though this functionality is currently implemented, it does not match
        what Mercurial does with new, empty files that do not have any content. In those
        cases, Mercurial does not provide any hunks at all regardless if a newline
        characters exists or does not exist at the end of the file.
        """
        lines, eof_had_no_newline = helpers.create_hunk_lines(
            body=f"{linesep}", prefix=prefix, check_eof=True
        )
        assert lines == [f"{prefix}{linesep}"]
        assert not eof_had_no_newline

    def test_create_hunk_lines_no_newline_eof_do_not_check_eof(self, prefix, linesep):
        """Expect a list of two lines, the last line having no line separator."""
        lines, eof_had_no_newline = helpers.create_hunk_lines(
            body=f"hello{linesep}world", prefix=prefix, check_eof=False
        )
        assert lines == [
            f"{prefix}hello{linesep}",
            f"{prefix}world",
        ]
        assert eof_had_no_newline is None

    def test_create_hunk_lines_no_newline_eof_check_eof(self, prefix, linesep):
        """Expect a list of three lines, all having line separators.

        NOTE: The last message is appended as an extra line, to match with what
        Mercurial outputs when showing diffs.
        """
        lines, eof_had_no_newline = helpers.create_hunk_lines(
            body=f"hello{linesep}world", prefix=prefix, check_eof=True
        )
        assert lines == [
            f"{prefix}hello{linesep}",
            f"{prefix}world\n",
            "\\ No newline at end of file\n",
        ]
        assert eof_had_no_newline

    def test_create_hunk_lines_disallowed_prefix(self, prefix, linesep):
        """Expect an exception to be raised when a disallowed prefix is provided."""
        with pytest.raises(ValueError):
            helpers.create_hunk_lines("hello world", "*")


class TestSplitLines:
    """Tests the `helpers.split_lines` method.

    The tests here are meant to illustrate the functionality of `helpers.split_lines`
    method, as there are a few special cases (most notably when an input string begins
    or ends with a newline character.) The tests cover POSIX and DOS style line
    terminators, as well as when an input contains a combination of both."""

    def test_empty_body(self):
        """Expect a single, empty string entry when given an empty body."""
        body = ""
        expected = [""]
        actual = helpers.split_lines(body)
        assert actual == expected

    def test_single_line_no_eof_linesep(self):
        """Expect a single string entry when provided with a string with no newlines."""
        body = "line1"
        expected = ["line1"]
        actual = helpers.split_lines(body)
        assert actual == expected

    def test_two_lines_no_eof_linesep_posix(self):
        """Expect a list of lines and newline characters when given multiple lines."""
        body = "line1\nline2"
        expected = ["line1", "\n", "line2"]
        actual = helpers.split_lines(body)
        assert actual == expected

    def test_two_lines_eof_linesep_posix(self):
        """Expect last entry to be empty string when input is newline terminated."""
        body = "line1\nline2\n"
        expected = ["line1", "\n", "line2", "\n", ""]
        actual = helpers.split_lines(body)
        assert actual == expected

    def test_two_lines_no_eof_linesep_dos(self):
        """Test two lines without EOF CRLF."""
        body = "line1\r\nline2"
        expected = ["line1", "\r\n", "line2"]
        actual = helpers.split_lines(body)
        assert actual == expected

    def test_two_lines_eof_linesep_dos(self):
        """Test two lines with CRLF line terminators. Last entry should be empty."""
        body = "line1\r\nline2\r\n"
        expected = ["line1", "\r\n", "line2", "\r\n", ""]
        actual = helpers.split_lines(body)
        assert actual == expected

    def test_three_lines_mix_linesep_no_eof_linesep(self):
        """Test a mix of dos and posix line separators. Result should include both."""
        body = "line1\r\nline2\nline3"
        expected = ["line1", "\r\n", "line2", "\n", "line3"]
        actual = helpers.split_lines(body)
        assert actual == expected

    def test_three_lines_mix_linesep_eof_linesep(self):
        """Test a mix of line separators with EOF CRLF. Last entry should be empty."""
        body = "line1\r\nline2\nline3\r\n"
        expected = ["line1", "\r\n", "line2", "\n", "line3", "\r\n", ""]
        actual = helpers.split_lines(body)
        assert actual == expected

    def test_three_newline_characters(self):
        """Test three empty lines. First and last entries should be empty."""
        body = "\n\n\n"
        expected = ["", "\n", "", "\n", "", "\n", ""]
        actual = helpers.split_lines(body)
        assert actual == expected

        body = "\n\r\n\n"
        expected = ["", "\n", "", "\r\n", "", "\n", ""]
        actual = helpers.split_lines(body)
        assert actual == expected

        body = "\r\n\r\n\r\n"
        expected = ["", "\r\n", "", "\r\n", "", "\r\n", ""]
        actual = helpers.split_lines(body)
        assert actual == expected

    def test_one_line_followed_by_newline_characters(self):
        """Test one line followed by newlines. Last entry should be empty."""
        body = "line1\n\n\n"
        expected = ["line1", "\n", "", "\n", "", "\n", ""]
        actual = helpers.split_lines(body)
        assert actual == expected

    def test_form_feed_character_mixed_in(self):
        """Test handling of form feed character."""
        body = "line1\nline2\fstill on line2\nline3\n"
        expected = ["line1", "\n", "line2\fstill on line2", "\n", "line3", "\n", ""]
        actual = helpers.split_lines(body)
        assert actual == expected


class TestJoinLineseps:
    def test_empty_list(self):
        """Empty list of lines should return empty list."""
        lines = []
        expected = []
        actual = helpers.join_lineseps(lines)
        assert expected == actual

    def test_one_line(self):
        """A list with a single entry should return the same entry back."""
        lines = ["line1"]
        expected = ["line1"]
        actual = helpers.join_lineseps(lines)
        assert expected == actual

    def test_one_line_with_newline(self):
        """A list of two entries should return one entry with the joined string."""
        lines = ["line1", "\n"]
        expected = ["line1\n"]
        actual = helpers.join_lineseps(lines)
        assert expected == actual

    def test_two_lines_no_eof_newline(self):
        """A list of three entries should return the first two joined and the last."""
        lines = ["line1", "\n", "line2"]
        expected = ["line1\n", "line2"]
        actual = helpers.join_lineseps(lines)
        assert expected == actual

    def test_two_lines_with_eof_newline(self):
        """A list of four entries should return a list of two joined strings."""
        lines = ["line1", "\n", "line2", "\n"]
        expected = ["line1\n", "line2\n"]
        actual = helpers.join_lineseps(lines)
        assert expected == actual

    def test_two_empty_lines(self):
        """A list of four entries should return a list of two joined strings.

        This test is basically the same test as above, but added to illustrate the usage
        of this method to join empty lines.
        """
        lines = ["", "\n", "", "\n"]
        expected = ["\n", "\n"]
        actual = helpers.join_lineseps(lines)
        assert expected == actual

    def test_form_feed_character(self):
        """Form feed character should be treated like any other character."""
        lines = ["line1", "\n", "line2\fstill on line2"]
        expected = ["line1\n", "line2\fstill on line2"]
        actual = helpers.join_lineseps(lines)
        assert expected == actual


def test_augment_commits_from_body():
    # The actual parsing is tested in test_commit_parsing; this tests that the commits
    # structure is updated correctly.

    commits = [
        Commit(
            title="Bug 1 - test r?reviewer",
            body="Differential Revision: https://example.com/D101",
        ),
        Commit(
            title="WIP: Bug 2 - blah r=blocker!",
            body="Differential Revision: https://example.com/D102",
        ),
    ]
    helpers.augment_commits_from_body(commits)
    helpers.update_commit_title_previews(commits)

    assert commits[0].rev_id == 101
    assert commits[0].bug_id == "1"
    assert commits[0].bug_id_orig == "1"
    assert commits[0].reviewers["request"] == ["reviewer"]
    assert commits[0].reviewers["granted"] == []
    assert commits[0].title_preview == "Bug 1 - test r?reviewer"
    assert not commits[0].wip

    assert commits[1].rev_id == 102
    assert commits[1].bug_id == "2"
    assert commits[1].bug_id_orig == "2"
    assert commits[1].reviewers["request"] == []
    assert commits[1].reviewers["granted"] == ["blocker!"]
    assert commits[1].title_preview == "WIP: Bug 2 - blah r=blocker!"
    assert commits[1].wip


def test_strip_dontbuild():
    assert helpers.strip_dontbuild("bug 1: fix something r=reviewer") == (
        "bug 1: fix something r=reviewer"
    ), "No DONTBUILD flag should return the text unchanged."

    assert helpers.strip_dontbuild("bug 1: fix r=reviewer DONTBUILD") == (
        "bug 1: fix r=reviewer"
    ), "DONTBUILD at end of title should be stripped."

    assert helpers.strip_dontbuild("bug 1: fix r=reviewer (DONTBUILD)") == (
        "bug 1: fix r=reviewer"
    ), "DONTBUILD in parentheses should be stripped."

    assert helpers.strip_dontbuild("bug 1: fix r=reviewer DONTBUILD (NPOTB)") == (
        "bug 1: fix r=reviewer"
    ), "DONTBUILD with NPOTB qualifier should be stripped."

    assert (
        helpers.strip_dontbuild("DONTBUILD") == ""
    ), "DONTBUILD as only content should return empty string."

    assert (
        helpers.strip_dontbuild("(DONTBUILD)") == ""
    ), "Parenthesized DONTBUILD as only content should return empty string."


def test_move_drev_to_original():
    # Ensure the arguments are returned as-is when `rev_id` is `None`.
    assert helpers.move_drev_to_original("blah", None) == (
        "blah",
        None,
    ), "Passing `None` for `rev_id` should return the arguments."

    # Ensure `Differential Revision` is moved to `Original` and `rev_id` is wiped.
    commit_message = (
        "bug 1: title r?reviewer\n\nDifferential Revision: http://phabricator.test/D1"
    )
    expected = (
        "bug 1: title r?reviewer\n\nOriginal Revision: http://phabricator.test/D1"
    )
    message, rev_id = helpers.move_drev_to_original(commit_message, 1)
    assert (
        message == expected
    ), "`Differential Revision` not re-written to `Original Revision` on uplift."
    assert rev_id is None, "`rev_id` not returned as `None` for new uplift."

    # If `Original` and `Differential` are in the commit message, then a previously
    # uplifted commit is being uplifted to a new repo. This function isn't called when
    # updating an existing revision.
    commit_message = (
        "bug 1: title r?reviewer\n"
        "\n"
        "Original Revision: http://phabricator.test/D1"
        "\n"
        "Differential Revision: http://phabricator.test/D2"
    )
    message, rev_id = helpers.move_drev_to_original(commit_message, 2)
    assert (
        message == expected
    ), "`Original Revision` should be kept and `Differential Revision` cleared."
    assert rev_id is None, "`rev_id` should be `None` for new uplift."


def test_validate_email():
    invalid_email = "Test User"
    valid_email = "test@mozilla.com"

    assert not helpers.is_valid_email(invalid_email)
    assert helpers.is_valid_email(valid_email)
