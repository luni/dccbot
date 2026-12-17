"""Tests for the /events/stream NDJSON endpoint."""

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient

from dccbot.app import IRCBotAPI


def _record(message: str, level: int = logging.INFO) -> logging.LogRecord:
    """Build a minimal LogRecord for WebSocketLogHandler.emit()."""
    return logging.LogRecord("dccbot", level, __file__, 0, message, (), None)


async def _read_frame(resp: Any) -> dict:
    """Read one NDJSON line from the stream response."""
    raw = await asyncio.wait_for(resp.content.readline(), 2)
    assert raw, "stream closed before a frame arrived"
    return json.loads(raw)


@pytest_asyncio.fixture
async def stream_client(aiohttp_client: Callable[[Any], Awaitable[TestClient]]) -> AsyncGenerator[tuple[TestClient, IRCBotAPI], None]:
    """Create an API client with access to the shared event stream."""
    api = IRCBotAPI(config_file="config.json", bot_manager=AsyncMock())
    api.ws_log_handler.set_event_loop(asyncio.get_running_loop())
    api.event_stream.set_event_loop(asyncio.get_running_loop())
    client = await aiohttp_client(api.app)
    yield client, api


@pytest.mark.asyncio
async def test_stream_starts_with_boot_frame(stream_client):
    """The first line identifies the stream incarnation."""
    client, api = stream_client
    async with client.get("/events/stream") as resp:
        assert resp.status == 200
        assert resp.headers["Content-Type"].startswith("application/x-ndjson")
        frame = await _read_frame(resp)
        assert frame["type"] == "boot"
        assert frame["boot"] == api.event_stream.boot_id
        assert "seq" in frame


@pytest.mark.asyncio
async def test_stream_replays_collapsed_and_flagged(stream_client):
    """Replayed entries carry replay=true; intermediate snapshots are dropped."""
    client, api = stream_client
    api.event_stream.append({"type": "transfers", "transfers": []})
    api.event_stream.append({"type": "log", "message": "one", "level": "INFO", "timestamp": "t"})
    api.event_stream.append({"type": "transfers", "transfers": [{"filename": "newer"}]})
    api.event_stream.append({"type": "log", "message": "two", "level": "INFO", "timestamp": "t"})

    async with client.get("/events/stream", params={"since": "0"}) as resp:
        assert (await _read_frame(resp))["type"] == "boot"
        # boot + collapsed replay (2 logs, newest transfers, newest queues)
        # + 2 injected current-state snapshots
        frames = [await _read_frame(resp) for _ in range(6)]

    types = [f["type"] for f in frames]
    assert types[-2:] == ["transfers", "queues"]
    logs = [f["message"] for f in frames if f["type"] == "log"]
    assert logs == ["one", "two"]
    replayed_transfers = [f for f in frames[:-2] if f["type"] == "transfers"]
    assert len(replayed_transfers) == 1
    assert replayed_transfers[0]["transfers"] == [{"filename": "newer"}]
    assert all(f.get("replay") is True for f in frames)


@pytest.mark.asyncio
async def test_stream_live_events_have_no_replay_flag(stream_client):
    """Events appended after connection arrive live, without the replay flag."""
    client, api = stream_client
    async with client.get("/events/stream", params={"since": str(api.event_stream.seq)}) as resp:
        assert (await _read_frame(resp))["type"] == "boot"
        api.ws_log_handler.emit(_record("live entry"))
        frame = await _read_frame(resp)
        assert frame["type"] == "log"
        assert frame["message"] == "live entry"
        assert "replay" not in frame
        assert frame["seq"] > 0


@pytest.mark.asyncio
async def test_stream_boot_mismatch_resyncs(stream_client):
    """A wrong boot param resets the cursor like a fresh connection."""
    client, api = stream_client
    api.event_stream.append({"type": "log", "message": "early", "level": "INFO", "timestamp": "t"})

    async with client.get("/events/stream", params={"since": "9999", "boot": "stale-boot-id"}) as resp:
        assert (await _read_frame(resp))["type"] == "boot"
        # despite since=9999, the resync replays the buffer: collapsed log +
        # snapshots, then the injected current-state snapshots
        frames = [await _read_frame(resp) for _ in range(5)]
        types = [f["type"] for f in frames]
        assert types == ["log", "transfers", "queues", "transfers", "queues"]
        assert frames[0]["message"] == "early"


@pytest.mark.asyncio
async def test_stream_matching_boot_does_not_resync(stream_client):
    """A correct boot param keeps the cursor authoritative."""
    client, api = stream_client
    since = api.event_stream.seq
    async with client.get(
        "/events/stream",
        params={"since": str(since), "boot": api.event_stream.boot_id},
    ) as resp:
        assert (await _read_frame(resp))["type"] == "boot"
        # no replay, no injected snapshots - the next frame must be a live event
        api.ws_log_handler.emit(_record("next live"))
        frame = await _read_frame(resp)
        assert frame["type"] == "log"
        assert frame["message"] == "next live"


@pytest.mark.asyncio
async def test_stream_rejects_invalid_since(stream_client):
    """Non-numeric since values are rejected."""
    client, _api = stream_client
    resp = await client.get("/events/stream", params={"since": "abc"})
    assert resp.status == 400
