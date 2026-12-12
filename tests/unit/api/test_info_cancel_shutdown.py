"""Info, cancel, shutdown, and static endpoint tests."""

from unittest.mock import AsyncMock, patch

import pytest

from dccbot.app import IRCBotAPI
from dccbot.ircbot import IRCBot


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
