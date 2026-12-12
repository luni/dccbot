"""ACK behavior tests for TransferHandler."""

import asyncio
import struct
import time
from unittest.mock import MagicMock, mock_open, patch

import pytest

from dccbot.transfer_handler import TransferHandler


from tests.unit.transfer_handler.helpers import _make_bot_with_transfer, _make_transfer


def test_on_dccmsg_sends_32bit_ack():
    """Test transfer handler sends 32-bit ACK for regular file sizes."""
    dcc = MagicMock()
    transfer = _make_transfer(size=1024)
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = [b"abc"]

    with patch("builtins.open", mock_open()):
        handler.on_dccmsg(dcc, event)

    dcc.send_bytes.assert_called_once_with(struct.pack("!I", 3))


def test_on_dccmsg_sends_64bit_ack():
    """Test transfer handler sends 64-bit ACK for large file sizes."""
    dcc = MagicMock()
    transfer = _make_transfer(size=5 * 1024 * 1024 * 1024)
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = [b"abc"]

    with patch("builtins.open", mock_open()):
        handler.on_dccmsg(dcc, event)

    dcc.send_bytes.assert_called_once_with(struct.pack("!Q", 3))


def test_ack_coalescing_skips_burst_acks():
    """Back-to-back chunks produce a single pending coalesced ACK."""
    dcc = MagicMock()
    transfer = _make_transfer(size=1 << 20)
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)

    with (
        patch("builtins.open", mock_open()),
        patch("dccbot.transfer_handler.time.time", side_effect=[100.0, 100.001, 100.0015]),
    ):
        for chunk in (b"a", b"b", b"c"):
            event = MagicMock()
            event.arguments = [chunk]
            handler.on_dccmsg(dcc, event)

    # First chunk ACKs immediately, the rest are coalesced.
    assert dcc.send_bytes.call_count == 1
    bot.loop.call_later.assert_called_once()

    with patch("dccbot.transfer_handler.time.time", return_value=100.011):
        handler._ack_flush_timeout(dcc, transfer)
    assert dcc.send_bytes.call_count == 2
    dcc.send_bytes.assert_called_with(struct.pack("!I", 3))


def test_ack_coalescing_disabled_when_sender_waits():
    """A stalled flush disables coalescing for the transfer."""
    dcc = MagicMock()
    transfer = _make_transfer(size=1 << 20)
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)

    with patch("builtins.open", mock_open()):
        event = MagicMock()
        event.arguments = [b"a"]
        handler.on_dccmsg(dcc, event)
        event.arguments = [b"b"]
        handler.on_dccmsg(dcc, event)

    # Simulate the flush firing after the burst ended with no new chunk.
    transfer["last_chunk_time"] = time.time() - 1
    handler._ack_flush_timeout(dcc, transfer)
    assert transfer["no_ack_coalesce"] is True

    # Next chunk ACKs immediately again.
    transfer["last_chunk_time"] = time.time() - 0.001
    dcc.send_bytes.reset_mock()
    with patch("builtins.open", mock_open()):
        event.arguments = [b"c"]
        handler.on_dccmsg(dcc, event)
    dcc.send_bytes.assert_called_once()


def test_ack_final_chunk_always_sent_immediately():
    """The completing chunk ACKs without waiting for a flush."""
    dcc = MagicMock()
    transfer = _make_transfer(size=4)
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)

    with patch("builtins.open", mock_open()):
        for chunk in (b"ab", b"cd"):
            event = MagicMock()
            event.arguments = [chunk]
            handler.on_dccmsg(dcc, event)

    dcc.send_bytes.assert_called_with(struct.pack("!I", 4))


def test_send_ack_includes_offset():
    """The ACK must acknowledge offset + bytes_received, not just received."""
    dcc = MagicMock()
    transfer = _make_transfer(size=1024, offset=100)
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = [b"abc"]

    with patch("builtins.open", mock_open()):
        handler.on_dccmsg(dcc, event)

    dcc.send_bytes.assert_called_once_with(struct.pack("!I", 103))


def test_send_ack_32bit_unsigned_at_high_offset():
    """A 32-bit ACK above 2**31 must not overflow signed packing."""
    dcc = MagicMock()
    transfer = _make_transfer(size=3 * 1024 * 1024 * 1024, offset=2 * 1024 * 1024 * 1024)
    transfer["bytes_received"] = 600 * 1024 * 1024
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = [b"abc"]

    with patch("builtins.open", mock_open()):
        handler.on_dccmsg(dcc, event)

    dcc.send_bytes.assert_called_once_with(struct.pack("!I", 2 * 1024 * 1024 * 1024 + 600 * 1024 * 1024 + 3))
