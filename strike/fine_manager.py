"""Fine Management and Ledger Reconciliation Module for Ishmael.

Implements:
1. 11:30 PM IST Daily Fine Consolidation across ND, HD, and CD.
2. Direct integration with demonicscans.org `guild_treasury_log.php`.
3. Auto-clearing of daytime donations before 11:30 PM.
4. Dedicated per-player fine announcements in `#fines` with interactive verify buttons.
5. 48-hour escalation monitor (2x after 48h, 3x after 72h, 4x after 96h) with auto-ledger check safeguard.
"""

from datetime import datetime, timedelta
import logging
import re
from typing import Any, Dict, List, Optional, Union
import zoneinfo

import discord

from auth import GuildSession
from core.config import Config
from crawler.treasury import verify_player_donations_since
from database import (
    consume_donation_amount,
    get_all_strikes_by_discord_id,
    get_available_donations_for_player,
    get_db_connection,
    get_players_by_discord_id,
    get_unpaid_daily_strikes,
    get_unpaid_fine_summaries_for_player,
    mark_dungeon_strike_paid,
    record_treasury_donations,
)


def _get_ist_now() -> datetime:
    """Returns current datetime in IST timezone."""
    try:
        ist_tz = zoneinfo.ZoneInfo("Asia/Kolkata")
        return datetime.now(ist_tz)
    except Exception:
        return datetime.now()


async def _resolve_fines_channel(
    bot: discord.Client,
    config: Config,
    target_date: Optional[Union[datetime, str]] = None,
    create_if_missing: bool = True,
) -> Optional[Union[discord.TextChannel, discord.Thread]]:
    """Resolves the designated container for fine notice cards:
    1. Dedicated #fines text channel (if configured in config.yaml or exists in guild).
    2. Fallback: Creates or reuses a dedicated Thread inside #strikes: 'Fines — DD Mon YYYY'.
    """
    if target_date is None:
        target_dt = _get_ist_now()
    elif isinstance(target_date, str):
        try:
            target_dt = datetime.strptime(target_date[:10], "%Y-%m-%d")
        except Exception:
            target_dt = _get_ist_now()
    else:
        target_dt = target_date

    # 1. Configured ID
    fines_id = getattr(config.discord, "fines_channel_id", "")
    if fines_id and str(fines_id).isdigit():
        ch = bot.get_channel(int(fines_id))
        if ch and isinstance(ch, (discord.TextChannel, discord.Thread)):
            return ch

    # 2. Search guild channels for a dedicated 'fines' channel
    guild_id = getattr(config.discord, "guild_id", "")
    guild = bot.get_guild(int(guild_id)) if guild_id and str(guild_id).isdigit() else None
    if not guild and bot.guilds:
        guild = bot.guilds[0]

    if guild:
        for ch in guild.text_channels:
            clean = ch.name.lower().replace("-", "").replace("_", "")
            if clean in ("fines", "finetracker", "punishments", "strikecharges"):
                return ch

    # 3. Fallback: Create or reuse a dedicated Thread in #strikes
    strike_id = getattr(config.discord, "strike_channel_id", "")
    if strike_id and str(strike_id).isdigit():
        strike_ch = bot.get_channel(int(strike_id))
        if strike_ch and isinstance(strike_ch, discord.TextChannel):
            thread_name = f"Fines — {target_dt.strftime('%d %b %Y')}"

            # Check existing active threads in #strikes
            try:
                for th in strike_ch.threads:
                    if th.name.lower() == thread_name.lower():
                        if th.archived:
                            try:
                                await th.edit(archived=False)
                            except Exception:
                                pass
                        return th
            except Exception:
                pass

            # Also check archived threads in #strikes
            try:
                async for th in strike_ch.archived_threads(limit=50):
                    if th.name.lower() == thread_name.lower():
                        try:
                            await th.edit(archived=False)
                        except Exception:
                            pass
                        return th
            except Exception:
                pass

            if not create_if_missing:
                return None

            # Create new thread in #strikes
            try:
                thread = await strike_ch.create_thread(
                    name=thread_name,
                    auto_archive_duration=4320,  # 3 days
                    type=discord.ChannelType.public_thread,
                    reason="Daily Fine Consolidation Notice Cards",
                )
                return thread
            except Exception:
                # If thread creation fails (e.g. lack of permission), fallback to main text channel
                return strike_ch

    return None


def format_gold(gold_amount: int) -> str:
    """Formats integer gold into clean display string: e.g. 50,000 -> '50K Gold', 5,000,000 -> '5M Gold'."""
    if gold_amount >= 1_000_000:
        val = gold_amount / 1_000_000
        val_str = f"{int(val)}" if val.is_integer() else f"{val:.2f}".rstrip("0").rstrip(".")
        return f"{val_str}M Gold"
    elif gold_amount >= 1_000:
        val = gold_amount / 1_000
        val_str = f"{int(val)}" if val.is_integer() else f"{val:.1f}".rstrip("0").rstrip(".")
        return f"{val_str}K Gold"
    return f"{gold_amount:,} Gold"


class FineVerifyView(discord.ui.View):
    """Persistent interactive view attached to each fine message in #fines."""

    def __init__(self, discord_id: str, summary_id: int):
        super().__init__(timeout=None)
        self.discord_id = str(discord_id)
        self.summary_id = int(summary_id)

        btn = discord.ui.Button(
            label="Verify In-Game Donation",
            style=discord.ButtonStyle.primary,
            emoji="🔍",
            custom_id=f"fine_verify_{self.summary_id}_{self.discord_id}",
        )
        self.add_item(btn)

        officer_btn = discord.ui.Button(
            label="Clear Fine (Officer Only)",
            style=discord.ButtonStyle.secondary,
            emoji="🛡️",
            custom_id=f"fine_clear_{self.summary_id}_{self.discord_id}",
        )
        self.add_item(officer_btn)


def format_strike_line_status(line: str, player_name: str = "", label: str = "[Fine Paid ✅]") -> str:
    """Safely formats or cleans a strike embed line for a paid or waived fine:
    - Strips all existing strikethrough (~~) so no broken, double, or spillover strikethroughs occur.
    - Strips existing [Fine Paid ...], [PAID ...], [Fine Waived ...] badges to avoid duplicate badges.
    - Applies strikethrough ONLY to the player name (~~**PlayerName**~~).
    - Arrow, damage/gold numbers, and status badges are NEVER struck through.
    """
    arrow = "➔" if "➔" in line else ("\u2794" if "\u2794" in line else ("\u2192" if "\u2192" in line else None))
    if not arrow:
        return line

    prefix, suffix = line.split(arrow, 1)

    # Detect if previously waived
    is_waived = bool(re.search(r"\[(?:fine\s+)?waived", line, re.IGNORECASE))
    actual_label = "[Fine Waived 🛡️]" if is_waived else label

    # Clean suffix: strip ALL tildes and existing status badges
    suffix = suffix.replace("~~", "")
    suffix = re.sub(r"(\s*\[(?:fine\s+)?(?:paid|waived)[^\]]*\])+", "", suffix, flags=re.IGNORECASE).strip()

    # Clean prefix: strip ALL existing tildes
    prefix = prefix.replace("~~", "")
    if player_name:
        esc_p = re.escape(player_name)
        if re.search(rf"\*\*{esc_p}\*\*", prefix, re.IGNORECASE):
            prefix = re.sub(rf"(\*\*{esc_p}\*\*)", r"~~\1~~", prefix, count=1, flags=re.IGNORECASE)
        elif re.search(rf"{esc_p}", prefix, re.IGNORECASE):
            prefix = re.sub(rf"({esc_p})", r"~~\1~~", prefix, count=1, flags=re.IGNORECASE)
    else:
        if re.search(r"\*\*[^*]+\*\*", prefix):
            prefix = re.sub(r"(\*\*[^*]+\*\*)", r"~~\1~~", prefix, count=1)

    return f"{prefix.rstrip()} {arrow} {suffix.lstrip()} {actual_label}"


