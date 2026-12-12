import asyncio
import datetime
import hashlib
import hmac
import json
import logging
import re
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp_apispec import docs, request_schema, response_schema, setup_aiohttp_apispec, validation_middleware
from marshmallow import Schema, fields, validate

from dccbot.command_pipeline import NICK_RE
from dccbot.manager import IRCBotManager, cleanup_background_tasks, start_background_tasks
from dccbot.transfers import ensure_transfer_defaults, transfer_speeds

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
WS_COMMAND_HELP = {
    "help": {
        "usage": "/help [command]",
        "example": "/help msg",
        "description": "Show available websocket commands or detailed help for one command.",
    },
    "join": {
        "usage": "/join <server> <channel> [<channel> ...]",
        "example": "/join irc.example.net #movies #tv",
        "description": "Join one or more channels on a server.",
    },
    "part": {
        "usage": "/part <server> <channel> [<channel> ...]",
        "example": "/part irc.example.net #movies",
        "description": "Part one or more channels on a server.",
    },
    "msg": {
        "usage": "/msg <server> <target> <message>",
        "example": "/msg irc.example.net NickServ IDENTIFY hunter2",
        "description": "Send a message to a user or channel target.",
    },
    "msgjoin": {
        "usage": "/msgjoin <server> <channel> <target> <message>",
        "example": "/msgjoin irc.example.net #movies SomeBot xdcc send #1",
        "description": "Join a channel context and send a message to a target.",
    },
    "info": {
        "usage": "/info",
        "example": "/info",
        "description": "Request the latest transfer snapshot.",
    },
    "queue": {
        "usage": "/queue",
        "example": "/queue",
        "description": "List queued xdcc send requests, per server and target bot.",
    },
    "cancelqueue": {
        "usage": "/cancelqueue <server> <target> [index-or-message]",
        "example": "/cancelqueue irc.example.net SomeBot 2",
        "description": "Cancel queued xdcc send requests for a target bot. With no third "
        "argument, cancels everything queued for it; otherwise cancels a single item, "
        "matched by its 1-based position in the queue or by a substring of its message.",
    },
    "nick": {
        "usage": "/nick <server> <newnick>",
        "example": "/nick irc.example.net dccbot2",
        "description": "Change the bot's nickname on a server.",
    },
}


class CancelTransferRequestSchema(Schema):
    """Schema for the /cancel endpoint."""

    server = fields.Str(required=True, validate=validate.Length(min=1), metadata={"description": "IRC server address"})
    nick = fields.Str(required=True, validate=validate.Length(min=1), metadata={"description": "Sender nickname (the user sending the file)"})
    filename = fields.Str(required=True, validate=validate.Length(min=1), metadata={"description": "Filename of the transfer to cancel"})


class JoinRequestSchema(Schema):
    """Schema for the /join endpoint."""

    server = fields.Str(
        required=True,
        validate=validate.Length(min=1),
        metadata={
            "description": "IRC server address",
        },
    )
    channel = fields.Str(
        required=False,
        validate=validate.Length(min=1),
        metadata={
            "description": "Channel to join",
        },
    )
    channels = fields.List(
        fields.Str(validate=validate.Length(min=1)),
        required=False,
        metadata={
            "description": "List of channels to join",
        },
    )


class PartRequestSchema(Schema):
    """Schema for the /part endpoint."""

    server = fields.Str(
        required=True,
        validate=validate.Length(min=1),
        metadata={
            "description": "IRC server address",
        },
    )
    channel = fields.Str(
        required=False,
        validate=validate.Length(min=1),
        metadata={
            "description": "Channel to part",
        },
    )
    channels = fields.List(
        fields.Str(validate=validate.Length(min=1)),
        required=False,
        metadata={
            "description": "List of channels to join",
        },
    )
    reason = fields.Str(
        required=False,
        validate=validate.Length(min=1),
        metadata={
            "description": "Reason for parting the channel",
        },
    )


class NickRequestSchema(Schema):
    """Schema for the /nick endpoint."""

    server = fields.Str(
        required=True,
        validate=validate.Length(min=1),
        metadata={
            "description": "IRC server address",
        },
    )
    nick = fields.Str(
        required=True,
        validate=validate.Length(min=1),
        metadata={
            "description": "New nickname",
        },
    )


class MsgRequestSchema(Schema):
    """Schema for the /msg endpoint."""

    server = fields.Str(
        required=True,
        validate=validate.Length(min=1),
        metadata={
            "description": "IRC server address",
        },
    )
    user = fields.Str(
        required=True,
        validate=validate.Length(min=1),
        metadata={
            "description": "User to send the message to",
        },
    )
    message = fields.Str(
        required=True,
        validate=validate.Length(min=1),
        metadata={
            "description": "Message to send",
        },
    )
    channel = fields.Str(
        required=False,
        validate=validate.Length(min=1),
        metadata={
            "description": "Channel to send the message to",
        },
    )
    channels = fields.List(
        fields.Str(validate=validate.Length(min=1)),
        required=False,
        metadata={
            "description": "List of channels to send the message to",
        },
    )


