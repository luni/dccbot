"""Shared fixtures for IRCBot tests."""

from unittest.mock import MagicMock

import pytest

from dccbot.ircbot import IRCBot


@pytest.fixture
def mock_bot_manager():
    """Create a mock bot manager."""
    manager = MagicMock()
    manager.config = {}
    return manager


@pytest.fixture
def bot_factory(mock_bot_manager, loop_patch):
    """Factory to build IRCBot instances with shared defaults."""

    def _create_bot(
        *,
        server_config: dict | None = None,
        allowed_mimetypes: list[str] | None = None,
        max_file_size: int = 1_000_000,
        download_path: str = "/tmp/downloads",
        manager=None,
    ) -> IRCBot:
        base_config = {"nick": "testbot", "channels": ["#test"]}
        if server_config:
            base_config.update(server_config)

        bot = IRCBot(
            server="irc.example.com",
            server_config=base_config,
            download_path=download_path,
            allowed_mimetypes=allowed_mimetypes if allowed_mimetypes is not None else ["application/x-bittorrent"],
            max_file_size=max_file_size,
            bot_manager=manager or mock_bot_manager,
        )
        bot.registered_event.set()
        transport = MagicMock()
        transport.is_closing.return_value = False
        bot.connection.transport = transport
        return bot

    return _create_bot


@pytest.fixture
def bot(bot_factory):
    """Default IRCBot instance for tests."""

    return bot_factory()
