"""DCC offer and resume negotiation tests for IRCBot."""

import asyncio
import contextlib
import logging
import os
import ssl
import tempfile
import time
from unittest.mock import AsyncMock, MagicMock, mock_open, patch

import pytest

from dccbot.ircbot import RECONNECT_DELAY, SEND_QUEUE_EXPAND_MAX, IRCBot
from dccbot.transfers import create_pending_transfer, create_transfer


def test_is_valid_filename():
    """Test filename validation."""
    path = "/tmp/downloads"

    # Valid filename
    assert IRCBot.is_valid_filename(path, "test.txt") is True

    # Invalid: contains slash
    assert IRCBot.is_valid_filename(path, "test/file.txt") is False

    # Invalid: contains backslash
    assert IRCBot.is_valid_filename(path, "test\\file.txt") is False

    # Invalid: empty
    assert IRCBot.is_valid_filename(path, "") is False

    # Invalid: path traversal
    assert IRCBot.is_valid_filename(path, "../test.txt") is False


def test_on_ctcp_non_dcc(bot):
    """Test on_ctcp with an unhandled non-DCC CTCP type."""
    bot.connection = MagicMock()
    event = MagicMock()
    event.arguments = ["SOUND"]

    with patch.object(bot, "on_privmsg") as mock_privmsg:
        bot.on_ctcp(bot.connection, event)
        mock_privmsg.assert_called_once()


def test_on_ctcp_version(bot):
    """Test on_ctcp replies to a VERSION request."""
    bot.connection = MagicMock()
    event = MagicMock()
    event.arguments = ["VERSION"]
    event.source.nick = "requester"

    bot.on_ctcp(bot.connection, event)

    bot.connection.ctcp_reply.assert_called_once()
    nick, reply = bot.connection.ctcp_reply.call_args[0]
    assert nick == "requester"
    assert reply.startswith("VERSION ")
    assert "irssi" in reply.lower()


@pytest.mark.parametrize(
    ("arguments", "expected_prefix"),
    [
        (["PING", "12345"], "PING 12345"),
        (["PING"], "PING"),
        (["TIME"], "TIME "),
        (["CLIENTINFO"], "CLIENTINFO "),
        (["FINGER"], "FINGER "),
        (["USERINFO"], "USERINFO "),
        (["SOURCE"], "SOURCE "),
    ],
)
def test_on_ctcp_replies(bot, arguments, expected_prefix):
    """Test on_ctcp replies to standard CTCP queries."""
    bot.connection = MagicMock()
    event = MagicMock()
    event.arguments = arguments
    event.source.nick = "requester"

    bot.on_ctcp(bot.connection, event)

    bot.connection.ctcp_reply.assert_called_once()
    nick, reply = bot.connection.ctcp_reply.call_args[0]
    assert nick == "requester"
    assert reply.startswith(expected_prefix)


def test_on_ctcp_invalid(bot):
    """Test on_ctcp with invalid DCC message."""
    bot.connection = MagicMock()
    event = MagicMock()
    event.arguments = ["DCC"]

    bot.on_ctcp(bot.connection, event)


def test_on_dcc_send_invalid_arguments(bot):
    """Test on_dcc_send with invalid arguments."""
    bot.connection = MagicMock()
    event = MagicMock()
    event.arguments = ["DCC", "SEND"]  # Not enough arguments

    bot.on_dcc_send(bot.connection, event, False)


def test_on_dcc_send_invalid_filename(bot):
    """Test on_dcc_send with invalid filename."""
    bot.connection = MagicMock()
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SEND "../bad.txt" 127.0.0.1 5000 1000']

    bot.on_dcc_send(bot.connection, event, False)


def test_on_dcc_send_file_too_large(bot):
    """Test on_dcc_send with file too large."""
    bot.connection = MagicMock()
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SEND "test.txt" 127.0.0.1 5000 10000000']  # 10MB, limit is 1MB

    bot.on_dcc_send(bot.connection, event, False)


def test_on_dcc_send_private_ip_rejected(bot):
    """Test on_dcc_send with private IP address."""
    bot.connection = MagicMock()
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SEND "test.txt" 192.168.1.1 5000 1000']

    bot.on_dcc_send(bot.connection, event, False)


