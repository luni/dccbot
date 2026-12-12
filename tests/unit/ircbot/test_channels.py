"""Channel management tests for IRCBot."""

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
async def test_join_channel(bot):
    """Test joining a channel."""
    bot.connection = MagicMock()
    await bot.join_channel("#test")
    bot.connection.join.assert_called_once_with("#test")


@pytest.mark.asyncio
async def test_join_channel_already_joined(bot):
    """Test joining a channel that's already joined."""
    bot.connection = MagicMock()
    bot.joined_channels["#test"] = 123456.0
    await bot.join_channel("#test")
    bot.connection.join.assert_not_called()


@pytest.mark.asyncio
async def test_join_channel_empty(bot):
    """Test joining an empty channel name."""
    bot.connection = MagicMock()
    await bot.join_channel("")
    bot.connection.join.assert_not_called()


@pytest.mark.asyncio
async def test_part_channel(bot):
    """Test parting a channel."""
    bot.connection = MagicMock()
    bot.joined_channels["#test"] = 123456.0
    await bot.part_channel("#test", "Goodbye")
    bot.connection.part.assert_called_once_with("#test", "Goodbye")
    assert "#test" not in bot.joined_channels


@pytest.mark.asyncio
async def test_part_channel_not_joined(bot):
    """Test parting a channel that's not joined."""
    bot.connection = MagicMock()
    await bot.part_channel("#test")
    bot.connection.part.assert_not_called()


@pytest.mark.asyncio
async def test_queue_command(bot):
    """Test queueing a command."""
    command = {"command": "join", "channels": ["#test"]}
    await bot.queue_command(command)
    queued = await bot.command_queue.get()
    assert queued == command


@pytest.mark.asyncio
async def test_process_command_queue_handles_join(bot):
    """Test process_command_queue processes a join command."""
    bot.authenticated = True
    bot.authenticated_event.set()
    bot.server_config["channels"] = []
    bot.connection = MagicMock()

    with (
        patch.object(bot, "_handle_authentication"),
        patch.object(bot, "join_channel", new_callable=AsyncMock),
        patch.object(bot, "_join_channels", new_callable=AsyncMock) as mock_join,
    ):
        bot.command_queue.put_nowait({"command": "join", "channels": ["#test"]})
        try:
            await asyncio.wait_for(bot.process_command_queue(), timeout=0.5)
        except asyncio.TimeoutError:
            pass

    mock_join.assert_awaited_once_with(["#test"])


def test_on_bannedfromchan(bot):
    """Test on_bannedfromchan handler."""
    bot.connection = MagicMock()
    event = MagicMock()
    event.target = "#test"
    event.arguments = ["#test"]

    bot.on_bannedfromchan(bot.connection, event)
    assert "#test" in bot.banned_channels


def test_on_nochanmodes(bot):
    """Test on_nochanmodes handler."""
    bot.connection = MagicMock()
    bot.joined_channels["#test"] = 123456.0
    event = MagicMock()
    event.arguments = ["#test", "reason"]

    bot.on_nochanmodes(bot.connection, event)
    assert "#test" not in bot.joined_channels


@pytest.mark.asyncio
async def test_cleanup_keeps_channel_with_active_transfer(bot, mock_bot_manager):
    """Idle channels with an in-flight transfer are not parted."""
    bot.connection = MagicMock()
    mock_bot_manager.transfers = {
        "file.mkv": [
            {"server": bot.server, "nick": "sender", "status": "in_progress"},
        ]
    }
    bot.joined_channels = {"#temp": 1.0}
    bot.bot_channel_map["sender"] = {"#temp"}

    await bot.cleanup(channel_idle_timeout=1, resume_timeout=1)

    bot.connection.part.assert_not_called()
    assert "#temp" in bot.joined_channels


@pytest.mark.asyncio
async def test_cleanup_parts_channel_after_transfer_completes(bot, mock_bot_manager):
    """Once the transfer is terminal the idle channel is parted normally."""
    bot.connection = MagicMock()
    mock_bot_manager.transfers = {
        "file.mkv": [
            {"server": bot.server, "nick": "sender", "status": "completed"},
        ]
    }
    bot.joined_channels = {"#temp": 1.0}
    bot.bot_channel_map["sender"] = {"#temp"}

    await bot.cleanup(channel_idle_timeout=1, resume_timeout=1)

    bot.connection.part.assert_called_once()
    assert "#temp" not in bot.joined_channels