async def update_strikes_embed_fine_paid(
    bot: discord.Client,
    config: Config,
    announcement_msg_id: str,
    player_name: str,
    logger: logging.Logger,
    label: str = "[Fine Paid ✅]",
) -> bool:
    """Edits a strike report embed in #strikes to mark the player's fine as paid/waived."""
    if not announcement_msg_id:
        return False

    strike_chan_id = getattr(config.discord, "strike_channel_id", "")
    if not strike_chan_id or not str(strike_chan_id).isdigit():
        return False

    channel = bot.get_channel(int(strike_chan_id))
    if not channel:
        return False

    try:
        msg = await channel.fetch_message(int(announcement_msg_id))
        if not msg or not msg.embeds:
            return False

        embed = msg.embeds[0]
        modified = False

        for field_idx, field in enumerate(embed.fields):
            if not field.value:
                continue
            all_lines = field.value.split("\n")
            header_divider = None
            footer_lines = []
            unpaid_lines = []
            paid_lines = []
            found_target = False

            for line in all_lines:
                stripped = line.strip()
                if not stripped:
                    continue
                if stripped.startswith("━") or stripped.startswith("─") or stripped.startswith("-"):
                    if header_divider is None:
                        header_divider = line
                    else:
                        footer_lines.append(line)
                    continue
                if stripped.startswith("ℹ") or "*Fines" in stripped or "Fines will be" in stripped:
                    footer_lines.append(line)
                    continue

                is_paid = bool(re.search(r"\[(?:fine\s+)?(?:paid|waived)", line, re.IGNORECASE))

                if player_name.lower() in line.lower():
                    # Format/update target player line cleanly
                    clean_line = format_strike_line_status(line, player_name, label)
                    paid_lines.append(clean_line)
                    found_target = True
                elif is_paid:
                    # Sanitize any already-paid line (fixes any dirty/duplicate ~~ or badges)
                    paid_lines.append(format_strike_line_status(line))
                else:
                    unpaid_lines.append(line)

            if found_target:
                reconstructed = []
                if header_divider:
                    reconstructed.append(header_divider)
                reconstructed.extend(unpaid_lines)
                reconstructed.extend(paid_lines)
                reconstructed.extend(footer_lines)
                embed.set_field_at(
                    field_idx,
                    name=field.name,
                    value="\n".join(reconstructed),
                    inline=field.inline,
                )
                modified = True

        if modified:
            await msg.edit(embed=embed)
            logger.info("✅ Edited strike embed msg %s: marked %s as %s and moved to bottom", announcement_msg_id, player_name, label)
            return True
    except Exception as exc:
        logger.warning("Could not update strike embed for msg %s: %s", announcement_msg_id, exc)
    return False


def format_strike_line_escalated(line: str, player_name: str, new_fine_gold: int, multiplier: int) -> str:
    """Updates a strike embed line in #strikes to show the late escalated fine:
    e.g. '[01] **Randomman** ➔ 🪙 `15M Gold` *(3x Overdue)*'
    """
    arrow = "➔" if "➔" in line else ("\u2794" if "\u2794" in line else ("\u2192" if "\u2192" in line else None))
    if not arrow:
        return line

    prefix, suffix = line.split(arrow, 1)
    # If already paid or waived, do not change
    if re.search(r"\[(?:fine\s+)?(?:paid|waived)", suffix, re.IGNORECASE):
        return line

    gold_str = format_gold(new_fine_gold)
    new_suffix = f" 🪙 `{gold_str}` *({multiplier}x Overdue)*"
    return f"{prefix.rstrip()} {arrow}{new_suffix}"


async def update_strikes_embed_fine_escalated(
    bot: discord.Client,
    config: Config,
    announcement_msg_id: str,
    player_name: str,
    new_fine_gold: int,
    multiplier: int,
    logger: logging.Logger,
) -> bool:
    """Edits a strike report embed in #strikes to show the player's escalated late fine."""
    if not announcement_msg_id:
        return False

    strike_chan_id = getattr(config.discord, "strike_channel_id", "")
    if not strike_chan_id or not str(strike_chan_id).isdigit():
        return False

    channel = bot.get_channel(int(strike_chan_id))
    if not channel:
        return False

    try:
        msg = await channel.fetch_message(int(announcement_msg_id))
        if not msg or not msg.embeds:
            return False

        embed = msg.embeds[0]
        modified = False

        for field_idx, field in enumerate(embed.fields):
            if not field.value:
                continue
            all_lines = field.value.split("\n")
            new_lines = []
            for line in all_lines:
                if player_name.lower() in line.lower() and not re.search(r"\[(?:fine\s+)?(?:paid|waived)", line, re.IGNORECASE):
                    updated_line = format_strike_line_escalated(line, player_name, new_fine_gold, multiplier)
                    new_lines.append(updated_line)
                    modified = True
                else:
                    new_lines.append(line)

            if modified:
                embed.set_field_at(
                    field_idx,
                    name=field.name,
                    value="\n".join(new_lines),
                    inline=field.inline,
                )

        if modified:
            await msg.edit(embed=embed)
            logger.info("🚨 Updated strike embed msg %s: marked %s with %dx late fine (%s)", announcement_msg_id, player_name, multiplier, format_gold(new_fine_gold))
            return True
    except Exception as exc:
        logger.warning("Could not update strike embed for msg %s: %s", announcement_msg_id, exc)

    return False


async def sync_all_paid_strikes_to_embeds(
    bot: discord.Client,
    config: Config,
    logger: logging.Logger,
) -> int:
    """Scans all paid strikes in the database and ensures the original strike announcement
    embeds reflect the paid status cleanly with strikethrough ONLY on player names.
    """
    strike_chan_id = getattr(config.discord, "strike_channel_id", "")
    if not strike_chan_id or not str(strike_chan_id).isdigit():
        return 0

    channel = bot.get_channel(int(strike_chan_id))
    if not channel:
        return 0

    with get_db_connection(config.database.db_path) as conn:
        cursor = conn.cursor()
        msg_players: Dict[str, set] = {}
        for table in ("hd_strikes", "nd_strikes", "cd_strikes"):
            cursor.execute(
                f"SELECT DISTINCT announcement_msg_id, player_name FROM {table} WHERE is_paid = 1 AND announcement_msg_id IS NOT NULL;"
            )
            for msg_id, p_name in cursor.fetchall():
                if msg_id and str(msg_id).isdigit():
                    msg_players.setdefault(str(msg_id), set()).add(p_name)

    synced_count = 0
    for msg_id, paid_set in msg_players.items():
        try:
            msg = await channel.fetch_message(int(msg_id))
            if not msg or not msg.embeds:
                continue

            embed = msg.embeds[0]
            modified = False

            for field_idx, field in enumerate(embed.fields):
                if not field.value:
                    continue
                lines = field.value.split("\n")
                header_div = None
                footer_lines = []
                unpaid_lines = []
                paid_lines = []

                for line in lines:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    if stripped.startswith("━") or stripped.startswith("─") or stripped.startswith("-"):
                        if header_div is None:
                            header_div = line
                        else:
                            footer_lines.append(line)
                        continue
                    if stripped.startswith("ℹ") or "*Fines" in stripped or "Fines will be" in stripped:
                        footer_lines.append(line)
                        continue

                    matched_player = None
                    for p_name in paid_set:
                        if p_name.lower() in line.lower():
                            matched_player = p_name
                            break

                    is_already_paid = bool(re.search(r"\[(?:fine\s+)?(?:paid|waived)", line, re.IGNORECASE))

                    if matched_player:
                        new_line = format_strike_line_status(line, matched_player, label="[Fine Paid ✅]")
                        paid_lines.append(new_line)
                        if new_line != line:
                            modified = True
                    elif is_already_paid:
                        new_line = format_strike_line_status(line)
                        paid_lines.append(new_line)
                        if new_line != line:
                            modified = True
                    else:
                        unpaid_lines.append(line)

                if modified:
                    reconstructed = []
                    if header_div:
                        reconstructed.append(header_div)
                    reconstructed.extend(unpaid_lines)
                    reconstructed.extend(paid_lines)
                    reconstructed.extend(footer_lines)
                    embed.set_field_at(
                        field_idx,
                        name=field.name,
                        value="\n".join(reconstructed),
                        inline=field.inline,
                    )

            if modified:
                await msg.edit(embed=embed)
                logger.info("🔄 Synced paid status to strike embed message %s", msg_id)
                synced_count += 1
        except Exception as exc:
            logger.debug("Embed sync skipped for msg %s: %s", msg_id, exc)

    # Clean up any threads for dates that have all fines settled
    try:
        await cleanup_settled_fine_threads(bot, config, logger)
    except Exception as cl_err:
        logger.warning("Error running cleanup_settled_fine_threads on sync: %s", cl_err)

    # Historical paid strikes are preserved with is_paid = 1 for accounting and audit integrity.
    return synced_count


