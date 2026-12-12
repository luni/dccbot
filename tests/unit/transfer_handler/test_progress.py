"""Progress accounting tests for TransferHandler."""

import asyncio
import struct
import time
from unittest.mock import MagicMock, mock_open, patch

import pytest

from dccbot.transfer_handler import TransferHandler


from tests.unit.transfer_handler.helpers import _make_bot_with_transfer, _make_transfer


def test_on_dccmsg_updates_channel_activity_and_progress_fields():
    """Test transfer progress updates channel activity and progress markers."""
    dcc = MagicMock()
    transfer = _make_transfer(size=100, offset=0)
    transfer["bytes_received"] = 20
    transfer["last_progress_bytes_received"] = 0
    transfer["last_progress_update"] = time.time() - 10
    transfer["percent"] = 0
    bot = _make_bot_with_transfer(dcc, transfer)
    bot.joined_channels = {"#room": 1.0}
    bot.bot_channel_map = {"sender": {"#room"}}
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = [b"abc"]

    with patch("builtins.open", mock_open()):
        handler.on_dccmsg(dcc, event)

    assert bot.joined_channels["#room"] > 1.0
    assert transfer["percent"] >= 20
    assert transfer["last_progress_bytes_received"] >= 20


def test_on_dcc_disconnect_updates_channel_activity(tmp_path):
    """Test disconnect refreshes channel activity for mapped sender."""
    dcc = MagicMock()
    file_path = tmp_path / "file.bin"
    file_path.write_bytes(b"x" * 4)
    transfer = _make_transfer(size=4)
    transfer["bytes_received"] = 4
    transfer["file_path"] = str(file_path)
    bot = _make_bot_with_transfer(dcc, transfer)
    bot.joined_channels = {"#room": 1.0}
    bot.bot_channel_map = {"sender": {"#room"}}
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = []

    before = bot.joined_channels["#room"]
    handler.on_dcc_disconnect(dcc, event)
    assert bot.joined_channels["#room"] > before


def test_touch_channel_activity_does_not_create_phantom_channels():
    """Activity updates should not add channels the bot has actually left."""
    dcc = MagicMock()
    bot = MagicMock()
    bot.joined_channels = {"#other": 1.0}
    bot.bot_channel_map = {"sender": {"#room", "#other"}}
    transfer = {"nick": "Sender"}
    handler = TransferHandler(bot)

    before = bot.joined_channels["#other"]
    handler._touch_channel_activity(transfer)
    assert bot.joined_channels["#other"] > before
    assert "#room" not in bot.joined_channels


def test_update_progress_skips_zero_size():
    """size=0 transfers must return early without dividing by zero."""
    bot = MagicMock()
    handler = TransferHandler(bot)
    transfer = _make_transfer(size=0)
    handler._update_progress(transfer)
    assert transfer["percent"] == 0


def test_update_progress_size_one_still_updates():
    """A size=1 transfer is still valid and must update progress."""
    bot = MagicMock()
    handler = TransferHandler(bot)
    transfer = _make_transfer(size=1)
    transfer["bytes_received"] = 1
    transfer["last_progress_update"] = 0.0

    with patch("dccbot.transfer_handler.time.time", return_value=100.0):
        handler._update_progress(transfer)
    assert transfer["percent"] == 100


def test_update_progress_full_percent_is_100():
    """Complete progress reports exactly 100%."""
    bot = MagicMock()
    handler = TransferHandler(bot)
    transfer = _make_transfer(size=100)
    transfer["bytes_received"] = 100
    transfer["last_progress_update"] = 0.0

    with patch("dccbot.transfer_handler.time.time", return_value=100.0):
        handler._update_progress(transfer)
    assert transfer["percent"] == 100


def test_update_progress_exactly_ten_percent_updates():
    """A jump of exactly 10 percent must trigger an update."""
    bot = MagicMock()
    handler = TransferHandler(bot)
    transfer = _make_transfer(size=1000)
    transfer["bytes_received"] = 100  # exactly +10%
    transfer["last_progress_update"] = 50.0

    with patch("dccbot.transfer_handler.time.time", return_value=51.0):
        handler._update_progress(transfer)
    assert transfer["percent"] == 10
    assert transfer["last_progress_update"] == 51.0


def test_update_progress_exactly_five_seconds_updates():
    """A small jump updates once the last update was exactly 5s ago."""
    bot = MagicMock()
    handler = TransferHandler(bot)
    transfer = _make_transfer(size=1000)
    transfer["bytes_received"] = 50  # 5% jump < 10%
    transfer["last_progress_update"] = 50.0

    with patch("dccbot.transfer_handler.time.time", return_value=55.0):
        handler._update_progress(transfer)
    assert transfer["percent"] == 5
    assert transfer["last_progress_update"] == 55.0
    assert transfer["last_progress_bytes_received"] == 50


def test_update_progress_computes_percent():
    """Progress percent reflects bytes_received + offset over size."""
    bot = MagicMock()
    handler = TransferHandler(bot)
    transfer = _make_transfer(size=200, offset=50)
    transfer["bytes_received"] = 50
    transfer["last_progress_update"] = time.time() - 60

    handler._update_progress(transfer)
    assert transfer["percent"] == 50


def test_update_progress_truncates_at_exact_boundary():
    """Percent must be 100*x/size truncated, not a different scaling factor."""
    bot = MagicMock()
    handler = TransferHandler(bot)
    transfer = _make_transfer(size=400)
    transfer["bytes_received"] = 199  # 100*199/400 = 49.75 -> 49; 101*x would give 50
    transfer["last_progress_update"] = time.time() - 60

    handler._update_progress(transfer)
    assert transfer["percent"] == 49


def test_update_progress_throttles_small_jumps():
    """Small progress deltas within 5s must not trigger an update."""
    bot = MagicMock()
    handler = TransferHandler(bot)
    transfer = _make_transfer(size=1000)
    transfer["bytes_received"] = 50  # 5% jump < 10%
    transfer["last_progress_update"] = time.time() - 1
    before = transfer["last_progress_update"]

    handler._update_progress(transfer)
    assert transfer["last_progress_update"] == before
    assert transfer["percent"] == 0


def test_update_progress_updates_on_large_jump():
    """A >=10% jump triggers an update even within 5s."""
    bot = MagicMock()
    handler = TransferHandler(bot)
    transfer = _make_transfer(size=1000)
    transfer["bytes_received"] = 150  # 15% jump
    transfer["last_progress_update"] = time.time() - 1

    handler._update_progress(transfer)
    assert transfer["percent"] == 15
    assert transfer["last_progress_bytes_received"] == 150
    assert transfer["last_progress_update"] > time.time() - 5


def test_update_progress_updates_after_5s():
    """Progress updates after 5s even with a small percent jump."""
    bot = MagicMock()
    handler = TransferHandler(bot)
    transfer = _make_transfer(size=1000)
    transfer["bytes_received"] = 50  # 5% jump < 10%
    transfer["last_progress_update"] = time.time() - 10

    handler._update_progress(transfer)
    assert transfer["percent"] == 5
    assert transfer["last_progress_bytes_received"] == 50