def test_on_dcc_send_private_ip_allowed(bot_factory, mock_bot_manager):
    """Test on_dcc_send with private IP when allowed."""
    mock_bot_manager.config = {"allow_private_ips": True}
    bot = bot_factory(allowed_mimetypes=None, manager=mock_bot_manager, server_config={"channels": []})
    bot.connection = MagicMock()
    bot.mime_checker = MagicMock()
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SEND "test.txt" 192.168.1.1 5000 1000']

    with patch.object(bot, "init_dcc_connection"):
        bot.on_dcc_send(bot.connection, event, False)


def test_on_dcc_send_resume_small_completed_file(bot_factory, mock_bot_manager, tmp_path):
    """Test on_dcc_send resumes from 0 for completed files smaller than 4096 bytes."""
    mock_bot_manager.config = {"allow_private_ips": True}
    bot = bot_factory(
        allowed_mimetypes=None,
        manager=mock_bot_manager,
        server_config={"channels": []},
        download_path=str(tmp_path),
    )
    bot.connection = MagicMock()
    bot.mime_checker = MagicMock()
    (tmp_path / "test.txt").write_bytes(b"x" * 100)

    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    # 127.0.0.1 as 32-bit integer, port 5000, size 100
    event.arguments = ["DCC", 'SEND "test.txt" 2130706433 5000 100']

    bot.on_dcc_send(bot.connection, event, False)

    ctcp_call = bot.connection.ctcp.call_args[0]
    assert ctcp_call == ("DCC", "sender", "RESUME test.txt 5000 0")
    bot.connection.ctcp_reply.assert_not_called()


def test_on_dcc_send_resume_quotes_filename_with_spaces(bot_factory, mock_bot_manager, tmp_path):
    """DCC RESUME is a CTCP query and quotes only filenames containing whitespace."""
    mock_bot_manager.config = {"allow_private_ips": True}
    bot = bot_factory(
        allowed_mimetypes=None,
        manager=mock_bot_manager,
        server_config={"channels": []},
        download_path=str(tmp_path),
    )
    bot.connection = MagicMock()
    filename = "test file.txt"
    (tmp_path / filename).write_bytes(b"x" * 500)

    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SEND "test file.txt" 2130706433 5000 1000']

    bot.on_dcc_send(bot.connection, event, False)

    ctcp_call = bot.connection.ctcp.call_args[0]
    assert ctcp_call == ("DCC", "sender", 'RESUME "test file.txt" 5000 500')
    bot.connection.ctcp_reply.assert_not_called()


def test_on_ctcp_with_missing_arguments(bot):
    """Test on_ctcp with malformed/short argument list."""
    bot.connection = MagicMock()
    event = MagicMock()
    event.arguments = []

    # Should not raise
    bot.on_ctcp(bot.connection, event)


def test_get_passive_dcc_config_disabled(bot):
    """Test passive DCC config defaults to disabled."""
    enabled, listen_ip, port_range = bot._get_passive_dcc_config()
    assert enabled is False
    assert listen_ip is None
    assert port_range is None


def test_get_passive_dcc_config_global(bot_factory, mock_bot_manager):
    """Test passive DCC config from global config."""
    mock_bot_manager.config = {
        "passive_dcc": True,
        "passive_dcc_listen_ip": "192.168.1.10",
        "passive_dcc_port_range": [10000, 20000],
    }
    bot = bot_factory(allowed_mimetypes=None, manager=mock_bot_manager)
    enabled, listen_ip, port_range = bot._get_passive_dcc_config()
    assert enabled is True
    assert listen_ip == "192.168.1.10"
    assert port_range == (10000, 20000)


def test_get_passive_dcc_config_unset_wildcard_listen_ip(bot_factory, mock_bot_manager):
    """Test 0.0.0.0 / :: are treated as unset listen IPs."""
    mock_bot_manager.config = {
        "passive_dcc": True,
        "passive_dcc_listen_ip": "0.0.0.0",
        "passive_dcc_port_range": [10000, 20000],
    }
    bot = bot_factory(allowed_mimetypes=None, manager=mock_bot_manager)
    enabled, listen_ip, port_range = bot._get_passive_dcc_config()
    assert enabled is True
    assert listen_ip is None
    assert port_range == (10000, 20000)


