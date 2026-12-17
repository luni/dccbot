"""Tests for WebSocket functionality and log handler."""

import asyncio
import datetime
import json
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web

from dccbot.app import IRCBotAPI, WebSocketLogHandler


@pytest.mark.asyncio
async def test_websocket_log_handler_emit_sends_log():
    """Test that WebSocketLogHandler emits logs to connected websockets."""
    ws_mock = MagicMock()
    ws_mock.closed = False
    ws_mock.send_str = AsyncMock()

    handler = WebSocketLogHandler({ws_mock})
    handler.set_event_loop(asyncio.get_running_loop())

    # Emit a log record
    record = MagicMock()
    record.levelname = "INFO"
    record.getMessage.return_value = "Test log"
    record.msg = "Test log"
    record.args = ()
    record.created = datetime.datetime.now().timestamp()
    handler.format = lambda r: r.getMessage()  # type: ignore

    handler.emit(record)
    await asyncio.sleep(0)
    # Check that the websocket received a JSON log message
    ws_mock.send_str.assert_awaited_once()
    sent_payload = ws_mock.send_str.await_args.args[0]
    log_entry = json.loads(sent_payload)
    assert log_entry["level"] == "INFO"
    assert log_entry["message"] == "Test log"
    assert "timestamp" in log_entry


@pytest.mark.asyncio
async def test_websocket_log_handler_removes_closed_ws():
    """Test that WebSocketLogHandler removes closed websockets."""
    ws_open = MagicMock()
    ws_open.closed = False
    ws_open.send_str = AsyncMock()
    ws_closed = MagicMock()
    ws_closed.closed = True

    handler = WebSocketLogHandler({ws_open, ws_closed})
    handler.set_event_loop(asyncio.get_running_loop())

    record = MagicMock()
    record.levelname = "WARNING"
    record.getMessage.return_value = "Closed test"
    handler.format = lambda r: r.getMessage()  # type: ignore

    handler.emit(record)
    await asyncio.sleep(0)
    # ws_closed should be removed from handler.websockets
    assert ws_closed not in handler.websockets
    # ws_open should remain
    assert ws_open in handler.websockets


@pytest.mark.asyncio
async def test_dccbot_submodule_logs_reach_websockets():
    """Records from any dccbot submodule (e.g. transfer_handler) are forwarded to ws clients."""
    api = IRCBotAPI(config_file="config.json", bot_manager=AsyncMock())

    ws_mock = MagicMock()
    ws_mock.closed = False
    ws_mock.send_str = AsyncMock()
    api.websockets.add(ws_mock)
    api.ws_log_handler.set_event_loop(asyncio.get_running_loop())

    logging.getLogger("dccbot.transfer_handler").warning("Unable to join channel #x: Banned from channel")
    await asyncio.sleep(0.1)

    ws_mock.send_str.assert_awaited_once()
    payload = json.loads(ws_mock.send_str.await_args.args[0])
    assert payload["type"] == "log"
    assert payload["level"] == "WARNING"
    assert "Banned from channel" in payload["message"]


@pytest.mark.asyncio
async def test_websocket_handler_lifecycle(ws_session):
    """Test websocket connection lifecycle."""
    ws, _ = ws_session

    # Send a text message (not a command) and expect no crash
    await ws.send_str("Hello world")
    # Optionally, check if a log message is received if your frontend echoes logs

    # Send a command (e.g., /help) and expect a JSON response
    await ws.send_str("/help")
    msg = await ws.receive(timeout=2)
    assert msg.type == web.WSMsgType.TEXT
    data = msg.json()
    assert data["status"] == "ok"
    assert "Available websocket commands" in data["message"]

    # Close the websocket and ensure clean shutdown
    await ws.close()
    assert ws.closed


@pytest.mark.asyncio
async def test_websocket_handler_invalid_command(ws_session):
    """Test websocket with invalid command."""
    ws, _ = ws_session
    # Send an unknown command
    await ws.send_str("/foobar")
    msg = await ws.receive(timeout=2)
    assert msg.type == web.WSMsgType.TEXT
    data = msg.json()
    assert data["status"] == "error"
    assert "unknown command" in data["message"].lower()
    await ws.close()
    assert ws.closed


