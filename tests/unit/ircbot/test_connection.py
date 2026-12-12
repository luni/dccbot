"""Connection lifecycle tests for IRCBot."""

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


def test_ircbot_initialization(bot):
    """Test IRCBot initialization."""
    assert bot.server == "irc.example.com"
    assert bot.nick == "testbot"
    assert bot.download_path == "/tmp/downloads"
    assert bot.max_file_size == 1000000
    assert len(bot.joined_channels) == 0


def test_ircbot_server_lowercase(mock_bot_manager, loop_patch):
    """Test IRCBot stores server address in lowercase."""
    bot = IRCBot(
        server="IRC.Example.COM",
        server_config={"nick": "testbot"},
        download_path="/tmp/downloads",
        allowed_mimetypes=["application/x-bittorrent"],
        max_file_size=1_000_000,
        bot_manager=mock_bot_manager,
    )
    assert bot.server == "irc.example.com"


def test_ircbot_random_nick(bot_factory):
    """Test IRCBot with random nick generation."""
    bot = bot_factory(server_config={"random_nick": True}, allowed_mimetypes=None)
    assert bot.nick.startswith("testbot")
    assert len(bot.nick) == len("testbot") + 3
    assert bot.nick[-3:].isdigit()


def test_get_version():
    """Test get_version static method."""
    version = IRCBot.get_version()
    assert "irssi" in version.lower()


def test_generate_random_nick():
    """Test random nick generation."""
    nick = IRCBot._generate_random_nick("testbot")
    assert nick.startswith("testbot")
    assert len(nick) == len("testbot") + 3
    assert nick[-3:].isdigit()


@pytest.mark.asyncio
async def test_connect_without_tls(bot):
    """Test connection without TLS."""
    with patch("dccbot.connection_lifecycle.AioConnection") as mock_connection:
        mock_conn_instance = AsyncMock()
        mock_connection.return_value = mock_conn_instance

        await bot.connect()

        mock_conn_instance.connect.assert_called_once()
        call_args = mock_conn_instance.connect.call_args
        assert call_args[0][0] == "irc.example.com"
        assert call_args[0][1] == 6667
        assert call_args[0][2] == "testbot"


@pytest.mark.asyncio
async def test_connect_with_tls(bot_factory):
    """Test connection with TLS."""
    bot = bot_factory(server_config={"use_tls": True}, allowed_mimetypes=None)

    with patch("dccbot.connection_lifecycle.AioConnection") as mock_connection:
        mock_conn_instance = AsyncMock()
        mock_connection.return_value = mock_conn_instance

        await bot.connect()

        mock_conn_instance.connect.assert_called_once()
        call_args = mock_conn_instance.connect.call_args
        assert call_args[0][1] == 6697  # TLS port


@pytest.mark.asyncio
async def test_connect_with_custom_port(bot_factory):
    """Test connection with custom port."""
    bot = bot_factory(server_config={"port": 7000}, allowed_mimetypes=None)

    with patch("dccbot.connection_lifecycle.AioConnection") as mock_connection:
        mock_conn_instance = AsyncMock()
        mock_connection.return_value = mock_conn_instance

        await bot.connect()

        call_args = mock_conn_instance.connect.call_args
        assert call_args[0][1] == 7000


@pytest.mark.asyncio
async def test_connect_tls_cert_error_retries_when_allow_self_signed(bot_factory):
    """A self-signed cert error retries unverified and checks the peer cert."""
    bot = bot_factory(server_config={"use_tls": True, "allow_self_signed": True}, allowed_mimetypes=None)

    with patch("dccbot.connection_lifecycle.AioConnection") as mock_connection, patch("dccbot.connection_lifecycle.verify_peer_self_signed") as mock_verify:
        mock_conn_instance = AsyncMock()
        mock_conn_instance.connect.side_effect = [ssl.SSLCertVerificationError("self-signed certificate"), None]
        mock_conn_instance.transport = MagicMock()
        mock_connection.return_value = mock_conn_instance

        await bot.connect()

        assert mock_conn_instance.connect.call_count == 2
        factory = mock_conn_instance.connect.call_args.kwargs["connect_factory"]
        assert factory.connection_args["ssl"].verify_mode == ssl.CERT_NONE
        mock_verify.assert_called_once_with(mock_conn_instance.transport.get_extra_info.return_value, "irc.example.com")


@pytest.mark.asyncio
async def test_connect_tls_cert_error_without_allow_self_signed(bot_factory):
    """A self-signed cert error propagates without allow_self_signed."""
    bot = bot_factory(server_config={"use_tls": True}, allowed_mimetypes=None)

    with patch("dccbot.connection_lifecycle.AioConnection") as mock_connection:
        mock_conn_instance = AsyncMock()
        mock_conn_instance.connect.side_effect = ssl.SSLCertVerificationError("self-signed certificate")
        mock_connection.return_value = mock_conn_instance

        with pytest.raises(ssl.SSLCertVerificationError):
            await bot.connect()

        mock_conn_instance.connect.assert_called_once()


@pytest.mark.asyncio
async def test_connect_allow_self_signed_ignores_other_cert_errors(bot_factory):
    """Non-self-signed verification failures do not trigger the retry."""
    bot = bot_factory(server_config={"use_tls": True, "allow_self_signed": True}, allowed_mimetypes=None)

    with patch("dccbot.connection_lifecycle.AioConnection") as mock_connection:
        mock_conn_instance = AsyncMock()
        mock_conn_instance.connect.side_effect = ssl.SSLCertVerificationError("certificate has expired")
        mock_connection.return_value = mock_conn_instance

        with pytest.raises(ssl.SSLCertVerificationError):
            await bot.connect()

        mock_conn_instance.connect.assert_called_once()


