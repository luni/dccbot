import asyncio
import logging
import platform
import random
import ssl
import string
import time
from typing import TYPE_CHECKING, Any, cast

import irc.client_aio
import magic
from irc.client_aio import AioSimpleIRCClient
from irc.connection import AioFactory

from dccbot.aiodcc import AioDCCConnection, AioReactor
from dccbot.aiodcc import NonStrictAioConnection as AioConnection
from dccbot.channel_manager import ChannelManager
from dccbot.connection_lifecycle import RECONNECT_DELAY, ConnectionLifecycle
from dccbot.connection_lifecycle import RECONNECT_MAX_DELAY as RECONNECT_MAX_DELAY
from dccbot.ctcp_handlers import CTCP_CLIENTINFO as CTCP_CLIENTINFO
from dccbot.ctcp_handlers import IRSSI_SOURCE as IRSSI_SOURCE
from dccbot.ctcp_handlers import IRSSI_VERSION, CtcpHandlers
from dccbot.dcc_connections import DccConnectionManager
from dccbot.dcc_negotiation import DccNegotiation, LocalFileState
from dccbot.dcc_parsing import DccAcceptPayload, DccSendPayload, is_valid_filename
from dccbot.send_queue import SEND_QUEUE_EXPAND_MAX as SEND_QUEUE_EXPAND_MAX
from dccbot.send_queue import SendQueueManager
from dccbot.transfer_handler import TransferHandler
from dccbot.xdcc_messages import XdccMessageHandlers

if TYPE_CHECKING:
    from dccbot.manager import IRCBotManager

