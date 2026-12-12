"""Chunk and MIME validation tests for TransferHandler."""

import asyncio
import struct
import time
from unittest.mock import MagicMock, mock_open, patch

import pytest

from dccbot.transfer_handler import TransferHandler


from tests.unit.transfer_handler.helpers import _make_bot_with_transfer, _make_transfer


def test_on_dccmsg_unknown_connection():
    """Test unknown DCC connections are ignored safely."""
    dcc = MagicMock()
    bot = MagicMock()
    bot.current_transfers = {}
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = [b"abc"]

    handler.on_dccmsg(dcc, event)
    dcc.send_bytes.assert_not_called()


def test_on_dccmsg_rejects_mime_and_disconnects():
    """Test transfer handler rejects invalid MIME on first chunk."""
    dcc = MagicMock()
    transfer = _make_transfer(size=1024)
    bot = _make_bot_with_transfer(dcc, transfer)
    bot.allowed_mimetypes = ["video/mp4"]
    bot.mime_checker.from_buffer.return_value = "text/plain"
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = [b"abc"]

    with patch("builtins.open", mock_open()) as mocked_open:
        handler.on_dccmsg(dcc, event)

    assert transfer["status"] == "error"
    assert "Invalid MIME type" in transfer["error"]
    dcc.disconnect.assert_called_once()
    # A rejected chunk must not be written or acknowledged.
    mocked_open().write.assert_not_called()
    dcc.send_bytes.assert_not_called()


def test_on_dccmsg_mime_check_exception_aborts_without_write():
    """A crashing MIME checker aborts the transfer without writing the chunk."""
    dcc = MagicMock()
    transfer = _make_transfer(size=1024)
    bot = _make_bot_with_transfer(dcc, transfer)
    bot.allowed_mimetypes = ["video/mp4"]
    bot.mime_checker.from_buffer.side_effect = RuntimeError("parser boom")
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = [b"abc"]

    with patch("builtins.open", mock_open()) as mocked_open:
        handler.on_dccmsg(dcc, event)

    assert transfer["status"] == "error"
    assert "MIME check failed" in transfer["error"]
    dcc.disconnect.assert_called_once()
    mocked_open().write.assert_not_called()
    dcc.send_bytes.assert_not_called()


def test_on_dccmsg_write_failure_sets_error():
    """Test transfer handler reports write failures."""
    dcc = MagicMock()
    transfer = _make_transfer(size=1024)
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = [b"abc"]

    with patch("builtins.open", side_effect=OSError("disk full")):
        handler.on_dccmsg(dcc, event)

    assert transfer["status"] == "error"
    assert "Error writing to file" in transfer["error"]
    dcc.disconnect.assert_called_once()


def test_on_dccmsg_skips_mime_check_for_completed_transfer():
    """Test transfer handler does not MIME-check already-completed transfers."""
    dcc = MagicMock()
    transfer = _make_transfer(size=1024)
    transfer["completed"] = True
    bot = _make_bot_with_transfer(dcc, transfer)
    bot.allowed_mimetypes = ["video/mp4"]
    bot.mime_checker.from_buffer.return_value = "text/plain"
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = [b"abc"]

    with patch("builtins.open", mock_open()):
        handler.on_dccmsg(dcc, event)

    bot.mime_checker.from_buffer.assert_not_called()
    dcc.disconnect.assert_not_called()
    dcc.send_bytes.assert_called_once()


def test_on_dccmsg_marks_connected_and_in_progress():
    """on_dccmsg should mark the transfer connected and in_progress."""
    dcc = MagicMock()
    transfer = _make_transfer(size=1024)
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = [b"abc"]

    with patch("builtins.open", mock_open()):
        handler.on_dccmsg(dcc, event)

    assert transfer["connected"] is True
    assert transfer["status"] == "in_progress"


def test_on_dccmsg_exact_remaining_chunk_is_accepted():
    """A chunk exactly filling the declared size must not abort."""
    dcc = MagicMock()
    transfer = _make_transfer(size=3)
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = [b"abc"]

    with patch("builtins.open", mock_open()):
        handler.on_dccmsg(dcc, event)

    dcc.disconnect.assert_not_called()
    assert transfer["bytes_received"] == 3


