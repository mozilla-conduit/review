# coding=utf-8
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

import argparse
import logging
from unittest import mock

import pytest
from callee import Contains

from mozphab import exceptions, mozphab
from mozphab.commands import reorganise
from mozphab.commits import Commit
from mozphab.conduit import ConduitAPIError
from mozphab.config import Config
from mozphab.models import Revision, RevisionStatus, Transaction, TransactionType

from .conftest import repo_session


def test_linkify_bugs_in_text_without_bmo_url():
    text = "Bug 1 - do a thing"

    assert reorganise.linkify_bugs_in_text(text, None) == text, (
        "Text should be unchanged when the repository has no Bugzilla URL."
    )


@pytest.mark.parametrize(
    "phids,transactions,abandoned",
    [
        # No change
        (("A", "A"), {}, set()),
        (("ABC", "ABC"), {}, set()),
        (([], ["A"]), {}, set()),
        # Abandon
        (
            ("ABC", "A"),
            {
                "A": [Transaction(TransactionType.CHILDREN_REMOVE, ("B",))],
                "B": [
                    Transaction(TransactionType.CHILDREN_REMOVE, ("C",)),
                    Transaction(TransactionType.ABANDON, True),
                ],
                "C": [Transaction(TransactionType.ABANDON, True)],
            },
            set(),
        ),
        (
            ("ABC", "B"),
            {
                "A": [
                    Transaction(TransactionType.CHILDREN_REMOVE, ("B",)),
                    Transaction(TransactionType.ABANDON, True),
                ],
                "B": [Transaction(TransactionType.CHILDREN_REMOVE, ("C",))],
                "C": [Transaction(TransactionType.ABANDON, True)],
            },
            set(),
        ),
        (
            ("ABC", "C"),
            {
                "A": [
                    Transaction(TransactionType.CHILDREN_REMOVE, ("B",)),
                    Transaction(TransactionType.ABANDON, True),
                ],
                "B": [
                    Transaction(TransactionType.CHILDREN_REMOVE, ("C",)),
                    Transaction(TransactionType.ABANDON, True),
                ],
            },
            set(),
        ),
        (
            ("ABC", "C"),
            {
                "A": [
                    Transaction(TransactionType.CHILDREN_REMOVE, ("B",)),
                ],
                "B": [
                    Transaction(TransactionType.CHILDREN_REMOVE, ("C",)),
                    Transaction(TransactionType.ABANDON, True),
                ],
            },
            {"A"},
        ),
        # Reorder
        (
            ("AB", "BA"),
            {
                "A": [Transaction(TransactionType.CHILDREN_REMOVE, ("B",))],
                "B": [Transaction(TransactionType.CHILDREN_SET, ("A",))],
            },
            set(),
        ),
        (
            ("ABC", "BC"),
            {
                "A": [
                    Transaction(TransactionType.CHILDREN_REMOVE, ("B",)),
                    Transaction(TransactionType.ABANDON, True),
                ]
            },
            set(),
        ),
        (
            ("ABC", "ACB"),
            {
                "A": [Transaction(TransactionType.CHILDREN_SET, ("C",))],
                "B": [Transaction(TransactionType.CHILDREN_REMOVE, ("C",))],
                "C": [Transaction(TransactionType.CHILDREN_SET, ("B",))],
            },
            set(),
        ),
        (
            ("ABC", "BAC"),
            {
                "A": [Transaction(TransactionType.CHILDREN_SET, ("C",))],
                "B": [Transaction(TransactionType.CHILDREN_SET, ("A",))],
            },
            set(),
        ),
        (
            ("ABC", "CAB"),
            {
                "B": [Transaction(TransactionType.CHILDREN_REMOVE, ("C",))],
                "C": [Transaction(TransactionType.CHILDREN_SET, ("A",))],
            },
            set(),
        ),
        (
            ("ABC", "CBA"),
            {
                "A": [Transaction(TransactionType.CHILDREN_REMOVE, ("B",))],
                "B": [Transaction(TransactionType.CHILDREN_SET, ("A",))],
                "C": [Transaction(TransactionType.CHILDREN_SET, ("B",))],
            },
            set(),
        ),
        # Insert
        (
            ("ABC", "DABC"),
            {"D": [Transaction(TransactionType.CHILDREN_SET, ("A",))]},
            set(),
        ),
        (
            ("ABC", "ADBC"),
            {
                "A": [Transaction(TransactionType.CHILDREN_SET, ("D",))],
                "D": [Transaction(TransactionType.CHILDREN_SET, ("B",))],
            },
            set(),
        ),
        (
            ("ABC", "ABDC"),
            {
                "B": [Transaction(TransactionType.CHILDREN_SET, ("D",))],
                "D": [Transaction(TransactionType.CHILDREN_SET, ("C",))],
            },
            set(),
        ),
        (
            ("ABC", "BCAD"),
            {
                "A": [Transaction(TransactionType.CHILDREN_SET, ("D",))],
                "C": [Transaction(TransactionType.CHILDREN_SET, ("A",))],
            },
            set(),
        ),
        (
            ([], ["A", "B"]),
            {"A": [Transaction(TransactionType.CHILDREN_SET, ("B",))]},
            set(),
        ),
        # Insert and reorder
        (
            ("ABC", "DCAB"),
            {
                "B": [Transaction(TransactionType.CHILDREN_REMOVE, ("C",))],
                "C": [Transaction(TransactionType.CHILDREN_SET, ("A",))],
                "D": [Transaction(TransactionType.CHILDREN_SET, ("C",))],
            },
            set(),
        ),
        (
            ("ABC", "CDAB"),
            {
                "B": [Transaction(TransactionType.CHILDREN_REMOVE, ("C",))],
                "C": [Transaction(TransactionType.CHILDREN_SET, ("D",))],
                "D": [Transaction(TransactionType.CHILDREN_SET, ("A",))],
            },
            set(),
        ),
        (
            ("ABC", "CADB"),
            {
                "A": [Transaction(TransactionType.CHILDREN_SET, ("D",))],
                "B": [Transaction(TransactionType.CHILDREN_REMOVE, ("C",))],
                "C": [Transaction(TransactionType.CHILDREN_SET, ("A",))],
                "D": [Transaction(TransactionType.CHILDREN_SET, ("B",))],
            },
            set(),
        ),
        (
            ("ABC", "CABD"),
            {
                "B": [Transaction(TransactionType.CHILDREN_SET, ("D",))],
                "C": [Transaction(TransactionType.CHILDREN_SET, ("A",))],
            },
            set(),
        ),
        # Nothing in common
        (("A", "B"), {"A": [Transaction(TransactionType.ABANDON, True)]}, set()),
    ],
)
def test_stack_transactions_with_abandon(phids, transactions, abandoned):
    remote_phids, local_phids = phids
    assert (
        reorganise.stack_transactions(remote_phids, local_phids, abandoned)
        == transactions
    )