def test_get_passive_dcc_config_server_override(bot_factory, mock_bot_manager):
    """Test per-server config overrides global config."""
    mock_bot_manager.config = {
        "passive_dcc": True,
        "passive_dcc_listen_ip": "192.168.1.10",
        "passive_dcc_port_range": [10000, 20000],
    }
    bot = bot_factory(
        allowed_mimetypes=None,
        manager=mock_bot_manager,
        server_config={
            "passive_dcc": False,
            "passive_dcc_listen_ip": "127.0.0.1",
            "passive_dcc_port_range": [30000, 40000],
        },
    )
    enabled, listen_ip, port_range = bot._get_passive_dcc_config()
    assert enabled is False
    assert listen_ip == "127.0.0.1"
    assert port_range == (30000, 40000)


def test_get_passive_dcc_config_invalid_port_range(bot_factory, mock_bot_manager):
    """Test invalid port ranges fall back to None."""
    mock_bot_manager.config = {
        "passive_dcc": True,
        "passive_dcc_port_range": [70000, 80000],
    }
    bot = bot_factory(allowed_mimetypes=None, manager=mock_bot_manager)
    enabled, listen_ip, port_range = bot._get_passive_dcc_config()
    assert enabled is True
    assert port_range is None


def test_on_dcc_send_passive_disabled(bot):
    """Test on_dcc_send rejects passive DCC when not enabled."""
    bot.connection = MagicMock()
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SEND "test.txt" 0 0 1000 42']

    with patch.object(bot, "init_passive_dcc_connection") as mock_init:
        bot.on_dcc_send(bot.connection, event, False)
        mock_init.assert_not_called()


def test_on_dcc_send_passive_enabled(bot_factory, mock_bot_manager):
    """Test on_dcc_send initiates passive DCC when enabled."""
    mock_bot_manager.config = {"passive_dcc": True}
    bot = bot_factory(allowed_mimetypes=None, manager=mock_bot_manager)
    bot.connection = MagicMock()
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SEND "test.txt" 0 0 1000 42']

    with patch.object(bot, "init_passive_dcc_connection") as mock_init:
        bot.on_dcc_send(bot.connection, event, False)
        mock_init.assert_called_once_with("sender", "test.txt", 1000, None, None, token=42, use_ssl=False)


def test_on_dcc_send_passive_lower_cases_nick(bot_factory, mock_bot_manager):
    """Test on_dcc_send passes a lowercased nick to passive DCC init."""
    mock_bot_manager.config = {"passive_dcc": True}
    bot = bot_factory(allowed_mimetypes=None, manager=mock_bot_manager)
    bot.connection = MagicMock()
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "SeNdEr"
    event.arguments = ["DCC", 'SEND "test.txt" 0 0 1000 42']

    with patch.object(bot, "init_passive_dcc_connection") as mock_init:
        bot.on_dcc_send(bot.connection, event, False)
        mock_init.assert_called_once_with("sender", "test.txt", 1000, None, None, token=42, use_ssl=False)


def test_on_dcc_send_passive_missing_token(bot_factory, mock_bot_manager):
    """Test on_dcc_send rejects passive DCC offer without a token."""
    mock_bot_manager.config = {"passive_dcc": True}
    bot = bot_factory(allowed_mimetypes=None, manager=mock_bot_manager)
    bot.connection = MagicMock()
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SEND "test.txt" 0 0 1000']

    with patch.object(bot, "init_passive_dcc_connection") as mock_init:
        bot.on_dcc_send(bot.connection, event, False)
        mock_init.assert_not_called()


def test_on_dcc_send_passive_enabled_invalid_filename(bot_factory, mock_bot_manager):
    """Test on_dcc_send rejects passive DCC with invalid filename."""
    mock_bot_manager.config = {"passive_dcc": True}
    bot = bot_factory(allowed_mimetypes=None, manager=mock_bot_manager)
    bot.connection = MagicMock()
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SEND "" 0 0 1000 42']

    with patch.object(bot, "init_passive_dcc_connection") as mock_init:
        bot.on_dcc_send(bot.connection, event, False)
        mock_init.assert_not_called()


def test_on_dcc_send_does_not_reject_transfer_from_other_server(bot, mock_bot_manager):
    """Test on_dcc_send allows same nick/file on a different server."""
    bot.config["allow_private_ips"] = True
    bot.bot_manager.transfers = {
        "test.txt": [
            {
                "size": 1000,
                "connected": True,
                "nick": "sender",
                "server": "other.server",
            }
        ]
    }
    bot.connection = MagicMock()
    bot.mime_checker = MagicMock()
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SEND "test.txt" 2130706433 5000 1000']

    with patch.object(bot, "init_dcc_connection") as mock_init:
        bot.on_dcc_send(bot.connection, event, False)

    mock_init.assert_called_once()