def test_on_dccmsg_accumulates_bytes_across_chunks():
    """bytes_received accumulates across multiple chunks."""
    dcc = MagicMock()
    transfer = _make_transfer(size=10)
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)

    with patch("builtins.open", mock_open()):
        for chunk in (b"abc", b"def"):
            event = MagicMock()
            event.arguments = [chunk]
            handler.on_dccmsg(dcc, event)

    assert transfer["bytes_received"] == 6
    # The second chunk arrived in the same burst - its ACK is coalesced.
    handler._ack_flush_timeout(dcc, transfer)
    dcc.send_bytes.assert_called_with(struct.pack("!I", 6))


def test_on_dccmsg_passes_chunk_data_to_mime_check():
    """The first chunk's bytes must be handed to the MIME checker."""
    dcc = MagicMock()
    transfer = _make_transfer(size=1024)
    bot = _make_bot_with_transfer(dcc, transfer)
    bot.allowed_mimetypes = ["application/octet-stream"]
    bot.mime_checker.from_buffer.return_value = "application/octet-stream"
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = [b"abc"]

    with patch("builtins.open", mock_open()):
        handler.on_dccmsg(dcc, event)

    bot.mime_checker.from_buffer.assert_called_once_with(b"abc")
    dcc.disconnect.assert_not_called()


def test_mime_check_skipped_on_resume():
    """A resumed transfer (offset>0, fresh bytes=0) skips the MIME check."""
    dcc = MagicMock()
    transfer = _make_transfer(size=1024, offset=500)
    bot = _make_bot_with_transfer(dcc, transfer)
    bot.allowed_mimetypes = ["application/octet-stream"]
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = [b"abc"]

    with patch("builtins.open", mock_open()):
        handler.on_dccmsg(dcc, event)

    bot.mime_checker.from_buffer.assert_not_called()
    dcc.send_bytes.assert_called_once()


def test_mime_check_runs_only_on_first_chunk():
    """MIME check must not re-run on subsequent chunks."""
    dcc = MagicMock()
    transfer = _make_transfer(size=1024)
    bot = _make_bot_with_transfer(dcc, transfer)
    bot.allowed_mimetypes = ["application/octet-stream"]
    bot.mime_checker.from_buffer.return_value = "application/octet-stream"
    handler = TransferHandler(bot)

    with patch("builtins.open", mock_open()):
        for chunk in (b"abc", b"def"):
            event = MagicMock()
            event.arguments = [chunk]
            handler.on_dccmsg(dcc, event)

    bot.mime_checker.from_buffer.assert_called_once()


def test_write_failure_does_not_ack():
    """After a write failure the handler must not send an ACK."""
    dcc = MagicMock()
    transfer = _make_transfer(size=1024)
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = [b"abc"]

    with patch("builtins.open", side_effect=OSError("disk full")):
        handler.on_dccmsg(dcc, event)

    dcc.send_bytes.assert_not_called()
    assert transfer["bytes_received"] == 0


def test_on_dccmsg_trailing_bytes_on_complete_transfer_disconnects():
    """Extra bytes after all declared data close the DCC instead of failing."""
    dcc = MagicMock()
    transfer = _make_transfer(size=3)
    transfer["bytes_received"] = 3
    transfer["completed"] = time.time()
    transfer["status"] = "completed"
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = [b"x"]

    handler.on_dccmsg(dcc, event)

    dcc.disconnect.assert_called_once()
    dcc.send_bytes.assert_not_called()
    assert "error" not in transfer
    assert transfer["status"] == "in_progress"  # still tracked; finalize handles completion


def test_on_dccmsg_overshoot_mid_transfer_fails():
    """Overshooting the declared size mid-transfer fails the transfer."""
    dcc = MagicMock()
    transfer = _make_transfer(size=10)
    transfer["bytes_received"] = 5
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = [b"123456"]

    handler.on_dccmsg(dcc, event)

    assert transfer["status"] == "failed"
    assert "more data than declared" in transfer["error"]
    dcc.disconnect.assert_called_once()
    assert dcc not in bot.current_transfers
