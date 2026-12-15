"""Discord Bot Module for PyRo (HAVOC Guild Management System).

Slash Commands Only:
- /link <pid_or_name> [user]: Ephemeral embed linking a Discord user to an in-game character.
- /applications: View and process pending guild applications (Admin/Officer).
"""

import asyncio
import logging
import re
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands

from auth import GuildSession
from core.config import Config
from crawler.applications import crawl_guild_applications, submit_application_action
from database import (
    get_db_connection,
    save_guild_application,
    update_application_status,
    verify_and_link_player,
)
from database.repository import (
    _find_player_in_db,
    link_alt_player_record,
    unlink_alt_player_record,
    unlink_player_record,
)

PID_URL_RE = re.compile(r"(?:pid|id)=(\d+)", re.IGNORECASE)


def is_admin_or_officer(user: Any) -> bool:
    """Checks if user is server owner, administrator, manage_guild, or holds an Officer role."""
    perms = getattr(user, "guild_permissions", None)
    if perms and (perms.administrator or perms.manage_guild):
        return True
    guild = getattr(user, "guild", None)
    if guild and getattr(guild, "owner_id", None) == getattr(user, "id", None):
        return True
    return False


def _has_officer_access(user: Any, config: Config) -> bool:
    if is_admin_or_officer(user):
        return True
    officer_role_id = str(getattr(config.discord, "officer_role_id", "")).strip()
    if officer_role_id and hasattr(user, "roles"):
        return any(str(r.id) == officer_role_id for r in user.roles)
    return False


def build_application_embed(app: Any, title_prefix: str = "🔥 New HAVOC Application Received") -> discord.Embed:
    """Builds an application card embed in HAVOC Chaos aesthetic."""
    embed = discord.Embed(
        title=title_prefix,
        color=0xDC2626,
    )
    embed.description = (
        f"🩸 **Applicant:** [**{app.player_name}**](https://demonicscans.org/player.php?pid={app.pid})\n"
        f"🆔 **PID:** `{app.pid}`\n"
        f"🔗 **Profile:** [Inspect Fighter](https://demonicscans.org/player.php?pid={app.pid})\n"
        f"⏰ **Applied At:** `{app.applied_at or 'Recently'}`"
    )
    msg_content = app.message if app.message else "No message from player"
    embed.add_field(
        name="💬 Applicant Message",
        value=f"> {msg_content}",
        inline=False,
    )
    if getattr(app, "avatar_url", ""):
        embed.set_thumbnail(url=app.avatar_url)

    embed.set_footer(text=f"HAVOC • Agents of Chaos • App ID #{app.app_id}")
    return embed


class ApplicationActionView(discord.ui.View):
    """Interactive Discord UI View with Accept and Reject buttons for guild applications."""

    def __init__(
        self,
        app_id: str,
        player_name: str,
        pid: str,
        config: Config,
        logger: logging.Logger,
    ) -> None:
        super().__init__(timeout=None)
        self.app_id = str(app_id)
        self.player_name = player_name
        self.pid = str(pid)
        self.config = config
        self.logger = logger

        accept_btn = discord.ui.Button(
            label="Accept",
            style=discord.ButtonStyle.success,
            emoji="✅",
            custom_id=f"app_accept_{self.app_id}",
        )
        reject_btn = discord.ui.Button(
            label="Reject",
            style=discord.ButtonStyle.danger,
            emoji="❌",
            custom_id=f"app_reject_{self.app_id}",
        )
        self.add_item(accept_btn)
        self.add_item(reject_btn)


