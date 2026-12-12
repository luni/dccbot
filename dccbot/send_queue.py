"""Per-nick XDCC send queue implementation for IRCBot."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from typing import TYPE_CHECKING, Any

from dccbot.command_pipeline import connection_can_write, handle_send_command
from dccbot.transfers import TERMINAL_TRANSFER_STATUSES

if TYPE_CHECKING:
    from dccbot.ircbot import IRCBot

logger = logging.getLogger(__name__)

SEND_QUEUE_POLL_INTERVAL = 0.5
SEND_QUEUE_EXPAND_MAX = 500

XDCC_RANGE_RE = re.compile(r"^xdcc\s+(s)?(send|batch)\s+(\S+)(?:\s+(.*))?$", re.I)
XDCC_RANGE_SEGMENT_RE = re.compile(r"^#?(\d+)(?:-#?(\d+))?$")


def _expand_range_segment(segment: str, current_count: int, message: str) -> list[int] | None:
    """Expand one numeric pack or range segment, or return None when invalid/oversized."""
    seg = XDCC_RANGE_SEGMENT_RE.match(segment)
    if not seg:
        return None
    first = int(seg.group(1))
    if seg.group(2) is None:
        return [first]

    last = int(seg.group(2))
    # Bound the span before extending so a huge range like 1-999999999
    # is rejected without materializing it.
    if current_count + abs(last - first) + 1 > SEND_QUEUE_EXPAND_MAX:
        logger.debug("Not expanding oversized xdcc pack spec: %s", message)
        return None
    step = 1 if last >= first else -1
    return list(range(first, last + step, step))


def _expand_xdcc_range(message: str) -> list[str]:
    """Expand a numeric `xdcc send`/`xdcc batch` pack spec into individual sends.

    `xdcc batch 1-3` becomes `xdcc send #1`, `xdcc send #2`, `xdcc send #3` -
    expanded items always use the single-pack SEND verb (or SSEND when the
    original was already SSL-rewritten), which every bot supports, while a
    lone `batch <n>` is ambiguous with a group name. Comma-separated mixes of
    numbers and ranges (`1,3-4`) work too, descending ranges keep their order,
    and a trailing password is appended to each expanded send.

    Single-pack `send`/`ssend` messages, specs that aren't purely numeric
    (group names, `*pattern` filters), and specs that would expand beyond
    SEND_QUEUE_EXPAND_MAX packs are returned unchanged so the bot receives
    the message exactly as written.

    """
    match = XDCC_RANGE_RE.match(message)
    if not match:
        return [message]

    ssl = "s" if match.group(1) else ""
    tail = match.group(4)

    packs: list[int] = []
    for segment in match.group(3).split(","):
        expanded = _expand_range_segment(segment, len(packs), message)
        if expanded is None:
            return [message]
        packs.extend(expanded)
        if len(packs) > SEND_QUEUE_EXPAND_MAX:
            logger.debug("Not expanding oversized xdcc pack spec: %s", message)
            return [message]

    if len(packs) == 1 and match.group(2).lower() == "send":
        return [message]

    suffix = f" {tail.strip()}" if tail else ""
    return [f"xdcc {ssl}send #{n}{suffix}" for n in packs]


class SendQueueManager:
    """Encapsulates per-nick XDCC send queue behavior for one IRC bot."""

    def __init__(self, bot: IRCBot) -> None:
        """Initialize the send queue manager for a specific IRC bot instance."""
        self.bot = bot

    def _get_send_queue_setting(self, key: str, default: float) -> float:
        """Get a send-queue timing setting, with per-server override support."""
        value = self.bot.server_config.get(key, self.bot.config.get(key, default))
        try:
            value = float(value)
        except (TypeError, ValueError):
            return default
        return value if math.isfinite(value) and value >= 0 else default

    async def queue_send(self, data: dict[str, Any]) -> None:
        """Queue `xdcc send`-style command(s), throttled per target bot nick.

        Numeric `xdcc send`/`xdcc batch` pack ranges (e.g. `xdcc batch 1-5`)
        are expanded into one queued `xdcc send` per pack, so bots without
        batch support still receive the whole range and each pack can be
        tracked and cancelled individually.

        Spawns a dedicated consumer task for the nick on first use; later
        calls for the same nick just enqueue onto the existing queue so
        requests to that bot are sent one at a time.

        Args:
            data (dict): The send command, same shape as `handle_send_command` expects
                (`user`, `message`, optional `channels`).

        """
        if not data.get("user") or not data.get("message"):
            return

        nick = data["user"].lower().strip()
        messages = _expand_xdcc_range(data["message"])
        queue = self.bot.send_queues.setdefault(nick, asyncio.Queue())
        items = self.bot.send_queue_items.setdefault(nick, [])
        for message in messages:
            item = dict(data)
            item["message"] = message
            item["queued_at"] = time.time()
            items.append(item)
            await queue.put(item)
            logger.debug("[%s] Queued send: %s", nick, message)

        if nick not in self.bot.send_queue_tasks:
            self.bot.send_queue_tasks[nick] = asyncio.create_task(self.bot._process_send_queue(nick))
        self.bot._kick_reconnect()

    def queue_snapshot(self) -> dict[str, list[dict[str, Any]]]:
        """Return the queued sends still pending (not yet sent), keyed by nick."""
        return {
            nick: [{"message": item.get("message"), "channels": item.get("channels"), "queued_at": item.get("queued_at")} for item in items]
            for nick, items in self.bot.send_queue_items.items()
        }

    def cancel_queued_send(self, nick: str, selector: str | None = None) -> list[dict[str, Any]]:
        """Cancel queued `xdcc send` item(s) for `nick` that haven't been sent yet.

        With no selector, cancels every pending item for `nick`. With a selector,
        narrows to a single item: a plain integer selects it by 1-based position
        in the queue, anything else does a case-insensitive substring match
        against the item's message text.

        Cancelled items are marked so `_process_queued_send` skips them even if
        they're already past `queue.get()` by the time this runs (an
        `asyncio.Queue` has no API to remove an item once it's been put in).

        Returns the cancelled item(s), if any.

        """
        items = self.bot.send_queue_items.get(nick)
        if not items:
            return []

        if selector is None:
            cancelled = list(items)
            items.clear()
        else:
            index = None
            if selector.isdigit():
                # A numeric selector is positional only - no substring
                # fallback, or "0"/"99" would match unrelated messages.
                if 1 <= int(selector) <= len(items):
                    index = int(selector) - 1
            else:
                for i, item in enumerate(items):
                    if selector.lower() in str(item.get("message", "")).lower():
                        index = i
                        break
            if index is None:
                return []
            cancelled = [items.pop(index)]

        if not items:
            del self.bot.send_queue_items[nick]

        for item in cancelled:
            item["cancelled"] = True
            logger.info("[%s] Cancelled queued send: %s", nick, item.get("message"))

        return cancelled

    def _untrack_queued_send(self, nick: str, data: dict[str, Any]) -> None:
        """Remove `data` from the pending-item snapshot for `nick`, if still present.

        No-op if it was already removed by `cancel_queued_send` before this item
        reached the front of the queue.

        """
        items = self.bot.send_queue_items.get(nick)
        if not items:
            return
        for i, item in enumerate(items):
            if item is data:
                del items[i]
                break
        if not items:
            del self.bot.send_queue_items[nick]

    async def _process_send_queue(self, nick: str) -> None:
        """Consume queued send commands for `nick`, one at a time, forever.

        Runs for the lifetime of the bot once spawned, same lifecycle as
        `process_command_queue`.

        """
        queue = self.bot.send_queues[nick]
        while True:
            data = await queue.get()
            self.bot._untrack_queued_send(nick, data)
            self.bot.send_queue_active.add(nick)
            try:
                await self.bot._process_queued_send(nick, data)
            except Exception:
                logger.exception("[%s] Unhandled error processing queued send", nick)
            finally:
                self.bot.send_queue_active.discard(nick)
                queue.task_done()

    async def _process_queued_send(self, nick: str, data: dict[str, Any]) -> None:
        """Send one queued command, then wait before the next one may go out.

        After sending, waits at least `send_queue_delay` seconds, then for the
        resulting transfer (if any) to settle, plus `send_queue_cooldown`
        before returning, so the next queued item isn't sent too soon.

        """
        if data.get("cancelled"):
            logger.info("[%s] Skipping cancelled queued send: %s", nick, data.get("message"))
            return

        # `send_queue_max_concurrent` bounds how many queue-triggered transfers
        # may be in flight at once across all bots; 0/unset means no cap.
        semaphore = getattr(self.bot.bot_manager, "send_queue_semaphore", None)
        if isinstance(semaphore, asyncio.Semaphore):
            async with semaphore:
                await self.bot._send_queued_command(nick, data)
        else:
            await self.bot._send_queued_command(nick, data)

    async def _send_queued_command(self, nick: str, data: dict[str, Any]) -> None:
        """Send the queued command, then wait for the resulting transfer to settle."""
        while True:
            # Hold queued sends while the connection is down; the reconnect loop
            # brings it back as long as work is pending. Sending on a dead
            # transport raises, so only proceed once both are healthy.
            while not connection_can_write(self.bot.connection):
                if self.bot._closing:
                    return
                await asyncio.sleep(1)

            # After a reconnect, wait for registration/NickServ auth again. A
            # timeout on a live connection is best-effort - some networks never
            # enforce auth - while a dead transport sends us back to waiting.
            ready = await self.bot._handle_authentication()
            if not ready and not connection_can_write(self.bot.connection):
                continue
            if not ready:
                logger.warning("IRC registration/authentication not confirmed on %s - proceeding anyway", self.bot.server)

            # Sends bypass `process_command_queue`, which is what bumps
            # `last_active` for join/part, so bump it here to keep the server
            # from idling out.
            sent_at = time.time()
            self.bot.last_active = sent_at
            if await handle_send_command(self.bot, data) is not False:
                break

            if self.bot._closing:
                return
            logger.warning("Send to %s failed because the IRC transport is broken; retrying when reconnected", nick)
            self.bot._kick_reconnect()
            await asyncio.sleep(1)

        await self.bot._wait_for_queued_transfer(nick, sent_at)

    def _find_transfer_since(self, nick: str, since: float, *, active_only: bool = False) -> dict[str, Any] | None:
        """Return the first transfer record for `nick` on this server started at/after `since`.

        With `active_only`, transfers already in a terminal status are skipped.

        """
        for records in self.bot.bot_manager.transfers.values():
            if not isinstance(records, list):
                continue
            for item in records:
                if not isinstance(item, dict):
                    continue
                if active_only and item.get("status") in TERMINAL_TRANSFER_STATUSES:
                    continue
                start_time = item.get("start_time")
                if item.get("nick") == nick and item.get("server") == self.bot.server and isinstance(start_time, (int, float)) and start_time >= since:
                    return item
        return None

    async def _wait_for_queued_transfer(self, nick: str, sent_at: float) -> None:
        """Wait for the bot's response to settle before the next queued send goes out.

        `send_queue_delay` is a minimum gap since `sent_at`: it is always waited in
        full, even if the resulting transfer finishes sooner. After that, waits until
        `nick` has had no active transfer (started since `sent_at`) for
        `send_queue_cooldown` seconds in a row. A transfer starting during that quiet
        period restarts it, so every file of an `xdcc batch` is covered, including the
        short gap before the bot offers the next file.

        `send_queue_max_wait` bounds how long an active transfer may go without any
        progress, so a transfer record that never resolves — e.g. a pack announcement
        with no follow-up DCC SEND — cannot stall this nick's queue forever, while a
        long batch that keeps progressing is waited for in full.

        """
        delay = self.bot._get_send_queue_setting("send_queue_delay", 15)
        max_wait = self.bot._get_send_queue_setting("send_queue_max_wait", 300)
        cooldown = self.bot._get_send_queue_setting("send_queue_cooldown", 5)

        remaining_delay = sent_at + delay - time.time()
        if remaining_delay > 0:
            await asyncio.sleep(remaining_delay)

        last_progress = time.time()
        progress_marker: tuple[Any, Any] | None = None
        quiet_since: float | None = None
        while True:
            now = time.time()
            transfer = self.bot._find_transfer_since(nick, sent_at, active_only=True)
            if transfer is None:
                if quiet_since is None:
                    quiet_since = now
                if now - quiet_since >= cooldown:
                    return
            else:
                quiet_since = None
                marker = (transfer.get("id"), transfer.get("bytes_received"))
                if marker != progress_marker:
                    progress_marker = marker
                    last_progress = now
                elif now - last_progress >= max_wait:
                    logger.warning(
                        "[%s] Queued transfer for %s made no progress within send_queue_max_wait=%ds; proceeding anyway",
                        nick,
                        transfer.get("filename"),
                        max_wait,
                    )
                    break
            await asyncio.sleep(SEND_QUEUE_POLL_INTERVAL)

        if cooldown > 0:
            await asyncio.sleep(cooldown)
