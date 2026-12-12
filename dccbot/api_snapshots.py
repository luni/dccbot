"""Snapshot construction helpers for the HTTP and websocket APIs."""

from __future__ import annotations

import datetime
import logging
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING

from dccbot.transfers import ensure_transfer_defaults, transfer_speeds

if TYPE_CHECKING:
    from dccbot.manager import IRCBotManager

logger = logging.getLogger(__name__)


def build_transfer_snapshot(bot_manager: IRCBotManager) -> list[dict[str, object]]:
    """Collect current transfer information."""
    snapshot: list[dict[str, object]] = []
    now = time.time()
    transfers_data = getattr(bot_manager, "transfers", {})
    if not isinstance(transfers_data, Mapping):
        transfers_data = {}

    for filename, transfers in transfers_data.items():
        if not isinstance(transfers, list):
            continue
        for transfer in transfers:
            try:
                ensure_transfer_defaults(filename, transfer, now=now)
                speed, speed_avg = transfer_speeds(transfer, now)
            except Exception:
                logger.exception("Skipping malformed transfer record for %s", filename)
                continue

            peer_address = transfer.get("peer_address")
            peer_port = transfer.get("peer_port")
            host = ""
            if peer_address and peer_port is not None:
                host = f"{peer_address}:{peer_port}"

            snapshot.append({
                "server": transfer["server"],
                "filename": filename,
                "nick": transfer["nick"],
                "host": host,
                "size": transfer["size"],
                "received": transfer["bytes_received"] + transfer["offset"],
                "speed": round(speed, 2),
                "speed_avg": round(speed_avg, 2),
                "md5": transfer.get("md5"),
                "file_md5": transfer.get("file_md5"),
                "extract_status": transfer.get("extract_status"),
                "extracted_files": transfer.get("extracted_files"),
                "extract_error": transfer.get("extract_error"),
                "status": transfer.get("status"),
                "error": transfer.get("error"),
                "resumed": transfer.get("offset", 0) > 0,
                "connected": transfer.get("connected"),
            })
    return snapshot


def build_queue_snapshot(bot_manager: IRCBotManager) -> list[dict[str, object]]:
    """Collect pending send-queue items for every connected server, one entry per target bot."""
    snapshot: list[dict[str, object]] = []
    bots = getattr(bot_manager, "bots", {})
    if not isinstance(bots, Mapping):
        return snapshot
    for server, bot in bots.items():
        for target, items in bot.queue_snapshot().items():
            snapshot.append({"server": server, "target": target, "items": items})
    return snapshot


def build_info_payload(bot_manager: IRCBotManager, transfers: list[dict[str, object]], queues: list[dict[str, object]]) -> dict[str, object]:
    """Build the payload returned by the /info endpoint."""
    networks: list[dict[str, object]] = []
    response: dict[str, object] = {
        "networks": networks,
        "transfers": transfers,
        "queues": queues,
    }
    for server, bot in bot_manager.bots.items():
        channels: list[dict[str, str]] = []
        network_info: dict[str, object] = {"server": server, "nickname": bot.nick, "channels": channels}

        for channel, last_active in bot.joined_channels.items():
            channels.append({
                "name": channel,
                "last_active": datetime.datetime.fromtimestamp(last_active).isoformat(),
            })

        networks.append(network_info)
    return response
