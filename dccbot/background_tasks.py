"""aiohttp startup and cleanup hooks for manager background tasks."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING

from aiohttp import web

if TYPE_CHECKING:
    from dccbot.manager import IRCBotManager


async def start_background_tasks(app: web.Application) -> None:
    """Start the background task for cleaning up idle bots.

    This function is intended to be added as an on_startup handler for an aiohttp web application.

    Args:
        app: The aiohttp web application.

    """
    bot_manager: IRCBotManager = app["bot_manager"]
    app["cleanup_task"] = asyncio.create_task(bot_manager.cleanup())
    app["queue_processor_task"] = asyncio.create_task(bot_manager.check_queue_processor(asyncio.get_running_loop(), bot_manager.md5_check_queue))
    app["extract_processor_task"] = asyncio.create_task(bot_manager.extract_queue_processor(asyncio.get_running_loop(), bot_manager.extract_queue))


async def cleanup_background_tasks(app: web.Application) -> None:
    """Cancel the background task for cleaning up idle bots.

    This function is intended to be added as an on_cleanup handler for an aiohttp web application.

    Args:
        app: The aiohttp web application.

    """
    # Cancel the background task, which will allow it to exit cleanly
    app["cleanup_task"].cancel()
    app["queue_processor_task"].cancel()
    app["extract_processor_task"].cancel()

    # Wait for the tasks to finish
    with contextlib.suppress(asyncio.CancelledError):
        await app["cleanup_task"]
    with contextlib.suppress(asyncio.CancelledError):
        await app["queue_processor_task"]
    with contextlib.suppress(asyncio.CancelledError):
        await app["extract_processor_task"]
