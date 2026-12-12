"""XDCC private-message and notice handling for IRCBot."""

from __future__ import annotations

import logging
import re
import time
from typing import TYPE_CHECKING

import irc.client_aio

from dccbot.aiodcc import NonStrictAioConnection as AioConnection
from dccbot.transfers import create_pending_transfer, ensure_transfer_defaults

if TYPE_CHECKING:
    from dccbot.ircbot import IRCBot

logger = logging.getLogger(__name__)

MD5_COMPLETE_RE = re.compile(r"^\*\* Transfer Completed.+ md5sum: ([a-f0-9A-F]{32})", re.I)
PACK_ANNOUNCE_RE = re.compile(r"^\*\* Sending you pack \#(\d+) \(\"([^\"]+)\"\).+, MD5:([a-f0-9A-F]{32})", re.I)
QUEUED_PACK_RES = (
    re.compile(r"^(?:\*\*\s*)?Queued pack \#?\d+ \((?P<filename>.+)\) in position \d+", re.I),
    re.compile(r"^(?:\*\*\s*)?Added you to the (?:main |idle )?queue for pack \#?\d+ \(\"(?P<filename>[^\"]+)\"\) in position \d+", re.I),
)
QUEUE_REMOVED_RE = re.compile(r"^(?:\*\*\s*)?Removed you from the queue for \"(?P<filename>[^\"]+)\"", re.I)
SEND_DENIED_RE = re.compile(r"^XDCC SEND denied, (.+)", re.I)


class XdccMessageHandlers:
    """Encapsulates XDCC-related private messages and notices for one bot."""

    def __init__(self, bot: IRCBot) -> None:
        """Initialize the XDCC message handler collaborator for one bot."""
        self.bot = bot

    def on_privnotice(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle NOTICE messages.

        Redirects NOTICE messages to PRIVMSG.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.

        """
        return self.bot.on_privmsg(connection, event)

    def _maybe_handle_nickserv_auth(self, sender: str | None, message: str | None) -> bool:
        """Handle NickServ notices and set authentication state when applicable.

        Returns:
            bool: True if the message came from NickServ (handled), False otherwise.

        """
        if not sender or not message or sender.lower() != "nickserv":
            return False

        normalized_message = message.lower()
        if any(pattern in normalized_message for pattern in self.bot.NICKSERV_SUCCESS_PATTERNS):
            if not self.bot.authenticated:
                logger.info("NickServ authentication confirmed via message: %s", message)

            self.bot.authenticated = True
            self.bot.authenticated_event.set()
        elif not self.bot.authenticated and self.bot.server_config.get("nickserv_password"):
            logger.warning("NickServ authentication not confirmed: %s", message)

        return True

    def _handle_md5_completion(self, sender: str, message: str) -> None:
        """Store the md5sum reported by the sender for a recently completed transfer."""
        f = MD5_COMPLETE_RE.search(message)
        if not f:
            return
        md5sum = f.group(1).lower()
        now = time.time()
        for filename, transfers in self.bot.bot_manager.transfers.items():
            if not isinstance(transfers, list):
                continue
            for transfer in transfers:
                if not isinstance(transfer, dict):
                    continue
                ensure_transfer_defaults(filename, transfer)
                completed = transfer.get("completed")
                if (
                    transfer["nick"] == sender
                    and transfer["server"] == self.bot.server
                    and isinstance(completed, (int, float))
                    and completed >= now - 30
                    and not transfer.get("md5")
                ):
                    transfer["md5"] = md5sum
                    logger.info("[%s] MD5 checksum: %s", filename, md5sum)
                    self.bot.bot_manager.md5_check_queue.put_nowait(transfer)
                    break

    def _upsert_pending_transfer(self, sender: str, filename: str, md5: str | None = None, remote_queued: bool = False) -> dict:
        """Create or refresh the pre-transfer record for a sender/file pair."""
        now = time.time()
        records = self.bot.bot_manager.transfers.get(filename)
        if not isinstance(records, list):
            records = self.bot.bot_manager.transfers[filename] = []

        # Re-announcements update the existing pending record instead of
        # appending duplicates that would accumulate until list cleanup.
        for item in records:
            if not isinstance(item, dict):
                continue
            if item.get("peer_address") is None and item.get("nick") == sender and item.get("server") == self.bot.server:
                if md5:
                    item["md5"] = md5
                if remote_queued:
                    item["remote_queued"] = True
                item["start_time"] = now
                return item

        item = create_pending_transfer(filename=filename, nick=sender, server=self.bot.server, md5=md5, now=now)
        if remote_queued:
            item["remote_queued"] = True
        records.append(item)
        return item

    def _handle_pack_announcement(self, sender: str, message: str) -> None:
        """Store a pending transfer with the MD5 from a pack announcement."""
        f = PACK_ANNOUNCE_RE.search(message)
        if f:
            self._upsert_pending_transfer(sender, f.group(2), md5=f.group(3).lower())

    def _handle_queued_pack(self, sender: str, message: str) -> None:
        """Store a pending transfer while the sender holds us in its remote queue."""
        for pattern in QUEUED_PACK_RES:
            match = pattern.search(message)
            if match:
                self._upsert_pending_transfer(sender, match.group("filename"), remote_queued=True)
                return

    def _handle_queue_removal(self, sender: str, message: str) -> None:
        """Mark a remotely queued pack as cancelled when the sender removes it."""
        match = QUEUE_REMOVED_RE.search(message)
        if not match:
            return
        filename = match.group("filename")
        records = self.bot.bot_manager.transfers.get(filename)
        if not isinstance(records, list):
            return
        for item in records:
            if not isinstance(item, dict):
                continue
            if item.get("peer_address") is None and item.get("nick") == sender and item.get("server") == self.bot.server:
                item["status"] = "cancelled"
                item.pop("remote_queued", None)
                return

    def _handle_send_denied(self, sender: str, message: str) -> None:
        """Log an XDCC SEND denied notice."""
        f = SEND_DENIED_RE.search(message)
        if f:
            logger.error("[%s] XDCC SEND denied: %s", sender, f.group(1))

    def on_privmsg(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle PRIVMSG messages.

        This method handles the PRIVMSG message, which is sent by the server to the bot when it
        receives a private message from another user.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.

        """
        self.bot.last_active = time.time()
        sender = getattr(event.source, "nick", None) or ""
        if not event.arguments:
            return
        message = event.arguments[0]
        normalized_sender = sender.lower()

        logger.info("[%s] %s", sender, message)

        if self.bot._maybe_handle_nickserv_auth(sender, message):
            return

        # Traffic from a mapped XDCC bot counts as channel activity so slow
        # queues do not idle out the channel before the DCC offer arrives.
        self.bot._touch_channels_for_nick(normalized_sender)

        self.bot._handle_md5_completion(normalized_sender, message)
        self.bot._handle_pack_announcement(normalized_sender, message)
        self._handle_queued_pack(normalized_sender, message)
        self._handle_queue_removal(normalized_sender, message)
        self.bot._handle_send_denied(sender, message)
