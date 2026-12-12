"""Finalization tests for TransferHandler."""

import asyncio
import struct
import time
from unittest.mock import MagicMock, mock_open, patch

import pytest

from dccbot.transfer_handler import TransferHandler


from tests.unit.transfer_handler.helpers import _make_bot_with_transfer, _make_transfer


def test_on_dcc_disconnect_unknown_connection():
    """Test unknown disconnect events are ignored safely."""
    dcc = MagicMock()
    bot = MagicMock()
    bot.current_transfers = {}
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = []

    handler.on_dcc_disconnect(dcc, event)
    dcc.disconnect.assert_not_called()


@pytest.mark.asyncio
async def test_on_dcc_disconnect_completed_marks_status(tmp_path):
    """Test disconnect handling sets completed status for successful transfer."""
    dcc = MagicMock()
    file_path = tmp_path / "file.bin"
    file_path.write_bytes(b"x" * 4)
    transfer = _make_transfer(size=4)
    transfer["bytes_received"] = 4
    transfer["file_path"] = str(file_path)
    transfer["md5"] = None
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = []

    with patch.object(asyncio, "get_event_loop") as mock_get_loop:
        mock_get_loop.return_value = MagicMock()
        handler.on_dcc_disconnect(dcc, event)

    assert transfer["status"] == "completed"
    assert transfer.get("completed")


def test_on_dcc_disconnect_missing_file_sets_error():
    """Test missing output files mark transfer as error."""
    dcc = MagicMock()
    transfer = _make_transfer(size=4)
    transfer["file_path"] = "/tmp/definitely-missing-file.bin"
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = []

    with patch("os.path.exists", return_value=False):
        handler.on_dcc_disconnect(dcc, event)

    assert transfer["status"] == "error"
    assert "does not exist" in transfer["error"]


def test_on_dcc_disconnect_preserves_cancelled_status(tmp_path):
    """Test disconnect does not overwrite an already cancelled transfer."""
    dcc = MagicMock()
    file_path = tmp_path / "file.bin"
    file_path.write_bytes(b"x" * 4)
    transfer = _make_transfer(size=4)
    transfer["bytes_received"] = 4
    transfer["file_path"] = str(file_path)
    transfer["status"] = "cancelled"
    transfer["error"] = "Cancelled by user"
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = []

    handler.on_dcc_disconnect(dcc, event)
    assert transfer["status"] == "cancelled"
    assert transfer["error"] == "Cancelled by user"
    assert dcc not in bot.current_transfers


def test_on_dcc_disconnect_size_mismatch_sets_failed(tmp_path):
    """Test size mismatch marks transfer as failed."""
    dcc = MagicMock()
    file_path = tmp_path / "file.bin"
    file_path.write_bytes(b"x" * 3)
    transfer = _make_transfer(size=4)
    transfer["bytes_received"] = 3
    transfer["file_path"] = str(file_path)
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = []

    handler.on_dcc_disconnect(dcc, event)
    assert transfer["status"] == "failed"
    assert "size mismatch" in transfer["error"]


def test_on_dcc_disconnect_rename_success(tmp_path):
    """Test successful rename when incomplete suffix is configured."""
    dcc = MagicMock()
    file_path = tmp_path / "file.bin.incomplete"
    file_path.write_bytes(b"x" * 4)
    transfer = _make_transfer(size=4)
    transfer["bytes_received"] = 4
    transfer["file_path"] = str(file_path)
    bot = _make_bot_with_transfer(dcc, transfer)
    bot.config = {"incomplete_suffix": ".incomplete"}
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = []

    handler.on_dcc_disconnect(dcc, event)
    assert transfer["file_path"].endswith("file.bin")


def test_on_dcc_disconnect_md5_enqueue_and_rename_error(tmp_path):
    """Test md5 enqueue path and rename error handling on completed transfers."""
    dcc = MagicMock()
    file_path = tmp_path / "file.bin.incomplete"
    file_path.write_bytes(b"x" * 4)
    transfer = _make_transfer(size=4)
    transfer["bytes_received"] = 4
    transfer["file_path"] = str(file_path)
    transfer["md5"] = "abc"
    bot = _make_bot_with_transfer(dcc, transfer)
    bot.config = {"incomplete_suffix": ".incomplete"}
    bot._add_md5_check_queue_item = MagicMock()
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = []

    with patch("os.rename", side_effect=OSError("rename failed")), patch("asyncio.create_task") as mock_create_task:
        handler.on_dcc_disconnect(dcc, event)

    mock_create_task.assert_called_once()
    assert transfer["status"] == "completed"


