"""Tests for API endpoints (join, part, msg, shutdown, info, cancel)."""

from unittest.mock import AsyncMock, patch

import pytest

from dccbot.app import IRCBotAPI
from dccbot.ircbot import IRCBot


@pytest.mark.asyncio
async def test_join_success(api_client):
    """Test successful join request."""
    client, mock_bot_manager = api_client

    # Mock the get_bot method to return a mock IRCBot
    mock_bot = AsyncMock()
    mock_bot_manager.get_bot.return_value = mock_bot

    # Test a valid join request
    payload = {"server": "irc.example.com", "channel": "#test"}
    resp = await client.post("/join", json=payload)
    assert resp.status == 200
    data = await resp.json()
    assert data == {"status": "ok"}

    # Verify the command was queued
    mock_bot.queue_command.assert_called_once_with({"command": "join", "channels": ["#test"]})


@pytest.mark.asyncio
async def test_join_adds_missing_channel_prefix(api_client):
    """Ensure join request auto-prefixes channels lacking #."""
    client, mock_bot_manager = api_client

    mock_bot = AsyncMock()
    mock_bot_manager.get_bot.return_value = mock_bot

    payload = {"server": "irc.example.com", "channel": "test"}
    resp = await client.post("/join", json=payload)
    assert resp.status == 200

    mock_bot.queue_command.assert_called_once_with({"command": "join", "channels": ["#test"]})


@pytest.mark.asyncio
async def test_join_adds_missing_prefix_for_multiple_channels(api_client):
    """Ensure join request normalizes all provided channels."""
    client, mock_bot_manager = api_client

    mock_bot = AsyncMock()
    mock_bot_manager.get_bot.return_value = mock_bot

    payload = {"server": "irc.example.com", "channels": ["TestOne", "#TestTwo"]}
    resp = await client.post("/join", json=payload)
    assert resp.status == 200

    mock_bot.queue_command.assert_called_once_with({"command": "join", "channels": ["#testone", "#testtwo"]})


@pytest.mark.asyncio
async def test_join_request_missing_channel_data(api_client):
    """Test join request with missing channel."""
    client, mock_bot_manager = api_client

    # Test a join request with a missing channel
    payload = {"server": "irc.example.com"}
    resp = await client.post("/join", json=payload)
    assert resp.status == 422
    data = await resp.json()
    assert data == {"json": {"channel": ["Missing data for required field."]}}

    # Ensure no commands were queued
    mock_bot_manager.get_bot.assert_not_called()


@pytest.mark.asyncio
async def test_join_request_missing_server_data(api_client):
    """Test join request with missing server."""
    client, mock_bot_manager = api_client

    # Test a join request with a missing server
    payload = {"channel": "test"}
    resp = await client.post("/join", json=payload)
    assert resp.status == 422
    data = await resp.json()
    assert data == {"json": {"server": ["Missing data for required field."]}}

    # Ensure no commands were queued
    mock_bot_manager.get_bot.assert_not_called()


@pytest.mark.asyncio
async def test_join_request_invalid_server_data(api_client):
    """Test join request with invalid server."""
    client, mock_bot_manager = api_client

    # Mock the get_bot method to raise an exception for an invalid server
    mock_bot_manager.get_bot.side_effect = Exception("Server not found")

    # Test a join request with an invalid server
    payload = {"server": "invalid.server", "channel": "#test"}
    resp = await client.post("/join", json=payload)
    assert resp.status == 400
    data = await resp.json()
    assert data["status"] == "error"
    assert "server not found" in data["message"].lower()

    # Verify the get_bot method was called
    mock_bot_manager.get_bot.assert_called_once_with("invalid.server")


