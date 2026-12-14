"""Cube Dungeon (CD) 'The Polyhedral Crucible' PvP Strike Evaluator and Announcements.

Rules:
1. Schedule (IST):
   - CD PvP Nodes (Node 7, Node 8, Node 9) have an FFA threshold at 4:00 PM IST.
   - Evaluated at 3:55 PM IST Monday through Saturday.
   - EXEMPTION: Sundays are strictly skipped due to the weekly Fast CD Run competition.

2. PvP Strike Rule:
   - A player can only join a maximum of 6 PvP matches across nodes 7, 8, and 9 before 4:00 PM FFA.
   - Exceeding 6 matches = 1 Minor Strike.
   - Punishment multiplier = total matches joined minus 6 (e.g. 7 matches = Multiplier ×1, 11 matches = Multiplier ×5).
"""

from collections import defaultdict
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup
import discord

from auth import GuildSession
from core import load_config
from database import get_db_connection, record_dungeon_strike
from database.repository import _find_player_in_db

CD_IMAGE_URL = "https://demonicscans.org/images/dungeons/the_cube.webp"
CD_PVP_NODE_IDS = [7, 8, 9]
CD_PVP_MATCH_LIMIT = 6
CDB_CAP = 1_500_000_000  # 1.5 Billion (HAVOC: only CDB has damage cap)
CHAOS_RED_COLOR = 0xDC2626
CLEAN_GREEN_COLOR = 0x2ECC71


def add_chunked_embed_fields(embed: discord.Embed, base_name: str, lines: List[str]) -> None:
    """Splits lines into chunks so no field value exceeds Discord's 1024 character limit."""
    if not lines:
        return

    current_chunk = []
    current_len = 0
    chunk_idx = 1

    for line in lines:
        line_len = len(line) + 1
        if current_len + line_len > 1000 and current_chunk:
            field_name = base_name if chunk_idx == 1 else f"{base_name} (Part {chunk_idx})"
            embed.add_field(name=field_name, value="\n".join(current_chunk), inline=False)
            current_chunk = [line]
            current_len = line_len
            chunk_idx += 1
        else:
            current_chunk.append(line)
            current_len += line_len

    if current_chunk:
        field_name = base_name if chunk_idx == 1 else f"{base_name} (Part {chunk_idx})"
        embed.add_field(name=field_name, value="\n".join(current_chunk), inline=False)



def crawl_cd_pvp_participant_counts(
    session: GuildSession,
    instance_id: str,
    logger: logging.Logger,
) -> Dict[str, Dict[str, Any]]:
    """Crawls nodes 7, 8, and 9 of the active Cube Dungeon instance and counts matches per player.

    Returns:
        Dict mapping cleaned player name -> {
            "total_matches": int,
            "node_counts": {7: int, 8: int, 9: int},
            "pid": Optional[str],
        }
    """
    player_data: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"total_matches": 0, "node_counts": {7: 0, 8: 0, 9: 0}, "pid": None}
    )

    for node_id in CD_PVP_NODE_IDS:
        url = f"pvp_style_node.php?source=cube&instance_id={instance_id}&node_id={node_id}"
        try:
            html = session.fetch_page(url)
        except Exception as err:
            logger.warning("Could not fetch CD PvP node %d: %s", node_id, err)
            continue

        soup = BeautifulSoup(html, "html.parser")
        match_divs = soup.find_all(class_="match")
        logger.debug("Found %d matches in CD Node %d.", len(match_divs), node_id)

        for match_div in match_divs:
            for slot in match_div.find_all(class_="slot"):
                name_div = slot.find(class_="name")
                if not name_div:
                    continue

                raw_name = name_div.get_text(strip=True)
                if not raw_name:
                    continue

                # Strip guild prefix
                clean_name = raw_name.replace("[AHAB]", "").strip()
                if not clean_name:
                    continue

                player_data[clean_name]["total_matches"] += 1
                player_data[clean_name]["node_counts"][node_id] += 1

                # Extract PID from avatar image if available
                img = slot.find("img")
                if img and img.get("src"):
                    pid_match = re.search(r"user_(\d+)_", img["src"])
                    if pid_match and not player_data[clean_name]["pid"]:
                        player_data[clean_name]["pid"] = pid_match.group(1)

    return player_data