def test_on_dcc_disconnect_clears_connected(tmp_path):
    """Disconnect should mark the transfer as no longer connected."""
    dcc = MagicMock()
    file_path = tmp_path / "file.bin"
    file_path.write_bytes(b"x" * 4)
    transfer = _make_transfer(size=4)
    transfer["bytes_received"] = 4
    transfer["file_path"] = str(file_path)
    transfer["connected"] = True
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = []

    handler.on_dcc_disconnect(dcc, event)
    assert transfer["connected"] is False


def test_abort_transfer_without_registration_does_not_raise():
    """Aborting an unregistered connection must not raise KeyError."""
    dcc = MagicMock()
    bot = MagicMock()
    bot.current_transfers = {}
    handler = TransferHandler(bot)
    transfer = _make_transfer()
    transfer["connected"] = True

    handler._abort_transfer(dcc, transfer, "boom", "failed")
    assert transfer["status"] == "failed"
    assert transfer["connected"] is False


def test_finalize_cancelled_transfer_without_registration(tmp_path):
    """Finalizing a cancelled transfer whose dcc is gone must not raise."""
    dcc = MagicMock()
    bot = MagicMock()
    bot.current_transfers = {}
    handler = TransferHandler(bot)
    transfer = _make_transfer()
    transfer["status"] = "cancelled"

    handler._finalize_transfer(dcc, transfer)
    assert transfer["status"] == "cancelled"


def test_finalize_completed_transfer_without_registration(tmp_path):
    """Finalizing a completed transfer whose dcc is gone must not raise."""
    dcc = MagicMock()
    bot = MagicMock()
    bot.current_transfers = {}
    bot.config = {}
    handler = TransferHandler(bot)
    file_path = tmp_path / "file.bin"
    file_path.write_bytes(b"x" * 4)
    transfer = _make_transfer(size=4)
    transfer["bytes_received"] = 4
    transfer["file_path"] = str(file_path)

    handler._finalize_transfer(dcc, transfer)
    assert transfer["status"] == "completed"


def test_mark_failure_preserves_existing_error():
    """_mark_failure must not overwrite an already-errored transfer."""
    bot = MagicMock()
    handler = TransferHandler(bot)
    transfer = _make_transfer()
    transfer["status"] = "error"
    transfer["error"] = "original error"

    handler._mark_failure(transfer, "failed", "new error")
    assert transfer["status"] == "error"
    assert transfer["error"] == "original error"


def test_finalize_stat_failure_reports_error(tmp_path):
    """A getsize OSError during finalize marks the transfer errored."""
    dcc = MagicMock()
    file_path = tmp_path / "file.bin"
    file_path.write_bytes(b"x" * 4)
    transfer = _make_transfer(size=4)
    transfer["bytes_received"] = 4
    transfer["file_path"] = str(file_path)
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = []

    with patch("os.path.getsize", side_effect=OSError("gone")):
        handler.on_dcc_disconnect(dcc, event)

    assert transfer["status"] == "error"
    assert "Cannot stat" in transfer["error"]


def test_finalize_missing_file_error_contains_path():
    """Missing-file error message should include the file path."""
    dcc = MagicMock()
    transfer = _make_transfer(size=4)
    transfer["file_path"] = "/tmp/definitely-missing-file.bin"
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = []

    with patch("os.path.exists", return_value=False):
        handler.on_dcc_disconnect(dcc, event)

    assert "/tmp/definitely-missing-file.bin" in transfer["error"]


def test_mark_complete_enqueues_md5_with_transfer(tmp_path):
    """MD5 queueing receives the transfer dict, and a real coroutine."""
    dcc = MagicMock()
    file_path = tmp_path / "file.bin"
    file_path.write_bytes(b"x" * 4)
    transfer = _make_transfer(size=4)
    transfer["bytes_received"] = 4
    transfer["file_path"] = str(file_path)
    transfer["md5"] = "deadbeef"
    bot = _make_bot_with_transfer(dcc, transfer)
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = []

    with patch("asyncio.create_task") as mock_create_task:
        handler.on_dcc_disconnect(dcc, event)

    bot._add_md5_check_queue_item.assert_called_once_with(transfer)
    mock_create_task.assert_called_once_with(bot._add_md5_check_queue_item.return_value)