@pytest.mark.asyncio
async def test_cleanup_never_parts_configured_channel(bot_factory, mock_bot_manager):
    """Configured primary channels are permanent and never idle out."""
    bot = bot_factory(server_config={"channels": ["#test"]}, manager=mock_bot_manager)
    bot.connection = MagicMock()
    mock_bot_manager.transfers = {}
    bot.joined_channels = {"#test": 1.0}

    await bot.cleanup(channel_idle_timeout=1, resume_timeout=1)

    bot.connection.part.assert_not_called()
    assert "#test" in bot.joined_channels


def test_on_part(bot):
    """Test on_part handler."""
    bot.connection = MagicMock()
    bot.joined_channels["#test"] = 123456.0
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "testbot"
    event.target = "#test"
    event.arguments = []

    bot.on_part(bot.connection, event)
    assert "#test" not in bot.joined_channels


def test_on_part_other_user(bot):
    """Test on_part handler for other user."""
    bot.connection = MagicMock()
    bot.joined_channels["#test"] = 123456.0
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "otheruser"
    event.target = "#test"

    bot.on_part(bot.connection, event)
    assert "#test" in bot.joined_channels


def test_on_join(bot):
    """Test on_join handler."""
    bot.connection = MagicMock()
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "testbot"
    event.target = "#test"
    event.arguments = []

    bot.on_join(bot.connection, event)
    assert "#test" in bot.joined_channels


def test_on_join_other_user(bot):
    """Test on_join handler for other user."""
    bot.connection = MagicMock()
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "otheruser"
    event.target = "#test"

    bot.on_join(bot.connection, event)
    assert "#test" not in bot.joined_channels


def test_on_kick(bot):
    """Test on_kick handler."""
    bot.connection = MagicMock()
    bot.joined_channels["#test"] = 123456.0
    event = MagicMock()
    event.target = "#test"
    event.arguments = ["testbot", "reason"]

    bot.on_kick(bot.connection, event)
    assert "#test" not in bot.joined_channels


def test_on_join_mixed_case_nick(bot):
    """Test on_join recognizes the bot despite case differences in nick."""
    bot.connection = MagicMock()
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "TestBot"
    event.target = "#test"
    event.arguments = []

    bot.on_join(bot.connection, event)
    assert "#test" in bot.joined_channels


def test_on_part_mixed_case_nick(bot):
    """Test on_part recognizes the bot despite case differences in nick."""
    bot.connection = MagicMock()
    bot.joined_channels["#test"] = 123456.0
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "TestBot"
    event.target = "#test"
    event.arguments = []

    bot.on_part(bot.connection, event)
    assert "#test" not in bot.joined_channels


def test_on_kick_other_user_ignored(bot):
    """Test on_kick does not remove the channel when another user is kicked."""
    bot.connection = MagicMock()
    bot.joined_channels["#test"] = 123456.0
    event = MagicMock()
    event.target = "#test"
    event.arguments = ["otheruser", "reason"]

    bot.on_kick(bot.connection, event)
    assert "#test" in bot.joined_channels


def test_resolve_channel_from_event_fallback_priority(bot):
    """Ensure fallback is preferred when resolving channel names."""
    event = MagicMock()
    event.arguments = ["#from_args"]
    event.target = "#from_target"

    result = bot._resolve_channel_from_event(event, fallback="#from_fallback")

    assert result == "#from_fallback"


def test_resolve_channel_from_event_uses_arguments(bot):
    """Ensure arguments are used when fallback is missing."""
    event = MagicMock()
    event.arguments = ["#from_args", bot.nick]
    event.target = bot.nick

    result = bot._resolve_channel_from_event(event)

    assert result == "#from_args"


def test_store_join_failure_records_reason(bot):
    """Verify join failures are tracked and remove pending channel state."""
    event = MagicMock()
    event.arguments = ["#chan"]
    bot.joined_channels["#chan"] = 123456.0

    bot._store_join_failure(event, "Test reason")

    assert bot.pending_join_failures["#chan"] == "Test reason"
    assert "#chan" not in bot.joined_channels


