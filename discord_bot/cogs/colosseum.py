"""Dragon Realm Colosseum Matchmaking and Team Recruitment Cog for Ishmael.

Provides an Ahab-themed pirate deck for 3v3 Colosseum team formation,
free agent LFG tracking sorted by player level, private war room threads,
and standalone crew cards with Join, Leave, and Disband controls.
"""

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import sqlite3
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import discord
from discord import app_commands
from discord.ext import commands

from database.colosseum_repository import (
    add_colosseum_team_member,
    add_to_colosseum_lfg,
    create_colosseum_team,
    disband_colosseum_team,
    get_colosseum_config,
    get_colosseum_lfg,
    get_colosseum_player_lfg,
    get_colosseum_team,
    get_colosseum_team_by_member,
    get_colosseum_team_by_name,
    get_colosseum_team_members,
    get_colosseum_teams,
    get_linked_player_profile,
    remove_colosseum_team_member,
    remove_from_colosseum_lfg,
    reset_all_colosseum_data,
    set_colosseum_config,
    sync_colosseum_levels_from_roster,
    update_colosseum_team_message_id,
    update_colosseum_team_thread_id,
)
from database.connection import get_db_connection

# Advanced class specialization tree mapping
ADVANCED_CLASSES: Dict[str, List[Tuple[str, str, str]]] = {
    "Warrior": [
        ("Berserker", "🪓", "Ferocious melee DPS unleashing devastating physical rage"),
        ("Paladin", "🛡️", "Holy vanguard with unbreakable defense and divine protection"),
    ],
    "Cleric": [
        ("Saint", "🕊️", "Supreme support providing massive heals, cleansing, and blessings"),
        ("Inquisitor", "⚖️", "Righteous smiter blending radiant spellbursts with holy judgment"),
    ],
    "Hunter": [
        ("Archer", "🎯", "Long-range precision sharpshooter dealing lethal critical volleys"),
        ("Assassin", "🗡️", "Shadow striker executing stealth strikes and deadly burst damage"),
    ],
    "Mage": [
        ("Grand Mage", "🧙‍♂️", "Master of cataclysmic arcane storms and wide-area destruction"),
        ("Mage Knight", "⚔️", "Spellblade warrior infusing martial strikes with elemental sorcery"),
    ],
}

MAX_TEAM_MEMBERS = 5
LINKING_CHANNEL_ID = "1425909651232264364"


def get_next_colosseum_reset_unix() -> int:
    """Calculates the Unix timestamp for the next upcoming 12:01 AM IST reset."""
    ist_tz = timezone(timedelta(hours=5, minutes=30))
    now_ist = datetime.now(ist_tz)
    candidate = now_ist.replace(hour=0, minute=1, second=0, microsecond=0)
    if candidate <= now_ist:
        candidate += timedelta(days=1)
    return int(candidate.timestamp())


def resolve_base_class(raw_class: Optional[str]) -> str:
    """Normalizes raw in-game class strings to one of the 4 canonical base classes."""
    if not raw_class:
        return "Unknown"
    norm = raw_class.strip().lower()
    if "warrior" in norm or "knight" in norm or "berserk" in norm or "paladin" in norm:
        return "Warrior"
    if "cleric" in norm or "priest" in norm or "saint" in norm or "inquisitor" in norm:
        return "Cleric"
    if "hunter" in norm or "archer" in norm or "assassin" in norm or "ranger" in norm or "thief" in norm:
        return "Hunter"
    if "mage" in norm or "wizard" in norm or "sorcerer" in norm:
        return "Mage"
    return "Unknown"


