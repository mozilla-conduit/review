# coding=utf-8
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

import argparse
import re
import sys
from collections import OrderedDict
from collections.abc import Container, Mapping, Sequence
from dataclasses import dataclass

from mozphab.config import Config
from mozphab.exceptions import Error, StackSelectionError
from mozphab.helpers import BUG_ID_RE, augment_commits_from_body, prompt
from mozphab.logger import logger
from mozphab.models import (
    Revision,
    RevisionStatus,
    Transaction,
    TransactionType,
    merge_stack_graphs,
    revision_monogram,
)
from mozphab.repository import Repository, StackSelection
from mozphab.session import RepoSession
from mozphab.spinner import wait_message
from mozphab.telemetry import telemetry


@dataclass(frozen=True)
class ReorgOptions:
    """The command line flags and config knobs that control `reorg`, resolved once."""

    yes: bool = False
    force: bool = False
    no_abandon: bool = False
    no_abandon_unconnected: bool = False
    verbose: bool = False
    hyperlinks: bool = True
    stack: StackSelection = StackSelection()

    @classmethod
    def from_args(cls, args: argparse.Namespace, config: Config) -> ReorgOptions:
        """Build the options from the parsed command line and the user's config."""
        return cls(
            yes=args.yes,
            force=args.force,
            no_abandon=args.no_abandon,
            no_abandon_unconnected=args.no_abandon_unconnected,
            verbose=args.verbose,
            hyperlinks=config.hyperlinks and not args.no_hyperlinks,
            stack=StackSelection(start_rev=args.start_rev, end_rev=args.end_rev),
        )


def create_hyperlink(text: str, url: str) -> str:
    """Create a terminal hyperlink using ANSI escape sequences."""
    return f"\033]8;;{url}\033\\{text}\033]8;;\033\\"


def linkify_revision_id(
    revision_id: str, phab_url: str, hyperlinks_enabled: bool = True
) -> str:
    """Convert revision ID like 'D123456' to a clickable Phabricator link."""
    if not hyperlinks_enabled:
        return revision_id
    # Extract the numeric part (remove 'D' prefix)
    numeric_id = revision_id.removeprefix("D")
    phabricator_url = f"{phab_url}/D{numeric_id}"
    return create_hyperlink(revision_id, phabricator_url)


def linkify_bugs_in_text(
    text: str, bmo_url: str | None, hyperlinks_enabled: bool = True
) -> str:
    """Find bug numbers in text and make them clickable Bugzilla links.

    Text is returned unchanged when the repository has no Bugzilla to link to.
    """
    if not hyperlinks_enabled or not bmo_url:
        return text

    def replace_bug(match: re.Match[str]) -> str:
        bug_number = match.group(1)
        bugzilla_url = f"{bmo_url}/show_bug.cgi?id={bug_number}"
        return create_hyperlink(f"Bug {bug_number}", bugzilla_url)

    return BUG_ID_RE.sub(replace_bug, text)


def to_llist(revisions: list[str]) -> dict[str, str | None]:
    """Converts a list to a linked list.

    Parameters:
        revisions (list): a list of revisions to create a linked list

    Returns (dict) a linked list in the form `dict(rev1="rev2", rev2="rev3", rev3=None)`
    where `rev2` is the child of `rev1` and the parent of `rev3` which has no children.
    """
    llist = {}
    for i, revision in enumerate(revisions):
        child = revisions[i + 1] if i + 1 < len(revisions) else None
        llist[revision] = child
    return llist


def walk_llist(
    llist: dict[str, str | None], allow_multiple_heads: bool = False
) -> list[str]:
    """Parse the llist for multiple heads and return a unique list of elements.

    Parameters:
        llist (dict): A linked list. {A_id: B_id, B_id: None}
        allow_multiple_heads (bool): Fail if multiple heads found.
    """
    referenced_children = [child for child in llist.values() if child]

    # Find head
    head = None
    for parent in sorted(llist.keys()):
        if parent not in referenced_children:
            if head:
                if not allow_multiple_heads:
                    raise Error("Multiple heads found.")
                break
            head = parent
    if not head:
        raise Error("Failed to find head.")

    # Walk list, checking for loops
    nodes: list[str] = []
    while head:
        nodes.append(head)
        child = llist.get(head)
        if child and child in nodes:
            raise Error("Dependency loop")

        head = child

    return nodes


