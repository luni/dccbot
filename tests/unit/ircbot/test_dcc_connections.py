"""DCC connection setup tests for IRCBot."""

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


@pytest.mark.asyncio
async def test_add_md5_check_queue_item(bot):
    """Test helper that enqueues transfer for md5 verification."""
    bot.bot_manager.md5_check_queue = asyncio.Queue()
    transfer = {"filename": "file.bin"}
    await bot._add_md5_check_queue_item(transfer)
    queued = await bot.bot_manager.md5_check_queue.get()
    assert queued == transfer


def test_on_dccmsg_delegates_to_transfer_handler(bot):
    """Test on_dccmsg delegates to TransferHandler."""
    bot.transfer_handler = MagicMock()
    connection = MagicMock()
    event = MagicMock()
    bot.on_dccmsg(connection, event)
    bot.transfer_handler.on_dccmsg.assert_called_once_with(connection, event)


def test_on_dcc_disconnect_delegates_to_transfer_handler(bot):
    """Test on_dcc_disconnect delegates to TransferHandler."""
    bot.transfer_handler = MagicMock()
    connection = MagicMock()
    event = MagicMock()
    bot.on_dcc_disconnect(connection, event)
    bot.transfer_handler.on_dcc_disconnect.assert_called_once_with(connection, event)


@pytest.mark.asyncio
async def test_init_passive_dcc_connection(bot):
    """Test passive DCC connection setup with token."""
    bot.connection = MagicMock()
    bot.server_config["passive_dcc_timeout"] = 0
    mock_dcc = MagicMock()
    mock_dcc.localaddress = "192.168.1.100"
    mock_dcc.localport = 12345

    mock_listen = AsyncMock(return_value=mock_dcc)
    mock_dcc.listen = mock_listen

    with patch.object(bot, "dcc", return_value=mock_dcc) as mock_dcc_factory:
        with patch.object(bot.loop, "create_task") as mock_create_task:
            bot.init_passive_dcc_connection("sender", "test.txt", 1000, "192.168.1.100", (10000, 20000), token=42)
            mock_dcc_factory.assert_called_once_with("raw")
            # Verify the setup task was scheduled
            mock_create_task.assert_called_once()
            # Await the inner coroutine directly to verify behavior
            coro = mock_create_task.call_args[0][0]
            await coro

    mock_listen.assert_called_once_with(addr="192.168.1.100", port=(10000, 20000), ssl=None)
    bot.connection.ctcp.assert_called_once()
    ctcp_call = bot.connection.ctcp.call_args[0]
    assert ctcp_call == ("DCC", "sender", "SEND test.txt 3232235876 12345 1000 42")
    bot.connection.ctcp_reply.assert_not_called()
    assert len(bot.current_transfers) == 1
    transfer = list(bot.current_transfers.values())[0]
    assert transfer["filename"] == "test.txt"
    assert transfer["nick"] == "sender"
    assert transfer["size"] == 1000


def test_on_dcc_connect(bot):
    """Test on_dcc_connect handler."""
    event = MagicMock()
    event.source = "192.168.1.1"
    # Should not raise
    bot.on_dcc_connect(MagicMock(), event)


def test_init_dcc_connection_preserves_pending_md5(bot, mock_bot_manager):
    """Test active DCC init preserves MD5 from pack announcement."""
    bot.connection = MagicMock()
    bot.bot_manager = mock_bot_manager
    pending = create_pending_transfer("test.txt", "sender", "irc.example.com", md5="abc123", now=time.time())
    mock_bot_manager.transfers = {"test.txt": [pending]}

    with patch.object(bot, "loop") as mock_loop, patch.object(bot, "dcc", return_value=MagicMock()), patch.object(bot, "_connect_dcc", new=MagicMock()):
        bot.init_dcc_connection("sender", "127.0.0.1", 5000, "test.txt", "/tmp/downloads/test.txt", 1024, 0, False, False)

    assert pending["md5"] == "abc123"
    assert pending["id"]
    mock_loop.create_task.assert_called_once()


def test_init_dcc_connection_rejects_parallel_same_path(bot, mock_bot_manager):
    """A second active transfer on the same file path is rejected."""
    bot.bot_manager = mock_bot_manager
    mock_bot_manager.transfers = {}
    bot.dcc = MagicMock()
    bot.loop = MagicMock()
    bot._connect_dcc = MagicMock()

    bot.init_dcc_connection("sender", "127.0.0.1", 5000, "test.txt", "/tmp/downloads/test.txt", 1024, 0, False, False)
    assert bot.dcc.call_count == 1

    # A different nick offering the same file path must not start a second writer.
    bot.init_dcc_connection("other", "127.0.0.2", 5001, "test.txt", "/tmp/downloads/test.txt", 1024, 0, False, False)
    assert bot.dcc.call_count == 1