def test_on_dcc_send_passive_skips_existing_complete_file(bot_factory, mock_bot_manager, tmp_path):
    """Test passive DCC ignores the request when the file is already complete."""
    mock_bot_manager.config = {"passive_dcc": True, "incomplete_suffix": ".incomplete"}
    bot = bot_factory(allowed_mimetypes=None, manager=mock_bot_manager, download_path=str(tmp_path))
    bot.connection = MagicMock()
    (tmp_path / "test.txt").write_bytes(b"x" * 1000)

    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SEND "test.txt" 0 0 1000 42']

    with patch.object(bot, "init_passive_dcc_connection") as mock_init:
        bot.on_dcc_send(bot.connection, event, False)

    mock_init.assert_not_called()


def test_on_dcc_send_passive_resumes_partial_existing_file(bot_factory, mock_bot_manager, tmp_path):
    """Test passive DCC sends RESUME for a partial file and stores a resume entry."""
    mock_bot_manager.config = {"passive_dcc": True}
    bot = bot_factory(allowed_mimetypes=None, manager=mock_bot_manager, download_path=str(tmp_path))
    bot.connection = MagicMock()
    (tmp_path / "test.txt").write_bytes(b"x" * 500)

    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SEND "test.txt" 0 0 1000 42']

    with patch.object(bot, "init_passive_dcc_connection") as mock_init:
        bot.on_dcc_send(bot.connection, event, False)

    mock_init.assert_not_called()
    assert ("sender", 42) in bot.passive_resume_queue
    bot.connection.ctcp.assert_called_once()
    ctcp_call = bot.connection.ctcp.call_args[0]
    assert ctcp_call == ("DCC", "sender", "RESUME test.txt 0 500 42")
    bot.connection.ctcp_reply.assert_not_called()


def test_on_dcc_send_passive_enabled_invalid_size(bot_factory, mock_bot_manager):
    """Test on_dcc_send rejects passive DCC with invalid size (0 and oversized)."""
    mock_bot_manager.config = {"passive_dcc": True}
    bot = bot_factory(allowed_mimetypes=None, manager=mock_bot_manager)
    bot.connection = MagicMock()
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"

    # Zero size
    event.arguments = ["DCC", 'SEND "test.txt" 0 0 0 42']
    with patch.object(bot, "init_passive_dcc_connection") as mock_init:
        bot.on_dcc_send(bot.connection, event, False)
        mock_init.assert_not_called()

    # Oversized
    event.arguments = ["DCC", 'SEND "test.txt" 0 0 9999999999 42']
    with patch.object(bot, "init_passive_dcc_connection") as mock_init:
        bot.on_dcc_send(bot.connection, event, False)
        mock_init.assert_not_called()


def test_local_file_state_flushes_transfer_files(bot, tmp_path):
    """_local_file_state flushes buffered writers before scanning sizes."""
    bot.transfer_handler.flush_transfer_files = MagicMock()
    bot._local_file_state("test.txt", 1024)
    bot.transfer_handler.flush_transfer_files.assert_called_once()


def test_on_dcc_accept_active_resume(bot):
    """Test on_dcc_accept triggers an active DCC resume."""
    bot.connection = MagicMock()
    bot.resume_queue["sender"] = [
        ("127.0.0.1", 5000, "test.txt", "/tmp/downloads/test.txt", 1000, 500, False, False, time.time()),
    ]

    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'ACCEPT "test.txt" 5000 500']

    with patch.object(bot, "init_dcc_connection") as mock_init:
        bot.on_dcc_accept(bot.connection, event)

    mock_init.assert_called_once_with("sender", "127.0.0.1", 5000, "test.txt", "/tmp/downloads/test.txt", 1000, 500, False, False)
    assert "sender" not in bot.resume_queue


