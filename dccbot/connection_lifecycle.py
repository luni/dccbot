"""IRC server connection and reconnect lifecycle implementation."""

from __future__ import annotations

import asyncio
import logging
import ssl
import time
from typing import TYPE_CHECKING

import irc.client_aio
from irc.connection import AioFactory

from dccbot.aiodcc import NonStrictAioConnection as AioConnection
from dccbot.ssl_util import create_unverified_tls_context, verify_peer_self_signed

if TYPE_CHECKING:
    from dccbot.ircbot import IRCBot

logger = logging.getLogger(__name__)

RECONNECT_DELAY = 5.0
RECONNECT_MAX_DELAY = 120.0

# X.509 verify codes for self-signed certificates.
X509_V_ERR_DEPTH_ZERO_SELF_SIGNED_CERT = 18
X509_V_ERR_SELF_SIGNED_CERT_IN_CHAIN = 19


def _is_self_signed_cert_error(exc: ssl.SSLCertVerificationError) -> bool:
    """Return True when the verification failure was caused by a self-signed certificate."""
    if getattr(exc, "verify_code", None) in (X509_V_ERR_DEPTH_ZERO_SELF_SIGNED_CERT, X509_V_ERR_SELF_SIGNED_CERT_IN_CHAIN):
        return True
    return "self-signed" in str(getattr(exc, "verify_message", "") or exc)


