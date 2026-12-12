"""Transfer cancellation tests."""

import asyncio
import json
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web

from dccbot.manager import IRCBotManager, cleanup_background_tasks, start_background_tasks


@pytest.mark.asyncio
async def test_cancel_transfer_success(manager):
    """Test successful transfer cancellation."""
    mock_bot = MagicMock()
    mock_dcc = MagicMock()
    transfer = {
        "filename": "test.txt",
        "status": "in_progress",
        "nick": "sender",
    }
    mock_bot.current_transfers = {mock_dcc: transfer}
    manager.bots = {"irc.example.com": mock_bot}
    manager.transfers = {
        "test.txt": [
            {
                "server": "irc.example.com",
                "status": "in_progress",
                "nick": "sender",
            }
        ]
    }

    result = await manager.cancel_transfer("irc.example.com", "sender", "test.txt")
    assert result is True
    assert transfer["status"] == "cancelled"
    assert transfer["error"] == "Cancelled by user"
    mock_dcc.disconnect.assert_called_once()


@pytest.mark.asyncio
async def test_cancel_transfer_matches_mixed_case_server(manager):
    """Test cancel_transfer is case-insensitive for server addresses."""
    mock_bot = MagicMock()
    mock_dcc = MagicMock()
    transfer = {
        "filename": "test.txt",
        "status": "in_progress",
        "nick": "sender",
    }
    mock_bot.current_transfers = {mock_dcc: transfer}
    manager.bots = {"irc.example.com": mock_bot}
    manager.transfers = {
        "test.txt": [
            {
                "server": "IRC.Example.COM",
                "status": "in_progress",
                "nick": "sender",
            }
        ]
    }

    result = await manager.cancel_transfer("IRC.Example.COM", "sender", "test.txt")
    assert result is True
    assert transfer["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cancel_transfer_matches_mixed_case_nick(manager):
    """Test cancel_transfer is case-insensitive for nicks."""
    mock_bot = MagicMock()
    mock_dcc = MagicMock()
    transfer = {
        "filename": "test.txt",
        "status": "in_progress",
        "nick": "Sender",
    }
    mock_bot.current_transfers = {mock_dcc: transfer}
    manager.bots = {"irc.example.com": mock_bot}
    manager.transfers = {
        "test.txt": [
            {
                "server": "irc.example.com",
                "status": "in_progress",
                "nick": "SeNdEr",
            }
        ]
    }

    result = await manager.cancel_transfer("irc.example.com", "sender", "test.txt")
    assert result is True
    assert transfer["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cancel_transfer_started_status(manager):
    """Test cancel_transfer works for transfers that have not received data yet."""
    mock_bot = MagicMock()
    mock_dcc = MagicMock()
    transfer = {
        "filename": "test.txt",
        "status": "started",
        "nick": "sender",
    }
    mock_bot.current_transfers = {mock_dcc: transfer}
    manager.bots = {"irc.example.com": mock_bot}

    result = await manager.cancel_transfer("irc.example.com", "sender", "test.txt")
    assert result is True
    assert transfer["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cancel_transfer_started_status_in_manager_transfers(manager):
    """Test cancel updates a started record in manager.transfers."""
    mock_bot = MagicMock()
    mock_dcc = MagicMock()
    transfer = {
        "filename": "test.txt",
        "status": "started",
        "nick": "sender",
    }
    mock_bot.current_transfers = {mock_dcc: transfer}
    manager.bots = {"irc.example.com": mock_bot}
    manager.transfers = {
        "test.txt": [
            {
                "server": "irc.example.com",
                "status": "started",
                "nick": "sender",
            }
        ]
    }

    result = await manager.cancel_transfer("irc.example.com", "sender", "test.txt")
    assert result is True
    assert manager.transfers["test.txt"][0]["status"] == "cancelled"
    assert manager.transfers["test.txt"][0]["error"] == "Cancelled by user"


@pytest.mark.asyncio
async def test_cancel_transfer_not_found(manager):
    """Test transfer cancellation when transfer not found."""
    mock_bot = MagicMock()
    mock_bot.current_transfers = {}
    manager.bots = {"irc.example.com": mock_bot}

    result = await manager.cancel_transfer("irc.example.com", "sender", "test.txt")
    assert result is False


@pytest.mark.asyncio
async def test_cancel_transfer_bot_not_found(manager):
    """Test transfer cancellation when bot not found."""
    result = await manager.cancel_transfer("unknown.server", "sender", "test.txt")
    assert result is False


@pytest.mark.asyncio
async def test_cancel_transfer_disconnect_exception(manager):
    """Test transfer cancellation with disconnect exception."""
    mock_bot = MagicMock()
    mock_dcc = MagicMock()
    mock_dcc.disconnect.side_effect = Exception("Disconnect failed")
    transfer = {
        "filename": "test.txt",
        "status": "in_progress",
        "nick": "sender",
    }
    mock_bot.current_transfers = {mock_dcc: transfer}
    manager.bots = {"irc.example.com": mock_bot}

    result = await manager.cancel_transfer("irc.example.com", "sender", "test.txt")
    assert result is True
    assert transfer["status"] == "cancelled"
