# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

import dataclasses
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from unittest import mock

import pytest
from glean import testing

# NOTE: Set the environment variables before importing any of mozphab modules.
os.environ["MOZPHAB_NO_USER_CONFIG"] = "1"

from mozphab import (
    conduit as conduit_module,
)
from mozphab import (
    config as config_module,
)
from mozphab import (
    environment,
    mozphab,
    repository,
    user,
)
from mozphab.git import Git
from mozphab.logger import logger
from mozphab.mercurial import Mercurial
from mozphab.models import RemoteDiff, Revision
from mozphab.session import RepoSession, Session

environment.SHOW_SPINNER = False
environment.HTTP_ALLOWED = True


def make_session(
    user_data: user.UserData | None = None,
    config: config_module.Config | None = None,
) -> Session:
    """Return the `Session` `main` runs a command without a repository with."""
    return Session(
        config=config or config_module.Config(should_access_file=False),
        user_data=user_data or user.UserData(),
        conduit=conduit_module.ConduitAPI(),
    )


def repo_session(
    repo: repository.Repository,
    user_data: user.UserData | None = None,
    conduit: conduit_module.ConduitAPI | None = None,
    config: config_module.Config | None = None,
) -> RepoSession:
    """Return the `RepoSession` `main` runs a command against `repo` with.

    Like `main`, the session uses the repository's conduit unless given one.
    Mocked repositories don't have a real conduit, so they get a new one.
    """
    if conduit is None:
        repo_conduit = getattr(repo, "conduit", None)
        conduit = (
            repo_conduit
            if isinstance(repo_conduit, conduit_module.ConduitAPI)
            else conduit_module.ConduitAPI()
        )
    return RepoSession(
        config=config or config_module.Config(should_access_file=False),
        user_data=user_data or user.UserData(),
        conduit=conduit,
        repo=repo,
    )


def create_temp_fn(*filenames):
    m_temp_fn = mock.Mock()
    if len(filenames) > 1:
        m_temp_fn.__enter__ = mock.Mock(side_effect=filenames)
    else:
        m_temp_fn.__enter__ = mock.Mock(return_value=filenames[0])
    m_temp_fn.__exit__ = mock.Mock(return_value=None)
    return m_temp_fn


def search_diff(diff=1, phid="PHID-DIFF-1", node="aaa000aaa000", message=""):
    return {
        "id": diff,
        "phid": phid,
        "attachments": {
            "commits": {"commits": [{"identifier": node, "message": message}]}
        },
    }


def search_rev(
    rev=1,
    phid="PHID-DREV-1",
    title="Title",
    bug="1",
    status="needs-review",
    closed=False,
    author="PHID-USER-1",
    diff="PHID-DIFF-1",
    repo="PHID-REPO-1",
    reviewers=None,
    is_draft=False,
    test_plan="",
):
    reviewers = reviewers or []
    reviewer_entries = [
        reviewer if isinstance(reviewer, dict) else {"reviewerPHID": reviewer}
        for reviewer in reviewers
    ]
    return {
        "id": rev,
        "phid": phid,
        "fields": {
            "title": title,
            "bugzilla.bug-id": bug,
            "status": {"value": status, "closed": closed},
            "authorPHID": author,
            "diffPHID": diff,
            "repositoryPHID": repo,
            "isDraft": is_draft,
            "testPlan": test_plan,
        },
        "attachments": {"reviewers": {"reviewers": reviewer_entries}},
    }


def search_remote_diff(**kwargs) -> RemoteDiff:
    """Return the `RemoteDiff` parsed from `search_diff(**kwargs)`."""
    return RemoteDiff.from_conduit(search_diff(**kwargs))


def search_revision(**kwargs) -> Revision:
    """Return the `Revision` parsed from `search_rev(**kwargs)`."""
    return Revision.from_conduit(search_rev(**kwargs))


def conduit_responses(responses):
    """Build a `call_conduit` side effect that answers by method name.

    `responses` maps each Conduit method to the list of responses it returns,
    in call order. Unlike an ordered tuple of responses, this stays correct
    when independent calls run concurrently, such as the revision and
    reviewer lookups in `validate_commit_stack`.
    """
    remaining = {method: list(values) for method, values in responses.items()}

    def side_effect(method, *_args, **_kwargs):
        if not remaining.get(method):
            raise AssertionError(f"unexpected call to {method}")
        return remaining[method].pop(0)

    return side_effect


