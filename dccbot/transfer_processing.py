"""MD5 and archive-extraction queue processing for completed transfers."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from dccbot.extract import extract_recursive
from dccbot.transfers import ensure_transfer_defaults

if TYPE_CHECKING:
    from dccbot.manager import IRCBotManager

logger = logging.getLogger(__name__)


def calculate_md5(filename: str) -> str:
    """Calculate the MD5 hash of a file."""
    logger.info("Calculating MD5 for %s", filename)
    hasher = hashlib.md5()  # nosec
    with open(filename, "rb") as f:
        for chunk in iter(functools.partial(f.read, 1 << 20), b""):
            hasher.update(chunk)

    logger.info("MD5 for %s is %s", filename, hasher.hexdigest())
    return hasher.hexdigest()


async def process_md5_queue(
    manager: IRCBotManager, loop: asyncio.AbstractEventLoop, md5_check_queue: asyncio.Queue, md5_func: Callable[[str], str] = calculate_md5
) -> None:
    """Process jobs from the MD5 check queue."""
    while True:
        try:
            transfer_job = await md5_check_queue.get()
            try:
                logger.debug("Checking MD5 for %s", transfer_job["filename"])
                md5_hash = await loop.run_in_executor(None, md5_func, transfer_job["file_path"])

                for transfer in manager.transfers.get(transfer_job["filename"], []):
                    # Skip records that clearly belong to another job.
                    if transfer.get("id") is not None and transfer["id"] != transfer_job["id"]:
                        continue
                    ensure_transfer_defaults(transfer_job["filename"], transfer)
                    if transfer["id"] == transfer_job["id"]:
                        transfer["file_md5"] = md5_hash

                # Archive extraction is deferred to here so the hash always
                # completes before delete_archives can remove the file.
                manager.queue_extract_if_eligible(transfer_job)
            finally:
                # task_done pairs with the successful get() above; calling it
                # in the outer except could raise ValueError when get() itself failed.
                md5_check_queue.task_done()
        except asyncio.CancelledError:
            break
        except Exception:
            logger.exception("Failed to process MD5 check job")


async def process_extract_queue(manager: IRCBotManager, loop: asyncio.AbstractEventLoop, extract_queue: asyncio.Queue) -> None:
    """Process jobs from the archive extraction queue."""
    while True:
        try:
            transfer_job = await extract_queue.get()
            try:
                file_path = transfer_job.get("file_path")
                transfer_job["extract_status"] = "in_progress"
                try:
                    result = await loop.run_in_executor(
                        None,
                        functools.partial(
                            extract_recursive,
                            file_path,
                            max_depth=manager.config.get("auto_extract_max_depth", 3),
                            delete_archives=manager.config.get("auto_extract_delete_archives", False),
                            enabled=manager.config.get("auto_extract_formats"),
                            flatten=manager.config.get("auto_extract_flatten", True),
                        ),
                    )
                except Exception as e:
                    # Keep extract_status from staying "in_progress" forever.
                    logger.exception("Archive extraction failed for %s", file_path)
                    result = {"extracted": [], "errors": [str(e)]}
                status = "failed" if result["errors"] else "completed"
                error = "; ".join(result["errors"]) or None

                for transfer in manager.transfers.get(transfer_job["filename"], []):
                    if transfer.get("id") is not None and transfer["id"] != transfer_job["id"]:
                        continue
                    ensure_transfer_defaults(transfer_job["filename"], transfer)
                    if transfer["id"] == transfer_job["id"]:
                        transfer["extract_status"] = status
                        transfer["extracted_files"] = result["extracted"]
                        transfer["extract_error"] = error

                transfer_job["extract_status"] = status
                transfer_job["extracted_files"] = result["extracted"]
                transfer_job["extract_error"] = error
            finally:
                extract_queue.task_done()
        except asyncio.CancelledError:
            break
        except Exception:
            logger.exception("Failed to process extract job")