@pytest.mark.parametrize(
    "phids,transactions,abandoned",
    [
        (
            ("ABC", "A"),
            {
                "A": [Transaction(TransactionType.CHILDREN_REMOVE, ("B",))],
                "B": [
                    Transaction(TransactionType.CHILDREN_REMOVE, ("C",)),
                ],
            },
            set(),
        ),
        (
            ("ABC", "B"),
            {
                "A": [
                    Transaction(TransactionType.CHILDREN_REMOVE, ("B",)),
                ],
                "B": [Transaction(TransactionType.CHILDREN_REMOVE, ("C",))],
            },
            set(),
        ),
        (
            ("ABC", "C"),
            {
                "A": [
                    Transaction(TransactionType.CHILDREN_REMOVE, ("B",)),
                ],
                "B": [
                    Transaction(TransactionType.CHILDREN_REMOVE, ("C",)),
                ],
            },
            set(),
        ),
        (
            ("ABC", "C"),
            {
                "A": [
                    Transaction(TransactionType.CHILDREN_REMOVE, ("B",)),
                ],
                "B": [
                    Transaction(TransactionType.CHILDREN_REMOVE, ("C",)),
                ],
            },
            {"A"},
        ),
        (
            ("ABC", "BC"),
            {
                "A": [
                    Transaction(TransactionType.CHILDREN_REMOVE, ("B",)),
                ]
            },
            set(),
        ),
        # Nothing in common
        (("A", "B"), {}, set()),
    ],
)
def test_stack_transactions_no_abandon(phids, transactions, abandoned):
    remote_phids, local_phids = phids
    assert (
        reorganise.stack_transactions(
            remote_phids, local_phids, abandoned, no_abandon=True
        )
        == transactions
    )


@pytest.mark.parametrize(
    "stacks,expected",
    [
        (
            ({"A": None}, [Commit(rev_id=1)], ["A"]),
            (["A"], ["A"], set(), {"no_abandon": False}),
        ),
        (
            ({"B": None}, [Commit(rev_id=1)], ["A"]),
            (["B"], ["A"], set(), {"no_abandon": False}),
        ),
        (
            ({"A": "B", "B": None}, [Commit(rev_id=1)], ["A"]),
            (["A", "B"], ["A"], set(), {"no_abandon": False}),
        ),
        (
            (
                {"A": None},
                [Commit(rev_id=1), Commit(rev_id=2)],
                ["A", "B"],
            ),
            (["A"], ["A", "B"], set(), {"no_abandon": False}),
        ),
        (
            ({"A": None}, [Commit(rev_id=1), Commit(rev_id=2)], ["A", "B"]),
            (["A"], ["A", "B"], set(), {"no_abandon": True}),
        ),
    ],
)
@mock.patch("mozphab.commands.reorganise.stack_transactions")
@mock.patch("mozphab.conduit.ConduitAPI.check")
@mock.patch("mozphab.commands.reorganise.augment_commits_from_body")
@mock.patch("mozphab.commands.reorganise.convert_stackgraph_to_linear")
@mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
@mock.patch("mozphab.conduit.ConduitAPI.ids_to_phids")
@mock.patch("mozphab.conduit.ConduitAPI.phids_to_ids")
@mock.patch("mozphab.conduit.ConduitAPI.edit_revision")
def test_reorg_calling_stack_transactions(
    _edit_revision,
    _phid2id,
    m_id2phid,
    _get_revs,
    m_convert_stackgraph_to_linear,
    _augment_commits,
    _check,
    m_trans,
    git,
    stacks,
    expected,
):
    *args, kwargs = expected

    class Args(argparse.Namespace):
        yes = True
        no_abandon = kwargs["no_abandon"]
        force = False
        no_abandon_unconnected = False
        no_hyperlinks = False
        verbose = False
        start_rev = "start"
        end_rev = "."

    phabstack, commits, rev_ids = stacks
    m_convert_stackgraph_to_linear.return_value = phabstack
    mozphab.conduit.set_repo(git)
    mozphab.conduit.repo.commit_stack = mock.Mock()
    mozphab.conduit.repo.commit_stack.return_value = commits
    m_id2phid.return_value = rev_ids
    reorganise.reorganise(repo_session(git), Args())
    m_trans.assert_called_once_with(*args, **kwargs)


@mock.patch("mozphab.conduit.ConduitAPI.check")
def test_conduit_broken(m_check):
    m_check.return_value = False

    class Args(argparse.Namespace):
        force = False
        no_abandon_unconnected = False
        no_hyperlinks = False
        verbose = False
        yes = False
        no_abandon = False
        start_rev = "start"
        end_rev = "."

    with pytest.raises(exceptions.Error) as e:
        reorganise.reorganise(repo_session(mock.MagicMock()), Args())

    assert str(e.value) == "Failed to use Conduit API"


