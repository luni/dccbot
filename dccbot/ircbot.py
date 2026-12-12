import asyncio
import contextlib
import ipaddress
import logging
import math
import os
import platform
import random
import re
import socket
import ssl
import string
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

import irc.client
import irc.client_aio
import magic
from irc.client_aio import AioSimpleIRCClient
from irc.connection import AioFactory

from dccbot.aiodcc import AioDCCConnection, AioReactor
from dccbot.aiodcc import NonStrictAioConnection as AioConnection
from dccbot.command_pipeline import handle_nick_command, handle_part_command, handle_send_command
from dccbot.dcc_parsing import DccAcceptPayload, DccSendPayload, is_valid_filename, parse_dcc_accept, parse_dcc_send
from dccbot.ssl_util import create_dcc_ssl_context, create_unverified_tls_context, verify_peer_self_signed
from dccbot.transfer_handler import TransferHandler
from dccbot.transfers import TERMINAL_TRANSFER_STATUSES, create_pending_transfer, create_transfer, ensure_transfer_defaults, get_incomplete_suffix

if TYPE_CHECKING:
    from dccbot.manager import IRCBotManager

logger = logging.getLogger(__name__)

MD5_COMPLETE_RE = re.compile(r"^\*\* Transfer Completed.+ md5sum: ([a-f0-9A-F]{32})", re.I)
PACK_ANNOUNCE_RE = re.compile(r"^\*\* Sending you pack \#(\d+) \(\"([^\"]+)\"\).+, MD5:([a-f0-9A-F]{32})", re.I)
SEND_DENIED_RE = re.compile(r"^XDCC SEND denied, (.+)", re.I)

SEND_QUEUE_POLL_INTERVAL = 0.5
SEND_QUEUE_EXPAND_MAX = 500

RECONNECT_DELAY = 5.0
RECONNECT_MAX_DELAY = 120.0

# Version string reported by the simulated irssi client.
IRSSI_VERSION = "1.4.5"

# CTCP types the simulated irssi client claims to support.
CTCP_CLIENTINFO = "ACTION DCC CLIENTINFO FINGER PING SOURCE TIME USERINFO VERSION"

# Where a simulated irssi client points for CTCP SOURCE requests.
IRSSI_SOURCE = "https://github.com/irssi/irssi"

# X.509 verify codes for self-signed certificates.
X509_V_ERR_DEPTH_ZERO_SELF_SIGNED_CERT = 18
X509_V_ERR_SELF_SIGNED_CERT_IN_CHAIN = 19


def _is_self_signed_cert_error(exc: ssl.SSLCertVerificationError) -> bool:
    """Return True when the verification failure was caused by a self-signed certificate."""
    if getattr(exc, "verify_code", None) in (X509_V_ERR_DEPTH_ZERO_SELF_SIGNED_CERT, X509_V_ERR_SELF_SIGNED_CERT_IN_CHAIN):
        return True
    return "self-signed" in str(getattr(exc, "verify_message", "") or exc)


XDCC_RANGE_RE = re.compile(r"^xdcc\s+(s)?(send|batch)\s+(\S+)(?:\s+(.*))?$", re.I)
XDCC_RANGE_SEGMENT_RE = re.compile(r"^#?(\d+)(?:-#?(\d+))?$")


@dataclass
class LocalFileState:
    """State of a local file for a pending DCC transfer."""

    too_large: bool = False
    is_complete: bool = False
    resume_path: str | None = None
    resume_offset: int = 0
    new_path: str = ""


def _quote_filename(filename: str) -> str:
    """Quote a filename for a DCC CTCP message."""
    return '"' + filename.replace('"', "") + '"'


def _format_dcc_message(verb: str, filename: str, *parts: object) -> str:
    """Build a DCC CTCP message with a quoted filename."""
    return " ".join(["DCC", verb, _quote_filename(filename), *(str(p) for p in parts)])


def _expand_xdcc_range(message: str) -> list[str]:
    """Expand a numeric `xdcc send`/`xdcc batch` pack spec into individual sends.

    `xdcc batch 1-3` becomes `xdcc send #1`, `xdcc send #2`, `xdcc send #3` —
    expanded items always use the single-pack SEND verb (or SSEND when the
    original was already SSL-rewritten), which every bot supports, while a
    lone `batch <n>` is ambiguous with a group name. Comma-separated mixes of
    numbers and ranges (`1,3-4`) work too, descending ranges keep their order,
    and a trailing password is appended to each expanded send.

    Single-pack `send`/`ssend` messages, specs that aren't purely numeric
    (group names, `*pattern` filters), and specs that would expand beyond
    SEND_QUEUE_EXPAND_MAX packs are returned unchanged so the bot receives
    the message exactly as written.

    """
    match = XDCC_RANGE_RE.match(message)
    if not match:
        return [message]

    ssl = "s" if match.group(1) else ""
    tail = match.group(4)

    packs: list[int] = []
    for segment in match.group(3).split(","):
        seg = XDCC_RANGE_SEGMENT_RE.match(segment)
        if not seg:
            return [message]
        first = int(seg.group(1))
        if seg.group(2) is None:
            packs.append(first)
        else:
            last = int(seg.group(2))
            # Bound the span before extending so a huge range like 1-999999999
            # is rejected without materializing it.
            if len(packs) + abs(last - first) + 1 > SEND_QUEUE_EXPAND_MAX:
                logger.debug("Not expanding oversized xdcc pack spec: %s", message)
                return [message]
            step = 1 if last >= first else -1
            packs.extend(range(first, last + step, step))
        if len(packs) > SEND_QUEUE_EXPAND_MAX:
            logger.debug("Not expanding oversized xdcc pack spec: %s", message)
            return [message]

    if len(packs) == 1 and match.group(2).lower() == "send":
        return [message]

    suffix = f" {tail.strip()}" if tail else ""
    return [f"xdcc {ssl}send #{n}{suffix}" for n in packs]


