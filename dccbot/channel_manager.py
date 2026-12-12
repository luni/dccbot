"""Channel membership and command-queue processing for IRCBot."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

import irc.client_aio

from dccbot.aiodcc import NonStrictAioConnection as AioConnection
from dccbot.command_pipeline import handle_nick_command, handle_part_command
from dccbot.transfers import TERMINAL_TRANSFER_STATUSES

if TYPE_CHECKING:
    from dccbot.ircbot import IRCBot

logger = logging.getLogger(__name__)


class ChannelManager:
    """Encapsulates channel membership and command-queue behavior for one bot."""

    def __init__(self, bot: IRCBot) -> None:
        """Initialize the channel manager for a specific IRC bot instance."""
        self.bot = bot

    async def join_channel(self, channel: str) -> None:
        """Join the specified channel.

        Args:
            channel (str): The channel to join.

        If the channel is empty or the bot is already in the channel,
        this function does nothing and returns.

        """
        if not channel:
            return

        normalized_channel = channel.lower()
        if normalized_channel in self.bot.joined_channels:
            return

        if not getattr(self.bot.connection, "connected", False):
            logger.warning("Not joining %s: not connected to %s", channel, self.bot.server)
            return

        self.bot.pending_join_failures.pop(normalized_channel, None)
        self.bot.connection.join(channel)
        logger.info("Try to join channel: %s", channel)

    async def part_channel(self, channel: str, reason: str | None = None) -> None:
        """Part the specified channel.

        Args:
            channel (str): The channel to part.
            reason (str): Optional part message to send to the server.

        """
        normalized_channel = channel.lower()
        if normalized_channel not in self.bot.joined_channels:
            # If the channel is empty or the bot is not in the channel, do nothing
            return

        if not getattr(self.bot.connection, "connected", False):
            # The server already dropped us; just forget the channel so pending
            # work drains instead of failing to send PART.
            logger.warning("Not parting %s: not connected to %s", channel, self.bot.server)
            self.bot._forget_channel(normalized_channel)
            return

        self.bot.connection.part(channel, reason or "")
        logger.info("Parted channel: %s (%s)", channel, reason)
        self.bot.last_active = time.time()
        self.bot._forget_channel(normalized_channel)

    async def queue_command(self, data: dict) -> None:
        """Queue a command to be processed by the bot.

        Args:
            data (dict): The command to be processed. The command should be a dictionary with the following keys:
                - command (str): The command to be processed. The command can be any of the following:
                    - part: Part the channel.
                    - join: Join the channel.
                    - quit: Quit the server.
                    - nick: Change the bot's nickname.
                - channels (list of str): The channels to be processed. The channels are only required if the command is part or join.
                - reason (str): The reason for the command. The reason is only required if the command is part or quit.
                - nick (str): The new nickname. Only required if the command is nick.

        `send` commands don't go through this queue — use `queue_send()` instead, which
        throttles them per target-bot nick rather than serializing them with join/part.

        """
        await self.bot.command_queue.put(data)
        logger.debug("Queued command: %s", data)
        self.bot._kick_reconnect()

    def _expand_channels(self, channels: list[str]) -> dict[str, str]:
        """Expand a channel list with any configured also_join channels."""
        expanded: dict[str, str] = {}
        also_join = self.bot.server_config.get("also_join", {})
        for channel in channels:
            expanded[channel.lower()] = channel
            # also_join keys are lowercased by config normalization
            for also_join_channel in also_join.get(channel.lower(), []):
                expanded[also_join_channel.lower()] = also_join_channel
        return expanded

    def _expand_part_channels(self, channels: list[str]) -> dict[str, str]:
        """Expand a part list with also_join channels that are no longer needed.

        An also_join channel is only parted along with its primary when no
        other still-joined primary claims it and it is not a configured
        primary channel itself.bot.
        """
        expanded = {channel.lower(): channel for channel in channels}
        also_join = self.bot.server_config.get("also_join", {})
        primaries = {channel.lower() for channel in self.bot.server_config.get("channels", [])}

        extras: dict[str, str] = {}
        for channel in channels:
            for extra in also_join.get(channel.lower(), []):
                extras[extra.lower()] = extra

        for normalized, original in extras.items():
            if normalized in primaries:
                continue
            shared = any(
                normalized in {e.lower() for e in extra_channels}
                for primary, extra_channels in also_join.items()
                if primary in self.bot.joined_channels and primary not in expanded
            )
            if not shared:
                expanded[normalized] = original
        return expanded

    def _channels_with_active_transfers(self) -> set[str]:
        """Return mapped channels whose nicks have a non-terminal transfer.

        Used by cleanup() so a channel is not parted while a download is
        queued, connecting, or in progress - even during quiet periods
        with no traffic to refresh the idle timestamp.
        """
        if not self.bot.bot_channel_map:
            return set()

        active_nicks = set()
        for transfers in self.bot.bot_manager.transfers.values():
            if not isinstance(transfers, list):
                continue
            for transfer in transfers:
                if not isinstance(transfer, dict):
                    continue
                if transfer.get("server") == self.bot.server and transfer.get("status") not in TERMINAL_TRANSFER_STATUSES:
                    active_nicks.add((transfer.get("nick") or "").lower())

        if not active_nicks:
            return set()
        return {channel for nick, channels in self.bot.bot_channel_map.items() if nick in active_nicks for channel in channels}

    def _forget_channel(self, normalized: str) -> None:
        """Drop a channel from joined_channels and all nick channel mappings.

        Keeping stale mappings would let nick activity keep parted or kicked
        also_join channels artificially warm and never idle out.
        """
        self.bot.joined_channels.pop(normalized, None)
        for nick in [n for n, chans in self.bot.bot_channel_map.items() if normalized in chans]:
            self.bot.bot_channel_map[nick].discard(normalized)
            if not self.bot.bot_channel_map[nick]:
                del self.bot.bot_channel_map[nick]

    async def _join_channels(self, channels: list[str]) -> None:
        """Join specified channels and wait for confirmation.

        Args:
            channels (list of str): The channels to join.

        """
        waiting_channels = self.bot._expand_channels(channels)
        for channel in waiting_channels.values():
            await self.bot.join_channel(channel)

        retry = 0
        for retry in range(10):
            if not getattr(self.bot.connection, "connected", False):
                # join_channel() already warned; no confirmation can arrive
                # while offline, so don't wait out the retry loop.
                return
            for normalized in list(waiting_channels):
                if normalized in self.bot.joined_channels:
                    waiting_channels.pop(normalized, None)
                elif normalized in self.bot.pending_join_failures:
                    waiting_channels.pop(normalized, None)
                    self.bot.pending_join_failures.pop(normalized, None)

            if not waiting_channels:
                break
            await asyncio.sleep(1)

        if waiting_channels:
            details: list[str] = []
            for normalized, original in waiting_channels.items():
                reason = self.bot.pending_join_failures.pop(normalized, None)
                if reason:
                    details.append(f"{original} ({reason})")
                else:
                    details.append(original)

            logger.warning("Failed to join channels %s after %s seconds", ", ".join(details), retry + 1)

    def _resolve_channel_from_event(
        self,
        event: irc.client_aio.Event,
        fallback: str | None = None,
    ) -> str | None:
        candidates: list[str | None] = []
        if fallback:
            candidates.append(fallback)
        if getattr(event, "arguments", None):
            candidates.extend(event.arguments)
        candidates.append(getattr(event, "target", None))

        for candidate in candidates:
            if candidate and " " not in candidate and candidate.lower() != self.bot.nick.lower():
                return candidate
        return None

    def _store_join_failure(self, event: irc.client_aio.Event, reason: str, fallback_channel: str | None = None) -> None:
        channel = self.bot._resolve_channel_from_event(event, fallback_channel)
        normalized = channel.lower() if channel else None
        if normalized:
            self.bot.pending_join_failures[normalized] = reason
            self.bot.joined_channels.pop(normalized, None)

        logger.warning("Unable to join channel %s: %s", channel or "(unknown)", reason)

    def _touch_channels_for_nick(self, nick: str) -> None:
        """Bump activity timestamps for channels associated with a nick.

        Only updates channels the bot has actually joined so that parted
        channels are not re-created.
        """
        self.bot.transfer_handler._touch_nick(nick)

    def _update_channel_mapping(self, user: str, channels: list[str]) -> None:
        """Update bot's channel mapping for a user and bump activity for the channels.

        The mapping includes also_join channels so that transfer activity
        keeps them from being parted by the idle cleanup while a download
        is running.
        """
        self.bot.bot_channel_map.setdefault(user, set()).update(self.bot._expand_channels(channels))
        self.bot._touch_channels_for_nick(user)

    async def _handle_join_command(self, data: dict[str, Any]) -> None:
        """Join the channels specified in the command."""
        if data.get("channels"):
            await self.bot._join_channels(data["channels"])

    async def _handle_part_command(self, data: dict[str, Any]) -> None:
        """Delegate part command to command pipeline."""
        await handle_part_command(self.bot, data)

    async def _handle_nick_command(self, data: dict[str, Any]) -> None:
        """Delegate nick command to command pipeline."""
        await handle_nick_command(self.bot, data)

    async def process_command_queue(self) -> None:
        """Process commands from the command queue.

        This function runs an infinite loop that checks the command queue for new commands.
        It will process commands according to their type (join or part). `send` commands
        bypass this queue entirely — see `queue_send()`.

        """
        authenticated = await self.bot._handle_authentication()
        if not getattr(self.bot.connection, "connected", False):
            # Connection already dropped; on_welcome restarts this consumer once
            # it is back, so don't issue JOINs on a dead transport.
            return
        if not authenticated:
            # A dead consumer on a live connection strands all queued work, so
            # proceed - NickServ auth is best-effort on unenforced networks.
            logger.warning("IRC registration/authentication not confirmed on %s - proceeding anyway", self.bot.server)

        # Rejoin channels still tracked from a previous connection - after a
        # reconnect joined_channels is already populated, so join_channel()
        # would skip them; issue raw JOINs here instead.
        for normalized in list(self.bot.joined_channels):
            if not getattr(self.bot.connection, "connected", False):
                break
            if normalized in self.bot.banned_channels:
                continue
            self.bot.connection.join(normalized)

        channels = self.bot.server_config.get("channels", [])
        if channels:
            await self.bot._join_channels(channels)

        while True:
            data: dict[str, Any] = await self.bot.command_queue.get()
            self.bot.last_active = time.time()

            if not data:
                continue

            try:
                handlers: dict[str, Any] = {
                    "join": self.bot._handle_join_command,
                    "part": self.bot._handle_part_command,
                    "nick": self.bot._handle_nick_command,
                }
                handler = handlers.get(data["command"])
                if handler is not None:
                    await handler(data)
            except Exception:
                logger.exception("Unhandled error processing command: %s", data)

    def on_channelisfull(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_CHANNELISFULL (471)."""
        self.bot._store_join_failure(event, "Channel is full")

    def on_inviteonlychan(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_INVITEONLYCHAN (473)."""
        self.bot._store_join_failure(event, "Invite-only channel")

    def on_bannedfromchan(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_BANNEDFROMCHAN (474)."""
        self.bot._store_join_failure(event, "Banned from channel")
        channel = self.bot._resolve_channel_from_event(event)
        if channel:
            self.bot.banned_channels.add(channel.lower())

    def on_nochanmodes(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_NOCHANMODES (477)."""
        reason = event.arguments[1] if len(event.arguments) > 1 else "Channel mode prevents join"
        self.bot._store_join_failure(event, reason)

    def on_badchannelkey(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_BADCHANNELKEY (475)."""
        self.bot._store_join_failure(event, "Bad channel key/password")

    def on_badchanmask(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_BADCHANMASK (476)."""
        self.bot._store_join_failure(event, "Bad channel mask")

    def on_toomanychannels(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_TOOMANYCHANNELS (405)."""
        self.bot._store_join_failure(event, "Too many channels joined")

    def on_nosuchchannel(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Handle ERR_NOSUCHCHANNEL (403)."""
        reason = event.arguments[1] if len(event.arguments) > 1 else "No such channel"
        self.bot._store_join_failure(event, reason)

    def on_part(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Process operations after receiving a PART message from the server.

        If the bot was parted from the channel, remove it from the list of joined channels.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.

        """
        if (event.source.nick or "").lower() != self.bot.nick.lower():
            return

        channel_name = event.target.lower()
        if channel_name in self.bot.joined_channels:
            logger.info("Left channel %s: %s", event.target, event.arguments)
            self.bot._forget_channel(channel_name)

    def on_join(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Process operations after receiving a JOIN message from the server.

        If the bot was joined the channel, add it to the list of joined channels.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.

        """
        if (event.source.nick or "").lower() != self.bot.nick.lower():
            return

        channel_name = event.target.lower()
        if channel_name not in self.bot.joined_channels:
            logger.info("Joined channel %s: %s", event.target, event.arguments)
            self.bot.joined_channels[channel_name] = time.time()
            self.bot.banned_channels.discard(channel_name)

    def on_kick(self, connection: AioConnection, event: irc.client_aio.Event) -> None:
        """Process operations after receiving a KICK message from the server.

        If the bot was kicked from the channel, remove it from the list of joined channels.

        Args:
            connection (irc.client_aio.AioConnection): The connection to the IRC server.
            event (irc.client_aio.Event): The event that triggered this method to be called.

        """
        kicked_nick = (event.arguments[0] or "").lower() if event.arguments else ""
        if kicked_nick != self.bot.nick.lower():
            return

        logger.info("Kicked from channel %s: %s", event.target, event.arguments)
        channel_name = event.target.lower()
        if channel_name in self.bot.joined_channels:
            self.bot._forget_channel(channel_name)