@pytest.mark.parametrize(
    "error, hinted",
    ((exceptions.Error, True), (exceptions.StackSelectionError, False)),
)
@mock.patch("mozphab.commands.reorganise.logger")
def test_force_hint(m_logger, error, hinted):
    class Args(argparse.Namespace):
        force = False
        no_abandon_unconnected = False
        no_hyperlinks = False
        verbose = False
        yes = False
        no_abandon = False
        start_rev = "start"
        end_rev = "."

    with mock.patch.object(reorganise, "reorganise_inner", side_effect=error("failed")):
        with pytest.raises(error):
            reorganise.reorganise(mock.MagicMock(), Args())

    assert m_logger.warning.called == hinted, (
        "`--force` should only be hinted at for a failure past selecting the stack."
    )


@mock.patch("mozphab.conduit.ConduitAPI.check")
@mock.patch("mozphab.commands.reorganise.augment_commits_from_body")
def test_commits_invalid(_augment, _check, git):
    class Args(argparse.Namespace):
        force = False
        no_abandon_unconnected = False
        no_hyperlinks = False
        verbose = False
        yes = False
        no_abandon = False
        start_rev = "start"
        end_rev = "."

    mozphab.conduit.set_repo(git)
    mozphab.conduit.repo.commit_stack = mock.Mock()
    mozphab.conduit.repo.commit_stack.return_value = []
    with pytest.raises(exceptions.Error) as e:
        reorganise.reorganise(repo_session(git), Args())

    assert str(e.value) == "Failed to find any commits to reorganise."

    mozphab.conduit.repo.commit_stack.return_value = [Commit(rev_id=None, name="A")]
    with pytest.raises(exceptions.Error) as e:
        reorganise.reorganise(repo_session(git), Args())

    error = str(e.value)
    assert error.startswith("Found new commit in the local stack: A.")


@mock.patch("mozphab.conduit.ConduitAPI.phids_to_ids")
@mock.patch("mozphab.commands.reorganise.walk_llist")
def test_remote_stack_invalid(m_walk, m_ids, git, caplog: pytest.LogCaptureFixture):
    class Args(argparse.Namespace):
        force = False
        no_abandon_unconnected = False
        no_hyperlinks = False
        verbose = False
        yes = False
        no_abandon = False
        start_rev = "start"
        end_rev = "."

    caplog.set_level(logging.ERROR)
    m_ids.return_value = ["A", "B", "C"]
    m_walk.side_effect = exceptions.Error("TEST")

    with (
        mock.patch("mozphab.conduit.ConduitAPI.check"),
        mock.patch("mozphab.git.Git.commit_stack"),
        mock.patch("mozphab.conduit.ConduitAPI.get_revisions"),
        mock.patch("mozphab.commands.reorganise.convert_stackgraph_to_linear"),
        pytest.raises(exceptions.Error, match="TEST"),
    ):
        reorganise.reorganise(repo_session(git), Args())

    assert caplog.messages == [
        "Remote stack is not linear.\nDetected stack:\nA <- B <- C"
    ]


@pytest.mark.parametrize(
    "llist,error_text",
    (
        ({"a": "b", "c": None}, "Multiple heads"),
        ({"a": "b", "b": None, "c": "d", "d": None}, "Multiple heads"),
        ({}, "Failed to find head"),
        ({"a": "b", "b": "c", "c": "a"}, "Failed to find head"),
        ({"a": "b", "b": "c", "c": "b"}, "Dependency loop"),
    ),
)
def test_walk_llist_errors(llist, error_text):
    walk = reorganise.walk_llist
    with pytest.raises(exceptions.Error) as e:
        walk(llist)

    assert str(e.value).startswith(error_text)


@pytest.mark.parametrize(
    "llist,nodes",
    (
        ({"a": None}, ["a"]),
        ({"a": "b", "b": None}, ["a", "b"]),
        ({"a": "b"}, ["a", "b"]),
        ({"b": "a", "a": None}, ["b", "a"]),
        ({"a": "b", "b": "c", "c": None}, ["a", "b", "c"]),
    ),
)
def test_walk_llist(llist, nodes):
    assert reorganise.walk_llist(llist) == nodes


@pytest.mark.parametrize(
    "params,result",
    (
        ([], {}),
        (["A"], {"A": None}),
        (["A", "B"], {"A": "B", "B": None}),
        (["A", "A"], {"A": None}),
    ),
)
def test_to_llist(params, result):
    assert reorganise.to_llist(params) == result


@pytest.mark.parametrize(
    "stack_graph,phabstack,message",
    (
        ({"1": []}, {}, "Single node should produce no stack."),
        ({"1": [], "2": []}, {}, "Multiple single nodes should produce no stack."),
        (
            {"1": ["2"], "2": []},
            {"2": "1", "1": None},
            "Two elements should be linked together.",
        ),
        (
            {"1": ["2"], "2": [], "3": []},
            {"2": "1", "1": None},
            "Two elements should be linked together and extra single node is ignored.",
        ),
        # Multiple parents.
        (
            {"1": ["2", "3"], "2": [], "3": []},
            {"3": "1", "2": "1", "1": None},
            "Multiple parents should be allowed.",
        ),
        (
            {"1": ["2", "3"], "2": ["5"], "3": ["4"], "4": [], "5": []},
            {"4": "3", "5": "2", "3": "1", "2": "1", "1": None},
            "Multiple parents should be allowed.",
        ),
    ),
)
def test_convert_stackgraph_to_linear_pass(stack_graph, phabstack, message):
    phids_to_ids = {phid: int(phid) for phid in stack_graph}
    assert (
        reorganise.convert_stackgraph_to_linear(stack_graph, phids_to_ids) == phabstack
    ), message


@pytest.mark.parametrize(
    "stack_graph",
    (
        # Multiple children.
        {"1": ["2"], "2": [], "3": ["2"]},
        ({"1": ["2", "3"], "2": [], "3": ["2"]}),
    ),
)
def test_convert_stackgraph_to_linear_fail(stack_graph):
    phids_to_ids = {phid: int(phid) for phid in stack_graph}
    with pytest.raises(exceptions.Error):
        reorganise.convert_stackgraph_to_linear(stack_graph, phids_to_ids)