@pytest.mark.asyncio
async def test_connect_allow_self_signed_rejects_bad_peer_cert(bot_factory):
    """A rejected peer certificate after retry closes the transport and raises."""
    bot = bot_factory(server_config={"use_tls": True, "allow_self_signed": True}, allowed_mimetypes=None)

    with (
        patch("dccbot.connection_lifecycle.AioConnection") as mock_connection,
        patch("dccbot.connection_lifecycle.verify_peer_self_signed", side_effect=ssl.SSLCertVerificationError("certificate is not self-signed")),
    ):
        mock_conn_instance = AsyncMock()
        mock_conn_instance.connect.side_effect = [ssl.SSLCertVerificationError("self-signed certificate"), None]
        mock_conn_instance.transport = MagicMock()
        mock_connection.return_value = mock_conn_instance

        with pytest.raises(ssl.SSLCertVerificationError, match="not self-signed"):
            await bot.connect()

        mock_conn_instance.transport.close.assert_called_once()


@pytest.mark.asyncio
async def test_disconnect(bot):
    """Test disconnect."""
    bot.connection = MagicMock()
    await bot.disconnect("Test reason")
    bot.connection.disconnect.assert_called_once_with("Test reason")


@pytest.mark.asyncio
async def test_on_welcome(bot):
    """Test on_welcome handler."""
    bot.connection = MagicMock()
    event = MagicMock()

    with patch.object(bot, "process_command_queue", new_callable=AsyncMock) as mock_process:
        bot.on_welcome(bot.connection, event)
        await asyncio.sleep(0)
        mock_process.assert_awaited_once()


@pytest.mark.asyncio
async def test_on_welcome_with_nickserv(bot_factory, mock_bot_manager):
    """Test on_welcome with NickServ authentication."""
    bot = bot_factory(server_config={"nickserv_password": "secret"}, allowed_mimetypes=None)
    bot.connection = MagicMock()
    event = MagicMock()

    with patch.object(bot, "process_command_queue", new_callable=AsyncMock) as mock_process:
        bot.on_welcome(bot.connection, event)
        await asyncio.sleep(0)
        bot.connection.privmsg.assert_called_once_with("NickServ", "IDENTIFY secret")
        mock_process.assert_awaited_once()


def test_on_loggedin(bot):
    """Test on_loggedin handler."""
    bot.connection = MagicMock()
    event = MagicMock()
    event.arguments = ["Logged in"]

    bot.on_loggedin(bot.connection, event)
    assert bot.authenticated is True
    assert bot.authenticated_event.is_set()


@pytest.mark.asyncio
async def test_handle_authentication_no_password(bot):
    """Test _handle_authentication without password."""
    await bot._handle_authentication()


@pytest.mark.asyncio
async def test_handle_authentication_with_password(bot_factory, mock_bot_manager):
    """Test _handle_authentication with password."""
    bot = bot_factory(server_config={"nickserv_password": "secret"}, allowed_mimetypes=None, manager=mock_bot_manager)

    # Set authenticated event immediately to avoid timeout
    bot.authenticated_event.set()
    await bot._handle_authentication()


@pytest.mark.asyncio
async def test_handle_authentication_timeout(bot_factory, mock_bot_manager):
    """Test _handle_authentication with timeout."""
    bot = bot_factory(server_config={"nickserv_password": "secret"}, allowed_mimetypes=None, manager=mock_bot_manager)

    # Don't set authenticated event, should timeout. Use a short real wait_for
    # so the event's wait() coroutine is scheduled and cancelled instead of discarded.
    real_wait_for = asyncio.wait_for

    async def fake_wait_for(coro, timeout):
        await real_wait_for(coro, 0.01)

    with patch("asyncio.wait_for", new=fake_wait_for):
        await bot._handle_authentication()


def test_on_nicknameinuse_retries_random_nick(bot):
    """A 433 numeric during reconnect swaps to a random nick."""
    conn = MagicMock()
    bot.server_config["nick"] = "mybot"
    bot.nick = "mybot"

    bot.on_nicknameinuse(conn, MagicMock())

    assert bot.nick != "mybot"
    assert bot.nick.startswith("mybot")
    conn.nick.assert_called_once_with(bot.nick)


def test_on_nick_tracks_own_nick_change(bot):
    """self.nick follows server-confirmed nick changes."""
    event = MagicMock()
    event.source.nick = "oldnick"
    event.target = "newnick"
    bot.nick = "oldnick"

    bot.on_nick(MagicMock(), event)

    assert bot.nick == "newnick"


def test_on_nick_ignores_other_users(bot):
    """Nick changes of other users leave self.nick alone."""
    event = MagicMock()
    event.source.nick = "someone"
    event.target = "someoneelse"
    bot.nick = "mybot"

    bot.on_nick(MagicMock(), event)

    assert bot.nick == "mybot"


@pytest.mark.asyncio
async def test_connect_clears_closing_flag(bot):
    """connect() re-arms a bot that was previously closed."""
    conn = MagicMock()
    conn.connect = AsyncMock()
    bot._closing = True

    with patch("dccbot.connection_lifecycle.AioConnection", return_value=conn):
        await bot.connect()

    assert not bot._closing


@pytest.mark.asyncio
async def test_handle_authentication_waits_for_registration_without_password(bot):
    """Queued sends must not run before the server completes IRC registration."""
    bot.registered_event.clear()
    task = asyncio.create_task(bot._handle_authentication())
    await asyncio.sleep(0.02)

    assert not task.done()
    bot.registered_event.set()
    assert await asyncio.wait_for(task, timeout=1) is True
