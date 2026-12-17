"""Tests for the /events long-polling endpoint."""

import asyncio
import logging
from collections import deque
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


@pytest_asyncio.fixture
async def log_client(aiohttp_client: Callable[[Any], Awaitable[TestClient]]) -> AsyncGenerator[tuple[TestClient, IRCBotAPI], None]:
    """Create an API client with access to the shared event stream."""
    api = IRCBotAPI(config_file="config.json", bot_manager=AsyncMock())
    api.ws_log_handler.set_event_loop(asyncio.get_running_loop())
    api.event_stream.set_event_loop(asyncio.get_running_loop())
    client = await aiohttp_client(api.app)
    yield client, api


@pytest.mark.asyncio
async def test_events_since_zero_injects_state(log_client):
    """GET /events?since=0 returns current transfer and queue snapshots."""
    client, _api = log_client
    resp = await client.get("/events", params={"since": "0", "timeout": "0"})
    assert resp.status == 200
    data = await resp.json()
    events = data["events"]
    assert [e["type"] for e in events[-2:]] == ["transfers", "queues"]
    # Injected snapshots carry no seq - they are response-only state, not
    # buffered stream events.
    assert "seq" not in events[-1]
    assert data["truncated"] is False
    assert data["latest_seq"] == _api.event_stream.seq


@pytest.mark.asyncio
async def test_events_since_zero_returns_buffered_first(log_client):
    """Injected snapshots come last so replays cannot shadow current state."""
    client, api = log_client
    api.ws_log_handler.emit(_record("buffered entry"))
    resp = await client.get("/events", params={"since": "0", "timeout": "0"})
    data = await resp.json()
    events = data["events"]
    log_events = [e for e in events if e["type"] == "log"]
    assert [e["message"] for e in log_events] == ["buffered entry"]
    assert log_events[0]["seq"] >= 1
    assert [e["type"] for e in events[-2:]] == ["transfers", "queues"]
    assert "seq" not in events[-1]


@pytest.mark.asyncio
async def test_events_since_filters(log_client):
    """Only events with seq > since are returned, without injected snapshots."""
    client, api = log_client
    base = api.event_stream.seq
    for i in range(3):
        api.event_stream.append({"type": "log", "message": f"entry {i}"})

    resp = await client.get("/events", params={"since": str(base), "timeout": "0"})
    data = await resp.json()
    assert [e["seq"] for e in data["events"]] == [base + 1, base + 2, base + 3]
    assert {e["type"] for e in data["events"]} == {"log"}
    assert data["truncated"] is False


@pytest.mark.asyncio
async def test_events_reports_truncation(log_client):
    """truncated is set when the buffer already dropped events after `since`."""
    client, api = log_client
    base = api.event_stream.seq
    api.event_stream.events = deque(maxlen=3)
    for i in range(5):
        api.event_stream.append({"type": "log", "message": f"entry {i}"})

    resp = await client.get("/events", params={"since": str(base), "timeout": "0"})
    data = await resp.json()
    assert [e["seq"] for e in data["events"]] == [base + 3, base + 4, base + 5]
    assert data["truncated"] is True


@pytest.mark.asyncio
async def test_events_long_poll_resolves_on_new_event(log_client):
    """A pending long-poll returns as soon as an event is appended."""
    client, api = log_client
    request = asyncio.create_task(client.get("/events", params={"since": str(api.event_stream.seq), "timeout": "5"}))
    await asyncio.sleep(0.1)
    api.ws_log_handler.emit(_record("late entry"))
    resp = await request
    assert resp.status == 200
    data = await resp.json()
    assert [e["message"] for e in data["events"]] == ["late entry"]


@pytest.mark.asyncio
async def test_events_long_poll_times_out_empty(log_client):
    """A long-poll with no new events returns an empty list after timeout."""
    client, api = log_client
    api.event_stream.append({"type": "log", "message": "entry 0"})
    seq = api.event_stream.seq
    resp = await client.get("/events", params={"since": str(seq), "timeout": "0.1"})
    assert resp.status == 200
    data = await resp.json()
    assert data["events"] == []
    assert data["latest_seq"] == seq


@pytest.mark.asyncio
async def test_events_resyncs_stale_cursor(log_client):
    """A since beyond the server seq (restart) resyncs like a fresh request."""
    client, api = log_client
    resp = await client.get("/events", params={"since": "99", "timeout": "0"})
    assert resp.status == 200
    data = await resp.json()
    assert [e["type"] for e in data["events"][-2:]] == ["transfers", "queues"]
    assert data["latest_seq"] == api.event_stream.seq


@pytest.mark.asyncio
async def test_events_rejects_invalid_params(log_client):
    """Non-numeric since/timeout values are rejected."""
    client, _api = log_client
    resp = await client.get("/events", params={"since": "abc"})
    assert resp.status == 400
    resp = await client.get("/events", params={"timeout": "xyz"})
    assert resp.status == 400


@pytest.mark.asyncio
async def test_events_rejects_non_finite_timeout(log_client):
    """nan/inf timeouts would hang the request forever - reject them."""
    client, _api = log_client
    for value in ("nan", "inf", "-inf"):
        resp = await client.get("/events", params={"timeout": value})
        assert resp.status == 400, f"timeout={value} should be rejected"


@pytest.mark.asyncio
async def test_events_negative_since_behaves_like_zero(log_client):
    """Negative since values clamp to 0 and include injected state."""
    client, _api = log_client
    resp = await client.get("/events", params={"since": "-5", "timeout": "0"})
    assert resp.status == 200
    data = await resp.json()
    assert [e["type"] for e in data["events"][-2:]] == ["transfers", "queues"]


@pytest.mark.asyncio
async def test_events_stream_dedupes_snapshots(log_client):
    """Repeated identical snapshots are buffered only once."""
    _client, api = log_client
    base = api.event_stream.seq
    payload = {"type": "transfers", "transfers": [{"filename": "a"}]}
    first = api.event_stream.append_snapshot(dict(payload), b"fp1", "transfers")
    second = api.event_stream.append_snapshot(dict(payload), b"fp1", "transfers")
    third = api.event_stream.append_snapshot(dict(payload), b"fp2", "transfers")
    assert first is not None and first["seq"] == base + 1
    assert second is None
    assert third is not None and third["seq"] == base + 2
