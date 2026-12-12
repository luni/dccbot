"""DCC SEND/ACCEPT negotiation and resume decision logic."""

from __future__ import annotations

import ipaddress
import logging
import os
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import irc.client_aio

from dccbot.aiodcc import NonStrictAioConnection as AioConnection
from dccbot.dcc_parsing import DccAcceptPayload, DccSendPayload, parse_dcc_accept, parse_dcc_send
from dccbot.transfers import TERMINAL_TRANSFER_STATUSES, create_pending_transfer, create_transfer, get_incomplete_suffix

if TYPE_CHECKING:
    from dccbot.ircbot import IRCBot

logger = logging.getLogger(__name__)


@dataclass
class LocalFileState:
    """State of a local file for a pending DCC transfer."""

    too_large: bool = False
    is_complete: bool = False
    resume_path: str | None = None
    resume_offset: int = 0
    new_path: str = ""


def _quote_filename(filename: str) -> str:
    """Quote a filename for a DCC CTCP message when whitespace requires it."""
    unquoted = filename.replace('"', "")
    if any(char.isspace() for char in unquoted):
        return f'"{unquoted}"'
    return unquoted


def _format_dcc_parameters(verb: str, filename: str, *parts: object) -> str:
    """Build the parameter portion of a DCC CTCP query."""
    return " ".join([verb, _quote_filename(filename), *(str(p) for p in parts)])


def _send_dcc_query(connection: AioConnection, nick: str, verb: str, filename: str, *parts: object) -> None:
    """Send a DCC negotiation message as a CTCP query."""
    connection.ctcp("DCC", nick, _format_dcc_parameters(verb, filename, *parts))