def test_on_ctcpreply_dcc_accept_active_resume(bot):
    """Accept DCC ACCEPT sent as a CTCP reply for compatibility with replying senders."""
    bot.connection = MagicMock()
    bot.resume_queue["sender"] = [
        ("127.0.0.1", 5000, "test.txt", "/tmp/downloads/test.txt", 9000000000, 8164601712, False, False, time.time()),
    ]

    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'ACCEPT "test.txt" 5000 8164601712']

    with patch.object(bot, "init_dcc_connection") as mock_init:
        bot.on_ctcpreply(bot.connection, event)

    mock_init.assert_called_once_with("sender", "127.0.0.1", 5000, "test.txt", "/tmp/downloads/test.txt", 9000000000, 8164601712, False, False)
    assert "sender" not in bot.resume_queue


def test_on_dcc_accept_truncated_high_offset_does_not_connect(bot):
    """A 32-bit-truncated resume acknowledgement must not corrupt the download."""
    bot.connection = MagicMock()
    bot.resume_queue["sender"] = [
        ("127.0.0.1", 5000, "test.txt", "/tmp/downloads/test.txt", 9000000000, 8164601712, False, False, time.time()),
    ]

    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'ACCEPT "test.txt" 5000 3869634416']

    with patch.object(bot, "init_dcc_connection") as mock_init:
        bot.on_dcc_accept(bot.connection, event)

    mock_init.assert_not_called()
    assert "sender" in bot.resume_queue


def test_on_dcc_accept_passive_resume(bot):
    """Test on_dcc_accept triggers a passive DCC resume from the queue."""
    bot.connection = MagicMock()
    bot.server_config["passive_dcc_timeout"] = 0
    bot.passive_resume_queue[("sender", 42)] = {
        "filename": "test.txt",
        "size": 1000,
        "offset": 500,
        "file_path": "/tmp/downloads/test.txt",
        "listen_ip": "127.0.0.1",
        "port_range": (15000, 16000),
        "requested_time": time.time(),
    }

    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'ACCEPT "test.txt" 0 500 42']

    with patch.object(bot, "init_passive_dcc_connection") as mock_init:
        bot.on_dcc_accept(bot.connection, event)

    mock_init.assert_called_once_with(
        "sender",
        "test.txt",
        1000,
        "127.0.0.1",
        (15000, 16000),
        token=42,
        use_ssl=False,
        offset=500,
        file_path="/tmp/downloads/test.txt",
    )
    assert ("sender", 42) not in bot.passive_resume_queue


def test_on_dcc_send_passive_ssend(bot_factory, mock_bot_manager):
    """Test on_dcc_send initiates a passive SDCC connection when SSEND is offered."""
    mock_bot_manager.config = {"passive_dcc": True}
    bot = bot_factory(allowed_mimetypes=None, manager=mock_bot_manager)
    bot.connection = MagicMock()
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SSEND "test.txt" 0 0 1000 42']

    with patch.object(bot, "init_passive_dcc_connection") as mock_init:
        bot.on_dcc_send(bot.connection, event, True)
        mock_init.assert_called_once_with("sender", "test.txt", 1000, None, None, token=42, use_ssl=True)


def test_on_dcc_send_active_ssend(bot, mock_bot_manager):
    """Test on_dcc_send initiates an active SDCC connection for SSEND."""
    bot.config["allow_private_ips"] = True
    bot.bot_manager.transfers = {}
    bot.connection = MagicMock()
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SSEND "test.txt" 2130706433 5000 1000']

    with patch.object(bot, "init_dcc_connection") as mock_init:
        bot.on_dcc_send(bot.connection, event, True)

    mock_init.assert_called_once_with("sender", "127.0.0.1", 5000, "test.txt", "/tmp/downloads/test.txt", 1000, 0, True, False)


def test_on_dcc_accept_passive_ssend_resume(bot):
    """Test on_dcc_accept forwards use_ssl for a passive SSEND resume."""
    bot.connection = MagicMock()
    bot.server_config["passive_dcc_timeout"] = 0
    bot.passive_resume_queue[("sender", 42)] = {
        "filename": "test.txt",
        "size": 1000,
        "offset": 500,
        "file_path": "/tmp/downloads/test.txt",
        "listen_ip": "127.0.0.1",
        "port_range": (15000, 16000),
        "use_ssl": True,
        "requested_time": time.time(),
    }

    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'ACCEPT "test.txt" 0 500 42']

    with patch.object(bot, "init_passive_dcc_connection") as mock_init:
        bot.on_dcc_accept(bot.connection, event)

    mock_init.assert_called_once_with(
        "sender",
        "test.txt",
        1000,
        "127.0.0.1",
        (15000, 16000),
        token=42,
        use_ssl=True,
        offset=500,
        file_path="/tmp/downloads/test.txt",
    )


