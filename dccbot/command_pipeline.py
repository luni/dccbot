"""Command queue handlers for IRCBot."""

from __future__ import annotations

import contextlib
import logging
import re
from typing import TYPE_CHECKING, Any

import irc.client
import irc.client_aio

if TYPE_CHECKING:
    from dccbot.ircbot import IRCBot

logger = logging.getLogger(__name__)

# RFC 2812 nick pattern: letter/special first, then letters, digits, specials,
# hyphens; capped at 30 chars. Servers may impose a stricter limit and reject
# with ERR_ERRONEUSNICKNAME (432) or ERR_NICKNAMEINUSE (433).
NICK_RE = re.compile(r"^[A-Za-z\[\]\\`_^{|}][A-Za-z0-9\[\]\\`_^{|}-]{0,29}$")


def connection_can_write(connection: irc.client_aio.AioConnection) -> bool:
    """Return whether the IRC connection has an open, writable transport."""
    if not getattr(connection, "connected", False):
        return False
    transport = getattr(connection, "transport", None)
    if transport is None:
        return False
    is_closing = getattr(transport, "is_closing", None)
    if callable(is_closing):
        try:
            if is_closing() is True:
                return False
        except Exception:
            return False
    return getattr(transport, "_ssl_protocol", True) is not None


def _is_transient_send_error(exc: Exception) -> bool:
    """Return whether a privmsg failure came from a dead or closing transport."""
    if isinstance(exc, (OSError, irc.client.ServerNotConnectedError)):
        return True
    if not isinstance(exc, (AttributeError, RuntimeError)):
        return False
    message = str(exc).lower()
    return "_write_appdata" in message or "not connected" in message or ("transport" in message and "clos" in message)


def _force_disconnect_after_send_failure(connection: irc.client_aio.AioConnection) -> None:
    """Close a broken IRC connection so reconnect logic can replace it."""
    force_disconnect = getattr(connection, "force_disconnect", None)
    if callable(force_disconnect):
        try:
            force_disconnect("Send failure")
            return
        except Exception:
            logger.exception("Failed to close broken IRC connection")
    with contextlib.suppress(Exception):
        connection.connected = False
    transport = getattr(connection, "transport", None)
    if transport is not None:
        with contextlib.suppress(Exception):
            transport.close()


async def handle_send_command(bot: IRCBot, data: dict[str, Any]) -> bool:
    """Handle send command by joining channels and sending messages.

    Returns False only for a transient transport failure that should be retried.
    Other outcomes, including permanent local validation errors, are complete.
    """
    if not data.get("user") or not data.get("message"):
        return True

    user = data["user"].lower().strip()
    data["user"] = user

    transient_failure = False
    if not connection_can_write(bot.connection):
        logger.error("Failed to send message to %s: connection is not writable", data["user"])
        transient_failure = True
    else:
        if data.get("channels"):
            try:
                await bot._join_channels(data["channels"])
            except Exception as e:
                transient_failure = _is_transient_send_error(e)
                if not transient_failure:
                    raise
                logger.error("Failed to join channels for message to %s: %s", data["user"], e)
        if not transient_failure:
            try:
                bot.connection.privmsg(data["user"], data["message"])
                logger.info("Sent message to %s: %s", data["user"], data["message"])
            except Exception as e:
                logger.error("Failed to send message to %s: %s", data["user"], e)
                transient_failure = _is_transient_send_error(e)

    if data.get("channels"):
        bot._update_channel_mapping(data["user"], data["channels"])

    if transient_failure:
        _force_disconnect_after_send_failure(bot.connection)
        return False
    return True


async def handle_part_command(bot: IRCBot, data: dict[str, Any]) -> None:
    """Handle part command by parting specified channels.

    also_join channels attached to a parted primary are parted too, unless
    another joined primary or the server config still claims them.
    """
    if data.get("channels"):
        for channel in bot._expand_part_channels(data["channels"]).values():
            await bot.part_channel(channel, data.get("reason"))


async def handle_nick_command(bot: IRCBot, data: dict[str, Any]) -> None:
    """Handle nick command by sending a NICK request to the server."""
    nick = (data.get("nick") or "").strip()
    if not NICK_RE.match(nick):
        logger.warning("Ignoring invalid nickname change request: %r", nick)
        return
    try:
        bot.connection.nick(nick)
        logger.info("Requested nick change to %s on %s", nick, bot.server)
    except Exception as e:
        logger.error("Failed to change nick to %s on %s: %s", nick, bot.server, e)