@pytest.mark.asyncio
async def test_join_request_exception_during_bot_queue_command(api_client):
    """Test join request with exception during queue_command."""
    client, mock_bot_manager = api_client

    # Mock the get_bot method to return a mock IRCBot
    mock_bot = AsyncMock()
    mock_bot_manager.get_bot.return_value = mock_bot

    # Mock the queue_command method to raise an exception
    mock_bot.queue_command.side_effect = Exception("Error queuing command")

    # Test a part request with an exception during bot queue command
    payload = {"server": "irc.example.com", "channel": "#test"}
    resp = await client.post("/join", json=payload)
    assert resp.status == 400
    data = await resp.json()
    assert data["status"] == "error"
    assert "error queuing command" in data["message"].lower()


@pytest.mark.asyncio
async def test_join_multiple_channels(api_client):
    """Test join request with multiple channels."""
    client, mock_bot_manager = api_client

    # Mock the get_bot method to return a mock IRCBot
    mock_bot = AsyncMock()
    mock_bot_manager.get_bot.return_value = mock_bot

    # Test a join request with multiple channels
    payload = {"server": "irc.example.com", "channels": ["#test1", "#test2"]}
    resp = await client.post("/join", json=payload)
    assert resp.status == 200
    data = await resp.json()
    assert data == {"status": "ok"}

    # Verify the command was queued
    mock_bot.queue_command.assert_called_once_with({"command": "join", "channels": ["#test1", "#test2"]})


@pytest.mark.asyncio
async def test_part_success(api_client):
    """Test successful part request."""
    client, mock_bot_manager = api_client

    # Mock the get_bot method to return a mock IRCBot
    mock_bot = AsyncMock()
    mock_bot_manager.get_bot.return_value = mock_bot

    # Test a valid part request
    payload = {"server": "irc.example.com", "channel": "#test", "reason": "test reason"}
    resp = await client.post("/part", json=payload)
    assert resp.status == 200
    data = await resp.json()
    assert data == {"status": "ok"}

    # Verify the command was queued
    mock_bot.queue_command.assert_called_once_with({
        "command": "part",
        "channels": ["#test"],
        "reason": "test reason",
    })


@pytest.mark.asyncio
async def test_part_adds_missing_channel_prefix(api_client):
    """Ensure part request auto-prefixes channels lacking #."""
    client, mock_bot_manager = api_client

    mock_bot = AsyncMock()
    mock_bot_manager.get_bot.return_value = mock_bot

    payload = {"server": "irc.example.com", "channel": "TeSt", "reason": "bye"}
    resp = await client.post("/part", json=payload)
    assert resp.status == 200

    mock_bot.queue_command.assert_called_once_with({
        "command": "part",
        "channels": ["#test"],
        "reason": "bye",
    })


@pytest.mark.asyncio
async def test_part_request_missing_channel_data(api_client):
    """Test part request with missing channel."""
    client, mock_bot_manager = api_client

    # Test a part request with missing channel data
    payload = {"server": "irc.example.com"}
    resp = await client.post("/part", json=payload)
    assert resp.status == 422
    data = await resp.json()
    assert data == {"json": {"channel": ["Missing data for required field."]}}

    # Ensure no commands were queued
    mock_bot_manager.get_bot.assert_not_called()


@pytest.mark.asyncio
async def test_part_request_missing_server_data(api_client):
    """Test part request with missing server."""
    client, mock_bot_manager = api_client

    # Test a part request with missing server data
    payload = {"channel": "#test"}
    resp = await client.post("/part", json=payload)
    assert resp.status == 422
    data = await resp.json()
    assert data == {"json": {"server": ["Missing data for required field."]}}

    # Ensure no commands were queued
    mock_bot_manager.get_bot.assert_not_called()


@pytest.mark.asyncio
async def test_part_request_invalid_server_data(api_client):
    """Test part request with invalid server."""
    client, mock_bot_manager = api_client

    # Mock the get_bot method to raise an exception for an invalid server
    mock_bot_manager.get_bot.side_effect = Exception("Server not found")

    # Test a part request with an invalid server
    payload = {"server": "invalid.server", "channel": "#test"}
    resp = await client.post("/part", json=payload)
    assert resp.status == 400
    data = await resp.json()
    assert data["status"] == "error"
    assert "server not found" in data["message"].lower()


