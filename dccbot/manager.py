import asyncio
import logging
import threading
import time
from pathlib import Path
from typing import Any

from dccbot.background_tasks import cleanup_background_tasks as cleanup_background_tasks
from dccbot.background_tasks import start_background_tasks as start_background_tasks
from dccbot.config import (
    load_config_file,
    normalize_cert_keys,
    normalize_config_contract,
    normalize_download_path,
    normalize_http_config,
    normalize_server_config,
    normalize_servers,
    validate_transfer_keys,
)
from dccbot.extract import is_extractable
from dccbot.ircbot import IRCBot
from dccbot.ssl_util import get_or_create_dcc_cert
from dccbot.transfer_processing import calculate_md5, process_extract_queue, process_md5_queue

logger = logging.getLogger(__name__)


class IRCBotManager:
    """Manages IRCBots for different servers.

    Attributes:
        config_file (str): The path to the JSON configuration file.
        config (dict): The loaded configuration.
        bots (dict): A dictionary of IRCBot instances, keyed by server name.
        server_idle_timeout (int): The timeout for servers that are idle.
        channel_idle_timeout (int): The timeout for channels that are idle.
        resume_timeout (int): The timeout for resuming transfers.
        transfer_list_timeout (int): The timeout for the transfer list.
        md5_check_queue (Queue): A queue for MD5 checks.

    """

    def __init__(self, config_file: str) -> None:
        """Initialize an IRCBotManager object.

        The configuration is loaded from the file and stored in the
        `config` attribute. The idle timeouts for servers and channels are
        set to the values in the configuration, or to default values if
        not specified.

        Args:
            config_file (str): The path to the JSON configuration file.

        """
        self.config_file = config_file
        self.config = self.load_config()
        self.bots: dict[str, IRCBot] = {}
        self.server_idle_timeout = self.config.get("server_idle_timeout", 1800)  # 30 minutes
        self.channel_idle_timeout = self.config.get("channel_idle_timeout", 1800)  # 30 minutes
        self.resume_timeout = self.config.get("resume_timeout", 30)  # Timeout until ACCEPT response send by server
        self.transfer_list_timeout = self.config.get("transfer_list_timeout", 86400)  # 1 day
        self.md5_check_queue = asyncio.Queue()
        self.extract_queue = asyncio.Queue()
        self.transfers: dict[str, list[dict[str, Any]]] = {}
        max_concurrent = self.config.get("send_queue_max_concurrent", 0)
        self.send_queue_semaphore: asyncio.Semaphore | None = (
            asyncio.Semaphore(max_concurrent) if isinstance(max_concurrent, int) and max_concurrent > 0 else None
        )
        self._dcc_cert_cache_dir: Path | None = None
        self._dcc_cert_paths: tuple[str, str] | None = None
        self._dcc_cert_lock = threading.Lock()

    def get_or_create_dcc_cert(self) -> tuple[str, str]:
        """Return paths to the bot's DCC certificate and private key."""
        if self._dcc_cert_paths is not None:
            return self._dcc_cert_paths
        with self._dcc_cert_lock:
            if self._dcc_cert_paths is not None:
                return self._dcc_cert_paths
            self._dcc_cert_paths = get_or_create_dcc_cert(self.config, self._dcc_cert_cache_dir)
            return self._dcc_cert_paths

    async def cancel_transfer(self, server: str, nick: str, filename: str) -> bool:
        """Cancel a running transfer by server, bot_name, and filename.

        Returns True if cancelled, False if not found or not running.
        """
        server = server.lower()
        nick = nick.lower()

        # Find the bot
        bot = self.bots.get(server)
        if not bot:
            return False

        # Find the transfer in bot.current_transfers
        entry = next(
            (
                (conn, transfer)
                for conn, transfer in bot.current_transfers.items()
                if isinstance(transfer, dict)
                and transfer.get("filename") == filename
                and transfer.get("status") in ("started", "in_progress")
                and str(transfer.get("nick") or "").lower() == nick
            ),
            None,
        )
        if entry is None:
            return False
        dcc, transfer = entry

        # Mark cancelled before disconnecting so the dcc_disconnect event
        # finalizes the transfer as cancelled instead of failed/completed.
        self._mark_cancelled(transfer)
        try:
            dcc.disconnect("Cancelled by user")
        except Exception:
            logger.error("Failed to disconnect DCC connection", exc_info=True)

        bot.current_transfers.pop(dcc, None)

        # Update in manager.transfers if present
        records = self.transfers.get(filename, [])
        if not isinstance(records, list):
            return True
        for t in records:
            if not isinstance(t, dict):
                continue
            if str(t.get("server") or "").lower() == server and str(t.get("nick") or "").lower() == nick and t.get("status") in ("started", "in_progress"):
                self._mark_cancelled(t)
        return True

    @staticmethod
    def _mark_cancelled(transfer: dict[str, Any]) -> None:
        """Mark a transfer record as cancelled."""
        transfer["status"] = "cancelled"
        transfer["error"] = "Cancelled by user"
        transfer["connected"] = False

    def load_config(self) -> dict:
        """Load the configuration from a JSON file.

        Returns the configuration as a dictionary.
        Raises a ValueError if the configuration is invalid.
        """
        return load_config_file(self.config_file)

    @staticmethod
    def _normalize_server_config(server_config: dict[str, Any]) -> None:
        """Normalize case-insensitive values inside a single server config block."""
        normalize_server_config(server_config)

    @staticmethod
    def _normalize_config_contract(config: dict[str, Any]) -> None:
        """Normalize legacy config keys and validate key types."""
        normalize_config_contract(config)

    @staticmethod
    def _validate_transfer_keys(config: dict[str, Any]) -> None:
        """Validate types for transfer-related config keys."""
        validate_transfer_keys(config)

    @staticmethod
    def _normalize_servers(config: dict[str, Any]) -> None:
        """Lowercase server-related keys and normalize each server config."""
        normalize_servers(config)

    @staticmethod
    def _normalize_download_path(config: dict[str, Any]) -> None:
        """Handle the deprecated download_path key and apply the default."""
        normalize_download_path(config)

    @staticmethod
    def _normalize_http_config(config: dict[str, Any]) -> None:
        """Normalize legacy http keys and validate http key types."""
        normalize_http_config(config)

    @staticmethod
    def _normalize_cert_keys(config: dict[str, Any]) -> None:
        """Validate the DCC certificate config keys."""
        normalize_cert_keys(config)

    def queue_extract_if_eligible(self, transfer: dict[str, Any]) -> bool:
        """Queue a transfer record for archive extraction, at most once.

        Checks the auto_extract settings and whether the completed file is an
        archive, and marks the record so the direct post-completion path and
        the deferred post-MD5 path cannot queue the same file twice.

        """
        file_path = transfer.get("file_path")
        if (
            not self.config.get("auto_extract")
            or not file_path
            or transfer.get("_extract_queued")
            or not is_extractable(Path(str(file_path)).name, self.config.get("auto_extract_formats"))
        ):
            return False
        transfer["_extract_queued"] = True
        self.extract_queue.put_nowait(transfer)
        return True

    async def get_bot(self, server: str) -> IRCBot:
        """Get an IRCBot instance for a server.

        If the server is not in the bot manager, a new IRCBot instance will
        be created with the server's configuration.

        Args:
            server: The server to get the IRCBot instance for.

        Returns:
            The IRCBot instance for the server.

        """
        server = server.lower()

        if server not in self.bots:
            server_config = self.config["servers"].get(server, {})
            if not server_config and self.config.get("default_server_config") is not None:
                server_config = self.config["default_server_config"]

            if not server_config:
                raise ValueError(f"No configuration found for server: {server}")

            bot = IRCBot(
                server,
                server_config,
                self.config.get("default_download_path", "./downloads"),
                self.config.get("allowed_mimetypes"),
                self.config.get("max_file_size", 100 * 1024 * 1024),  # Default: 100 MB
                self,
            )
            self.bots[server] = bot
            try:
                await bot.connect()
            except Exception:
                self.bots.pop(server, None)
                raise
        return self.bots[server]

    async def _cleanup_transfers(self) -> None:
        """Clean up the transfer list.

        This method is called periodically to clean up the transfer list.
        It removes all transfers that have been inactive for more than
        self.transfer_list_timeout seconds.

        """
        now = time.time()

        # Records still attached to a live DCC connection must not expire -
        # a very slow transfer would otherwise lose its entry mid-download.
        active_transfers = {id(transfer) for bot in self.bots.values() for transfer in bot.current_transfers.values()}

        expired_transfer_names = []
        for filename, transfers in self.transfers.items():
            if not isinstance(transfers, list):
                expired_transfer_names.append(filename)
                continue
            # Keep transfers that are still within the timeout window.
            # A non-numeric start_time is treated as expired rather than
            # raising TypeError on every cleanup pass.
            transfers[:] = [
                transfer
                for transfer in transfers
                if isinstance(transfer, dict)
                and isinstance(transfer.get("start_time"), (int, float))
                and (transfer["start_time"] + self.transfer_list_timeout >= now or id(transfer) in active_transfers)
            ]
            if not transfers:
                expired_transfer_names.append(filename)

        for filename in expired_transfer_names:
            del self.transfers[filename]

    async def _cleanup_bots(self) -> None:
        """Clean up idle servers and channels.

        This method is called periodically to clean up idle servers and channels.
        It checks each server for idleness and disconnects it if it is idle
        and the idle timeout is set.

        """
        now = time.time()

        idle_servers = []
        for server, bot in list(self.bots.items()):
            if (
                not bot.joined_channels
                and not bot.current_transfers
                and bot.command_queue.empty()
                and not bot.send_queue_items
                and self.server_idle_timeout > 0
                and isinstance(bot.last_active, (int, float))
                and bot.last_active + self.server_idle_timeout < now
            ):
                idle_servers.append(server)
            else:
                try:
                    await bot.cleanup(self.channel_idle_timeout, self.resume_timeout)
                except Exception:
                    logger.exception("Error during cleanup for server %s", server)

        for server in idle_servers:
            bot = self.bots.pop(server, None)
            if bot is None:
                continue
            try:
                await bot.disconnect("Idle timeout")
            except Exception:
                logger.exception("Failed to disconnect idle bot %s", server)

    async def cleanup(self) -> None:
        """Clean up idle bots and channels.

        This is a background task that runs indefinitely. It periodically checks
        for idle servers and channels and cleans them up.

        Raises:
            Exception: If an unhandled exception occurs.

        """
        while True:
            try:
                await self._cleanup_bots()
                await self._cleanup_transfers()

                # Wait 1 second before checking again
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                break
            except Exception:
                # Log the exception and wait 10 seconds before trying again
                logger.exception("Error in cleanup loop, retrying in 10s")
                await asyncio.sleep(10)

    @staticmethod
    def get_md5(filename: str) -> str:
        """Calculate the MD5 hash of a file."""
        return calculate_md5(filename)

    async def check_queue_processor(self, loop: asyncio.AbstractEventLoop, md5_check_queue: asyncio.Queue) -> None:
        """Run a loop that processes jobs from the md5_check_queue."""
        await process_md5_queue(self, loop, md5_check_queue, md5_func=IRCBotManager.get_md5)

    async def extract_queue_processor(self, loop: asyncio.AbstractEventLoop, extract_queue: asyncio.Queue) -> None:
        """Run a loop that processes jobs from the extract_queue."""
        await process_extract_queue(self, loop, extract_queue)
