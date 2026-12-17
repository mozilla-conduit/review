# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

import argparse
import unittest
from unittest import mock

import pytest
from callee import Contains

from mozphab import exceptions
from mozphab.commands import abandon
from mozphab.config import Config
from mozphab.models import Revision, RevisionStatus, Transaction, TransactionType


class TestCheckRevisionId(unittest.TestCase):
    """Test the revision ID validation functionality."""

    def test_single_ids(self):
        """Test parsing single revision IDs."""
        # Basic integer
        result = abandon.check_revision_id("123")
        assert result == 123

        # D-prefixed
        result = abandon.check_revision_id("D456")
        assert result == 456

    def test_urls(self):
        """Test parsing Phabricator URLs."""
        # HTTPS URL
        result = abandon.check_revision_id(
            "https://phabricator.services.mozilla.com/D12345"
        )
        assert result == 12345

        # HTTP URL
        result = abandon.check_revision_id("http://phabricator.example.com/D678")
        assert result == 678

    def test_invalid_format(self):
        """Test that invalid formats raise errors."""
        with pytest.raises(argparse.ArgumentTypeError) as cm:
            abandon.check_revision_id("invalid")
        assert "Invalid Revision ID" in str(cm.value)

        with pytest.raises(argparse.ArgumentTypeError) as cm:
            abandon.check_revision_id("D")
        assert "Invalid Revision ID" in str(cm.value)

        with pytest.raises(argparse.ArgumentTypeError) as cm:
            abandon.check_revision_id("123-125")
        assert "Invalid Revision ID" in str(cm.value)


class TestAbandonRevisions(unittest.TestCase):
    """Test the main abandon functionality."""

    def setUp(self):
        """Set up test fixtures."""
        self.mock_revisions = [
            Revision(
                id=123,
                phid="PHID-DREV-123",
                title="Test revision 123",
                status=RevisionStatus.NEEDS_REVIEW,
            ),
            Revision(
                id=124,
                phid="PHID-DREV-124",
                title="Test revision 124",
                status=RevisionStatus.ABANDONED,
            ),
            Revision(
                id=125,
                phid="PHID-DREV-125",
                title="Test revision 125",
                status=RevisionStatus.ACCEPTED,
            ),
        ]

    def test_abandon_revisions_success(self):
        """Test successful abandonment of revisions."""
        mock_conduit = mock.MagicMock()
        # Setup mocks
        mock_conduit.check.return_value = True
        mock_conduit.get_revisions.return_value = [
            self.mock_revisions[0],
            self.mock_revisions[2],
        ]

        # Call function
        abandon.abandon_revisions(
            mock_conduit, abandon.AbandonOptions(revision_ids=(123, 125), yes=True)
        )

        # Verify API calls
        mock_conduit.check.assert_called_once()
        mock_conduit.get_revisions.assert_called_once_with(ids=(123, 125))

        # Verify abandonment calls
        expected_calls = [
            mock.call(
                rev_id="PHID-DREV-123",
                transactions=[Transaction(TransactionType.ABANDON, True)],
            ),
            mock.call(
                rev_id="PHID-DREV-125",
                transactions=[Transaction(TransactionType.ABANDON, True)],
            ),
        ]
        mock_conduit.apply_transactions_to_revision.assert_has_calls(expected_calls)

    def test_abandon_already_abandoned(self):
        """Test handling of already abandoned revisions."""
        mock_conduit = mock.MagicMock()
        # Setup mocks
        mock_conduit.check.return_value = True
        mock_conduit.get_revisions.return_value = [
            self.mock_revisions[1]
        ]  # Already abandoned

        # Call function
        with self.assertLogs() as logging_watcher:
            abandon.abandon_revisions(
                mock_conduit, abandon.AbandonOptions(revision_ids=(124,), yes=True)
            )

        # Verify no abandonment calls were made
        mock_conduit.apply_transactions_to_revision.assert_not_called()

        # Verify warning was logged
        assert (
            Contains("All specified revisions are already abandoned.")
            in logging_watcher.output
        )

    def test_abandon_connection_failure(self):
        """Test handling of connection failures."""
        mock_conduit = mock.MagicMock()
        mock_conduit.check.return_value = False

        with pytest.raises(exceptions.Error) as cm:
            abandon.abandon_revisions(
                mock_conduit, abandon.AbandonOptions(revision_ids=(123,), yes=True)
            )

        assert "Failed to use Conduit API" in str(cm.value)

    def test_abandon_revisions_not_found(self):
        """Test handling of revisions not found."""
        mock_conduit = mock.MagicMock()
        mock_conduit.check.return_value = True
        mock_conduit.get_revisions.return_value = []

        with pytest.raises(exceptions.Error) as cm:
            abandon.abandon_revisions(
                mock_conduit, abandon.AbandonOptions(revision_ids=(999,), yes=True)
            )

        assert "No revisions found" in str(cm.value)

    @mock.patch("mozphab.commands.abandon.prompt")
    def test_abandon_with_confirmation_no(self, mock_prompt):
        """Test abandonment with confirmation prompt answering No."""
        mock_conduit = mock.MagicMock()
        # Setup mocks
        mock_conduit.check.return_value = True
        mock_conduit.get_revisions.return_value = [self.mock_revisions[0]]
        mock_prompt.return_value = "No"

        # Call function
        abandon.abandon_revisions(
            mock_conduit, abandon.AbandonOptions(revision_ids=(123,))
        )

        # Verify prompt was called
        mock_prompt.assert_called_once_with("Abandon these revisions?", ["Yes", "No"])

        # Verify no abandonment calls were made
        mock_conduit.apply_transactions_to_revision.assert_not_called()

    @mock.patch("mozphab.commands.abandon.prompt")
    def test_abandon_with_confirmation_yes(self, mock_prompt):
        """Test abandonment with confirmation prompt answering Yes."""
        mock_conduit = mock.MagicMock()
        # Setup mocks
        mock_conduit.check.return_value = True
        mock_conduit.get_revisions.return_value = [self.mock_revisions[0]]
        mock_prompt.return_value = "Yes"

        # Call function
        abandon.abandon_revisions(
            mock_conduit, abandon.AbandonOptions(revision_ids=(123,))
        )

        # Verify prompt was called
        mock_prompt.assert_called_once_with("Abandon these revisions?", ["Yes", "No"])

        # Verify abandonment call was made
        mock_conduit.apply_transactions_to_revision.assert_called_once_with(
            rev_id="PHID-DREV-123",
            transactions=[Transaction(TransactionType.ABANDON, True)],
        )

    def test_abandon_mixed_statuses(self):
        """Test abandonment with mixed revision statuses."""
        mock_conduit = mock.MagicMock()
        # Setup mocks
        mock_conduit.check.return_value = True
        mock_conduit.get_revisions.return_value = self.mock_revisions  # Mix of statuses

        # Call function
        with self.assertLogs() as logging_watcher:
            abandon.abandon_revisions(
                mock_conduit,
                abandon.AbandonOptions(revision_ids=(123, 124, 125), yes=True),
            )

        # Verify only non-abandoned revisions were processed
        expected_calls = [
            mock.call(
                rev_id="PHID-DREV-123",
                transactions=[Transaction(TransactionType.ABANDON, True)],
            ),
            mock.call(
                rev_id="PHID-DREV-125",
                transactions=[Transaction(TransactionType.ABANDON, True)],
            ),
        ]
        mock_conduit.apply_transactions_to_revision.assert_has_calls(expected_calls)

        # Verify already abandoned message was logged
        assert Contains("Already abandoned: D124") in logging_watcher.output


