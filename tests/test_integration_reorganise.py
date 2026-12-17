# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

from unittest import mock

import pytest

from mozphab import exceptions, mozphab

from .conftest import git_out, hg_out

call_conduit = mock.Mock()


def test_no_need_to_reorganise(in_process, config, git_repo_path, init_sha):
    # One commit
    call_conduit.side_effect = (
        {},  # ping
        # differential.revision.search
        # Revision is not related to any other revision. There is no stack.
        {
            "data": [
                {
                    "phid": "PHID-1",
                    "id": 1,
                    "fields": {
                        "stackGraph": {"PHID-1": []},
                        "status": {"value": "needs-review"},
                    },
                }
            ]
        },
    )

    f = git_repo_path / "X"
    f.write_text("A")
    git_out("add", ".")
    msgfile = git_repo_path / "msg"
    msgfile.write_text(
        """\
Bug 1: A r?alice

Differential Revision: http://example.test/D1
"""
    )
    git_out("commit", "--file", "msg")
    # Should succeed when no reorganization is needed
    mozphab.main(["reorg", "--yes", init_sha], config, is_development=True)

    # Stack of commits
    call_conduit.side_effect = (
        {
            "data": [
                {
                    "phid": "PHID-1",
                    "id": 1,
                    "fields": {
                        "stackGraph": {"PHID-2": ["PHID-1"], "PHID-1": []},
                        "status": {"value": "needs-review"},
                    },
                },
                {
                    "phid": "PHID-2",
                    "id": 2,
                    "fields": {
                        "stackGraph": {"PHID-2": ["PHID-1"], "PHID-1": []},
                        "status": {"value": "needs-review"},
                    },
                },
            ]
        },
    )

    f.write_text("B")
    msgfile = git_repo_path / "msg"
    msgfile.write_text(
        """\
Bug 1: B r?alice

Differential Revision: http://example.test/D2
"""
    )
    git_out("commit", "-a", "--file", "msg")

    # Should also succeed when stack is already correctly organized
    mozphab.main(["reorg", "--yes", init_sha], config, is_development=True)


def test_new_separate_revisions_to_stack(in_process, config, git_repo_path, init_sha):
    call_conduit.side_effect = (
        # ping
        {},
        # search revisions
        {
            "data": [
                {
                    "phid": "PHID-1",
                    "id": 1,
                    "fields": {
                        "stackGraph": {"PHID-1": []},
                        "status": {"value": "needs-review"},
                    },
                },
                {
                    "phid": "PHID-2",
                    "id": 2,
                    "fields": {
                        "stackGraph": {"PHID-2": []},
                        "status": {"value": "needs-review"},
                    },
                },
            ]
        },
        # differential.revision.edit
        {"data": [{"phid": "PHID-1", "id": 1}]},
    )

    f = git_repo_path / "X"
    f.write_text("A")
    git_out("add", ".")
    msgfile = git_repo_path / "msg"
    msgfile.write_text(
        """\
Bug 1: A r?alice

Differential Revision: http://example.test/D1
"""
    )
    git_out("commit", "--file", "msg")
    f.write_text("B")
    msgfile = git_repo_path / "msg"
    msgfile.write_text(
        """\
Bug 1: B r?alice

Differential Revision: http://example.test/D2
"""
    )
    git_out("commit", "-a", "--file", "msg")
    mozphab.main(["reorg", "--yes", init_sha], config, is_development=True)
    assert (
        mock.call(
            "differential.revision.edit",
            {
                "objectIdentifier": "PHID-1",
                "transactions": [{"type": "children.set", "value": ["PHID-2"]}],
            },
        )
        in call_conduit.call_args_list
    )