@pytest.mark.asyncio
async def test_websocket_handler_part_not_enough_args(ws_session):
    """Test websocket /part command with insufficient arguments."""
    ws, _ = ws_session
    # Send /part with not enough args
    await ws.send_str("/part onlyone")
    msg = await ws.receive(timeout=2)
    assert msg.type == web.WSMsgType.TEXT
    data = msg.json()
    assert data["status"] == "error"
    assert "not enough arguments" in data["message"].lower()
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_msg_not_enough_args(ws_session):
    """Test websocket /msg command with insufficient arguments."""
    ws, _ = ws_session
    # Send /msg with not enough args
    await ws.send_str("/msg onlyone")
    msg = await ws.receive(timeout=2)
    assert msg.type == web.WSMsgType.TEXT
    data = msg.json()
    assert data["status"] == "error"
    assert "not enough arguments" in data["message"].lower()
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_join_success(ws_session):
    """Test websocket /join command success."""
    ws, mock_bot_manager = ws_session
    mock_bot = MagicMock()
    mock_bot.queue_command = AsyncMock()
    mock_bot_manager.get_bot = AsyncMock(return_value=mock_bot)
    await ws.send_str("/join server #chan1 #chan2")
    # Await a short time to let the handler process the command
    await asyncio.sleep(0.1)
    mock_bot.queue_command.assert_called_once()
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_server_sends_ping(api_client):
    """Test that websocket server sends ping frames."""
    client, _ = api_client
    ws = await client.ws_connect("/ws")
    # Wait for a bit longer than the ping interval (10s in your code)
    await asyncio.sleep(11)
    # The websocket client should have received a ping from the server
    # aiohttp's ws_connect automatically responds to ping with pong, but we can check the connection is still alive
    assert not ws.closed
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_client_sends_pong(api_client):
    """Test websocket when client sends pong."""
    client, _ = api_client
    ws = await client.ws_connect("/ws")
    # Send a pong frame to the server
    await ws.pong()
    # The server should log "Received pong from client" (if logging is configured to show DEBUG)
    # Optionally, you can check logs with caplog if you configure logging
    await asyncio.sleep(0.1)  # Give the server a moment to process
    await ws.close()
    assert ws.closed