class ConnectionLifecycle:
    """Encapsulates IRC connection, authentication, and reconnect behavior."""

    def __init__(self, bot: IRCBot) -> None:
        """Initialize the connection lifecycle collaborator for one bot."""
        self.bot = bot

    async def connect(self) -> None:  # type: ignore
        """Establish a connection to the IRC server.

        If a TLS connection is configured (``use_tls=True``), the connection
        will be established on port 6697. Otherwise, the connection will be
        established on port 6667.

        The connection is established using the ``AioConnection`` class
        from ``irc.client_aio``. The connection is assigned to the
        ``connection`` attribute of the bot.

        If the connection fails, an error message will be logged.
        """
        self.bot._closing = False
        self.bot.registered_event.clear()
        self.bot.connection = AioConnection(self.bot.reactor)
        use_tls = bool(self.bot.server_config.get("use_tls", False))

        if use_tls:
            # Initialize AioConnection with the custom connect_factory
            if not self.bot.server_config.get("verify_ssl", True):
                ssl_context = create_unverified_tls_context()
            else:
                ssl_context = True
            connect_factory = AioFactory(ssl=ssl_context)
            port = self.bot.server_config.get("port", 6697)
        else:
            connect_factory = AioFactory()
            port = self.bot.server_config.get("port", 6667)

        try:
            try:
                await self.bot.connection.connect(self.bot.server, port, self.bot.nick, connect_factory=connect_factory)
            except ssl.SSLCertVerificationError as exc:
                if not use_tls or not self.bot.server_config.get("allow_self_signed", False) or not _is_self_signed_cert_error(exc):
                    raise
                logger.info(
                    "Certificate verification failed for %s (%s); retrying, allowing a self-signed certificate",
                    self.bot.server,
                    getattr(exc, "verify_message", exc),
                )
                await self.bot._connect_allow_self_signed(port)
            logger.info("Connecting to server: %s with nick: %s", self.bot.server, self.bot.nick)
        except Exception:
            logger.exception("Connection error to %s", self.bot.server)
            raise

    async def _connect_allow_self_signed(self, port: int) -> None:
        """Retry the TLS connection accepting only a valid self-signed server certificate.

        Used when ``allow_self_signed`` is enabled and normal certificate
        verification failed because the certificate is self-signed. The peer
        certificate is checked manually after the handshake; on failure the
        connection is dropped and the error propagates.

        """
        try:
            await self.bot.connection.connect(self.bot.server, port, self.bot.nick, connect_factory=AioFactory(ssl=create_unverified_tls_context()))
            ssl_object = None
            transport = getattr(self.bot.connection, "transport", None)
            if transport is not None:
                ssl_object = transport.get_extra_info("ssl_object")
            verify_peer_self_signed(ssl_object, self.bot.server)
            logger.warning("Accepted self-signed TLS certificate for %s (allow_self_signed)", self.bot.server)
        except Exception:
            transport = getattr(self.bot.connection, "transport", None)
            if transport is not None:
                transport.close()
            raise

    async def disconnect(self, reason: str | None = None) -> None:
        """Disconnect the bot from the IRC server.

        Cancels background consumers (command queue, per-nick send queues) and
        marks pending queued sends as cancelled so nothing outlives the bot.

        Args:
            reason (str): Optional quit message to send to the server.

        """
        self.bot._closing = True
        if self.bot._reconnect_task is not None:
            self.bot._reconnect_task.cancel()
            self.bot._reconnect_task = None
        if self.bot._command_task is not None:
            self.bot._command_task.cancel()
            self.bot._command_task = None
        for task in self.bot.send_queue_tasks.values():
            task.cancel()
        self.bot.send_queue_tasks.clear()
        for items in self.bot.send_queue_items.values():
            for item in items:
                item["cancelled"] = True
        self.bot.send_queue_items.clear()
        self.bot.connection.disconnect(reason or "")
        logger.info("Disconnected from server %s (%s)", self.bot.server, reason)

    def on_disconnect(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle loss of the IRC connection.

        The irc library fires this for both intentional disconnects and drops
        detected via ``connection_lost``. When work is still pending (joined
        channels, running transfers, queued commands/sends), a reconnect loop
        is scheduled; explicit disconnects never reconnect.

        """
        if connection is not self.bot.connection:
            return
        self.bot.authenticated = False
        self.bot.authenticated_event.clear()
        self.bot.registered_event.clear()
        if self.bot._command_task is not None:
            self.bot._command_task.cancel()
            self.bot._command_task = None
        if self.bot._closing or not self.bot._has_pending_work():
            return
        if self.bot._reconnect_task is None or self.bot._reconnect_task.done():
            logger.warning("Connection to %s lost with pending work - scheduling reconnect", self.bot.server)
            self.bot._reconnect_task = self.bot.loop.create_task(self.bot._reconnect())

    def _get_reconnect_max_attempts(self) -> int:
        """Max failed reconnect attempts per drop; per-server override, default 5.

        A value of 0 or less disables reconnecting.
        """
        value = self.bot.server_config.get("reconnect_max_attempts", self.bot.config.get("reconnect_max_attempts", 5))
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 5
        return max(0, int(value))

    async def _wait_for_ban_cooldown(self) -> bool:
        """Wait out any network-ban cooldown. Return False when reconnecting should stop."""
        wait = self.bot._ban_retry_at - time.time()
        if wait <= 0:
            return True
        logger.info("Waiting out the ban on %s: next attempt in %.0fs", self.bot.server, wait)
        await asyncio.sleep(wait)
        return not self.bot._closing and self.bot._has_pending_work()

    async def _connect_once(self) -> bool:
        """Make one reconnect attempt. Return True when the attempt left us disconnected."""
        try:
            await self.bot.connect()
        except asyncio.CancelledError:
            raise
        except Exception:
            return True

        # connection_lost can race ahead of this task resuming after a
        # successful connect(); on_disconnect then sees a live task and
        # schedules nothing. Treat it as a failed attempt here instead.
        return not getattr(self.bot.connection, "connected", False)

    async def _handle_reconnect_failure(self, max_attempts: int, delay: float) -> float | None:
        """Apply reconnect backoff after a failed attempt and return the next delay, if any."""
        if self.bot._reconnect_attempts >= max_attempts:
            return None
        logger.warning(
            "Reconnect to %s failed (attempt %d/%d); retrying in %.0fs",
            self.bot.server,
            self.bot._reconnect_attempts,
            max_attempts,
            delay,
        )
        await asyncio.sleep(delay)
        return min(delay * 2, RECONNECT_MAX_DELAY)

    def _log_reconnect_exit(self, max_attempts: int) -> None:
        """Log why the reconnect loop ended without a live connection."""
        if self.bot._closing:
            return
        if not self.bot._has_pending_work():
            logger.info("No pending work left for %s - not reconnecting", self.bot.server)
        elif max_attempts <= 0:
            logger.info("Reconnecting to %s is disabled (reconnect_max_attempts=%d)", self.bot.server, max_attempts)
        elif self.bot._reconnect_attempts >= max_attempts:
            logger.error("Giving up reconnecting to %s after %d failed attempt(s) - pending work remains", self.bot.server, self.bot._reconnect_attempts)

    async def _reconnect(self) -> None:
        """Reconnect to the server while pending work remains.

        Retries with exponential backoff (capped at RECONNECT_MAX_DELAY) until
        connected, explicitly disconnected, the attempt budget is exhausted, or
        nothing is left to reconnect for - idle channels expire via cleanup()
        even while offline.

        The budget and the backoff are cumulative across drops: a server that
        accepts the TCP connection but immediately drops us (e.g. a G-Line)
        must not reset them and turn this into an endless connect loop. They
        reset once the connection is fully registered (on_welcome). A ban adds
        an extra cooldown before the next attempt on top of the backoff.

        """
        max_attempts = self.bot._get_reconnect_max_attempts()
        delay = self.bot._reconnect_delay
        while not self.bot._closing and self.bot._has_pending_work() and self.bot._reconnect_attempts < max_attempts:
            self.bot._reconnect_attempts += 1
            if not await self._wait_for_ban_cooldown():
                break
            if await self._connect_once():
                next_delay = await self._handle_reconnect_failure(max_attempts, delay)
                if next_delay is not None:
                    delay = self.bot._reconnect_delay = next_delay
            else:
                logger.info("Reconnected to %s", self.bot.server)
                return
        self._log_reconnect_exit(max_attempts)

    def _kick_reconnect(self) -> None:
        """Schedule a reconnect when new work arrives while the connection is down.

        The reconnect loop exits once pending work drains; if a queued command
        or send arrives afterwards, nothing would bring the connection back
        (no further disconnect event fires). Kick it here instead.

        """
        if self.bot._banned:
            remaining = self.bot._ban_retry_at - time.time()
            if remaining > 0:
                logger.warning("Work queued for %s but we are banned from that network; next attempt in %.0fs", self.bot.server, remaining)
            else:
                logger.warning("Work queued for %s but we are banned from that network", self.bot.server)
        if (
            not self.bot._closing
            and self.bot.loop.is_running()
            and not getattr(self.bot.connection, "connected", False)
            and (self.bot._reconnect_task is None or self.bot._reconnect_task.done())
        ):
            logger.info("Work queued while disconnected from %s - reconnecting", self.bot.server)
            self.bot._reconnect_task = self.bot.loop.create_task(self.bot._reconnect())

    async def _handle_authentication(self) -> bool:
        """Wait for IRC registration and NickServ authentication if required.

        Returns:
            bool: False if registration or authentication was needed but never
                confirmed within the timeout. The connection may still be alive
                (e.g. NickServ is down on a network that doesn't enforce auth),
                so callers should check it before deciding whether to proceed.

        """
        if not self.bot.registered_event.is_set():
            logging.debug("Waiting for IRC registration")
            try:
                await asyncio.wait_for(self.bot.registered_event.wait(), timeout=10)
            except TimeoutError:
                logger.error("Timed out waiting for IRC registration")
                return False
        if self.bot.server_config.get("nickserv_password") and self.bot.authenticated is False:
            logging.debug("Waiting for NickServ authentication")
            try:
                await asyncio.wait_for(self.bot.authenticated_event.wait(), timeout=10)
            except TimeoutError:
                logger.error("Timed out waiting for NickServ authentication")
                return False
        return True

    def on_welcome(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Process operations after receiving the welcome message from the server.

        If the bot is configured to authenticate with NickServ, this method sends the
        IDENTIFY command to NickServ.

        Also joins channels, of the bot is configured to join channels.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.

        """
        logger.info("Connected to server: %s", self.bot.server)
        self.bot.registered_event.set()

        # Fully registered: the reconnect budget and backoff start fresh again.
        self.bot._banned = False
        self.bot._ban_retry_at = 0.0
        self.bot._reconnect_attempts = 0
        self.bot._reconnect_delay = RECONNECT_DELAY

        # Authenticate with NickServ
        if self.bot.server_config.get("nickserv_password"):
            self.bot.connection.privmsg("NickServ", f"IDENTIFY {self.bot.server_config['nickserv_password']}")
            logger.info("Sent NickServ IDENTIFY command")

        # (Re)start the message queue consumer - on_welcome fires after every
        # reconnect and the tracked task may still be mid-shutdown.
        if self.bot._command_task is not None:
            self.bot._command_task.cancel()
        self.bot._command_task = asyncio.create_task(self.bot.process_command_queue())

    def on_yourebannedcreep(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_YOUREBANNEDCREEP (465): the network will not let us in.

        Logs the ban reason once and puts the network on a cooldown, so a
        permanent rejection doesn't turn into an endless connect/drop loop.

        """
        if connection is not self.bot.connection:
            return
        self.bot._banned = True
        self.bot._ban_retry_at = time.time() + RECONNECT_MAX_DELAY
        reason = event.arguments[-1] if event.arguments else "no reason given"
        logger.error("Banned from %s: %s - backing off before the next attempt", self.bot.server, reason)

    def on_nicknameinuse(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_NICKNAMEINUSE (433) by retrying with a random nick.

        Common after a reconnect while the old session is still ghosted on
        the server; without a valid nick the welcome message never arrives
        and channels are never rejoined.

        """
        self.bot.nick = self.bot._generate_random_nick(self.bot.server_config.get("nick", "dccbot"))
        logger.warning("Nick already in use on %s - retrying as %s", self.bot.server, self.bot.nick)
        connection.nick(self.bot.nick)

    def on_nick(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Track nick changes so self-event comparisons keep working."""
        if (event.source.nick or "").lower() == self.bot.nick.lower():
            self.bot.nick = event.target

    def on_nosuchnick(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Show an error message when the bot receives a NOSUCHNICK message from the server.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.

        """

    def on_loggedin(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Process operations after receiving a LOGGEDIN message from the server.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.

        """
        logger.info(event.arguments)
        self.bot.authenticated_event.set()
        self.bot.authenticated = True
