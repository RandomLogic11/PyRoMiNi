"""Discord Bot Cog for Boss Farming operations and interactive player dashboard.

Provides 100% button-driven and dropdown-driven controls for Voyagers to:
- Securely register credentials or cookies with client-side encryption.
- Snapshot equipped gear and power crystals into named presets.
- Select bosses and configure custom loot/XP caps (differentiating Old Poseidon from Olympus Gods).
- Automatically revert loadouts to default baseline after hunting.
- View live queue status and execution summaries in private threads.
"""

import asyncio
from datetime import datetime, timezone
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple, Union
from bs4 import BeautifulSoup
import discord
from discord import app_commands
from discord.ext import commands

from core.config import Config
from database.connection import get_db_connection
from discord_bot.bot import ISHMAEL_USER_ROLE_ID, ensure_ishmael_user_role, is_admin_or_officer
from farming.client import VeyraClient
from farming.event_grinder import (
    EVENT_GRINDER_TARGET_DID,
    EVENT_MOB_TARGET_KILLS,
    EVENT_OLYMPUS_WAVES,
    OlympusEventGrinder,
    load_event_grinder_state,
    save_event_grinder_state,
)
from farming.models import BOSS_CATALOG, BOSS_FIRST_NAMES, BossCategory, BossDefinition, EquipmentPreset, PlayerBossConfig
from farming.locks import (
    clear_player_combat_state,
    get_player_combat_state,
    get_player_lock,
    set_player_combat_state,
)
from farming.repository import (
    delete_preset,
    get_account_by_thread,
    get_all_enrolled_players,
    get_boss_config,
    get_default_preset,
    get_live_boss_spawns,
    get_player_account,
    get_player_auto_loot_enabled,
    get_presets,
    get_recent_boss_runs,
    get_system_metadata,
    reconcile_boss_configs_after_snapshot,
    record_live_boss_spawn,
    remove_live_boss_spawn,
    save_boss_config,
    save_player_account,
    save_preset,
    save_quick_sets_for_player,
    set_default_preset,
    set_player_auto_loot_enabled,
    set_system_metadata,
    update_account_cabin_message_ids,
)
from farming.scheduler import (
    BossFarmScheduler,
    check_live_boss,
    delete_message_after,
    get_upcoming_wave_milestones,
    is_general_baron_phase2,
)

FARM_CHANNEL_ID = 1565883484566855690
RADAR_CHANNEL_ID = 1511785496328671263


def _find_discord_id_by_name(
    cursor: Any, table: str, name_col: str, clean_name: str, require_nonempty_id: bool = False
) -> Optional[str]:
    """Looks up a player's discord_id by exact case-insensitive name, with optional partial fallback."""
    id_filter = "discord_id IS NOT NULL AND TRIM(discord_id) != ''" if require_nonempty_id else "discord_id IS NOT NULL"
    if len(clean_name) >= 3:
        cursor.execute(
            f"""SELECT discord_id FROM {table}
            WHERE {id_filter} AND (LOWER({name_col}) = LOWER(?) OR LOWER({name_col}) LIKE LOWER(?))
            ORDER BY CASE WHEN LOWER({name_col}) = LOWER(?) THEN 0 ELSE 1 END
            LIMIT 1""",
            (clean_name, f"%{clean_name}%", clean_name),
        )
    else:
        cursor.execute(
            f"SELECT discord_id FROM {table} WHERE {id_filter} AND LOWER({name_col}) = LOWER(?) LIMIT 1",
            (clean_name,),
        )
    row = cursor.fetchone()
    return str(row[0]) if row and row[0] else None


def get_target_account_id(conn: Any, interaction: discord.Interaction) -> str:
    """Resolves the target player account ID from the interaction thread (for alt accounts and members),
    strictly preventing officer clicks inside a member's thread from falling back to the officer's ID.
    """
    th_id = str(interaction.channel_id) if interaction.channel_id else None
    if th_id:
        thread_acc = get_account_by_thread(conn, th_id)
        if thread_acc and thread_acc.get("discord_id"):
            return str(thread_acc["discord_id"])

        channel = interaction.channel
        if isinstance(channel, discord.Thread):
            raw_name = channel.name or ""
            clean_name = raw_name.replace("⚔️", "").strip()
            cursor = conn.cursor()

            # 1. Match by IGN in boss_farm_accounts
            did = _find_discord_id_by_name(cursor, "boss_farm_accounts", "ign", clean_name)
            if did:
                cursor.execute("UPDATE boss_farm_accounts SET private_thread_id = ? WHERE discord_id = ?", (th_id, did))
                conn.commit()
                return did

            # 2. Match by temporary farm-<username> name
            if clean_name.lower().startswith("farm-"):
                discord_uname = clean_name[5:].strip().lower()
                if interaction.guild:
                    for m in interaction.guild.members:
                        if m.name.lower() == discord_uname or (getattr(m, "global_name", None) and m.global_name.lower() == discord_uname):
                            did = str(m.id)
                            cursor.execute("UPDATE boss_farm_accounts SET private_thread_id = ? WHERE discord_id = ?", (th_id, did))
                            conn.commit()
                            return did

            # 3. Match by player_name in players table
            did = _find_discord_id_by_name(cursor, "players", "player_name", clean_name, require_nonempty_id=True)
            if did:
                cursor.execute("UPDATE boss_farm_accounts SET private_thread_id = ? WHERE discord_id = ?", (th_id, did))
                conn.commit()
                return did

    return str(interaction.user.id)


async def add_all_officers_to_thread(thread: discord.Thread, guild: Optional[discord.Guild], logger: logging.Logger) -> None:
    """Ensures all guild officers and admins have access to an alt/managed cabin thread."""
    if not guild or not thread:
        return
    for member in guild.members:
        if is_admin_or_officer(member):
            try:
                await thread.add_user(member)
            except Exception as e:
                logger.debug("Could not add officer %s (%s) to thread %s: %s", member.name, member.id, thread.name, e)


class CredentialsModal(discord.ui.Modal, title="🔐 Register Veyra Session Cookies"):
    """Discord Modal for entering DemonicScans session cookies securely."""

    demon_input = discord.ui.TextInput(
        label="demon Cookie (Player ID / PID)",
        placeholder="e.g. 12345 (Numbers only)",
        style=discord.TextStyle.short,
        required=True,
        min_length=1,
        max_length=20,
    )

    demontemp_input = discord.ui.TextInput(
        label="demontemp Cookie (Session Auth Token)",
        placeholder="e.g. a1b2c3d4e5f67890a1b2c3d4e5f67890",
        style=discord.TextStyle.paragraph,
        required=True,
        min_length=10,
        max_length=256,
    )

    def __init__(self, db_path: str, logger: logging.Logger, parent_interaction: Optional[discord.Interaction] = None):
        super().__init__()
        self.db_path = db_path
        self.logger = logger
        self.parent_interaction = parent_interaction

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        th_id = str(interaction.channel_id)
        with get_db_connection(self.db_path) as conn:
            did = get_target_account_id(conn, interaction)
            thread_acc = get_account_by_thread(conn, th_id)

        # Safeguard: prevent an officer from overwriting another player's personal cabin
        owner_did = (thread_acc.get("discord_id") if thread_acc else None) or did
        is_managed = bool(thread_acc and thread_acc.get("owner_discord_id")) or not str(owner_did).isdigit()
        if owner_did and not is_managed and str(owner_did) != str(interaction.user.id):
            await interaction.followup.send(
                f"⛔ **Registration Blocked**: You are inside <@{owner_did}>'s private cabin. Your credentials were not saved here to protect this cabin.",
                ephemeral=True,
            )
            return

        demon_val = self.demon_input.value.strip()
        demontemp_val = self.demontemp_input.value.strip()

        # Robust handling if user pasted entire cookie string into either field
        if "demontemp=" in demon_val:
            for pair in demon_val.split(";"):
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    k, v = k.strip().lower(), v.strip()
                    if k == "demon":
                        demon_val = v
                    elif k == "demontemp" and not demontemp_val:
                        demontemp_val = v

        if "demon=" in demontemp_val:
            for pair in demontemp_val.split(";"):
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    k, v = k.strip().lower(), v.strip()
                    if k == "demon" and not demon_val:
                        demon_val = v
                    elif k == "demontemp":
                        demontemp_val = v

        # Strip prefixes like 'demon=' or 'demontemp=' if user included them
        if "=" in demon_val:
            demon_val = demon_val.split("=", 1)[-1].strip().strip(";").strip()
        if "=" in demontemp_val:
            demontemp_val = demontemp_val.split("=", 1)[-1].strip().strip(";").strip()

        if not demon_val or not demontemp_val:
            await interaction.followup.send(
                "❌ Both **`demon`** (Player ID) and **`demontemp`** (Session Token) cookies are required.",
                ephemeral=True,
            )
            return

        cookies = {
            "demon": demon_val,
            "demontemp": demontemp_val,
        }

        # Test verification FIRST before committing to database
        client = VeyraClient(logger=self.logger)
        client.set_cookies(cookies)
        valid = await client.verify_session()

        if not valid:
            fail_embed = discord.Embed(
                title="❌ Veyra Session Authentication Failed",
                description=(
                    f"Voyager, DemonicScans **rejected** the submitted session cookies.\n\n"
                    f"**Troubleshooting Checklist:**\n"
                    f"• **`demon`**: Must be your numeric In-Game Player ID (e.g. `12345`).\n"
                    f"• **`demontemp`**: Must be your active 32-character session hash (e.g. `a1b2c3d4e5f67890a1b2c3d4e5f67890`).\n"
                    f"• **Did you log out?** If you clicked 'Log Out' on DemonicScans in your browser after copying, your session was destroyed. Log in again on the site and copy the fresh cookies.\n"
                    f"• Need help finding them? Run **/cookie_guide** or check <#1566144796618391743> for step-by-step instructions for PC and Mobile.\n\n"
                    f"*Your invalid cookies were NOT saved.*"
                ),
                color=discord.Color.red(),
            )
            fail_embed.set_footer(text="The Casual AHAB • Harbor Master of Veyra")
            await interaction.followup.send(embed=fail_embed, ephemeral=True)
            return

        ign = await client.fetch_player_ign()

        with get_db_connection(self.db_path) as conn:
            save_player_account(
                conn,
                discord_id=did,
                auth_type="cookies",
                cookies=cookies,
                username=None,
                password=None,
                private_thread_id=th_id,
            )
            if ign:
                cursor = conn.cursor()
                cursor.execute("UPDATE boss_farm_accounts SET ign = ? WHERE discord_id = ?", (ign, did))
                conn.commit()

        if isinstance(interaction.channel, discord.Thread) and ign:
            try:
                await interaction.channel.edit(name=f"⚔️ {ign}")
            except Exception as te:
                self.logger.warning("Could not rename thread to %s: %s", ign, te)

        # Ensure Ishmael User role is assigned upon boss farming registration
        try:
            await ensure_ishmael_user_role(
                interaction.client,
                interaction.user.id,
                guild=interaction.guild,
                reason="Boss Farming Registration",
                logger=self.logger,
            )
            if did and str(did).isdigit() and str(did) != str(interaction.user.id):
                await ensure_ishmael_user_role(
                    interaction.client,
                    did,
                    guild=interaction.guild,
                    reason="Boss Farming Registration (Account Target)",
                    logger=self.logger,
                )
        except Exception as role_err:
            self.logger.debug("Boss farming registration role grant note: %s", role_err)

        embed = discord.Embed(
            title="🔐 Voyager Session Cookies Stored & Authenticated",
            description=(
                f"✅ **Session cookies verified & saved!** (IGN: **`{ign or 'Voyager'}`**)\n\n"
                f"• **Auth Method**: `SESSION COOKIES` (`demon` & `demontemp`)\n"
                f"• **Security**: AES-CTR encrypted in Ishmael's vault with unique salt per encryption.\n"
                f"• **Status**: 🟢 Active & Ready for automated boss fleet hunting.\n\n"
                f"⚠️ **Important Rule**: **DO NOT CLICK 'LOG OUT'** on DemonicScans in your browser, or the bot will stop working. Closing the tab or app is 100% safe."
            ),
            color=discord.Color.green(),
        )
        embed.set_footer(text="The Casual AHAB • Harbor Master of Veyra")
        await interaction.followup.send(embed=embed, ephemeral=True)

        if self.parent_interaction:
            try:
                await self.parent_interaction.delete_original_response()
            except Exception as del_err:
                self.logger.debug("Could not delete registration prompt message: %s", del_err)

        if isinstance(interaction.channel, discord.Thread):
            asyncio.create_task(refresh_thread_cabin_views(interaction.channel, self.db_path, self.logger, did, ign=ign))
            # Trigger immediate hunt for active live targets if player registered while a boss is alive
            cog = interaction.client.get_cog("BossFarmingCog")
            if cog and hasattr(cog, "scheduler"):
                asyncio.create_task(cog.scheduler.run_pending_targets_for_player(did, th_id))


class CredentialsPasswordModal(discord.ui.Modal, title="🔑 Register DemonicScans Credentials"):
    """Discord Modal for entering DemonicScans email and password securely."""

    email_input = discord.ui.TextInput(
        label="DemonicScans Email / Username",
        placeholder="e.g. your_email@gmail.com",
        style=discord.TextStyle.short,
        required=True,
        min_length=3,
        max_length=100,
    )

    password_input = discord.ui.TextInput(
        label="DemonicScans Password",
        placeholder="Your DemonicScans account password",
        style=discord.TextStyle.short,
        required=True,
        min_length=1,
        max_length=128,
    )

    def __init__(self, db_path: str, logger: logging.Logger, parent_interaction: Optional[discord.Interaction] = None):
        super().__init__()
        self.db_path = db_path
        self.logger = logger
        self.parent_interaction = parent_interaction

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        th_id = str(interaction.channel_id)
        with get_db_connection(self.db_path) as conn:
            did = get_target_account_id(conn, interaction)
            thread_acc = get_account_by_thread(conn, th_id)

        # Safeguard: prevent an officer from overwriting another player's personal cabin
        owner_did = (thread_acc.get("discord_id") if thread_acc else None) or did
        is_managed = bool(thread_acc and thread_acc.get("owner_discord_id")) or not str(owner_did).isdigit()
        if owner_did and not is_managed and str(owner_did) != str(interaction.user.id):
            await interaction.followup.send(
                f"⛔ **Registration Blocked**: You are inside <@{owner_did}>'s private cabin. Your credentials were not saved here to protect this cabin.",
                ephemeral=True,
            )
            return

        email_val = self.email_input.value.strip()
        pass_val = self.password_input.value.strip()

        client = VeyraClient(logger=self.logger)
        valid = await client.authenticate_with_credentials(email_val, pass_val)

        if not valid:
            fail_embed = discord.Embed(
                title="❌ DemonicScans Authentication Failed",
                description=(
                    f"Voyager, DemonicScans **rejected** the submitted email and password.\n\n"
                    f"**Troubleshooting Checklist:**\n"
                    f"• Verify your DemonicScans email and password are typed correctly.\n"
                    f"• Ensure your account email has been verified if prompted by the game.\n"
                    f"• You can also try registering via **Session Cookies** instead.\n\n"
                    f"*Your invalid credentials were NOT saved.*"
                ),
                color=discord.Color.red(),
            )
            fail_embed.set_footer(text="The Casual AHAB • Harbor Master of Veyra")
            await interaction.followup.send(embed=fail_embed, ephemeral=True)
            return

        ign = await client.fetch_player_ign()
        cookies = {
            "demon": client.session.cookies.get("demon", ""),
            "demontemp": client.session.cookies.get("demontemp", ""),
        }

        with get_db_connection(self.db_path) as conn:
            save_player_account(
                conn,
                discord_id=did,
                auth_type="credentials",
                cookies=cookies,
                username=email_val,
                password=pass_val,
                private_thread_id=th_id,
            )
            if ign:
                cursor = conn.cursor()
                cursor.execute("UPDATE boss_farm_accounts SET ign = ? WHERE discord_id = ?", (ign, did))
                conn.commit()

        if isinstance(interaction.channel, discord.Thread) and ign:
            try:
                await interaction.channel.edit(name=f"⚔️ {ign}")
            except Exception as te:
                self.logger.warning("Could not rename thread to %s: %s", ign, te)

        try:
            await ensure_ishmael_user_role(
                interaction.client,
                interaction.user.id,
                guild=interaction.guild,
                reason="Boss Farming Registration (Credentials)",
                logger=self.logger,
            )
            if did and str(did).isdigit() and str(did) != str(interaction.user.id):
                await ensure_ishmael_user_role(
                    interaction.client,
                    did,
                    guild=interaction.guild,
                    reason="Boss Farming Registration (Account Target)",
                    logger=self.logger,
                )
        except Exception as role_err:
            self.logger.debug("Boss farming role note: %s", role_err)

        embed = discord.Embed(
            title="🔑 Voyager Credentials Stored & Authenticated",
            description=(
                f"✅ **Account credentials verified & saved!** (IGN: **`{ign or 'Voyager'}`**)\n\n"
                f"• **Auth Method**: `ID & PASSWORD` (`{email_val}`)\n"
                f"• **Security**: AES-256-GCM encrypted in Ishmael's local vault.\n"
                f"• **Auto-Renewal**: 🟢 Active! Ishmael will seamlessly re-login even after browser logouts.\n"
            ),
            color=discord.Color.green(),
        )
        embed.set_footer(text="The Casual AHAB • Harbor Master of Veyra")
        await interaction.followup.send(embed=embed, ephemeral=True)

        if self.parent_interaction:
            try:
                await self.parent_interaction.delete_original_response()
            except Exception as del_err:
                self.logger.debug("Could not delete registration prompt message: %s", del_err)

        if isinstance(interaction.channel, discord.Thread):
            asyncio.create_task(refresh_thread_cabin_views(interaction.channel, self.db_path, self.logger, did, ign=ign))
            cog = interaction.client.get_cog("BossFarmingCog")
            if cog and hasattr(cog, "scheduler"):
                asyncio.create_task(cog.scheduler.run_pending_targets_for_player(did, th_id))