def remove_or_set_child(
    local_list: dict, remote_list: dict, revision: str
) -> Transaction | None:
    """Return a `children.*` transaction for the revision based on remote/local state.

    Return `None` if no transaction is required.
    """
    # Set children if child is present.
    child = local_list[revision]
    if child is not None:
        return Transaction(TransactionType.CHILDREN_SET, (child,))

    # Remove child if the last child is a parent remotely
    if revision in remote_list and remote_list[revision] is not None:
        return Transaction(TransactionType.CHILDREN_REMOVE, (remote_list[revision],))

    # No transaction otherwise.
    return None


def stack_transactions(
    remote_phids: list[str],
    local_phids: list[str],
    abandoned_revisions: Container[str],
    no_abandon: bool = False,
) -> dict[str, list[Transaction]]:
    """Prepare transactions to set the stack as provided in local_phids.

    Returns a dict of transactions for PHID as defined in
    `differential.revision.edit`, in the order they must be applied: see
    `apply_order`.
    """
    remote_list = to_llist(remote_phids)
    local_list = to_llist(local_phids)

    transactions: dict[str, list[Transaction]] = OrderedDict()
    for revision in remote_phids + local_phids:
        transactions[revision] = []

    # Remote child no longer in stack
    remote_revisions_missing_from_local = [
        r for r in remote_phids if r not in local_phids
    ]
    for revision in remote_revisions_missing_from_local:
        child = remote_list[revision]
        if child is not None:
            transactions[revision].append(
                Transaction(TransactionType.CHILDREN_REMOVE, (child,))
            )

        remote_list[revision] = None
        walk_llist(remote_list, allow_multiple_heads=True)

    # New revisions
    local_revisions_missing_from_remote = [
        r for r in local_phids if r not in remote_phids
    ]
    for revision in local_revisions_missing_from_remote:
        child = local_list[revision]

        transaction = remove_or_set_child(local_list, remote_list, revision)
        if transaction:
            transactions[revision].append(transaction)

        remote_list[revision] = child
        walk_llist(remote_list, allow_multiple_heads=True)

    # Modify child
    remote_revisions_found_in_local = [r for r in remote_phids if r in local_phids]
    for revision in remote_revisions_found_in_local:
        if local_list[revision] != remote_list[revision]:
            child = local_list[revision]

            transaction = remove_or_set_child(local_list, remote_list, revision)
            if transaction:
                transactions[revision].append(transaction)

            remote_list[revision] = child
            walk_llist(remote_list, allow_multiple_heads=True)

    # Abandon
    for revision in remote_revisions_missing_from_local:
        if no_abandon:
            # `--no-abandon` should cause revisions to never be abandoned.
            logger.debug(
                f"Skipping abandon transaction for {revision} due to `--no-abandon`."
            )
        elif revision not in abandoned_revisions:
            # Avoid abandoning a revision if it is already in `abandoned` state.
            transactions[revision].append(Transaction(TransactionType.ABANDON, True))

        del remote_list[revision]
        walk_llist(remote_list, allow_multiple_heads=True)

    assert ":".join(walk_llist(remote_list)) == ":".join(walk_llist(local_list))

    return {
        revision: transactions[revision]
        for revision in apply_order(remote_phids, local_phids)
        if transactions[revision]
    }


def apply_order(remote_phids: list[str], local_phids: list[str]) -> list[str]:
    """Return the order in which to edit the revisions of a stack.

    Phabricator rejects any edit that would create a dependency cycle, so the
    order matters when a stack is reordered.  Revisions leaving the stack only
    lose links, which can't create a cycle, so they go first.  The local stack
    is then edited from the top down: a revision is only ever linked to a
    child whose own links are already final, and nothing reachable from there
    can lead back to it.
    """
    leaving = [r for r in dict.fromkeys(remote_phids) if r not in local_phids]
    return leaving + list(reversed(local_phids))


