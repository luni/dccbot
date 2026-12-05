"""Tests for IRCBotManager class."""

import asyncio
import json
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web

from dccbot.manager import IRCBotManager, cleanup_background_tasks, start_background_tasks


@pytest.fixture
def config_file():
    """Create a temporary config file for testing."""
    config = {
        "servers": {
            "irc.example.com": {
                "nick": "testbot",
                "channels": ["#test"],
            }
        },
        "default_download_path": "/tmp/downloads",
        "max_file_size": 1000000,
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        return f.name


@pytest.fixture
def manager(config_file):
    """Create an IRCBotManager instance for testing."""
    return IRCBotManager(config_file)


def test_load_config_success(manager):
    """Test successful config loading."""
    assert "servers" in manager.config
    assert manager.config["servers"].get("irc.example.com") is not None


def test_load_config_lower_cases_server_keys():
    """Test server config keys are normalized to lowercase."""
    config = {
        "servers": {
            "IRC.Example.COM": {"nick": "testbot"},
        },
        "default_download_path": "/tmp/downloads",
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    manager = IRCBotManager(config_file)
    assert manager.config["servers"].get("irc.example.com") is not None
    assert manager.config["servers"].get("IRC.Example.COM") is None


def test_load_config_lower_cases_ssend_map():
    """Test ssend_map user keys are normalized to lowercase."""
    config = {
        "servers": {"irc.example.com": {"nick": "testbot"}},
        "ssend_map": {"SomeBot": True},
        "default_download_path": "/tmp/downloads",
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    manager = IRCBotManager(config_file)
    assert "somebot" in manager.config["ssend_map"]
    assert "SomeBot" not in manager.config["ssend_map"]


def test_load_config_lower_cases_rewrite_to_ssend():
    """Test rewrite_to_ssend channel values are normalized to lowercase."""
    config = {
        "servers": {
            "irc.example.com": {
                "nick": "testbot",
                "rewrite_to_ssend": ["#Test"],
            },
        },
        "default_download_path": "/tmp/downloads",
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    manager = IRCBotManager(config_file)
    assert manager.config["servers"]["irc.example.com"]["rewrite_to_ssend"] == ["#test"]


def test_load_config_normalizes_channels_and_also_join():
    """Test channels and also_join values are normalized to lowercase."""
    config = {
        "servers": {
            "irc.example.com": {
                "nick": "testbot",
                "channels": ["#Test"],
                "also_join": {
                    "#Test": ["#Extra", "#More"],
                },
            },
        },
        "default_download_path": "/tmp/downloads",
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    manager = IRCBotManager(config_file)
    server_config = manager.config["servers"]["irc.example.com"]
    assert server_config["channels"] == ["#test"]
    assert server_config["also_join"] == {"#test": ["#extra", "#more"]}


def test_load_config_missing_servers():
    """Test config loading with missing servers key."""
    config = {"other_key": "value"}
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    with pytest.raises(ValueError, match="Missing 'servers' key"):
        IRCBotManager(config_file)


def test_load_config_invalid_json():
    """Test config loading with invalid JSON."""
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        f.write("invalid json {")
        config_file = f.name

    with pytest.raises(Exception):
        IRCBotManager(config_file)


def test_load_config_normalizes_legacy_keys(caplog):
    """Test legacy config keys are normalized to canonical names."""
    config = {
        "servers": {"irc.example.com": {"nick": "testbot"}},
        "download_path": "/tmp/legacy-downloads",
        "http": {"bind_addr": "0.0.0.0", "bind_port": 9999},
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    with caplog.at_level("WARNING"):
        manager = IRCBotManager(config_file)

    assert manager.config["default_download_path"] == "/tmp/legacy-downloads"
    assert manager.config["http"]["host"] == "0.0.0.0"
    assert manager.config["http"]["port"] == 9999
    assert "deprecated" in caplog.text.lower()


def test_load_config_rejects_invalid_http_type():
    """Test config validation rejects invalid http block type."""
    config = {
        "servers": {"irc.example.com": {"nick": "testbot"}},
        "http": "not-a-dict",
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    with pytest.raises(ValueError, match="'http' must be a dictionary"):
        IRCBotManager(config_file)


def test_load_config_rejects_invalid_http_port_type():
    """Test config validation rejects non-integer http.port."""
    config = {
        "servers": {"irc.example.com": {"nick": "testbot"}},
        "http": {"host": "127.0.0.1", "port": "8080"},
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    with pytest.raises(ValueError, match="'http.port' must be an integer"):
        IRCBotManager(config_file)


@pytest.mark.parametrize("key", ["send_queue_delay", "send_queue_cooldown", "send_queue_max_wait"])
def test_load_config_rejects_invalid_send_queue_type(key):
    """Test config validation rejects non-numeric send queue timing keys."""
    config = {
        "servers": {"irc.example.com": {"nick": "testbot"}},
        key: "not-a-number",
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    with pytest.raises(ValueError, match=f"'{key}' must be a number"):
        IRCBotManager(config_file)


def test_load_config_rejects_invalid_send_queue_max_concurrent():
    """Test config validation rejects a non-integer send_queue_max_concurrent."""
    config = {
        "servers": {"irc.example.com": {"nick": "testbot"}},
        "send_queue_max_concurrent": 2.5,
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    with pytest.raises(ValueError, match="'send_queue_max_concurrent' must be an integer"):
        IRCBotManager(config_file)


def test_send_queue_semaphore_unlimited_by_default(manager):
    """Test no semaphore is created when send_queue_max_concurrent is unset."""
    assert manager.send_queue_semaphore is None


def test_send_queue_semaphore_created_from_config():
    """Test a positive send_queue_max_concurrent creates a semaphore of that size."""
    config = {
        "servers": {"irc.example.com": {"nick": "testbot"}},
        "send_queue_max_concurrent": 2,
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    manager = IRCBotManager(config_file)
    assert isinstance(manager.send_queue_semaphore, asyncio.Semaphore)
    assert manager.send_queue_semaphore._value == 2


@pytest.mark.asyncio
async def test_get_bot_creates_new_bot(manager):
    """Test that get_bot creates a new bot if it doesn't exist."""
    with patch("dccbot.manager.IRCBot") as mock_ircbot:
        mock_bot = AsyncMock()
        mock_ircbot.return_value = mock_bot

        bot = await manager.get_bot("irc.example.com")
        assert bot == mock_bot
        mock_bot.connect.assert_called_once()


@pytest.mark.asyncio
async def test_get_bot_returns_existing_bot(manager):
    """Test that get_bot returns existing bot."""
    with patch("dccbot.manager.IRCBot") as mock_ircbot:
        mock_bot = AsyncMock()
        mock_ircbot.return_value = mock_bot

        bot1 = await manager.get_bot("irc.example.com")
        bot2 = await manager.get_bot("irc.example.com")
        assert bot1 == bot2
        # connect should only be called once
        assert mock_bot.connect.call_count == 1


@pytest.mark.asyncio
async def test_get_bot_matches_mixed_case_server(manager):
    """Test that get_bot is case-insensitive for server addresses."""
    with patch("dccbot.manager.IRCBot") as mock_ircbot:
        mock_bot = AsyncMock()
        mock_ircbot.return_value = mock_bot

        bot1 = await manager.get_bot("irc.example.com")
        bot2 = await manager.get_bot("IRC.Example.COM")
        bot3 = await manager.get_bot("irc.Example.Com")
        assert bot1 == bot2 == bot3
        # connect should only be called once despite different cases
        assert mock_bot.connect.call_count == 1


@pytest.mark.asyncio
async def test_get_bot_unknown_server(manager):
    """Test get_bot with unknown server and no default config."""
    with pytest.raises(ValueError, match="No configuration found"):
        await manager.get_bot("unknown.server")


@pytest.mark.asyncio
async def test_get_bot_connect_failure_not_cached(manager):
    """Test failed bot connection does not leave stale cache entry."""
    with patch("dccbot.manager.IRCBot") as mock_ircbot:
        mock_bot = AsyncMock()
        mock_bot.connect.side_effect = RuntimeError("connect failed")
        mock_ircbot.return_value = mock_bot

        with pytest.raises(RuntimeError, match="connect failed"):
            await manager.get_bot("irc.example.com")

        assert manager.bots.get("irc.example.com") is None


@pytest.mark.asyncio
async def test_get_bot_with_default_config():
    """Test get_bot with default server config."""
    config = {
        "servers": {},
        "default_server_config": {
            "nick": "defaultbot",
        },
        "default_download_path": "/tmp/downloads",
    }
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
        json.dump(config, f)
        config_file = f.name

    manager = IRCBotManager(config_file)

    with patch("dccbot.manager.IRCBot") as mock_ircbot:
        mock_bot = AsyncMock()
        mock_ircbot.return_value = mock_bot

        bot = await manager.get_bot("any.server")
        assert bot == mock_bot


@pytest.mark.asyncio
async def test_cancel_transfer_success(manager):
    """Test successful transfer cancellation."""
    mock_bot = MagicMock()
    mock_dcc = MagicMock()
    transfer = {
        "filename": "test.txt",
        "status": "in_progress",
        "nick": "sender",
    }
    mock_bot.current_transfers = {mock_dcc: transfer}
    manager.bots = {"irc.example.com": mock_bot}
    manager.transfers = {
        "test.txt": [
            {
                "server": "irc.example.com",
                "status": "in_progress",
                "nick": "sender",
            }
        ]
    }

    result = await manager.cancel_transfer("irc.example.com", "sender", "test.txt")
    assert result is True
    assert transfer["status"] == "cancelled"
    assert transfer["error"] == "Cancelled by user"
    mock_dcc.disconnect.assert_called_once()


@pytest.mark.asyncio
async def test_cancel_transfer_matches_mixed_case_server(manager):
    """Test cancel_transfer is case-insensitive for server addresses."""
    mock_bot = MagicMock()
    mock_dcc = MagicMock()
    transfer = {
        "filename": "test.txt",
        "status": "in_progress",
        "nick": "sender",
    }
    mock_bot.current_transfers = {mock_dcc: transfer}
    manager.bots = {"irc.example.com": mock_bot}
    manager.transfers = {
        "test.txt": [
            {
                "server": "IRC.Example.COM",
                "status": "in_progress",
                "nick": "sender",
            }
        ]
    }

    result = await manager.cancel_transfer("IRC.Example.COM", "sender", "test.txt")
    assert result is True
    assert transfer["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cancel_transfer_matches_mixed_case_nick(manager):
    """Test cancel_transfer is case-insensitive for nicks."""
    mock_bot = MagicMock()
    mock_dcc = MagicMock()
    transfer = {
        "filename": "test.txt",
        "status": "in_progress",
        "nick": "Sender",
    }
    mock_bot.current_transfers = {mock_dcc: transfer}
    manager.bots = {"irc.example.com": mock_bot}
    manager.transfers = {
        "test.txt": [
            {
                "server": "irc.example.com",
                "status": "in_progress",
                "nick": "SeNdEr",
            }
        ]
    }

    result = await manager.cancel_transfer("irc.example.com", "sender", "test.txt")
    assert result is True
    assert transfer["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cancel_transfer_started_status(manager):
    """Test cancel_transfer works for transfers that have not received data yet."""
    mock_bot = MagicMock()
    mock_dcc = MagicMock()
    transfer = {
        "filename": "test.txt",
        "status": "started",
        "nick": "sender",
    }
    mock_bot.current_transfers = {mock_dcc: transfer}
    manager.bots = {"irc.example.com": mock_bot}

    result = await manager.cancel_transfer("irc.example.com", "sender", "test.txt")
    assert result is True
    assert transfer["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cancel_transfer_started_status_in_manager_transfers(manager):
    """Test cancel updates a started record in manager.transfers."""
    mock_bot = MagicMock()
    mock_dcc = MagicMock()
    transfer = {
        "filename": "test.txt",
        "status": "started",
        "nick": "sender",
    }
    mock_bot.current_transfers = {mock_dcc: transfer}
    manager.bots = {"irc.example.com": mock_bot}
    manager.transfers = {
        "test.txt": [
            {
                "server": "irc.example.com",
                "status": "started",
                "nick": "sender",
            }
        ]
    }

    result = await manager.cancel_transfer("irc.example.com", "sender", "test.txt")
    assert result is True
    assert manager.transfers["test.txt"][0]["status"] == "cancelled"
    assert manager.transfers["test.txt"][0]["error"] == "Cancelled by user"


@pytest.mark.asyncio
async def test_cancel_transfer_not_found(manager):
    """Test transfer cancellation when transfer not found."""
    mock_bot = MagicMock()
    mock_bot.current_transfers = {}
    manager.bots = {"irc.example.com": mock_bot}

    result = await manager.cancel_transfer("irc.example.com", "sender", "test.txt")
    assert result is False


@pytest.mark.asyncio
async def test_cancel_transfer_bot_not_found(manager):
    """Test transfer cancellation when bot not found."""
    result = await manager.cancel_transfer("unknown.server", "sender", "test.txt")
    assert result is False


@pytest.mark.asyncio
async def test_cancel_transfer_disconnect_exception(manager):
    """Test transfer cancellation with disconnect exception."""
    mock_bot = MagicMock()
    mock_dcc = MagicMock()
    mock_dcc.disconnect.side_effect = Exception("Disconnect failed")
    transfer = {
        "filename": "test.txt",
        "status": "in_progress",
        "nick": "sender",
    }
    mock_bot.current_transfers = {mock_dcc: transfer}
    manager.bots = {"irc.example.com": mock_bot}

    result = await manager.cancel_transfer("irc.example.com", "sender", "test.txt")
    assert result is True
    assert transfer["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cleanup_transfers(manager):
    """Test cleanup of old transfers."""
    import time

    old_time = time.time() - 100000  # Very old
    manager.transfers = {
        "old_file.txt": [
            {
                "start_time": old_time,
            }
        ],
        "new_file.txt": [
            {
                "start_time": time.time(),
            }
        ],
    }
    manager.transfer_list_timeout = 86400

    await manager._cleanup_transfers()

    assert "old_file.txt" not in manager.transfers
    assert "new_file.txt" in manager.transfers


@pytest.mark.asyncio
async def test_cleanup_bots_idle_server(manager):
    """Test cleanup of idle servers."""
    import time

    mock_bot = AsyncMock()
    mock_bot.joined_channels = {}
    mock_bot.current_transfers = {}
    mock_bot.command_queue = MagicMock()
    mock_bot.command_queue.empty.return_value = True
    mock_bot.send_queue_items = {}
    mock_bot.last_active = time.time() - 2000
    mock_bot.cleanup = AsyncMock()

    manager.bots = {"irc.example.com": mock_bot}
    manager.server_idle_timeout = 1800

    await manager._cleanup_bots()

    mock_bot.disconnect.assert_called_once_with("Idle timeout")
    assert manager.bots.get("irc.example.com") is None


@pytest.mark.asyncio
async def test_cleanup_bots_keeps_server_with_pending_sends(manager):
    """Test that a server with queued xdcc sends is not disconnected as idle."""
    import time

    mock_bot = AsyncMock()
    mock_bot.joined_channels = {}
    mock_bot.current_transfers = {}
    mock_bot.command_queue = MagicMock()
    mock_bot.command_queue.empty.return_value = True
    mock_bot.send_queue_items = {"somebot": [{"message": "xdcc send #2"}]}
    mock_bot.last_active = time.time() - 2000
    mock_bot.cleanup = AsyncMock()

    manager.bots = {"irc.example.com": mock_bot}
    manager.server_idle_timeout = 1800

    await manager._cleanup_bots()

    mock_bot.disconnect.assert_not_called()
    assert manager.bots.get("irc.example.com") is mock_bot


@pytest.mark.asyncio
async def test_cleanup_bots_active_server(manager):
    """Test that active servers are not cleaned up."""
    import time

    mock_bot = AsyncMock()
    mock_bot.joined_channels = {"#test": time.time()}
    mock_bot.current_transfers = {}
    mock_bot.command_queue = MagicMock()
    mock_bot.command_queue.empty.return_value = True
    mock_bot.last_active = time.time()
    mock_bot.cleanup = AsyncMock()

    manager.bots = {"irc.example.com": mock_bot}
    manager.server_idle_timeout = 1800

    await manager._cleanup_bots()

    mock_bot.disconnect.assert_not_called()
    assert manager.bots.get("irc.example.com") is mock_bot


@pytest.mark.asyncio
async def test_cleanup_bots_uses_channel_idle_timeout(manager):
    """bot.cleanup must get the channel timeout, not the server timeout."""
    import time

    mock_bot = AsyncMock()
    mock_bot.joined_channels = {"#test": time.time()}
    mock_bot.current_transfers = {}
    mock_bot.command_queue = MagicMock()
    mock_bot.command_queue.empty.return_value = True
    mock_bot.send_queue_items = {}
    mock_bot.last_active = time.time()
    mock_bot.cleanup = AsyncMock()

    manager.bots = {"irc.example.com": mock_bot}
    manager.server_idle_timeout = 9999
    manager.channel_idle_timeout = 42
    manager.resume_timeout = 7

    await manager._cleanup_bots()

    mock_bot.cleanup.assert_awaited_once_with(42, 7)


def test_get_md5(tmp_path):
    """Test MD5 calculation."""
    test_file = tmp_path / "test.txt"
    test_file.write_text("Hello, World!")

    md5_hash = IRCBotManager.get_md5(str(test_file))
    # MD5 of "Hello, World!" is 65a8e27d8879283831b664bd8b7f0ad4
    assert md5_hash == "65a8e27d8879283831b664bd8b7f0ad4"


@pytest.mark.asyncio
async def test_check_queue_processor(manager, tmp_path):
    """Test MD5 check queue processor."""
    test_file = tmp_path / "test.txt"
    test_file.write_text("test content")

    transfer_job = {
        "id": "test-id",
        "filename": "test.txt",
        "file_path": str(test_file),
    }

    manager.transfers = {
        "test.txt": [
            {
                "id": "test-id",
            }
        ]
    }

    await manager.md5_check_queue.put(transfer_job)

    # Create a task and let it process one item
    task = asyncio.create_task(manager.check_queue_processor(asyncio.get_running_loop(), manager.md5_check_queue))
    await asyncio.sleep(0.2)
    task.cancel()

    try:
        await task
    except asyncio.CancelledError:
        pass

    # Check that MD5 was calculated
    assert "file_md5" in manager.transfers["test.txt"][0]


@pytest.mark.asyncio
async def test_check_queue_processor_handles_partial_transfer_record(manager, tmp_path):
    """Test MD5 queue processor does not crash on sparse transfer records."""
    test_file = tmp_path / "test_sparse.txt"
    test_file.write_text("test content")

    transfer_job = {
        "id": "missing-id-reference",
        "filename": "test_sparse.txt",
        "file_path": str(test_file),
    }
    manager.transfers = {
        "test_sparse.txt": [
            {
                "server": "irc.example.com",
            }
        ]
    }

    await manager.md5_check_queue.put(transfer_job)
    task = asyncio.create_task(manager.check_queue_processor(asyncio.get_running_loop(), manager.md5_check_queue))
    await asyncio.sleep(0.2)
    task.cancel()
    await task

    # Entry should be normalized but untouched for MD5 due to non-matching job id.
    assert manager.transfers["test_sparse.txt"][0]["filename"] == "test_sparse.txt"
    assert "file_md5" in manager.transfers["test_sparse.txt"][0]


@pytest.mark.asyncio
async def test_start_background_tasks():
    """Test starting background tasks."""
    app = web.Application()
    mock_manager = MagicMock()
    mock_manager.cleanup = AsyncMock(return_value=None)
    mock_manager.check_queue_processor = AsyncMock(return_value=None)
    mock_manager.extract_queue_processor = AsyncMock(return_value=None)
    mock_manager.md5_check_queue = asyncio.Queue()
    mock_manager.extract_queue = asyncio.Queue()
    app["bot_manager"] = mock_manager

    await start_background_tasks(app)

    assert "cleanup_task" in app
    assert "queue_processor_task" in app
    assert "extract_processor_task" in app

    # Cancel tasks to clean up
    app["cleanup_task"].cancel()
    app["queue_processor_task"].cancel()
    app["extract_processor_task"].cancel()
    try:
        await app["cleanup_task"]
    except asyncio.CancelledError:
        pass
    try:
        await app["queue_processor_task"]
    except asyncio.CancelledError:
        pass
    try:
        await app["extract_processor_task"]
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_cleanup_background_tasks_handles_cancelled_errors():
    """Test cleanup_background_tasks suppresses task cancellation exceptions."""
    app = web.Application()

    async def _never() -> None:
        await asyncio.Future()

    cleanup_task = asyncio.create_task(_never())
    queue_task = asyncio.create_task(_never())
    extract_task = asyncio.create_task(_never())
    app["cleanup_task"] = cleanup_task
    app["queue_processor_task"] = queue_task
    app["extract_processor_task"] = extract_task

    await cleanup_background_tasks(app)


@pytest.mark.asyncio
async def test_extract_queue_processor(manager, tmp_path):
    """Test extract queue processor extracts archives and updates records."""
    import zipfile

    archive = tmp_path / "pack.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("file.txt", b"content")

    transfer_job = {
        "id": "extract-id",
        "filename": "pack.zip",
        "file_path": str(archive),
    }
    manager.transfers = {
        "pack.zip": [
            {
                "id": "extract-id",
            }
        ]
    }

    await manager.extract_queue.put(transfer_job)
    task = asyncio.create_task(manager.extract_queue_processor(asyncio.get_running_loop(), manager.extract_queue))
    await asyncio.sleep(0.2)
    task.cancel()

    try:
        await task
    except asyncio.CancelledError:
        pass

    record = manager.transfers["pack.zip"][0]
    assert record["extract_status"] == "completed"
    assert record["extracted_files"] == ["file.txt"]
    assert (tmp_path / "file.txt").read_bytes() == b"content"


@pytest.mark.asyncio
async def test_extract_queue_processor_marks_failure(manager, tmp_path):
    """A corrupt archive marks the transfer record's extract_status as failed."""
    archive = tmp_path / "broken.tar"
    archive.write_bytes(b"not a tar")

    transfer_job = {
        "id": "extract-fail-id",
        "filename": "broken.tar",
        "file_path": str(archive),
    }
    manager.transfers = {"broken.tar": [{"id": "extract-fail-id"}]}

    await manager.extract_queue.put(transfer_job)
    task = asyncio.create_task(manager.extract_queue_processor(asyncio.get_running_loop(), manager.extract_queue))
    await asyncio.sleep(0.2)
    task.cancel()

    try:
        await task
    except asyncio.CancelledError:
        pass

    record = manager.transfers["broken.tar"][0]
    assert record["extract_status"] == "failed"
    assert record["extract_error"]


@pytest.mark.asyncio
async def test_md5_processor_chains_extract_for_archive(manager, tmp_path):
    """After hashing, the MD5 processor queues eligible archives for extraction."""
    archive = tmp_path / "pack.zip"
    archive.write_bytes(b"pk-content")
    manager.config["auto_extract"] = True

    transfer_job = {
        "id": "md5-extract-id",
        "filename": "pack.zip",
        "file_path": str(archive),
        "md5": "abc",
    }
    manager.transfers = {"pack.zip": [{"id": "md5-extract-id"}]}

    await manager.md5_check_queue.put(transfer_job)
    task = asyncio.create_task(manager.check_queue_processor(asyncio.get_running_loop(), manager.md5_check_queue))
    await asyncio.sleep(0.2)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert manager.transfers["pack.zip"][0]["file_md5"]
    assert manager.extract_queue.qsize() == 1
    assert await manager.extract_queue.get() is transfer_job


@pytest.mark.asyncio
async def test_md5_processor_skips_extract_when_disabled(manager, tmp_path):
    """Without auto_extract the MD5 processor does not queue extraction."""
    archive = tmp_path / "pack.zip"
    archive.write_bytes(b"pk-content")

    transfer_job = {
        "id": "md5-no-extract-id",
        "filename": "pack.zip",
        "file_path": str(archive),
        "md5": "abc",
    }

    await manager.md5_check_queue.put(transfer_job)
    task = asyncio.create_task(manager.check_queue_processor(asyncio.get_running_loop(), manager.md5_check_queue))
    await asyncio.sleep(0.2)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert manager.extract_queue.qsize() == 0


@pytest.mark.asyncio
async def test_extract_queue_processor_unexpected_error_not_stuck(manager, tmp_path):
    """An unexpected exception inside extract_recursive must not leave
    extract_status stuck at 'in_progress'."""
    archive = tmp_path / "pack.zip"
    archive.write_bytes(b"whatever")

    transfer_job = {
        "id": "extract-raise-id",
        "filename": "pack.zip",
        "file_path": str(archive),
    }
    manager.transfers = {"pack.zip": [{"id": "extract-raise-id"}]}

    with patch("dccbot.manager.extract_recursive", side_effect=RuntimeError("boom")):
        await manager.extract_queue.put(transfer_job)
        task = asyncio.create_task(manager.extract_queue_processor(asyncio.get_running_loop(), manager.extract_queue))
        await asyncio.sleep(0.2)
        task.cancel()

    try:
        await task
    except asyncio.CancelledError:
        pass

    record = manager.transfers["pack.zip"][0]
    assert record["extract_status"] == "failed"
    assert "boom" in record["extract_error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["auto_extract", "auto_extract_delete_archives", "auto_extract_flatten"])
async def test_load_config_rejects_invalid_auto_extract_bool(config_file_factory, key):
    """Non-boolean auto_extract flags are rejected."""
    path = config_file_factory({"servers": {}, key: "yes"})
    with pytest.raises(ValueError, match=f"'{key}' must be a boolean"):
        IRCBotManager(path)


@pytest.mark.asyncio
async def test_load_config_rejects_invalid_auto_extract_max_depth(config_file_factory):
    """Non-integer auto_extract_max_depth is rejected."""
    path = config_file_factory({"servers": {}, "auto_extract_max_depth": "3"})
    with pytest.raises(ValueError, match="'auto_extract_max_depth' must be an integer"):
        IRCBotManager(path)


@pytest.mark.asyncio
async def test_load_config_rejects_invalid_auto_extract_formats_type(config_file_factory):
    """Non-list auto_extract_formats is rejected."""
    path = config_file_factory({"servers": {}, "auto_extract_formats": "tar,zip"})
    with pytest.raises(ValueError, match="'auto_extract_formats' must be a list of strings"):
        IRCBotManager(path)


@pytest.mark.asyncio
async def test_load_config_rejects_unknown_auto_extract_formats(config_file_factory):
    """Unknown archive format names are rejected."""
    path = config_file_factory({"servers": {}, "auto_extract_formats": ["tar", "lha"]})
    with pytest.raises(ValueError, match="'auto_extract_formats' contains unsupported formats: lha"):
        IRCBotManager(path)


@pytest.mark.asyncio
async def test_load_config_accepts_auto_extract_formats(config_file_factory):
    """A valid subset of formats is accepted."""
    path = config_file_factory({"servers": {}, "auto_extract_formats": ["zip", "7z"]})
    manager = IRCBotManager(path)
    assert manager.config["auto_extract_formats"] == ["zip", "7z"]


@pytest.mark.asyncio
async def test_extract_queue_processor_respects_enabled_formats(manager, tmp_path):
    """The processor skips extraction when the format is not enabled."""
    import zipfile

    manager.config["auto_extract_formats"] = ["tar"]
    archive = tmp_path / "pack.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("file.txt", b"content")

    transfer_job = {
        "id": "extract-fmt-id",
        "filename": "pack.zip",
        "file_path": str(archive),
    }
    manager.transfers = {"pack.zip": [{"id": "extract-fmt-id"}]}

    await manager.extract_queue.put(transfer_job)
    task = asyncio.create_task(manager.extract_queue_processor(asyncio.get_running_loop(), manager.extract_queue))
    await asyncio.sleep(0.2)
    task.cancel()

    try:
        await task
    except asyncio.CancelledError:
        pass

    record = manager.transfers["pack.zip"][0]
    assert record["extract_status"] == "completed"
    assert record["extracted_files"] == []
    assert not (tmp_path / "file.txt").exists()


def test_queue_extract_if_eligible(manager):
    """queue_extract_if_eligible enqueues an archive transfer exactly once."""
    manager.config["auto_extract"] = True
    transfer = {"filename": "pack.zip", "file_path": "/tmp/dl/pack.zip"}

    assert manager.queue_extract_if_eligible(transfer) is True
    assert manager.extract_queue.qsize() == 1
    # Second call (e.g. late MD5 job after direct post-completion queue) is a no-op.
    assert manager.queue_extract_if_eligible(transfer) is False
    assert manager.extract_queue.qsize() == 1


def test_queue_extract_if_eligible_gates(manager):
    """queue_extract_if_eligible rejects disabled/non-archive/missing-path transfers."""
    manager.config["auto_extract"] = False
    transfer = {"filename": "pack.zip", "file_path": "/tmp/dl/pack.zip"}
    assert manager.queue_extract_if_eligible(transfer) is False

    manager.config["auto_extract"] = True
    assert manager.queue_extract_if_eligible({"filename": "a.txt", "file_path": "/tmp/dl/a.txt"}) is False
    assert manager.queue_extract_if_eligible({"filename": "pack.zip"}) is False
    assert manager.extract_queue.qsize() == 0


@pytest.mark.asyncio
async def test_cleanup_transfers_keeps_active_records(manager):
    """Records still tracked by a live DCC connection never expire."""
    import time

    active = {"filename": "f.bin", "start_time": time.time() - 999999, "status": "in_progress"}
    stale = {"filename": "g.bin", "start_time": time.time() - 999999, "status": "failed"}
    manager.transfers = {"f.bin": [active], "g.bin": [stale]}
    manager.transfer_list_timeout = 10

    bot = MagicMock()
    bot.current_transfers = {MagicMock(): active}
    manager.bots = {"irc.example.com": bot}

    await manager._cleanup_transfers()

    assert manager.transfers["f.bin"] == [active]
    assert "g.bin" not in manager.transfers

    # Once the connection ends, the record expires normally.
    bot.current_transfers = {}
    await manager._cleanup_transfers()
    assert "f.bin" not in manager.transfers


def test_validate_reconnect_max_attempts_must_be_int(manager):
    """reconnect_max_attempts is validated as an integer."""
    manager.config = {"servers": {}, "reconnect_max_attempts": "five"}
    with pytest.raises(ValueError, match="reconnect_max_attempts"):
        manager._validate_transfer_keys(manager.config)


def test_load_config_rejects_invalid_http_auth_token(config_file_factory):
    """Non-string http.auth_token values are rejected."""
    path = config_file_factory({"servers": {}, "http": {"auth_token": 123}})
    with pytest.raises(ValueError, match="'http.auth_token' must be a non-empty string without leading or trailing whitespace, or null"):
        IRCBotManager(path)


def test_load_config_rejects_http_auth_token_with_outer_whitespace(config_file_factory):
    """Tokens with leading or trailing whitespace are rejected."""
    path = config_file_factory({"servers": {}, "http": {"auth_token": " secret"}})
    with pytest.raises(ValueError, match="without leading or trailing whitespace"):
        IRCBotManager(path)