class RegisterChoiceView(discord.ui.View):
    """Ephemeral selection view giving user choice between ID & Password vs Session Cookies."""

    def __init__(self, db_path: str, logger: logging.Logger, parent_interaction: Optional[discord.Interaction] = None):
        super().__init__(timeout=180)
        self.db_path = db_path
        self.logger = logger
        self.parent_interaction = parent_interaction

    @discord.ui.button(label="Register with ID & Password", style=discord.ButtonStyle.primary, emoji="🔑", custom_id="reg_choice_creds")
    async def btn_creds(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(CredentialsPasswordModal(self.db_path, self.logger, parent_interaction=self.parent_interaction or interaction))

    @discord.ui.button(label="Register with Session Cookies", style=discord.ButtonStyle.secondary, emoji="🍪", custom_id="reg_choice_cookies")
    async def btn_cookies(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(CredentialsModal(self.db_path, self.logger, parent_interaction=self.parent_interaction or interaction))


class SetDefaultPresetDropdown(discord.ui.Select):
    """Dropdown for picking which saved preset is the default baseline."""

    def __init__(self, presets: Dict[str, EquipmentPreset]):
        options = [
            discord.SelectOption(
                label=p.preset_name,
                value=p.preset_name,
                description="In-game Quick Set (⚔️)",
                emoji="🛡️" if not p.is_default else "⭐",
            )
            for p in presets.values()
        ]
        if not options:
            options = [discord.SelectOption(label="No Presets Saved", value="none")]
        super().__init__(
            placeholder="Choose default baseline loadout...",
            min_values=1,
            max_values=1,
            options=options,
            row=2,
            custom_id="set_default_preset_dropdown",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        val = self.values[0]
        if val == "none":
            await interaction.response.send_message("❌ Snapshot a loadout first before setting a default!", ephemeral=True)
            return

        view = self.view
        db_path = getattr(view, "db_path", "data/ishmael.db")
        with get_db_connection(db_path) as conn:
            did = get_target_account_id(conn, interaction)
            set_default_preset(conn, did, val)

        await interaction.response.send_message(f"⭐ **`{val}`** is now your default baseline loadout! Ishmael will revert to this after all boss fights.", ephemeral=True)
        if isinstance(interaction.channel, (discord.Thread, discord.TextChannel)):
            asyncio.create_task(refresh_thread_cabin_views(interaction.channel, db_path, getattr(view, "logger", logging.getLogger()), did))


class EquipPresetDropdown(discord.ui.Select):
    """Dropdown for applying a saved preset to player's live character for personal use."""

    def __init__(self, presets: Dict[str, EquipmentPreset], db_path: str, logger: logging.Logger):
        self.presets = presets
        self.db_path = db_path
        self.logger = logger
        options = [
            discord.SelectOption(
                label=f"Equip: {p.preset_name}",
                value=p.preset_name,
                description="In-game Quick Set (⚔️)",
                emoji="⚔️",
            )
            for p in presets.values()
        ]
        super().__init__(
            placeholder="🔄 Switch live loadout for personal use...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
            custom_id="equip_preset_personal_dropdown",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        with get_db_connection(self.db_path) as conn:
            did = get_target_account_id(conn, interaction)
        preset_name = self.values[0]
        target_preset = self.presets.get(preset_name)

        if not target_preset:
            await interaction.response.send_message("❌ Preset not found.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)

        player_lock = get_player_lock(did)
        async with player_lock:
            set_player_combat_state(did, "Manual loadout switch")
            try:
                with get_db_connection(self.db_path) as conn:
                    acc = get_player_account(conn, did)

                if not acc:
                    await interaction.followup.send("❌ No registered credentials found. Please register first.", ephemeral=True)
                    return

                client = VeyraClient(logger=self.logger)
                if acc["cookies"]:
                    client.set_cookies(acc["cookies"])
                elif acc["username"] and acc["password"]:
                    ok = await client.authenticate_with_credentials(acc["username"], acc["password"])
                    if not ok:
                        await interaction.followup.send("❌ Authentication failed. Please re-register your credentials.", ephemeral=True)
                        return

                ok = await client.reconcile_preset(target_preset)
                if ok:
                    embed = discord.Embed(
                        title=f"✅ Live Loadout Applied: {preset_name}",
                        description=(
                            f"Successfully applied **{preset_name}** to your character's PvE Attack set in DemonicScans!\n\n"
                            f"*Your loadout is now active for personal use. Ishmael will automatically manage presets during scheduled boss hunts.*"
                        ),
                        color=discord.Color.green(),
                    )
                    embed.set_footer(text="The Casual AHAB • Loadout Vault")
                    await interaction.followup.send(embed=embed, ephemeral=True)
                else:
                    detail = f"\n• **Details**: `{client.last_reconcile_error}`" if client.last_reconcile_error else ""
                    await interaction.followup.send(
                        f"⚠️ Loadout swap for **{preset_name}** could not be verified.{detail}",
                        ephemeral=True,
                    )
            except Exception as e:
                self.logger.error("Failed to apply preset for player %s: %s", did, e)
                await interaction.followup.send(f"❌ Error applying preset: {e}", ephemeral=True)
            finally:
                clear_player_combat_state(did)


class RemovePresetDropdown(discord.ui.Select):
    """Dropdown for deleting a saved preset."""

    def __init__(self, presets: Dict[str, EquipmentPreset], db_path: str, logger: logging.Logger):
        self.presets = presets
        self.db_path = db_path
        self.logger = logger
        options = [
            discord.SelectOption(
                label=f"Delete: {p.preset_name}",
                value=p.preset_name,
                description=f"Remove '{p.preset_name}' from vault",
                emoji="🗑️",
            )
            for p in presets.values()
        ]
        super().__init__(
            placeholder="🗑️ Remove a saved preset...",
            min_values=1,
            max_values=1,
            options=options,
            row=1,
            custom_id="remove_preset_dropdown",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        preset_name = self.values[0]
        with get_db_connection(self.db_path) as conn:
            did = get_target_account_id(conn, interaction)
            deleted = delete_preset(conn, did, preset_name)
            def_p = get_default_preset(conn, did)
            def_name = def_p.preset_name if def_p else "None"

        if deleted:
            await interaction.response.send_message(
                f"🗑️ Successfully removed preset **`{preset_name}`** from your vault.\n"
                f"• Any bosses assigned to `{preset_name}` have shifted to default baseline (`{def_name}`).",
                ephemeral=True,
            )
            if isinstance(interaction.channel, (discord.Thread, discord.TextChannel)):
                asyncio.create_task(refresh_thread_cabin_views(interaction.channel, self.db_path, self.logger, did))
        else:
            await interaction.response.send_message(f"❌ Preset '{preset_name}' not found.", ephemeral=True)


class PresetManagementView(discord.ui.View):
    """Interactive control view for equipping presets."""

    def __init__(self, db_path: str, logger: logging.Logger, discord_id: str, presets: Dict[str, EquipmentPreset]):
        super().__init__(timeout=180)
        self.db_path = db_path
        self.logger = logger
        self.discord_id = discord_id
        self.presets = presets

        if presets:
            self.add_item(EquipPresetDropdown(presets, db_path, logger))


class SnapshotPresetModal(discord.ui.Modal, title="📸 Snapshot Loadout & Crystals"):
    """Discord Modal for naming a gear and power crystal snapshot."""

    preset_name_input = discord.ui.TextInput(
        label="Loadout Name",
        placeholder="e.g. Generals Set, God Duel Set, PvE High DPS",
        style=discord.TextStyle.short,
        required=True,
    )

    is_default_input = discord.ui.TextInput(
        label="Set as Default Baseline? (yes / no)",
        placeholder="Type 'yes' or 'no' (default baseline is restored after hunting)",
        default="no",
        style=discord.TextStyle.short,
        required=False,
    )

    def __init__(self, db_path: str, logger: logging.Logger, parent_interaction: Optional[discord.Interaction] = None):
        super().__init__()
        self.db_path = db_path
        self.logger = logger
        self.parent_interaction = parent_interaction

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        name = self.preset_name_input.value.strip()
        set_def = "y" in self.is_default_input.value.strip().lower()

        with get_db_connection(self.db_path) as conn:
            did = get_target_account_id(conn, interaction)
            acc = get_player_account(conn, did)

        if not acc:
            await interaction.followup.send("❌ Please register your credentials or cookies first before snapshotting gear!", ephemeral=True)
            return

        client = VeyraClient(logger=self.logger)
        if acc["cookies"]:
            client.set_cookies(acc["cookies"])
        elif acc["username"] and acc["password"]:
            ok = await client.authenticate_with_credentials(acc["username"], acc["password"])
            if not ok:
                await interaction.followup.send("❌ Authentication failed. Please re-register your credentials.", ephemeral=True)
                return

        snap = await client.fetch_snapshot()
        if not snap.equipment:
            await interaction.followup.send(
                "❌ **Snapshot Failed (0 Items Recorded)**:\n"
                "Could not detect your equipped gear on DemonicScans. Your session cookies may be **expired** or invalid.\n"
                "Please click **`Register`** in Section 1 to enter fresh `demon` & `demontemp` session cookies, then try snapshotting again!",
                ephemeral=True,
            )
            return

        snap.preset_name = name
        snap.is_default = set_def

        with get_db_connection(self.db_path) as conn:
            save_preset(conn, did, snap)
            presets = get_presets(conn, did)
            is_def = bool(presets.get(name) and presets[name].is_default)

        embed = discord.Embed(
            title=f"📸 Loadout Snapshot Saved: {name}",
            description=(
                f"Successfully copied your active loadout from Veyra:\n"
                f"• **Equipment Slots**: `{len(snap.equipment)}` items recorded\n"
                f"• **Power Crystals**: `{len(snap.crystals)}` socketed crystals mapped (on equipped gear)\n"
                f"• **Default Baseline**: `{'YES ✅' if is_def else 'NO'}`\n\n"
                f"*Use the controls below to equip this preset for personal use, remove old presets, or snapshot another loadout.*"
            ),
            color=discord.Color.green(),
        )
        embed.set_footer(text="The Casual AHAB • Loadout Vault")

        mgmt_view = PresetManagementView(self.db_path, self.logger, did, presets)
        await interaction.followup.send(embed=embed, view=mgmt_view, ephemeral=True)

        if isinstance(interaction.channel, (discord.Thread, discord.TextChannel)):
            asyncio.create_task(refresh_thread_cabin_views(interaction.channel, self.db_path, self.logger, did))


class BossDamageCapDropdown(discord.ui.Select):
    """Dropdown for selecting the loot/XP damage cap for a non-phased boss."""

    def __init__(self, boss_def: BossDefinition, current_cap: Optional[int], current_cap_type: Optional[str]):
        options = []
        for cap in boss_def.allowed_caps:
            label = f"{cap // 1_000_000}M" if cap < 1_000_000_000 else f"{cap // 1_000_000_000}B"
            is_def = (current_cap == cap and current_cap_type == "loot")
            options.append(discord.SelectOption(
                label=f"{label} Loot Cap",
                value=f"loot:{cap}",
                description=f"Cap attacks at {label} ({cap:,}) damage",
                emoji="🎯",
                default=is_def,
            ))
        options.append(discord.SelectOption(
            label="XP Cap Mode",
            value="xp:0",
            description="Hit only damage remaining to reach XP Cap",
            emoji="⭐",
            default=(current_cap_type == "xp"),
        ))
        super().__init__(
            placeholder="Select Loot or XP Damage Cap...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
            custom_id="boss_cap_select_dropdown",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view: BossCapConfigView = self.view  # type: ignore
        val = self.values[0]
        mode, cap_str = val.split(":", 1)
        view.selected_cap_type = mode
        view.selected_cap = int(cap_str) if mode == "loot" else 0
        await interaction.response.defer()


class BossPhase1CapDropdown(discord.ui.Select):
    """Dropdown for selecting Phase 1 (PvE) cap for multi-phase Gods."""

    def __init__(self, boss_def: BossDefinition, current_p1: Any):
        is_xp = (str(current_p1).lower() == "xp")
        is_skip = (current_p1 in (0, "0", None))
        options = [
            discord.SelectOption(
                label="Phase 1: Skip (0 Damage)",
                value="0",
                description="Skip Phase 1 (Phase 3 still gives full loot)",
                emoji="⏭️",
                default=is_skip,
            )
        ]
        if boss_def.is_hermes_domain:
            hermes_p1_caps = (1_000_000_000, 2_000_000_000, 5_000_000_000)
            for cap in hermes_p1_caps:
                label = f"{cap // 1_000_000_000}B"
                options.append(discord.SelectOption(
                    label=f"Phase 1: {label} Cap",
                    value=str(cap),
                    description=f"Cap Phase 1 attacks at {label} ({cap:,})",
                    emoji="🎯",
                    default=(not is_xp and not is_skip and str(current_p1) == str(cap)),
                ))
            options.append(discord.SelectOption(
                label="Phase 1: XP Cap Mode",
                value="xp",
                description="Hit remaining damage to reach XP Cap in Phase 1",
                emoji="⭐",
                default=is_xp,
            ))
        else:
            for cap in (2_000_000_000, 4_000_000_000, 8_000_000_000):
                label = f"{cap // 1_000_000_000}B"
                options.append(discord.SelectOption(
                    label=f"Phase 1: {label} Cap",
                    value=str(cap),
                    description=f"Cap Phase 1 attacks at {label} ({cap:,})",
                    emoji="🎯",
                    default=(not is_xp and not is_skip and str(current_p1) == str(cap)),
                ))
            options.append(discord.SelectOption(
                label="Phase 1: XP Cap Mode",
                value="xp",
                description="Hit remaining damage to reach XP Cap in Phase 1",
                emoji="⭐",
                default=is_xp,
            ))
        super().__init__(
            placeholder="Select Phase 1 Damage Cap...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
            custom_id="god_phase1_cap_dropdown",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view: BossCapConfigView = self.view  # type: ignore
        val = self.values[0]
        view.selected_phase1 = 0 if val == "0" else (val if val == "xp" else int(val))
        await interaction.response.defer()


class BossPhase3CapDropdown(discord.ui.Select):
    """Dropdown for selecting Phase 3 (PvE) cap for multi-phase Gods."""

    def __init__(self, boss_def: BossDefinition, current_p3: int, use_xp: bool):
        options = []
        if boss_def.is_hermes_domain:
            hermes_p3_caps = (1_000_000_000, 2_000_000_000, 5_000_000_000)
            for cap in hermes_p3_caps:
                label = f"{cap // 1_000_000_000}B"
                options.append(discord.SelectOption(
                    label=f"Phase 3: {label} Cap",
                    value=str(cap),
                    description=f"Cap Phase 3 attacks at {label} ({cap:,})",
                    emoji="🎯",
                    default=(current_p3 == cap and not use_xp),
                ))
        else:
            for cap in (2_000_000_000, 4_000_000_000, 8_000_000_000):
                label = f"{cap // 1_000_000_000}B"
                options.append(discord.SelectOption(
                    label=f"Phase 3: {label} Cap",
                    value=str(cap),
                    description=f"Cap Phase 3 attacks at {label} ({cap:,})",
                    emoji="🎯",
                    default=(current_p3 == cap and not use_xp),
                ))
        options.append(discord.SelectOption(
            label="Phase 3: XP Cap Mode (Remaining)",
            value="xp",
            description="Hit only damage remaining to reach XP Cap",
            emoji="⭐",
            default=use_xp,
        ))
        super().__init__(
            placeholder="Select Phase 3 Damage Cap...",
            min_values=1,
            max_values=1,
            options=options,
            row=1,
            custom_id="god_phase3_cap_dropdown",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view: BossCapConfigView = self.view  # type: ignore
        val = self.values[0]
        if val == "xp":
            view.selected_phase3 = 0
            view.selected_phase3_xp = True
        else:
            view.selected_phase3 = int(val)
            view.selected_phase3_xp = False
        await interaction.response.defer()


class BossPresetSelectDropdown(discord.ui.Select):
    """Dropdown for picking which saved preset is assigned to a specific boss."""

    def __init__(self, presets: Dict[str, EquipmentPreset], current_preset_name: Optional[str], row: int = 1):
        options = []
        has_match = False
        for p in presets.values():
            is_def = bool(current_preset_name and current_preset_name == p.preset_name)
            if is_def:
                has_match = True
            options.append(discord.SelectOption(
                label=p.preset_name,
                value=p.preset_name,
                description="In-game Quick Set (⚔️)",
                emoji="⚔️",
                default=is_def,
            ))
        if not options:
            options.append(discord.SelectOption(
                label="No Presets Saved",
                value="none",
                description="Click 'Snapshot Presets' in cabin first",
                emoji="⚠️",
            ))
        super().__init__(
            placeholder="Select a preset..." if not has_match else f"Preset: {current_preset_name}",
            min_values=1,
            max_values=1,
            options=options,
            row=row,
            custom_id="boss_preset_assign_dropdown",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view: BossCapConfigView = self.view  # type: ignore
        val = self.values[0]
        view.selected_preset = None if val == "none" else val
        await interaction.response.defer()


class BossCapConfigView(discord.ui.View):
    """Dropdown-driven control panel for fine-tuning damage caps and presets for a specific boss."""

    def __init__(
        self,
        boss_key: str,
        db_path: str,
        logger: logging.Logger,
        presets: Dict[str, EquipmentPreset],
        existing_cfg: Optional[PlayerBossConfig] = None,
        scheduler: Optional[BossFarmScheduler] = None,
    ):
        super().__init__(timeout=180)
        self.boss_key = boss_key
        self.boss_def = BOSS_CATALOG[boss_key]
        self.db_path = db_path
        self.logger = logger
        self.presets = presets
        self.existing_cfg = existing_cfg
        self.scheduler = scheduler

        # Prepopulate state
        if existing_cfg and existing_cfg.enabled:
            self.selected_cap: Optional[int] = existing_cfg.loot_cap
            self.selected_cap_type: Optional[str] = existing_cfg.cap_type
            self.selected_phase1: Optional[Any] = existing_cfg.phase1_cap if existing_cfg.phase1_cap is not None else 0
            self.selected_phase3: Optional[int] = existing_cfg.phase3_cap
            self.selected_phase3_xp: bool = existing_cfg.phase3_use_xp
            self.selected_preset: Optional[str] = existing_cfg.preset_name
        else:
            self.selected_cap = None
            self.selected_cap_type = None
            self.selected_phase1 = 0 if self.boss_def.has_phases else None
            self.selected_phase3 = 2_000_000_000 if self.boss_def.has_phases else None
            self.selected_phase3_xp = False
            self.selected_preset = None

        if self.boss_def.has_phases:
            cur_p1 = existing_cfg.phase1_cap if (existing_cfg and existing_cfg.enabled) else 0
            self.add_item(BossPhase1CapDropdown(self.boss_def, cur_p1))

            cur_p3 = existing_cfg.phase3_cap if (existing_cfg and existing_cfg.enabled) else 2_000_000_000
            cur_xp = existing_cfg.phase3_use_xp if (existing_cfg and existing_cfg.enabled) else False
            self.add_item(BossPhase3CapDropdown(self.boss_def, cur_p3, cur_xp))

            self.add_item(BossPresetSelectDropdown(presets, self.selected_preset, row=2))
            btn_row = 3
        else:
            cur_c = existing_cfg.loot_cap if (existing_cfg and existing_cfg.enabled) else None
            cur_ct = existing_cfg.cap_type if (existing_cfg and existing_cfg.enabled) else None
            self.add_item(BossDamageCapDropdown(self.boss_def, cur_c, cur_ct))

            self.add_item(BossPresetSelectDropdown(presets, self.selected_preset, row=1))
            btn_row = 2

        btn_confirm = discord.ui.Button(
            label="Confirm & Save Target",
            style=discord.ButtonStyle.success,
            emoji="✅",
            row=btn_row,
            custom_id="btn_confirm_boss_cap",
        )
        btn_confirm.callback = self._on_confirm
        self.add_item(btn_confirm)

        btn_disable = discord.ui.Button(
            label="Unselect / Disable Boss",
            style=discord.ButtonStyle.danger,
            emoji="❌",
            row=btn_row,
            custom_id="btn_disable_boss_cap",
        )
        btn_disable.callback = self._on_disable
        self.add_item(btn_disable)

    async def _on_confirm(self, interaction: discord.Interaction) -> None:
        b = self.boss_def
        if not self.selected_preset or self.selected_preset == "none":
            await interaction.response.send_message(
                "⚠️ **A preset loadout is required!**\n"
                "Please select a loadout preset from the dropdown first before confirming. Bosses without an assigned preset will not be attacked.",
                ephemeral=True,
            )
            return

        if b.has_phases:
            if self.selected_phase1 is None and self.selected_phase3 is None and not self.selected_phase3_xp:
                await interaction.response.send_message(
                    "⚠️ Please select your Phase 1 and Phase 3 damage caps from the dropdowns first before confirming!",
                    ephemeral=True,
                )
                return
        else:
            if self.selected_cap is None and self.selected_cap_type is None:
                await interaction.response.send_message(
                    "⚠️ Please select a damage cap from the dropdown first before confirming!",
                    ephemeral=True,
                )
                return

        # Defer immediately to prevent Discord's 3-second interaction timeout ("Ishmael didn't respond in time")
        if not interaction.response.is_done():
            await interaction.response.defer()

        with get_db_connection(self.db_path) as conn:
            did = get_target_account_id(conn, interaction)
            cfg_map = get_boss_config(conn, did)
            keys_to_update = ["general_skarn", "general_vessir", "general_hrazz", "generals"] if self.boss_key in ("generals", "general_skarn") else [self.boss_key]

            for k in keys_to_update:
                cur = cfg_map.get(k) or PlayerBossConfig(boss_key=k)
                cur.enabled = True
                cur.preset_name = self.selected_preset
                if b.has_phases:
                    cur.phase1_cap = 0 if self.selected_phase1 in (0, "0", None, "skip") else ("xp" if self.selected_phase1 == "xp" else int(self.selected_phase1))
                    cur.phase3_cap = 0 if self.selected_phase3_xp else (int(self.selected_phase3) if self.selected_phase3 else 2_000_000_000)
                    cur.phase3_use_xp = self.selected_phase3_xp
                    cur.cap_type = "xp" if self.selected_phase3_xp else "loot"
                else:
                    cur.cap_type = self.selected_cap_type or "loot"
                    cur.loot_cap = self.selected_cap if (cur.cap_type == "loot" and self.selected_cap) else b.default_cap
                    cur.phase3_use_xp = (cur.cap_type == "xp")
                cfg_map[k] = cur

            raw_dict = {
                k: {
                    "enabled": v.enabled,
                    "cap_type": v.cap_type,
                    "loot_cap": v.loot_cap,
                    "phase1_cap": v.phase1_cap,
                    "phase3_cap": v.phase3_cap,
                    "phase3_use_xp": v.phase3_use_xp,
                    "preset_name": v.preset_name,
                }
                for k, v in cfg_map.items()
            }
            save_boss_config(conn, did, raw_dict)

        preset_desc = f"`{self.selected_preset}`" if self.selected_preset else "`Select a Preset`"
        if b.has_phases:
            if self.selected_phase1 == "xp" or str(cur.phase1_cap).lower() == "xp":
                p1_str = "XP Cap Mode"
            elif cur.phase1_cap in (0, "0", None) or self.selected_phase1 in (0, "0", None, "skip"):
                p1_str = "Skip (0)"
            else:
                p1_str = f"{int(cur.phase1_cap):,}"

            p3_str = "XP Cap Mode (Remaining)" if self.selected_phase3_xp else f"{cur.phase3_cap:,}"
            desc = (
                f"**Target Enabled**: **{b.display_name}**\n"
                f"• **Phase 1 Cap**: `{p1_str}`\n"
                f"• **Phase 3 Cap**: `{p3_str}`\n"
                f"• **Assigned Loadout**: {preset_desc}\n\n"
                f"*ℹ️ Note: Phase 1 and Phase 3 damage are tracked and counted separately, NOT as a combined total.*"
            )
        else:
            cap_str = "XP Cap Mode" if self.selected_cap_type == "xp" else f"{self.selected_cap:,} (LOOT mode)"
            desc = (
                f"**Target Enabled**: **{b.display_name}**\n"
                f"• **Damage Cap**: `{cap_str}`\n"
                f"• **Assigned Loadout**: {preset_desc}"
            )

        # Check if boss already ran in the current cycle before deciding whether to deploy immediately
        already_hit_this_cycle = False
        recent_runs: Dict[str, Any] = {}
        try:
            with get_db_connection(self.db_path) as conn:
                recent_runs = get_recent_boss_runs(conn, did, only_current_cycle=True)
            check_keys = ["general_skarn", "general_vessir", "general_hrazz"] if self.boss_key in ("generals", "general_skarn") else [self.boss_key]
            for ck in check_keys:
                cr = recent_runs.get(ck)
                if cr and cr.get("status") in ("COMPLETED", "ALREADY_CAPPED"):
                    already_hit_this_cycle = True
                    break
        except Exception:
            pass

        # Check if boss is alive with >5m left for immediate engagement
        try:
            with get_db_connection(self.db_path) as conn:
                acc = get_player_account(conn, did)
            if acc:
                client = VeyraClient(logger=self.logger)
                if acc.get("auth_type") == "cookies" and acc.get("cookies"):
                    client.set_cookies(acc["cookies"])
                elif acc.get("username") and acc.get("password"):
                    await client.authenticate_with_credentials(acc["username"], acc["password"])

                live_info = await check_live_boss(b, client)
                if live_info and live_info.get("is_alive"):
                    t_left = live_info.get("time_left", 0)
                    deploy_key = live_info.get("specific_boss_key") or self.boss_key
                    deploy_boss_def = BOSS_CATALOG.get(deploy_key, b)

                    is_gen_baron = deploy_key in ("generals", "general_skarn", "general_vessir", "general_hrazz", "baron_drakzareth")
                    is_god_p1_skip = bool(deploy_boss_def.has_phases and t_left > 86400 and getattr(cur, "phase1_cap", 0) in (0, "0"))
                    is_god_p3_now = bool(deploy_boss_def.has_phases and t_left <= 86400)
                    already_hit_effective = already_hit_this_cycle and not (
                        is_god_p3_now and any(
                            recent_runs.get(ck) and recent_runs[ck].get("target_cap", 0) != int(getattr(cur, "phase3_cap", 0) or 0)
                            for ck in check_keys
                        )
                    )

                    if is_gen_baron and not is_general_baron_phase2():
                        desc += (
                            f"\n\n🎯 **Target Saved**: **{deploy_boss_def.display_name}** is currently in Phase 1.\n"
                            f"Combat will automatically begin when Phase 2 starts (after 5:01 AM/PM IST)."
                        )
                    elif is_god_p1_skip:
                        desc += (
                            f"\n\n🎯 **Target Saved**: **{deploy_boss_def.display_name}** is currently in Phase 1 (PvE Cap: Skip).\n"
                            f"Combat will automatically begin in Phase 3."
                        )
                    elif already_hit_effective:
                        desc += (
                            f"\n\n💾 **Cap Updated Mid-Cycle**: **{deploy_boss_def.display_name}** already ran earlier in this spawn window.\n"
                            f"Click **`Re-hit Targets (Retry)`** in your cabin to hit the remaining damage now, or the new cap will apply at the next spawn."
                        )
                    elif t_left > 300:
                        desc += (
                            f"\n\n⚡ **Immediate Deployment Triggered!**\n"
                            f"**{deploy_boss_def.display_name}** is currently alive on Wave {b.wave} with "
                            f"**{t_left // 60}m {t_left % 60}s** remaining (> 5m threshold).\n"
                            f"Ishmael is deploying your character into combat immediately!"
                        )
                        sched = self.scheduler
                        if not sched and hasattr(interaction.client, "boss_farming_cog"):
                            sched = getattr(interaction.client.boss_farming_cog, "scheduler", None)
                        if sched:
                            if self.boss_key in ("generals", "general_skarn"):
                                gen_targets = []
                                for gk in ("general_skarn", "general_vessir", "general_hrazz"):
                                    g_run = recent_runs.get(gk)
                                    if g_run and g_run.get("status") in ("COMPLETED", "ALREADY_CAPPED"):
                                        continue
                                    g_def = BOSS_CATALOG[gk]
                                    g_info = live_info if deploy_key == gk else await check_live_boss(g_def, client)
                                    if g_info and g_info.get("is_alive") and g_info.get("time_left", 0) > 300 and g_info.get("monster_id"):
                                        gen_targets.append((gk, g_info["monster_id"], g_def, g_info["time_left"]))
                                if gen_targets:
                                    asyncio.create_task(sched._run_player_retry_sequence(
                                        did,
                                        str(interaction.channel_id),
                                        gen_targets,
                                    ))
                            else:
                                asyncio.create_task(sched.farm_immediate_player_boss(
                                    discord_id=did,
                                    boss_key=deploy_key,
                                    monster_id=live_info["monster_id"],
                                    thread_id=str(interaction.channel_id),
                                    time_left=t_left,
                                ))
                    else:
                        desc += (
                            f"\n\n⏱️ **Target Saved (Pending Next Spawn)**: **{b.display_name}** is alive, but only "
                            f"`{t_left // 60}m {t_left % 60}s` remains (<= 5-minute safety threshold). "
                            f"Target will be attacked at the next scheduled spawn window."
                        )
                else:
                    desc += (
                        f"\n\n🎯 **Target Saved**: **{b.display_name}** will be attacked automatically "
                        f"at its next scheduled spawn window."
                    )
        except Exception as e:
            self.logger.warning("Error checking live boss state: %s", e)

        embed = discord.Embed(
            title=f"✅ Boss Target Configured: {b.display_name}",
            description=desc,
            color=discord.Color.green(),
        )
        embed.set_footer(text="The Casual AHAB • Boss Fleet Operations")
        await interaction.edit_original_response(embed=embed, view=None)

        if isinstance(interaction.channel, (discord.Thread, discord.TextChannel)):
            await cleanup_preset_picker_messages(interaction.channel, self.logger)
            asyncio.create_task(refresh_thread_cabin_views(interaction.channel, self.db_path, self.logger, did))

    async def _on_disable(self, interaction: discord.Interaction) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer()

        with get_db_connection(self.db_path) as conn:
            did = get_target_account_id(conn, interaction)
            cfg_map = get_boss_config(conn, did)
            keys_to_disable = ["general_skarn", "general_vessir", "general_hrazz", "generals"] if self.boss_key in ("generals", "general_skarn") else [self.boss_key]
            for k in keys_to_disable:
                if k in cfg_map:
                    cfg_map[k].enabled = False

            raw_dict = {
                k: {
                    "enabled": v.enabled,
                    "cap_type": v.cap_type,
                    "loot_cap": v.loot_cap,
                    "phase1_cap": v.phase1_cap,
                    "phase3_cap": v.phase3_cap,
                    "phase3_use_xp": v.phase3_use_xp,
                    "preset_name": v.preset_name,
                }
                for k, v in cfg_map.items()
            }
            save_boss_config(conn, did, raw_dict)

        embed = discord.Embed(
            title=f"❌ Boss Target Disabled: {self.boss_def.display_name}",
            description=f"**{self.boss_def.display_name}** has been unselected and **DISABLED** from your hunting queue.",
            color=discord.Color.red(),
        )
        embed.set_footer(text="The Casual AHAB • Boss Fleet Operations")
        await interaction.edit_original_response(embed=embed, view=None)

        if isinstance(interaction.channel, (discord.Thread, discord.TextChannel)):
            await cleanup_preset_picker_messages(interaction.channel, self.logger)
            asyncio.create_task(refresh_thread_cabin_views(interaction.channel, self.db_path, self.logger, did))


ALL_HERALDS_KEYS = [
    "herald_pan",
    "herald_orion",
    "herald_triton",
    "herald_deimos",
    "herald_asclepius",
    "herald_nike",
    "herald_nemesis",
    "herald_aeolus",
]

ALL_GODS_KEYS = [
    "god_hermes",
    "god_artemis",
    "god_poseidon",
    "god_ares",
    "god_apollo",
    "god_athena",
    "god_hera",
    "god_zeus",
]


class SingleBossPresetDropdown(discord.ui.Select):
    """Dropdown for assigning a loadout preset to a specific boss."""

    def __init__(self, boss_key: str, presets: Dict[str, EquipmentPreset], current_preset: Optional[str] = None):
        self.boss_key = boss_key
        options = []
        has_match = False
        for name, p in presets.items():
            is_def = bool(current_preset and current_preset == name)
            if is_def:
                has_match = True
            options.append(
                discord.SelectOption(
                    label=name,
                    value=name,
                    description="In-game Quick Set (⚔️)",
                    emoji="⚔️",
                    default=is_def,
                )
            )
        if not options:
            options.append(
                discord.SelectOption(
                    label="No Presets Saved",
                    value="none",
                    description="Click 'Snapshot Presets' in cabin first",
                    emoji="⚠️",
                )
            )
        super().__init__(
            placeholder="Select a preset..." if not has_match else f"Preset: {current_preset}",
            min_values=1,
            max_values=1,
            options=options,
            custom_id=f"preset_sel_{boss_key}",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.response.is_done():
            return
        await interaction.response.defer()
        view: SingleBossPresetSelectView = self.view  # type: ignore
        chosen = self.values[0]
        if chosen == "none":
            return
        preset_name = chosen

        with get_db_connection(view.db_path) as conn:
            did = get_target_account_id(conn, interaction)
            cfg_map = get_boss_config(conn, did)
            cur = cfg_map.get(self.boss_key) or PlayerBossConfig(boss_key=self.boss_key)
            cur.preset_name = preset_name
            cfg_map[self.boss_key] = cur

            raw_dict = {
                k: {
                    "enabled": v.enabled,
                    "cap_type": v.cap_type,
                    "loot_cap": v.loot_cap,
                    "phase1_cap": v.phase1_cap,
                    "phase3_cap": v.phase3_cap,
                    "phase3_use_xp": v.phase3_use_xp,
                    "preset_name": v.preset_name,
                }
                for k, v in cfg_map.items()
            }
            save_boss_config(conn, did, raw_dict)

            b_def = BOSS_CATALOG.get(self.boss_key)
            b_name = b_def.display_name if b_def else self.boss_key
            p_label = f"`{preset_name}`"

            for opt in self.options:
                opt.default = (opt.value == chosen)

            embed = discord.Embed(
                title=f"⚙️ Loadout: {b_name}",
                description=f"✅ **Assigned Loadout**: {p_label}\n\n*Preset saved. You can change it anytime using the dropdown or confirm button below.*",
                color=discord.Color.green(),
            )
            embed.set_footer(text="The Casual AHAB • Boss Fleet Operations")

            await interaction.edit_original_response(embed=embed, view=view)

            if isinstance(interaction.channel, discord.Thread):
                asyncio.create_task(update_group_summary_message(interaction.channel, view.db_path, did, self.boss_key))


class SingleBossPresetSelectView(discord.ui.View):
    """View holding the SingleBossPresetDropdown and a Confirm Preset button for a single boss."""

    def __init__(
        self,
        boss_key: str,
        db_path: str,
        logger: logging.Logger,
        did: str,
        presets: Dict[str, EquipmentPreset],
        current_preset: Optional[str] = None,
    ):
        super().__init__(timeout=None)
        self.boss_key = boss_key
        self.db_path = db_path
        self.logger = logger
        self.did = did
        self.presets = presets
        self.current_preset = current_preset

        self.dropdown = SingleBossPresetDropdown(boss_key, presets, current_preset)
        self.add_item(self.dropdown)

        btn_confirm = discord.ui.Button(
            label="Confirm Preset",
            style=discord.ButtonStyle.success,
            emoji="✅",
            custom_id=f"btn_confirm_preset_{boss_key}",
        )
        btn_confirm.callback = self._on_confirm_click
        self.add_item(btn_confirm)

    async def _on_confirm_click(self, interaction: discord.Interaction) -> None:
        if not interaction.response.is_done():
            try:
                await interaction.response.defer()
            except Exception:
                pass
        with get_db_connection(self.db_path) as conn:
            did = get_target_account_id(conn, interaction)
            if isinstance(interaction.channel, discord.Thread):
                asyncio.create_task(update_group_summary_message(interaction.channel, self.db_path, did, self.boss_key))

        try:
            if interaction.message:
                await interaction.message.delete()
        except Exception:
            pass

        if isinstance(interaction.channel, (discord.Thread, discord.TextChannel)):
            remaining_loadouts = 0
            async for m in interaction.channel.history(limit=40):
                if m.author == interaction.guild.me and m.embeds:
                    t = m.embeds[0].title or ""
                    if "Loadout:" in t and m.id != getattr(interaction.message, "id", None):
                        remaining_loadouts += 1
            if remaining_loadouts == 0:
                await cleanup_preset_picker_messages(interaction.channel, self.logger)


def _bulk_group_meta(group: str) -> Tuple[List[str], str, str, str]:
    """Return (boss_keys, summary_title, confirm_custom_id_prefix, close_custom_id_prefix)."""
    if str(group).lower() == "gods":
        return (
            ALL_GODS_KEYS,
            "📜 All Olympus Gods Loadout Configuration Summary",
            "btn_confirm_all_gods_presets_",
            "btn_close_gods_summary_",
        )
    return (
        ALL_HERALDS_KEYS,
        "📜 All Heralds Loadout Configuration Summary",
        "btn_confirm_all_heralds_presets_",
        "btn_close_herald_summary_",
    )


def build_bulk_group_summary_embed(conn: Any, did: str, group: str = "heralds") -> discord.Embed:
    """Build the bottom summary embed listing all Heralds or all Olympus Gods and their selected presets."""
    cfg_map = get_boss_config(conn, did)
    boss_keys, title, _, _ = _bulk_group_meta(group)

    lines = []
    for k in boss_keys:
        b_def = BOSS_CATALOG[k]
        cur = cfg_map.get(k)
        p_name = cur.preset_name if (cur and cur.preset_name) else "Select a Preset"
        lines.append(f"• **{b_def.display_name}**: `{p_name}`")

    embed = discord.Embed(
        title=title,
        description=(
            f"**Voyager**: <@{did}>\n\n"
            + "\n".join(lines) + "\n\n"
            + "💡 *Select presets from the dropdowns above. This summary updates automatically.*"
        ),
        color=0x2b5278,
    )
    embed.set_footer(text="The Casual AHAB • Boss Fleet Operations")
    return embed


def build_heralds_summary_embed(conn: Any, did: str) -> discord.Embed:
    return build_bulk_group_summary_embed(conn, did, group="heralds")


def build_gods_summary_embed(conn: Any, did: str) -> discord.Embed:
    return build_bulk_group_summary_embed(conn, did, group="gods")


class BulkGroupSummaryView(discord.ui.View):
    """Persistent summary view at the bottom of All Heralds or All Olympus Gods preset pickers."""

    def __init__(self, db_path: str, logger: logging.Logger, did: str, group: str = "heralds"):
        super().__init__(timeout=None)
        self.db_path = db_path
        self.logger = logger
        self.did = did
        self.group = group
        _, _, confirm_prefix, close_prefix = _bulk_group_meta(group)
        confirm_label = "Confirm All Gods Presets" if group == "gods" else "Confirm All Heralds Presets"

        btn_confirm_all = discord.ui.Button(
            label=confirm_label,
            style=discord.ButtonStyle.success,
            emoji="✅",
            custom_id=f"{confirm_prefix}{did}",
        )
        btn_confirm_all.callback = self._on_confirm_all
        self.add_item(btn_confirm_all)

        btn_close = discord.ui.Button(
            label="Close Summary",
            style=discord.ButtonStyle.secondary,
            emoji="✖️",
            custom_id=f"{close_prefix}{did}",
        )
        btn_close.callback = self._on_close
        self.add_item(btn_close)

    async def _on_confirm_all(self, interaction: discord.Interaction) -> None:
        if interaction.response.is_done():
            return
        await interaction.response.defer()

        if isinstance(interaction.channel, (discord.Thread, discord.TextChannel)):
            await cleanup_preset_picker_messages(interaction.channel, self.logger)
            await refresh_thread_cabin_views(interaction.channel, self.db_path, self.logger, self.did)
            cog = interaction.client.get_cog("BossFarmingCog")
            if cog and hasattr(cog, "scheduler"):
                asyncio.create_task(cog.scheduler.run_pending_targets_for_player(self.did, str(interaction.channel_id)))

    async def _on_close(self, interaction: discord.Interaction) -> None:
        if interaction.response.is_done():
            return
        await interaction.response.defer()
        if isinstance(interaction.channel, (discord.Thread, discord.TextChannel)):
            await cleanup_preset_picker_messages(interaction.channel, self.logger)


class HeraldsSummaryView(BulkGroupSummaryView):
    """View on the summary message at the bottom of the Herald configuration."""

    def __init__(self, db_path: str, logger: logging.Logger, did: str):
        super().__init__(db_path, logger, did, group="heralds")


class GodsSummaryView(BulkGroupSummaryView):
    """View on the summary message at the bottom of the Olympus Gods configuration."""

    def __init__(self, db_path: str, logger: logging.Logger, did: str):
        super().__init__(db_path, logger, did, group="gods")


async def cleanup_preset_picker_messages(channel: Union[discord.Thread, discord.TextChannel], logger: Optional[logging.Logger] = None) -> None:
    """Deletes all temporary Loadout preset selection messages and summary messages from the channel/thread."""
    if not isinstance(channel, (discord.Thread, discord.TextChannel)):
        return
    try:
        to_delete = []
        async for m in channel.history(limit=60):
            if m.author == channel.guild.me and m.embeds:
                t = m.embeds[0].title or ""
                if (
                    "Loadout:" in t
                    or "All Heralds" in t
                    or "All 8 Heralds" in t
                    or "All Olympus Gods" in t
                    or "All 8 Olympus Gods" in t
                ):
                    to_delete.append(m)
        for msg in to_delete:
            try:
                await msg.delete()
                await asyncio.sleep(0.2)
            except Exception:
                pass
    except Exception as e:
        if logger:
            logger.warning("Error during preset picker message cleanup: %s", e)


async def update_group_summary_message(
    thread: discord.Thread,
    db_path: str,
    did: str,
    boss_key: Optional[str] = None,
) -> None:
    """Update the bottom Heralds or Olympus Gods summary embed in real time when any preset changes."""
    group = "gods" if boss_key and boss_key in ALL_GODS_KEYS else "heralds"
    _, summary_title, _, _ = _bulk_group_meta(group)
    try:
        with get_db_connection(db_path) as conn:
            new_embed = build_bulk_group_summary_embed(conn, did, group=group)
        async for m in thread.history(limit=40):
            if m.author == thread.guild.me and m.embeds:
                t = m.embeds[0].title or ""
                if summary_title in t:
                    await m.edit(embed=new_embed)
                    break
    except Exception:
        pass


async def update_heralds_summary_message(thread: discord.Thread, db_path: str, did: str) -> None:
    """Updates the bottom Heralds summary message in real time whenever any Herald preset changes."""
    await update_group_summary_message(thread, db_path, did, boss_key="herald_pan")


async def _post_group_preset_pickers(
    channel: Union[discord.Thread, discord.TextChannel],
    cfg_map: Dict[str, PlayerBossConfig],
    presets: Dict[str, EquipmentPreset],
    db_path: str,
    logger: logging.Logger,
    did: str,
    group: str,
) -> None:
    """Post all 8 Loadout dropdown cards for Heralds or Olympus Gods followed by the summary card."""
    boss_keys, _, _, _ = _bulk_group_meta(group)
    await cleanup_preset_picker_messages(channel, logger)

    for k in boss_keys:
        b_def = BOSS_CATALOG[k]
        cur = cfg_map.get(k)
        current_p = cur.preset_name if cur else None
        p_desc = f"`{current_p}`" if current_p else "`Select a Preset`"
        p_embed = discord.Embed(
            title=f"⚙️ Loadout: {b_def.display_name}",
            description=f"**Current Loadout**: {p_desc}\n\nSelect an equipment preset to assign to **{b_def.display_name}**:",
            color=0x2b5278,
        )
        p_embed.set_footer(text="The Casual AHAB • Preset Selection")
        p_view = SingleBossPresetSelectView(
            boss_key=k,
            db_path=db_path,
            logger=logger,
            did=did,
            presets=presets,
            current_preset=current_p,
        )
        for attempt in range(2):
            try:
                await channel.send(embed=p_embed, view=p_view)
                break
            except discord.HTTPException as err:
                if attempt == 0:
                    await asyncio.sleep(1.2)
                else:
                    logger.warning("Failed sending Loadout card for %s: %s", k, err)
        await asyncio.sleep(0.45)

    with get_db_connection(db_path) as conn:
        summary_embed = build_bulk_group_summary_embed(conn, did, group=group)
    summary_view = BulkGroupSummaryView(db_path, logger, did, group=group)
    await channel.send(embed=summary_embed, view=summary_view)
    asyncio.create_task(refresh_thread_cabin_views(channel, db_path, logger, did))


async def handle_preset_component_interaction(
    interaction: discord.Interaction,
    custom_id: str,
    db_path: str,
    logger: logging.Logger,
) -> None:
    """Fallback dispatcher in bot.on_interaction ensuring preset interactions survive bot restarts."""
    if interaction.response.is_done():
        return

    try:
        if custom_id.startswith("btn_cancel_bulk_heralds") or custom_id.startswith("btn_cancel_bulk_gods"):
            await interaction.response.defer()
            if isinstance(interaction.channel, (discord.Thread, discord.TextChannel)):
                await cleanup_preset_picker_messages(interaction.channel, logger)
            return

        if custom_id.startswith("btn_close_herald_summary") or custom_id.startswith("btn_close_gods_summary"):
            await interaction.response.defer()
            if isinstance(interaction.channel, (discord.Thread, discord.TextChannel)):
                await cleanup_preset_picker_messages(interaction.channel, logger)
            return

        if custom_id.startswith("btn_confirm_all_heralds_presets_") or custom_id.startswith("btn_confirm_all_gods_presets_"):
            await interaction.response.defer()
            with get_db_connection(db_path) as conn:
                did = get_target_account_id(conn, interaction)
            if isinstance(interaction.channel, (discord.Thread, discord.TextChannel)):
                await cleanup_preset_picker_messages(interaction.channel, logger)
                asyncio.create_task(refresh_thread_cabin_views(interaction.channel, db_path, logger, did))
                cog = interaction.client.get_cog("BossFarmingCog")
                if cog and hasattr(cog, "scheduler"):
                    asyncio.create_task(cog.scheduler.run_pending_targets_for_player(did, str(interaction.channel_id)))
            return

        if custom_id.startswith("preset_sel_"):
            boss_key = custom_id.removeprefix("preset_sel_")
            chosen = interaction.data.get("values", ["none"])[0] if interaction.data else "none"
            if chosen == "none":
                return
            preset_name = chosen

            await interaction.response.defer()
            with get_db_connection(db_path) as conn:
                did = get_target_account_id(conn, interaction)
                cfg_map = get_boss_config(conn, did)
                cur = cfg_map.get(boss_key) or PlayerBossConfig(boss_key=boss_key)
                cur.preset_name = preset_name
                cfg_map[boss_key] = cur

                raw_dict = {
                    k: {
                        "enabled": v.enabled,
                        "cap_type": v.cap_type,
                        "loot_cap": v.loot_cap,
                        "phase1_cap": v.phase1_cap,
                        "phase3_cap": v.phase3_cap,
                        "phase3_use_xp": v.phase3_use_xp,
                        "preset_name": v.preset_name,
                    }
                    for k, v in cfg_map.items()
                }
                save_boss_config(conn, did, raw_dict)

                b_def = BOSS_CATALOG.get(boss_key)
                b_name = b_def.display_name if b_def else boss_key
                p_label = f"`{preset_name}`"

                presets = get_presets(conn, did)
                new_view = SingleBossPresetSelectView(
                    boss_key=boss_key,
                    db_path=db_path,
                    logger=logger,
                    did=did,
                    presets=presets,
                    current_preset=preset_name,
                )

                embed = discord.Embed(
                    title=f"⚙️ Loadout: {b_name}",
                    description=f"✅ **Assigned Loadout**: {p_label}\n\n*Preset saved. You can change it anytime using the dropdown or confirm button below.*",
                    color=discord.Color.green(),
                )
                embed.set_footer(text="The Casual AHAB • Boss Fleet Operations")

                await interaction.edit_original_response(embed=embed, view=new_view)

                if isinstance(interaction.channel, discord.Thread):
                    asyncio.create_task(update_group_summary_message(interaction.channel, db_path, did, boss_key))
            return

        if custom_id.startswith("btn_confirm_preset_"):
            boss_key = custom_id.removeprefix("btn_confirm_preset_")
            if not interaction.response.is_done():
                try:
                    await interaction.response.defer()
                except Exception:
                    pass
            with get_db_connection(db_path) as conn:
                did = get_target_account_id(conn, interaction)
                if isinstance(interaction.channel, discord.Thread):
                    asyncio.create_task(update_group_summary_message(interaction.channel, db_path, did, boss_key))

            try:
                if interaction.message:
                    await interaction.message.delete()
            except Exception:
                pass

            # Check if any other Loadout messages remain; if not, cleanup the summary message too
            if isinstance(interaction.channel, (discord.Thread, discord.TextChannel)):
                remaining_loadouts = 0
                async for m in interaction.channel.history(limit=40):
                    if m.author == interaction.guild.me and m.embeds:
                        t = m.embeds[0].title or ""
                        if "Loadout:" in t and m.id != getattr(interaction.message, 'id', None):
                            remaining_loadouts += 1
                if remaining_loadouts == 0:
                    await cleanup_preset_picker_messages(interaction.channel, logger)
            return

    except Exception as e:
        logger.exception("Error handling preset component interaction %s: %s", custom_id, e)


class BulkHeraldCapDropdown(discord.ui.Select):
    """Dropdown for bulk setting damage caps for all 8 Heralds."""

    def __init__(self):
        options = [
            discord.SelectOption(
                label="500M Loot Cap (Pan: 100M)",
                value="loot:500000000",
                description="Cap all Heralds at 500M (Pan at 100M min cap)",
                emoji="🎯",
            ),
            discord.SelectOption(
                label="1B Loot Cap (Pan: 100M)",
                value="loot:1000000000",
                description="Cap all Heralds at 1B (Pan at 100M min cap)",
                emoji="🎯",
            ),
            discord.SelectOption(
                label="2B Loot Cap (All Heralds)",
                value="loot:2000000000",
                description="Cap all 8 Heralds at 2B (2,000,000,000)",
                emoji="🎯",
            ),
            discord.SelectOption(
                label="3B Loot Cap (All Heralds)",
                value="loot:3000000000",
                description="Cap all 8 Heralds at 3B (3,000,000,000)",
                emoji="🎯",
            ),
            discord.SelectOption(
                label="5B Loot Cap (All Heralds)",
                value="loot:5000000000",
                description="Cap all 8 Heralds at 5B (5,000,000,000)",
                emoji="🎯",
            ),
            discord.SelectOption(
                label="XP Cap Mode (All Heralds)",
                value="xp:0",
                description="Hit remaining damage to reach XP Cap for all 8 Heralds",
                emoji="⭐",
            ),
        ]
        super().__init__(
            placeholder="Select damage cap for all 8 Heralds...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
            custom_id="bulk_herald_cap_dropdown",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view: BulkHeraldCapConfigView = self.view  # type: ignore
        val = self.values[0]
        mode, cap_str = val.split(":", 1)
        view.selected_cap_type = mode
        view.selected_cap = int(cap_str)
        for opt in self.options:
            opt.default = (opt.value == val)
        await interaction.response.defer()


class BulkHeraldCapConfigView(discord.ui.View):
    """View to bulk configure all 8 Heralds at once."""

    def __init__(self, db_path: str, logger: logging.Logger, presets: Dict[str, EquipmentPreset]):
        super().__init__(timeout=180)
        self.db_path = db_path
        self.logger = logger
        self.presets = presets
        self.selected_cap_type = "loot"
        self.selected_cap = 500_000_000

        self.add_item(BulkHeraldCapDropdown())

        btn_confirm = discord.ui.Button(
            label="Confirm & Add All 8 Heralds",
            style=discord.ButtonStyle.success,
            emoji="✅",
            row=1,
            custom_id="btn_confirm_all_heralds",
        )
        btn_confirm.callback = self._on_confirm
        self.add_item(btn_confirm)

        btn_disable = discord.ui.Button(
            label="Unselect / Disable All Heralds",
            style=discord.ButtonStyle.danger,
            emoji="❌",
            row=1,
            custom_id="btn_disable_all_heralds",
        )
        btn_disable.callback = self._on_disable
        self.add_item(btn_disable)

        btn_cancel = discord.ui.Button(
            label="Cancel",
            style=discord.ButtonStyle.secondary,
            emoji="🔙",
            row=1,
            custom_id="btn_cancel_bulk_heralds",
        )
        btn_cancel.callback = self._on_cancel
        self.add_item(btn_cancel)

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        if interaction.response.is_done():
            return
        await interaction.response.defer()
        if isinstance(interaction.channel, (discord.Thread, discord.TextChannel)):
            await cleanup_preset_picker_messages(interaction.channel, self.logger)

    async def _on_confirm(self, interaction: discord.Interaction) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer()

        with get_db_connection(self.db_path) as conn:
            did = get_target_account_id(conn, interaction)
            cfg_map = get_boss_config(conn, did)
            presets = get_presets(conn, did)

            for k in ALL_HERALDS_KEYS:
                b_def = BOSS_CATALOG[k]
                cur = cfg_map.get(k) or PlayerBossConfig(boss_key=k)
                cur.enabled = True
                if self.selected_cap_type == "xp":
                    cur.cap_type = "xp"
                    cur.phase3_use_xp = True
                    cur.loot_cap = b_def.default_cap
                else:
                    cur.cap_type = "loot"
                    cur.phase3_use_xp = False
                    if self.selected_cap in b_def.allowed_caps:
                        cur.loot_cap = self.selected_cap
                    else:
                        cur.loot_cap = min(b_def.allowed_caps, key=lambda c: abs(c - self.selected_cap))
                cfg_map[k] = cur

            raw_dict = {
                k: {
                    "enabled": v.enabled,
                    "cap_type": v.cap_type,
                    "loot_cap": v.loot_cap,
                    "phase1_cap": v.phase1_cap,
                    "phase3_cap": v.phase3_cap,
                    "phase3_use_xp": v.phase3_use_xp,
                    "preset_name": v.preset_name,
                }
                for k, v in cfg_map.items()
            }
            save_boss_config(conn, did, raw_dict)

        cap_desc = "XP Cap Mode" if self.selected_cap_type == "xp" else f"{self.selected_cap:,}"
        embed = discord.Embed(
            title="✅ All 8 Heralds Added to Fleet Queue",
            description=(
                f"**Configured Damage Cap**: `{cap_desc}`\n"
                f"**Active Targets Added**: All 8 Heralds enrolled.\n\n"
                f"📬 **Posting 8 individual loadout selection messages below...**\n"
                f"*Use the dropdown on each message to assign custom presets for each Herald.*"
            ),
            color=discord.Color.green(),
        )
        embed.set_footer(text="The Casual AHAB • Boss Fleet Operations")
        await interaction.edit_original_response(embed=embed, view=None)

        if isinstance(interaction.channel, (discord.Thread, discord.TextChannel)):
            await _post_group_preset_pickers(
                interaction.channel,
                cfg_map,
                presets,
                self.db_path,
                self.logger,
                did,
                group="heralds",
            )

    async def _on_disable(self, interaction: discord.Interaction) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer()

        with get_db_connection(self.db_path) as conn:
            did = get_target_account_id(conn, interaction)
            cfg_map = get_boss_config(conn, did)
            for k in ALL_HERALDS_KEYS:
                if k in cfg_map:
                    cfg_map[k].enabled = False

            raw_dict = {
                k: {
                    "enabled": v.enabled,
                    "cap_type": v.cap_type,
                    "loot_cap": v.loot_cap,
                    "phase1_cap": v.phase1_cap,
                    "phase3_cap": v.phase3_cap,
                    "phase3_use_xp": v.phase3_use_xp,
                    "preset_name": v.preset_name,
                }
                for k, v in cfg_map.items()
            }
            save_boss_config(conn, did, raw_dict)

        embed = discord.Embed(
            title="❌ All 8 Heralds Disabled",
            description="All 8 Olympus Heralds have been unselected and **DISABLED** from your hunting queue.",
            color=discord.Color.red(),
        )
        embed.set_footer(text="The Casual AHAB • Boss Fleet Operations")
        await interaction.edit_original_response(embed=embed, view=None)

        if isinstance(interaction.channel, (discord.Thread, discord.TextChannel)):
            await cleanup_preset_picker_messages(interaction.channel, self.logger)
            asyncio.create_task(refresh_thread_cabin_views(interaction.channel, self.db_path, self.logger, did))


class BulkGodPhase1Dropdown(discord.ui.Select):
    """Dropdown for bulk Phase 1 selection across all 8 Gods."""

    def __init__(self):
        options = [
            discord.SelectOption(
                label="Phase 1: Skip (0 Damage)",
                value="0",
                description="Skip Phase 1 (Phase 3 still gives full loot)",
                emoji="⏭️",
                default=True,
            ),
            discord.SelectOption(
                label="Phase 1: 2B Cap (Hermes: 1B)",
                value="2000000000",
                description="Cap Phase 1 attacks at 2B (2,000,000,000)",
                emoji="🎯",
            ),
            discord.SelectOption(
                label="Phase 1: 4B Cap (Hermes: 2B)",
                value="4000000000",
                description="Cap Phase 1 attacks at 4B (4,000,000,000)",
                emoji="🎯",
            ),
            discord.SelectOption(
                label="Phase 1: 8B Cap (Hermes: 5B)",
                value="8000000000",
                description="Cap Phase 1 attacks at 8B (8,000,000,000)",
                emoji="🎯",
            ),
            discord.SelectOption(
                label="Phase 1: XP Cap Mode",
                value="xp",
                description="Hit remaining damage to reach XP Cap in Phase 1",
                emoji="⭐",
            ),
        ]
        super().__init__(
            placeholder="Select Phase 1 Cap for all 8 Gods...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
            custom_id="bulk_god_phase1_dropdown",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view: BulkGodCapConfigView = self.view  # type: ignore
        val = self.values[0]
        view.selected_phase1 = 0 if val == "0" else (val if val == "xp" else int(val))
        for opt in self.options:
            opt.default = (opt.value == val)
        await interaction.response.defer()


class BulkGodPhase3Dropdown(discord.ui.Select):
    """Dropdown for bulk Phase 3 selection across all 8 Gods."""

    def __init__(self):
        options = [
            discord.SelectOption(
                label="Phase 3: 2B Cap (Hermes: 1B)",
                value="2000000000",
                description="Cap Phase 3 attacks at 2B (2,000,000,000)",
                emoji="🎯",
                default=True,
            ),
            discord.SelectOption(
                label="Phase 3: 4B Cap (Hermes: 2B)",
                value="4000000000",
                description="Cap Phase 3 attacks at 4B (4,000,000,000)",
                emoji="🎯",
            ),
            discord.SelectOption(
                label="Phase 3: 8B Cap (Hermes: 5B)",
                value="8000000000",
                description="Cap Phase 3 attacks at 8B (8,000,000,000)",
                emoji="🎯",
            ),
            discord.SelectOption(
                label="Phase 3: XP Cap Mode (Remaining)",
                value="xp",
                description="Hit only damage remaining to reach XP Cap in Phase 3",
                emoji="⭐",
            ),
        ]
        super().__init__(
            placeholder="Select Phase 3 Cap for all 8 Gods...",
            min_values=1,
            max_values=1,
            options=options,
            row=1,
            custom_id="bulk_god_phase3_dropdown",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view: BulkGodCapConfigView = self.view  # type: ignore
        val = self.values[0]
        if val == "xp":
            view.selected_phase3 = 0
            view.selected_phase3_xp = True
        else:
            view.selected_phase3 = int(val)
            view.selected_phase3_xp = False
        for opt in self.options:
            opt.default = (opt.value == val)
        await interaction.response.defer()


class BulkGodCapConfigView(discord.ui.View):
    """View to bulk configure all 8 Olympus Gods at once."""

    def __init__(self, db_path: str, logger: logging.Logger, presets: Dict[str, EquipmentPreset]):
        super().__init__(timeout=180)
        self.db_path = db_path
        self.logger = logger
        self.presets = presets
        self.selected_phase1 = 0
        self.selected_phase3 = 2_000_000_000
        self.selected_phase3_xp = False

        self.add_item(BulkGodPhase1Dropdown())
        self.add_item(BulkGodPhase3Dropdown())

        btn_confirm = discord.ui.Button(
            label="Confirm & Add All 8 Gods",
            style=discord.ButtonStyle.success,
            emoji="✅",
            row=2,
            custom_id="btn_confirm_all_gods",
        )
        btn_confirm.callback = self._on_confirm
        self.add_item(btn_confirm)

        btn_disable = discord.ui.Button(
            label="Unselect / Disable All Gods",
            style=discord.ButtonStyle.danger,
            emoji="❌",
            row=2,
            custom_id="btn_disable_all_gods",
        )
        btn_disable.callback = self._on_disable
        self.add_item(btn_disable)

        btn_cancel = discord.ui.Button(
            label="Cancel",
            style=discord.ButtonStyle.secondary,
            emoji="🔙",
            row=2,
            custom_id="btn_cancel_bulk_gods",
        )
        btn_cancel.callback = self._on_cancel
        self.add_item(btn_cancel)

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        if interaction.response.is_done():
            return
        await interaction.response.edit_message(
            content="🚫 All Olympus Gods configuration cancelled. No changes made.",
            embed=None,
            view=None,
        )

    async def _on_confirm(self, interaction: discord.Interaction) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer()

        with get_db_connection(self.db_path) as conn:
            did = get_target_account_id(conn, interaction)
            cfg_map = get_boss_config(conn, did)
            presets = get_presets(conn, did)

            for k in ALL_GODS_KEYS:
                b_def = BOSS_CATALOG[k]
                cur = cfg_map.get(k) or PlayerBossConfig(boss_key=k)
                cur.enabled = True

                # Phase 1
                if self.selected_phase1 == 0:
                    cur.phase1_cap = 0
                elif self.selected_phase1 == "xp":
                    cur.phase1_cap = "xp"
                else:
                    target_p1 = int(self.selected_phase1)
                    cur.phase1_cap = min(target_p1, 5_000_000_000) if b_def.is_hermes_domain else target_p1

                # Phase 3
                if self.selected_phase3_xp:
                    cur.phase3_cap = 0
                    cur.phase3_use_xp = True
                    cur.cap_type = "xp"
                else:
                    cur.phase3_use_xp = False
                    cur.cap_type = "loot"
                    target_p3 = int(self.selected_phase3)
                    cur.phase3_cap = min(target_p3, 5_000_000_000) if b_def.is_hermes_domain else target_p3

                cfg_map[k] = cur

            raw_dict = {
                k: {
                    "enabled": v.enabled,
                    "cap_type": v.cap_type,
                    "loot_cap": v.loot_cap,
                    "phase1_cap": v.phase1_cap,
                    "phase3_cap": v.phase3_cap,
                    "phase3_use_xp": v.phase3_use_xp,
                    "preset_name": v.preset_name,
                }
                for k, v in cfg_map.items()
            }
            save_boss_config(conn, did, raw_dict)

        p1_desc = "XP Cap Mode" if (self.selected_phase1 == "xp" or str(self.selected_phase1).lower() == "xp") else ("Skip (0)" if self.selected_phase1 in (0, "0", None) else f"{int(self.selected_phase1):,}")
        p3_desc = "XP Cap Mode" if self.selected_phase3_xp else f"{self.selected_phase3:,}"

        embed = discord.Embed(
            title="✅ All 8 Olympus Gods Added to Fleet Queue",
            description=(
                f"**Phase 1 Cap**: `{p1_desc}`\n"
                f"**Phase 3 Cap**: `{p3_desc}`\n"
                f"**Active Targets Added**: All 8 Gods enrolled.\n\n"
                f"📬 **Posting 8 individual loadout selection messages below...**\n"
                f"*Use the dropdown on each message to assign custom presets for each God.*"
            ),
            color=discord.Color.green(),
        )
        embed.set_footer(text="The Casual AHAB • Boss Fleet Operations")
        await interaction.edit_original_response(embed=embed, view=None)

        if isinstance(interaction.channel, (discord.Thread, discord.TextChannel)):
            await _post_group_preset_pickers(
                interaction.channel,
                cfg_map,
                presets,
                self.db_path,
                self.logger,
                did,
                group="gods",
            )

    async def _on_disable(self, interaction: discord.Interaction) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer()

        with get_db_connection(self.db_path) as conn:
            did = get_target_account_id(conn, interaction)
            cfg_map = get_boss_config(conn, did)
            for k in ALL_GODS_KEYS:
                if k in cfg_map:
                    cfg_map[k].enabled = False

            raw_dict = {
                k: {
                    "enabled": v.enabled,
                    "cap_type": v.cap_type,
                    "loot_cap": v.loot_cap,
                    "phase1_cap": v.phase1_cap,
                    "phase3_cap": v.phase3_cap,
                    "phase3_use_xp": v.phase3_use_xp,
                    "preset_name": v.preset_name,
                }
                for k, v in cfg_map.items()
            }
            save_boss_config(conn, did, raw_dict)

        embed = discord.Embed(
            title="❌ All 8 Olympus Gods Disabled",
            description="All 8 Olympus Gods have been unselected and **DISABLED** from your hunting queue.",
            color=discord.Color.red(),
        )
        embed.set_footer(text="The Casual AHAB • Boss Fleet Operations")
        await interaction.edit_original_response(embed=embed, view=None)

        if isinstance(interaction.channel, (discord.Thread, discord.TextChannel)):
            await cleanup_preset_picker_messages(interaction.channel, self.logger)
            asyncio.create_task(refresh_thread_cabin_views(interaction.channel, self.db_path, self.logger, did))


class BossSelectDropdown(discord.ui.Select):
    """Dropdown for selecting bosses to configure."""

    def __init__(self):
        options = [
            discord.SelectOption(
                label="🌟 All Heralds (8 Heralds)",
                value="all_heralds",
                description="Bulk configure all 8 Heralds with the same damage cap",
                emoji="🌟",
            ),
            discord.SelectOption(
                label="⚡ All Gods (8 Olympus Gods)",
                value="all_gods",
                description="Bulk configure all 8 Olympus Gods with the same damage caps",
                emoji="⚡",
            ),
            discord.SelectOption(
                label="3 Generals",
                value="generals",
                description="Skarn, Vessir, Hrazz • 1B, 3B or XP Cap",
                emoji="⚔️",
            ),
            discord.SelectOption(
                label="Baron Drakzareth",
                value="baron_drakzareth",
                description="1B, 3B or XP Cap",
                emoji="🦎",
            ),
            discord.SelectOption(
                label="Oceanus [Water 🌊]",
                value="oceanus",
                description="300M, 2B, 3B, 6B or XP Cap",
                emoji="🌊",
            ),
            discord.SelectOption(
                label="Old Poseidon (3B Only) [Water 🌊]",
                value="old_poseidon",
                description="3B Only or XP Cap",
                emoji="🔱",
            ),
            discord.SelectOption(
                label="Pan (Herald of Hermes) [Wind 🌪️]",
                value="herald_pan",
                description="100M, 2B, 3B, 5B or XP Cap",
                emoji="🪈",
            ),
            discord.SelectOption(
                label="Hermes (Olympus God) [Wind 🌪️]",
                value="god_hermes",
                description="1B, 2B, 5B or XP Cap • Phases 1, 2, 3",
                emoji="⚡",
            ),
            discord.SelectOption(
                label="Orion (Herald of Artemis) [Nature 🏹]",
                value="herald_orion",
                description="500M, 1B, 2B, 3B, 5B or XP Cap",
                emoji="🏹",
            ),
            discord.SelectOption(
                label="Artemis (Olympus God) [Nature 🏹]",
                value="god_artemis",
                description="2B, 4B, 8B or XP Cap • Phases 1, 2, 3",
                emoji="🌙",
            ),
            discord.SelectOption(
                label="Triton (Herald of Poseidon) [Water 🌊]",
                value="herald_triton",
                description="500M, 1B, 2B, 3B, 5B or XP Cap",
                emoji="🌊",
            ),
            discord.SelectOption(
                label="Poseidon (Olympus God) [Water 🌊]",
                value="god_poseidon",
                description="2B, 4B, 8B or XP Cap • Phases 1, 2, 3",
                emoji="🔱",
            ),
            discord.SelectOption(
                label="Deimos (Herald of Ares) [Fire 🔥]",
                value="herald_deimos",
                description="500M, 1B, 2B, 3B, 5B or XP Cap",
                emoji="⚔️",
            ),
            discord.SelectOption(
                label="Ares (Olympus God) [Fire 🔥]",
                value="god_ares",
                description="2B, 4B, 8B or XP Cap • Phases 1, 2, 3",
                emoji="🩸",
            ),
            discord.SelectOption(
                label="Asclepius (Herald of Apollo) [Light ☀️]",
                value="herald_asclepius",
                description="500M, 1B, 2B, 3B, 5B or XP Cap",
                emoji="⚕️",
            ),
            discord.SelectOption(
                label="Apollo (Olympus God) [Light ☀️]",
                value="god_apollo",
                description="2B, 4B, 8B or XP Cap • Phases 1, 2, 3",
                emoji="☀️",
            ),
            discord.SelectOption(
                label="Nike (Herald of Athena) [Void 🌌]",
                value="herald_nike",
                description="500M, 1B, 2B, 3B, 5B or XP Cap",
                emoji="🛡️",
            ),
            discord.SelectOption(
                label="Athena (Olympus God) [Void 🌌]",
                value="god_athena",
                description="2B, 4B, 8B or XP Cap • Phases 1, 2, 3",
                emoji="🦉",
            ),
            discord.SelectOption(
                label="Nemesis (Herald of Hera) [Nature 🌿]",
                value="herald_nemesis",
                description="500M, 1B, 2B, 3B, 5B or XP Cap",
                emoji="⚖️",
            ),
            discord.SelectOption(
                label="Hera (Olympus God) [Nature 🌿]",
                value="god_hera",
                description="2B, 4B, 8B or XP Cap • Phases 1, 2, 3",
                emoji="👑",
            ),
            discord.SelectOption(
                label="Aeolus (Herald of Zeus) [Thunder ⚡]",
                value="herald_aeolus",
                description="500M, 1B, 2B, 3B, 5B or XP Cap",
                emoji="🌪️",
            ),
            discord.SelectOption(
                label="Zeus (Olympus God) [Thunder ⚡]",
                value="god_zeus",
                description="2B, 4B, 8B or XP Cap • Phases 1, 2, 3",
                emoji="⚡",
            ),
        ]
        super().__init__(
            placeholder="Select a boss to configure caps and loadouts...",
            min_values=1,
            max_values=1,
            options=options,
            custom_id="boss_select_dropdown",
            row=2,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        boss_key = self.values[0]
        view: BossDashboardView = self.view  # type: ignore

        if boss_key == "all_heralds":
            with get_db_connection(view.db_path) as conn:
                did = get_target_account_id(conn, interaction)
                presets = get_presets(conn, did)
            bulk_view = BulkHeraldCapConfigView(view.db_path, view.logger, presets)
            embed = discord.Embed(
                title="🌟 Bulk Configure: All 8 Heralds",
                description=(
                    "Configure the damage cap for **all 8 Olympus Heralds** simultaneously.\n\n"
                    "**Included Heralds**:\n"
                    "• Pan (Herald of Hermes) [Wind 🌪️]\n"
                    "• Orion (Herald of Artemis) [Nature 🏹]\n"
                    "• Triton (Herald of Poseidon) [Water 🌊]\n"
                    "• Deimos (Herald of Ares) [Fire 🔥]\n"
                    "• Asclepius (Herald of Apollo) [Light ☀️]\n"
                    "• Nike (Herald of Athena) [Void 🌌]\n"
                    "• Nemesis (Herald of Hera) [Nature 🌿]\n"
                    "• Aeolus (Herald of Zeus) [Thunder ⚡]\n\n"
                    "**Instructions**:\n"
                    "1. Select your target damage cap from the dropdown below.\n"
                    "2. Click **`Confirm & Add All 8 Heralds`** to enroll all 8.\n"
                    "3. Separate messages will be posted below to let you assign specific presets for each boss!"
                ),
                color=0x2b5278,
            )
            embed.set_footer(text="The Casual AHAB • Boss Fleet Operations")
            await interaction.response.send_message(embed=embed, view=bulk_view, ephemeral=True)
            return

        if boss_key == "all_gods":
            with get_db_connection(view.db_path) as conn:
                did = get_target_account_id(conn, interaction)
                presets = get_presets(conn, did)
            bulk_view = BulkGodCapConfigView(view.db_path, view.logger, presets)
            embed = discord.Embed(
                title="⚡ Bulk Configure: All 8 Olympus Gods",
                description=(
                    "Configure Phase 1 and Phase 3 damage caps for **all 8 Olympus Gods** simultaneously.\n\n"
                    "**Included Gods**:\n"
                    "• Hermes (Olympus God) [Wind 🌪️]\n"
                    "• Artemis (Olympus God) [Nature 🏹]\n"
                    "• Poseidon (Olympus God) [Water 🌊]\n"
                    "• Ares (Olympus God) [Fire 🔥]\n"
                    "• Apollo (Olympus God) [Light ☀️]\n"
                    "• Athena (Olympus God) [Void 🌌]\n"
                    "• Hera (Olympus God) [Nature 🌿]\n"
                    "• Zeus (Olympus God) [Thunder ⚡]\n\n"
                    "**Instructions**:\n"
                    "1. Select your Phase 1 and Phase 3 caps from the dropdowns below.\n"
                    "2. Click **`Confirm & Add All 8 Gods`** to enroll all 8.\n"
                    "3. Separate messages will be posted below to let you assign specific presets for each god!"
                ),
                color=0x2b5278,
            )
            embed.set_footer(text="The Casual AHAB • Boss Fleet Operations")
            await interaction.response.send_message(embed=embed, view=bulk_view, ephemeral=True)
            return

        boss_def = BOSS_CATALOG[boss_key]

        with get_db_connection(view.db_path) as conn:
            did = get_target_account_id(conn, interaction)
            cfg_map = get_boss_config(conn, did)
            presets = get_presets(conn, did)

        sched = getattr(view, "scheduler", None)
        if not sched and hasattr(interaction.client, "boss_farming_cog"):
            sched = getattr(interaction.client.boss_farming_cog, "scheduler", None)

        existing_cfg = cfg_map.get(boss_key)
        config_view = BossCapConfigView(
            boss_key,
            view.db_path,
            view.logger,
            presets=presets,
            existing_cfg=existing_cfg,
            scheduler=sched,
        )

        status_text = "🟢 Enabled" if (existing_cfg and existing_cfg.enabled) else "⚪ Disabled"
        current_cap_desc = "None"
        if existing_cfg and existing_cfg.enabled:
            if boss_def.has_phases:
                if str(existing_cfg.phase1_cap).lower() == "xp":
                    p1_str = "XP Cap"
                elif existing_cfg.phase1_cap in (0, "0", None):
                    p1_str = "Skip (0)"
                else:
                    p1_str = f"{int(existing_cfg.phase1_cap):,}"
                p3_str = "XP Cap" if existing_cfg.phase3_use_xp else f"{existing_cfg.phase3_cap:,}"
                current_cap_desc = f"P1: `{p1_str}` | P3: `{p3_str}`"
            else:
                current_cap_desc = "XP Cap Mode" if existing_cfg.cap_type == "xp" else f"{existing_cfg.loot_cap:,}"

        assigned_preset = existing_cfg.preset_name if (existing_cfg and existing_cfg.preset_name) else "Select a Preset"

        desc = (
            f"**Category**: `{boss_def.category.value.upper()}`\n"
            f"**Current Status**: {status_text}\n"
            f"**Current Cap**: `{current_cap_desc}`\n"
            f"**Assigned Loadout**: `{assigned_preset}`\n\n"
            f"**Instructions**:\n"
            f"1. Select your desired damage cap from the dropdown below.\n"
            f"2. Choose a loadout preset from your saved presets (Required — bosses without an assigned preset will not be hit).\n"
            f"3. Click **`Confirm & Save Target`** to activate, or **`Unselect / Disable Boss`** to remove."
        )

        if boss_def.has_phases:
            desc += "\n\n> ℹ️ **Note**: Phase 1 and Phase 3 damage are tracked and counted separately, NOT as a combined total."

        embed = discord.Embed(
            title=f"🎯 Configure Target: {boss_def.display_name}",
            description=desc,
            color=0x2b5278,
        )
        if boss_def.is_old_poseidon:
            embed.set_footer(text="Old Poseidon is separate from Olympus Gods. Cap: 3B Only or XP Cap.")
        elif boss_def.has_phases:
            embed.set_footer(text="Multi-phase God: Phase 1 (PvE) -> Phase 2 (PvP Duel) -> Phase 3 (PvE).")
        else:
            embed.set_footer(text="The Casual AHAB • Boss Fleet Operations")

        await interaction.response.send_message(embed=embed, view=config_view, ephemeral=True)


class ForceReauthView(discord.ui.View):
    """View offering a button to open CredentialsModal."""

    def __init__(self, db_path: str, logger: logging.Logger, label: str = "Update Session Cookies"):
        super().__init__(timeout=180)
        self.db_path = db_path
        self.logger = logger
        btn = discord.ui.Button(label=label, style=discord.ButtonStyle.primary, emoji="🔐")
        btn.callback = self._on_click
        self.add_item(btn)

    async def _on_click(self, interaction: discord.Interaction) -> None:
        modal = CredentialsModal(self.db_path, self.logger)
        await interaction.response.send_modal(modal)


class BossDashboardView(discord.ui.View):
    """Button-driven interactive dashboard for Voyagers in their private thread."""

    def __init__(
        self,
        db_path: str,
        logger: logging.Logger,
        scheduler: Optional[BossFarmScheduler] = None,
        auto_loot_enabled: bool = True,
    ):
        super().__init__(timeout=None)
        self.db_path = db_path
        self.logger = logger
        self.scheduler = scheduler
        self.add_item(BossSelectDropdown())
        self.btn_toggle_autoloot.label = "Auto-Loot: ON" if auto_loot_enabled else "Auto-Loot: OFF"
        self.btn_toggle_autoloot.style = discord.ButtonStyle.success if auto_loot_enabled else discord.ButtonStyle.secondary

    @discord.ui.button(label="Snapshot Presets", style=discord.ButtonStyle.success, emoji="⚔️", custom_id="boss_farm_snapshot", row=0)
    async def btn_snapshot(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        with get_db_connection(self.db_path) as conn:
            did = get_target_account_id(conn, interaction)
            acc = get_player_account(conn, did)

        if not acc:
            await interaction.followup.send("❌ Please register your account first before snapshotting presets!", ephemeral=True)
            return

        client = VeyraClient(logger=self.logger)
        authenticated = False
        if acc.get("auth_type") == "cookies" and acc.get("cookies"):
            client.set_cookies(acc["cookies"])
            authenticated = await client.verify_session()
        if not authenticated and acc.get("username") and acc.get("password"):
            authenticated = await client.authenticate_with_credentials(acc["username"], acc["password"])
        if not authenticated and acc.get("cookies"):
            client.set_cookies(acc["cookies"])
            authenticated = await client.verify_session()
        if not authenticated:
            await interaction.followup.send("❌ Authentication failed. Please re-register your credentials.", ephemeral=True)
            return

        try:
            gear_sets = await client.fetch_quick_sets()
        except Exception as e:
            self.logger.warning("Error fetching Quick Sets for player %s: %s", did, e)
            gear_sets = []

        if not gear_sets:
            await interaction.followup.send(
                "❌ **Snapshot Failed (0 Quick Sets detected)**:\n"
                "Could not detect your in-game Quick Sets (⚔️) on DemonicScans.\n"
                "Your previous presets were **NOT** changed. Please verify your connection or re-register.",
                ephemeral=True,
            )
            return

        with get_db_connection(self.db_path) as conn:
            save_quick_sets_for_player(conn, did, gear_sets)
            kept_bosses, cleared_bosses = reconcile_boss_configs_after_snapshot(conn, did, gear_sets)
            cleared_df = 0
            try:
                from dungeon_farming.repository import reconcile_dungeon_configs_after_snapshot
                cleared_df = reconcile_dungeon_configs_after_snapshot(conn, did, gear_sets)
            except Exception:
                pass
            presets = get_presets(conn, did)

        lines = [f"• **Set {s['set_number']}**: `{s['display_name']}`" for s in gear_sets]
        note_parts = []
        if cleared_bosses:
            note_parts.append(f"Disabled `{len(cleared_bosses)}` boss target(s) whose old presets were removed.")
        elif kept_bosses:
            note_parts.append(f"Preserved all `{kept_bosses}` active boss target(s) whose presets still exist.")
        if cleared_df:
            note_parts.append(f"Cleared `{cleared_df}` Dungeon target(s) whose old presets were removed.")

        embed = discord.Embed(
            title="⚔️ In-Game Quick Sets Successfully Snapshotted!",
            description=(
                "The following Quick Sets were copied from your DemonicScans account:\n\n"
                + "\n".join(lines)
                + "\n\n📌 **Status**: "
                + (" ".join(note_parts) if note_parts else "Your presets are synced and ready to assign below!")
            ),
            color=discord.Color.green(),
        )
        embed.set_footer(text="The Casual AHAB • Loadout Vault")

        mgmt_view = PresetManagementView(self.db_path, self.logger, did, presets)
        await interaction.followup.send(embed=embed, view=mgmt_view, ephemeral=True)

        if isinstance(interaction.channel, (discord.Thread, discord.TextChannel)):
            asyncio.create_task(refresh_thread_cabin_views(interaction.channel, self.db_path, self.logger, did))

    @discord.ui.button(label="View Active Setup", style=discord.ButtonStyle.secondary, emoji="📊", custom_id="boss_farm_status", row=1)
    async def btn_status(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)

        with get_db_connection(self.db_path) as conn:
            did = get_target_account_id(conn, interaction)
            cfg_map = get_boss_config(conn, did)
            presets = get_presets(conn, did)
            default_p = get_default_preset(conn, did)
            default_name = default_p.preset_name if default_p else None

        enabled_bosses = [b for b in cfg_map.values() if b.enabled]
        lines = []
        for b_cfg in enabled_bosses:
            if b_cfg.boss_key == "generals":
                continue
            b_def = BOSS_CATALOG.get(b_cfg.boss_key)
            first_name = BOSS_FIRST_NAMES.get(b_cfg.boss_key, b_cfg.boss_key)
            if b_cfg.preset_name and b_cfg.preset_name in presets:
                preset_str = f"`{b_cfg.preset_name}`"
            else:
                preset_str = "`⚠️ No Preset (Skipped)`"
            if b_def and b_def.has_phases:
                if str(b_cfg.phase1_cap).lower() == "xp":
                    p1 = "XP Cap"
                elif b_cfg.phase1_cap in (0, "0", None):
                    p1 = "Skip (0)"
                else:
                    p1 = f"{int(b_cfg.phase1_cap):,}"
                p3 = "XP Cap" if b_cfg.phase3_use_xp else f"{b_cfg.phase3_cap:,}"
                cap_str = f"P1: {p1} | P3: {p3}"
            else:
                cap_str = "XP Cap" if b_cfg.cap_type == "xp" else f"{b_cfg.loot_cap:,}"
            lines.append(f"• **{first_name}** — Cap: `{cap_str}` | Preset: {preset_str}")

        embed = discord.Embed(
            title="⚔️ Selected / Enabled Boss Targets & Caps",
            color=0x2b5278,
        )
        if not lines:
            embed.description = "*No boss targets currently enabled. Use the dropdown below to select targets and configure caps.*"
        else:
            embed.description = "\n".join(lines)

        embed.set_footer(text="The Casual AHAB • Harbor Master of Veyra")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @discord.ui.button(
        label="Re-hit Targets (Retry)",
        style=discord.ButtonStyle.secondary,
        emoji="🔁",
        custom_id="boss_farm_rehit_targets",
        row=1,
    )
    async def btn_rehit_targets(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        scheduler = self.scheduler
        if not scheduler:
            cog = interaction.client.get_cog("BossFarmingCog")
            if cog:
                scheduler = getattr(cog, "scheduler", None)

        if not scheduler:
            await interaction.followup.send(
                "❌ Boss Farming Scheduler is currently unavailable. Please try again shortly.",
                ephemeral=True,
            )
            return

        with get_db_connection(self.db_path) as conn:
            did = get_target_account_id(conn, interaction)

        tid = str(interaction.channel_id) if interaction.channel else None
        ok, msg = await scheduler.retry_player_active_targets(did, tid)
        await interaction.followup.send(msg, ephemeral=True)

    @discord.ui.button(
        label="Auto-Loot: ON",
        style=discord.ButtonStyle.success,
        emoji="🎁",
        custom_id="boss_farm_toggle_autoloot",
        row=1,
    )
    async def btn_toggle_autoloot(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        with get_db_connection(self.db_path) as conn:
            did = get_target_account_id(conn, interaction)
            current = get_player_auto_loot_enabled(conn, did)
            new_state = set_player_auto_loot_enabled(conn, did, not current)

        status_label = "🟢 ENABLED" if new_state else "🔴 DISABLED"
        detail = (
            "When stamina reaches `0` during boss combat, Ishmael will scan eligible waves and loot dead mobs if they are enough to level you up before popping potions."
            if new_state
            else "Auto-Loot is paused for your account — Ishmael will use stamina potions directly without claiming dead mobs."
        )
        await interaction.followup.send(f"🎁 **Auto-Loot Level-Up: {status_label}**\n{detail}", ephemeral=True)
        if isinstance(interaction.channel, (discord.Thread, discord.TextChannel)):
            asyncio.create_task(refresh_thread_cabin_views(interaction.channel, self.db_path, self.logger, did))

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        """Handles unexpected interaction errors so Discord never times out silently."""
        self.logger.exception("Error in BossDashboardView for item %s: %s", getattr(item, "custom_id", item), error)
        try:
            msg = f"❌ An unexpected error occurred: `{error}`"
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except Exception:
            pass


RADAR_CATEGORIES = [
    {
        "name": "🏰 Gate 3 Wave 8 • Tyrant & Sunfang Generals",
        "gate": 3, "wave": 8,
        "bosses": [
            {"short": "Drakzareth", "boss_key": "baron_drakzareth", "match": lambda n: "drakzareth" in n or "baron" in n or "tyrant" in n},
            {"short": "Skarn", "boss_key": "general_skarn", "match": lambda n: "skarn" in n},
            {"short": "Vessir", "boss_key": "general_vessir", "match": lambda n: "vessir" in n},
            {"short": "Hrazz", "boss_key": "general_hrazz", "match": lambda n: "hrazz" in n},
        ]
    },
    {
        "name": "🌊 Gate 5 Wave 9 • Primordial Water Titans",
        "gate": 5, "wave": 9,
        "bosses": [
            {"short": "Oceanus", "boss_key": "oceanus", "match": lambda n: "oceanus" in n},
            {"short": "Old Poseidon", "boss_key": "old_poseidon", "match": lambda n: "sea emperor" in n or ("poseidon" in n and "sovereign" not in n)},
        ]
    },
    {
        "name": "🌪️ Wind Domain (Wave 10)",
        "gate": 5, "wave": 10,
        "bosses": [
            {"short": "Pan", "boss_key": "herald_pan", "match": lambda n: "pan" in n},
            {"short": "Hermes", "boss_key": "god_hermes", "is_god": True, "match": lambda n: "hermes" in n and "pan" not in n},
        ]
    },
    {
        "name": "🏹 Nature Domain (Wave 11)",
        "gate": 5, "wave": 11,
        "bosses": [
            {"short": "Orion", "boss_key": "herald_orion", "match": lambda n: "orion" in n},
            {"short": "Artemis", "boss_key": "god_artemis", "is_god": True, "match": lambda n: "artemis" in n and "orion" not in n},
        ]
    },
    {
        "name": "🌊 Water Domain (Wave 12)",
        "gate": 5, "wave": 12,
        "bosses": [
            {"short": "Triton", "boss_key": "herald_triton", "match": lambda n: "triton" in n},
            {"short": "Poseidon", "boss_key": "god_poseidon", "is_god": True, "match": lambda n: "poseidon" in n and "triton" not in n},
        ]
    },
    {
        "name": "🔥 Fire Domain (Wave 13)",
        "gate": 5, "wave": 13,
        "bosses": [
            {"short": "Deimos", "boss_key": "herald_deimos", "match": lambda n: "deimos" in n},
            {"short": "Ares", "boss_key": "god_ares", "is_god": True, "match": lambda n: "ares" in n and "deimos" not in n},
        ]
    },
    {
        "name": "☀️ Light Domain (Wave 14)",
        "gate": 5, "wave": 14,
        "bosses": [
            {"short": "Asclepius", "boss_key": "herald_asclepius", "match": lambda n: "asclepius" in n},
            {"short": "Apollo", "boss_key": "god_apollo", "is_god": True, "match": lambda n: "apollo" in n and "asclepius" not in n},
        ]
    },
    {
        "name": "🌌 Void Domain (Wave 15)",
        "gate": 5, "wave": 15,
        "bosses": [
            {"short": "Nike", "boss_key": "herald_nike", "match": lambda n: "nike" in n},
            {"short": "Athena", "boss_key": "god_athena", "is_god": True, "match": lambda n: "athena" in n and "nike" not in n},
        ]
    },
    {
        "name": "🌿 Nature & Retribution Domain (Wave 16)",
        "gate": 5, "wave": 16,
        "bosses": [
            {"short": "Nemesis", "boss_key": "herald_nemesis", "match": lambda n: "nemesis" in n},
            {"short": "Hera", "boss_key": "god_hera", "is_god": True, "match": lambda n: "hera" in n and "nemesis" not in n},
        ]
    },
    {
        "name": "⚡ Thunder Domain (Wave 17)",
        "gate": 5, "wave": 17,
        "bosses": [
            {"short": "Aeolus", "boss_key": "herald_aeolus", "match": lambda n: "aeolus" in n},
            {"short": "Zeus", "boss_key": "god_zeus", "is_god": True, "match": lambda n: "zeus" in n and "aeolus" not in n},
        ]
    },
]


_RADAR_WAVE_FALLBACK: Dict[Tuple[int, int], str] = {}
_LAST_KNOWN_SPAWNS: Dict[str, int] = {}


async def build_boss_radar_embed(
    db_path: str,
    logger: logging.Logger,
    client: Optional[VeyraClient] = None,
) -> Tuple[discord.Embed, Optional[discord.ui.View], List[int], bool, Dict[str, Dict[str, Any]]]:
    """Builds the structured World Boss Radar embed showing active bosses, relative timers, and battle portals."""
    if client is None:
        client = VeyraClient(logger=logger)

    has_client_cookies = bool("demon" in client.session.cookies or "demontemp" in client.session.cookies)
    if not has_client_cookies:
        with get_db_connection(db_path) as conn:
            enrolled = get_all_enrolled_players(conn)
            for p in enrolled:
                acc = get_player_account(conn, p["discord_id"])
                if acc and acc.get("cookies"):
                    client.set_cookies(acc["cookies"])
                    has_client_cookies = True
                    break
        if not has_client_cookies:
            import os
            env_demon = os.getenv("COOKIE_DEMON")
            env_temp = os.getenv("COOKIE_DEMONTEMP")
            if env_demon and env_temp:
                env_cookies = {"demon": env_demon, "demontemp": env_temp}
                cf = os.getenv("COOKIE_CF_CLEARANCE")
                if cf:
                    env_cookies["cf_clearance"] = cf
                client.set_cookies(env_cookies)
                has_client_cookies = True

    import os
    cf_env = os.getenv("COOKIE_CF_CLEARANCE")
    if cf_env and "cf_clearance" not in client.session.cookies:
        client.session.cookies.set("cf_clearance", cf_env, domain="demonicscans.org")

    loop = asyncio.get_running_loop()
    now = int(time.time())

    # Cache fetched wave pages to minimize requests
    wave_cache: Dict[Any, str] = {}
    live_bosses: Dict[str, Dict[str, Any]] = {}

    wave_sem = asyncio.Semaphore(5)

    async def get_wave_html(gate: int, wave: int) -> str:
        key = (gate, wave)
        if key not in wave_cache:
            url = f"https://demonicscans.org/active_wave.php?gate={gate}&wave={wave}"
            async with wave_sem:
                for attempt in range(3):
                    try:
                        resp = await loop.run_in_executor(None, lambda u=url: client.session.get(u, timeout=10))
                        if resp.status_code == 403:
                            cf_ray = resp.headers.get("cf-ray", "")
                            logger.warning(
                                "HTTP 403 Cloudflare WAF block fetching wave gate=%s wave=%s (CF-Ray: %s).",
                                gate, wave, cf_ray or "N/A"
                            )
                            break
                        elif resp.status_code != 200:
                            logger.warning("HTTP %d fetching wave gate=%s wave=%s (attempt %d/3)", resp.status_code, gate, wave, attempt + 1)
                            await asyncio.sleep(0.5)
                            continue
                        else:
                            wave_cache[key] = resp.text
                            if "auto-summon-card" in resp.text or "monster-card" in resp.text:
                                _RADAR_WAVE_FALLBACK[key] = resp.text
                            break
                    except Exception as e:
                        logger.warning("Failed to fetch wave gate=%s wave=%s (attempt %d/3): %s", gate, wave, attempt + 1, e)
                        await asyncio.sleep(0.5)
            if key not in wave_cache:
                wave_cache[key] = _RADAR_WAVE_FALLBACK.get(key, "")
        return wave_cache[key]

    # Pre-fetch all unique wave pages in parallel to minimize scan latency at wave reset
    unique_waves = list(dict.fromkeys((sec["gate"], sec["wave"]) for sec in RADAR_CATEGORIES))
    await asyncio.gather(*(get_wave_html(g, w) for g, w in unique_waves))

    battle_die_cache: Dict[str, int] = {}
    battle_sem = asyncio.Semaphore(6)

    async def get_battle_die_ts(mid_str: str) -> Optional[int]:
        if not mid_str:
            return None
        if mid_str in battle_die_cache:
            c_val = battle_die_cache[mid_str]
            return c_val if c_val > now else None
        try:
            b_url = f"https://demonicscans.org/battle.php?id={mid_str}"
            async with battle_sem:
                resp = await loop.run_in_executor(None, lambda u=b_url: client.session.get(u, timeout=8))
            if resp.status_code == 200:
                match = re.search(r'nextDieMs:\s*(\d+)', resp.text)
                if match:
                    die_sec = int(match.group(1)) // 1000
                    battle_die_cache[mid_str] = die_sec
                    return die_sec if die_sec > now else None
        except Exception as be:
            logger.debug("Could not fetch battle die ts for %s: %s", mid_str, be)
        return None

    # Pre-parse cached wave HTML and pre-fetch battle.php death timers concurrently
    soup_cache: Dict[Tuple[int, int], BeautifulSoup] = {}
    live_mids_to_fetch: List[str] = []
    for g, w in unique_waves:
        w_html = wave_cache.get((g, w), "")
        if w_html:
            sp = BeautifulSoup(w_html, "html.parser")
            soup_cache[(g, w)] = sp
            for mcard in sp.select(".monster-card, [data-monster-id]"):
                m_id = mcard.get("data-monster-id")
                if m_id and mcard.get("data-dead") != "1":
                    live_mids_to_fetch.append(str(m_id))
    unique_mids = list(dict.fromkeys(live_mids_to_fetch))
    if unique_mids:
        await asyncio.gather(*(get_battle_die_ts(m_id) for m_id in unique_mids))

    embed = discord.Embed(
        title="🌊 Veyra World Boss Spawn & Death Radar",
        description="Live spawn windows, dynamic death timers, and direct battle portals across all Veyra gates.",
        color=0x2ecc71,
    )

    has_any_up = False
    upcoming_ts: List[int] = []

    for sec in RADAR_CATEGORIES:
        html = await get_wave_html(sec["gate"], sec["wave"])
        if not html:
            lines = [f"⚪ **{b['short']}** is DOWN" for b in sec["bosses"]]
            embed.add_field(name=sec["name"], value="\n".join(lines), inline=False)
            continue

        soup = soup_cache.get((sec["gate"], sec["wave"])) or BeautifulSoup(html, "html.parser")
        if not soup.select(".auto-summon-card") and not soup.select(".monster-card, [data-monster-id]"):
            lines = [f"⚪ **{b['short']}** Status Unavailable (Retrying)" for b in sec["bosses"]]
            embed.add_field(name=sec["name"], value="\n".join(lines), inline=False)
            continue
        lines = []

        for b in sec["bosses"]:
            matched_card = None
            for acard in soup.select(".auto-summon-card"):
                cname = (acard.select_one(".auto-summon-name") or {}).get_text(strip=True) if acard.select_one(".auto-summon-name") else ""
                if b["match"](cname.lower()):
                    matched_card = acard
                    break

            matched_mid = None
            matched_mcard = None
            for m in soup.select(".monster-card, [data-monster-id]"):
                mname = (m.get("data-name") or (m.select_one("h3") or {}).get_text() or "").strip().lower()
                if b["match"](mname):
                    matched_mid = m.get("data-monster-id")
                    matched_mcard = m
                    break

            first_name = b["short"]

            if matched_card:
                alive = matched_card.get("data-alive") == "1"
                ts = int(matched_card.get("data-next-ts") or 0)

                auto_die_text = (matched_card.select_one(".auto-summon-sub") or {}).get_text(strip=True) if matched_card.select_one(".auto-summon-sub") else ""
                bk_name = b.get("boss_key", "")
                is_gen_or_baron = "2h" in auto_die_text or "general" in bk_name or "baron" in bk_name
                is_11h = "11h" in auto_die_text or (
                    not b.get("is_god")
                    and "old poseidon" not in b["short"].lower()
                    and not is_gen_or_baron
                )

                # Extract live ground-truth death timestamp directly from battle.php autodie counter
                battle_die_ts = None
                if matched_mid:
                    battle_die_ts = await get_battle_die_ts(matched_mid)

                if battle_die_ts and battle_die_ts > 0:
                    death_ts = battle_die_ts
                elif is_gen_or_baron:
                    # Generals & Baron have an alive timer of strictly 2h (7200s)
                    if ts > 0:
                        death_ts = ts - 14400  # 4h gap between death and next spawn
                    else:
                        death_ts = now + 7200
                    if death_ts > now + 7200:
                        death_ts = now + 7200
                elif is_11h:
                    # Heralds and Oceanus auto-die strictly at 11:01 AM or 11:01 PM IST
                    ist_now = now + 19800
                    sec_today = ist_now % 86400
                    if sec_today < 43260:
                        death_ts = (ist_now // 86400) * 86400 + 39660 - 19800
                    else:
                        death_ts = (ist_now // 86400) * 86400 + 82860 - 19800
                elif b.get("is_god") and ts > 0:
                    # Olympus Gods strictly die at 12:01 AM (midnight) IST
                    death_ts = ts
                elif alive and ts <= now:
                    death_ts = now + 7200
                else:
                    death_ts = ts

                # If death timestamp has already passed, the boss has despawned/auto-died
                if alive and death_ts > 0 and death_ts <= now:
                    alive = False

                if alive:
                    has_any_up = True
                    phase_str = ""
                    time_left = max(0, death_ts - now)

                    if b.get("is_god"):
                        # Phase 3 begins when 24 hours or less remain until death
                        phase_str = " • **[P3]**" if time_left <= 24 * 3600 else " • **[P1]**"
                        p3_trans = death_ts - 24 * 3600
                        if p3_trans > now:
                            upcoming_ts.append(p3_trans)
                    elif b.get("boss_key") in ("general_skarn", "general_vessir", "general_hrazz", "baron_drakzareth"):
                        is_p2 = is_general_baron_phase2(now)
                        phase_str = " • **[P2]**" if is_p2 else " • **[P1]**"

                    # Boss death is a scheduled wake-up event
                    if death_ts > now:
                        upcoming_ts.append(death_ts)

                    if matched_mid:
                        battle_url = f"https://demonicscans.org/battle.php?id={matched_mid}"
                        link_str = f"[⚔️ Fight {first_name}]({battle_url})"
                    else:
                        link_str = f"**{first_name}**"

                    lines.append(f"{link_str}{phase_str} is UP! — dies <t:{death_ts}:R> (at <t:{death_ts}:t>)")
                    if b.get("boss_key"):
                        live_bosses[b["boss_key"]] = {
                            "boss_key": b["boss_key"],
                            "short": first_name,
                            "is_alive": True,
                            "death_ts": death_ts,
                            "spawn_ts": ts,
                            "is_god": bool(b.get("is_god")),
                            "monster_id": matched_mid or "",
                        }
                        with get_db_connection(db_path) as conn:
                            record_live_boss_spawn(conn, b["boss_key"], matched_mid or "", death_ts)
                else:
                    # Boss is dead/unspawned
                    if b.get("boss_key"):
                        live_bosses[b["boss_key"]] = {
                            "boss_key": b["boss_key"],
                            "short": first_name,
                            "is_alive": False,
                            "death_ts": 0,
                            "spawn_ts": ts if ts > now else 0,
                            "is_god": bool(b.get("is_god")),
                            "monster_id": "",
                        }
                        with get_db_connection(db_path) as conn:
                            remove_live_boss_spawn(conn, b["boss_key"])

                    b_key = b.get("boss_key", first_name)
                    if ts > now:
                        _LAST_KNOWN_SPAWNS[b_key] = ts
                        upcoming_ts.append(ts)
                        lines.append(f"⏳ **{first_name}** — spawns <t:{ts}:R> (at <t:{ts}:t>)")
                    else:
                        cached_ts = _LAST_KNOWN_SPAWNS.get(b_key, 0)
                        if cached_ts > now:
                            upcoming_ts.append(cached_ts)
                            lines.append(f"⏳ **{first_name}** — spawns <t:{cached_ts}:R> (at <t:{cached_ts}:t>)")
                        else:
                            lines.append(f"⚪ **{first_name}** is DOWN")
            else:
                if b.get("boss_key"):
                    live_bosses[b["boss_key"]] = {
                        "boss_key": b["boss_key"],
                        "short": first_name,
                        "is_alive": False,
                        "death_ts": 0,
                        "spawn_ts": 0,
                        "is_god": bool(b.get("is_god")),
                        "monster_id": "",
                    }
                    with get_db_connection(db_path) as conn:
                        remove_live_boss_spawn(conn, b["boss_key"])
                lines.append(f"⚪ **{first_name}** is DOWN")

        embed.add_field(name=sec["name"], value="\n".join(lines), inline=False)

    embed.color = 0x2ecc71 if has_any_up else 0x1e3a5f
    embed.set_footer(text="The Casual AHAB • All clock times automatically adapt to your device's timezone")

    # Always include upcoming scheduled IST wave and phase boundaries as wake-up events
    upcoming_ts.extend(get_upcoming_wave_milestones(now))

    return embed, None, upcoming_ts, has_any_up, live_bosses


def build_cookie_guide_embed() -> discord.Embed:
    """Builds a comprehensive guide explaining DemonicScans session cookies for PC and Mobile."""
    embed = discord.Embed(
        title="🍪 Voyager's Guide: Linking DemonicScans Session Cookies",
        description=(
            "**Why Does Ishmael Use Session Cookies?**\n"
            "DemonicScans is protected by Cloudflare WAF, which blocks automated password sign-in forms on cloud servers. "
            "Session cookies allow Ishmael to connect to your character **directly and securely** through the session you already authenticated in your browser.\n\n"
            "• **Safe & Private**: You **never** share your account password with the bot.\n"
            "• **Long-Lasting**: Session cookies stay valid for months unless you explicitly log out."
        ),
        color=0x3498db,
    )

    embed.add_field(
        name="⚠️ CRITICAL RULE: DO NOT CLICK 'LOG OUT'",
        value=(
            "• **Closing your browser tab or app is 100% SAFE** — your session stays alive!\n"
            "• **DO NOT click 'Log Out' or 'Sign Out' on demonicscans.org**: Doing so permanently destroys your session token on the server. "
            "If you log out, **Ishmael will immediately fail to authenticate** and cannot farm bosses for you until you link new cookies."
        ),
        inline=False,
    )

    embed.add_field(
        name="🔑 The 2 Required Cookies",
        value=(
            "1. **`demon`**: Your numeric Player ID in Veyra (e.g. `12345`).\n"
            "2. **`demontemp`**: Your 32-character encrypted session token (e.g. `a1b2c3d4e5f67890a1b2c3d4e5f67890`)."
        ),
        inline=False,
    )

    embed.add_field(
        name="💻 How to Find Cookies on PC (Chrome, Edge, Firefox, Brave, Opera)",
        value=(
            "**Method 1: Developer Tools (Recommended — 10 seconds)**\n"
            "1. Log in to **[demonicscans.org](https://demonicscans.org)** on your browser.\n"
            "2. Press `F12` (or right-click anywhere $\\rightarrow$ **Inspect**).\n"
            "3. Click the **Application** tab at the top (*Firefox users: click **Storage***).\n"
            "4. In the left sidebar, expand **Cookies** $\\rightarrow$ click `https://demonicscans.org`.\n"
            "5. Look for the rows named **`demon`** and **`demontemp`**.\n"
            "6. Double-click the values to copy them, and paste them into Ishmael's Register form!\n\n"
            "**Method 2: Console Quick-Copy**\n"
            "1. Press `F12` $\\rightarrow$ click the **Console** tab.\n"
            "2. Paste and run this line:\n"
            "```javascript\n"
            "prompt('Copy demon:', document.cookie.match(/demon=([^;]+)/)?.[1]); prompt('Copy demontemp:', document.cookie.match(/demontemp=([^;]+)/)?.[1]);\n"
            "```\n"
            "3. Two popups will appear in sequence with your exact cookie values ready to copy."
        ),
        inline=False,
    )

    embed.add_field(
        name="📱 How to Find Cookies on Mobile (Android & iOS)",
        value=(
            "**Android Devices**:\n"
            "• **Option A (Kiwi Browser / Firefox)**: Download Kiwi Browser or Firefox from Play Store $\\rightarrow$ install the free **Cookie-Editor** extension from the web store $\\rightarrow$ log into DemonicScans $\\rightarrow$ open Cookie-Editor $\\rightarrow$ copy `demon` and `demontemp`.\n"
            "• **Option B (Chrome URL Bar)**: While logged in, tap the address bar. Type `javascript:alert(document.cookie)` (make sure `javascript:` is typed manually) and press Enter. A popup will display your cookies.\n\n"
            "**iOS / iPhone / iPad**:\n"
            "• **Option A (Safari Bookmarklet)**: Bookmark any webpage in Safari, name it `Get Cookies`, and edit the bookmark's address to:\n"
            "`javascript:prompt('Cookies:', document.cookie)`\n"
            "When on DemonicScans, open your bookmarks and tap `Get Cookies` to copy.\n"
            "• **Option B (Free Web Inspector App)**: Install the free **Web Inspector** extension for Safari from the App Store $\\rightarrow$ tap the puzzle icon on DemonicScans $\\rightarrow$ Storage $\\rightarrow$ Cookies."
        ),
        inline=False,
    )

    embed.set_footer(text="The Casual AHAB • Harbor Master of Veyra")
    return embed


def build_cabin_deck_embed(conn, account_id: str, ign: Optional[str] = None) -> discord.Embed:
    """Builds the main private cabin deck embed with 4 structured sections."""
    cfg_map = get_boss_config(conn, account_id)
    enabled_bosses = [b for b in cfg_map.values() if b.enabled]

    acc = get_player_account(conn, account_id)
    display_ign = ign or (acc.get("ign") if acc else None)
    if display_ign:
        voyager_str = f"**{display_ign}**"
    elif account_id.isdigit():
        voyager_str = f"<@{account_id}>"
    else:
        voyager_str = f"**{account_id}**"

    embed = discord.Embed(
        title="⚔️ THE CASUAL AHAB • PRIVATE BOSS FARMING DECK",
        description=(
            f"Ahoy, {voyager_str}! Welcome to yer private quarterdeck for configuring "
            f"automated Wave Boss hunts across Veyra.\n\n"
            f"Once yer cannons are aimed, Ishmael sails straight into battle the moment each boss window opens."
        ),
        color=0x1e3a5f,
    )
    has_auth = bool(acc and (acc.get("cookies") or (acc.get("username") and acc.get("password"))) and acc.get("is_active"))
    auth_type_label = "ID & Password" if acc and acc.get("auth_type") == "credentials" else "Session Cookies"
    if has_auth and acc.get("ign"):
        auth_value = (
            f"🟢 **Vault Connected:** `{acc['ign']}` (`{auth_type_label}`)\n"
            f"• Need to update credentials or switch method? Visit <#1577309362219782225>."
        )
    elif has_auth:
        auth_value = (
            f"🟢 **Vault Connected** (`{auth_type_label}`)\n"
            f"• Need to update credentials or switch method? Visit <#1577309362219782225>."
        )
    else:
        auth_value = (
            "⚠️ **Not Yet Connected** — Visit <#1577309362219782225> to register via **ID & Password** or **Session Cookies**.\n"
            "• Cookie walkthrough: <#1566762703580700722>"
        )

    embed.add_field(
        name="🔐 1. Harbor Vault & Credentials",
        value=auth_value,
        inline=False,
    )

    embed.add_field(
        name="⚔️ 2. In-Game Quick Sets (Presets)",
        value=(
            "Click **`⚔️ Snapshot Presets`** below to import yer in-game Quick Sets from DemonicScans.\n"
            "• Note: Re-snapshotting resets saved boss targets so gear slots stay aligned."
        ),
        inline=False,
    )
    auto_loot_on = get_player_auto_loot_enabled(conn, account_id)
    auto_loot_line = "🟢 **ON** (Loots fallen mobs before popping stamina potions)" if auto_loot_on else "🔴 **OFF** (Uses stamina potions directly)"

    embed.add_field(
        name="🎯 3. Boss Targets & Damage Caps",
        value=(
            "Pick bosses from the dropdown below to set presets and damage caps.\n"
            "• **`📊 View Active Setup`** — Inspect yer current boss list, caps, and presets.\n"
            "• **`🔁 Re-hit Targets (Retry)`** — Re-engage live bosses after fixing any hiccup.\n"
            f"• **🎁 Auto-Loot Level-Up:** {auto_loot_line}"
        ),
        inline=False,
    )

    embed.set_footer(text="The Casual AHAB • Harbor Master of Veyra")
    return embed


def build_cycle_report_embed(conn, account_id: str, live_statuses: Optional[Dict[str, Any]] = None) -> discord.Embed:
    """Builds the persistent sub-main message displaying cycle status for enabled targets."""
    cfg_map = get_boss_config(conn, account_id)
    enabled_bosses = [b for b in cfg_map.values() if b.enabled]
    now = int(time.time())
    recent_runs = get_recent_boss_runs(conn, account_id, only_current_cycle=True, now=now)
    live_spawns = get_live_boss_spawns(conn)

    embed = discord.Embed(
        title="📊 Current Cycle Combat & Spawn Status",
        description="Live operational readiness for your configured targets during the current wave cycle.",
        color=0x2b5278,
    )

    lines = []
    now = int(time.time())
    for b_cfg in enabled_bosses:
        if b_cfg.boss_key == "generals":
            continue
        first_name = BOSS_FIRST_NAMES.get(b_cfg.boss_key, b_cfg.boss_key)
        run = recent_runs.get(b_cfg.boss_key)
        if not run and b_cfg.boss_key in ("general_skarn", "general_vessir", "general_hrazz") and "generals" in recent_runs:
            run = recent_runs["generals"]

        spawn_info = live_spawns.get(b_cfg.boss_key)
        death_ts = spawn_info.get("death_ts", 0) if spawn_info else 0
        is_live = bool(spawn_info and (death_ts == 0 or death_ts > now))
        if live_statuses and b_cfg.boss_key in live_statuses:
            is_live = bool(live_statuses[b_cfg.boss_key].get("is_alive"))
        elif not is_live and (b_cfg.boss_key.startswith("herald_") or b_cfg.boss_key == "oceanus"):
            # Robust fallback for Heralds & Oceanus: verify active 11h window
            ist_now = now + 19800
            sec_today = ist_now % 86400
            if (60 <= sec_today < 39660) or (43260 <= sec_today < 82860):
                is_live = True

        b_def = BOSS_CATALOG.get(b_cfg.boss_key)
        has_phases = bool(b_def and b_def.has_phases)
        time_left = death_ts - now if death_ts > now else 0

        if not is_live:
            lines.append(f"• **{first_name}** — ⚪ **Not Spawned**")
        elif has_phases and time_left > 86400:
            # Multi-phase Olympus God currently in Phase 1 (first 24h)
            dmg_done = run.get("damage_dealt", 0) if run else 0
            if dmg_done > 0:
                p1_cap_val = b_cfg.phase1_cap
                if str(p1_cap_val).lower() == "xp":
                    cap_desc = "XP Cap"
                elif p1_cap_val in (0, "0", None):
                    cap_desc = "Skip (0)"
                else:
                    cap_desc = f"{int(p1_cap_val):,}"
                lines.append(f"• **{first_name}** — ⚔️ **Phase 1 Hit**: `{dmg_done:,}` / `{cap_desc}` dmg *(P3 not yet started)*")
            else:
                lines.append(f"• **{first_name}** — ⏳ **Boss still in Phase 1**")
        elif run and run.get("status") in ("COMPLETED", "ALREADY_CAPPED") and run.get("damage_dealt", 0) > 0:
            lines.append(f"• **{first_name}** — ✅ **Successfully Hit**: `{run['damage_dealt']:,}` / `{run['target_cap']:,}` dmg")
        else:
            p_desc = "*(Phase 3 Active)*" if has_phases else "*(Spawned & Active)*"
            lines.append(f"• **{first_name}** — ⚔️ **ALIVE** {p_desc}")

    if not lines:
        embed.add_field(
            name="📋 Target Cycle Roster",
            value="*No boss targets enabled for this cycle. Enable targets in Section 3 above.*",
            inline=False,
        )
    else:
        chunk = []
        chunk_len = 0
        total_chunks = []
        for line in lines:
            if chunk_len + len(line) + 1 > 1000:
                total_chunks.append("\n".join(chunk))
                chunk = [line]
                chunk_len = len(line)
            else:
                chunk.append(line)
                chunk_len += len(line) + 1
        if chunk:
            total_chunks.append("\n".join(chunk))

        for idx, c_text in enumerate(total_chunks):
            f_name = "🚢 Wave Boss Cycle Manifest" if idx == 0 else f"🚢 Wave Boss Cycle Manifest (Cont. {idx+1})"
            embed.add_field(name=f_name, value=c_text, inline=False)

    embed.set_footer(text="The Casual AHAB • Live Cycle Dispatch • Updates automatically on hunt finish")
    return embed


_thread_refresh_locks: Dict[int, asyncio.Lock] = {}


def get_thread_refresh_lock(thread_id: int) -> asyncio.Lock:
    if thread_id not in _thread_refresh_locks:
        _thread_refresh_locks[thread_id] = asyncio.Lock()
    return _thread_refresh_locks[thread_id]


async def refresh_thread_cabin_views(
    thread: Union[discord.Thread, discord.TextChannel],
    db_path: str,
    logger: logging.Logger,
    account_id: str,
    ign: Optional[str] = None,
    live_statuses: Optional[Dict[str, Any]] = None,
    force_repost: bool = False,
) -> None:
    """Refreshes the main cabin deck embed in the player's thread."""
    if not thread:
        return

    lock = get_thread_refresh_lock(thread.id)
    async with lock:
        try:
            with get_db_connection(db_path) as conn:
                acc = get_player_account(conn, account_id)
                deck_embed = build_cabin_deck_embed(conn, account_id, ign=ign)
                auto_loot_on = get_player_auto_loot_enabled(conn, account_id)

            saved_deck_id = acc.get("deck_message_id") if acc else None
            saved_cycle_id = acc.get("cycle_message_id") if acc else None

            deck_msg: Optional[discord.Message] = None

            # 1. Direct fetch using saved message IDs
            if saved_deck_id and str(saved_deck_id).isdigit():
                try:
                    deck_msg = await thread.fetch_message(int(saved_deck_id))
                except (discord.NotFound, discord.HTTPException):
                    deck_msg = None

            # Purge cycle message if it exists (spawn status message removed per user request)
            if saved_cycle_id and str(saved_cycle_id).isdigit():
                try:
                    old_c = await thread.fetch_message(int(saved_cycle_id))
                    if old_c:
                        try:
                            await old_c.delete()
                        except Exception:
                            pass
                except (discord.NotFound, discord.HTTPException):
                    pass

            # If force_repost is requested, delete old message so fresh one is posted at the bottom of the chat
            if force_repost:
                if deck_msg:
                    try:
                        await deck_msg.delete()
                    except Exception:
                        pass
                    deck_msg = None

            # 2. History scan fallback & purge duplicate deck and cycle status messages
            stale_duplicates: list[discord.Message] = []
            if hasattr(thread, "history"):
                try:
                    hist = thread.history(limit=100)
                    if hasattr(hist, "__aiter__"):
                        async for msg in hist:
                            if msg.author == thread.guild.me and msg.embeds:
                                t = msg.embeds[0].title or ""
                                if "PRIVATE BOSS FARMING DECK" in t:
                                    if deck_msg is None:
                                        deck_msg = msg
                                    elif msg.id != (deck_msg.id if deck_msg else None):
                                        stale_duplicates.append(msg)
                                elif "Current Cycle Combat & Spawn Status" in t:
                                    stale_duplicates.append(msg)
                    elif asyncio.iscoroutine(hist):
                        hist.close()
                except Exception:
                    pass

            # Clean up duplicate deck messages and legacy cycle messages
            for dup in stale_duplicates:
                try:
                    await dup.delete()
                    await asyncio.sleep(0.1)
                except Exception:
                    pass

            d_view = BossDashboardView(db_path, logger, auto_loot_enabled=auto_loot_on)
            new_deck_id = None

            # 3. Edit or send deck_msg
            if deck_msg:
                try:
                    await deck_msg.edit(embed=deck_embed, view=d_view)
                    new_deck_id = str(deck_msg.id)
                except discord.HTTPException as e:
                    if e.code in (10008, 10003) or e.status == 404:
                        # Message was deleted from channel, recreate
                        try:
                            sent = await thread.send(embed=deck_embed, view=d_view)
                            new_deck_id = str(sent.id)
                        except Exception as send_err:
                            logger.warning("Failed to recreate cabin deck embed: %s", send_err)
                    else:
                        logger.warning("Failed to edit cabin deck embed: %s", e)
            else:
                try:
                    sent = await thread.send(embed=deck_embed, view=d_view)
                    new_deck_id = str(sent.id)
                except Exception as e:
                    logger.warning("Failed to send cabin deck embed: %s", e)

            # 4. Persist IDs if newly created or discovered
            if new_deck_id or saved_cycle_id:
                try:
                    with get_db_connection(db_path) as conn:
                        update_account_cabin_message_ids(
                            conn,
                            account_id,
                            deck_message_id=new_deck_id,
                            cycle_message_id=None,
                        )
                except Exception as db_err:
                    logger.debug("Cabin message id update note: %s", db_err)

        except Exception as e:
            logger.error("Error in refresh_thread_cabin_views for %s: %s", account_id, e)


class AddAltAccountModal(discord.ui.Modal, title="👥 Enroll Guild Account (Cookies)"):
    """Modal for Officers to register a managed guild account via DemonicScans session cookies."""

    demon_input = discord.ui.TextInput(
        label="Player ID (demon cookie)",
        placeholder="e.g. 12345 or full string demon=12345; demontemp=...",
        style=discord.TextStyle.short,
        required=True,
    )

    demontemp_input = discord.ui.TextInput(
        label="Auth Token (demontemp cookie)",
        placeholder="e.g. abcdef0123456789...",
        style=discord.TextStyle.short,
        required=False,
    )

    def __init__(
        self,
        db_path: str,
        logger: logging.Logger,
        scheduler: Optional[BossFarmScheduler] = None,
        parent_interaction: Optional[discord.Interaction] = None,
    ):
        super().__init__()
        self.db_path = db_path
        self.logger = logger
        self.scheduler = scheduler
        self.parent_interaction = parent_interaction

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        officer = interaction.user
        channel = interaction.channel

        if not isinstance(channel, discord.TextChannel):
            channel = interaction.client.get_channel(FARM_CHANNEL_ID)
            if not isinstance(channel, discord.TextChannel):
                await interaction.followup.send("❌ Channel error. Please use the command deck in the main farm channel.", ephemeral=True)
                return

        demon_val = self.demon_input.value.strip()
        demontemp_val = self.demontemp_input.value.strip()

        # Support pasting the combined cookie string into either input
        if "demontemp=" in demon_val or ";" in demon_val:
            for part in demon_val.split(";"):
                part = part.strip()
                if part.startswith("demon="):
                    demon_val = part.split("=", 1)[1].strip()
                elif part.startswith("demontemp="):
                    demontemp_val = part.split("=", 1)[1].strip()

        if "demon=" in demontemp_val:
            for part in demontemp_val.split(";"):
                part = part.strip()
                if part.startswith("demon="):
                    demon_val = part.split("=", 1)[1].strip()
                elif part.startswith("demontemp="):
                    demontemp_val = part.split("=", 1)[1].strip()

        if not demon_val or not demontemp_val:
            await interaction.followup.send(
                "❌ **Missing Cookie Values**: Both `demon` (Player ID) and `demontemp` (Session Auth Token) are required.\n"
                "Run **/cookie_guide** or check <#1566144796618391743> for step-by-step extraction instructions.",
                ephemeral=True,
            )
            return

        cookies = {"demon": demon_val, "demontemp": demontemp_val}
        auth_type = "cookies"

        # Verify authentication on Veyra
        client = VeyraClient(logger=self.logger)
        client.set_cookies(cookies)
        valid = await client.verify_session()

        if not valid:
            await interaction.followup.send(
                "❌ **Account authentication failed!** The provided session cookies are invalid or expired.\n"
                "⚠️ *Reminder: If you clicked 'Log Out' on the website, your session token was invalidated. Re-copy fresh cookies while logged in.*",
                ephemeral=True,
            )
            return

        # Fetch character in-game name (IGN)
        ign = await client.fetch_player_ign()
        if not ign:
            ign = f"Voyager-{demon_val[:6]}"

        thread_name = f"⚔️ {ign}"

        # Check if an account record already exists for this voyager to update cleanly
        with get_db_connection(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT discord_id, private_thread_id FROM boss_farm_accounts WHERE ign = ? OR discord_id = ?", (ign, ign))
            existing_row = cursor.fetchone()

        alt_account_id = ign
        existing_thread_id = existing_row["private_thread_id"] if existing_row else None

        target_thread = None
        if existing_thread_id:
            try:
                target_thread = channel.get_thread(int(existing_thread_id)) or interaction.client.get_channel(int(existing_thread_id))
                if not target_thread and interaction.guild:
                    target_thread = interaction.guild.get_thread(int(existing_thread_id))
                if not target_thread:
                    target_thread = await interaction.client.fetch_channel(int(existing_thread_id))
            except Exception:
                target_thread = None

        if not target_thread:
            for th in channel.threads:
                if th.name.lower() == thread_name.lower():
                    target_thread = th
                    break

        if not target_thread:
            try:
                target_thread = await channel.create_thread(
                    name=thread_name,
                    type=discord.ChannelType.private_thread,
                    invitable=False,
                    auto_archive_duration=4320,
                )
                await target_thread.add_user(officer)
            except Exception as e:
                self.logger.error("Failed to create alt account thread: %s", e)
                await interaction.followup.send(f"❌ Failed to create private thread: `{e}`", ephemeral=True)
                return
        else:
            try:
                await target_thread.add_user(officer)
            except Exception:
                pass
            if target_thread.name != thread_name:
                try:
                    await target_thread.edit(name=thread_name)
                except Exception:
                    pass

        # Grant access to all officers for this guild alt account
        if target_thread and isinstance(target_thread, discord.Thread):
            await add_all_officers_to_thread(target_thread, interaction.guild, self.logger)

        # Grant access to all officers for this guild alt account
        if target_thread and isinstance(target_thread, discord.Thread):
            await add_all_officers_to_thread(target_thread, interaction.guild, self.logger)

        # Save alt account to database
        with get_db_connection(self.db_path) as conn:
            save_player_account(
                conn,
                discord_id=alt_account_id,
                auth_type=auth_type,
                cookies=cookies,
                username=None,
                password=None,
                private_thread_id=str(target_thread.id),
                ign=ign,
                owner_discord_id=str(officer.id),
            )

        await refresh_thread_cabin_views(target_thread, self.db_path, self.logger, alt_account_id, ign=ign, force_repost=True)

        # Ensure Ishmael User role is assigned to the alt owner
        try:
            await ensure_ishmael_user_role(
                interaction.client,
                officer.id,
                guild=interaction.guild,
                reason="Boss Farming Alt Enrolled",
                logger=self.logger,
            )
        except Exception as role_err:
            self.logger.debug("Boss farming alt enroll role grant note: %s", role_err)

        if self.parent_interaction:
            try:
                await self.parent_interaction.delete_original_response()
            except Exception:
                pass

        await interaction.followup.send(
            f"✅ Account **{ign}** enrolled successfully via Session Cookies!\n"
            f"Dedicated private cabin: <#{target_thread.id}> (named `{thread_name}`).",
            ephemeral=True,
        )


class AddAltCredentialsPasswordModal(discord.ui.Modal, title="👥 Enroll Guild Account (ID & Pass)"):
    """Modal for Officers to register a managed guild account via DemonicScans email and password."""

    email_input = discord.ui.TextInput(
        label="DemonicScans Email / Username",
        placeholder="e.g. account_email@gmail.com",
        style=discord.TextStyle.short,
        required=True,
        min_length=3,
        max_length=100,
    )

    password_input = discord.ui.TextInput(
        label="DemonicScans Password",
        placeholder="DemonicScans account password",
        style=discord.TextStyle.short,
        required=True,
        min_length=1,
        max_length=128,
    )

    def __init__(
        self,
        db_path: str,
        logger: logging.Logger,
        scheduler: Optional[BossFarmScheduler] = None,
        parent_interaction: Optional[discord.Interaction] = None,
    ):
        super().__init__()
        self.db_path = db_path
        self.logger = logger
        self.scheduler = scheduler
        self.parent_interaction = parent_interaction

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        officer = interaction.user
        channel = interaction.channel

        if not isinstance(channel, discord.TextChannel):
            channel = interaction.client.get_channel(FARM_CHANNEL_ID)
            if not isinstance(channel, discord.TextChannel):
                await interaction.followup.send("❌ Channel error. Please use the command deck in the main farm channel.", ephemeral=True)
                return

        email_val = self.email_input.value.strip()
        pass_val = self.password_input.value.strip()

        client = VeyraClient(logger=self.logger)
        valid = await client.authenticate_with_credentials(email_val, pass_val)

        if not valid:
            fail_embed = discord.Embed(
                title="❌ DemonicScans Authentication Failed",
                description=(
                    f"DemonicScans **rejected** the submitted email and password for this account.\n\n"
                    f"**Troubleshooting Checklist:**\n"
                    f"• Verify the DemonicScans email and password are typed correctly.\n"
                    f"• Ensure the account email has been verified if prompted by the game.\n"
                    f"• You can also try enrolling via **Session Cookies** instead.\n\n"
                    f"*The credentials were NOT saved.*"
                ),
                color=discord.Color.red(),
            )
            fail_embed.set_footer(text="The Casual AHAB • Harbor Master of Veyra")
            await interaction.followup.send(embed=fail_embed, ephemeral=True)
            return

        # Fetch character in-game name (IGN)
        ign = await client.fetch_player_ign()
        if not ign:
            demon_val = client.session.cookies.get("demon", "")
            ign = f"Voyager-{demon_val[:6]}" if demon_val else "Guild-Voyager"

        thread_name = f"⚔️ {ign}"

        # Check if an account record already exists for this voyager to update cleanly
        with get_db_connection(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT discord_id, private_thread_id FROM boss_farm_accounts WHERE ign = ? OR discord_id = ?", (ign, ign))
            existing_row = cursor.fetchone()

        alt_account_id = ign
        existing_thread_id = existing_row["private_thread_id"] if existing_row else None

        target_thread = None
        if existing_thread_id:
            try:
                target_thread = channel.get_thread(int(existing_thread_id)) or interaction.client.get_channel(int(existing_thread_id))
                if not target_thread and interaction.guild:
                    target_thread = interaction.guild.get_thread(int(existing_thread_id))
                if not target_thread:
                    target_thread = await interaction.client.fetch_channel(int(existing_thread_id))
            except Exception:
                target_thread = None

        if not target_thread:
            for th in channel.threads:
                if th.name.lower() == thread_name.lower():
                    target_thread = th
                    break

        if not target_thread:
            try:
                target_thread = await channel.create_thread(
                    name=thread_name,
                    type=discord.ChannelType.private_thread,
                    invitable=False,
                    auto_archive_duration=4320,
                )
                await target_thread.add_user(officer)
            except Exception as e:
                self.logger.error("Failed to create alt account thread: %s", e)
                await interaction.followup.send(f"❌ Failed to create private thread: `{e}`", ephemeral=True)
                return
        else:
            try:
                await target_thread.add_user(officer)
            except Exception:
                pass
            if target_thread.name != thread_name:
                try:
                    await target_thread.edit(name=thread_name)
                except Exception:
                    pass

        # Save alt account to database
        with get_db_connection(self.db_path) as conn:
            save_player_account(
                conn,
                discord_id=alt_account_id,
                auth_type="credentials",
                cookies=None,
                username=email_val,
                password=pass_val,
                private_thread_id=str(target_thread.id),
                ign=ign,
                owner_discord_id=str(officer.id),
            )

        await refresh_thread_cabin_views(target_thread, self.db_path, self.logger, alt_account_id, ign=ign, force_repost=True)

        # Ensure Ishmael User role is assigned to the alt owner
        try:
            await ensure_ishmael_user_role(
                interaction.client,
                officer.id,
                guild=interaction.guild,
                reason="Boss Farming Alt Enrolled",
                logger=self.logger,
            )
        except Exception as role_err:
            self.logger.debug("Boss farming alt enroll role grant note: %s", role_err)

        if self.parent_interaction:
            try:
                await self.parent_interaction.delete_original_response()
            except Exception:
                pass

        await interaction.followup.send(
            f"✅ Account **{ign}** enrolled successfully via ID & Password!\n"
            f"Dedicated private cabin: <#{target_thread.id}> (named `{thread_name}`).",
            ephemeral=True,
        )


class AddAltChoiceView(discord.ui.View):
    """Ephemeral selection view giving officers choice between ID & Password vs Session Cookies for alts."""

    def __init__(
        self,
        db_path: str,
        logger: logging.Logger,
        scheduler: Optional[BossFarmScheduler] = None,
        parent_interaction: Optional[discord.Interaction] = None,
    ):
        super().__init__(timeout=180)
        self.db_path = db_path
        self.logger = logger
        self.scheduler = scheduler
        self.parent_interaction = parent_interaction

    @discord.ui.button(label="Enroll with ID & Password", style=discord.ButtonStyle.primary, emoji="🔑", custom_id="add_alt_choice_creds")
    async def btn_creds(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        modal = AddAltCredentialsPasswordModal(self.db_path, self.logger, scheduler=self.scheduler, parent_interaction=self.parent_interaction or interaction)
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="Enroll with Session Cookies", style=discord.ButtonStyle.secondary, emoji="🍪", custom_id="add_alt_choice_cookies")
    async def btn_cookies(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        modal = AddAltAccountModal(self.db_path, self.logger, scheduler=self.scheduler, parent_interaction=self.parent_interaction or interaction)
        await interaction.response.send_modal(modal)


class ManageAltsView(discord.ui.View):
    """Officer view to open or refresh already-enrolled guild alt Boss Farming cabins."""

    def __init__(self, db_path: str, logger: logging.Logger, scheduler: Optional[BossFarmScheduler] = None):
        super().__init__(timeout=180)
        self.db_path = db_path
        self.logger = logger
        self.scheduler = scheduler

        with get_db_connection(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT discord_id, ign, private_thread_id FROM boss_farm_accounts WHERE owner_discord_id IS NOT NULL OR discord_id LIKE 'alt_%' OR NOT (discord_id GLOB '[0-9]*')")
            alts = [dict(r) for r in cursor.fetchall()]

        if alts:
            open_options = [
                discord.SelectOption(
                    label=f"Open / Refresh {alt.get('ign') or alt['discord_id']}",
                    value=alt['discord_id'],
                    description="Open or create this alt's Boss Command Deck thread",
                    emoji="⚔️",
                )
                for alt in alts[:25]
            ]
            self.open_alt_select = discord.ui.Select(
                placeholder="⚔️ Select an enrolled alt to open its Boss Cabin...",
                options=open_options,
                custom_id="manage_alts_open_select",
            )
            self.open_alt_select.callback = self.on_open_alt_cabin
            self.add_item(self.open_alt_select)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        self.logger.exception("Error in ManageAltsView for item %s: %s", getattr(item, 'custom_id', item), error)
        try:
            msg = f"❌ An unexpected error occurred in Manage Alts: `{error}`"
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except Exception:
            pass

    async def on_open_alt_cabin(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        alt_id = self.open_alt_select.values[0]
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel):
            channel = interaction.client.get_channel(FARM_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel):
            await interaction.followup.send("❌ Could not locate the Boss Farming hub channel.", ephemeral=True)
            return

        with get_db_connection(self.db_path) as conn:
            alt = get_player_account(conn, alt_id)
        if not alt:
            await interaction.followup.send("❌ Alt account not found in the Vault. Add it in <#1577309362219782225> first.", ephemeral=True)
            return

        alt_ign = alt.get("ign") or alt_id
        th = None
        if alt.get("private_thread_id"):
            th_id = int(alt["private_thread_id"])
            th = channel.get_thread(th_id) or interaction.client.get_channel(th_id)
            if not th:
                try:
                    th = await interaction.client.fetch_channel(th_id)
                except Exception:
                    th = None

        is_new_thread = False
        if not th:
            is_new_thread = True
            th = await channel.create_thread(
                name=f"⚔️ {alt_ign}",
                type=discord.ChannelType.private_thread,
                invitable=False,
                auto_archive_duration=4320,
            )
            with get_db_connection(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "UPDATE boss_farm_accounts SET private_thread_id = ? WHERE discord_id = ?",
                    (str(th.id), alt_id),
                )
                conn.commit()

        if isinstance(th, discord.Thread):
            await add_all_officers_to_thread(th, interaction.guild, self.logger)

        if is_new_thread:
            with get_db_connection(self.db_path) as conn:
                deck_embed = build_cabin_deck_embed(conn, alt_id, ign=alt.get("ign"))
                cycle_embed = build_cycle_report_embed(conn, alt_id)
            deck_view = BossDashboardView(self.db_path, self.logger, scheduler=self.scheduler)
            msg1 = await th.send(embed=deck_embed, view=deck_view)
            msg2 = await th.send(embed=cycle_embed)
            try:
                with get_db_connection(self.db_path) as conn:
                    update_account_cabin_message_ids(conn, alt_id, str(msg1.id), str(msg2.id))
            except Exception:
                pass
        else:
            await refresh_thread_cabin_views(th, self.db_path, self.logger, alt_id, ign=alt.get("ign"), force_repost=True)

        await interaction.followup.send(
            f"⚔️ Boss Command Deck ready for **{alt_ign}**!\n👉 [Jump directly to alt cabin]({th.jump_url})",
            ephemeral=True,
        )

    @discord.ui.button(
        label="Repost / Refresh Alt Cabins",
        style=discord.ButtonStyle.secondary,
        emoji="🔄",
        custom_id="manage_alts_repost_btn",
    )
    async def btn_repost_alt_cabins(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            with get_db_connection(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT discord_id, ign, private_thread_id FROM boss_farm_accounts WHERE owner_discord_id IS NOT NULL OR discord_id LIKE 'alt_%' OR NOT (discord_id GLOB '[0-9]*')")
                alts = [dict(r) for r in cursor.fetchall()]

            if not alts:
                await interaction.followup.send("⚠️ No alt accounts found in the Vault. Add them in <#1577309362219782225>.", ephemeral=True)
                return

            reposted_names = []
            for alt in alts:
                tid = alt.get("private_thread_id")
                if tid:
                    th = interaction.client.get_channel(int(tid))
                    if not th and interaction.guild:
                        th = interaction.guild.get_thread(int(tid))
                    if th:
                        with get_db_connection(self.db_path) as conn:
                            deck_embed = build_cabin_deck_embed(conn, alt["discord_id"], ign=alt.get("ign"))
                            cycle_embed = build_cycle_report_embed(conn, alt["discord_id"])
                        deck_view = BossDashboardView(self.db_path, self.logger, scheduler=self.scheduler)
                        if isinstance(th, discord.Thread):
                            await add_all_officers_to_thread(th, interaction.guild, self.logger)
                        await th.send(embed=deck_embed, view=deck_view)
                        await th.send(embed=cycle_embed)
                        reposted_names.append(f"**{alt.get('ign') or alt['discord_id']}** (<#{tid}>)")

            if reposted_names:
                await interaction.followup.send(
                    f"✅ Successfully reposted fresh cabin decks for:\n" + "\n".join(f"• {n}" for n in reposted_names),
                    ephemeral=True,
                )
            else:
                await interaction.followup.send("⚠️ No existing Boss threads found yet. Pick an alt from the dropdown above to open its cabin.", ephemeral=True)
        except Exception as e:
            self.logger.exception("Error in btn_repost_alt_cabins: %s", e)
            await interaction.followup.send(f"❌ Failed to repost alt cabins: `{e}`", ephemeral=True)


class BossFarmingHubView(discord.ui.View):
    """Persistent public view pinned in channel 1565883484566855690."""

    def __init__(self, db_path: str, logger: logging.Logger, scheduler: Optional[BossFarmScheduler] = None):
        super().__init__(timeout=None)
        self.db_path = db_path
        self.logger = logger
        self.scheduler = scheduler

    @discord.ui.button(
        label="Open / Create My Command Deck",
        style=discord.ButtonStyle.primary,
        emoji="⚔️",
        custom_id="boss_hub_open_deck",
    )
    async def btn_open_deck(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        user = interaction.user
        channel = interaction.channel

        if not isinstance(channel, discord.TextChannel):
            channel = interaction.client.get_channel(FARM_CHANNEL_ID)
            if not isinstance(channel, discord.TextChannel):
                await interaction.followup.send("❌ Please interact with this command deck in the main channel.", ephemeral=True)
                return

        with get_db_connection(self.db_path) as conn:
            acc = get_player_account(conn, str(user.id))
            ign = acc.get("ign") if acc else None

        has_auth = bool(acc and acc.get("is_active") and (acc.get("cookies") or (acc.get("username") and acc.get("password"))))
        if not has_auth:
            await interaction.followup.send(
                "🔐 **Harbor Vault Registration Required**\n"
                "Ahoy! Yer account isn't connected yet. Please register via **ID & Password** or **Session Cookies** in <#1577309362219782225> first, then come back and open yer **Command Deck**!",
                ephemeral=True,
            )
            return

        clean_name = user.name.lower().replace(" ", "-")
        thread_name = f"⚔️ {ign}" if ign else f"⚔️ farm-{clean_name}"

        # Find or create private thread
        target_thread = None
        if acc and acc.get("private_thread_id"):
            th_id = int(acc["private_thread_id"])
            target_thread = channel.get_thread(th_id) or interaction.client.get_channel(th_id)
            if not target_thread:
                try:
                    target_thread = await interaction.client.fetch_channel(th_id)
                except Exception:
                    target_thread = None

        if not target_thread:
            for th in channel.threads:
                if th.name == thread_name or th.name == f"⚔️ farm-{clean_name}":
                    target_thread = th
                    break

        is_new_thread = False
        if not target_thread:
            is_new_thread = True
            try:
                target_thread = await channel.create_thread(
                    name=thread_name,
                    type=discord.ChannelType.private_thread,
                    invitable=False,
                    auto_archive_duration=4320,
                )
                await target_thread.add_user(user)
                with get_db_connection(self.db_path) as conn:
                    cursor = conn.cursor()
                    cursor.execute(
                        "UPDATE boss_farm_accounts SET private_thread_id = ? WHERE discord_id = ?",
                        (str(target_thread.id), str(user.id)),
                    )
                    conn.commit()
            except Exception as e:
                self.logger.error("Failed to create private boss thread: %s", e)
                await interaction.followup.send(f"❌ Failed to create private thread: `{e}`", ephemeral=True)
                return

        if is_new_thread:
            with get_db_connection(self.db_path) as conn:
                deck_embed = build_cabin_deck_embed(conn, str(user.id), ign=ign)
                cycle_embed = build_cycle_report_embed(conn, str(user.id))

            deck_view = BossDashboardView(self.db_path, self.logger, scheduler=self.scheduler)
            msg1 = await target_thread.send(embed=deck_embed, view=deck_view)
            msg2 = await target_thread.send(embed=cycle_embed)
            try:
                with get_db_connection(self.db_path) as conn:
                    update_account_cabin_message_ids(conn, str(user.id), str(msg1.id), str(msg2.id))
            except Exception as id_err:
                self.logger.debug("Failed saving initial cabin message IDs: %s", id_err)
        else:
            await refresh_thread_cabin_views(target_thread, self.db_path, self.logger, str(user.id), ign=ign, force_repost=True)

        # Ensure Ishmael User role is assigned to the voyager
        try:
            await ensure_ishmael_user_role(
                interaction.client,
                user.id,
                guild=interaction.guild,
                reason="Boss Farming Terminal Opened",
                logger=self.logger,
            )
        except Exception as role_err:
            self.logger.debug("Boss farming terminal open role grant note: %s", role_err)

        await interaction.followup.send(
            f"⚔️ **Your Command Deck is ready!**\n👉 [Jump directly to your cabin deck]({target_thread.jump_url})",
            ephemeral=True,
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        self.logger.exception("Error in BossFarmingHubView for item %s: %s", getattr(item, 'custom_id', item), error)
        try:
            msg = f"❌ An unexpected error occurred: `{error}`"
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except Exception:
            pass

    @discord.ui.button(
        label="Manage Alts (Officer Only)",
        style=discord.ButtonStyle.secondary,
        emoji="👥",
        custom_id="boss_hub_manage_alts",
    )
    async def btn_manage_alts(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        if not is_admin_or_officer(interaction.user):
            await interaction.followup.send("⛔ **Access Denied:** Only Officers and Admins can manage alt accounts.", ephemeral=True)
            return

        try:
            with get_db_connection(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT discord_id, ign, private_thread_id, owner_discord_id FROM boss_farm_accounts WHERE owner_discord_id IS NOT NULL OR discord_id LIKE 'alt_%' OR NOT (discord_id GLOB '[0-9]*')")
                alts = [dict(r) for r in cursor.fetchall()]

            embed = discord.Embed(
                title="👥 Guild Alt Account Operations",
                description=(
                    "Manage Boss Command Deck cabins for enrolled guild alt accounts.\n\n"
                    "• **Select an alt below** to open or refresh its Boss Cabin thread.\n"
                    "• **Repost / Refresh Alt Cabins** pushes fresh decks into all active alt threads.\n"
                    "• *To enroll or remove guild alts, head to <#1577309362219782225>.*"
                ),
                color=0x1e3a5f,
            )

            if alts:
                alt_lines = []
                for alt in alts:
                    owner = f"<@{alt['owner_discord_id']}>" if alt.get("owner_discord_id") else "Officer"
                    th_ref = f"<#{alt['private_thread_id']}>" if alt.get("private_thread_id") else "No thread"
                    alt_lines.append(f"• **{alt.get('ign') or 'Alt'}** — Cabin: {th_ref} (Enrolled by {owner})")
                embed.add_field(name="📋 Currently Enrolled Alts", value="\n".join(alt_lines), inline=False)
            else:
                embed.add_field(name="📋 Currently Enrolled Alts", value="*No alt accounts currently enrolled.*", inline=False)

            embed.set_footer(text="The Casual AHAB • Boss Fleet Operations")
            view = ManageAltsView(self.db_path, self.logger, scheduler=self.scheduler)
            await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        except Exception as e:
            self.logger.exception("Error in btn_manage_alts: %s", e)
            await interaction.followup.send(f"❌ Failed to load Alt Account Operations: `{e}`", ephemeral=True)

    @discord.ui.button(
        label="View Fleet Queue Status (Officer Only)",
        style=discord.ButtonStyle.secondary,
        emoji="📊",
        custom_id="boss_hub_view_queue",
    )
    async def btn_view_queue(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        if not is_admin_or_officer(interaction.user):
            await interaction.followup.send("⛔ **Access Denied:** Viewing the fleet queue status is restricted to Fleet Officers.", ephemeral=True)
            return

        try:
            with get_db_connection(self.db_path) as conn:
                enrolled = get_all_enrolled_players(conn)

            embed = discord.Embed(
                title="🚢 Fleet Manifest & Queue Roster",
                description=(
                    f"**Grand Admiralty Fleet Operations in Veyra**\n\n"
                    f"• **Enrolled Voyagers**: `{len(enrolled)}` active account(s)\n"
                    f"• **Queue Concurrency**: `{getattr(self.scheduler, '_concurrency_limit', 3) if self.scheduler else 3} Voyagers parallel`\n"
                    f"• **Pacing**: `1.25s–1.5s` forced attack intervals"
                ),
                color=0x1e3a5f,
            )
            if not enrolled:
                embed.add_field(name="📋 Fleet Status", value="*No voyagers currently queued. The fleet rests safely in harbor.*", inline=False)
            else:
                lines = []
                for p in enrolled:
                    with get_db_connection(self.db_path) as conn:
                        cfg_map = get_boss_config(conn, p["discord_id"])
                    cnt = len([c for c in cfg_map.values() if c.enabled])
                    acc_did = str(p["discord_id"])
                    if acc_did.isdigit():
                        name_display = f"<@{acc_did}>"
                    else:
                        name_display = f"**{p.get('ign') or acc_did}**"
                    lines.append(f"• {name_display} — `{cnt}` boss target(s) enabled")

                chunks: List[str] = []
                current_chunk: List[str] = []
                current_len = 0
                for line in lines:
                    line_len = len(line) + (1 if current_chunk else 0)
                    if current_len + line_len > 1024 and current_chunk:
                        chunks.append("\n".join(current_chunk))
                        current_chunk = [line]
                        current_len = len(line)
                    else:
                        current_chunk.append(line)
                        current_len += line_len
                if current_chunk:
                    chunks.append("\n".join(current_chunk))

                for idx, chunk_val in enumerate(chunks[:25]):
                    field_name = "🚢 Active Fleet Voyagers" if idx == 0 else "🚢 Active Fleet Voyagers (contd.)"
                    embed.add_field(name=field_name, value=chunk_val, inline=False)

            embed.set_footer(text="The Casual AHAB • Admiral's Bridge")
            await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as e:
            self.logger.exception("Error in btn_view_queue: %s", e)
            await interaction.followup.send(f"❌ Failed to load Fleet Queue: `{e}`", ephemeral=True)


class BossFarmingCog(commands.Cog):
    """Cog managing boss farming commands and central channel views."""

    def __init__(self, bot: commands.Bot, config: Config, logger: logging.Logger):
        self.bot = bot
        self.config = config
        self.logger = logger
        self.scheduler = BossFarmScheduler(bot=bot, db_path=config.database.db_path, logger=logger)
        self.event_grinder = OlympusEventGrinder(
            db_path=config.database.db_path,
            logger=logger,
            report_callback=self._on_event_grinder_report,
            enable_background_loop=True,
        )
        self._hub_posted = False
        self._radar_client = VeyraClient(logger=logger)
        self._radar_msg_id: Optional[int] = None
        self._radar_task: Optional[asyncio.Task] = None
        self._scheduler_task: Optional[asyncio.Task] = None
        self._event_task: Optional[asyncio.Task] = None

    async def _on_event_grinder_report(self, state: Dict[str, Any], reason: str) -> None:
        await upsert_event_grinder_message(
            self.bot,
            self.config.database.db_path,
            self.logger,
            self.event_grinder,
            state=state,
        )

    async def _radar_loop(self) -> None:
        """Event-driven lifecycle loop.

        Wakes up ONLY at exact boss death windows and spawn windows.
        Zero polling, zero background HTTP hammering in between.
        """
        while not self.bot.is_closed():
            try:
                channel = self.bot.get_channel(RADAR_CHANNEL_ID)
                if not channel or not isinstance(channel, discord.TextChannel):
                    await asyncio.sleep(15)
                    continue

                embed, view, upcoming_ts, has_any_up, live_bosses = await build_boss_radar_embed(
                    self.config.database.db_path, self.logger, client=self._radar_client
                )

                # If Heralds are actively spawning (1..7 UP with >10h30m remaining), wait briefly so all 8 Herald waves
                # synchronize before dispatching fleet combat (prevents hitting Heralds 1-2 at a time across players).
                now_sync = int(time.time())
                for _sync_attempt in range(2):
                    alive_heralds = [k for k in ALL_HERALDS_KEYS if live_bosses.get(k, {}).get("is_alive")]
                    fresh_heralds = [
                        k for k in alive_heralds
                        if (live_bosses[k].get("death_ts", 0) - now_sync) > 37800
                    ]
                    if 0 < len(alive_heralds) < len(ALL_HERALDS_KEYS) and fresh_heralds:
                        self.logger.info(
                            "⏳ [Boss Event Loop] Detected %d/%d Heralds during spawn window. Waiting 8s for remaining Herald waves to synchronize...",
                            len(alive_heralds), len(ALL_HERALDS_KEYS)
                        )
                        await asyncio.sleep(8)
                        embed, view, upcoming_ts, has_any_up, live_bosses = await build_boss_radar_embed(
                            self.config.database.db_path, self.logger, client=self._radar_client
                        )
                    else:
                        break

                target_msg = None
                if getattr(self, "_radar_msg_id", None):
                    try:
                        target_msg = await channel.fetch_message(self._radar_msg_id)
                    except Exception:
                        self._radar_msg_id = None

                if not target_msg:
                    async for msg in channel.history(limit=25):
                        if msg.author == self.bot.user and msg.embeds and "Veyra World Boss Spawn" in (msg.embeds[0].title or ""):
                            target_msg = msg
                            self._radar_msg_id = msg.id
                            break

                # If the existing radar embed is older than 24 hours, delete and re-post so it stays at the active bottom of #wave-alerts
                if target_msg:
                    try:
                        age_secs = (datetime.now(timezone.utc) - target_msg.created_at).total_seconds()
                        if age_secs > 86400:
                            await target_msg.delete()
                            target_msg = None
                            self._radar_msg_id = None
                    except Exception:
                        pass

                if target_msg:
                    try:
                        await target_msg.edit(embed=embed, view=view)
                    except discord.HTTPException as he:
                        if getattr(he, "code", None) == 30046:
                            try:
                                await target_msg.delete()
                            except Exception:
                                pass
                            new_msg = await channel.send(embed=embed, view=view)
                            self._radar_msg_id = new_msg.id
                        else:
                            raise
                else:
                    new_msg = await channel.send(embed=embed, view=view)
                    self._radar_msg_id = new_msg.id

                # Dispatch clean role pings in #wave-alerts for newly spawned bosses
                await self._handle_wave_alerts_pings(channel, live_bosses)

                # Clear dead bosses from dispatched cache so fresh spawns are queued immediately upon resurrection
                if hasattr(self.scheduler, "_dispatched_spawns"):
                    for bk, b_info in live_bosses.items():
                        if not b_info.get("is_alive"):
                            self.scheduler._dispatched_spawns.pop(bk, None)

                # If any bosses are UP, trigger automated fleet queue dispatch to attack live targets
                if has_any_up:
                    self.logger.info("⚔️ [Boss Event Loop] Active bosses detected. Launching fleet queue dispatch.")
                    await self.scheduler.check_and_dispatch_spawns(live_bosses=live_bosses)

                # Refresh cabin views across all private cabin threads (now populated with latest live status)
                with get_db_connection(self.config.database.db_path) as conn:
                    enrolled_accs = get_all_enrolled_players(conn)
                for acc in enrolled_accs:
                    tid = acc.get("private_thread_id")
                    if tid:
                        th = channel.guild.get_thread(int(tid)) or self.bot.get_channel(int(tid))
                        if th:
                            asyncio.create_task(
                                refresh_thread_cabin_views(
                                    th, self.config.database.db_path, self.logger, acc["discord_id"], ign=acc.get("ign"), live_statuses=live_bosses
                                )
                            )

                # Calculate event-driven sleep directly until the next boss death, spawn, or phase change event
                now = int(time.time())
                all_events = upcoming_ts + get_upcoming_wave_milestones(now)
                future_events = [t for t in all_events if t > now]
                if future_events:
                    earliest = min(future_events)
                    # Sleep until next event window (minimum 10s, maximum 900s / 15m)
                    sleep_secs = max(10, min(900, earliest - now))
                    self.logger.info(
                        "⏰ [Boss Event Loop] Next boss event (death, spawn, or phase change) is at <t:%d:t> (in %d seconds / %.1f mins / %.2f hours). Sleeping until event window.",
                        earliest, sleep_secs, sleep_secs / 60.0, sleep_secs / 3600.0
                    )
                else:
                    sleep_secs = 300
                    self.logger.info("⏰ [Boss Event Loop] No upcoming events parsed. Sleeping 5 minutes.")

                await asyncio.sleep(sleep_secs)

            except asyncio.CancelledError:
                break
            except Exception as e:
                self.logger.warning("Boss Event Loop error: %s", e)
                await asyncio.sleep(30)

    async def _handle_wave_alerts_pings(self, channel: discord.TextChannel, live_bosses: Dict[str, Dict[str, Any]]) -> None:
        """Manages clean role pings in #wave-alerts for newly spawned bosses."""
        now = int(time.time())

        # -------------------------------------------------------------
        # 1. Baron & Generals: <@&1444649476273999956>
        # (Baron Drakzareth, Skarn, Vessir, Hrazz)
        # -------------------------------------------------------------
        baron_gens_keys = ["baron_drakzareth", "general_skarn", "general_vessir", "general_hrazz"]
        new_bg_spawn = False
        with get_db_connection(self.config.database.db_path) as conn:
            for bk in baron_gens_keys:
                b_info = live_bosses.get(bk)
                if b_info and b_info.get("is_alive"):
                    mid = b_info.get("monster_id") or str(b_info.get("death_ts", 0))
                    spawn_key = f"pinged_bg_{bk}_{mid}"
                    if not get_system_metadata(conn, spawn_key):
                        new_bg_spawn = True
                        set_system_metadata(conn, spawn_key, "1")

            if new_bg_spawn:
                old_id = get_system_metadata(conn, "last_ping_msg_id_baron_generals")
                if old_id:
                    try:
                        old_msg = await channel.fetch_message(int(old_id))
                        await old_msg.delete()
                    except Exception:
                        pass
                try:
                    new_msg = await channel.send("<@&1444649476273999956>")
                    set_system_metadata(conn, "last_ping_msg_id_baron_generals", str(new_msg.id))
                    self.logger.info("📢 Posted role ping <@&1444649476273999956> in #wave-alerts for Baron/Generals.")
                except Exception as e:
                    self.logger.error("Failed to post Baron/Generals ping: %s", e)

        # -------------------------------------------------------------
        # 2. Oceanus & Old Poseidon: <@&1432720950197227602>
        # -------------------------------------------------------------
        water_keys = ["oceanus", "old_poseidon"]
        new_water_spawn = False
        with get_db_connection(self.config.database.db_path) as conn:
            for bk in water_keys:
                b_info = live_bosses.get(bk)
                if b_info and b_info.get("is_alive"):
                    mid = b_info.get("monster_id") or str(b_info.get("death_ts", 0))
                    spawn_key = f"pinged_water_{bk}_{mid}"
                    if not get_system_metadata(conn, spawn_key):
                        new_water_spawn = True
                        set_system_metadata(conn, spawn_key, "1")

            if new_water_spawn:
                old_id = get_system_metadata(conn, "last_ping_msg_id_water_titans")
                if old_id:
                    try:
                        old_msg = await channel.fetch_message(int(old_id))
                        await old_msg.delete()
                    except Exception:
                        pass
                try:
                    new_msg = await channel.send("<@&1502515706183290910>")
                    set_system_metadata(conn, "last_ping_msg_id_water_titans", str(new_msg.id))
                    self.logger.info("📢 Posted role ping <@&1502515706183290910> (@Gate2) in #wave-alerts for Water Titans.")
                except Exception as e:
                    self.logger.error("Failed to post Water Titans ping: %s", e)

        # -------------------------------------------------------------
        # 3. All Heralds & Gods: <@&1502515706183290910>
        # (Wait until ALL 8 Heralds AND any scheduled Gods are spawned)
        # -------------------------------------------------------------
        alive_heralds = [k for k in ALL_HERALDS_KEYS if live_bosses.get(k, {}).get("is_alive")]
        if len(alive_heralds) == 8:
            due_gods = []
            for gk in ALL_GODS_KEYS:
                g_info = live_bosses.get(gk)
                if g_info:
                    death_ts = g_info.get("death_ts", 0)
                    spawn_ts = g_info.get("spawn_ts", 0)
                    if g_info.get("is_alive") and death_ts - now > 40 * 3600:
                        due_gods.append(gk)
                    elif not g_info.get("is_alive") and spawn_ts > 0 and abs(spawn_ts - now) < 7200:
                        due_gods.append(gk)

            all_due_gods_alive = all(live_bosses.get(gk, {}).get("is_alive") for gk in due_gods)

            if all_due_gods_alive:
                window_key = f"pinged_heralds_gods_window_{now // 43200}"
                with get_db_connection(self.config.database.db_path) as conn:
                    if not get_system_metadata(conn, window_key):
                        set_system_metadata(conn, window_key, "1")
                        old_id = get_system_metadata(conn, "last_ping_msg_id_heralds_gods")
                        if old_id:
                            try:
                                old_msg = await channel.fetch_message(int(old_id))
                                await old_msg.delete()
                            except Exception:
                                pass
                        try:
                            new_msg = await channel.send("<@&1432720950197227602>")
                            set_system_metadata(conn, "last_ping_msg_id_heralds_gods", str(new_msg.id))
                            self.logger.info("📢 Posted role ping <@&1432720950197227602> (@Olympians) in #wave-alerts for All Heralds & Gods.")
                        except Exception as e:
                            self.logger.error("Failed to post Heralds & Gods ping: %s", e)

    async def ensure_hub_message(self) -> None:
        """Ensures the persistent button hub in 1565883484566855690 and live boss radar in 1511785496328671263."""
        try:
            channel = self.bot.get_channel(FARM_CHANNEL_ID)
            if not channel or not isinstance(channel, discord.TextChannel):
                return

            view = BossFarmingHubView(self.config.database.db_path, self.logger, scheduler=self.scheduler)
            self.bot.add_view(view)
            self.bot.add_view(BossDashboardView(self.config.database.db_path, self.logger, scheduler=self.scheduler))
            self.bot.add_view(EventGrinderView(self.config.database.db_path, self.logger, grinder=self.event_grinder))

            deck_embed = discord.Embed(
                title="⚔️ THE CASUAL AHAB • BOSS FLEET COMMAND DECK",
                description=(
                    "Ahoy, Voyagers! Ishmael sails out automatically on every Wave Boss window across Veyra "
                    "so ye never miss daily loot or XP caps.\n\n"
                    "All targets, presets, and battle reports live inside yer private cabin thread."
                ),
                color=0x1e3a5f,
            )
            deck_embed.add_field(
                name="🧭 Chart Yer Course",
                value=(
                    "1. Connect yer account first in <#1577309362219782225> (ID & Password or Cookies).\n"
                    "2. Click **`⚔️ Open / Create My Command Deck`** below to open yer private cabin.\n"
                    "3. Click **`⚔️ Snapshot Presets`** inside yer cabin to sync in-game Quick Sets.\n"
                    "4. Pick yer bosses, assign presets, and set yer damage caps!"
                ),
                inline=False,
            )
            deck_embed.add_field(
                name="📖 Fleet Manuals & Guides",
                value="• Full Wave Boss & Vault walkthrough: <#1566144796618391743>\n• Account & Alt registration: <#1577309362219782225>",
                inline=False,
            )
            deck_embed.set_footer(text="The Casual AHAB • Harbor Master of Veyra")

            # Check last 30 messages in farm channel for existing hub deck, and purge any stray dashboard or radar messages
            deck_msg = None
            async for msg in channel.history(limit=30):
                if msg.author == self.bot.user and msg.embeds:
                    t = msg.embeds[0].title or ""
                    if "Boss Farming Live Fleet Dashboard" in t or "Veyra World Boss Spawn" in t:
                        try:
                            await msg.delete()
                        except Exception:
                            pass
                    elif "THE CASUAL AHAB • BOSS FLEET" in t:
                        deck_msg = msg

            if deck_msg:
                await deck_msg.edit(embed=deck_embed, view=view)
            else:
                await channel.send(embed=deck_embed, view=view)

            # Ensure Live Radar Message in radar channel (1511785496328671263)
            radar_channel = self.bot.get_channel(RADAR_CHANNEL_ID)
            if radar_channel and isinstance(radar_channel, discord.TextChannel):
                radar_embed, radar_view, _, _, _ = await build_boss_radar_embed(
                    self.config.database.db_path, self.logger, client=self._radar_client
                )
                radar_msg = None
                async for r_msg in radar_channel.history(limit=25):
                    if r_msg.author == self.bot.user and r_msg.embeds and "Veyra World Boss Spawn" in (r_msg.embeds[0].title or ""):
                        radar_msg = r_msg
                        break
                if radar_msg:
                    try:
                        age_secs = (datetime.now(timezone.utc) - radar_msg.created_at).total_seconds()
                        if age_secs > 86400:
                            await radar_msg.delete()
                            radar_msg = None
                    except Exception:
                        pass
                if radar_msg:
                    self._radar_msg_id = radar_msg.id
                    await radar_msg.edit(embed=radar_embed, view=radar_view)
                else:
                    new_radar = await radar_channel.send(embed=radar_embed, view=radar_view)
                    self._radar_msg_id = new_radar.id

            self._hub_posted = True
            self.logger.info("✅ Ensured persistent Boss Farming Hub in #%s and Live Radar in #%s", FARM_CHANNEL_ID, RADAR_CHANNEL_ID)

            # Synchronize thread names to match in-game names (IGN) & update cabin views
            with get_db_connection(self.config.database.db_path) as conn:
                enrolled_accs = get_all_enrolled_players(conn)
            for acc in enrolled_accs:
                tid = acc.get("private_thread_id")
                ign = acc.get("ign")
                if tid:
                    th = channel.get_thread(int(tid)) or self.bot.get_channel(int(tid))
                    if not th:
                        try:
                            th = await self.bot.fetch_channel(int(tid))
                        except Exception as fe:
                            self.logger.debug("Could not fetch thread %s: %s", tid, fe)
                    if th and hasattr(th, "edit") and ign and th.name != f"⚔️ {ign}":
                        try:
                            await th.edit(name=f"⚔️ {ign}")
                            self.logger.info("Renamed private cabin thread %s to '⚔️ %s'", tid, ign)
                        except Exception as te:
                            self.logger.warning("Could not rename thread %s to %s: %s", tid, ign, te)
                    if th:
                        is_managed = bool(acc.get("owner_discord_id") or not str(acc["discord_id"]).isdigit())
                        if is_managed and isinstance(th, discord.Thread):
                            asyncio.create_task(add_all_officers_to_thread(th, channel.guild, self.logger))
                        asyncio.create_task(refresh_thread_cabin_views(th, self.config.database.db_path, self.logger, acc["discord_id"], ign=ign))
                        if str(acc["discord_id"]) == EVENT_GRINDER_TARGET_DID:
                            asyncio.create_task(
                                upsert_event_grinder_message(
                                    self.bot,
                                    self.config.database.db_path,
                                    self.logger,
                                    self.event_grinder,
                                )
                            )

            # Launch periodic radar task if not active
            if self._radar_task is None or self._radar_task.done():
                self._radar_task = asyncio.create_task(self._radar_loop())

            # Launch periodic scheduler monitor task if not active
            if self._scheduler_task is None or self._scheduler_task.done():
                self._scheduler_task = asyncio.create_task(self.scheduler.start_loop())

            # Launch lowest-priority Captain-only Olympus event grinder loop
            if self._event_task is None or self._event_task.done():
                self._event_task = asyncio.create_task(self.event_grinder.start_loop())

        except Exception as e:
            self.logger.warning("Could not ensure boss farming hub message: %s", e)

    @app_commands.command(name="boss_setup", description="Spawns your private boss farming setup dashboard.")
    async def cmd_boss_setup(self, interaction: discord.Interaction) -> None:
        """Slash command backup for opening the private command deck."""
        view = BossFarmingHubView(self.config.database.db_path, self.logger, scheduler=self.scheduler)
        await view.btn_open_deck.callback(interaction)  # type: ignore

    @app_commands.command(name="cookie_guide", description="Shows instructions on how to find your DemonicScans session cookies.")
    async def cmd_cookie_guide(self, interaction: discord.Interaction) -> None:
        """Slash command to view the Session Cookie Guide."""
        embed = build_cookie_guide_embed()
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    pass


def build_event_grinder_embed(state: Dict[str, Any]) -> discord.Embed:
    """Build the unified Captain-only Olympus 10-Slash Event report embed."""
    enabled = bool(state.get("enabled"))
    status = str(state.get("status") or ("IDLE" if enabled else "OFF")).upper()
    active_wave = state.get("active_wave")

    if status == "COMPLETED":
        status_line = "✅ **Status:** Completed All Olympus Waves"
        color = discord.Color.green()
    elif not enabled or status == "OFF":
        status_line = "🔴 **Status:** OFF (Paused)"
        color = discord.Color.dark_grey()
    elif status == "YIELDED":
        status_line = "⏸️ **Status:** Yielding to Higher-Priority Farming"
        color = discord.Color.gold()
    elif status == "OUT_OF_STAMINA":
        status_line = "💤 **Status:** Out of Stamina & LSPs (Waiting)"
        color = discord.Color.orange()
    elif status == "WAITING_AUTODIE":
        status_line = "⏳ **Status:** Waiting Auto-Die Timer"
        color = discord.Color.blurple()
    elif status == "RUNNING" and active_wave:
        status_line = f"🟢 **Status:** Running — Wave {active_wave}"
        color = discord.Color.green()
    else:
        status_line = "🟢 **Status:** Armed (Running when Idle)"
        color = discord.Color.blurple()

    lines: List[str] = [
        status_line,
        (
            f"⚔️ **Power Slashes:** `{int(state.get('total_attacks') or 0):,}` • "
            f"⚡ **Stamina:** `{int(state.get('total_stamina') or 0):,}` • "
            f"🪙 **Auto-Loot LvUps:** `{int(state.get('auto_loot_level_ups') or 0)}` • "
            f"🧪 **LSP:** `{int(state.get('lsps_used') or 0)}`"
        ),
        "",
    ]

    waves = state.get("waves") or {}
    for wdef in EVENT_OLYMPUS_WAVES:
        wnum = wdef["wave"]
        domain = wdef["domain"]
        wstate = waves.get(str(wnum)) or {}
        if wstate.get("done"):
            lines.append(f"✅ **{domain}'s Wave (W{wnum}) — Done**")
            continue
        mobs = wstate.get("mobs") or {}
        if not mobs:
            marker = "🔥" if active_wave == wnum and enabled else "⏳"
            lines.append(f"{marker} **{domain}'s Wave (W{wnum})** — Pending")
            continue
        mob_parts = []
        for _, mrec in mobs.items():
            kills = int(mrec.get("kills") or 0)
            mname = str(mrec.get("display_name") or "Mob")
            mark = "✅" if kills >= EVENT_MOB_TARGET_KILLS else "•"
            mob_parts.append(f"  {mark} **{mname}:** `{kills:,}/{EVENT_MOB_TARGET_KILLS:,}`")
        lines.append(f"⚔️ **{domain}'s Wave (W{wnum})**")
        lines.extend(mob_parts)

    embed = discord.Embed(
        title="🏹 Olympus 10-Slash Event Tracker",
        description="\n".join(lines)[:4000],
        color=color,
    )
    embed.set_footer(text="The Casual AHAB • Captain-Only Lowest Priority • Power Slash (100M / mob)")
    return embed


class EventGrinderView(discord.ui.View):
    """Persistent toggle button attached directly to the Captain's unified Event report."""

    def __init__(
        self,
        db_path: str,
        logger: logging.Logger,
        grinder: Optional[OlympusEventGrinder] = None,
        enabled: bool = False,
    ) -> None:
        super().__init__(timeout=None)
        self.db_path = db_path
        self.logger = logger
        self.grinder = grinder
        self.btn_toggle.label = f"Olympus Event: {'ON' if enabled else 'OFF'}"
        self.btn_toggle.style = discord.ButtonStyle.success if enabled else discord.ButtonStyle.secondary

    @discord.ui.button(
        label="Olympus Event: OFF",
        style=discord.ButtonStyle.secondary,
        emoji="🏹",
        custom_id="boss_event_grinder_toggle",
        row=0,
    )
    async def btn_toggle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if str(interaction.user.id) != EVENT_GRINDER_TARGET_DID:
            await interaction.response.send_message(
                "❌ This event grinder is restricted to the Captain only.",
                ephemeral=True,
            )
            return

        with get_db_connection(self.db_path) as conn:
            state = load_event_grinder_state(conn)
            new_enabled = not bool(state.get("enabled"))
            state["enabled"] = new_enabled
            state["status"] = "IDLE" if new_enabled else "OFF"
            save_event_grinder_state(conn, state)

        emb = build_event_grinder_embed(state)
        view = EventGrinderView(self.db_path, self.logger, grinder=self.grinder, enabled=new_enabled)
        await interaction.response.edit_message(embed=emb, view=view)
        if new_enabled and self.grinder is not None:
            asyncio.create_task(self.grinder.run_once())


async def upsert_event_grinder_message(
    bot: Optional[commands.Bot],
    db_path: str,
    logger: logging.Logger,
    grinder: Optional[OlympusEventGrinder] = None,
    state: Optional[Dict[str, Any]] = None,
) -> Optional[discord.Message]:
    """Post or edit the single Captain-only unified Olympus Event embed inside the Boss thread."""
    if bot is None:
        return None
    with get_db_connection(db_path) as conn:
        if state is None:
            state = load_event_grinder_state(conn)
        row = conn.execute(
            "SELECT private_thread_id FROM boss_farm_accounts WHERE discord_id = ?",
            (EVENT_GRINDER_TARGET_DID,),
        ).fetchone()
        tid = str(row["private_thread_id"] or "").strip() if row else ""

    if not tid.isdigit():
        return None

    thread = bot.get_channel(int(tid))
    if thread is None:
        try:
            thread = await bot.fetch_channel(int(tid))
        except Exception:
            return None
    if not isinstance(thread, (discord.Thread, discord.TextChannel)):
        return None

    emb = build_event_grinder_embed(state)
    view = EventGrinderView(db_path, logger, grinder=grinder, enabled=bool(state.get("enabled")))
    msg_id = str(state.get("message_id") or "").strip()

    if msg_id.isdigit():
        try:
            existing = await thread.fetch_message(int(msg_id))
            await existing.edit(embed=emb, view=view)
            return existing
        except Exception:
            pass

    try:
        sent = await thread.send(embed=emb, view=view)
        with get_db_connection(db_path) as conn:
            latest = load_event_grinder_state(conn)
            latest["message_id"] = str(sent.id)
            save_event_grinder_state(conn, latest)
        return sent
    except Exception as err:
        logger.debug("Failed posting Captain Olympus Event embed: %s", err)
        return None