def landed_base_transactions(
    stack_graph: Mapping[str, Sequence[str]],
    landed: set[str],
    remote_phids: list[str],
    local_phids: list[str],
) -> dict[str, list[Transaction]]:
    """Make the bottom of the local stack the only one depending on landed revisions."""
    if not local_phids:
        return {}
    bottom = local_phids[0]
    # The landed revision the stack is based on.
    base = next(
        (
            parent
            for phid in [bottom, *remote_phids, *local_phids]
            for parent in sorted(stack_graph.get(phid, []))
            if parent in landed
        ),
        None,
    )
    transactions = {}
    for phid in local_phids:
        current = {parent for parent in stack_graph.get(phid, []) if parent in landed}
        wanted: set[str] = {base} if base and phid == bottom else set()
        rev_transactions = []
        if current - wanted:
            rev_transactions.append(
                Transaction(
                    TransactionType.PARENTS_REMOVE, tuple(sorted(current - wanted))
                )
            )
        if wanted - current:
            rev_transactions.append(
                Transaction(
                    TransactionType.PARENTS_ADD, tuple(sorted(wanted - current))
                )
            )
        if rev_transactions:
            transactions[phid] = rev_transactions
    return transactions


def connected_revisions(
    stack_graph: Mapping[str, Sequence[str]], phids: list[str]
) -> dict[str, Sequence[str]]:
    """Return the part of `stack_graph` connected to `phids`."""
    connected = set(phids)
    pending = list(phids)
    while pending:
        phid = pending.pop()
        neighbours = [
            *stack_graph.get(phid, []),
            *(child for child, parents in stack_graph.items() if phid in parents),
        ]
        for neighbour in neighbours:
            if neighbour not in connected:
                connected.add(neighbour)
                pending.append(neighbour)
    return {phid: parents for phid, parents in stack_graph.items() if phid in connected}


def convert_stackgraph_to_linear(
    stack_graph: Mapping[str, Sequence[str]],
    phid_to_id: dict[str, int],
) -> dict[str, str | None]:
    """Converts the `stackGraph` data from Phabricator to a linear format.

    Ensures each revision has only a single successor revision.
    """
    linear_stackgraph: dict[str, str | None] = {}

    for successor_phid, predecessor_phid_list in stack_graph.items():
        for predecessor_phid in predecessor_phid_list:
            # If we find a predecessor node in our linear stackgraph then
            # that node has multiple children.
            if predecessor_phid in linear_stackgraph:
                # Get the ID of the revision with multiple children.
                rev_id = phid_to_id[predecessor_phid]

                raise Error(
                    f"Revision {revision_monogram(rev_id)} has multiple children."
                )

            linear_stackgraph[predecessor_phid] = successor_phid

    # Set any heads as having no successor. Heads are in the values of
    # `linear_stackgraph` but not yet added as keys.
    heads = (
        successor
        # Use `list` here to avoid inspecting the list while we iterate over it,
        # causing a `RuntimeError: dictionary changed size during iteration`.
        for successor in list(linear_stackgraph.values())
        if successor and successor not in linear_stackgraph
    )
    for head in heads:
        linear_stackgraph[head] = None

    return linear_stackgraph