UNLINK = Transaction(TransactionType.CHILDREN_SET, ())
ABANDON = Transaction(TransactionType.ABANDON, True)


def link(child):
    return Transaction(TransactionType.CHILDREN_SET, (child,))


def test_apply_order():
    """Revisions leaving the stack go first, then the stack from the top down."""
    assert reorganise.apply_order(["C", "A", "B", "A"], ["B", "C"]) == ["A", "C", "B"]


def test_stack_transactions_order():
    transactions = reorganise.stack_transactions(["A", "B", "C"], ["C", "A"], set())
    assert list(transactions) == ["B", "A", "C"]


# Expected dicts below are written in apply order, which is checked too.
@pytest.mark.parametrize(
    "remote_phids,local_phids,abandoned,expected",
    [
        # Simple case: same revision in both remote and local
        (["A"], ["A"], set(), {"A": [UNLINK]}),
        # Local revision with child
        (["A"], ["A", "B"], set(), {"B": [UNLINK], "A": [link("B")]}),
        # Remote revision not in local - abandoned, and unlinked too
        (["A", "B"], ["A"], set(), {"B": [ABANDON, UNLINK], "A": [UNLINK]}),
        # Remote revision not in local but already abandoned - only unlinked
        (["A", "B"], ["A"], {"B"}, {"B": [UNLINK], "A": [UNLINK]}),
        # Swap: A loses its child before B is linked to it
        (["A", "B"], ["B", "A"], set(), {"A": [UNLINK], "B": [link("A")]}),
        # Complex case: reorder with abandonment
        (
            ["A", "B", "C"],
            ["C", "A"],
            set(),
            {"B": [ABANDON, UNLINK], "A": [UNLINK], "C": [link("A")]},
        ),
        # Empty remote, non-empty local
        ([], ["A", "B"], set(), {"B": [UNLINK], "A": [link("B")]}),
        # Empty local, non-empty remote - abandon all
        (["A", "B"], [], set(), {"A": [ABANDON, UNLINK], "B": [ABANDON, UNLINK]}),
    ],
)
def test_force_stack_transactions(remote_phids, local_phids, abandoned, expected):
    """Test the force_stack_transactions function with various scenarios."""
    transactions = reorganise.force_stack_transactions(
        remote_phids, local_phids, abandoned
    )
    assert transactions == expected
    assert list(transactions) == list(expected)


@pytest.mark.parametrize(
    "remote_phids,local_phids,abandoned,no_abandon_unconnected,expected",
    [
        # With no_abandon_unconnected=True: don't abandon remote revisions not in local
        (
            ["A", "B", "C"],
            ["A"],
            set(),
            True,
            {"B": [UNLINK], "C": [UNLINK], "A": [UNLINK]},
        ),
        # With `no_abandon_unconnected=False`, abandon remote revisions missing locally
        # (the default behaviour).
        (
            ["A", "B", "C"],
            ["A"],
            set(),
            False,
            {"B": [ABANDON, UNLINK], "C": [ABANDON, UNLINK], "A": [UNLINK]},
        ),
        # With no_abandon_unconnected=True and already abandoned revision: no change
        (["A", "B"], ["A"], {"B"}, True, {"B": [UNLINK], "A": [UNLINK]}),
        # Complex case with no_abandon_unconnected=True: reorder but don't abandon
        (
            ["A", "B", "C"],
            ["C", "A"],
            set(),
            True,
            {"B": [UNLINK], "A": [UNLINK], "C": [link("A")]},
        ),
    ],
)
def test_force_stack_transactions_no_abandon_unconnected(
    remote_phids, local_phids, abandoned, no_abandon_unconnected, expected
):
    """Test the force_stack_transactions function with no_abandon_unconnected flag."""
    transactions = reorganise.force_stack_transactions(
        remote_phids, local_phids, abandoned, no_abandon_unconnected
    )
    assert transactions == expected
    assert list(transactions) == list(expected)


@pytest.mark.parametrize(
    "stacks,expected_args",
    [
        # Force mode with all local revisions present
        (
            ({"A": None}, [Commit(rev_id=1)], ["A"], True),
            (["A"], ["A"], set()),
        ),
        # Force mode with reordering
        (
            (
                {"A": "B", "B": None},
                [Commit(rev_id=2), Commit(rev_id=1)],
                ["B", "A"],
                True,
            ),
            (["A", "B"], ["B", "A"], set()),
        ),
    ],
)
@mock.patch("mozphab.commands.reorganise.force_stack_transactions")
@mock.patch("mozphab.commands.reorganise.stack_transactions")
@mock.patch("mozphab.conduit.ConduitAPI.check")
@mock.patch("mozphab.commands.reorganise.augment_commits_from_body")
@mock.patch("mozphab.commands.reorganise.convert_stackgraph_to_linear")
@mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
@mock.patch("mozphab.conduit.ConduitAPI.ids_to_phids")
@mock.patch("mozphab.conduit.ConduitAPI.phids_to_ids")
@mock.patch("mozphab.conduit.ConduitAPI.apply_transactions_to_revision")
def test_reorg_force_mode(
    _apply_transactions,
    _phid2id,
    m_id2phid,
    _get_revs,
    m_convert_stackgraph_to_linear,
    _augment_commits,
    _check,
    m_stack_trans,
    m_force_trans,
    git,
    stacks,
    expected_args,
):
    """Test that force mode calls `force_stack_transactions`."""
    phabstack, commits, rev_ids, force_mode = stacks

    class Args(argparse.Namespace):
        yes = True
        no_abandon = False
        force = force_mode
        no_abandon_unconnected = False
        no_hyperlinks = False
        verbose = False
        start_rev = "start"
        end_rev = "."

    m_convert_stackgraph_to_linear.return_value = phabstack
    mozphab.conduit.set_repo(git)
    mozphab.conduit.repo.commit_stack = mock.Mock()
    mozphab.conduit.repo.commit_stack.return_value = commits
    m_id2phid.return_value = rev_ids

    # Mock return values for transactions
    m_force_trans.return_value = {"A": [Transaction(TransactionType.CHILDREN_SET, ())]}
    m_stack_trans.return_value = {"A": [Transaction(TransactionType.CHILDREN_SET, ())]}

    reorganise.reorganise(repo_session(git), Args())

    if force_mode:
        m_force_trans.assert_called_once_with(
            *expected_args, no_abandon_unconnected=False
        )
        m_stack_trans.assert_not_called()
    else:
        m_stack_trans.assert_called_once()
        m_force_trans.assert_not_called()