class ChannelInfo(Schema):
    """Schema for the /info endpoint."""

    name = fields.Str()
    last_active = fields.DateTime()


class NetworkInfo(Schema):
    """Schema for the /info endpoint."""

    server = fields.Str()
    nickname = fields.Str()
    channels = fields.List(
        fields.Nested(ChannelInfo),
    )


class TransferInfo(Schema):
    """Schema for the /info endpoint."""

    server = fields.Str()
    filename = fields.Str()
    nick = fields.Str()
    host = fields.Str()
    size = fields.Int()
    received = fields.Int()
    speed = fields.Float()
    speed_avg = fields.Float()
    md5 = fields.Str(
        allow_none=True,
    )
    file_md5 = fields.Str(
        allow_none=True,
    )
    extract_status = fields.Str(
        allow_none=True,
        validate=validate.OneOf(["in_progress", "completed", "failed"]),
    )
    extracted_files = fields.List(
        fields.Str(),
        allow_none=True,
    )
    extract_error = fields.Str(
        allow_none=True,
    )
    status = fields.Str(
        validate=validate.OneOf(["started", "in_progress", "completed", "failed", "error", "cancelled"]),
    )
    error = fields.Str(
        allow_none=True,
    )
    resumed = fields.Bool()
    connected = fields.Bool()


class QueueItemInfo(Schema):
    """Schema for the /info endpoint."""

    message = fields.Str()
    channels = fields.List(
        fields.Str(),
        allow_none=True,
    )
    queued_at = fields.Float()


class QueueInfo(Schema):
    """Schema for the /info endpoint."""

    server = fields.Str()
    target = fields.Str()
    items = fields.List(
        fields.Nested(QueueItemInfo),
    )


class InfoResponseSchema(Schema):
    """Response Schema for the /info endpoint."""

    networks = fields.List(
        fields.Nested(NetworkInfo),
    )
    transfers = fields.List(
        fields.Nested(TransferInfo),
    )
    queues = fields.List(
        fields.Nested(QueueInfo),
    )


class DefaultResponseSchema(Schema):
    """Default Response Schema."""

    message = fields.Str()
    status = fields.Str()