def test_add_revision_existing_stack(in_process, config, git_repo_path, init_sha):
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        # ping
        {},
        # search revisions
        {
            "data": [
                {
                    "phid": "PHID-1",
                    "id": 1,
                    "fields": {
                        "stackGraph": {"PHID-2": ["PHID-1"], "PHID-1": []},
                        "status": {"value": "needs-review"},
                    },
                },
                {
                    "phid": "PHID-2",
                    "id": 2,
                    "fields": {
                        "stackGraph": {"PHID-2": ["PHID-1"], "PHID-1": []},
                        "status": {"value": "needs-review"},
                    },
                },
                {
                    "phid": "PHID-3",
                    "id": 3,
                    "fields": {
                        "stackGraph": {"PHID-3": []},
                        "status": {"value": "needs-review"},
                    },
                },
            ]
        },
        # differential.edit_revision
        {"data": [{"phid": "PHID-1", "id": 1}]},
        {"data": [{"phid": "PHID-3", "id": 1}]},
        {"data": [{"phid": "PHID-3", "id": 1}]},
    )

    f = git_repo_path / "X"
    f.write_text("A")
    git_out("add", ".")
    msgfile = git_repo_path / "msg"
    msgfile.write_text(
        """\
Bug 1: A r?alice

Differential Revision: http://example.test/D1
"""
    )
    git_out("commit", "--file", "msg")
    fn = git_repo_path / "Y"
    fn.write_text("C")
    git_out("add", ".")
    msgfile = git_repo_path / "msg"
    msgfile.write_text(
        """\
Bug 1: C r?alice

Differential Revision: http://example.test/D3
"""
    )
    git_out("commit", "--file", "msg")
    f.write_text("B")
    msgfile = git_repo_path / "msg"
    msgfile.write_text(
        """\
Bug 1: B r?alice

Differential Revision: http://example.test/D2
"""
    )
    git_out("commit", "-a", "--file", "msg")
    mozphab.main(["reorg", "--yes", init_sha], config, is_development=True)
    assert (
        mock.call(
            "differential.revision.edit",
            {
                "objectIdentifier": "PHID-1",
                "transactions": [{"type": "children.set", "value": ["PHID-3"]}],
            },
        )
        in call_conduit.call_args_list
    )
    assert (
        mock.call(
            "differential.revision.edit",
            {
                "objectIdentifier": "PHID-3",
                "transactions": [{"type": "children.set", "value": ["PHID-2"]}],
            },
        )
        in call_conduit.call_args_list
    )


def test_add_revision_existing_stack_hg(in_process, config, hg_repo_path):
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        # ping
        {},
        # search revisions
        {
            "data": [
                {
                    "phid": "PHID-1",
                    "id": 1,
                    "fields": {
                        "stackGraph": {
                            "PHID-1": [],
                            "PHID-2": ["PHID-1"],
                            "PHID-3": ["PHID-1"],
                        },
                        "status": {"value": "needs-review"},
                    },
                },
                {
                    "phid": "PHID-2",
                    "id": 2,
                    "fields": {
                        "stackGraph": {
                            "PHID-1": [],
                            "PHID-2": ["PHID-1"],
                            "PHID-3": ["PHID-1"],
                        },
                        "status": {"value": "needs-review"},
                    },
                },
                {
                    "phid": "PHID-3",
                    "id": 3,
                    "fields": {
                        "stackGraph": {
                            "PHID-1": [],
                            "PHID-2": ["PHID-1"],
                            "PHID-3": ["PHID-1"],
                        },
                        "status": {"value": "needs-review"},
                    },
                },
            ]
        },
    )

    f = hg_repo_path / "X"
    f.write_text("A")
    hg_out("add")
    msgfile = hg_repo_path / "msg"
    msgfile.write_text(
        """\
Bug 1: A r?alice

Differential Revision: http://example.test/D1
"""
    )
    hg_out("commit", "-l", "msg")
    fn = hg_repo_path / "Y"
    fn.write_text("C")
    hg_out("add")
    msgfile = hg_repo_path / "msg"
    msgfile.write_text(
        """\
Bug 1: C r?alice

Differential Revision: http://example.test/D3
"""
    )
    hg_out("commit", "-l", "msg")
    f.write_text("B")
    msgfile = hg_repo_path / "msg"
    msgfile.write_text(
        """\
Bug 1: B r?alice

Differential Revision: http://example.test/D2
"""
    )
    hg_out("commit", "-l", "msg")
    with pytest.raises(exceptions.Error) as e:
        mozphab.main(["reorg", "--yes", "1", "3"], config, is_development=True)

    assert (str(e.value)) == "Revision D1 has multiple children."