@pytest.mark.parametrize(
    ("handler_name", "expected_reason"),
    [
        ("on_channelisfull", "Channel is full"),
        ("on_inviteonlychan", "Invite-only channel"),
        ("on_badchannelkey", "Bad channel key/password"),
        ("on_badchanmask", "Bad channel mask"),
        ("on_toomanychannels", "Too many channels joined"),
    ],
)
def test_join_failure_numerics_call_store(bot, handler_name, expected_reason):
    """Static reason numerics should forward the expected reason to the helper."""
    event = MagicMock()
    event.arguments = ["#chan", "details"]

    with patch.object(bot, "_store_join_failure") as mock_store:
        getattr(bot, handler_name)(bot.connection, event)

    mock_store.assert_called_once_with(event, expected_reason)


def test_on_nochanmodes_uses_server_reason(bot):
    """ERR_NOCHANMODES should pass through server supplied text."""
    event = MagicMock()
    event.arguments = ["#chan", "mode restriction"]

    with patch.object(bot, "_store_join_failure") as mock_store:
        bot.on_nochanmodes(bot.connection, event)

    mock_store.assert_called_once_with(event, "mode restriction")


def test_on_nosuchchannel_uses_second_argument_when_available(bot):
    """ERR_NOSUCHCHANNEL should prefer human readable server reason."""
    event = MagicMock()
    event.arguments = ["#chan", "No such channel"]

    with patch.object(bot, "_store_join_failure") as mock_store:
        bot.on_nosuchchannel(bot.connection, event)

    mock_store.assert_called_once_with(event, "No such channel")


def test_on_bannedfromchan_tracks_banned_channels(bot):
    """ERR_BANNEDFROMCHAN should mark the channel as banned."""
    event = MagicMock()
    event.arguments = ["#chan"]

    with patch.object(bot, "_store_join_failure") as mock_store:
        bot.on_bannedfromchan(bot.connection, event)

    mock_store.assert_called_once_with(event, "Banned from channel")
    assert "#chan" in bot.banned_channels


@pytest.mark.asyncio
async def test_handle_part_command(bot):
    """Test _handle_part_command."""
    bot.connection = MagicMock()
    bot.joined_channels["#test"] = 123456.0
    data = {
        "channels": ["#test"],
        "reason": "Goodbye",
    }

    await bot._handle_part_command(data)
    bot.connection.part.assert_called_once_with("#test", "Goodbye")


@pytest.mark.asyncio
async def test_handle_part_command_parts_also_join(bot_factory):
    """Test part command also parts also_join channels of the primary."""
    bot = bot_factory(server_config={"also_join": {"#main": ["#extra"]}})
    bot.connection = MagicMock()
    bot.joined_channels = {"#main": 1.0, "#extra": 1.0}

    await bot._handle_part_command({"channels": ["#main"]})

    parted = {call.args[0] for call in bot.connection.part.call_args_list}
    assert parted == {"#main", "#extra"}
    assert "#extra" not in bot.joined_channels


@pytest.mark.asyncio
async def test_handle_part_command_keeps_shared_also_join(bot_factory):
    """Test part command keeps an also_join channel claimed by another joined primary."""
    bot = bot_factory(server_config={"also_join": {"#main": ["#extra"], "#other": ["#extra"]}})
    bot.connection = MagicMock()
    bot.joined_channels = {"#main": 1.0, "#other": 1.0, "#extra": 1.0}

    await bot._handle_part_command({"channels": ["#main"]})

    parted = {call.args[0] for call in bot.connection.part.call_args_list}
    assert parted == {"#main"}
    assert "#extra" in bot.joined_channels


@pytest.mark.asyncio
async def test_handle_part_command_keeps_configured_primary(bot_factory):
    """Test part command keeps an also_join channel that is a configured channel."""
    bot = bot_factory(server_config={"channels": ["#extra"], "also_join": {"#main": ["#extra"]}})
    bot.connection = MagicMock()
    bot.joined_channels = {"#main": 1.0, "#extra": 1.0}

    await bot._handle_part_command({"channels": ["#main"]})

    parted = {call.args[0] for call in bot.connection.part.call_args_list}
    assert parted == {"#main"}
    assert "#extra" in bot.joined_channels