class TestAbandonMainFunction(unittest.TestCase):
    """Test the main abandon function."""

    @mock.patch("mozphab.commands.abandon.abandon_revisions")
    def test_abandon_main_success(self, mock_abandon_revisions):
        """Test successful execution of main abandon function."""
        # Setup args with revision IDs (parsed by argparse)
        args = argparse.Namespace(revisions=[123, 124], yes=False)

        # Call function
        session = mock.MagicMock()
        abandon.abandon(session, args)

        # Verify calls
        mock_abandon_revisions.assert_called_once_with(
            session.conduit, abandon.AbandonOptions(revision_ids=(123, 124))
        )

    @mock.patch("mozphab.commands.abandon.abandon_revisions")
    def test_abandon_main_error_propagation(self, mock_abandon_revisions):
        """Test that errors are properly propagated."""
        # Setup mock to raise error
        mock_abandon_revisions.side_effect = exceptions.Error("Test error")
        args = argparse.Namespace(revisions=[123], yes=False)

        # Verify error is propagated
        with pytest.raises(exceptions.Error) as cm:
            abandon.abandon(mock.MagicMock(), args)

        assert str(cm.value) == "Test error"


class TestAbandonParser(unittest.TestCase):
    """Test the argument parser setup."""

    def test_add_parser(self):
        """Test that the parser is configured correctly."""
        # Create a parent parser to add our command to
        parent_parser = argparse.ArgumentParser()
        subparsers = parent_parser.add_subparsers()

        # Add our abandon parser
        abandon.add_parser(subparsers, Config(should_access_file=False))

        # Test parsing valid arguments (check_revision_id converts to int)
        args = parent_parser.parse_args(["abandon", "D123", "D124"])
        assert args.revisions == [123, 124]
        assert not args.yes

        # Test with --yes flag
        args = parent_parser.parse_args(["abandon", "--yes", "D123"])
        assert args.revisions == [123]
        assert args.yes

        # Test with -y flag
        args = parent_parser.parse_args(["abandon", "-y", "D123"])
        assert args.revisions == [123]
        assert args.yes
