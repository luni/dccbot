"""Manager cleanup tests."""

import asyncio
import json
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web

from dccbot.manager import IRCBotManager, cleanup_background_tasks, start_background_tasks


@pytest.mark.asyncio
async def test_cleanup_transfers(manager):
    """Test cleanup of old transfers."""
    import time

    old_time = time.time() - 100000  # Very old
    manager.transfers = {
        "old_file.txt": [
            {
                "start_time": old_time,
            }
        ],
        "new_file.txt": [
            {
                "start_time": time.time(),
            }
        ],
    }
    manager.transfer_list_timeout = 86400

    await manager._cleanup_transfers()

    assert "old_file.txt" not in manager.transfers
    assert "new_file.txt" in manager.transfers


@pytest.mark.asyncio
async def test_cleanup_bots_idle_server(manager):
    """Test cleanup of idle servers."""
    import time

    mock_bot = AsyncMock()
    mock_bot.joined_channels = {}
    mock_bot.current_transfers = {}
    mock_bot.command_queue = MagicMock()
    mock_bot.command_queue.empty.return_value = True
    mock_bot.send_queue_items = {}
    mock_bot.last_active = time.time() - 2000
    mock_bot.cleanup = AsyncMock()

    manager.bots = {"irc.example.com": mock_bot}
    manager.server_idle_timeout = 1800

    await manager._cleanup_bots()

    mock_bot.disconnect.assert_called_once_with("Idle timeout")
    assert manager.bots.get("irc.example.com") is None


@pytest.mark.asyncio
async def test_cleanup_bots_keeps_server_with_pending_sends(manager):
    """Test that a server with queued xdcc sends is not disconnected as idle."""
    import time

    mock_bot = AsyncMock()
    mock_bot.joined_channels = {}
    mock_bot.current_transfers = {}
    mock_bot.command_queue = MagicMock()
    mock_bot.command_queue.empty.return_value = True
    mock_bot.send_queue_items = {"somebot": [{"message": "xdcc send #2"}]}
    mock_bot.last_active = time.time() - 2000
    mock_bot.cleanup = AsyncMock()

    manager.bots = {"irc.example.com": mock_bot}
    manager.server_idle_timeout = 1800

    await manager._cleanup_bots()

    mock_bot.disconnect.assert_not_called()
    assert manager.bots.get("irc.example.com") is mock_bot


@pytest.mark.asyncio
async def test_cleanup_bots_active_server(manager):
    """Test that active servers are not cleaned up."""
    import time

    mock_bot = AsyncMock()
    mock_bot.joined_channels = {"#test": time.time()}
    mock_bot.current_transfers = {}
    mock_bot.command_queue = MagicMock()
    mock_bot.command_queue.empty.return_value = True
    mock_bot.last_active = time.time()
    mock_bot.cleanup = AsyncMock()

    manager.bots = {"irc.example.com": mock_bot}
    manager.server_idle_timeout = 1800

    await manager._cleanup_bots()

    mock_bot.disconnect.assert_not_called()
    assert manager.bots.get("irc.example.com") is mock_bot


@pytest.mark.asyncio
async def test_cleanup_bots_uses_channel_idle_timeout(manager):
    """bot.cleanup must get the channel timeout, not the server timeout."""
    import time

    mock_bot = AsyncMock()
    mock_bot.joined_channels = {"#test": time.time()}
    mock_bot.current_transfers = {}
    mock_bot.command_queue = MagicMock()
    mock_bot.command_queue.empty.return_value = True
    mock_bot.send_queue_items = {}
    mock_bot.last_active = time.time()
    mock_bot.cleanup = AsyncMock()

    manager.bots = {"irc.example.com": mock_bot}
    manager.server_idle_timeout = 9999
    manager.channel_idle_timeout = 42
    manager.resume_timeout = 7

    await manager._cleanup_bots()

    mock_bot.cleanup.assert_awaited_once_with(42, 7)


@pytest.mark.asyncio
async def test_cleanup_transfers_keeps_active_records(manager):
    """Records still tracked by a live DCC connection never expire."""
    import time

    active = {"filename": "f.bin", "start_time": time.time() - 999999, "status": "in_progress"}
    stale = {"filename": "g.bin", "start_time": time.time() - 999999, "status": "failed"}
    manager.transfers = {"f.bin": [active], "g.bin": [stale]}
    manager.transfer_list_timeout = 10

    bot = MagicMock()
    bot.current_transfers = {MagicMock(): active}
    manager.bots = {"irc.example.com": bot}

    await manager._cleanup_transfers()

    assert manager.transfers["f.bin"] == [active]
    assert "g.bin" not in manager.transfers

    # Once the connection ends, the record expires normally.
    bot.current_transfers = {}
    await manager._cleanup_transfers()
    assert "f.bin" not in manager.transfers