def test_init_dcc_connection_allows_same_path_after_terminal(bot, mock_bot_manager):
    """A path is free again once the earlier transfer is terminal."""
    bot.bot_manager = mock_bot_manager
    mock_bot_manager.transfers = {}
    bot.dcc = MagicMock()
    bot.loop = MagicMock()
    bot._connect_dcc = MagicMock()

    bot.init_dcc_connection("sender", "127.0.0.1", 5000, "test.txt", "/tmp/downloads/test.txt", 1024, 0, False, False)
    first = next(iter(bot.current_transfers.values()))
    first["status"] = "failed"

    bot.init_dcc_connection("other", "127.0.0.2", 5001, "test.txt", "/tmp/downloads/test.txt", 1024, 0, False, False)
    assert bot.dcc.call_count == 2


def test_init_dcc_connection_creates_download_directory(bot, mock_bot_manager, tmp_path):
    """Test active DCC init creates the download directory if missing."""
    bot.connection = MagicMock()
    bot.bot_manager = mock_bot_manager
    bot.download_path = str(tmp_path / "missing")

    with patch.object(bot, "loop"), patch.object(bot, "dcc", return_value=MagicMock()), patch.object(bot, "_connect_dcc", new=MagicMock()):
        bot.init_dcc_connection("sender", "127.0.0.1", 5000, "test.txt", str(tmp_path / "missing" / "test.txt"), 1024, 0, False, False)

    assert (tmp_path / "missing").is_dir()


@pytest.mark.asyncio
async def test_init_passive_dcc_connection_ssend(bot):
    """Test passive SDCC listener is set up and a SSEND reverse CTCP is sent."""
    bot.connection = MagicMock()
    bot.server_config["passive_dcc_timeout"] = 0
    mock_ssl_ctx = MagicMock()
    with patch.object(bot, "_get_dcc_ssl_context", return_value=mock_ssl_ctx):
        mock_dcc = MagicMock()
        mock_dcc.localaddress = "192.168.1.100"
        mock_dcc.localport = 12345

        mock_listen = AsyncMock(return_value=mock_dcc)
        mock_dcc.listen = mock_listen

        with patch.object(bot, "dcc", return_value=mock_dcc) as mock_dcc_factory:
            with patch.object(bot.loop, "create_task") as mock_create_task:
                bot.init_passive_dcc_connection("sender", "test.txt", 1000, "192.168.1.100", (10000, 20000), token=42, use_ssl=True)
                mock_dcc_factory.assert_called_once_with("raw")
                mock_create_task.assert_called_once()
                coro = mock_create_task.call_args[0][0]
                await coro

    mock_listen.assert_called_once_with(addr="192.168.1.100", port=(10000, 20000), ssl=mock_ssl_ctx)
    bot.connection.ctcp.assert_called_once()
    ctcp_call = bot.connection.ctcp.call_args[0]
    assert ctcp_call == ("DCC", "sender", "SSEND test.txt 3232235876 12345 1000 42")
    bot.connection.ctcp_reply.assert_not_called()

    transfer = list(bot.current_transfers.values())[0]
    assert transfer["ssl"] is True


@pytest.mark.asyncio
async def test_init_dcc_connection_ssend(bot, mock_bot_manager):
    """Test active SSEND uses an SSL context and the transfer records ssl=True."""
    bot.connection = MagicMock()
    bot.bot_manager = mock_bot_manager
    bot.config["allow_private_ips"] = True
    mock_ssl_ctx = MagicMock()

    mock_dcc = MagicMock()
    mock_dcc.connect = AsyncMock(return_value=MagicMock())

    with patch.object(bot, "_get_dcc_ssl_context", return_value=mock_ssl_ctx):
        with patch.object(bot, "dcc", return_value=mock_dcc) as mock_dcc_factory:
            with patch.object(bot.loop, "create_task") as mock_create_task:
                bot.init_dcc_connection("sender", "127.0.0.1", 5000, "test.txt", "/tmp/downloads/test.txt", 1024, 0, True, False)

                mock_dcc_factory.assert_called_once_with("raw")
                mock_create_task.assert_called_once()
                coro = mock_create_task.call_args[0][0]
                await coro

    # The connect call should have been made with an AioFactory carrying the SSL context.
    mock_dcc.connect.assert_called_once()
    factory = mock_dcc.connect.call_args.kwargs["connect_factory"]
    assert factory.connection_args["ssl"] is mock_ssl_ctx

    transfer = list(bot.current_transfers.values())[0]
    assert transfer["ssl"] is True