def force_stack_transactions(
    remote_phids: list[str],
    local_phids: list[str],
    abandoned_revisions: Container[str],
    no_abandon_unconnected: bool = False,
) -> dict[str, list[Transaction]]:
    """Prepare transactions for force mode: synchronize remote to match local exactly.

    Remote revisions not found locally are unlinked, and abandoned unless
    `no_abandon_unconnected` is set.  Every local revision then has its
    children set to match the local stack, whatever the remote stack looks
    like.

    Returns a dict of transactions for PHID as defined in
    `differential.revision.edit`, in the order they must be applied: see
    `apply_order`.
    """
    local_list = to_llist(local_phids)

    transactions: dict[str, list[Transaction]] = {}
    for revision in apply_order(remote_phids, local_phids):
        if revision in local_list:
            child = local_list[revision]
            transactions[revision] = [
                Transaction(TransactionType.CHILDREN_SET, (child,) if child else ())
            ]
            continue

        transactions[revision] = []
        if not no_abandon_unconnected and revision not in abandoned_revisions:
            transactions[revision].append(Transaction(TransactionType.ABANDON, True))
        transactions[revision].append(Transaction(TransactionType.CHILDREN_SET, ()))

    return transactions


def show_revision_glossary(
    transactions: dict[str, list[Transaction]],
    revisions: list[Revision],
    repo: Repository,
    hyperlinks_enabled: bool = True,
) -> None:
    """Show a glossary with commit messages for all referenced revisions."""
    # Collect all referenced revision PHIDs
    referenced_phids = set()
    for phid, rev_transactions in transactions.items():
        referenced_phids.add(phid)
        for transaction in rev_transactions:
            if transaction.type in (
                TransactionType.CHILDREN_SET,
                TransactionType.CHILDREN_REMOVE,
                TransactionType.PARENTS_ADD,
                TransactionType.PARENTS_REMOVE,
            ) and isinstance(transaction.value, tuple):
                referenced_phids.update(transaction.value)

    if not referenced_phids:
        return

    # Create a mapping from PHID to revision data
    phid_to_revision = {revision.phid: revision for revision in revisions}

    # Display the glossary
    logger.info("")
    logger.info("Referenced revisions:")
    for phid in sorted(
        referenced_phids,
        key=lambda p: phid_to_revision[p].id if p in phid_to_revision else 0,
    ):
        if phid not in phid_to_revision:
            continue
        linked_revision_id = linkify_revision_id(
            phid_to_revision[phid].monogram, repo.phab_url, hyperlinks_enabled
        )
        if phid in phid_to_revision:
            title = phid_to_revision[phid].title
            linked_title = linkify_bugs_in_text(title, repo.bmo_url, hyperlinks_enabled)
            logger.info(" * %s: %s", linked_revision_id, linked_title)
        else:
            logger.info(" * %s: (unknown)", linked_revision_id)


def format_stack(
    phids: list[str],
    title: str,
    phid_to_revision: dict[str, Revision],
    repo: Repository,
    hyperlinks_enabled: bool = True,
) -> None:
    """Format and display a stack of revisions."""
    if not phids:
        logger.info("%s: (empty)", title)
        return
    logger.info("%s:", title)
    # Reverse the order so bottom patch is at the bottom (stack order)
    reversed_phids = list(reversed(phids))
    for phid in reversed_phids:
        linked_revision_id = linkify_revision_id(
            phid_to_revision[phid].monogram, repo.phab_url, hyperlinks_enabled
        )
        if phid in phid_to_revision:
            title_text = phid_to_revision[phid].title
            linked_title_text = linkify_bugs_in_text(
                title_text, repo.bmo_url, hyperlinks_enabled
            )
            logger.info("○ %s %s", linked_revision_id, linked_title_text)
        else:
            logger.info("○ %s (unknown)", linked_revision_id)


def show_verbose_stack_info(
    phabstack_phids: list[str],
    localstack_phids: list[str],
    revisions: list[Revision],
    repo: Repository,
    hyperlinks_enabled: bool = True,
) -> None:
    """Show detailed information about the current and future stack shapes."""
    phid_to_revision = {revision.phid: revision for revision in revisions}

    logger.info("")
    logger.info("Stack reorganization details:")
    format_stack(
        phabstack_phids,
        "Current remote stack",
        phid_to_revision,
        repo,
        hyperlinks_enabled,
    )
    format_stack(
        localstack_phids,
        "Target local stack",
        phid_to_revision,
        repo,
        hyperlinks_enabled,
    )
    logger.info("")


