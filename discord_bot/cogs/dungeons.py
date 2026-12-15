"""Dungeons Command Group Cog for PyRo (HAVOC).

Implements `/dungeons` with subcommands:
- `/dungeons open <target>`: ALL Dungeons, ND, HD, CD
- `/dungeons ping <target>`: ALL Dungeons, ND, HD, CD
- `/dungeons announce_ffa <target>`: All Dungeons (ND Gribbs, HD Minis), ND Gribbs, HD Minis, CD PvE, NDB, HDB, CDB
"""

import asyncio
from datetime import datetime
import logging
from typing import List, Optional
import zoneinfo

import discord
from discord import app_commands
from discord.ext import commands

from auth import GuildSession
from core.config import Config
from crawler.ffa_monitor import (
    build_combined_dungeon_open_embed,
    build_dungeon_open_embed,
    build_ffa_announcement_embed,
    get_cd_boss_ffa_status,
    get_cd_pve_ffa_status,
    get_hd_boss_ffa_status,
    get_hd_minis_ffa_status,
    get_nd_boss_ffa_status,
    get_nd_ffa_status,
)
from crawler.pipeline import (
    DUNGEON_METADATA,
    get_active_dungeon_instance_ids,
    open_guild_dungeon,
)
from discord_bot.bot import _has_officer_access
from scheduler.daily_reset import schedule_exception_dungeon_jobs

CHAOS_RED_COLOR = 0xDC2626
IST_TZ = zoneinfo.ZoneInfo("Asia/Kolkata")