@mock.patch("mozphab.conduit.ConduitAPI.check")
@mock.patch("mozphab.commands.reorganise.augment_commits_from_body")
def test_force_mode_requires_all_local_revisions_on_phabricator(_augment, _check, git):
    """Test that force mode requires all local revisions to exist on Phabricator."""

    class Args(argparse.Namespace):
        force = True
        no_abandon_unconnected = False
        no_hyperlinks = False
        verbose = False
        yes = False
        no_abandon = False
        start_rev = "start"
        end_rev = "."

    mozphab.conduit.set_repo(git)
    mozphab.conduit.repo.commit_stack = mock.Mock()
    mozphab.conduit.repo.commit_stack.return_value = [Commit(rev_id=None, name="A")]

    with pytest.raises(exceptions.Error) as e:
        reorganise.reorganise(repo_session(git), Args())

    assert (
        str(e.value)
        == "Force mode requires all local revisions to be present on Phabricator."
    )


@mock.patch("mozphab.conduit.ConduitAPI.check")
def test_no_abandon_unconnected_requires_force(_check):
    """Test that --no-abandon-unconnected requires --force flag."""

    class Args(argparse.Namespace):
        force = False
        no_abandon_unconnected = True
        no_hyperlinks = False
        verbose = False
        yes = False
        no_abandon = False
        start_rev = "start"
        end_rev = "."

    _check.return_value = True

    with pytest.raises(exceptions.Error) as e:
        reorganise.reorganise(repo_session(mock.MagicMock()), Args())

    assert str(e.value) == "--no-abandon-unconnected can only be used with --force"


VALIDATION_ERROR = (
    "Validation errors:\n"
    "  - You can not abandon this revision because it has already been closed."
)


@pytest.mark.parametrize(
    "transactions,side_effect,expected",
    [
        # The very first revision fails: nothing has been changed yet, so no
        # partial-reorganisation warning.
        (
            {"PHID-A": [Transaction(TransactionType.ABANDON, True)]},
            [ConduitAPIError(VALIDATION_ERROR)],
            f"D314841: Phabricator Error: {VALIDATION_ERROR}",
        ),
        # A later revision fails: the earlier one has already been mutated
        # server-side and isn't rolled back.
        (
            {
                "PHID-A": [Transaction(TransactionType.ABANDON, True)],
                "PHID-B": [Transaction(TransactionType.ABANDON, True)],
            },
            [None, ConduitAPIError(VALIDATION_ERROR)],
            f"PHID-B: Phabricator Error: {VALIDATION_ERROR}\n"
            "The stack has been left partially reorganised: 1 revision(s) "
            "were updated before this failure. Re-run `moz-phab reorg` once "
            "the problem above is resolved.",
        ),
        # The failing PHID has no known revision ID (it wasn't in the
        # `differential.revision.search` response): fall back to the PHID.
        (
            {"PHID-B": [Transaction(TransactionType.ABANDON, True)]},
            [ConduitAPIError(VALIDATION_ERROR)],
            f"PHID-B: Phabricator Error: {VALIDATION_ERROR}",
        ),
    ],
    ids=["first-revision", "later-revision", "unknown-phid"],
)
@mock.patch("mozphab.commands.reorganise.stack_transactions")
@mock.patch("mozphab.conduit.ConduitAPI.check")
@mock.patch("mozphab.commands.reorganise.augment_commits_from_body")
@mock.patch("mozphab.commands.reorganise.convert_stackgraph_to_linear")
@mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
@mock.patch("mozphab.conduit.ConduitAPI.ids_to_phids")
@mock.patch("mozphab.conduit.ConduitAPI.apply_transactions_to_revision")
def test_apply_transactions_error_names_revision(
    m_apply_transactions,
    m_id2phid,
    m_get_revs,
    m_convert_stackgraph_to_linear,
    _augment_commits,
    _check,
    m_stack_trans,
    git,
    transactions,
    side_effect,
    expected,
):
    """A failing transaction reports which revision it belongs to."""

    class Args(argparse.Namespace):
        yes = True
        no_abandon = False
        force = False
        no_abandon_unconnected = False
        no_hyperlinks = True
        verbose = False
        start_rev = "start"
        end_rev = "."

    m_convert_stackgraph_to_linear.return_value = {"PHID-A": None}
    m_get_revs.return_value = [
        Revision(
            id=314841,
            phid="PHID-A",
            status=RevisionStatus.PUBLISHED,
            stack_graph={"PHID-A": []},
        )
    ]
    m_id2phid.return_value = ["PHID-A"]
    mozphab.conduit.set_repo(git)
    mozphab.conduit.repo.commit_stack = mock.Mock()
    mozphab.conduit.repo.commit_stack.return_value = [Commit(rev_id=314841, name="A")]
    m_stack_trans.return_value = transactions
    m_apply_transactions.side_effect = side_effect

    with pytest.raises(exceptions.Error) as e:
        reorganise.reorganise(repo_session(git), Args())

    assert str(e.value) == expected