def test_forget_channel_clears_nick_mappings(bot):
    """Test _forget_channel removes the channel from bot_channel_map."""
    bot.joined_channels = {"#main": 1.0, "#extra": 1.0}
    bot.bot_channel_map["testuser"] = {"#main", "#extra"}
    bot.bot_channel_map["otheruser"] = {"#other"}

    bot._forget_channel("#main")

    assert bot.bot_channel_map["testuser"] == {"#extra"}
    assert bot.bot_channel_map["otheruser"] == {"#other"}

    bot._forget_channel("#extra")

    assert "testuser" not in bot.bot_channel_map


def test_update_channel_mapping(bot):
    """Test _update_channel_mapping only touches channels the bot has joined."""
    bot.joined_channels = {"#test1": 1.0, "#test2": 1.0}
    bot._update_channel_mapping("testuser", ["#test1", "#test2"])
    assert "testuser" in bot.bot_channel_map
    assert bot.bot_channel_map["testuser"] == {"#test1", "#test2"}
    assert bot.joined_channels["#test1"] > 1.0
    assert bot.joined_channels["#test2"] > 1.0


def test_update_channel_mapping_does_not_create_phantom_channels(bot):
    """Test _update_channel_mapping does not add unjoined channels."""
    bot.joined_channels = {"#test1": 1.0}
    bot._update_channel_mapping("testuser", ["#test1", "#test2"])
    assert bot.bot_channel_map["testuser"] == {"#test1", "#test2"}
    assert "#test2" not in bot.joined_channels


def test_update_channel_mapping_includes_also_join(bot_factory):
    """Test _update_channel_mapping expands also_join channels."""
    bot = bot_factory(server_config={"also_join": {"#main": ["#extra"]}})
    bot.joined_channels = {"#main": 1.0, "#extra": 1.0}
    bot._update_channel_mapping("testuser", ["#main"])
    assert bot.bot_channel_map["testuser"] == {"#main", "#extra"}
    assert bot.joined_channels["#main"] > 1.0
    assert bot.joined_channels["#extra"] > 1.0


def test_update_channel_mapping_existing_user(bot):
    """Test _update_channel_mapping with existing user."""
    bot.joined_channels = {"#test1": 1.0, "#test2": 1.0}
    bot.bot_channel_map["testuser"] = {"#test1"}
    bot._update_channel_mapping("testuser", ["#test2"])
    assert bot.bot_channel_map["testuser"] == {"#test1", "#test2"}
    assert bot.joined_channels["#test2"] > 1.0


@pytest.mark.asyncio
async def test_join_channels(bot):
    """Test _join_channels method."""
    bot.connection = MagicMock()

    with patch.object(bot, "join_channel", new_callable=AsyncMock) as mock_join:
        bot.joined_channels["#test1"] = 123456.0
        await bot._join_channels(["#test1", "#test2"])
        assert mock_join.call_count == 2


@pytest.mark.asyncio
async def test_join_channels_with_also_join(bot_factory, mock_bot_manager):
    """Test _join_channels with also_join configuration."""
    bot = bot_factory(server_config={"also_join": {"#test": ["#extra1", "#extra2"]}}, allowed_mimetypes=None, manager=mock_bot_manager)
    bot.connection = MagicMock()

    with patch.object(bot, "join_channel", new_callable=AsyncMock) as mock_join:
        bot.joined_channels["#test"] = 123456.0
        bot.joined_channels["#extra1"] = 123456.0
        bot.joined_channels["#extra2"] = 123456.0
        await bot._join_channels(["#test"])
        # Should join #test, #extra1, and #extra2
        assert mock_join.call_count == 3


@pytest.mark.asyncio
async def test_join_channels_returns_quickly_when_disconnected(bot):
    """No join confirmation is awaited while the connection is down."""
    conn = MagicMock()
    conn.connected = False
    bot.connection = conn

    start = time.time()
    await bot._join_channels(["#chan"])

    assert time.time() - start < 5
    assert "#chan" not in bot.joined_channels


@pytest.mark.asyncio
async def test_process_command_queue_proceeds_unauthenticated_when_connected(bot, caplog):
    """A NickServ timeout on a live connection warns and keeps consuming."""
    bot.connection = MagicMock()
    bot.server_config["channels"] = []

    with patch.object(bot, "_handle_authentication", new=AsyncMock(return_value=False)), caplog.at_level(logging.WARNING):
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(bot.process_command_queue(), timeout=0.5)

    assert "proceeding anyway" in caplog.text