@pytest.mark.asyncio
async def test_websocket_handler_help_command(api_client):
    """Test websocket /help command."""
    client, _ = api_client
    ws = await client.ws_connect("/ws")
    await ws.send_str("/help")
    msg = await ws.receive(timeout=2)
    assert msg.type == web.WSMsgType.TEXT
    data = msg.json()
    assert data["status"] == "ok"
    assert "available websocket commands" in data["message"].lower()
    for command in ("help", "join", "part", "msg", "msgjoin", "info", "queue", "cancelqueue", "nick"):
        assert f"/{command}" in data["message"].lower()
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_help_with_command(api_client):
    """Test websocket /help with specific command."""
    client, _ = api_client
    ws = await client.ws_connect("/ws")
    await ws.send_str("/help join")
    msg = await ws.receive(timeout=2)
    assert msg.type == web.WSMsgType.TEXT
    data = msg.json()
    assert data["status"] == "ok"
    assert "command: /join" in data["message"].lower()
    assert "usage: /join <server> <channel> [<channel> ...]" in data["message"].lower()
    assert "example:" in data["message"].lower()
    await ws.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("help", "usage: /help [command]"),
        ("join", "usage: /join <server> <channel> [<channel> ...]"),
        ("part", "usage: /part <server> <channel> [<channel> ...]"),
        ("msg", "usage: /msg <server> <target> <message>"),
        ("msgjoin", "usage: /msgjoin <server> <channel> <target> <message>"),
        ("info", "usage: /info"),
        ("queue", "usage: /queue"),
        ("cancelqueue", "usage: /cancelqueue <server> <target> [index-or-message]"),
        ("nick", "usage: /nick <server> <newnick>"),
    ],
)
async def test_websocket_handler_help_with_specific_commands(api_client, command, expected):
    """Test websocket /help with all supported command names."""
    client, _ = api_client
    ws = await client.ws_connect("/ws")
    await ws.send_str(f"/help {command}")
    msg = await ws.receive(timeout=2)
    assert msg.type == web.WSMsgType.TEXT
    data = msg.json()
    assert data["status"] == "ok"
    assert expected in data["message"].lower()
    assert "example:" in data["message"].lower()
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_help_with_unknown_command(api_client):
    """Test websocket /help with unknown command."""
    client, _ = api_client
    ws = await client.ws_connect("/ws")
    await ws.send_str("/help foobar")
    msg = await ws.receive(timeout=2)
    assert msg.type == web.WSMsgType.TEXT
    data = msg.json()
    assert data["status"] == "ok"
    assert "unknown command: foobar" in data["message"].lower()
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_msg_command(ws_session):
    """Test websocket /msg command."""
    ws, mock_bot_manager = ws_session
    mock_bot = MagicMock()
    mock_bot.queue_send = AsyncMock()
    mock_bot_manager.get_bot = AsyncMock(return_value=mock_bot)
    await ws.send_str("/msg server target hello world")
    await asyncio.sleep(0.1)
    mock_bot.queue_send.assert_called_once()
    call_args = mock_bot.queue_send.call_args[0][0]
    assert call_args["user"] == "target"
    assert call_args["message"] == "hello world"
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_msgjoin_command(ws_session):
    """Test websocket /msgjoin command."""
    ws, mock_bot_manager = ws_session
    mock_bot = MagicMock()
    mock_bot.queue_send = AsyncMock()
    mock_bot_manager.get_bot = AsyncMock(return_value=mock_bot)
    await ws.send_str("/msgjoin server #channel target hello world")
    await asyncio.sleep(0.1)
    mock_bot.queue_send.assert_called_once()
    call_args = mock_bot.queue_send.call_args[0][0]
    assert call_args["user"] == "target"
    assert call_args["channels"] == ["#channel"]
    assert call_args["message"] == "hello world"
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_msgjoin_normalizes_channel(ws_session):
    """Test websocket /msgjoin adds # to bare channel names."""
    ws, mock_bot_manager = ws_session
    mock_bot = MagicMock()
    mock_bot.queue_send = AsyncMock()
    mock_bot_manager.get_bot = AsyncMock(return_value=mock_bot)
    await ws.send_str("/msgjoin server Channel target hello world")
    await asyncio.sleep(0.1)
    call_args = mock_bot.queue_send.call_args[0][0]
    assert call_args["channels"] == ["#channel"]
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_queue_no_bots(ws_session):
    """Test websocket /queue command with no connected servers returns an empty snapshot."""
    ws, mock_bot_manager = ws_session
    mock_bot_manager.bots = {}
    mock_bot_manager.get_bot = AsyncMock()
    await ws.send_str("/queue")
    msg = await ws.receive(timeout=2)
    data = msg.json()
    assert data == {"type": "queues", "queues": []}
    mock_bot_manager.get_bot.assert_not_called()
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_queue_command(ws_session):
    """Test websocket /queue command returns the queue snapshot of every connected server."""
    ws, mock_bot_manager = ws_session
    mock_bot = MagicMock()
    mock_bot.queue_snapshot.return_value = {"somebot": [{"message": "xdcc send #1", "channels": None, "queued_at": 123.0}]}
    mock_bot_manager.bots = {"server1": mock_bot}
    mock_bot_manager.get_bot = AsyncMock()
    await ws.send_str("/queue")
    msg = await ws.receive(timeout=2)
    data = msg.json()
    assert data["type"] == "queues"
    assert data["queues"] == [{"server": "server1", "target": "somebot", "items": [{"message": "xdcc send #1", "channels": None, "queued_at": 123.0}]}]
    # Listing queues must not connect to a server as a side effect.
    mock_bot_manager.get_bot.assert_not_called()
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_cancelqueue_not_enough_args(ws_session):
    """Test websocket /cancelqueue command with insufficient arguments."""
    ws, _ = ws_session
    await ws.send_str("/cancelqueue onlyone")
    msg = await ws.receive(timeout=2)
    data = msg.json()
    assert data["status"] == "error"
    assert "not enough arguments" in data["message"].lower()
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_cancelqueue_all(ws_session):
    """Test websocket /cancelqueue with no selector cancels everything queued for the target."""
    ws, mock_bot_manager = ws_session
    mock_bot = MagicMock()
    mock_bot.cancel_queued_send.return_value = [{"message": "xdcc send #1"}, {"message": "xdcc send #2"}]
    mock_bot_manager.bots = {"server": mock_bot}
    await ws.send_str("/cancelqueue server SomeBot")
    msg = await ws.receive(timeout=2)
    data = msg.json()
    assert data["status"] == "ok"
    mock_bot.cancel_queued_send.assert_called_once_with("somebot", None)
    assert "cancelled 2" in data["message"].lower()
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_cancelqueue_with_selector(ws_session):
    """Test websocket /cancelqueue passes a selector through to narrow the cancellation."""
    ws, mock_bot_manager = ws_session
    mock_bot = MagicMock()
    mock_bot.cancel_queued_send.return_value = [{"message": "xdcc send #2"}]
    mock_bot_manager.bots = {"server": mock_bot}
    await ws.send_str("/cancelqueue server SomeBot 2")
    msg = await ws.receive(timeout=2)
    data = msg.json()
    assert data["status"] == "ok"
    mock_bot.cancel_queued_send.assert_called_once_with("somebot", "2")
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_cancelqueue_no_match(ws_session):
    """Test websocket /cancelqueue reports an error when nothing matched."""
    ws, mock_bot_manager = ws_session
    mock_bot = MagicMock()
    mock_bot.cancel_queued_send.return_value = []
    mock_bot_manager.bots = {"server": mock_bot}
    await ws.send_str("/cancelqueue server SomeBot")
    msg = await ws.receive(timeout=2)
    data = msg.json()
    assert data["status"] == "error"
    assert "no matching queued send" in data["message"].lower()
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_cancelqueue_unknown_server(ws_session):
    """Test /cancelqueue on an unconnected server errors out without connecting."""
    ws, mock_bot_manager = ws_session
    mock_bot_manager.bots = {}
    mock_bot_manager.get_bot = AsyncMock()
    await ws.send_str("/cancelqueue nowhere SomeBot")
    msg = await ws.receive(timeout=2)
    data = msg.json()
    assert data["status"] == "error"
    assert "not connected" in data["message"].lower()
    mock_bot_manager.get_bot.assert_not_called()
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_nick_not_enough_args(ws_session):
    """Test websocket /nick command with insufficient arguments."""
    ws, _ = ws_session
    await ws.send_str("/nick onlyone")
    msg = await ws.receive(timeout=2)
    data = msg.json()
    assert data["status"] == "error"
    assert "not enough arguments" in data["message"].lower()
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_nick_invalid_nick(ws_session):
    """Test websocket /nick rejects malformed nicknames."""
    ws, _ = ws_session
    await ws.send_str("/nick server -badnick")
    msg = await ws.receive(timeout=2)
    data = msg.json()
    assert data["status"] == "error"
    assert "invalid nickname" in data["message"].lower()
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_nick_unknown_server(ws_session):
    """Test /nick on an unconnected server errors out without connecting."""
    ws, mock_bot_manager = ws_session
    mock_bot_manager.bots = {}
    mock_bot_manager.get_bot = AsyncMock()
    await ws.send_str("/nick nowhere newbot")
    msg = await ws.receive(timeout=2)
    data = msg.json()
    assert data["status"] == "error"
    assert "not connected" in data["message"].lower()
    mock_bot_manager.get_bot.assert_not_called()
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_nick_queues_command(ws_session):
    """Test websocket /nick queues a nick command on the bot."""
    ws, mock_bot_manager = ws_session
    mock_bot = MagicMock()
    mock_bot.queue_command = AsyncMock()
    mock_bot_manager.bots = {"server": mock_bot}
    await ws.send_str("/nick Server NewBot9")
    msg = await ws.receive(timeout=2)
    data = msg.json()
    assert data["status"] == "ok"
    mock_bot.queue_command.assert_awaited_once_with({"command": "nick", "nick": "NewBot9"})
    await ws.close()


