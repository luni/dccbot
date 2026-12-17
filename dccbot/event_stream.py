"""Bounded buffer of broadcast events shared by websocket and long-poll clients."""

import asyncio
import threading
import uuid
from collections import deque


def collapse_snapshots(entries: list[dict]) -> list[dict]:
    """Drop superseded transfer/queue snapshots, keeping log order and the newest state.

    Snapshots are cumulative state, so only the latest per type carries
    information; intermediate ones would render outdated state and fire
    stale transitions on the client.
    """
    last_snapshots: dict[str, dict] = {}
    out: list[dict] = []
    for event in entries:
        if event.get("type") in ("transfers", "queues"):
            last_snapshots[event["type"]] = event
        else:
            out.append(event)
    out.extend(last_snapshots.values())
    return out


class BufferedEventStream:
    """Append-only buffer of broadcast events with seq cursors and long-poll waiters.

    Every payload websocket clients receive (log entries, transfer and queue
    snapshots) is appended here with a monotonically increasing `seq`, so
    /events long-poll clients can replay whatever they missed. `boot_id`
    identifies this stream incarnation so clients can detect server restarts.
    """

    def __init__(self, maxlen: int = 500) -> None:
        """Initialize an empty BufferedEventStream."""
        self.events: deque[dict] = deque(maxlen=maxlen)
        self.seq = 0
        self.boot_id = uuid.uuid4().hex
        self.waiters: set[asyncio.Future] = set()
        self.event_loop: asyncio.AbstractEventLoop | None = None
        self._lock = threading.Lock()
        self._snapshot_fingerprints: dict[str, bytes] = {}

    def set_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Set the event loop used to wake long-poll waiters."""
        self.event_loop = loop

    def append(self, event: dict) -> dict:
        """Buffer an event with the next seq and wake long-poll waiters."""
        with self._lock:
            self.seq += 1
            event["seq"] = self.seq
            self.events.append(event)
        loop = self.event_loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self._wake_waiters)
        return event

    def append_snapshot(self, payload: dict, fingerprint: bytes, state_key: str) -> dict | None:
        """Buffer a snapshot event unless it repeats the last buffered version."""
        with self._lock:
            if self._snapshot_fingerprints.get(state_key) == fingerprint:
                return None
            self._snapshot_fingerprints[state_key] = fingerprint
        return self.append(payload)

    def events_since(self, since: int) -> tuple[list[dict], int, bool]:
        """Return (events with seq > since, latest seq, whether earlier events were dropped)."""
        with self._lock:
            entries = [event for event in self.events if event.get("seq", 0) > since]
            truncated = since > 0 and bool(self.events) and since < self.events[0].get("seq", 0) - 1
            return entries, self.seq, truncated

    def _wake_waiters(self) -> None:
        """Resolve pending waiters. Runs on the event loop."""
        for fut in list(self.waiters):
            if not fut.done():
                fut.set_result(None)
