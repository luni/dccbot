"""CTCP query and DCC dispatch handling for IRCBot."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

import irc.client_aio

from dccbot.aiodcc import NonStrictAioConnection as AioConnection

if TYPE_CHECKING:
    from dccbot.ircbot import IRCBot

logger = logging.getLogger(__name__)

# Version string reported by the simulated irssi client.
IRSSI_VERSION = "1.4.5"

# CTCP types the simulated irssi client claims to support.
CTCP_CLIENTINFO = "ACTION DCC CLIENTINFO FINGER PING SOURCE TIME USERINFO VERSION"

# Where a simulated irssi client points for CTCP SOURCE requests.
IRSSI_SOURCE = "https://github.com/irssi/irssi"


class CtcpHandlers:
    """Encapsulates CTCP replies and CTCP-carried DCC dispatch for one bot."""

    def __init__(self, bot: IRCBot) -> None:
        """Initialize the CTCP handler collaborator for one bot."""
        self.bot = bot

    def on_ctcp(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle CTCP messages.

        This method handles DCC messages as well as standard CTCP queries
        (VERSION, PING, TIME, CLIENTINFO, FINGER, USERINFO, SOURCE), which
        are answered like an irssi client would.

        The DCC message is sent by the server to the bot when the bot should
        accept a DCC file transfer. The message contains the file name, peer
        address, peer port, and file size.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.

        """
        self.bot.last_active = time.time()

        if not event.arguments:
            logger.warning("Invalid DCC event: %s", event)
            return

        if event.arguments[0] != "DCC":
            reply = self.bot._ctcp_reply(event)
            if reply is not None:
                nick = getattr(event.source, "nick", None) or ""
                if nick:
                    connection.ctcp_reply(nick, reply)
                return
            return self.bot.on_privmsg(connection, event)

        if len(event.arguments) < 2:
            logger.warning("Invalid DCC event: %s", event)
            return

        # update timeout
        self.bot._touch_channels_for_nick(event.source.nick)

        if event.arguments[1].startswith("ACCEPT "):
            return self.bot.on_dcc_accept(connection, event)

        if event.arguments[1].startswith("SEND ") or event.arguments[1].startswith("SSEND "):
            use_ssl = False
            if event.arguments[1].startswith("SSEND "):
                use_ssl = True
            return self.bot.on_dcc_send(connection, event, use_ssl)

        logger.warning("Unknown DCC event: %s", event)

    def on_ctcpreply(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle CTCP replies carrying DCC negotiation responses.

        DCC implementations disagree on whether ACCEPT is sent as a CTCP
        query or reply, so accept both wire forms. Non-DCC replies are
        intentionally ignored rather than answered as new CTCP queries.
        """
        if not event.arguments or event.arguments[0] != "DCC" or len(event.arguments) < 2:
            return
        if not event.arguments[1].startswith("ACCEPT "):
            logger.debug("Ignoring unsupported DCC CTCP reply: %s", event)
            return

        self.bot.last_active = time.time()
        self.bot._touch_channels_for_nick(event.source.nick)
        return self.bot.on_dcc_accept(connection, event)

    def _ctcp_reply(self, event: irc.client_aio.Event) -> str | None:
        """Build a CTCP reply for a non-DCC CTCP request.

        The replies mimic the defaults of an irssi client so the bot does
        not stand out during anti-bot checks. Returns None for CTCP types
        that are not handled.

        Args:
            event (irc.client_aio.Event): The CTCP event. ``arguments[0]``
                holds the CTCP command and ``arguments[1]`` the optional
                argument string.

        """
        command = event.arguments[0]
        arg = event.arguments[1] if len(event.arguments) > 1 else ""

        if command == "VERSION":
            return f"VERSION {self.bot.get_version()}"
        if command == "PING":
            return f"PING {arg}" if arg else "PING"
        if command == "TIME":
            return f"TIME {time.ctime()}"
        if command == "CLIENTINFO":
            return f"CLIENTINFO {CTCP_CLIENTINFO}"
        if command == "FINGER":
            return f"FINGER {self.bot.nick}"
        if command == "USERINFO":
            return f"USERINFO {self.bot.nick}"
        if command == "SOURCE":
            return f"SOURCE {IRSSI_SOURCE}"
        return None