def run_cd_pvp_evaluation(
    session: Optional[GuildSession],
    db_path: str,
    logger: logging.Logger,
    force: bool = False,
) -> Tuple[int, discord.Embed, List[int]]:
    """CD PvP match limit strike evaluation is currently disabled per guild leadership rules."""
    logger.info("ℹ️ CD PvP match cap evaluation is currently disabled per guild rules.")
    embed = discord.Embed(
        title="⚔️ Cube Dungeon (CD) PvP — Strike Report",
        description="⚠️ **Evaluation Disabled:** The Cube Dungeon PvP match cap evaluation has been temporarily disabled by guild leadership while a new rule is being drafted.",
        color=0x95A5A6,
    )
    embed.set_thumbnail(url=CD_IMAGE_URL)
    embed.set_footer(text="Ishmael CD Strike Tracker • Evaluation Disabled")
    return 0, embed, []

    from crawler import crawl_guild_roster, get_active_dungeon_instance_ids

    def _fetch_all_pvp(s: GuildSession) -> Tuple[str, Dict[str, Dict[str, Any]]]:
        # 1. Refresh guild roster
        try:
            crawl_guild_roster(s, db_path, logger)
            logger.info("✅ Refreshed guild roster and member levels before CD PvP evaluation.")
        except Exception as r_err:
            logger.warning("Roster pre-sync note: %s", r_err)

        # 2. Get active CD instance
        active_ids = get_active_dungeon_instance_ids(s, logger)
        cd_id = active_ids.get("CD", "").strip()
        if not cd_id:
            logger.error("❌ Could not find an active or today's ended Cube Dungeon (CD) instance.")
            return "", {}

        logger.info("🎯 Crawling Live Active Cube Dungeon (CD) Instance ID: %s for PvP matches...", cd_id)
        return cd_id, crawl_cd_pvp_participant_counts(s, cd_id, logger)

    cd_instance_id = ""
    participant_data: Dict[str, Dict[str, Any]] = {}

    if session:
        try:
            cd_instance_id, participant_data = _fetch_all_pvp(session)
        except Exception as err:
            logger.error("Live CD PvP crawl error: %s", err)
    else:
        try:
            config = load_config()
            with GuildSession(config, logger) as live_session:
                cd_instance_id, participant_data = _fetch_all_pvp(live_session)
        except Exception as err:
            logger.error("Live CD PvP crawl initialization error: %s", err)

    if not cd_instance_id or not participant_data:
        embed = discord.Embed(
            title="Polyhedral Crucible (CD) — PvP Match Limit Report",
            description="No active Cube Dungeon PvP match data found.",
            color=0x1F4E79,
        )
        embed.set_thumbnail(url=CD_IMAGE_URL)
        return 0, embed, []

    strike_ids: List[int] = []
    offender_lines: List[str] = []
    offender_count = 0

    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()

        # Sort participants by matches descending
        sorted_participants = sorted(
            participant_data.items(),
            key=lambda x: x[1]["total_matches"],
            reverse=True,
        )

        for player_name, data in sorted_participants:
            total = data["total_matches"]
            if total <= CD_PVP_MATCH_LIMIT:
                continue

            excess = total - CD_PVP_MATCH_LIMIT
            offender_count += 1

            # Match member against database for Discord ID and level
            db_player = _find_player_in_db(cursor, player_name)
            discord_id = ""
            player_level = 3000
            if db_player:
                if "discord_id" in db_player.keys() and db_player["discord_id"]:
                    discord_id = db_player["discord_id"]
                if "level" in db_player.keys() and db_player["level"]:
                    player_level = db_player["level"]

            is_linked = bool(discord_id and str(discord_id).strip())
            pad = f"[{offender_count:02d}]"
            minor_str = "1 Minor" if excess == 1 else f"{excess} Minors"
            if is_linked:
                if player_level >= 3000:
                    fine_gold = excess * 5_000_000
                    fine_m = excess * 5
                else:
                    fine_gold = excess * 50_000
                    fine_m = round(fine_gold / 1_000_000, 3)
                line = f"`{pad}`  **{player_name}** ➔ ⚠️ `{minor_str}`"
            else:
                fine_gold = 0
                fine_m = 0
                line = f"`{pad}`  **{player_name}** ➔ ⚠️ `[UNLINKED] — {minor_str} (Warning)`"

            n7 = data["node_counts"][7]
            n8 = data["node_counts"][8]
            n9 = data["node_counts"][9]
            node_breakdown = f"Node 7: {n7} | Node 8: {n8} | Node 9: {n9}"

            reason = (
                f"CD PvP Match Limit Violation: Exceeded 6-match limit by +{excess} match(es) "
                f"(Joined {total}/6 matches before 4:00 PM FFA). Breakdown: {node_breakdown}."
            )

            s_id = record_dungeon_strike(
                conn,
                dungeon="CD",
                player_name=player_name,
                reason=reason,
                issued_by="CD PvP Evaluator",
                strike_type="minor",
                multiplier=excess,
                fine_amount_m=fine_m,
                fine_amount_gold=fine_gold,
            )
            strike_ids.append(s_id)
            offender_lines.append(line)

        conn.commit()

    # Build Dark Blue Discord Embed
    embed = discord.Embed(
        title="Polyhedral Crucible (CD) — PvP Match Limit Report",
        color=0x1F4E79,
    )
    embed.set_thumbnail(url=CD_IMAGE_URL)

    if not offender_count:
        embed.description = "🎉 Clean Run! No guild members exceeded the 6 PvP match limit today! Full FFA is now active!"
        return 0, embed, []

    formatted_lines = (
        ["━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"]
        + offender_lines
        + ["━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━", "ℹ️ *Fines will be consolidated at 11:30 PM IST in <#fines>*"]
    )
    add_chunked_embed_fields(embed, "Minors — PvP Match Limit Exceeded (> 6)", formatted_lines)

    embed.set_footer(text=f"HAVOC CD Strike Tracker • Total Offenders: {offender_count}")
    return offender_count, embed, strike_ids


