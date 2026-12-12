"""DCC network connection setup and transfer registration."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import socket
import ssl
import time
from typing import TYPE_CHECKING, Any

import irc.client
from irc.connection import AioFactory

from dccbot.aiodcc import AioDCCConnection
from dccbot.dcc_negotiation import _send_dcc_query
from dccbot.ssl_util import create_dcc_ssl_context
from dccbot.transfers import TERMINAL_TRANSFER_STATUSES, create_transfer, get_incomplete_suffix

if TYPE_CHECKING:
    from dccbot.ircbot import IRCBot

logger = logging.getLogger(__name__)


class DccConnectionManager:
    """Encapsulates active and passive DCC connection setup for one bot."""

    def __init__(self, bot: IRCBot) -> None:
        """Initialize the DCC connection manager for one bot."""
        self.bot = bot

    def init_dcc_connection(
        self,
        nick: str,
        peer_address: str,
        peer_port: int,
        filename: str,
        download_path: str,
        size: int,
        offset: int | None = None,
        use_ssl: bool | None = False,
        completed: bool | None = False,
    ) -> None:
        """Initialize a DCC connection to a peer.

        This method sets up a DCC connection to the peer, creates the
        file to receive the data and stores the information in the
        `current_transfers` dictionary.

        Args:
            nick (str): The name of the peer.
            peer_address (str): The address of the peer.
            peer_port (int): The port of the peer.
            filename (str): The name of the file to receive.
            download_path (str): The path + filename to the file to store.
            size (int): The size of the file.
            offset (int): The offset of the file to resume from.
            use_ssl (bool): Whether to use SSL.
            completed (bool): Whether the file transfer is already completed.

        """
        nick = nick.lower()

        # A second writer on the same path would interleave/corrupt the file.
        if self.bot.transfer_handler.path_in_use(download_path):
            logger.warning("Rejected %s: file already being downloaded to %s", filename, download_path)
            return

        dcc_msg = "Receiving file via DCC" if not use_ssl else "Receiving file via SSL DCC"
        logger.info("[%s] %s %s (connecting to %s:%d), size: %d bytes", nick, dcc_msg, filename, peer_address, peer_port, size)

        # Ensure the download directory exists before the connection is scheduled
        download_dir = os.path.dirname(download_path)
        try:
            if download_dir:
                os.makedirs(download_dir, exist_ok=True)
        except OSError as e:
            logger.error("[%s] Cannot create download directory for %s: %s", nick, filename, e)
            return

        # Create a new DCC connection
        dcc: AioDCCConnection = self.bot.dcc("raw")  # type: ignore
        dcc.raw_handler = self.bot.transfer_handler.on_raw_chunk

        try:
            if use_ssl:
                # Use a client TLS context. DCC/SDCC does not verify peer identity,
                # so we disable certificate verification while optionally presenting
                # our own certificate if one is configured or generated.
                ssl_context = self.bot._get_dcc_ssl_context(server=False)
                connect_factory = AioFactory(ssl=ssl_context)
            else:
                connect_factory = AioFactory()
        except Exception as e:
            # The dcc is already registered with the reactor; drop it.
            logger.error("[%s] Cannot create SSL context for %s: %s", nick, filename, e)
            dcc.disconnect()
            return

        now = time.time()

        transfer_item = create_transfer(
            nick=nick,
            server=self.bot.server,
            peer_address=peer_address,
            peer_port=peer_port,
            file_path=download_path,
            filename=filename,
            size=size,
            offset=offset or 0,
            use_ssl=bool(use_ssl),
            completed=bool(completed),
            now=now,
        )

        # Store the information about the file transfer
        # check if we already have an entry by the CTCP message from XDCC bot
        transfer_item = self.bot._register_transfer(filename, transfer_item, now)

        self.bot.current_transfers[dcc] = transfer_item

        # Schedule the connection to be established
        self.bot.loop.create_task(self.bot._connect_dcc(dcc, peer_address, peer_port, connect_factory, transfer_item))

    async def _connect_dcc(
        self,
        dcc: AioDCCConnection,
        peer_address: str,
        peer_port: int,
        connect_factory: AioFactory,
        transfer_item: dict[str, Any],
    ) -> None:
        """Connect a DCC session, enforcing the private-address check.

        DCC SEND offers may carry a hostname instead of an IP literal; resolve
        it here so `allow_private_ips` still applies to the resolved addresses.

        """
        if not self.bot.config.get("allow_private_ips", False) and await self.bot._host_is_private(peer_address, peer_port):
            logger.warning("Rejected %s: peer address %s resolves to a private IP", transfer_item.get("filename"), peer_address)
            transfer_item["status"] = "error"
            transfer_item["error"] = "Private peer address not allowed"
            self.bot.current_transfers.pop(dcc, None)
            dcc.disconnect("Private address not allowed")
            return
        await dcc.connect(peer_address, peer_port, connect_factory=connect_factory, transfer_item=transfer_item)

    async def _host_is_private(self, host: str, port: int) -> bool:
        """Return True if `host` is or resolves to a private IP address."""
        try:
            return ipaddress.ip_address(host).is_private
        except ValueError:
            pass
        try:
            infos = await self.bot.loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            return False  # unresolvable - connect() reports the failure itself
        for info in infos:
            try:
                if ipaddress.ip_address(info[4][0]).is_private:
                    return True
            except ValueError:
                continue
        return False

    def _get_passive_dcc_timeout(self) -> int:
        """Return the timeout in seconds to wait for a passive DCC peer to connect."""
        timeout = self.bot.server_config.get("passive_dcc_timeout", self.bot.config.get("passive_dcc_timeout", 60))
        try:
            return int(timeout)
        except (TypeError, ValueError):
            return 60

    def _get_dcc_ssl_context(self, server: bool) -> ssl.SSLContext:
        """Create an SSL context for an SDCC transfer.

        Args:
            server: ``True`` for a passive/listening endpoint, ``False`` for an active connector.

        """
        cert_path, key_path = self.bot.bot_manager.get_or_create_dcc_cert()
        return create_dcc_ssl_context(server, cert_path, key_path)

    def _register_transfer(self, filename: str, transfer_item: dict[str, Any], now: float) -> dict[str, Any]:
        """Merge transfer_item with an existing pending transfer or append it.

        If a pending transfer entry for the same nick/server and filename was
        created within the last 30 seconds, it is merged with the new
        transfer_item so that the pack announcement (md5, id, start_time) is
        preserved. Entries explicitly known to be held in the sender's remote
        queue may be much older and are merged regardless of that short window.

        """
        records = self.bot.bot_manager.transfers.get(filename)
        if not isinstance(records, list):
            records = self.bot.bot_manager.transfers[filename] = []
        for item in records:
            if not isinstance(item, dict):
                continue
            start_time = item.get("start_time")
            if (
                (item.get("peer_address") is None or item.get("resume_pending"))
                and isinstance(start_time, (int, float))
                and (start_time >= now - 30 or item.get("remote_queued") or item.get("resume_pending"))
                and item.get("status") not in TERMINAL_TRANSFER_STATUSES
                and item.get("nick") == transfer_item["nick"]
                and item.get("server") == transfer_item["server"]
            ):
                md5 = item.get("md5")
                transfer_id = item.get("id")
                start_time = item.get("start_time")
                item.update(transfer_item)
                item.pop("remote_queued", None)
                if not transfer_item.get("resume_pending"):
                    item.pop("resume_pending", None)
                if md5:
                    item["md5"] = md5
                if transfer_id:
                    item["id"] = transfer_id
                if start_time:
                    item["start_time"] = start_time
                return item
        records.append(transfer_item)
        return transfer_item

    def init_passive_dcc_connection(
        self,
        nick: str,
        filename: str,
        size: int,
        listen_ip: str | None = None,
        port_range: tuple[int, int] | None = None,
        token: int | None = None,
        use_ssl: bool = False,
        offset: int = 0,
        file_path: str | None = None,
    ) -> None:
        """Initialize a passive DCC connection (listen for incoming connection).

        This method sets up a listening socket for the peer to connect to,
        sends a CTCP reply with the bot's IP and port, and stores the transfer
        information in the ``current_transfers`` dictionary.

        Args:
            nick (str): The name of the peer.
            filename (str): The name of the file to receive.
            size (int): The size of the file.
            listen_ip (str | None): IP address to bind to. If None, uses the default.
            port_range (tuple[int, int] | None): Port range to try. If None, uses OS-assigned port.
            token (int | None): Passive negotiation token to echo in the reverse DCC SEND.
            use_ssl (bool): Whether to wrap the listener and reverse reply in TLS (SDCC/SSEND).
            offset (int): Resume offset for the file.
            file_path (str | None): Optional explicit download path (used for resumes).

        """
        nick = nick.lower()

        logger.info("[%s] Setting up passive DCC for %s, size: %d bytes", nick, filename, size)

        dcc: AioDCCConnection = self.bot.dcc("raw")  # type: ignore
        dcc.raw_handler = self.bot.transfer_handler.on_raw_chunk

        async def _setup() -> None:
            local_download_path = file_path or os.path.join(self.bot.download_path, filename)
            incomplete_suffix = get_incomplete_suffix(self.bot.config)
            if not file_path and incomplete_suffix:
                local_download_path += incomplete_suffix

            # A second writer on the same path would corrupt the file.
            if self.bot.transfer_handler.path_in_use(local_download_path):
                logger.warning("Rejected %s: file already being downloaded to %s", filename, local_download_path)
                dcc.disconnect()
                return

            # Reserve before the first await so a concurrent passive setup
            # for the same path fails its own check.
            self.bot.transfer_handler.reserve_path(local_download_path)
            try:
                # Ensure the download directory exists before the listener is
                # bound and advertised to the peer so failures cannot leak it.
                download_dir = os.path.dirname(local_download_path)
                try:
                    if download_dir:
                        os.makedirs(download_dir, exist_ok=True)
                except OSError as e:
                    logger.error("[%s] Cannot create download directory for %s: %s", nick, filename, e)
                    dcc.disconnect()
                    return

                try:
                    ssl_context = self.bot._get_dcc_ssl_context(server=True) if use_ssl else None
                    if listen_ip and port_range:
                        await dcc.listen(addr=listen_ip, port=port_range, ssl=ssl_context)
                    elif listen_ip:
                        await dcc.listen(addr=listen_ip, ssl=ssl_context)
                    elif port_range:
                        await dcc.listen(port=port_range, ssl=ssl_context)
                    else:
                        await dcc.listen(ssl=ssl_context)
                except Exception as e:
                    logger.error("[%s] Failed to start passive DCC listener for %s: %s", nick, filename, e)
                    dcc.disconnect()
                    return

                if dcc.localaddress is None or dcc.localport is None:
                    logger.error("Passive DCC listen succeeded but localaddress/localport not set")
                    dcc.disconnect()
                    return

                try:
                    ip_numstr = irc.client.ip_quad_to_numstr(dcc.localaddress)
                    verb = "SSEND" if use_ssl else "SEND"
                    parts = [ip_numstr, str(dcc.localport), str(size)]
                    if token is not None:
                        parts.append(str(token))
                    _send_dcc_query(self.bot.connection, nick, verb, filename, *parts)
                except Exception as e:
                    logger.error("[%s] Failed to advertise passive DCC listener for %s: %s", nick, filename, e)
                    dcc.disconnect()
                    return
                logger.info("[%s] Passive DCC listening on %s:%d for %s", nick, dcc.localaddress, dcc.localport, filename)

                now = time.time()
                transfer_item = create_transfer(
                    nick=nick,
                    server=self.bot.server,
                    peer_address=dcc.localaddress,
                    peer_port=dcc.localport,
                    file_path=local_download_path,
                    filename=filename,
                    size=size,
                    offset=offset,
                    use_ssl=use_ssl,
                    completed=False,
                    now=now,
                )

                # Merge with existing pending transfer if available
                transfer_item = self.bot._register_transfer(filename, transfer_item, now)

                self.bot.current_transfers[dcc] = transfer_item

                timeout = self.bot._get_passive_dcc_timeout()
                if timeout > 0:
                    self.bot.loop.create_task(self.bot._wait_passive_timeout(dcc, transfer_item, timeout))
            finally:
                self.bot.transfer_handler.release_path(local_download_path)

        self.bot.loop.create_task(_setup())

    async def _wait_passive_timeout(self, dcc: AioDCCConnection, transfer: dict, timeout: int) -> None:
        """Close a passive listener if no peer connects within the timeout."""
        await asyncio.sleep(timeout)
        if getattr(dcc, "connected", False) or transfer.get("connected") or transfer.get("status") in ("completed", "failed", "error", "cancelled"):
            return
        transfer["status"] = "failed"
        transfer["error"] = f"Passive DCC timeout: no peer connected after {timeout}s"
        # Remove from current_transfers first so the disconnect event handler
        # does not try to finalize the transfer and overwrite our timeout state.
        self.bot.current_transfers.pop(dcc, None)
        try:
            dcc.disconnect()
        except Exception as e:
            logger.debug("Error disconnecting stale passive DCC listener: %s", e)

    async def _add_md5_check_queue_item(self, transfer: dict) -> None:
        """Add a transfer to the MD5 check queue.

        This method adds a transfer to the MD5 check queue.
        The file will be processed by the MD5 processor thread in the bot manager.

        Args:
            transfer (dict): The transfer to add to the MD5 check queue.

        """
        await self.bot.bot_manager.md5_check_queue.put(transfer)

    async def _add_extract_queue_item(self, transfer: dict) -> None:
        """Add a transfer to the archive extraction queue.

        The file will be processed by the extract processor in the bot manager.
        The manager deduplicates, so a record is never queued twice.

        Args:
            transfer (dict): The transfer to add to the extract queue.

        """
        self.bot.bot_manager.queue_extract_if_eligible(transfer)