@pytest.mark.asyncio
async def test_connect_dcc_rejects_private_resolving_hostname(bot):
    """Hostname offers resolving to private IPs are refused before connecting."""
    bot.config = {"allow_private_ips": False}
    dcc = MagicMock()
    dcc.connect = AsyncMock()
    transfer_item = {"filename": "f.bin"}
    bot.current_transfers[dcc] = transfer_item
    bot._host_is_private = AsyncMock(return_value=True)

    await bot._connect_dcc(dcc, "peer.example.com", 5000, MagicMock(), transfer_item)

    dcc.connect.assert_not_called()
    assert transfer_item["status"] == "error"
    assert dcc not in bot.current_transfers


@pytest.mark.asyncio
async def test_connect_dcc_allows_public_host(bot):
    """Public peers connect normally."""
    bot.config = {"allow_private_ips": False}
    dcc = MagicMock()
    dcc.connect = AsyncMock()
    transfer_item = {"filename": "f.bin"}
    factory = MagicMock()
    bot._host_is_private = AsyncMock(return_value=False)

    await bot._connect_dcc(dcc, "peer.example.com", 5000, factory, transfer_item)

    dcc.connect.assert_awaited_once_with("peer.example.com", 5000, connect_factory=factory, transfer_item=transfer_item)


@pytest.mark.asyncio
async def test_host_is_private(bot):
    """_host_is_private covers IP literals and resolved hostnames."""
    assert await bot._host_is_private("10.0.0.1", 5000) is True
    assert await bot._host_is_private("8.8.8.8", 5000) is False

    bot.loop = MagicMock()
    bot.loop.getaddrinfo = AsyncMock(return_value=[(2, 1, 6, "", ("10.0.0.5", 5000))])
    assert await bot._host_is_private("peer.example.com", 5000) is True
    bot.loop.getaddrinfo = AsyncMock(return_value=[(2, 1, 6, "", ("93.184.216.34", 5000))])
    assert await bot._host_is_private("peer.example.com", 5000) is False
    bot.loop.getaddrinfo = AsyncMock(side_effect=OSError("no dns"))
    assert await bot._host_is_private("peer.example.com", 5000) is False


def test_register_transfer_merges_remote_queued_record_after_queue_wait(bot, mock_bot_manager):
    """A real DCC offer merges the queued record even when the queue wait exceeded 30s."""
    filename = "movie.mkv"
    now = time.time()
    mock_bot_manager.transfers = {
        filename: [create_pending_transfer(filename=filename, nick="sender", server=bot.server, now=now - 3600)]
    }
    pending = mock_bot_manager.transfers[filename][0]
    pending["remote_queued"] = True
    transfer_item = create_transfer(
        nick="sender",
        server=bot.server,
        peer_address="192.0.2.1",
        peer_port=5000,
        file_path="/tmp/movie.mkv",
        filename=filename,
        size=100,
        now=now,
    )

    merged = bot._register_transfer(filename, transfer_item, now)

    assert merged is pending
    assert len(mock_bot_manager.transfers[filename]) == 1
    assert merged["peer_address"] == "192.0.2.1"
    assert merged["start_time"] == now - 3600
    assert "remote_queued" not in merged


def test_register_transfer_merges_resume_pending_record_after_timeout_window(bot, mock_bot_manager):
    """A DCC ACCEPT merge clears resume-pending state even after 30 seconds."""
    filename = "movie.mkv"
    now = time.time()
    pending = create_transfer(
        nick="sender",
        server=bot.server,
        peer_address="192.0.2.1",
        peer_port=5000,
        file_path=f"/tmp/{filename}",
        filename=filename,
        size=1000,
        offset=500,
        now=now - 120,
    )
    pending["resume_pending"] = True
    mock_bot_manager.transfers = {filename: [pending]}
    transfer_item = create_transfer(
        nick="sender",
        server=bot.server,
        peer_address="192.0.2.1",
        peer_port=5000,
        file_path=f"/tmp/{filename}",
        filename=filename,
        size=1000,
        offset=500,
        now=now,
    )

    merged = bot._register_transfer(filename, transfer_item, now)

    assert merged is pending
    assert len(mock_bot_manager.transfers[filename]) == 1
    assert merged["start_time"] == now - 120
    assert "resume_pending" not in merged


def test_register_transfer_does_not_merge_terminal_pending_record(bot, mock_bot_manager):
    """A retry after a failed negotiation gets a fresh transfer record."""
    filename = "movie.mkv"
    now = time.time()
    old = create_pending_transfer(filename=filename, nick="sender", server=bot.server, now=now - 10)
    old["status"] = "failed"
    old["error"] = "DCC RESUME was not accepted"
    mock_bot_manager.transfers = {filename: [old]}
    transfer_item = create_pending_transfer(filename=filename, nick="sender", server=bot.server, now=now)

    merged = bot._register_transfer(filename, transfer_item, now)

    assert merged is transfer_item
    assert len(mock_bot_manager.transfers[filename]) == 2
    assert old["status"] == "failed"
    assert old["error"] == "DCC RESUME was not accepted"
