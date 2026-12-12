"""Shared fixtures for IRCBotManager tests."""

import json
import tempfile

import pytest

from dccbot.manager import IRCBotManager


@pytest.fixture
def config_file():
    """Create a temporary config file for testing."""
    config = {
        "servers": {
            "irc.example.com": {
                "nick": "testbot",
                "channels": ["#test"],
            }
        },
        "default_download_path": "/tmp/downloads",
        "max_file_size": 1000000,
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        return f.name


@pytest.fixture
def manager(config_file):
    """Create an IRCBotManager instance for testing."""
    return IRCBotManager(config_file)