logger = logging.getLogger(__name__)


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
    send_queue_active: set[str]
    loop: asyncio.AbstractEventLoop
    last_active: float
    joined_channels: dict[str, float]
    current_transfers: dict[AioDCCConnection, dict[str, Any]]
    banned_channels: set[str]
    connection: AioConnection
    bot_manager: "IRCBotManager"
    authenticated_event: asyncio.Event
    registered_event: asyncio.Event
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
        self.send_queue_active: set[str] = set()
        self.mime_checker = magic.Magic(mime=True)
        self.loop = asyncio.get_event_loop()  # Ensure the loop is set
        self.last_active = time.time()
        self.bot_channel_map = {}
        self.bot_manager = bot_manager
        self.authenticated_event = asyncio.Event()
        self.registered_event = asyncio.Event()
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
        self.connection_lifecycle = ConnectionLifecycle(self)
        self.channel_manager = ChannelManager(self)
        self.dcc_negotiation = DccNegotiation(self)
        self.dcc_connection_manager = DccConnectionManager(self)
        self.ctcp_handlers = CtcpHandlers(self)
        self.xdcc_message_handlers = XdccMessageHandlers(self)
        self.send_queue_manager = SendQueueManager(self)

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
        return self.dcc_negotiation._get_passive_dcc_config()

    async def connect(self) -> None:  # type: ignore
        """Establish a connection to the IRC server."""
        await self.connection_lifecycle.connect()

    async def _connect_allow_self_signed(self, port: int) -> None:
        await self.connection_lifecycle._connect_allow_self_signed(port)

    async def disconnect(self, reason: str | None = None) -> None:
        """Disconnect the bot from the IRC server."""
        await self.connection_lifecycle.disconnect(reason)

    def on_disconnect(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle loss of the IRC connection."""
        self.connection_lifecycle.on_disconnect(connection, event)

    def _has_pending_work(self) -> bool:
        """Return True while the bot still has work needing a live connection."""
        return bool(
            self.joined_channels
            or self.current_transfers
            or not self.command_queue.empty()
            or self.send_queue_items
            or self.send_queue_active
            or any(self.resume_queue.values())
            or self.passive_resume_queue
        )

    def _get_reconnect_max_attempts(self) -> int:
        return self.connection_lifecycle._get_reconnect_max_attempts()

    async def _reconnect(self) -> None:
        await self.connection_lifecycle._reconnect()

    def _kick_reconnect(self) -> None:
        self.connection_lifecycle._kick_reconnect()

    async def join_channel(self, channel: str) -> None:
        """Join the specified channel."""
        await self.channel_manager.join_channel(channel)

    async def part_channel(self, channel: str, reason: str | None = None) -> None:
        """Part the specified channel."""
        await self.channel_manager.part_channel(channel, reason)

    async def queue_command(self, data: dict) -> None:
        """Queue a command to be processed by the bot."""
        await self.channel_manager.queue_command(data)

    def _get_send_queue_setting(self, key: str, default: float) -> float:
        return self.send_queue_manager._get_send_queue_setting(key, default)

    async def queue_send(self, data: dict[str, Any]) -> None:
        """Queue XDCC send commands, throttled per target bot nick."""
        await self.send_queue_manager.queue_send(data)

    def queue_snapshot(self) -> dict[str, list[dict[str, Any]]]:
        """Return queued sends still pending, keyed by nick."""
        return self.send_queue_manager.queue_snapshot()

    def cancel_queued_send(self, nick: str, selector: str | None = None) -> list[dict[str, Any]]:
        """Cancel queued XDCC send items for a target nick."""
        return self.send_queue_manager.cancel_queued_send(nick, selector)

    def _untrack_queued_send(self, nick: str, data: dict[str, Any]) -> None:
        self.send_queue_manager._untrack_queued_send(nick, data)

    async def _process_send_queue(self, nick: str) -> None:
        await self.send_queue_manager._process_send_queue(nick)

    async def _process_queued_send(self, nick: str, data: dict[str, Any]) -> None:
        await self.send_queue_manager._process_queued_send(nick, data)

    async def _send_queued_command(self, nick: str, data: dict[str, Any]) -> None:
        await self.send_queue_manager._send_queued_command(nick, data)

    def _find_transfer_since(self, nick: str, since: float, *, active_only: bool = False) -> dict[str, Any] | None:
        return self.send_queue_manager._find_transfer_since(nick, since, active_only=active_only)

    async def _wait_for_queued_transfer(self, nick: str, sent_at: float) -> None:
        await self.send_queue_manager._wait_for_queued_transfer(nick, sent_at)

    async def _handle_authentication(self) -> bool:
        return await self.connection_lifecycle._handle_authentication()

    def _expand_channels(self, channels: list[str]) -> dict[str, str]:
        return self.channel_manager._expand_channels(channels)

    def _expand_part_channels(self, channels: list[str]) -> dict[str, str]:
        return self.channel_manager._expand_part_channels(channels)

    def _channels_with_active_transfers(self) -> set[str]:
        return self.channel_manager._channels_with_active_transfers()

    def _forget_channel(self, normalized: str) -> None:
        self.channel_manager._forget_channel(normalized)

    async def _join_channels(self, channels: list[str]) -> None:
        await self.channel_manager._join_channels(channels)

    def _resolve_channel_from_event(
        self,
        event: irc.client_aio.Event,
        fallback: str | None = None,
    ) -> str | None:
        return self.channel_manager._resolve_channel_from_event(event, fallback)

    def _store_join_failure(self, event: irc.client_aio.Event, reason: str, fallback_channel: str | None = None) -> None:
        self.channel_manager._store_join_failure(event, reason, fallback_channel)

    def _touch_channels_for_nick(self, nick: str) -> None:
        self.channel_manager._touch_channels_for_nick(nick)

    def _update_channel_mapping(self, user: str, channels: list[str]) -> None:
        self.channel_manager._update_channel_mapping(user, channels)

    async def _handle_join_command(self, data: dict[str, Any]) -> None:
        await self.channel_manager._handle_join_command(data)

    async def _handle_part_command(self, data: dict[str, Any]) -> None:
        await self.channel_manager._handle_part_command(data)

    async def _handle_nick_command(self, data: dict[str, Any]) -> None:
        await self.channel_manager._handle_nick_command(data)

    async def process_command_queue(self) -> None:
        """Process commands from the command queue."""
        await self.channel_manager.process_command_queue()

    def on_welcome(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle the server welcome message."""
        self.connection_lifecycle.on_welcome(connection, event)

    def on_yourebannedcreep(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle a network ban response."""
        self.connection_lifecycle.on_yourebannedcreep(connection, event)

    def on_nicknameinuse(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Retry registration with a random nick when the configured nick is in use."""
        self.connection_lifecycle.on_nicknameinuse(connection, event)

    def on_nick(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Track server-confirmed nick changes."""
        self.connection_lifecycle.on_nick(connection, event)

    def on_nosuchnick(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle a NOSUCHNICK response."""
        self.connection_lifecycle.on_nosuchnick(connection, event)

    def on_channelisfull(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_CHANNELISFULL (471)."""
        self.channel_manager.on_channelisfull(connection, event)

    def on_inviteonlychan(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_INVITEONLYCHAN (473)."""
        self.channel_manager.on_inviteonlychan(connection, event)

    def on_bannedfromchan(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_BANNEDFROMCHAN (474)."""
        self.channel_manager.on_bannedfromchan(connection, event)

    def on_nochanmodes(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_NOCHANMODES (477)."""
        self.channel_manager.on_nochanmodes(connection, event)

    def on_badchannelkey(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_BADCHANNELKEY (475)."""
        self.channel_manager.on_badchannelkey(connection, event)

    def on_badchanmask(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_BADCHANMASK (476)."""
        self.channel_manager.on_badchanmask(connection, event)

    def on_toomanychannels(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_TOOMANYCHANNELS (405)."""
        self.channel_manager.on_toomanychannels(connection, event)

    def on_nosuchchannel(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_NOSUCHCHANNEL (403)."""
        self.channel_manager.on_nosuchchannel(connection, event)

    def on_loggedin(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle a successful NickServ login response."""
        self.connection_lifecycle.on_loggedin(connection, event)

    def on_part(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle a PART event for this bot."""
        self.channel_manager.on_part(connection, event)

    def on_join(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle a JOIN event for this bot."""
        self.channel_manager.on_join(connection, event)

    def on_kick(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle a KICK event for this bot."""
        self.channel_manager.on_kick(connection, event)

    @staticmethod
    def is_valid_filename(path: str, filename: str) -> bool:
        """Backward-compatible delegator to DCC parsing filename validation."""
        return is_valid_filename(path, filename)

    def _handle_passive_accept(self, nick: str, parsed: DccAcceptPayload) -> bool:
        return self.dcc_negotiation._handle_passive_accept(nick, parsed)

    def _pop_resume_entry(
        self, nick: str, parsed: DccAcceptPayload, event: irc.client_aio.Event
    ) -> tuple[str, int, str, str, int, int, bool, bool, float] | None:
        return self.dcc_negotiation._pop_resume_entry(nick, parsed, event)

    def on_dcc_accept(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle a DCC ACCEPT command."""
        self.dcc_negotiation.on_dcc_accept(connection, event)

    def _local_file_state(self, filename: str, size: int, *, first_match: bool = False) -> LocalFileState:
        return self.dcc_negotiation._local_file_state(filename, size, first_match=first_match)

    def on_dcc_send(self, connection: AioConnection, event: irc.client_aio.Event, use_ssl: bool) -> None:
        """Handle a DCC SEND command."""
        self.dcc_negotiation.on_dcc_send(connection, event, use_ssl)

    def _handle_passive_dcc_send(self, nick: str, parsed: DccSendPayload, use_ssl: bool) -> None:
        self.dcc_negotiation._handle_passive_dcc_send(nick, parsed, use_ssl)

    def _handle_active_dcc_send(self, nick: str, parsed: DccSendPayload, use_ssl: bool) -> None:
        self.dcc_negotiation._handle_active_dcc_send(nick, parsed, use_ssl)

    def on_ctcp(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle a CTCP message."""
        self.ctcp_handlers.on_ctcp(connection, event)

    def on_ctcpreply(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle a CTCP reply message."""
        self.ctcp_handlers.on_ctcpreply(connection, event)

    def _ctcp_reply(self, event: irc.client_aio.Event) -> str | None:
        return self.ctcp_handlers._ctcp_reply(event)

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
        """Initialize a DCC connection to a peer."""
        self.dcc_connection_manager.init_dcc_connection(nick, peer_address, peer_port, filename, download_path, size, offset, use_ssl, completed)

    async def _connect_dcc(
        self,
        dcc: AioDCCConnection,
        peer_address: str,
        peer_port: int,
        connect_factory: AioFactory,
        transfer_item: dict[str, Any],
    ) -> None:
        await self.dcc_connection_manager._connect_dcc(dcc, peer_address, peer_port, connect_factory, transfer_item)

    async def _host_is_private(self, host: str, port: int) -> bool:
        return await self.dcc_connection_manager._host_is_private(host, port)

    def _send_passive_resume(self, nick: str, filename: str, offset: int, token: int) -> None:
        self.dcc_negotiation._send_passive_resume(nick, filename, offset, token)

    def _get_passive_dcc_timeout(self) -> int:
        return self.dcc_connection_manager._get_passive_dcc_timeout()

    def _get_dcc_ssl_context(self, server: bool) -> ssl.SSLContext:
        return self.dcc_connection_manager._get_dcc_ssl_context(server)

    def _register_transfer(self, filename: str, transfer_item: dict[str, Any], now: float) -> dict[str, Any]:
        return self.dcc_connection_manager._register_transfer(filename, transfer_item, now)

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
        """Initialize a passive DCC connection that listens for the peer."""
        self.dcc_connection_manager.init_passive_dcc_connection(
            nick,
            filename,
            size,
            listen_ip=listen_ip,
            port_range=port_range,
            token=token,
            use_ssl=use_ssl,
            offset=offset,
            file_path=file_path,
        )

    async def _wait_passive_timeout(self, dcc: AioDCCConnection, transfer: dict, timeout: int) -> None:
        await self.dcc_connection_manager._wait_passive_timeout(dcc, transfer, timeout)

    def on_dccmsg(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Delegate DCC message handling to transfer handler."""
        self.transfer_handler.on_dccmsg(cast(AioDCCConnection, connection), event)

    def on_dcc_connect(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle DCC connect event for passive DCC connections."""
        logger.info("DCC connection established from %s", event.source)

    async def _add_md5_check_queue_item(self, transfer: dict) -> None:
        await self.dcc_connection_manager._add_md5_check_queue_item(transfer)

    async def _add_extract_queue_item(self, transfer: dict) -> None:
        await self.dcc_connection_manager._add_extract_queue_item(transfer)

    def on_dcc_disconnect(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Delegate DCC disconnect handling to transfer handler."""
        self.transfer_handler.on_dcc_disconnect(cast(AioDCCConnection, connection), event)

    def on_privnotice(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle a NOTICE message."""
        self.xdcc_message_handlers.on_privnotice(connection, event)

    def _maybe_handle_nickserv_auth(self, sender: str | None, message: str | None) -> bool:
        return self.xdcc_message_handlers._maybe_handle_nickserv_auth(sender, message)

    def _handle_md5_completion(self, sender: str, message: str) -> None:
        self.xdcc_message_handlers._handle_md5_completion(sender, message)

    def _handle_pack_announcement(self, sender: str, message: str) -> None:
        self.xdcc_message_handlers._handle_pack_announcement(sender, message)

    def _handle_send_denied(self, sender: str, message: str) -> None:
        self.xdcc_message_handlers._handle_send_denied(sender, message)

    def on_privmsg(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle a PRIVMSG message."""
        self.xdcc_message_handlers.on_privmsg(connection, event)

    def _find_idle_channels(self, now: float, channel_idle_timeout: int) -> list[str]:
        """Return joined channels whose activity timestamps are older than the timeout."""
        idle_channels = []
        for channel, last_active in self.joined_channels.items():
            # A non-numeric timestamp is corrupt; treat the channel as idle.
            if not isinstance(last_active, (int, float)) or now - last_active > channel_idle_timeout:
                idle_channels.append(channel)
        return idle_channels

    async def _cleanup_idle_channels(self, now: float, channel_idle_timeout: int) -> None:
        """Part or forget idle channels while protecting configured and active-transfer channels."""
        if not channel_idle_timeout:
            return

        # Find idle channels
        idle_channels = self._find_idle_channels(now, channel_idle_timeout)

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

    def _cleanup_resume_queue(self, now: float, resume_timeout: int) -> None:
        """Remove expired active-DCC resume requests."""
        for nick, resume_queue in self.resume_queue.items():
            for resume_item in list(resume_queue):
                requested_time = resume_item[-1]
                if not isinstance(requested_time, (int, float)) or now - requested_time > resume_timeout:
                    resume_queue.remove(resume_item)
                    self.dcc_negotiation.fail_resume_request(nick, resume_item, resume_timeout, now)

    def _cleanup_passive_resume_queue(self, now: float, resume_timeout: int) -> None:
        """Remove expired passive-DCC resume requests."""
        # Passive resume queue should stay around at least as long as the listener timeout.
        passive_timeout = max(resume_timeout, self._get_passive_dcc_timeout())
        for key, resume in list(self.passive_resume_queue.items()):
            requested_time = resume.get("requested_time")
            if not isinstance(requested_time, (int, float)) or now - requested_time > passive_timeout:
                del self.passive_resume_queue[key]
                nick = key[0] if isinstance(key, tuple) and key else ""
                self.dcc_negotiation.fail_passive_resume_request(nick, resume, passive_timeout, now)

    async def cleanup(self, channel_idle_timeout: int, resume_timeout: int) -> None:
        """Clean up idle channels and resume queues.

        This method checks for idle channels and resume queues and cleans them up.
        It will part idle channels and remove old resume requests.

        Args:
            channel_idle_timeout (int): The timeout for idle channels.
            resume_timeout (int): The timeout for resume queue.

        """
        now = time.time()
        await self._cleanup_idle_channels(now, channel_idle_timeout)
        self._cleanup_resume_queue(now, resume_timeout)
        self._cleanup_passive_resume_queue(now, resume_timeout)
