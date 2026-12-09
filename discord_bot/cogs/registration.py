"""Centralized Voyager Vault & Registration Cog for Ishmael (Channel 1577309362219782225).

All new personal accounts and officer-managed guild alt accounts are registered
and updated here, then accessed inside the Wave Boss, Quests, and Dungeon hubs.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Dict, List, Optional

import discord
from discord.ext import commands

from database.connection import get_db_connection
from discord_bot.bot import ISHMAEL_USER_ROLE_ID, ensure_ishmael_user_role, is_admin_or_officer
from dungeon_farming.repository import init_dungeon_farming_tables
from farming.client import VeyraClient
from farming.repository import (
    get_player_account,
    init_boss_farming_tables,
    save_player_account,
)
from quests.models import QUESTS_CHANNEL_ID
from quests.repository import init_quest_tables

logger = logging.getLogger(__name__)

REGISTRATION_CHANNEL_ID = 1577309362219782225
BOSS_FARM_CHANNEL_ID = 1565883484566855690
DUNGEON_FARM_CHANNEL_ID = 1578186702537887904
COOKIE_GUIDE_CHANNEL_ID = 1566762703580700722


def _parse_registration_cookies(raw_cookie: str, demon_id_fallback: str = "") -> Dict[str, str]:
    """Parse pasted JSON dict, Netscape cookie array, semicolon string, or raw demontemp token."""
    raw = str(raw_cookie or "").strip()
    if not raw and not demon_id_fallback:
        return {}

    cookies: Dict[str, str] = {}
    if raw.startswith("{"):
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                cookies = {str(k).strip(): str(v).strip() for k, v in loaded.items() if str(k).strip()}
        except Exception:
            cookies = {}
    elif raw.startswith("["):
        try:
            arr = json.loads(raw)
            if isinstance(arr, list):
                for item in arr:
                    if isinstance(item, dict) and item.get("name"):
                        cookies[str(item["name"]).strip()] = str(item.get("value") or "").strip()
        except Exception:
            cookies = {}
    elif "=" in raw:
        for pair in raw.split(";"):
            if "=" in pair:
                k, v = pair.strip().split("=", 1)
                ks = k.strip()
                if ks:
                    cookies[ks] = v.strip()
    elif raw:
        # Raw demontemp token passed directly
        cookies["demontemp"] = raw

    if demon_id_fallback and "demon" not in cookies:
        cookies["demon"] = demon_id_fallback.strip()
    return cookies


def build_registration_hub_embed() -> discord.Embed:
    """Build the cohesive Harbor Master / Voyager Vault Registration embed."""
    embed = discord.Embed(
        title="🔐 THE CASUAL AHAB • VOYAGER VAULT & REGISTRATION",
        description=(
            "Ahoy, Voyagers! Register your DemonicScans account once in **Ishmael's Vault** "
            "to unlock autonomous **Wave Bosses**, **In-Game Quests**, and **Guild Dungeons**.\n\n"
            "*New personal accounts and guild alts can only be added or updated from this harbor.*"
        ),
        color=0x1E3A5F,
    )
    embed.add_field(
        name="🔒 1. Security & Vault Methods",
        value=(
            "• **ID & Password (Recommended):** Never expires automatically — seamless login even after browser sign-outs.\n"
            "• **Session Cookies (`demon` & `demontemp`):** Maximum privacy *(password never stored)*, though clicking *Log Out* in your browser invalidates the session.\n"
            "• **Encrypted & Isolated:** Secrets are AES-encrypted locally; Ishmael never touches your inventory, gold, or account settings.\n"
            f"🍪 *Need help finding cookies? See <#{COOKIE_GUIDE_CHANNEL_ID}>.*"
        ),
        inline=False,
    )
    embed.add_field(
        name="⚓ 2. Open Your Decks in 3 Easy Steps",
        value=(
            f"1️⃣ Click **`🔐 Register`** below to verify your Voyager account (officers can use **`👥 Manage Alts`**).\n"
            f"2️⃣ Open your private deck in whichever system you want:\n"
            f"   • **Wave Bosses:** <#{BOSS_FARM_CHANNEL_ID}>\n"
            f"   • **In-Game Quests:** <#{QUESTS_CHANNEL_ID}>\n"
            f"   • **Guild Dungeons:** <#{DUNGEON_FARM_CHANNEL_ID}>\n"
            "3️⃣ Click **`⚔️ Snapshot Presets`** inside Boss or Dungeon decks and arm your targets!"
        ),
        inline=False,
    )
    embed.set_footer(text="The Casual AHAB • Harbor Master of Veyra")
    return embed


async def _grant_pirates_role_and_reply(
    interaction: discord.Interaction,
    ign: str,
    method_label: str,
) -> None:
    """Grant the Pirates role (ISHMAEL_USER_ROLE_ID) and send the registration confirmation embed."""
    role_granted = False
    try:
        role_granted = await ensure_ishmael_user_role(
            interaction.client,
            interaction.user.id,
            guild=interaction.guild,
            reason="Voyager Vault Registration (Pirates Role)",
            logger=logger,
        )
    except Exception as role_err:
        logger.warning("Failed granting Pirates role (%s) to %s: %s", ISHMAEL_USER_ROLE_ID, interaction.user.id, role_err)

    role_line = (
        f"🏴‍☠️ **Pirates Role:** Granted (<@&{ISHMAEL_USER_ROLE_ID}>)"
        if role_granted
        else f"⚠️ **Pirates Role:** Could not auto-assign <@&{ISHMAEL_USER_ROLE_ID}> (check bot role hierarchy)."
    )
    embed = discord.Embed(
        title="✅ Voyager Vault Connected!",
        description=(
            f"Welcome aboard, **{ign}**! Your **{method_label}** credentials are verified and safely stored.\n"
            f"{role_line}\n\n"
            "**Next — Open Your Command Decks:**\n"
            f"• **Wave Bosses:** <#{BOSS_FARM_CHANNEL_ID}>\n"
            f"• **In-Game Quests:** <#{QUESTS_CHANNEL_ID}>\n"
            f"• **Guild Dungeons:** <#{DUNGEON_FARM_CHANNEL_ID}>"
        ),
        color=discord.Color.green(),
    )
    embed.set_footer(text="The Casual AHAB • Harbor Master of Veyra")
    await interaction.followup.send(embed=embed, ephemeral=True)


class VaultPasswordModal(discord.ui.Modal, title="🔐 Register with ID & Password"):
    """Register or update a personal account using DemonicScans email & password."""

    email_input = discord.ui.TextInput(
        label="DemonicScans Email / Username",
        placeholder="e.g. voyager_email@gmail.com",
        style=discord.TextStyle.short,
        required=True,
        min_length=3,
        max_length=150,
    )
    password_input = discord.ui.TextInput(
        label="DemonicScans Password",
        placeholder="Your DemonicScans password",
        style=discord.TextStyle.short,
        required=True,
        min_length=1,
        max_length=200,
    )

    def __init__(self, db_path: str, base_url: str) -> None:
        super().__init__()
        self.db_path = db_path
        self.base_url = base_url

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        email_val = self.email_input.value.strip()
        pass_val = self.password_input.value.strip()

        client = VeyraClient(base_url=self.base_url, logger=logger)
        ok = await client.authenticate_with_credentials(email_val, pass_val)
        if not ok:
            embed = discord.Embed(
                title="❌ Authentication Failed",
                description=(
                    "DemonicScans rejected that email and password.\n\n"
                    "• Double-check for typos and verify your account if prompted.\n"
                    "• Alternatively, register using **Session Cookies** instead."
                ),
                color=discord.Color.red(),
            )
            embed.set_footer(text="The Casual AHAB • Harbor Master of Veyra")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        ign = await client.fetch_player_ign()
        if not ign:
            demon_val = client.session.cookies.get("demon", "")
            ign = f"Voyager-{demon_val[:6]}" if demon_val else interaction.user.display_name

        did = str(interaction.user.id)
        with get_db_connection(self.db_path) as conn:
            init_boss_farming_tables(conn)
            existing = get_player_account(conn, did) or {}
            save_player_account(
                conn,
                discord_id=did,
                auth_type="credentials",
                cookies=None,
                username=email_val,
                password=pass_val,
                private_thread_id=existing.get("private_thread_id"),
                ign=ign,
                owner_discord_id=existing.get("owner_discord_id"),
            )

        await _grant_pirates_role_and_reply(interaction, ign, "ID & Password")


class VaultCookiesModal(discord.ui.Modal, title="🍪 Register with Session Cookies"):
    """Register or update a personal account using DemonicScans session cookies."""

    demon_input = discord.ui.TextInput(
        label="Cookie 1: 'demon' (Numeric Player ID)",
        placeholder="e.g. 12345",
        style=discord.TextStyle.short,
        required=True,
        max_length=64,
    )
    demontemp_input = discord.ui.TextInput(
        label="Cookie 2: 'demontemp' (32-char Session Token)",
        placeholder="Paste demontemp value (or JSON cookie export)",
        style=discord.TextStyle.paragraph,
        required=True,
        max_length=2000,
    )

    def __init__(self, db_path: str, base_url: str) -> None:
        super().__init__()
        self.db_path = db_path
        self.base_url = base_url

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        cookies = _parse_registration_cookies(self.demontemp_input.value, demon_id_fallback=self.demon_input.value.strip())
        if not cookies or not cookies.get("demontemp"):
            await interaction.followup.send("❌ Could not parse valid `demon` / `demontemp` cookies.", ephemeral=True)
            return

        client = VeyraClient(base_url=self.base_url, logger=logger)
        client.set_cookies(cookies)
        if not await client.verify_session():
            embed = discord.Embed(
                title="❌ Cookie Verification Failed",
                description=(
                    "DemonicScans rejected these session cookies *(expired or mistyped)*.\n\n"
                    f"• Grab fresh `demon` and `demontemp` values from <#{COOKIE_GUIDE_CHANNEL_ID}> *(never click Log Out in your browser)*."
                ),
                color=discord.Color.red(),
            )
            embed.set_footer(text="The Casual AHAB • Harbor Master of Veyra")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        ign = await client.fetch_player_ign()
        if not ign:
            demon_val = cookies.get("demon", "")
            ign = f"Voyager-{demon_val[:6]}" if demon_val else interaction.user.display_name

        did = str(interaction.user.id)
        with get_db_connection(self.db_path) as conn:
            init_boss_farming_tables(conn)
            existing = get_player_account(conn, did) or {}
            save_player_account(
                conn,
                discord_id=did,
                auth_type="cookies",
                cookies=cookies,
                username=None,
                password=None,
                private_thread_id=existing.get("private_thread_id"),
                ign=ign,
                owner_discord_id=existing.get("owner_discord_id"),
            )

        await _grant_pirates_role_and_reply(interaction, ign, "Session Cookies")


class RegisterVaultChoiceView(discord.ui.View):
    """Ephemeral choice view for ID & Password vs Session Cookies."""

    def __init__(self, db_path: str, base_url: str = "https://demonicscans.org") -> None:
        super().__init__(timeout=180)
        self.db_path = db_path
        self.base_url = base_url

    @staticmethod
    def build_embed() -> discord.Embed:
        embed = discord.Embed(
            title="🔐 Choose Registration Method",
            description=(
                "Select how Ishmael connects to your DemonicScans account:\n\n"
                "**1️⃣ ID & Password (Recommended)**\n"
                "• **Upside:** Never expires automatically; seamless auto-login even if you log out in your browser.\n"
                "• **Downside:** Requires entering your DemonicScans credentials *(AES-encrypted locally)*.\n\n"
                "**2️⃣ Session Cookies (`demon` & `demontemp`)**\n"
                "• **Upside:** Maximum privacy — your password is never shared or stored.\n"
                "• **Downside:** Clicking *Log Out* on DemonicScans invalidates the session until you paste fresh cookies."
            ),
            color=discord.Color.blue(),
        )
        embed.set_footer(text="The Casual AHAB • Harbor Master of Veyra")
        return embed

    @discord.ui.button(label="Register with ID & Password", style=discord.ButtonStyle.primary, emoji="🔑", custom_id="vault_choice_creds")
    async def btn_creds(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(VaultPasswordModal(self.db_path, self.base_url))

    @discord.ui.button(label="Register with Session Cookies", style=discord.ButtonStyle.secondary, emoji="🍪", custom_id="vault_choice_cookies")
    async def btn_cookies(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(VaultCookiesModal(self.db_path, self.base_url))


class AddVaultAltPasswordModal(discord.ui.Modal, title="👥 Enroll Guild Alt (ID & Pass)"):
    email_input = discord.ui.TextInput(label="DemonicScans Email / Username", style=discord.TextStyle.short, required=True, max_length=150)
    password_input = discord.ui.TextInput(label="DemonicScans Password", style=discord.TextStyle.short, required=True, max_length=200)

    def __init__(self, db_path: str, base_url: str) -> None:
        super().__init__()
        self.db_path = db_path
        self.base_url = base_url

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        email_val = self.email_input.value.strip()
        pass_val = self.password_input.value.strip()
        client = VeyraClient(base_url=self.base_url, logger=logger)
        if not await client.authenticate_with_credentials(email_val, pass_val):
            await interaction.followup.send("❌ Alt login failed — verify email & password.", ephemeral=True)
            return

        ign = await client.fetch_player_ign()
        if not ign:
            demon_val = client.session.cookies.get("demon", "")
            ign = f"Voyager-{demon_val[:6]}" if demon_val else "Guild-Alt"

        with get_db_connection(self.db_path) as conn:
            init_boss_farming_tables(conn)
            existing = conn.execute("SELECT private_thread_id FROM boss_farm_accounts WHERE ign = ? OR discord_id = ?", (ign, ign)).fetchone()
            save_player_account(
                conn,
                discord_id=ign,
                auth_type="credentials",
                cookies=None,
                username=email_val,
                password=pass_val,
                private_thread_id=(existing["private_thread_id"] if existing else None),
                ign=ign,
                owner_discord_id=str(interaction.user.id),
            )

        await interaction.followup.send(
            f"✅ Guild alt **{ign}** enrolled in the Vault!\n"
            f"Officers can now open its decks via **Manage Alts** in <#{BOSS_FARM_CHANNEL_ID}>, <#{QUESTS_CHANNEL_ID}>, or <#{DUNGEON_FARM_CHANNEL_ID}>.",
            ephemeral=True,
        )


class AddVaultAltCookiesModal(discord.ui.Modal, title="👥 Enroll Guild Alt (Cookies)"):
    demon_input = discord.ui.TextInput(label="Cookie 1: 'demon' (Numeric Player ID)", style=discord.TextStyle.short, required=True, max_length=64)
    demontemp_input = discord.ui.TextInput(label="Cookie 2: 'demontemp' (Session Token)", style=discord.TextStyle.paragraph, required=True, max_length=2000)

    def __init__(self, db_path: str, base_url: str) -> None:
        super().__init__()
        self.db_path = db_path
        self.base_url = base_url

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        cookies = _parse_registration_cookies(self.demontemp_input.value, demon_id_fallback=self.demon_input.value.strip())
        if not cookies or not cookies.get("demontemp"):
            await interaction.followup.send("❌ Could not parse valid `demon` / `demontemp` cookies.", ephemeral=True)
            return

        client = VeyraClient(base_url=self.base_url, logger=logger)
        client.set_cookies(cookies)
        if not await client.verify_session():
            await interaction.followup.send("❌ Alt cookie verification failed.", ephemeral=True)
            return

        ign = await client.fetch_player_ign()
        if not ign:
            demon_val = cookies.get("demon", "")
            ign = f"Voyager-{demon_val[:6]}" if demon_val else "Guild-Alt"

        with get_db_connection(self.db_path) as conn:
            init_boss_farming_tables(conn)
            existing = conn.execute("SELECT private_thread_id FROM boss_farm_accounts WHERE ign = ? OR discord_id = ?", (ign, ign)).fetchone()
            save_player_account(
                conn,
                discord_id=ign,
                auth_type="cookies",
                cookies=cookies,
                username=None,
                password=None,
                private_thread_id=(existing["private_thread_id"] if existing else None),
                ign=ign,
                owner_discord_id=str(interaction.user.id),
            )

        await interaction.followup.send(
            f"✅ Guild alt **{ign}** enrolled in the Vault via Session Cookies!\n"
            f"Officers can now open its decks via **Manage Alts** in <#{BOSS_FARM_CHANNEL_ID}>, <#{QUESTS_CHANNEL_ID}>, or <#{DUNGEON_FARM_CHANNEL_ID}>.",
            ephemeral=True,
        )


class AddVaultAltChoiceView(discord.ui.View):
    def __init__(self, db_path: str, base_url: str) -> None:
        super().__init__(timeout=180)
        self.db_path = db_path
        self.base_url = base_url

    @discord.ui.button(label="Enroll Alt (ID & Password)", style=discord.ButtonStyle.primary, emoji="🔑", custom_id="vault_alt_creds")
    async def btn_creds(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(AddVaultAltPasswordModal(self.db_path, self.base_url))

    @discord.ui.button(label="Enroll Alt (Session Cookies)", style=discord.ButtonStyle.secondary, emoji="🍪", custom_id="vault_alt_cookies")
    async def btn_cookies(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(AddVaultAltCookiesModal(self.db_path, self.base_url))


class ManageVaultAltsView(discord.ui.View):
    """Officer-only Vault Alt management view in Registration Channel 1577309362219782225."""

    def __init__(self, db_path: str, base_url: str = "https://demonicscans.org") -> None:
        super().__init__(timeout=180)
        self.db_path = db_path
        self.base_url = base_url

        with get_db_connection(self.db_path) as conn:
            init_boss_farming_tables(conn)
            rows = conn.execute(
                "SELECT discord_id, ign FROM boss_farm_accounts "
                "WHERE owner_discord_id IS NOT NULL OR discord_id LIKE 'alt_%' OR NOT (discord_id GLOB '[0-9]*') "
                "ORDER BY ign ASC;"
            ).fetchall()
            alts = [dict(r) for r in rows]

        if alts:
            opts = [
                discord.SelectOption(
                    label=f"Remove {alt.get('ign') or alt['discord_id']}"[:80],
                    value=str(alt["discord_id"]),
                    description="Unenroll guild alt from Ishmael's Vault",
                    emoji="🗑️",
                )
                for alt in alts[:25]
            ]
            sel = discord.ui.Select(placeholder="🗑️ Remove an enrolled alt account...", options=opts, row=1)
            sel.callback = self._on_remove_alt
            self.add_item(sel)

    @discord.ui.button(label="Add Alt Account", style=discord.ButtonStyle.success, emoji="➕", row=0)
    async def btn_add_alt(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=RegisterVaultChoiceView.build_embed(),
            view=AddVaultAltChoiceView(self.db_path, self.base_url),
            ephemeral=True,
        )

    async def _on_remove_alt(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        alt_id = str(interaction.data["values"][0])  # type: ignore[index]
        with get_db_connection(self.db_path) as conn:
            init_boss_farming_tables(conn)
            init_quest_tables(conn)
            init_dungeon_farming_tables(conn)
            row = conn.execute("SELECT ign FROM boss_farm_accounts WHERE discord_id = ?;", (alt_id,)).fetchone()
            alt_ign = row["ign"] if row else alt_id
            for tbl in (
                "boss_farm_accounts",
                "boss_farm_configs",
                "boss_presets",
                "boss_farm_runs",
                "quest_farm_configs",
                "dungeon_farm_configs",
            ):
                try:
                    conn.execute(f"DELETE FROM {tbl} WHERE discord_id = ?;", (alt_id,))
                except Exception:
                    pass
            conn.commit()
        await interaction.followup.send(f"🗑️ Guild alt **{alt_ign}** has been removed from Ishmael's Vault.", ephemeral=True)


class RegistrationHubView(discord.ui.View):
    """Persistent public registration deck in channel 1577309362219782225."""

    def __init__(self, db_path: str = "data/ishmael.db", base_url: str = "https://demonicscans.org") -> None:
        super().__init__(timeout=None)
        self.db_path = db_path
        self.base_url = base_url

    @discord.ui.button(label="Register", style=discord.ButtonStyle.success, emoji="🔐", custom_id="reg_hub_register", row=0)
    async def btn_register(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog = interaction.client.get_cog("RegistrationCog")
        db_path = getattr(cog, "db_path", self.db_path)
        base_url = getattr(cog, "base_url", self.base_url)
        await interaction.response.send_message(
            embed=RegisterVaultChoiceView.build_embed(),
            view=RegisterVaultChoiceView(db_path=db_path, base_url=base_url),
            ephemeral=True,
        )

    @discord.ui.button(label="Manage Alts (Officer Only)", style=discord.ButtonStyle.secondary, emoji="👥", custom_id="reg_hub_manage_alts", row=0)
    async def btn_manage_alts(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        if not is_admin_or_officer(interaction.user):
            await interaction.followup.send("⛔ **Access Denied:** Only Officers and Admins can manage guild alts.", ephemeral=True)
            return

        cog = interaction.client.get_cog("RegistrationCog")
        db_path = getattr(cog, "db_path", self.db_path)
        base_url = getattr(cog, "base_url", self.base_url)

        with get_db_connection(db_path) as conn:
            init_boss_farming_tables(conn)
            alts = [
                dict(r)
                for r in conn.execute(
                    "SELECT discord_id, ign, owner_discord_id, private_thread_id FROM boss_farm_accounts "
                    "WHERE owner_discord_id IS NOT NULL OR discord_id LIKE 'alt_%' OR NOT (discord_id GLOB '[0-9]*') "
                    "ORDER BY ign ASC;"
                ).fetchall()
            ]

        lines = []
        for a in alts[:25]:
            owner = f"<@{a['owner_discord_id']}>" if a.get("owner_discord_id") else "Officer"
            lines.append(f"• **{a.get('ign') or a['discord_id']}** *(Enrolled by {owner})*")

        embed = discord.Embed(
            title="👥 Guild Vault — Alt Account Registry",
            description=(
                "Enroll new guild alt accounts or remove existing ones here.\n"
                f"To open an alt's farming deck, use **Manage Alts** inside <#{BOSS_FARM_CHANNEL_ID}>, <#{QUESTS_CHANNEL_ID}>, or <#{DUNGEON_FARM_CHANNEL_ID}>.\n\n"
                "**Currently Enrolled Alts:**\n"
                + ("\n".join(lines) if lines else "*No alt accounts registered yet.*")
            ),
            color=0x1E3A5F,
        )
        embed.set_footer(text="The Casual AHAB • Harbor Master of Veyra")
        await interaction.followup.send(embed=embed, view=ManageVaultAltsView(db_path, base_url), ephemeral=True)


class RegistrationCog(commands.Cog):
    """Cog managing the centralized Registration Hub in channel 1577309362219782225."""

    def __init__(self, bot: commands.Bot, config: Any, logger_inst: logging.Logger) -> None:
        self.bot = bot
        self.config = config
        self.logger = logger_inst
        if isinstance(config, dict):
            self.db_path = str(config.get("db_path") or "data/ishmael.db")
            self.base_url = str(config.get("base_url") or "https://demonicscans.org").rstrip("/")
        else:
            db_cfg = getattr(config, "database", None)
            http_cfg = getattr(config, "http", None)
            self.db_path = str(getattr(db_cfg, "db_path", None) or getattr(config, "db_path", "data/ishmael.db"))
            self.base_url = str(getattr(http_cfg, "base_url", None) or getattr(config, "base_url", "https://demonicscans.org")).rstrip("/")

        with get_db_connection(self.db_path) as conn:
            init_boss_farming_tables(conn)
        self._hub_lock: Optional[asyncio.Lock] = None
        self._init_task: Optional[asyncio.Task] = None

    async def ensure_hub_message(self) -> Optional[discord.Message]:
        if self._hub_lock is None:
            self._hub_lock = asyncio.Lock()
        async with self._hub_lock:
            channel = self.bot.get_channel(REGISTRATION_CHANNEL_ID)
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(REGISTRATION_CHANNEL_ID)
                except Exception as err:
                    self.logger.warning("Cannot fetch registration channel %s: %s", REGISTRATION_CHANNEL_ID, err)
                    return None
            if not isinstance(channel, discord.TextChannel):
                return None

            embed = build_registration_hub_embed()
            view = RegistrationHubView(db_path=self.db_path, base_url=self.base_url)
            try:
                async for msg in channel.history(limit=25):
                    if msg.author == self.bot.user and msg.embeds:
                        t = str(msg.embeds[0].title or "")
                        if "VOYAGER VAULT" in t or "REGISTRATION" in t:
                            await msg.edit(embed=embed, view=view)
                            self.logger.info("✅ Updated Registration Hub #%s in channel %s.", msg.id, REGISTRATION_CHANNEL_ID)
                            return msg
            except Exception as err:
                self.logger.debug("History scan note in registration channel: %s", err)

            sent = await channel.send(embed=embed, view=view)
            self.logger.info("✅ Posted Registration Hub #%s in channel %s.", sent.id, REGISTRATION_CHANNEL_ID)
            return sent

    async def cog_load(self) -> None:
        if self._hub_lock is None:
            self._hub_lock = asyncio.Lock()

        async def _init() -> None:
            try:
                if self.bot is None:
                    return
                await self.bot.wait_until_ready()
                await asyncio.sleep(1)
                await self.ensure_hub_message()
            except Exception as err:
                self.logger.warning("RegistrationCog init note: %s", err)

        if self.bot is not None:
            self._init_task = asyncio.create_task(_init(), name="RegistrationHubInit")

    async def cog_unload(self) -> None:
        if self._init_task and not self._init_task.done():
            self._init_task.cancel()