class DccNegotiation:
    """Encapsulates DCC offer validation and resume negotiation for one bot."""

    def __init__(self, bot: IRCBot) -> None:
        """Initialize the DCC negotiation collaborator for one bot."""
        self.bot = bot

    def _get_passive_dcc_config(self) -> tuple[bool, str | None, tuple[int, int] | None]:
        """Get passive DCC configuration.

        Returns a tuple of (enabled, listen_ip, port_range).
        Per-server config overrides global config.

        """
        enabled = self.bot.server_config.get("passive_dcc", self.bot.config.get("passive_dcc", False))
        listen_ip = self.bot.server_config.get("passive_dcc_listen_ip", self.bot.config.get("passive_dcc_listen_ip"))
        if listen_ip and listen_ip in ("0.0.0.0", "::"):  # nosec B104
            listen_ip = None

        port_range = self.bot.server_config.get("passive_dcc_port_range", self.bot.config.get("passive_dcc_port_range"))
        if isinstance(port_range, (list, tuple)) and len(port_range) == 2:
            try:
                low = int(port_range[0])
                high = int(port_range[1])
                if 1 <= low <= high <= 65535:
                    port_range = (low, high)
                else:
                    logger.warning("Invalid passive_dcc_port_range %s, must satisfy 1 <= low <= high <= 65535", port_range)
                    port_range = None
            except (TypeError, ValueError):
                logger.warning("Invalid passive_dcc_port_range %s", port_range)
                port_range = None
        else:
            if port_range is not None:
                logger.warning("Invalid passive_dcc_port_range %s, expected a [low, high] list", port_range)
            port_range = None
        return bool(enabled), listen_ip, port_range

    def _handle_passive_accept(self, nick: str, parsed: DccAcceptPayload) -> bool:
        """Handle a passive resume ACCEPT. Returns True when fully handled."""
        token = parsed.token
        if token is None:
            return True
        queue_key = (nick, token)
        resume = self.bot.passive_resume_queue.get(queue_key)
        if resume is None:
            logger.warning("DCC ACCEPT for unknown passive resume: token=%s", parsed.token)
            return True
        if parsed.port != 0 or parsed.position != resume["offset"] or parsed.position >= resume["size"]:
            return False
        # The sender echoed the offset we requested.
        del self.bot.passive_resume_queue[queue_key]
        self.bot.init_passive_dcc_connection(
            nick,
            resume["filename"],
            resume["size"],
            resume["listen_ip"],
            resume["port_range"],
            token=parsed.token,
            use_ssl=resume.get("use_ssl", False),
            offset=resume["offset"],
            file_path=resume["file_path"],
        )
        return True

    def _transfer_records(self, filename: str) -> list[dict]:
        """Return the mutable transfer-record list for a filename."""
        records = self.bot.bot_manager.transfers.get(filename)
        if not isinstance(records, list):
            records = self.bot.bot_manager.transfers[filename] = []
        return records

    def _find_resume_pending_transfer(self, records: list[dict], nick: str, peer_port: int | None) -> dict | None:
        """Find the pending resume record matching one active or passive negotiation."""
        for item in records:
            if not isinstance(item, dict) or not item.get("resume_pending"):
                continue
            if item.get("nick") != nick or item.get("server") != self.bot.server:
                continue
            if peer_port is not None and item.get("peer_port") != peer_port:
                continue
            if peer_port is None and item.get("peer_address") is not None:
                continue
            return item
        return None

    @staticmethod
    def _mark_resume_failed(transfer: dict, error: str) -> None:
        """Move a resume-negotiation record into a terminal failure state."""
        transfer["status"] = "failed"
        transfer["error"] = error
        transfer["connected"] = False
        transfer.pop("resume_pending", None)

    def _log_resume_timeout(self, nick: str, filename: str, timeout: int) -> str:
        """Log an unanswered resume warning and return its transfer error text."""
        logger.warning("[%s] DCC RESUME was not accepted for %s within %ds; sender may not support resume", nick, filename, timeout)
        return f"DCC RESUME was not accepted within {timeout}s; sender may not support resume"

    def fail_resume_request(
        self,
        nick: str,
        resume_item: tuple[str, int, str, str, int, int, bool, bool, float],
        resume_timeout: int,
        now: float,
    ) -> None:
        """Mark an unanswered active-DCC resume negotiation as failed."""
        peer_address, peer_port, filename, file_path, size, offset, use_ssl, completed, requested_time = resume_item
        error = self._log_resume_timeout(nick, filename, resume_timeout)
        records = self._transfer_records(filename)
        transfer = self._find_resume_pending_transfer(records, nick, peer_port)

        if transfer is None:
            start_time = requested_time if isinstance(requested_time, (int, float)) else now
            transfer = create_transfer(
                nick=nick,
                server=self.bot.server,
                peer_address=peer_address,
                peer_port=peer_port,
                file_path=file_path,
                filename=filename,
                size=size,
                offset=offset,
                use_ssl=use_ssl,
                completed=completed,
                now=start_time,
            )
            records.append(transfer)

        self._mark_resume_failed(transfer, error)

    def fail_passive_resume_request(self, nick: str, resume: dict, resume_timeout: int, now: float) -> None:
        """Mark an unanswered passive-DCC resume negotiation as failed."""
        filename = resume.get("filename")
        if not isinstance(filename, str) or not filename:
            return
        error = self._log_resume_timeout(nick, filename, resume_timeout)
        records = self._transfer_records(filename)
        transfer = self._find_resume_pending_transfer(records, nick, None)

        if transfer is None:
            requested_time = resume.get("requested_time")
            start_time = requested_time if isinstance(requested_time, (int, float)) else now
            transfer = create_pending_transfer(filename=filename, nick=nick, server=self.bot.server, now=start_time)
            transfer.update({
                "file_path": resume.get("file_path"),
                "size": resume.get("size", 0),
                "offset": resume.get("offset", 0),
                "ssl": resume.get("use_ssl", False),
            })
            records.append(transfer)

        self._mark_resume_failed(transfer, error)

    def _pop_resume_entry(
        self, nick: str, parsed: DccAcceptPayload, event: irc.client_aio.Event
    ) -> tuple[str, int, str, str, int, int, bool, bool, float] | None:
        """Find and remove the resume entry matching an ACCEPT, or warn and return None."""
        if nick not in self.bot.resume_queue:
            logger.warning("DCC ACCEPT not in queue: %s", event)
            return None

        for item in self.bot.resume_queue[nick]:
            if parsed.port == item[1] and parsed.position == item[5]:
                self.bot.resume_queue[nick].remove(item)
                if not self.bot.resume_queue[nick]:
                    del self.bot.resume_queue[nick]
                return item

        logger.warning("DCC ACCEPT command for unknown file: %s", event)
        return None

    def on_dcc_accept(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle DCC ACCEPT command.

        This method handles the DCC ACCEPT command, which is sent by the server to the bot when it
        should accept a DCC file transfer that was previously paused.

        If the DCC ACCEPT command is not in the resume queue, it is ignored.

        The method also checks the validity of the port and resume position in the command.
        If they are invalid, the method returns without doing anything else.

        If the DCC ACCEPT command is valid, the method removes the item from the resume queue and
        initializes a new DCC connection for the file transfer.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.

        """
        nick = (event.source.nick or "").lower()

        parsed = parse_dcc_accept(event.arguments[1])
        if not parsed:
            logger.warning("Invalid DCC ACCEPT command: %s", event)
            return

        if parsed.token is not None and self.bot._handle_passive_accept(nick, parsed):
            return

        item = self.bot._pop_resume_entry(nick, parsed, event)
        if item is None:
            return

        self.bot.init_dcc_connection(nick, item[0], parsed.port, item[2], item[3], item[4], parsed.position, item[6], item[7])

    def _local_file_state(self, filename: str, size: int, *, first_match: bool = False) -> LocalFileState:
        """Inspect existing local copies of `filename` against the offered `size`.

        Checks both the final file and the incomplete-suffixed file. When
        `first_match` is set, the first existing file wins (active DCC
        behaviour); otherwise the largest valid partial file wins (passive
        DCC behaviour). A completed file or an oversized file stop the scan.

        """
        local_download_path = os.path.join(self.bot.download_path, filename)
        incomplete_suffix = get_incomplete_suffix(self.bot.config)
        candidates = [local_download_path]
        new_path = local_download_path
        if incomplete_suffix:
            candidates.append(local_download_path + incomplete_suffix)
            new_path = local_download_path + incomplete_suffix

        # Buffered writes lag behind on disk; flush first so sizes are exact.
        self.bot.transfer_handler.flush_transfer_files()

        state = LocalFileState(new_path=new_path)
        for path in candidates:
            try:
                local_size = os.path.getsize(path)
            except OSError:
                # File vanished (or is unreadable) between scans; skip it.
                continue
            if local_size > size:
                logger.warning("Rejected %s: Local file larger than remote file (%d > %d)", filename, local_size, size)
                state.too_large = True
                return state
            if local_size == size:
                state.is_complete = True
                state.resume_path = path
                state.resume_offset = local_size
                break
            if state.resume_path is None or local_size > state.resume_offset:
                state.resume_path = path
                state.resume_offset = local_size
            if first_match:
                break
        return state

    def on_dcc_send(self, connection: AioConnection, event: irc.client_aio.Event, use_ssl: bool) -> None:
        """Handle DCC SEND command.

        The bot responds with a DCC RESUME command if the file already exists and the local file size is smaller than the remote file size.
        If the local file size is larger than the remote file size, the bot rejects the file.
        If the local file size is equal to the remote file size, the bot marks the file as completed and doesn't send a DCC RESUME command.
        The bot also stores the file information in the `resume_queue` if the file is not completed.
        If the file is completed, the bot removes the file information from the `resume_queue`.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.
            use_ssl (bool): A boolean indicating whether to use SSL.

        """
        parsed = parse_dcc_send(event.arguments[1])
        if not parsed:
            logger.warning("Invalid DCC SEND command (not enough arguments): %s", event.arguments)
            return

        nick = (event.source.nick or "").lower()
        filename = parsed.filename

        # Validate size and filename before proceeding with any DCC transfer
        if parsed.size > self.bot.max_file_size:
            logger.warning("Rejected %s: File size exceeds limit (%d > %d)", filename, parsed.size, self.bot.max_file_size)
            return

        if parsed.size < 1:
            logger.warning("Rejected %s: File size is too small (%d)", filename, parsed.size)
            return

        # validate file name
        if not self.bot.is_valid_filename(self.bot.download_path, filename):
            logger.warning("Invalid DCC SEND command (file name contains invalid characters): %s", filename)
            return

        # Reject private IP addresses unless explicitly allowed. Hostname-form
        # addresses are checked again in _connect_dcc after DNS resolution.
        try:
            peer_is_private = ipaddress.ip_address(parsed.peer_address).is_private
        except ValueError:
            peer_is_private = False
        if parsed.peer_port > 0 and not self.bot.config.get("allow_private_ips", False) and peer_is_private:
            logger.warning("Rejected %s: Private IP address (%s) not allowed", filename, parsed.peer_address)
            return

        if parsed.peer_port == 0:
            return self.bot._handle_passive_dcc_send(nick, parsed, use_ssl)
        return self.bot._handle_active_dcc_send(nick, parsed, use_ssl)

    def _handle_passive_dcc_send(self, nick: str, parsed: DccSendPayload, use_ssl: bool) -> None:
        """Handle a passive (reverse) DCC SEND offer where the peer opens no port."""
        filename = parsed.filename
        passive_enabled, listen_ip, port_range = self.bot._get_passive_dcc_config()
        if not passive_enabled:
            logger.warning("Passive DCC transfer rejected (passive_dcc not enabled).")
            return
        if parsed.token is None:
            logger.warning("Rejected %s: passive DCC offer is missing the required token", filename)
            return

        state = self.bot._local_file_state(filename, parsed.size)
        if state.too_large:
            return
        if state.is_complete:
            logger.info("%s: file already complete, ignoring passive DCC request", filename)
            return

        if state.resume_path and state.resume_offset > 0:
            # Partial file: negotiate passive RESUME using the same token.
            now = time.time()
            logger.info("%s: partial file (%d bytes), sending passive DCC RESUME", filename, state.resume_offset)
            self.bot._send_passive_resume(nick, filename, state.resume_offset, parsed.token)

            transfer_item = create_pending_transfer(filename=filename, nick=nick, server=self.bot.server, now=now)
            transfer_item.update({
                "file_path": state.resume_path,
                "size": parsed.size,
                "offset": state.resume_offset,
                "ssl": use_ssl,
                "resume_pending": True,
            })
            self.bot._register_transfer(filename, transfer_item, now)
            self.bot.passive_resume_queue[(nick, parsed.token)] = {
                "filename": filename,
                "size": parsed.size,
                "offset": state.resume_offset,
                "file_path": state.resume_path,
                "listen_ip": listen_ip,
                "port_range": port_range,
                "use_ssl": use_ssl,
                "requested_time": now,
            }
            return

        return self.bot.init_passive_dcc_connection(nick, filename, parsed.size, listen_ip, port_range, token=parsed.token, use_ssl=use_ssl)

    def _handle_active_dcc_send(self, nick: str, parsed: DccSendPayload, use_ssl: bool) -> None:
        """Handle an active DCC SEND offer where the peer listens on a port."""
        filename = parsed.filename
        peer_port = parsed.peer_port

        # check if transfer for same file already running from the same user/server
        existing = self.bot.bot_manager.transfers.get(filename, [])
        if not isinstance(existing, list):
            existing = []
        for item in existing:
            if (
                isinstance(item, dict)
                and item.get("size") == parsed.size
                and item.get("status") not in TERMINAL_TRANSFER_STATUSES
                and str(item.get("nick") or "").lower() == nick
                and str(item.get("server") or "").lower() == self.bot.server
            ):
                logger.warning("Rejected %s: Download of file already in progress", filename)
                return

        state = self.bot._local_file_state(filename, parsed.size, first_match=True)
        if state.too_large:
            return

        if state.resume_path is not None:
            local_size = state.resume_offset
            completed = state.is_complete
            if state.is_complete:
                logger.info("%s: File already completed, send resume command for last 4096 to complete transfer request.", filename)
                local_size = max(0, local_size - 4096)

            now = time.time()
            logger.info("Send DCC RESUME %s starting at %d bytes", filename, local_size)
            _send_dcc_query(self.bot.connection, nick, "RESUME", filename, peer_port, local_size)

            transfer_item = create_transfer(
                nick=nick,
                server=self.bot.server,
                peer_address=parsed.peer_address,
                peer_port=peer_port,
                file_path=state.resume_path,
                filename=filename,
                size=parsed.size,
                offset=local_size,
                use_ssl=use_ssl,
                completed=completed,
                now=now,
            )
            transfer_item["resume_pending"] = True
            self.bot._register_transfer(filename, transfer_item, now)
            self.bot.resume_queue.setdefault(nick, []).append((
                parsed.peer_address,
                peer_port,
                filename,
                state.resume_path,
                parsed.size,
                local_size,
                use_ssl,
                completed,
                now,
            ))
            return

        self.bot.init_dcc_connection(nick, parsed.peer_address, peer_port, filename, state.new_path, parsed.size, 0, use_ssl, False)

    def _send_passive_resume(self, nick: str, filename: str, offset: int, token: int) -> None:
        """Send a passive DCC RESUME request including the negotiation token."""
        _send_dcc_query(self.bot.connection, nick, "RESUME", filename, 0, offset, token)
