"""Reconnect behavior tests for IRCBot."""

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
async def test_on_disconnect_schedules_reconnect_with_pending_work(bot):
    """A dropped connection with pending work schedules the reconnect loop."""
    conn = MagicMock()
    bot.connection = conn
    bot.loop = asyncio.get_running_loop()
    bot.joined_channels["#chan"] = time.time()

    async def fake_reconnect():
        return

    bot._reconnect = fake_reconnect
    bot.on_disconnect(conn, MagicMock())

    assert bot._reconnect_task is not None
    await bot._reconnect_task


@pytest.mark.asyncio
async def test_on_disconnect_no_reconnect_when_closing(bot):
    """An intentional disconnect never triggers a reconnect."""
    conn = MagicMock()
    bot.connection = conn
    bot._closing = True
    bot.joined_channels["#chan"] = time.time()

    bot.on_disconnect(conn, MagicMock())

    assert bot._reconnect_task is None


@pytest.mark.asyncio
async def test_on_disconnect_ignores_stale_connection(bot):
    """Disconnect events from a replaced connection object are ignored."""
    conn = MagicMock()
    bot.connection = conn
    bot.joined_channels["#chan"] = time.time()

    bot.on_disconnect(MagicMock(), MagicMock())

    assert bot._reconnect_task is None


@pytest.mark.asyncio
async def test_on_disconnect_no_reconnect_without_work(bot):
    """With nothing pending, a dropped connection is not reconnected."""
    conn = MagicMock()
    bot.connection = conn

    bot.on_disconnect(conn, MagicMock())

    assert bot._reconnect_task is None


@pytest.mark.asyncio
async def test_reconnect_retries_until_connected(bot):
    """_reconnect retries connect() with backoff until it succeeds."""
    bot.joined_channels["#chan"] = time.time()
    bot._reconnect_delay = 0
    attempts = []

    async def flaky_connect():
        attempts.append(1)
        if len(attempts) < 3:
            raise OSError("connect failed")
        bot.connection = MagicMock()

    with patch.object(bot, "connect", side_effect=flaky_connect):
        await bot._reconnect()

    assert len(attempts) == 3


@pytest.mark.asyncio
async def test_reconnect_gives_up_without_pending_work(bot):
    """_reconnect exits immediately when there is nothing to reconnect for."""
    with patch.object(bot, "connect", new=AsyncMock()) as connect_mock:
        await bot._reconnect()

    connect_mock.assert_not_called()


@pytest.mark.asyncio
async def test_kick_reconnect_schedules_when_offline(bot):
    """New work while disconnected kicks the reconnect loop."""
    conn = MagicMock()
    conn.connected = False
    bot.connection = conn
    bot.loop = asyncio.get_running_loop()

    bot._kick_reconnect()

    assert bot._reconnect_task is not None
    bot._reconnect_task.cancel()


@pytest.mark.asyncio
async def test_kick_reconnect_noop_when_connected(bot):
    """No reconnect task is started while the connection is live."""
    conn = MagicMock()
    conn.connected = True
    bot.connection = conn
    bot.loop = asyncio.get_running_loop()

    bot._kick_reconnect()

    assert bot._reconnect_task is None


@pytest.mark.asyncio
async def test_queue_command_kicks_reconnect(bot):
    """Queueing a command on a dead connection starts the reconnect loop."""
    conn = MagicMock()
    conn.connected = False
    bot.connection = conn
    bot.loop = asyncio.get_running_loop()

    await bot.queue_command({"command": "part"})

    assert bot._reconnect_task is not None
    bot._reconnect_task.cancel()


@pytest.mark.asyncio
async def test_reconnect_gives_up_after_max_attempts(bot):
    """_reconnect stops after reconnect_max_attempts failed connects."""
    bot.joined_channels["#chan"] = time.time()
    bot.config = {"reconnect_max_attempts": 3}
    bot._reconnect_delay = 0
    attempts = []

    async def fail_connect():
        attempts.append(1)
        raise OSError("connect failed")

    with patch.object(bot, "connect", side_effect=fail_connect):
        await bot._reconnect()

    assert len(attempts) == 3


@pytest.mark.asyncio
async def test_reconnect_disabled_with_zero_attempts(bot, caplog):
    """reconnect_max_attempts=0 never attempts a connect and says it is disabled."""
    bot.joined_channels["#chan"] = time.time()
    bot.config = {"reconnect_max_attempts": 0}

    with caplog.at_level(logging.INFO), patch.object(bot, "connect", new=AsyncMock()) as connect_mock:
        await bot._reconnect()

    connect_mock.assert_not_called()
    assert "disabled" in caplog.text
    assert "Giving up" not in caplog.text


@pytest.mark.asyncio
async def test_reconnect_max_attempts_per_server_override(bot):
    """A server-level reconnect_max_attempts overrides the global one."""
    bot.config = {"reconnect_max_attempts": 9}
    bot.server_config["reconnect_max_attempts"] = 2
    assert bot._get_reconnect_max_attempts() == 2


@pytest.mark.asyncio
async def test_reconnect_max_attempts_invalid_falls_back_to_default(bot):
    """Non-numeric reconnect_max_attempts values fall back to 5."""
    bot.config = {"reconnect_max_attempts": "many"}
    assert bot._get_reconnect_max_attempts() == 5
    bot.config = {"reconnect_max_attempts": True}
    assert bot._get_reconnect_max_attempts() == 5