def test_abandon_a_revision(in_process, config, git_repo_path, init_sha):
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        {},  # ping
        {
            "data": [
                {
                    "phid": "PHID-1",
                    "id": 1,
                    "fields": {
                        "stackGraph": {"PHID-2": ["PHID-1"], "PHID-1": []},
                        "status": {"value": "needs-review"},
                    },
                }
            ]
        },  # differential.revision.search
        {
            "data": [
                {
                    "phid": "PHID-2",
                    "id": 2,
                    "fields": {
                        "stackGraph": {"PHID-2": ["PHID-1"], "PHID-1": []},
                        "status": {"value": "needs-review"},
                    },
                }
            ]
        },  # differential.revision.search
        {"data": [{"phid": "PHID-1", "id": 1}]},  # differential.edit_revision
        {"data": [{"phid": "PHID-2", "id": 2}]},  # differential.edit_revision
    )

    f = git_repo_path / "X"
    f.write_text("A")
    git_out("add", ".")
    msgfile = git_repo_path / "msg"
    msgfile.write_text(
        """\
Bug 1: A r?alice

Differential Revision: http://example.test/D1
"""
    )
    git_out("commit", "--file", "msg")
    mozphab.main(["reorg", "--yes", init_sha], config, is_development=True)
    # Search for the revision to get its PHID
    assert call_conduit.call_args_list[1] == mock.call(
        "differential.revision.search",
        {"constraints": {"ids": [1]}, "attachments": {"reviewers": True}},
    )
    # Search for revisions in the stack
    assert call_conduit.call_args_list[2] == mock.call(
        "differential.revision.search",
        {"constraints": {"phids": ["PHID-2"]}, "attachments": {"reviewers": True}},
    )
    # Abandon PHID-2 first since it leaves the stack, then remove it from PHID-1.
    assert call_conduit.call_args_list[3] == mock.call(
        "differential.revision.edit",
        {
            "transactions": [{"type": "abandon", "value": True}],
            "objectIdentifier": "PHID-2",
        },
    )
    assert call_conduit.call_args_list[4] == mock.call(
        "differential.revision.edit",
        {
            "transactions": [{"type": "children.remove", "value": ["PHID-2"]}],
            "objectIdentifier": "PHID-1",
        },
    )


def test_reorganise_on_landed_base(in_process, config, git_repo_path, init_sha):
    # Remote: D3 (landed) -> D1 -> D2, local: D2 -> D1.
    stack_graph = {"PHID-3": [], "PHID-1": ["PHID-3"], "PHID-2": ["PHID-1"]}
    call_conduit.reset_mock()
    call_conduit.side_effect = (
        {},  # ping
        {
            "data": [
                {
                    "phid": f"PHID-{i}",
                    "id": i,
                    "fields": {
                        "stackGraph": stack_graph,
                        "status": {"value": "needs-review"},
                    },
                }
                for i in (1, 2)
            ]
        },  # differential.revision.search
        {
            "data": [
                {
                    "phid": "PHID-3",
                    "id": 3,
                    "fields": {
                        "stackGraph": stack_graph,
                        "status": {"value": "published"},
                    },
                }
            ]
        },  # differential.revision.search
        {"data": [{"phid": "PHID-1", "id": 1}]},  # differential.edit_revision
        {"data": [{"phid": "PHID-2", "id": 2}]},  # differential.edit_revision
    )

    f = git_repo_path / "X"
    for content, rev_id in (("B", 2), ("A", 1)):
        f.write_text(content)
        git_out("add", ".")
        (git_repo_path / "msg").write_text(
            f"Bug 1: {content} r?alice\n\n"
            f"Differential Revision: http://example.test/D{rev_id}\n"
        )
        git_out("commit", "--file", "msg")
    mozphab.main(["reorg", "--yes", init_sha], config, is_development=True)

    edits = [
        (args[1]["objectIdentifier"], args[1]["transactions"])
        for args, _kwargs in call_conduit.call_args_list
        if args[0] == "differential.revision.edit"
    ]
    assert edits == [
        (
            "PHID-1",
            [
                {"type": "children.remove", "value": ["PHID-2"]},
                {"type": "parents.remove", "value": ["PHID-3"]},
            ],
        ),
        (
            "PHID-2",
            [
                {"type": "children.set", "value": ["PHID-1"]},
                {"type": "parents.add", "value": ["PHID-3"]},
            ],
        ),
    ]