def assert_attributes(hunk, expected):
    for name, value in expected.items():
        if hunk.__getattribute__(name) != value:
            raise AssertionError(
                "%s: expected '%s', got '%s'"
                % (name, value, hunk.__getattribute__(name))
            )


@pytest.fixture
def posix_linesep():
    """POSIX line separator (i.e. newline character)."""
    return "\n"


@pytest.fixture
def hg_sha():
    def ret():
        return hg_out("id", "-i").rstrip("\n")

    return ret


@pytest.fixture
def git_sha():
    def ret():
        return git_out("log", "--format=%H", "-1").rstrip("\n")

    return ret


@pytest.fixture
def init_sha(in_process, git_repo_path, git_sha):
    return git_sha()


@pytest.fixture
def conduit():
    """Return a `ConduitAPI` with no repository, as `main` builds it."""
    return conduit_module.ConduitAPI()


@pytest.fixture()
def repo_phab_url():
    with mock.patch("mozphab.repository.Repository._phab_url") as xmock:
        xmock.return_value = "http://phab.test"
        yield xmock


@pytest.fixture
def data_file():
    return Path(__file__).parent / "data" / "img.png"


@pytest.fixture
@mock.patch("mozphab.gitcommand.GitCommand.output_text")
@mock.patch("mozphab.git.Git._get_current_head")
@mock.patch("mozphab.repository.os.path")
@mock.patch("mozphab.helpers.which")
@mock.patch("mozphab.repository.read_json_field")
def git(
    m_read_json_field,
    m_which,
    m_os_path,
    m_git_get_current_head,
    m_git_git_out,
    repo_phab_url,
    conduit,
):
    m_read_json_field.return_value = "TEST"
    m_os_path.join = os.path.join
    m_os_path.exists.return_value = True
    m_which.return_value = True
    m_os_path.isfile.return_value = False
    m_git_git_out.side_effect = ("git version 2.25.0",)
    m_git_get_current_head.return_value = "branch"
    git = Git("x", conduit=conduit)
    git.cached_phab_vcs = "git"
    git.cached_phab_repo = {
        "fields": {
            "defaultBranch": "beta",
            "shortName": "firefox-beta",
            "vcs": "git",
        }
    }
    return git


@pytest.fixture
@mock.patch("mozphab.repository.os.chdir")
@mock.patch("mozphab.mercurial.Mercurial.repository")
@mock.patch("mozphab.repository.os.path")
@mock.patch("mozphab.helpers.which")
@mock.patch("mozphab.repository.read_json_field")
@mock.patch("mozphab.mercurial.hglib.open")
def hg(
    m_hglib_open,
    m_read_json_field,
    m_which,
    m_os_path,
    m_repository,
    m_os_chdir,
    safe_environ,
    repo_phab_url,
    conduit,
):
    m_read_json_field.return_value = "TEST"
    m_os_path.join = os.path.join
    m_os_path.exists.return_value = True
    m_which.return_value = True
    m_os_path.isfile.return_value = False
    m_repository.version = 4, 7, 1, "bleh"
    m_os_chdir.return_value = True
    hg = Mercurial("x", conduit=conduit)
    hg.use_evolve = True
    hg.has_mq = False
    hg.cached_phab_vcs = "hg"
    hg.cached_phab_repo = {
        "fields": {
            "defaultBranch": "default",
            "shortName": "beta",
            "vcs": "hg",
        }
    }
    return hg


def hg_out(*args):
    args = ["hg"] + list(args)
    return subprocess.check_output(args, universal_newlines=True, encoding="utf-8")


def write_text(filename, content, **kwargs):
    # Always write LF delimited text
    with io.open(filename, "w", newline="\n", **kwargs) as f:
        f.write(content)


def find_script_path(name):
    """Return the fully qualified path to an executable.

    Executables installed into the current virtualenv are preferred.
    """
    bin_path = Path(sys.executable).parent
    if sys.platform == "win32":
        name = "%s.exe" % name
    filename = bin_path / name
    if filename.exists():
        return str(filename)
    # Check system path
    if shutil.which(name):
        return name
    raise Exception("Failed to find script: %s" % filename)