@pytest.mark.asyncio
async def test_websocket_handler_error_breaks_loop(api_client):
    """Test an ERROR frame stops the receive loop cleanly."""
    client, _ = api_client
    ws = await client.ws_connect("/ws")
    await ws.close(code=1006, message=b"broken")
    # Give the server a moment to process the close/error
    await asyncio.sleep(0.1)
    assert ws.closed


@pytest.mark.asyncio
async def test_websocket_requires_first_message_auth_when_configured(aiohttp_client):
    """WebSocket clients receive no data or command access before authentication."""
    mock_bot_manager = AsyncMock()
    mock_bot_manager.config = {"http": {"auth_token": "secret-token"}}
    mock_bot_manager.bots = {}
    mock_bot_manager.transfers = {}
    api = IRCBotAPI(config_file="config.json", bot_manager=mock_bot_manager)
    client = await aiohttp_client(api.app)

    ws = await client.ws_connect("/ws")
    try:
        first = await ws.receive_json()
        assert first["type"] == "auth_required"

        await ws.send_str("/help")
        refused = await ws.receive_json()
        assert refused["type"] == "auth_error"

        await ws.send_str(json.dumps({"type": "auth", "token": "wrong"}))
        invalid = await ws.receive_json()
        assert invalid["type"] == "auth_error"

        await ws.send_str(json.dumps({"type": "auth", "token": "secret-token"}))
        authenticated = await ws.receive_json()
        assert authenticated["type"] == "auth_ok"
        snapshot = await ws.receive_json()
        assert snapshot["type"] == "transfers"
    finally:
        await ws.close()