async def run_daily_fine_consolidation(
    bot: discord.Client,
    config: Config,
    logger: logging.Logger,
    target_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Consolidates all daily strikes into unified fines at 11:30 PM IST (or for target_date if provided).

    Steps:
    1. Check treasury ledger for donations made during the day before 11:30 PM.
       - Auto-clear paid fines & edit #strikes messages to '[Fine Paid ✅]'.
    2. For remaining unpaid fines:
       - Sum total fine per player across ND, HD, and CD.
       - Calculate 48h deadline from 11:25 PM IST of target date.
       - Post dedicated card in #fines with ping and '[ 🔍 Verify In-Game Donation ]' button.
    """
    now_ist = _get_ist_now()
    if target_date:
        try:
            target_dt = datetime.strptime(str(target_date)[:10], "%Y-%m-%d")
        except Exception:
            target_dt = now_ist
    else:
        target_dt = now_ist

    today_date_str = target_dt.strftime("%Y-%m-%d")
    logger.info("Executing Daily Fine Consolidation for date %s...", today_date_str)

    # Due date: 48 hours from 11:25 PM IST of target date
    base_due_dt = target_dt.replace(hour=23, minute=25, second=0, microsecond=0) + timedelta(days=2)
    due_timestamp_str = base_due_dt.strftime("%Y-%m-%d %H:%M:%S")
    due_unix = int(base_due_dt.timestamp())

    fines_channel = await _resolve_fines_channel(bot, config, target_date=today_date_str)
    if not fines_channel:
        logger.error("❌ Could not resolve #fines channel.")
        return {"error": "Could not resolve #fines channel"}

    with get_db_connection(config.database.db_path) as conn:
        cursor = conn.cursor()
        unpaid_strikes = get_unpaid_daily_strikes(conn, target_date=today_date_str)

        if not unpaid_strikes:
            logger.info("🎉 No unpaid strikes found for %s. Daily fine consolidation complete.", today_date_str)
            return {"cleared_count": 0, "posted_count": 0}

        # Group by discord_id
        grouped_by_user: Dict[str, List[Dict[str, Any]]] = {}
        for s in unpaid_strikes:
            did = s["discord_id"]
            if did not in grouped_by_user:
                grouped_by_user[did] = []
            grouped_by_user[did].append(s)

        # Step 1: Pre-check treasury ledger for payments made during the day
        cleared_count = 0
        posted_count = 0

        with GuildSession(config, logger) as live_session:
            for did, user_strikes in list(grouped_by_user.items()):
                linked_chars = get_players_by_discord_id(conn, did)
                pids = [c["pid"] for c in linked_chars if c["pid"]]
                names = [c["player_name"] for c in linked_chars if c["player_name"]]

                announced_times = [s["announced_at"] for s in user_strikes if s.get("announced_at")]
                earliest_announced = min(announced_times) if announced_times else f"{today_date_str} 00:00:00"
                total_required_gold = sum(s.get("fine_amount_gold", 0) or int(s["fine_amount_m"] * 1_000_000) for s in user_strikes)

                res = verify_player_donations_since(
                    session=live_session,
                    pids=pids,
                    player_names=names,
                    since_timestamp_str=earliest_announced,
                    logger=logger,
                    conn=conn,
                )

                if res.get("fetch_failed") or res.get("error"):
                    logger.warning("Could not refresh treasury ledger for %s during consolidation: %s", did, res.get("error"))

                avail = get_available_donations_for_player(conn, pids, names, since_timestamp=earliest_announced)
                total_avail = sum(d["remaining_amount"] for d in avail)

                if total_avail >= total_required_gold:
                    # Player already paid their fine today! Consume from available donations
                    rem = total_required_gold
                    for don in avail:
                        if don["remaining_amount"] <= 0:
                            continue
                        take = min(don["remaining_amount"], rem)
                        consume_donation_amount(conn, don["id"], take)
                        don["remaining_amount"] -= take
                        rem -= take
                        if rem <= 0:
                            break

                    for s in user_strikes:
                        mark_dungeon_strike_paid(conn, s["dungeon"], s["id"], total_required_gold)
                        if s.get("announcement_msg_id"):
                            await update_strikes_embed_fine_paid(
                                bot, config, s["announcement_msg_id"], s["player_name"], logger
                            )
                    cleared_count += 1
                    del grouped_by_user[did]
                    logger.info("✅ Pre-11:30 PM auto-cleared fine for Discord user %s (%s donated).", did, format_gold(total_required_gold))

        # Step 2: Post remaining unpaid fines in #fines

        for did, user_strikes in grouped_by_user.items():
            linked_chars = get_players_by_discord_id(conn, did)
            char_names = ", ".join(f"**{c['player_name']}**" for c in linked_chars)

            nd_fine_gold = sum(s.get("fine_amount_gold", 0) or int(s["fine_amount_m"] * 1_000_000) for s in user_strikes if s["dungeon"] == "ND")
            hd_fine_gold = sum(s.get("fine_amount_gold", 0) or int(s["fine_amount_m"] * 1_000_000) for s in user_strikes if s["dungeon"] == "HD")
            cd_fine_gold = sum(s.get("fine_amount_gold", 0) or int(s["fine_amount_m"] * 1_000_000) for s in user_strikes if s["dungeon"] == "CD")
            total_fine_gold = nd_fine_gold + hd_fine_gold + cd_fine_gold
            total_fine_m = round(total_fine_gold / 1_000_000, 3)

            if total_fine_gold <= 0:
                continue

            # Record in daily_fine_summaries
            cursor.execute(
                """
                INSERT INTO daily_fine_summaries (
                    discord_id, summary_date, total_base_fine_m, total_base_fine_gold, current_multiplier,
                    current_fine_m, current_fine_gold, due_at, is_paid
                ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, 0)
                ON CONFLICT(discord_id, summary_date) DO UPDATE SET
                    total_base_fine_m = excluded.total_base_fine_m,
                    total_base_fine_gold = excluded.total_base_fine_gold,
                    current_fine_m = excluded.current_fine_m,
                    current_fine_gold = excluded.current_fine_gold,
                    due_at = excluded.due_at;
                """,
                (did, today_date_str, total_fine_m, total_fine_gold, total_fine_m, total_fine_gold, due_timestamp_str),
            )
            conn.commit()

            cursor.execute(
                "SELECT id FROM daily_fine_summaries WHERE discord_id = ? AND summary_date = ?;",
                (did, today_date_str),
            )
            summary_row = cursor.fetchone()
            summary_id = summary_row[0] if summary_row else 0

            # Build message in #fines
            breakdown_lines = []
            if nd_fine_gold > 0:
                breakdown_lines.append(f"• <:ND:1547285776868315266> **Normal Dungeon (ND):** {format_gold(nd_fine_gold)}")
            if hd_fine_gold > 0:
                breakdown_lines.append(f"• <:HD:1547285855893323926> **Hard Dungeon (HD):** {format_gold(hd_fine_gold)}")
            if cd_fine_gold > 0:
                breakdown_lines.append(f"• <:CD:1547285881742827641> **Cube Dungeon (CD):** {format_gold(cd_fine_gold)}")

            # In-game profile photo for easy identification
            player_avatar = ""
            for c in linked_chars:
                if c.get("avatar_url"):
                    player_avatar = c["avatar_url"]
                    break

            if not player_avatar:
                for c in linked_chars:
                    pid = c.get("pid")
                    pname = c.get("player_name")
                    cursor.execute(
                        "SELECT avatar_url FROM guild_applications WHERE (pid = ? OR LOWER(player_name) = LOWER(?)) AND avatar_url != '' LIMIT 1;",
                        (pid, pname),
                    )
                    row = cursor.fetchone()
                    if row and row[0]:
                        player_avatar = row[0]
                        break

            embed = discord.Embed(
                title="⚠️ Outstanding Guild Strike Fine",
                color=0xE67E22,
            )
            embed.description = (
                f"👤 **Member:** <@{did}>\n"
                f"🎮 **In-Game Character(s):** {char_names}\n\n"
                f"📋 **Dungeon Breakdown:**\n" + "\n".join(breakdown_lines) + f"\n\n"
                f"💰 **Total Fine Due:** **{format_gold(total_fine_gold)}**\n"
                f"⏳ **Due Deadline:** <t:{due_unix}:F> (<t:{due_unix}:R>)\n\n"
                f"ℹ️ *Donate the exact amount to the guild treasury in-game. Once donated, click the button below to verify!*\n"
                f"⚠️ *Failure to pay within 48h doubles the fine (2x base), then 3x after 72h, and 4x after 96h.*"
            )
            if player_avatar:
                if not (player_avatar.startswith("http://") or player_avatar.startswith("https://")):
                    player_avatar = f"https://demonicscans.org/{player_avatar.lstrip('/')}"
                embed.set_thumbnail(url=player_avatar)

            embed.set_footer(text=f"Ishmael Fine Tracker • Summary ID #{summary_id}")

            view = FineVerifyView(discord_id=did, summary_id=summary_id)
            try:
                sent_msg = await fines_channel.send(content=f"<@{did}>", embed=embed, view=view)
                cursor.execute(
                    "UPDATE daily_fine_summaries SET fines_msg_id = ? WHERE id = ?;",
                    (str(sent_msg.id), summary_id),
                )
                conn.commit()
                posted_count += 1
                logger.info("✅ Posted fine notice for <@%s> in #%s (Msg ID: %s)", did, fines_channel.name, sent_msg.id)
            except Exception as post_err:
                logger.error("Failed to post fine notice for <@%s>: %s", did, post_err)

    # Check and escalate any overdue fines from previous days (only re-pings when multiplier increases to 2x/3x/4x)
    try:
        await check_and_escalate_overdue_fines(bot, config, logger, force_reping=False)
    except Exception as esc_err:
        logger.warning("Error running overdue fine escalation during daily consolidation: %s", esc_err)

    return {"cleared_count": cleared_count, "posted_count": posted_count}


async def check_and_catch_up_missed_fines(
    bot: discord.Client,
    config: Config,
    logger: logging.Logger,
) -> int:
    """Checks if any recent days (e.g. yesterday) missed their 11:30 PM fine consolidation
    while the bot was offline, and runs consolidation for them automatically."""
    now_ist = _get_ist_now()
    caught_up_count = 0

    with get_db_connection(config.database.db_path) as conn:
        cursor = conn.cursor()
        for day_offset in range(1, 4):
            check_date = (now_ist - timedelta(days=day_offset)).strftime("%Y-%m-%d")
            # Check if fine summaries were already created for this date
            cursor.execute("SELECT COUNT(*) FROM daily_fine_summaries WHERE summary_date = ?;", (check_date,))
            summary_count = cursor.fetchone()[0]
            if summary_count > 0:
                continue

            # Check if there are strikes for this date
            cursor.execute(
                """
                SELECT COUNT(*) FROM (
                    SELECT id FROM nd_strikes WHERE DATE(COALESCE(announced_at, created_at)) = ?
                    UNION ALL
                    SELECT id FROM hd_strikes WHERE DATE(COALESCE(announced_at, created_at)) = ?
                    UNION ALL
                    SELECT id FROM cd_strikes WHERE DATE(COALESCE(announced_at, created_at)) = ?
                );
                """,
                (check_date, check_date, check_date),
            )
            strike_count = cursor.fetchone()[0]
            if strike_count > 0:
                logger.warning("⚠️ Found %d strike(s) on %s with NO fine summaries posted (bot was offline). Catching up now!", strike_count, check_date)
                await run_daily_fine_consolidation(bot, config, logger, target_date=check_date)
                caught_up_count += 1

    return caught_up_count


async def cleanup_settled_fine_threads(
    bot: discord.Client,
    config: Config,
    logger: logging.Logger,
) -> int:
    """Scans all fine dates in the database where all fines are paid, and deletes any corresponding active threads in Discord."""
    strike_chan_id = getattr(config.discord, "strike_channel_id", "")
    if not strike_chan_id or not str(strike_chan_id).isdigit():
        return 0

    strike_ch = bot.get_channel(int(strike_chan_id))
    if not strike_ch or not isinstance(strike_ch, discord.TextChannel):
        return 0

    with get_db_connection(config.database.db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT summary_date
            FROM daily_fine_summaries
            GROUP BY summary_date
            HAVING SUM(CASE WHEN is_paid = 0 THEN 1 ELSE 0 END) = 0;
            """
        )
        settled_dates = [r["summary_date"] for r in cursor.fetchall() if r["summary_date"]]

    if not settled_dates:
        return 0

    settled_date_set = set()
    for sd in settled_dates:
        settled_date_set.add(sd.lower())
        try:
            dt = datetime.strptime(sd, "%Y-%m-%d")
            settled_date_set.add(dt.strftime("%d %b %Y").lower())
        except Exception:
            pass

    deleted_count = 0
    all_threads = list(strike_ch.threads)
    if strike_ch.guild:
        for th in strike_ch.guild.threads:
            if th.parent_id == strike_ch.id and th not in all_threads:
                all_threads.append(th)

    for th in all_threads:
        th_name_lower = th.name.lower()
        if any(sd_str in th_name_lower for sd_str in settled_date_set):
            try:
                logger.info("🗑️ Deleting settled fines thread %s (ID: %s)", th.name, th.id)
                await th.delete(reason="All fines for this date have been settled.")
                deleted_count += 1
            except Exception as e:
                logger.warning("Could not delete settled thread %s: %s", th.name, e)

    return deleted_count