@pytest.mark.parametrize(
    "force,expected_calls",
    [
        (
            True,
            [
                mock.call(rev_id="PHID-A", transactions=[UNLINK]),
                mock.call(rev_id="PHID-B", transactions=[link("PHID-A")]),
            ],
        ),
        (
            False,
            [
                mock.call(
                    rev_id="PHID-A",
                    transactions=[
                        Transaction(TransactionType.CHILDREN_REMOVE, ("PHID-B",))
                    ],
                ),
                mock.call(rev_id="PHID-B", transactions=[link("PHID-A")]),
            ],
        ),
    ],
    ids=["force", "normal"],
)
@mock.patch("mozphab.conduit.ConduitAPI.check")
@mock.patch("mozphab.commands.reorganise.augment_commits_from_body")
@mock.patch("mozphab.commands.reorganise.convert_stackgraph_to_linear")
@mock.patch("mozphab.conduit.ConduitAPI.get_revisions")
@mock.patch("mozphab.conduit.ConduitAPI.ids_to_phids")
@mock.patch("mozphab.conduit.ConduitAPI.apply_transactions_to_revision")
def test_swap_edits_old_parent_first(
    m_apply_transactions,
    m_id2phid,
    m_get_revs,
    m_convert_stackgraph_to_linear,
    _augment_commits,
    _check,
    git,
    force,
    expected_calls,
):
    """Turning A -> B into B -> A unlinks A before linking B to it."""
    args = argparse.Namespace(
        yes=True,
        force=force,
        no_abandon=False,
        no_abandon_unconnected=False,
        no_hyperlinks=True,
        verbose=False,
        start_rev="start",
        end_rev=".",
    )
    m_convert_stackgraph_to_linear.return_value = {"PHID-A": "PHID-B", "PHID-B": None}
    m_get_revs.return_value = [
        Revision(
            id=1, phid="PHID-A", status=RevisionStatus.NEEDS_REVIEW, stack_graph={}
        ),
        Revision(
            id=2, phid="PHID-B", status=RevisionStatus.NEEDS_REVIEW, stack_graph={}
        ),
    ]
    m_id2phid.return_value = ["PHID-B", "PHID-A"]
    mozphab.conduit.set_repo(git)
    mozphab.conduit.repo.commit_stack = mock.Mock(
        return_value=[Commit(rev_id=2, name="B"), Commit(rev_id=1, name="A")]
    )

    reorganise.reorganise(repo_session(git), args)

    assert m_apply_transactions.call_args_list == expected_calls


@mock.patch("mozphab.commands.reorganise.walk_llist")
def test_force_mode_ignores_remote_stack_errors(
    m_walk, git, caplog: pytest.LogCaptureFixture
):
    """Test that force mode ignores remote stack structure issues."""

    class Args(argparse.Namespace):
        force = True
        yes = True
        no_abandon_unconnected = False
        no_hyperlinks = False
        verbose = False
        no_abandon = False
        start_rev = "start"
        end_rev = "."

    caplog.set_level(logging.WARNING, logger="moz-phab")
    m_walk.side_effect = exceptions.Error("Remote stack is not linear")

    # Mock the conduit methods that would be called
    with (
        mock.patch("mozphab.conduit.ConduitAPI.check"),
        mock.patch("mozphab.git.Git.commit_stack"),
        mock.patch("mozphab.conduit.ConduitAPI.get_revisions"),
        mock.patch("mozphab.commands.reorganise.convert_stackgraph_to_linear"),
    ):
        # This should not raise an error in force mode
        reorganise.reorganise(repo_session(git), Args())

    # Should log a warning instead of an error
    # Check that the specific warning was called
    for record in caplog.records:
        assert record.levelno == logging.WARNING
    assert (
        Contains("Remote stack is not linear, but continuing in force mode")
        in caplog.messages
    )


@mock.patch("mozphab.commands.reorganise.force_stack_transactions")
@mock.patch("mozphab.commands.reorganise.convert_stackgraph_to_linear")
@mock.patch("mozphab.conduit.ConduitAPI.ids_to_phids")
@mock.patch("mozphab.conduit.ConduitAPI.phids_to_ids")
@mock.patch("mozphab.conduit.ConduitAPI.apply_transactions_to_revision")
@mock.patch("mozphab.commands.reorganise.augment_commits_from_body")
@mock.patch("mozphab.conduit.ConduitAPI.check")
def test_force_mode_tolerates_nonlinear_stackgraph(
    _check,
    _augment,
    _apply_transactions,
    _phid2id,
    m_id2phid,
    m_convert_stackgraph_to_linear,
    m_force_trans,
    git,
    caplog: pytest.LogCaptureFixture,
):
    """convert_stackgraph_to_linear raising Error must not abort --force.

    Abandoned revisions often leave a predecessor with multiple successors
    in Phabricator's stackGraph. The linearizer rejects that shape; force
    mode should log a warning and feed force_stack_transactions the raw
    set of PHIDs so it can still unlink and relink the stack.
    """

    class Args(argparse.Namespace):
        yes = True
        force = True
        no_abandon = False
        no_abandon_unconnected = False
        no_hyperlinks = False
        verbose = False
        start_rev = "start"
        end_rev = "."

    caplog.set_level(logging.WARNING, logger="moz-phab")

    # Two local commits whose fake stackGraph claims the predecessor "A"
    # has two children ("B" from the live stack, "Z" from an abandoned
    # revision) -- the exact shape that convert_stackgraph_to_linear
    # rejects.
    commits = [Commit(rev_id=1, name="c1"), Commit(rev_id=2, name="c2")]
    m_id2phid.return_value = ["A", "B"]
    m_convert_stackgraph_to_linear.side_effect = exceptions.Error(
        "Revision D99 has multiple children."
    )
    m_force_trans.return_value = {"A": [Transaction(TransactionType.CHILDREN_SET, ())]}

    mozphab.conduit.set_repo(git)
    mozphab.conduit.repo.commit_stack = mock.Mock(return_value=commits)

    with mock.patch("mozphab.conduit.ConduitAPI.get_revisions") as m_get_revs:
        # First call: preload the local stack. Revisions carry a
        # stackGraph whose shape will be rejected by the linearizer.
        # Second call: fetch missing-from-local PHIDs.
        stack_graph = {"A": [], "B": ["A"], "Z": ["A"]}
        m_get_revs.side_effect = [
            [
                Revision(id=1, phid="A", stack_graph=stack_graph),
                Revision(id=2, phid="B", stack_graph=stack_graph),
            ],
            [
                Revision(id=1, phid="A", status=RevisionStatus.NEEDS_REVIEW),
                Revision(id=2, phid="B", status=RevisionStatus.NEEDS_REVIEW),
                Revision(id=99, phid="Z", status=RevisionStatus.ABANDONED),
            ],
        ]

        # Must not raise.
        reorganise.reorganise(repo_session(git), Args())

    # The warning for the linearizer fallback should have fired. The raw
    # stack_graph keys ({"A", "B", "Z"}) should have been passed as
    # remote_phids to force_stack_transactions.
    assert Contains("nonlinear links") in caplog.messages
    assert m_force_trans.call_count == 1
    remote_phids = m_force_trans.call_args[0][0]
    assert set(remote_phids) == {"A", "B", "Z"}