@pytest.fixture
def hg_repo_path(monkeypatch, tmp_path):
    """Build a usable HG repository. Return the pathlib.Path to the repo."""
    phabricator_uri = "http://example.test"
    repo_path = tmp_path / "hg-repo"
    repo_path.mkdir()
    monkeypatch.chdir(str(repo_path))
    arcconfig = repo_path / ".arcconfig"
    arcconfig.write_text(json.dumps({"phabricator.uri": phabricator_uri}))
    hg_out("init")
    hg_out("add")
    hg_out("commit", "-m", "init")
    # graphshorten changes `log --graph` output, force to false
    with open(".hg/hgrc", "a") as f:
        f.write("\n[experimental]\ngraphshorten = false\n")
    return repo_path


@pytest.fixture
def fresh_global_config(tmp_path):
    """Overrides global ~/.gitconfig.

    Creates a tiny gitconfig file in the temp repo and sets it as the $HOME
    """
    original_env = os.environ.copy()
    env = os.environ
    env["HOME"] = str(tmp_path)
    with open("{}/.gitconfig".format(tmp_path), "w") as f:
        f.write("[user]\n\tname = Developer\n\temail = developer@mozilla.com\n")
    with open("{}/.hgrc".format(tmp_path), "w") as f:
        f.write(
            "[ui]\nusername = Developer <developer@mozilla.com>\n"
            "[extensions]\nevolve =\n"
        )
    yield
    os.environ.clear()
    os.environ.update(original_env)


def git_out(*args):
    env = os.environ.copy()
    args = [
        "git",
        "-c",
        "i18n.logOutputEncoding=UTF-8",
        "-c",
        "i18n.commitEncoding=UTF-8",
    ] + list(args)
    env["DEBUG"] = "1"
    return subprocess.check_output(
        args, env=env, universal_newlines=True, encoding="utf-8"
    )


def jj_out(*args):
    env = os.environ.copy()
    args = ["jj", "--debug"] + list(args)
    return subprocess.check_output(
        args, env=env, universal_newlines=True, encoding="utf-8"
    )


@pytest.fixture
def git_repo_path(monkeypatch, tmp_path):
    """Build a usable Git repository. Return the pathlib.Path to the repo."""
    phabricator_uri = "http://example.test"
    repo_path = tmp_path / "git-repo"
    repo_path.mkdir()
    monkeypatch.chdir(str(repo_path))
    arcconfig = repo_path / ".arcconfig"
    arcconfig.write_text(json.dumps({"phabricator.uri": phabricator_uri}))

    # Use --initial-branch where available to avoid an unnecessary warning
    m = re.search(r"(\d+\.\d+)\.\d+", git_out("version"))
    if m and float(m[1]) >= 2.28:
        git_out("init", "--initial-branch", "main")
    else:
        git_out("init")

    git_out("add", ".")
    git_out("commit", "--message", "initial commit")
    return repo_path


@pytest.fixture
def jj_colocated_repo_path(monkeypatch, tmp_path):
    """Build a usable Jujutsu repository. Return the pathlib.Path to the repo."""
    phabricator_uri = "http://example.test"
    repo_path = tmp_path / "jj-repo"
    repo_path.mkdir()
    monkeypatch.chdir(str(repo_path))
    arcconfig = repo_path / ".arcconfig"
    arcconfig.write_text(json.dumps({"phabricator.uri": phabricator_uri}))

    jj_out("git", "init", "--colocate")
    jj_out("commit", "--message", "initial commit")
    return repo_path


@pytest.fixture
def safe_environ(monkeypatch):
    # Make sure we preserve the system defaults.
    monkeypatch.setattr(os, "environ", os.environ.copy())
    # Disable logging to keep the testrunner output clean
    monkeypatch.setattr(mozphab, "init_logging", mock.MagicMock())


@pytest.fixture
def config():
    """Return a config read from a temporary file, for tests to pass to `main`."""
    with tempfile.NamedTemporaryFile() as temp:
        test_config = config_module.Config(filename=Path(temp.name))
        # Never let tests open a real browser window.
        test_config.open_browser = False
        return test_config