def build_colosseum_hub_embed(conn: sqlite3.Connection) -> discord.Embed:
    """Builds the main Dragon Realm Colosseum hub embed with 3 distinct subtitles:
    1. Looking for a team
    2. Teams looking for Players (no thread links)
    3. Already formed teams (shows total count of full teams)
    """
    next_reset = get_next_colosseum_reset_unix()
    lfg_players = get_colosseum_lfg(conn)
    teams = get_colosseum_teams(conn)

    embed = discord.Embed(
        title="⚔️ PVP SEASON 6",
        description=(
            "⚔️ **Welcome to the Arena Matchmaking Deck, Voyagers!**\n"
            "Form your 5-player crews or enlist as a free agent below.\n\n"
            f"⏳ **Registration Closes**: <t:{next_reset}:R> (<t:{next_reset}:t>)\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        ),
        color=discord.Color.dark_gold(),
    )

    # 1. Looking for a team (sorted by Level DESC)
    lfg_lines = []
    if lfg_players:
        for idx, p in enumerate(lfg_players, 1):
            adv_cls = p.get("adv_class", "Voyager")
            lvl = p.get("level", 0)
            ign = p.get("player_name", "Unknown")
            did = p.get("discord_id")
            tag = f"<@{did}>" if did and str(did).isdigit() else f"**{ign}**"
            lfg_lines.append(f"`{idx:02d}.` **Lvl {lvl}** • **{adv_cls}** • {tag} (`{ign}`)")
    else:
        lfg_lines.append("*No voyagers currently looking for a team. Click below to enlist!*")

    lfg_text = "\n".join(lfg_lines)
    if len(lfg_text) > 1800:
        lfg_text = "\n".join(lfg_lines[:25]) + f"\n*... and {len(lfg_lines) - 25} more voyagers*"

    embed.add_field(
        name=f"🧭 Looking for a Team ({len(lfg_players)})",
        value=lfg_text,
        inline=False,
    )

    # Separate recruiting teams and full teams
    recruiting_teams = []
    full_teams: List[Tuple[Dict[str, Any], List[Dict[str, Any]]]] = []

    if teams:
        for t in teams:
            t_id = t["team_id"]
            members = get_colosseum_team_members(conn, t_id)
            count = len(members)
            max_m = t.get("max_members", MAX_TEAM_MEMBERS)
            if count >= max_m:
                full_teams.append((t, members))
            else:
                t_name = t["team_name"]
                leader_tag = f"<@{t['leader_discord_id']}>"
                status_badge = f"`({count}/{max_m})`"
                # Thread link omitted from main embed message per user instruction
                recruiting_teams.append(f"• **{t_name}** — Captain: {leader_tag} {status_badge}")

    # 2. Teams looking for Players
    if recruiting_teams:
        teams_text = "\n".join(recruiting_teams)
        if len(teams_text) > 1500:
            teams_text = "\n".join(recruiting_teams[:20]) + f"\n*... and {len(recruiting_teams) - 20} more teams*"
    else:
        teams_text = "*No teams currently seeking players. Click below to commission one!*"

    embed.add_field(
        name=f"⚔️ Teams Looking for Players ({len(recruiting_teams)})",
        value=teams_text,
        inline=False,
    )

    # 3. Already formed teams (full teams listed with Captain and full roster)
    if full_teams:
        formed_lines = []
        for idx, (t, m_list) in enumerate(full_teams, 1):
            t_name = t["team_name"]
            leader_tag = f"<@{t['leader_discord_id']}>"
            roster_parts = []
            for m in m_list:
                did = m["discord_id"]
                tag = f"<@{did}>" if did and str(did).isdigit() else f"**{m['player_name']}**"
                adv = m.get("adv_class", "Voyager")
                roster_parts.append(f"{tag} ({adv})")
            roster_str = ", ".join(roster_parts)
            formed_lines.append(f"`{idx:02d}.` **{t_name}** — Captain: {leader_tag}\n   └ Voyagers: {roster_str}")

        formed_text = "\n".join(formed_lines)
        if len(formed_text) > 1500:
            formed_text = "\n".join(formed_lines[:15]) + f"\n*... and {len(formed_lines) - 15} more full teams*"
    else:
        formed_text = "*No teams fully formed yet.*"

    embed.add_field(
        name=f"🛡️ Already Formed Teams ({len(full_teams)})",
        value=formed_text,
        inline=False,
    )

    embed.set_footer(text="HAVOC • Colosseum Operations")
    return embed


def build_team_card_embed(conn: sqlite3.Connection, team: Dict[str, Any]) -> discord.Embed:
    """Builds a standalone message card for a specific Colosseum crew."""
    team_id = team["team_id"]
    team_name = team["team_name"]
    leader_did = team["leader_discord_id"]
    leader_name = team["leader_name"]
    thread_id = team.get("thread_id")
    max_m = team.get("max_members", MAX_TEAM_MEMBERS)
    members = get_colosseum_team_members(conn, team_id)
    count = len(members)

    is_full = count >= max_m
    color = discord.Color.green() if is_full else discord.Color.gold()
    status_str = f"🔴 **Crew Full & Ready** `({count}/{max_m})`" if is_full else f"🟢 **Recruiting Voyagers** `({count}/{max_m})`"

    member_lines = []
    for i in range(max_m):
        if i < len(members):
            m = members[i]
            prefix = "👑 **Captain**:" if m.get("is_leader") else "⚔️ **Voyager**:"
            did = m["discord_id"]
            tag = f"<@{did}>" if str(did).isdigit() else f"**{m['player_name']}**"
            member_lines.append(f"{i+1}. {prefix} {tag} — Lvl {m['level']} **{m['adv_class']}** (`{m['player_name']}`)")
        else:
            member_lines.append(f"{i+1}. ⚓ *Open Slot (Click 'Request to join crew' below)*")

    th_str = f"<#{thread_id}>" if thread_id else "*None*"
    desc = (
        f"**Captain**: <@{leader_did}> (`{leader_name}`)\n"
        f"**Private War Room**: {th_str}\n"
        f"**Status**: {status_str}\n\n"
        "**Crew Roster**:\n"
        + "\n".join(member_lines)
        + "\n\n*Coordinate strategies & team composition in your private war room!*"
    )

    embed = discord.Embed(
        title=f"⚔️ Colosseum Crew: {team_name}",
        description=desc,
        color=color,
    )
    embed.set_footer(text=f"Crew ID: {team_id} • The Casual AHAB Colosseum")
    return embed


class ColosseumHubView(discord.ui.View):
    """Persistent controls attached to the main Colosseum Deck message."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="I'm Looking for a Crew",
        style=discord.ButtonStyle.primary,
        emoji="🧭",
        custom_id="colosseum_btn_lfg",
        row=0,
    )
    async def btn_lfg(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog: Optional[ColosseumCog] = interaction.client.get_cog("ColosseumCog")  # type: ignore
        if cog:
            await cog.handle_lfg_button(interaction)
        else:
            await interaction.response.send_message("⚠️ Colosseum module is currently reloading. Try again in a moment.", ephemeral=True)

    @discord.ui.button(
        label="Commission a Crew",
        style=discord.ButtonStyle.success,
        emoji="⚓",
        custom_id="colosseum_btn_create_team",
        row=0,
    )
    async def btn_create_team(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog: Optional[ColosseumCog] = interaction.client.get_cog("ColosseumCog")  # type: ignore
        if cog:
            await cog.handle_create_team_button(interaction)
        else:
            await interaction.response.send_message("⚠️ Colosseum module is currently reloading. Try again in a moment.", ephemeral=True)

    @discord.ui.button(
        label="Leave Free Agent Pool",
        style=discord.ButtonStyle.secondary,
        emoji="❌",
        custom_id="colosseum_btn_leave_pool",
        row=0,
    )
    async def btn_leave_pool(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog: Optional[ColosseumCog] = interaction.client.get_cog("ColosseumCog")  # type: ignore
        if cog:
            await cog.handle_leave_pool_button(interaction)
        else:
            await interaction.response.send_message("⚠️ Colosseum module is currently reloading. Try again in a moment.", ephemeral=True)


class ColosseumTeamCardView(discord.ui.View):
    """Persistent buttons attached to individual Colosseum Crew messages."""

    def __init__(self, team_id: str, is_full: bool = False):
        super().__init__(timeout=None)
        self.team_id = team_id

        btn_join = discord.ui.Button(
            label="Request to join crew",
            style=discord.ButtonStyle.success,
            emoji="🤝",
            custom_id=f"col_join_{team_id}",
            disabled=is_full,
            row=0,
        )
        self.add_item(btn_join)

        btn_leave = discord.ui.Button(
            label="Leave Crew",
            style=discord.ButtonStyle.secondary,
            emoji="🚪",
            custom_id=f"col_leave_{team_id}",
            row=0,
        )
        self.add_item(btn_leave)

        btn_disband = discord.ui.Button(
            label="Disband Crew",
            style=discord.ButtonStyle.danger,
            emoji="💥",
            custom_id=f"col_disband_{team_id}",
            row=0,
        )
        self.add_item(btn_disband)


class ColosseumWarRoomView(discord.ui.View):
    """Controls posted in private war room for full teams (Leave & Disband)."""

    def __init__(self, team_id: str):
        super().__init__(timeout=None)
        self.team_id = team_id

        btn_leave = discord.ui.Button(
            label="Leave Crew",
            style=discord.ButtonStyle.secondary,
            emoji="🚪",
            custom_id=f"col_leave_{team_id}",
            row=0,
        )
        self.add_item(btn_leave)

        btn_disband = discord.ui.Button(
            label="Disband Crew",
            style=discord.ButtonStyle.danger,
            emoji="💥",
            custom_id=f"col_disband_{team_id}",
            row=0,
        )
        self.add_item(btn_disband)


class CreateTeamModal(discord.ui.Modal):
    """Modal for naming a new Colosseum Crew."""

    team_name = discord.ui.TextInput(
        label="Crew / Team Name",
        placeholder="e.g. The Flying Dutchman",
        min_length=2,
        max_length=45,
        required=True,
    )

    def __init__(
        self,
        cog: "ColosseumCog",
        adv_class: str,
        player: Dict[str, Any],
        parent_interaction: Optional[discord.Interaction] = None,
    ):
        super().__init__(title="⚓ Commission Colosseum Crew")
        self.cog = cog
        self.adv_class = adv_class
        self.player = player
        self.parent_interaction = parent_interaction

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if self.parent_interaction:
            try:
                await self.parent_interaction.delete_original_response()
            except Exception:
                pass
        name_clean = str(self.team_name.value).strip()
        await self.cog.complete_team_creation(interaction, name_clean, self.adv_class, self.player)


class CaptainApprovalView(discord.ui.View):
    """Buttons posted in private war room for the Captain to approve or decline applicants."""

    def __init__(self, team_id: str, applicant_did: str, adv_class: str):
        super().__init__(timeout=None)
        adv_class_clean = adv_class.replace(" ", "_")
        btn_approve = discord.ui.Button(
            label="Approve Voyager",
            style=discord.ButtonStyle.success,
            emoji="✅",
            custom_id=f"col_app_{team_id}_{applicant_did}_{adv_class_clean}",
            row=0,
        )
        self.add_item(btn_approve)

        btn_reject = discord.ui.Button(
            label="Decline",
            style=discord.ButtonStyle.danger,
            emoji="❌",
            custom_id=f"col_rej_{team_id}_{applicant_did}",
            row=0,
        )
        self.add_item(btn_reject)


class AdvancedClassSelectView(discord.ui.View):
    """Ephemeral view presenting the 2 Advanced Classes corresponding to the player's base class."""

    def __init__(
        self,
        cog: "ColosseumCog",
        player: Dict[str, Any],
        base_class: str,
        action: str,  # 'lfg', 'create', or 'join'
        target_team_id: Optional[str] = None,
    ):
        super().__init__(timeout=120)
        self.cog = cog
        self.player = player
        self.base_class = base_class
        self.action = action
        self.target_team_id = target_team_id

        adv_options = ADVANCED_CLASSES.get(base_class)
        if not adv_options:
            # If base class is Unknown, provide a selection across all advanced classes
            adv_options = [opt for cat in ADVANCED_CLASSES.values() for opt in cat]

        for name, emoji, desc in adv_options:
            btn = discord.ui.Button(
                label=f"{name}",
                style=discord.ButtonStyle.primary,
                emoji=emoji,
                custom_id=f"advcls_{action}_{name.lower().replace(' ', '_')}",
            )
            btn.callback = self._make_callback(name)
            self.add_item(btn)

    def _make_callback(self, chosen_class: str):
        async def callback(interaction: discord.Interaction):
            if self.action == "lfg":
                await self.cog.complete_lfg_enlist(interaction, chosen_class, self.player, self.base_class)
            elif self.action == "create":
                # Open modal to get team name, passing the interaction so on_submit can delete the specialization message
                modal = CreateTeamModal(self.cog, chosen_class, self.player, parent_interaction=interaction)
                await interaction.response.send_modal(modal)
            elif self.action == "join":
                if self.target_team_id:
                    await self.cog.request_join_team(interaction, self.target_team_id, chosen_class, self.player)
        return callback


class ColosseumCog(commands.Cog):
    """Main Cog handling Colosseum matchmaking, private threads, and team cards."""

    def __init__(self, bot: commands.Bot, config: Any, logger: logging.Logger):
        self.bot = bot
        self.config = config
        self.logger = logger
        self.db_path = config.database.db_path
        self.channel_id = getattr(config.discord, "colosseum_channel_id", "1571584189181198446")
        self._refresh_lock = asyncio.Lock()
        self._bg_task: Optional[asyncio.Task] = None
        self._init_task: Optional[asyncio.Task] = None

    async def _get_channel(self) -> Optional[discord.TextChannel | discord.Thread]:
        """Resolves the Colosseum channel from memory cache or Discord API."""
        try:
            ch_id = int(self.channel_id)
        except (ValueError, TypeError):
            self.logger.error("Invalid Colosseum channel ID: %s", self.channel_id)
            return None

        channel = self.bot.get_channel(ch_id)
        if not channel:
            try:
                channel = await self.bot.fetch_channel(ch_id)
            except Exception as e:
                self.logger.warning("Failed to fetch Colosseum channel %s: %s", self.channel_id, e)
                return None
        return channel

    async def cog_load(self) -> None:
        """Starts background periodic refresh task and ensures hub deck is posted."""
        self._bg_task = asyncio.create_task(self._periodic_hub_refresh())

        async def _init_hub():
            try:
                await self.bot.wait_until_ready()
                await asyncio.sleep(2)
                # Refresh live guild_members.php so member levels and classes are completely up to date
                try:
                    from crawler.pipeline import crawl_guild_roster
                    from auth.session import GuildSession
                    loop = asyncio.get_running_loop()
                    with GuildSession(config=self.config, logger=self.logger) as s:
                        await loop.run_in_executor(None, lambda: crawl_guild_roster(s, self.db_path, self.logger, use_offline_fallback=False))
                except Exception as ce:
                    self.logger.debug("Startup live roster crawl note in Colosseum: %s", ce)

                with get_db_connection(self.db_path) as conn:
                    sync_colosseum_levels_from_roster(conn)
                await self.ensure_colosseum_hub_message()
            except asyncio.CancelledError:
                pass
            except Exception as e:
                self.logger.warning("Colosseum hub startup init note: %s", e)

        self._init_task = asyncio.create_task(_init_hub())

    async def cog_unload(self) -> None:
        """Cancels background tasks."""
        if self._bg_task and not self._bg_task.done():
            self._bg_task.cancel()
        if self._init_task and not self._init_task.done():
            self._init_task.cancel()

    async def _periodic_hub_refresh(self) -> None:
        """Periodically refreshes the main hub embed so the countdown timer stays clean."""
        while True:
            try:
                await asyncio.sleep(600)  # Refresh every 10 minutes
                await self.refresh_hub_message()
            except asyncio.CancelledError:
                break
            except Exception as e:
                self.logger.debug("Colosseum periodic refresh notice: %s", e)

    # -------------------------------------------------------------------------
    # Core Account & Team Helper Lookups
    # -------------------------------------------------------------------------
    def _get_linked_player(self, discord_id: int) -> Optional[Dict[str, Any]]:
        """Finds player profile linked to Discord user in SQLite."""
        with get_db_connection(self.db_path) as conn:
            return get_linked_player_profile(conn, str(discord_id))

    # -------------------------------------------------------------------------
    # Hub Initialization & Refresh
    # -------------------------------------------------------------------------
    async def ensure_colosseum_hub_message(self) -> None:
        """Ensures the persistent Colosseum Hub message is posted and valid in the channel,
        and cleans up any lingering card messages for teams that reached full capacity."""
        channel = await self._get_channel()
        if not channel or not isinstance(channel, (discord.TextChannel, discord.Thread)):
            self.logger.warning("Colosseum channel %s not found or inaccessible.", self.channel_id)
            return

        with get_db_connection(self.db_path) as conn:
            hub_msg_id = get_colosseum_config(conn, "hub_message_id")
            embed = build_colosseum_hub_embed(conn)

        view = ColosseumHubView()
        deck_ready = False

        if hub_msg_id and hub_msg_id.isdigit():
            try:
                msg = await channel.fetch_message(int(hub_msg_id))
                await msg.edit(embed=embed, view=view)
                self.logger.info("✅ Verified and updated Colosseum Hub deck #%s in channel %s.", hub_msg_id, self.channel_id)
                deck_ready = True
            except Exception as fe:
                self.logger.debug("Prior Colosseum Hub #%s missing/unreachable: %s. Scanning channel history.", hub_msg_id, fe)

        if not deck_ready:
            # Scan recent history in case the deck exists from a previous session
            try:
                async for m in channel.history(limit=30):
                    if m.author.id == self.bot.user.id and m.embeds:
                        if m.embeds[0].title and ("PVP SEASON 6" in m.embeds[0].title or "DRAGON REALM COLOSSEUM" in m.embeds[0].title):
                            await m.edit(embed=embed, view=view)
                            with get_db_connection(self.db_path) as conn:
                                set_colosseum_config(conn, "hub_message_id", str(m.id))
                            self.logger.info("⚔️ Adopted existing Colosseum Hub deck #%s in channel %s.", m.id, self.channel_id)
                            deck_ready = True
                            break
            except Exception as scan_err:
                self.logger.debug("History scan for Colosseum deck: %s", scan_err)

        if not deck_ready:
            # Post fresh deck
            try:
                new_msg = await channel.send(embed=embed, view=view)
                with get_db_connection(self.db_path) as conn:
                    set_colosseum_config(conn, "hub_message_id", str(new_msg.id))
                self.logger.info("⚔️ Posted fresh Colosseum Hub deck #%s in channel %s.", new_msg.id, self.channel_id)
            except Exception as e:
                self.logger.error("Failed to post Colosseum Hub deck: %s", e)

        # Reconcile team message cards: delete public recruitment cards for full teams
        try:
            with get_db_connection(self.db_path) as conn:
                teams = get_colosseum_teams(conn)
                for t in teams:
                    t_id = t["team_id"]
                    members = get_colosseum_team_members(conn, t_id)
                    raw_max = t.get("max_members")
                    try:
                        max_m = int(raw_max) if raw_max is not None else MAX_TEAM_MEMBERS
                    except (ValueError, TypeError):
                        max_m = MAX_TEAM_MEMBERS
                    if max_m < 2:
                        max_m = MAX_TEAM_MEMBERS
                    msg_id = t.get("message_id")
                    if len(members) >= max_m and max_m >= 5 and msg_id and str(msg_id).isdigit():
                        try:
                            card = await channel.fetch_message(int(msg_id))
                            await card.delete()
                        except Exception:
                            pass
                        update_colosseum_team_message_id(conn, t_id, None)
        except Exception as rec_err:
            self.logger.debug("Colosseum cards reconciliation notice: %s", rec_err)

    async def refresh_hub_message(self) -> None:
        """Refreshes the main Colosseum Deck message in-place."""
        async with self._refresh_lock:
            channel = await self._get_channel()
            if not channel or not isinstance(channel, (discord.TextChannel, discord.Thread)):
                return

            with get_db_connection(self.db_path) as conn:
                hub_msg_id = get_colosseum_config(conn, "hub_message_id")
                embed = build_colosseum_hub_embed(conn)

            if hub_msg_id and hub_msg_id.isdigit():
                try:
                    msg = await channel.fetch_message(int(hub_msg_id))
                    await msg.edit(embed=embed, view=ColosseumHubView())
                except Exception as e:
                    self.logger.debug("Failed to edit Colosseum Hub in-place: %s", e)

    async def refresh_team_card(self, team_id: str) -> None:
        """Refreshes a specific crew's message card in the channel.
        If the team is full (5/5), the public recruiting card in the channel is deleted
        and war room management controls are provided in the private thread.
        If a slot opens back up (<5), a recruiting card is re-posted in the channel.
        """
        with get_db_connection(self.db_path) as conn:
            team = get_colosseum_team(conn, team_id)
            if not team:
                return
            members = get_colosseum_team_members(conn, team_id)
            max_m = team.get("max_members", MAX_TEAM_MEMBERS)
            is_full = len(members) >= max_m
            msg_id = team.get("message_id")
            th_id = team.get("thread_id")
            embed = build_team_card_embed(conn, team)

        channel = await self._get_channel()
        if not channel or not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return

        if is_full:
            # Team is full! Delete public recruitment card from the channel
            if msg_id and str(msg_id).isdigit():
                try:
                    msg = await channel.fetch_message(int(msg_id))
                    await msg.delete()
                except discord.NotFound:
                    pass
                except Exception as e:
                    self.logger.debug("Note deleting full team card #%s for team %s: %s", msg_id, team_id, e)

                with get_db_connection(self.db_path) as conn:
                    update_colosseum_team_message_id(conn, team_id, None)

            # Notify the private war room and provide war room controls (Leave & Disband)
            if th_id and str(th_id).isdigit():
                try:
                    th_obj = self.bot.get_channel(int(th_id))
                    if not th_obj:
                        th_obj = await self.bot.fetch_channel(int(th_id))
                    if th_obj and isinstance(th_obj, discord.Thread):
                        full_embed = discord.Embed(
                            title="🎉 Crew Assembled & Ready for Battle!",
                            description=(
                                f"**All {max_m} voyagers have assembled!**\n"
                                f"The public recruitment card in <#{self.channel_id}> has been retired.\n"
                                f"Your crew is now listed under **Already Formed Teams** on the main deck!\n\n"
                                f"Coordinate battle strategies here in your War Room."
                            ),
                            color=discord.Color.green(),
                        )
                        full_embed.set_footer(text="The Casual AHAB • Colosseum Fleet Operations")
                        view = ColosseumWarRoomView(team_id)
                        await th_obj.send(embed=full_embed, view=view)
                except Exception as te:
                    self.logger.debug("Note sending full crew announcement to war room %s: %s", th_id, te)
            return

        # Team is NOT full:
        if not msg_id or not str(msg_id).isdigit():
            # A slot opened up or card was not yet posted: post new recruitment card
            view = ColosseumTeamCardView(team_id, is_full=False)
            try:
                new_card = await channel.send(embed=embed, view=view)
                with get_db_connection(self.db_path) as conn:
                    update_colosseum_team_message_id(conn, team_id, str(new_card.id))
            except Exception as pe:
                self.logger.error("Failed to post team card message for %s: %s", team["team_name"], pe)
        else:
            # Update existing recruitment card
            try:
                msg = await channel.fetch_message(int(msg_id))
                view = ColosseumTeamCardView(team_id, is_full=False)
                await msg.edit(embed=embed, view=view)
            except discord.NotFound:
                # Message was manually deleted; re-post
                view = ColosseumTeamCardView(team_id, is_full=False)
                try:
                    new_card = await channel.send(embed=embed, view=view)
                    with get_db_connection(self.db_path) as conn:
                        update_colosseum_team_message_id(conn, team_id, str(new_card.id))
                except Exception:
                    pass
            except Exception as e:
                self.logger.debug("Failed to refresh team card #%s for team %s: %s", msg_id, team_id, e)

    # -------------------------------------------------------------------------
    # Button Handlers: LFG & Create Team
    # -------------------------------------------------------------------------
    async def handle_lfg_button(self, interaction: discord.Interaction) -> None:
        """Handles 'I'm Looking for a Crew' button click."""
        player = self._get_linked_player(interaction.user.id)
        if not player:
            await interaction.response.send_message(
                f"⚠️ **Account Not Linked!**\n"
                f"Please head over to <#{LINKING_CHANNEL_ID}> and use `/link` to connect your in-game character first.",
                ephemeral=True,
            )
            return

        with get_db_connection(self.db_path) as conn:
            existing_team = get_colosseum_team_by_member(conn, str(interaction.user.id))
            if existing_team:
                await interaction.response.send_message(
                    f"⚠️ You are already enrolled in crew **{existing_team['team_name']}**!\n"
                    f"Please leave your crew before entering the Free Agent pool.",
                    ephemeral=True,
                )
                return

            existing_lfg = get_colosseum_player_lfg(conn, str(interaction.user.id))

        base_class = resolve_base_class(player.get("player_class"))
        ign = player.get("player_name", interaction.user.display_name)
        lvl = player.get("level", 0)

        view = AdvancedClassSelectView(self, player, base_class, action="lfg")
        status_note = (
            f"\n*(Currently listed as **{existing_lfg['adv_class']}** • Click below to change specialization)*"
            if existing_lfg
            else ""
        )
        await interaction.response.send_message(
            f"🧭 **Colosseum Free Agent Enlistment**\n"
            f"Voyager: **{ign}** (Lvl {lvl} • Base Class: **{base_class}**){status_note}\n\n"
            f"Select your combat specialization for the Colosseum arena:",
            view=view,
            ephemeral=True,
        )

    async def complete_lfg_enlist(
        self,
        interaction: discord.Interaction,
        chosen_class: str,
        player: Dict[str, Any],
        base_class: str,
    ) -> None:
        """Stores the player in the LFG pool and updates the main hub deck."""
        did = str(interaction.user.id)
        player = self._get_linked_player(interaction.user.id) or player
        ign = player.get("player_name", interaction.user.display_name)
        lvl = player.get("level", 0)

        with get_db_connection(self.db_path) as conn:
            add_to_colosseum_lfg(conn, did, ign, lvl, base_class, chosen_class)

        await self.refresh_hub_message()

        try:
            await interaction.response.defer(ephemeral=True)
            await interaction.delete_original_response()
            await interaction.followup.send(
                f"✅ **Roster Enlisted!**\n"
                f"You are now listed under **Looking for a Team** as a **{chosen_class}** (Lvl {lvl}).\n"
                f"Captains and voyagers can now spot you on the main deck!",
                ephemeral=True,
            )
        except Exception:
            try:
                await interaction.response.edit_message(
                    content=(
                        f"✅ **Roster Enlisted!**\n"
                        f"You are now listed under **Looking for a Team** as a **{chosen_class}** (Lvl {lvl}).\n"
                        f"Captains and voyagers can now spot you on the main deck!"
                    ),
                    view=None,
                )
            except Exception:
                pass

    async def handle_leave_pool_button(self, interaction: discord.Interaction) -> None:
        """Handles 'Leave Free Agent Pool' button click."""
        with get_db_connection(self.db_path) as conn:
            removed = remove_from_colosseum_lfg(conn, str(interaction.user.id))

        if removed:
            await self.refresh_hub_message()
            await interaction.response.send_message("⚓ You have stepped down from the Colosseum Free Agent pool.", ephemeral=True)
        else:
            await interaction.response.send_message("ℹ️ You were not listed in the Free Agent pool.", ephemeral=True)

    async def handle_create_team_button(self, interaction: discord.Interaction) -> None:
        """Handles 'Commission a Crew' button click."""
        player = self._get_linked_player(interaction.user.id)
        if not player:
            await interaction.response.send_message(
                f"⚠️ **Account Not Linked!**\n"
                f"Please head over to <#{LINKING_CHANNEL_ID}> and use `/link` to connect your in-game character first.",
                ephemeral=True,
            )
            return

        with get_db_connection(self.db_path) as conn:
            existing_team = get_colosseum_team_by_member(conn, str(interaction.user.id))
            if existing_team:
                await interaction.response.send_message(
                    f"⚠️ You are already in crew **{existing_team['team_name']}**!\n"
                    f"Disband or leave your current crew before creating a new one.",
                    ephemeral=True,
                )
                return

        base_class = resolve_base_class(player.get("player_class"))
        ign = player.get("player_name", interaction.user.display_name)
        lvl = player.get("level", 0)

        view = AdvancedClassSelectView(self, player, base_class, action="create")
        await interaction.response.send_message(
            f"⚓ **Commission a Colosseum Crew**\n"
            f"Captain: **{ign}** (Lvl {lvl} • Base Class: **{base_class}**)\n\n"
            f"First, select your Captain's combat specialization:",
            view=view,
            ephemeral=True,
        )

    async def complete_team_creation(
        self,
        interaction: discord.Interaction,
        team_name: str,
        adv_class: str,
        player: Dict[str, Any],
    ) -> None:
        """Creates the team, private thread, standalone team message card, and updates hub deck."""
        channel = await self._get_channel()
        if not channel or not isinstance(channel, (discord.TextChannel, discord.Thread)):
            await interaction.response.send_message("⚠️ Colosseum channel is inaccessible.", ephemeral=True)
            return

        with get_db_connection(self.db_path) as conn:
            # Check unique name
            existing_by_name = get_colosseum_team_by_name(conn, team_name)
            if existing_by_name:
                await interaction.response.send_message(
                    f"⚠️ A crew named **{team_name}** already exists! Please choose another name.",
                    ephemeral=True,
                )
                return

        # Defer interaction to give time for thread and message creation
        await interaction.response.defer(ephemeral=True)

        team_id = str(uuid.uuid4())[:8]
        leader_did = str(interaction.user.id)
        player = self._get_linked_player(interaction.user.id) or player
        leader_name = player.get("player_name", interaction.user.display_name)
        leader_lvl = player.get("level", 0)

        # 1. Create Private Thread for War Room
        thread_obj: Optional[discord.Thread] = None
        thread_name = f"⚔️ {team_name}"[:100]
        try:
            thread_obj = await channel.create_thread(
                name=thread_name,
                type=discord.ChannelType.private_thread,
                invitable=False,
                reason=f"Colosseum Crew Thread for {team_name}",
            )
        except discord.Forbidden:
            self.logger.warning("Private thread permission missing in %s; falling back to public thread.", self.channel_id)
            try:
                thread_obj = await channel.create_thread(
                    name=thread_name,
                    type=discord.ChannelType.public_thread,
                    reason=f"Colosseum Crew Thread for {team_name}",
                )
            except Exception as te:
                self.logger.error("Failed to create thread for crew %s: %s", team_name, te)
        except Exception as e:
            self.logger.error("Failed to create private thread for crew %s: %s", team_name, e)

        # Add leader to thread
        if thread_obj:
            try:
                await thread_obj.add_user(interaction.user)  # type: ignore
            except Exception as ue:
                self.logger.debug("Note adding leader to thread: %s", ue)

            # Post war room welcome message
            welcome_embed = discord.Embed(
                title=f"⚔️ Crew War Room — {team_name}",
                description=(
                    f"Welcome to your private Colosseum war room, Captain <@{leader_did}>!\n\n"
                    f"⚓ **Crew Leader**: <@{leader_did}> (**{leader_name}** • Lvl {leader_lvl} {adv_class})\n"
                    f"Use this thread to coordinate party compositions, skill rotations, and match timings.\n"
                    f"New crew members will be added here automatically upon joining."
                ),
                color=discord.Color.gold(),
            )
            try:
                await thread_obj.send(embed=welcome_embed)
            except Exception:
                pass

        thread_id_str = str(thread_obj.id) if thread_obj else None

        # 2. Persist in database & remove from LFG if enrolled
        with get_db_connection(self.db_path) as conn:
            create_colosseum_team(
                conn,
                team_id=team_id,
                team_name=team_name,
                leader_discord_id=leader_did,
                leader_name=leader_name,
                leader_level=leader_lvl,
                leader_adv_class=adv_class,
                channel_id=str(self.channel_id),
                thread_id=thread_id_str,
                message_id=None,
                max_members=MAX_TEAM_MEMBERS,
            )
            remove_from_colosseum_lfg(conn, leader_did)
            team_dict = get_colosseum_team(conn, team_id)

        # 3. Post Standalone Team Message Card in the Channel
        card_msg: Optional[discord.Message] = None
        if team_dict:
            with get_db_connection(self.db_path) as conn:
                card_embed = build_team_card_embed(conn, team_dict)
            card_view = ColosseumTeamCardView(team_id, is_full=False)
            try:
                card_msg = await channel.send(embed=card_embed, view=card_view)
                with get_db_connection(self.db_path) as conn:
                    update_colosseum_team_message_id(conn, team_id, str(card_msg.id))
            except Exception as me:
                self.logger.error("Failed to post team card message for %s: %s", team_name, me)

        # 4. Refresh Hub Embed
        await self.refresh_hub_message()

        th_mention = f"<#{thread_obj.id}>" if thread_obj else "the channel"
        await interaction.followup.send(
            f"🎉 **Crew Commissioned!**\n"
            f"Team **{team_name}** is now registered! Your card is posted in <#{self.channel_id}> "
            f"and your private war room has been established in {th_mention}.",
            ephemeral=True,
        )

    # -------------------------------------------------------------------------
    # Team Card Actions: Join, Leave, Disband
    # -------------------------------------------------------------------------
    async def handle_colosseum_interaction(self, interaction: discord.Interaction, custom_id: str) -> None:
        """Global component dispatcher for Colosseum buttons surviving bot restarts."""
        if custom_id == "colosseum_btn_lfg":
            await self.handle_lfg_button(interaction)
        elif custom_id == "colosseum_btn_create_team":
            await self.handle_create_team_button(interaction)
        elif custom_id == "colosseum_btn_leave_pool":
            await self.handle_leave_pool_button(interaction)
        elif custom_id.startswith("col_join_"):
            team_id = custom_id.removeprefix("col_join_")
            await self.handle_join_team_button(interaction, team_id)
        elif custom_id.startswith("col_leave_"):
            team_id = custom_id.removeprefix("col_leave_")
            await self.handle_leave_team_button(interaction, team_id)
        elif custom_id.startswith("col_disband_"):
            team_id = custom_id.removeprefix("col_disband_")
            await self.handle_disband_team_button(interaction, team_id)
        elif custom_id.startswith("col_app_"):
            parts = custom_id.split("_")
            if len(parts) >= 5:
                team_id = parts[2]
                applicant_did = parts[3]
                adv_class = " ".join(parts[4:]).replace("_", " ")
                await self.handle_captain_approve(interaction, team_id, applicant_did, adv_class)
        elif custom_id.startswith("col_rej_"):
            parts = custom_id.split("_")
            if len(parts) >= 4:
                team_id = parts[2]
                applicant_did = parts[3]
                await self.handle_captain_reject(interaction, team_id, applicant_did)

    async def handle_join_team_button(self, interaction: discord.Interaction, team_id: str) -> None:
        """Initiates joining a Colosseum crew."""
        player = self._get_linked_player(interaction.user.id)
        if not player:
            await interaction.response.send_message(
                f"⚠️ **Account Not Linked!**\n"
                f"Please head over to <#{LINKING_CHANNEL_ID}> and use `/link` to connect your in-game character first.",
                ephemeral=True,
            )
            return

        with get_db_connection(self.db_path) as conn:
            team = get_colosseum_team(conn, team_id)
            if not team:
                await interaction.response.send_message("⚠️ This crew no longer exists.", ephemeral=True)
                return

            members = get_colosseum_team_members(conn, team_id)
            if any(str(m["discord_id"]) == str(interaction.user.id) for m in members):
                await interaction.response.send_message("ℹ️ You are already a member of this crew!", ephemeral=True)
                return

            max_m = team.get("max_members", MAX_TEAM_MEMBERS)
            if len(members) >= max_m:
                await interaction.response.send_message(f"⚠️ Crew **{team['team_name']}** is already full ({max_m}/{max_m})!", ephemeral=True)
                return

            existing_leader_team = get_colosseum_team_by_member(conn, str(interaction.user.id))
            if existing_leader_team and str(existing_leader_team.get("leader_discord_id")) == str(interaction.user.id):
                await interaction.response.send_message(
                    f"⚠️ You are currently the Captain of **{existing_leader_team['team_name']}**!\n"
                    f"You must disband your crew or step down as Captain before applying to join another crew.",
                    ephemeral=True,
                )
                return

        base_class = resolve_base_class(player.get("player_class"))
        view = AdvancedClassSelectView(self, player, base_class, action="join", target_team_id=team_id)
        await interaction.response.send_message(
            f"🤝 **Enlisting into Crew: {team['team_name']}**\n"
            f"Select your combat specialization for this crew:",
            view=view,
            ephemeral=True,
        )

    async def request_join_team(
        self,
        interaction: discord.Interaction,
        team_id: str,
        adv_class: str,
        player: Dict[str, Any],
    ) -> None:
        """Dispatches an application request to the Captain in their private war room thread."""
        applicant_did = str(interaction.user.id)
        player = self._get_linked_player(interaction.user.id) or player
        ign = player.get("player_name", interaction.user.display_name)
        lvl = player.get("level", 0)

        # 1. Delete original ephemeral advanced class selection message
        try:
            await interaction.response.defer(ephemeral=True)
            await interaction.delete_original_response()
        except Exception:
            pass

        with get_db_connection(self.db_path) as conn:
            team = get_colosseum_team(conn, team_id)
            if not team:
                await interaction.followup.send("⚠️ This crew no longer exists.", ephemeral=True)
                return

            members = get_colosseum_team_members(conn, team_id)
            max_m = team.get("max_members", MAX_TEAM_MEMBERS)
            if len(members) >= max_m:
                await interaction.followup.send(f"⚠️ Crew **{team['team_name']}** is already full ({max_m}/{max_m})!", ephemeral=True)
                return

            if any(str(m["discord_id"]) == applicant_did for m in members):
                await interaction.followup.send("ℹ️ You are already enrolled in this crew!", ephemeral=True)
                return

            existing_leader_team = get_colosseum_team_by_member(conn, applicant_did)
            if existing_leader_team and str(existing_leader_team.get("leader_discord_id")) == applicant_did:
                await interaction.followup.send(
                    f"⚠️ You are currently the Captain of **{existing_leader_team['team_name']}**!\n"
                    f"You must disband your crew or step down as Captain before applying to join another crew.",
                    ephemeral=True,
                )
                return

        # 2. Locate private War Room thread
        th_id = team.get("thread_id")
        thread_obj: Optional[discord.Thread] = None
        if th_id and str(th_id).isdigit():
            thread_obj = self.bot.get_channel(int(th_id))
            if not thread_obj:
                try:
                    thread_obj = await self.bot.fetch_channel(int(th_id))
                except Exception:
                    pass

        if not thread_obj or not isinstance(thread_obj, discord.Thread):
            self.logger.warning("War room thread for crew %s missing or unreachable.", team_id)
            await interaction.followup.send(
                f"⚠️ Crew **{team['team_name']}**'s War Room is currently unreachable.",
                ephemeral=True,
            )
            return

        # 3. Post approval card into Captain's war room thread
        view = CaptainApprovalView(team_id, applicant_did, adv_class)
        req_embed = discord.Embed(
            title="⚔️ Voyager Enlistment Request!",
            description=(
                f"**{ign}** has requested to join **{team['team_name']}**!\n\n"
                f"• **Voyager**: **{ign}**\n"
                f"• **Level**: Lvl {lvl}\n"
                f"• **Specialization**: **{adv_class}**\n\n"
                f"Captain <@{team['leader_discord_id']}>, do you approve this voyager joining your crew?"
            ),
            color=discord.Color.gold(),
        )
        req_embed.set_footer(text="The Casual AHAB • Colosseum Recruitment")

        try:
            # Ping ONLY the Captain; applicant is NOT mentioned in content so Discord will NOT grant thread access!
            await thread_obj.send(
                content=f"<@{team['leader_discord_id']}>",
                embed=req_embed,
                view=view,
            )
        except Exception as e:
            self.logger.error("Failed to post join request to thread: %s", e)
            await interaction.followup.send("⚠️ Could not deliver your request to the Captain's War Room. Please try again.", ephemeral=True)
            return

        # 4. Confirmation to applicant
        await interaction.followup.send(
            content=(
                f"📨 **Application Dispatched!**\n"
                f"Your request to join **{team['team_name']}** as a **{adv_class}** (Lvl {lvl}) has been sent to Captain <@{team['leader_discord_id']}> in their private war room for approval.\n"
                f"You will be added to the crew as soon as the Captain accepts!"
            ),
            ephemeral=True,
        )

    async def handle_captain_approve(
        self,
        interaction: discord.Interaction,
        team_id: str,
        applicant_did: str,
        adv_class: str,
    ) -> None:
        """Processes Captain's approval of an applicant."""
        with get_db_connection(self.db_path) as conn:
            team = get_colosseum_team(conn, team_id)
            if not team:
                await interaction.response.send_message("⚠️ This crew no longer exists.", ephemeral=True)
                return

            # Verification: only the captain or administrator can approve
            is_captain = str(team.get("leader_discord_id")) == str(interaction.user.id)
            is_admin = getattr(interaction.user.guild_permissions, "administrator", False) if hasattr(interaction.user, "guild_permissions") else False
            if not (is_captain or is_admin):
                await interaction.response.send_message(
                    f"⚠️ Only Captain <@{team['leader_discord_id']}> can decide on applicants for this crew!",
                    ephemeral=True,
                )
                return

            members = get_colosseum_team_members(conn, team_id)
            max_m = team.get("max_members", MAX_TEAM_MEMBERS)
            if len(members) >= max_m:
                await interaction.response.send_message(
                    f"⚠️ Crew **{team['team_name']}** is already full ({max_m}/{max_m})!",
                    ephemeral=True,
                )
                return

            if any(str(m["discord_id"]) == applicant_did for m in members):
                await interaction.response.send_message(
                    f"ℹ️ <@{applicant_did}> is already a member of this crew!",
                    ephemeral=True,
                )
                return

            # Retrieve applicant's profile
            applicant_profile = get_linked_player_profile(conn, applicant_did)
            ign = applicant_profile.get("player_name", "Unknown") if applicant_profile else "Unknown"
            lvl = applicant_profile.get("level", 0) if applicant_profile else 0

            # Execute team joining logic:
            other_team = get_colosseum_team_by_member(conn, applicant_did)
            old_thread_to_delete: Optional[str] = None
            old_card_to_delete: Optional[str] = None

            if other_team and other_team["team_id"] != team_id:
                if str(other_team.get("leader_discord_id")) == applicant_did:
                    old_thread_to_delete = other_team.get("thread_id")
                    old_card_to_delete = other_team.get("message_id")
                    disband_colosseum_team(conn, other_team["team_id"])
                else:
                    remove_colosseum_team_member(conn, other_team["team_id"], applicant_did)

            # Remove from LFG pool
            remove_from_colosseum_lfg(conn, applicant_did)

            # Add to this team
            add_colosseum_team_member(conn, team_id, applicant_did, ign, lvl, adv_class, is_leader=0)

        # 1. Update the approval message in thread and disable buttons IMMEDIATELY
        # Responding immediately avoids Discord component interaction timeouts (< 3s rule)!
        approved_embed = discord.Embed(
            title="✅ Application Approved!",
            description=(
                f"Captain <@{team['leader_discord_id']}> approved **{ign}** (Lvl {lvl} **{adv_class}**).\n"
                f"🎉 Welcome aboard the **{team['team_name']}**!"
            ),
            color=discord.Color.green(),
        )
        approved_embed.set_footer(text="The Casual AHAB • Colosseum Fleet Operations")

        try:
            await interaction.response.edit_message(
                content=None,
                embed=approved_embed,
                view=None,
            )
        except Exception as edit_err:
            self.logger.warning("Note editing approval message: %s", edit_err)

        # 2. Clean up old team card/thread if applicant was previous leader
        if old_thread_to_delete:
            try:
                old_th = self.bot.get_channel(int(old_thread_to_delete))
                if old_th and isinstance(old_th, discord.Thread):
                    await old_th.delete()
            except Exception:
                pass
        if old_card_to_delete:
            try:
                ch = await self._get_channel()
                if ch and isinstance(ch, (discord.TextChannel, discord.Thread)):
                    old_msg = await ch.fetch_message(int(old_card_to_delete))
                    await old_msg.delete()
            except Exception:
                pass

        # 3. Add applicant to current team's private thread and welcome them
        th_id = team.get("thread_id")
        if th_id and str(th_id).isdigit():
            try:
                th_obj = self.bot.get_channel(int(th_id))
                if not th_obj:
                    th_obj = await self.bot.fetch_channel(int(th_id))
                if th_obj and isinstance(th_obj, discord.Thread):
                    try:
                        applicant_user = await self.bot.fetch_user(int(applicant_did))
                        if applicant_user:
                            await th_obj.add_user(applicant_user)
                            await th_obj.send(f"🎉 Welcome aboard the War Room, <@{applicant_did}> (**{ign}** • Lvl {lvl} **{adv_class}**)!")
                    except Exception:
                        pass
            except Exception as e:
                self.logger.debug("Note adding user to thread: %s", e)

        # 4. Refresh cards & hub
        await self.refresh_team_card(team_id)
        await self.refresh_hub_message()

    async def handle_captain_reject(
        self,
        interaction: discord.Interaction,
        team_id: str,
        applicant_did: str,
    ) -> None:
        """Processes Captain declining an applicant."""
        with get_db_connection(self.db_path) as conn:
            team = get_colosseum_team(conn, team_id)
            if not team:
                await interaction.response.send_message("⚠️ This crew no longer exists.", ephemeral=True)
                return

            is_captain = str(team.get("leader_discord_id")) == str(interaction.user.id)
            is_admin = getattr(interaction.user.guild_permissions, "administrator", False) if hasattr(interaction.user, "guild_permissions") else False
            if not (is_captain or is_admin):
                await interaction.response.send_message(
                    f"⚠️ Only Captain <@{team['leader_discord_id']}> can decide on applicants for this crew!",
                    ephemeral=True,
                )
                return

            applicant_profile = get_linked_player_profile(conn, applicant_did)
            ign = applicant_profile.get("player_name", "Unknown") if applicant_profile else "Unknown"

        # Disable buttons and note rejection immediately
        declined_embed = discord.Embed(
            title="❌ Application Declined",
            description=(
                f"Captain <@{team['leader_discord_id']}> declined the enlistment request from **{ign}**."
            ),
            color=discord.Color.red(),
        )
        declined_embed.set_footer(text="The Casual AHAB • Colosseum Fleet Operations")

        try:
            await interaction.response.edit_message(
                content=None,
                embed=declined_embed,
                view=None,
            )
        except Exception as edit_err:
            self.logger.warning("Note editing decline message: %s", edit_err)

    async def complete_join_team(
        self,
        interaction: discord.Interaction,
        team_id: str,
        adv_class: str,
        player: Dict[str, Any],
    ) -> None:
        """Directly joins a team (backward compatibility helper for tests)."""
        did = str(interaction.user.id)
        player = self._get_linked_player(interaction.user.id) or player
        ign = player.get("player_name", interaction.user.display_name)
        lvl = player.get("level", 0)

        with get_db_connection(self.db_path) as conn:
            team = get_colosseum_team(conn, team_id)
            if not team:
                await interaction.response.edit_message(content="⚠️ This crew no longer exists.", view=None)
                return

            members = get_colosseum_team_members(conn, team_id)
            max_m = team.get("max_members", MAX_TEAM_MEMBERS)
            if len(members) >= max_m:
                await interaction.response.edit_message(content=f"⚠️ Crew **{team['team_name']}** is already full!", view=None)
                return

            other_team = get_colosseum_team_by_member(conn, did)
            old_thread_to_delete: Optional[str] = None
            old_card_to_delete: Optional[str] = None

            if other_team and other_team["team_id"] != team_id:
                if str(other_team.get("leader_discord_id")) == did:
                    old_thread_to_delete = other_team.get("thread_id")
                    old_card_to_delete = other_team.get("message_id")
                    disband_colosseum_team(conn, other_team["team_id"])
                else:
                    remove_colosseum_team_member(conn, other_team["team_id"], did)

            remove_from_colosseum_lfg(conn, did)
            add_colosseum_team_member(conn, team_id, did, ign, lvl, adv_class, is_leader=0)

        if old_thread_to_delete:
            try:
                old_th = self.bot.get_channel(int(old_thread_to_delete))
                if old_th and isinstance(old_th, discord.Thread):
                    await old_th.delete()
            except Exception:
                pass
        if old_card_to_delete:
            try:
                ch = await self._get_channel()
                if ch and isinstance(ch, (discord.TextChannel, discord.Thread)):
                    old_msg = await ch.fetch_message(int(old_card_to_delete))
                    await old_msg.delete()
            except Exception:
                pass

        th_id = team.get("thread_id")
        th_mention = ""
        if th_id and str(th_id).isdigit():
            try:
                th_obj = self.bot.get_channel(int(th_id))
                if not th_obj:
                    th_obj = await self.bot.fetch_channel(int(th_id))
                if th_obj and isinstance(th_obj, discord.Thread):
                    await th_obj.add_user(interaction.user)  # type: ignore
                    await th_obj.send(f"🎉 Welcome aboard, <@{did}> (**{ign}** • Lvl {lvl} {adv_class})!")
                    th_mention = f"Head over to your war room: <#{th_obj.id}>"
            except Exception as e:
                self.logger.debug("Note adding user to crew thread: %s", e)

        await self.refresh_team_card(team_id)
        await self.refresh_hub_message()

        await interaction.response.edit_message(
            content=(
                f"🎉 **Welcome to Crew: {team['team_name']}!**\n"
                f"You have joined as a **{adv_class}** (Lvl {lvl}). {th_mention}"
            ),
            view=None,
        )

    async def handle_leave_team_button(self, interaction: discord.Interaction, team_id: str) -> None:
        """Handles a member leaving a crew."""
        did = str(interaction.user.id)

        with get_db_connection(self.db_path) as conn:
            team = get_colosseum_team(conn, team_id)
            if not team:
                await interaction.response.send_message("⚠️ This crew no longer exists.", ephemeral=True)
                return

            members = get_colosseum_team_members(conn, team_id)
            is_member = any(str(m["discord_id"]) == did for m in members)
            if not is_member:
                await interaction.response.send_message("⚠️ You are not enrolled in this crew.", ephemeral=True)
                return

            if str(team.get("leader_discord_id")) == did:
                await interaction.response.send_message(
                    "⚠️ You are the Captain/Leader of this crew!\n"
                    "If you wish to dissolve the crew, click the **Disband Crew** button instead.",
                    ephemeral=True,
                )
                return

            remove_colosseum_team_member(conn, team_id, did)

        # Remove user from thread
        th_id = team.get("thread_id")
        if th_id and th_id.isdigit():
            try:
                th_obj = self.bot.get_channel(int(th_id))
                if th_obj and isinstance(th_obj, discord.Thread):
                    await th_obj.remove_user(interaction.user)  # type: ignore
                    await th_obj.send(f"👋 <@{did}> has departed from the crew.")
            except Exception:
                pass

        await self.refresh_team_card(team_id)
        await self.refresh_hub_message()

        await interaction.response.send_message(f"🚪 You have departed from crew **{team['team_name']}**.", ephemeral=True)

    async def handle_disband_team_button(self, interaction: discord.Interaction, team_id: str) -> None:
        """Handles the team leader disbanding the crew."""
        did = str(interaction.user.id)

        with get_db_connection(self.db_path) as conn:
            team = get_colosseum_team(conn, team_id)
            if not team:
                await interaction.response.send_message("⚠️ This crew no longer exists.", ephemeral=True)
                return

            if str(team.get("leader_discord_id")) != did:
                await interaction.response.send_message(
                    f"⚠️ Only the Captain (<@{team['leader_discord_id']}>) can disband this crew!",
                    ephemeral=True,
                )
                return

            th_id = team.get("thread_id")
            msg_id = team.get("message_id")
            team_name = team["team_name"]
            disband_colosseum_team(conn, team_id)

        # Delete private thread
        if th_id and th_id.isdigit():
            try:
                th_obj = self.bot.get_channel(int(th_id))
                if th_obj and isinstance(th_obj, discord.Thread):
                    await th_obj.delete()
            except Exception as e:
                self.logger.debug("Note deleting thread on disband: %s", e)

        # Delete message card
        if msg_id and msg_id.isdigit():
            try:
                ch = await self._get_channel()
                if ch and isinstance(ch, (discord.TextChannel, discord.Thread)):
                    card_msg = await ch.fetch_message(int(msg_id))
                    await card_msg.delete()
            except Exception as e:
                self.logger.debug("Note deleting card on disband: %s", e)

        await self.refresh_hub_message()

        await interaction.response.send_message(f"💥 Crew **{team_name}** has been disbanded and its war room dissolved.", ephemeral=True)

    # -------------------------------------------------------------------------
    # Slash Commands
    # -------------------------------------------------------------------------
    colosseum_group = app_commands.Group(name="colosseum", description="Manage Dragon Realm Colosseum matchmaking")

    @colosseum_group.command(name="reset", description="Wipes all Colosseum LFG entries and teams (Officers only)")
    async def cmd_reset(self, interaction: discord.Interaction) -> None:
        """Officers can reset all Colosseum entries at the end of the season/cycle."""
        officer_role_id = getattr(self.config.discord, "officer_role_id", "")
        is_officer = False
        if isinstance(interaction.user, discord.Member):
            is_officer = any(str(r.id) == str(officer_role_id) for r in interaction.user.roles) or interaction.user.guild_permissions.administrator

        if not is_officer:
            await interaction.response.send_message("⚠️ Only Officers and Admins can reset the Colosseum arena.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        with get_db_connection(self.db_path) as conn:
            teams = get_colosseum_teams(conn)
            reset_all_colosseum_data(conn)
            sync_colosseum_levels_from_roster(conn)

        # Clean up all existing cards and threads
        ch = await self._get_channel()
        for t in teams:
            if t.get("thread_id") and str(t["thread_id"]).isdigit():
                try:
                    th = self.bot.get_channel(int(t["thread_id"]))
                    if th and isinstance(th, discord.Thread):
                        await th.delete()
                except Exception:
                    pass
            if t.get("message_id") and str(t["message_id"]).isdigit() and ch:
                try:
                    card = await ch.fetch_message(int(t["message_id"]))  # type: ignore
                    await card.delete()
                except Exception:
                    pass

        await self.refresh_hub_message()
        await interaction.followup.send("🧹 All Colosseum Free Agents and Crews have been reset for the new cycle!", ephemeral=True)

    @app_commands.command(
        name="sync_roster",
        description="⚓ Crawls live guild roster from DemonicScans to update levels and classes.",
    )
    async def cmd_sync_roster(self, interaction: discord.Interaction) -> None:
        """Forces an on-demand guild roster sync and updates Colosseum profiles immediately."""
        await interaction.response.defer(ephemeral=True)
        try:
            loop = asyncio.get_running_loop()
            from crawler.pipeline import crawl_guild_roster
            from auth.session import GuildSession

            with GuildSession(config=self.config, logger=self.logger) as s:
                members = await loop.run_in_executor(
                    None,
                    lambda: crawl_guild_roster(s, self.db_path, self.logger, use_offline_fallback=False),
                )

            with get_db_connection(self.db_path) as conn:
                sync_count = sync_colosseum_levels_from_roster(conn)
                caller_profile = get_linked_player_profile(conn, str(interaction.user.id))

            await self.ensure_colosseum_hub_message()

            ign = caller_profile.get("player_name", "Unknown") if caller_profile else interaction.user.display_name
            lvl = caller_profile.get("level", 0) if caller_profile else 0
            cls_name = caller_profile.get("player_class", "Unknown") if caller_profile else "Unknown"

            await interaction.followup.send(
                f"✅ **Guild Roster Successfully Crawled & Synchronized!**\n"
                f"• **Live Members Updated:** `{len(members)}`\n"
                f"• **Colosseum Records Synchronized:** `{sync_count}`\n"
                f"• **Your Profile:** **{ign}** — Lvl `{lvl:,}` `{cls_name}`",
                ephemeral=True,
            )
        except Exception as e:
            self.logger.error("Error during manual /sync_roster: %s", e)
            await interaction.followup.send(
                f"❌ **Roster Sync Failed:** {e}\n"
                f"Ishmael attempted live crawl using session cookies and registered boss accounts.",
                ephemeral=True,
            )

    @colosseum_group.command(name="sync", description="Crawls live guild roster from DemonicScans to update levels and classes")
    async def cmd_colosseum_sync(self, interaction: discord.Interaction) -> None:
        """Alias for /sync_roster under /colosseum group."""
        await self.cmd_sync_roster(interaction)

    @colosseum_group.command(name="leave", description="Depart from your current Colosseum crew")
    async def cmd_leave(self, interaction: discord.Interaction) -> None:
        """Depart from the current Colosseum crew."""
        with get_db_connection(self.db_path) as conn:
            team = get_colosseum_team_by_member(conn, str(interaction.user.id))
        if not team:
            await interaction.response.send_message("⚠️ You are not enrolled in any Colosseum crew.", ephemeral=True)
            return
        await self.handle_leave_team_button(interaction, team["team_id"])

    @colosseum_group.command(name="disband", description="Disband your Colosseum crew (Captain only)")
    async def cmd_disband(self, interaction: discord.Interaction) -> None:
        """Disband your Colosseum crew."""
        with get_db_connection(self.db_path) as conn:
            team = get_colosseum_team_by_member(conn, str(interaction.user.id))
        if not team:
            await interaction.response.send_message("⚠️ You are not enrolled in any Colosseum crew.", ephemeral=True)
            return
        if str(team.get("leader_discord_id")) != str(interaction.user.id):
            await interaction.response.send_message(
                f"⚠️ Only the Captain (<@{team['leader_discord_id']}>) can disband this crew! "
                f"Use `/colosseum leave` if you wish to depart as a voyager.",
                ephemeral=True,
            )
            return
        await self.handle_disband_team_button(interaction, team["team_id"])