@pytest.mark.asyncio
async def test_websocket_accepts_bearer_handshake_when_configured(aiohttp_client):
    """Non-browser WebSocket clients can authenticate with an Authorization header."""
    mock_bot_manager = AsyncMock()
    mock_bot_manager.config = {"http": {"auth_token": "secret-token"}}
    mock_bot_manager.bots = {}
    mock_bot_manager.transfers = {}
    api = IRCBotAPI(config_file="config.json", bot_manager=mock_bot_manager)
    client = await aiohttp_client(api.app)

    ws = await client.ws_connect("/ws", headers={"Authorization": "Bearer secret-token"})
    try:
        await ws.send_str("/help")
        response = await ws.receive_json()
        assert response["status"] == "ok"
    finally:
        await ws.close()


@pytest.mark.asyncio
async def test_websocket_auth_frame_is_not_logged_when_auth_disabled(aiohttp_client, caplog):
    """Auth frames are acknowledged without logging the token when auth is disabled."""
    mock_bot_manager = AsyncMock()
    mock_bot_manager.config = {}
    mock_bot_manager.bots = {}
    mock_bot_manager.transfers = {}
    api = IRCBotAPI(config_file="config.json", bot_manager=mock_bot_manager)
    client = await aiohttp_client(api.app)

    ws = await client.ws_connect("/ws")
    try:
        with caplog.at_level(logging.INFO):
            await ws.send_str(json.dumps({"type": "auth", "token": "secret-token"}))
            response = await ws.receive_json()
        assert response["type"] == "auth_ok"
        assert "secret-token" not in caplog.text
    finally:
        await ws.close()


@pytest.mark.asyncio
async def test_snapshot_broadcasts_skip_clients_that_already_saw_same_payload():
    """Unchanged periodic snapshots are not resent; newly connected clients still get them."""
    api = IRCBotAPI(config_file="config.json", bot_manager=MagicMock())

    ws1 = MagicMock()
    ws1.closed = False
    ws1.send_str = AsyncMock()
    api.websockets.add(ws1)

    await api._broadcast_queues_to_clients()
    await api._broadcast_queues_to_clients()

    assert ws1.send_str.await_count == 1

    ws2 = MagicMock()
    ws2.closed = False
    ws2.send_str = AsyncMock()
    api.websockets.add(ws2)

    await api._broadcast_queues_to_clients()

    assert ws1.send_str.await_count == 1
    ws2.send_str.assert_awaited_once()


@pytest.mark.asyncio
async def test_direct_transfer_snapshot_seeds_broadcast_dedupe_state():
    """A direct /info snapshot is not immediately repeated by the periodic broadcast."""
    api = IRCBotAPI(config_file="config.json", bot_manager=MagicMock())
    ws = MagicMock()
    ws.closed = False
    ws.send_str = AsyncMock()
    api.websockets.add(ws)

    await api._send_transfer_snapshot(ws)
    await api._broadcast_transfers_to_clients()

    ws.send_str.assert_awaited_once()
    payload = json.loads(ws.send_str.await_args.args[0])
    assert payload["type"] == "transfers"


@pytest.mark.asyncio
async def test_direct_queue_snapshot_seeds_broadcast_dedupe_state():
    """A direct /queue snapshot is not immediately repeated by the periodic broadcast."""
    api = IRCBotAPI(config_file="config.json", bot_manager=MagicMock())
    ws = MagicMock()
    ws.closed = False
    ws.send_str = AsyncMock()
    api.websockets.add(ws)

    await api._ws_queue([], ws)
    await api._broadcast_queues_to_clients()

    ws.send_str.assert_awaited_once()
    payload = json.loads(ws.send_str.await_args.args[0])
    assert payload["type"] == "queues"


@pytest.mark.asyncio
async def test_periodic_snapshots_are_buffered_without_websocket_clients():
    """Snapshots reach the event buffer even with no websocket clients, so
    /events long-poll clients can replay them - but identical repeats dedupe."""
    api = IRCBotAPI(config_file="config.json", bot_manager=MagicMock())
    api._build_transfer_snapshot = MagicMock(return_value=[])  # type: ignore[method-assign]
    api._build_queue_snapshot = MagicMock(return_value=[])  # type: ignore[method-assign]

    for _ in range(3):
        await api._broadcast_transfers_to_clients()
        await api._broadcast_queues_to_clients()

    api._build_transfer_snapshot.assert_called()
    api._build_queue_snapshot.assert_called()
    buffered = [e["type"] for e in api.event_stream.events]
    assert buffered == ["transfers", "queues"]