async def _handle_application_button(
    interaction: discord.Interaction,
    action: str,
    app_id: str,
    config: Config,
    logger: logging.Logger,
) -> None:
    """Shared handler for Accept/Reject application button interactions (100% embed responses)."""
    try:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        if not _has_officer_access(interaction.user, config):
            denied = discord.Embed(
                title="⛔ Access Denied",
                description=f"Only Officers and Admins can {action} applicants.",
                color=discord.Color.red(),
            )
            await interaction.followup.send(embed=denied, ephemeral=True)
            return

        msg_embed = interaction.message.embeds[0] if interaction.message and interaction.message.embeds else None
        if not app_id and msg_embed and msg_embed.footer and msg_embed.footer.text:
            footer_match = re.search(r"App ID\s*#(\d+)", msg_embed.footer.text)
            if footer_match:
                app_id = footer_match.group(1)

        player_name = "Unknown"
        pid = ""
        if app_id:
            with get_db_connection(config.database.db_path) as conn:
                cur = conn.cursor()
                cur.execute("SELECT player_name, pid FROM guild_applications WHERE app_id = ?;", (app_id,))
                row = cur.fetchone()
                if row:
                    player_name = row[0] or "Unknown"
                    pid = row[1] or ""

        if player_name == "Unknown" and msg_embed and msg_embed.description:
            name_match = re.search(r"Applicant:\s*\[?\*?\*?([^\]\*\n\r]+)", msg_embed.description)
            if name_match:
                player_name = name_match.group(1).strip()
            if not pid:
                pid_match = re.search(r"PID:\s*`?(\d+)`?", msg_embed.description)
                if pid_match:
                    pid = pid_match.group(1)

        if not app_id:
            err_emb = discord.Embed(
                title="⚠️ Application ID Not Found",
                description="Could not identify the Application ID for this message.",
                color=discord.Color.orange(),
            )
            await interaction.followup.send(embed=err_emb, ephemeral=True)
            return

        def _do_submit():
            with GuildSession(config, logger) as session:
                return submit_application_action(session, app_id=app_id, action=action, logger=logger)

        result = await asyncio.to_thread(_do_submit)
        logger.info("Application action '%s' for #%s returned: %s", action, app_id, result)

        if result.get("status") == "ok":
            with get_db_connection(config.database.db_path) as conn:
                update_application_status(conn, app_id, f"{action}ed")

            new_view = discord.ui.View(timeout=None)
            new_view.add_item(
                discord.ui.Button(
                    label="Accept",
                    style=discord.ButtonStyle.success,
                    emoji="✅",
                    disabled=True,
                    custom_id=f"app_accept_{app_id}",
                )
            )
            new_view.add_item(
                discord.ui.Button(
                    label="Reject",
                    style=discord.ButtonStyle.danger,
                    emoji="❌",
                    disabled=True,
                    custom_id=f"app_reject_{app_id}",
                )
            )

            status_icon = "✅" if action == "accept" else "❌"
            status_word = "Accepted" if action == "accept" else "Rejected"
            if msg_embed:
                msg_embed.color = discord.Color.green() if action == "accept" else discord.Color.red()
                msg_embed.add_field(
                    name="⚡ Status",
                    value=f"{status_icon} **{status_word}** by {interaction.user.mention}",
                    inline=False,
                )
                try:
                    await interaction.message.edit(embed=msg_embed, view=new_view)
                except Exception as edit_err:
                    logger.warning("Could not edit application message: %s", edit_err)

            verb_past = "accepted into" if action == "accept" else "rejected from"
            emoji = "🎉" if action == "accept" else "🚫"
            if interaction.channel:
                notice = discord.Embed(
                    title=f"{emoji} Application {status_word}!",
                    description=f"**{player_name}** (PID `{pid or 'N/A'}`) was {verb_past} HAVOC by {interaction.user.mention}.",
                    color=discord.Color.green() if action == "accept" else discord.Color.red(),
                )
                await interaction.channel.send(embed=notice)

            done_emb = discord.Embed(
                title=f"{status_icon} Application {status_word}",
                description=f"Successfully {action}ed **{player_name}** (App `#{app_id}`).",
                color=discord.Color.green() if action == "accept" else discord.Color.red(),
            )
            await interaction.followup.send(embed=done_emb, ephemeral=True)
        else:
            err_msg = result.get("message", f"Could not {action} applicant at this time.")
            warn_emb = discord.Embed(
                title=f"⚠️ Could Not {action.title()} {player_name}",
                description=f"`{err_msg}`\n*(Action can be retried once conditions are met.)*",
                color=discord.Color.orange(),
            )
            await interaction.followup.send(embed=warn_emb, ephemeral=True)
    except Exception as exc:
        logger.exception("Exception in _handle_application_button: %s", exc)
        err_emb = discord.Embed(
            title="❌ Unexpected Error",
            description=f"`{exc}`",
            color=discord.Color.red(),
        )
        if interaction.response.is_done():
            await interaction.followup.send(embed=err_emb, ephemeral=True)
        else:
            await interaction.response.send_message(embed=err_emb, ephemeral=True)