def run_cd_boss_evaluation(
    session: Optional[GuildSession],
    db_path: str,
    logger: logging.Logger,
) -> Tuple[int, discord.Embed, List[int]]:
    """Evaluates Cube Dungeon Boss (CDB - The Polyhedral Apex) against HAVOC's 1.2B damage cap."""
    from crawler import crawl_dungeon_instance, get_active_dungeon_instance_ids

    def _crawl_cd(s: GuildSession) -> str:
        active_ids = get_active_dungeon_instance_ids(s, logger)
        cd_id = active_ids.get("CD", "").strip()
        if not cd_id:
            return ""
        with get_db_connection(db_path) as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM damage_records WHERE mob_id IN (SELECT mob_id FROM mobs WHERE dungeon_type = 'CD');")
            cur.execute("DELETE FROM mobs WHERE dungeon_type = 'CD';")
            conn.commit()
        crawl_dungeon_instance(s, cd_id, db_path, logger, dungeon_type="CD")
        return cd_id

    cd_id = ""
    if session:
        cd_id = _crawl_cd(session)
    else:
        config = load_config()
        with GuildSession(config, logger) as live_session:
            cd_id = _crawl_cd(live_session)

    if not cd_id:
        embed = discord.Embed(
            title="⚡ Cube Dungeon Boss (CDB) — Cap Report",
            description="⚠️ **Evaluation Skipped:** Could not fetch active Cube Dungeon data.",
            color=CHAOS_RED_COLOR,
        )
        embed.set_thumbnail(url=CD_IMAGE_URL)
        embed.set_footer(text="HAVOC • Agents of Chaos • CD Strike Tracker")
        return 0, embed, []

    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT p.player_name, COALESCE(p.pid, '') AS pid, COALESCE(p.discord_id, '') AS discord_id, m.mob_name, dr.damage
            FROM damage_records dr
            JOIN players p ON dr.player_id = p.id
            JOIN mobs m ON dr.mob_id = m.mob_id
            WHERE m.dungeon_type = 'CD'
              AND (LOWER(m.mob_name) LIKE '%polyhedral apex%' OR LOWER(m.mob_name) LIKE '%apex%')
            ORDER BY dr.damage DESC;
            """
        )
        records = cursor.fetchall()

        offender_lines: List[str] = []
        strike_ids: List[int] = []
        offender_idx = 1
        for r in records:
            dmg = int(r["damage"])
            if dmg <= CDB_CAP:
                continue
            p_name = r["player_name"]
            pid = str(r["pid"] or "").strip()
            did = str(r["discord_id"] or "").strip()
            if did and did.isdigit():
                who = f"<@{did}>"
            elif pid and pid.isdigit():
                who = f"[**{p_name}**](https://demonicscans.org/player.php?pid={pid})"
            else:
                who = f"**{p_name}**"
            offender_lines.append(f"`[{offender_idx:02d}]`  {who} — **{dmg/1e9:.2f}B** DMG")
            offender_idx += 1
            s_id = record_dungeon_strike(
                conn,
                dungeon="CD",
                player_name=p_name,
                reason=f"[CDB] Exceeded 1.5B Cap on '{r['mob_name']}' ({dmg/1e9:.3f}B)",
                issued_by="Auto CD Boss Evaluator",
                strike_type="cap_exceeded",
                multiplier=1,
                fine_amount_m=0,
                fine_amount_gold=0,
            )
            strike_ids.append(s_id)
        conn.commit()

    embed = discord.Embed(
        title="⚡ Cube Dungeon Boss (CDB) — Cap Report",
        color=CHAOS_RED_COLOR if offender_lines else CLEAN_GREEN_COLOR,
    )
    embed.set_thumbnail(url=CD_IMAGE_URL)

    dungeon_link = f"https://demonicscans.org/guild_dungeon_enter.php?id={cd_id}"
    subtitle = f"🔗 [**Open Cube Dungeon (Instance #{cd_id})**]({dungeon_link})"
    if not offender_lines:
        embed.description = f"{subtitle}\n\n🎉 Clean Run! No agents of HAVOC exceeded the **1.5B** cap on **The Polyhedral Apex (CDB)** today."
    else:
        embed.description = subtitle
        formatted = ["━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"] + offender_lines + ["━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"]
        add_chunked_embed_fields(embed, "⚠️ Exceeded Cap", formatted)

    embed.set_footer(text=f"HAVOC • Agents of Chaos • Total Offenders: {len(offender_lines)}")
    return len(offender_lines), embed, strike_ids
