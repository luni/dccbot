"""Transfer receive/disconnect handling for IRCBot."""

from __future__ import annotations

import asyncio
import logging
import os
import struct
import time
from typing import TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
    import irc.client_aio

    from dccbot.aiodcc import AioDCCConnection
    from dccbot.ircbot import IRCBot
from dccbot.extract import is_extractable
from dccbot.transfers import TERMINAL_TRANSFER_STATUSES, get_incomplete_suffix, transfer_speeds

logger = logging.getLogger(__name__)

# Chunks arriving faster than this mean the sender is streaming without
# waiting for individual ACKs, so ACKs (which are cumulative) can be
# coalesced into a trailing flush.
ACK_COALESCE_WINDOW = 0.002
ACK_FLUSH_DELAY = 0.02

# User-space write buffer: chunks are small, so accumulating them
# cuts the number of write() syscalls substantially.
FILE_WRITE_BUFFER_SIZE = 256 * 1024


class TransferHandler:
    """Encapsulates DCC transfer data path behavior."""

    def __init__(self, bot: IRCBot) -> None:
        """Initialize transfer handler for a specific IRC bot instance."""
        self.bot = bot
        # Lazily opened unbuffered output files, keyed by DCC connection.
        # Opening per data chunk costs several syscalls on the hot path.
        self._files: dict[AioDCCConnection, BinaryIO] = {}
        self._reserved_paths: set[str] = set()

    def _touch_nick(self, nick: str, now: float | None = None) -> None:
        """Bump activity timestamps for channels associated with a nick.

        Only updates channels the bot has actually joined so that parted
        channels are not re-created.
        """
        normalized = (nick or "").lower()
        if normalized not in self.bot.bot_channel_map:
            return
        if now is None:
            now = time.time()
        for channel in self.bot.bot_channel_map[normalized]:
            if channel in self.bot.joined_channels:
                self.bot.joined_channels[channel] = now

    def _touch_channel_activity(self, transfer: dict, now: float | None = None) -> None:
        """Bump the activity timestamp for channels associated with this nick.

        Throttled to once per second - updating dict timestamps on every
        data chunk is wasted work on the hot path.
        """
        if now is None:
            now = time.time()
        if now - transfer.get("last_channel_touch", 0) < 1:
            return
        transfer["last_channel_touch"] = now
        self._touch_nick(transfer["nick"], now)

    def _update_progress(self, transfer: dict, now: float | None = None) -> None:
        """Recalculate and log transfer progress/rate if thresholds are met."""
        if transfer["size"] <= 0:
            return
        if now is None:
            now = time.time()
        if now - transfer.get("last_progress_check", 0.0) < 0.5:
            return
        transfer["last_progress_check"] = now
        percent = int(100 * (transfer["bytes_received"] + transfer["offset"]) / transfer["size"])
        if transfer["percent"] + 10 > percent and now - transfer["last_progress_update"] < 5:
            return

        transfer["percent"] = percent
        transfer_rate, transfer_rate_avg = transfer_speeds(transfer, now)

        logger.info(
            "[%s] Downloading %s %d%% @ %.2f KB/s / %.2f KB/s",
            transfer["nick"],
            transfer["filename"],
            transfer["percent"],
            transfer_rate,
            transfer_rate_avg,
        )
        transfer["last_progress_update"] = now
        transfer["last_progress_bytes_received"] = transfer["bytes_received"]

    def _abort_transfer(self, dcc: AioDCCConnection, transfer: dict, error: str, status: str = "error") -> None:
        """Mark the transfer failed, disconnect the DCC peer and drop it."""
        transfer["status"] = status
        transfer["error"] = error
        transfer["connected"] = False
        self._close_transfer_file(dcc)
        try:
            dcc.disconnect()
        except Exception:
            logger.exception("Failed to disconnect DCC connection")
        self.bot.current_transfers.pop(dcc, None)

    def _mark_failure(self, transfer: dict, status: str, error: str) -> None:
        """Record a failure for a transfer unless it is already an error."""
        if transfer.get("status") == "error":
            return
        transfer["status"] = status
        transfer["error"] = error

    def _check_mime_or_disconnect(self, dcc: AioDCCConnection, transfer: dict, data: bytes) -> bool:
        """Validate the first chunk's MIME type or close the connection."""
        if transfer["bytes_received"] != 0 or transfer.get("offset") or not self.bot.allowed_mimetypes:
            return True

        try:
            mime_type = self.bot.mime_checker.from_buffer(data)
        except Exception as e:
            logger.error("[%s] MIME check failed for %s: %s", transfer["nick"], transfer["filename"], e)
            self._abort_transfer(dcc, transfer, f"MIME check failed: {e}")
            return False
        if mime_type in self.bot.allowed_mimetypes:
            return True

        logger.warning("[%s] Reject %s: Invalid MIME type (%s)", transfer["nick"], transfer["filename"], mime_type)
        self._abort_transfer(dcc, transfer, f"Invalid MIME type ({mime_type})")
        return False

    def _get_transfer_file(self, dcc: AioDCCConnection, transfer: dict) -> BinaryIO:
        """Return the lazily opened buffered output file for a transfer.

        The file is opened once with a large user-space buffer. At most
        FILE_WRITE_BUFFER_SIZE bytes stay unflushed, which resume handles
        fine (the resume offset comes from the on-disk file size).
        """
        f = self._files.get(dcc)
        if f is None:
            f = open(transfer["file_path"], "ab", buffering=FILE_WRITE_BUFFER_SIZE)
            self._files[dcc] = f
        return f

    def _close_transfer_file(self, dcc: AioDCCConnection) -> None:
        """Close and drop the output file handle for a DCC connection."""
        f = self._files.pop(dcc, None)
        if f is not None:
            try:
                f.close()
            except Exception:
                logger.exception("Error closing transfer file")

    def flush_transfer_files(self) -> None:
        """Flush all open transfer files so on-disk sizes are current.

        Required before resume bookkeeping reads file sizes from disk -
        buffered bytes would otherwise make the resume offset too low.
        """
        for f in list(self._files.values()):
            try:
                f.flush()
            except Exception:
                logger.exception("Error flushing transfer file")

    def path_in_use(self, path: str) -> bool:
        """Return True when an active transfer is already writing this file."""
        path = os.path.normpath(path)
        if path in self._reserved_paths:
            return True
        for transfer in self.bot.current_transfers.values():
            if (
                isinstance(transfer, dict)
                and os.path.normpath(transfer.get("file_path", "")) == path
                and transfer.get("status") not in TERMINAL_TRANSFER_STATUSES
            ):
                return True
        return False

    def reserve_path(self, path: str) -> None:
        """Reserve an output path until its transfer is registered.

        Covers the window in passive DCC setup between the path check and
        the transfer landing in ``current_transfers``.
        """
        self._reserved_paths.add(os.path.normpath(path))

    def release_path(self, path: str) -> None:
        """Drop a path reservation made by ``reserve_path``."""
        self._reserved_paths.discard(os.path.normpath(path))

    def _write_chunk_or_disconnect(self, dcc: AioDCCConnection, transfer: dict, data: bytes) -> bool:
        """Append the chunk to the file or mark the transfer as failed."""
        try:
            self._get_transfer_file(dcc, transfer).write(data)
        except Exception as e:
            error = f"Error writing to file {transfer['file_path']}: {e}"
            logger.error(error)
            self._abort_transfer(dcc, transfer, error)
            return False
        return True

    def _send_ack(self, dcc: AioDCCConnection, transfer: dict, now: float | None = None) -> None:
        """Acknowledge received bytes, coalescing ACKs during bursts.

        DCC ACKs are cumulative, so while chunks arrive in a burst the
        next ACK fully supersedes a skipped one. The trailing flush
        guarantees a final ACK; if it fires and no new chunk arrived,
        the sender was probably waiting for ACKs and coalescing is
        disabled for the rest of this transfer.
        """
        ack = transfer["bytes_received"] + transfer["offset"]
        complete = transfer["size"] > 0 and ack >= transfer["size"]
        if now is None:
            now = time.time()
        last_chunk = transfer.get("last_chunk_time", 0.0)
        transfer["last_chunk_time"] = now

        if not complete and not transfer.get("no_ack_coalesce") and last_chunk and now - last_chunk < ACK_COALESCE_WINDOW:
            if transfer.get("ack_flush_handle") is None:
                transfer["ack_flush_handle"] = self.bot.loop.call_later(ACK_FLUSH_DELAY, self._ack_flush_timeout, dcc, transfer)
            return
        self._do_ack(dcc, transfer)

    def _ack_flush_timeout(self, dcc: AioDCCConnection, transfer: dict) -> None:
        """Send a coalesced ACK after the burst pauses."""
        transfer["ack_flush_handle"] = None
        if time.time() - transfer.get("last_chunk_time", 0.0) >= ACK_FLUSH_DELAY * 0.5:
            transfer["no_ack_coalesce"] = True
        self._do_ack(dcc, transfer)

    def _do_ack(self, dcc: AioDCCConnection, transfer: dict) -> None:
        """Send the appropriate 32- or 64-bit acknowledgement now."""
        handle = transfer.pop("ack_flush_handle", None)
        if handle is not None:
            handle.cancel()
        ack = transfer["bytes_received"] + transfer["offset"]
        if transfer["size"] >= 1024 * 1024 * 1024 * 4:
            dcc.send_bytes(struct.pack("!Q", ack))
        else:
            dcc.send_bytes(struct.pack("!I", ack))

    def on_raw_chunk(self, dcc: AioDCCConnection, data: bytes) -> None:
        """Handle a DCC data chunk on the fast path.

        Registered as ``dcc.raw_handler`` so process_data() can deliver
        chunks directly, bypassing irc Event/dispatcher machinery.
        """
        transfer = self.bot.current_transfers.get(dcc)
        if transfer is None:
            logger.debug("Received DCC data from unknown connection")
            return
        transfer["connected"] = True
        transfer["status"] = "in_progress"
        self._handle_chunk(dcc, transfer, data)

    def on_dccmsg(self, connection: AioDCCConnection, event: irc.client_aio.Event) -> None:
        """Handle incoming DCC data chunk."""
        self.on_raw_chunk(connection, event.arguments[0])

    def _handle_chunk(self, dcc: AioDCCConnection, transfer: dict, data: bytes) -> None:
        """Validate, write, and acknowledge one DCC data chunk."""
        # A peer sending more than the declared size would grow the file
        # unboundedly and overflow the 32-bit acknowledgement. Abort instead.
        expected = transfer["size"] - transfer["offset"] - transfer["bytes_received"]
        if len(data) > expected:
            if expected <= 0:
                # All declared bytes are already on disk - treat stray trailing
                # bytes as the end of the transfer instead of failing it.
                logger.debug("[%s] Ignoring %d trailing bytes for complete transfer %s", transfer["nick"], len(data), transfer["filename"])
                dcc.disconnect()
                return
            self._abort_transfer(dcc, transfer, f"Peer sent more data than declared ({transfer['size']} bytes)", "failed")
            return

        now = time.time()
        if not transfer["completed"]:
            self._touch_channel_activity(transfer, now)
            self._update_progress(transfer, now)
            if not self._check_mime_or_disconnect(dcc, transfer, data):
                return
            if not self._write_chunk_or_disconnect(dcc, transfer, data):
                return

        transfer["bytes_received"] += len(data)
        self._send_ack(dcc, transfer, now)

    def _mark_complete(self, transfer: dict, file_path: str, transfer_rate: float) -> None:
        """Mark a transfer as complete, queue MD5 and rename incomplete file."""
        logger.info("[%s] Download %s complete - size: %d bytes, %.2f KB/s", transfer["nick"], transfer["filename"], transfer["size"], transfer_rate)
        transfer["completed"] = time.time()
        transfer["status"] = "completed"
        if transfer.get("md5"):
            asyncio.create_task(self.bot._add_md5_check_queue_item(transfer))

        incomplete_suffix = get_incomplete_suffix(self.bot.config)
        if incomplete_suffix and file_path.endswith(incomplete_suffix):
            target = file_path[: -len(incomplete_suffix)]
            try:
                os.rename(file_path, target)
                logger.info("Renamed downloaded file to %s", transfer["filename"])
                transfer["file_path"] = target
            except Exception as e:
                logger.error("Error renaming %s to %s: %s", file_path, target, e)

        # Transfers with an announced MD5 are queued by the MD5 processor
        # instead, so hashing always finishes before delete_archives can
        # remove the archive.
        if (
            self.bot.config.get("auto_extract")
            and not transfer.get("md5")
            and is_extractable(os.path.basename(transfer["file_path"]), self.bot.config.get("auto_extract_formats"))
        ):
            asyncio.create_task(self.bot._add_extract_queue_item(transfer))

    def _report_size_mismatch(self, transfer: dict, file_size: int) -> None:
        """Record a size mismatch failure for a transfer."""
        logger.error("[%s] Download %s failed: size mismatch %d != %d", transfer["nick"], transfer["filename"], file_size, transfer["size"])
        self._mark_failure(transfer, "failed", f"size mismatch {file_size} != {transfer['size']}")

    def _report_missing_file(self, transfer: dict, file_path: str) -> None:
        """Record a missing output file failure."""
        error = f"[{transfer['nick']}] Download failed: {file_path} does not exist"
        logger.error(error)
        self._mark_failure(transfer, "error", error)

    def _finalize_transfer(self, dcc: AioDCCConnection, transfer: dict) -> None:
        """Check the output file and finalize the transfer state."""
        self._close_transfer_file(dcc)
        if transfer.get("status") == "cancelled":
            self.bot.current_transfers.pop(dcc, None)
            return

        file_path = transfer["file_path"]
        elapsed = time.time() - transfer["start_time"]
        transfer_rate = (transfer["bytes_received"] / elapsed) / 1024 if elapsed > 0 else 0

        if not os.path.exists(file_path):
            self._report_missing_file(transfer, file_path)
        else:
            try:
                file_size = os.path.getsize(file_path)
            except OSError as e:
                self._mark_failure(transfer, "error", f"Cannot stat {file_path}: {e}")
            else:
                if file_size != transfer["size"]:
                    self._report_size_mismatch(transfer, file_size)
                else:
                    self._mark_complete(transfer, file_path, transfer_rate)

        self.bot.current_transfers.pop(dcc, None)

    def on_dcc_disconnect(self, connection: AioDCCConnection, event: irc.client_aio.Event) -> None:
        """Handle DCC disconnect and finalize transfer metadata."""
        logger.debug("DCC connection lost: %s", event)
        dcc = connection
        if dcc not in self.bot.current_transfers:
            logger.debug("Received DCC disconnect from unknown connection")
            self._close_transfer_file(dcc)
            return

        transfer = self.bot.current_transfers[dcc]
        transfer["connected"] = False
        self._touch_channel_activity(transfer)
        self._finalize_transfer(dcc, transfer)