# Custom logging handler to send logs to WebSocket clients
class WebSocketLogHandler(logging.Handler):
    """Custom logging handler to send logs to connected WebSocket clients.

    Attributes:
        websockets (Set[web.WebSocketResponse]): Set of WebSocket
            connections to send log entries to.

    """

    websockets: set[web.WebSocketResponse]
    event_loop: asyncio.AbstractEventLoop | None

    def __init__(self, websockets: set[web.WebSocketResponse]) -> None:
        """Initialize a WebSocketLogHandler.

        Args:
            websockets (Set[web.WebSocketResponse]): Set of WebSocket
                connections to send log entries to.

        """
        super().__init__()
        self.websockets = websockets
        self.event_loop = None

    def set_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Set the event loop used to dispatch websocket sends."""
        self.event_loop = loop

    def emit(self, record: logging.LogRecord) -> None:
        """Send a log entry to connected WebSocket clients.

        Args:
            record (logging.LogRecord): The log record to send.

        """
        targets = []
        for ws in list(self.websockets):
            if ws.closed:
                self.websockets.discard(ws)
            else:
                targets.append(ws)
        if not targets:
            return

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        event_loop = self.event_loop
        in_event_loop = running_loop is not None and running_loop is event_loop

        log_entry = {
            "type": "log",
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "level": record.levelname,
            "message": self.format(record),
        }
        payload = json.dumps(log_entry)
        if in_event_loop:
            for ws in targets:
                send_task = asyncio.create_task(ws.send_str(payload))
                # Consume send failures so they are not logged as unretrieved.
                send_task.add_done_callback(lambda t: t.cancelled() or t.exception())
        elif event_loop is not None and event_loop.is_running():
            for ws in targets:
                asyncio.run_coroutine_threadsafe(ws.send_str(payload), event_loop)


class IRCBotAPI:
    """Main class for the IRC bot API."""

    def __init__(self, config_file: str, bot_manager: IRCBotManager | None = None) -> None:
        """Initialize an IRCBotAPI object.

        Args:
            config_file (str): The path to the JSON configuration file.
            bot_manager (IRCBotManager | None, optional): The bot manager to use.
                Defaults to None.

        """
        self.app = web.Application()
        self.app.middlewares.append(validation_middleware)
        self.bot_manager = bot_manager or IRCBotManager(config_file)
        manager_config = getattr(self.bot_manager, "config", {})
        http_config = manager_config.get("http", {}) if isinstance(manager_config, dict) else {}
        configured_token = http_config.get("auth_token") if isinstance(http_config, dict) else None
        self.auth_token = configured_token if isinstance(configured_token, str) and configured_token else None
        self.app["bot_manager"] = self.bot_manager
        self.app.on_startup.append(start_background_tasks)
        self.app.on_cleanup.append(cleanup_background_tasks)
        self.websockets = set()
        self._broadcast_state: dict[str, dict[web.WebSocketResponse, bytes]] = {"transfers": {}, "queues": {}}
        self.static_dir = STATIC_DIR
        self.transfer_broadcast_task: asyncio.Task | None = None
        self.ws_log_handler = WebSocketLogHandler(self.websockets)
        self.setup_routes()
        self.setup_apispec()

        self.ws_log_handler.setFormatter(logging.Formatter("%(message)s"))

        logging.getLogger("dccbot").addHandler(self.ws_log_handler)
        self.app.on_startup.append(self.start_transfer_broadcast)
        self.app.on_cleanup.append(self.stop_transfer_broadcast)
        self.app.on_startup.append(self.capture_event_loop)

    def _token_matches(self, candidate: str | None) -> bool:
        """Return True when candidate matches the configured API token."""
        if self.auth_token is None or candidate is None:
            return False
        return hmac.compare_digest(candidate.encode("utf-8"), self.auth_token.encode("utf-8"))

    def _is_http_authorized(self, request: web.Request) -> bool:
        """Check optional Bearer authentication for an HTTP request."""
        if self.auth_token is None:
            return True
        authorization = request.headers.get("Authorization", "")
        parts = authorization.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return False
        return self._token_matches(parts[1].strip())

    @staticmethod
    def _unauthorized_response() -> web.Response:
        """Return a JSON 401 response for missing or invalid API credentials."""
        return web.json_response(
            {"status": "error", "message": "Authentication required."},
            status=401,
            headers={"WWW-Authenticate": 'Bearer realm="dccbot"'},
        )

    async def _try_websocket_auth(self, ws: web.WebSocketResponse, data: str) -> bool:
        """Validate a first-message websocket authentication payload."""
        try:
            payload = json.loads(data)
        except (TypeError, json.JSONDecodeError):
            payload = None

        token = payload.get("token") if isinstance(payload, dict) and payload.get("type") == "auth" else None
        if isinstance(token, str) and self._token_matches(token):
            return True

        await ws.send_json({"type": "auth_error", "message": "Invalid or missing API token."})
        return False

    async def capture_event_loop(self, app: web.Application) -> None:
        """Capture the running loop so logging can dispatch safely from any thread."""
        self.ws_log_handler.set_event_loop(asyncio.get_running_loop())

    async def start_transfer_broadcast(self, app: web.Application) -> None:
        """Start periodic transfer snapshots over WebSocket."""
        if not self.transfer_broadcast_task:
            self.transfer_broadcast_task = asyncio.create_task(self.broadcast_transfers())

    async def stop_transfer_broadcast(self, app: web.Application) -> None:
        """Stop periodic transfer snapshots over WebSocket."""
        if self.transfer_broadcast_task:
            self.transfer_broadcast_task.cancel()
            try:
                await self.transfer_broadcast_task
            except asyncio.CancelledError:
                pass
            self.transfer_broadcast_task = None

    async def broadcast_transfers(self) -> None:
        """Broadcast current transfer and send-queue status to all websocket clients."""
        try:
            while True:
                try:
                    await self._broadcast_transfers_to_clients()
                except Exception:
                    logger.exception("Error broadcasting transfer snapshot")
                try:
                    await self._broadcast_queues_to_clients()
                except Exception:
                    logger.exception("Error broadcasting queue snapshot")
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            pass

    def _discard_websocket(self, ws: web.WebSocketResponse) -> None:
        """Drop a websocket and its per-client broadcast state."""
        self.websockets.discard(ws)
        for state in self._broadcast_state.values():
            state.pop(ws, None)

    @staticmethod
    def _snapshot_fingerprint(message: str) -> bytes:
        """Return the dedupe fingerprint for a serialized snapshot."""
        return hashlib.blake2b(message.encode(), digest_size=16).digest()

    async def _broadcast_message(self, message: str, state_key: str | None = None) -> None:
        """Send a serialized message to open clients, optionally skipping repeats."""
        if not self.websockets:
            return

        state = self._broadcast_state.get(state_key) if state_key is not None else None
        fingerprint = None
        if state is not None:
            fingerprint = self._snapshot_fingerprint(message)
        for ws in list(self.websockets):
            if ws.closed:
                self._discard_websocket(ws)
                continue
            if state is not None and state.get(ws) == fingerprint:
                continue
            try:
                await ws.send_str(message)
            except ConnectionError:
                self._discard_websocket(ws)
            else:
                if state is not None and fingerprint is not None:
                    state[ws] = fingerprint

    async def _broadcast_json(self, payload: dict[str, Any]) -> None:
        """Send a JSON payload to all open WebSocket clients."""
        await self._broadcast_message(json.dumps(payload))

    async def _broadcast_snapshot(self, payload: dict[str, Any], state_key: str) -> None:
        """Broadcast a snapshot only to clients that have not seen this version."""
        await self._broadcast_message(json.dumps(payload), state_key)

    async def _broadcast_transfers_to_clients(self) -> None:
        """Broadcast the current transfer snapshot to all WebSocket clients."""
        if not self.websockets:
            return
        transfers = self._build_transfer_snapshot()
        await self._broadcast_snapshot({"type": "transfers", "transfers": transfers}, "transfers")

    async def _broadcast_queues_to_clients(self) -> None:
        """Broadcast the current send-queue snapshot to all WebSocket clients."""
        if not self.websockets:
            return
        await self._broadcast_snapshot({"type": "queues", "queues": self._build_queue_snapshot()}, "queues")

    def _build_transfer_snapshot(self) -> list[dict[str, object]]:
        """Collect current transfer information."""
        snapshot: list[dict[str, object]] = []
        now = time.time()
        transfers_data = getattr(self.bot_manager, "transfers", {})
        if not isinstance(transfers_data, Mapping):
            transfers_data = {}

        for filename, transfers in transfers_data.items():
            if not isinstance(transfers, list):
                continue
            for transfer in transfers:
                try:
                    ensure_transfer_defaults(filename, transfer, now=now)
                    speed, speed_avg = transfer_speeds(transfer, now)
                except Exception:
                    logger.exception("Skipping malformed transfer record for %s", filename)
                    continue

                peer_address = transfer.get("peer_address")
                peer_port = transfer.get("peer_port")
                host = ""
                if peer_address and peer_port is not None:
                    host = f"{peer_address}:{peer_port}"

                snapshot.append({
                    "server": transfer["server"],
                    "filename": filename,
                    "nick": transfer["nick"],
                    "host": host,
                    "size": transfer["size"],
                    "received": transfer["bytes_received"] + transfer["offset"],
                    "speed": round(speed, 2),
                    "speed_avg": round(speed_avg, 2),
                    "md5": transfer.get("md5"),
                    "file_md5": transfer.get("file_md5"),
                    "extract_status": transfer.get("extract_status"),
                    "extracted_files": transfer.get("extracted_files"),
                    "extract_error": transfer.get("extract_error"),
                    "status": transfer.get("status"),
                    "error": transfer.get("error"),
                    "resumed": transfer.get("offset", 0) > 0,
                    "connected": transfer.get("connected"),
                })
        return snapshot

    def _build_queue_snapshot(self) -> list[dict[str, object]]:
        """Collect pending send-queue items for every connected server, one entry per target bot."""
        snapshot: list[dict[str, object]] = []
        bots = getattr(self.bot_manager, "bots", {})
        if not isinstance(bots, Mapping):
            return snapshot
        for server, bot in bots.items():
            for target, items in bot.queue_snapshot().items():
                snapshot.append({"server": server, "target": target, "items": items})
        return snapshot

    def _build_info_payload(self) -> dict[str, object]:
        """Build the payload returned by the /info endpoint."""
        response = {
            "networks": [],
            "transfers": self._build_transfer_snapshot(),
            "queues": self._build_queue_snapshot(),
        }
        for server, bot in self.bot_manager.bots.items():
            network_info = {"server": server, "nickname": bot.nick, "channels": []}

            for channel, last_active in bot.joined_channels.items():
                network_info["channels"].append({
                    "name": channel,
                    "last_active": datetime.datetime.fromtimestamp(last_active).isoformat(),
                })

            response["networks"].append(network_info)
        return response

    async def _send_snapshot_to_client(self, ws: web.WebSocketResponse, payload: dict[str, Any], state_key: str) -> None:
        """Send a snapshot to one client and remember which version it received."""
        message = json.dumps(payload)
        await ws.send_str(message)
        if ws in self.websockets:
            self._broadcast_state[state_key][ws] = self._snapshot_fingerprint(message)

    async def _send_transfer_snapshot(self, ws: web.WebSocketResponse) -> None:
        """Send the latest transfer snapshot to a single websocket client."""
        transfers = self._build_transfer_snapshot()
        await self._send_snapshot_to_client(ws, {"type": "transfers", "transfers": transfers}, "transfers")

    @staticmethod
    def _build_ws_help_message(command: str | None = None) -> str:
        """Build websocket help output for all commands or a specific one."""
        if command is None:
            lines = ["Available websocket commands:"]
            for command_help in WS_COMMAND_HELP.values():
                lines.append(f"- {command_help['usage']}")
            lines.append("Use /help <command> for details.")
            return "\n".join(lines)

        command = command.lower()
        command_help = WS_COMMAND_HELP.get(command)
        if not command_help:
            return f"Unknown command: {command}"

        return "\n".join([
            f"Command: /{command}",
            f"Usage: {command_help['usage']}",
            f"Description: {command_help['description']}",
            f"Example: {command_help['example']}",
        ])

    async def _queue_channel_command(
        self,
        server: str,
        command: str,
        channels: list[str],
        reason: str | None = None,
        include_reason: bool = False,
    ) -> None:
        """Queue a join or part command on the bot for the given server."""
        bot = await self.bot_manager.get_bot(server)
        payload: dict[str, Any] = {"command": command, "channels": channels}
        if include_reason or reason is not None:
            payload["reason"] = reason
        await bot.queue_command(payload)

    async def _queue_send_command(
        self,
        server: str,
        user: str,
        message: str,
        channels: list[str] | None = None,
    ) -> None:
        """Queue a send command directly onto the bot's per-nick send queue.

        Bypasses `command_queue`/`process_command_queue()`, which are reserved for
        `join`/`part`, so throttled sends never block behind (or get blocked by) them.
        """
        bot = await self.bot_manager.get_bot(server)
        payload: dict[str, Any] = {"user": user, "message": message}
        if channels is not None:
            payload["channels"] = channels
        await bot.queue_send(payload)

    async def _ws_help(self, args: list[str], ws: web.WebSocketResponse) -> None:
        """Handle the /help websocket command."""
        command_name = args[0].lower() if args else None
        msg = self._build_ws_help_message(command_name)
        await ws.send_json({"status": "ok", "message": msg})

    async def _ws_part(self, args: list[str], ws: web.WebSocketResponse) -> None:
        """Handle the /part websocket command."""
        if len(args) < 2:
            raise RuntimeError("Not enough arguments")
        server = args.pop(0)
        await self._queue_channel_command(server, "part", self._clean_channel_list(args))

    async def _ws_join(self, args: list[str], ws: web.WebSocketResponse) -> None:
        """Handle the /join websocket command."""
        if len(args) < 2:
            raise RuntimeError("Not enough arguments")
        server = args.pop(0)
        await self._queue_channel_command(server, "join", self._clean_channel_list(args))

    async def _ws_msg(self, args: list[str], ws: web.WebSocketResponse) -> None:
        """Handle the /msg websocket command."""
        if len(args) < 3:
            raise RuntimeError("Not enough arguments")
        server = args.pop(0)
        target = args.pop(0).lower().strip()
        await self._queue_send_command(server, target, " ".join(args))

    async def _ws_msgjoin(self, args: list[str], ws: web.WebSocketResponse) -> None:
        """Handle the /msgjoin websocket command."""
        if len(args) < 4:
            raise RuntimeError("Not enough arguments")
        server = args.pop(0)
        channels = self._clean_channel_list([args.pop(0)])
        if not channels:
            raise RuntimeError("Invalid channel")
        target = args.pop(0).lower().strip()
        await self._queue_send_command(server, target, " ".join(args), channels=[channels[0]])

    async def _ws_nick(self, args: list[str], ws: web.WebSocketResponse) -> None:
        """Handle the /nick websocket command."""
        if len(args) < 2:
            raise RuntimeError("Not enough arguments")
        server = args.pop(0)
        new_nick = args.pop(0).strip()
        if not NICK_RE.match(new_nick):
            raise RuntimeError(f"Invalid nickname: {new_nick}")
        # Like /cancelqueue: only makes sense on an existing bot - get_bot()
        # would spin up a fresh connection for a mistyped server just to rename it.
        bot = self.bot_manager.bots.get(server.lower())
        if bot is None:
            raise RuntimeError(f"Not connected to server: {server}")
        await bot.queue_command({"command": "nick", "nick": new_nick})
        await ws.send_json({"status": "ok", "message": f"Requested nick change to {new_nick} on {server}."})

    async def _ws_info(self, args: list[str], ws: web.WebSocketResponse) -> None:
        """Handle the /info websocket command."""
        await self._send_transfer_snapshot(ws)

    async def _ws_queue(self, args: list[str], ws: web.WebSocketResponse) -> None:
        """Handle the /queue websocket command."""
        await self._send_snapshot_to_client(ws, {"type": "queues", "queues": self._build_queue_snapshot()}, "queues")

    async def _ws_cancelqueue(self, args: list[str], ws: web.WebSocketResponse) -> None:
        """Handle the /cancelqueue websocket command."""
        if len(args) < 2:
            raise RuntimeError("Not enough arguments")
        server = args.pop(0)
        target = args.pop(0).lower().strip()
        selector = " ".join(args) if args else None
        # Look up the bot directly instead of get_bot(), which would open a new
        # connection for a mistyped or disconnected server just to cancel nothing.
        bot = self.bot_manager.bots.get(server.lower())
        if bot is None:
            raise RuntimeError(f"Not connected to server: {server}")
        cancelled = bot.cancel_queued_send(target, selector)
        if not cancelled:
            raise RuntimeError(f"No matching queued send found for {target}")
        await ws.send_json({"status": "ok", "message": f"Cancelled {len(cancelled)} queued send(s) for {target}."})

    async def handle_ws_command(self, command: str | None, args: list[str], ws: web.WebSocketResponse) -> None:
        """Handle a WebSocket command.

        Args:
            command (str): The command to handle.
            args (List[str]): The arguments for the command.
            ws (ClientWebSocketResponse): The WebSocket connection to send the
                response to.

        """
        try:
            if command is not None:
                command = command.lower()
            logger.info("Received command from client: %s %s", command, args)

            handlers = {
                "help": self._ws_help,
                "part": self._ws_part,
                "join": self._ws_join,
                "msg": self._ws_msg,
                "msgjoin": self._ws_msgjoin,
                "info": self._ws_info,
                "queue": self._ws_queue,
                "cancelqueue": self._ws_cancelqueue,
                "nick": self._ws_nick,
            }
            handler = handlers.get(command or "")
            if handler is None:
                raise RuntimeError(f"Unknown command: {command}")
            await handler(args, ws)
        except RuntimeError as e:
            logger.error(str(e), exc_info=True)
            await ws.send_json({"status": "error", "message": str(e)})
        except Exception:
            logger.exception("Error handling WebSocket command")
            await ws.send_json({"status": "error", "message": "Internal server error"})

    # WebSocket handler
    async def websocket_handler(self, request: web.Request) -> web.WebSocketResponse:
        """Handle a WebSocket connection.

        Establish a WebSocket connection and add it to the set of open connections.
        When a message is received from the client, log it. When the connection is
        closed (either by the client or due to an error), remove the connection from
        the set and log the event.

        Returns:
            web.WebSocketResponse: The WebSocket response object.

        """
        # heartbeat=10 sends a WebSocket ping every 10 seconds
        ws = web.WebSocketResponse(heartbeat=10)
        await ws.prepare(request)

        authenticated = self._is_http_authorized(request)
        auth_timeout: asyncio.TimerHandle | None = None
        auth_attempts = 0
        if authenticated:
            self.websockets.add(ws)
        else:
            await ws.send_json({"type": "auth_required", "message": "Authentication required."})

            async def close_if_still_unauthenticated() -> None:
                if not authenticated:
                    await ws.close(code=1008, message=b"authentication required")

            def close_unauthenticated() -> None:
                asyncio.create_task(close_if_still_unauthenticated())

            auth_timeout = asyncio.get_running_loop().call_later(10, close_unauthenticated)

        try:
            async for msg in ws:
                if msg.type == web.WSMsgType.TEXT:
                    data = msg.data.strip()
                    if not authenticated:
                        if await self._try_websocket_auth(ws, data):
                            authenticated = True
                            if auth_timeout is not None:
                                auth_timeout.cancel()
                                auth_timeout = None
                            self.websockets.add(ws)
                            await ws.send_json({"type": "auth_ok", "message": "Authenticated."})
                            await self._send_transfer_snapshot(ws)
                        else:
                            auth_attempts += 1
                            if auth_attempts >= 5:
                                await ws.close(code=1008, message=b"too many authentication failures")
                                break
                        continue
                    try:
                        payload = json.loads(data)
                    except (TypeError, json.JSONDecodeError):
                        payload = None
                    if isinstance(payload, dict) and payload.get("type") == "auth":
                        await ws.send_json({"type": "auth_ok", "message": "Authentication not required."})
                        continue
                    if data.startswith("/"):  # Check if it's a command
                        parts = data.split()
                        command = parts[0][1:]  # Remove the leading '/'
                        args = parts[1:] if len(parts) > 1 else []
                        await self.handle_ws_command(command, args, ws)
                    else:
                        logging.info("Received message from client: %s", data)
                elif msg.type == web.WSMsgType.PONG:
                    logging.debug("Received pong from client")
                elif msg.type == web.WSMsgType.ERROR:
                    logging.error("WebSocket connection closed with exception: %s", ws.exception())
                    break
        finally:
            if auth_timeout is not None:
                auth_timeout.cancel()
            # Remove the WebSocket connection when it's closed
            self._discard_websocket(ws)

        return ws

    def _read_html_file(self, filename: str) -> web.Response:
        """Serve an HTML file from the static directory, or raise 404."""
        fullpath = (self.static_dir / filename).resolve()
        if not fullpath.is_relative_to(self.static_dir.resolve()) or not fullpath.is_file():
            raise web.HTTPNotFound()

        with open(fullpath, encoding="utf-8") as f:
            return web.Response(text=f.read(), content_type="text/html")

    async def _return_index_html(self, request: web.Request) -> web.Response:
        """Serve the merged UI index page."""
        del request
        return self._read_html_file("index.html")

    def setup_routes(self) -> None:
        """Set up routes for the aiohttp application."""
        self.app.router.add_post("/join", self.join)
        self.app.router.add_post("/part", self.part)
        self.app.router.add_post("/nick", self.nick)
        self.app.router.add_post("/msg", self.msg)
        self.app.router.add_post("/shutdown", self.shutdown)
        self.app.router.add_post("/cancel", self.cancel)
        self.app.router.add_get("/info", self.info)
        self.app.router.add_get("/ws", self.websocket_handler)
        self.app.router.add_get("/", self._return_index_html)
        self.app.router.add_get("/index.html", self._return_index_html)
        self.app.router.add_static("/static/", path=str(self.static_dir))

    def setup_apispec(self) -> None:
        """Configure aiohttp-apispec for API documentation."""
        setup_aiohttp_apispec(
            app=self.app,
            title="IRC Bot API",
            version="1.0.0",
            swagger_path="/swagger",  # URL for Swagger UI
            static_path="/static/swagger",  # Path for Swagger static files
        )

    @staticmethod
    def _clean_channel_list(l: list[str]) -> list[str]:
        """Normalize channel names by stripping, lowercasing, and prefixing '#'."""
        cleaned_channels: list[str] = []
        for channel in l:
            if not channel:
                continue
            normalized = channel.lower().strip()
            if not normalized:
                continue
            if not normalized.startswith("#"):
                normalized = f"#{normalized}"
            cleaned_channels.append(normalized)
        return cleaned_channels

    @docs(
        tags=["IRC Commands"],
        summary="Join an IRC channel",
        description="Join a specified channel on a given IRC server.",
        responses={
            200: {"description": "Successfully joined the channel"},
            422: {"description": "Invalid request or missing parameters"},
        },
    )
    @request_schema(JoinRequestSchema())
    @response_schema(DefaultResponseSchema(), 200)
    async def join(self, request: web.Request) -> web.Response:
        """Handle a join request."""
        if not self._is_http_authorized(request):
            return self._unauthorized_response()
        try:
            data = request["data"]
            if not data.get("channel") and not data.get("channels"):
                return web.json_response({"json": {"channel": ["Missing data for required field."]}}, status=422)

            await self._queue_channel_command(
                data["server"],
                "join",
                self._clean_channel_list(data.get("channels", [data.get("channel", "")])),
            )
            return web.json_response({"status": "ok"})
        except Exception as e:
            logger.exception("Error in join request")
            return web.json_response({"status": "error", "message": str(e)}, status=400)

    @docs(
        tags=["IRC Commands"],
        summary="Part an IRC channel",
        description="Leave a specified channel on a given IRC server.",
        responses={
            200: {"description": "Successfully left the channel"},
            422: {"description": "Invalid request or missing parameters"},
        },
    )
    @request_schema(PartRequestSchema())
    @response_schema(DefaultResponseSchema(), 200)
    async def part(self, request: web.Request) -> web.Response:
        """Handle a part request."""
        if not self._is_http_authorized(request):
            return self._unauthorized_response()
        try:
            data = request["data"]
            if not data.get("channel") and not data.get("channels"):
                return web.json_response({"json": {"channel": ["Missing data for required field."]}}, status=422)

            await self._queue_channel_command(
                data["server"],
                "part",
                self._clean_channel_list(data.get("channels", [data.get("channel", "")])),
                reason=data.get("reason"),
                include_reason=True,
            )
            return web.json_response({"status": "ok"})
        except Exception as e:
            logger.exception("Error in part request")
            return web.json_response({"status": "error", "message": str(e)}, status=400)

    @docs(
        tags=["IRC Commands"],
        summary="Change the bot's nickname",
        description="Change the bot's nickname on a given IRC server.",
        responses={
            200: {"description": "Nick change queued successfully"},
            422: {"description": "Invalid request or missing parameters"},
        },
    )
    @request_schema(NickRequestSchema())
    @response_schema(DefaultResponseSchema(), 200)
    async def nick(self, request: web.Request) -> web.Response:
        """Handle a nick change request."""
        if not self._is_http_authorized(request):
            return self._unauthorized_response()
        try:
            data = request["data"]
            new_nick = data["nick"].strip()
            if not NICK_RE.match(new_nick):
                return web.json_response({"status": "error", "message": f"Invalid nickname: {new_nick}"}, status=422)

            bot = self.bot_manager.bots.get(data["server"].lower())
            if bot is None:
                return web.json_response({"status": "error", "message": f"Not connected to server: {data['server']}"}, status=400)
            await bot.queue_command({"command": "nick", "nick": new_nick})
            return web.json_response({"status": "ok"})
        except Exception as e:
            logger.exception("Error in nick request")
            return web.json_response({"status": "error", "message": str(e)}, status=400)

    @docs(
        tags=["IRC Commands"],
        summary="Send a message to a user",
        description="Send a message to a specified user on a given IRC server. Messages are queued per target and throttled "
        "(see `send_queue_delay`, `send_queue_cooldown` and `send_queue_max_wait`).",
        responses={
            200: {"description": "Message queued successfully"},
            400: {"description": "Invalid request or missing parameters"},
        },
    )
    @request_schema(MsgRequestSchema())
    @response_schema(DefaultResponseSchema(), 200)
    async def msg(self, request: web.Request) -> web.Response:
        """Handle a message request."""
        if not self._is_http_authorized(request):
            return self._unauthorized_response()
        try:
            data = request["data"]
            if not data.get("user") or not data.get("message"):
                return web.json_response({"status": "error", "message": "Missing user or message"}, status=400)

            channels = data.get("channels")
            if not channels:
                channel = data.get("channel")
                channels = [channel] if channel else []
            channels = self._clean_channel_list(channels)

            # Check if we need to rewrite to ssend
            bot = await self.bot_manager.get_bot(data["server"])
            if (
                data["message"]
                and (
                    any(channel in bot.server_config.get("rewrite_to_ssend", []) for channel in channels)
                    or data["user"].lower().strip() in self.bot_manager.config.get("ssend_map", {})
                )
                and re.match(r"^xdcc (send|batch) ", data["message"], re.I)
            ):
                data["message"] = re.sub(r"^xdcc (send|batch) ", r"xdcc s\1 ", data["message"], flags=re.I)

            await self._queue_send_command(
                data["server"],
                data["user"].lower().strip(),
                data["message"].strip(),
                channels=channels,
            )
            return web.json_response({"status": "ok"})
        except Exception as e:
            logger.exception("Error in msg request")
            return web.json_response({"status": "error", "message": str(e)}, status=400)

    @docs(
        tags=["Server Management"],
        summary="Shutdown the server",
        description="Shutdown the server and disconnect all IRC connections.",
        responses={
            200: {"description": "Server shutdown successfully"},
        },
    )
    @response_schema(DefaultResponseSchema(), 200)
    async def shutdown(self, request: web.Request) -> web.Response:
        """Handle a shutdown request."""
        if not self._is_http_authorized(request):
            return self._unauthorized_response()
        logger.info("Shutting down server...")
        try:
            for bot in self.bot_manager.bots.values():
                await bot.disconnect("Shutting down")
            await request.app.shutdown()
            return web.json_response({"status": "ok"})
        except Exception as e:
            logger.exception("Error in shutdown request")
            return web.json_response({"status": "error", "message": str(e)}, status=400)

    @docs(
        tags=["Server Management"],
        summary="Get server information",
        description="Retrieve information about all connected networks and active transfers.",
        responses={
            200: {"description": "Successfully retrieved server information", "schema": InfoResponseSchema},
            500: {"description": "Internal server error"},
        },
    )
    @response_schema(InfoResponseSchema(), 200)
    async def info(self, request: web.Request) -> web.Response:
        """Handle an information request."""
        if not self._is_http_authorized(request):
            return self._unauthorized_response()
        try:
            response = self._build_info_payload()
            return web.json_response(response)
        except Exception as e:
            logger.exception("Error in info request")
            return web.json_response({"status": "error", "message": str(e)}, status=500)

    @docs(
        tags=["Transfer Management"],
        summary="Cancel a running transfer",
        description="Cancel a running transfer by server and filename.",
        responses={
            200: {"description": "Successfully cancelled the transfer"},
            400: {"description": "Invalid request or error cancelling transfer"},
        },
    )
    @request_schema(CancelTransferRequestSchema())
    @response_schema(DefaultResponseSchema(), 200)
    async def cancel(self, request: web.Request) -> web.Response:
        """Cancel a running transfer by server, nick, and filename."""
        if not self._is_http_authorized(request):
            return self._unauthorized_response()
        try:
            data = request["data"]
            server = data["server"]
            nick = data["nick"]
            filename = data["filename"]
            cancelled = await self.bot_manager.cancel_transfer(server, nick, filename)
            if cancelled:
                return web.json_response({"status": "ok", "message": "Transfer cancelled."})
            return web.json_response({"status": "error", "message": "Transfer not found or not running."}, status=400)
        except Exception as e:
            logger.exception("Error in cancel request")
            return web.json_response({"status": "error", "message": str(e)}, status=400)


def create_app(config_file: str) -> web.Application:
    """Create an aiohttp application with OpenAPI and Swagger UI support.

    Args:
        config_file (str): The path to the JSON configuration file.

    Returns:
        web.Application: The aiohttp application.

    """
    api = IRCBotAPI(config_file)  # pragma: no cover
    return api.app  # pragma: no cover