@pytest.mark.asyncio
async def test_process_command_queue_returns_when_disconnected(bot):
    """A dead transport after the auth wait stops the consumer quietly."""
    conn = MagicMock()
    conn.connected = False
    bot.connection = conn
    bot.server_config["channels"] = []

    with patch.object(bot, "_handle_authentication", new=AsyncMock(return_value=False)):
        # Returns instead of blocking on command_queue.get().
        await asyncio.wait_for(bot.process_command_queue(), timeout=1)


def test_touch_channels_for_null_nick(bot):
    """_touch_channels_for_nick with a None nick is a no-op."""
    bot.bot_channel_map = {}
    bot._touch_channels_for_nick(None)


@pytest.mark.asyncio
async def test_cleanup_keeps_channel_with_remote_queued_pack(bot, mock_bot_manager):
    """An idle channel remains joined while the requested pack is remotely queued."""
    bot.connection = MagicMock()
    mock_bot_manager.transfers = {}
    bot.joined_channels = {"#temp": 1.0}
    bot.bot_channel_map["sender"] = {"#temp"}
    event = MagicMock()
    event.source = MagicMock()
    event.source.nick = "sender"
    event.arguments = ["** Queued pack #1029 (movie.mkv) in position 2 (ETA: 30m)"]

    bot.on_privmsg(bot.connection, event)
    bot.joined_channels["#temp"] = 1.0
    await bot.cleanup(channel_idle_timeout=1, resume_timeout=1)

    bot.connection.part.assert_not_called()
    assert "#temp" in bot.joined_channels


@pytest.mark.asyncio
async def test_cleanup_marks_unanswered_resume_as_failed(bot, mock_bot_manager, caplog):
    """An expired resume negotiation is surfaced as a failed transfer."""
    now = time.time()
    filename = "movie.mkv"
    file_path = f"/tmp/{filename}"
    pending = create_transfer(
        nick="sender",
        server=bot.server,
        peer_address="192.0.2.1",
        peer_port=5000,
        file_path=file_path,
        filename=filename,
        size=1000,
        offset=500,
        now=now - 31,
    )
    pending["resume_pending"] = True
    mock_bot_manager.transfers = {filename: [pending]}
    bot.resume_queue = {
        "sender": [("192.0.2.1", 5000, filename, file_path, 1000, 500, False, False, now - 31)],
    }

    with caplog.at_level(logging.WARNING):
        await bot.cleanup(channel_idle_timeout=0, resume_timeout=30)

    assert bot.resume_queue["sender"] == []
    assert pending["status"] == "failed"
    assert "DCC RESUME was not accepted" in pending["error"]
    assert pending["connected"] is False
    assert "resume_pending" not in pending
    assert "DCC RESUME was not accepted" in caplog.text


@pytest.mark.asyncio
async def test_cleanup_marks_unanswered_passive_resume_as_failed(bot, mock_bot_manager, caplog):
    """An expired passive resume negotiation is surfaced as a failed transfer."""
    now = time.time()
    filename = "movie.mkv"
    file_path = f"/tmp/{filename}"
    bot.server_config["passive_dcc_timeout"] = 0
    pending = create_pending_transfer(filename=filename, nick="sender", server=bot.server, now=now - 31)
    pending.update({
        "file_path": file_path,
        "size": 1000,
        "offset": 500,
        "resume_pending": True,
    })
    mock_bot_manager.transfers = {filename: [pending]}
    bot.passive_resume_queue = {
        ("sender", 42): {
            "filename": filename,
            "size": 1000,
            "offset": 500,
            "file_path": file_path,
            "listen_ip": "127.0.0.1",
            "port_range": (15000, 16000),
            "use_ssl": False,
            "requested_time": now - 31,
        },
    }

    with caplog.at_level(logging.WARNING):
        await bot.cleanup(channel_idle_timeout=0, resume_timeout=30)

    assert ("sender", 42) not in bot.passive_resume_queue
    assert pending["status"] == "failed"
    assert "DCC RESUME was not accepted" in pending["error"]
    assert pending["connected"] is False
    assert "resume_pending" not in pending
    assert "DCC RESUME was not accepted" in caplog.text
