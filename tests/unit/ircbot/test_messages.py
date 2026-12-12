"""XDCC message handling tests for IRCBot."""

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


def test_on_privmsg_sets_auth_on_nickserv_message(bot):
    """Ensure NickServ success notices mark the bot as authenticated."""
    bot.authenticated = False
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "NickServ"
    event.arguments = ["Password accepted - you are now recognized."]

    bot.on_privmsg(bot.connection, event)

    assert bot.authenticated is True
    assert bot.authenticated_event.is_set()


def test_on_privmsg_ignores_nonmatching_message(bot):
    """Ensure other notices do not toggle authentication."""
    bot.authenticated = False
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "SomeOtherServ"
    event.arguments = ["Password accepted - you are now recognized."]

    bot.on_privmsg(bot.connection, event)

    assert bot.authenticated is False
    assert bot.authenticated_event.is_set() is False


def test_on_privmsg_warns_on_failed_nickserv_reply(bot_factory, caplog):
    """A non-success NickServ reply warns while authentication is pending."""
    bot = bot_factory(server_config={"nickserv_password": "secret"})
    bot.authenticated = False
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "NickServ"
    event.arguments = ["Nick \x02notmynick\x02 isn't registered."]

    with caplog.at_level("WARNING"):
        bot.on_privmsg(bot.connection, event)

    assert bot.authenticated is False
    assert "NickServ authentication not confirmed" in caplog.text


def test_on_privmsg_no_nickserv_warning_without_password(bot, caplog):
    """No NickServ warning when the server has no nickserv_password configured."""
    bot.authenticated = False
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "NickServ"
    event.arguments = ["Nick \x02notmynick\x02 isn't registered."]

    with caplog.at_level("WARNING"):
        bot.on_privmsg(bot.connection, event)

    assert "NickServ authentication not confirmed" not in caplog.text


def test_on_privmsg_no_nickserv_warning_when_authenticated(bot_factory, caplog):
    """No NickServ warning once authentication already succeeded."""
    bot = bot_factory(server_config={"nickserv_password": "secret"})
    bot.authenticated = True
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "NickServ"
    event.arguments = ["Some later NickServ notice"]

    with caplog.at_level("WARNING"):
        bot.on_privmsg(bot.connection, event)

    assert "NickServ authentication not confirmed" not in caplog.text


def test_on_privmsg_transfer_completed_normalizes_sparse_transfer(bot, mock_bot_manager):
    """MD5 completion notices should work even with sparse transfer records."""
    bot.connection = MagicMock()
    now = 1_700_000_000.0
    mock_bot_manager.transfers = {
        "movie.mkv": [
            {
                "server": "irc.example.com",
                "nick": "sender",
                "completed": now - 1,
            }
        ]
    }
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["** Transfer Completed movie.mkv md5sum: 0123456789abcdef0123456789abcdef"]

    with patch("time.time", return_value=now):
        bot.on_privmsg(bot.connection, event)

    transfer = mock_bot_manager.transfers["movie.mkv"][0]
    assert transfer["md5"] == "0123456789abcdef0123456789abcdef"
    assert "id" in transfer
    assert transfer["filename"] == "movie.mkv"


def test_on_privmsg_touches_mapped_channels(bot):
    """Privmsgs from a mapped nick count as channel activity."""
    bot.connection = MagicMock()
    bot.joined_channels = {"#test": 1.0}
    bot.bot_channel_map["sender"] = {"#test"}
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "Sender"
    event.arguments = ["some message"]

    bot.on_privmsg(bot.connection, event)

    assert bot.joined_channels["#test"] > 1.0


def test_on_privmsg_unmapped_nick_does_not_touch_channels(bot):
    """Privmsgs from unmapped nicks leave channel timestamps alone."""
    bot.connection = MagicMock()
    bot.joined_channels = {"#test": 1.0}
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "stranger"
    event.arguments = ["some message"]

    bot.on_privmsg(bot.connection, event)

    assert bot.joined_channels["#test"] == 1.0


def test_on_privmsg_transfer_completed_accepts_uppercase_md5(bot, mock_bot_manager):
    """MD5 completion notices should accept uppercase hex and store lowercase."""
    bot.connection = MagicMock()
    now = 1_700_000_000.0
    mock_bot_manager.transfers = {
        "movie.mkv": [
            {
                "server": "irc.example.com",
                "nick": "sender",
                "completed": now - 1,
            }
        ]
    }
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["** Transfer Completed movie.mkv MD5sum: ABCDEF0123456789ABCDEF0123456789"]

    with patch("time.time", return_value=now):
        bot.on_privmsg(bot.connection, event)

    transfer = mock_bot_manager.transfers["movie.mkv"][0]
    assert transfer["md5"] == "abcdef0123456789abcdef0123456789"