@pytest.mark.asyncio
async def test_part_request_exception_during_bot_queue_command(api_client):
    """Test part request with exception during queue_command."""
    client, mock_bot_manager = api_client

    # Mock the get_bot method to return a mock IRCBot
    mock_bot = AsyncMock()
    mock_bot_manager.get_bot.return_value = mock_bot

    # Mock the queue_command method to raise an exception
    mock_bot.queue_command.side_effect = Exception("Error queuing command")

    # Test a part request with an exception during bot queue command
    payload = {"server": "irc.example.com", "channel": "#test"}
    resp = await client.post("/part", json=payload)
    assert resp.status == 400
    data = await resp.json()
    assert data["status"] == "error"
    assert "error queuing command" in data["message"].lower()


@pytest.mark.asyncio
async def test_part_multiple_channels(api_client):
    """Test part request with multiple channels."""
    client, mock_bot_manager = api_client

    # Mock the get_bot method to return a mock IRCBot
    mock_bot = AsyncMock()
    mock_bot_manager.get_bot.return_value = mock_bot

    # Test a join request with multiple channels
    payload = {"server": "irc.example.com", "channels": ["#test1", "#test2"]}
    resp = await client.post("/part", json=payload)
    assert resp.status == 200
    data = await resp.json()
    assert data == {"status": "ok"}

    # Verify the command was queued
    mock_bot.queue_command.assert_called_once_with({"command": "part", "channels": ["#test1", "#test2"], "reason": None})


@pytest.mark.asyncio
async def test_nick_success(api_client):
    """Test successful nick change request."""
    client, mock_bot_manager = api_client

    mock_bot = AsyncMock()
    mock_bot_manager.bots = {"irc.example.com": mock_bot}

    payload = {"server": "irc.example.com", "nick": "NewBot9"}
    resp = await client.post("/nick", json=payload)
    assert resp.status == 200
    data = await resp.json()
    assert data == {"status": "ok"}

    mock_bot.queue_command.assert_called_once_with({"command": "nick", "nick": "NewBot9"})


@pytest.mark.asyncio
async def test_nick_request_invalid_nick(api_client):
    """Test nick request with a malformed nickname."""
    client, _ = api_client

    payload = {"server": "irc.example.com", "nick": "bad nick"}
    resp = await client.post("/nick", json=payload)
    assert resp.status == 422
    data = await resp.json()
    assert data["status"] == "error"
    assert "invalid nickname" in data["message"].lower()


@pytest.mark.asyncio
async def test_nick_request_missing_nick(api_client):
    """Test nick request with missing nick field."""
    client, _ = api_client

    payload = {"server": "irc.example.com"}
    resp = await client.post("/nick", json=payload)
    assert resp.status == 422


@pytest.mark.asyncio
async def test_nick_request_unknown_server(api_client):
    """Test nick request on a server with no connected bot."""
    client, mock_bot_manager = api_client
    mock_bot_manager.bots = {}

    payload = {"server": "irc.example.com", "nick": "NewBot9"}
    resp = await client.post("/nick", json=payload)
    assert resp.status == 400
    data = await resp.json()
    assert data["status"] == "error"
    assert "not connected" in data["message"].lower()


@pytest.mark.asyncio
async def test_msg_success(api_client):
    """Test successful message request."""
    client, mock_bot_manager = api_client

    mock_bot = AsyncMock()
    mock_bot.server_config = {}
    mock_bot_manager.get_bot.return_value = mock_bot
    mock_bot_manager.config = {}

    payload = {"server": "irc.example.com", "user": "testuser", "message": "Hello", "channel": "#test"}
    resp = await client.post("/msg", json=payload)
    assert resp.status == 200
    data = await resp.json()
    assert data["status"] == "ok"

    mock_bot.queue_send.assert_called_once()


@pytest.mark.asyncio
async def test_msg_missing_user(api_client):
    """Test message request with missing user."""
    client, mock_bot_manager = api_client

    payload = {"server": "irc.example.com", "message": "Hello"}
    resp = await client.post("/msg", json=payload)
    assert resp.status == 422


