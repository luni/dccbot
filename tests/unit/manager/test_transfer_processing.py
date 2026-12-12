"""MD5 and extraction processing tests."""

import asyncio
import json
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web

from dccbot.manager import IRCBotManager, cleanup_background_tasks, start_background_tasks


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

    with patch("dccbot.transfer_processing.extract_recursive", side_effect=RuntimeError("boom")):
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
