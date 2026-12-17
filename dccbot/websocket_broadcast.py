"""Websocket fan-out, snapshot deduplication, and periodic broadcast support."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import TYPE_CHECKING, Any

from aiohttp import web

if TYPE_CHECKING:
    from dccbot.app import IRCBotAPI

logger = logging.getLogger(__name__)


class WebSocketBroadcaster:
    """Own websocket broadcast mechanics for an IRCBotAPI instance."""

    def __init__(self, api: IRCBotAPI) -> None:
        """Initialize the broadcaster with its API compatibility facade."""
        self.api = api

    def start(self) -> None:
        """Start periodic transfer snapshots over WebSocket."""
        if not self.api.transfer_broadcast_task:
            self.api.transfer_broadcast_task = asyncio.create_task(self.api.broadcast_transfers())

    async def stop(self) -> None:
        """Stop periodic transfer snapshots over WebSocket."""
        if self.api.transfer_broadcast_task:
            self.api.transfer_broadcast_task.cancel()
            try:
                await self.api.transfer_broadcast_task
            except asyncio.CancelledError:
                pass
            self.api.transfer_broadcast_task = None

    async def run(self) -> None:
        """Broadcast current transfer and send-queue status to all websocket clients."""
        try:
            while True:
                try:
                    await self.api._broadcast_transfers_to_clients()
                except Exception:
                    logger.exception("Error broadcasting transfer snapshot")
                try:
                    await self.api._broadcast_queues_to_clients()
                except Exception:
                    logger.exception("Error broadcasting queue snapshot")
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            pass

    def discard(self, ws: web.WebSocketResponse) -> None:
        """Drop a websocket and its per-client broadcast state."""
        self.api.websockets.discard(ws)
        for state in self.api._broadcast_state.values():
            state.pop(ws, None)

    @staticmethod
    def snapshot_fingerprint(message: str) -> bytes:
        """Return the dedupe fingerprint for a serialized snapshot."""
        return hashlib.blake2b(message.encode(), digest_size=16).digest()

    async def broadcast_message(self, message: str, state_key: str | None = None) -> None:
        """Send a serialized message to open clients, optionally skipping repeats."""
        if not self.api.websockets:
            return

        state = self.api._broadcast_state.get(state_key) if state_key is not None else None
        fingerprint = None
        if state is not None:
            fingerprint = self.api._snapshot_fingerprint(message)
        for ws in list(self.api.websockets):
            if ws.closed:
                self.discard(ws)
                continue
            if state is not None and state.get(ws) == fingerprint:
                continue
            try:
                await ws.send_str(message)
            except ConnectionError:
                self.discard(ws)
            else:
                if state is not None and fingerprint is not None:
                    state[ws] = fingerprint

    async def broadcast_json(self, payload: dict[str, Any]) -> None:
        """Send a JSON payload to all open WebSocket clients."""
        await self.api._broadcast_message(json.dumps(payload))

    async def broadcast_snapshot(self, payload: dict[str, Any], state_key: str) -> None:
        """Broadcast a snapshot only to clients that have not seen this version."""
        message = json.dumps(payload)
        # Serialize before appending: the buffered copy gains a seq cursor that
        # websocket payloads intentionally do not carry.
        self.api.event_stream.append_snapshot(payload, self.api._snapshot_fingerprint(message), state_key)
        await self.api._broadcast_message(message, state_key)

    async def send_snapshot_to_client(self, ws: web.WebSocketResponse, payload: dict[str, Any], state_key: str) -> None:
        """Send a snapshot to one client and remember which version it received."""
        message = json.dumps(payload)
        await ws.send_str(message)
        if ws in self.api.websockets:
            self.api._broadcast_state[state_key][ws] = self.api._snapshot_fingerprint(message)