@pytest.mark.asyncio
async def test_msg_missing_message(api_client):
    """Test message request with missing message."""
    client, mock_bot_manager = api_client

    payload = {"server": "irc.example.com", "user": "testuser"}
    resp = await client.post("/msg", json=payload)
    assert resp.status == 422


@pytest.mark.asyncio
async def test_msg_with_xdcc_rewrite(api_client):
    """Test message request with XDCC send rewrite to ssend."""
    client, mock_bot_manager = api_client

    mock_bot = AsyncMock()
    mock_bot.server_config = {"rewrite_to_ssend": ["#test"]}
    mock_bot_manager.get_bot.return_value = mock_bot
    mock_bot_manager.config = {}

    payload = {
        "server": "irc.example.com",
        "user": "testbot",
        "message": "xdcc send #1",
        "channel": "#test",
    }
    resp = await client.post("/msg", json=payload)
    assert resp.status == 200

    # Verify the message was rewritten
    call_args = mock_bot.queue_send.call_args[0][0]
    assert "xdcc ssend" in call_args["message"].lower()


@pytest.mark.asyncio
async def test_msg_with_xdcc_rewrite_ssend_map(api_client):
    """Test message request rewrites xdcc send when user is in ssend_map."""
    client, mock_bot_manager = api_client

    mock_bot = AsyncMock()
    mock_bot.server_config = {}
    mock_bot_manager.get_bot.return_value = mock_bot
    mock_bot_manager.config = {"ssend_map": {"testbot": True}}

    payload = {
        "server": "irc.example.com",
        "user": "TestBot",
        "message": "xdcc send #1",
        "channel": "#test",
    }
    resp = await client.post("/msg", json=payload)
    assert resp.status == 200

    # Verify the message was rewritten and user lowercased
    call_args = mock_bot.queue_send.call_args[0][0]
    assert call_args["user"] == "testbot"
    assert "xdcc ssend" in call_args["message"].lower()


@pytest.mark.asyncio
async def test_msg_without_channel(api_client):
    """Test message request without channel sends with empty channels list."""
    client, mock_bot_manager = api_client

    mock_bot = AsyncMock()
    mock_bot.server_config = {}
    mock_bot_manager.get_bot.return_value = mock_bot
    mock_bot_manager.config = {}

    payload = {"server": "irc.example.com", "user": "testuser", "message": "Hello"}
    resp = await client.post("/msg", json=payload)
    assert resp.status == 200

    call_args = mock_bot.queue_send.call_args[0][0]
    assert call_args["user"] == "testuser"
    assert call_args["channels"] == []


def test_clean_channel_list_skips_empty_and_adds_prefix():
    """Test _clean_channel_list filters empty values and prefixes '#'."""
    assert IRCBotAPI._clean_channel_list(["test", "", "  ", "#Other"]) == ["#test", "#other"]


@pytest.mark.asyncio
async def test_shutdown_request_valid_bot_manager(api_client):
    """Test shutdown with valid bot manager."""
    client, mock_bot_manager = api_client
    mock_bot_manager.bots = {"bot1": AsyncMock(), "bot2": AsyncMock()}
    resp = await client.post("/shutdown")
    assert resp.status == 200
    data = await resp.json()
    assert data == {"status": "ok"}
    for bot in mock_bot_manager.bots.values():
        bot.disconnect.assert_called_once_with("Shutting down")


@pytest.mark.asyncio
async def test_shutdown_request_no_bots(api_client):
    """Test shutdown with no bots."""
    client, mock_bot_manager = api_client
    mock_bot_manager.bots = {}
    resp = await client.post("/shutdown")
    assert resp.status == 200
    data = await resp.json()
    assert data == {"status": "ok"}