class DungeonsCog(commands.GroupCog, group_name="dungeons", group_description="Manage HAVOC guild dungeons (Open, Ping, Announce FFA)"):
    """Slash command group `/dungeons` for officers."""

    def __init__(self, bot: commands.Bot, config: Config, logger: logging.Logger) -> None:
        super().__init__()
        self.bot = bot
        self.config = config
        self.logger = logger

    async def _resolve_target_channel(self, fallback_channel: Optional[Any]) -> Optional[Any]:
        chan_raw = str(
            getattr(self.config.discord, "dungeon_channel_id", "")
            or getattr(self.config.discord, "applications_channel_id", "")
        ).strip()
        if chan_raw.isdigit():
            ch = self.bot.get_channel(int(chan_raw))
            if not ch:
                try:
                    ch = await self.bot.fetch_channel(int(chan_raw))
                except Exception:
                    ch = None
            if ch:
                return ch
        return fallback_channel

    async def _require_officer(self, interaction: discord.Interaction) -> bool:
        if _has_officer_access(interaction.user, self.config):
            return True
        denied = discord.Embed(
            title="⛔ Access Denied",
            description="Only **HAVOC** Officers and Admins can execute `/dungeons` commands.",
            color=CHAOS_RED_COLOR,
        )
        denied.set_footer(text="HAVOC • Agents of Chaos • PyRo")
        await interaction.response.send_message(embed=denied, ephemeral=True)
        return False

    # -------------------------------------------------------------
    # /dungeons open
    # -------------------------------------------------------------
    @app_commands.command(name="open", description="Open guild dungeon(s) on demonicscans.org using HAVOC presets")
    @app_commands.describe(
        target="Which dungeon(s) to open",
        hp_multiplier="Optional HP multiplier (ignored for ALL Dungeons, which uses 1.5x/5x/3x defaults)",
    )
    @app_commands.choices(
        target=[
            app_commands.Choice(name="ALL Dungeons (Defaults: ND 1.5x, HD 5x, CD 3x)", value="ALL"),
            app_commands.Choice(name="ND (Normal Dungeon — Default 1.5x)", value="ND"),
            app_commands.Choice(name="HD (Hard Dungeon — Default 5x)", value="HD"),
            app_commands.Choice(name="CD (Cube Dungeon — Default 3x)", value="CD"),
        ],
        hp_multiplier=[
            app_commands.Choice(name="1x", value="1"),
            app_commands.Choice(name="1.25x", value="1.25"),
            app_commands.Choice(name="1.5x", value="1.5"),
            app_commands.Choice(name="1.75x", value="1.75"),
            app_commands.Choice(name="2x", value="2"),
            app_commands.Choice(name="2.25x", value="2.25"),
            app_commands.Choice(name="2.5x", value="2.5"),
            app_commands.Choice(name="2.75x", value="2.75"),
            app_commands.Choice(name="3x", value="3"),
            app_commands.Choice(name="5x", value="5"),
        ],
    )
    async def cmd_open(
        self,
        interaction: discord.Interaction,
        target: app_commands.Choice[str],
        hp_multiplier: Optional[app_commands.Choice[str]] = None,
    ) -> None:
        if not await self._require_officer(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)

        now_ist = datetime.now(IST_TZ)
        is_all = target.value == "ALL"
        if is_all:
            targets = ["ND", "HD"] if now_ist.weekday() == 6 else ["ND", "HD", "CD"]
            chosen_hp = None  # Always use HAVOC defaults (ND 1.5x, HD 5x, CD 3x)
        else:
            targets = [target.value]
            chosen_hp = hp_multiplier.value if hp_multiplier else None

        def _open_all() -> List[dict]:
            results = []
            with GuildSession(self.config, self.logger) as session:
                for dt in targets:
                    res = open_guild_dungeon(session, dt, hp_multiplier=chosen_hp, logger=self.logger)
                    results.append(res)
            return results

        results = await asyncio.to_thread(_open_all)
        dest_chan = await self._resolve_target_channel(interaction.channel)

        succeeded = [r for r in results if r.get("success")]
        if is_all and succeeded and dest_chan:
            combined_emb = build_combined_dungeon_open_embed(succeeded, opened_by=interaction.user.mention)
            await dest_chan.send(embed=combined_emb)

        summary_lines: List[str] = []
        for res in results:
            dt = res.get("dungeon_type", "?")
            if res.get("success"):
                from database import set_system_metadata_value
                if res.get("instance_id"):
                    set_system_metadata_value(self.config.database.db_path, f"auto_open_pinged_{dt}", str(res["instance_id"]))
                if not is_all and dest_chan:
                    open_emb = build_dungeon_open_embed(res, opened_by=interaction.user.mention)
                    await dest_chan.send(embed=open_emb)
                schedule_exception_dungeon_jobs(dt, now_ist, self.config.database.db_path, self.logger)
                summary_lines.append(
                    f"✅ **{res['display_name']} (`{dt}`, `{res.get('hp_multiplier', '1')}x`)** — Instance `#{res.get('instance_id', 'N/A')}`"
                )
            else:
                summary_lines.append(f"❌ **{dt}** failed: `{res.get('message', 'Unknown error')}`")

        ack = discord.Embed(
            title="🔥 Dungeon Open Summary",
            description="\n".join(summary_lines),
            color=CHAOS_RED_COLOR,
        )
        ack.set_footer(text="HAVOC • Agents of Chaos • PyRo")
        await interaction.followup.send(embed=ack, ephemeral=True)

    # -------------------------------------------------------------
    # /dungeons ping
    # -------------------------------------------------------------
    @app_commands.command(name="ping", description="Post active dungeon portal links to the guild channel")
    @app_commands.describe(target="Which dungeon(s) to ping")
    @app_commands.choices(
        target=[
            app_commands.Choice(name="ALL Dungeons", value="ALL"),
            app_commands.Choice(name="ND (Normal Dungeon)", value="ND"),
            app_commands.Choice(name="HD (Hard Dungeon)", value="HD"),
            app_commands.Choice(name="CD (Cube Dungeon)", value="CD"),
        ]
    )
    async def cmd_ping(self, interaction: discord.Interaction, target: app_commands.Choice[str]) -> None:
        if not await self._require_officer(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)

        def _get_ids() -> dict:
            with GuildSession(self.config, self.logger) as session:
                return get_active_dungeon_instance_ids(session, self.logger)

        active_ids = await asyncio.to_thread(_get_ids)
        targets = ["ND", "HD", "CD"] if target.value == "ALL" else [target.value]
        dest_chan = await self._resolve_target_channel(interaction.channel)

        lines: List[str] = []
        thumb: Optional[str] = None
        for dt in targets:
            meta = DUNGEON_METADATA[dt]
            inst_id = active_ids.get(dt, "").strip()
            if inst_id:
                url = f"https://demonicscans.org/guild_dungeon_enter.php?id={inst_id}"
                lines.append(f"⚔️ **[{meta['display_name']} — {meta['name']}]({url})** (`#{inst_id}`)")
                if thumb is None:
                    thumb = meta["image_url"]
            else:
                lines.append(f"⚪ **{meta['display_name']} (`{dt}`)** — No active instance found")

        ping_emb = discord.Embed(
            title="🔥 HAVOC Dungeon Call to Arms!",
            description="\n".join(lines),
            color=CHAOS_RED_COLOR,
            timestamp=discord.utils.utcnow(),
        )
        if thumb:
            ping_emb.set_thumbnail(url=thumb)
        ping_emb.set_footer(text="HAVOC • Agents of Chaos • PyRo")

        if dest_chan:
            await dest_chan.send(embed=ping_emb)

        ack = discord.Embed(
            title="📣 Dungeon Ping Sent",
            description=f"Posted **{target.name}** portal embed.",
            color=0x2ECC71,
        )
        ack.set_footer(text="HAVOC • Agents of Chaos • PyRo")
        await interaction.followup.send(embed=ack, ephemeral=True)

    # -------------------------------------------------------------
    # /dungeons announce_ffa
    # -------------------------------------------------------------
    @app_commands.command(name="announce_ffa", description="Manually announce Free-For-All (FFA) for dungeon targets")
    @app_commands.describe(target="Which dungeon target(s) are now FFA")
    @app_commands.choices(
        target=[
            app_commands.Choice(name="All Dungeons (ND Gribbs, HD Minis)", value="ALL_FFA"),
            app_commands.Choice(name="ND Gribbs", value="ND_MOBS"),
            app_commands.Choice(name="HD Minis", value="HD_MINIS"),
            app_commands.Choice(name="CD PvE", value="CD_PVE"),
            app_commands.Choice(name="NDB", value="ND_BOSS"),
            app_commands.Choice(name="HDB", value="HD_BOSS"),
            app_commands.Choice(name="CDB", value="CD_BOSS"),
        ]
    )
    async def cmd_announce_ffa(self, interaction: discord.Interaction, target: app_commands.Choice[str]) -> None:
        if not await self._require_officer(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)

        phases = ["ND_MOBS", "HD_MINIS"] if target.value == "ALL_FFA" else [target.value]

        def _collect_statuses() -> List[tuple]:
            out = []
            with GuildSession(self.config, self.logger) as session:
                active_ids = get_active_dungeon_instance_ids(session, self.logger)
                for ph in phases:
                    if ph == "ND_MOBS":
                        inst = active_ids.get("ND", "")
                        if inst:
                            out.append((ph, get_nd_ffa_status(session, inst, self.logger)))
                    elif ph == "ND_BOSS":
                        inst = active_ids.get("ND", "")
                        if inst:
                            out.append((ph, get_nd_boss_ffa_status(session, inst, self.logger)))
                    elif ph == "HD_MINIS":
                        inst = active_ids.get("HD", "")
                        if inst:
                            out.append((ph, get_hd_minis_ffa_status(session, inst, self.logger)))
                    elif ph == "HD_BOSS":
                        inst = active_ids.get("HD", "")
                        if inst:
                            out.append((ph, get_hd_boss_ffa_status(session, inst, self.logger)))
                    elif ph == "CD_PVE":
                        inst = active_ids.get("CD", "")
                        if inst:
                            out.append((ph, get_cd_pve_ffa_status(session, inst, self.logger)))
                    elif ph == "CD_BOSS":
                        inst = active_ids.get("CD", "")
                        if inst:
                            out.append((ph, get_cd_boss_ffa_status(session, inst, self.logger)))
            return out

        statuses = await asyncio.to_thread(_collect_statuses)
        dest_chan = await self._resolve_target_channel(interaction.channel)

        if not statuses:
            empty_emb = discord.Embed(
                title="⚠️ No Active Dungeon Instances",
                description=f"Could not find active instance ID(s) on `demonicscans.org` for **{target.name}**.",
                color=CHAOS_RED_COLOR,
            )
            empty_emb.set_footer(text="HAVOC • Agents of Chaos • PyRo")
            await interaction.followup.send(embed=empty_emb, ephemeral=True)
            return

        posted = 0
        for _, st in statuses:
            _, emb, _ = build_ffa_announcement_embed(st, is_hourly_reminder=False, is_test_mode=False)
            if dest_chan:
                await dest_chan.send(embed=emb)
                posted += 1

        ack = discord.Embed(
            title="🔥 FFA Announced",
            description=f"Dispatched **{posted}** FFA embed(s) for **{target.name}**.",
            color=0x2ECC71,
        )
        ack.set_footer(text="HAVOC • Agents of Chaos • PyRo")
        await interaction.followup.send(embed=ack, ephemeral=True)