@mock.patch("mozphab.commands.reorganise.convert_stackgraph_to_linear")
@mock.patch("mozphab.conduit.ConduitAPI.ids_to_phids")
@mock.patch("mozphab.conduit.ConduitAPI.phids_to_ids")
@mock.patch("mozphab.commands.reorganise.augment_commits_from_body")
@mock.patch("mozphab.conduit.ConduitAPI.check")
def test_non_force_mode_rejects_nonlinear_stackgraph(
    _check,
    _augment,
    _phid2id,
    _id2phid,
    m_convert_stackgraph_to_linear,
    git,
    caplog: pytest.LogCaptureFixture,
):
    """Without --force, a nonlinear stackGraph must still surface as an error."""

    class Args(argparse.Namespace):
        yes = True
        force = False
        no_abandon = False
        no_abandon_unconnected = False
        no_hyperlinks = False
        verbose = False
        start_rev = "start"
        end_rev = "."

    caplog.set_level(logging.ERROR, logger="moz-phab")

    m_convert_stackgraph_to_linear.side_effect = exceptions.Error(
        "Revision D99 has multiple children."
    )

    mozphab.conduit.set_repo(git)
    mozphab.conduit.repo.commit_stack = mock.Mock(
        return_value=[Commit(rev_id=1, name="c1")]
    )

    with (
        mock.patch("mozphab.conduit.ConduitAPI.get_revisions") as m_get_revs,
        pytest.raises(exceptions.Error, match="multiple children"),
    ):
        m_get_revs.return_value = [Revision(id=1, phid="A", stack_graph={"A": []})]
        reorganise.reorganise(repo_session(git), Args())

    assert "Remote stack is not linear." in caplog.messages


class TestReorganiseParser:
    """Test the argument parser setup for reorganise command."""

    def test_add_parser(self):
        """Test that the parser is configured correctly for the --force flag."""
        # Create a parent parser to add our command to
        parent_parser = argparse.ArgumentParser()
        subparsers = parent_parser.add_subparsers()

        # Add our reorganise parser
        reorganise.add_parser(subparsers, Config(should_access_file=False))

        # Test parsing without --force flag
        args = parent_parser.parse_args(["reorg"])
        assert args.force is False
        assert args.yes is False
        assert args.no_abandon is False

        # Test parsing with --force flag
        args = parent_parser.parse_args(["reorg", "--force"])
        assert args.force is True
        assert args.yes is False
        assert args.no_abandon is False

        # Test parsing with multiple flags
        args = parent_parser.parse_args(["reorg", "--force", "--yes", "--no-abandon"])
        assert args.force is True
        assert args.yes is True
        assert args.no_abandon is True

        # Test parsing with revision arguments
        args = parent_parser.parse_args(["reorg", "--force", "abc123", "def456"])
        assert args.force is True
        assert args.start_rev == "abc123"
        assert args.end_rev == "def456"

        # Test parsing with upstream argument
        args = parent_parser.parse_args(["reorg", "--force", "--upstream", "main"])
        assert args.force is True
        assert args.upstream == ["main"]

        # Test parsing with --no-abandon-unconnected flag
        args = parent_parser.parse_args(
            ["reorg", "--force", "--no-abandon-unconnected"]
        )
        assert args.force is True
        assert args.no_abandon_unconnected is True

        # Test parsing without --no-abandon-unconnected flag
        args = parent_parser.parse_args(["reorg", "--force"])
        assert args.force is True
        assert args.no_abandon_unconnected is False


def test_reorg_options_from_args():
    """`ReorgOptions.from_args` combines `--no-hyperlinks` with the config."""
    test_config = Config(should_access_file=False)
    args = mozphab.parse_args(["reorg"], test_config)

    assert (
        reorganise.ReorgOptions.from_args(args, test_config)
        == reorganise.ReorgOptions()
    ), "The default arguments should give the defaults."

    args.no_hyperlinks = True
    assert not reorganise.ReorgOptions.from_args(args, test_config).hyperlinks, (
        "`--no-hyperlinks` should disable hyperlinks."
    )

    args.no_hyperlinks = False
    test_config.hyperlinks = False
    assert not reorganise.ReorgOptions.from_args(args, test_config).hyperlinks, (
        "`ui.hyperlinks = False` should disable hyperlinks."
    )