@pytest.mark.asyncio
async def test_shutdown_request_exception_during_bot_disconnection(api_client):
    """Test shutdown with exception during bot disconnection."""
    client, mock_bot_manager = api_client
    bot1 = AsyncMock()
    mock_bot_manager.bots = {"bot1": bot1}
    bot1.disconnect.side_effect = Exception("Test exception")
    with patch("dccbot.app.logger") as mock_logger:
        resp = await client.post("/shutdown")
        assert resp.status == 400
        data = await resp.json()
        assert data["status"] == "error"
        mock_logger.exception.assert_called_once()


@pytest.mark.asyncio
async def test_shutdown_request_exception_during_app_shutdown(api_client):
    """Test shutdown with exception during app shutdown."""
    client, mock_bot_manager = api_client
    mock_bot_manager.bots = {}
    with patch("aiohttp.web.Application.shutdown") as mock_shutdown:
        mock_shutdown.side_effect = Exception("Test exception")
        with patch("dccbot.app.logger") as mock_logger:
            resp = await client.post("/shutdown")
            assert resp.status == 400
            data = await resp.json()
            assert data["status"] == "error"
            mock_logger.exception.assert_called_once()


@pytest.mark.asyncio
async def test_info_success_empty_bot_manager(api_client):
    """Test info endpoint with empty bot manager."""
    # Mock bot manager with empty bots and transfers
    client, mock_bot_manager = api_client

    mock_bot_manager.bots = {}
    mock_bot_manager.transfers = {}

    # Send request and check response
    resp = await client.get("/info")
    assert resp.status == 200
    data = await resp.json()
    assert data == {"networks": [], "transfers": [], "queues": []}


@pytest.mark.asyncio
async def test_cancel_transfer_success(api_client):
    """Test successful transfer cancellation."""
    client, mock_bot_manager = api_client
    mock_bot_manager.cancel_transfer.return_value = True
    payload = {"server": "irc.example.com", "nick": "sender_nick", "filename": "file.txt"}
    resp = await client.post("/cancel", json=payload)
    assert resp.status == 200
    data = await resp.json()
    assert data["status"] == "ok"
    assert "cancelled" in data["message"].lower()
    mock_bot_manager.cancel_transfer.assert_awaited_once_with("irc.example.com", "sender_nick", "file.txt")


@pytest.mark.asyncio
async def test_cancel_transfer_not_found(api_client):
    """Test transfer cancellation when transfer not found."""
    client, mock_bot_manager = api_client
    mock_bot_manager.cancel_transfer.return_value = False
    payload = {"server": "irc.example.com", "nick": "sender_nick", "filename": "file.txt"}
    resp = await client.post("/cancel", json=payload)
    assert resp.status == 400
    data = await resp.json()
    assert data["status"] == "error"
    assert "not found" in data["message"].lower() or "not running" in data["message"].lower()
    mock_bot_manager.cancel_transfer.assert_awaited_once_with("irc.example.com", "sender_nick", "file.txt")


@pytest.mark.asyncio
async def test_cancel_transfer_exception(api_client):
    """Test transfer cancellation with exception."""
    client, mock_bot_manager = api_client
    mock_bot_manager.cancel_transfer.side_effect = Exception("Test exception")
    payload = {"server": "irc.example.com", "nick": "sender_nick", "filename": "file.txt"}
    resp = await client.post("/cancel", json=payload)
    assert resp.status == 400
    data = await resp.json()
    assert data["status"] == "error"
    assert "test exception" in data["message"].lower()
    mock_bot_manager.cancel_transfer.assert_awaited_once_with("irc.example.com", "sender_nick", "file.txt")


@pytest.mark.asyncio
async def test_info_success_with_joined_channels(api_client):
    """Test info endpoint serializes channel last_active timestamps."""
    client, mock_bot_manager = api_client

    bot = IRCBot("irc.example.com", {}, "download_path", ["mimetype"], 1000000, mock_bot_manager)
    bot.nick = "testbot"
    bot.joined_channels = {"#movies": 1_700_000_000.0}
    mock_bot_manager.bots = {"irc.example.com": bot}
    mock_bot_manager.transfers = {}

    resp = await client.get("/info")
    assert resp.status == 200
    data = await resp.json()
    assert len(data["networks"]) == 1
    channel = data["networks"][0]["channels"][0]
    assert channel["name"] == "#movies"
    assert "2023" in channel["last_active"]