async def cleanup_paid_fine_messages(
    bot: discord.Client,
    config: Config,
    logger: logging.Logger,
) -> int:
    """Finds all fine summaries marked as paid (is_paid = 1) that still have a fines_msg_id stored,
    and deletes the leftover fine message from the respective thread.
    """
    with get_db_connection(config.database.db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, summary_date, fines_msg_id
            FROM daily_fine_summaries
            WHERE is_paid = 1 AND fines_msg_id IS NOT NULL;
            """
        )
        paid_summaries = cursor.fetchall()

    if not paid_summaries:
        return 0

    deleted_count = 0
    by_date: Dict[str, List[Any]] = {}
    for r in paid_summaries:
        by_date.setdefault(r["summary_date"], []).append(r)

    for s_date, rows in by_date.items():
        thread_ch = await _resolve_fines_channel(bot, config, target_date=s_date, create_if_missing=False)
        for row in rows:
            s_id = row["id"]
            msg_id = row["fines_msg_id"]
            if thread_ch and msg_id:
                try:
                    old_msg = await thread_ch.fetch_message(int(msg_id))
                    await old_msg.delete()
                    deleted_count += 1
                    logger.info("🗑️ Cleaned up leftover paid fine card %s (Summary #%d) in %s", msg_id, s_id, thread_ch.name)
                except Exception:
                    pass

            with get_db_connection(config.database.db_path) as conn:
                cur = conn.cursor()
                cur.execute("UPDATE daily_fine_summaries SET fines_msg_id = NULL WHERE id = ?;", (s_id,))
                conn.commit()

    return deleted_count


async def _check_and_delete_fines_thread_if_all_paid(
    conn: Any,
    summary_date: str,
    interaction: discord.Interaction,
    bot: discord.Client,
    config: Config,
    logger: logging.Logger,
) -> None:
    """Checks if all daily fine summaries for a given date are paid. If so, deletes the dedicated thread in #strikes."""
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT COUNT(*) as unpaid FROM daily_fine_summaries WHERE summary_date = ? AND is_paid = 0;",
            (summary_date,),
        )
        row = cursor.fetchone()
        if row and row["unpaid"] == 0:
            logger.info("🎉 All daily fine summaries for %s have been paid! Deleting fines thread...", summary_date)
            # 1. If interaction occurred directly inside a thread:
            if isinstance(interaction.channel, discord.Thread):
                try:
                    logger.info("🗑️ Deleting fines thread %s (ID: %s)", interaction.channel.name, interaction.channel.id)
                    await interaction.channel.delete(reason=f"All fines for {summary_date} have been paid/cleared.")
                    return
                except Exception as e:
                    logger.warning("Could not delete current thread: %s", e)

            # 2. Comprehensive cleanup of all settled threads
            await cleanup_settled_fine_threads(bot, config, logger)
    except Exception as th_err:
        logger.warning("Error checking or deleting fines thread for %s: %s", summary_date, th_err)