@pytest.mark.asyncio
async def test_reconnect_attempt_budget_is_cumulative_across_drops(bot):
    """A server that accepts the connection but drops us must not reset the budget.

    Otherwise a rejection such as a G-Line turns into an endless reconnect loop:
    the budget and backoff only reset once the connection fully registers.
    """
    bot.joined_channels["#chan"] = time.time()
    bot.config = {"reconnect_max_attempts": 4}
    bot._reconnect_delay = 0
    attempts = []

    async def fail_connect():
        attempts.append(1)
        raise OSError("connect failed")

    with patch.object(bot, "connect", side_effect=fail_connect):
        await bot._reconnect()
        await bot._reconnect()

    assert len(attempts) == 4


@pytest.mark.asyncio
async def test_on_yourebannedcreep_sets_cooldown(bot):
    """A network ban is logged with its reason and delays the next attempt."""
    bot.connection = MagicMock()
    bot.loop = asyncio.get_running_loop()
    bot.joined_channels["#chan"] = time.time()

    event = MagicMock()
    event.arguments = ["yellgurl", "You have received a G-Line: not following the rules"]
    bot.on_yourebannedcreep(bot.connection, event)

    assert bot._banned is True
    assert bot._ban_retry_at > time.time()

    # A drop still schedules the reconnect loop - it just waits out the cooldown.
    bot.on_disconnect(bot.connection, MagicMock())
    assert bot._reconnect_task is not None

    with patch.object(bot, "connect", new=AsyncMock()) as connect_mock:
        with patch("dccbot.connection_lifecycle.RECONNECT_MAX_DELAY", 0.05):
            bot._ban_retry_at = time.time() + 0.05
            start = time.time()
            await bot._reconnect_task
            assert time.time() - start >= 0.04
    connect_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_queue_command_warns_when_banned(bot, caplog):
    """Queueing work for a network we are banned from says so."""
    conn = MagicMock()
    conn.connected = False
    bot.connection = conn
    bot.loop = asyncio.get_running_loop()
    bot._banned = True
    bot._ban_retry_at = time.time() + 60

    with caplog.at_level(logging.WARNING), patch.object(bot, "_reconnect", new=AsyncMock()):
        await bot.queue_command({"command": "join", "channels": ["#chan"]})

    assert "banned" in caplog.text.lower()


@pytest.mark.asyncio
async def test_on_welcome_resets_reconnect_budget(bot):
    """A fully registered connection clears the ban and restores the budget."""
    bot._banned = True
    bot._ban_retry_at = time.time() + 999
    bot._reconnect_attempts = 3
    bot._reconnect_delay = 999

    with patch.object(bot, "process_command_queue", AsyncMock()):
        bot.on_welcome(bot.connection, MagicMock())
    await asyncio.sleep(0)

    assert bot._banned is False
    assert bot._ban_retry_at == 0.0
    assert bot._reconnect_attempts == 0
    assert bot._reconnect_delay == RECONNECT_DELAY


def test_on_yourebannedcreep_ignores_stale_connection(bot):
    """A 465 from a replaced connection object does not flag the bot as banned."""
    bot.connection = MagicMock()
    event = MagicMock()
    event.arguments = ["yellgurl", "G-lined"]

    bot.on_yourebannedcreep(MagicMock(), event)

    assert bot._banned is False


@pytest.mark.asyncio
async def test_reconnect_retries_when_connection_drops_during_connect(bot):
    """A connect() whose transport is already dead counts as a failed attempt."""
    bot.joined_channels["#chan"] = time.time()
    bot._reconnect_delay = 0
    calls = []

    async def connect_then_drop():
        calls.append(1)
        bot.connection = MagicMock()
        bot.connection.connected = len(calls) >= 2

    with patch.object(bot, "connect", side_effect=connect_then_drop):
        await bot._reconnect()

    assert len(calls) == 2


@pytest.mark.asyncio
async def test_reconnect_skips_connect_when_work_drains_during_ban_wait(bot):
    """Work that drains while waiting out a ban skips the connect attempt."""
    bot.joined_channels["#chan"] = time.time()
    bot._banned = True
    bot._ban_retry_at = time.time() + 0.05
    bot.config = {"reconnect_max_attempts": 3}
    real_sleep = asyncio.sleep
    sleeps = []

    async def clear_work_during_sleep(delay):
        sleeps.append(delay)
        bot.joined_channels.clear()
        await real_sleep(0)

    with (
        patch("dccbot.connection_lifecycle.asyncio.sleep", side_effect=clear_work_during_sleep),
        patch.object(bot, "connect", new=AsyncMock()) as connect_mock,
    ):
        await bot._reconnect()

    assert len(sleeps) == 1
    assert 0 < sleeps[0] <= 0.05
    connect_mock.assert_not_called()


@pytest.mark.asyncio
async def test_queue_command_warns_when_banned_cooldown_elapsed(bot, caplog):
    """An expired ban cooldown warns without a bogus 'next attempt in 0s'."""
    conn = MagicMock()
    conn.connected = False
    bot.connection = conn
    bot.loop = asyncio.get_running_loop()
    bot._banned = True
    bot._ban_retry_at = time.time() - 1

    with caplog.at_level(logging.WARNING), patch.object(bot, "_reconnect", new=AsyncMock()):
        await bot.queue_command({"command": "join", "channels": ["#chan"]})

    assert "banned" in caplog.text.lower()
    assert "next attempt" not in caplog.text