@pytest.mark.asyncio
async def test_info_success_bot_manager_with_bots_and_transfers(api_client):
    """Test info endpoint with bots and transfers."""
    # Mock bot manager with bots and transfers
    client, mock_bot_manager = api_client

    bot1 = IRCBot("server1", {}, "download_path", ["mimetype1"], 1000000, mock_bot_manager)
    bot2 = IRCBot("server2", {}, "download_path", ["mimetype2"], 1000000, mock_bot_manager)
    mock_bot_manager.bots = {"server1": bot1, "server2": bot2}
    mock_bot_manager.transfers = {
        "file1": [
            {
                "server": "server1",
                "filename": "file1",
                "nick": "nick1",
                "peer_address": "1.2.3.4",
                "peer_port": 5678,
                "size": 1000,
                "bytes_received": 500,
                "start_time": 1643723400,
                "last_progress_bytes_received": 400,
                "last_progress_update": 1643723405,
                "offset": 0,
                "completed": False,
                "connected": True,
            }
        ],
        "file2": [
            {
                "server": "server2",
                "filename": "file2",
                "nick": "nick2",
                "peer_address": "1.2.3.5",
                "peer_port": 5678,
                "size": 2000,
                "bytes_received": 1000,
                "start_time": 1643723410,
                "last_progress_bytes_received": 600,
                "last_progress_update": 1643723415,
                "offset": 1000,
                "completed": True,
                "connected": False,
            }
        ],
    }

    # Send request and check response
    resp = await client.get("/info")
    assert resp.status == 200
    data = await resp.json()
    assert len(data["networks"]) == 2
    assert len(data["transfers"]) == 2
    assert data["queues"] == []


@pytest.mark.asyncio
async def test_info_success_with_pending_queues(api_client):
    """Test info endpoint surfaces per-server pending send-queue items."""
    client, mock_bot_manager = api_client

    bot = IRCBot("server1", {}, "download_path", ["mimetype1"], 1000000, mock_bot_manager)
    bot.send_queue_items = {"somebot": [{"message": "xdcc send #1", "channels": None, "queued_at": 123.0}]}
    mock_bot_manager.bots = {"server1": bot}
    mock_bot_manager.transfers = {}

    resp = await client.get("/info")
    assert resp.status == 200
    data = await resp.json()
    assert data["queues"] == [{"server": "server1", "target": "somebot", "items": [{"message": "xdcc send #1", "channels": None, "queued_at": 123.0}]}]


@pytest.mark.asyncio
async def test_cancel_missing_fields(api_client):
    """Test cancel with missing fields."""
    client, _ = api_client
    # Missing 'nick'
    payload = {"server": "irc.example.com", "filename": "file.txt"}
    resp = await client.post("/cancel", json=payload)
    assert resp.status == 422
    data = await resp.json()
    assert "nick" in data["json"]


@pytest.mark.asyncio
async def test_cancel_wrong_type(api_client):
    """Test cancel with wrong field type."""
    client, _ = api_client
    # 'nick' should be a string, not a list
    payload = {"server": "irc.example.com", "nick": ["not", "a", "string"], "filename": "file.txt"}
    resp = await client.post("/cancel", json=payload)
    assert resp.status == 422
    data = await resp.json()
    assert "nick" in data["json"]


@pytest.mark.asyncio
async def test_cancel_internal_error(api_client):
    """Test cancel with internal error."""
    client, mock_bot_manager = api_client
    mock_bot_manager.cancel_transfer.side_effect = Exception("Internal error!")
    payload = {"server": "irc.example.com", "nick": "nick", "filename": "file.txt"}
    resp = await client.post("/cancel", json=payload)
    assert resp.status == 400
    data = await resp.json()
    assert data["status"] == "error"
    assert "internal error" in data["message"].lower()