async def verify_and_settle_player_fine(
    interaction: discord.Interaction,
    summary_id: int,
    discord_id: str,
    bot: discord.Client,
    config: Config,
    logger: logging.Logger,
) -> None:
    """Handles button click on '[ 🔍 Verify In-Game Donation ]' with FIFO multi-fine allocation."""
    from discord_bot.bot import is_admin_or_officer

    # Restriction: Only the fine card owner or an Admin/Officer can verify the fine
    if str(interaction.user.id) != str(discord_id) and not is_admin_or_officer(interaction.user):
        await interaction.response.send_message(
            "⛔ **Access Denied:** You can only verify your own fine card. (Officers/Admins can verify on behalf of members).",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)

    with get_db_connection(config.database.db_path) as conn:
        cursor = conn.cursor()

        linked_chars = get_players_by_discord_id(conn, str(discord_id))
        if not linked_chars:
            await interaction.followup.send("⚠️ Could not find linked in-game characters for your account.", ephemeral=True)
            return

        pids = [c["pid"] for c in linked_chars if c["pid"]]
        names = [c["player_name"] for c in linked_chars if c["player_name"]]

        # 1. Fetch all unpaid summaries for this player (chronologically oldest first)
        unpaid_summaries = get_unpaid_fine_summaries_for_player(conn, str(discord_id))
        if not unpaid_summaries:
            await interaction.followup.send("✅ **All your fines are already cleared or verified!**", ephemeral=True)
            try:
                if interaction.message:
                    await interaction.message.delete()
            except Exception:
                pass
            return

        # 2. Find earliest announcement across all unpaid strikes for this user
        cursor.execute(
            """
            SELECT MIN(announced_at) as earliest_announced
            FROM (
                SELECT announced_at FROM nd_strikes WHERE discord_id = ? AND is_paid = 0
                UNION ALL
                SELECT announced_at FROM hd_strikes WHERE discord_id = ? AND is_paid = 0
                UNION ALL
                SELECT announced_at FROM cd_strikes WHERE discord_id = ? AND is_paid = 0
            );
            """,
            (str(discord_id), str(discord_id), str(discord_id)),
        )
        earliest_row = cursor.fetchone()
        earliest_announced = earliest_row["earliest_announced"] if earliest_row and earliest_row["earliest_announced"] else None
        if not earliest_announced:
            summary_dates = [s["summary_date"] for s in unpaid_summaries if s.get("summary_date")]
            earliest_announced = f"{min(summary_dates)} 00:00:00" if summary_dates else f"{_get_ist_now().strftime('%Y-%m-%d')} 00:00:00"

        # 3. Fetch latest donations from demonicscans.org and persist them
        with GuildSession(config, logger) as live_session:
            verify_res = verify_player_donations_since(
                session=live_session,
                pids=pids,
                player_names=names,
                since_timestamp_str=earliest_announced,
                logger=logger,
                conn=conn,
            )

        if verify_res.get("fetch_failed") or verify_res.get("error"):
            await interaction.followup.send(
                f"⚠️ **Could not connect to the game server to verify donations right now.**\n"
                f"*(Reason: {verify_res.get('error', 'Session/Network Error')}). Please try again in a few moments!*",
                ephemeral=True,
            )
            return

        # 4. Fetch available donations with remaining balance
        available_donations = get_available_donations_for_player(
            conn, pids, names, since_timestamp=earliest_announced
        )
        total_available_gold = sum(d["remaining_amount"] for d in available_donations)

        settled_summaries = []
        settled_dates = set()

        # 5. Allocate donations FIFO across unpaid summaries
        for summary in unpaid_summaries:
            s_id = summary["id"]
            s_date = summary["summary_date"]
            base_fine_gold = summary.get("total_base_fine_gold") or int(summary.get("total_base_fine_m", 0) * 1_000_000)
            curr_fine_gold = summary.get("current_fine_gold") or int(summary.get("current_fine_m", 0) * 1_000_000)
            due_at_str = summary.get("due_at")

            # Check if any available donation was submitted before the due date -> on-time payment
            has_on_time_donation = False
            if due_at_str:
                due_cutoff = str(due_at_str)[:19]
                has_on_time_donation = any(
                    str(d.get("tx_timestamp", ""))[:19] <= due_cutoff for d in available_donations if d.get("remaining_amount", 0) > 0
                )

            required_gold = base_fine_gold if (has_on_time_donation and base_fine_gold > 0) else curr_fine_gold

            if total_available_gold >= required_gold:
                # Deduct from available donations
                amount_left = required_gold
                for don in available_donations:
                    if don["remaining_amount"] <= 0:
                        continue
                    take = min(don["remaining_amount"], amount_left)
                    consume_donation_amount(conn, don["id"], take)
                    don["remaining_amount"] -= take
                    don["used_amount"] += take
                    amount_left -= take
                    if amount_left <= 0:
                        break

                total_available_gold -= required_gold

                # Mark summary paid (reset multiplier to 1 if settled on-time)
                cursor.execute(
                    "UPDATE daily_fine_summaries SET is_paid = 1, paid_at = CURRENT_TIMESTAMP, current_multiplier = 1, current_fine_gold = ?, current_fine_m = ? WHERE id = ?;",
                    (required_gold, round(required_gold / 1_000_000, 3), s_id),
                )

                # Mark underlying strikes for this date as paid
                for d_type in ("nd", "hd", "cd"):
                    cursor.execute(
                        f"""
                        UPDATE {d_type}_strikes
                        SET is_paid = 1, paid_at = CURRENT_TIMESTAMP, paid_amount = ?
                        WHERE discord_id = ? AND is_paid = 0 AND DATE(COALESCE(announced_at, created_at)) = ?;
                        """,
                        (required_gold, str(discord_id), s_date),
                    )

                conn.commit()

                # Update strikes embed in #strikes
                cursor.execute(
                    f"""
                    SELECT announcement_msg_id, player_name FROM nd_strikes WHERE discord_id = ? AND announcement_msg_id IS NOT NULL AND DATE(COALESCE(announced_at, created_at)) = ?
                    UNION
                    SELECT announcement_msg_id, player_name FROM hd_strikes WHERE discord_id = ? AND announcement_msg_id IS NOT NULL AND DATE(COALESCE(announced_at, created_at)) = ?
                    UNION
                    SELECT announcement_msg_id, player_name FROM cd_strikes WHERE discord_id = ? AND announcement_msg_id IS NOT NULL AND DATE(COALESCE(announced_at, created_at)) = ?;
                    """,
                    (str(discord_id), s_date, str(discord_id), s_date, str(discord_id), s_date),
                )
                for r in cursor.fetchall():
                    await update_strikes_embed_fine_paid(bot, config, r["announcement_msg_id"], r["player_name"], logger)

                # Keep paid strikes in database with is_paid = 1 for historical audit
                logger.info("✅ Marked paid strikes for %s on %s in database after embed update.", discord_id, s_date)

                # 1. Immediately delete the card the player clicked on
                if interaction.message:
                    try:
                        await interaction.message.delete()
                    except Exception:
                        pass

                # 2. Delete fine card in respective date thread
                if summary.get("fines_msg_id"):
                    try:
                        date_thread = await _resolve_fines_channel(bot, config, target_date=s_date, create_if_missing=False)
                        if date_thread:
                            msg = await date_thread.fetch_message(int(summary["fines_msg_id"]))
                            if msg:
                                await msg.delete()
                    except Exception:
                        pass

                cursor.execute("UPDATE daily_fine_summaries SET fines_msg_id = NULL WHERE id = ?;", (s_id,))
                conn.commit()

                settled_summaries.append((s_id, s_date, required_gold))
                settled_dates.add(s_date)
            else:
                # Cannot fully settle this summary
                break

        # Check and cleanup daily fine threads for all settled dates
        for s_date in settled_dates:
            await _check_and_delete_fines_thread_if_all_paid(conn, s_date, interaction, bot, config, logger)

        # 6. Response handling
        if settled_summaries:
            total_settled_gold = sum(item[2] for item in settled_summaries)
            lines = [f"• **{item[1]}**: {format_gold(item[2])} ✅" for item in settled_summaries]

            remaining_unpaid = [s for s in unpaid_summaries if s["id"] not in [item[0] for item in settled_summaries]]
            if not remaining_unpaid:
                await interaction.followup.send(
                    f"🎉 **Donation Verified & All Fines Cleared!**\n"
                    f"Confirmed donation allocation of **{format_gold(total_settled_gold)}** on the guild treasury ledger.\n"
                    f"**Settled Fines ({len(settled_summaries)}):**\n" + "\n".join(lines) + "\n\n"
                    f"All your strike fines have been settled and your status updated in <#{config.discord.strike_channel_id}>!",
                    ephemeral=True,
                )
            else:
                next_fine = remaining_unpaid[0]
                next_req = next_fine["current_fine_gold"] or int(next_fine["current_fine_m"] * 1_000_000)
                still_needed = next_req - total_available_gold
                await interaction.followup.send(
                    f"🎉 **Donation Verified & Fines Partially Settled!**\n"
                    f"Confirmed donation allocation of **{format_gold(total_settled_gold)}** on the guild treasury ledger.\n"
                    f"**Settled Fines ({len(settled_summaries)}):**\n" + "\n".join(lines) + "\n\n"
                    f"⚠️ **Remaining Unpaid Fine for {next_fine['summary_date']}:**\n"
                    f"Total fine: {format_gold(next_req)} | Available balance: {format_gold(total_available_gold)} | **Still needed: {format_gold(still_needed)}**\n"
                    f"*(Please donate the remaining amount in-game and click verify again!)*",
                    ephemeral=True,
                )
        else:
            first_unpaid = unpaid_summaries[0]
            first_req = first_unpaid["current_fine_gold"] or int(first_unpaid["current_fine_m"] * 1_000_000)
            still_needed = first_req - total_available_gold
            await interaction.followup.send(
                f"⚠️ **Donation Incomplete:**\n"
                f"We found **{format_gold(total_available_gold)}** available gold on the treasury ledger since your strike announcement, "
                f"but your fine for **{first_unpaid['summary_date']}** requires **{format_gold(first_req)}**.\n"
                f"**Remaining to donate:** **{format_gold(still_needed)}**.\n\n"
                f"*(Please donate the remaining amount to the guild treasury in-game and click verify again!)*",
                ephemeral=True,
            )


