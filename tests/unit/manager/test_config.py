"""Configuration loading and validation tests."""

import asyncio
import json
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web

from dccbot.manager import IRCBotManager, cleanup_background_tasks, start_background_tasks


def test_load_config_success(manager):
    """Test successful config loading."""
    assert "servers" in manager.config
    assert manager.config["servers"].get("irc.example.com") is not None


def test_load_config_lower_cases_server_keys():
    """Test server config keys are normalized to lowercase."""
    config = {
        "servers": {
            "IRC.Example.COM": {"nick": "testbot"},
        },
        "default_download_path": "/tmp/downloads",
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    manager = IRCBotManager(config_file)
    assert manager.config["servers"].get("irc.example.com") is not None
    assert manager.config["servers"].get("IRC.Example.COM") is None


def test_load_config_lower_cases_ssend_map():
    """Test ssend_map user keys are normalized to lowercase."""
    config = {
        "servers": {"irc.example.com": {"nick": "testbot"}},
        "ssend_map": {"SomeBot": True},
        "default_download_path": "/tmp/downloads",
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    manager = IRCBotManager(config_file)
    assert "somebot" in manager.config["ssend_map"]
    assert "SomeBot" not in manager.config["ssend_map"]


def test_load_config_lower_cases_rewrite_to_ssend():
    """Test rewrite_to_ssend channel values are normalized to lowercase."""
    config = {
        "servers": {
            "irc.example.com": {
                "nick": "testbot",
                "rewrite_to_ssend": ["#Test"],
            },
        },
        "default_download_path": "/tmp/downloads",
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    manager = IRCBotManager(config_file)
    assert manager.config["servers"]["irc.example.com"]["rewrite_to_ssend"] == ["#test"]


def test_load_config_normalizes_channels_and_also_join():
    """Test channels and also_join values are normalized to lowercase."""
    config = {
        "servers": {
            "irc.example.com": {
                "nick": "testbot",
                "channels": ["#Test"],
                "also_join": {
                    "#Test": ["#Extra", "#More"],
                },
            },
        },
        "default_download_path": "/tmp/downloads",
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    manager = IRCBotManager(config_file)
    server_config = manager.config["servers"]["irc.example.com"]
    assert server_config["channels"] == ["#test"]
    assert server_config["also_join"] == {"#test": ["#extra", "#more"]}


def test_load_config_missing_servers():
    """Test config loading with missing servers key."""
    config = {"other_key": "value"}
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    with pytest.raises(ValueError, match="Missing 'servers' key"):
        IRCBotManager(config_file)


def test_load_config_invalid_json():
    """Test config loading with invalid JSON."""
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        f.write("invalid json {")
        config_file = f.name

    with pytest.raises(Exception):
        IRCBotManager(config_file)


def test_load_config_normalizes_legacy_keys(caplog):
    """Test legacy config keys are normalized to canonical names."""
    config = {
        "servers": {"irc.example.com": {"nick": "testbot"}},
        "download_path": "/tmp/legacy-downloads",
        "http": {"bind_addr": "0.0.0.0", "bind_port": 9999},
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    with caplog.at_level("WARNING"):
        manager = IRCBotManager(config_file)

    assert manager.config["default_download_path"] == "/tmp/legacy-downloads"
    assert manager.config["http"]["host"] == "0.0.0.0"
    assert manager.config["http"]["port"] == 9999
    assert "deprecated" in caplog.text.lower()


def test_load_config_rejects_invalid_http_type():
    """Test config validation rejects invalid http block type."""
    config = {
        "servers": {"irc.example.com": {"nick": "testbot"}},
        "http": "not-a-dict",
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    with pytest.raises(ValueError, match="'http' must be a dictionary"):
        IRCBotManager(config_file)


def test_load_config_rejects_invalid_http_port_type():
    """Test config validation rejects non-integer http.port."""
    config = {
        "servers": {"irc.example.com": {"nick": "testbot"}},
        "http": {"host": "127.0.0.1", "port": "8080"},
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    with pytest.raises(ValueError, match="'http.port' must be an integer"):
        IRCBotManager(config_file)


@pytest.mark.parametrize("key", ["send_queue_delay", "send_queue_cooldown", "send_queue_max_wait"])
def test_load_config_rejects_invalid_send_queue_type(key):
    """Test config validation rejects non-numeric send queue timing keys."""
    config = {
        "servers": {"irc.example.com": {"nick": "testbot"}},
        key: "not-a-number",
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    with pytest.raises(ValueError, match=f"'{key}' must be a number"):
        IRCBotManager(config_file)


def test_load_config_rejects_invalid_send_queue_max_concurrent():
    """Test config validation rejects a non-integer send_queue_max_concurrent."""
    config = {
        "servers": {"irc.example.com": {"nick": "testbot"}},
        "send_queue_max_concurrent": 2.5,
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    with pytest.raises(ValueError, match="'send_queue_max_concurrent' must be an integer"):
        IRCBotManager(config_file)


def test_send_queue_semaphore_unlimited_by_default(manager):
    """Test no semaphore is created when send_queue_max_concurrent is unset."""
    assert manager.send_queue_semaphore is None


def test_send_queue_semaphore_created_from_config():
    """Test a positive send_queue_max_concurrent creates a semaphore of that size."""
    config = {
        "servers": {"irc.example.com": {"nick": "testbot"}},
        "send_queue_max_concurrent": 2,
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    manager = IRCBotManager(config_file)
    assert isinstance(manager.send_queue_semaphore, asyncio.Semaphore)
    assert manager.send_queue_semaphore._value == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["auto_extract", "auto_extract_delete_archives", "auto_extract_flatten"])
async def test_load_config_rejects_invalid_auto_extract_bool(config_file_factory, key):
    """Non-boolean auto_extract flags are rejected."""
    path = config_file_factory({"servers": {}, key: "yes"})
    with pytest.raises(ValueError, match=f"'{key}' must be a boolean"):
        IRCBotManager(path)


@pytest.mark.asyncio
async def test_load_config_rejects_invalid_auto_extract_max_depth(config_file_factory):
    """Non-integer auto_extract_max_depth is rejected."""
    path = config_file_factory({"servers": {}, "auto_extract_max_depth": "3"})
    with pytest.raises(ValueError, match="'auto_extract_max_depth' must be an integer"):
        IRCBotManager(path)


@pytest.mark.asyncio
async def test_load_config_rejects_invalid_auto_extract_formats_type(config_file_factory):
    """Non-list auto_extract_formats is rejected."""
    path = config_file_factory({"servers": {}, "auto_extract_formats": "tar,zip"})
    with pytest.raises(ValueError, match="'auto_extract_formats' must be a list of strings"):
        IRCBotManager(path)


@pytest.mark.asyncio
async def test_load_config_rejects_unknown_auto_extract_formats(config_file_factory):
    """Unknown archive format names are rejected."""
    path = config_file_factory({"servers": {}, "auto_extract_formats": ["tar", "lha"]})
    with pytest.raises(ValueError, match="'auto_extract_formats' contains unsupported formats: lha"):
        IRCBotManager(path)


@pytest.mark.asyncio
async def test_load_config_accepts_auto_extract_formats(config_file_factory):
    """A valid subset of formats is accepted."""
    path = config_file_factory({"servers": {}, "auto_extract_formats": ["zip", "7z"]})
    manager = IRCBotManager(path)
    assert manager.config["auto_extract_formats"] == ["zip", "7z"]


def test_validate_reconnect_max_attempts_must_be_int(manager):
    """reconnect_max_attempts is validated as an integer."""
    manager.config = {"servers": {}, "reconnect_max_attempts": "five"}
    with pytest.raises(ValueError, match="reconnect_max_attempts"):
        manager._validate_transfer_keys(manager.config)


def test_load_config_rejects_invalid_http_auth_token(config_file_factory):
    """Non-string http.auth_token values are rejected."""
    path = config_file_factory({"servers": {}, "http": {"auth_token": 123}})
    with pytest.raises(ValueError, match="'http.auth_token' must be a non-empty string without leading or trailing whitespace, or null"):
        IRCBotManager(path)


def test_load_config_rejects_http_auth_token_with_outer_whitespace(config_file_factory):
    """Tokens with leading or trailing whitespace are rejected."""
    path = config_file_factory({"servers": {}, "http": {"auth_token": " secret"}})
    with pytest.raises(ValueError, match="without leading or trailing whitespace"):
        IRCBotManager(path)