@pytest.mark.asyncio
async def test_info_no_bots_no_transfers(api_client):
    """Test info endpoint with no bots and no transfers."""
    client, mock_bot_manager = api_client
    mock_bot_manager.bots = {}
    mock_bot_manager.transfers = {}
    resp = await client.get("/info")
    assert resp.status == 200
    data = await resp.json()
    assert data == {"networks": [], "transfers": [], "queues": []}


@pytest.mark.asyncio
async def test_info_handles_partial_transfer_records(api_client):
    """Test info endpoint with pre-transfer records lacking DCC metadata."""
    client, mock_bot_manager = api_client
    mock_bot_manager.bots = {}
    mock_bot_manager.transfers = {
        "queued-file.mkv": [
            {
                "server": "irc.example.com",
                "nick": "sender",
                "start_time": 1643723410,
                "completed": False,
                "md5": "82ce0f4fe6e5c862d54dae475b8a1b82",
            }
        ]
    }

    resp = await client.get("/info")
    assert resp.status == 200
    data = await resp.json()
    assert len(data["transfers"]) == 1
    transfer = data["transfers"][0]
    assert transfer["filename"] == "queued-file.mkv"
    assert transfer["host"] == ""
    assert transfer["status"] == "started"
    assert transfer["received"] == 0
    assert transfer["size"] == 0


@pytest.mark.asyncio
async def test_root_returns_merged_index_html(api_client):
    """Test merged index page endpoint."""
    client, _ = api_client
    resp = await client.get("/")
    assert resp.status == 200
    assert resp.headers["Content-Type"].startswith("text/html")
    text = await resp.text()
    assert "<html" in text.lower()
    assert "dccbot" in text.lower()
    assert "transfers" in text.lower()
    assert "live log" in text.lower()


@pytest.mark.asyncio
async def test_legacy_log_html_not_found(api_client):
    """Legacy log page should no longer be served."""
    client, _ = api_client
    resp = await client.get("/log.html")
    assert resp.status == 404


@pytest.mark.asyncio
async def test_legacy_info_html_not_found(api_client):
    """Legacy transfers page should no longer be served."""
    client, _ = api_client
    resp = await client.get("/info.html")
    assert resp.status == 404


@pytest.mark.asyncio
async def test_info_requires_bearer_token_when_configured(aiohttp_client):
    """API info endpoint rejects missing and accepts valid bearer credentials."""
    mock_bot_manager = AsyncMock()
    mock_bot_manager.config = {"http": {"auth_token": "secret-token"}}
    mock_bot_manager.bots = {}
    mock_bot_manager.transfers = {}
    api = IRCBotAPI(config_file="config.json", bot_manager=mock_bot_manager)
    client = await aiohttp_client(api.app)

    unauthenticated = await client.get("/info")
    assert unauthenticated.status == 401
    assert unauthenticated.headers["WWW-Authenticate"] == 'Bearer realm="dccbot"'

    wrong_token = await client.get("/info", headers={"Authorization": "Bearer wrong"})
    assert wrong_token.status == 401

    authenticated = await client.get("/info", headers={"Authorization": "Bearer secret-token"})
    assert authenticated.status == 200


@pytest.mark.asyncio
async def test_control_endpoint_requires_bearer_token_when_configured(aiohttp_client):
    """Control endpoints reject unauthenticated requests before queueing work."""
    mock_bot_manager = AsyncMock()
    mock_bot_manager.config = {"http": {"auth_token": "secret-token"}}
    mock_bot_manager.get_bot.return_value = AsyncMock()
    api = IRCBotAPI(config_file="config.json", bot_manager=mock_bot_manager)
    client = await aiohttp_client(api.app)

    response = await client.post("/join", json={"server": "irc.example.com", "channel": "#test"})
    assert response.status == 401
    mock_bot_manager.get_bot.assert_not_called()