async def officer_clear_player_fine(
    interaction: discord.Interaction,
    summary_id: int,
    discord_id: str,
    bot: discord.Client,
    config: Config,
    logger: logging.Logger,
) -> None:
    """Handles click on '[ 🛡️ Clear Fine (Officer Only) ]'."""
    from discord_bot.bot import is_admin_or_officer

    if not is_admin_or_officer(interaction.user):
        await interaction.response.send_message(
            "⛔ **Access Denied:** Only Officers and Admins can clear or excuse guild fines.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)

    with get_db_connection(config.database.db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, discord_id, summary_date, total_base_fine_m, COALESCE(total_base_fine_gold, 0) as total_base_fine_gold,
                   current_multiplier, current_fine_m, COALESCE(current_fine_gold, 0) as current_fine_gold,
                   due_at, is_paid, fines_msg_id
            FROM daily_fine_summaries
            WHERE id = ?;
            """,
            (summary_id,),
        )
        summary = cursor.fetchone()

        if not summary or summary["is_paid"]:
            await interaction.followup.send("ℹ️ **This fine has already been cleared or settled.**", ephemeral=True)
            try:
                if interaction.message:
                    await interaction.message.delete()
            except Exception:
                pass
            return

        did = summary["discord_id"]

        # Mark summary cleared
        cursor.execute(
            "UPDATE daily_fine_summaries SET is_paid = 1, paid_at = CURRENT_TIMESTAMP WHERE id = ?;",
            (summary_id,),
        )

        s_date = summary["summary_date"]

        # Mark all dungeon strikes for this player for this exact summary date as paid/waived
        for d_type in ("nd", "hd", "cd"):
            cursor.execute(
                f"""
                UPDATE {d_type}_strikes
                SET is_paid = 1, paid_at = CURRENT_TIMESTAMP, paid_amount = 0
                WHERE discord_id = ? AND is_paid = 0 AND DATE(COALESCE(announced_at, created_at)) = ?;
                """,
                (did, s_date),
            )
        conn.commit()

        # Update strike report embeds in #strikes to append '[Fine Waived 🛡️]' only for this summary's date
        cursor.execute(
            f"""
            SELECT announcement_msg_id, player_name FROM nd_strikes WHERE discord_id = ? AND announcement_msg_id IS NOT NULL AND DATE(COALESCE(announced_at, created_at)) = ?
            UNION
            SELECT announcement_msg_id, player_name FROM hd_strikes WHERE discord_id = ? AND announcement_msg_id IS NOT NULL AND DATE(COALESCE(announced_at, created_at)) = ?
            UNION
            SELECT announcement_msg_id, player_name FROM cd_strikes WHERE discord_id = ? AND announcement_msg_id IS NOT NULL AND DATE(COALESCE(announced_at, created_at)) = ?;
            """,
            (did, s_date, did, s_date, did, s_date),
        )
        for r in cursor.fetchall():
            await update_strikes_embed_fine_paid(
                bot, config, r["announcement_msg_id"], r["player_name"], logger, label="[Fine Waived 🛡️]"
            )

        # Keep waived strikes in database with is_paid = 1 for historical audit
        logger.info("🛡️ Marked waived strikes for %s on %s in database after embed update.", did, s_date)

        # Delete the fine notice card in #fines
        try:
            if interaction.message:
                await interaction.message.delete()
        except Exception as del_err:
            logger.warning("Could not delete fine card message in #fines: %s", del_err)

        # Check if all fines for this summary date are paid, and delete the thread if so
        await _check_and_delete_fines_thread_if_all_paid(conn, s_date, interaction, bot, config, logger)

        logger.info("🛡️ Officer %s cleared fine for Discord user %s (Summary #%d).", interaction.user, did, summary_id)

        await interaction.followup.send(
            f"🛡️ **Fine Excused & Cleared!**\n"
            f"You successfully waived the fine for <@{did}>. The fine notice has been removed and the status updated in <#{config.discord.strike_channel_id}>.",
            ephemeral=True,
        )


async def check_and_escalate_overdue_fines(
    bot: discord.Client,
    config: Config,
    logger: logging.Logger,
    force_reping: bool = False,
) -> None:
    """Monitors overdue fines:
    - Base deadline: 48h from creation (1x base fine)
    - Past due (<24h overdue): 2x base fine (doubled)
    - 24h-48h overdue: 3x base fine
    - 48h-72h overdue: 4x base fine (+1x every 24h thereafter)

    CRUCIAL SAFEGUARD: Automatically re-checks the ledger before applying escalation!
    When overdue:
    - Deletes previous fine message in the thread
    - Re-pings player with updated late fine card in the thread
    - Updates strike announcement embed in #strikes with escalated fine
    - Updates fines_msg_id in database
    """
    logger.info("Executing Overdue Fine Escalation Monitor (force_reping=%s)...", force_reping)
    now_ist = _get_ist_now()

    with get_db_connection(config.database.db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, discord_id, summary_date, total_base_fine_m, COALESCE(total_base_fine_gold, 0) as total_base_fine_gold,
                   current_multiplier, current_fine_m, COALESCE(current_fine_gold, 0) as current_fine_gold,
                   due_at, is_paid, fines_msg_id, created_at
            FROM daily_fine_summaries
            WHERE is_paid = 0;
            """
        )
        unpaid = cursor.fetchall()

        if not unpaid:
            return

        # Group unpaid summaries by Discord ID
        summaries_by_did: Dict[str, List[Any]] = {}
        for s in unpaid:
            did = str(s["discord_id"])
            if did not in summaries_by_did:
                summaries_by_did[did] = []
            summaries_by_did[did].append(dict(s))

        with GuildSession(config, logger) as live_session:
            for did, user_summaries in summaries_by_did.items():
                # 1. CRUCIAL SAFEGUARD: Always check ledger first!
                linked_chars = get_players_by_discord_id(conn, did)
                pids = [c["pid"] for c in linked_chars if c["pid"]]
                names = [c["player_name"] for c in linked_chars if c["player_name"]]

                cursor.execute(
                    """
                    SELECT MIN(announced_at) as earliest_announced
                    FROM (
                        SELECT announced_at FROM nd_strikes WHERE discord_id = ? AND is_paid = 0
                        UNION ALL
                        SELECT announced_at FROM hd_strikes WHERE discord_id = ? AND is_paid = 0
                        UNION ALL
                        SELECT announced_at FROM cd_strikes WHERE discord_id = ? AND is_paid = 0
                    );
                    """,
                    (did, did, did),
                )
                earliest_row = cursor.fetchone()
                since_ts = earliest_row["earliest_announced"] if earliest_row and earliest_row["earliest_announced"] else None
                if not since_ts:
                    summary_dates = [s["summary_date"] for s in user_summaries if s.get("summary_date")]
                    since_ts = f"{min(summary_dates)} 00:00:00" if summary_dates else f"{_get_ist_now().strftime('%Y-%m-%d')} 00:00:00"

                # Fetch and persist latest donations
                verify_res = verify_player_donations_since(
                    session=live_session,
                    pids=pids,
                    player_names=names,
                    since_timestamp_str=since_ts,
                    logger=logger,
                    conn=conn,
                )

                if verify_res.get("fetch_failed") or verify_res.get("error"):
                    logger.warning(
                        "⚠️ Skipping overdue fine escalation for Discord user %s: treasury ledger could not be refreshed (%s). "
                        "Players are never penalized or escalated during scraper/network outages.",
                        did, verify_res.get("error"),
                    )
                    continue

                available_donations = get_available_donations_for_player(
                    conn, pids, names, since_timestamp=since_ts
                )
                total_available_gold = sum(d["remaining_amount"] for d in available_donations)

                # Sort chronologically (oldest fine first)
                user_summaries.sort(key=lambda s: (s["summary_date"], s["id"]))

                for summary in user_summaries:
                    s_id = summary["id"]
                    s_date = summary["summary_date"]
                    base_fine_gold = summary["total_base_fine_gold"] or int(summary["total_base_fine_m"] * 1_000_000)
                    curr_mult = summary["current_multiplier"]
                    created_at_str = summary["created_at"]
                    due_at_str = summary["due_at"]
                    current_required_gold = summary["current_fine_gold"] or int(summary["current_fine_m"] * 1_000_000)

                    # Check if player donated on-time (before due_at) -> if so, settle base fine without penalty
                    has_on_time_donation = False
                    if due_at_str:
                        due_cutoff = str(due_at_str)[:19]
                        has_on_time_donation = any(
                            str(d.get("tx_timestamp", ""))[:19] <= due_cutoff for d in available_donations if d.get("remaining_amount", 0) > 0
                        )

                    needed_gold = base_fine_gold if (has_on_time_donation and base_fine_gold > 0) else current_required_gold

                    if total_available_gold >= needed_gold:
                        # Deduct from available donations
                        amount_left = needed_gold
                        for don in available_donations:
                            if don["remaining_amount"] <= 0:
                                continue
                            take = min(don["remaining_amount"], amount_left)
                            consume_donation_amount(conn, don["id"], take)
                            don["remaining_amount"] -= take
                            don["used_amount"] += take
                            amount_left -= take
                            if amount_left <= 0:
                                break

                        total_available_gold -= needed_gold

                        # Cleared! (Reset multiplier to 1 if settled on-time)
                        cursor.execute(
                            "UPDATE daily_fine_summaries SET is_paid = 1, paid_at = CURRENT_TIMESTAMP, current_multiplier = 1, current_fine_gold = ?, current_fine_m = ? WHERE id = ?;",
                            (needed_gold, round(needed_gold / 1_000_000, 3), s_id),
                        )
                        for d_type in ("nd", "hd", "cd"):
                            cursor.execute(
                                f"UPDATE {d_type}_strikes SET is_paid = 1, paid_at = CURRENT_TIMESTAMP, paid_amount = ? WHERE discord_id = ? AND is_paid = 0 AND DATE(COALESCE(announced_at, created_at)) = ?;",
                                (current_required_gold, did, s_date),
                            )
                        conn.commit()

                        # Edit strike embeds in #strikes
                        cursor.execute(
                            f"""
                            SELECT announcement_msg_id, player_name FROM nd_strikes WHERE discord_id = ? AND announcement_msg_id IS NOT NULL AND DATE(COALESCE(announced_at, created_at)) = ?
                            UNION
                            SELECT announcement_msg_id, player_name FROM hd_strikes WHERE discord_id = ? AND announcement_msg_id IS NOT NULL AND DATE(COALESCE(announced_at, created_at)) = ?
                            UNION
                            SELECT announcement_msg_id, player_name FROM cd_strikes WHERE discord_id = ? AND announcement_msg_id IS NOT NULL AND DATE(COALESCE(announced_at, created_at)) = ?;
                            """,
                            (did, s_date, did, s_date, did, s_date),
                        )
                        for r in cursor.fetchall():
                            await update_strikes_embed_fine_paid(bot, config, r["announcement_msg_id"], r["player_name"], logger)

                        # Keep auto-cleared strikes in database with is_paid = 1 for historical audit
                        logger.info("✅ Marked auto-cleared strikes for %s on %s in database after embed update.", did, s_date)

                        date_thread = await _resolve_fines_channel(bot, config, target_date=s_date)
                        if summary["fines_msg_id"] and date_thread:
                            try:
                                msg = await date_thread.fetch_message(int(summary["fines_msg_id"]))
                                await msg.delete()
                            except Exception:
                                pass
                        logger.info("✅ Auto-cleared fine during escalation check for Discord user %s (Summary #%d).", did, s_id)
                        continue

                    # 2. Parse due_at / created_at to evaluate escalation for remaining unpaid fines
                    due_dt = None
                    if due_at_str:
                        try:
                            due_dt = datetime.strptime(str(due_at_str)[:19], "%Y-%m-%d %H:%M:%S")
                        except Exception:
                            pass

                    created_dt = None
                    if created_at_str:
                        try:
                            created_dt = datetime.strptime(str(created_at_str)[:19], "%Y-%m-%d %H:%M:%S")
                        except Exception:
                            pass

                    if not due_dt:
                        if created_dt:
                            due_dt = created_dt + timedelta(hours=48)
                        else:
                            due_dt = now_ist.replace(tzinfo=None)

                    # Calculate hours overdue past the due date
                    seconds_overdue = (now_ist.replace(tzinfo=None) - due_dt).total_seconds()
                    is_overdue = seconds_overdue > 0
                    hours_late = max(1, int(seconds_overdue / 3600)) if is_overdue else 0

                    if not is_overdue:
                        target_mult = 1
                    else:
                        target_mult = 2 + int(hours_late // 24)

                    # 3. If overdue and either multiplier needs to escalate OR force_reping is active
                    if is_overdue and (target_mult > curr_mult or force_reping):
                        new_fine_gold = base_fine_gold * target_mult
                        new_fine_m = round(new_fine_gold / 1_000_000, 3)
                        cursor.execute(
                            "UPDATE daily_fine_summaries SET current_multiplier = ?, current_fine_m = ?, current_fine_gold = ? WHERE id = ?;",
                            (target_mult, new_fine_m, new_fine_gold, s_id),
                        )
                        conn.commit()

                        logger.warning(
                            "🚨 Escalating overdue fine for Discord user %s to %dx (%s, %dh overdue).",
                            did, target_mult, format_gold(new_fine_gold), hours_late,
                        )

                        # Update main strike announcement embed in #strikes
                        cursor.execute(
                            f"""
                            SELECT announcement_msg_id, player_name FROM nd_strikes WHERE discord_id = ? AND announcement_msg_id IS NOT NULL AND DATE(COALESCE(announced_at, created_at)) = ?
                            UNION
                            SELECT announcement_msg_id, player_name FROM hd_strikes WHERE discord_id = ? AND announcement_msg_id IS NOT NULL AND DATE(COALESCE(announced_at, created_at)) = ?
                            UNION
                            SELECT announcement_msg_id, player_name FROM cd_strikes WHERE discord_id = ? AND announcement_msg_id IS NOT NULL AND DATE(COALESCE(announced_at, created_at)) = ?;
                            """,
                            (did, s_date, did, s_date, did, s_date),
                        )
                        for r in cursor.fetchall():
                            await update_strikes_embed_fine_escalated(
                                bot, config, r["announcement_msg_id"], r["player_name"], new_fine_gold, target_mult, logger
                            )

                        # Resolve thread channel for this date
                        thread_channel = await _resolve_fines_channel(bot, config, target_date=s_date)

                        # Delete previous fine notice in thread
                        if summary.get("fines_msg_id") and thread_channel:
                            try:
                                old_msg = await thread_channel.fetch_message(int(summary["fines_msg_id"]))
                                await old_msg.delete()
                                logger.info("🗑️ Deleted previous fine notice %s for <@%s> in %s", summary["fines_msg_id"], did, thread_channel.name)
                            except Exception as del_err:
                                logger.debug("Could not delete previous fine message: %s", del_err)

                        # Build dungeon breakdown
                        cursor.execute(
                            """
                            SELECT 'ND' as dungeon, COALESCE(fine_amount_gold, 0) as fine_amount_gold, fine_amount_m FROM nd_strikes WHERE discord_id = ? AND DATE(COALESCE(announced_at, created_at)) = ?
                            UNION ALL
                            SELECT 'HD' as dungeon, COALESCE(fine_amount_gold, 0) as fine_amount_gold, fine_amount_m FROM hd_strikes WHERE discord_id = ? AND DATE(COALESCE(announced_at, created_at)) = ?
                            UNION ALL
                            SELECT 'CD' as dungeon, COALESCE(fine_amount_gold, 0) as fine_amount_gold, fine_amount_m FROM cd_strikes WHERE discord_id = ? AND DATE(COALESCE(announced_at, created_at)) = ?;
                            """,
                            (did, s_date, did, s_date, did, s_date),
                        )
                        dungeon_rows = cursor.fetchall()
                        nd_gold = sum(r["fine_amount_gold"] or int(r["fine_amount_m"] * 1_000_000) for r in dungeon_rows if r["dungeon"] == "ND")
                        hd_gold = sum(r["fine_amount_gold"] or int(r["fine_amount_m"] * 1_000_000) for r in dungeon_rows if r["dungeon"] == "HD")
                        cd_gold = sum(r["fine_amount_gold"] or int(r["fine_amount_m"] * 1_000_000) for r in dungeon_rows if r["dungeon"] == "CD")

                        breakdown_lines = []
                        if nd_gold > 0:
                            breakdown_lines.append(f"• <:ND:1547285776868315266> **Normal Dungeon (ND):** {format_gold(nd_gold * target_mult)} *(Base: {format_gold(nd_gold)})*")
                        if hd_gold > 0:
                            breakdown_lines.append(f"• <:HD:1547285855893323926> **Hard Dungeon (HD):** {format_gold(hd_gold * target_mult)} *(Base: {format_gold(hd_gold)})*")
                        if cd_gold > 0:
                            breakdown_lines.append(f"• <:CD:1547285881742827641> **Cube Dungeon (CD):** {format_gold(cd_gold * target_mult)} *(Base: {format_gold(cd_gold)})*")

                        char_names = ", ".join(f"**{c['player_name']}**" for c in linked_chars)
                        player_avatar = ""
                        for c in linked_chars:
                            if c.get("avatar_url"):
                                player_avatar = c["avatar_url"]
                                break
                        if not player_avatar:
                            for c in linked_chars:
                                pid = c.get("pid")
                                pname = c.get("player_name")
                                cursor.execute(
                                    "SELECT avatar_url FROM guild_applications WHERE (pid = ? OR LOWER(player_name) = LOWER(?)) AND avatar_url != '' LIMIT 1;",
                                    (pid, pname),
                                )
                                row = cursor.fetchone()
                                if row and row[0]:
                                    player_avatar = row[0]
                                    break

                        due_unix = int(due_dt.timestamp())
                        next_escalation_dt = due_dt + timedelta(hours=24 * (target_mult - 1))
                        next_escalation_unix = int(next_escalation_dt.timestamp())
                        next_mult = target_mult + 1

                        embed = discord.Embed(
                            title=f"🚨 OVERDUE Fine Escalation ({target_mult}x Penalty)",
                            color=0xC0392B,
                        )
                        embed.description = (
                            f"👤 **Member:** <@{did}>\n"
                            f"🎮 **In-Game Character(s):** {char_names}\n\n"
                            f"📋 **Dungeon Breakdown ({target_mult}x):**\n" + ("\n".join(breakdown_lines) if breakdown_lines else f"• Base Fine: {format_gold(base_fine_gold)}") + f"\n\n"
                            f"⏰ **Overdue Duration:** **{hours_late} hours late** *(Due was <t:{due_unix}:R>)*\n"
                            f"⏳ **Next Fine Escalation ({next_mult}x):** <t:{next_escalation_unix}:R> (<t:{next_escalation_unix}:f>)\n"
                            f"🪙 **Original Base Fine:** `{format_gold(base_fine_gold)}`\n"
                            f"💰 **Total Fine Due ({target_mult}x):** **{format_gold(new_fine_gold)}**\n\n"
                            f"ℹ️ *Donate the exact amount to the guild treasury in-game. Once donated, click the button below to verify!*\n"
                            f"⚠️ *Failure to pay will increase the penalty (+1x base fine every 24 hours).* "
                        )
                        if player_avatar:
                            if not (player_avatar.startswith("http://") or player_avatar.startswith("https://")):
                                player_avatar = f"https://demonicscans.org/{player_avatar.lstrip('/')}"
                            embed.set_thumbnail(url=player_avatar)

                        embed.set_footer(text=f"Ishmael Fine Tracker • Summary ID #{s_id} • {s_date}")
                        view = FineVerifyView(discord_id=did, summary_id=s_id)

                        if thread_channel:
                            try:
                                new_msg = await thread_channel.send(content=f"<@{did}>", embed=embed, view=view)
                                cursor.execute(
                                    "UPDATE daily_fine_summaries SET fines_msg_id = ? WHERE id = ?;",
                                    (str(new_msg.id), s_id),
                                )
                                conn.commit()
                                logger.info("🚨 Posted overdue fine notice for <@%s> in #%s (Msg ID: %s)", did, thread_channel.name, new_msg.id)
                            except Exception as post_err:
                                logger.error("Failed to post overdue fine notice for <@%s>: %s", did, post_err)

    # Check and clean up leftover fine cards for paid summaries
    try:
        await cleanup_paid_fine_messages(bot, config, logger)
    except Exception as cl_msg_err:
        logger.warning("Error running cleanup_paid_fine_messages: %s", cl_msg_err)

    # Check and clean up threads for dates where all fines are now settled
    try:
        await cleanup_settled_fine_threads(bot, config, logger)
    except Exception as cl_err:
        logger.warning("Error running cleanup_settled_fine_threads during overdue check: %s", cl_err)

