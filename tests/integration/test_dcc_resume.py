"""End-to-end wire tests for active DCC resume negotiation."""

from __future__ import annotations

import asyncio
import contextlib
import shlex
import struct
import uuid
from pathlib import Path

import pytest

XDCC_BOT_NICK = "xdccbot"
XDCC_CHANNEL = "#test"
TEST_PACK_SIZE = 524288


def _capture_welcome(bot) -> asyncio.Event:
    welcomed = asyncio.Event()
    original_on_welcome = bot.on_welcome

    def capture_on_welcome(connection, event):
        welcomed.set()
        return original_on_welcome(connection, event)

    bot.on_welcome = capture_on_welcome
    return welcomed


async def _wait_until(predicate, timeout: float, interval: float = 0.1) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        if predicate():
            return True
        if asyncio.get_running_loop().time() >= deadline:
            return False
        await asyncio.sleep(interval)


async def _send_irc(writer: asyncio.StreamWriter, line: str) -> None:
    writer.write((line + "\r\n").encode())
    await writer.drain()


async def _read_irc_line(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, received_lines: list[str]) -> str:
    while True:
        raw = await asyncio.wait_for(reader.readline(), timeout=10)
        if not raw:
            raise AssertionError("IRC server closed the fake sender connection")
        line = raw.decode(errors="replace").rstrip("\r\n")
        received_lines.append(line)
        if line.startswith("PING"):
            await _send_irc(writer, "PONG " + line[5:].lstrip())
            continue
        return line


async def _wait_for_registration(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, received_lines: list[str], nick: str) -> None:
    welcomed = False
    while True:
        line = await _read_irc_line(reader, writer, received_lines)
        if f" 001 {nick} " in line or line.endswith(f" 001 {nick}"):
            welcomed = True
        if welcomed and (f" 376 {nick} " in line or f" 422 {nick} " in line):
            return


async def _wait_for_channel_join(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    received_lines: list[str],
    nick: str,
    channel: str,
) -> bool:
    deadline = asyncio.get_running_loop().time() + 5
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return False
        try:
            line = await asyncio.wait_for(_read_irc_line(reader, writer, received_lines), timeout=remaining)
        except TimeoutError:
            return False
        source_nick = line.split("!", 1)[0].removeprefix(":")
        if source_nick == nick and " JOIN " in line and channel in line:
            return True


async def _wait_for_resume_line(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, received_lines: list[str]) -> str | None:
    deadline = asyncio.get_running_loop().time() + 5
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return None
        try:
            line = await asyncio.wait_for(_read_irc_line(reader, writer, received_lines), timeout=remaining)
        except TimeoutError:
            return None
        if "\x01DCC RESUME " in line:
            return line


async def _send_resumed_payload(peer_connections: asyncio.Queue) -> None:
    peer_reader, peer_writer = await asyncio.wait_for(peer_connections.get(), timeout=10)
    peer_writer.write(b"b" * 500)
    await peer_writer.drain()

    ack = await asyncio.wait_for(peer_reader.readexactly(4), timeout=5)
    assert struct.unpack("!I", ack)[0] == 1000
    peer_writer.close()
    with contextlib.suppress(ConnectionError):
        await peer_writer.wait_closed()


def _completed_transfer(bot_manager, filename: str):
    return next(
        (
            transfer
            for transfer_list in bot_manager.transfers.values()
            for transfer in transfer_list
            if transfer.get("filename") == filename and transfer.get("status") == "completed"
        ),
        None,
    )


def _has_completed_transfer(bot_manager, filename: str) -> bool:
    return _completed_transfer(bot_manager, filename) is not None


def _transfer_entry(bot, filename: str):
    return next(
        ((dcc, transfer) for dcc, transfer in bot.current_transfers.items() if transfer.get("filename") == filename),
        None,
    )


def _transfer_bytes_received(bot, filename: str) -> int:
    entry = _transfer_entry(bot, filename)
    return 0 if entry is None else int(entry[1].get("bytes_received", 0))


def _resume_payload(ctcp_queries: list[tuple[str, str, str]], filename: str) -> str | None:
    return next(
        (parameters for command, _target, parameters in ctcp_queries if command == "DCC" and parameters.startswith(f"RESUME {filename} ")),
        None,
    )


async def _wait_for_completed_transfer(bot_manager, filename: str) -> bool:
    for _ in range(30):
        await asyncio.sleep(0.5)
        if _has_completed_transfer(bot_manager, filename):
            return True
    return False