def reorganise_inner(session: RepoSession, options: ReorgOptions) -> None:
    """Reorganise the stack on Phabricator to match the stack in the local VCS."""
    repo = session.repo
    conduit = session.conduit
    telemetry().submission.preparation_time.start()

    # Validate argument combinations
    if options.no_abandon_unconnected and not options.force:
        raise Error("--no-abandon-unconnected can only be used with --force")

    with wait_message("Checking connection to Phabricator."):
        # Check if raw Conduit API can be used
        if not conduit.check():
            raise Error("Failed to use Conduit API")

    # Find and preview commits to submits.
    with wait_message("Looking for commits.."):
        commits = repo.commit_stack()

    if not commits:
        raise Error("Failed to find any commits to reorganise.")

    with wait_message("Loading commits.."):
        augment_commits_from_body(commits)

    if not all(commit.rev_id for commit in commits):
        if options.force:
            raise Error(
                "Force mode requires all local revisions to be present on Phabricator."
            )
        names = [commit.name for commit in commits if commit.rev_id is None]
        plural = len(names) > 1
        raise Error(
            "Found new commit{plural} in the local stack: {names}.\n"
            "Please submit {them} separately and call `moz-phab reorg` again.".format(
                plural="s" if plural else "",
                them="them" if plural else "it",
                names=", ".join(names),
            )
        )

    # Every commit has a revision id, as the check above would have raised otherwise.
    localstack_ids = [commit.rev_id for commit in commits if commit.rev_id]

    logger.warning(
        "Reorganisation based on {} commit{}:".format(
            len(commits),
            "" if len(commits) == 1 else "s",
        )
    )

    # Preload the phabricator stack
    with wait_message("Preloading Phabricator stack revisions..."):
        revisions = conduit.get_revisions(ids=localstack_ids)

    if not revisions:
        raise Error("Could not find revisions on Phabricator.")

    stack_graph = merge_stack_graphs(revisions)

    # Fetch data about any revisions that are missing from local stack.
    revisions = conduit.get_revisions(phids=list(stack_graph.keys()))

    phid_to_id = {revision.phid: revision.id for revision in revisions}

    localstack_phids = conduit.ids_to_phids(localstack_ids)
    # Landed revisions aren't part of the stack to reorganise.
    landed_revisions = {
        revision.phid
        for revision in revisions
        if revision.status == RevisionStatus.PUBLISHED
        and revision.phid not in localstack_phids
    }
    unlanded_stack_graph = connected_revisions(
        {
            phid: [parent for parent in parents if parent not in landed_revisions]
            for phid, parents in stack_graph.items()
            if phid not in landed_revisions
        },
        localstack_phids,
    )

    try:
        # Validate the `stackGraph` field from our remote revisions.
        phabstack = convert_stackgraph_to_linear(unlanded_stack_graph, phid_to_id)
    except Error as e:
        if options.force:
            # Lingering links from abandoned revisions can leave a predecessor
            # with multiple successors, which convert_stackgraph_to_linear
            # rejects. force_stack_transactions only needs the set of remote
            # PHIDs (not their order), so fall back to the graph keys.
            logger.warning(
                "Remote stack has nonlinear links (%s); continuing in force mode.",
                e,
            )
            phabstack = None
        else:
            logger.error("Remote stack is not linear.")
            raise

    if phabstack:
        try:
            phabstack_phids = walk_llist(phabstack)
        except Error:
            if options.force:
                # In force mode, we ignore remote stack structure issues
                logger.warning(
                    "Remote stack is not linear, but continuing in force mode.\n"
                    "Detected stack:\n{}".format(
                        " <- ".join(conduit.phids_to_ids(list(phabstack.keys())))
                    )
                )
                phabstack_phids = list(phabstack.keys())
            else:
                logger.error(
                    "Remote stack is not linear.\nDetected stack:\n{}".format(
                        " <- ".join(conduit.phids_to_ids(list(phabstack.keys())))
                    )
                )
                raise
    elif phabstack is None and unlanded_stack_graph:
        phabstack_phids = list(unlanded_stack_graph.keys())
    else:
        phabstack_phids = []

    abandoned_revisions = {
        revision.phid for revision in revisions if revision.is_abandoned
    }

    if options.force:
        transactions = force_stack_transactions(
            phabstack_phids,
            localstack_phids,
            abandoned_revisions,
            no_abandon_unconnected=options.no_abandon_unconnected,
        )
    else:
        try:
            transactions = stack_transactions(
                phabstack_phids,
                localstack_phids,
                abandoned_revisions,
                no_abandon=options.no_abandon,
            )
        except Error:
            logger.error("Unable to prepare stack transactions.")
            raise

    # No revision of the local stack is an ancestor of a landed one, so editing
    # the links to landed revisions can't create a cycle, whatever the order.
    for phid, rev_transactions in landed_base_transactions(
        stack_graph, landed_revisions, phabstack_phids, localstack_phids
    ).items():
        transactions.setdefault(phid, []).extend(rev_transactions)

    if not transactions:
        logger.info("Reorganisation is not needed.")
        return

    if options.force:
        logger.warning("Stack will be forcibly synchronized:")
    else:
        logger.warning("Stack will be reorganised:")

    for phid, rev_transactions in transactions.items():
        if phid not in phid_to_id:
            # Skip PHIDs that are not in our mapping (can happen in tests)
            continue
        node_id = revision_monogram(phid_to_id[phid])
        linked_node_id = linkify_revision_id(node_id, repo.phab_url, options.hyperlinks)
        if any(
            transaction.type == TransactionType.ABANDON
            for transaction in rev_transactions
        ):
            logger.info(" * {} will be abandoned".format(linked_node_id))
        else:
            for transaction in rev_transactions:
                # The `children.*` transactions hold the child's PHID, if any.
                child_phid = (
                    transaction.value[0]
                    if isinstance(transaction.value, tuple) and transaction.value
                    else None
                )
                if transaction.type == TransactionType.CHILDREN_SET:
                    if child_phid in phid_to_id:  # Has children
                        child_id = revision_monogram(phid_to_id[child_phid])
                        linked_child_id = linkify_revision_id(
                            child_id, repo.phab_url, options.hyperlinks
                        )
                        logger.info(
                            " * {child} will depend on {parent}".format(
                                child=linked_child_id,
                                parent=linked_node_id,
                            )
                        )
                    elif options.force:
                        logger.info(
                            " * {} will have all dependencies removed".format(
                                linked_node_id
                            )
                        )
                if transaction.type == TransactionType.CHILDREN_REMOVE:
                    if child_phid in phid_to_id:
                        child_id = revision_monogram(phid_to_id[child_phid])
                        linked_child_id = linkify_revision_id(
                            child_id, repo.phab_url, options.hyperlinks
                        )
                        logger.info(
                            " * {child} will no longer depend on {parent}".format(
                                child=linked_child_id,
                                parent=linked_node_id,
                            )
                        )
                if transaction.type in (
                    TransactionType.PARENTS_ADD,
                    TransactionType.PARENTS_REMOVE,
                ) and isinstance(transaction.value, tuple):
                    action = (
                        "will depend on"
                        if transaction.type == TransactionType.PARENTS_ADD
                        else "will no longer depend on"
                    )
                    for parent in transaction.value:
                        if parent in phid_to_id:
                            linked_parent_id = linkify_revision_id(
                                revision_monogram(phid_to_id[parent]),
                                repo.phab_url,
                                options.hyperlinks,
                            )
                            logger.info(
                                f" * {linked_node_id} {action} {linked_parent_id}"
                            )

    # Show a glossary with commit messages for all referenced revisions, except in
    # verbose mode.
    if not options.verbose:
        show_revision_glossary(transactions, revisions, repo, options.hyperlinks)
    else:
        # Show verbose information at the bottom
        show_verbose_stack_info(
            phabstack_phids, localstack_phids, revisions, repo, options.hyperlinks
        )

    telemetry().submission.preparation_time.stop()

    if options.yes:
        pass
    else:
        if options.force:
            res = prompt("Perform force synchronization", ["Yes", "No"])
        else:
            res = prompt("Perform reorganisation", ["Yes", "No"])
        if res == "No":
            sys.exit(1)

    telemetry().submission.process_time.start()

    with wait_message("Applying transactions..."):
        for index, (phid, rev_transactions) in enumerate(transactions.items()):
            try:
                conduit.apply_transactions_to_revision(
                    rev_id=phid,
                    transactions=rev_transactions,
                )
            except Error as e:
                # Name the revision the failing transactions belong to, as
                # Phabricator's error message doesn't mention it. Revisions
                # earlier in the loop have already been mutated and are not
                # rolled back, so say the stack is now half-reorganised.
                node_id = (
                    revision_monogram(phid_to_id[phid]) if phid in phid_to_id else phid
                )
                partial = (
                    "\nThe stack has been left partially reorganised: "
                    f"{index} revision(s) were updated before this failure. "
                    "Re-run `moz-phab reorg` once the problem above is "
                    "resolved."
                    if index
                    else ""
                )
                raise Error(f"{node_id}: {e}{partial}") from e

    telemetry().submission.process_time.stop()
    logger.info("Stack has been reorganised.")


