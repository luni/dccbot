"""Shared helpers for transfer handler tests."""

import time
from unittest.mock import MagicMock


def _make_transfer(*, size: int = 10, offset: int = 0) -> dict:
    return {
        "nick": "sender",
        "filename": "file.bin",
        "file_path": "/tmp/file.bin",
        "start_time": time.time() - 1,
        "bytes_received": 0,
        "offset": offset,
        "size": size,
        "percent": 0,
        "last_progress_update": time.time() - 1,
        "last_progress_bytes_received": 0,
        "completed": False,
        "status": "started",
        "connected": False,
    }


def _make_bot_with_transfer(dcc: MagicMock, transfer: dict) -> MagicMock:
    bot = MagicMock()
    bot.current_transfers = {dcc: transfer}
    bot.bot_channel_map = {}
    bot.joined_channels = {}
    bot.allowed_mimetypes = None
    bot.mime_checker = MagicMock()
    bot.config = {}
    bot._add_md5_check_queue_item = MagicMock()
    return bot