def test_mark_complete_enqueues_extract_for_archive(tmp_path):
    """auto_extract config queues archives for extraction after completion."""
    dcc = MagicMock()
    file_path = tmp_path / "pack.tar"
    file_path.write_bytes(b"x" * 4)
    transfer = _make_transfer(size=4)
    transfer["bytes_received"] = 4
    transfer["file_path"] = str(file_path)
    transfer["filename"] = "pack.tar"
    transfer["md5"] = None
    bot = _make_bot_with_transfer(dcc, transfer)
    bot.config = {"auto_extract": True}
    bot._add_extract_queue_item = MagicMock()
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = []

    with patch("asyncio.create_task") as mock_create_task:
        handler.on_dcc_disconnect(dcc, event)

    bot._add_extract_queue_item.assert_called_once_with(transfer)
    mock_create_task.assert_called_once_with(bot._add_extract_queue_item.return_value)


def test_mark_complete_defers_extract_when_md5_announced(tmp_path):
    """With an announced MD5, extraction is queued by the MD5 processor
    after hashing - not directly from _mark_complete."""
    dcc = MagicMock()
    file_path = tmp_path / "pack.tar"
    file_path.write_bytes(b"x" * 4)
    transfer = _make_transfer(size=4)
    transfer["bytes_received"] = 4
    transfer["file_path"] = str(file_path)
    transfer["filename"] = "pack.tar"
    transfer["md5"] = "deadbeef"
    bot = _make_bot_with_transfer(dcc, transfer)
    bot.config = {"auto_extract": True}
    bot._add_extract_queue_item = MagicMock()
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = []

    with patch("asyncio.create_task") as mock_create_task:
        handler.on_dcc_disconnect(dcc, event)

    # Only the MD5 job is queued; extraction follows after hashing.
    bot._add_extract_queue_item.assert_not_called()
    mock_create_task.assert_called_once_with(bot._add_md5_check_queue_item.return_value)


def test_mark_complete_skips_extract_for_non_archive(tmp_path):
    """auto_extract does not queue non-archive filenames."""
    dcc = MagicMock()
    file_path = tmp_path / "movie.mkv"
    file_path.write_bytes(b"x" * 4)
    transfer = _make_transfer(size=4)
    transfer["bytes_received"] = 4
    transfer["file_path"] = str(file_path)
    transfer["filename"] = "movie.mkv"
    transfer["md5"] = None
    bot = _make_bot_with_transfer(dcc, transfer)
    bot.config = {"auto_extract": True}
    bot._add_extract_queue_item = MagicMock()
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = []

    with patch("asyncio.create_task") as mock_create_task:
        handler.on_dcc_disconnect(dcc, event)

    bot._add_extract_queue_item.assert_not_called()
    mock_create_task.assert_not_called()


def test_mark_complete_extract_disabled_by_default(tmp_path):
    """Without auto_extract config nothing is queued."""
    dcc = MagicMock()
    file_path = tmp_path / "pack.tar"
    file_path.write_bytes(b"x" * 4)
    transfer = _make_transfer(size=4)
    transfer["bytes_received"] = 4
    transfer["file_path"] = str(file_path)
    transfer["filename"] = "pack.tar"
    transfer["md5"] = None
    bot = _make_bot_with_transfer(dcc, transfer)
    bot._add_extract_queue_item = MagicMock()
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = []

    with patch("asyncio.create_task") as mock_create_task:
        handler.on_dcc_disconnect(dcc, event)

    bot._add_extract_queue_item.assert_not_called()
    mock_create_task.assert_not_called()


def test_mark_complete_extract_formats_filter(tmp_path):
    """auto_extract_formats restricts which archive kinds get queued."""
    dcc = MagicMock()
    file_path = tmp_path / "pack.tar"
    file_path.write_bytes(b"x" * 4)
    transfer = _make_transfer(size=4)
    transfer["bytes_received"] = 4
    transfer["file_path"] = str(file_path)
    transfer["filename"] = "pack.tar"
    transfer["md5"] = None
    bot = _make_bot_with_transfer(dcc, transfer)
    bot.config = {"auto_extract": True, "auto_extract_formats": ["zip", "rar"]}
    bot._add_extract_queue_item = MagicMock()
    handler = TransferHandler(bot)
    event = MagicMock()
    event.arguments = []

    with patch("asyncio.create_task") as mock_create_task:
        handler.on_dcc_disconnect(dcc, event)

    bot._add_extract_queue_item.assert_not_called()
    mock_create_task.assert_not_called()