def reorganise(session: RepoSession, args: argparse.Namespace) -> None:
    """Reorganise the stack on Phabricator to match the stack in the local VCS."""
    repo = session.repo
    options = ReorgOptions.from_args(args, session.config)
    # Selecting the stack fails like a bad argument would, without the hint
    # about `--force` below.
    repo.select_stack(options.stack)
    try:
        reorganise_inner(session, options)
    except StackSelectionError:
        raise
    except Error as e:
        # Check if the `force` flag was not set and print a hint about --force mode
        if not options.force:
            logger.warning(
                "Reorganisation failed. You might try using --force to bypass "
                "stack structure checks and force synchronization."
            )
        raise e


def add_parser(parser: argparse._SubParsersAction, config: Config) -> None:
    reorg_parser = parser.add_parser("reorg", help="Reorganise commits in Phabricator.")
    reorg_parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Reorganise without confirmation (default: False).",
    )
    reorg_parser.add_argument(
        "--safe-mode",
        dest="safe_mode",
        action="store_true",
        help="Run VCS with only necessary extensions.",
    )
    reorg_parser.add_argument(
        "--upstream",
        "--remote",
        "-u",
        action="append",
        help=(
            "Git only: Set remote to detect the starting commit. Overrides "
            "`git.remote` in config."
        ),
    )
    reorg_parser.add_argument(
        "start_rev",
        nargs="?",
        default="(auto)",
        help="Start revision of range to reorganise (default: detected).",
    )
    reorg_parser.add_argument(
        "end_rev",
        nargs="?",
        default=".",
        help="End revision of range to reorganise (default: current commit).",
    )
    reorg_parser.add_argument(
        "--no-abandon",
        action="store_true",
        dest="no_abandon",
        help="Do not abandon revisions during reorg.",
    )
    reorg_parser.add_argument(
        "--force",
        action="store_true",
        help="Force synchronization: abandon and unlink remote revisions not found "
        "locally, then relink every revision to match local state.",
    )
    reorg_parser.add_argument(
        "--no-abandon-unconnected",
        action="store_true",
        help="When used with --force, do not abandon remote revisions that are not "
        "connected to the local stack. Useful for managing multiple patch series.",
    )
    reorg_parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Show detailed information about stack reorganization, including "
        "previous and future stack shapes.",
    )
    reorg_parser.add_argument(
        "--no-hyperlinks",
        action="store_true",
        help="Disable terminal hyperlinks for revision IDs and bug numbers.",
    )
    # `RepositoryOptions` reads `--path`, which this command lacks.
    reorg_parser.set_defaults(func=reorganise, needs_repo=True, path=None)