@pytest.fixture
def in_process(monkeypatch, safe_environ, request, user_data):
    """Set up an environment to run moz-phab within the current process."""
    # Defensive: even if a test forces `--open-browser`, never actually open one.
    monkeypatch.setattr("webbrowser.open", mock.Mock(return_value=False))
    # Make sure other tests didn't leak and mess up the module-level
    # global variables :/
    monkeypatch.setattr(environment, "DEBUG", True)
    monkeypatch.setattr(environment, "HAS_ANSI", False)
    # Constructing the Mercurial() object modifies os.environ for all tests.
    # Disable update checking.  It modifies the program on disk which we do /not/ want
    # to do during a test run.
    monkeypatch.setattr(mozphab, "check_for_updates", mock.Mock(return_value=None))

    # Disable calls to sys.exit() at the end of the script.  Re-raise errors instead
    # to make test debugging easier.
    def reraise(*args, **kwargs):
        raise

    monkeypatch.setattr(sys, "exit", reraise)

    # Pretend the review queue is empty, so the post-submit reminder doesn't add
    # a conduit call to the sequences the tests below expect.
    monkeypatch.setattr(
        conduit_module.ConduitAPI,
        "get_pending_reviews",
        mock.Mock(return_value=(0, False)),
    )

    collected_user_info = {
        "user_code": str(uuid.uuid4()),
        "is_employee": True,
        "installation_id": str(uuid.uuid4()),
        "last_check": time.time(),
    }
    user_data.update_from_dict(collected_user_info)

    # Allow to define the check_call_by_line function in the testing module
    def check_call_by_line_static(*args, **kwargs):
        return ["Revision URI: http://example.test/D123"]

    def call_conduit_static(self, *args):
        # Return alice as the only valid reviewer name from Phabricator.
        # See https://phabricator.services.mozilla.com/api/user.search
        return [{"userName": "alice"}]

    call_conduit = getattr(request.module, "call_conduit", call_conduit_static)
    monkeypatch.setattr(conduit_module.ConduitAPI, "call", call_conduit)

    def read_json_field_local(self, *args):
        if args[0][0] == "phabricator.uri":
            return "http://example.test"
        elif args[0][0] == "repository.callsign":
            return "TEST"

    read_json_field = getattr(request.module, "read_json_field", read_json_field_local)
    monkeypatch.setattr(repository, "read_json_field", read_json_field)


@pytest.fixture(autouse=True)
def user_data(monkeypatch, tmp_path):
    """The empty `UserData` every test gets, in place of the developer's own.

    `main` is the only caller of `load_user_data`, so patching it hands this
    object to anything running a command.
    """
    user_info_file = tmp_path / "user_info.json"
    monkeypatch.setattr(user, "USER_INFO_FILE", user_info_file)
    user_data = user.UserData(path=user_info_file)
    monkeypatch.setattr(mozphab, "load_user_data", lambda: user_data)
    return user_data


@pytest.fixture(name="reset_glean", scope="function", autouse=True)
def fixture_reset_glean():
    testing.reset_glean(application_id="mozphab", application_version="0.1.86")


@pytest.fixture(autouse=True)
def restore_logging():
    """Restore the global `moz-phab` logger state after each test.

    `mozphab.main` mutates the shared logger as a side effect (for example
    `patch --raw` and `list --format json` raise the stdout handler's level to
    `ERROR` via `disable_stdout_logging`). Without this guard those changes leak
    across the session and can break `caplog`/`assertLogs` assertions in later,
    unrelated tests.
    """
    original_level = logger.level
    original_handlers = logger.handlers.copy()
    original_handler_levels = {handler: handler.level for handler in original_handlers}
    try:
        yield
    finally:
        logger.setLevel(original_level)
        logger.handlers = original_handlers
        for handler, level in original_handler_levels.items():
            handler.setLevel(level)


@pytest.fixture(autouse=True)
def mock_load_api_token(monkeypatch, request):
    if "no_mock_token" not in request.keywords:
        monkeypatch.setattr("mozphab.conduit.ConduitAPI.load_api_token", mock.MagicMock)


def with_stack_graph(rev: Revision, stack_graph: dict[str, list[str]]) -> Revision:
    """Return a copy of the revision with `stack_graph` as its stack graph."""
    return dataclasses.replace(rev, stack_graph=stack_graph)
