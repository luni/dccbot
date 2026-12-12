"""Websocket command dispatch and connection lifecycle handling."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from aiohttp import web

from dccbot.command_pipeline import NICK_RE

if TYPE_CHECKING:
    from dccbot.app import IRCBotAPI

logger = logging.getLogger(__name__)


@dataclass
class _WebSocketAuthState:
    """Mutable authentication state for one websocket connection."""

    authenticated: bool
    attempts: int = 0
    timeout: asyncio.TimerHandle | None = None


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


class WebSocketGateway:
    """Handle websocket commands and connections for an IRCBotAPI instance."""

    def __init__(self, api: IRCBotAPI) -> None:
        """Initialize the gateway with its API compatibility facade."""
        self.api = api

    async def _try_websocket_auth(self, ws: web.WebSocketResponse, data: str) -> bool:
        """Validate a first-message websocket authentication payload."""
        try:
            payload = json.loads(data)
        except (TypeError, json.JSONDecodeError):
            payload = None

        token = payload.get("token") if isinstance(payload, dict) and payload.get("type") == "auth" else None
        if isinstance(token, str) and self.api._token_matches(token):
            return True

        await ws.send_json({"type": "auth_error", "message": "Invalid or missing API token."})
        return False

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

    async def _ws_help(self, args: list[str], ws: web.WebSocketResponse) -> None:
        """Handle the /help websocket command."""
        command_name = args[0].lower() if args else None
        msg = self.api._build_ws_help_message(command_name)
        await ws.send_json({"status": "ok", "message": msg})

    async def _ws_part(self, args: list[str], ws: web.WebSocketResponse) -> None:
        """Handle the /part websocket command."""
        if len(args) < 2:
            raise RuntimeError("Not enough arguments")
        server = args.pop(0)
        await self.api._queue_channel_command(server, "part", self.api._clean_channel_list(args))

    async def _ws_join(self, args: list[str], ws: web.WebSocketResponse) -> None:
        """Handle the /join websocket command."""
        if len(args) < 2:
            raise RuntimeError("Not enough arguments")
        server = args.pop(0)
        await self.api._queue_channel_command(server, "join", self.api._clean_channel_list(args))

    async def _ws_msg(self, args: list[str], ws: web.WebSocketResponse) -> None:
        """Handle the /msg websocket command."""
        if len(args) < 3:
            raise RuntimeError("Not enough arguments")
        server = args.pop(0)
        target = args.pop(0).lower().strip()
        await self.api._queue_send_command(server, target, " ".join(args))

    async def _ws_msgjoin(self, args: list[str], ws: web.WebSocketResponse) -> None:
        """Handle the /msgjoin websocket command."""
        if len(args) < 4:
            raise RuntimeError("Not enough arguments")
        server = args.pop(0)
        channels = self.api._clean_channel_list([args.pop(0)])
        if not channels:
            raise RuntimeError("Invalid channel")
        target = args.pop(0).lower().strip()
        await self.api._queue_send_command(server, target, " ".join(args), channels=[channels[0]])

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
        bot = self.api.bot_manager.bots.get(server.lower())
        if bot is None:
            raise RuntimeError(f"Not connected to server: {server}")
        await bot.queue_command({"command": "nick", "nick": new_nick})
        await ws.send_json({"status": "ok", "message": f"Requested nick change to {new_nick} on {server}."})

    async def _ws_info(self, args: list[str], ws: web.WebSocketResponse) -> None:
        """Handle the /info websocket command."""
        await self.api._send_transfer_snapshot(ws)

    async def _ws_queue(self, args: list[str], ws: web.WebSocketResponse) -> None:
        """Handle the /queue websocket command."""
        await self.api._send_snapshot_to_client(ws, {"type": "queues", "queues": self.api._build_queue_snapshot()}, "queues")

    async def _ws_cancelqueue(self, args: list[str], ws: web.WebSocketResponse) -> None:
        """Handle the /cancelqueue websocket command."""
        if len(args) < 2:
            raise RuntimeError("Not enough arguments")
        server = args.pop(0)
        target = args.pop(0).lower().strip()
        selector = " ".join(args) if args else None
        # Look up the bot directly instead of get_bot(), which would open a new
        # connection for a mistyped or disconnected server just to cancel nothing.
        bot = self.api.bot_manager.bots.get(server.lower())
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
                "help": self.api._ws_help,
                "part": self.api._ws_part,
                "join": self.api._ws_join,
                "msg": self.api._ws_msg,
                "msgjoin": self.api._ws_msgjoin,
                "info": self.api._ws_info,
                "queue": self.api._ws_queue,
                "cancelqueue": self.api._ws_cancelqueue,
                "nick": self.api._ws_nick,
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

    async def _setup_websocket_auth(self, ws: web.WebSocketResponse, request: web.Request) -> _WebSocketAuthState:
        """Initialize websocket authentication state and any required close timeout."""
        state = _WebSocketAuthState(authenticated=self.api._is_http_authorized(request))
        if state.authenticated:
            self.api.websockets.add(ws)
            return state

        await ws.send_json({"type": "auth_required", "message": "Authentication required."})

        async def close_if_still_unauthenticated() -> None:
            if not state.authenticated:
                await ws.close(code=1008, message=b"authentication required")

        def close_unauthenticated() -> None:
            asyncio.create_task(close_if_still_unauthenticated())

        state.timeout = asyncio.get_running_loop().call_later(10, close_unauthenticated)
        return state

    async def _accept_websocket_auth(self, ws: web.WebSocketResponse, state: _WebSocketAuthState) -> None:
        """Mark websocket authentication as successful and send the initial snapshot."""
        state.authenticated = True
        if state.timeout is not None:
            state.timeout.cancel()
            state.timeout = None
        self.api.websockets.add(ws)
        await ws.send_json({"type": "auth_ok", "message": "Authenticated."})
        await self.api._send_transfer_snapshot(ws)

    async def _process_unauthenticated_text(self, ws: web.WebSocketResponse, state: _WebSocketAuthState, data: str) -> bool:
        """Process one auth attempt. Return False when the connection loop should stop."""
        if await self.api._try_websocket_auth(ws, data):
            await self._accept_websocket_auth(ws, state)
            return True

        state.attempts += 1
        if state.attempts >= 5:
            await ws.close(code=1008, message=b"too many authentication failures")
            return False
        return True

    async def _handle_authenticated_text(self, ws: web.WebSocketResponse, data: str) -> None:
        """Process one text frame for an authenticated websocket client."""
        try:
            payload = json.loads(data)
        except (TypeError, json.JSONDecodeError):
            payload = None
        if isinstance(payload, dict) and payload.get("type") == "auth":
            await ws.send_json({"type": "auth_ok", "message": "Authentication not required."})
            return
        if data.startswith("/"):  # Check if it's a command
            parts = data.split()
            command = parts[0][1:]  # Remove the leading '/'
            args = parts[1:] if len(parts) > 1 else []
            await self.api.handle_ws_command(command, args, ws)
        else:
            logging.info("Received message from client: %s", data)

    async def _handle_websocket_text(self, ws: web.WebSocketResponse, state: _WebSocketAuthState, data: str) -> bool:
        """Process one websocket text frame. Return False when the connection loop should stop."""
        if not state.authenticated:
            return await self._process_unauthenticated_text(ws, state, data)
        await self._handle_authenticated_text(ws, data)
        return True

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
        auth_state = await self._setup_websocket_auth(ws, request)

        try:
            async for msg in ws:
                if msg.type == web.WSMsgType.TEXT:
                    if not await self._handle_websocket_text(ws, auth_state, msg.data.strip()):
                        break
                elif msg.type == web.WSMsgType.PONG:
                    logging.debug("Received pong from client")
                elif msg.type == web.WSMsgType.ERROR:
                    logging.error("WebSocket connection closed with exception: %s", ws.exception())
                    break
        finally:
            if auth_state.timeout is not None:
                auth_state.timeout.cancel()
            # Remove the WebSocket connection when it's closed
            self.api._discard_websocket(ws)

        return ws
