import asyncio
import hmac
import json
import logging
import math
import re
from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp_apispec import docs, request_schema, response_schema, setup_aiohttp_apispec, validation_middleware

from dccbot.api_schemas import (
    CancelTransferRequestSchema,
    DefaultResponseSchema,
    EventsResponseSchema,
    InfoResponseSchema,
    JoinRequestSchema,
    MsgRequestSchema,
    NickRequestSchema,
    PartRequestSchema,
)
from dccbot.api_snapshots import build_info_payload, build_queue_snapshot, build_transfer_snapshot
from dccbot.command_pipeline import NICK_RE
from dccbot.event_stream import BufferedEventStream, collapse_snapshots
from dccbot.manager import IRCBotManager, cleanup_background_tasks, start_background_tasks
from dccbot.websocket_broadcast import WebSocketBroadcaster
from dccbot.websocket_gateway import WS_COMMAND_HELP as WS_COMMAND_HELP
from dccbot.websocket_gateway import WebSocketGateway
from dccbot.websocket_log import WebSocketLogHandler

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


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
        self.websocket_broadcaster = WebSocketBroadcaster(self)
        self.websocket_gateway = WebSocketGateway(self)
        self.static_dir = STATIC_DIR
        self.transfer_broadcast_task: asyncio.Task | None = None
        self.event_stream = BufferedEventStream()
        self.ws_log_handler = WebSocketLogHandler(self.websockets, self.event_stream)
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
        return await self.websocket_gateway._try_websocket_auth(ws, data)

    async def capture_event_loop(self, app: web.Application) -> None:
        """Capture the running loop so logging can dispatch safely from any thread."""
        self.ws_log_handler.set_event_loop(asyncio.get_running_loop())
        self.event_stream.set_event_loop(asyncio.get_running_loop())

    async def start_transfer_broadcast(self, app: web.Application) -> None:
        """Start periodic transfer snapshots over WebSocket."""
        self.websocket_broadcaster.start()

    async def stop_transfer_broadcast(self, app: web.Application) -> None:
        """Stop periodic transfer snapshots over WebSocket."""
        await self.websocket_broadcaster.stop()

    async def broadcast_transfers(self) -> None:
        """Broadcast current transfer and send-queue status to all websocket clients."""
        await self.websocket_broadcaster.run()

    def _discard_websocket(self, ws: web.WebSocketResponse) -> None:
        """Drop a websocket and its per-client broadcast state."""
        self.websocket_broadcaster.discard(ws)

    @staticmethod
    def _snapshot_fingerprint(message: str) -> bytes:
        """Return the dedupe fingerprint for a serialized snapshot."""
        return WebSocketBroadcaster.snapshot_fingerprint(message)

    async def _broadcast_message(self, message: str, state_key: str | None = None) -> None:
        """Send a serialized message to open clients, optionally skipping repeats."""
        await self.websocket_broadcaster.broadcast_message(message, state_key)

    async def _broadcast_json(self, payload: dict[str, Any]) -> None:
        """Send a JSON payload to all open WebSocket clients."""
        await self.websocket_broadcaster.broadcast_json(payload)

    async def _broadcast_snapshot(self, payload: dict[str, Any], state_key: str) -> None:
        """Broadcast a snapshot only to clients that have not seen this version."""
        await self.websocket_broadcaster.broadcast_snapshot(payload, state_key)

    async def _broadcast_transfers_to_clients(self) -> None:
        """Broadcast the current transfer snapshot to all WebSocket clients."""
        # No websocket guard: snapshots must still reach the event buffer for
        # /events long-poll clients.
        transfers = self._build_transfer_snapshot()
        await self._broadcast_snapshot({"type": "transfers", "transfers": transfers}, "transfers")

    async def _broadcast_queues_to_clients(self) -> None:
        """Broadcast the current send-queue snapshot to all WebSocket clients."""
        await self._broadcast_snapshot({"type": "queues", "queues": self._build_queue_snapshot()}, "queues")

    def _build_transfer_snapshot(self) -> list[dict[str, object]]:
        """Collect current transfer information."""
        return build_transfer_snapshot(self.bot_manager)

    def _build_queue_snapshot(self) -> list[dict[str, object]]:
        """Collect pending send-queue items for every connected server, one entry per target bot."""
        return build_queue_snapshot(self.bot_manager)

    def _build_info_payload(self) -> dict[str, object]:
        """Build the payload returned by the /info endpoint."""
        return build_info_payload(self.bot_manager, self._build_transfer_snapshot(), self._build_queue_snapshot())

    async def _send_snapshot_to_client(self, ws: web.WebSocketResponse, payload: dict[str, Any], state_key: str) -> None:
        """Send a snapshot to one client and remember which version it received."""
        await self.websocket_broadcaster.send_snapshot_to_client(ws, payload, state_key)

    async def _send_transfer_snapshot(self, ws: web.WebSocketResponse) -> None:
        """Send the latest transfer snapshot to a single websocket client."""
        transfers = self._build_transfer_snapshot()
        await self._send_snapshot_to_client(ws, {"type": "transfers", "transfers": transfers}, "transfers")

    @staticmethod
    def _build_ws_help_message(command: str | None = None) -> str:
        return WebSocketGateway._build_ws_help_message(command)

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
        await self.websocket_gateway._ws_help(args, ws)

    async def _ws_part(self, args: list[str], ws: web.WebSocketResponse) -> None:
        await self.websocket_gateway._ws_part(args, ws)

    async def _ws_join(self, args: list[str], ws: web.WebSocketResponse) -> None:
        await self.websocket_gateway._ws_join(args, ws)

    async def _ws_msg(self, args: list[str], ws: web.WebSocketResponse) -> None:
        await self.websocket_gateway._ws_msg(args, ws)

    async def _ws_msgjoin(self, args: list[str], ws: web.WebSocketResponse) -> None:
        await self.websocket_gateway._ws_msgjoin(args, ws)

    async def _ws_nick(self, args: list[str], ws: web.WebSocketResponse) -> None:
        await self.websocket_gateway._ws_nick(args, ws)

    async def _ws_info(self, args: list[str], ws: web.WebSocketResponse) -> None:
        await self.websocket_gateway._ws_info(args, ws)

    async def _ws_queue(self, args: list[str], ws: web.WebSocketResponse) -> None:
        await self.websocket_gateway._ws_queue(args, ws)

    async def _ws_cancelqueue(self, args: list[str], ws: web.WebSocketResponse) -> None:
        await self.websocket_gateway._ws_cancelqueue(args, ws)

    async def handle_ws_command(self, command: str | None, args: list[str], ws: web.WebSocketResponse) -> None:
        """Handle a WebSocket command."""
        await self.websocket_gateway.handle_ws_command(command, args, ws)

    async def websocket_handler(self, request: web.Request) -> web.WebSocketResponse:
        """Handle a WebSocket connection."""
        return await self.websocket_gateway.websocket_handler(request)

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
        self.app.router.add_get("/events", self.events)
        self.app.router.add_get("/events/stream", self.events_stream)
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
        tags=["Server Management"],
        summary="Long-poll the broadcast event stream",
        description="Return buffered events (log entries, transfer and queue snapshots - the same payloads the "
        "websocket broadcasts) with seq greater than `since`. When no events are pending, the request waits up to "
        "`timeout` seconds (default 30, max 60). With `since=0`, the current transfer and queue snapshots are "
        "appended so a fresh client gets full state in one response.",
        responses={
            200: {"description": "Successfully retrieved events", "schema": EventsResponseSchema},
            400: {"description": "Invalid query parameters"},
        },
    )
    @response_schema(EventsResponseSchema(), 200)
    async def events(self, request: web.Request) -> web.Response:
        """Return buffered broadcast events, optionally long-polling for new ones."""
        if not self._is_http_authorized(request):
            return self._unauthorized_response()
        try:
            since = max(int(request.query.get("since", "0")), 0)
        except ValueError:
            return web.json_response({"status": "error", "message": "Invalid 'since' parameter."}, status=400)
        try:
            timeout = float(request.query.get("timeout", "30"))
        except ValueError:
            return web.json_response({"status": "error", "message": "Invalid 'timeout' parameter."}, status=400)
        if not math.isfinite(timeout):
            return web.json_response({"status": "error", "message": "Invalid 'timeout' parameter."}, status=400)
        timeout = min(max(timeout, 0.0), 60.0)
        try:
            since = self._resync_since(request, since)
            entries, latest_seq, truncated = self.event_stream.events_since(since)
            if not entries and timeout > 0:
                waiter = asyncio.get_running_loop().create_future()
                self.event_stream.waiters.add(waiter)
                try:
                    # Re-check after registering so an event buffered between
                    # the first check and waiter registration is not missed.
                    if not self.event_stream.events_since(since)[0]:
                        await asyncio.wait_for(waiter, timeout)
                except TimeoutError:
                    pass
                finally:
                    self.event_stream.waiters.discard(waiter)
                entries, latest_seq, truncated = self.event_stream.events_since(since)
            if since == 0:
                # Fresh (or resynced) clients get the current state snapshots
                # appended last, so replayed buffered events cannot shadow them.
                entries += [
                    {"type": "transfers", "transfers": self._build_transfer_snapshot()},
                    {"type": "queues", "queues": self._build_queue_snapshot()},
                ]
            return web.json_response({
                "events": entries,
                "latest_seq": latest_seq,
                "truncated": truncated,
                "boot": self.event_stream.boot_id,
            })
        except Exception as e:
            logger.exception("Error in events request")
            return web.json_response({"status": "error", "message": str(e)}, status=500)

    def _resync_since(self, request: web.Request, since: int) -> int:
        """Reset a stale cursor to 0 when the client belongs to an older stream incarnation.

        A `boot` query param mismatch means the server restarted since the
        client last polled, so its seq cursor is meaningless. The seq heuristic
        covers clients that do not send the param (until the new incarnation
        overtakes their cursor).
        """
        boot = request.query.get("boot", "")
        if boot and boot != self.event_stream.boot_id:
            return 0
        if since > self.event_stream.seq:
            return 0
        return since

    STREAM_MAX_AGE = 120.0
    STREAM_HEARTBEAT = 15.0

    @docs(
        tags=["Server Management"],
        summary="Stream the broadcast event stream (NDJSON)",
        description="Hold one connection open and push every broadcast event as a line-delimited JSON object. "
        "The first line is a boot frame identifying the server incarnation; replayed buffered events carry "
        "`replay: true`. The server ends the response after 120s - reconnect with `since` and `boot` to continue.",
        responses={
            200: {"description": "NDJSON event stream"},
            400: {"description": "Invalid query parameters"},
        },
    )
    async def events_stream(self, request: web.Request) -> web.StreamResponse:
        """Stream broadcast events as NDJSON over one held connection.

        Each line is one event object. The first line is a boot frame carrying
        the stream incarnation id; replayed buffered events are marked with
        "replay": true so clients can suppress backlog notices. The connection
        ends after STREAM_MAX_AGE seconds - clients reconnect with their cursor,
        which also bounds memory growth in streaming HTTP clients.
        """
        if not self._is_http_authorized(request):
            return self._unauthorized_response()
        try:
            since = max(int(request.query.get("since", "0")), 0)
        except ValueError:
            return web.json_response({"status": "error", "message": "Invalid 'since' parameter."}, status=400)
        since = self._resync_since(request, since)

        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "application/x-ndjson",
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )
        await response.prepare(request)
        loop = asyncio.get_running_loop()

        def line(payload: dict) -> bytes:
            return (json.dumps(payload) + "\n").encode("utf-8")

        cursor = since
        try:
            await response.write(line({"type": "boot", "boot": self.event_stream.boot_id, "seq": self.event_stream.seq}))
            entries, _latest, _truncated = self.event_stream.events_since(cursor)
            for event in collapse_snapshots(entries):
                await response.write(line({**event, "replay": True}))
                cursor = max(cursor, event.get("seq", 0))
            if since == 0:
                # Fresh (or resynced) clients get current state snapshots after
                # the replay so buffered events cannot shadow them.
                await response.write(line({"type": "transfers", "transfers": self._build_transfer_snapshot(), "replay": True}))
                await response.write(line({"type": "queues", "queues": self._build_queue_snapshot(), "replay": True}))

            deadline = loop.time() + self.STREAM_MAX_AGE
            while loop.time() < deadline:
                waiter = loop.create_future()
                self.event_stream.waiters.add(waiter)
                try:
                    # Re-check after registering so events buffered between the
                    # last drain and waiter registration are not missed.
                    pending = self.event_stream.events_since(cursor)[0]
                    if pending:
                        woke = True
                    else:
                        await asyncio.wait_for(waiter, self.STREAM_HEARTBEAT)
                        woke = True
                except TimeoutError:
                    woke = False
                finally:
                    self.event_stream.waiters.discard(waiter)
                entries, _latest, _truncated = self.event_stream.events_since(cursor)
                if entries:
                    for event in entries:
                        await response.write(line(dict(event)))
                        cursor = max(cursor, event.get("seq", 0))
                elif not woke:
                    await response.write(b"\n")
            await response.write_eof()
        except ConnectionError:
            pass
        return response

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