def test_on_dcc_send_passive_ssend_partial_resume(bot_factory, mock_bot_manager, tmp_path):
    """Test passive SSEND with a partial file sends RESUME and stores use_ssl."""
    mock_bot_manager.config = {"passive_dcc": True, "incomplete_suffix": ".incomplete"}
    bot = bot_factory(allowed_mimetypes=None, manager=mock_bot_manager, download_path=str(tmp_path))
    bot.connection = MagicMock()
    (tmp_path / "test.txt.incomplete").write_bytes(b"x" * 500)

    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SSEND "test.txt" 0 0 1000 42']

    with patch.object(bot, "init_passive_dcc_connection") as mock_init:
        bot.on_dcc_send(bot.connection, event, True)

    mock_init.assert_not_called()
    assert ("sender", 42) in bot.passive_resume_queue
    assert bot.passive_resume_queue[("sender", 42)]["use_ssl"] is True
    ctcp_call = bot.connection.ctcp.call_args[0]
    assert ctcp_call == ("DCC", "sender", "RESUME test.txt 0 500 42")
    bot.connection.ctcp_reply.assert_not_called()


def test_on_dcc_send_passive_ssend_oversized_local_file(bot_factory, mock_bot_manager, tmp_path):
    """Test passive SSEND is rejected when a local file exceeds the remote size."""
    mock_bot_manager.config = {"passive_dcc": True}
    bot = bot_factory(allowed_mimetypes=None, manager=mock_bot_manager, download_path=str(tmp_path))
    bot.connection = MagicMock()
    (tmp_path / "test.txt").write_bytes(b"x" * 2000)

    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SSEND "test.txt" 0 0 1000 42']

    with patch.object(bot, "init_passive_dcc_connection") as mock_init:
        bot.on_dcc_send(bot.connection, event, True)

    mock_init.assert_not_called()
    assert bot.connection.ctcp.called is False
    assert bot.connection.ctcp_reply.called is False


def test_on_dcc_send_passive_ssend_missing_token(bot_factory, mock_bot_manager):
    """Test passive SSEND without a token is rejected."""
    mock_bot_manager.config = {"passive_dcc": True}
    bot = bot_factory(allowed_mimetypes=None, manager=mock_bot_manager)
    bot.connection = MagicMock()

    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SSEND "test.txt" 0 0 1000']

    with patch.object(bot, "init_passive_dcc_connection") as mock_init:
        bot.on_dcc_send(bot.connection, event, True)

    mock_init.assert_not_called()


def test_on_dcc_send_active_ssend_complete_local_file(bot, mock_bot_manager, tmp_path):
    """Test active SSEND with a complete local file sends RESUME from size-4096."""
    bot.config["allow_private_ips"] = True
    bot.bot_manager.transfers = {}
    bot.download_path = str(tmp_path)
    bot.connection = MagicMock()
    (tmp_path / "test.txt").write_bytes(b"x" * 1000)

    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SSEND "test.txt" 2130706433 5000 1000']

    with patch.object(bot, "init_dcc_connection") as mock_init:
        bot.on_dcc_send(bot.connection, event, True)

    # It should not start a new transfer for an already-complete file.
    mock_init.assert_not_called()
    assert "sender" in bot.resume_queue
    assert bot.resume_queue["sender"][0][6] is True  # use_ssl
    assert bot.resume_queue["sender"][0][7] is True  # completed


def test_on_dcc_send_null_nick_does_not_crash(bot):
    """A DCC SEND from a null-nick source is handled without AttributeError."""
    bot.connection = MagicMock()
    bot.config = {"allow_private_ips": True}
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = None
    event.arguments = ["DCC", 'SEND "test.txt" 127.0.0.1 5000 1000']

    with patch.object(bot, "init_dcc_connection") as init_mock:
        bot.on_dcc_send(bot.connection, event, False)

    init_mock.assert_called_once()


def test_on_dcc_accept_null_nick_does_not_crash(bot):
    """A DCC ACCEPT from a null-nick source warns instead of AttributeError."""
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = None
    event.arguments = ["DCC", "ACCEPT file.bin 5000 100"]

    bot.on_dcc_accept(bot.connection, event)