async def _close_writer(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(ConnectionError):
        await writer.wait_closed()


async def _disconnect_bot(bot) -> None:
    if bot.connection and bot.connection.connected:
        await bot.disconnect("Test complete")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_active_dcc_resume_wire_negotiation(irc_bot_factory, irc_bot_manager):
    """Resume uses a CTCP query and accepts the sender's CTCP reply.

    This exercises the real IRC wire format in both directions: the bot must
    send DCC RESUME in a PRIVMSG (not NOTICE), then accept the peer's DCC
    ACCEPT even when the peer sends it as a CTCP reply in a NOTICE.
    """
    irc_bot_manager.config["allow_private_ips"] = True
    irc_bot_manager.config["incomplete_suffix"] = ".incomplete"

    bot = irc_bot_factory()
    bot_welcomed = _capture_welcome(bot)

    filename = "resume-test.txt"
    download_path = Path(irc_bot_manager.config["default_download_path"])
    incomplete_path = download_path / f"{filename}.incomplete"
    incomplete_path.write_bytes(b"a" * 500)

    peer_connections: asyncio.Queue[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = asyncio.Queue()

    async def accept_dcc_peer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await peer_connections.put((reader, writer))

    dcc_listener = await asyncio.start_server(accept_dcc_peer, "127.0.0.1", 0)
    dcc_port = dcc_listener.sockets[0].getsockname()[1]

    irc_reader, irc_writer = await asyncio.open_connection("127.0.0.1", 6667)
    sender_nick = f"send{uuid.uuid4().hex[:10]}"
    received_lines: list[str] = []

    try:
        await asyncio.wait_for(bot.connect(), timeout=30.0)
        await asyncio.wait_for(bot_welcomed.wait(), timeout=10)

        await _send_irc(irc_writer, f"NICK {sender_nick}")
        await _send_irc(irc_writer, f"USER {sender_nick} 0 * :{sender_nick}")
        await _wait_for_registration(irc_reader, irc_writer, received_lines, sender_nick)

        channel = f"#r{uuid.uuid4().hex[:10]}"
        await _send_irc(irc_writer, f"JOIN {channel}")
        await bot.join_channel(channel)
        bot_joined = await _wait_for_channel_join(irc_reader, irc_writer, received_lines, bot.nick, channel)
        assert bot_joined, f"bot did not join the common channel; received {received_lines}"

        await _send_irc(irc_writer, f"PRIVMSG {bot.nick} :\x01DCC SEND {filename} 2130706433 {dcc_port} 1000\x01")

        resume_line = await _wait_for_resume_line(irc_reader, irc_writer, received_lines)
        assert resume_line is not None, f"bot did not send a DCC RESUME negotiation; received {received_lines}"

        parts = resume_line.split(" ", 3)
        assert len(parts) == 4
        assert parts[1] == "PRIVMSG"
        assert parts[2] == sender_nick
        assert parts[3] == f":\x01DCC RESUME {filename} {dcc_port} 500\x01"

        await _send_irc(irc_writer, f"NOTICE {bot.nick} :\x01DCC ACCEPT {filename} {dcc_port} 500\x01")
        await _send_resumed_payload(peer_connections)

        completed = await _wait_for_completed_transfer(irc_bot_manager, filename)
        assert completed, f"resumed transfer did not complete: {irc_bot_manager.transfers}"
        assert (download_path / filename).read_bytes() == b"a" * 500 + b"b" * 500

    finally:
        dcc_listener.close()
        await dcc_listener.wait_closed()
        await _close_writer(irc_writer)
        await _disconnect_bot(bot)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_iroffer_xdcc_resume_after_interruption(irc_bot_factory, irc_bot_manager):
    """Interrupt an iroffer download, then complete it through DCC RESUME."""
    irc_bot_manager.config["allow_private_ips"] = True
    irc_bot_manager.config["incomplete_suffix"] = ".incomplete"

    bot = irc_bot_factory()
    bot_welcomed = _capture_welcome(bot)
    filename = "test1.bin"
    download_path = Path(irc_bot_manager.config["default_download_path"])
    final_path = download_path / filename
    ctcp_queries: list[tuple[str, str, str]] = []
    original_ctcp = None

    try:
        await asyncio.wait_for(bot.connect(), timeout=30.0)
        await asyncio.wait_for(bot_welcomed.wait(), timeout=10)
        await bot.join_channel(XDCC_CHANNEL)
        joined = await _wait_until(lambda: XDCC_CHANNEL in bot.joined_channels, timeout=5)
        assert joined, f"bot did not join {XDCC_CHANNEL}"

        original_ctcp = bot.connection.ctcp

        def capture_ctcp(command: str, target: str, parameters: str = ""):
            ctcp_queries.append((command, target, parameters))
            return original_ctcp(command, target, parameters)

        bot.connection.ctcp = capture_ctcp
        bot.connection.privmsg(XDCC_BOT_NICK, "xdcc send 1")

        started = await _wait_until(lambda: _transfer_bytes_received(bot, filename) >= 32768, timeout=10)
        assert started, f"initial transfer did not start: {irc_bot_manager.transfers}"
        entry = _transfer_entry(bot, filename)
        assert entry is not None
        dcc, transfer = entry
        file_path = Path(transfer["file_path"])
        assert file_path.name.endswith(".incomplete")

        dcc.disconnect("simulated interruption")
        disconnected = await _wait_until(lambda: not bot.current_transfers, timeout=5)
        assert disconnected, "interrupted transfer was not finalized"
        partial_size = file_path.stat().st_size
        assert 0 < partial_size < TEST_PACK_SIZE

        await asyncio.sleep(1)
        bot.connection.privmsg(XDCC_BOT_NICK, "xdcc send 1")

        resumed = await _wait_until(lambda: _resume_payload(ctcp_queries, filename) is not None, timeout=10)
        assert resumed, f"bot did not send DCC RESUME to iroffer: {ctcp_queries}"
        resume_parameters = shlex.split(_resume_payload(ctcp_queries, filename) or "")
        assert resume_parameters[:2] == ["RESUME", filename]
        assert int(resume_parameters[3]) == partial_size

        completed = await _wait_for_completed_transfer(irc_bot_manager, filename)
        assert completed, f"resumed iroffer transfer did not complete: {irc_bot_manager.transfers}"
        completed_transfer = _completed_transfer(irc_bot_manager, filename)
        assert completed_transfer is not None
        assert completed_transfer["offset"] == partial_size
        assert final_path.stat().st_size == TEST_PACK_SIZE
    finally:
        if original_ctcp is not None and bot.connection:
            bot.connection.ctcp = original_ctcp
        await _disconnect_bot(bot)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_active_dcc_resume_timeout_marks_transfer_failed(irc_bot_factory, irc_bot_manager):
    """An unanswered wire-level DCC RESUME becomes a visible failed transfer."""
    irc_bot_manager.config["allow_private_ips"] = True
    irc_bot_manager.config["incomplete_suffix"] = ".incomplete"

    bot = irc_bot_factory()
    bot_welcomed = _capture_welcome(bot)

    filename = "resume-timeout.txt"
    download_path = Path(irc_bot_manager.config["default_download_path"])
    (download_path / f"{filename}.incomplete").write_bytes(b"a" * 500)

    irc_reader, irc_writer = await asyncio.open_connection("127.0.0.1", 6667)
    sender_nick = f"send{uuid.uuid4().hex[:10]}"
    received_lines: list[str] = []

    try:
        await asyncio.wait_for(bot.connect(), timeout=30.0)
        await asyncio.wait_for(bot_welcomed.wait(), timeout=10)

        await _send_irc(irc_writer, f"NICK {sender_nick}")
        await _send_irc(irc_writer, f"USER {sender_nick} 0 * :{sender_nick}")
        await _wait_for_registration(irc_reader, irc_writer, received_lines, sender_nick)

        channel = f"#r{uuid.uuid4().hex[:10]}"
        await _send_irc(irc_writer, f"JOIN {channel}")
        await bot.join_channel(channel)
        bot_joined = await _wait_for_channel_join(irc_reader, irc_writer, received_lines, bot.nick, channel)
        assert bot_joined, f"bot did not join the common channel; received {received_lines}"

        await _send_irc(irc_writer, f"PRIVMSG {bot.nick} :\x01DCC SEND {filename} 2130706433 5000 1000\x01")
        resume_line = await _wait_for_resume_line(irc_reader, irc_writer, received_lines)
        assert resume_line is not None, f"bot did not send a DCC RESUME negotiation; received {received_lines}"

        records = irc_bot_manager.transfers.get(filename, [])
        assert len(records) == 1
        transfer = records[0]
        assert transfer["status"] == "started"
        assert transfer["resume_pending"] is True

        await asyncio.sleep(0.01)
        await bot.cleanup(channel_idle_timeout=0, resume_timeout=0)

        assert not bot.resume_queue.get(sender_nick)
        assert transfer["status"] == "failed"
        assert "DCC RESUME was not accepted" in transfer["error"]
        assert transfer["connected"] is False
        assert "resume_pending" not in transfer
    finally:
        await _close_writer(irc_writer)
        await _disconnect_bot(bot)