def test_on_privmsg_sending_pack_creates_normalized_pending_transfer(bot, mock_bot_manager):
    """Pack announcement should create a normalized pending transfer record."""
    bot.connection = MagicMock()
    mock_bot_manager.transfers = {}
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ['** Sending you pack #1 ("TEST.mkv") [1.0GB, MD5:82ce0f4fe6e5c862d54dae475b8a1b82] - (resume+ssl supported)']

    bot.on_privmsg(bot.connection, event)

    transfer = mock_bot_manager.transfers["TEST.mkv"][0]
    assert transfer["filename"] == "TEST.mkv"
    assert transfer["status"] == "started"
    assert transfer["size"] == 0
    assert transfer["peer_address"] is None
    assert transfer["md5"] == "82ce0f4fe6e5c862d54dae475b8a1b82"


def test_on_privmsg_sending_pack_multi_digit(bot, mock_bot_manager):
    """Pack announcement should match multi-digit pack numbers."""
    bot.connection = MagicMock()
    mock_bot_manager.transfers = {}
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ['** Sending you pack #42 ("TEST.mkv") [1.0GB, MD5:82ce0f4fe6e5c862d54dae475b8a1b82] - (resume+ssl supported)']

    bot.on_privmsg(bot.connection, event)

    assert "TEST.mkv" in mock_bot_manager.transfers


def test_on_privmsg_sending_pack_accepts_uppercase_md5(bot, mock_bot_manager):
    """Pack announcement should accept uppercase MD5 and store it lowercase."""
    bot.connection = MagicMock()
    mock_bot_manager.transfers = {}
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ['** Sending you pack #1 ("TEST.mkv") [1.0GB, MD5:ABCDEF0123456789ABCDEF0123456789] - (resume+ssl supported)']

    bot.on_privmsg(bot.connection, event)

    transfer = mock_bot_manager.transfers["TEST.mkv"][0]
    assert transfer["md5"] == "abcdef0123456789abcdef0123456789"


def test_on_privmsg_stores_nick_lowercase(bot, mock_bot_manager):
    """Pack announcement should store the sender nick in lowercase."""
    bot.connection = MagicMock()
    mock_bot_manager.transfers = {}
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "SeNdEr"
    event.arguments = ['** Sending you pack #1 ("TEST.mkv") [1.0GB, MD5:82ce0f4fe6e5c862d54dae475b8a1b82] - (resume+ssl supported)']

    bot.on_privmsg(bot.connection, event)

    transfer = mock_bot_manager.transfers["TEST.mkv"][0]
    assert transfer["nick"] == "sender"


@pytest.mark.parametrize(
    "message",
    [
        "** Queued pack #1029 (TEST.mkv) in position 2 (ETA: 1m 5s)",
        'Added you to the main queue for pack 1 ("TEST.mkv") in position 2. To Remove yourself at any time, use /MSG xdccbot XDCC REMOVE',
    ],
)
def test_on_privmsg_remote_queue_creates_pending_transfer(bot, mock_bot_manager, message):
    """Remote XDCC queue confirmations create pre-transfer records."""
    bot.connection = MagicMock()
    mock_bot_manager.transfers = {}
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "SeNdEr"
    event.arguments = [message]

    bot.on_privmsg(bot.connection, event)

    transfer = mock_bot_manager.transfers["TEST.mkv"][0]
    assert transfer["filename"] == "TEST.mkv"
    assert transfer["status"] == "started"
    assert transfer["peer_address"] is None
    assert transfer["nick"] == "sender"
    assert transfer["server"] == bot.server
    assert transfer["remote_queued"] is True


def test_on_privmsg_remote_queue_repeated_notice_updates_record(bot, mock_bot_manager):
    """Repeated remote queue notices update one record instead of duplicating it."""
    bot.connection = MagicMock()
    mock_bot_manager.transfers = {}
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["** Queued pack #1029 (TEST.mkv) in position 2 (ETA: 1m 5s)"]

    bot.on_privmsg(bot.connection, event)
    first = mock_bot_manager.transfers["TEST.mkv"][0]
    first["start_time"] -= 100
    bot.on_privmsg(bot.connection, event)

    records = mock_bot_manager.transfers["TEST.mkv"]
    assert len(records) == 1
    assert records[0] is first
    assert records[0]["start_time"] >= time.time() - 2


def test_on_privmsg_remote_queue_removal_marks_pending_transfer_cancelled(bot, mock_bot_manager):
    """A remote queue removal ends channel protection for the pending pack."""
    bot.connection = MagicMock()
    mock_bot_manager.transfers = {}
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["** Queued pack #1029 (TEST.mkv) in position 2 (ETA: 1m 5s)"]
    bot.on_privmsg(bot.connection, event)

    event.arguments = ['Removed you from the queue for "TEST.mkv", you waited 2 minutes.']
    bot.on_privmsg(bot.connection, event)

    transfer = mock_bot_manager.transfers["TEST.mkv"][0]
    assert transfer["status"] == "cancelled"
    assert "remote_queued" not in transfer
