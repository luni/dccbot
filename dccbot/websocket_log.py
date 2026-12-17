"""Logging support for websocket clients."""

import asyncio
import datetime
import json
import logging

from aiohttp import web

from dccbot.event_stream import BufferedEventStream


class WebSocketLogHandler(logging.Handler):
    """Custom logging handler to send logs to connected WebSocket clients.

    Attributes:
        websockets (Set[web.WebSocketResponse]): Set of WebSocket
            connections to send log entries to.
        event_stream (BufferedEventStream): Shared event buffer; emitted
            records are appended for /events long-poll clients.

    """

    websockets: set[web.WebSocketResponse]
    event_loop: asyncio.AbstractEventLoop | None

    def __init__(self, websockets: set[web.WebSocketResponse], event_stream: BufferedEventStream | None = None) -> None:
        """Initialize a WebSocketLogHandler.

        Args:
            websockets (Set[web.WebSocketResponse]): Set of WebSocket
                connections to send log entries to.
            event_stream (BufferedEventStream | None): Shared event buffer.
                A private one is created when omitted.

        """
        super().__init__()
        self.websockets = websockets
        self.event_stream = event_stream or BufferedEventStream()
        self.event_loop = None

    def set_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Set the event loop used to dispatch websocket sends."""
        self.event_loop = loop
        self.event_stream.set_event_loop(loop)

    def emit(self, record: logging.LogRecord) -> None:
        """Send a log entry to connected WebSocket clients.

        Args:
            record (logging.LogRecord): The log record to send.

        """
        log_entry = {
            "type": "log",
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "level": record.levelname,
            "message": self.format(record),
        }
        # Serialize before append(): the buffered copy gains a seq cursor that
        # websocket payloads intentionally do not carry.
        payload = json.dumps(log_entry)
        self.event_stream.append(log_entry)

        targets = []
        for ws in list(self.websockets):
            if ws.closed:
                self.websockets.discard(ws)
            else:
                targets.append(ws)
        if not targets:
            return

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        event_loop = self.event_loop
        in_event_loop = running_loop is not None and running_loop is event_loop

        if in_event_loop:
            for ws in targets:
                send_task = asyncio.create_task(ws.send_str(payload))
                # Consume send failures so they are not logged as unretrieved.
                send_task.add_done_callback(lambda t: t.cancelled() or t.exception())
        elif event_loop is not None and event_loop.is_running():
            for ws in targets:
                asyncio.run_coroutine_threadsafe(ws.send_str(payload), event_loop)