class IRCBot(AioSimpleIRCClient):
    """Main class for the IRC bot.

    Attributes:
        server: The server to connect to.
        server_config: The configuration for the server. Should contain keys:
            - nick: The IRC nickname to use.
            - nickserv_password: The password for nickserv.
            - use_tls: Whether to use TLS for the connection.
            - allow_self_signed: Whether to accept a valid self-signed server
              certificate when normal verification fails.
            - random_nick: Whether to generate a random nickname.
            - channels: A list of channels to join.
            - port: The port to connect to. Defaults to 6667.
        download_path: The path to download files to.
        allowed_mimetypes: A list of allowed mimetypes for DCC transfers.
        max_file_size: The maximum size of a DCC transfer.
        bot_channel_map: Map of bot channels to map to channels on the server.
        resume_queue: Queue of resumable transfers.
        command_queue: Queue of commands to send to the server.
        send_queues: Per-nick queues throttling `xdcc send` requests to the same bot.
        send_queue_tasks: Per-nick consumer tasks draining `send_queues`.
        send_queue_items: Per-nick snapshot of items still pending in `send_queues`, for
            `/queue` and `/cancelqueue` (an `asyncio.Queue` can't be listed or have items
            removed from its middle, so this mirrors it for introspection/cancellation).
        loop: The asyncio event loop.
        last_active: The last time the bot was active.
        joined_channels: The channels the bot is joined to.
        current_transfers: The current DCC transfers.
        banned_channels: The channels the bot is banned from.
        connection: The connection to the server.
        bot_manager: The parent IRCBotManager object.
        authenticated_event: Event to signal when the bot is authenticated.
        authenticated: Whether the bot is authenticated.

    """

    reactor_class = AioReactor
    NICKSERV_SUCCESS_PATTERNS: tuple[str, ...] = (
        "password accepted",
        "you are now recognized",
        "you are now identified",
        "you are now logged in",
        "already identified",
        "already logged in",
    )

    download_path: str
    allowed_mimetypes: list[str] | None
    max_file_size: int
    bot_channel_map: dict[str, set[str]]
    resume_queue: dict[str, list[tuple[str, int, str, str, int, int, bool, bool, float]]]
    command_queue: asyncio.Queue
    send_queues: dict[str, asyncio.Queue]
    send_queue_tasks: dict[str, asyncio.Task]
    send_queue_items: dict[str, list[dict[str, Any]]]
    loop: asyncio.AbstractEventLoop
    last_active: float
    joined_channels: dict[str, float]
    current_transfers: dict[AioDCCConnection, dict[str, Any]]
    banned_channels: set[str]
    connection: AioConnection
    bot_manager: "IRCBotManager"
    authenticated_event: asyncio.Event
    authenticated: bool
    config: dict

    def __init__(
        self, server: str, server_config: dict, download_path: str, allowed_mimetypes: list[str] | None, max_file_size: int, bot_manager: "IRCBotManager"
    ) -> None:
        """Initialize an IRCBot object.

        Args:
            server: The server to connect to.
            server_config: The configuration for the server. Should contain keys:
                - nick: The IRC nickname to use.
                - nickserv_password: The password for nickserv.
                - use_tls: Whether to use TLS for the connection.
                - allow_self_signed: Whether to accept a valid self-signed
                  server certificate when normal verification fails.
                - random_nick: Whether to generate a random nickname.
                - channels: A list of channels to join.
                - port: The port to connect to. Defaults to 6667.
            download_path: The path to download files to.
            allowed_mimetypes: A list of allowed mimetypes for DCC transfers.
            max_file_size: The maximum size of a DCC transfer.
            bot_manager: The parent IRCBotManager object.

        """
        super().__init__()
        self.server = server.lower()
        self.server_config = server_config
        if server_config.get("random_nick", False):
            self.nick = self._generate_random_nick(server_config.get("nick", "dccbot"))
        else:
            self.nick = server_config.get("nick", "dccbot")

        self.download_path = download_path
        self.allowed_mimetypes = allowed_mimetypes
        self.max_file_size = max_file_size
        self.joined_channels = {}  # (channel) -> last active time
        self.current_transfers = {}  # track active DCC connections
        self.banned_channels = set()
        self.resume_queue = {}
        self.passive_resume_queue: dict[tuple[str, int], dict] = {}
        self.pending_join_failures: dict[str, str] = {}
        self.command_queue = asyncio.Queue()
        self.send_queues = {}
        self.send_queue_tasks = {}
        self.send_queue_items = {}
        self.mime_checker = magic.Magic(mime=True)
        self.loop = asyncio.get_event_loop()  # Ensure the loop is set
        self.last_active = time.time()
        self.bot_channel_map = {}
        self.bot_manager = bot_manager
        self.authenticated_event = asyncio.Event()
        self.authenticated = False
        self._closing = False
        self._banned = False
        self._ban_retry_at = 0.0
        self._command_task: asyncio.Task | None = None
        self._reconnect_task: asyncio.Task | None = None
        self._reconnect_attempts = 0
        self._reconnect_delay = RECONNECT_DELAY
        self.config = bot_manager.config
        self.transfer_handler = TransferHandler(self)

    @staticmethod
    def get_version() -> str:
        """Return the bot version.

        Used when answering a CTCP VERSION request. The bot reports itself
        as an irssi client to blend in with regular IRC users.

        """
        return f"irssi v{IRSSI_VERSION} - running on {platform.system()} {platform.machine()}"

    @staticmethod
    def _generate_random_nick(base_nick: str) -> str:
        """Generate a random IRC nick by appending a 3-digit random number to the given base nick.

        Args:
            base_nick (str): The base nick to use for generating the full nick.

        Returns:
            str: The full nick with a random 3-digit suffix.

        """
        random_suffix = "".join(random.choices(string.digits, k=3))  # nosec
        return f"{base_nick}{random_suffix}"

    def _get_passive_dcc_config(self) -> tuple[bool, str | None, tuple[int, int] | None]:
        """Get passive DCC configuration.

        Returns a tuple of (enabled, listen_ip, port_range).
        Per-server config overrides global config.

        """
        enabled = self.server_config.get("passive_dcc", self.config.get("passive_dcc", False))
        listen_ip = self.server_config.get("passive_dcc_listen_ip", self.config.get("passive_dcc_listen_ip"))
        if listen_ip and listen_ip in ("0.0.0.0", "::"):  # nosec B104
            listen_ip = None

        port_range = self.server_config.get("passive_dcc_port_range", self.config.get("passive_dcc_port_range"))
        if isinstance(port_range, (list, tuple)) and len(port_range) == 2:
            try:
                low = int(port_range[0])
                high = int(port_range[1])
                if 1 <= low <= high <= 65535:
                    port_range = (low, high)
                else:
                    logger.warning("Invalid passive_dcc_port_range %s, must satisfy 1 <= low <= high <= 65535", port_range)
                    port_range = None
            except (TypeError, ValueError):
                logger.warning("Invalid passive_dcc_port_range %s", port_range)
                port_range = None
        else:
            if port_range is not None:
                logger.warning("Invalid passive_dcc_port_range %s, expected a [low, high] list", port_range)
            port_range = None
        return bool(enabled), listen_ip, port_range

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
        self._closing = False
        self.connection = AioConnection(self.reactor)
        use_tls = bool(self.server_config.get("use_tls", False))

        if use_tls:
            # Initialize AioConnection with the custom connect_factory
            if not self.server_config.get("verify_ssl", True):
                ssl_context = create_unverified_tls_context()
            else:
                ssl_context = True
            connect_factory = AioFactory(ssl=ssl_context)
            port = self.server_config.get("port", 6697)
        else:
            connect_factory = AioFactory()
            port = self.server_config.get("port", 6667)

        try:
            try:
                await self.connection.connect(self.server, port, self.nick, connect_factory=connect_factory)
            except ssl.SSLCertVerificationError as exc:
                if not use_tls or not self.server_config.get("allow_self_signed", False) or not _is_self_signed_cert_error(exc):
                    raise
                logger.info(
                    "Certificate verification failed for %s (%s); retrying, allowing a self-signed certificate",
                    self.server,
                    getattr(exc, "verify_message", exc),
                )
                await self._connect_allow_self_signed(port)
            logger.info("Connecting to server: %s with nick: %s", self.server, self.nick)
        except Exception:
            logger.exception("Connection error to %s", self.server)
            raise

    async def _connect_allow_self_signed(self, port: int) -> None:
        """Retry the TLS connection accepting only a valid self-signed server certificate.

        Used when ``allow_self_signed`` is enabled and normal certificate
        verification failed because the certificate is self-signed. The peer
        certificate is checked manually after the handshake; on failure the
        connection is dropped and the error propagates.

        """
        try:
            await self.connection.connect(self.server, port, self.nick, connect_factory=AioFactory(ssl=create_unverified_tls_context()))
            ssl_object = None
            transport = getattr(self.connection, "transport", None)
            if transport is not None:
                ssl_object = transport.get_extra_info("ssl_object")
            verify_peer_self_signed(ssl_object, self.server)
            logger.warning("Accepted self-signed TLS certificate for %s (allow_self_signed)", self.server)
        except Exception:
            transport = getattr(self.connection, "transport", None)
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
        self._closing = True
        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
            self._reconnect_task = None
        if self._command_task is not None:
            self._command_task.cancel()
            self._command_task = None
        for task in self.send_queue_tasks.values():
            task.cancel()
        self.send_queue_tasks.clear()
        for items in self.send_queue_items.values():
            for item in items:
                item["cancelled"] = True
        self.send_queue_items.clear()
        self.connection.disconnect(reason or "")
        logger.info("Disconnected from server %s (%s)", self.server, reason)

    def on_disconnect(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle loss of the IRC connection.

        The irc library fires this for both intentional disconnects and drops
        detected via ``connection_lost``. When work is still pending (joined
        channels, running transfers, queued commands/sends), a reconnect loop
        is scheduled; explicit disconnects never reconnect.

        """
        if connection is not self.connection:
            return
        self.authenticated = False
        self.authenticated_event.clear()
        if self._command_task is not None:
            self._command_task.cancel()
            self._command_task = None
        if self._closing or not self._has_pending_work():
            return
        if self._reconnect_task is None or self._reconnect_task.done():
            logger.warning("Connection to %s lost with pending work - scheduling reconnect", self.server)
            self._reconnect_task = self.loop.create_task(self._reconnect())

    def _has_pending_work(self) -> bool:
        """Return True while the bot still has work needing a live connection."""
        return bool(
            self.joined_channels
            or self.current_transfers
            or not self.command_queue.empty()
            or self.send_queue_items
            or any(self.resume_queue.values())
            or self.passive_resume_queue
        )

    def _get_reconnect_max_attempts(self) -> int:
        """Max failed reconnect attempts per drop; per-server override, default 5.

        A value of 0 or less disables reconnecting.
        """
        value = self.server_config.get("reconnect_max_attempts", self.config.get("reconnect_max_attempts", 5))
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 5
        return max(0, int(value))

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
        max_attempts = self._get_reconnect_max_attempts()
        delay = self._reconnect_delay
        while not self._closing and self._has_pending_work() and self._reconnect_attempts < max_attempts:
            self._reconnect_attempts += 1
            wait = self._ban_retry_at - time.time()
            if wait > 0:
                logger.info("Waiting out the ban on %s: next attempt in %.0fs", self.server, wait)
                await asyncio.sleep(wait)
                if self._closing or not self._has_pending_work():
                    break
            try:
                await self.connect()
            except asyncio.CancelledError:
                raise
            except Exception:
                dropped = True
            else:
                # connection_lost can race ahead of this task resuming after a
                # successful connect(); on_disconnect then sees a live task and
                # schedules nothing. Treat it as a failed attempt here instead.
                dropped = not getattr(self.connection, "connected", False)
            if dropped:
                if self._reconnect_attempts < max_attempts:
                    logger.warning(
                        "Reconnect to %s failed (attempt %d/%d); retrying in %.0fs",
                        self.server,
                        self._reconnect_attempts,
                        max_attempts,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    delay = self._reconnect_delay = min(delay * 2, RECONNECT_MAX_DELAY)
            else:
                logger.info("Reconnected to %s", self.server)
                return
        if self._closing:
            return
        if not self._has_pending_work():
            logger.info("No pending work left for %s - not reconnecting", self.server)
        elif max_attempts <= 0:
            logger.info("Reconnecting to %s is disabled (reconnect_max_attempts=%d)", self.server, max_attempts)
        elif self._reconnect_attempts >= max_attempts:
            logger.error("Giving up reconnecting to %s after %d failed attempt(s) - pending work remains", self.server, self._reconnect_attempts)

    def _kick_reconnect(self) -> None:
        """Schedule a reconnect when new work arrives while the connection is down.

        The reconnect loop exits once pending work drains; if a queued command
        or send arrives afterwards, nothing would bring the connection back
        (no further disconnect event fires). Kick it here instead.

        """
        if self._banned:
            remaining = self._ban_retry_at - time.time()
            if remaining > 0:
                logger.warning("Work queued for %s but we are banned from that network; next attempt in %.0fs", self.server, remaining)
            else:
                logger.warning("Work queued for %s but we are banned from that network", self.server)
        if (
            not self._closing
            and self.loop.is_running()
            and not getattr(self.connection, "connected", False)
            and (self._reconnect_task is None or self._reconnect_task.done())
        ):
            logger.info("Work queued while disconnected from %s - reconnecting", self.server)
            self._reconnect_task = self.loop.create_task(self._reconnect())

    async def join_channel(self, channel: str) -> None:
        """Join the specified channel.

        Args:
            channel (str): The channel to join.

        If the channel is empty or the bot is already in the channel,
        this function does nothing and returns.

        """
        if not channel:
            return

        normalized_channel = channel.lower()
        if normalized_channel in self.joined_channels:
            return

        if not getattr(self.connection, "connected", False):
            logger.warning("Not joining %s: not connected to %s", channel, self.server)
            return

        self.pending_join_failures.pop(normalized_channel, None)
        self.connection.join(channel)
        logger.info("Try to join channel: %s", channel)

    async def part_channel(self, channel: str, reason: str | None = None) -> None:
        """Part the specified channel.

        Args:
            channel (str): The channel to part.
            reason (str): Optional part message to send to the server.

        """
        normalized_channel = channel.lower()
        if normalized_channel not in self.joined_channels:
            # If the channel is empty or the bot is not in the channel, do nothing
            return

        if not getattr(self.connection, "connected", False):
            # The server already dropped us; just forget the channel so pending
            # work drains instead of failing to send PART.
            logger.warning("Not parting %s: not connected to %s", channel, self.server)
            self._forget_channel(normalized_channel)
            return

        self.connection.part(channel, reason or "")
        logger.info("Parted channel: %s (%s)", channel, reason)
        self.last_active = time.time()
        self._forget_channel(normalized_channel)

    async def queue_command(self, data: dict) -> None:
        """Queue a command to be processed by the bot.

        Args:
            data (dict): The command to be processed. The command should be a dictionary with the following keys:
                - command (str): The command to be processed. The command can be any of the following:
                    - part: Part the channel.
                    - join: Join the channel.
                    - quit: Quit the server.
                    - nick: Change the bot's nickname.
                - channels (list of str): The channels to be processed. The channels are only required if the command is part or join.
                - reason (str): The reason for the command. The reason is only required if the command is part or quit.
                - nick (str): The new nickname. Only required if the command is nick.

        `send` commands don't go through this queue — use `queue_send()` instead, which
        throttles them per target-bot nick rather than serializing them with join/part.

        """
        await self.command_queue.put(data)
        logger.debug("Queued command: %s", data)
        self._kick_reconnect()

    def _get_send_queue_setting(self, key: str, default: float) -> float:
        """Get a send-queue timing setting, with per-server override support."""
        value = self.server_config.get(key, self.config.get(key, default))
        try:
            value = float(value)
        except (TypeError, ValueError):
            return default
        return value if math.isfinite(value) and value >= 0 else default

    async def queue_send(self, data: dict[str, Any]) -> None:
        """Queue `xdcc send`-style command(s), throttled per target bot nick.

        Numeric `xdcc send`/`xdcc batch` pack ranges (e.g. `xdcc batch 1-5`)
        are expanded into one queued `xdcc send` per pack, so bots without
        batch support still receive the whole range and each pack can be
        tracked and cancelled individually.

        Spawns a dedicated consumer task for the nick on first use; later
        calls for the same nick just enqueue onto the existing queue so
        requests to that bot are sent one at a time.

        Args:
            data (dict): The send command, same shape as `handle_send_command` expects
                (`user`, `message`, optional `channels`).

        """
        if not data.get("user") or not data.get("message"):
            return

        nick = data["user"].lower().strip()
        messages = _expand_xdcc_range(data["message"])
        queue = self.send_queues.setdefault(nick, asyncio.Queue())
        items = self.send_queue_items.setdefault(nick, [])
        for message in messages:
            item = dict(data)
            item["message"] = message
            item["queued_at"] = time.time()
            items.append(item)
            await queue.put(item)
            logger.debug("[%s] Queued send: %s", nick, message)

        if nick not in self.send_queue_tasks:
            self.send_queue_tasks[nick] = asyncio.create_task(self._process_send_queue(nick))
        self._kick_reconnect()

    def queue_snapshot(self) -> dict[str, list[dict[str, Any]]]:
        """Return the queued sends still pending (not yet sent), keyed by nick."""
        return {
            nick: [{"message": item.get("message"), "channels": item.get("channels"), "queued_at": item.get("queued_at")} for item in items]
            for nick, items in self.send_queue_items.items()
        }

    def cancel_queued_send(self, nick: str, selector: str | None = None) -> list[dict[str, Any]]:
        """Cancel queued `xdcc send` item(s) for `nick` that haven't been sent yet.

        With no selector, cancels every pending item for `nick`. With a selector,
        narrows to a single item: a plain integer selects it by 1-based position
        in the queue, anything else does a case-insensitive substring match
        against the item's message text.

        Cancelled items are marked so `_process_queued_send` skips them even if
        they're already past `queue.get()` by the time this runs (an
        `asyncio.Queue` has no API to remove an item once it's been put in).

        Returns the cancelled item(s), if any.

        """
        items = self.send_queue_items.get(nick)
        if not items:
            return []

        if selector is None:
            cancelled = list(items)
            items.clear()
        else:
            index = None
            if selector.isdigit():
                # A numeric selector is positional only - no substring
                # fallback, or "0"/"99" would match unrelated messages.
                if 1 <= int(selector) <= len(items):
                    index = int(selector) - 1
            else:
                for i, item in enumerate(items):
                    if selector.lower() in str(item.get("message", "")).lower():
                        index = i
                        break
            if index is None:
                return []
            cancelled = [items.pop(index)]

        if not items:
            del self.send_queue_items[nick]

        for item in cancelled:
            item["cancelled"] = True
            logger.info("[%s] Cancelled queued send: %s", nick, item.get("message"))

        return cancelled

    def _untrack_queued_send(self, nick: str, data: dict[str, Any]) -> None:
        """Remove `data` from the pending-item snapshot for `nick`, if still present.

        No-op if it was already removed by `cancel_queued_send` before this item
        reached the front of the queue.

        """
        items = self.send_queue_items.get(nick)
        if not items:
            return
        for i, item in enumerate(items):
            if item is data:
                del items[i]
                break
        if not items:
            del self.send_queue_items[nick]

    async def _process_send_queue(self, nick: str) -> None:
        """Consume queued send commands for `nick`, one at a time, forever.

        Runs for the lifetime of the bot once spawned, same lifecycle as
        `process_command_queue`.

        """
        queue = self.send_queues[nick]
        while True:
            data = await queue.get()
            self._untrack_queued_send(nick, data)
            try:
                await self._process_queued_send(nick, data)
            except Exception:
                logger.exception("[%s] Unhandled error processing queued send", nick)
            finally:
                queue.task_done()

    async def _process_queued_send(self, nick: str, data: dict[str, Any]) -> None:
        """Send one queued command, then wait before the next one may go out.

        After sending, waits at least `send_queue_delay` seconds, then for the
        resulting transfer (if any) to settle, plus `send_queue_cooldown`
        before returning, so the next queued item isn't sent too soon.

        """
        if data.get("cancelled"):
            logger.info("[%s] Skipping cancelled queued send: %s", nick, data.get("message"))
            return

        # `send_queue_max_concurrent` bounds how many queue-triggered transfers
        # may be in flight at once across all bots; 0/unset means no cap.
        semaphore = getattr(self.bot_manager, "send_queue_semaphore", None)
        if isinstance(semaphore, asyncio.Semaphore):
            async with semaphore:
                await self._send_queued_command(nick, data)
        else:
            await self._send_queued_command(nick, data)

    async def _send_queued_command(self, nick: str, data: dict[str, Any]) -> None:
        """Send the queued command, then wait for the resulting transfer to settle."""
        sent_at = time.time()
        # Sends bypass `process_command_queue`, which is what bumps `last_active`
        # for join/part, so bump it here to keep the server from idling out.
        self.last_active = sent_at
        # Hold queued sends while the connection is down; the reconnect loop
        # brings it back as long as work is pending. Sending on a dead
        # transport raises, so only proceed once both are healthy.
        while True:
            while not getattr(self.connection, "connected", False):
                if self._closing:
                    return
                await asyncio.sleep(1)
            # After a reconnect, wait for NickServ auth again (no-op without a
            # configured password or when already authenticated). A timeout on
            # a live connection is best-effort - some networks never enforce
            # auth - while a dead transport sends us back to waiting.
            if await self._handle_authentication():
                break
            if getattr(self.connection, "connected", False):
                logger.warning("NickServ authentication not confirmed on %s - proceeding anyway", self.server)
                break
        await handle_send_command(self, data)
        await self._wait_for_queued_transfer(nick, sent_at)

    def _find_transfer_since(self, nick: str, since: float, *, active_only: bool = False) -> dict[str, Any] | None:
        """Return the first transfer record for `nick` on this server started at/after `since`.

        With `active_only`, transfers already in a terminal status are skipped.

        """
        for records in self.bot_manager.transfers.values():
            if not isinstance(records, list):
                continue
            for item in records:
                if not isinstance(item, dict):
                    continue
                if active_only and item.get("status") in TERMINAL_TRANSFER_STATUSES:
                    continue
                start_time = item.get("start_time")
                if item.get("nick") == nick and item.get("server") == self.server and isinstance(start_time, (int, float)) and start_time >= since:
                    return item
        return None

    async def _wait_for_queued_transfer(self, nick: str, sent_at: float) -> None:
        """Wait for the bot's response to settle before the next queued send goes out.

        `send_queue_delay` is a minimum gap since `sent_at`: it is always waited in
        full, even if the resulting transfer finishes sooner. After that, waits until
        `nick` has had no active transfer (started since `sent_at`) for
        `send_queue_cooldown` seconds in a row. A transfer starting during that quiet
        period restarts it, so every file of an `xdcc batch` is covered, including the
        short gap before the bot offers the next file.

        `send_queue_max_wait` bounds how long an active transfer may go without any
        progress, so a transfer record that never resolves — e.g. a pack announcement
        with no follow-up DCC SEND — cannot stall this nick's queue forever, while a
        long batch that keeps progressing is waited for in full.

        """
        delay = self._get_send_queue_setting("send_queue_delay", 15)
        max_wait = self._get_send_queue_setting("send_queue_max_wait", 300)
        cooldown = self._get_send_queue_setting("send_queue_cooldown", 5)

        remaining_delay = sent_at + delay - time.time()
        if remaining_delay > 0:
            await asyncio.sleep(remaining_delay)

        last_progress = time.time()
        progress_marker: tuple[Any, Any] | None = None
        quiet_since: float | None = None
        while True:
            now = time.time()
            transfer = self._find_transfer_since(nick, sent_at, active_only=True)
            if transfer is None:
                if quiet_since is None:
                    quiet_since = now
                if now - quiet_since >= cooldown:
                    return
            else:
                quiet_since = None
                marker = (transfer.get("id"), transfer.get("bytes_received"))
                if marker != progress_marker:
                    progress_marker = marker
                    last_progress = now
                elif now - last_progress >= max_wait:
                    logger.warning(
                        "[%s] Queued transfer for %s made no progress within send_queue_max_wait=%ds; proceeding anyway",
                        nick,
                        transfer.get("filename"),
                        max_wait,
                    )
                    break
            await asyncio.sleep(SEND_QUEUE_POLL_INTERVAL)

        if cooldown > 0:
            await asyncio.sleep(cooldown)

    async def _handle_authentication(self) -> bool:
        """Handle NickServ authentication if required.

        Returns:
            bool: False if authentication was needed but never confirmed within
                the timeout. The connection may still be alive (e.g. NickServ is
                down on a network that doesn't enforce auth), so callers should
                check it before deciding whether to proceed.

        """
        if self.server_config.get("nickserv_password") and self.authenticated is False:
            logging.debug("Waiting for NickServ authentication")
            try:
                await asyncio.wait_for(self.authenticated_event.wait(), timeout=10)
            except TimeoutError:
                logger.error("Timed out waiting for NickServ authentication")
                return False
        return True

    def _expand_channels(self, channels: list[str]) -> dict[str, str]:
        """Expand a channel list with any configured also_join channels."""
        expanded: dict[str, str] = {}
        also_join = self.server_config.get("also_join", {})
        for channel in channels:
            expanded[channel.lower()] = channel
            # also_join keys are lowercased by config normalization
            for also_join_channel in also_join.get(channel.lower(), []):
                expanded[also_join_channel.lower()] = also_join_channel
        return expanded

    def _expand_part_channels(self, channels: list[str]) -> dict[str, str]:
        """Expand a part list with also_join channels that are no longer needed.

        An also_join channel is only parted along with its primary when no
        other still-joined primary claims it and it is not a configured
        primary channel itself.
        """
        expanded = {channel.lower(): channel for channel in channels}
        also_join = self.server_config.get("also_join", {})
        primaries = {channel.lower() for channel in self.server_config.get("channels", [])}

        extras: dict[str, str] = {}
        for channel in channels:
            for extra in also_join.get(channel.lower(), []):
                extras[extra.lower()] = extra

        for normalized, original in extras.items():
            if normalized in primaries:
                continue
            shared = any(
                normalized in {e.lower() for e in extra_channels}
                for primary, extra_channels in also_join.items()
                if primary in self.joined_channels and primary not in expanded
            )
            if not shared:
                expanded[normalized] = original
        return expanded

    def _channels_with_active_transfers(self) -> set[str]:
        """Return mapped channels whose nicks have a non-terminal transfer.

        Used by cleanup() so a channel is not parted while a download is
        queued, connecting, or in progress - even during quiet periods
        with no traffic to refresh the idle timestamp.
        """
        if not self.bot_channel_map:
            return set()

        active_nicks = set()
        for transfers in self.bot_manager.transfers.values():
            if not isinstance(transfers, list):
                continue
            for transfer in transfers:
                if not isinstance(transfer, dict):
                    continue
                if transfer.get("server") == self.server and transfer.get("status") not in TERMINAL_TRANSFER_STATUSES:
                    active_nicks.add((transfer.get("nick") or "").lower())

        if not active_nicks:
            return set()
        return {channel for nick, channels in self.bot_channel_map.items() if nick in active_nicks for channel in channels}

    def _forget_channel(self, normalized: str) -> None:
        """Drop a channel from joined_channels and all nick channel mappings.

        Keeping stale mappings would let nick activity keep parted or kicked
        also_join channels artificially warm and never idle out.
        """
        self.joined_channels.pop(normalized, None)
        for nick in [n for n, chans in self.bot_channel_map.items() if normalized in chans]:
            self.bot_channel_map[nick].discard(normalized)
            if not self.bot_channel_map[nick]:
                del self.bot_channel_map[nick]

    async def _join_channels(self, channels: list[str]) -> None:
        """Join specified channels and wait for confirmation.

        Args:
            channels (list of str): The channels to join.

        """
        waiting_channels = self._expand_channels(channels)
        for channel in waiting_channels.values():
            await self.join_channel(channel)

        retry = 0
        for retry in range(10):
            if not getattr(self.connection, "connected", False):
                # join_channel() already warned; no confirmation can arrive
                # while offline, so don't wait out the retry loop.
                return
            for normalized in list(waiting_channels):
                if normalized in self.joined_channels:
                    waiting_channels.pop(normalized, None)
                elif normalized in self.pending_join_failures:
                    waiting_channels.pop(normalized, None)
                    self.pending_join_failures.pop(normalized, None)

            if not waiting_channels:
                break
            await asyncio.sleep(1)

        if waiting_channels:
            details: list[str] = []
            for normalized, original in waiting_channels.items():
                reason = self.pending_join_failures.pop(normalized, None)
                if reason:
                    details.append(f"{original} ({reason})")
                else:
                    details.append(original)

            logger.warning("Failed to join channels %s after %s seconds", ", ".join(details), retry + 1)

    def _resolve_channel_from_event(
        self,
        event: irc.client_aio.Event,
        fallback: str | None = None,
    ) -> str | None:
        candidates: list[str | None] = []
        if fallback:
            candidates.append(fallback)
        if getattr(event, "arguments", None):
            candidates.extend(event.arguments)
        candidates.append(getattr(event, "target", None))

        for candidate in candidates:
            if candidate and " " not in candidate and candidate.lower() != self.nick.lower():
                return candidate
        return None

    def _store_join_failure(self, event: irc.client_aio.Event, reason: str, fallback_channel: str | None = None) -> None:
        channel = self._resolve_channel_from_event(event, fallback_channel)
        normalized = channel.lower() if channel else None
        if normalized:
            self.pending_join_failures[normalized] = reason
            self.joined_channels.pop(normalized, None)

        logger.warning("Unable to join channel %s: %s", channel or "(unknown)", reason)

    def _touch_channels_for_nick(self, nick: str) -> None:
        """Bump activity timestamps for channels associated with a nick.

        Only updates channels the bot has actually joined so that parted
        channels are not re-created.
        """
        self.transfer_handler._touch_nick(nick)

    def _update_channel_mapping(self, user: str, channels: list[str]) -> None:
        """Update bot's channel mapping for a user and bump activity for the channels.

        The mapping includes also_join channels so that transfer activity
        keeps them from being parted by the idle cleanup while a download
        is running.
        """
        self.bot_channel_map.setdefault(user, set()).update(self._expand_channels(channels))
        self._touch_channels_for_nick(user)

    async def _handle_join_command(self, data: dict[str, Any]) -> None:
        """Join the channels specified in the command."""
        if data.get("channels"):
            await self._join_channels(data["channels"])

    async def _handle_part_command(self, data: dict[str, Any]) -> None:
        """Delegate part command to command pipeline."""
        await handle_part_command(self, data)

    async def _handle_nick_command(self, data: dict[str, Any]) -> None:
        """Delegate nick command to command pipeline."""
        await handle_nick_command(self, data)

    async def process_command_queue(self) -> None:
        """Process commands from the command queue.

        This function runs an infinite loop that checks the command queue for new commands.
        It will process commands according to their type (join or part). `send` commands
        bypass this queue entirely — see `queue_send()`.

        """
        authenticated = await self._handle_authentication()
        if not getattr(self.connection, "connected", False):
            # Connection already dropped; on_welcome restarts this consumer once
            # it is back, so don't issue JOINs on a dead transport.
            return
        if not authenticated:
            # A dead consumer on a live connection strands all queued work, so
            # proceed - NickServ auth is best-effort on unenforced networks.
            logger.warning("NickServ authentication not confirmed on %s - proceeding anyway", self.server)

        # Rejoin channels still tracked from a previous connection - after a
        # reconnect joined_channels is already populated, so join_channel()
        # would skip them; issue raw JOINs here instead.
        for normalized in list(self.joined_channels):
            if not getattr(self.connection, "connected", False):
                break
            if normalized in self.banned_channels:
                continue
            self.connection.join(normalized)

        channels = self.server_config.get("channels", [])
        if channels:
            await self._join_channels(channels)

        while True:
            data: dict[str, Any] = await self.command_queue.get()
            self.last_active = time.time()

            if not data:
                continue

            try:
                handlers: dict[str, Any] = {
                    "join": self._handle_join_command,
                    "part": self._handle_part_command,
                    "nick": self._handle_nick_command,
                }
                handler = handlers.get(data["command"])
                if handler is not None:
                    await handler(data)
            except Exception:
                logger.exception("Unhandled error processing command: %s", data)

    def on_welcome(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Process operations after receiving the welcome message from the server.

        If the bot is configured to authenticate with NickServ, this method sends the
        IDENTIFY command to NickServ.

        Also joins channels, of the bot is configured to join channels.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.

        """
        logger.info("Connected to server: %s", self.server)

        # Fully registered: the reconnect budget and backoff start fresh again.
        self._banned = False
        self._ban_retry_at = 0.0
        self._reconnect_attempts = 0
        self._reconnect_delay = RECONNECT_DELAY

        # Authenticate with NickServ
        if self.server_config.get("nickserv_password"):
            self.connection.privmsg("NickServ", f"IDENTIFY {self.server_config['nickserv_password']}")
            logger.info("Sent NickServ IDENTIFY command")

        # (Re)start the message queue consumer - on_welcome fires after every
        # reconnect and the tracked task may still be mid-shutdown.
        if self._command_task is not None:
            self._command_task.cancel()
        self._command_task = asyncio.create_task(self.process_command_queue())

    def on_yourebannedcreep(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_YOUREBANNEDCREEP (465): the network will not let us in.

        Logs the ban reason once and puts the network on a cooldown, so a
        permanent rejection doesn't turn into an endless connect/drop loop.

        """
        if connection is not self.connection:
            return
        self._banned = True
        self._ban_retry_at = time.time() + RECONNECT_MAX_DELAY
        reason = event.arguments[-1] if event.arguments else "no reason given"
        logger.error("Banned from %s: %s - backing off before the next attempt", self.server, reason)

    def on_nicknameinuse(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_NICKNAMEINUSE (433) by retrying with a random nick.

        Common after a reconnect while the old session is still ghosted on
        the server; without a valid nick the welcome message never arrives
        and channels are never rejoined.

        """
        self.nick = self._generate_random_nick(self.server_config.get("nick", "dccbot"))
        logger.warning("Nick already in use on %s - retrying as %s", self.server, self.nick)
        connection.nick(self.nick)

    def on_nick(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Track nick changes so self-event comparisons keep working."""
        if (event.source.nick or "").lower() == self.nick.lower():
            self.nick = event.target

    def on_nosuchnick(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Show an error message when the bot receives a NOSUCHNICK message from the server.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.

        """

    def on_channelisfull(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_CHANNELISFULL (471)."""
        self._store_join_failure(event, "Channel is full")

    def on_inviteonlychan(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_INVITEONLYCHAN (473)."""
        self._store_join_failure(event, "Invite-only channel")

    def on_bannedfromchan(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_BANNEDFROMCHAN (474)."""
        self._store_join_failure(event, "Banned from channel")
        channel = self._resolve_channel_from_event(event)
        if channel:
            self.banned_channels.add(channel.lower())

    def on_nochanmodes(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_NOCHANMODES (477)."""
        reason = event.arguments[1] if len(event.arguments) > 1 else "Channel mode prevents join"
        self._store_join_failure(event, reason)

    def on_badchannelkey(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_BADCHANNELKEY (475)."""
        self._store_join_failure(event, "Bad channel key/password")

    def on_badchanmask(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_BADCHANMASK (476)."""
        self._store_join_failure(event, "Bad channel mask")

    def on_toomanychannels(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_TOOMANYCHANNELS (405)."""
        self._store_join_failure(event, "Too many channels joined")

    def on_nosuchchannel(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_NOSUCHCHANNEL (403)."""
        reason = event.arguments[1] if len(event.arguments) > 1 else "No such channel"
        self._store_join_failure(event, reason)

    def on_loggedin(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Process operations after receiving a LOGGEDIN message from the server.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.

        """
        logger.info(event.arguments)
        self.authenticated_event.set()
        self.authenticated = True

    def on_part(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Process operations after receiving a PART message from the server.

        If the bot was parted from the channel, remove it from the list of joined channels.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.

        """
        if (event.source.nick or "").lower() != self.nick.lower():
            return

        channel_name = event.target.lower()
        if channel_name in self.joined_channels:
            logger.info("Left channel %s: %s", event.target, event.arguments)
            self._forget_channel(channel_name)

    def on_join(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Process operations after receiving a JOIN message from the server.

        If the bot was joined the channel, add it to the list of joined channels.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.

        """
        if (event.source.nick or "").lower() != self.nick.lower():
            return

        channel_name = event.target.lower()
        if channel_name not in self.joined_channels:
            logger.info("Joined channel %s: %s", event.target, event.arguments)
            self.joined_channels[channel_name] = time.time()
            self.banned_channels.discard(channel_name)

    def on_kick(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Process operations after receiving a KICK message from the server.

        If the bot was kicked from the channel, remove it from the list of joined channels.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.

        """
        kicked_nick = (event.arguments[0] or "").lower() if event.arguments else ""
        if kicked_nick != self.nick.lower():
            return

        logger.info("Kicked from channel %s: %s", event.target, event.arguments)
        channel_name = event.target.lower()
        if channel_name in self.joined_channels:
            self._forget_channel(channel_name)

    @staticmethod
    def is_valid_filename(path: str, filename: str) -> bool:
        """Backward-compatible delegator to DCC parsing filename validation."""
        return is_valid_filename(path, filename)

    def _handle_passive_accept(self, nick: str, parsed: DccAcceptPayload) -> bool:
        """Handle a passive resume ACCEPT. Returns True when fully handled."""
        token = parsed.token
        if token is None:
            return True
        queue_key = (nick, token)
        resume = self.passive_resume_queue.get(queue_key)
        if resume is None:
            logger.warning("DCC ACCEPT for unknown passive resume: token=%s", parsed.token)
            return True
        if parsed.port != 0 or parsed.position != resume["offset"] or parsed.position >= resume["size"]:
            return False
        # The sender echoed the offset we requested.
        del self.passive_resume_queue[queue_key]
        self.init_passive_dcc_connection(
            nick,
            resume["filename"],
            resume["size"],
            resume["listen_ip"],
            resume["port_range"],
            token=parsed.token,
            use_ssl=resume.get("use_ssl", False),
            offset=resume["offset"],
            file_path=resume["file_path"],
        )
        return True

    def _pop_resume_entry(
        self, nick: str, parsed: DccAcceptPayload, event: irc.client_aio.Event
    ) -> tuple[str, int, str, str, int, int, bool, bool, float] | None:
        """Find and remove the resume entry matching an ACCEPT, or warn and return None."""
        if nick not in self.resume_queue:
            logger.warning("DCC ACCEPT not in queue: %s", event)
            return None

        for item in self.resume_queue[nick]:
            if parsed.port == item[1] and parsed.position == item[5]:
                self.resume_queue[nick].remove(item)
                if not self.resume_queue[nick]:
                    del self.resume_queue[nick]
                return item

        logger.warning("DCC ACCEPT command for unknown file: %s", event)
        return None

    def on_dcc_accept(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle DCC ACCEPT command.

        This method handles the DCC ACCEPT command, which is sent by the server to the bot when it
        should accept a DCC file transfer that was previously paused.

        If the DCC ACCEPT command is not in the resume queue, it is ignored.

        The method also checks the validity of the port and resume position in the command.
        If they are invalid, the method returns without doing anything else.

        If the DCC ACCEPT command is valid, the method removes the item from the resume queue and
        initializes a new DCC connection for the file transfer.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.

        """
        nick = (event.source.nick or "").lower()

        parsed = parse_dcc_accept(event.arguments[1])
        if not parsed:
            logger.warning("Invalid DCC ACCEPT command: %s", event)
            return

        if parsed.token is not None and self._handle_passive_accept(nick, parsed):
            return

        item = self._pop_resume_entry(nick, parsed, event)
        if item is None:
            return

        self.init_dcc_connection(nick, item[0], parsed.port, item[2], item[3], item[4], parsed.position, item[6], item[7])

    def _local_file_state(self, filename: str, size: int, *, first_match: bool = False) -> LocalFileState:
        """Inspect existing local copies of `filename` against the offered `size`.

        Checks both the final file and the incomplete-suffixed file. When
        `first_match` is set, the first existing file wins (active DCC
        behaviour); otherwise the largest valid partial file wins (passive
        DCC behaviour). A completed file or an oversized file stop the scan.

        """
        local_download_path = os.path.join(self.download_path, filename)
        incomplete_suffix = get_incomplete_suffix(self.config)
        candidates = [local_download_path]
        new_path = local_download_path
        if incomplete_suffix:
            candidates.append(local_download_path + incomplete_suffix)
            new_path = local_download_path + incomplete_suffix

        # Buffered writes lag behind on disk; flush first so sizes are exact.
        self.transfer_handler.flush_transfer_files()

        state = LocalFileState(new_path=new_path)
        for path in candidates:
            try:
                local_size = os.path.getsize(path)
            except OSError:
                # File vanished (or is unreadable) between scans; skip it.
                continue
            if local_size > size:
                logger.warning("Rejected %s: Local file larger than remote file (%d > %d)", filename, local_size, size)
                state.too_large = True
                return state
            if local_size == size:
                state.is_complete = True
                state.resume_path = path
                state.resume_offset = local_size
                break
            if state.resume_path is None or local_size > state.resume_offset:
                state.resume_path = path
                state.resume_offset = local_size
            if first_match:
                break
        return state

    def on_dcc_send(self, connection: AioConnection, event: irc.client_aio.Event, use_ssl: bool) -> None:
        """Handle DCC SEND command.

        The bot responds with a DCC RESUME command if the file already exists and the local file size is smaller than the remote file size.
        If the local file size is larger than the remote file size, the bot rejects the file.
        If the local file size is equal to the remote file size, the bot marks the file as completed and doesn't send a DCC RESUME command.
        The bot also stores the file information in the `resume_queue` if the file is not completed.
        If the file is completed, the bot removes the file information from the `resume_queue`.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.
            use_ssl (bool): A boolean indicating whether to use SSL.

        """
        parsed = parse_dcc_send(event.arguments[1])
        if not parsed:
            logger.warning("Invalid DCC SEND command (not enough arguments): %s", event.arguments)
            return

        nick = (event.source.nick or "").lower()
        filename = parsed.filename

        # Validate size and filename before proceeding with any DCC transfer
        if parsed.size > self.max_file_size:
            logger.warning("Rejected %s: File size exceeds limit (%d > %d)", filename, parsed.size, self.max_file_size)
            return

        if parsed.size < 1:
            logger.warning("Rejected %s: File size is too small (%d)", filename, parsed.size)
            return

        # validate file name
        if not self.is_valid_filename(self.download_path, filename):
            logger.warning("Invalid DCC SEND command (file name contains invalid characters): %s", filename)
            return

        # Reject private IP addresses unless explicitly allowed. Hostname-form
        # addresses are checked again in _connect_dcc after DNS resolution.
        try:
            peer_is_private = ipaddress.ip_address(parsed.peer_address).is_private
        except ValueError:
            peer_is_private = False
        if parsed.peer_port > 0 and not self.config.get("allow_private_ips", False) and peer_is_private:
            logger.warning("Rejected %s: Private IP address (%s) not allowed", filename, parsed.peer_address)
            return

        if parsed.peer_port == 0:
            return self._handle_passive_dcc_send(nick, parsed, use_ssl)
        return self._handle_active_dcc_send(nick, parsed, use_ssl)

    def _handle_passive_dcc_send(self, nick: str, parsed: DccSendPayload, use_ssl: bool) -> None:
        """Handle a passive (reverse) DCC SEND offer where the peer opens no port."""
        filename = parsed.filename
        passive_enabled, listen_ip, port_range = self._get_passive_dcc_config()
        if not passive_enabled:
            logger.warning("Passive DCC transfer rejected (passive_dcc not enabled).")
            return
        if parsed.token is None:
            logger.warning("Rejected %s: passive DCC offer is missing the required token", filename)
            return

        state = self._local_file_state(filename, parsed.size)
        if state.too_large:
            return
        if state.is_complete:
            logger.info("%s: file already complete, ignoring passive DCC request", filename)
            return

        if state.resume_path and state.resume_offset > 0:
            # Partial file: negotiate passive RESUME using the same token.
            logger.info("%s: partial file (%d bytes), sending passive DCC RESUME", filename, state.resume_offset)
            self._send_passive_resume(nick, filename, state.resume_offset, parsed.token)
            self.passive_resume_queue[(nick, parsed.token)] = {
                "filename": filename,
                "size": parsed.size,
                "offset": state.resume_offset,
                "file_path": state.resume_path,
                "listen_ip": listen_ip,
                "port_range": port_range,
                "use_ssl": use_ssl,
                "requested_time": time.time(),
            }
            return

        return self.init_passive_dcc_connection(nick, filename, parsed.size, listen_ip, port_range, token=parsed.token, use_ssl=use_ssl)

    def _handle_active_dcc_send(self, nick: str, parsed: DccSendPayload, use_ssl: bool) -> None:
        """Handle an active DCC SEND offer where the peer listens on a port."""
        filename = parsed.filename
        peer_port = parsed.peer_port

        # check if transfer for same file already running from the same user/server
        existing = self.bot_manager.transfers.get(filename, [])
        if not isinstance(existing, list):
            existing = []
        for item in existing:
            if (
                isinstance(item, dict)
                and item.get("size") == parsed.size
                and item.get("status") not in TERMINAL_TRANSFER_STATUSES
                and str(item.get("nick") or "").lower() == nick
                and str(item.get("server") or "").lower() == self.server
            ):
                logger.warning("Rejected %s: Download of file already in progress", filename)
                return

        state = self._local_file_state(filename, parsed.size, first_match=True)
        if state.too_large:
            return

        if state.resume_path is not None:
            local_size = state.resume_offset
            completed = state.is_complete
            if state.is_complete:
                logger.info("%s: File already completed, send resume command for last 4096 to complete transfer request.", filename)
                local_size = max(0, local_size - 4096)

            logger.info("Send DCC RESUME %s starting at %d bytes", filename, local_size)
            self.connection.ctcp_reply(nick, _format_dcc_message("RESUME", filename, peer_port, local_size))
            self.resume_queue.setdefault(nick, []).append((
                parsed.peer_address,
                peer_port,
                filename,
                state.resume_path,
                parsed.size,
                local_size,
                use_ssl,
                completed,
                time.time(),
            ))
            return

        self.init_dcc_connection(nick, parsed.peer_address, peer_port, filename, state.new_path, parsed.size, 0, use_ssl, False)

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
        self.last_active = time.time()

        if not event.arguments:
            logger.warning("Invalid DCC event: %s", event)
            return

        if event.arguments[0] != "DCC":
            reply = self._ctcp_reply(event)
            if reply is not None:
                nick = getattr(event.source, "nick", None) or ""
                if nick:
                    connection.ctcp_reply(nick, reply)
                return
            return self.on_privmsg(connection, event)

        if len(event.arguments) < 2:
            logger.warning("Invalid DCC event: %s", event)
            return

        # update timeout
        self._touch_channels_for_nick(event.source.nick)

        if event.arguments[1].startswith("ACCEPT "):
            return self.on_dcc_accept(connection, event)

        if event.arguments[1].startswith("SEND ") or event.arguments[1].startswith("SSEND "):
            use_ssl = False
            if event.arguments[1].startswith("SSEND "):
                use_ssl = True
            return self.on_dcc_send(connection, event, use_ssl)

        logger.warning("Unknown DCC event: %s", event)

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
            return f"VERSION {self.get_version()}"
        if command == "PING":
            return f"PING {arg}" if arg else "PING"
        if command == "TIME":
            return f"TIME {time.ctime()}"
        if command == "CLIENTINFO":
            return f"CLIENTINFO {CTCP_CLIENTINFO}"
        if command == "FINGER":
            return f"FINGER {self.nick}"
        if command == "USERINFO":
            return f"USERINFO {self.nick}"
        if command == "SOURCE":
            return f"SOURCE {IRSSI_SOURCE}"
        return None

    def init_dcc_connection(
        self,
        nick: str,
        peer_address: str,
        peer_port: int,
        filename: str,
        download_path: str,
        size: int,
        offset: int | None = None,
        use_ssl: bool | None = False,
        completed: bool | None = False,
    ) -> None:
        """Initialize a DCC connection to a peer.

        This method sets up a DCC connection to the peer, creates the
        file to receive the data and stores the information in the
        `current_transfers` dictionary.

        Args:
            nick (str): The name of the peer.
            peer_address (str): The address of the peer.
            peer_port (int): The port of the peer.
            filename (str): The name of the file to receive.
            download_path (str): The path + filename to the file to store.
            size (int): The size of the file.
            offset (int): The offset of the file to resume from.
            use_ssl (bool): Whether to use SSL.
            completed (bool): Whether the file transfer is already completed.

        """
        nick = nick.lower()

        # A second writer on the same path would interleave/corrupt the file.
        if self.transfer_handler.path_in_use(download_path):
            logger.warning("Rejected %s: file already being downloaded to %s", filename, download_path)
            return

        dcc_msg = "Receiving file via DCC" if not use_ssl else "Receiving file via SSL DCC"
        logger.info("[%s] %s %s (connecting to %s:%d), size: %d bytes", nick, dcc_msg, filename, peer_address, peer_port, size)

        # Ensure the download directory exists before the connection is scheduled
        download_dir = os.path.dirname(download_path)
        try:
            if download_dir:
                os.makedirs(download_dir, exist_ok=True)
        except OSError as e:
            logger.error("[%s] Cannot create download directory for %s: %s", nick, filename, e)
            return

        # Create a new DCC connection
        dcc: AioDCCConnection = self.dcc("raw")  # type: ignore
        dcc.raw_handler = self.transfer_handler.on_raw_chunk

        try:
            if use_ssl:
                # Use a client TLS context. DCC/SDCC does not verify peer identity,
                # so we disable certificate verification while optionally presenting
                # our own certificate if one is configured or generated.
                ssl_context = self._get_dcc_ssl_context(server=False)
                connect_factory = AioFactory(ssl=ssl_context)
            else:
                connect_factory = AioFactory()
        except Exception as e:
            # The dcc is already registered with the reactor; drop it.
            logger.error("[%s] Cannot create SSL context for %s: %s", nick, filename, e)
            dcc.disconnect()
            return

        now = time.time()

        transfer_item = create_transfer(
            nick=nick,
            server=self.server,
            peer_address=peer_address,
            peer_port=peer_port,
            file_path=download_path,
            filename=filename,
            size=size,
            offset=offset or 0,
            use_ssl=bool(use_ssl),
            completed=bool(completed),
            now=now,
        )

        # Store the information about the file transfer
        # check if we already have an entry by the CTCP message from XDCC bot
        transfer_item = self._register_transfer(filename, transfer_item, now)

        self.current_transfers[dcc] = transfer_item

        # Schedule the connection to be established
        self.loop.create_task(self._connect_dcc(dcc, peer_address, peer_port, connect_factory, transfer_item))

    async def _connect_dcc(
        self,
        dcc: AioDCCConnection,
        peer_address: str,
        peer_port: int,
        connect_factory: AioFactory,
        transfer_item: dict[str, Any],
    ) -> None:
        """Connect a DCC session, enforcing the private-address check.

        DCC SEND offers may carry a hostname instead of an IP literal; resolve
        it here so `allow_private_ips` still applies to the resolved addresses.

        """
        if not self.config.get("allow_private_ips", False) and await self._host_is_private(peer_address, peer_port):
            logger.warning("Rejected %s: peer address %s resolves to a private IP", transfer_item.get("filename"), peer_address)
            transfer_item["status"] = "error"
            transfer_item["error"] = "Private peer address not allowed"
            self.current_transfers.pop(dcc, None)
            dcc.disconnect("Private address not allowed")
            return
        await dcc.connect(peer_address, peer_port, connect_factory=connect_factory, transfer_item=transfer_item)

    async def _host_is_private(self, host: str, port: int) -> bool:
        """Return True if `host` is or resolves to a private IP address."""
        try:
            return ipaddress.ip_address(host).is_private
        except ValueError:
            pass
        try:
            infos = await self.loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            return False  # unresolvable - connect() reports the failure itself
        for info in infos:
            try:
                if ipaddress.ip_address(info[4][0]).is_private:
                    return True
            except ValueError:
                continue
        return False

    def _send_passive_resume(self, nick: str, filename: str, offset: int, token: int) -> None:
        """Send a passive DCC RESUME request including the negotiation token."""
        self.connection.ctcp_reply(nick, _format_dcc_message("RESUME", filename, 0, offset, token))

    def _get_passive_dcc_timeout(self) -> int:
        """Return the timeout in seconds to wait for a passive DCC peer to connect."""
        timeout = self.server_config.get("passive_dcc_timeout", self.config.get("passive_dcc_timeout", 60))
        try:
            return int(timeout)
        except (TypeError, ValueError):
            return 60

    def _get_dcc_ssl_context(self, server: bool) -> ssl.SSLContext:
        """Create an SSL context for an SDCC transfer.

        Args:
            server: ``True`` for a passive/listening endpoint, ``False`` for an active connector.

        """
        cert_path, key_path = self.bot_manager.get_or_create_dcc_cert()
        return create_dcc_ssl_context(server, cert_path, key_path)

    def _register_transfer(self, filename: str, transfer_item: dict[str, Any], now: float) -> dict[str, Any]:
        """Merge transfer_item with an existing pending transfer or append it.

        If a pending transfer entry for the same nick/server and filename was
        created within the last 30 seconds, it is merged with the new
        transfer_item so that the pack announcement (md5, id, start_time) is
        preserved.

        """
        records = self.bot_manager.transfers.get(filename)
        if not isinstance(records, list):
            records = self.bot_manager.transfers[filename] = []
        for item in records:
            if not isinstance(item, dict):
                continue
            start_time = item.get("start_time")
            if (
                item.get("peer_address") is None
                and isinstance(start_time, (int, float))
                and start_time >= now - 30
                and item.get("nick") == transfer_item["nick"]
                and item.get("server") == transfer_item["server"]
            ):
                md5 = item.get("md5")
                transfer_id = item.get("id")
                start_time = item.get("start_time")
                item.update(transfer_item)
                if md5:
                    item["md5"] = md5
                if transfer_id:
                    item["id"] = transfer_id
                if start_time:
                    item["start_time"] = start_time
                return item
        records.append(transfer_item)
        return transfer_item

    def init_passive_dcc_connection(
        self,
        nick: str,
        filename: str,
        size: int,
        listen_ip: str | None = None,
        port_range: tuple[int, int] | None = None,
        token: int | None = None,
        use_ssl: bool = False,
        offset: int = 0,
        file_path: str | None = None,
    ) -> None:
        """Initialize a passive DCC connection (listen for incoming connection).

        This method sets up a listening socket for the peer to connect to,
        sends a CTCP reply with the bot's IP and port, and stores the transfer
        information in the ``current_transfers`` dictionary.

        Args:
            nick (str): The name of the peer.
            filename (str): The name of the file to receive.
            size (int): The size of the file.
            listen_ip (str | None): IP address to bind to. If None, uses the default.
            port_range (tuple[int, int] | None): Port range to try. If None, uses OS-assigned port.
            token (int | None): Passive negotiation token to echo in the reverse DCC SEND.
            use_ssl (bool): Whether to wrap the listener and reverse reply in TLS (SDCC/SSEND).
            offset (int): Resume offset for the file.
            file_path (str | None): Optional explicit download path (used for resumes).

        """
        nick = nick.lower()

        logger.info("[%s] Setting up passive DCC for %s, size: %d bytes", nick, filename, size)

        dcc: AioDCCConnection = self.dcc("raw")  # type: ignore
        dcc.raw_handler = self.transfer_handler.on_raw_chunk

        async def _setup() -> None:
            local_download_path = file_path or os.path.join(self.download_path, filename)
            incomplete_suffix = get_incomplete_suffix(self.config)
            if not file_path and incomplete_suffix:
                local_download_path += incomplete_suffix

            # A second writer on the same path would corrupt the file.
            if self.transfer_handler.path_in_use(local_download_path):
                logger.warning("Rejected %s: file already being downloaded to %s", filename, local_download_path)
                dcc.disconnect()
                return

            # Reserve before the first await so a concurrent passive setup
            # for the same path fails its own check.
            self.transfer_handler.reserve_path(local_download_path)
            try:
                # Ensure the download directory exists before the listener is
                # bound and advertised to the peer so failures cannot leak it.
                download_dir = os.path.dirname(local_download_path)
                try:
                    if download_dir:
                        os.makedirs(download_dir, exist_ok=True)
                except OSError as e:
                    logger.error("[%s] Cannot create download directory for %s: %s", nick, filename, e)
                    dcc.disconnect()
                    return

                try:
                    ssl_context = self._get_dcc_ssl_context(server=True) if use_ssl else None
                    if listen_ip and port_range:
                        await dcc.listen(addr=listen_ip, port=port_range, ssl=ssl_context)
                    elif listen_ip:
                        await dcc.listen(addr=listen_ip, ssl=ssl_context)
                    elif port_range:
                        await dcc.listen(port=port_range, ssl=ssl_context)
                    else:
                        await dcc.listen(ssl=ssl_context)
                except Exception as e:
                    logger.error("[%s] Failed to start passive DCC listener for %s: %s", nick, filename, e)
                    dcc.disconnect()
                    return

                if dcc.localaddress is None or dcc.localport is None:
                    logger.error("Passive DCC listen succeeded but localaddress/localport not set")
                    dcc.disconnect()
                    return

                try:
                    ip_numstr = irc.client.ip_quad_to_numstr(dcc.localaddress)
                    verb = "SSEND" if use_ssl else "SEND"
                    parts = [ip_numstr, str(dcc.localport), str(size)]
                    if token is not None:
                        parts.append(str(token))
                    self.connection.ctcp_reply(nick, _format_dcc_message(verb, filename, *parts))
                except Exception as e:
                    logger.error("[%s] Failed to advertise passive DCC listener for %s: %s", nick, filename, e)
                    dcc.disconnect()
                    return
                logger.info("[%s] Passive DCC listening on %s:%d for %s", nick, dcc.localaddress, dcc.localport, filename)

                now = time.time()
                transfer_item = create_transfer(
                    nick=nick,
                    server=self.server,
                    peer_address=dcc.localaddress,
                    peer_port=dcc.localport,
                    file_path=local_download_path,
                    filename=filename,
                    size=size,
                    offset=offset,
                    use_ssl=use_ssl,
                    completed=False,
                    now=now,
                )

                # Merge with existing pending transfer if available
                transfer_item = self._register_transfer(filename, transfer_item, now)

                self.current_transfers[dcc] = transfer_item

                timeout = self._get_passive_dcc_timeout()
                if timeout > 0:
                    self.loop.create_task(self._wait_passive_timeout(dcc, transfer_item, timeout))
            finally:
                self.transfer_handler.release_path(local_download_path)

        self.loop.create_task(_setup())

    async def _wait_passive_timeout(self, dcc: AioDCCConnection, transfer: dict, timeout: int) -> None:
        """Close a passive listener if no peer connects within the timeout."""
        await asyncio.sleep(timeout)
        if getattr(dcc, "connected", False) or transfer.get("connected") or transfer.get("status") in ("completed", "failed", "error", "cancelled"):
            return
        transfer["status"] = "failed"
        transfer["error"] = f"Passive DCC timeout: no peer connected after {timeout}s"
        # Remove from current_transfers first so the disconnect event handler
        # does not try to finalize the transfer and overwrite our timeout state.
        self.current_transfers.pop(dcc, None)
        try:
            dcc.disconnect()
        except Exception as e:
            logger.debug("Error disconnecting stale passive DCC listener: %s", e)

    def on_dccmsg(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Delegate DCC message handling to transfer handler."""
        self.transfer_handler.on_dccmsg(cast(AioDCCConnection, connection), event)

    def on_dcc_connect(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle DCC connect event for passive DCC connections."""
        logger.info("DCC connection established from %s", event.source)

    async def _add_md5_check_queue_item(self, transfer: dict) -> None:
        """Add a transfer to the MD5 check queue.

        This method adds a transfer to the MD5 check queue.
        The file will be processed by the MD5 processor thread in the bot manager.

        Args:
            transfer (dict): The transfer to add to the MD5 check queue.

        """
        await self.bot_manager.md5_check_queue.put(transfer)

    async def _add_extract_queue_item(self, transfer: dict) -> None:
        """Add a transfer to the archive extraction queue.

        The file will be processed by the extract processor in the bot manager.
        The manager deduplicates, so a record is never queued twice.

        Args:
            transfer (dict): The transfer to add to the extract queue.

        """
        self.bot_manager.queue_extract_if_eligible(transfer)

    def on_dcc_disconnect(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Delegate DCC disconnect handling to transfer handler."""
        self.transfer_handler.on_dcc_disconnect(cast(AioDCCConnection, connection), event)

    def on_privnotice(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle NOTICE messages.

        Redirects NOTICE messages to PRIVMSG.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.

        """
        return self.on_privmsg(connection, event)

    def _maybe_handle_nickserv_auth(self, sender: str | None, message: str | None) -> bool:
        """Handle NickServ notices and set authentication state when applicable.

        Returns:
            bool: True if the message came from NickServ (handled), False otherwise.

        """
        if not sender or not message or sender.lower() != "nickserv":
            return False

        normalized_message = message.lower()
        if any(pattern in normalized_message for pattern in self.NICKSERV_SUCCESS_PATTERNS):
            if not self.authenticated:
                logger.info("NickServ authentication confirmed via message: %s", message)

            self.authenticated = True
            self.authenticated_event.set()
        elif not self.authenticated and self.server_config.get("nickserv_password"):
            logger.warning("NickServ authentication not confirmed: %s", message)

        return True

    def _handle_md5_completion(self, sender: str, message: str) -> None:
        """Store the md5sum reported by the sender for a recently completed transfer."""
        f = MD5_COMPLETE_RE.search(message)
        if not f:
            return
        md5sum = f.group(1).lower()
        now = time.time()
        for filename, transfers in self.bot_manager.transfers.items():
            if not isinstance(transfers, list):
                continue
            for transfer in transfers:
                if not isinstance(transfer, dict):
                    continue
                ensure_transfer_defaults(filename, transfer)
                completed = transfer.get("completed")
                if (
                    transfer["nick"] == sender
                    and transfer["server"] == self.server
                    and isinstance(completed, (int, float))
                    and completed >= now - 30
                    and not transfer.get("md5")
                ):
                    transfer["md5"] = md5sum
                    logger.info("[%s] MD5 checksum: %s", filename, md5sum)
                    self.bot_manager.md5_check_queue.put_nowait(transfer)
                    break

    def _handle_pack_announcement(self, sender: str, message: str) -> None:
        """Store a pending transfer with the MD5 from a pack announcement."""
        f = PACK_ANNOUNCE_RE.search(message)
        if not f:
            return
        filename = f.group(2)
        now = time.time()

        records = self.bot_manager.transfers.get(filename)
        if not isinstance(records, list):
            records = self.bot_manager.transfers[filename] = []

        # Re-announcements update the existing pending record instead of
        # appending duplicates that would accumulate until list cleanup.
        for item in records:
            if not isinstance(item, dict):
                continue
            if item.get("peer_address") is None and item.get("nick") == sender and item.get("server") == self.server:
                item["md5"] = f.group(3).lower()
                item["start_time"] = now
                return

        records.append(create_pending_transfer(filename=filename, nick=sender, server=self.server, md5=f.group(3).lower(), now=now))

    def _handle_send_denied(self, sender: str, message: str) -> None:
        """Log an XDCC SEND denied notice."""
        f = SEND_DENIED_RE.search(message)
        if f:
            logger.error("[%s] XDCC SEND denied: %s", sender, f.group(1))

    def on_privmsg(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle PRIVMSG messages.

        This method handles the PRIVMSG message, which is sent by the server to the bot when it
        receives a private message from another user.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.

        """
        self.last_active = time.time()
        sender = getattr(event.source, "nick", None) or ""
        if not event.arguments:
            return
        message = event.arguments[0]
        normalized_sender = sender.lower()

        logger.info("[%s] %s", sender, message)

        if self._maybe_handle_nickserv_auth(sender, message):
            return

        # Traffic from a mapped XDCC bot counts as channel activity so slow
        # queues do not idle out the channel before the DCC offer arrives.
        self._touch_channels_for_nick(normalized_sender)

        self._handle_md5_completion(normalized_sender, message)
        self._handle_pack_announcement(normalized_sender, message)
        self._handle_send_denied(sender, message)

    async def cleanup(self, channel_idle_timeout: int, resume_timeout: int) -> None:
        # Find idle channels
        """Clean up idle channels and resume queue.

        This method checks for idle channels and resume queue and cleans them up.
        It will part idle channels and remove old resume requests.

        Args:
            channel_idle_timeout (int): The timeout for idle channels.
            resume_timeout (int): The timeout for resume queue.

        """
        now = time.time()

        if channel_idle_timeout:
            idle_channels = []
            for channel, last_active in self.joined_channels.items():
                # A non-numeric timestamp is corrupt; treat the channel as idle.
                if not isinstance(last_active, (int, float)) or now - last_active > channel_idle_timeout:
                    idle_channels.append(channel)

            # Part idle channels. Configured primary channels are permanent
            # and never idle out. While disconnected there is no way to send
            # PART (the server already dropped us) - just forget the channel
            # so pending work drains and the reconnect loop can give up.
            primaries = {c.lower() for c in self.server_config.get("channels", [])}
            transfer_protected_channels = self._channels_with_active_transfers() if idle_channels else set()
            for channel in idle_channels:
                if channel in primaries or channel in transfer_protected_channels:
                    continue
                if getattr(self.connection, "connected", False):
                    await self.part_channel(channel, "Idle timeout")
                else:
                    self._forget_channel(channel)

        for _, resume_queue in self.resume_queue.items():
            for resume_item in list(resume_queue):
                requested_time = resume_item[-1]
                if not isinstance(requested_time, (int, float)) or now - requested_time > resume_timeout:
                    resume_queue.remove(resume_item)

        # Passive resume queue should stay around at least as long as the listener timeout.
        passive_timeout = max(resume_timeout, self._get_passive_dcc_timeout())
        for key, resume in list(self.passive_resume_queue.items()):
            requested_time = resume.get("requested_time")
            if not isinstance(requested_time, (int, float)) or now - requested_time > passive_timeout:
                del self.passive_resume_queue[key]