@pytest.mark.parametrize(
    "stack_graph,remote,local,expected",
    (
        # Reversed stack: the new bottom depends on the landed base.
        (
            {"L1": [], "L2": ["L1"], "A": ["L2"], "B": ["A"]},
            ["A", "B"],
            ["B", "A"],
            {
                "B": [Transaction(TransactionType.PARENTS_ADD, ("L2",))],
                "A": [Transaction(TransactionType.PARENTS_REMOVE, ("L2",))],
            },
        ),
        # Landed revisions with multiple landed children are left alone.
        (
            {"L1": [], "L2": ["L1"], "L3": ["L1"], "A": ["L3"], "B": ["A"]},
            ["A", "B"],
            ["A", "B"],
            {},
        ),
        # Removing the bottom revision moves the base under the new bottom.
        (
            {"L1": [], "L2": ["L1"], "A": ["L2"], "B": ["A"]},
            ["A", "B"],
            ["B"],
            {"B": [Transaction(TransactionType.PARENTS_ADD, ("L2",))]},
        ),
        # A standalone revision added under the stack depends on the base.
        (
            {"L": [], "B": ["L"], "A": []},
            [],
            ["A", "B"],
            {
                "A": [Transaction(TransactionType.PARENTS_ADD, ("L",))],
                "B": [Transaction(TransactionType.PARENTS_REMOVE, ("L",))],
            },
        ),
        # Only one landed parent is kept, whatever their order in `stackGraph`.
        (
            {"L1": [], "L2": [], "A": ["L2", "L1"]},
            [],
            ["A"],
            {"A": [Transaction(TransactionType.PARENTS_REMOVE, ("L2",))]},
        ),
    ),
)
def test_landed_base_transactions(stack_graph, remote, local, expected):
    landed = {phid for phid in stack_graph if phid.startswith("L")}
    assert (
        reorganise.landed_base_transactions(stack_graph, landed, remote, local)
        == expected
    )


def test_connected_revisions():
    # O1 <- O2 also depends on L, but isn't connected to A <- B without it.
    stack_graph = {"A": [], "B": ["A"], "O1": [], "O2": ["O1"]}
    assert reorganise.connected_revisions(stack_graph, ["B"]) == {
        "A": [],
        "B": ["A"],
    }


def mock_reorg_stack(
    stack_graph: dict[str, tuple[str, ...]], local: str
) -> tuple[mock.Mock, mock.Mock]:
    """Return a conduit and repository for reorganising a mocked stack.

    The conduit has the revisions of `stack_graph`, named `PHID-<letter>`, and the
    repository's local stack is `local`'s letters.
    """
    ids = {phid: index + 1 for index, phid in enumerate(sorted(stack_graph))}
    m_conduit = mock.Mock()
    m_conduit.get_revisions.return_value = [
        Revision(id=id, phid=phid, stack_graph=stack_graph) for phid, id in ids.items()
    ]
    m_conduit.ids_to_phids.return_value = [f"PHID-{letter}" for letter in local]
    m_repo = mock.Mock()
    m_repo.commit_stack.return_value = [
        Commit(rev_id=ids[f"PHID-{letter}"], name=letter) for letter in local
    ]
    return m_conduit, m_repo


def test_reorg_without_force_refuses_a_non_linear_stack():
    """`reorg` refuses a stack where a revision has two children.

    It stops before changing anything and suggests `--force`, which `submit`
    includes in its advice after inserting a revision.
    """

    class Args(argparse.Namespace):
        yes = False
        force = False
        no_abandon = False
        no_abandon_unconnected = False
        no_hyperlinks = False
        verbose = False
        start_rev = "start"
        end_rev = "."

    # The stack after submitting N inserted between A and B: A has two children.
    m_conduit, m_repo = mock_reorg_stack(
        {"PHID-A": (), "PHID-N": ("PHID-A",), "PHID-B": ("PHID-A",)}, "ANB"
    )

    with (
        mock.patch.object(reorganise, "augment_commits_from_body"),
        mock.patch.object(reorganise, "prompt") as m_prompt,
        mock.patch.object(reorganise, "logger") as m_logger,
        pytest.raises(exceptions.Error, match="D1 has multiple children"),
    ):
        reorganise.reorganise(repo_session(m_repo, conduit=m_conduit), Args())

    m_logger.warning.assert_any_call(Contains("try using --force"))
    m_prompt.assert_not_called()
    m_conduit.apply_transactions_to_revision.assert_not_called()


def test_reorg_without_force_links_a_new_revision_below_the_stack():
    """After submitting N below A <- B, N has no parent or child to conflict with."""
    m_conduit, m_repo = mock_reorg_stack(
        {"PHID-N": (), "PHID-A": (), "PHID-B": ("PHID-A",)}, "NAB"
    )

    with (
        mock.patch.object(reorganise, "augment_commits_from_body"),
        mock.patch.object(reorganise, "show_revision_glossary"),
    ):
        reorganise.reorganise_inner(
            repo_session(m_repo, conduit=m_conduit), reorganise.ReorgOptions(yes=True)
        )

    m_conduit.apply_transactions_to_revision.assert_called()


@pytest.mark.parametrize("no_abandon", [False, True])
def test_reorg_of_a_sub_range_abandons_the_rest_of_the_stack(no_abandon):
    """`reorg` on part of a stack plans to abandon the rest of it.

    `submit`'s advice warns about this when the stack goes beyond the range.
    """
    m_conduit, m_repo = mock_reorg_stack(
        {
            "PHID-A": (),
            "PHID-B": ("PHID-A",),
            "PHID-C": ("PHID-B",),
            "PHID-D": ("PHID-C",),
        },
        "CB",
    )

    with (
        mock.patch.object(reorganise, "augment_commits_from_body"),
        mock.patch.object(reorganise, "show_revision_glossary"),
    ):
        reorganise.reorganise_inner(
            repo_session(m_repo, conduit=m_conduit),
            reorganise.ReorgOptions(yes=True, no_abandon=no_abandon),
        )

    transactions = {
        call.kwargs["rev_id"]: call.kwargs["transactions"]
        for call in m_conduit.apply_transactions_to_revision.call_args_list
    }
    abandoned = {
        phid
        for phid, edits in transactions.items()
        if Transaction(TransactionType.ABANDON, True) in edits
    }
    assert abandoned == (set() if no_abandon else {"PHID-A", "PHID-D"})
    assert (
        Transaction(TransactionType.CHILDREN_REMOVE, ("PHID-B",))
        in transactions["PHID-A"]
    ), "A is unlinked from B either way."