def test_active_dcc_send_rejects_duplicate_pending_transfer(bot_factory, mock_bot_manager):
    """A second SEND offer for a file still connecting is rejected, not double-downloaded."""
    mock_bot_manager.config = {"allow_private_ips": True}
    bot = bot_factory(allowed_mimetypes=None, manager=mock_bot_manager, server_config={"channels": []})
    bot.connection = MagicMock()
    bot.nick = "mybot"

    pending = create_transfer(
        nick="sender",
        server="irc.example.com",
        peer_address="127.0.0.1",
        peer_port=5000,
        file_path="/tmp/file.bin",
        filename="file.bin",
        size=1000,
    )
    pending["status"] = "started"
    pending["connected"] = False  # still connecting
    mock_bot_manager.transfers = {"file.bin": [pending]}

    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SEND "file.bin" 127.0.0.1 5000 1000']

    with patch.object(bot, "init_dcc_connection") as init_mock:
        bot.on_dcc_send(bot.connection, event, False)

    init_mock.assert_not_called()


def test_active_dcc_send_allows_after_terminal_record(bot_factory, mock_bot_manager):
    """A fresh SEND offer proceeds when the previous record already terminated."""
    mock_bot_manager.config = {"allow_private_ips": True}
    bot = bot_factory(allowed_mimetypes=None, manager=mock_bot_manager, server_config={"channels": []})
    bot.connection = MagicMock()
    bot.nick = "mybot"

    failed = create_transfer(
        nick="sender",
        server="irc.example.com",
        peer_address="127.0.0.1",
        peer_port=5000,
        file_path="/tmp/file.bin",
        filename="file.bin",
        size=1000,
    )
    failed["status"] = "failed"
    mock_bot_manager.transfers = {"file.bin": [failed]}

    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SEND "file.bin" 127.0.0.1 5000 1000']

    with patch.object(bot, "init_dcc_connection") as init_mock:
        bot.on_dcc_send(bot.connection, event, False)

    init_mock.assert_called_once()


def test_active_dcc_resume_registers_pending_transfer(bot, mock_bot_manager, tmp_path):
    """A partial active offer is visible as a pending resume negotiation."""
    bot.config["allow_private_ips"] = True
    bot.bot_manager.transfers = {}
    bot.download_path = str(tmp_path)
    bot.connection = MagicMock()
    (tmp_path / "test.txt.incomplete").write_bytes(b"x" * 500)
    bot.config["incomplete_suffix"] = ".incomplete"

    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SEND "test.txt" 2130706433 5000 1000']

    with patch.object(bot, "init_dcc_connection") as init_mock:
        bot.on_dcc_send(bot.connection, event, False)

    init_mock.assert_not_called()
    records = mock_bot_manager.transfers["test.txt"]
    assert len(records) == 1
    transfer = records[0]
    assert transfer["status"] == "started"
    assert transfer["connected"] is False
    assert transfer["peer_address"] == "127.0.0.1"
    assert transfer["peer_port"] == 5000
    assert transfer["offset"] == 500
    assert transfer["size"] == 1000
    assert transfer["resume_pending"] is True


def test_passive_dcc_resume_registers_pending_transfer(bot_factory, mock_bot_manager, tmp_path):
    """A partial passive offer is visible as a pending resume negotiation."""
    mock_bot_manager.config = {"passive_dcc": True, "incomplete_suffix": ".incomplete"}
    mock_bot_manager.transfers = {}
    bot = bot_factory(allowed_mimetypes=None, manager=mock_bot_manager, download_path=str(tmp_path))
    bot.connection = MagicMock()
    (tmp_path / "test.txt.incomplete").write_bytes(b"x" * 500)

    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["DCC", 'SSEND "test.txt" 0 0 1000 42']

    with patch.object(bot, "init_passive_dcc_connection") as init_mock:
        bot.on_dcc_send(bot.connection, event, True)

    init_mock.assert_not_called()
    records = mock_bot_manager.transfers["test.txt"]
    assert len(records) == 1
    transfer = records[0]
    assert transfer["status"] == "started"
    assert transfer["connected"] is False
    assert transfer["peer_address"] is None
    assert transfer["file_path"] == str(tmp_path / "test.txt.incomplete")
    assert transfer["offset"] == 500
    assert transfer["size"] == 1000
    assert transfer["ssl"] is True
    assert transfer["resume_pending"] is True
