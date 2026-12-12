"""Bot registry tests for IRCBotManager."""

import asyncio
import json
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web

from dccbot.manager import IRCBotManager, cleanup_background_tasks, start_background_tasks


@pytest.mark.asyncio
async def test_get_bot_creates_new_bot(manager):
    """Test that get_bot creates a new bot if it doesn't exist."""
    with patch("dccbot.manager.IRCBot") as mock_ircbot:
        mock_bot = AsyncMock()
        mock_ircbot.return_value = mock_bot

        bot = await manager.get_bot("irc.example.com")
        assert bot == mock_bot
        mock_bot.connect.assert_called_once()


@pytest.mark.asyncio
async def test_get_bot_returns_existing_bot(manager):
    """Test that get_bot returns existing bot."""
    with patch("dccbot.manager.IRCBot") as mock_ircbot:
        mock_bot = AsyncMock()
        mock_ircbot.return_value = mock_bot

        bot1 = await manager.get_bot("irc.example.com")
        bot2 = await manager.get_bot("irc.example.com")
        assert bot1 == bot2
        # connect should only be called once
        assert mock_bot.connect.call_count == 1


@pytest.mark.asyncio
async def test_get_bot_matches_mixed_case_server(manager):
    """Test that get_bot is case-insensitive for server addresses."""
    with patch("dccbot.manager.IRCBot") as mock_ircbot:
        mock_bot = AsyncMock()
        mock_ircbot.return_value = mock_bot

        bot1 = await manager.get_bot("irc.example.com")
        bot2 = await manager.get_bot("IRC.Example.COM")
        bot3 = await manager.get_bot("irc.Example.Com")
        assert bot1 == bot2 == bot3
        # connect should only be called once despite different cases
        assert mock_bot.connect.call_count == 1


@pytest.mark.asyncio
async def test_get_bot_unknown_server(manager):
    """Test get_bot with unknown server and no default config."""
    with pytest.raises(ValueError, match="No configuration found"):
        await manager.get_bot("unknown.server")


@pytest.mark.asyncio
async def test_get_bot_connect_failure_not_cached(manager):
    """Test failed bot connection does not leave stale cache entry."""
    with patch("dccbot.manager.IRCBot") as mock_ircbot:
        mock_bot = AsyncMock()
        mock_bot.connect.side_effect = RuntimeError("connect failed")
        mock_ircbot.return_value = mock_bot

        with pytest.raises(RuntimeError, match="connect failed"):
            await manager.get_bot("irc.example.com")

        assert manager.bots.get("irc.example.com") is None


@pytest.mark.asyncio
async def test_get_bot_with_default_config():
    """Test get_bot with default server config."""
    config = {
        "servers": {},
        "default_server_config": {
            "nick": "defaultbot",
        },
        "default_download_path": "/tmp/downloads",
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    manager = IRCBotManager(config_file)

    with patch("dccbot.manager.IRCBot") as mock_ircbot:
        mock_bot = AsyncMock()
        mock_ircbot.return_value = mock_bot

        bot = await manager.get_bot("any.server")
        assert bot == mock_bot
