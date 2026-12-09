"""Guild Chat Cog — polls in-game Guild [HVC] chat every 10 minutes and posts new messages in 1 embed."""

import asyncio
import json
import logging
from typing import Any, List, Optional

import discord
from discord.ext import commands

from auth import GuildSession
from core.config import Config
from crawler.guild_chat import GuildChatMessage, build_guild_chat_embed, fetch_guild_chat_messages
from database import get_db_connection, get_system_metadata_value, set_system_metadata_value

LAST_SEEN_IDS_KEY = "guild_chat_last_seen_ids"


class GuildChatCog(commands.Cog):
    """Posts initial last 5 Guild [HVC] messages and polls every 10 minutes for new messages."""

    def __init__(self, bot: commands.Bot, config: Config, logger: logging.Logger) -> None:
        self.bot = bot
        self.config = config
        self.logger = logger
        self._task: Optional[asyncio.Task[Any]] = None

    async def cog_load(self) -> None:
        self._task = asyncio.create_task(self._poll_loop())

    async def cog_unload(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()

    async def sync_once(self) -> int:
        """Checks Guild [HVC] chat once and posts any new messages in 1 embed. Returns count posted."""
        chan_raw = str(
            getattr(self.config.discord, "guild_chat_channel_id", "")
            or getattr(self.config.discord, "applications_channel_id", "")
        ).strip()
        if not chan_raw.isdigit():
            return 0

        channel = self.bot.get_channel(int(chan_raw))
        if not channel:
            try:
                channel = await self.bot.fetch_channel(int(chan_raw))
            except Exception as exc:
                self.logger.warning("Guild Chat target channel %s inaccessible: %s", chan_raw, exc)
                return 0

        def _fetch() -> List[GuildChatMessage]:
            with GuildSession(self.config, self.logger) as session:
                return fetch_guild_chat_messages(session, self.logger)

        messages = await asyncio.to_thread(_fetch)
        if not messages:
            self.logger.debug("Guild Chat poll: 0 messages parsed.")
            return 0

        with get_db_connection(self.config.database.db_path) as conn:
            seen_raw = get_system_metadata_value(conn, LAST_SEEN_IDS_KEY)
            is_initial = seen_raw is None
            seen_ids: List[str] = json.loads(seen_raw) if seen_raw else []
            seen_set = set(seen_ids)

            if is_initial:
                to_post = messages[-5:]
            else:
                to_post = [m for m in messages if m.msg_id not in seen_set]

            if not to_post:
                return 0

            embed = build_guild_chat_embed(to_post, is_initial=is_initial)
            await channel.send(embed=embed)

            updated_ids = (seen_ids + [m.msg_id for m in messages])[-200:]
            # Deduplicate preserving order
            dedup_ids = list(dict.fromkeys(updated_ids))
            set_system_metadata_value(conn, LAST_SEEN_IDS_KEY, json.dumps(dedup_ids))

        self.logger.info("💬 Posted %d Guild [HVC] chat message(s) to #%s.", len(to_post), getattr(channel, "name", chan_raw))
        return len(to_post)

    async def _poll_loop(self) -> None:
        await self.bot.wait_until_ready()
        while not self.bot.is_closed():
            try:
                await self.sync_once()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.logger.warning("Guild Chat poll loop note: %s", exc)
            await asyncio.sleep(600)  # Every 10 minutes