def create_bot(
    config: Config,
    logger: logging.Logger,
    connector: Optional[Any] = None,
    enable_members_intent: bool = True,
) -> commands.Bot:
    """Factory creating configured PyRo Discord Bot instance with Slash Commands only."""
    intents = discord.Intents.default()
    intents.message_content = True
    if enable_members_intent:
        intents.members = True

    bot = commands.Bot(
        command_prefix=commands.when_mentioned,
        intents=intents,
        connector=connector,
        help_command=None,
    )

    async def setup_hook() -> None:
        for mod_path, cls_name, attr_name in (
            ("discord_bot.cogs.boss_radar", "BossRadarCog", "boss_radar_cog"),
            ("discord_bot.cogs.dungeons", "DungeonsCog", "dungeons_cog"),
        ):
            try:
                import importlib
                mod = importlib.import_module(mod_path)
                cog_cls = getattr(mod, cls_name)
                cog = cog_cls(bot, config, logger)
                await bot.add_cog(cog)
                setattr(bot, attr_name, cog)
                logger.info("✅ Registered %s in bot setup_hook.", cls_name)
            except Exception as exc:
                logger.error("Failed to register %s: %s", cls_name, exc)

        try:
            from discord_bot.linking_sync import RosterLinkStatusView
            bot.add_view(RosterLinkStatusView(config.database.db_path))
            logger.info("✅ Registered RosterLinkStatusView in bot setup_hook.")
        except Exception as view_err:
            logger.error("Failed to register RosterLinkStatusView: %s", view_err)

    bot.setup_hook = setup_hook

    async def _resolve_channel(chan_id_raw: str) -> Optional[Any]:
        if not chan_id_raw or not str(chan_id_raw).strip().isdigit():
            return None
        cid = int(str(chan_id_raw).strip())
        ch = bot.get_channel(cid)
        if not ch:
            try:
                ch = await bot.fetch_channel(cid)
            except Exception:
                ch = None
        return ch

    async def dispatch_strike_announcement(
        embed: discord.Embed,
        dungeon_type: str = "HD",
        strike_ids: Optional[list] = None,
    ) -> Optional[discord.Message]:
        """Dispatches automated strike cap report embed to the configured strike channel."""
        chan_raw = (
            getattr(config.discord, "strike_channel_id", "")
            or getattr(config.discord, "applications_channel_id", "")
        )
        channel = await _resolve_channel(chan_raw)
        if not channel:
            logger.warning("⚠️ Strike channel ID '%s' not found or bot lacks permission.", chan_raw)
            return None
        sent_msg = await channel.send(embed=embed)
        if strike_ids:
            from database import update_dungeon_strike_announcement_id
            with get_db_connection(config.database.db_path) as conn:
                update_dungeon_strike_announcement_id(conn, dungeon_type, strike_ids, str(sent_msg.id))
        return sent_msg

    bot.dispatch_strike_announcement = dispatch_strike_announcement

    async def dispatch_ffa_announcement(
        content: str,
        embed: Optional[discord.Embed] = None,
        view: Optional[discord.ui.View] = None,
        target_channel_id: Optional[int] = None,
        embeds: Optional[list[discord.Embed]] = None,
    ) -> Optional[discord.Message]:
        """Dispatches automated FFA/dungeon announcement embed(s) (without redirect button)."""
        chan_raw = str(
            target_channel_id
            or getattr(config.discord, "dungeon_channel_id", "")
            or getattr(config.discord, "applications_channel_id", "")
        )
        channel = await _resolve_channel(chan_raw)
        if not channel:
            logger.warning("⚠️ Dungeon/FFA channel ID '%s' not found or bot lacks permission.", chan_raw)
            return None
        kwargs: dict = {}
        if embeds:
            kwargs["embeds"] = embeds
        elif embed is not None:
            kwargs["embed"] = embed
        if content and content.strip():
            kwargs["content"] = content.strip()
        if view is not None:
            kwargs["view"] = view
        return await channel.send(**kwargs)

    bot.dispatch_ffa_announcement = dispatch_ffa_announcement

    async def delete_channel_message(channel_id: int, message_id: int) -> bool:
        try:
            channel = await _resolve_channel(str(channel_id))
            if channel:
                msg = await channel.fetch_message(message_id)
                if msg:
                    await msg.delete()
                    return True
        except Exception:
            pass
        return False

    bot.delete_channel_message = delete_channel_message

    async def dispatch_application_announcement(app: Any, target_channel_id: Optional[int] = None) -> Optional[discord.Message]:
        """Dispatches an application card embed with Accept/Reject buttons to the applications channel."""
        chan_id_raw = str(target_channel_id or getattr(config.discord, "applications_channel_id", "")).strip()
        if not chan_id_raw.isdigit():
            logger.warning("⚠️ Applications channel ID is not configured.")
            return None

        chan_id = int(chan_id_raw)
        channel = bot.get_channel(chan_id)
        if not channel:
            try:
                channel = await bot.fetch_channel(chan_id)
            except Exception:
                channel = None
        if not channel:
            logger.warning("⚠️ Applications channel ID '%s' not found or bot lacks permission.", chan_id)
            return None

        with get_db_connection(config.database.db_path) as conn:
            save_guild_application(
                conn,
                app_id=str(app.app_id),
                pid=str(app.pid),
                player_name=app.player_name,
                message=app.message,
                avatar_url=app.avatar_url,
                applied_at=app.applied_at,
            )

        embed = build_application_embed(app, title_prefix="📥 New Guild Application Received")
        view = ApplicationActionView(
            app_id=app.app_id,
            player_name=app.player_name,
            pid=app.pid,
            config=config,
            logger=logger,
        )
        return await channel.send(embed=embed, view=view)

    bot.dispatch_application_announcement = dispatch_application_announcement

    @bot.event
    async def on_ready() -> None:
        from scheduler import set_bot_reference

        bot.event_loop = asyncio.get_running_loop()
        set_bot_reference(bot)

        guild_id_str = str(getattr(config.discord, "guild_id", "")).strip()
        if guild_id_str.isdigit():
            try:
                guild_obj = discord.Object(id=int(guild_id_str))
                bot.tree.copy_global_to(guild=guild_obj)
                bot.tree.clear_commands(guild=None)
                await bot.tree.sync()
                synced_guild = await bot.tree.sync(guild=guild_obj)
                logger.info("⚡ Synced %d Slash Command(s) to Guild ID %s!", len(synced_guild), guild_id_str)
            except Exception as err:
                logger.error("Failed to sync Slash Commands to Guild %s: %s", guild_id_str, err)
        else:
            synced_global = await bot.tree.sync()
            logger.info("🌐 Synced %d global Slash Command(s).", len(synced_global))

        logger.info("PyRo logged in as %s (ID: %s)", bot.user, bot.user.id if bot.user else "Unknown")

    @bot.event
    async def on_interaction(interaction: discord.Interaction) -> None:
        if interaction.type != discord.InteractionType.component:
            return
        custom_id = interaction.data.get("custom_id", "") if interaction.data else ""
        if custom_id.startswith("app_accept_"):
            await _handle_application_button(interaction, "accept", custom_id.removeprefix("app_accept_"), config, logger)
        elif custom_id.startswith("app_reject_"):
            await _handle_application_button(interaction, "reject", custom_id.removeprefix("app_reject_"), config, logger)

    @bot.tree.error
    async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        logger.error("Slash Command Error in '/%s': %s", interaction.command.name if interaction.command else "Unknown", error)
        err_emb = discord.Embed(
            title="❌ Command Error",
            description=f"`{error}`",
            color=discord.Color.red(),
        )
        if interaction.response.is_done():
            await interaction.followup.send(embed=err_emb, ephemeral=True)
        else:
            await interaction.response.send_message(embed=err_emb, ephemeral=True)

    # -------------------------------------------------------------
    # /link — Ephemeral Embed Output
    # -------------------------------------------------------------
    @bot.tree.command(name="link", description="Link an in-game HAVOC character to a Discord account")
    @app_commands.describe(
        pid_or_name="In-game Player ID (PID), profile link, or Character Name",
        user="Optional: Target Discord user to link (Defaults to yourself)",
    )
    async def link_cmd(
        interaction: discord.Interaction,
        pid_or_name: str,
        user: Optional[discord.Member] = None,
    ) -> None:
        raw_input = pid_or_name.strip()
        pid_match = PID_URL_RE.search(raw_input)
        clean_target = pid_match.group(1) if pid_match else raw_input

        target_discord_user = user if user else interaction.user
        discord_id = str(target_discord_user.id)

        with get_db_connection(config.database.db_path) as conn:
            cur = conn.cursor()
            found = _find_player_in_db(cur, clean_target)
            if not found:
                err_emb = discord.Embed(
                    title="❌ Player Not Found in Roster",
                    description=(
                        f"Could not find **`{clean_target}`** in the **HAVOC** guild roster.\n"
                        "Please check your PID or in-game name on `demonicscans.org` and try again."
                    ),
                    color=discord.Color.red(),
                )
                err_emb.set_footer(text="HAVOC • PyRo")
                await interaction.response.send_message(embed=err_emb, ephemeral=True)
                return

            success, status_code, info = verify_and_link_player(
                conn,
                pid_or_name=found["pid"] or found["player_name"],
                discord_id=discord_id,
            )

        if success and info:
            ok_emb = discord.Embed(
                title="✅ Account Verified & Linked!",
                description=(
                    f"Linked **{target_discord_user.display_name}** ({target_discord_user.mention}) "
                    f"to [**{info['player_name']}**](https://demonicscans.org/player.php?pid={info['pid'] or ''}) "
                    f"(PID `#{info['pid'] or 'N/A'}`)."
                ),
                color=discord.Color.green(),
            )
            ok_emb.set_footer(text="HAVOC • PyRo")
            await interaction.response.send_message(embed=ok_emb, ephemeral=True)
        elif status_code == "ERR_DISCORD_ALREADY_LINKED" and info:
            warn_emb = discord.Embed(
                title="⚠️ Discord Account Already Linked",
                description=(
                    f"{target_discord_user.mention} is already linked to "
                    f"**{info['player_name']}** (PID `#{info['pid'] or 'N/A'}`)."
                ),
                color=discord.Color.orange(),
            )
            warn_emb.set_footer(text="HAVOC • PyRo")
            await interaction.response.send_message(embed=warn_emb, ephemeral=True)
        elif status_code == "ERR_PID_ALREADY_LINKED" and info:
            warn_emb = discord.Embed(
                title="⚠️ Character Already Claimed",
                description=(
                    f"In-game character **{info['player_name']}** (PID `#{info['pid'] or 'N/A'}`) "
                    f"is already linked to <@{info['discord_id']}>."
                ),
                color=discord.Color.orange(),
            )
            warn_emb.set_footer(text="HAVOC • PyRo")
            await interaction.response.send_message(embed=warn_emb, ephemeral=True)
        else:
            fail_emb = discord.Embed(
                title="❌ Link Failed",
                description=f"Failed to verify in-game account `{clean_target}` (`{status_code}`).",
                color=discord.Color.red(),
            )
            fail_emb.set_footer(text="HAVOC • PyRo")
            await interaction.response.send_message(embed=fail_emb, ephemeral=True)

    # -------------------------------------------------------------
    # /unlink — Officer/Admin Ephemeral Embed Output
    # -------------------------------------------------------------
    @bot.tree.command(name="unlink", description="Unlink a Discord account from an in-game HAVOC character (Admin/Officer)")
    @app_commands.describe(
        target="Optional: In-game Player ID (PID), profile link, or Character Name",
        user="Optional: Discord user to unlink",
    )
    async def unlink_cmd(
        interaction: discord.Interaction,
        target: Optional[str] = None,
        user: Optional[discord.Member] = None,
    ) -> None:
        if not _has_officer_access(interaction.user, config):
            deny_emb = discord.Embed(
                title="⛔ Access Denied",
                description="Only Officers and Admins can unlink players.",
                color=discord.Color.red(),
            )
            deny_emb.set_footer(text="HAVOC • PyRo")
            await interaction.response.send_message(embed=deny_emb, ephemeral=True)
            return

        if not target and not user:
            err_emb = discord.Embed(
                title="⚠️ Missing Target",
                description="Please provide either `target` (PID, profile link, or IGN) or `user` (Discord member).",
                color=discord.Color.orange(),
            )
            err_emb.set_footer(text="HAVOC • PyRo")
            await interaction.response.send_message(embed=err_emb, ephemeral=True)
            return

        if target:
            raw_input = target.strip()
            pid_match = PID_URL_RE.search(raw_input)
            clean_target = pid_match.group(1) if pid_match else raw_input
        else:
            clean_target = str(user.id)  # type: ignore[union-attr]

        with get_db_connection(config.database.db_path) as conn:
            success, p_info = unlink_player_record(conn, clean_target)

        if not success or not p_info:
            not_found = discord.Embed(
                title="❌ Player Not Found",
                description=f"Could not find a linked record matching **`{clean_target}`**.",
                color=discord.Color.red(),
            )
            not_found.set_footer(text="HAVOC • PyRo")
            await interaction.response.send_message(embed=not_found, ephemeral=True)
            return

        prev_did = str(p_info.get("discord_id") or "").strip()
        prev_str = f"<@{prev_did}>" if prev_did.isdigit() else (f"`{prev_did}`" if prev_did else "*None*")
        pid_val = p_info.get("pid") or "N/A"
        ign_val = p_info.get("player_name") or "Unknown"

        ok_emb = discord.Embed(
            title="🔓 Account Unlinked",
            description=(
                f"Unlinked [**{ign_val}**](https://demonicscans.org/player.php?pid={pid_val}) "
                f"(PID `#{pid_val}`) from {prev_str}."
            ),
            color=0xDC2626,
        )
        ok_emb.set_footer(text="HAVOC • PyRo")
        await interaction.response.send_message(embed=ok_emb, ephemeral=True)

    # -------------------------------------------------------------
    # /altlink — Link an additional in-game character to an already-linked Discord user
    # -------------------------------------------------------------
    @bot.tree.command(name="altlink", description="Link an alt character to an already-linked Discord account")
    @app_commands.describe(
        pid_or_name="In-game Player ID (PID), profile link, or Character Name of the alt",
        user="Optional: Target Discord user (Defaults to yourself)",
    )
    async def altlink_cmd(
        interaction: discord.Interaction,
        pid_or_name: str,
        user: Optional[discord.Member] = None,
    ) -> None:
        raw_input = pid_or_name.strip()
        pid_match = PID_URL_RE.search(raw_input)
        clean_target = pid_match.group(1) if pid_match else raw_input

        target_discord_user = user if user else interaction.user
        discord_id = str(target_discord_user.id)

        with get_db_connection(config.database.db_path) as conn:
            success, status_code, info = link_alt_player_record(
                conn,
                pid_or_name=clean_target,
                discord_id=discord_id,
            )

        if success and info:
            ok_emb = discord.Embed(
                title="✅ Alt Character Linked!",
                description=(
                    f"Linked alt [**{info['player_name']}**](https://demonicscans.org/player.php?pid={info['pid'] or ''}) "
                    f"(PID `#{info['pid'] or 'N/A'}`) to {target_discord_user.mention}."
                ),
                color=discord.Color.green(),
            )
            ok_emb.set_footer(text="HAVOC • PyRo")
            await interaction.response.send_message(embed=ok_emb, ephemeral=True)
        elif status_code == "ERR_NO_MAIN_ACCOUNT":
            err_emb = discord.Embed(
                title="⚠️ Main Account Required",
                description=(
                    f"{target_discord_user.mention} is not linked to any main account yet.\n"
                    "Please link a main character first using `/link` before adding an alt."
                ),
                color=discord.Color.orange(),
            )
            err_emb.set_footer(text="HAVOC • PyRo")
            await interaction.response.send_message(embed=err_emb, ephemeral=True)
        elif status_code == "ERR_PLAYER_NOT_FOUND":
            err_emb = discord.Embed(
                title="❌ Player Not Found in Roster",
                description=f"Could not find **`{clean_target}`** in the **HAVOC** guild roster.",
                color=discord.Color.red(),
            )
            err_emb.set_footer(text="HAVOC • PyRo")
            await interaction.response.send_message(embed=err_emb, ephemeral=True)
        elif status_code in ("ERR_ALREADY_LINKED_TO_YOU", "ERR_TARGET_ALREADY_LINKED") and info:
            warn_emb = discord.Embed(
                title="⚠️ Character Already Linked",
                description=(
                    f"**{info['player_name']}** (PID `#{info['pid'] or 'N/A'}`) is already linked to <@{info['discord_id']}>."
                ),
                color=discord.Color.orange(),
            )
            warn_emb.set_footer(text="HAVOC • PyRo")
            await interaction.response.send_message(embed=warn_emb, ephemeral=True)
        else:
            fail_emb = discord.Embed(
                title="❌ Alt Link Failed",
                description=f"Could not link `{clean_target}` (`{status_code}`).",
                color=discord.Color.red(),
            )
            fail_emb.set_footer(text="HAVOC • PyRo")
            await interaction.response.send_message(embed=fail_emb, ephemeral=True)

    # -------------------------------------------------------------
    # /altunlink — Unlink an alt character (Owner or Officer/Admin)
    # -------------------------------------------------------------
    @bot.tree.command(name="altunlink", description="Unlink an alt character by PID, profile link, or IGN")
    @app_commands.describe(
        pid_or_name="In-game Player ID (PID), profile link, or Character Name of the alt to unlink",
    )
    async def altunlink_cmd(
        interaction: discord.Interaction,
        pid_or_name: str,
    ) -> None:
        raw_input = pid_or_name.strip()
        pid_match = PID_URL_RE.search(raw_input)
        clean_target = pid_match.group(1) if pid_match else raw_input

        with get_db_connection(config.database.db_path) as conn:
            cur = conn.cursor()
            found = _find_player_in_db(cur, clean_target)
            if not found:
                err_emb = discord.Embed(
                    title="❌ Player Not Found",
                    description=f"Could not find **`{clean_target}`** in the roster.",
                    color=discord.Color.red(),
                )
                err_emb.set_footer(text="HAVOC • PyRo")
                await interaction.response.send_message(embed=err_emb, ephemeral=True)
                return

            owner_did = str(found["discord_id"] or "").strip()
            if owner_did and owner_did != str(interaction.user.id) and not _has_officer_access(interaction.user, config):
                deny_emb = discord.Embed(
                    title="⛔ Access Denied",
                    description="You can only unlink your own alt characters (Officers/Admins can unlink any).",
                    color=discord.Color.red(),
                )
                deny_emb.set_footer(text="HAVOC • PyRo")
                await interaction.response.send_message(embed=deny_emb, ephemeral=True)
                return

            success, status_code, info = unlink_alt_player_record(conn, clean_target)

        if success and info:
            prev_did = str(info.get("discord_id") or "").strip()
            prev_str = f"<@{prev_did}>" if prev_did.isdigit() else f"`{prev_did}`"
            pid_val = info.get("pid") or "N/A"
            ok_emb = discord.Embed(
                title="🔓 Alt Unlinked",
                description=(
                    f"Unlinked alt [**{info['player_name']}**](https://demonicscans.org/player.php?pid={pid_val}) "
                    f"(PID `#{pid_val}`) from {prev_str}."
                ),
                color=0xDC2626,
            )
            ok_emb.set_footer(text="HAVOC • PyRo")
            await interaction.response.send_message(embed=ok_emb, ephemeral=True)
        elif status_code == "ERR_NOT_AN_ALT" and info:
            warn_emb = discord.Embed(
                title="⚠️ Not an Alt Account",
                description=(
                    f"**{info['player_name']}** is a main account, not an alt. "
                    "Officers can use `/unlink` to unlink a main account."
                ),
                color=discord.Color.orange(),
            )
            warn_emb.set_footer(text="HAVOC • PyRo")
            await interaction.response.send_message(embed=warn_emb, ephemeral=True)
        else:
            err_emb = discord.Embed(
                title="❌ Alt Unlink Failed",
                description=f"Could not unlink `{clean_target}` (`{status_code}`).",
                color=discord.Color.red(),
            )
            err_emb.set_footer(text="HAVOC • PyRo")
            await interaction.response.send_message(embed=err_emb, ephemeral=True)

    # -------------------------------------------------------------
    # /applications — Embed Output (Admin/Officer)
    # -------------------------------------------------------------
    @bot.tree.command(name="applications", description="View & process pending guild applications (Admin/Officer)")
    async def applications_cmd(interaction: discord.Interaction) -> None:
        if not _has_officer_access(interaction.user, config):
            denied = discord.Embed(
                title="⛔ Access Denied",
                description="Only Officers and Admins can view guild applications.",
                color=discord.Color.red(),
            )
            denied.set_footer(text="HAVOC • PyRo")
            await interaction.response.send_message(embed=denied, ephemeral=True)
            return

        await interaction.response.defer(thinking=True)

        def _fetch_apps():
            with GuildSession(config, logger) as session:
                return crawl_guild_applications(session, logger)

        try:
            apps = await asyncio.to_thread(_fetch_apps)
        except Exception as err:
            err_emb = discord.Embed(
                title="❌ Failed to Fetch Applications",
                description=f"`{err}`",
                color=discord.Color.red(),
            )
            err_emb.set_footer(text="HAVOC • PyRo")
            await interaction.followup.send(embed=err_emb, ephemeral=True)
            return

        if not apps:
            clear_emb = discord.Embed(
                title="🎉 No Pending Applications",
                description="There are no pending guild applications right now. All clear!",
                color=discord.Color.green(),
            )
            clear_emb.set_footer(text="HAVOC • PyRo")
            await interaction.followup.send(embed=clear_emb, ephemeral=True)
            return

        summary_emb = discord.Embed(
            title="📋 Pending Guild Applications",
            description=f"Found **{len(apps)}** pending application(s). Posting application cards below.",
            color=discord.Color.from_rgb(52, 152, 219),
        )
        summary_emb.set_footer(text="HAVOC • PyRo")
        await interaction.followup.send(embed=summary_emb)

        with get_db_connection(config.database.db_path) as conn:
            for app in apps:
                save_guild_application(
                    conn,
                    app_id=str(app.app_id),
                    pid=str(app.pid),
                    player_name=app.player_name,
                    message=app.message,
                    avatar_url=app.avatar_url,
                    applied_at=app.applied_at,
                )

        for app in apps:
            embed = build_application_embed(app, title_prefix=f"Pending Application: {app.player_name}")
            view = ApplicationActionView(
                app_id=app.app_id,
                player_name=app.player_name,
                pid=app.pid,
                config=config,
                logger=logger,
            )
            if interaction.channel:
                await interaction.channel.send(embed=embed, view=view)

    return bot


def run_bot(config: Config, logger: logging.Logger) -> None:
    """Starts the Discord bot event loop cleanly using configured token."""
    if not config.discord.token:
        logger.error("Cannot start Discord bot: DISCORD_BOT_TOKEN is missing.")
        return

    while True:
        bot = create_bot(
            config,
            logger,
            enable_members_intent=getattr(config.discord, "enable_members_intent", True),
        )
        try:
            bot.run(config.discord.token, log_handler=None)
            break
        except KeyboardInterrupt:
            logger.info("PyRo stopped by KeyboardInterrupt.")
            break
        except discord.LoginFailure as exc:
            logger.error("Invalid Discord token — stopping: %s", exc)
            break
        except Exception as exc:
            logger.error("Discord bot disconnected unexpectedly (%s); restarting in 10s...", exc)
            import time as _time
            _time.sleep(10)
